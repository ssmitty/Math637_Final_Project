"""Tests for the pure-Python Harmonic Ridge forecaster and 168h trajectory."""

from datetime import UTC, datetime, timedelta
import math
from pathlib import Path

from database.storage import connect, initialize
from energy_pipeline.forecasting import ForecastRound, format_time, validate_bundle
from energy_pipeline.harmonic_ridge import (
    MODEL_VERSION,
    make_harmonic_ridge_forecast,
)
from energy_pipeline.harmonic_ridge_trajectory import make_harmonic_ridge_trajectory
from energy_pipeline.history import BUILDINGS


def _seed_history(db_path: Path, hours: int = 240) -> datetime:
    """Populate 15-minute synthetic demand + weather history and return final origin."""
    initialize(db_path)
    start = datetime(2026, 11, 20, 0, 0, tzinfo=UTC)
    steps = hours * 4
    with connect(db_path) as conn:
        conn.execute("BEGIN")
        for i in range(steps + 1):
            ts = start + timedelta(minutes=15 * i)
            ts_str = format_time(ts)
            hour = ts.hour + ts.minute / 60.0
            temp_c = 12.0 + 5.0 * math.sin(2.0 * math.pi * hour / 24.0)
            conn.execute(
                "INSERT INTO observations "
                "(cursor, timestamp_utc, published_at_utc, ingested_at_utc, temperature_c, quality, normalized_json, scorable) "
                "VALUES (?, ?, ?, ?, ?, 'good', '{}', 1)",
                (i + 1, ts_str, ts_str, ts_str, temp_c),
            )
            for idx, bldg in enumerate(BUILDINGS):
                base = 100.0 + 30.0 * idx
                daily = 25.0 * math.sin(2.0 * math.pi * hour / 24.0)
                demand = round(base + daily + 0.5 * (i % 7), 2)
                conn.execute(
                    "INSERT INTO demand_readings (cursor, building_id, demand_kw) "
                    "VALUES (?, ?, ?)",
                    (i + 1, bldg, demand),
                )
    return start + timedelta(minutes=15 * steps)


def test_harmonic_ridge_bundle_and_no_future_leakage(tmp_path: Path) -> None:
    db_path = tmp_path / "test.sqlite3"
    origin = _seed_history(db_path, hours=240)
    server_time = origin - timedelta(minutes=5)
    round_ = ForecastRound(
        origin=origin,
        opens=origin - timedelta(minutes=15),
        deadline=origin,
        server_time=server_time,
        submission_open=True,
    )

    payload_before, prov_before = make_harmonic_ridge_forecast(db_path, round_)
    validate_bundle(payload_before)
    assert payload_before["model_version"] == MODEL_VERSION
    assert len(payload_before["predictions"]) == 10

    methods = {p["building_id"]: p["source_method"] for p in prov_before}
    assert methods["classroom"] == "level-adj-7d-seasonal"
    assert methods["laboratory"].startswith("harmonic-ridge-nws(n=")

    future_ts = format_time(origin + timedelta(hours=6))
    with connect(db_path) as conn:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO observations "
            "(cursor, timestamp_utc, published_at_utc, ingested_at_utc, temperature_c, quality, normalized_json, scorable) "
            "VALUES (?, ?, ?, ?, ?, 'good', '{}', 1)",
            (999999, future_ts, future_ts, future_ts, 45.0),
        )
        for bldg in BUILDINGS:
            conn.execute(
                "INSERT INTO demand_readings (cursor, building_id, demand_kw) "
                "VALUES (?, ?, ?)",
                (999999, bldg, 9999.0),
            )

    payload_after, _ = make_harmonic_ridge_forecast(db_path, round_)
    assert payload_after == payload_before


def test_trajectory_840_anchors_to_api_bundle(tmp_path: Path) -> None:
    db_path = tmp_path / "traj.sqlite3"
    origin = _seed_history(db_path, hours=240)
    round_ = ForecastRound(
        origin=origin,
        opens=origin - timedelta(minutes=15),
        deadline=origin,
        server_time=origin - timedelta(minutes=5),
        submission_open=True,
    )

    api_payload, _ = make_harmonic_ridge_forecast(db_path, round_)
    traj_payload, _ = make_harmonic_ridge_trajectory(db_path, round_)

    assert traj_payload["forecast_count"] == 840
    assert len(traj_payload["forecasts"]) == 840

    api_map = {
        (p["building_id"], p["horizon_hours"]): p["demand_kw"]
        for p in api_payload["predictions"]
    }
    for row in traj_payload["forecasts"]:
        if row["horizon_hours"] in (6, 24):
            assert row["demand_kw"] == api_map[(row["building_id"], row["horizon_hours"])]


