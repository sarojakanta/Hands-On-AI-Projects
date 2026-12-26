"""Approval queue: review proposed actions, approve or reject (four-eyes), retry failed executions.

Actions are simulated: approving changes status fields in this POC's synthetic database only.
"""

from __future__ import annotations

from typing import Any

import pandas as pd
import streamlit as st

from dashboards.api_client import ApiError, SessionExpired, UserApi
from dashboards.views.investigations import confirmation_banner

STATUSES = ["PENDING", "APPROVED", "EXECUTED", "REJECTED", ""]
ACTION_LABELS = {"FREEZE_TRANSACTION": "Freeze transaction", "BLOCK_CARD": "Block card",
                 "BLOCK_BENEFICIARY": "Block payee", "BLOCK_ACCOUNT": "Block account",
                 "CLOSE_INVESTIGATION": "Close investigation"}


def _call(fn):  # type: ignore[no-untyped-def]
    try:
        return fn()
    except SessionExpired:
        raise
    except ApiError as exc:
        st.error(str(exc))
        return None


def queue_frame(items: list[dict[str, Any]]) -> pd.DataFrame:
    df = pd.DataFrame(items)
    if df.empty:
        return df
    df["action"] = df["action_type"].map(lambda a: ACTION_LABELS.get(a, a))
    return df[["status", "action", "target_type", "target_id", "requested_by", "created_at", "decided_at",
               "execution_error"]]


def render(api: UserApi) -> None:
    st.title("Approval Queue")
    st.caption("Restrictive actions proposed by agents or analysts. Nothing happens until a human approves; "
               "the person who requested an action cannot approve it (four-eyes). All actions are simulated.")
    c1, c2 = st.columns([1, 3])
    status = c1.selectbox("Status", STATUSES, format_func=lambda s: s or "All")
    result = _call(lambda: api.approvals(status=status, limit=200))
    if result is None:
        return
    items = result["items"]
    st.caption(f"{result['total']:,} request(s)")
    if not items:
        st.info("Nothing to review." if status == "PENDING" else "No requests match.")
        return
    st.dataframe(queue_frame(items), hide_index=True, width="stretch")
    labels = {a["id"]: f"{ACTION_LABELS.get(a['action_type'], a['action_type'])} · {a['target_id']} · {a['status']}"
              for a in items}
    approval_id = c2.selectbox("Open request", list(labels), format_func=labels.get, index=None,
                               placeholder="Choose a request")
    if approval_id:
        _detail(api, approval_id)


def _detail(api: UserApi, approval_id: str) -> None:
    a = _call(lambda: api.approval(approval_id))
    if a is None:
        return
    st.divider()
    st.subheader(f"{ACTION_LABELS.get(a['action_type'], a['action_type'])}: {a['target_type']} {a['target_id']}")
    inv = a.get("investigation") or {}
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Status", a["status"])
    m2.metric("Case", inv.get("case_number") or "-")
    m3.metric("Risk", f"{inv['risk_score']:.0f} {inv['risk_category']}" if inv.get("risk_score") is not None else "-")
    m4.metric("Scenario (AI)", inv.get("likely_scenario") or "-")
    confirmation_banner(a.get("customer_confirmation"))
    st.markdown(f"**Justification** ({a['requested_by']}"
                + (f", for {a['requested_by_username']}" if a.get("requested_by_username") else "") + ")")
    st.write(a["justification"] or "-")
    if inv.get("summary"):
        with st.expander("Case summary"):
            st.write(inv["summary"])
    left, right = st.columns(2)
    with left:
        st.markdown("**Target now**")
        st.json(a.get("target_state") or {"note": "target not found"}, expanded=True)
    with right:
        if a.get("decided_at"):
            st.markdown(f"**Decision** by {a.get('decided_by_username') or a['decided_by_id']} at "
                        f"{str(a['decided_at'])[:16].replace('T', ' ')}")
            st.write(a.get("decision_comment") or "")
        if a.get("execution_result"):
            st.markdown("**Simulated effect**")
            st.json(a["execution_result"], expanded=False)
        if a.get("execution_error"):
            st.error(f"Execution failed: {a['execution_error']}")

    if a["status"] == "PENDING":
        if not api.auth.can("approvals:decide"):
            st.info("You can view the queue but not decide.")
        elif not a.get("can_decide"):
            st.warning(a.get("cannot_decide_reason") or "You cannot decide this request.")
        else:
            with st.form(f"decide-{approval_id}", clear_on_submit=True):
                comment = st.text_area("Decision comment (required)", max_chars=2000)
                b1, b2 = st.columns(2)
                approve = b1.form_submit_button("Approve and execute (simulated)", type="primary")
                reject = b2.form_submit_button("Reject")
            if approve or reject:
                if len(comment.strip()) < 5:
                    st.error("Write a comment of at least 5 characters.")
                else:
                    done = _call(lambda: api.decide_approval(approval_id, "APPROVE" if approve else "REJECT",
                                                             comment.strip()))
                    if done:
                        if done.get("execution_error"):
                            st.error(f"Approved, but execution failed: {done['execution_error']}")
                        else:
                            st.success(f"Request {done['status']}")
                        st.rerun()
    elif a["status"] == "APPROVED" and api.auth.can("approvals:decide"):
        if st.button("Retry execution", key=f"exec-{approval_id}") and _call(lambda: api.execute_approval(approval_id)):
            st.success("Executed")
            st.rerun()
