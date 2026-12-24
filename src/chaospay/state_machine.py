"""The payment state machine. Pure functions: no database, no clock, no I/O.

    created -> authorised -> captured -> partially_refunded -> refunded
       \\-> declined              \\------------------------------/

Callers must hold a row lock on the payment while they check and apply a
transition; see ``payments.py``. Postgres enforces the same rules in a trigger.
"""

from enum import StrEnum

from chaospay.errors import InvalidTransitionError, RefundTooLargeError


class Status(StrEnum):
    CREATED = "created"
    AUTHORISED = "authorised"
    DECLINED = "declined"
    CAPTURED = "captured"
    PARTIALLY_REFUNDED = "partially_refunded"
    REFUNDED = "refunded"


class Action(StrEnum):
    AUTHORISE = "authorise"
    CAPTURE = "capture"
    REFUND = "refund"


_ALLOWED_FROM: dict[Action, frozenset[Status]] = {
    Action.AUTHORISE: frozenset({Status.CREATED}),
    Action.CAPTURE: frozenset({Status.AUTHORISED}),
    Action.REFUND: frozenset({Status.CAPTURED, Status.PARTIALLY_REFUNDED}),
}


def check_action(status: Status, action: Action) -> None:
    """Raise ``InvalidTransitionError`` unless ``action`` is legal from ``status``."""
    if status not in _ALLOWED_FROM[action]:
        raise InvalidTransitionError(
            f"cannot {action} a payment that is {status}", status=status, action=action
        )


def after_refund(status: Status, *, captured: int, refunded: int, amount: int) -> Status:
    """Return the status after refunding ``amount`` more, or raise if it is not allowed."""
    check_action(status, Action.REFUND)
    if amount <= 0:
        raise ValueError("refund amount must be positive")
    remaining = captured - refunded
    if amount > remaining:
        raise RefundTooLargeError(
            f"refund of {amount} exceeds the {remaining} left to refund",
            requested=amount,
            refundable=remaining,
        )
    return Status.REFUNDED if amount == remaining else Status.PARTIALLY_REFUNDED
