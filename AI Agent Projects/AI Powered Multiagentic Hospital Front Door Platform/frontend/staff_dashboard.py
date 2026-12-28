"""Hospital Staff Portal (Streamlit, multi-page).

URL:  http://<host>:<port>/staff   (start_app.bat sets --server.baseUrlPath staff)
Pages: /staff/ (overview), /staff/appointments, /staff/approvals, /staff/appointment-exceptions,
       /staff/insurance, /staff/support-tickets, /staff/handoff-queue, /staff/audit-log,
       /staff/knowledge-base (admin)

Navigation is built from the ``capabilities`` returned by /staff/me, so each role only gets the
pages, buttons and decision forms it can use. The backend still checks every request.
"""
import html
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import streamlit as st  # noqa: E402

from frontend.api_client import ApiClient, ApiError  # noqa: E402
from frontend.components.branding import apply_theme, footer, header, page_title, sidebar_brand  # noqa: E402
from frontend.components.browser_session import BrowserSession  # noqa: E402
from frontend.components.common import badge, fmt_time  # noqa: E402
from frontend.components.side_panel import (  # noqa: E402
    alert_tone, card, layout, panel_title, remember_choice, restore_choice,
)

PANEL_COOKIE = "sgen_staff_panel"

st.set_page_config(page_title=page_title("Staff Portal"), page_icon="🩺", layout="wide",
                   initial_sidebar_state="expanded")
apply_theme("staff")
for key, value in {"staff_token": None, "staff": None, "notice": None}.items():
    st.session_state.setdefault(key, value)

# A browser refresh starts a new Streamlit session: restore the sign-in from the server-side store.
# The token is re-validated by /staff/me below; an expired or invalid token signs the user out.
BROWSER = BrowserSession("sgen_staff_sid", "staff")
if not st.session_state.staff_token:
    _saved = BROWSER.restore()
    if _saved and _saved.get("staff_token"):
        st.session_state.staff_token, st.session_state.staff = _saved["staff_token"], _saved.get("staff")

# Every page's URL under /staff. A signed-out visitor opening one of them is sent to /staff/login?next=<slug>
# and returned there after signing in. Only these values are accepted for "next" (no open redirect).
PAGE_SLUGS = ("appointments", "approvals", "appointment-exceptions", "insurance", "support-tickets",
              "handoff-queue", "knowledge-base", "audit-log")

APPOINTMENT_TYPES = ["late_cancellation", "late_reschedule", "appointment_conflict"]
APPOINTMENT_STATUSES = ["confirmed", "held", "cancelled", "rescheduled", "completed", "no_show", "expired"]
ROLE_TITLES = {"admin": "Administrator", "approver": "Approver", "support": "Support desk",
               "insurance_desk": "Insurance desk"}
KB_TYPES = {"FAQ": "faq", "Policy": "policy"}
ORIGIN_LABELS = {"bundled": "Bundled", "upload": "Uploaded", "disk": "Server folder", "url": "Web link"}


def api() -> ApiClient:
    return ApiClient(token=st.session_state.staff_token)


def logout() -> None:
    BROWSER.clear()  # forget the saved sign-in for this browser
    panel_open = st.session_state.get("panel_open")  # a display preference, kept across sign-out
    for key in list(st.session_state.keys()):
        del st.session_state[key]
    if panel_open is not None:
        st.session_state.panel_open = panel_open
    st.session_state.signed_out = True  # land on a plain /staff/login, not "return to the page I was on"
    BROWSER.clear()  # keep the "delete cookie" flag after the reset, so the cookie is removed too


def call(fn):
    try:
        return fn()
    except ApiError as exc:
        if exc.status == 401:
            logout()
            st.session_state.notice = "Your staff session expired. Please sign in again."
            st.rerun()
        st.error(exc.message)
        return None


def section(title: str, subtitle: str = "") -> None:
    st.markdown(f'<div class="sg-section-title">{html.escape(title)}</div>'
                + (f'<div class="sg-muted">{html.escape(subtitle)}</div>' if subtitle else ""), unsafe_allow_html=True)


