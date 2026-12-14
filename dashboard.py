import os
import sqlite3
import subprocess
from collections import deque
from contextlib import closing
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import streamlit as st


st.set_page_config(
    page_title="UD Energy Forecasting",
    page_icon="⚡",
    layout="wide"
)


# Configuration

DB_PATH = Path(os.getenv(
    "ENERGY_DB_PATH",
    str(Path(__file__).parent / "data" / "energy.sqlite3")
))

FORECAST_PATH = Path(os.getenv(
    "ENERGY_FORECAST_PATH",
    str(DB_PATH.parent / "model_forecast.csv")
))

LOG_PATH = Path(os.getenv(
    "ENERGY_COLLECTION_LOG_PATH",
    str(DB_PATH.parent / "collector-errors.log")
))

BUILDINGS = {
    "Gore Hall": "classroom",
    "Building X": "laboratory",
    "Morris Library": "library",
    "Lil Bob Gym": "recreation",
    "Brown Hall": "residence",
}

NAMES = {value: name for name, value in BUILDINGS.items()}

BLUE, GOLD = "#00539F", "#FFD200"


# Load database

@st.cache_data(ttl=60)
def load_data():

    with closing(sqlite3.connect(
        DB_PATH.resolve().as_uri() + "?mode=ro",
        uri=True
    )) as conn:

        conn.execute("BEGIN")

        actual = pd.read_sql_query("""
            SELECT timestamp_utc, building_id, demand_kw, scorable
            FROM training_observations
        """, conn)

        accepted = pd.read_sql_query("""
            SELECT b.origin_time_utc, b.submitted_at_utc,
                   v.building_id, v.horizon_hours,
                   v.target_time_utc, v.demand_kw AS predicted_kw
            FROM forecast_bundles b
            JOIN forecast_values v
                ON b.bundle_id = v.bundle_id
            WHERE b.mode = 'live' AND b.state = 'accepted'
        """, conn)

        errors = pd.read_sql_query("""
            SELECT started_at_utc, error
            FROM submission_attempts
            WHERE error IS NOT NULL
            ORDER BY started_at_utc DESC
            LIMIT 10
        """, conn)

        collection = pd.read_sql_query("""
            SELECT cursor, updated_at_utc
            FROM collection_state
            WHERE stream = 'campus-energy-observations'
        """, conn)

    actual["timestamp_utc"] = pd.to_datetime(
        actual["timestamp_utc"], utc=True
    )

    for col in (
        "origin_time_utc",
        "target_time_utc",
        "submitted_at_utc"
    ):
        accepted[col] = pd.to_datetime(accepted[col], utc=True)

    return actual, accepted, errors, collection


# Load model forecasts

def load_forecasts(building, hours, now):

    if not FORECAST_PATH.is_file():
        return pd.DataFrame()

    forecasts = pd.read_csv(FORECAST_PATH)

    forecasts["target_time_utc"] = pd.to_datetime(
        forecasts["target_time_utc"], utc=True
    )

    forecasts["origin_time_utc"] = pd.to_datetime(
        forecasts["origin_time_utc"], utc=True
    )

    forecasts["horizon_hours"] = pd.to_numeric(
        forecasts["horizon_hours"]
    )

    forecasts = forecasts[
        (forecasts["building_id"] == building)
        & forecasts["horizon_hours"].between(1, hours)
        & (forecasts["target_time_utc"] >= now)
    ]

    if not forecasts.empty:

        latest_origin = forecasts["origin_time_utc"].max()

        forecasts = forecasts[
            forecasts["origin_time_utc"] == latest_origin
        ]

    return forecasts.sort_values("target_time_utc")


# Calculate accuracy and submission coverage

