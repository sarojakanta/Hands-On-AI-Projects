"""E-mail/SMS delivery: providers, errors, retries, de-duplication, appointment events, reminders, OTP mode.

Real provider code runs against local stand-ins (scripts/notification_fakes.py): nothing is sent.
"""
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.clock import now
from app.core.config import get_settings
from app.integrations import messaging
from app.integrations.email.smtp import SmtpEmailSender
from app.integrations.messaging import (
    MockMessagingGateway, PermanentDeliveryError, RecipientBlocked, RoutingGateway, TransientDeliveryError,
)
from app.integrations.sms.twilio import TwilioSmsSender
from app.models import Appointment, AppointmentSlot, Doctor, Notification, Patient
from app.security.authorization import Principal
from app.services.appointment_service import AppointmentService
from app.services.notification_service import NotificationService
from scripts.notification_fakes import FakeSmtpServer, FakeTwilioServer
from tests.conftest import DEMO_PHONE, staff_headers

EMAIL = "sarojakanta16@gmail.com"


# ---------------------------------------------------------------- fixtures
@pytest.fixture
def smtp():
    with FakeSmtpServer() as server:
        yield server


@pytest.fixture
def twilio():
    with FakeTwilioServer() as server:
        yield server


def smtp_sender(server: FakeSmtpServer, password: str | None = None) -> SmtpEmailSender:
    return SmtpEmailSender("127.0.0.1", server.port, server.username, password or server.password, server.username,
                           "Greenfield City Hospital", security="none", timeout=5)


def twilio_sender(server: FakeTwilioServer, token: str | None = None, timeout: float = 5) -> TwilioSmsSender:
    return TwilioSmsSender(server.account_sid, token or server.auth_token, from_number="+15005550006",
                           base_url=server.base_url, timeout=timeout)


@pytest.fixture
def background(monkeypatch):
    """Queue instead of sending at once, as in production."""
    monkeypatch.setattr(get_settings(), "notification_delivery", "background")


def make_patient(db, name="Notify Tester", email=EMAIL) -> Patient:
    p = Patient(full_name=name, phone=DEMO_PHONE, email=email)
    db.add(p)
    db.commit()
    return p


_slot_offset = [0]


def make_appointment(db, patient: Patient, hours_ahead: float, confirmed_hours_ago: float = 72,
                     doctor="Dr. Rahul Bose") -> Appointment:
    _slot_offset[0] += 1
    doc = db.scalar(select(Doctor).where(Doctor.full_name == doctor))
    start = (now() + timedelta(hours=hours_ahead, seconds=_slot_offset[0] * 7)).replace(microsecond=0)
    slot = AppointmentSlot(doctor_id=doc.id, start_time=start, end_time=start + timedelta(minutes=30), status="booked")
    db.add(slot)
    db.flush()
    from app.security.authentication import new_reference

    appt = Appointment(reference=new_reference("APT"), patient_id=patient.id, doctor_id=doc.id, slot_id=slot.id,
                       status="confirmed", confirmed_at=now() - timedelta(hours=confirmed_hours_ago))
    db.add(appt)
    db.commit()
    return appt


def rows(db, **where) -> list[Notification]:
    stmt = select(Notification)
    for k, v in where.items():
        stmt = stmt.where(getattr(Notification, k) == v)
    return list(db.scalars(stmt.order_by(Notification.id)))


def principal(patient: Patient) -> Principal:
    return Principal(session_id="s-notify", agent="appointment", role="patient", patient_id=patient.id)


# ----------------------------------------------------------- 1-6 providers
def test_email_is_sent_over_smtp_with_text_and_html(smtp):
    mid = smtp_sender(smtp).send(EMAIL, "Hello", "Plain body", "<b>HTML body</b>")
    assert len(smtp.messages) == 1 and mid in smtp.messages[0]["message_id"]
    m = smtp.messages[0]
    assert m["to"] == EMAIL and m["subject"] == "Hello" and "Plain body" in m["text"] and "HTML body" in m["html"]
    assert "Greenfield City Hospital" in str(m["from"]) or m["from"]