# ====================================================================== login
def login_page() -> None:
    _, mid, _ = st.columns([1, 1.3, 1])
    with mid:
        with st.container(border=True):
            section("Staff sign in", "For authorised hospital staff only.")
            if st.session_state.notice:
                st.warning(st.session_state.notice)
                st.session_state.notice = None
            with st.form("login"):
                email = st.text_input("Work e-mail")
                password = st.text_input("Password", type="password")
                if st.form_submit_button("Sign in", type="primary", width="stretch"):
                    try:
                        res = ApiClient().post("/staff/login", {"email": email, "password": password})
                        st.session_state.staff_token, st.session_state.staff = res["access_token"], res["staff"]
                        BROWSER.save({"staff_token": res["access_token"], "staff": res["staff"]},
                                     res.get("expires_in", 3600))
                        target = st.query_params.get("next", "")
                        if target in PAGE_SLUGS:
                            st.session_state.after_login = target
                        st.query_params.clear()
                        st.rerun()
                    except ApiError as exc:
                        st.error(exc.message)
            st.caption("Demo accounts: asha.verma (admin), dev.malhotra (approver), nisha.rao (support), "
                       "imran.sheikh (insurance desk) @greenfield-hospital.example · password: DEMO_STAFF_PASSWORD.")


def _redirect_to_login(slug: str = ""):
    def go() -> None:
        keep = slug and not st.session_state.pop("signed_out", False)
        st.switch_page(LOGIN_PAGE, query_params={"next": slug} if keep else None)

    go.__name__ = f"to_login_{slug.replace('-', '_') or 'home'}"
    return go


if not st.session_state.staff_token:
    # Signed out: /staff/login is the only page. /staff/ and every other page URL redirect to it.
    LOGIN_PAGE = st.Page(login_page, title="Sign in", icon=":material/login:", url_path="login")
    signed_out = [st.Page(_redirect_to_login(), title="Staff portal", url_path="home", default=True), LOGIN_PAGE]
    signed_out += [st.Page(_redirect_to_login(s), title=s, url_path=s) for s in PAGE_SLUGS]
    page = st.navigation(signed_out, position="hidden")
    if page.url_path != LOGIN_PAGE.url_path:
        page.run()  # a redirect: switch before drawing anything, so the address bar goes straight to /staff/login
    header("Staff Portal · Sign in")
    page.run()
    footer()
    BROWSER.render_cookie()
    st.stop()

# Re-read the profile every run so the role and capabilities always come from the server.
staff = call(lambda: api().get("/staff/me")) or st.session_state.staff
st.session_state.staff = staff
caps = staff["capabilities"]
can_decide_types = set(caps["decide_types"])


def can_decide(a: dict) -> bool:
    if a["type"] not in can_decide_types:
        return False
    return a["status"] == "pending" or (a["status"] == "escalated" and caps["decide_escalated"])


def my_queue() -> list[dict]:
    if not caps["view_approvals"]:
        return []
    return [a for a in call(lambda: api().get("/approvals", status=["pending", "escalated"])) or [] if can_decide(a)]


@st.cache_data(ttl=300, show_spinner=False)
def doctor_options() -> list[dict]:
    return ApiClient().get("/doctors", q="", limit=30)


@st.cache_data(ttl=300, show_spinner=False)
def department_options() -> list[str]:
    return [d["name"] for d in ApiClient().get("/departments") if d["accepts_appointments"]]


# ================================================================ components
def decision_form(a: dict, scope: str) -> None:
    """Approve / reject / modify / escalate. Shown only to roles allowed to decide this request type."""
    key = f"{scope}_{a['id']}"
    options = ["approve", "reject", "modify"] + (["escalate"] if a["status"] == "pending" else [])
    with st.form(key=f"decide_{key}"):
        decision = st.radio("Decision", options, horizontal=True, key=f"dec_{key}")
        reason = st.text_area("Reason (recorded in the audit trail)", key=f"reason_{key}")
        modified = None
        if a["type"] == "answer_review":
            answer = st.text_area("Answer to send to the visitor (used with approve/modify)", key=f"ans_{key}")
            if answer.strip():
                modified = {"answer": answer.strip()}
                if decision == "approve":
                    decision = "modify"
        elif a["type"] == "late_reschedule":
            new_slot = st.text_input("Different slot id (only for 'modify')", key=f"slot_{key}")
            if decision == "modify" and new_slot.strip().isdigit():
                modified = {**a["payload"], "new_slot_id": int(new_slot)}
        elif a["type"] == "insurance_exception":
            docs = st.text_input("Documents still required (comma separated, for 'modify')",
                                 value=", ".join(a["payload"].get("missing_documents", [])), key=f"docs_{key}")
            if decision == "modify":
                modified = {**a["payload"], "missing_documents": [d.strip() for d in docs.split(",") if d.strip()]}
        if st.form_submit_button("Submit decision", type="primary"):
            if decision == "modify" and not modified:
                st.error("'Modify' needs changed details.")
                return
            with st.spinner("Recording the decision and resuming the workflow…"):
                res = call(lambda: api().post(f"/approvals/{a['id']}/decision",
                                              {"decision": decision, "reason": reason, "modified_payload": modified}))
            if res:
                resume = res.get("resume") or {}
                st.success(f"Recorded: {res['approval']['status']}. "
                           + (f"Workflow resumed: {resume.get('message', '')}" if resume.get("resumed") else
                              "Passed to an administrator." if res["approval"]["status"] == "escalated" else ""))


