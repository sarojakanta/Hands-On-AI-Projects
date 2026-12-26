from __future__ import annotations

import pandas as pd
import plotly.express as px
import streamlit as st

from dashboards.api_client import ApiError, SessionExpired, UserApi


def render(client: UserApi) -> None:
    st.title("Dashboard Overview")
    try:
        summary = client.dataset_summary()
        stats = client.transaction_stats()
    except SessionExpired:
        raise
    except ApiError as exc:
        st.error(str(exc))
        return

    if summary["transactions"] == 0:
        st.info("No data loaded. Run `python -m app.cli seed` to load the synthetic dataset.")
        return

    cols = st.columns(5)
    cols[0].metric("Transactions", f"{summary['transactions']:,}")
    cols[1].metric("Customers", f"{summary['customers']:,}")
    cols[2].metric("Accounts", f"{summary['accounts']:,}")
    cols[3].metric("Cards", f"{summary['cards']:,}")
    cols[4].metric("Merchants", f"{summary['merchants']:,}")

    try:
        risk = client.risk_summary()
    except SessionExpired:
        raise
    except ApiError as exc:
        st.warning(f"Risk summary unavailable: {exc}")
        risk = None

    if risk:
        st.subheader("Fraud risk")
        if risk["scored_transactions"] == 0:
            st.info("No transactions scored yet. Run `python -m app.cli train-model` (or `score-all`).")
        else:
            cat, alerts = risk["by_category"], risk["alerts_by_status"]
            r = st.columns(6)
            r[0].metric("Scored", f"{risk['scored_transactions']:,}")
            r[1].metric("Suspicious (alerts)", f"{risk['alerts_total']:,}")
            r[2].metric("High risk", f"{cat['HIGH']:,}")
            r[3].metric("Critical risk", f"{cat['CRITICAL']:,}")
            r[4].metric("Open alerts", f"{alerts['OPEN'] + alerts['UNDER_INVESTIGATION']:,}")
            r[5].metric("Confirmed / dismissed", f"{alerts['CONFIRMED_FRAUD']} / {alerts['DISMISSED']}")
            dist = pd.DataFrame([{"category": k, "transactions": v} for k, v in cat.items()])
            fig = px.bar(dist, x="category", y="transactions", color="category", log_y=True,
                         category_orders={"category": ["LOW", "MEDIUM", "HIGH", "CRITICAL"]},
                         color_discrete_map={"LOW": "#6c9a6c", "MEDIUM": "#e0b040", "HIGH": "#e07030",
                                             "CRITICAL": "#c03030"})
            fig.update_layout(height=280, showlegend=False, margin={"l": 10, "r": 10, "t": 10, "b": 10})
            st.plotly_chart(fig, width="stretch")
            st.caption(f"Model: {risk['model_version'] or 'none (rules only)'} · risk config v{risk['config_version']}"
                       " · log scale")

    left, right = st.columns([2, 1])
    with left:
        st.subheader("Daily transaction volume")
        daily = pd.DataFrame(stats["daily"])
        if not daily.empty:
            fig = px.area(daily, x="day", y="count", labels={"day": "Date", "count": "Transactions"})
            fig.update_layout(height=320, margin={"l": 10, "r": 10, "t": 10, "b": 10})
            st.plotly_chart(fig, width="stretch")
    with right:
        st.subheader("By transaction type")
        by_type = pd.DataFrame(stats["by_type"])
        if not by_type.empty:
            fig = px.pie(by_type, names="transaction_type", values="count", hole=0.45)
            fig.update_layout(height=320, margin={"l": 10, "r": 10, "t": 10, "b": 10})
            st.plotly_chart(fig, width="stretch")

    st.subheader("Synthetic fraud scenarios (ground-truth labels)")
    st.caption("Labels exist only for training and evaluation. They are never used as scoring inputs.")
    patterns = pd.DataFrame(
        [{"pattern": k, "transactions": v} for k, v in summary["fraud_patterns"].items() if k != "NONE"]
    )
    if not patterns.empty:
        fig = px.bar(patterns.sort_values("transactions"), x="transactions", y="pattern", orientation="h")
        fig.update_layout(height=300, margin={"l": 10, "r": 10, "t": 10, "b": 10})
        st.plotly_chart(fig, width="stretch")
