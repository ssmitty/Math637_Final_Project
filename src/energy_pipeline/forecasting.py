"""Baseline predictions and strict validation of rounds, bundles, and receipts."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import math
from pathlib import Path
import re
from typing import Any

from database.forecasts import baseline_source
from database.storage import connect
from energy_pipeline.history import BUILDINGS


def parse_time(value: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Expected a timezone-aware timestamp")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("Timestamp must include a timezone")
    return result.astimezone(UTC)


def format_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


@dataclass(frozen=True)
class ForecastRound:
    origin: datetime
    opens: datetime
    deadline: datetime
    server_time: datetime
    submission_open: bool

    @classmethod
    def from_status(cls, payload: dict[str, Any]) -> "ForecastRound":
        try:
            fields = payload["forecast_round"]
            origin = parse_time(fields["origin_time"])
            opens = parse_time(fields["opens_at"])
            deadline = parse_time(fields["deadline"])
            server = parse_time(payload["server_time"])
            is_open = fields["submission_open"]
            if type(is_open) is not bool:
                raise ValueError("Invalid submission window flag")
            if origin.minute or origin.second or origin.microsecond:
                raise ValueError("Round origin must be a whole UTC hour")
            expected = server.replace(minute=0, second=0, microsecond=0)
            expected += timedelta(hours=1)
            if origin != expected:
                raise ValueError("Status did not return the next hourly round")
            if deadline != origin or opens != origin - timedelta(minutes=15):
                raise ValueError("Unexpected submission window")
            targets = fields["targets"]
            if len(targets) != 2:
                raise ValueError("Round must provide exactly two targets")
            seen = set()
            for target in targets:
                horizon = target["horizon_hours"]
                if (type(horizon) is not int or horizon not in (6, 24)
                        or horizon in seen):
                    raise ValueError("Invalid horizon in forecast round")
                expected_target = origin + timedelta(hours=horizon)
                if parse_time(target["target_time"]) != expected_target:
                    raise ValueError("Round target does not match origin and horizon")
                seen.add(horizon)
            if is_open != (opens <= server < deadline):
                raise ValueError("Server clock and submission window disagree")
            if fields.get("within_challenge_period") is False:
                raise ValueError("Round is outside the challenge period")
            return cls(origin, opens, deadline, server, is_open)
        except (KeyError, TypeError, AttributeError) as error:
            raise ValueError("Invalid API forecast round") from error


def prediction_pairs(
    predictions: Any, *, strict: bool = True,
) -> dict[tuple[str, int], float]:
    if not isinstance(predictions, list) or len(predictions) != 10:
        raise ValueError("Forecast bundle must contain exactly ten predictions")
    result = {}
    for prediction in predictions:
        required = {"building_id", "horizon_hours", "demand_kw"}
        if (not isinstance(prediction, dict) or not required <= set(prediction)
                or (strict and set(prediction) != required)):
            raise ValueError("Unexpected prediction fields")
        building, horizon = prediction["building_id"], prediction["horizon_hours"]
        value = prediction["demand_kw"]
        if (building not in BUILDINGS or type(horizon) is not int
                or horizon not in (6, 24)):
            raise ValueError("Invalid building or horizon")
        if (isinstance(value, bool) or not isinstance(value, (float, int))
                or not math.isfinite(value) or not 0 <= value <= 100000):
            raise ValueError("Forecast must be finite and between 0 and 100000 kW")
        pair = (building, horizon)
        if pair in result:
            raise ValueError("Duplicate prediction pair")
        result[pair] = value
    return result


def validate_bundle(payload: dict[str, Any]) -> None:
    if set(payload) != {"origin_time", "model_version", "predictions"}:
        raise ValueError("Unexpected forecast bundle fields")
    origin = parse_time(payload["origin_time"])
    if origin.minute or origin.second or origin.microsecond:
        raise ValueError("Forecast origin must be a whole UTC hour")
    if not isinstance(payload["model_version"], str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._ -]{0,63}", payload["model_version"]
    ):
        raise ValueError("Invalid model version")
    prediction_pairs(payload["predictions"])


def make_baseline(
    database: Path, round_: ForecastRound,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    predictions, provenance = [], []
    cutoff = format_time(round_.server_time)
    with connect(database) as connection:
        connection.execute("BEGIN")
        for building in BUILDINGS:
            for horizon in (6, 24):
                target = round_.origin + timedelta(hours=horizon)
                source, method = baseline_source(
                    connection, building,
                    format_time(target - timedelta(days=7)), cutoff,
                )
                prediction = {
                    "building_id": building, "horizon_hours": horizon,
                    "demand_kw": source["demand_kw"],
                }
                predictions.append(prediction)
                provenance.append({
                    **prediction, "target_time": format_time(target),
                    "source_cursor": source["cursor"], "source_method": method,
                })
    payload = {
        "origin_time": format_time(round_.origin),
        "model_version": "weekly-baseline-v1", "predictions": predictions,
    }
    validate_bundle(payload)
    return payload, provenance


def validate_receipt(receipt: dict[str, Any], payload: dict[str, Any]) -> None:
    try:
        identifier = receipt["submission_id"]
        if (isinstance(identifier, bool) or not isinstance(identifier, (str, int))
                or not identifier
                or parse_time(receipt["origin_time"])
                != parse_time(payload["origin_time"])
                or receipt["model_version"] != payload["model_version"]
                or prediction_pairs(receipt["predictions"], strict=False)
                != prediction_pairs(payload["predictions"])):
            raise ValueError("Receipt does not match the saved forecast bundle")
        if "immutable" in receipt and receipt["immutable"] is not True:
            raise ValueError("Receipt is not immutable")
        if parse_time(receipt["submitted_at"]) >= parse_time(payload["origin_time"]):
            raise ValueError("Receipt acceptance time is outside the submission window")
        if parse_time(receipt["submitted_at"]) < (
            parse_time(payload["origin_time"]) - timedelta(minutes=15)
        ):
            raise ValueError("Receipt acceptance precedes the submission window")
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError("Invalid submission receipt") from error
