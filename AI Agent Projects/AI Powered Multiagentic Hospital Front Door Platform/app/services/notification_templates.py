"""Patient message templates (``data/notification_templates.json``).

Each event has an SMS text and, except OTP, an e-mail subject and body. Placeholders look like
``{{patient_name}}``. The file is validated when loaded: an unknown placeholder, a missing required
placeholder or a missing event raises :class:`TemplateError`, so a broken template stops the app at
startup instead of sending a half-filled message.

Values are inserted as plain text in SMS and plain-text e-mail, and HTML-escaped in the HTML e-mail,
so names typed by patients cannot inject markup or scripts.
"""
import html
import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from app.core.config import DATA_DIR

TEMPLATE_FILE = DATA_DIR / "notification_templates.json"
PLACEHOLDER = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")
ANY_BRACES = re.compile(r"\{\{|\}\}")

HOSPITAL = {"hospital_name", "hospital_address", "hospital_phone"}
APPOINTMENT = {"patient_name", "doctor_name", "department_name", "room", "appointment_date", "appointment_time",
               "appointment_reference"}
# Allowed placeholders per event, and the ones each SMS must contain.
ALLOWED: dict[str, set[str]] = {
    "otp": HOSPITAL | {"otp_code", "otp_minutes"},
    "confirmation": HOSPITAL | APPOINTMENT,
    "cancellation": HOSPITAL | APPOINTMENT,
    "reschedule": HOSPITAL | APPOINTMENT | {"old_date", "old_time"},
    "reminder": HOSPITAL | APPOINTMENT,
    "reminder_24h": HOSPITAL | APPOINTMENT,
    "reminder_2h": HOSPITAL | APPOINTMENT,
    "general": HOSPITAL | {"patient_name", "message", "subject"},
    "test": HOSPITAL,
}
REQUIRED_SMS: dict[str, set[str]] = {
    "otp": {"otp_code"},
    "confirmation": {"appointment_reference", "appointment_date", "appointment_time"},
    "cancellation": {"appointment_reference"},
    "reschedule": {"appointment_reference", "appointment_date", "appointment_time"},
    "reminder": {"appointment_date", "appointment_time"},
    "reminder_24h": {"appointment_time"},
    "reminder_2h": {"appointment_time"},
    "general": {"message"},
    "test": set(),
}
EMAIL_EVENTS = set(ALLOWED) - {"otp"}  # one-time codes go by SMS only
SMS_MAX_CHARS = 640  # four SMS segments; longer texts are rejected


class TemplateError(ValueError):
    """The template file is invalid."""


@dataclass(frozen=True)
class Rendered:
    subject: str
    text: str
    html: str | None = None


def _check(event: str, field: str, text: str, problems: list[str]) -> None:
    used = set(PLACEHOLDER.findall(text))
    unknown = used - ALLOWED[event]
    if unknown:
        problems.append(f"{event}.{field}: unsupported placeholder(s) {sorted(unknown)}; "
                        f"allowed: {sorted(ALLOWED[event])}")
    if ANY_BRACES.search(PLACEHOLDER.sub("", text)):
        problems.append(f"{event}.{field}: malformed placeholder (use {{{{name}}}})")
    if field == "sms":
        missing = REQUIRED_SMS[event] - used
        if missing:
            problems.append(f"{event}.sms: missing required placeholder(s) {sorted(missing)}")


def validate(data: dict) -> dict[str, dict[str, str]]:
    """Return ``{event: {"sms", "email_subject", "email_body"}}`` or raise :class:`TemplateError`."""
    events = data.get("events") if isinstance(data, dict) else None
    if not isinstance(events, dict):
        raise TemplateError("notification templates: top-level 'events' object is missing")
    problems: list[str] = []
    out: dict[str, dict[str, str]] = {}
    for unknown in sorted(set(events) - set(ALLOWED)):
        problems.append(f"{unknown}: unknown event (known: {sorted(ALLOWED)})")
    for event in ALLOWED:
        t = events.get(event)
        if not isinstance(t, dict):
            problems.append(f"{event}: template missing")
            continue
        entry: dict[str, str] = {}
        sms = t.get("sms")
        if not isinstance(sms, str) or not sms.strip():
            problems.append(f"{event}.sms: text missing")
        else:
            _check(event, "sms", sms, problems)
            entry["sms"] = sms.strip()
        if event in EMAIL_EVENTS:
            subject, body = t.get("email_subject"), t.get("email_body")
            if isinstance(body, list):
                body = "\n".join(str(line) for line in body)
            if not isinstance(subject, str) or not subject.strip() or "\n" in subject:
                problems.append(f"{event}.email_subject: one-line text required")
            else:
                _check(event, "email_subject", subject, problems)
                entry["email_subject"] = subject.strip()
            if not isinstance(body, str) or not body.strip():
                problems.append(f"{event}.email_body: text missing")
            else:
                _check(event, "email_body", body, problems)
                entry["email_body"] = body.strip()
        out[event] = entry
    if problems:
        raise TemplateError("notification templates are invalid:\n- " + "\n- ".join(problems))
    return out


@lru_cache
def load_templates(path: str | None = None) -> dict[str, dict[str, str]]:
    file = Path(path) if path else TEMPLATE_FILE
    try:
        data = json.loads(file.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise TemplateError(f"notification templates file not found: {file}") from exc
    except json.JSONDecodeError as exc:
        raise TemplateError(f"notification templates file is not valid JSON: {exc}") from exc
    return validate(data)


def _fill(text: str, values: dict[str, str], escape: bool) -> str:
    def sub(m: re.Match) -> str:
        value = values.get(m.group(1), "")
        return html.escape(value) if escape else value

    return PLACEHOLDER.sub(sub, html.escape(text) if escape else text)


def _clean(values: dict) -> dict[str, str]:
    """Values as single-line plain text (no control characters, bounded length)."""
    out = {}
    for k, v in values.items():
        s = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", "" if v is None else str(v))
        out[k] = s[:600] if k == "message" else re.sub(r"\s+", " ", s).strip()[:200]
    return out


def render(event: str, channel: str, values: dict, templates: dict | None = None) -> Rendered:
    """Fill the template for ``event`` on ``channel`` ("sms" or "email")."""
    t = (templates or load_templates())[event]
    vals = _clean(values)
    if channel == "sms":
        text = re.sub(r"[ \t]+", " ", _fill(t["sms"], vals, escape=False)).strip()
        if len(text) > SMS_MAX_CHARS:
            text = text[: SMS_MAX_CHARS - 1] + "…"
        return Rendered(subject="", text=text)
    if channel != "email" or event not in EMAIL_EVENTS:
        raise TemplateError(f"no {channel} template for event '{event}'")
    subject = _fill(t["email_subject"], vals, escape=False)[:150]
    text = _fill(t["email_body"], vals, escape=False)
    body_html = "<br>\n".join(_fill(line, vals, escape=True) for line in t["email_body"].split("\n"))
    page = ('<div style="font-family:Segoe UI,Arial,sans-serif;font-size:15px;line-height:1.5;color:#1f2937">'
            f"{body_html}</div>")
    return Rendered(subject=subject, text=text, html=page)
