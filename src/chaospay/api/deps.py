"""Request dependencies shared by the routers."""

import hmac
from typing import Annotated, cast

from fastapi import Depends, Header, Request

from chaospay import merchants
from chaospay.api.schemas import reject_card_numbers
from chaospay.config import Settings
from chaospay.db import Pool
from chaospay.errors import DomainError, UnauthorisedError
from chaospay.merchants import Merchant


def get_pool(request: Request) -> Pool:
    return cast("Pool", request.app.state.pool)


def get_app_settings(request: Request) -> Settings:
    return cast("Settings", request.app.state.settings)


def _bearer_token(request: Request) -> str:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise UnauthorisedError("send an 'Authorization: Bearer <key>' header")
    return token


async def current_merchant(request: Request) -> Merchant:
    token = _bearer_token(request)
    async with get_pool(request).acquire() as conn:
        return await merchants.authenticate(conn, token)


def is_admin_token(settings: Settings, token: str) -> bool:
    expected = settings.admin_token.get_secret_value()
    return hmac.compare_digest(token.encode(), expected.encode())


def require_admin(request: Request) -> None:
    if not is_admin_token(get_app_settings(request), _bearer_token(request)):
        raise UnauthorisedError("wrong admin token")


def idempotency_key(
    value: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> str:
    if value is None:
        raise DomainError("an Idempotency-Key header is required")
    if not (1 <= len(value) <= 255 and value.isascii() and value.isprintable()):
        raise DomainError("Idempotency-Key must be 1 to 255 printable ASCII characters")
    try:
        return reject_card_numbers(value)  # keys are stored, so they get the same check
    except ValueError as error:
        raise DomainError(str(error)) from error


type CurrentMerchant = Annotated[Merchant, Depends(current_merchant)]
type IdempotencyKey = Annotated[str, Depends(idempotency_key)]
