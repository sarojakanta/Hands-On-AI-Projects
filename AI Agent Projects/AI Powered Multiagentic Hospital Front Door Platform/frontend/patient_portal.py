"""Patient Enquiry Portal (Streamlit, multi-page with a left navigation sidebar).

URL:  http://<host>:<port>/enquiry   (the launcher sets --server.baseUrlPath enquiry)
Pages: /enquiry/ (assistant), /enquiry/find-a-doctor, /enquiry/my-appointments, /enquiry/support

No login is needed. Contact verification (simulated OTP) is requested by the assistant only when
hospital policy requires it. All business logic lives in the FastAPI backend.

Requests are queued by the button/input handlers and processed during the next script run, so the
visitor's message appears at once with a "looking that up" indicator instead of the page dimming.
The conversation survives a browser refresh (see ``components/browser_session.py``).
"""
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import streamlit as st  # noqa: E402

from frontend.api_client import ApiClient, ApiError  # noqa: E402
from frontend.components.branding import (  # noqa: E402
    apply_theme, footer, header, page_title, sidebar_brand, sidebar_title,
)
from frontend.components.browser_session import BrowserSession  # noqa: E402
from frontend.components.chat_widgets import render_sources, render_ui  # noqa: E402
from frontend.components.common import badge, fmt_time  # noqa: E402
from frontend.components.side_panel import (  # noqa: E402
    card, layout, note, panel_title, remember_choice, restore_choice,
)

st.set_page_config(page_title=page_title("Patient Enquiry"), page_icon="🏥", layout="wide",
                   initial_sidebar_state="expanded")
apply_theme("patient")

DEFAULTS = {"session_token": None, "session_expires_at": None, "conversation_id": None, "messages": [],
            "verification": {"verified": False}, "last_message_id": 0, "flash": None, "pending": None}
PERSISTED = ("session_token", "session_expires_at", "conversation_id", "messages", "verification", "last_message_id")
PANEL_COOKIE = "sgen_enquiry_panel"
for key, value in DEFAULTS.items():
    st.session_state.setdefault(key, value)

SAMPLE_QUESTIONS = ["What departments are available?", "What are your hospital timings?",
                    "Do you accept health insurance?", "What is the consultation fee?",
                    "I want to consult a cardiologist", "Which doctors are available tomorrow?",
                    "My appointments", "Talk to a person"]
ACTION_LABELS = {"submit_intake": "Shared my contact details", "verify_otp": "Entered the verification code",
                 "insurance_check": "Shared my insurance details", "resend_otp": "Resend the code"}
BROWSER = BrowserSession("sgen_enquiry_sid", "enquiry")


# ------------------------------------------------------------------ helpers
def ensure_session() -> None:
    if not st.session_state.session_token:
        res = ApiClient().post("/sessions")
        st.session_state.session_token = res["session_token"]
        st.session_state.session_expires_at = res.get("expires_at")


def api() -> ApiClient:
    ensure_session()
    return ApiClient(token=st.session_state.session_token)


def reset_session(note: str | None = None) -> None:
    for key, value in DEFAULTS.items():
        st.session_state[key] = value if not isinstance(value, (list, dict)) else type(value)(value)
    st.session_state.flash = note
    BROWSER.clear()


def call(fn):
    """Run an API call; renew an expired session transparently."""
    try:
        return fn()
    except ApiError as exc:
        if exc.code in ("SESSION_INVALID", "TOKEN_EXPIRED", "TOKEN_INVALID"):
            reset_session("Your session expired, so a new one was started.")
        else:
            st.session_state.flash = exc.message
        return None


def _seconds_left(expires_at: str | None) -> float:
    if not expires_at:
        return 0
    ts = datetime.fromisoformat(expires_at)
    ts = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    return (ts - datetime.now(timezone.utc)).total_seconds()


def persist() -> None:
    """Save the conversation server-side so a browser refresh can restore it."""
    if not st.session_state.session_token:
        return
    data = {k: st.session_state[k] for k in PERSISTED}
    if BROWSER.remaining_seconds() > 0:
        BROWSER.update(data)
    else:
        ttl = _seconds_left(st.session_state.session_expires_at) or 7200
        if ttl > 0:
            BROWSER.save(data, ttl)


