# Hourly forecast submission guide

The forecast job can use a simple baseline before a trained model is available.
It predicts each building's demand at the same UTC time one week before the
target. If that reading is missing, unscorable, or unavailable at the decision
time, it uses the latest scorable reading published by that decision time.
This is an initial baseline, not evidence of predictive accuracy.

## What runs on the server

- `math637-collector`: continues collecting demand and weather.
- `math637-forecast.timer`: starts the forecast job around minutes 50, 52, 54, 56,
  and 58 of each UTC hour. These extra runs allow recovery before the deadline.
- `math637-forecast.service`: creates one saved bundle per round and mode.

**The supplied forecast service is dry-run only. It never posts predictions.**
Dry-run and live bundles are separate, so a preview cannot freeze a live forecast.
Live mode reuses a saved live bundle exactly; it never regenerates a retry.

For a 12:00 UTC round, submit between 11:45 and strictly before 12:00. Predict
instantaneous demand at 18:00 and at 12:00 the next day. Always use the exact
origin and targets from `/v1/status`, not six hours from the time the job runs.

## Check a preview

Connect using [the server guide](SERVER_SETUP.md#1-connect-from-your-mac).
On the VM, after installing this version and the forecast units:

```bash
sudo systemctl start math637-forecast.service
sudo journalctl -u math637-forecast.service -n 30 --no-pager
systemctl list-timers math637-forecast.timer --no-pager
```

No API key needs to be entered in your terminal: the service uses its existing
private environment file. Reading saved forecasts needs no API key.

View the newest saved predictions:

```bash
sqlite3 -readonly -header -column /home/azureuser/math637-data/energy.sqlite3 \
  "SELECT b.origin_time_utc, b.mode, b.state, v.building_id,
          v.horizon_hours, v.target_time_utc, v.demand_kw
   FROM forecast_bundles AS b
   JOIN forecast_values AS v ON v.bundle_id = b.bundle_id
   ORDER BY b.origin_time_utc DESC, b.bundle_id DESC, v.building_id, v.horizon_hours
   LIMIT 20;"
```

The exact JSON requests and matched receipts are saved under
`/home/azureuser/math637-data/forecasts/`. Read-only teammates can inspect the
database tables; private artifact files remain owned by the service account.

## Local commands

From the project folder, install the updated package and load your private key
setting, then generate a preview against a populated local database:

```zsh
.venv/bin/python -m pip install .
source .env.local
.venv/bin/energy-pipeline forecast
```

The command checks the live API schedule but sends no predictions. A preview can
be prepared before the submission window opens. Its saved source readings only
use information available at the API's returned server time.

## Optional harmonic ridge predictor

Use `energy-pipeline forecast --model harmonic-ridge` for a model preview.
Weekly remains the default. See [model validation](MODEL_VALIDATION.md) for
accuracy, memory measurements, and offline comparisons. Existing bundles for
the same round/mode remain immutable when changing predictors.

## Enable real submissions deliberately

Review the ten preview values, source choices, logs, and schedule first.
The first accepted bundle cannot be revised, even before the deadline.
Only one program per team should submit; coordinate with teammates first.

Adding `--submit` changes a command into a real submission:

```zsh
.venv/bin/energy-pipeline forecast --submit
```

For the VM, an administrator can create a service override using
`sudo systemctl edit math637-forecast.service` and enter:

```ini
[Service]
ExecStart=
ExecStart=/home/azureuser/Math637_Final_Project/.venv/bin/energy-pipeline --database /home/azureuser/math637-data/energy.sqlite3 forecast --submit
```

Save, then run `sudo systemctl daemon-reload`. The next timer run uses live mode.
This guide and the checked-in service do not enable that override automatically.
Removing `--submit` from the override returns the job to dry-run mode.

## Receipts, retries, and dashboard data

| Table or state | Meaning |
| --- | --- |
| `forecast_bundles` | Saved request, input cutoff, mode, status, and receipt |
| `forecast_values` | Ten predictions, target times, source cursors, and fallback choices |
| `submission_attempts` | Start/end times and results for each POST operation; HTTP retries also appear in logs |
| `prepared` | Saved locally; not confirmed accepted by the API |
| `accepted` | A receipt matching every submitted value was verified |
| `expired` | Deadline passed and no accepted receipt was found |
| `conflict` | Another bundle or an invalid receipt prevents safe submission |

For dashboard forecasts labeled **accepted by the API**, filter to
`forecast_bundles.mode = 'live' AND forecast_bundles.state = 'accepted'`.
Match actual demand using building ID and `forecast_values.target_time_utc`.
Dry-run previews must not be presented as accepted submissions.

The workflow validates ten unique building/horizon pairs and finite values from
0 to 100,000 kW. It saves the request before POST, checks for an existing remote
submission, and compares the receipt's origin, model label, acceptance time, and
all ten values. A lost response is reconciled with `/v1/submissions`, including
past rounds with unfinished attempts. Failed rounds are never relabeled as later
rounds. Deadline checks run before each POST attempt with a five-second margin.

Retries obey `Retry-After`. A quota wait can keep the service running longer;
systemd does not overlap another invocation of the same service. A process lock
also prevents concurrent forecast commands against this database.

## Install or update the forecast service

Back up the database before upgrading. Install the reviewed application version,
then run these commands on the VM from the project checkout:

```bash
.venv/bin/python -m pip install .
sudo install -m 644 scripts/systemd/math637-forecast.service /etc/systemd/system/
sudo install -m 644 scripts/systemd/math637-forecast.timer /etc/systemd/system/
sudo systemd-analyze verify /etc/systemd/system/math637-forecast.service /etc/systemd/system/math637-forecast.timer
sudo systemctl daemon-reload
sudo systemctl enable --now math637-forecast.timer
```

Stop future scheduled runs with `sudo systemctl stop math637-forecast.timer`.
Also stop `math637-forecast.service` if a job is currently running. Collection is
a separate service and continues. Never delete saved bundles to force a revision.
Future trained predictors can replace the baseline without changing the bundle,
receipt, scheduling, and retry workflow.
