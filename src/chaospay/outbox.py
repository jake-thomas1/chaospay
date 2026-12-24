"""The transactional outbox: record events, then fan them out into deliveries."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from chaospay import chaos
from chaospay.chaos import Fault, Profile
from chaospay.db import Connection, Pool
from chaospay.errors import DomainError, NotFoundError


class NotReplayableError(DomainError):
    status_code = 409
    code = "not_replayable"


@dataclass(frozen=True)
class PlannedDelivery:
    """One webhook to schedule for an event."""

    reason: str = "original"
    status: str = "pending"
    delay_ms: int = 0
    hold_ms: int | None = None
    # Whether later events of the same payment must wait for this one's first attempt.
    in_sequence: bool = False


def plan_deliveries(fault: Fault | None, profile: Profile) -> list[PlannedDelivery]:
    """Turn a webhook fault into the deliveries that act it out."""
    match fault:
        case Fault.DUPLICATE:
            # Both are due at once: the harder case, because the copies can overlap.
            return [PlannedDelivery(in_sequence=True), PlannedDelivery(reason="duplicate")]
        case Fault.LATE:
            return [PlannedDelivery(delay_ms=profile.late_ms)]
        case Fault.OUT_OF_ORDER:
            return [PlannedDelivery(hold_ms=profile.hold_ms)]
        case Fault.LOST:
            # Kept as a row, so the dashboard can show it and an operator can replay it.
            return [PlannedDelivery(status="lost")]
        case _:
            return [PlannedDelivery(in_sequence=True)]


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
            """SELECT e.id, e.merchant_id, e.type, e.payment_version,
                      m.webhook_url, m.chaos_profile, m.chaos_seed,
                      p.order_reference, p.order_attempt
                 FROM outbox_events e
                 JOIN merchants m ON m.id = e.merchant_id
                 JOIN payments p ON p.id = e.payment_id
                WHERE e.dispatched_at IS NULL
                ORDER BY e.created_at, e.payment_version
                LIMIT $1 FOR UPDATE OF e SKIP LOCKED""",
            batch_size,
        )
        faults: list[tuple[Any, ...]] = []
        deliveries: list[tuple[Any, ...]] = []
        for event in events:
            if event["webhook_url"] is None:
                continue
            profile = Profile.model_validate(event["chaos_profile"])
            fault = chaos.webhook_fault(
                profile,
                event["chaos_seed"],
                order_reference=event["order_reference"],
                order_attempt=event["order_attempt"],
                version=event["payment_version"],
            )
            if fault is not None:
                target = (
                    f"{event['type']} payment {event['order_attempt']}"
                    f" version {event['payment_version']}"
                )
                faults.append((event["merchant_id"], event["order_reference"], fault.value, target))
            deliveries += [
                (
                    uuid4(),
                    event["id"],
                    event["merchant_id"],
                    event["webhook_url"],
                    planned.reason,
                    max_attempts,
                    planned.status,
                    timedelta(milliseconds=planned.delay_ms),
                    None if planned.hold_ms is None else timedelta(milliseconds=planned.hold_ms),
                    planned.in_sequence,
                )
                for planned in plan_deliveries(fault, profile)
            ]
        # executemany pipelines the rows, so a batch costs a few round trips, not one per row.
        await chaos.record_many(conn, faults)
        await conn.executemany(
            """INSERT INTO webhook_deliveries
                   (id, event_id, merchant_id, url, reason, max_attempts, status,
                    next_attempt_at, held_until, completed_at, in_sequence)
               VALUES ($1, $2, $3, $4, $5, $6, $7, clock_timestamp() + $8::interval,
                       clock_timestamp() + $9::interval,
                       CASE WHEN $7 = 'lost' THEN clock_timestamp() END, $10)""",
            deliveries,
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