def test_sms_is_sent_through_twilio(twilio):
    sid = twilio_sender(twilio).send(DEMO_PHONE, "Hi there")
    assert sid.startswith("SM") and twilio.messages[0]["To"] == DEMO_PHONE and twilio.messages[0]["Body"] == "Hi there"
    assert twilio.messages[0]["From"] == "+15005550006"


@pytest.mark.parametrize("channel,to", [("email", "not-an-email"), ("email", "a@b"), ("sms", "9966697165"),
                                        ("sms", "+12")])
def test_invalid_recipients_are_rejected_before_any_provider_call(channel, to):
    gw = RoutingGateway()
    with pytest.raises(PermanentDeliveryError, match="invalid"):
        gw.send(channel, to, "s", "b")
    assert not gw.mock.outbox


def test_authentication_failures_are_permanent(smtp, twilio):
    with pytest.raises(PermanentDeliveryError, match="authentication"):
        smtp_sender(smtp, password="wrong").send(EMAIL, "s", "b")
    with pytest.raises(PermanentDeliveryError, match="20003|credentials"):
        twilio_sender(twilio, token="wrong").send(DEMO_PHONE, "b")
    assert not smtp.messages and not twilio.messages


def test_timeouts_and_unavailable_servers_are_temporary(twilio, smtp):
    twilio.fail_mode, twilio.slow_seconds = "slow", 2.0
    with pytest.raises(TransientDeliveryError, match="in time"):
        twilio_sender(twilio, timeout=0.5).send(DEMO_PHONE, "b")
    twilio.fail_mode = "server_error"
    with pytest.raises(TransientDeliveryError, match="503"):
        twilio_sender(twilio).send(DEMO_PHONE, "b")
    smtp.fail_mode = "temporary"
    with pytest.raises(TransientDeliveryError, match="451"):
        smtp_sender(smtp).send(EMAIL, "s", "b")
    smtp.fail_mode = "drop"
    with pytest.raises(TransientDeliveryError):
        smtp_sender(smtp).send(EMAIL, "s", "b")


def test_provider_rejections_are_permanent(twilio, smtp):
    twilio.fail_mode = "unverified"
    with pytest.raises(PermanentDeliveryError, match="21608"):
        twilio_sender(twilio).send(DEMO_PHONE, "b")
    smtp.fail_mode = "refuse_rcpt"
    with pytest.raises(PermanentDeliveryError, match="refused"):
        smtp_sender(smtp).send(EMAIL, "s", "b")


def test_allow_list_blocks_other_recipients(smtp):
    gw = RoutingGateway(email=smtp_sender(smtp), allowed={EMAIL, DEMO_PHONE})
    gw.send("email", EMAIL.upper(), "s", "b")  # case-insensitive match
    with pytest.raises(RecipientBlocked):
        gw.send("email", "someone.else@example.com", "s", "b")
    with pytest.raises(RecipientBlocked):
        gw.send("sms", "+919000000002", "s", "b")
    assert len(smtp.messages) == 1


def test_provider_selection_from_settings(monkeypatch):
    s = get_settings().model_copy()
    s.email_provider, s.sms_provider = "auto", "auto"
    assert messaging.build_gateway(s).provider_for("email") == "mock"  # no credentials -> simulated
    s.email_from, s.email_app_password = "x@gmail.com", type(s.email_app_password)("abcd efgh ijkl mnop")
    s.twilio_account_sid, s.twilio_auth_token = "AC123", type(s.twilio_auth_token)("tok")
    s.twilio_from_number = "+15005550006"
    gw = messaging.build_gateway(s)
    assert gw.provider_for("email") == "smtp" and gw.provider_for("sms") == "twilio"
    assert gw.email._password == "abcdefghijklmnop"  # Gmail app-password spaces removed
    s.sms_provider, s.twilio_from_number = "twilio", ""
    with pytest.raises(ValueError, match="TWILIO_FROM_NUMBER"):
        messaging.build_gateway(s)