def approval_card(a: dict, scope: str) -> None:
    with st.container(border=True):
        st.markdown(f"**{a['reference']}** · {a['type'].replace('_', ' ')} · {badge(a['status'])} · {badge(a['priority'])}")
        st.write(a["summary"])
        st.caption(f"Requested {fmt_time(a['created_at'])} by the {a['requested_by_agent']} agent")
        payload = a.get("payload") or {}
        if "appointment_time" in payload:
            st.write(f"Appointment {payload.get('appointment_reference')} with {payload.get('doctor')} on "
                     f"{fmt_time(payload['appointment_time'])}" + (f" → new slot #{payload['new_slot_id']}"
                                                                    if payload.get("new_slot_id") else ""))
        if "question" in payload:
            st.info(f"Visitor question: {payload['question']}")
        with st.expander("Details"):
            st.json(payload)
        if can_decide(a):
            decision_form(a, scope)
        elif a["status"] == "escalated":
            st.caption("Escalated: waiting for an administrator.")
        elif a["status"] != "pending":
            st.caption(f"Decided {fmt_time(a['decided_at'])} by staff #{a['decided_by_staff_id']}: {a['decision_reason']}")


def ticket_card(t: dict, scope: str) -> None:
    with st.container(border=True):
        st.markdown(f"**{t['reference']}** · {t['category']} · {badge(t['priority'])} · {badge(t['status'])}")
        st.write(t["subject"])
        if t.get("description"):
            st.caption(t["description"][:500])
        st.caption(f"Opened {fmt_time(t['created_at'])}" + (f" · assigned to staff #{t['assigned_staff_id']}"
                                                            if t.get("assigned_staff_id") else ""))
        if caps["update_tickets"] and t["status"] in ("open", "assigned"):
            c1, c2 = st.columns([1, 3])
            if t["status"] == "open" and c1.button("Assign to me", key=f"assign_{scope}_{t['id']}"):
                if call(lambda: api().post(f"/support/queue/{t['id']}/assign", {"assignee_staff_id": None})):
                    st.rerun()
            with c2.form(key=f"resolve_{scope}_{t['id']}"):
                note = st.text_input("Resolution note", key=f"note_{scope}_{t['id']}")
                if st.form_submit_button("Resolve"):
                    if call(lambda: api().post(f"/support/queue/{t['id']}/resolve", {"note": note})):
                        st.rerun()


# ===================================================================== pages
def overview_page() -> None:
    hour = datetime.now().hour
    greeting = "Good morning" if hour < 12 else "Good afternoon" if hour < 17 else "Good evening"
    section(f"{greeting}, {staff['full_name'].split()[0]}", f"{ROLE_TITLES.get(staff['role'], staff['role'])} workspace")
    summary = (call(lambda: api().get("/staff/dashboard")) or {}) if caps["view_dashboard"] else {}
    metrics = []
    if can_decide_types:
        metrics.append(("Waiting for my decision", len(my_queue())))
    if can_decide_types & set(APPOINTMENT_TYPES):
        metrics.append(("Appointment exceptions", summary.get("appointment_exceptions", 0)))
    if "insurance_exception" in can_decide_types:
        metrics.append(("Insurance queue", summary.get("insurance_queue", 0)))
    if "answer_review" in can_decide_types:
        metrics.append(("Questions to answer", summary.get("answer_reviews", 0)))
    if caps["view_tickets"]:
        metrics += [("Open tickets", summary.get("open_tickets", 0)), ("Critical tickets", summary.get("critical_tickets", 0))]
    for row in range(0, len(metrics), 3):  # three per row keeps the larger labels readable
        for col, (label, value) in zip(st.columns(3), metrics[row:row + 3]):
            col.metric(label, value)
    st.write("")
    section("Go to")
    links = [p for p in PAGE_OBJECTS if p.title != "Overview"]
    for row in range(0, len(links), 3):
        cols = st.columns(3)
        for col, page in zip(cols, links[row:row + 3]):
            with col:
                with st.container(border=True):
                    st.page_link(page, label=page.title, icon=page.icon)