def restore_after_refresh() -> None:
    """New Streamlit session (e.g. browser refresh): bring back this browser's conversation."""
    saved = BROWSER.restore()
    if not saved or not saved.get("session_token"):
        return
    client = ApiClient(token=saved["session_token"])
    try:
        verification = client.get("/patients/verification")
    except ApiError:  # expired or revoked on the server: start fresh
        BROWSER.clear()
        return
    for key in PERSISTED:
        st.session_state[key] = saved.get(key, DEFAULTS[key])
    st.session_state.verification = verification or {"verified": False}
    conv = st.session_state.conversation_id
    if conv:  # pick up turns that finished after the last save (e.g. refreshed mid-request)
        try:
            new = client.get(f"/conversations/{conv}/messages", after_id=st.session_state.last_message_id) or []
        except ApiError:
            new = []
        for m in new:
            meta = m.get("metadata") or {}
            st.session_state.messages.append({"role": m["role"], "content": m["content"], "ui": {},
                                              "sources": meta.get("sources") or [], "agent": m.get("agent"),
                                              "emergency": meta.get("emergency")})
        if new:
            st.session_state.last_message_id = new[-1]["id"]


def send(message: str = "", action: dict | None = None) -> None:
    """Queue one chat turn (button callback: must not call the API) and show the assistant page."""
    st.session_state.goto_assistant = True
    if st.session_state.pending:
        return  # one request at a time
    a_type = (action or {}).get("type", "")
    label = message or ACTION_LABELS.get(a_type, a_type.replace("_", " ").capitalize())
    st.session_state.messages.append({"role": "user", "content": label})
    st.session_state.pending = {"message": message, "action": action}


def process_pending() -> None:
    """Send the queued turn while showing a typing indicator, then rerun to render the reply."""
    req = st.session_state.pending
    body = {"message": req["message"], "conversation_id": st.session_state.conversation_id}
    if req["action"]:
        body["action"] = req["action"]
    with st.chat_message("assistant", avatar="🩺"):
        with st.spinner("Looking that up…"):
            res = call(lambda: api().post("/chat", body))
    st.session_state.pending = None
    if res is None:
        if st.session_state.messages and st.session_state.messages[-1]["role"] == "user":
            st.session_state.messages.pop()
    else:
        st.session_state.conversation_id = res["conversation_id"]
        st.session_state.verification = res.get("verification") or {"verified": False}
        st.session_state.messages.append({"role": "assistant", "content": res["reply"], "ui": res.get("ui") or {},
                                          "sources": res.get("sources") or [], "agent": res.get("agent"),
                                          "trace": res.get("agent_trace"), "emergency": res.get("emergency")})
        sync_last_id()
    persist()
    st.rerun()


def sync_last_id() -> None:
    conv = st.session_state.conversation_id
    if conv:
        msgs = call(lambda: api().get(f"/conversations/{conv}/messages")) or []
        if msgs:
            st.session_state.last_message_id = msgs[-1]["id"]


def check_updates() -> None:
    """Fetch messages posted after a staff decision (workflow resumption)."""
    conv = st.session_state.conversation_id
    if not conv:
        return
    new = call(lambda: api().get(f"/conversations/{conv}/messages", after_id=st.session_state.last_message_id)) or []
    fresh = [m for m in new if m["role"] == "assistant"]
    for m in fresh:
        st.session_state.messages.append({"role": "assistant", "content": m["content"], "ui": {}, "sources": [],
                                          "agent": m.get("agent")})
    if new:
        st.session_state.last_message_id = new[-1]["id"]
    st.session_state.flash = None if fresh else "No new updates from hospital staff yet."


def section(title: str, subtitle: str = "") -> None:
    st.markdown(f'<div class="sg-section-title">{title}</div>'
                + (f'<div class="sg-muted">{subtitle}</div>' if subtitle else ""), unsafe_allow_html=True)


# --------------------------------------------------------------------- pages
def assistant_page() -> None:
    if not st.session_state.messages:
        with st.chat_message("assistant", avatar="🩺"):
            st.markdown("**Welcome to Greenfield City Hospital.** I can answer questions about the hospital, help you "
                        "find a doctor, book or change an appointment, check insurance eligibility, or connect you "
                        "with our staff. I can't give medical advice.\n\n"
                        "Type your question below, or pick one under **Try asking** in the left panel.")
    last_assistant = max((i for i, m in enumerate(st.session_state.messages) if m["role"] == "assistant"), default=-1)
    for i, m in enumerate(st.session_state.messages):
        with st.chat_message(m["role"], avatar="🩺" if m["role"] == "assistant" else "🙂"):
            if m.get("emergency"):
                st.error(m["content"])
            else:
                st.markdown(m["content"])
            if m["role"] == "assistant":
                render_sources(m.get("sources", []))
                active = i == last_assistant and not st.session_state.pending
                render_ui(m.get("ui", {}), i, send, active=active)
    if st.session_state.pending:
        process_pending()
    if st.session_state.conversation_id:
        st.button("🔄 Check for updates from staff", key="check_updates", on_click=check_updates)


