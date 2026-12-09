"""Commands for energy data storage, collection, and forecast submission."""

import argparse
import logging
import os
from pathlib import Path
import sqlite3

from database.collection import collection_summary
from database.storage import connect, initialize, summary
from energy_pipeline.api import ApiClient, ApiError
from energy_pipeline.collector import run_collection
from energy_pipeline.backtest import run_backtest
from energy_pipeline.forecasting import make_baseline, parse_time
from energy_pipeline.harmonic_ridge import make_harmonic_ridge_forecast
from energy_pipeline.history import import_history
from energy_pipeline.submissions import run_forecast

LOGGER = logging.getLogger(__name__)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database", type=Path, default=Path("data/energy.sqlite3"),
        help="Database path (default: data/energy.sqlite3 relative to current folder)",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Create database and apply pending migrations")
    importer = commands.add_parser(
        "import-history", help="Import historical CSV or JSON"
    )
    importer.add_argument("source", type=Path)
    commands.add_parser("status", help="Show stored coverage and record counts")
    collector = commands.add_parser("collect", help="Collect demand and weather data")
    collector.add_argument("--loop", action="store_true", help="Poll until stopped")
    collector.add_argument("--interval", type=float, default=900,
                           help="Seconds between cycles (default: 900; minimum: 60)")
    collector.add_argument("--max-pages", type=int, default=100,
                           help="Maximum demand pages per cycle (default: 100)")
    forecast = commands.add_parser("forecast", help="Prepare a forecast bundle")
    forecast.add_argument("--model", choices=("weekly", "harmonic-ridge"),
                          default="weekly", help="Predictor (default: weekly)")
    forecast.add_argument("--submit", action="store_true",
                          help="Post a real bundle; default is dry-run only")
    forecast.add_argument("--output", type=Path,
                          help="Artifact folder; defaults to forecasts beside database")
    backtest = commands.add_parser(
        "backtest", help="Compare models offline; no API key needed"
    )
    backtest.add_argument("--start", required=True, help="First origin, timezone-aware")
    backtest.add_argument("--end", required=True, help="Exclusive last origin")
    backtest.add_argument("--step-hours", type=int, default=1)
    backtest.add_argument("--decision-minutes", type=int, default=10)
    backtest.add_argument("--output", required=True, type=Path,
                          help="New directory for predictions, metrics, and metadata")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        if args.command == "init":
            initialize(args.database)
            LOGGER.info("Database ready: %s", args.database.resolve())
        elif args.command == "import-history":
            result = import_history(args.source, args.database)
            LOGGER.info(
                "Imported %s timestamps; %s new, %s already stored",
                result.timestamps, result.inserted, result.duplicates,
            )
        elif args.command == "collect":
            client = ApiClient(os.environ.get("ENERGY_API_KEY", ""))
            run_collection(
                args.database, client, loop=args.loop,
                interval=args.interval, max_pages=args.max_pages,
            )
        elif args.command == "forecast":
            client = ApiClient(os.environ.get("ENERGY_API_KEY", ""))
            run_forecast(
                args.database,
                client,
                submit=args.submit,
                output=args.output,
                predictor=(make_harmonic_ridge_forecast
                           if args.model == "harmonic-ridge" else make_baseline),
            )
        elif args.command == "backtest":
            result = run_backtest(
                args.database, start=parse_time(args.start), end=parse_time(args.end),
                step_hours=args.step_hours, decision_minutes=args.decision_minutes,
                output=args.output,
            )
            LOGGER.info("Compared %s targets across %s rounds; results: %s",
                        result["matched_targets"], result["origins"], args.output)
        else:
            result = summary(args.database)
            with connect(args.database) as connection:
                result.update(collection_summary(connection))
            for key, value in result.items():
                LOGGER.info("%s: %s", key, value)
    except (OSError, ValueError, sqlite3.Error, ApiError) as error:
        LOGGER.error("%s", error)
        return 1
    except KeyboardInterrupt:
        LOGGER.info("Collection stopped; saved pages will resume next time")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