def appointments_page() -> None:
    section("Appointments", "Today's and upcoming bookings. Patient name and masked mobile only; each view is audited.")
    today = date.today()
    doctors = doctor_options()
    doctor_names = ["All doctors"] + [d["full_name"] for d in doctors]
    departments = ["All departments"] + department_options()
    with st.form("appt_filters"):
        c1, c2, c3, c4 = st.columns([2, 2, 2, 3])
        days = c1.date_input("Dates", value=(today, today + timedelta(days=13)), min_value=today,
                             max_value=today + timedelta(days=92), key="appt_dates")
        doctor = c2.selectbox("Doctor", doctor_names, key="appt_doctor")
        department = c3.selectbox("Department", departments, key="appt_department")
        statuses = c4.multiselect("Status", APPOINTMENT_STATUSES, default=["confirmed", "held"], key="appt_status")
        submitted = st.form_submit_button("Show appointments", type="primary")
    # Load on first visit and when the form is submitted; each load is one audited view.
    if submitted or "appt_rows" not in st.session_state:
        start, end = (days[0], days[-1]) if isinstance(days, (tuple, list)) and days else (today, today)
        params = {"date_from": start.isoformat(), "date_to": end.isoformat(),
                  "doctor_id": next((d["id"] for d in doctors if d["full_name"] == doctor), None),
                  "department": None if department == "All departments" else department,
                  "status": statuses or None}
        st.session_state.appt_rows = call(lambda: api().get("/staff/appointments", **params)) or []
        st.session_state.appt_period = f"{start:%d %b} – {end:%d %b %Y}"
    rows = st.session_state.appt_rows
    counts = {s: sum(1 for r in rows if r["status"] == s) for s in APPOINTMENT_STATUSES}
    cols = st.columns(4)
    cols[0].metric("Appointments", len(rows))
    cols[1].metric("Confirmed", counts["confirmed"])
    cols[2].metric("Held", counts["held"])
    cols[3].metric("Period", st.session_state.appt_period)
    if rows:
        st.dataframe([{"When": fmt_time(r["start_time"]), "Reference": r["reference"], "Patient": r["patient_name"],
                       "Mobile": r["patient_phone_masked"], "Doctor": r["doctor_name"], "Department": r["department"],
                       "Room": r["room"], "Status": badge(r["status"])} for r in rows],
                     width="stretch", hide_index=True)
    else:
        st.info("No appointments match these filters.")


def approvals_page() -> None:
    queue = my_queue()
    section("My approval queue", "Requests your role can decide. Decisions resume the patient's workflow immediately.")
    if not queue:
        st.success("Nothing is waiting for your decision.")
    for a in queue:
        approval_card(a, "queue")


def exceptions_page() -> None:
    section("Appointment exceptions", "Late cancellations and reschedules (within 24 hours of the visit).")
    items = call(lambda: api().get("/approvals", type=APPOINTMENT_TYPES)) or []
    if not items:
        st.info("No appointment exceptions.")
    for a in items:
        approval_card(a, "appt")


def insurance_page() -> None:
    section("Insurance", "Requests the mock insurer could not decide, and recent eligibility checks.")
    items = call(lambda: api().get("/approvals", type=["insurance_exception"])) or []
    if not items:
        st.info("No insurance requests waiting for staff.")
    for a in items:
        approval_card(a, "ins")
    if caps["view_insurance"]:
        reqs = call(lambda: api().get("/insurance/requests")) or []
        if reqs:
            section("Eligibility checks")
            st.dataframe([{"Reference": r["reference"], "Insurer": r["provider"], "Member": r["member_id_masked"],
                           "Status": r["status"], "Missing documents": ", ".join(r["missing_documents"]),
                           "Created": fmt_time(r["created_at"])} for r in reqs], width="stretch", hide_index=True)


def tickets_page() -> None:
    section("Support tickets")
    if not caps["update_tickets"]:
        st.caption("Read-only: your role can view tickets but not assign or resolve them.")
    tickets = call(lambda: api().get("/support/queue")) or []
    if not tickets:
        st.info("No support tickets.")
    for t in tickets:
        ticket_card(t, "all")


def handoff_page() -> None:
    section("Handoff queue", "Visitors waiting for a person, most urgent first.")
    queue = call(lambda: api().get("/support/queue", status=["open", "assigned"],
                                   category=["emergency", "handoff", "complaint", "records"])) or []
    queue.sort(key=lambda t: {"critical": 0, "high": 1, "normal": 2, "low": 3}[t["priority"]])
    if not queue:
        st.success("No visitors waiting for a person.")
    for t in queue:
        ticket_card(t, "handoff")


