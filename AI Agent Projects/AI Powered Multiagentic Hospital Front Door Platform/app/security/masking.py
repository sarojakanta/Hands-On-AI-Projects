"""Masking helpers for storage, logs and outbound LLM prompts."""
import re
from typing import Any

from app.security.pii_detector import ALL_ENTITIES, CONTACT_ENTITIES, PiiDetector, PiiSpan, get_detector

# Structured identifiers (phone, e-mail, Aadhaar, PAN, card, member id) have fixed formats, so the
# deterministic regex layer is used for storage/audit masking. It needs no model load, which keeps
# audit writes and MCP servers fast. Presidio NER is used for outbound LLM prompts (names, locations).
_regex_detector = PiiDetector(use_presidio=False)

_SENSITIVE_KEYS = re.compile(r"(?i)(phone|email|mobile|full_name|patient_name|member_id|otp|otp_code|password|token|secret|address|dob)")


def mask_phone(phone: str) -> str:
    """``+919000000001`` -> ``+91*******001`` (keeps country prefix and last 3 digits)."""
    digits = re.sub(r"\D", "", phone)
    if len(digits) < 6:
        return "***"
    prefix = "+" + digits[:2] if phone.strip().startswith("+") else ""
    return f"{prefix}{'*' * max(len(digits) - 5, 3)}{digits[-3:]}"


def mask_email(email: str) -> str:
    """``ravi.kumar@example.test`` -> ``r***@example.test``."""
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}" if domain else "***"


def _replacement(span: PiiSpan, original: str, placeholder_only: bool) -> str:
    if placeholder_only:
        return f"<{span.entity}>"
    if span.entity == "PHONE_NUMBER":
        return mask_phone(original)
    if span.entity == "EMAIL_ADDRESS":
        return mask_email(original)
    return f"<{span.entity}>"


def _apply(text: str, spans: list[PiiSpan], placeholder_only: bool) -> str:
    out, last = [], 0
    for s in spans:
        out.append(text[last:s.start])
        out.append(_replacement(s, text[s.start:s.end], placeholder_only))
        last = s.end
    out.append(text[last:])
    return "".join(out)


def mask_contact_pii(text: str) -> str:
    """Mask phone numbers, e-mails and government/insurance identifiers (names kept).

    Used for data minimization of stored chat messages, ticket text and audit details.
    """
    if not text:
        return text
    return _apply(text, _regex_detector.detect(text, CONTACT_ENTITIES), placeholder_only=False)


def mask_for_llm(text: str) -> str:
    """Replace every detected PII span (including names) with ``<ENTITY>`` placeholders."""
    if not text:
        return text
    return _apply(text, get_detector().detect(text, ALL_ENTITIES), placeholder_only=True)


def mask_mapping(data: Any) -> Any:
    """Recursively mask values of sensitive-looking keys and PII inside strings (for audit details)."""
    if isinstance(data, dict):
        return {k: ("***" if isinstance(v, (str, int)) and _SENSITIVE_KEYS.search(str(k)) else mask_mapping(v))
                for k, v in data.items()}
    if isinstance(data, (list, tuple)):
        return [mask_mapping(v) for v in data]
    if isinstance(data, str):
        return mask_contact_pii(data)
    return data
