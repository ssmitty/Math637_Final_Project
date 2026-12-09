
"""Fast 1-168 hour trajectory generator for the local dashboard/report.

The API forecaster remains responsible for the 10 API predictions
(five buildings x 6h/24h). This module creates the 840-point dashboard
trajectory and copies those API anchor values exactly.

No forecasts are submitted from this module.
"""
# bisect_right helps find the most recent historical observation at or before a particular timestamp.
from bisect import bisect_right
# Tools for working with timestamps and calculating future forecast times.
from datetime import UTC, datetime, timedelta
# Path handles the location of the SQLite database.
from pathlib import Path
# Any is used for dictionaries containing different types of values.
from typing import Any
# Database functions for retrieving historical observations, weather forecasts, and fallback demand values.
from database.forecasts import (
    baseline_source,
    point_in_time_observations,
    point_in_time_weather_forecasts,
)
# Opens the SQLite database connection.
from database.storage import connect
# Converts datetime objects into the timestamp format used by the project.
from energy_pipeline.forecasting import format_time
# List of the five buildings being forecasted.
from energy_pipeline.history import BUILDINGS
# Reuse the existing Harmonic Ridge model's constants and helper functions.
# This keeps the dashboard trajectory consistent with the existing API model.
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
# The dashboard needs forecasts for every hour from 1 through 168 (7 days).
TRAJECTORY_HORIZONS = range(1, 169)
# The API model already produces these two forecast horizons.
# The dashboard copies these values instead of calculating them again.
API_HORIZONS = (6, 24)


class SnapshotCache:
    """Bounded cache of historical point-in-time snapshots.

    A cache can be shared between calls only when the database contents
    and the historical submission-time offset remain compatible.
    """
    """Stores historical data snapshots so they do not need to be
        retrieved and rebuilt repeatedly.
    
        Each snapshot contains the observations, demand, temperatures,
        and weather forecasts available at a particular historical cutoff.
    """
    def __init__(self, max_items: int | None = 32) -> None:
        self.max_items = max_items
        self._items: dict[tuple[str, str], tuple] = {}
        self.hits = 0
        self.misses = 0

    def get(
        self,
        connection,
        database_key: str,
        cutoff: str,
    ) -> tuple:
        key = (database_key, cutoff)

        item = self._items.get(key)
        if item is not None:
            self.hits += 1
            return item

        self.misses += 1
# Retrieve only observations and demand readings that were available by this historical cutoff.
        obs_rows, dem_rows = point_in_time_observations(
            connection, cutoff
        )
# Convert the retrieved observations into aligned 15-minute grids. Missing readings remain missing instead of being invented.
        grid_eps, demand_grid, temp_grid, _ = _align_15min_grid(
            obs_rows, dem_rows
        )
# Retrieve weather forecasts that were available at the same historical cutoff and organize them into a usable time series.
        nws_epochs, nws_temps = _build_nws_series(
            point_in_time_weather_forecasts(connection, cutoff)
        )
        # Store all the processed historical data together.
        item = (
            grid_eps,
            demand_grid,
            temp_grid,
            nws_epochs,
            nws_temps,
        )

        self._items[key] = item
  # If the cache exceeds its memory limit, remove the oldest snapshot. This keeps memory usage under control.
        if (
            self.max_items is not None
            and len(self._items) > self.max_items
        ):
            oldest_key = next(iter(self._items))
            del self._items[oldest_key]

        return item


