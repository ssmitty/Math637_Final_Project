"""Pure-Python Harmonic Ridge + NWS Weather + Seasonal Classroom forecaster."""

from bisect import bisect_right
from datetime import UTC, datetime, timedelta
import math
from pathlib import Path
import sqlite3
from typing import Any

from database.forecasts import (
    baseline_source,
    point_in_time_observations,
    point_in_time_weather_forecasts,
)
from database.storage import connect
from energy_pipeline.forecasting import (
    ForecastRound,
    format_time,
    parse_time,
    validate_bundle,
)
from energy_pipeline.history import BUILDINGS

MODEL_VERSION = "harmonic-ridge-nws-v2"
STEP_SEC = 900
SPD = 96
SPW = 672
RIDGE_ALPHA = 30.0
MIN_TRAIN_ORIGINS = 50
SEASONAL_BUILDINGS = ("classroom",)


def _harmonics(ts: datetime) -> list[float]:
    """Daily 24h harmonics (k=1..6) with weekend interactions + 168h harmonics (k=1..3)."""
    hod = ts.hour + ts.minute / 60.0
    dow = ts.weekday()
    wknd = 1.0 if dow >= 5 else 0.0
    how = dow * 24.0 + hod

    feats = [wknd]
    for k in range(1, 7):
        angle = 2.0 * math.pi * k * hod / 24.0
        sin_v, cos_v = math.sin(angle), math.cos(angle)
        feats.extend([sin_v, cos_v, sin_v * wknd, cos_v * wknd])
    for k in range(1, 4):
        angle_w = 2.0 * math.pi * k * how / 168.0
        feats.extend([math.sin(angle_w), math.cos(angle_w)])
    return feats


def _build_nws_series(rows: list[sqlite3.Row]) -> tuple[list[float], list[float]]:
    """Deduplicate NWS forecast periods to the latest valid temperature per timestamp."""
    latest_by_valid: dict[str, float] = {}
    for row in rows:
        latest_by_valid[row["valid_at_utc"]] = float(row["temperature_c"])
    epochs: list[float] = []
    temps: list[float] = []
    for valid_str, temp_c in sorted(latest_by_valid.items()):
        epochs.append(parse_time(valid_str).timestamp())
        temps.append(temp_c)
    return epochs, temps


def _interp_nws(
    epochs: list[float], temps: list[float], target_ep: float,
) -> float | None:
    """Linearly interpolate hourly NWS temperature at target_ep (max 3h gap)."""
    if not epochs:
        return None
    idx = bisect_right(epochs, target_ep)
    if idx == 0:
        return temps[0] if (epochs[0] - target_ep) <= 10800.0 else None
    if idx >= len(epochs):
        return temps[-1] if (target_ep - epochs[-1]) <= 10800.0 else None
    t0, t1 = epochs[idx - 1], epochs[idx]
    if (t1 - t0) > 10800.0:
        return temps[idx - 1] if (target_ep - t0) <= 5400.0 else None
    return temps[idx - 1] + ((target_ep - t0) / (t1 - t0)) * (temps[idx] - temps[idx - 1])