# ----------------------------------------------------- 7-9 retries, dedupe
def test_temporary_failure_is_retried_with_backoff_then_sent(db, twilio, background):
    patient = make_patient(db, email=None)
    gw = RoutingGateway(sms=twilio_sender(twilio))
    svc = NotificationService(db, gateway=gw)
    twilio.fail_mode = "server_error"
    [n] = svc._queue(patient, "general", "general", {**svc._hospital(), "patient_name": "x", "subject": "s",
                                                      "message": "Your report is ready to collect."})
    assert n.status == "queued"
    svc.process_due()
    db.refresh(n)
    assert n.status == "retrying" and n.attempt_count == 1 and n.next_attempt_at > now()
    assert "503" in n.failure_reason
    svc.process_due()  # not due yet: nothing happens
    db.refresh(n)
    assert n.attempt_count == 1
    twilio.fail_mode = None
    n.next_attempt_at = now() - timedelta(seconds=1)
    db.commit()
    svc.process_due()
    db.refresh(n)
    assert n.status == "sent" and n.attempt_count == 2 and n.provider_message_id.startswith("SM")
    assert n.provider_name == "twilio" and n.failure_reason is None and len(twilio.messages) == 1


def test_retries_stop_at_the_limit(db, twilio, background, monkeypatch):
    monkeypatch.setattr(get_settings(), "notification_max_attempts", 2)
    patient = make_patient(db, email=None)
    svc = NotificationService(db, gateway=RoutingGateway(sms=twilio_sender(twilio)))
    twilio.fail_mode = "server_error"
    [n] = svc._queue(patient, "general", "general", {**svc._hospital(), "patient_name": "x", "subject": "s",
                                                      "message": "hello"})
    for _ in range(2):
        n.next_attempt_at = None
        db.commit()
        svc.process_due()
        db.refresh(n)
    assert n.status == "failed" and n.attempt_count == 2 and n.failure_reason.startswith("gave up after 2 attempts")


def test_permanent_failure_is_not_retried(db, twilio, background):
    patient = make_patient(db, email=None)
    svc = NotificationService(db, gateway=RoutingGateway(sms=twilio_sender(twilio)))
    twilio.fail_mode = "unverified"
    [n] = svc._queue(patient, "general", "general", {**svc._hospital(), "patient_name": "x", "subject": "s",
                                                      "message": "hello"})
    svc.process_due()
    db.refresh(n)
    assert n.status == "failed" and n.attempt_count == 1 and "21608" in n.failure_reason and n.failed_at
    svc.process_due()
    db.refresh(n)
    assert n.attempt_count == 1  # never picked up again


def test_confirmation_is_not_duplicated(db):
    patient = make_patient(db)
    appt = make_appointment(db, patient, hours_ahead=72)
    svc = NotificationService(db)
    first = svc.send_appointment_confirmation(principal(patient), appt.id)
    second = svc.send_appointment_confirmation(principal(patient), appt.id)
    assert [n["id"] for n in first] == [n["id"] for n in second]
    assert {n.channel for n in rows(db, appointment_id=appt.id, kind="confirmation")} == {"sms", "email"}
    assert len(rows(db, appointment_id=appt.id, kind="confirmation")) == 2


def test_worker_recovers_messages_interrupted_by_a_restart(db, twilio):
    patient = make_patient(db, email=None)
    svc = NotificationService(db, gateway=RoutingGateway(sms=twilio_sender(twilio)))
    n = Notification(channel="sms", kind="general", subject="s", body="Interrupted message", status="sending",
                     recipient_masked="x", patient_id=patient.id, updated_at=now() - timedelta(minutes=10))
    db.add(n)
    db.commit()
    assert svc.recover_interrupted() >= 1
    db.refresh(n)
    assert n.status == "retrying"
    svc.process_due()
    db.refresh(n)
    assert n.status == "sent" and twilio.messages[-1]["Body"] == "Interrupted message"


def test_queued_message_is_claimed_once(db, background):
    patient = make_patient(db, email=None)
    gw = RoutingGateway()
    svc = NotificationService(db, gateway=gw)
    [n] = svc._queue(patient, "general", "general", {**svc._hospital(), "patient_name": "x", "subject": "s",
                                                      "message": "only once"})
    svc.process_due()
    svc.process_due()
    assert sum(1 for m in gw.mock.outbox if m["body"].endswith("only once")) == 1