def audit_page() -> None:
    section("Audit history", "Security-relevant events. Patient details are masked.")
    outcome = st.selectbox("Outcome", ["all", "success", "denied", "failure"], key="audit_outcome")
    rows = call(lambda: api().get("/staff/audit", limit=300, outcome=None if outcome == "all" else outcome)) or []
    st.dataframe([{"Time": fmt_time(r["timestamp"]), "Actor": f"{r['actor_type']}:{r['actor_id']}",
                   "Action": r["action"], "Resource": f"{r['resource_type']} {r['resource_id']}",
                   "Outcome": r["outcome"], "Details": json.dumps(r["details"])[:200]} for r in rows],
                 width="stretch", hide_index=True)


# ------------------------------------------------------------- knowledge base
def _kb_results(results: list[dict]) -> None:
    for r in results:
        if r["ok"]:
            d = r["document"]
            st.success(f"**{d['title']}**: indexed in {d['chunks']} chunks ({d['filename']})", icon="✅")
        else:
            st.error(f"**{r['name']}**: {r['message']}", icon="⛔")


def _doc_card(d: dict) -> str:
    e = html.escape
    when = e(d["uploaded_at"].replace("T", " ")[:16]) if d.get("uploaded_at") else "Bundled with the application"
    who = e(d["uploaded_by"].split(" (")[0]) if d.get("uploaded_by") else ""
    zero = " sg-zero" if d["chunks"] == 0 else ""
    return (f'<div class="sg-doc"><span class="sg-badge sg-{e(d["doc_type"])}">{e(d["doc_type"])}</span>'
            f'<span class="sg-badge sg-{e(d["origin"])}">{e(ORIGIN_LABELS.get(d["origin"], d["origin"]))}</span>'
            f'<div class="sg-doc-title">{e(d["title"])}</div>'
            f'<div class="sg-doc-meta">{e(d["filename"])} · {e(d["category"])}</div>'
            f'<div class="sg-doc-chunks"><span class="n{zero}">{d["chunks"]}</span>'
            f'<span class="l">chunk{"s" if d["chunks"] != 1 else ""} indexed</span></div>'
            f'<div class="sg-doc-meta">{when}{" · " + who if who else ""}</div></div>')