def _align_15min_grid(
    obs_rows: list[sqlite3.Row], dem_rows: list[sqlite3.Row],
) -> tuple[
    list[int],
    dict[str, list[float | None]],
    list[float | None],
    dict[str, tuple[int, int]],
]:
    """Reindex scorable observations onto a complete 15-min UTC grid (gaps stay None)."""
    if not obs_rows:
        return [], {b: [] for b in BUILDINGS}, [], {}

    obs_temp_by_ep: dict[int, float | None] = {}
    for row in obs_rows:
        ep = int(parse_time(row["timestamp_utc"]).timestamp())
        temp_val = row["temperature_c"]
        obs_temp_by_ep[ep] = float(temp_val) if temp_val is not None else None

    dem_by_bldg: dict[str, dict[int, float]] = {b: {} for b in BUILDINGS}
    latest_info: dict[str, tuple[int, int]] = {}
    for row in dem_rows:
        bldg = row["building_id"]
        if bldg not in dem_by_bldg:
            continue
        ep = int(parse_time(row["timestamp_utc"]).timestamp())
        dem_by_bldg[bldg][ep] = float(row["demand_kw"])
        latest_info[bldg] = (ep, int(row["cursor"]))

    min_ep = min(obs_temp_by_ep)
    max_ep = max(obs_temp_by_ep)
    grid_eps = list(range(min_ep, max_ep + STEP_SEC, STEP_SEC))
    temp_grid = [obs_temp_by_ep.get(ep) for ep in grid_eps]
    demand_grid = {
        bldg: [dem_by_bldg[bldg].get(ep) for ep in grid_eps] for bldg in BUILDINGS
    }
    return grid_eps, demand_grid, temp_grid, latest_info


