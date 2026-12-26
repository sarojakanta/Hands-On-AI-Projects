from __future__ import annotations

import pandas as pd
import streamlit as st

from dashboards.api_client import ApiError, SessionExpired, UserApi
from dashboards.views import risk_widgets

TRANSACTION_TYPES = ["", "TRANSFER", "WITHDRAWAL", "DEPOSIT", "CARD_PURCHASE", "ONLINE_PURCHASE", "BILL_PAYMENT"]
STATUSES = ["", "PENDING", "COMPLETED", "FLAGGED", "HELD", "FROZEN", "REVERSED"]
RISK_CATEGORIES = ["", "LOW", "MEDIUM", "HIGH", "CRITICAL"]
PAGE_SIZE = 100

COLUMNS = [
    "id", "customer_id", "account_id", "amount", "transaction_type", "channel", "beneficiary_id",
    "merchant_id", "city", "country", "occurred_at", "risk_score", "risk_category", "status",
]


def render(client: UserApi) -> None:
    st.title("Transaction Monitoring")

    with st.form("filters"):
        c1, c2, c3, c4 = st.columns(4)
        search = c1.text_input("Search (ID, customer, account, city)", max_chars=64)
        ttype = c2.selectbox("Type", TRANSACTION_TYPES)
        status = c3.selectbox("Status", STATUSES)
        risk = c4.selectbox("Risk category", RISK_CATEGORIES)
        c8, c5, c6, c7 = st.columns(4)
        transaction_id = c8.text_input("Transaction ID", max_chars=36, help="Any part of the ID, e.g. 64844F")
        customer_id = c5.text_input("Customer ID", max_chars=36)
        min_amount = c6.number_input("Min amount", min_value=0.0, value=0.0, step=100.0)
        max_amount = c7.number_input("Max amount (0 = no limit)", min_value=0.0, value=0.0, step=100.0)
        page = st.number_input("Page", min_value=1, value=1, step=1)
        st.form_submit_button("Apply filters")

    try:
        result = client.transactions(
            search=search,
            transaction_type=ttype,
            status=status,
            risk_category=risk,
            customer_id=customer_id,
            transaction_id=transaction_id.strip(),
            min_amount=min_amount or None,
            max_amount=max_amount or None,
            limit=PAGE_SIZE,
            offset=(int(page) - 1) * PAGE_SIZE,
        )
    except SessionExpired:
        raise
    except ApiError as exc:
        st.error(str(exc))
        return

    total = result["total"]
    st.caption(f"{total:,} matching transactions · page {int(page)} of {max(1, -(-total // PAGE_SIZE))}")
    df = pd.DataFrame(result["items"])
    if df.empty:
        st.info("No transactions match the filters.")
        return
    df["amount"] = df["amount"].astype(float)
    df["occurred_at"] = pd.to_datetime(df["occurred_at"])
    st.dataframe(
        df[COLUMNS],
        width="stretch",
        hide_index=True,
        column_config={
            "amount": st.column_config.NumberColumn("Amount", format="$%.2f"),
            "risk_score": st.column_config.NumberColumn("Risk score", format="%.0f"),
            "occurred_at": st.column_config.DatetimeColumn("Occurred at", format="YYYY-MM-DD HH:mm"),
        },
    )
    st.caption("Filter by risk category to find suspicious transactions. Unscored transactions show no risk score.")

    if not client.auth.can("alerts:read"):
        return
    st.subheader("Explain a transaction")
    choice = st.selectbox("Transaction", list(df["id"]), index=None, placeholder="Pick a transaction on this page")
    manual = st.text_input("...or enter a transaction ID", max_chars=36)
    txn_id = (manual.strip() or choice) if (manual.strip() or choice) else None
    if txn_id:
        try:
            risk = client.transaction_risk(txn_id)
        except SessionExpired:
            raise
        except ApiError as exc:
            st.error(str(exc))
            return
        risk_widgets.score_header(risk["score"], risk["category"], risk["rule_score"], risk["ml_score"],
                                  risk["anomaly_score"])
        risk_widgets.factors(risk["factors"])