def make_harmonic_ridge_trajectory(
    
    database: Path,
    round_,
    *,
    api_payload: dict[str, Any] | None = None,
    api_provenance: list[dict[str, Any]] | None = None,
    cache: SnapshotCache | None = None,
    horizons=TRAJECTORY_HORIZONS,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Generate 168 hourly forecasts for each of the five buildings.

    The existing Harmonic Ridge API model is responsible for the
    authoritative 6-hour and 24-hour predictions.

    This function generates the remaining dashboard forecasts and
    copies the API predictions exactly at those two horizons.

    Historical data is processed using point-in-time cutoffs to prevent
    the model from using information that would not have been available
    when a historical forecast was originally made.

    All forecasts are generated locally. Nothing is submitted to the API.
    """
    """Generate dashboard forecasts using the existing Harmonic Ridge model.

    If api_payload and api_provenance are supplied, their 6h and 24h
    predictions are copied exactly.

    If they are omitted, the existing local API forecaster calculates
    the 10 anchor predictions. It does not submit them.

    A SnapshotCache can optionally be shared between calls. Only share
    it when using the same database contents and compatible time offsets.
    """

    horizons = sorted(set(int(h) for h in horizons))

    if not horizons:
        raise ValueError("At least one trajectory horizon is required.")

    if any(h < 1 or h > 168 for h in horizons):
        raise ValueError("Trajectory horizons must be between 1 and 168.")

    if (api_payload is None) != (api_provenance is None):
        raise ValueError(
            "Supply both api_payload and api_provenance, or neither."
        )

    # Preserve compatibility with existing callers that pass only
    # database and round_. This calculates forecasts locally; it does
    # not submit anything to the API.
    if api_payload is None:
        api_payload, api_provenance = make_harmonic_ridge_forecast(
            database, round_
        )
    # Store API predictions in a dictionary using (building, horizon) as the key. 
    #This makes it easy to retrieve the exact 6h and 24h predictions later.
    api_values = {
        (item["building_id"], int(item["horizon_hours"])): float(
            item["demand_kw"]
        )
        for item in api_payload["predictions"]
    }

    api_prov = {
        (item["building_id"], int(item["horizon_hours"])): item
        for item in api_provenance
    }

    # All five buildings must have both authoritative API anchors.
    for building in BUILDINGS:
        for horizon in API_HORIZONS:
            key = (building, horizon)
            if key not in api_values or key not in api_prov:
                raise ValueError(
                    f"Missing API forecast or provenance for {key}."
                )

    snapshot_cache = cache if cache is not None else SnapshotCache()
    database_key = str(Path(database).resolve())
    # cutoff: the time through which data is allowed to be used.
    # origin_ep: the forecast origin converted into Unix timestamp seconds.
    # submission_offset: the difference between server time and forecast origin, used to recreate historical submission-time cutoffs.
    cutoff = format_time(round_.server_time)
    origin_ep = int(round_.origin.timestamp())
    submission_offset = round_.server_time - round_.origin

    forecasts: list[dict[str, Any]] = []
    provenance: list[dict[str, Any]] = []

    seasonal_flags = {
        building: any(
            marker in building.lower()
            for marker in SEASONAL_BUILDINGS
        )
        for building in BUILDINGS
    }
        # Start a database transaction for a consistent read of the observations and weather data used in this forecast.
    with connect(database) as connection:
        connection.execute("BEGIN")

        # Current point-in-time data for the forecast being generated.
        nws_epochs, nws_temps = _build_nws_series(
            point_in_time_weather_forecasts(connection, cutoff)
        )

        obs_rows, dem_rows = point_in_time_observations(
            connection, cutoff
        )

        grid_eps, demand_grid, temp_grid, latest_info = (
            _align_15min_grid(obs_rows, dem_rows)
        )
        # Create a lookup dictionary that maps each timestamp to its position in the 15-minute observation grid.
        # This makes it faster to find the forecast origin.
        ep_to_idx = {
            ep: idx for idx, ep in enumerate(grid_eps)
        }

        pred_idx = ep_to_idx.get(origin_ep)

        if pred_idx is None and grid_eps:
            valid_idxs = [
                idx
                for idx, ep in enumerate(grid_eps)
                if ep <= origin_ep
            ]
            pred_idx = valid_idxs[-1] if valid_idxs else None

        # Calculate current prediction features once per building/horizon.
        # Historical training is processed one building at a time below.
        prediction_features: dict[tuple[str, int], list] = {}
        seasonal_predictions: dict[
            tuple[str, int], float | None
        ] = {}

        current_rm24: dict[str, list[float | None]] = {}
        # Calculate the current prediction features only once per building and horizon.
        # These features will be reused when generating the final forecasts.
        if pred_idx is not None:
            for building in BUILDINGS:
                y = demand_grid.get(building, [])
                rm24 = _rolling_mean_24h(y) if y else []
                current_rm24[building] = rm24

                for horizon in horizons:
                    key = (building, horizon)

                    if key in api_values:
                        continue

                    x_pred, seasonal_pred = _build_feature_row(
                        pred_idx,
                        origin_ep,
                        horizon,
                        y,
                        rm24,
                        temp_grid,
                        nws_epochs,
                        nws_temps,
                        grid_start_ep=grid_eps[0],
                    )

                    prediction_features[key] = x_pred
                    seasonal_predictions[key] = seasonal_pred

        # Process one building at a time to avoid retaining the training matrices for all five buildings simultaneously.

        for building in BUILDINGS:
            print(
                f"[trajectory] Starting building: {building}",
                flush=True,
            )

            y_now = demand_grid.get(building, [])
            only_seasonal = seasonal_flags[building]
            # Each forecast horizon gets its own training dataset.
            # train_x stores historical feature rows.
            # train_y stores the actual demand values corresponding to those feature rows.
            # Separate datasets are needed because each horizon predicts a different number of hours into the future.
            train_x: dict[int, list] = {
                horizon: [] for horizon in horizons
            }
            train_y: dict[int, list[float]] = {
                horizon: [] for horizon in horizons
            }

            # Build historical training rows only for nonseasonal buildings.
            if pred_idx is not None and not only_seasonal:
                history_total = pred_idx + 1

                for history_number, idx in enumerate(
                    range(history_total), start=1
                ):
                    if history_number % 100 == 0:
                        print(
                            f"[trajectory] {building}: historical origin "
                            f"{history_number}/{history_total}",
                            flush=True,
                        )

                    ep = grid_eps[idx]

                    # Historical training origins must be hourly.
                    if ep % 3600 != 0:
                        continue

                    # Only train horizons whose targets are already
                    # observed at the current forecast origin.
                    usable_horizons = []

                    for horizon in horizons:
                        if horizon in API_HORIZONS:
                            continue

                        target_idx = idx + horizon * 4

                        if target_idx > pred_idx:
                            continue

                        if target_idx >= len(y_now):
                            continue

                        if y_now[target_idx] is None:
                            continue
                    # A historical example can only be used if its actual target demand has already been observed
                    # by the current forecast origin.
                    #
                    # The 6h and 24h horizons are excluded because those predictions are copied directly from the
                    # API model rather than retrained here.
                        usable_horizons.append(horizon)

                    if not usable_horizons:
                        continue

                    historical_cutoff_dt = (
                        datetime.fromtimestamp(ep, tz=UTC)
                        + submission_offset
                    )

                    historical_cutoff = format_time(
                        historical_cutoff_dt
                    )

                    # Load or reuse this historical point-in-time snapshot.
                    (
                        hist_grid_eps,
                        hist_demand_grid,
                        hist_temp_grid,
                        hist_nws_epochs,
                        hist_nws_temps,
                    ) = snapshot_cache.get(
                        connection,
                        database_key,
                        historical_cutoff,
                    )

                    hist_idx = (
                        bisect_right(
                            hist_grid_eps,
                            int(historical_cutoff_dt.timestamp()),
                        ) - 1
                    )

                    if hist_idx < 0:
                        continue

                    hist_y = hist_demand_grid.get(building, [])

                    if not hist_y:
                        continue

                    # Calculate the historical rolling means once for
                    # this snapshot and building, then reuse across horizons.
                    hist_rm24 = _rolling_mean_24h(hist_y)

                    for horizon in usable_horizons:
                        x_row, _ = _build_feature_row(
                            hist_idx,
                            ep,
                            horizon,
                            hist_y,
                            hist_rm24,
                            hist_temp_grid,
                            hist_nws_epochs,
                            hist_nws_temps,
                            grid_start_ep=hist_grid_eps[0],
                        )

                        target_idx = idx + horizon * 4

                        train_x[horizon].append(x_row)
                        train_y[horizon].append(
                            float(y_now[target_idx])
                        )

            # Generate this building's final dashboard forecasts.
            for horizon in horizons:
                if horizon == horizons[0] or horizon % 24 == 0:
                    print(
                        f"[trajectory] {building}: processing horizon "
                        f"{horizon}/168",
                        flush=True,
                    )

                key = (building, horizon)
                target_dt = round_.origin + timedelta(hours=horizon)

                # Copy the exact API values for the two anchor horizons.
                if key in api_values:
                    anchor = api_values[key]
                    anchor_prov = api_prov[key]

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
                        "source_method": (
                            f"api-anchor:{anchor_prov['source_method']}"
                        ),
                        "matches_api_submission": True,
                    })

                    continue

                # Baseline lookup is performed only when needed.
                def get_baseline():
                    weekly_dt = (
                        target_dt - timedelta(days=7)
                    )

                    row, base_method = baseline_source(
                        connection,
                        building,
                        format_time(weekly_dt),
                        cutoff,
                    )

                    return (
                        float(row["demand_kw"]),
                        base_method,
                        int(row["cursor"]),
                    )

                latest_cursor = (
                    latest_info[building][1]
                    if building in latest_info
                    else None
                )

                if pred_idx is None:
                    fallback_kw, base_method, base_cursor = (
                        get_baseline()
                    )

                    pred_kw = round(fallback_kw, 2)
                    method = (
                        f"fallback-{base_method}-no-origin-row"
                    )

                    if latest_cursor is None:
                        latest_cursor = base_cursor

                elif only_seasonal:
                    raw_kw = seasonal_predictions[key]

                    if raw_kw is None:
                        raw_kw, _, base_cursor = get_baseline()

                        if latest_cursor is None:
                            latest_cursor = base_cursor

                    pred_kw = round(
                        max(0.0, min(100000.0, raw_kw)),
                        2,
                    )

                    method = "level-adj-7d-seasonal"

                else:
                    x_train = train_x[horizon]
                    y_train = train_y[horizon]

                    if len(x_train) >= MIN_TRAIN_ORIGINS:
                        raw_kw = _fit_predict_ridge(
                            x_train,
                            y_train,
                            prediction_features[key],
                            alpha=RIDGE_ALPHA,
                        )

                        pred_kw = round(
                            max(0.0, min(100000.0, raw_kw)),
                            2,
                        )

                        method = (
                            f"harmonic-ridge-nws(n={len(x_train)})"
                        )

                    else:
                        fallback_kw, base_method, base_cursor = (
                            get_baseline()
                        )

                        pred_kw = round(fallback_kw, 2)

                        method = (
                            f"fallback-{base_method}(n={len(x_train)})"
                        )

                        if latest_cursor is None:
                            latest_cursor = base_cursor

                # Preserve the original behavior of obtaining a cursor
                # from the baseline when the current data has none.
                if latest_cursor is None:
                    _, _, latest_cursor = get_baseline()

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

            # Release this building's training data before processing
            # the next building.
            del train_x
            del train_y

    # Sort into a predictable order: building, then increasing lead time.
    forecasts.sort(
        key=lambda item: (
            BUILDINGS.index(item["building_id"]),
            item["horizon_hours"],
        )
    )

    provenance.sort(
        key=lambda item: (
            BUILDINGS.index(item["building_id"]),
            item["horizon_hours"],
        )
    )

    payload = {
        "origin_time": format_time(round_.origin),
        "model_version": f"{MODEL_VERSION}-trajectory",
        "forecast_count": len(forecasts),
        "forecasts": forecasts,
    }

    expected = len(BUILDINGS) * len(horizons)

    if len(forecasts) != expected:
        raise RuntimeError(
            f"Expected {expected} dashboard forecasts, "
            f"got {len(forecasts)}"
        )

    for building in BUILDINGS:
        actual_horizons = {
            item["horizon_hours"]
            for item in forecasts
            if item["building_id"] == building
        }

        if actual_horizons != set(horizons):
            raise RuntimeError(
                f"Incomplete horizon set for {building}"
            )

    # Explicitly verify that every supplied API anchor is unchanged.
    for item in forecasts:
        key = (item["building_id"], item["horizon_hours"])

        if key in api_values:
            if item["demand_kw"] != api_values[key]:
                raise RuntimeError(
                    f"Dashboard/API mismatch at {key}"
                )

    return payload, provenance
