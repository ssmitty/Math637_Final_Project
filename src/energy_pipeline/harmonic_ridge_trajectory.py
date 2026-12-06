"""Separate 1-168 hour trajectory generator for the local dashboard/report.

This module does NOT change the live API bundle. The API forecaster remains
responsible for exactly 10 predictions (five buildings x 6h/24h).
"""

from bisect import bisect_right
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from database.forecasts import (
    baseline_source,
    point_in_time_observations,
    point_in_time_weather_forecasts,
)
from database.storage import connect
from energy_pipeline.forecasting import ForecastRound, format_time
from energy_pipeline.harmonic_ridge import (
    MIN_TRAIN_ORIGINS,
    MODEL_VERSION,
    RIDGE_ALPHA,
    SEASONAL_BUILDINGS,
    _align_15min_grid,
    _build_feature_row,
    _build_nws_series,
    _fit_predict_ridge,
    _rolling_mean_24h,
    make_harmonic_ridge_forecast,
)
from energy_pipeline.history import BUILDINGS

TRAJECTORY_HORIZONS = range(1, 169)


def make_harmonic_ridge_trajectory(
    database: Path,
    round_: ForecastRound,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Generate 840 local forecasts (5 buildings x horizons 1..168).

    The 6h and 24h values are copied directly from the validated 10-item API
    bundle, guaranteeing exact agreement between the dashboard and submission.
    Other horizons use the same point-in-time feature construction and training
    approach as the API forecaster.
    """
    # Keep the live API contract separate and reuse its validated anchor values.
    api_payload, api_provenance = make_harmonic_ridge_forecast(database, round_)
    api_values = {
        (item["building_id"], item["horizon_hours"]): float(item["demand_kw"])
        for item in api_payload["predictions"]
    }
    api_prov = {
        (item["building_id"], item["horizon_hours"]): item
        for item in api_provenance
    }

    forecasts: list[dict[str, Any]] = []
    provenance: list[dict[str, Any]] = []
    cutoff = format_time(round_.server_time)
    origin_ep = int(round_.origin.timestamp())

    with connect(database) as connection:
        connection.execute("BEGIN")

        nws_epochs, nws_temps = _build_nws_series(
            point_in_time_weather_forecasts(connection, cutoff)
        )
        obs_rows, dem_rows = point_in_time_observations(connection, cutoff)
        grid_eps, demand_grid, temp_grid, latest_info = _align_15min_grid(
            obs_rows, dem_rows
        )
        ep_to_idx = {ep: idx for idx, ep in enumerate(grid_eps)}

        pred_idx = ep_to_idx.get(origin_ep)
        if pred_idx is None and grid_eps:
            valid_idxs = [i for i, ep in enumerate(grid_eps) if ep <= origin_ep]
            pred_idx = valid_idxs[-1] if valid_idxs else None

        snapshot_cache: dict[str, tuple[
            list[int], dict[str, list[float | None]], list[float | None],
            list[float], list[float],
        ]] = {}

        rolling_cache: dict[tuple[str, str], list[float | None]] = {}

        submission_offset = round_.server_time - round_.origin

        for building in BUILDINGS:
            print(f"[trajectory] Starting building: {building}", flush=True)

            y = demand_grid.get(building, [])
            rm24 = _rolling_mean_24h(y) if y else []
            only_seasonal = any(s in building.lower() for s in SEASONAL_BUILDINGS)

            for horizon in TRAJECTORY_HORIZONS:
                if horizon == TRAJECTORY_HORIZONS[0] or horizon % 24 == 0:
                    print(
                        f"[trajectory] {building}: processing horizon {horizon}/168",
                        flush=True,
                    )
                target_dt = round_.origin + timedelta(hours=horizon)
                weekly_dt = target_dt - timedelta(days=7)

                # The API horizons are authoritative: copy the exact submitted values.
                if horizon in (6, 24):
                    anchor = api_values[(building, horizon)]
                    anchor_prov = api_prov[(building, horizon)]
                    forecast = {
                        "building_id": building,
                        "horizon_hours": horizon,
                        "target_time": anchor_prov["target_time"],
                        "demand_kw": anchor,
                    }
                    forecasts.append(forecast)
                    provenance.append({
                        **forecast,
                        "source_cursor": anchor_prov["source_cursor"],
                        "source_method": f"api-anchor:{anchor_prov['source_method']}",
                        "matches_api_submission": True,
                    })
                    continue

                source_row, base_method = baseline_source(
                    connection, building, format_time(weekly_dt), cutoff
                )
                fallback_kw = float(source_row["demand_kw"])
                latest_cursor = (
                    latest_info[building][1]
                    if building in latest_info
                    else int(source_row["cursor"])
                )

                method = ""
                if pred_idx is None:
                    pred_kw = round(fallback_kw, 2)
                    method = f"fallback-{base_method}-no-origin-row"
                else:
                    x_pred, seasonal_pred = _build_feature_row(
                        pred_idx, origin_ep, horizon, y, rm24, temp_grid,
                        nws_epochs, nws_temps,
                    )

                    if only_seasonal:
                        raw_kw = seasonal_pred if seasonal_pred is not None else fallback_kw
                        pred_kw = round(max(0.0, min(100000.0, raw_kw)), 2)
                        method = "level-adj-7d-seasonal"
                    else:
                        hs = horizon * 4
                        x_train: list[list[float | None]] = []
                        y_train: list[float] = []

                        # A training row is usable only when its target is already
                        # observed by the current point-in-time training cutoff.


                        history_range = range(max(0, pred_idx - hs + 1))
                        history_total = len(history_range)
                        
                        for loop_count, idx in enumerate(history_range, start=1):
                            if loop_count % 100 == 0:
                                print(
                                    f"[trajectory] {building} horizon {horizon}: "
                                    f"historical origin {loop_count}/{history_total}",
                                    flush=True,
                                )
                            if idx + hs >= len(y):
                                continue
                            ep = grid_eps[idx]
                            if ep % 3600 != 0:
                                continue
                            yt = y[idx + hs]
                            if yt is None:
                                continue

                            historical_cutoff_dt = (
                                datetime.fromtimestamp(ep, tz=UTC) + submission_offset
                            )
                            historical_cutoff = format_time(historical_cutoff_dt)

                            if historical_cutoff not in snapshot_cache:
                                if len(snapshot_cache) >= 32:
                                    snapshot_cache.clear()
                                    rolling_cache.clear()
                                hist_obs, hist_dem = point_in_time_observations(
                                    connection, historical_cutoff
                                )
                                hist_grid_eps, hist_demand_grid, hist_temp_grid, _ = (
                                    _align_15min_grid(hist_obs, hist_dem)
                                )
                                hist_nws_epochs, hist_nws_temps = _build_nws_series(
                                    point_in_time_weather_forecasts(
                                        connection, historical_cutoff
                                    )
                                )
                                snapshot_cache[historical_cutoff] = (
                                    hist_grid_eps, hist_demand_grid, hist_temp_grid,
                                    hist_nws_epochs, hist_nws_temps,
                                )

                            (
                                hist_grid_eps, hist_demand_grid, hist_temp_grid,
                                hist_nws_epochs, hist_nws_temps,
                            ) = snapshot_cache[historical_cutoff]

                            hist_idx = (
                                bisect_right(
                                    hist_grid_eps,
                                    int(historical_cutoff_dt.timestamp()),
                                ) - 1
                            )
                            if hist_idx < 0 or building not in hist_demand_grid:
                                continue

                            hist_y = hist_demand_grid[building]

                            cache_key = (historical_cutoff, building)
                            if cache_key not in rolling_cache:
                                rolling_cache[cache_key] = _rolling_mean_24h(hist_y)
                            
                            hist_rm24 = rolling_cache[cache_key]
                            
                            x_row, _ = _build_feature_row(
                                hist_idx, ep, horizon, hist_y, hist_rm24,
                                hist_temp_grid, hist_nws_epochs, hist_nws_temps,
                            )
                            x_train.append(x_row)
                            y_train.append(float(yt))

                        if len(x_train) >= MIN_TRAIN_ORIGINS:
                            raw_kw = _fit_predict_ridge(
                                x_train, y_train, x_pred, alpha=RIDGE_ALPHA
                            )
                            pred_kw = round(max(0.0, min(100000.0, raw_kw)), 2)
                            method = f"harmonic-ridge-nws(n={len(x_train)})"
                        else:
                            pred_kw = round(fallback_kw, 2)
                            method = f"fallback-{base_method}(n={len(x_train)})"

                forecast = {
                    "building_id": building,
                    "horizon_hours": horizon,
                    "target_time": format_time(target_dt),
                    "demand_kw": pred_kw,
                }
                forecasts.append(forecast)
                provenance.append({
                    **forecast,
                    "source_cursor": latest_cursor,
                    "source_method": method,
                    "matches_api_submission": False,
                })

    # Sort into a predictable order: building, then increasing lead time.
    forecasts.sort(key=lambda item: (
        BUILDINGS.index(item["building_id"]), item["horizon_hours"]
    ))
    provenance.sort(key=lambda item: (
        BUILDINGS.index(item["building_id"]), item["horizon_hours"]
    ))

    payload = {
        "origin_time": format_time(round_.origin),
        "model_version": f"{MODEL_VERSION}-trajectory",
        "forecast_count": len(forecasts),
        "forecasts": forecasts,
    }

    # Guard against accidentally changing this into an API submission payload.
    expected = len(BUILDINGS) * len(TRAJECTORY_HORIZONS)
    if len(forecasts) != expected:
        raise RuntimeError(
            f"Expected {expected} dashboard forecasts, got {len(forecasts)}"
        )
    for building in BUILDINGS:
        horizons = {
            row["horizon_hours"] for row in forecasts
            if row["building_id"] == building
        }
        if horizons != set(TRAJECTORY_HORIZONS):
            raise RuntimeError(f"Incomplete horizon set for {building}")

    # Explicitly verify the two dashboard anchors against the API bundle.
    for item in forecasts:
        key = (item["building_id"], item["horizon_hours"])
        if item["horizon_hours"] in (6, 24):
            if item["demand_kw"] != api_values[key]:
                raise RuntimeError(f"Dashboard/API mismatch at {key}")

    return payload, provenance
