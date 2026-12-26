"""Audit log viewer (``audit:read``). Read-only; details never contain passwords, tokens or query text."""

from __future__ import annotations

from datetime import datetime, time, timedelta

import pandas as pd
import streamlit as st

from dashboards.api_client import ApiError, SessionExpired, UserApi

PAGE = 200


def _call(fn):  # type: ignore[no-untyped-def]
    try:
        return fn()
    except SessionExpired:
        raise
    except ApiError as exc:
        st.error(str(exc))
        return None


def render(api: UserApi) -> None:
    st.title("Audit Log")
    st.caption("Every login, permission decision, agent tool call, approval decision and simulated execution.")
    actions = _call(api.audit_actions) or []
    c1, c2, c3, c4 = st.columns(4)
    action = c1.selectbox("Action", ["", *actions], format_func=lambda a: a or "All")
    outcome = c2.selectbox("Outcome", ["", "SUCCESS", "FAILURE", "ALLOWED", "DENIED"], format_func=lambda o: o or "All")
    entity_id = c3.text_input("Entity ID", max_chars=64)
    actor_id = c4.text_input("Actor ID", max_chars=64)
    d1, d2, d3 = st.columns(3)
    since = d1.date_input("From", value=datetime.now().date() - timedelta(days=7))
    until = d2.date_input("To", value=datetime.now().date())
    page = d3.number_input("Page", min_value=1, value=1, step=1)
    result = _call(lambda: api.audit_log(
        action=action, outcome=outcome, entity_id=entity_id.strip(), actor_id=actor_id.strip(),
        since=datetime.combine(since, time.min).isoformat(), until=datetime.combine(until, time.max).isoformat(),
        limit=PAGE, offset=(int(page) - 1) * PAGE))
    if result is None:
        return
    st.caption(f"{result['total']:,} event(s)")
    df = pd.DataFrame(result["items"])
    if df.empty:
        st.info("No events match.")
        return
    df["details"] = df["details"].map(lambda d: ", ".join(f"{k}={v}" for k, v in (d or {}).items())[:200])
    st.dataframe(df[["at", "action", "outcome", "actor_type", "actor_id", "entity_type", "entity_id", "ip_address",
                     "details"]], hide_index=True, width="stretch")
    st.download_button("Download this page as CSV", df.to_csv(index=False).encode(), "audit_log.csv", "text/csv")
