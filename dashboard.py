
import streamlit as st
import pandas as pd
import numpy as np
import plotly.graph_objects as go
import sqlite3
import os
from pathlib import Path

# --------------------------------------------------
# 1. Dashboard configuration
# --------------------------------------------------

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
    "Gore Hall (Classroom)": "classroom",
    "Building X (Laboratory)": "laboratory",
    "Morris Library": "library",
    "Lil Bob Gym (Recreation)": "recreation",
    "Brown Hall (Residence)": "residence"
}

BLUE = "#00539F"
GOLD = "#FFD200"


# --------------------------------------------------
# 2. Generate demonstration data
# --------------------------------------------------

@st.cache_data(ttl=60)
def generate_demo_data():

    rng = np.random.default_rng(42)

    timestamps = pd.date_range(
        end=pd.Timestamp.now(tz="UTC").floor("15min"),
        periods=14 * 96,
        freq="15min"
    )

    base_demands = {
        "classroom": 100,
        "laboratory": 260,
        "library": 145,
        "recreation": 160,
        "residence": 200
    }

    frames = []

    for building, base in base_demands.items():

        local_time = timestamps.tz_convert(
            "America/New_York"
        )

        hour = local_time.hour + local_time.minute / 60

        daily_pattern = 0.25 * base * np.sin(
            2 * np.pi * (hour - 8) / 24
        )

        noise = rng.normal(0, base * 0.04, len(timestamps))

        demand = base + daily_pattern + noise

        frame = pd.DataFrame({
            "timestamp_utc": timestamps,
            "building_id": building,
            "demand_kw": np.maximum(demand, 0),
            "scorable": 1
        })

        frames.append(frame)

    return pd.concat(frames, ignore_index=True)


# --------------------------------------------------
# 3. Load real database
# --------------------------------------------------

@st.cache_data(ttl=60)
def load_database():

    with sqlite3.connect(
        DB_PATH.resolve().as_uri() + "?mode=ro",
        uri=True
    ) as conn:

        data = pd.read_sql_query(
            "SELECT * FROM training_observations",
            conn
        )

    data["timestamp_utc"] = pd.to_datetime(
        data["timestamp_utc"], utc=True
    )

    return data


# --------------------------------------------------
# 4. Weekly seasonal baseline
# --------------------------------------------------

def seasonal_forecast(data, horizon):

    series = (
        data.set_index("timestamp_utc")["demand_kw"]
        .sort_index()
    )

    latest = series.index.max()

    future_times = pd.date_range(
        start=latest + pd.Timedelta(minutes=15),
        periods=horizon * 4,
        freq="15min"
    )

    reference_times = (
        future_times - pd.Timedelta(days=7)
    )

    predictions = series.reindex(reference_times)

    return pd.DataFrame({
        "timestamp_utc": future_times,
        "predicted_kw": predictions.to_numpy()
    })


# --------------------------------------------------
# 5. Calculate baseline accuracy
# --------------------------------------------------

def calculate_accuracy(data, building_id, horizon):

    selected = data[
        data["building_id"] == building_id
    ].copy()

    selected = selected.sort_values("timestamp_utc")

    series = selected.set_index(
        "timestamp_utc"
    )["demand_kw"]

    actual = series.copy()

    # Evaluate whole UTC-hour targets
    actual = actual[
        (actual.index.minute == 0)
        & (actual.index.second == 0)
    ]

    reference_times = (
        actual.index - pd.Timedelta(days=7)
    )

    predicted = series.reindex(reference_times)

    comparison = pd.DataFrame({
        "actual": actual.to_numpy(),
        "predicted": predicted.to_numpy()
    }, index=actual.index)

    # Exclude targets marked as unscorable
    if "scorable" in selected.columns:

        flags = selected.set_index(
            "timestamp_utc"
        )["scorable"]

        comparison = comparison[
            flags.reindex(comparison.index) == 1
        ]

    comparison = comparison.dropna()

    if comparison.empty:
        return np.nan, np.nan, 0

    errors = (
        comparison["actual"] - comparison["predicted"]
    )

    mae = np.mean(np.abs(errors))
    rmse = np.sqrt(np.mean(errors ** 2))

    return mae, rmse, len(comparison)


# --------------------------------------------------
# 6. Dashboard header and sidebar
# --------------------------------------------------

st.title("University of Delaware Energy Forecasting")

st.caption(
    "MATH 637 Final Project | Campus Electricity Demand"
)

st.sidebar.header("Dashboard Controls")

building_name = st.sidebar.selectbox(
    "Select Building",
    list(BUILDINGS.keys())
)

building_id = BUILDINGS[building_name]

history_days = st.sidebar.selectbox(
    "Historical Time Range",
    [1, 3, 7, 14, 30],
    index=2,
    format_func=lambda x: f"{x} days"
)

horizon = st.sidebar.slider(
    "Forecast Horizon (Hours)",
    min_value=1,
    max_value=168,
    value=24
)

if st.sidebar.button("Refresh Data"):
    st.cache_data.clear()
    st.rerun()

demo_mode = st.sidebar.checkbox(
    "Use demonstration data",
    value=not DB_PATH.exists()
)


# --------------------------------------------------
# 7. Load and display data
# --------------------------------------------------

if demo_mode:

    data = generate_demo_data()

    st.warning(
        "DEMONSTRATION MODE: Data are simulated "
        "and are not official project results."
    )

else:

    try:
        data = load_database()

    except Exception as error:

        st.error(f"Database unavailable: {error}")
        st.stop()

data = data.sort_values("timestamp_utc")

building_data = data[
    data["building_id"] == building_id
].dropna(subset=["demand_kw"]).copy()

if building_data.empty:
    st.warning("No observations available.")
    st.stop()

