"""Agent investigations: case list, run progress, report, timeline, evidence, approvals and notes.

Runs execute in the API's background; this page only reads progress (one row per agent attempt)
and refreshes on request. Proposed actions are PENDING approval requests: nothing is executed here.
"""

from __future__ import annotations

from typing import Any

import pandas as pd
import streamlit as st

from dashboards.api_client import ApiError, SessionExpired, UserApi
from dashboards.views import network

AGENT_ORDER = ["supervisor", "transaction_analysis", "customer_behaviour", "fraud_risk", "knowledge_graph",
               "investigation", "compliance", "reporting", "action_proposal"]
STATUSES = ["", "RUNNING", "COMPLETED", "PARTIAL", "FAILED", "OPEN", "IN_PROGRESS", "AWAITING_APPROVAL", "CLOSED"]
RUN_BADGE = {"RUNNING": "🔄", "COMPLETED": "✅", "PARTIAL": "⚠️", "FAILED": "❌", "PENDING": "⏳"}
SELECTED_KEY = "investigation_selected"


def _call(fn):  # type: ignore[no-untyped-def]
    try:
        return fn()
    except SessionExpired:
        raise
    except ApiError as exc:
        st.error(str(exc))
        return None


def run_progress(executions: list[dict[str, Any]], run: int) -> tuple[int, int, list[str]]:
    """(finished agents, planned agents, names still running) for one run."""
    current = [e for e in executions if e["run"] == run]
    finished = {e["agent"] for e in current if e["status"] in ("SUCCEEDED", "SKIPPED", "FAILED")}
    running = sorted({e["agent"] for e in current if e["status"] == "RUNNING"} - finished)
    return len(finished & set(AGENT_ORDER)), len(AGENT_ORDER), running


def executions_frame(executions: list[dict[str, Any]]) -> pd.DataFrame:
    df = pd.DataFrame(executions)
    if df.empty:
        return df
    df["seconds"] = (df["duration_ms"].fillna(0) / 1000).round(1)
    df["llm"] = df.apply(lambda r: f"{r['llm_provider']}/{r['llm_model']}" if r["llm_provider"] else "-", axis=1)
    df["tokens"] = df.apply(lambda r: f"{r['input_tokens'] or 0}/{r['output_tokens'] or 0}"
                            if r["llm_provider"] else "", axis=1)
    cols = [c for c in ("case_number", "run", "agent", "attempt", "status", "seconds", "llm", "tokens", "is_mock",
                        "error", "started_at") if c in df.columns]
    return df[cols]


def render(api: UserApi) -> None:
    st.title("Investigations")
    st.caption("AI agents prepare the analysis. Scores are deterministic; narratives are drafts that an analyst "
               "must review. Proposed actions wait for human approval.")
    c1, c2 = st.columns([1, 3])
    status = c1.selectbox("Status", STATUSES)
    result = _call(lambda: api.investigations(status=status, limit=100))
    if result is None:
        return
    st.caption(f"{result['total']:,} investigations")
    if result["items"]:
        df = pd.DataFrame(result["items"])
        df["run"] = df["run_status"].map(lambda s: f"{RUN_BADGE.get(s, '')} {s}")
        st.dataframe(df[["case_number", "status", "run", "run_count", "risk_score", "risk_category", "transaction_id",
                         "customer_id", "amount", "updated_at"]], hide_index=True, width="stretch",
                     column_config={"risk_score": st.column_config.ProgressColumn("Score", min_value=0,
                                                                                  max_value=100, format="%.0f"),
                                    "amount": st.column_config.NumberColumn("Amount", format="$%.2f")})
    elif api.auth.can("investigations:read"):
        st.info("No investigations yet. Start one from the Fraud Alerts page.")
    else:
        st.info("No investigations are assigned to you.")

    labels = {r["id"]: f"{r['case_number']} · {r['risk_category']} · {r['transaction_id']}" for r in result["items"]}
    preselected = st.session_state.get(SELECTED_KEY)
    if preselected and preselected not in labels:
        labels[preselected] = "Selected investigation"
    ids = list(labels)
    inv_id = c2.selectbox("Open investigation", ids, format_func=labels.get,
                          index=ids.index(preselected) if preselected in ids else None,
                          placeholder="Choose an investigation")
    if inv_id:
        st.session_state[SELECTED_KEY] = inv_id
        _detail(api, inv_id)

    if api.auth.can("investigations:read"):
        with st.expander("Agent monitoring (recent agent runs, all cases)"):
            rows = _call(lambda: api.agent_executions(limit=200))
            if rows:
                df = executions_frame(rows)
                failed = int((df["status"] == "FAILED").sum())
                m1, m2, m3 = st.columns(3)
                m1.metric("Agent attempts", len(df))
                m2.metric("Failed", failed)
                m3.metric("Mock LLM used", int(df["is_mock"].fillna(False).sum()))
                st.dataframe(df, hide_index=True, width="stretch")
            else:
                st.caption("No agent runs yet.")


