"""Exercise real submission decisions against temporary databases and fake APIs."""

from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path

import pytest

from database.forecasts import load_bundle
from database.storage import connect, initialize, save_observation
from energy_pipeline.api import ApiError, Response
from energy_pipeline.forecasting import ForecastRound, format_time, make_baseline
from energy_pipeline.forecasting import parse_time, validate_bundle
from energy_pipeline.history import BUILDINGS, normalize
from energy_pipeline.submissions import run_forecast, submission_lock


def status(at: str = "2026-12-02T11:50:00Z") -> dict:
    now = parse_time(at)
    origin = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    return {
        "server_time": format_time(now),
        "forecast_round": {
            "origin_time": format_time(origin),
            "opens_at": format_time(origin - timedelta(minutes=15)),
            "deadline": format_time(origin),
            "submission_open": now.minute >= 45,
            "targets": [
                {"horizon_hours": h, "target_time": format_time(origin + timedelta(hours=h))}
                for h in (6, 24)
            ],
        },
    }


def response(payload: dict, code: int = 200) -> Response:
    return Response(code, {}, json.dumps(payload).encode())


def receipt_for(body: bytes, *, submitted: str = "2026-12-02T11:50:10Z") -> dict:
    payload = json.loads(body)
    return {
        **payload, "submission_id": "receipt-1", "submitted_at": submitted,
        "immutable": True, "duplicate": False,
        "predictions": list(reversed(payload["predictions"])),
    }


class Client:
    def __init__(self, *, at: str = "2026-12-02T11:50:00Z") -> None:
        self.status = status(at)
        self.posts: list[bytes] = []
        self.gets: list[str] = []
        self.receipt: dict | None = None
        self.fail_post = False
        self.accept_on_timeout = False
        self.bad_response = False
        self.before_lookup = lambda: None

    def get(self, path: str, params: dict | None = None) -> Response:
        self.gets.append(path)
        if path == "/v1/status":
            return response(self.status)
        assert path == "/v1/submissions"
        self.before_lookup()
        return response({"submissions": [self.receipt] if self.receipt else []})

    def post_predictions(self, body: bytes, *, before_send) -> Response:
        before_send()
        self.posts.append(body)
        receipt = receipt_for(body)
        if self.accept_on_timeout:
            self.receipt = receipt
        if self.fail_post:
            raise ApiError("Connection failed", retryable=True)
        self.receipt = receipt
        if self.bad_response:
            return Response(201, {}, b"invalid json")
        return response(receipt, 201)


@pytest.fixture
def database(tmp_path: Path) -> Path:
    path = tmp_path / "energy.sqlite3"
    initialize(path)
    sources = [
        (1, "2026-11-25T18:00:00Z", 100),
        (2, "2026-11-26T12:00:00Z", 200),
        (3, "2026-12-02T11:45:00Z", 300),
    ]
    with connect(path) as connection:
        for cursor, measured, base in sources:
            save_observation(connection, normalize({
                "cursor": cursor, "timestamp": measured, "published_at": measured,
                "quality": "live", "scorable": True, "weather": None,
                "demand_kw": {building: base + i for i, building in enumerate(BUILDINGS)},
            }))
    return path


def test_dry_run_never_posts_and_saves_ten_predictions(database: Path) -> None:
    client = Client()
    bundle = run_forecast(database, client)
    assert bundle["mode"] == "dry-run"
    assert client.posts == []
    assert client.gets == ["/v1/status"]
    payload = json.loads(bundle["request_json"])
    assert len(payload["predictions"]) == 10
    assert [p["demand_kw"] for p in payload["predictions"][:2]] == [100, 200]
    artifact = next((database.parent / "forecasts").glob("*.request.json"))
    assert artifact.read_bytes() == bundle["request_json"].encode()
    with connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM submission_attempts").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM forecast_values").fetchone()[0] == 10