def knowledge_page() -> None:
    section("Knowledge base", "Approved documents the assistant answers from. Every document is scanned for prompt "
                              "injection before it is indexed.")
    stats = call(lambda: api().get("/admin/knowledge-base"))
    if stats is None:
        return
    t = stats["totals"]
    c = st.columns(5)
    c[0].metric("Documents", t["documents"])
    c[1].metric("Chunks indexed", t["chunks"])
    c[2].metric("FAQ documents", t["faq"])
    c[3].metric("Policy documents", t["policy"])
    c[4].metric("Added by staff", t["uploaded"])
    if t["unindexed"]:
        st.warning(f"{t['unindexed']} document(s) have no indexed chunks. Use **Rebuild index** below.")

    section("Add documents", "Markdown, text, HTML, PDF (with a text layer) or Word (.docx), up to 10 MB each.")
    if st.session_state.get("kb_results"):
        _kb_results(st.session_state.pop("kb_results"))
    up, disk, link = st.tabs(["⬆️ Upload files", "🗂️ Import from server folder", "🔗 Import from web link"])
    with up:
        with st.form("kb_upload", clear_on_submit=True):
            files = st.file_uploader("Files", accept_multiple_files=True,
                                     type=["md", "markdown", "txt", "html", "htm", "pdf", "docx"])
            c1, c2 = st.columns(2)
            doc_type = c1.selectbox("Document type", list(KB_TYPES), key="kb_up_type")
            category = c2.text_input("Category", value="general", key="kb_up_cat")
            if st.form_submit_button("Upload and index", type="primary"):
                if not files:
                    st.error("Choose at least one file.")
                else:
                    with st.spinner("Extracting text and indexing…"):
                        res = call(lambda: api().post_files(
                            "/admin/knowledge-base/files", [(f.name, f.getvalue(), f.type) for f in files],
                            {"doc_type": KB_TYPES[doc_type], "category": category or "general"}))
                    if res:
                        st.session_state.kb_results = res["results"]
                        st.rerun()
    with disk:
        roots = stats.get("import_roots", [])
        st.caption("Allowed folders on the server: " + ("; ".join(f"`{r}`" for r in roots) if roots else "none configured"))
        with st.form("kb_disk"):
            path = st.text_input("File or folder path", placeholder=(roots[0] if roots else ""), key="kb_path")
            c1, c2 = st.columns(2)
            doc_type = c1.selectbox("Document type", list(KB_TYPES), key="kb_disk_type")
            category = c2.text_input("Category", value="general", key="kb_disk_cat")
            if st.form_submit_button("Import and index", type="primary"):
                with st.spinner("Importing and indexing…"):
                    res = call(lambda: api().post("/admin/knowledge-base/import-path", {
                        "path": path, "doc_type": KB_TYPES[doc_type], "category": category or "general"}, timeout=900))
                if res:
                    st.session_state.kb_results = res["results"]
                    st.rerun()
    with link:
        with st.form("kb_url"):
            url = st.text_input("Web page or document link (https://…)", key="kb_url_value")
            title = st.text_input("Title (optional)", key="kb_url_title")
            c1, c2 = st.columns(2)
            doc_type = c1.selectbox("Document type", list(KB_TYPES), key="kb_url_type")
            category = c2.text_input("Category", value="general", key="kb_url_cat")
            st.caption("Only public http(s) addresses are fetched; local and private network addresses are blocked.")
            if st.form_submit_button("Import and index", type="primary"):
                with st.spinner("Downloading and indexing…"):
                    res = call(lambda: api().post("/admin/knowledge-base/import-url", {
                        "url": url, "title": title or None, "doc_type": KB_TYPES[doc_type],
                        "category": category or "general"}, timeout=900))
                if res:
                    st.session_state.kb_results = res["results"]
                    st.rerun()

    st.write("")
    section("Documents", "Chunk counts come from the live search index.")
    f1, f2, f3 = st.columns([3, 1, 1])
    query = f1.text_input("Search documents", key="kb_filter", placeholder="Title or file name",
                          label_visibility="collapsed")
    type_filter = f2.selectbox("Type", ["All types", "FAQ", "Policy"], key="kb_type_filter", label_visibility="collapsed")
    origin_filter = f3.selectbox("Origin", ["All origins", "Bundled", "Added by staff"], key="kb_origin_filter",
                                 label_visibility="collapsed")
    docs = [d for d in stats["documents"]
            if (not query or query.lower() in (d["title"] + d["filename"]).lower())
            and (type_filter == "All types" or d["doc_type"] == KB_TYPES[type_filter])
            and (origin_filter == "All origins" or (d["origin"] == "bundled") == (origin_filter == "Bundled"))]
    if not docs:
        st.info("No documents match.")
    for row in range(0, len(docs), 3):
        cols = st.columns(3)
        for col, d in zip(cols, docs[row:row + 3]):
            with col:
                st.markdown(_doc_card(d), unsafe_allow_html=True)
                if d["deletable"]:
                    with st.popover("Delete", width="stretch"):
                        st.write(f"Remove **{d['title']}** and its {d['chunks']} chunks from the knowledge base?")
                        if st.button("Delete permanently", key=f"kb_del_{d['filename']}", type="primary"):
                            with st.spinner("Removing…"):
                                if call(lambda d=d: api().delete(f"/admin/knowledge-base/documents/{d['filename']}")):
                                    st.toast(f"Deleted {d['title']}")
                                    st.rerun()
                st.write("")
    if stats.get("rejected"):
        with st.expander(f"⚠️ {len(stats['rejected'])} file(s) not indexed"):
            for r in stats["rejected"]:
                st.write(f"`{r['source']}`: {r['reason'].replace('_', ' ')}")
    with st.expander("Maintenance"):
        st.caption("Rebuilds the whole search index from the approved documents. Answers may be unavailable for a "
                   "few seconds while it runs.")
        confirm = st.checkbox("I understand", key="kb_rebuild_ok")
        if st.button("Rebuild index", key="kb_rebuild", disabled=not confirm):
            with st.spinner("Rebuilding the index…"):
                res = call(lambda: api().post("/admin/knowledge-base/rebuild", timeout=900))
            if res:
                st.success(f"Rebuilt: {res['documents']} documents, {res['chunks']} chunks.")


# ================================================================ right panel
@st.cache_data(ttl=120, show_spinner=False)
def kb_totals(token: str) -> dict | None:
    try:
        return ApiClient(token=token).get("/admin/knowledge-base")["totals"]
    except ApiError:
        return None


@st.cache_data(ttl=30, show_spinner=False)
def system_status() -> dict:
    try:
        return ApiClient(timeout=5).get("/health/ready")
    except ApiError:
        return {}


def _hhmm(iso: str | None) -> str | None:
    return datetime.fromisoformat(iso).strftime("%I:%M %p").lstrip("0") if iso else None