def evaluate(actual, accepted, now):

    start = now - pd.Timedelta(days=7)

    scorable = actual[
        (actual["scorable"] == 1)
        & (actual["timestamp_utc"] <= now)
        & (
            actual["timestamp_utc"]
            == actual["timestamp_utc"].dt.floor("h")
        )
    ][["building_id", "timestamp_utc", "demand_kw"]].dropna()

    eligible = []

    for hours in (6, 24):

        targets = scorable.rename(columns={
            "timestamp_utc": "target_time_utc"
        }).copy()

        targets["horizon_hours"] = hours

        targets["origin_time_utc"] = (
            targets["target_time_utc"]
            - pd.Timedelta(hours=hours)
        )

        eligible.append(
            targets[
                targets["origin_time_utc"].between(start, now)
            ]
        )

    eligible = pd.concat(eligible, ignore_index=True)

    keys = [
        "building_id",
        "horizon_hours",
        "origin_time_utc",
        "target_time_utc"
    ]

    matched = eligible.merge(
        accepted,
        on=keys,
        how="inner",
        validate="one_to_one"
    ).dropna(subset=["predicted_kw"])

    matched["absolute_error"] = (
        matched["predicted_kw"] - matched["demand_kw"]
    ).abs()

    matched["squared_error"] = (
        matched["absolute_error"] ** 2
    )

    results = matched.groupby(
        ["building_id", "horizon_hours"]
    ).agg(
        MAE=("absolute_error", "mean"),
        RMSE=(
            "squared_error",
            lambda values: values.mean() ** 0.5
        ),
        Scored=("absolute_error", "count")
    ).reset_index()

    results["building_id"] = results["building_id"].map(NAMES)

    results = results.rename(columns={
        "building_id": "Building",
        "horizon_hours": "Horizon (hours)",
        "MAE": "MAE (kW)",
        "RMSE": "RMSE (kW)"
    })

    return matched, results, len(eligible)


# Retrieve API submission deadline

@st.cache_data(ttl=60)
def api_deadline():

    key = os.getenv("ENERGY_API_KEY")

    if not key:
        return None

    try:

        from energy_pipeline.api import ApiClient, decode

        status = decode(
            ApiClient(
                key,
                attempts=1,
                timeout=5
            ).get("/v1/status")
        )

        return pd.to_datetime(
            status["forecast_round"]["deadline"],
            utc=True
        )

    except Exception:
        return None


# Plot electricity demand

def plot_demand(title, traces):

    fig = go.Figure()

    for frame, time_col, value_col, name, color in traces:

        fig.add_trace(go.Scatter(
            x=frame[time_col],
            y=frame[value_col],
            name=name,
            mode="markers" if len(frame) == 1 else "lines",
            line={"color": color}
        ))

    fig.update_layout(
        title=title,
        xaxis_title="Time (UTC)",
        yaxis_title="Demand (kW)",
        margin=dict(t=45, b=40, l=40, r=20)
    )

    st.plotly_chart(fig, width="stretch")


# Dashboard controls

st.title("University of Delaware Energy Forecasting")

st.caption("MATH 637 Final Project | Campus Electricity Demand")

st.sidebar.header("Dashboard Controls")

building_name = st.sidebar.selectbox(
    "Building",
    list(BUILDINGS)
)

building = BUILDINGS[building_name]

days = st.sidebar.selectbox(
    "Historical Range (Days)",
    [1, 3, 7, 14, 30],
    index=2
)

hours = st.sidebar.slider(
    "Model Forecast Horizon (Hours)",
    1, 168, 24
)

if st.sidebar.button("Refresh Data"):
    st.cache_data.clear()
    st.rerun()


# Dashboard