def test_live_acceptance_is_saved_and_never_resubmitted(database: Path) -> None:
    client = Client()
    bundle = run_forecast(database, client, submit=True)
    assert bundle["state"] == "accepted"
    assert len(client.posts) == 1
    assert client.posts[0] == bundle["request_json"].encode()
    assert next((database.parent / "forecasts").glob("*.receipt.json")).is_file()
    run_forecast(database, client, submit=True)
    assert len(client.posts) == 1
    with connect(database) as connection:
        attempt = connection.execute("SELECT * FROM submission_attempts").fetchone()
        assert attempt["http_status"] == 201
        assert attempt["finished_at_utc"]


def test_closed_window_allows_preview_but_no_live_bundle(database: Path) -> None:
    client = Client(at="2026-12-02T11:20:00Z")
    assert run_forecast(database, client, submit=True) is None
    assert client.posts == []
    assert run_forecast(database, client)["mode"] == "dry-run"
    assert load_bundle(database, "2026-12-02T12:00:00.000Z", "live") is None


def test_late_published_weekly_values_cannot_leak_into_preview(database: Path) -> None:
    with connect(database) as connection:
        connection.execute(
            "UPDATE observations SET published_at_utc = ? WHERE cursor = ?",
            ("2026-12-02T11:51:00.000Z", 1),
        )
    client = Client()
    preview = run_forecast(database, client)
    assert json.loads(preview["request_json"])["predictions"][0]["demand_kw"] == 300
    client.status = status("2026-12-02T11:52:00Z")
    live = run_forecast(database, client, submit=True)
    assert json.loads(live["request_json"])["predictions"][0]["demand_kw"] == 100
    assert preview["bundle_id"] != live["bundle_id"]


def test_unscorable_weekly_value_uses_latest_available_source(database: Path) -> None:
    with connect(database) as connection:
        connection.execute("UPDATE observations SET scorable = 0 WHERE cursor = ?", (1,))
    bundle = run_forecast(database, Client())
    assert json.loads(bundle["request_json"])["predictions"][0]["demand_kw"] == 300
    with connect(database) as connection:
        row = connection.execute(
            "SELECT source_cursor, source_method FROM forecast_values "
            "WHERE building_id = ? AND horizon_hours = ?", ("classroom", 6)
        ).fetchone()
        assert tuple(row) == (3, "latest")


def test_no_usable_demand_fails_without_posting(database: Path) -> None:
    with connect(database) as connection:
        connection.execute("UPDATE observations SET scorable = 0")
    client = Client()
    with pytest.raises(ValueError, match="No usable demand"):
        run_forecast(database, client, submit=True)
    assert client.posts == []


def test_lost_response_is_reconciled_without_regenerating(database: Path) -> None:
    client = Client()
    client.fail_post = True
    client.accept_on_timeout = True
    bundle = run_forecast(database, client, submit=True)
    assert bundle["state"] == "accepted"
    assert len(client.posts) == 1
    assert bundle["request_json"].encode() == client.posts[0]


def test_ambiguous_old_round_recovers_after_deadline(database: Path) -> None:
    first = Client()
    first.fail_post = True
    with pytest.raises(ApiError):
        run_forecast(database, first, submit=True)
    second = Client(at="2026-12-02T12:05:00Z")
    second.receipt = receipt_for(first.posts[0])
    assert run_forecast(database, second, submit=True) is None
    saved = load_bundle(database, "2026-12-02T12:00:00.000Z", "live")
    assert saved["state"] == "accepted"
    assert second.posts == []


def test_unaccepted_old_round_expires_without_relabeling(database: Path) -> None:
    client = Client()
    client.fail_post = True
    with pytest.raises(ApiError):
        run_forecast(database, client, submit=True)
    client.status = status("2026-12-02T12:05:00Z")
    run_forecast(database, client, submit=True)
    saved = load_bundle(database, "2026-12-02T12:00:00.000Z", "live")
    assert saved["state"] == "expired"
    assert len(client.posts) == 1


