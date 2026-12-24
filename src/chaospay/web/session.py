"""Signed, expiring dashboard session cookies.

The cookie holds an expiry time and an HMAC keyed by the admin token. Changing the
admin token therefore signs everyone out, and nothing has to be stored server-side.
"""

import hashlib
import hmac

COOKIE = "chaospay_session"
LIFETIME_S = 12 * 3600


def _digest(admin_token: str, purpose: str, value: str) -> str:
    message = f"chaospay-{purpose}:{value}".encode()
    return hmac.new(admin_token.encode(), message, hashlib.sha256).hexdigest()


def issue(admin_token: str, now: float) -> str:
    expires = str(int(now) + LIFETIME_S)
    return f"{expires}.{_digest(admin_token, 'session', expires)}"


def is_valid(admin_token: str, cookie: str | None, now: float) -> bool:
    expires, _, supplied = (cookie or "").partition(".")
    if not hmac.compare_digest(
        _digest(admin_token, "session", expires).encode(), supplied.encode()
    ):
        return False
    return now < int(expires)  # genuine, so it is a number that issue() wrote


def csrf_token(admin_token: str, cookie: str) -> str:
    """A form token tied to one session."""
    return _digest(admin_token, "csrf", cookie)


def csrf_matches(admin_token: str, cookie: str, supplied: str) -> bool:
    return hmac.compare_digest(csrf_token(admin_token, cookie).encode(), supplied.encode())
