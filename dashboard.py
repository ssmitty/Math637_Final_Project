import streamlit as st
import pandas as pd
import numpy as np
import plotly.graph_objects as go
import sqlite3
import os
from pathlib import Path


# 1. Dashboard configuration

st.set_page_config(
    page_title="UD Energy Forecasting",
    page_icon="⚡",
    layout="wide"
)

DB_PATH = Path(os.getenv(
    "ENERGY_DB_PATH",
    str(Path(__file__).parent / "data" / "energy.sqlite3")
))

BUILDINGS = {
    "Gore Hall": "classroom",
    "Building X": "laboratory",
    "Morris Library": "library",
    "Lil Bob Gym": "recreation",
    "Brown Hall": "residence"
}

BLUE = "#00539F"
GOLD = "#FFD200"


# 2. Load database

@st.cache_data(ttl=60)
def load_data():

    with sqlite3.connect(
        DB_PATH.resolve().as_uri() + "?mode=ro",
        uri=True
    ) as conn:

        actual = pd.read_sql_query("""
            SELECT timestamp_utc, building_id,
                   demand_kw, scorable
            FROM training_observations
        """, conn)

        accepted = pd.read_sql_query("""
            SELECT b.origin_time_utc,
                   b.submitted_at_utc,
                   b.model_version,
                   v.building_id,
                   v.horizon_hours,
                   v.target_time_utc,
                   v.demand_kw AS predicted_kw
            FROM forecast_bundles b
            JOIN forecast_values v
                ON b.bundle_id = v.bundle_id
            WHERE b.mode = 'live'
                AND b.state = 'accepted'
        """, conn)

        errors = pd.read_sql_query("""
            SELECT started_at_utc, error
            FROM submission_attempts
            WHERE error IS NOT NULL
            ORDER BY started_at_utc DESC
            LIMIT 5
        """, conn)

    actual["timestamp_utc"] = pd.to_datetime(
        actual["timestamp_utc"], utc=True
    )

    for column in [
        "origin_time_utc",
        "target_time_utc",
        "submitted_at_utc"
    ]:
        accepted[column] = pd.to_datetime(
            accepted[column], utc=True
        )

    return actual, accepted, errors


# 3. Demonstration data

@st.cache_data(ttl=60)
def demo_data():

    rng = np.random.default_rng(42)

    times = pd.date_range(
        end=pd.Timestamp.now(tz="UTC").floor("h"),
        periods=14 * 24,
        freq="h"
    )

    actual_frames = []
    forecast_frames = []

    for i, building in enumerate(BUILDINGS.values()):

        demand = (
            100 + 40 * i
            + 25 * np.sin(np.arange(len(times)) * 2 * np.pi / 24)
            + rng.normal(0, 5, len(times))
        )

        actual_frames.append(pd.DataFrame({
            "timestamp_utc": times,
            "building_id": building,
            "demand_kw": demand,
            "scorable": 1
        }))

        for hours in [6, 24]:

            forecast_frames.append(pd.DataFrame({
                "building_id": building,
                "horizon_hours": hours,
                "target_time_utc": times,
                "origin_time_utc": times - pd.Timedelta(hours=hours),
                "submitted_at_utc": (
                    times - pd.Timedelta(hours=hours, minutes=5)
                ),
                "model_version": "Demonstration",
                "predicted_kw": demand + rng.normal(
                    0, 5 if hours == 6 else 10, len(times)
                )
            }))

    return (
        pd.concat(actual_frames, ignore_index=True),
        pd.concat(forecast_frames, ignore_index=True),
        pd.DataFrame(columns=["started_at_utc", "error"])
    )


# 4. Load extended model forecasts
# Expected columns:
# building_id, target_time_utc, predicted_kw

def load_model_forecast():

    path = Path(os.getenv(
        "ENERGY_FORECAST_PATH",
        str(DB_PATH.parent / "model_forecast.csv")
    ))

    if not path.exists():
        return pd.DataFrame()

    forecast = pd.read_csv(path)

    forecast["target_time_utc"] = pd.to_datetime(
        forecast["target_time_utc"], utc=True
    )

    return forecast


# 5. Calculate forecast accuracy

