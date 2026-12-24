"""Merchants and their API credentials."""

import hashlib
import secrets
from dataclasses import dataclass
from uuid import UUID, uuid4

from chaospay.chaos import Profile
from chaospay.db import Connection
from chaospay.errors import UnauthorisedError


@dataclass(frozen=True)
class Merchant:
    id: UUID
    name: str
    chaos: Profile
    chaos_seed: int


@dataclass(frozen=True)
class NewMerchant:
    """Returned once at creation. The API key cannot be recovered later."""

    id: UUID
    name: str
    api_key: str
    webhook_secret: str


def _hash_key(api_key: str) -> bytes:
    # Keys are 256 random bits, so a fast hash is enough; there is nothing to brute-force.
    return hashlib.sha256(api_key.encode()).digest()


async def create(
    conn: Connection,
    *,
    name: str,
    webhook_url: str | None = None,
    chaos: Profile | None = None,
    chaos_seed: int = 0,
) -> NewMerchant:
    created = NewMerchant(
        id=uuid4(),
        name=name,
        api_key=f"cp_test_{secrets.token_urlsafe(32)}",
        webhook_secret=f"whsec_{secrets.token_urlsafe(32)}",
    )
    await conn.execute(
        """INSERT INTO merchants (id, name, api_key_hash, webhook_url, webhook_secret,
                                  chaos_profile, chaos_seed)
           VALUES ($1, $2, $3, $4, $5, $6, $7)""",
        created.id,
        name,
        _hash_key(created.api_key),
        webhook_url,
        created.webhook_secret,
        (chaos or Profile()).model_dump(),
        chaos_seed,
    )
    return created


async def authenticate(conn: Connection, api_key: str) -> Merchant:
    row = await conn.fetchrow(
        "SELECT id, name, chaos_profile, chaos_seed FROM merchants WHERE api_key_hash = $1",
        _hash_key(api_key),
    )
    if row is None:
        raise UnauthorisedError("unknown API key")
    return Merchant(
        id=row["id"],
        name=row["name"],
        chaos=Profile.model_validate(row["chaos_profile"]),
        chaos_seed=row["chaos_seed"],
    )
