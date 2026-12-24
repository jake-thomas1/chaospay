"""Webhook signatures.

The ``ChaosPay-Signature`` header looks like ``t=1735689600,v1=<hex>``. The
signature is HMAC-SHA256 over ``"<t>." + body``, so neither the body nor the
timestamp can be changed, and an old request cannot be replayed later.
"""

import hashlib
import hmac

HEADER = "ChaosPay-Signature"
DEFAULT_TOLERANCE_S = 300


class SignatureError(ValueError):
    """The signature is missing, malformed, wrong or too old."""


def _digest(secret: str, timestamp: int, body: bytes) -> str:
    return hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()


def sign(secret: str, timestamp: int, body: bytes) -> str:
    return f"t={timestamp},v1={_digest(secret, timestamp, body)}"


def verify(
    secret: str, header: str, body: bytes, *, now: float, tolerance_s: int = DEFAULT_TOLERANCE_S
) -> None:
    """Raise ``SignatureError`` unless ``header`` is a fresh, valid signature of ``body``."""
    fields = dict(part.split("=", 1) for part in header.split(",") if "=" in part)
    stamp, supplied = fields.get("t", ""), fields.get("v1", "")
    if not (stamp.isascii() and stamp.isdigit() and len(stamp) <= 12 and supplied.isascii()):
        raise SignatureError("malformed signature header")
    timestamp = int(stamp)
    if not hmac.compare_digest(_digest(secret, timestamp, body), supplied):
        raise SignatureError("signature does not match")
    if abs(now - timestamp) > tolerance_s:
        raise SignatureError("timestamp is outside the tolerance window")
