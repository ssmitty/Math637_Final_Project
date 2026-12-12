import csv
import os
from datetime import datetime, timedelta, UTC
from pathlib import Path

from energy_pipeline.forecasting import ForecastRound, parse_time
from energy_pipeline.harmonic_ridge_trajectory import (
    make_harmonic_ridge_trajectory
)

# 1. Configure database and output paths

DB_PATH = Path(os.getenv(
    "ENERGY_DB_PATH", "data/energy.sqlite3"
))

OUTPUT_PATH = Path(os.getenv(
    "ENERGY_FORECAST_PATH",
    str(DB_PATH.parent / "model_forecast.csv")
))

if not DB_PATH.is_file():
    raise SystemExit("Database not found.")

# 2. Determine the forecast round

as_of = os.getenv("ENERGY_FORECAST_AS_OF")
now = parse_time(as_of) if as_of else datetime.now(UTC)

origin = now.replace(
    minute=0, second=0, microsecond=0
) + timedelta(hours=1)

opens = origin - timedelta(minutes=15)

round_ = ForecastRound(
    origin=origin,
    opens=opens,
    deadline=origin,
    server_time=now,
    submission_open=opens <= now < origin
)

# 3. Generate hourly forecasts for all five buildings

payload, provenance = make_harmonic_ridge_trajectory(
    DB_PATH,
    round_
)

# 4. Export predictions to CSV

OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)

temp_path = OUTPUT_PATH.with_suffix(".tmp")

with temp_path.open("w", newline="") as file:
    writer = csv.DictWriter(file, fieldnames=[
        "building_id",
        "target_time_utc",
        "predicted_kw",
        "horizon_hours",
        "origin_time_utc"
    ])

    writer.writeheader()

    for forecast in payload["forecasts"]:
        writer.writerow({
            "building_id": forecast["building_id"],
            "target_time_utc": forecast["target_time"],
            "predicted_kw": forecast["demand_kw"],
            "horizon_hours": forecast["horizon_hours"],
            "origin_time_utc": payload["origin_time"]
        })

# Replace the previous CSV after writing is complete

temp_path.replace(OUTPUT_PATH)

print(f"Generated {len(payload['forecasts'])} forecasts.")
print(f"Saved to {OUTPUT_PATH}")