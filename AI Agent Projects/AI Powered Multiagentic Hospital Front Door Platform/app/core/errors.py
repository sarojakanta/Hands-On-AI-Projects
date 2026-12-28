"""Domain errors mapped to HTTP / MCP structured errors."""


class AppError(Exception):
    """Base application error with a stable machine-readable code."""

    status_code = 400
    code = "BAD_REQUEST"

    def __init__(self, message: str, code: str | None = None, details: dict | None = None):
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        self.details = details or {}


class ValidationFailed(AppError):
    status_code = 422
    code = "VALIDATION_FAILED"


class Unauthorized(AppError):
    status_code = 401
    code = "UNAUTHORIZED"


class Forbidden(AppError):
    status_code = 403
    code = "FORBIDDEN"


class NotFound(AppError):
    status_code = 404
    code = "NOT_FOUND"


class Conflict(AppError):
    status_code = 409
    code = "CONFLICT"


class RateLimited(AppError):
    status_code = 429
    code = "RATE_LIMITED"


class ApprovalRequired(AppError):
    """The operation is allowed by policy only after staff approval."""

    status_code = 409
    code = "APPROVAL_REQUIRED"


class ServiceUnavailable(AppError):
    status_code = 503
    code = "SERVICE_UNAVAILABLE"