def test_harmonic_ridge_sparse_history_fallback(tmp_path: Path) -> None:
    db_path = tmp_path / "sparse.sqlite3"
    origin = _seed_history(db_path, hours=12)
    round_ = ForecastRound(
        origin=origin,
        opens=origin - timedelta(minutes=15),
        deadline=origin,
        server_time=origin - timedelta(minutes=5),
        submission_open=True,
    )

    payload, provenance = make_harmonic_ridge_forecast(db_path, round_)
    validate_bundle(payload)
    lab_methods = [
        p["source_method"] for p in provenance if p["building_id"] == "laboratory"
    ]
    assert all(m.startswith("fallback-") for m in lab_methods)


def test_seasonal_anchors_use_target_not_latest_reading() -> None:
    from energy_pipeline.harmonic_ridge import _build_feature_row

    start = datetime(2026, 11, 1, tzinfo=UTC)
    origin = start + timedelta(days=10, hours=12)
    for delay in (15, 30, 60):
        latest = origin - timedelta(minutes=delay)
        idx = int((latest - start).total_seconds() / 900)
        y = [float(i) for i in range(idx + 1)]
        for horizon in (6, 24, 168):
            row, seasonal = _build_feature_row(
                idx, int(origin.timestamp()), horizon, y, [0.] * len(y),
                [10.] * len(y), [], [], grid_start_ep=int(start.timestamp()),
            )
            expected = int((origin + timedelta(hours=horizon, days=-7)
                            - start).total_seconds() / 900)
            expected_value = float(expected) if expected <= idx else None
            target = origin + timedelta(hours=horizon)
            days_back = math.ceil((target - latest).total_seconds() / 86400)
            daily_idx = int((target - timedelta(days=days_back) - start).total_seconds() / 900)
            assert row[-7] == float(daily_idx)
            assert row[-6] == expected_value
            assert seasonal == expected_value


def test_late_published_demand_and_weather_cannot_change_prediction(tmp_path: Path) -> None:
    db = tmp_path / "late.sqlite3"
    origin = _seed_history(db, hours=96)
    cutoff = origin - timedelta(minutes=10)
    round_ = ForecastRound(origin, origin - timedelta(minutes=15), origin, cutoff, True)
    # A timestamp before the cutoff does not make a late publication usable.
    with connect(db) as connection:
        connection.execute(
            "UPDATE observations SET published_at_utc = ? WHERE cursor = ?",
            (format_time(origin + timedelta(hours=1)), 96 * 4 - 1),
        )
    before, _ = make_harmonic_ridge_forecast(db, round_)
    with connect(db) as connection:
        connection.execute("UPDATE demand_readings SET demand_kw = 99999 WHERE cursor = ?",
                           (96 * 4 - 1,))
        connection.execute(
            "INSERT INTO weather_forecasts VALUES (?, ?, ?, ?, ?, ?)",
            ("future", format_time(origin), format_time(origin), "nws",
             format_time(origin), b"{}"),
        )
        connection.execute("INSERT INTO weather_forecast_periods VALUES (?, ?, ?)",
                           ("future", format_time(origin + timedelta(hours=6)), 99.))
    after, _ = make_harmonic_ridge_forecast(db, round_)
    assert after == before


def test_compact_cached_features_match_fresh_forecast(tmp_path: Path) -> None:
    db = tmp_path / "cache.sqlite3"
    origin = _seed_history(db, hours=96)
    round_ = ForecastRound(origin, origin - timedelta(minutes=15), origin,
                           origin - timedelta(minutes=10), True)
    cache = {}
    expected, _ = make_harmonic_ridge_forecast(db, round_)
    cached, _ = make_harmonic_ridge_forecast(db, round_, feature_cache=cache)
    assert cached == expected
    assert cache
    # Cache storage grows by fixed-size feature rows, not copies of all history.
    assert all(len(features) <= 8 for features in cache.values())
    assert all(len(row) == 43 for features in cache.values() for row in features.values())
    repeated, _ = make_harmonic_ridge_forecast(db, round_, feature_cache=cache)
    assert repeated == expected
