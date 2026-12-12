"""Offline evaluation uses paired targets and leaves source data unchanged."""

from datetime import UTC, datetime, timedelta
import hashlib
import json
from pathlib import Path

import pytest

from database.storage import connect, initialize
from energy_pipeline.backtest import accuracy_metrics, frozen_database, run_backtest
from energy_pipeline.forecasting import format_time
from energy_pipeline.history import BUILDINGS


def test_metrics_are_paired_and_have_expected_units() -> None:
    rows = [dict(building_id="classroom", horizon_hours=6, actual_kw=10.,
                 weekly_kw=12., **{"harmonic-ridge_kw": 9.}),
            dict(building_id="classroom", horizon_hours=6, actual_kw=20.,
                 weekly_kw=18., **{"harmonic-ridge_kw": 21.})]
    metrics = accuracy_metrics(rows)
    weekly = next(m for m in metrics if m["model"] == "weekly"
                  and m["building_id"] == "all")
    assert weekly["count"] == 2
    assert weekly["mae_kw"] == weekly["rmse_kw"] == 2.
    assert weekly["bias_kw"] == 0.


def test_backtest_is_offline_matches_exact_scorable_targets(tmp_path: Path) -> None:
    db = tmp_path / "source.sqlite3"
    initialize(db)
    origin = datetime(2026, 11, 20, 12, tzinfo=UTC)
    with connect(db) as connection:
        for cursor, timestamp in enumerate((origin - timedelta(hours=1),
                                            origin + timedelta(hours=6),
                                            origin + timedelta(hours=24)), 1):
            value = format_time(timestamp)
            connection.execute(
                "INSERT INTO observations (cursor, timestamp_utc, published_at_utc, "
                "ingested_at_utc, quality, normalized_json, scorable) "
                "VALUES (?, ?, ?, ?, 'good', '{}', ?)",
                (cursor, value, value, value, int(cursor != 3)),
            )
            connection.executemany("INSERT INTO demand_readings VALUES (?, ?, ?)",
                                   [(cursor, b, 100. + cursor) for b in BUILDINGS])
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    output = tmp_path / "report"
    result = run_backtest(db, start=origin, end=origin + timedelta(hours=1), output=output)
    assert result["origins"] == 1
    assert result["matched_targets"] == result["missing_or_unscorable_targets"] == 5
    assert result["expected_targets"] == 10
    assert result["weather_coverage"]["archives"] == 0
    assert json.loads((output / "summary.json").read_text()) == result
    assert before == hashlib.sha256(db.read_bytes()).hexdigest()
    with pytest.raises(FileExistsError):
        run_backtest(db, start=origin, end=origin + timedelta(hours=1), output=output)


def test_missing_database_is_not_created(tmp_path: Path) -> None:
    source = tmp_path / "missing.sqlite3"
    import sqlite3
    with pytest.raises(sqlite3.OperationalError):
        with frozen_database(source):
            pytest.fail("Missing source must fail")
    assert not source.exists()