def confirmation_banner(c: dict | None) -> None:  # type: ignore[type-arg]
    """Customer confirmation state of the case's transaction (also used by the Approval Queue)."""
    if not c:
        return
    text = f"**Customer confirmation (simulation):** {c['label']} · transaction {c['transaction_status']}"
    if c.get("waiting"):
        st.warning(text + f" · answer due by {str(c['expires_at'])[:16].replace('T', ' ')} UTC. "
                   "The customer may still confirm or reject it; consider waiting before approving a freeze.")
    elif c["status"] == "REJECTED":
        st.error(text)
    else:
        st.info(text)


def _detail(api: UserApi, inv_id: str) -> None:
    d = _call(lambda: api.investigation(inv_id))
    if d is None:
        return
    report = d.get("report") or {}
    st.divider()
    st.subheader(f"{d['case_number']}  ·  {d['status']}  ·  {RUN_BADGE.get(d['run_status'], '')} {d['run_status']}")
    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Risk score", f"{d['alert']['risk_score']:.0f}", d["alert"]["risk_category"], delta_color="off")
    m2.metric("Likely scenario (AI)", report.get("likely_scenario", "-"))
    m3.metric("Rule-based scenario", report.get("rule_based_scenario") or "-")
    m4.metric("Confidence (AI)", report.get("confidence") or "-")
    m5.metric("Runs", d["run_count"])
    if report.get("rule_based_scenario") and report.get("likely_scenario") not in (
            None, "UNKNOWN", report["rule_based_scenario"]):
        st.warning("The AI scenario differs from the rule-based one. Check the evidence before deciding.")
    confirmation_banner(d.get("customer_confirmation"))

    b1, b2, _ = st.columns([1, 1, 4])
    if b1.button("Refresh", key=f"refresh-{inv_id}"):
        st.rerun()
    if api.auth.can("investigations:run") and d["run_status"] != "RUNNING" and d["status"] != "CLOSED":
        if b2.button("Re-run agents", key=f"rerun-{inv_id}") and _call(lambda: api.rerun_investigation(inv_id)):
            st.success("Run started. Use Refresh to follow progress.")
            st.rerun()

    if d["run_status"] == "RUNNING":
        done, total, running = run_progress(d["executions"], d["run_count"])
        st.progress(done / total, text=f"{done}/{total} agents finished"
                    + (f" · running: {', '.join(running)}" if running else ""))
        st.caption("Local LLMs on CPU take a few minutes per agent. Press Refresh to update.")
    if d.get("run_error"):
        st.error(f"Run error: {d['run_error']}")

    tabs = st.tabs(["Report", "Timeline", "Evidence", "Agents", "Approvals", "Notes", "History"])
    with tabs[0]:
        _report(report)
    with tabs[1]:
        timeline = report.get("timeline") or []
        if timeline:
            st.dataframe(pd.DataFrame(timeline), hide_index=True, width="stretch")
        else:
            st.caption("The timeline appears when the reporting agent has run.")
    with tabs[2]:
        _evidence(d["evidence"])
    with tabs[3]:
        df = executions_frame(d["executions"])
        if df.empty:
            st.caption("No agent has run yet.")
        else:
            st.dataframe(df, hide_index=True, width="stretch")
            with st.expander("Agent findings (raw)"):
                for e in d["executions"]:
                    if e["run"] == d["run_count"] and e.get("findings"):
                        st.markdown(f"**{e['agent']}** (attempt {e['attempt']})")
                        st.json(e["findings"], expanded=False)
    with tabs[4]:
        _approvals(api, d)
    with tabs[5]:
        _notes(api, d)
    with tabs[6]:
        history = _call(lambda: api.investigation_history(inv_id)) or []
        if history:
            st.dataframe(pd.DataFrame(history)[["at", "action", "actor", "outcome", "entity_type", "entity_id"]],
                         hide_index=True, width="stretch")
        else:
            st.caption("No history yet.")

    if api.auth.can("investigations:run"):
        _assign(api, d)


def _report(report: dict[str, Any]) -> None:
    if not report:
        st.caption("No report yet.")
        return
    st.markdown(f"### {report.get('title', 'Report')}")
    st.write(report.get("executive_summary", ""))
    if report.get("deterministic_summary") and report["deterministic_summary"] != report.get("executive_summary"):
        st.caption(f"Deterministic summary: {report['deterministic_summary']}")
    left, right = st.columns(2)
    with left:
        for title, key in (("Key findings", "key_findings"), ("Missing information", "missing_information")):
            if report.get(key):
                st.markdown(f"**{title}**")
                st.markdown("\n".join(f"- {x}" for x in report[key]))
    with right:
        for title, key in (("Analyst recommendations", "analyst_recommendations"), ("Next steps", "next_steps")):
            if report.get(key):
                st.markdown(f"**{title}**")
                st.markdown("\n".join(f"- {x}" for x in report[key]))
    agents = report.get("agents") or {}
    if agents.get("failed"):
        st.warning(f"Agents that failed: {', '.join(agents['failed'])}")
    if report.get("warnings"):
        with st.expander(f"Warnings ({len(report['warnings'])})"):
            st.markdown("\n".join(f"- {w}" for w in report["warnings"]))
    with st.expander("Sections (structured findings)"):
        st.json(report.get("sections", {}), expanded=False)
    st.caption(report.get("disclaimer", ""))


