"""Notification templates: validation, rendering and escaping."""
import copy
import json

import pytest

from app.services.notification_templates import (
    ALLOWED, TEMPLATE_FILE, TemplateError, load_templates, render, validate,
)

VALUES = {"hospital_name": "Greenfield City Hospital", "hospital_address": "12 Lakeview Road",
          "hospital_phone": "+91-80-5550-0000", "patient_name": "Ravi Kumar", "doctor_name": "Dr. Neha Kapoor",
          "department_name": "Cardiology", "room": "204", "appointment_date": "Mon 29 Dec 2026",
          "appointment_time": "10:30 AM", "appointment_reference": "APT-7KQ2", "old_date": "Sun 28 Dec 2026",
          "old_time": "09:00 AM"}


def raw() -> dict:
    return json.loads(TEMPLATE_FILE.read_text(encoding="utf-8-sig"))


def test_shipped_templates_are_valid_and_cover_every_event():
    t = load_templates()
    assert set(t) == set(ALLOWED)
    assert "email_subject" not in t["otp"]  # OTP is SMS only


def test_confirmation_renders_all_details():
    sms = render("confirmation", "sms", VALUES)
    for v in ("APT-7KQ2", "Dr. Neha Kapoor", "Cardiology", "Mon 29 Dec 2026", "10:30 AM", "204", "+91-80-5550-0000"):
        assert v in sms.text
    mail = render("confirmation", "email", VALUES)
    assert mail.subject == "Appointment confirmed: APT-7KQ2"
    assert "12 Lakeview Road" in mail.text and "{{" not in mail.text and "{{" not in mail.html


def test_reschedule_has_old_and_new_times():
    sms = render("reschedule", "sms", VALUES).text
    assert "Sun 28 Dec 2026 09:00 AM" in sms and "Mon 29 Dec 2026 at 10:30 AM" in sms


def test_unknown_placeholder_is_rejected():
    data = raw()
    data["events"]["confirmation"]["sms"] += " {{diagnosis}}"
    with pytest.raises(TemplateError, match="diagnosis"):
        validate(data)


def test_misspelled_and_malformed_placeholders_are_rejected():
    data = raw()
    data["events"]["reminder"]["email_subject"] = "Reminder {{doctor_nme}}"
    data["events"]["cancellation"]["sms"] += " {{ appointment_reference }"
    with pytest.raises(TemplateError) as e:
        validate(data)
    assert "doctor_nme" in str(e.value) and "malformed" in str(e.value)


def test_missing_required_placeholder_and_missing_event_are_rejected():
    data = raw()
    data["events"]["otp"]["sms"] = "Your code is ready."
    del data["events"]["reminder_2h"]
    with pytest.raises(TemplateError) as e:
        validate(data)
    assert "otp_code" in str(e.value) and "reminder_2h: template missing" in str(e.value)


def test_unknown_event_is_rejected():
    data = copy.deepcopy(raw())
    data["events"]["birthday"] = {"sms": "Happy birthday"}
    with pytest.raises(TemplateError, match="birthday"):
        validate(data)


def test_patient_values_are_escaped_in_html_email():
    evil = {**VALUES, "patient_name": '<script>alert(1)</script> "x"'}
    mail = render("confirmation", "email", evil)
    assert "<script>" not in mail.html and "&lt;script&gt;" in mail.html
    assert "<script>" in mail.text  # the plain-text part is text, not markup


def test_values_cannot_add_lines_or_control_characters():
    sms = render("general", "sms", {**VALUES, "message": "Line one\r\nBcc: x@y.z\x07"}).text
    assert "\x07" not in sms
    mail = render("general", "email", {**VALUES, "subject": "Hello\r\nBcc: attacker@example.com", "message": "m"})
    assert "\n" not in mail.subject and "\r" not in mail.subject


def test_otp_has_no_email_template():
    with pytest.raises(TemplateError):
        render("otp", "email", {"otp_code": "123456"})