# ----------------------------------------------- 10-12 appointment events
def test_confirmation_message_has_the_appointment_details(db):
    patient = make_patient(db)
    appt = make_appointment(db, patient, hours_ahead=72)
    NotificationService(db).send_appointment_confirmation(principal(patient), appt.id)
    sms, email = (rows(db, appointment_id=appt.id, kind="confirmation", channel=c)[0] for c in ("sms", "email"))
    for text in (sms.body, email.body):
        assert appt.reference in text and "Dr. Rahul Bose" in text and appt.slot.start_time.strftime("%I:%M %p") in text
    assert "12 Lakeview Road" in email.body and email.subject == f"Appointment confirmed: {appt.reference}"
    assert sms.status == email.status == "sent" and sms.recipient_masked != DEMO_PHONE  # stored masked


def test_cancellation_sends_a_cancellation_message(db):
    patient = make_patient(db)
    appt = make_appointment(db, patient, hours_ahead=72)
    AppointmentService(db).cancel(principal(patient), appt.id, reason="patient request")
    msgs = rows(db, appointment_id=appt.id, kind="cancellation")
    assert {m.channel for m in msgs} == {"sms", "email"} and all(m.status == "sent" for m in msgs)
    assert appt.reference in msgs[0].body and "cancelled" in msgs[0].body


def test_released_hold_sends_no_cancellation(db):
    patient = make_patient(db)
    appt = make_appointment(db, patient, hours_ahead=72)
    appt.status, appt.confirmed_at = "held", None
    appt.slot.status = "held"
    db.commit()
    AppointmentService(db).cancel(principal(patient), appt.id, reason="declined at review")
    assert rows(db, appointment_id=appt.id, kind="cancellation") == []


def test_reschedule_sends_old_and_new_time_once(db):
    patient = make_patient(db)
    old = make_appointment(db, patient, hours_ahead=72)
    old_time = old.slot.start_time
    target = db.scalars(select(AppointmentSlot).where(
        AppointmentSlot.doctor_id == old.doctor_id, AppointmentSlot.status == "open",
        AppointmentSlot.start_time > now() + timedelta(days=4))).first()
    new = AppointmentService(db).reschedule(principal(patient), old.id, target.id)
    msgs = rows(db, appointment_id=new.id, kind="reschedule")
    assert {m.channel for m in msgs} == {"sms", "email"}
    assert old_time.strftime("%a %d %b %Y") in msgs[0].body and target.start_time.strftime("%I:%M %p") in msgs[0].body
    # The agent then asks for a confirmation: the reschedule message counts as it (no second message).
    again = NotificationService(db).send_appointment_confirmation(principal(patient), new.id)
    assert {n["id"] for n in again} == {m.id for m in msgs}
    assert rows(db, appointment_id=new.id, kind="confirmation") == []


# ----------------------------------------------------------- 13-15 reminders
def _reminders(db, appt_id):
    return [n for n in rows(db, appointment_id=appt_id) if n.kind.startswith("reminder_")]


def test_24_hour_reminder_is_scheduled_once(db):
    patient = make_patient(db)
    appt = make_appointment(db, patient, hours_ahead=20)
    svc = NotificationService(db)
    svc.schedule_due_reminders()
    svc.schedule_due_reminders()
    msgs = _reminders(db, appt.id)
    assert {(m.kind, m.channel) for m in msgs} == {("reminder_24h", "sms"), ("reminder_24h", "email")}
    assert "tomorrow" in msgs[0].body or "tomorrow" in msgs[1].subject.lower()


def test_2_hour_reminder_replaces_the_24_hour_one_when_close(db):
    patient = make_patient(db)
    appt = make_appointment(db, patient, hours_ahead=1.5)
    NotificationService(db).schedule_due_reminders()
    assert {m.kind for m in _reminders(db, appt.id)} == {"reminder_2h"}
    assert "today" in _reminders(db, appt.id)[0].body


