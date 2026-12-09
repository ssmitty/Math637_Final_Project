"""Persistence and point-in-time demand access for hourly forecasts."""

import json
from pathlib import Path
import sqlite3
from typing import Any

from database.storage import connect, utc_now


def baseline_source(
    connection: sqlite3.Connection, building: str, weekly_time: str, cutoff: str,
) -> tuple[sqlite3.Row, str]:
    query = (
        "SELECT d.demand_kw, o.cursor, o.timestamp_utc, o.published_at_utc "
        "FROM observations AS o JOIN demand_readings AS d ON d.cursor = o.cursor "
        "WHERE d.building_id = ? AND o.published_at_utc <= ? "
        "AND o.timestamp_utc <= ? AND o.scorable = 1 "
    )
    row = connection.execute(
        query + "AND o.timestamp_utc = ?", (building, cutoff, cutoff, weekly_time)
    ).fetchone()
    if row is not None:
        return row, "weekly"
    row = connection.execute(
        query + "ORDER BY o.timestamp_utc DESC LIMIT 1", (building, cutoff, cutoff)
    ).fetchone()
    if row is None:
        raise ValueError(f"No usable demand published by decision time for {building}")
    return row, "latest"


def load_bundle(database: Path, origin: str, mode: str) -> dict[str, Any] | None:
    with connect(database) as connection:
        row = connection.execute(
            "SELECT * FROM forecast_bundles WHERE origin_time_utc = ? AND mode = ?",
            (origin, mode),
        ).fetchone()
        return dict(row) if row else None


def save_bundle(
    database: Path, *, origin: str, mode: str, decision: str, deadline: str,
    payload: dict[str, Any], provenance: list[dict[str, Any]],
) -> dict[str, Any]:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    with connect(database) as connection:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            "SELECT * FROM forecast_bundles WHERE origin_time_utc = ? AND mode = ?",
            (origin, mode),
        ).fetchone()
        if existing:
            return dict(existing)
        result = connection.execute(
            "INSERT INTO forecast_bundles (origin_time_utc, mode, decision_time_utc, "
            "deadline_utc, model_version, request_json) VALUES (?, ?, ?, ?, ?, ?)",
            (origin, mode, decision, deadline, payload["model_version"], body),
        )
        bundle_id = result.lastrowid
        connection.executemany(
            "INSERT INTO forecast_values VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(bundle_id, p["building_id"], p["horizon_hours"], p["target_time"],
              p["demand_kw"], p["source_cursor"], p["source_method"])
             for p in provenance],
        )
        return dict(connection.execute(
            "SELECT * FROM forecast_bundles WHERE bundle_id = ?", (bundle_id,)
        ).fetchone())


def pending_attempts(database: Path) -> list[dict[str, Any]]:
    with connect(database) as connection:
        return [dict(row) for row in connection.execute(
            "SELECT b.* FROM forecast_bundles AS b WHERE b.mode = 'live' "
            "AND b.state = 'prepared' AND EXISTS (SELECT 1 FROM submission_attempts "
            "AS a WHERE a.bundle_id = b.bundle_id) ORDER BY b.origin_time_utc LIMIT 4"
        )]


def start_attempt(database: Path, bundle_id: int) -> int:
    with connect(database) as connection:
        result = connection.execute(
            "INSERT INTO submission_attempts (bundle_id, started_at_utc) VALUES (?, ?)",
            (bundle_id, utc_now()),
        )
        return result.lastrowid


def finish_attempt(
    database: Path, attempt_id: int, *, status: int | None, error: str | None,
) -> None:
    with connect(database) as connection:
        connection.execute(
            "UPDATE submission_attempts SET finished_at_utc = ?, http_status = ?, "
            "error = ? WHERE attempt_id = ?", (utc_now(), status, error, attempt_id),
        )


def set_error(
    database: Path, bundle_id: int, error: str, state: str = "prepared",
) -> None:
    with connect(database) as connection:
        connection.execute(
            "UPDATE forecast_bundles SET last_error = ?, state = ? "
            "WHERE bundle_id = ? AND state != 'accepted'", (error, state, bundle_id),
        )


def accept_bundle(database: Path, bundle_id: int, receipt: dict[str, Any]) -> None:
    with connect(database) as connection:
        connection.execute(
            "UPDATE forecast_bundles SET state = 'accepted', receipt_json = ?, "
            "submission_id = ?, submitted_at_utc = ?, last_error = NULL "
            "WHERE bundle_id = ? AND state != 'accepted'",
            (json.dumps(receipt, sort_keys=True, allow_nan=False),
             str(receipt["submission_id"]), receipt["submitted_at"], bundle_id),
        )


def point_in_time_observations(
    connection: sqlite3.Connection, cutoff: str,
) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
    """Return scorable observations and demand readings published at or before cutoff."""
    obs_rows = connection.execute(
        "SELECT cursor, timestamp_utc, temperature_c "
        "FROM observations "
        "WHERE published_at_utc <= ? AND timestamp_utc <= ? AND scorable = 1 "
        "ORDER BY timestamp_utc ASC",
        (cutoff, cutoff),
    ).fetchall()
    dem_rows = connection.execute(
        "SELECT d.building_id, o.timestamp_utc, d.demand_kw, o.cursor "
        "FROM observations AS o "
        "JOIN demand_readings AS d ON d.cursor = o.cursor "
        "WHERE o.published_at_utc <= ? AND o.timestamp_utc <= ? AND o.scorable = 1 "
        "ORDER BY o.timestamp_utc ASC",
        (cutoff, cutoff),
    ).fetchall()
    return obs_rows, dem_rows


def point_in_time_weather_forecasts(
    connection: sqlite3.Connection, cutoff: str,
) -> list[sqlite3.Row]:
    """Return NWS forecast periods received at or before cutoff."""
    return connection.execute(
        "SELECT p.valid_at_utc, p.temperature_c "
        "FROM weather_forecast_periods AS p "
        "JOIN weather_forecasts AS f ON f.forecast_id = p.forecast_id "
        "WHERE f.received_at_utc <= ? AND p.temperature_c IS NOT NULL "
        "ORDER BY p.valid_at_utc ASC, f.received_at_utc ASC, f.forecast_id ASC",
        (cutoff,),
    ).fetchall()