def right_panel() -> None:
    """Role-filtered counts from /staff/summary: each card appears only if the role may read that data."""
    s = (call(lambda: api().get("/staff/summary")) or {}) if caps["view_dashboard"] else {}
    link = {p.url_path: p for p in PAGE_OBJECTS}.get
    panel_title("At a glance", f"Updated {datetime.now():%I:%M %p}".replace(" 0", " "))
    ap, appt, tk = s.get("approvals"), s.get("appointments"), s.get("tickets")
    mine = [("Waiting for my decision", ap["my_queue"], alert_tone(ap["my_queue"]))] if ap and can_decide_types else []
    if tk and caps["update_tickets"]:
        mine.append(("Tickets assigned to me", tk["assigned_to_me"], alert_tone(tk["assigned_to_me"])))
    if mine:
        card("My work", mine, "🧑‍⚕️", link("approvals") if can_decide_types else None, "Open my queue")
    if appt:
        card("Appointments today", [
            ("Booked today", appt["today"]),
            ("Still to come", appt["remaining_today"]),
            ("Next appointment", _hhmm(appt["next_start"]) or "none left"),
            ("Doctors with clinics", appt["doctors_today"]),
            ("Open slots left", appt["open_slots_today"]),
        ], "📅", link("appointments"), "View appointments")
        card("Bookings", [
            ("Next 7 days", appt["next_7_days"]),
            ("Being held now", appt["held_now"], alert_tone(appt["held_now"], "warn")),
            ("Confirmed today", appt["booked_today"], "good" if appt["booked_today"] else "muted"),
            ("Cancelled today", appt["cancelled_today"], alert_tone(appt["cancelled_today"])),
        ], "🗓️")
    if ap:
        rows = [("Pending", ap["pending"], alert_tone(ap["pending"])),
                ("Escalated to admin", ap["escalated"], alert_tone(ap["escalated"], "alert"))]
        if can_decide_types & set(APPOINTMENT_TYPES) or staff["role"] == "admin":
            rows.append(("Appointment exceptions", ap["appointment_exceptions"]))
        if "insurance_exception" in can_decide_types or caps["view_insurance"]:
            rows.append(("Insurance exceptions", ap["insurance"]))
        if "answer_review" in can_decide_types or staff["role"] == "admin":
            rows.append(("Questions to answer", ap["answer_reviews"]))
        rows.append(("Decided today", ap["decided_today"], "good" if ap["decided_today"] else "muted"))
        card("Approvals", rows, "✅", link("appointment-exceptions") if not can_decide_types else None)
    if tk:
        card("Patient support", [
            ("Open", tk["open"], alert_tone(tk["open"])),
            ("Assigned", tk["assigned"], "" if tk["assigned"] else "muted"),
            ("Critical", tk["critical"], alert_tone(tk["critical"], "alert")),
            ("High priority", tk["high"], alert_tone(tk["high"])),
            ("Waiting for a person", tk["handoff_waiting"], alert_tone(tk["handoff_waiting"])),
            ("Emergencies today", tk["emergencies_today"], alert_tone(tk["emergencies_today"], "alert")),
            ("Created today", tk["created_today"], "" if tk["created_today"] else "muted"),
            ("Resolved today", tk["resolved_today"], "good" if tk["resolved_today"] else "muted"),
            ("Resolved in the last 7 days", tk["resolved_7_days"], "good" if tk["resolved_7_days"] else "muted"),
        ], "🎫", link("handoff-queue"), "Open handoff queue")
    ins = s.get("insurance")
    if ins:
        card("Insurance", [("Needs staff review", ins["staff_review"], alert_tone(ins["staff_review"])),
                           ("Eligibility checks today", ins["checks_today"])], "🛡️", link("insurance"), "Open insurance")
    act = s.get("activity")
    if act:
        card("Today's activity", [
            ("Patient conversations", act["conversations_today"]),
            ("Patient messages", act["patient_messages_today"]),
            ("SMS/e-mail sent today", act["messages_sent_today"], "" if act["messages_sent_today"] else "muted"),
            ("SMS/e-mail failed today", act["messages_failed_today"], alert_tone(act["messages_failed_today"], "alert")),
            ("Messages waiting to send", act["messages_waiting"], alert_tone(act["messages_waiting"])),
            ("Staff sign-ins", act["staff_logins_today"]),
            ("Denied actions (24 h)", act["denied_events_24h"], alert_tone(act["denied_events_24h"])),
        ], "📊", link("audit-log"), "Open audit history")
    if caps["manage_knowledge"]:
        kb = kb_totals(st.session_state.staff_token)
        if kb:
            card("Knowledge base", [("Documents", kb["documents"]), ("Chunks indexed", kb["chunks"]),
                                    ("Added by staff", kb["uploaded"]),
                                    ("Not indexed", kb["unindexed"], alert_tone(kb["unindexed"], "alert"))],
                 "📚", link("knowledge-base"), "Manage documents")
        sysd = system_status()
        warm = sysd.get("answer_warmup") or {}
        cache = warm.get("cache") or {}
        card("System", [
            ("API and database", "OK" if sysd.get("database") == "ok" else "Unavailable",
             "good" if sysd.get("database") == "ok" else "alert"),
            ("Answer warm-up", f"{warm.get('state', 'n/a').replace('_', ' ')}"
                               + (f" ({warm.get('cached')}/{warm.get('total')})" if warm.get("total") else "")),
            ("Cached answers", cache.get("size")),
            ("Cache hits / misses", f"{cache.get('hits', 0)} / {cache.get('misses', 0)}"),
        ], "⚙️")
    if st.button("Refresh counts", key="panel_refresh", icon=":material/refresh:", width="stretch"):
        kb_totals.clear()
        system_status.clear()
        st.rerun()