def _rolling_mean_24h(series: list[float | None]) -> list[float | None]:
    """Trailing 24h rolling mean (96 steps, min_periods=48)."""
    length = len(series)
    out: list[float | None] = [None] * length
    total = 0.0
    count = 0
    for i in range(length):
        val_in = series[i]
        if val_in is not None:
            total += val_in
            count += 1
        if i >= SPD:
            val_out = series[i - SPD]
            if val_out is not None:
                total -= val_out
                count -= 1
        if count >= (SPD // 2):
            out[i] = total / count
    return out


def _build_feature_row(
    idx: int,
    origin_ep: int,
    horizon_h: int,
    y: list[float | None],
    rm24: list[float | None],
    temp_grid: list[float | None],
    nws_epochs: list[float],
    nws_temps: list[float],
    *, grid_start_ep: int,
) -> tuple[list[float | None], float | None]:
    """Construct feature vector at grid index `idx` for horizon `horizon_h`."""
    target_ep = origin_ep + horizon_h * 3600
    target_dt = datetime.fromtimestamp(target_ep, tz=UTC)

    feats: list[float | None] = list(_harmonics(target_dt))
    for lag in (0, 4, 16, SPD):
        feats.append(y[idx - lag] if idx >= lag else None)

    r_now = rm24[idx]
    feats.append(r_now)

    # Seasonal anchors are relative to the target timestamp, not the most
    # recent observation. A pre-hour decision often has a 15+ minute gap.
    latest_ep = grid_start_ep + idx * STEP_SEC
    days_back = max(1, math.ceil((target_ep - latest_ep) / 86400))
    daily_idx = (target_ep - days_back * 86400 - grid_start_ep) // STEP_SEC
    feats.append(y[daily_idx] if 0 <= daily_idx <= idx else None)

    weekly_idx = (target_ep - 7 * 86400 - grid_start_ep) // STEP_SEC
    seas7 = y[weekly_idx] if 0 <= weekly_idx <= idx else None
    r_prev = rm24[idx - SPW] if idx >= SPW else None
    if seas7 is not None and r_now is not None and r_prev is not None:
        seas7_adj: float | None = seas7 + (r_now - r_prev)
    else:
        seas7_adj = seas7
    feats.extend([seas7, seas7_adj])

    t_orig = temp_grid[idx]
    t_targ = _interp_nws(nws_epochs, nws_temps, float(target_ep))
    if t_targ is None:
        t_targ = t_orig
    hdd = max(0.0, 18.0 - t_targ) if t_targ is not None else None
    cdd = max(0.0, t_targ - 21.0) if t_targ is not None else None
    feats.extend([t_orig, t_targ, hdd, cdd])

    return feats, seas7_adj


def _fit_predict_ridge(
    x_raw: list[list[float | None]],
    y_train: list[float],
    x_pred_raw: list[float | None],
    alpha: float = RIDGE_ALPHA,
) -> float:
    """Mean imputation + StandardScaler + Ridge(alpha) solved via Cholesky."""
    n_rows = len(x_raw)
    n_cols = len(x_raw[0])

    means = [0.0] * n_cols
    stds = [1.0] * n_cols
    for j in range(n_cols):
        vals = [x_raw[i][j] for i in range(n_rows) if x_raw[i][j] is not None]
        if vals:
            col_mean = sum(vals) / len(vals)
            means[j] = col_mean
            var = sum((v - col_mean) ** 2 for v in vals) / len(vals)
            stds[j] = math.sqrt(var) if var > 1e-12 else 1.0

    y_mean = sum(y_train) / n_rows
    y_centered = [yt - y_mean for yt in y_train]

    gram = [[0.0] * n_cols for _ in range(n_cols)]
    rhs = [0.0] * n_cols
    for i in range(n_rows):
        row = [
            ((x_raw[i][j] if x_raw[i][j] is not None else means[j]) - means[j]) / stds[j]
            for j in range(n_cols)
        ]
        yt = y_centered[i]
        for r in range(n_cols):
            xr = row[r]
            rhs[r] += xr * yt
            gram_r = gram[r]
            for c in range(r, n_cols):
                gram_r[c] += xr * row[c]

    for r in range(n_cols):
        for c in range(r):
            gram[r][c] = gram[c][r]
        gram[r][r] += alpha

    chol = [[0.0] * n_cols for _ in range(n_cols)]
    for i in range(n_cols):
        for j in range(i + 1):
            accum = sum(chol[i][k] * chol[j][k] for k in range(j))
            if i == j:
                diag = gram[i][i] - accum
                chol[i][j] = math.sqrt(diag if diag > 1e-12 else 1e-12)
            else:
                chol[i][j] = (gram[i][j] - accum) / chol[j][j]

    z_vec = [0.0] * n_cols
    for i in range(n_cols):
        z_vec[i] = (rhs[i] - sum(chol[i][k] * z_vec[k] for k in range(i))) / chol[i][i]

    weights = [0.0] * n_cols
    for i in range(n_cols - 1, -1, -1):
        weights[i] = (
            z_vec[i] - sum(chol[k][i] * weights[k] for k in range(i + 1, n_cols))
        ) / chol[i][i]

    x_std = [
        ((x_pred_raw[j] if x_pred_raw[j] is not None else means[j]) - means[j]) / stds[j]
        for j in range(n_cols)
    ]
    return y_mean + sum(w * x for w, x in zip(weights, x_std))


# Only compact feature vectors are retained. Full historical snapshots are
# consumed one at a time, shared by all buildings/horizons, and then discarded.
FeatureRow = list[float | None]
FeatureCache = dict[tuple[int, str], dict[tuple[str, int], FeatureRow]]


def _training_data(
    connection: sqlite3.Connection,
    grid_eps: list[int],
    demand_grid: dict[str, list[float | None]],
    submission_offset: timedelta,
    feature_cache: FeatureCache,
) -> dict[tuple[str, int], tuple[list[FeatureRow], list[float]]]:
    keys = [(b, h) for b in BUILDINGS if b not in SEASONAL_BUILDINGS
            for h in (6, 24)]
    training = {key: ([], []) for key in keys}
    for idx, ep in enumerate(grid_eps):
        if ep % 3600:
            continue
        usable = [key for key in keys
                  if idx + key[1] * 4 < len(grid_eps)
                  and demand_grid[key[0]][idx + key[1] * 4] is not None]
        if not usable:
            continue
        historical_dt = datetime.fromtimestamp(ep, tz=UTC) + submission_offset
        cutoff = format_time(historical_dt)
        cache_key = (ep, cutoff)
        if cache_key not in feature_cache:
            obs, demand = point_in_time_observations(connection, cutoff)
            eps, values, temps, _ = _align_15min_grid(obs, demand)
            nws_eps, nws_temps = _build_nws_series(
                point_in_time_weather_forecasts(connection, cutoff)
            )
            hist_idx = bisect_right(eps, int(historical_dt.timestamp())) - 1
            features = {}
            if hist_idx >= 0:
                for building in BUILDINGS:
                    if building in SEASONAL_BUILDINGS:
                        continue
                    series = values[building]
                    rolling = _rolling_mean_24h(series)
                    for horizon in (6, 24):
                        row, _ = _build_feature_row(
                            hist_idx, ep, horizon, series, rolling, temps,
                            nws_eps, nws_temps, grid_start_ep=eps[0],
                        )
                        features[(building, horizon)] = row
            feature_cache[cache_key] = features
        for key in usable:
            if key not in feature_cache[cache_key]:
                continue
            x, y = training[key]
            x.append(feature_cache[cache_key][key])
            y.append(float(demand_grid[key[0]][idx + key[1] * 4]))
    return training


def make_harmonic_ridge_forecast(
    database: Path, round_: ForecastRound, *,
    feature_cache: FeatureCache | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Fit at the decision cutoff and predict the exact 6h/24h target times.

    A shared feature_cache is for repeated backtests on ONE immutable database
    snapshot only. Live forecasts use a fresh compact cache on every call.
    """
    predictions: list[dict[str, Any]] = []
    provenance: list[dict[str, Any]] = []
    cutoff = format_time(round_.server_time)
    origin_ep = int(round_.origin.timestamp())
    cache = feature_cache if feature_cache is not None else {}
    with connect(database) as connection:
        connection.execute("BEGIN")
        nws_epochs, nws_temps = _build_nws_series(
            point_in_time_weather_forecasts(connection, cutoff)
        )
        obs_rows, dem_rows = point_in_time_observations(connection, cutoff)
        grid_eps, demand_grid, temp_grid, latest_info = _align_15min_grid(
            obs_rows, dem_rows
        )
        training = _training_data(
            connection, grid_eps, demand_grid,
            round_.server_time - round_.origin, cache,
        )
        pred_idx = bisect_right(grid_eps, origin_ep) - 1
        for building in BUILDINGS:
            y = demand_grid[building]
            rm24 = _rolling_mean_24h(y)
            for horizon in (6, 24):
                target_dt = round_.origin + timedelta(hours=horizon)
                source, base_method = baseline_source(
                    connection, building,
                    format_time(target_dt - timedelta(days=7)), cutoff,
                )
                raw_kw = float(source["demand_kw"])
                method = f"fallback-{base_method}"
                source_cursor = int(source["cursor"])
                if pred_idx >= 0:
                    x_pred, seasonal = _build_feature_row(
                        pred_idx, origin_ep, horizon, y, rm24, temp_grid,
                        nws_epochs, nws_temps, grid_start_ep=grid_eps[0],
                    )
                    if building in SEASONAL_BUILDINGS:
                        if seasonal is not None:
                            raw_kw = seasonal
                            method = "level-adj-7d-seasonal"
                            source_cursor = latest_info[building][1]
                    else:
                        x_train, y_train = training[(building, horizon)]
                        if len(x_train) >= MIN_TRAIN_ORIGINS:
                            raw_kw = _fit_predict_ridge(
                                x_train, y_train, x_pred, alpha=RIDGE_ALPHA
                            )
                            method = f"harmonic-ridge-nws(n={len(x_train)})"
                            source_cursor = latest_info[building][1]
                        else:
                            method += f"(n={len(x_train)})"
                if not math.isfinite(raw_kw):
                    raise ValueError("Model produced a non-finite prediction")
                prediction = {
                    "building_id": building, "horizon_hours": horizon,
                    "demand_kw": round(max(0.0, min(100000.0, raw_kw)), 2),
                }
                predictions.append(prediction)
                provenance.append({
                    **prediction, "target_time": format_time(target_dt),
                    "source_cursor": source_cursor, "source_method": method,
                })
    payload = {
        "origin_time": format_time(round_.origin),
        "model_version": MODEL_VERSION, "predictions": predictions,
    }
    validate_bundle(payload)
    return payload, provenance
