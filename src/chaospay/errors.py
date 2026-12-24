"""Errors that map to a stable, documented API response."""

from typing import Any


class DomainError(Exception):
    """A request that was understood but cannot be carried out."""

    status_code = 400
    code = "bad_request"

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.message = message
        self.details = details

    def to_body(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message, "details": self.details}}


class NotFoundError(DomainError):
    status_code = 404
    code = "not_found"


class UnauthorisedError(DomainError):
    status_code = 401
    code = "unauthorised"


class InvalidTransitionError(DomainError):
    status_code = 409
    code = "invalid_transition"


class RefundTooLargeError(DomainError):
    status_code = 422
    code = "refund_too_large"


class IdempotencyMismatchError(DomainError):
    status_code = 422
    code = "idempotency_key_reused"


class WebhookUrlNotAllowedError(DomainError):
    status_code = 422
    code = "webhook_url_not_allowed"