# =============================================================== navigation
def _page(fn, title: str, url: str, icon: str, default: bool = False):
    return st.Page(fn, title=title, url_path=url, icon=icon, default=default)


nav: dict[str, list] = {"Workspace": [_page(overview_page, "Overview", "overview", ":material/dashboard:", True)]}
if caps["view_appointments"]:
    nav["Workspace"].append(_page(appointments_page, "Appointments", "appointments", ":material/calendar_month:"))
decisions = []
if can_decide_types:
    decisions.append(_page(approvals_page, "My approval queue", "approvals", ":material/task_alt:"))
if can_decide_types & set(APPOINTMENT_TYPES):
    decisions.append(_page(exceptions_page, "Appointment exceptions", "appointment-exceptions", ":material/event_busy:"))
if caps["view_insurance"] or "insurance_exception" in can_decide_types:
    decisions.append(_page(insurance_page, "Insurance", "insurance", ":material/health_and_safety:"))
if decisions:
    nav["Decisions"] = decisions
if caps["view_tickets"]:
    nav["Patient support"] = [_page(tickets_page, "Support tickets", "support-tickets", ":material/confirmation_number:"),
                              _page(handoff_page, "Handoff queue", "handoff-queue", ":material/support_agent:")]
admin = []
if caps["manage_knowledge"]:
    admin.append(_page(knowledge_page, "Knowledge base", "knowledge-base", ":material/library_books:"))
if caps["view_audit"]:
    admin.append(_page(audit_page, "Audit history", "audit-log", ":material/policy:"))
if admin:
    nav["Administration"] = admin
PAGE_OBJECTS = [p for pages in nav.values() for p in pages]


def _to_overview(slug: str):
    """Hidden page for an address that is valid but not usable here (signed-in /login, or a page the role lacks)."""

    def go() -> None:
        if slug != "login":
            st.session_state.notice = "That page isn't available for your role."
        st.switch_page(PAGE_OBJECTS[0])

    go.__name__ = f"to_overview_{slug.replace('-', '_')}"
    return go


# Registered so these addresses redirect instead of showing Streamlit's "page not found" message;
# hidden from the menu by the CSS below.
_available = {p.url_path for p in PAGE_OBJECTS}
_hidden = [s for s in ("login",) + PAGE_SLUGS if s not in _available]
nav["Workspace"] += [st.Page(_to_overview(s), title=s, url_path=s) for s in _hidden]
st.markdown("<style>" + "".join(f'[data-testid="stSidebarNav"] li:has(a[href$="/{s}"]) {{ display: none; }}'
                                for s in _hidden) + "</style>", unsafe_allow_html=True)

current = st.navigation(nav, position="sidebar")
if current.url_path in _hidden:
    current.run()  # redirect before drawing the page
if st.session_state.get("notice"):
    st.toast(st.session_state.notice, icon=":material/block:")
    st.session_state.notice = None
_target = st.session_state.pop("after_login", None)  # return to the page that asked for sign-in
if _target:
    _page_obj = next((p for p in PAGE_OBJECTS if p.url_path == _target), None)
    if _page_obj is not None and _page_obj.url_path != current.url_path:
        st.switch_page(_page_obj)


with st.sidebar:
    st.markdown(f'<div class="sg-user"><b>{html.escape(staff["full_name"])}</b><br>'
                f'<span class="sg-muted">{html.escape(ROLE_TITLES.get(staff["role"], staff["role"]))} · '
                f'{html.escape(staff["email"])}</span></div>', unsafe_allow_html=True)
    st.button("Sign out", key="logout", on_click=logout, width="stretch", icon=":material/logout:")
    st.divider()
    sidebar_brand()
header(f"Staff Portal · {current.title}")
restore_choice(PANEL_COOKIE)
main_area, side_area = layout()
if side_area is not None:
    with side_area:  # rendered first so the counts show while a page is still loading
        right_panel()
with main_area:
    current.run()
footer()
BROWSER.render_cookie()
remember_choice(PANEL_COOKIE, "staff")