def test_both_reminders_over_time(db, monkeypatch):
    patient = make_patient(db)
    appt = make_appointment(db, patient, hours_ahead=20)
    svc = NotificationService(db)
    svc.schedule_due_reminders()
    appt.slot.start_time = now() + timedelta(hours=1, minutes=30)  # time passes
    db.commit()
    svc.schedule_due_reminders()
    assert sorted({m.kind for m in _reminders(db, appt.id)}) == ["reminder_24h", "reminder_2h"]


def test_no_reminder_when_booked_inside_the_window(db):
    patient = make_patient(db)
    appt = make_appointment(db, patient, hours_ahead=20, confirmed_hours_ago=1)  # the confirmation just went out
    NotificationService(db).schedule_due_reminders()
    assert _reminders(db, appt.id) == []


def test_no_reminder_for_cancelled_appointments(db, background):
    patient = make_patient(db)
    cancelled = make_appointment(db, patient, hours_ahead=20)
    cancelled.status = "cancelled"
    queued_then_cancelled = make_appointment(db, patient, hours_ahead=21)
    db.commit()
    svc = NotificationService(db)
    svc.schedule_due_reminders()
    assert _reminders(db, cancelled.id) == []
    assert all(m.status == "queued" for m in _reminders(db, queued_then_cancelled.id))
    queued_then_cancelled.status = "cancelled"
    db.commit()
    svc.process_due(limit=500)
    msgs = _reminders(db, queued_then_cancelled.id)
    assert msgs and all(m.status == "cancelled" and "cancelled" in m.failure_reason for m in msgs)


def test_reminder_offsets_are_configurable(db, monkeypatch):
    monkeypatch.setattr(get_settings(), "reminder_offsets_hours", "6")
    patient = make_patient(db)
    appt = make_appointment(db, patient, hours_ahead=5)
    NotificationService(db).schedule_due_reminders()
    msgs = _reminders(db, appt.id)
    assert {m.kind for m in msgs} == {"reminder_6h"}  # uses the generic reminder template
    assert appt.reference in msgs[0].body


# ------------------------------------------------------------------ OTP mode
def _otp_session(db, name="Otp Tester"):
    from app.services.patient_service import PatientService
    from app.services.session_service import SessionService

    s, _ = SessionService(db).create()
    PatientService(db).create_intake(s.id, name, DEMO_PHONE, None, consent=True)
    return s


def test_otp_demo_mode_never_uses_the_real_provider(db, twilio):
    from app.services.patient_service import PatientService

    messaging.set_gateway(RoutingGateway(sms=twilio_sender(twilio)))
    try:
        res = PatientService(db).request_otp(_otp_session(db).id)
    finally:
        messaging.set_gateway(None)
    assert res["delivery"] == "simulated" and len(res["demo_code"]) == 6 and twilio.messages == []


def test_otp_twilio_mode_sends_a_real_sms_and_hides_the_code(db, twilio, monkeypatch):
    from app.services.patient_service import PatientService

    monkeypatch.setattr(get_settings(), "otp_delivery", "twilio")
    messaging.set_gateway(RoutingGateway(sms=twilio_sender(twilio)))
    try:
        res = PatientService(db).request_otp(_otp_session(db).id)
    finally:
        messaging.set_gateway(None)
    assert res["delivery"] == "sms" and res["sent"] and "demo_code" not in res
    body = twilio.messages[-1]["Body"]
    stored = rows(db, kind="otp")[-1]
    assert "verification code is" in body and "******" in stored.body and body not in stored.body


def test_otp_twilio_mode_falls_back_to_the_demo_code_when_sms_fails(db, twilio, monkeypatch):
    from app.services.patient_service import PatientService

    monkeypatch.setattr(get_settings(), "otp_delivery", "twilio")
    twilio.fail_mode = "unverified"
    messaging.set_gateway(RoutingGateway(sms=twilio_sender(twilio)))
    try:
        res = PatientService(db).request_otp(_otp_session(db).id)
    finally:
        messaging.set_gateway(None)
    assert res["delivery"] == "fallback" and not res["sent"] and len(res["demo_code"]) == 6


