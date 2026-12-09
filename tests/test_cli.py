"""Exercise the installed application independently of the source directory."""

import os
from pathlib import Path
import subprocess
import sys


def test_installed_command_can_initialize_and_inspect(tmp_path: Path) -> None:
    for command in ("init", "status"):
        result = subprocess.run(
            [sys.executable, "-m", "energy_pipeline.cli", command],
            cwd=tmp_path, capture_output=True, text=True,
        )
        assert result.returncode == 0, result.stderr
    assert (tmp_path / "data/energy.sqlite3").exists()
    assert "api_cursor: 0" in result.stderr


def test_missing_key_fails_without_creating_database(tmp_path: Path) -> None:
    environment = dict(os.environ)
    environment.pop("ENERGY_API_KEY", None)
    result = subprocess.run(
        [sys.executable, "-m", "energy_pipeline.cli", "collect"],
        cwd=tmp_path, env=environment, capture_output=True, text=True,
    )
    assert result.returncode == 1
    assert "Set ENERGY_API_KEY" in result.stderr
    assert not (tmp_path / "data").exists()


def test_forecast_requires_key_without_creating_database(tmp_path: Path) -> None:
    environment = dict(os.environ)
    environment.pop("ENERGY_API_KEY", None)
    result = subprocess.run(
        [sys.executable, "-m", "energy_pipeline.cli", "forecast"],
        cwd=tmp_path, env=environment, capture_output=True, text=True,
    )
    assert result.returncode == 1
    assert "Set ENERGY_API_KEY" in result.stderr
    assert not (tmp_path / "data").exists()


def test_forecast_model_selection_preserves_weekly_default(monkeypatch, tmp_path: Path) -> None:
    from energy_pipeline import cli
    from energy_pipeline.forecasting import make_baseline
    from energy_pipeline.harmonic_ridge import make_harmonic_ridge_forecast

    selected = []
    monkeypatch.setenv("ENERGY_API_KEY", "test-only")
    monkeypatch.setattr(cli, "run_forecast", lambda *args, **kwargs: selected.append(kwargs))
    for options in ([], ["--model", "harmonic-ridge"]):
        monkeypatch.setattr(sys, "argv", ["energy-pipeline", "--database",
                                        str(tmp_path / "test.sqlite3"), "forecast", *options])
        assert cli.main() == 0
    assert selected[0]["predictor"] is make_baseline
    assert selected[1]["predictor"] is make_harmonic_ridge_forecast
    assert all(option["submit"] is False for option in selected)
