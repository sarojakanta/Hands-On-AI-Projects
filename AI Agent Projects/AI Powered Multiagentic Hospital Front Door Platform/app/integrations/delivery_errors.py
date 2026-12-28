"""Delivery errors shared by every e-mail and SMS provider.

Providers translate their own exceptions into these, so the notification service can decide
whether to retry without knowing which provider is in use.
"""


class DeliveryError(Exception):
    """The message was not accepted by the provider."""

    permanent = False
    status = "failed"


class TransientDeliveryError(DeliveryError):
    """Worth retrying: timeout, connection problem, rate limit or a temporary server error."""


class PermanentDeliveryError(DeliveryError):
    """Retrying will not help: bad credentials, invalid or refused recipient, or a rejected message."""

    permanent = True


class RecipientBlocked(PermanentDeliveryError):
    """The recipient is not on NOTIFY_ALLOWED_RECIPIENTS (demo safety net)."""

    status = "blocked"
