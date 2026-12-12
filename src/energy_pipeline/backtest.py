"""Offline rolling-origin evaluation on an isolated SQLite snapshot; no API calls."""

from contextlib import closing, contextmanager
import csv
from datetime import datetime, timedelta
import hashlib
import json
import logging
import math
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
from typing import Any, Iterator

from database.storage import connect
from energy_pipeline.forecasting import ForecastRound, format_time, make_baseline
from energy_pipeline.forecasting import parse_time, prediction_pairs
from energy_pipeline.harmonic_ridge import FeatureCache, make_harmonic_ridge_forecast
from energy_pipeline.history import BUILDINGS

LOGGER = logging.getLogger(__name__)


@contextmanager
def frozen_database(source: Path) -> Iterator[Path]:
    """Read the source without creating it; back up consistently into a new file."""
    with TemporaryDirectory(prefix="energy-backtest-") as folder:
        destination = Path(folder) / "snapshot.sqlite3"
        with closing(sqlite3.connect(
            source.resolve().as_uri() + "?mode=ro", uri=True, timeout=30,
        )) as original, connect(destination) as snapshot:
            original.execute("PRAGMA foreign_keys = ON")
            original.backup(snapshot)
        yield destination


def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    with path.open("x", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def accuracy_metrics(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Paired errors, grouped by model, building, and horizon; also pooled totals."""
    result = []
    for building in (*BUILDINGS, "all"):
        for horizon in (6, 24):
            eligible = [r for r in rows if r["horizon_hours"] == horizon
                        and (building == "all" or r["building_id"] == building)]
            if not eligible:
                continue
            for model in ("weekly", "harmonic-ridge"):
                errors = [r[model + "_kw"] - r["actual_kw"] for r in eligible]
                result.append({
                    "model": model, "building_id": building,
                    "horizon_hours": horizon, "count": len(errors),
                    "mae_kw": sum(abs(e) for e in errors) / len(errors),
                    "rmse_kw": math.sqrt(sum(e * e for e in errors) / len(errors)),
                    "bias_kw": sum(errors) / len(errors),
                })
    return result


def run_backtest(
    database: Path, *, start: datetime, end: datetime, output: Path,
    step_hours: int = 1, decision_minutes: int = 10,
) -> dict[str, Any]:
    """Compare both models at origins in [start, end), refitting at each cutoff.

    Only inputs published by origin minus decision_minutes are visible. Training
    labels must also have been published by that cutoff. Actuals are matched to
    exact building/target timestamps, and only scorable targets are evaluated.
    """
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("Backtest timestamps must include a timezone")
    start, end = parse_time(format_time(start)), parse_time(format_time(end))
    if start >= end or any(t.minute or t.second or t.microsecond for t in (start, end)):
        raise ValueError("Use whole-hour start < end (end is exclusive)")
    if step_hours < 1 or not 1 <= decision_minutes <= 15:
        raise ValueError("Step must be positive and decision lead must be 1..15 minutes")
    # Reserve a new output directory; never overwrite a previous evaluation.
    output.mkdir(parents=True, exist_ok=False)
    rows: list[dict[str, Any]] = []
    skipped = 0
    origins = 0
    feature_cache: FeatureCache = {}
    began = time.monotonic()
    with frozen_database(database) as snapshot:
        with snapshot.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        with connect(snapshot) as connection:
            actual = {
                (row["building_id"], row["timestamp_utc"]): row["demand_kw"]
                for row in connection.execute(
                    "SELECT building_id, timestamp_utc, demand_kw "
                    "FROM training_observations WHERE scorable = 1"
                )
            }
            coverage = dict(connection.execute(
                "SELECT count(*) AS timestamps, min(timestamp_utc) AS first_timestamp, "
                "max(timestamp_utc) AS latest_timestamp FROM observations"
            ).fetchone())
            weather = dict(connection.execute(
                "SELECT count(*) AS archives, min(received_at_utc) AS first_receipt, "
                "max(received_at_utc) AS latest_receipt FROM weather_forecasts"
            ).fetchone())
        origin = start
        while origin < end:
            cutoff = origin - timedelta(minutes=decision_minutes)
            round_ = ForecastRound(
                origin, origin - timedelta(minutes=15), origin, cutoff, True,
            )
            weekly, _ = make_baseline(snapshot, round_)
            model, provenance = make_harmonic_ridge_forecast(
                snapshot, round_, feature_cache=feature_cache,
            )
            baseline_values = prediction_pairs(weekly["predictions"])
            model_values = prediction_pairs(model["predictions"])
            methods = {(p["building_id"], p["horizon_hours"]): p["source_method"]
                       for p in provenance}
            for (building, horizon), value in model_values.items():
                target = format_time(origin + timedelta(hours=horizon))
                observed = actual.get((building, target))
                if observed is None:
                    skipped += 1
                    continue
                rows.append({
                    "origin_time_utc": format_time(origin),
                    "decision_time_utc": format_time(cutoff),
                    "building_id": building, "horizon_hours": horizon,
                    "target_time_utc": target, "actual_kw": observed,
                    "weekly_kw": baseline_values[(building, horizon)],
                    "harmonic-ridge_kw": value,
                    "source_method": methods[(building, horizon)],
                })
            origins += 1
            LOGGER.info("Backtested round %s (%s matched targets so far)",
                        format_time(origin), len(rows))
            origin += timedelta(hours=step_hours)
        if not rows:
            raise ValueError("No scorable targets matched the requested evaluation period")
        metrics = accuracy_metrics(rows)
        summary = {
            "start_inclusive": format_time(start), "end_exclusive": format_time(end),
            "step_hours": step_hours, "decision_minutes_before_origin": decision_minutes,
            "origins": origins, "expected_targets": origins * 10,
            "matched_targets": len(rows), "missing_or_unscorable_targets": skipped,
            "snapshot_sha256": digest, "data_coverage": coverage,
            "weather_coverage": weather, "model_version": model["model_version"],
            "elapsed_seconds": round(time.monotonic() - began, 3),
            "metrics": metrics,
        }
        _write_csv(output / "predictions.csv", rows)
        _write_csv(output / "metrics.csv", metrics)
        with (output / "summary.json").open("x") as stream:
            json.dump(summary, stream, indent=2, allow_nan=False)
            stream.write("\n")
    return summary