def doctors_page() -> None:
    section("Find a doctor", "Search by specialty, department or doctor name.")
    q = st.text_input("Search", key="doctor_query", placeholder="e.g. cardiologist", label_visibility="collapsed")
    if q:
        doctors = call(lambda: ApiClient().get("/doctors", q=q, limit=12)) or []
        if not doctors:
            st.warning("No matching doctors found.")
        for d in doctors:
            with st.container(border=True):
                c1, c2 = st.columns([4, 1])
                c1.markdown(f"**{d['full_name']}** · {d['specialization']} ({d['department']})")
                c1.caption(f"{d['qualifications']} · {d['years_experience']} yrs · {d['languages']} · "
                           f"Room {d['room']} · ₹{d['consultation_fee']}")
                c1.write("Next available: " + (fmt_time(d["next_available"]) if d.get("next_available")
                                               else "no open slots in the next 2 weeks"))
                c2.button("Book", key=f"book_doc_{d['id']}", on_click=send, type="primary", width="stretch",
                          kwargs={"action": {"type": "select_doctor", "doctor_id": d["id"]}},
                          help="Opens the assistant with this doctor's available times")


def appointments_page() -> None:
    if not st.session_state.verification.get("verified"):
        section("Verify your mobile number", "To see your appointments we send a one-time code to your mobile.")
        with st.form("rest_intake"):
            name = st.text_input("Full name")
            phone = st.text_input("Mobile number")
            consent = st.checkbox("I agree that my contact details are used only to verify me and manage my appointments")
            if st.form_submit_button("Send code", type="primary"):
                ok = call(lambda: api().post("/patients/intake", {"full_name": name, "phone": phone, "consent": consent}))
                if ok:
                    sent = call(lambda: api().post("/patients/verify/request"))
                    if sent:
                        st.session_state["rest_demo_code"] = sent.get("demo_code")
                        st.success(f"Code sent to {sent['phone_masked']}.")
        if st.session_state.get("rest_demo_code"):
            st.info(f"Simulated SMS code: **{st.session_state['rest_demo_code']}**", icon="📱")
        with st.form("rest_otp"):
            code = st.text_input("6-digit code", max_chars=6)
            if st.form_submit_button("Verify"):
                res = call(lambda: api().post("/patients/verify", {"code": code.strip()}))
                if res:
                    st.session_state.verification = call(lambda: api().get("/patients/verification")) or {}
                    st.session_state.pop("rest_demo_code", None)
                    persist()
                    st.rerun()
        return
    appts = call(lambda: api().get("/appointments")) or []
    section("Your upcoming appointments")
    if not appts:
        st.write("You have no upcoming appointments.")
    for a in appts:
        with st.container(border=True):
            st.markdown(f"**{a['reference']}** · {a['doctor_name']} ({a['department']}) · {fmt_time(a['start_time'])} · "
                        f"Room {a['room']} · {badge(a['status'])}")
            if not a["free_change_allowed"]:
                st.caption("Within 24 hours: changes need staff approval (use the assistant).")
            c1, c2 = st.columns(2)
            c1.button("Cancel via assistant", key=f"tab_cancel_{a['id']}", on_click=send,
                      kwargs={"action": {"type": "cancel_request", "appointment_id": a["id"]}},
                      help="Opens the assistant to confirm")
            c2.button("Reschedule via assistant", key=f"tab_resched_{a['id']}", on_click=send,
                      kwargs={"action": {"type": "reschedule_request", "appointment_id": a["id"]}},
                      help="Opens the assistant to pick a time")
    notes = call(lambda: api().get("/notifications")) or []
    if notes:
        with st.expander("Messages sent to you"):
            for n in notes:
                st.caption(f"{fmt_time(n['created_at'])} · {n['channel'].upper()} · {n['subject']} · {badge(n['status'])}")


def support_page() -> None:
    section("Request a call back", "Our staff respond Monday to Saturday, 08:00–20:00.")
    with st.form("support_form"):
        subject = st.text_input("Subject")
        description = st.text_area("How can our staff help? (please don't include medical details)")
        category = st.selectbox("Category", ["handoff", "complaint", "appointment", "insurance", "general"])
        if st.form_submit_button("Request a call back", type="primary"):
            tk = call(lambda: api().post("/support/tickets", {"subject": subject, "description": description,
                                                               "category": category}))
            if tk:
                st.success(f"Ticket {tk['reference']} created. Our staff will contact you.")
    ref = st.text_input("Check a ticket (e.g. SUP-ABC123)", key="ticket_ref")
    if ref:
        tk = call(lambda: api().get(f"/support/tickets/{ref.strip().upper()}"))
        if tk:
            st.write(f"{tk['reference']} · {tk['subject']} · {badge(tk['status'])}")
            if tk.get("resolution_note"):
                st.caption(f"Staff note: {tk['resolution_note']}")


