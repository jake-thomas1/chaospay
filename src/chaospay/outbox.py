"""The transactional outbox: record events, then fan them out into deliveries."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from chaospay.db import Connection, Pool
from chaospay.errors import DomainError, NotFoundError


class NotReplayableError(DomainError):
    status_code = 409
    code = "not_replayable"


@dataclass(frozen=True)
class PlannedDelivery:
    """One webhook to schedule for an event."""

    reason: str = "original"


async def emit(
    conn: Connection,
    *,
    event_type: str,
    merchant_id: UUID,
    payment_id: UUID,
    payment_version: int,
    data: dict[str, Any],
) -> UUID:
    """Record an event in the caller's transaction."""
    event_id = uuid4()
    payload = {
        "id": str(event_id),
        "type": event_type,
        "created_at": datetime.now(UTC).isoformat(),
        "data": data,
    }
    await conn.execute(
        """INSERT INTO outbox_events (id, merchant_id, payment_id, payment_version, type, payload)
           VALUES ($1, $2, $3, $4, $5, $6)""",
        event_id,
        merchant_id,
        payment_id,
        payment_version,
        event_type,
        json.dumps(payload, separators=(",", ":")),
    )
    return event_id


async def dispatch(pool: Pool, *, batch_size: int, max_attempts: int) -> int:
    """Turn undispatched events into deliveries. Safe to run from many workers at once."""
    async with pool.acquire() as conn, conn.transaction():
        events = await conn.fetch(
            """SELECT e.id, e.merchant_id, m.webhook_url
                 FROM outbox_events e JOIN merchants m ON m.id = e.merchant_id
                WHERE e.dispatched_at IS NULL
                ORDER BY e.created_at, e.payment_version
                LIMIT $1 FOR UPDATE OF e SKIP LOCKED""",
            batch_size,
        )
        for event in events:
            if event["webhook_url"] is None:
                continue
            for planned in [PlannedDelivery()]:
                await conn.execute(
                    """INSERT INTO webhook_deliveries
                           (id, event_id, merchant_id, url, reason, max_attempts)
                       VALUES ($1, $2, $3, $4, $5, $6)""",
                    uuid4(),
                    event["id"],
                    event["merchant_id"],
                    event["webhook_url"],
                    planned.reason,
                    max_attempts,
                )
        await conn.execute(
            "UPDATE outbox_events SET dispatched_at = clock_timestamp() WHERE id = ANY($1::uuid[])",
            [event["id"] for event in events],
        )
    return len(events)


async def replay(conn: Connection, delivery_id: UUID, *, max_attempts: int) -> UUID:
    """Schedule a finished delivery again, as a new row so its history is kept."""
    row = await conn.fetchrow("SELECT status FROM webhook_deliveries WHERE id = $1", delivery_id)
    if row is None:
        raise NotFoundError("no such delivery", delivery_id=str(delivery_id))
    if row["status"] in {"pending", "in_flight"}:
        raise NotReplayableError("this delivery is still in progress", status=row["status"])
    new_id = uuid4()
    await conn.execute(
        """INSERT INTO webhook_deliveries
               (id, event_id, merchant_id, url, reason, replay_of, max_attempts)
           SELECT $2, d.event_id, d.merchant_id, coalesce(m.webhook_url, d.url), 'replay', d.id, $3
             FROM webhook_deliveries d JOIN merchants m ON m.id = d.merchant_id
            WHERE d.id = $1""",
        delivery_id,
        new_id,
        max_attempts,
    )
    return new_id