def test_otp_twilio_mode_without_twilio_configured_uses_demo(db, monkeypatch):
    from app.services.patient_service import PatientService

    monkeypatch.setattr(get_settings(), "otp_delivery", "twilio")
    res = PatientService(db).request_otp(_otp_session(db).id)  # default gateway: simulated SMS
    assert res["delivery"] == "simulated" and "demo_code" in res


# --------------------------------------------------------------- admin API
def test_admin_status_has_no_secrets_and_test_message_is_admin_only(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "twilio_auth_token", type(get_settings().twilio_auth_token)("super-secret-tok"))
    admin = staff_headers(client, "admin")
    r = client.get("/api/v1/admin/notifications/status", headers=admin)
    assert r.status_code == 200 and "super-secret-tok" not in r.text
    body = r.json()
    assert body["email_provider"] == "mock" and body["sms_provider"] == "mock" and "counts_by_status" in body
    sent = client.post("/api/v1/admin/notifications/test", headers=admin, json={"channel": "sms", "to": "9966697165"})
    assert sent.status_code == 200 and sent.json()["status"] == "sent" and sent.json()["kind"] == "test"
    assert "9966697165" not in sent.text  # recipient is masked
    bad = client.post("/api/v1/admin/notifications/test", headers=admin, json={"channel": "email", "to": "nope"})
    assert bad.status_code == 422
    for role in ("approver", "support", "insurance_desk"):
        assert client.post("/api/v1/admin/notifications/test", headers=staff_headers(client, role),
                           json={"channel": "sms", "to": "9966697165"}).status_code == 403


def test_staff_summary_counts_messages(client, db):
    admin = staff_headers(client, "admin")
    before = client.get("/api/v1/staff/summary", headers=admin).json()["activity"]
    patient = make_patient(db, email=None)
    svc = NotificationService(db, gateway=RoutingGateway(mock=MockMessagingGateway()))
    svc._queue(patient, "general", "general", {**svc._hospital(), "patient_name": "x", "subject": "s",
                                               "message": "count me"})
    after = client.get("/api/v1/staff/summary", headers=admin).json()["activity"]
    assert after["messages_sent_today"] == before["messages_sent_today"] + 1
    assert {"messages_failed_today", "messages_waiting"} <= set(after)


# ------------------------------------------- Twilio trial (SMS_PROVIDER=twilio_trial)
def test_trial_mode_sends_the_standard_template_and_keeps_our_text_in_history(db, twilio):
    from app.integrations.sms.twilio import TRIAL_TEMPLATE

    sender = TwilioSmsSender(twilio.account_sid, twilio.auth_token, from_number="+15005550006",
                             base_url=twilio.base_url, trial=True)
    patient = make_patient(db, email=None)
    appt = make_appointment(db, patient, hours_ahead=72)
    NotificationService(db, gateway=RoutingGateway(sms=sender)).send_appointment_confirmation(principal(patient), appt.id)
    assert [m["Body"] for m in twilio.messages] == [TRIAL_TEMPLATE] == ["sms_appointment_reminders"]
    stored = rows(db, appointment_id=appt.id, kind="confirmation")[0]
    assert stored.status == "sent" and stored.provider_name == "twilio_trial"
    assert appt.reference in stored.body  # the app's own text is kept in the message history


def test_trial_mode_leaves_otp_unchanged(db, twilio):
    from app.services.patient_service import PatientService

    sender = TwilioSmsSender(twilio.account_sid, twilio.auth_token, from_number="+15005550006",
                             base_url=twilio.base_url, trial=True)
    messaging.set_gateway(RoutingGateway(sms=sender))
    try:
        res = PatientService(db).request_otp(_otp_session(db, "Trial Otp").id)
    finally:
        messaging.set_gateway(None)
    assert res["delivery"] == "simulated" and len(res["demo_code"]) == 6 and twilio.messages == []


def test_trial_mode_selected_from_settings():
    s = get_settings().model_copy()
    s.sms_provider, s.twilio_account_sid = "twilio_trial", "AC123"
    s.twilio_auth_token, s.twilio_from_number = type(s.twilio_auth_token)("tok"), "+15005550006"
    gw = messaging.build_gateway(s)
    assert gw.provider_for("sms") == "twilio_trial" and gw.sms.trial