# --------------------------------------------------------------- right panel
@st.cache_data(ttl=300, show_spinner=False)
def hospital_today(day: str) -> dict:
    """Public directory counts (no patient data); ``day`` keys the cache so it rolls over at midnight."""
    try:
        doctors = ApiClient().get("/doctors", q="", limit=30)
        departments = ApiClient().get("/departments")
    except ApiError:
        return {}
    return {"doctors": len(doctors),
            "departments": sum(1 for d in departments if d.get("accepts_appointments")),
            "available_today": sum(1 for d in doctors if (d.get("next_available") or "").startswith(day))}


def right_panel() -> None:
    panel_title("At a glance")
    v = st.session_state.verification
    rows = [("Mobile number", "Verified" if v.get("verified") else "Not verified",
             "good" if v.get("verified") else "muted")]
    if v.get("verified"):
        appts = call(lambda: api().get("/appointments")) or []
        nxt = min((a["start_time"] for a in appts if a["status"] in ("confirmed", "held")), default=None)
        rows += [("Upcoming appointments", len(appts)), ("Next visit", fmt_time(nxt) if nxt else "none")]
        notes = call(lambda: api().get("/notifications")) or []
        rows.append(("Messages sent to you", len(notes)))
    asked = sum(1 for m in st.session_state.messages if m["role"] == "user")
    rows.append(("Questions this visit", asked))
    card("Your visit", rows, "🙂", MY_APPTS if v.get("verified") else None, "My appointments")
    h = hospital_today(datetime.now().strftime("%Y-%m-%d"))
    if h:
        card("Hospital today", [("Doctors", h["doctors"]), ("Departments taking bookings", h["departments"]),
                                ("Doctors with slots today", h["available_today"],
                                 "good" if h["available_today"] else "muted")], "🏥", DOCTORS, "Find a doctor")
    note('<b style="color:#B42318">🚨 Emergency: call 112</b><br>Emergency line <b>+91-80-5550-0100</b>, '
         'open 24 hours. Don\'t wait for a chat reply.')
    card("Opening hours", [("Mon–Sat", "08:00–20:00"), ("Sunday", "09:00–13:00"), ("Emergency", "24 × 7"),
                           ("Main line", "+91-80-5550-0000")], "🕘", SUPPORT, "Request a staff call-back")


# ---------------------------------------------------------------- navigation
restore_after_refresh()

ASSISTANT = st.Page(assistant_page, title="Assistant", icon=":material/chat:", url_path="assistant", default=True)
DOCTORS = st.Page(doctors_page, title="Find a doctor", icon=":material/stethoscope:", url_path="find-a-doctor")
MY_APPTS = st.Page(appointments_page, title="My appointments", icon=":material/calendar_month:",
                   url_path="my-appointments")
SUPPORT = st.Page(support_page, title="Support", icon=":material/support_agent:", url_path="support")
PAGES = {"Patient services": [ASSISTANT, DOCTORS, MY_APPTS, SUPPORT]}
current = st.navigation(PAGES, position="sidebar")
if st.session_state.pop("goto_assistant", False) and current.title != ASSISTANT.title:
    st.switch_page(ASSISTANT)

with st.sidebar:
    sidebar_title("Try asking")
    for i, q in enumerate(SAMPLE_QUESTIONS):
        st.button(q, key=f"sample_{i}", on_click=send, kwargs={"message": q}, width="stretch",
                  disabled=bool(st.session_state.pending))
    sidebar_title("Your session")
    v = st.session_state.verification
    if v.get("verified"):
        st.success(f"Verified as {v.get('first_name', '')}", icon="✅")
        if st.button("End verified session", key="end_verify", width="stretch"):
            call(lambda: api().post("/patients/logout"))
            st.session_state.verification = {"verified": False}
            persist()
            st.rerun()
    else:
        st.caption("🔒 Browsing anonymously. We ask you to verify your mobile number only when it's needed.")
    st.button("Start a new conversation", key="new_conv", on_click=reset_session, width="stretch",
              icon=":material/restart_alt:")
    st.divider()
    sidebar_brand()

header(f"Patient Enquiry · {current.title}",
       right_html='<span class="sg-chip">🚨 Emergency? Call 112</span>'
                  '<div style="margin-top:6px">Emergency line +91-80-5550-0100</div>')
if st.session_state.flash:
    st.warning(st.session_state.flash)
    st.session_state.flash = None

restore_choice(PANEL_COOKIE)
main_area, side_area = layout()
if side_area is not None:
    with side_area:
        right_panel()
with main_area:
    current.run()
if current.title == ASSISTANT.title:
    # Root level (outside the columns) so the input stays pinned to the bottom of the window.
    prompt = st.chat_input("Type your question…")
    if prompt:
        send(message=prompt)
        st.rerun()
footer()
persist()
BROWSER.render_cookie()
remember_choice(PANEL_COOKIE, "enquiry")
