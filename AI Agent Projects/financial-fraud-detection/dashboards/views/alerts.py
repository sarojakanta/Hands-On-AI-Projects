"""Fraud alert queue: list, explain, triage. The API enforces who may change an alert."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from dashboards.api_client import ApiError, SessionExpired, UserApi
from dashboards.views import risk_widgets
from dashboards.views.investigations import SELECTED_KEY

STATUSES = ["", "OPEN", "UNDER_INVESTIGATION", "DISMISSED", "CONFIRMED_FRAUD"]
CATEGORIES = ["", "CRITICAL", "HIGH", "MEDIUM", "LOW"]
NEXT_STATUSES = {
    "OPEN": ["UNDER_INVESTIGATION", "DISMISSED", "CONFIRMED_FRAUD"],
    "UNDER_INVESTIGATION": ["OPEN", "DISMISSED", "CONFIRMED_FRAUD"],
    "DISMISSED": ["OPEN"],
    "CONFIRMED_FRAUD": [],
}


def _call(fn):  # type: ignore[no-untyped-def]
    try:
        return fn()
    except SessionExpired:
        raise
    except ApiError as exc:
        st.error(str(exc))
        return None


def render(api: UserApi) -> None:
    st.title("Fraud Alerts")
    c1, c2, c3, c4, c5 = st.columns(5)
    txn_id = c1.text_input("Transaction ID", max_chars=36, help="Any part of the ID, e.g. 64844F")
    status = c2.selectbox("Status", STATUSES, index=1, help="Set to blank to see every status")
    category = c3.selectbox("Risk category", CATEGORIES)
    customer = c4.text_input("Customer ID", max_chars=36)
    page = c5.number_input("Page", min_value=1, value=1, step=1)
    result = _call(lambda: api.alerts(status=status, category=category, customer_id=customer.strip(),
                                      transaction_id=txn_id.strip(), limit=100, offset=(int(page) - 1) * 100))
    if result is None:
        return
    st.caption(f"{result['total']:,} alerts")
    df = pd.DataFrame(result["items"])
    if df.empty:
        st.info("No alerts match. If nothing has been scored yet, an admin can run `python -m app.cli train-model`.")
        return
    df["amount"] = df["amount"].astype(float)
    df["rules"] = df["triggered_rules"].apply(lambda r: ", ".join(c.split("_", 1)[0] for c in r))
    st.dataframe(
        df[["id", "risk_score", "risk_category", "status", "transaction_id", "customer_id", "amount",
            "transaction_type", "occurred_at", "rules"]],
        hide_index=True, width="stretch",
        column_config={"risk_score": st.column_config.ProgressColumn("Score", min_value=0, max_value=100,
                                                                     format="%.0f"),
                       "amount": st.column_config.NumberColumn("Amount", format="$%.2f")},
    )

    labels = {row["id"]: f"{row['risk_score']:.0f} · {row['risk_category']} · {row['transaction_id']} · "
                         f"{row['customer_id']}" for row in result["items"]}
    alert_id = st.selectbox("Open alert", list(labels), format_func=labels.get, index=None,
                            placeholder="Choose an alert to review")
    if not alert_id:
        return
    alert = _call(lambda: api.alert(alert_id))
    if alert is None:
        return

    st.divider()
    st.subheader(f"Alert on {alert['transaction_id']}  ·  {alert['status']}")
    risk_widgets.score_header(alert["risk_score"], alert["risk_category"], alert["rule_score"], alert["ml_score"],
                              alert["anomaly_score"])
    left, right = st.columns([3, 2])
    with left:
        st.markdown("**Why it was flagged**")
        risk_widgets.factors(alert["risk_factors"])
    with right:
        st.markdown("**Transaction**")
        st.json(alert["transaction"], expanded=False)
        st.caption(f"Model {alert['model_version'] or 'none'} · config v{alert['config_version']}")
        if api.auth.can("transactions:read") and alert["transaction"]:
            with st.expander("Customer behaviour"):
                profile = _call(lambda: api.customer_behaviour(alert["transaction"]["customer_id"]))
                if profile:
                    act = profile["activity"]
                    st.write(f"{profile['transaction_count']} transactions · night share "
                             f"{profile['night_share']:.0%} · {profile['distinct_devices']} devices")
                    st.write(f"Last {act['recent_days']} days vs previous {act['baseline_days']}: "
                             f"count x{act['count_change_ratio']}, amount x{act['amount_change_ratio']}")
                    st.write("Countries:", profile["countries"])
                    st.write("Failed logins (recent / total):",
                             f"{profile['logins']['failed_recent']} / {profile['logins']['failed_total']}")
                    st.json(profile["amounts_by_type"], expanded=False)

    if alert["history"]:
        st.markdown("**Status history**")
        st.dataframe(pd.DataFrame(alert["history"]), hide_index=True, width="stretch")

    options = NEXT_STATUSES.get(alert["status"], [])
    if api.auth.can("alerts:triage") and options:
        with st.form("triage", clear_on_submit=True):
            st.markdown("**Triage**")
            new_status = st.selectbox("New status", options)
            comment = st.text_area("Comment (required to dismiss or confirm)", max_chars=1000)
            if st.form_submit_button("Update alert", type="primary") and _call(
                    lambda: api.update_alert(alert_id, new_status, comment)):
                st.success(f"Alert set to {new_status}")
                st.rerun()
        st.caption("Blocking accounts or cards is not done here: those actions go through human approval (Phase 8).")

    if api.auth.can("investigations:run") and alert["status"] != "CONFIRMED_FRAUD":
        st.markdown("**AI investigation**")
        st.caption("Runs the agent workflow in the background (several minutes with a local LLM on CPU). "
                   "Agents only read data and prepare recommendations; actions need human approval.")
        if st.button("Start investigation", key=f"investigate-{alert_id}", type="primary"):
            started = _call(lambda: api.start_investigation(alert_id))
            if started:
                st.session_state[SELECTED_KEY] = started["id"]
                st.success(f"{started['case_number']} started (run {started['run_count']}). "
                           "Follow it on the Investigations page.")
