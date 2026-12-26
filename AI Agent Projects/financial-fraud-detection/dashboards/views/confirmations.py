"""Customer Confirmations (Simulation): held payments and the in-app "Was this you?" simulator.

Nothing is sent to a real customer. The simulator tab plays the customer's banking app.
"""

from __future__ import annotations

from typing import Any

import pandas as pd
import streamlit as st

from dashboards.api_client import ApiError, SessionExpired, UserApi

STATUSES = ["", "PENDING", "EXPIRED", "CONFIRMED", "REJECTED", "RELEASED", "KEPT"]
STATUS_LABELS = {"PENDING": "Waiting for customer", "EXPIRED": "No answer (expired)",
                 "CONFIRMED": "Customer: it was me", "REJECTED": "Customer: not me",
                 "RELEASED": "Released by analyst", "KEPT": "Hold kept by analyst"}


def _call(fn):  # type: ignore[no-untyped-def]
    try:
        return fn()
    except SessionExpired:
        raise
    except ApiError as exc:
        st.error(str(exc))
        return None


def holds_frame(items: list[dict[str, Any]]) -> pd.DataFrame:
    df = pd.DataFrame(items)
    if df.empty:
        return df
    df["confirmation"] = df["status"].map(lambda s: STATUS_LABELS.get(s, s))
    return df[["confirmation", "transaction_status", "transaction_id", "customer_id", "amount", "currency",
               "risk_score", "risk_category", "alert_status", "created_at", "expires_at", "answered_at"]]


def render(api: UserApi) -> None:
    st.title("Customer Confirmations (Simulation)")
    st.caption("CRITICAL transactions are put on HOLD when they arrive and the customer gets a simulated "
               "\"Was this you?\" message. Yes releases the payment; No freezes it, blocks the card (or payee) and "
               "opens a case. No message is sent to anyone; all effects are simulated.")
    if api.auth.can("transactions:ingest"):
        held, inbox = st.tabs(["Held payments", "Customer inbox (simulator)"])
        with held:
            _held(api)
        with inbox:
            _inbox(api)
    else:
        _held(api)


def _held(api: UserApi) -> None:
    c1, c2 = st.columns([1, 3])
    status = c1.selectbox("Confirmation status", STATUSES, format_func=lambda s: STATUS_LABELS.get(s, "All"),
                          key="held-status")
    result = _call(lambda: api.confirmations(status=status, limit=200))
    if result is None:
        return
    counts = result.get("counts", {})
    m = st.columns(4)
    m[0].metric("Waiting for customer", counts.get("PENDING", 0))
    m[1].metric("No answer", counts.get("EXPIRED", 0))
    m[2].metric("Released (customer/analyst)", counts.get("CONFIRMED", 0) + counts.get("RELEASED", 0))
    m[3].metric("Blocked / kept", counts.get("REJECTED", 0) + counts.get("KEPT", 0))
    items = result["items"]
    if not items:
        st.info("No held payments match.")
        return
    st.dataframe(holds_frame(items), hide_index=True, width="stretch")
    labels = {i["id"]: f"{i['transaction_id']} · {i['amount']:,.2f} {i['currency']} · "
                       f"{STATUS_LABELS.get(i['status'], i['status'])}" for i in items}
    chosen = c2.selectbox("Open", list(labels), format_func=labels.get, index=None, placeholder="Choose a payment",
                          key="held-open")
    if chosen:
        _held_detail(api, next(i for i in items if i["id"] == chosen))


def _held_detail(api: UserApi, item: dict[str, Any]) -> None:
    st.divider()
    st.subheader(f"{item['transaction_id']} · {item['transaction_status']}")
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Confirmation", STATUS_LABELS.get(item["status"], item["status"]))
    m2.metric("Risk", f"{item['risk_score']:.0f} {item['risk_category']}" if item.get("risk_score") is not None
              else "-")
    m3.metric("Alert", item.get("alert_status") or "-")
    m4.metric("Customer", item["customer_id"])
    st.markdown("**Message shown to the customer (simulated)**")
    st.info(item["message"])
    result = item.get("result") or {}
    if result.get("case_number"):
        st.success(f"Case opened: {result['case_number']} (see Investigations). "
                   "Customer-authorised actions are in the Approval Queue as EXECUTED.")
    if result.get("actions"):
        st.dataframe(pd.DataFrame(result["actions"]), hide_index=True, width="stretch")
    if item.get("resolution_comment"):
        st.markdown(f"**Analyst comment:** {item['resolution_comment']}")

    if not item.get("can_resolve"):
        return
    if not api.auth.can("alerts:triage"):
        st.info("You can view held payments but not release them.")
        return
    with st.form(f"resolve-{item['id']}", clear_on_submit=True):
        comment = st.text_area("Comment (required)", max_chars=2000)
        b1, b2 = st.columns(2)
        release = b1.form_submit_button("Release payment", type="primary")
        keep = b2.form_submit_button("Keep on hold")
    if release or keep:
        if len(comment.strip()) < 5:
            st.error("Write a comment of at least 5 characters.")
        elif _call(lambda: api.resolve_hold(item["id"], "RELEASE" if release else "KEEP", comment.strip())):
            st.success("Released" if release else "Hold kept")
            st.rerun()


def _inbox(api: UserApi) -> None:
    st.caption("Plays the customer's banking app. Pick a customer and answer as them. Each message can be "
               "answered once; unanswered messages expire and stay on hold for an analyst.")
    customer = st.text_input("Customer ID (blank = all customers)", max_chars=36, key="inbox-customer").strip()
    result = _call(lambda: api.simulator_inbox(customer_id=customer, limit=100))
    if result is None:
        return
    items = result["items"]
    pending = [i for i in items if i["status"] == "PENDING"]
    if not pending:
        st.info("No messages waiting. Submit a CRITICAL transaction to see one here.")
    for i in pending:
        with st.container(border=True):
            st.markdown(f"**{i['customer_id']}** · expires {str(i['expires_at'])[:16].replace('T', ' ')} UTC")
            st.write(i["message"])
            b1, b2 = st.columns(2)
            yes = b1.button("Yes, it was me", key=f"yes-{i['id']}", type="primary")
            no = b2.button("No, it wasn't me", key=f"no-{i['id']}")
            if yes or no:
                done = _call(lambda i=i, yes=yes: api.simulator_answer(i["id"], "YES" if yes else "NO"))
                if done:
                    st.success(f"Answer recorded: {STATUS_LABELS.get(done['status'], done['status'])}. "
                               f"Transaction is now {done['transaction_status']}.")
                    st.rerun()
    answered = [i for i in items if i["status"] != "PENDING"]
    if answered:
        with st.expander(f"Earlier messages ({len(answered)})"):
            st.dataframe(holds_frame(answered), hide_index=True, width="stretch")
