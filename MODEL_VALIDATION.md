# Harmonic ridge validation

Jules’s harmonic ridge and seasonal classroom model is integrated as
`harmonic-ridge-nws-v2`. Seasonal anchors now use exact target timestamps.
Historical snapshots are processed one at a time; the reusable cache stores
only compact feature vectors. No new runtime dependencies or schema changes
are required.

## Accuracy on the collected synthetic data

Hourly UTC origins: November 24 through December 7, 2026 (two separate weeks).
Each forecast is prepared ten minutes before its origin, matching the first
scheduled run at minute 50. Both predictors see the same publication cutoff.
The ridge model is refit at each origin. Historical training features use their
own earlier submission cutoffs, including weather receipt times; training labels
must have been published by the current training cutoff.

Of 3,360 possible building/horizon targets, 3,310 were scorable and available.
The other 50 were excluded from both models. MAE is mean absolute error;
RMSE is root mean squared error. Both are in kW; lower is better.

| Horizon | Matched targets | Weekly MAE | Model MAE | Weekly RMSE | Model RMSE | RMSE reduction |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 6 hours | 1,655 | 25.86 | 16.18 | 33.46 | 21.95 | 34.4% |
| 24 hours | 1,655 | 24.73 | 21.07 | 31.74 | 28.97 | 8.7% |

| Building | Horizon | Weekly RMSE | Model RMSE |
| --- | --- | ---: | ---: |
| classroom | 6 hours | 29.85 | 30.85 |
| classroom | 24 hours | 27.64 | 32.98 |
| residence | 6 hours | 46.74 | 24.41 |
| residence | 24 hours | 45.08 | 39.95 |
| laboratory | 6 hours | 17.89 | 12.30 |
| laboratory | 24 hours | 17.73 | 13.26 |
| recreation | 6 hours | 36.55 | 20.71 |
| recreation | 24 hours | 34.20 | 27.93 |
| library | 6 hours | 29.41 | 16.79 |
| library | 24 hours | 27.50 | 23.58 |

The classroom seasonal component is worse than weekly persistence at both
horizons in the combined results. The other four buildings improve at both
horizons. Aggregate RMSE also improves in each week separately. This supports
further preview testing, not a guarantee of future or official scoreboard
performance. The two windows are historical rolling backtests, not an untouched
future test set; no parameters were tuned against these results.

## Memory and runtime

Fresh processes on macOS, Python 3.13.1, same 3,481-timestamp private snapshot,
origin `2026-12-03T03:00:00Z`, decision ten minutes earlier:

| Version | Peak process memory | Forecast runtime |
| --- | ---: | ---: |
| v1 | 460.1 MiB | 21.7 seconds |
| v2 | 60.6 MiB | 20.6 seconds |

Peak memory fell about 87%. These are single local runs, with other tests
running concurrently; runtime is approximate and does not establish VM speed.
The full 168-hour dashboard trajectory is a separate workload and was not
benchmarked at production scale.

## Reproduce the accuracy comparison

Install the project, then use a populated local database or a private server
snapshot. This command needs no API key, makes no network requests, creates its
own temporary consistent database copy, and leaves the source unchanged:

```bash
.venv/bin/python -m pip install '.[dev]'
.venv/bin/energy-pipeline --database data/energy.sqlite3 backtest \
  --start 2026-12-01T00:00:00Z --end 2026-12-08T00:00:00Z \
  --output data/validation/my-december-run
```

Run November 24–30 with `--start 2026-11-24T00:00:00Z` and
`--end 2026-12-01T00:00:00Z`, using a different output directory.
End times are exclusive. Origins are hourly by default. `--step-hours 6` gives
a smaller sample; `--decision-minutes` accepts 1–15 (default 10).

The output directory must be new. It contains:

- `predictions.csv`: paired forecasts, actual demand, exact target/cutoff times, and model methods.
- `metrics.csv`: MAE, RMSE, bias, and matched counts by building/horizon and pooled by horizon.
- `summary.json`: coverage, exclusions, model version, snapshot hash, and metrics.

Missing or unscorable targets are counted explicitly. Forecast failures stop
evaluation instead of silently dropping difficult rounds. Local database files
and detailed runtime outputs stay outside Git.

## Choose a predictor

```bash
# Requires the existing ENERGY_API_KEY; neither command submits predictions.
.venv/bin/energy-pipeline forecast --model weekly
.venv/bin/energy-pipeline forecast --model harmonic-ridge
```

Weekly remains the default. The model refits when a new round is prepared;
already saved bundles are reused unchanged. Switching `--model` cannot replace
an existing bundle for the same origin and mode: use a new round or a separate
preview database. `--submit` is still required for real posting. No server
service or live submission setting was changed by this integration.

## Evidence provenance

Snapshot: 4,060 timestamps from `2026-10-27T20:15:00Z` through
`2026-12-09T03:15:00Z`; 227 archived weather forecasts. Snapshot SHA-256:
```text
d8e8210c6a78827db0427b7e989359df812c5586d602fc66003b3ac5c5ad0bc3
```

Individual predictions and original JSON summaries are retained locally under
`data/validation/harmonic-v2-week-nov24-30/` and
`data/validation/harmonic-v2-week-dec1-7/`.

Automated tests cover exact seasonal targets despite delayed readings,
late-published demand/weather, compact-cache equivalence, trajectory anchors,
paired scoring, exclusion counts, source preservation, and existing collection
and submission behavior. A fresh forecast independently matched all ten cached
backtest values for the December 3, 12:00 UTC origin.
