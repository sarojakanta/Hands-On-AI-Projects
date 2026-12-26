"""Service-layer exceptions. The API maps them to HTTP responses in ``app.main``."""

from __future__ import annotations


class ServiceError(Exception):
    """Base class. ``str(exc)`` must be safe to show to the client."""


class NotFoundError(ServiceError):
    def __init__(self, entity: str, entity_id: str) -> None:
        super().__init__(f"{entity} not found")
        self.entity = entity
        self.entity_id = entity_id


class ConflictError(ServiceError):
    pass


class BusinessRuleError(ServiceError):
    """A request that is well-formed but not allowed by a business rule (HTTP 400)."""


class AuthenticationError(ServiceError):
    """Credentials or token rejected (HTTP 401). Message is deliberately generic."""

    def __init__(self, message: str = "Incorrect username or password") -> None:
        super().__init__(message)


class RateLimitedError(ServiceError):
    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__("Too many requests; try again later")
        self.retry_after_seconds = retry_after_seconds


class ForbiddenError(ServiceError):
    """Authenticated but not allowed (HTTP 403). Service-level re-check behind route permissions."""


class ServiceUnavailableError(ServiceError):
    """A dependency (embedding model, LLM provider, vector store) is unavailable (HTTP 503)."""
