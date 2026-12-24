"""Run an operation at most once per idempotency key."""

import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID

from chaospay.db import Connection, Pool
from chaospay.errors import DomainError, IdempotencyMismatchError

type Operation = Callable[[Connection], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class StoredResponse:
    status_code: int
    body: str
    replayed: bool


def fingerprint(method: str, path: str, body: Any) -> bytes:
    """Hash what the request asks for, ignoring JSON key order and whitespace."""
    canonical = json.dumps([method, path, body], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).digest()


async def run(
    pool: Pool,
    *,
    merchant_id: UUID,
    key: str,
    request_hash: bytes,
    success_status: int,
    operation: Operation,
) -> StoredResponse:
    """Run ``operation`` and save its response, or return the response already saved.

    The key, the operation's writes and the saved response commit together. If the
    process dies part-way, everything rolls back and the key can be used again.
    Business errors are saved too, so a retry sees the same answer; unexpected
    errors are not, so a retry gets a fresh attempt.
    """
    async with pool.acquire() as conn, conn.transaction():
        claimed = await conn.fetchval(
            """INSERT INTO idempotency_keys (merchant_id, key, request_hash)
               VALUES ($1, $2, $3) ON CONFLICT DO NOTHING RETURNING true""",
            merchant_id,
            key,
            request_hash,
        )
        if not claimed:
            return await _replay(conn, merchant_id, key, request_hash)

        try:
            async with conn.transaction():  # a savepoint: undoes the work, keeps the key
                result = await operation(conn)
            status_code = success_status
        except DomainError as error:
            result, status_code = error.to_body(), error.status_code
        body = json.dumps(result, separators=(",", ":"))
        await conn.execute(
            """UPDATE idempotency_keys SET status_code = $3, response_body = $4
                WHERE merchant_id = $1 AND key = $2""",
            merchant_id,
            key,
            status_code,
            body,
        )
    return StoredResponse(status_code, body, replayed=False)


async def _replay(
    conn: Connection, merchant_id: UUID, key: str, request_hash: bytes
) -> StoredResponse:
    row = await conn.fetchrow(
        """SELECT request_hash, status_code, response_body
             FROM idempotency_keys WHERE merchant_id = $1 AND key = $2""",
        merchant_id,
        key,
    )
    if row is None:
        # Only possible if the key expired between the two statements.
        raise RuntimeError("idempotency key disappeared; retry the request")
    if row["request_hash"] != request_hash:
        raise IdempotencyMismatchError(
            "this idempotency key was already used with a different request"
        )
    return StoredResponse(row["status_code"], row["response_body"], replayed=True)


async def purge_expired(conn: Connection, ttl_hours: int) -> int:
    """Delete keys older than the retention period and return how many were removed."""
    count: int = await conn.fetchval(
        """WITH gone AS (
               DELETE FROM idempotency_keys WHERE created_at < now() - $1::interval RETURNING 1)
           SELECT count(*) FROM gone""",
        timedelta(hours=ttl_hours),
    )
    return count
