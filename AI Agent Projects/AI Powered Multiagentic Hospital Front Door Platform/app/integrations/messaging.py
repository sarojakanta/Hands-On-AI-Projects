"""Messaging gateway: routes e-mail and SMS to the configured providers.

* ``EMAIL_PROVIDER`` = ``smtp`` | ``mock`` | ``auto`` (SMTP when EMAIL_FROM and EMAIL_APP_PASSWORD are set).
* ``SMS_PROVIDER`` = ``twilio`` | ``mock`` | ``auto`` (Twilio when its account and sender are set).
* ``NOTIFY_ALLOWED_RECIPIENTS`` (optional) limits real messages to listed phones/e-mails, so demo data
  can never message a stranger. Blocked messages raise :class:`RecipientBlocked`.

The simulated provider delivers nothing: messages go to an in-memory outbox for demos and tests.
Callers use only ``send(channel, to, subject, body, html=None)`` and never see provider details.
"""
import re
import threading
import uuid
from collections import deque
from typing import Protocol

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.integrations.delivery_errors import (  # noqa: F401  (re-exported for callers)
    DeliveryError, PermanentDeliveryError, RecipientBlocked, TransientDeliveryError,
)
from app.security.masking import mask_email, mask_phone

log = get_logger(__name__)
PHONE_E164 = re.compile(r"^\+\d{8,15}$")
EMAIL = re.compile(r"^[\w.+-]{1,64}@[\w-]+(\.[\w-]+)+$")


class MessagingGateway(Protocol):
    def send(self, channel: str, to: str, subject: str, body: str, html: str | None = None) -> str: ...

    def provider_for(self, channel: str) -> str: ...


class MockMessagingGateway:
    """Simulated provider. Recipients containing ``fail`` or ending in ``0000`` are rejected (failure demo)."""

    name = "mock"

    def __init__(self, maxlen: int = 200):
        self.outbox: deque[dict] = deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def provider_for(self, channel: str) -> str:
        return self.name

    def send(self, channel: str, to: str, subject: str, body: str, html: str | None = None) -> str:
        if channel not in ("sms", "email"):
            raise PermanentDeliveryError(f"Unsupported channel {channel}")
        if not to or "fail" in to or to.endswith("0000"):
            raise PermanentDeliveryError("Recipient rejected by provider")
        message_id = f"MSG-{uuid.uuid4().hex[:12]}"
        with self._lock:
            self.outbox.append({"id": message_id, "channel": channel,
                                "to": mask_phone(to) if channel == "sms" else mask_email(to),
                                "subject": subject, "body": body, "html": html})
        return message_id


class RoutingGateway:
    """Sends each channel through its own provider and enforces recipient checks."""

    def __init__(self, email=None, sms=None, allowed: set[str] | None = None, mock: MockMessagingGateway | None = None):
        self.mock = mock or MockMessagingGateway()
        self.email, self.sms = email, sms  # None = simulated
        self.allowed = {a.strip().lower() for a in (allowed or set()) if a.strip()}

    def provider_for(self, channel: str) -> str:
        real = self.email if channel == "email" else self.sms if channel == "sms" else None
        return real.name if real is not None else self.mock.name

    def _check(self, channel: str, to: str) -> None:
        if channel == "sms" and not PHONE_E164.fullmatch(to or ""):
            raise PermanentDeliveryError("invalid phone number (E.164 format expected)")
        if channel == "email" and not EMAIL.fullmatch(to or ""):
            raise PermanentDeliveryError("invalid e-mail address")
        if self.allowed and to.strip().lower() not in self.allowed:
            raise RecipientBlocked("recipient not on NOTIFY_ALLOWED_RECIPIENTS")

    def send(self, channel: str, to: str, subject: str, body: str, html: str | None = None) -> str:
        if channel not in ("sms", "email"):
            raise PermanentDeliveryError(f"Unsupported channel {channel}")
        self._check(channel, to)
        if channel == "email" and self.email is not None:
            return self.email.send(to, subject, body, html)
        if channel == "sms" and self.sms is not None:
            return self.sms.send(to, body)
        return self.mock.send(channel, to, subject, body, html)


def _email_provider(s: Settings):
    choice = s.email_provider.strip().lower()
    configured = bool(s.email_from and s.email_app_password.get_secret_value())
    if choice == "mock" or (choice == "auto" and not configured):
        return None
    from app.integrations.email.smtp import SmtpEmailSender

    return SmtpEmailSender(s.smtp_host, s.smtp_port, s.smtp_username or s.email_from,
                           s.email_app_password.get_secret_value(), s.email_from, s.email_from_name,
                           s.smtp_security, s.smtp_timeout_seconds)


def _sms_provider(s: Settings):
    choice = s.sms_provider.strip().lower()
    has_auth = bool(s.twilio_auth_token.get_secret_value()
                    or (s.twilio_api_key_sid and s.twilio_api_key_secret.get_secret_value()))
    configured = bool(s.twilio_account_sid and has_auth and (s.twilio_from_number or s.twilio_messaging_service_sid))
    if choice == "mock" or (choice == "auto" and not configured):
        return None
    from app.integrations.sms.twilio import TwilioSmsSender

    # twilio_trial: a Twilio trial account only accepts predefined templates, so one standard template
    # is sent instead of our text (delivery test only; the phone shows Twilio's sample text).
    return TwilioSmsSender(s.twilio_account_sid, s.twilio_auth_token.get_secret_value(), s.twilio_from_number,
                           s.twilio_messaging_service_sid, s.twilio_api_key_sid,
                           s.twilio_api_key_secret.get_secret_value(), s.twilio_base_url, s.twilio_timeout_seconds,
                           trial=choice == "twilio_trial")


def build_gateway(settings: Settings | None = None) -> RoutingGateway:
    """Gateway from settings. A misconfigured real provider raises ValueError with what is missing."""
    s = settings or get_settings()
    allowed = {a for a in s.notify_allowed_recipients.split(",") if a.strip()}
    gw = RoutingGateway(_email_provider(s), _sms_provider(s), allowed)
    log.info("Messaging providers: email=%s sms=%s allow-list=%s", gw.provider_for("email"), gw.provider_for("sms"),
             "on" if gw.allowed else "off")
    return gw


_gateway: MessagingGateway | None = None
_gateway_lock = threading.Lock()


def get_gateway() -> MessagingGateway:
    global _gateway
    with _gateway_lock:
        if _gateway is None:
            _gateway = build_gateway()
        return _gateway


def set_gateway(gateway: MessagingGateway | None) -> None:
    """Replace the process-wide gateway (tests), or reset it so it is rebuilt from settings."""
    global _gateway
    with _gateway_lock:
        _gateway = gateway
