# Energy Forecasting Dashboard

## Overview

This interactive web dashboard visualizes campus electricity demand, forecasts, model accuracy, and system status for the MATH 637 final project. The dashboard is developed using Streamlit, Pandas, NumPy, Plotly, and SQLite.

## Installation

Activate the project's virtual environment:

```bash
source .venv/bin/activate
```

Install the required dependencies:

```bash
python -m pip install streamlit pandas numpy plotly
```

## Running the Dashboard

From the main project directory, run:

```bash
python -m streamlit run dashboard.py
```

Open the local URL displayed in the terminal.

## Dashboard Features

- **Overview:** Historical electricity demand, average demand, peak demand, and interactive graphs.
- **Forecasts:** Adjustable forecasting horizons from 1 to 168 hours, weekly seasonal baseline predictions, and downloadable forecast data.
- **Model Accuracy:** Preliminary MAE and RMSE comparisons across the five building categories.
- **System Status:** Data source, latest available observation, observation count, and placeholders for submission monitoring.

## Database Connection

The dashboard reads from the SQLite database in read-only mode.

By default, the expected database location is:

```text
data/energy.sqlite3
```

An alternative database location can be specified using the `ENERGY_DB_PATH` environment variable.

See `DATABASE_ACCESS.md` and `SERVER_SETUP.md` for additional information about accessing the database.

## Demonstration Mode

If the local database is unavailable, the dashboard defaults to demonstration mode using simulated electricity demand data.

Demonstration data and associated accuracy metrics are not official project results.

## Current Development Status

- [x] Interactive dashboard interface
- [x] Building and historical time-range selectors
- [x] Historical demand visualization
- [x] Adjustable forecasting horizon
- [x] Weekly seasonal baseline forecasting
- [x] Preliminary MAE and RMSE calculations
- [x] Forecast CSV downloads
- [ ] Validate connection to the live Azure database
- [ ] Integrate the team's final forecasting model
- [ ] Display accepted API submissions
- [ ] Calculate official accuracy and submission coverage
- [ ] Implement automatic refresh
- [ ] Integrate live system status and error logs
- [ ] Deploy dashboard to Azure