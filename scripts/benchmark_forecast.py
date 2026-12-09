"""Measure one local forecast on a private database snapshot; never submit it."""

import argparse
from datetime import timedelta
import json
from pathlib import Path
import resource
import sys
import time

from energy_pipeline.forecasting import ForecastRound, parse_time
from energy_pipeline.harmonic_ridge import make_harmonic_ridge_forecast


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--origin", required=True)
    parser.add_argument("--decision-minutes", type=int, default=10)
    args = parser.parse_args()
    if not args.database.is_file():
        parser.error("Use an existing private snapshot")
    origin = parse_time(args.origin)
    round_ = ForecastRound(origin, origin - timedelta(minutes=15), origin,
                           origin - timedelta(minutes=args.decision_minutes), True)
    start = time.monotonic()
    payload, _ = make_harmonic_ridge_forecast(args.database, round_)
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    peak_bytes = peak if sys.platform == "darwin" else peak * 1024
    print(json.dumps({
        "model_version": payload["model_version"], "predictions": len(payload["predictions"]),
        "elapsed_seconds": round(time.monotonic() - start, 3),
        "peak_process_mib": round(peak_bytes / 1024 ** 2, 3),
        "origin": args.origin, "decision_minutes": args.decision_minutes,
        "python": sys.version.split()[0], "platform": sys.platform,
    }))


if __name__ == "__main__":
    main()
