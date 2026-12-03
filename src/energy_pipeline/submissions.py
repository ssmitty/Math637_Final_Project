"""Dry-run first workflow with durable bundles and receipt reconciliation."""

from contextlib import contextmanager
from datetime import datetime, timedelta
import json
import logging
import os
from pathlib import Path
import time
import tempfile
from typing import Any, Callable, Iterator

from database.forecasts import accept_bundle, finish_attempt, load_bundle
from database.forecasts import pending_attempts, save_bundle, set_error, start_attempt
from database.storage import initialize
from energy_pipeline.api import ApiClient, ApiError, decode
from energy_pipeline.forecasting import ForecastRound, format_time, make_baseline
from energy_pipeline.forecasting import parse_time, validate_bundle, validate_receipt

LOGGER = logging.getLogger(__name__)
Predictor = Callable[
    [Path, ForecastRound], tuple[dict[str, Any], list[dict[str, Any]]]
]


@contextmanager
def submission_lock(database: Path) -> Iterator[None]:
    try:
        import fcntl
    except ImportError as error:
        raise ValueError("Forecast execution requires macOS or Linux") from error
    path = database.with_name(database.name + ".forecast.lock")
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("Another forecast process is already running") from error
        yield
    finally:
        os.close(descriptor)


def _save_file(path: Path, content: str) -> None:
    """Existing artifacts must match; never replace an immutable request."""
    if path.exists():
        if path.read_text() != content:
            raise ValueError(f"Saved forecast artifact conflicts with database: {path}")
        return
    descriptor, temporary = tempfile.mkstemp(prefix=".forecast-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            if path.read_text() != content:
                raise ValueError(f"Conflicting forecast artifact: {path}")
    finally:
        Path(temporary).unlink()


def write_artifacts(bundle: dict[str, Any], folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    origin = parse_time(bundle["origin_time_utc"]).strftime("%Y%m%dT%H%M%SZ")
    prefix = folder / (bundle["mode"] + "-" + origin)
    _save_file(Path(str(prefix) + ".request.json"), bundle["request_json"])
    if bundle["receipt_json"]:
        _save_file(Path(str(prefix) + ".receipt.json"), bundle["receipt_json"])


def reconcile(
    database: Path, client: ApiClient, bundle: dict[str, Any],
    *, server_now: Callable[[], datetime], folder: Path,
) -> bool:
    """Recover accepted bundles from the API, including after a lost response."""
    response = client.get("/v1/submissions", {"origin_time": bundle["origin_time_utc"]})
    submissions = decode(response).get("submissions")
    if not isinstance(submissions, list) or len(submissions) > 1:
        raise ValueError("Invalid per-round submission history")
    if submissions:
        receipt = submissions[0]
        try:
            validate_receipt(receipt, json.loads(bundle["request_json"]))
        except (ValueError, TypeError) as error:
            set_error(database, bundle["bundle_id"], str(error), "conflict")
            LOGGER.error("Round %s already has a different or invalid receipt",
                         bundle["origin_time_utc"])
            return True
        accept_bundle(database, bundle["bundle_id"], receipt)
        accepted = load_bundle(database, bundle["origin_time_utc"], "live")
        write_artifacts(accepted, folder)
        LOGGER.info("Recovered accepted round %s", bundle["origin_time_utc"])
        return True
    if server_now() >= parse_time(bundle["deadline_utc"]):
        set_error(
            database, bundle["bundle_id"], "Deadline passed without receipt", "expired"
        )
        return True
    return False


def run_forecast(
    database: Path, client: ApiClient, *, submit: bool = False,
    output: Path | None = None, clock: Callable[[], float] = time.monotonic,
    predictor: Predictor = make_baseline,
) -> dict[str, Any] | None:
    """Generate previews anywhere in a round; POST requires an explicit opt-in."""
    if not database.is_file():
        raise ValueError("Collect or import demand before forecasting")
    initialize(database)
    folder = output if output is not None else database.parent / "forecasts"
    with submission_lock(database):
        # Starting the elapsed clock before the request makes deadline checks
        # conservative when the status response takes time to arrive.
        reference = clock()
        round_ = ForecastRound.from_status(decode(client.get("/v1/status")))

        def server_now() -> datetime:
            return round_.server_time + timedelta(seconds=clock() - reference)

        if submit:
            for pending in pending_attempts(database):
                try:
                    reconcile(
                        database, client, pending,
                        server_now=server_now, folder=folder,
                    )
                except (ApiError, ValueError) as error:
                    LOGGER.error("Pending receipt recovery failed: %s", error)
            if not round_.submission_open:
                LOGGER.info("Submission window closed; no new live bundle created")
                return None
        mode = "live" if submit else "dry-run"
        origin = format_time(round_.origin)
        bundle = load_bundle(database, origin, mode)
        if bundle is None:
            payload, provenance = predictor(database, round_)
            validate_bundle(payload)
            if parse_time(payload["origin_time"]) != round_.origin:
                raise ValueError("Predictor returned the wrong forecast round")
            bundle = save_bundle(
                database, origin=origin, mode=mode,
                decision=format_time(round_.server_time),
                deadline=format_time(round_.deadline), payload=payload,
                provenance=provenance,
            )
        write_artifacts(bundle, folder)
        if not submit or bundle["state"] != "prepared":
            LOGGER.info("Round %s: mode=%s state=%s", origin, mode, bundle["state"])
            return bundle
        try:
            if reconcile(
                database, client, bundle, server_now=server_now, folder=folder
            ):
                return load_bundle(database, origin, mode)
        except (ApiError, ValueError) as error:
            set_error(database, bundle["bundle_id"], str(error))
            raise

        def before_send() -> None:
            cutoff = round_.deadline - timedelta(seconds=5)
            if not round_.opens <= server_now() < cutoff:
                raise ValueError("No safe submission time remains before the deadline")

        attempt = start_attempt(database, bundle["bundle_id"])
        status = None
        try:
            response = client.post_predictions(
                bundle["request_json"].encode("utf-8"), before_send=before_send,
            )
            status = response.status
            receipt = decode(response)
            validate_receipt(receipt, json.loads(bundle["request_json"]))
            accept_bundle(database, bundle["bundle_id"], receipt)
        except (ApiError, ValueError) as error:
            status = error.status if isinstance(error, ApiError) else status
            finish_attempt(database, attempt, status=status, error=str(error))
            set_error(database, bundle["bundle_id"], str(error))
            # A timeout or malformed response can still mean acceptance occurred.
            if reconcile(
                database, client, bundle, server_now=server_now, folder=folder
            ):
                return load_bundle(database, origin, mode)
            raise
        finish_attempt(database, attempt, status=response.status, error=None)
        accepted = load_bundle(database, origin, mode)
        write_artifacts(accepted, folder)
        LOGGER.info(
            "Accepted round %s; submission=%s", origin, accepted["submission_id"]
        )
        return accepted
