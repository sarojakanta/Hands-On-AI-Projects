"""Renders the structured ``ui`` payload returned by /chat as interactive Streamlit widgets.

Widgets only turn clicks into chat actions; every decision is made by the backend.
Interactive controls are rendered only for the latest assistant message (``active``), and
every widget key includes the message index so keys never collide.
"""
from collections.abc import Callable

import streamlit as st

from frontend.components.common import badge, fmt_time

Send = Callable[..., None]


def _short(ts: str) -> str:
    return fmt_time(ts).replace(" 2026,", ",").replace(" 2027,", ",")


def render_ui(ui: dict, idx: int, send: Send, active: bool) -> None:
    if not ui:
        return
    if ui.get("emergency"):
        st.error("If this is an emergency, call 112 now or go to the nearest Emergency Department.", icon="🚨")

    for d in ui.get("doctors", []):
        with st.container(border=True):
            st.markdown(f"**{d['full_name']}** · {d['specialization']} ({d['department']})")
            st.caption(f"{d['qualifications']} · {d['years_experience']} yrs · {d['languages']} · ₹{d['consultation_fee']}")
            nxt = _short(d["next_available"]) if d.get("next_available") else "No open slots in 2 weeks"
            c1, c2 = st.columns([3, 1])
            c1.write(f"Next available: {nxt}")
            if active and d.get("next_available"):
                c2.button("Select", key=f"doc_{idx}_{d['id']}", on_click=send,
                          kwargs={"action": {"type": "select_doctor", "doctor_id": d["id"]}})

    slots = ui.get("slots", [])
    if slots:
        st.caption("Available times" + (" for rescheduling" if ui.get("slot_mode") == "reschedule" else ""))
        cols = st.columns(4)
        for i, s in enumerate(slots):
            cols[i % 4].button(_short(s["start_time"]), key=f"slot_{idx}_{s['id']}", disabled=not active,
                               on_click=send, kwargs={"action": {"type": "select_slot", "slot_id": s["id"]}},
                               width="stretch")

    summary = ui.get("booking_summary")
    if summary and active:
        c1, c2 = st.columns(2)
        c1.button("✅ Confirm booking", key=f"confirm_{idx}", type="primary", on_click=send,
                  kwargs={"action": {"type": "confirm_booking", "appointment_id": summary["id"]}})
        c2.button("Cancel", key=f"decline_{idx}", on_click=send,
                  kwargs={"action": {"type": "decline_booking", "appointment_id": summary["id"]}})

    conf = ui.get("confirmation")
    if conf:
        st.success(f"Booked: {conf['reference']} · {conf['doctor_name']} · {_short(conf['start_time'])} · Room {conf['room']}")

    for a in ui.get("appointments", []):
        with st.container(border=True):
            st.markdown(f"**{a['reference']}** · {a['doctor_name']} ({a['department']}) · {_short(a['start_time'])} · "
                        f"{badge(a['status'])}")
            if not a.get("free_change_allowed", True):
                st.caption("Within 24 hours: changes need staff approval.")
            if active:
                c1, c2 = st.columns(2)
                c1.button("Cancel", key=f"cancel_{idx}_{a['id']}", on_click=send,
                          kwargs={"action": {"type": "cancel_request", "appointment_id": a["id"]}})
                c2.button("Reschedule", key=f"resched_{idx}_{a['id']}", on_click=send,
                          kwargs={"action": {"type": "reschedule_request", "appointment_id": a["id"]}})

    cancel = ui.get("cancel_summary")
    if cancel and active:
        c1, c2 = st.columns(2)
        c1.button("Yes, cancel it", key=f"cc_{idx}", type="primary", on_click=send,
                  kwargs={"action": {"type": "confirm_cancel", "appointment_id": cancel["id"]}})
        c2.button("No, keep it", key=f"ck_{idx}", on_click=send, kwargs={"message": "no"})

    if ui.get("intake_form") and active:
        with st.form(key=f"intake_{idx}"):
            st.caption(ui["intake_form"].get("notice", ""))
            name = st.text_input("Full name")
            phone = st.text_input("Mobile number", placeholder="e.g. 98765 43210")
            email = st.text_input("E-mail (optional)")
            consent = st.checkbox("I agree to this use of my contact details")
            if st.form_submit_button("Send verification code", type="primary"):
                send(action={"type": "submit_intake", "full_name": name, "phone": phone,
                             "email": email or None, "consent": consent})
                st.rerun()

    otp = ui.get("otp_form")
    if otp and active:
        if otp.get("demo_code"):
            st.info(f"Simulated SMS to {otp.get('phone_masked')}: your code is **{otp['demo_code']}**", icon="📱")
        with st.form(key=f"otp_{idx}"):
            code = st.text_input("6-digit code", max_chars=6)
            c1, c2 = st.columns(2)
            if c1.form_submit_button("Verify", type="primary"):
                send(action={"type": "verify_otp", "code": code.strip()})
                st.rerun()
            if c2.form_submit_button("Resend code"):
                send(action={"type": "resend_otp"})
                st.rerun()

    ins = ui.get("insurance_form")
    if ins and active:
        with st.form(key=f"ins_{idx}"):
            providers = ins.get("providers", [])
            names = [p["name"] for p in providers]
            choice = st.selectbox("Insurer", names) if names else st.text_input("Insurer")
            member = st.text_input("Member ID (as printed on your card)")
            if st.form_submit_button("Check eligibility", type="primary"):
                code = next((p["code"] for p in providers if p["name"] == choice), choice)
                send(action={"type": "insurance_check", "provider": code, "member_id": member.strip()})
                st.rerun()

    res = ui.get("insurance_result")
    if res:
        st.info(f"Insurance check {res['reference']}: {res['provider']} · member {res['member_id_masked']} · "
                f"status **{res['status']}**", icon="🛡️")

    ap = ui.get("approval")
    if ap:
        st.warning(f"Waiting for hospital staff: request {ap['reference']} ({ap['type'].replace('_', ' ')}). "
                   "Use **Check for updates** to see the decision.", icon="⏳")

    tk = ui.get("ticket")
    if tk:
        st.info(f"Support ticket {tk['reference']} · {badge(tk['status'])}", icon="🎫")

    for n in ui.get("notifications", []):
        st.caption(f"{n['channel'].upper()} to {n['recipient']}: {badge(n['status'])}")

    replies = ui.get("quick_replies", [])
    if replies and active:
        cols = st.columns(min(len(replies), 4))
        for i, text in enumerate(replies):
            cols[i % 4].button(text, key=f"qr_{idx}_{i}", on_click=send, kwargs={"message": text})


def render_sources(sources: list[dict]) -> None:
    if sources:
        with st.expander("Sources"):
            for s in sources:
                st.markdown(f"- **{s['title']}** › {s['section']}  \n  `{s['source']}` · relevance {s['score']:.2f}")
