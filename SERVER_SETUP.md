# Server access and data guide

The Azure VM collects demand about every 15 minutes and archives weather forecasts
about hourly. Collection continues when your laptop is off. This guide explains
how to read and download the saved data; you do not need to know Python or SQL.

**Where to run commands:** “On your Mac” means your normal Terminal window.
“On the server” means that same window after connecting with SSH. Run each
command block in order. The server's prompt contains `azureuser@Math637VM`.

## 1. Connect from your Mac

You need approved SSH access and a private key file saved on your Mac. These
commands use Sean's existing key filename; use your own approved key path if
different. Do not share private keys or put them in GitHub.

**On your Mac:**

```zsh
chmod 600 ~/Downloads/Math637VM_key.pem
ssh -i ~/Downloads/Math637VM_key.pem azureuser@20.245.105.198
```

`chmod` restricts who can read the key file. On the first connection, verify the
server fingerprint with the server owner before accepting it. Once connected,
the commands below run on the VM, not your laptop.

The IP is the current VM address. If it changes, use the public IP shown on the
VM's Azure Overview page. The VM must be running and its SSH rule must permit
your current public IP address.

## 2. Check collection and data freshness

**On the server:**

```bash
systemctl is-active math637-collector
/home/azureuser/Math637_Final_Project/.venv/bin/energy-pipeline --database /home/azureuser/math637-data/energy.sqlite3 status
```

The first command should say `active`. In the second output:

- `latest_timestamp` is the newest demand measurement, in UTC.
- `demand_readings` counts individual building readings.
- `api_cursor` records how far collection has progressed.
- `weather_forecasts` counts archived weather forecasts.

An active service alone does not prove data is fresh; check the latest timestamp
and logs too. Reading stored data does not require the team API key.

## 3. View the newest readings

**On the server:**

```bash
sqlite3 -readonly -header -column /home/azureuser/math637-data/energy.sqlite3 \
  "SELECT timestamp_utc, building_id, demand_kw, quality, scorable
   FROM training_observations
   ORDER BY timestamp_utc DESC, building_id
   LIMIT 20;"
```

Each row is one building at one measurement time. Demand is instantaneous kW.
`scorable = 0` means the reading should be excluded as an evaluation target.
The `-readonly` option prevents these queries from changing the database.

## 4. Export a CSV for modeling

**On the server:**

```bash
mkdir -p /home/azureuser/math637-data/exports
sqlite3 -readonly -header -csv /home/azureuser/math637-data/energy.sqlite3 \
  "SELECT * FROM training_observations ORDER BY timestamp_utc, building_id;" \
  > /home/azureuser/math637-data/exports/modeling_data.csv
```

This creates a CSV snapshot without changing the database. Repeating it refreshes
the export. It includes all quality flags and publication/receipt times.

To also export archived future-weather forecasts, run:

```bash
sqlite3 -readonly -header -csv /home/azureuser/math637-data/energy.sqlite3 \
  "SELECT f.forecast_id, f.issued_at_utc, f.received_at_utc, f.source,
          p.valid_at_utc, p.temperature_c
   FROM weather_forecasts AS f
   JOIN weather_forecast_periods AS p ON p.forecast_id = f.forecast_id
   ORDER BY f.received_at_utc, p.valid_at_utc;" \
  > /home/azureuser/math637-data/exports/weather_forecasts.csv
```

## 5. Download the exports to your Mac

First disconnect from the server:

```bash
exit
```

**Now on your Mac:**

```zsh
scp -i ~/Downloads/Math637VM_key.pem \
  azureuser@20.245.105.198:/home/azureuser/math637-data/exports/modeling_data.csv \
  ~/Downloads/math637-modeling-data.csv
```

If you created the weather export, download it too:

```zsh
scp -i ~/Downloads/Math637VM_key.pem \
  azureuser@20.245.105.198:/home/azureuser/math637-data/exports/weather_forecasts.csv \
  ~/Downloads/math637-weather-forecasts.csv
```

Open Downloads in Finder to find the files. You can open them in Excel or load
them into a modeling notebook. Repeating the download replaces the previous CSV.
Exports and your laptop database do not update automatically; export and download
again when you want newer data. Disconnecting does not stop server collection.

For model testing, use earlier dates for training and later dates for testing.
Demand inputs must have been published by the prediction decision time. Future
weather must come from a forecast received by that time, not eventual observed
weather. These exports are measurements and forecasts, not finished training
examples. See [the column guide](DATABASE_ACCESS.md#5-understand-the-main-columns).

## Collector controls and troubleshooting

Connect with SSH first. **On the server:**

| Task | Command |
| --- | --- |
| Read recent logs | `sudo journalctl -u math637-collector -n 30 --no-pager` |
| Restart after fixing a problem | `sudo systemctl restart math637-collector` |
| Stop collection temporarily | `sudo systemctl stop math637-collector` |
| Start it again | `sudo systemctl start math637-collector` |
| Confirm startup at boot | `systemctl is-enabled math637-collector` |
| Check free disk space | `df -h /` |

Do not run a second collector against the live database. Repeated startup failures
stop retries after five attempts in 15 minutes. Read the logs, fix the cause, then
run `sudo systemctl reset-failed math637-collector` and start it again.

- **SSH timeout:** confirm the VM is running, its IP is current, and port 22 allows
  your current public IP. Keep database ports closed; SQLite needs none.
- **Permission denied (publickey):** check the username, key path, and `chmod`
  command in step 1. Do not change the key's contents.
- **Database not found:** confirm you are connected to the server and using the
  full database path above. Do not create a replacement database to fix a typo.
- **HTTP 401 in logs:** the stored team API key needs checking by the server owner.

## Server locations and maintenance

| Item | Location on the VM |
| --- | --- |
| Project code | `/home/azureuser/Math637_Final_Project` |
| Live database | `/home/azureuser/math637-data/energy.sqlite3` |
| CSV exports | `/home/azureuser/math637-data/exports/` |
| Private API key setting | `/home/azureuser/.config/math637/collector.env` |
| Service configuration | `/etc/systemd/system/math637-collector.service` |

The key is already configured for the service; you do not need to export it in
each SSH session. Keep credentials, database files, and downloaded data out of
GitHub. Keep private keys on your Mac. The VM's database is the live source;
your original laptop database is separate.

Before software updates, create a uniquely named backup with SQLite's `.backup`
command or Python's SQLite backup API. Do not directly download a database file
while it is being written, and never overwrite the live database. Keep backups
off the VM as well. Backups are currently manual, not scheduled.

The versioned service template is
[`scripts/systemd/math637-collector.service`](scripts/systemd/math637-collector.service).
After intentionally updating that template on the VM, install it with:

```bash
cd /home/azureuser/Math637_Final_Project
sudo install -m 644 scripts/systemd/math637-collector.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl restart math637-collector
```

This service collects data only. A separate forecast job defaults to dry-run;
see [the forecast submission guide](FORECAST_SUBMISSIONS.md) for previews,
receipts, and deliberate activation of live posting. Model training and the
dashboard remain separate work. Do not delete the VM or its disk when you
finish an SSH session; use `exit` instead.