latest_time = building_data["timestamp_utc"].max()

start_time = latest_time - pd.Timedelta(
    days=history_days
)

historical = building_data[
    building_data["timestamp_utc"] >= start_time
]


# --------------------------------------------------
# 8. Dashboard tabs
# --------------------------------------------------

overview, forecasts, accuracy, status = st.tabs([
    "Overview",
    "Forecasts",
    "Model Accuracy",
    "System Status"
])


# --------------------------------------------------
# 9. Overview tab
# --------------------------------------------------

with overview:

    st.header(building_name)

    c1, c2, c3, c4 = st.columns(4)

    c1.metric(
        "Latest Demand",
        f"{building_data['demand_kw'].iloc[-1]:.2f} kW"
    )

    c2.metric(
        "Average Demand",
        f"{historical['demand_kw'].mean():.2f} kW"
    )

    c3.metric(
        "Peak Demand",
        f"{historical['demand_kw'].max():.2f} kW"
    )

    c4.metric(
        "Observations",
        len(historical)
    )

    st.subheader("Historical Electricity Demand")

    fig = go.Figure()

    fig.add_trace(go.Scatter(
        x=historical["timestamp_utc"],
        y=historical["demand_kw"],
        mode="lines",
        name="Actual Demand",
        line=dict(color=BLUE)
    ))

    fig.update_layout(
        xaxis_title="Time (UTC)",
        yaxis_title="Demand (kW)",
        hovermode="x unified",
        height=450
    )

    st.plotly_chart(fig, use_container_width=True)

    with st.expander("View Historical Data"):

        st.dataframe(
            historical,
            use_container_width=True
        )


# --------------------------------------------------
# 10. Forecast tab
# --------------------------------------------------

with forecasts:

    st.header(f"{building_name} Forecast")

    st.caption(
        "Weekly seasonal baseline — not an accepted "
        "API forecast or Gio's final model."
    )

    forecast = seasonal_forecast(
        building_data, horizon
    )

    recent = building_data[
        building_data["timestamp_utc"]
        >= latest_time - pd.Timedelta(days=2)
    ]

    fig = go.Figure()

    fig.add_trace(go.Scatter(
        x=recent["timestamp_utc"],
        y=recent["demand_kw"],
        name="Actual Demand",
        mode="lines",
        line=dict(color=BLUE)
    ))

    fig.add_trace(go.Scatter(
        x=forecast["timestamp_utc"],
        y=forecast["predicted_kw"],
        name="Baseline Forecast",
        mode="lines",
        line=dict(color=GOLD, dash="dash")
    ))

    fig.update_layout(
        xaxis_title="Time (UTC)",
        yaxis_title="Demand (kW)",
        hovermode="x unified",
        height=500
    )

    st.plotly_chart(fig, use_container_width=True)

    if forecast["predicted_kw"].isna().any():

        st.warning(
            "Some forecasts are unavailable because "
            "corresponding historical readings are missing."
        )

    st.download_button(
        "Download Baseline Forecast",
        forecast.to_csv(index=False),
        file_name=f"{building_id}_forecast.csv",
        mime="text/csv"
    )

    st.subheader("Accepted API Forecasts")

    st.info(
        "Pending integration with the team's "
        "accepted submission records."
    )


# --------------------------------------------------
# 11. Accuracy tab
# --------------------------------------------------

with accuracy:

    st.header("Baseline Model Accuracy")

    st.caption(
        "Retrospective weekly persistence benchmark. "
        "Not official API scores. Publication-time "
        "eligibility has not yet been implemented."
    )

    results = []

    for name, identifier in BUILDINGS.items():

        mae, rmse, count = calculate_accuracy(
            data, identifier, 24
        )

        results.append({
            "Building": name,
            "MAE (kW)": mae,
            "RMSE (kW)": rmse,
            "Evaluated Targets": count
        })

    results_df = pd.DataFrame(results)

    st.dataframe(
        results_df.round(2),
        hide_index=True,
        use_container_width=True
    )

    fig = go.Figure()

    fig.add_trace(go.Bar(
        x=results_df["Building"],
        y=results_df["MAE (kW)"],
        name="MAE",
        marker_color=BLUE
    ))

    fig.add_trace(go.Bar(
        x=results_df["Building"],
        y=results_df["RMSE (kW)"],
        name="RMSE",
        marker_color=GOLD
    ))

    fig.update_layout(
        barmode="group",
        yaxis_title="Error (kW)",
        height=450
    )

    st.plotly_chart(fig, use_container_width=True)

    st.metric("Official Submission Coverage", "Unavailable")

    st.write(
        "Data period:",
        data["timestamp_utc"].min(),
        "to",
        data["timestamp_utc"].max()
    )


# --------------------------------------------------
# 12. System status tab
# --------------------------------------------------

with status:

    st.header("System Status")

    if demo_mode:
        st.info("Data source: Simulated demonstration data")
    else:
        st.success("Data source: SQLite database")

    status_data = pd.DataFrame({
        "Component": [
            "Dashboard",
            "Database source",
            "Latest available reading",
            "Total observations",
            "Latest accepted submission",
            "Next submission deadline",
            "Collector status",
            "Submission errors"
        ],
        "Status": [
            "Running",
            "Demo" if demo_mode else "SQLite",
            str(data["timestamp_utc"].max()),
            str(len(data)),
            "Not connected",
            "Not connected",
            "Not verified",
            "Not available"
        ]
    })

    st.dataframe(
        status_data,
        hide_index=True,
        use_container_width=True
    )


# --------------------------------------------------
# 13. Footer
# --------------------------------------------------

st.divider()

st.caption(
    "University of Delaware | MATH 637 | "
    "Campus Electricity Forecasting"
)