@st.fragment(run_every="60s")
def dashboard():

    as_of = os.getenv("ENERGY_DASHBOARD_AS_OF")

    now = (
        pd.to_datetime(as_of, utc=True)
        if as_of else pd.Timestamp.now(tz="UTC")
    )

    if as_of:
        st.warning(
            f"Historical test preview — not live data. "
            f"Cutoff: {now:%Y-%m-%d %H:%M} UTC"
        )

    try:

        actual, accepted, errors, collection = load_data()

    except Exception as error:

        st.error(f"Database unavailable: {error}")
        return

    actual = actual[
        actual["timestamp_utc"] <= now
    ]

    accepted = accepted[
        accepted["submitted_at_utc"] <= now
    ]

    history = actual[
        (actual["building_id"] == building)
        & (
            actual["timestamp_utc"]
            >= now - pd.Timedelta(days=days)
        )
    ].dropna(
        subset=["demand_kw"]
    ).sort_values("timestamp_utc")

    overview, forecasts, accuracy, status = st.tabs([
        "Overview",
        "Forecasts",
        "Model Accuracy",
        "System Status"
    ])


    # Overview

    with overview:

        st.header(building_name)

        if history.empty:

            st.info(
                "No readings available for the selected period."
            )

        else:

            a, b, c = st.columns(3)

            a.metric(
                "Latest Demand",
                f"{history['demand_kw'].iloc[-1]:.2f} kW"
            )

            b.metric(
                "Average Demand",
                f"{history['demand_kw'].mean():.2f} kW"
            )

            c.metric(
                "Peak Demand",
                f"{history['demand_kw'].max():.2f} kW"
            )

            plot_demand(
                "Historical Electricity Demand",
                [
                    (
                        history,
                        "timestamp_utc",
                        "demand_kw",
                        "Actual Demand",
                        BLUE
                    )
                ]
            )


    # Forecasts

    with forecasts:

        st.header(f"{building_name} Forecast")

        try:

            future = load_forecasts(building, hours, now)

            if future.empty:

                st.info(
                    "Extended model forecasts are unavailable."
                )

            else:

                st.caption(
                    f"{len(future)} predictions | Forecast origin: "
                    f"{future['origin_time_utc'].iloc[0]:%Y-%m-%d %H:%M} UTC"
                )

                plot_demand(
                    f"Model Forecast: {hours}-Hour Horizon",
                    [
                        (
                            future,
                            "target_time_utc",
                            "predicted_kw",
                            "Model Forecast",
                            GOLD
                        )
                    ]
                )

        except Exception as error:

            st.warning(f"Model forecast unavailable: {error}")

        st.subheader("Accepted API Forecasts")

        horizon = st.radio(
            "Horizon",
            [6, 24],
            format_func=lambda h: f"{h} hours",
            horizontal=True
        )

        selected = accepted[
            (accepted["building_id"] == building)
            & (accepted["horizon_hours"] == horizon)
            & (
                accepted["target_time_utc"]
                >= now - pd.Timedelta(days=days)
            )
        ].sort_values("target_time_utc")

        if selected.empty:

            st.info("No accepted forecasts available.")

        else:

            plot_demand(
                "Actual vs. Accepted Forecast",
                [
                    (
                        history,
                        "timestamp_utc",
                        "demand_kw",
                        "Actual Demand",
                        BLUE
                    ),
                    (
                        selected,
                        "target_time_utc",
                        "predicted_kw",
                        "Accepted API Forecast",
                        GOLD
                    )
                ]
            )


    # Model accuracy

    with accuracy:

        st.header("Model Performance")

        st.caption(
            f"Evaluation period (UTC): "
            f"{now - pd.Timedelta(days=7):%Y-%m-%d %H:%M}"
            f" to {now:%Y-%m-%d %H:%M}"
        )

        try:

            matched, results, eligible = evaluate(
                actual, accepted, now
            )

            a, b, c = st.columns(3)

            a.metric(
                "MAE",
                f"{matched['absolute_error'].mean():.2f} kW"
                if len(matched) else "N/A"
            )

            b.metric(
                "RMSE",
                f"{matched['squared_error'].mean() ** 0.5:.2f} kW"
                if len(matched) else "N/A"
            )

            c.metric(
                "Locally Scored Predictions",
                len(matched)
            )

            if not results.empty:

                st.dataframe(
                    results.round(2),
                    hide_index=True,
                    width="stretch"
                )

            else:

                st.info("No evaluated forecasts available.")

            st.metric(
                "Estimated Local Submission Coverage",
                f"{100 * len(matched) / eligible:.1f}%"
                if eligible else "N/A"
            )

            st.caption(
                f"{len(matched)} of {eligible} locally scorable targets. "
                "Official evaluation may differ."
            )

        except Exception as error:

            st.warning(f"Accuracy unavailable: {error}")

        st.link_button(
            "Official Scoreboard",
            "https://math637-scoreboard.dominique637.workers.dev"
        )


    # System status

    with status:

        st.header("System Status")

        latest = actual["timestamp_utc"].max()

        st.write(
            "Latest reading (UTC):",
            latest if pd.notna(latest) else "Unavailable"
        )

        if not accepted.empty:

            st.write(
                "Latest accepted submission (UTC):",
                accepted["submitted_at_utc"].max()
            )

        else:

            st.write("Latest accepted submission: None")

        deadline = None if as_of else api_deadline()

        if deadline is None:

            deadline = now.floor("h") + pd.Timedelta(hours=1)

            st.write(
                "Estimated next deadline (UTC):",
                deadline
            )

        else:

            st.write(
                "Next API submission deadline (UTC):",
                deadline
            )

        if not as_of:

            if not collection.empty:

                st.write(
                    "Last nonempty collection (UTC):",
                    collection["updated_at_utc"].iloc[0]
                )

            if (
                pd.notna(latest)
                and now - latest > pd.Timedelta(minutes=30)
            ):

                st.warning(
                    "Latest electricity reading is more than "
                    "30 minutes old."
                )


        # Submission errors

        st.subheader("Recent Submission Errors")

        if as_of:

            st.info(
                "Live errors are not evaluated in historical test mode."
            )

        elif errors.empty:

            st.info("No recorded submission attempt errors.")

        else:

            st.dataframe(
                errors,
                hide_index=True,
                width="stretch"
            )


        # Collection errors

        st.subheader("Recent Collection Errors")

        if as_of:

            st.info(
                "Live collection logs are unavailable "
                "in historical test mode."
            )

        else:

            try:

                result = subprocess.run(
                    [
                        "systemctl",
                        "show",
                        "math637-collector",
                        "--property=ActiveState,SubState,Result,ExecMainStatus",
                        "--no-pager"
                    ],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=True
                )

                collector_status = dict(
                    line.split("=", 1)
                    for line in result.stdout.splitlines()
                    if "=" in line
                )

                state = collector_status.get(
                    "ActiveState", "unknown"
                )

                outcome = collector_status.get(
                    "Result", "unknown"
                )

                exit_status = collector_status.get(
                    "ExecMainStatus", "unknown"
                )

                if state == "failed":

                    st.error(
                        f"Collection service failed. "
                        f"Result: {outcome}. "
                        f"Exit status: {exit_status}."
                    )

                elif state == "active":

                    st.success(
                        "Collection service is running."
                    )

                else:

                    st.warning(
                        f"Collection service status: {state}"
                    )

            except (OSError, subprocess.SubprocessError) as error:

                st.warning(
                    f"Collection service status unavailable: {error}"
                )

            if LOG_PATH.is_file():

                try:

                    with LOG_PATH.open(
                        encoding="utf-8",
                        errors="replace"
                    ) as file:

                        lines = deque(file, maxlen=20)

                    if lines:

                        st.code("".join(lines))

                    else:

                        st.info(
                            "No errors in the exported collection log."
                        )

                except OSError as error:

                    st.warning(
                        f"Cannot read collection log: {error}"
                    )

            else:

                st.info(
                    "Detailed collection logs are unavailable."
                )

        st.caption(
            f"Refreshed: {pd.Timestamp.now(tz='UTC'):%H:%M:%S} UTC"
        )


dashboard()