def test_conflicting_remote_bundle_prevents_post(database: Path) -> None:
    client = Client()
    preview = run_forecast(database, client)
    client.receipt = receipt_for(preview["request_json"].encode())
    client.receipt["model_version"] = "other-team-model"
    bundle = run_forecast(database, client, submit=True)
    assert bundle["state"] == "conflict"
    assert client.posts == []


def test_malformed_success_response_is_recovered_from_history(database: Path) -> None:
    client = Client()
    client.bad_response = True
    assert run_forecast(database, client, submit=True)["state"] == "accepted"


def test_repeated_failure_reuses_exact_bundle(database: Path) -> None:
    client = Client()
    client.fail_post = True
    for _ in range(2):
        with pytest.raises(ApiError):
            run_forecast(database, client, submit=True)
    assert len(client.posts) == 2
    assert client.posts[0] == client.posts[1]


def test_deadline_guard_runs_after_history_lookup(database: Path) -> None:
    client = Client()
    seconds = 0

    def advance() -> None:
        nonlocal seconds
        seconds = 599

    client.before_lookup = advance
    with pytest.raises(ValueError, match="safe submission time"):
        run_forecast(database, client, submit=True, clock=lambda: seconds)
    assert client.posts == []


def test_concurrent_job_is_rejected(database: Path) -> None:
    with submission_lock(database):
        with pytest.raises(ValueError, match="already running"):
            run_forecast(database, Client())


@pytest.mark.parametrize("change", ["target", "flag", "origin"])
def test_invalid_status_stops_forecasting(database: Path, change: str) -> None:
    client = Client()
    fields = client.status["forecast_round"]
    if change == "target":
        fields["targets"][0]["target_time"] = "2026-12-02T17:00:00Z"
    elif change == "flag":
        fields["submission_open"] = False
    else:
        fields["origin_time"] = "2026-12-02T12:01:00Z"
    with pytest.raises(ValueError):
        run_forecast(database, client)
    assert client.posts == []


@pytest.mark.parametrize("value", [-1, 100001, float("nan"), float("inf"), True])
def test_invalid_forecasts_are_rejected(database: Path, value: object) -> None:
    payload, _ = make_baseline(database, ForecastRound.from_status(status()))
    payload["predictions"][0]["demand_kw"] = value
    with pytest.raises(ValueError):
        validate_bundle(payload)


def test_missing_and_duplicate_pairs_are_rejected(database: Path) -> None:
    payload, _ = make_baseline(database, ForecastRound.from_status(status()))
    missing = deepcopy(payload)
    missing["predictions"].pop()
    with pytest.raises(ValueError):
        validate_bundle(missing)
    payload["predictions"][0] = payload["predictions"][1]
    with pytest.raises(ValueError, match="Duplicate"):
        validate_bundle(payload)


def test_matching_remote_receipt_is_reused_without_post(database: Path) -> None:
    client = Client()
    preview = run_forecast(database, client)
    client.receipt = receipt_for(preview["request_json"].encode())
    for prediction in client.receipt["predictions"]:
        prediction["target_time"] = "extra receipt metadata"
    assert run_forecast(database, client, submit=True)["state"] == "accepted"
    assert client.posts == []


def test_malformed_history_prevents_post(database: Path) -> None:
    class BadHistory(Client):
        def get(self, path: str, params: dict | None = None) -> Response:
            if path == "/v1/submissions":
                return response({"unexpected": []})
            return super().get(path, params)

    client = BadHistory()
    with pytest.raises(ValueError, match="submission history"):
        run_forecast(database, client, submit=True)
    assert client.posts == []


def test_atomic_artifacts_leave_no_partial_temp_files(database: Path) -> None:
    run_forecast(database, Client())
    assert not list((database.parent / "forecasts").glob(".forecast-*"))
    artifact = next((database.parent / "forecasts").glob("*.request.json"))
    artifact.write_text("changed externally")
    with pytest.raises(ValueError, match="conflicts"):
        run_forecast(database, Client())