def _evidence(evidence: list[dict[str, Any]]) -> None:
    if not evidence:
        st.caption("No evidence recorded yet.")
        return
    df = pd.DataFrame(evidence)
    st.dataframe(df[["type", "source", "title", "created_at"]], hide_index=True, width="stretch")
    choice = st.selectbox("Show evidence", range(len(evidence)), index=None,
                          format_func=lambda i: f"{evidence[i]['type']} · {evidence[i]['title']}")
    graph = next((e for e in evidence if e["type"] == "GRAPH"), None)
    if graph and (graph["content"] or {}).get("subgraph"):
        with st.expander("Entity network (knowledge graph)", expanded=False):
            network.network_findings(graph["content"], key=f"inv-graph-{graph['id']}")
    if choice is not None:
        st.json(evidence[choice]["content"], expanded=True)


PROPOSABLE = ["FREEZE_TRANSACTION", "BLOCK_CARD", "BLOCK_BENEFICIARY", "BLOCK_ACCOUNT"]


def _approvals(api: UserApi, d: dict[str, Any]) -> None:
    approvals = d["approval_requests"]
    if approvals:
        st.dataframe(pd.DataFrame(approvals)[["action_type", "target_type", "target_id", "status", "justification",
                                              "requested_by", "created_at"]], hide_index=True, width="stretch")
        st.caption("Decide pending requests on the Approval Queue page (another user must approve what you "
                   "requested). Executed actions are simulated.")
    else:
        st.caption("No actions requested. Agents only propose actions for HIGH or CRITICAL risk.")
    if d["status"] == "CLOSED":
        st.info(f"Closed as {d.get('outcome') or '-'}.")
        return
    if not api.auth.can("investigations:recommend"):
        return
    left, right = st.columns(2)
    with left, st.form(f"propose-{d['id']}", clear_on_submit=True):
        st.markdown("**Request an action**")
        action = st.selectbox("Action", PROPOSABLE)
        why = st.text_area("Justification", max_chars=2000, key=f"why-{d['id']}")
        st.caption("The target is taken from the alerted transaction.")
        if st.form_submit_button("Submit for approval"):
            if len(why.strip()) < 5:
                st.error("Write a justification of at least 5 characters.")
            elif _call(lambda: api.propose_action(d["id"], action, why.strip())):
                st.success("Request submitted")
                st.rerun()
    with right, st.form(f"close-{d['id']}", clear_on_submit=True):
        st.markdown("**Request closure**")
        outcome = st.selectbox("Outcome", ["CONFIRMED_FRAUD", "FALSE_POSITIVE"])
        comment = st.text_area("Conclusion", max_chars=2000, key=f"close-why-{d['id']}")
        st.caption("Needs all action requests decided, and approval by another user.")
        if st.form_submit_button("Request closure"):
            if len(comment.strip()) < 5:
                st.error("Write a conclusion of at least 5 characters.")
            elif _call(lambda: api.request_close(d["id"], outcome, comment.strip())):
                st.success("Closure requested")
                st.rerun()


def _notes(api: UserApi, d: dict[str, Any]) -> None:
    for note in d.get("notes") or []:
        st.markdown(f"**{note['author']}** · {note['at'][:16].replace('T', ' ')}")
        st.write(note["text"])
    if api.auth.can("investigations:note"):
        with st.form(f"note-{d['id']}", clear_on_submit=True):
            text = st.text_area("Add a note", max_chars=4000)
            if st.form_submit_button("Save note") and text.strip():
                if len(text.strip()) < 3:
                    st.error("Notes need at least 3 characters.")
                elif _call(lambda: api.add_investigation_note(d["id"], text.strip())):
                    st.success("Note saved")
                    st.rerun()


def _assign(api: UserApi, d: dict[str, Any]) -> None:
    with st.expander("Assign investigator"):
        st.caption(f"Currently assigned to: {d.get('assigned_to_id') or 'nobody'}")
        options: dict[str, str] = {}
        if api.auth.can("users:manage"):
            users = _call(api.users) or {"items": []}
            options = {u["id"]: f"{u['username']} ({', '.join(u['roles'])})" for u in users["items"]
                       if u.get("is_active") and set(u["roles"]) & {"INVESTIGATOR", "FRAUD_ANALYST", "ADMIN"}}
        with st.form(f"assign-{d['id']}"):
            if options:
                user_id = st.selectbox("Investigator", ["", *options], format_func=lambda k: options.get(k, "Unassign"))
            else:
                user_id = st.text_input("Investigator user ID (blank to unassign)", max_chars=36)
            if st.form_submit_button("Assign") and _call(
                    lambda: api.assign_investigation(d["id"], user_id.strip() or None)):
                st.success("Assignment updated")
                st.rerun()