def evaluate_forecasts(actual, accepted, now):

    start = now - pd.Timedelta(days=7)

    recent = accepted[
        (accepted["origin_time_utc"] >= start)
        & (accepted["origin_time_utc"] <= now)
    ]

    scorable = actual[
        (actual["scorable"] == 1)
        & (actual["timestamp_utc"] <= now)
    ]

    comparison = recent.merge(
        scorable[
            ["building_id", "timestamp_utc", "demand_kw"]
        ],
        left_on=["building_id", "target_time_utc"],
        right_on=["building_id", "timestamp_utc"],
        how="inner",
        validate="many_to_one"
    ).dropna(subset=["predicted_kw", "demand_kw"])

    comparison["absolute_error"] = abs(
        comparison["predicted_kw"] - comparison["demand_kw"]
    )

    comparison["squared_error"] = (
        comparison["predicted_kw"] - comparison["demand_kw"]
    ) ** 2

    results = comparison.groupby(
        ["building_id", "horizon_hours"]
    ).agg(
        MAE=("absolute_error", "mean"),
        RMSE=("squared_error", lambda x: np.sqrt(x.mean())),
        Scored=("absolute_error", "count")
    ).reset_index()

    results["building_id"] = results["building_id"].map(
        {v: k for k, v in BUILDINGS.items()}
    )

    results = results.rename(columns={
        "building_id": "Building",
        "horizon_hours": "Horizon (Hours)",
        "MAE": "MAE (kW)",
        "RMSE": "RMSE (kW)",
        "Scored": "Evaluated Predictions"
    })

    return comparison, results


# 6. Dashboard controls

st.title("University of Delaware Energy Forecasting")

st.caption(
    "MATH 637 Final Project | Campus Electricity Demand"
)

st.sidebar.header("Dashboard Controls")

building_name = st.sidebar.selectbox(
    "Building", list(BUILDINGS.keys())
)

building_id = BUILDINGS[building_name]

history_days = st.sidebar.selectbox(
    "Historical Range (Days)",
    [1, 3, 7, 14, 30],
    index=2
)

forecast_hours = st.sidebar.slider(
    "Model Forecast Horizon (Hours)",
    min_value=1,
    max_value=168,
    value=24
)

demo_mode = st.sidebar.checkbox(
    "Demonstration Mode",
    value=not DB_PATH.exists()
)

if st.sidebar.button("Refresh Data"):
    st.cache_data.clear()
    st.rerun()


# 7. Dashboard interface
# Automatically updates every 60 seconds

