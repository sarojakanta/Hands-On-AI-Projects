"""Input validation for chat messages and structured UI actions."""
import re
import unicodedata

from pydantic import BaseModel, Field, field_validator

from app.core.errors import ValidationFailed

MAX_MESSAGE_CHARS = 2000

ACTION_TYPES = {
    "select_doctor", "select_slot", "confirm_booking", "decline_booking", "show_appointments", "cancel_request",
    "confirm_cancel", "reschedule_request", "confirm_reschedule", "submit_intake", "verify_otp", "resend_otp",
    "insurance_check", "insurance_submit_review", "request_human", "send_reminder", "approval_resolved",
}


def clean_text(text: str) -> str:
    """NFKC-normalize, drop control/format characters (zero-width tricks), collapse whitespace."""
    text = unicodedata.normalize("NFKC", text or "")
    text = "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch)[0] != "C")
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def validate_message(text: str) -> str:
    cleaned = clean_text(text)
    if len(cleaned) > MAX_MESSAGE_CHARS:
        raise ValidationFailed(f"Message is too long (max {MAX_MESSAGE_CHARS} characters)", code="MESSAGE_TOO_LONG")
    return cleaned


class ChatAction(BaseModel):
    """A structured UI action (button press). Values are validated, never trusted for identity."""

    type: str
    doctor_id: int | None = Field(None, ge=1)
    slot_id: int | None = Field(None, ge=1)
    appointment_id: int | None = Field(None, ge=1)
    full_name: str | None = Field(None, max_length=80)
    phone: str | None = Field(None, max_length=20)
    email: str | None = Field(None, max_length=160)
    consent: bool | None = None
    code: str | None = Field(None, max_length=6)
    provider: str | None = Field(None, max_length=80)
    member_id: str | None = Field(None, max_length=24)
    reference: str | None = Field(None, max_length=20)
    reason: str | None = Field(None, max_length=200)

    @field_validator("type")
    @classmethod
    def _known(cls, v: str) -> str:
        if v not in ACTION_TYPES or v == "approval_resolved":  # approval_resolved is internal only
            raise ValueError("Unknown action type")
        return v