@st.fragment(run_every="60s")
def dashboard():

    now = pd.Timestamp.now(tz="UTC")

    try:

        if demo_mode:
            actual, accepted, errors = demo_data()
        else:
            actual, accepted, errors = load_data()

    except Exception as error:

        st.error(f"Database unavailable: {error}")
        return

    if demo_mode:
        st.warning(
            "DEMONSTRATION MODE: All displayed "
            "predictions and readings are simulated."
        )

    building_data = actual[
        actual["building_id"] == building_id
    ].dropna(subset=["demand_kw"])

    building_data = building_data.sort_values(
        "timestamp_utc"
    )

    if building_data.empty:
        st.warning("No demand readings available.")
        return

    latest_time = building_data["timestamp_utc"].max()

    history = building_data[
        building_data["timestamp_utc"]
        >= latest_time - pd.Timedelta(days=history_days)
    ]

    overview, forecasts, accuracy, status = st.tabs([
        "Overview",
        "Forecasts",
        "Model Accuracy",
        "System Status"
    ])


    # Overview tab

    with overview:

        st.header(building_name)

        c1, c2, c3 = st.columns(3)

        c1.metric(
            "Latest Demand",
            f"{history['demand_kw'].iloc[-1]:.2f} kW"
        )

        c2.metric(
            "Average Demand",
            f"{history['demand_kw'].mean():.2f} kW"
        )

        c3.metric(
            "Peak Demand",
            f"{history['demand_kw'].max():.2f} kW"
        )

        fig = go.Figure()

        fig.add_trace(go.Scatter(
            x=history["timestamp_utc"],
            y=history["demand_kw"],
            name="Actual Demand",
            line=dict(color=BLUE)
        ))

        fig.update_layout(
            title="Historical Electricity Demand",
            xaxis_title="Time (UTC)",
            yaxis_title="Demand (kW)"
        )

        st.plotly_chart(fig, width="stretch")


    # Forecasts tab

    with forecasts:

        st.header(f"{building_name} Forecast")

        st.subheader(
            f"Model Forecast: Next {forecast_hours} Hours"
        )

        try:

            if demo_mode:

                future_times = pd.date_range(
                    start=now.ceil("h"),
                    periods=forecast_hours,
                    freq="h"
                )

                base = history["demand_kw"].mean()

                future = pd.DataFrame({
                    "target_time_utc": future_times,
                    "predicted_kw": (
                        base + 25 * np.sin(
                            np.arange(forecast_hours)
                            * 2 * np.pi / 24
                        )
                    )
                })

            else:

                future = load_model_forecast()

                if not future.empty:

                    future = future[
                        (future["building_id"] == building_id)
                        & (future["target_time_utc"] >= now)
                        & (future["target_time_utc"] <=
                           now + pd.Timedelta(hours=forecast_hours))
                    ].sort_values("target_time_utc")

            if future.empty:

                st.info(
                    "Extended model forecasts are not "
                    "available from the backend yet."
                )

            else:

                fig = go.Figure()

                fig.add_trace(go.Scatter(
                    x=future["target_time_utc"],
                    y=future["predicted_kw"],
                    name="Model Forecast",
                    line=dict(color=GOLD)
                ))

                fig.update_layout(
                    xaxis_title="Time (UTC)",
                    yaxis_title="Predicted Demand (kW)"
                )

                st.plotly_chart(fig, width="stretch")

        except Exception as error:

            st.warning(f"Model forecast unavailable: {error}")

        st.divider()

        st.subheader(
            "Simulated Submission Forecasts"
            if demo_mode else "Accepted API Forecasts"
        )

        horizon = st.radio(
            "Accepted Forecast Horizon",
            [6, 24],
            format_func=lambda x: f"{x} Hours",
            horizontal=True
        )

        selected = accepted[
            (accepted["building_id"] == building_id)
            & (accepted["horizon_hours"] == horizon)
            & (accepted["target_time_utc"]
               >= history["timestamp_utc"].min())
        ].sort_values("target_time_utc")

        if selected.empty:

            st.info("No accepted forecasts available yet.")

        else:

            fig = go.Figure()

            fig.add_trace(go.Scatter(
                x=history["timestamp_utc"],
                y=history["demand_kw"],
                name="Actual Demand",
                line=dict(color=BLUE)
            ))

            fig.add_trace(go.Scatter(
                x=selected["target_time_utc"],
                y=selected["predicted_kw"],
                name=(
                    "Simulated Forecast" if demo_mode
                    else "Accepted API Forecast"
                ),
                mode="lines+markers",
                line=dict(color=GOLD, dash="dash")
            ))

            fig.update_layout(
                title="Actual vs. Predicted Demand",
                xaxis_title="Target Time (UTC)",
                yaxis_title="Demand (kW)"
            )

            st.plotly_chart(fig, width="stretch")


    # Model accuracy tab

    with accuracy:

        st.header("Model Performance")

        start = now - pd.Timedelta(days=7)

        st.caption(
            f"Evaluation period (UTC): "
            f"{start:%Y-%m-%d %H:%M} to "
            f"{now:%Y-%m-%d %H:%M}"
        )

        try:

            comparison, results = evaluate_forecasts(
                actual, accepted, now
            )

            c1, c2, c3 = st.columns(3)

            c1.metric(
                "MAE",
                f"{comparison['absolute_error'].mean():.2f} kW"
                if not comparison.empty else "Unavailable"
            )

            c2.metric(
                "RMSE",
                f"{np.sqrt(comparison['squared_error'].mean()):.2f} kW"
                if not comparison.empty else "Unavailable"
            )

            c3.metric(
                "Evaluated Predictions",
                len(comparison)
            )

            if not results.empty:

                st.dataframe(
                    results.round(2),
                    hide_index=True,
                    width="stretch"
                )

            else:

                st.info("No evaluated forecasts available yet.")

            st.caption(
                "Local accuracy calculations using "
                "scorable readings. Lower errors are better."
            )

        except Exception as error:

            st.warning(f"Accuracy unavailable: {error}")

        st.subheader("Submission Coverage")

        st.metric(
            "Official Submission Coverage",
            "Unavailable"
        )

        st.caption(
            "Official coverage and scored prediction counts "
            "require the API's evaluated-target information."
        )

        st.link_button(
            "View Official Scoreboard",
            "https://math637-scoreboard.dominique637.workers.dev"
        )


    # System status tab

    with status:

        st.header("System Status")

        if demo_mode:
            st.info("Data source: Demonstration")
        else:
            st.success("Data source: SQLite database")

        c1, c2 = st.columns(2)

        c1.metric(
            "Latest Reading (UTC)",
            actual["timestamp_utc"].max().strftime(
                "%Y-%m-%d %H:%M"
            )
        )

        c2.metric(
            "Total Observations",
            len(actual)
        )

        if demo_mode:

            st.write(
                "Latest accepted submission: "
                "Not applicable in demonstration mode"
            )

        elif accepted.empty:

            st.write(
                "Latest accepted submission: None"
            )

        else:

            st.write(
                "Latest accepted submission (UTC):",
                accepted["submitted_at_utc"].max()
            )

        next_deadline = now.floor("h") + pd.Timedelta(hours=1)

        st.write(
            "Estimated next submission deadline (UTC):",
            next_deadline.strftime("%Y-%m-%d %H:%M")
        )

        st.caption(
            "Estimated from the hourly schedule; "
            "the API determines the authoritative deadline."
        )

        st.subheader("Recent Submission Errors")

        if demo_mode:
            st.info("Submission errors unavailable in demo mode.")
        elif errors.empty:
            st.success("No recorded submission attempt errors.")
        else:
            st.dataframe(
                errors,
                hide_index=True,
                width="stretch"
            )

        st.write(
            "Collection errors: Awaiting backend integration"
        )

        st.caption(
            f"Dashboard refreshed: {now:%H:%M:%S} UTC"
        )


# 8. Run dashboard

dashboard()

st.divider()

st.caption(
    "University of Delaware | MATH 637 | "
    "Campus Electricity Forecasting"
)