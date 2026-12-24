"""Read-only views of webhook deliveries and their attempts."""

from typing import Any
from uuid import UUID

from chaospay.db import Connection


async def list_deliveries(
    conn: Connection,
    *,
    status: str | None = None,
    merchant_id: UUID | None = None,
    payment_id: UUID | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    rows = await conn.fetch(
        """SELECT d.id, d.event_id, d.merchant_id, e.payment_id, e.type AS event_type,
                  p.order_reference, d.url, d.reason, d.replay_of, d.status, d.attempt_count,
                  d.max_attempts, d.next_attempt_at, d.last_error, d.created_at, d.completed_at,
                  coalesce(a.attempts, '[]'::jsonb) AS attempts
             FROM webhook_deliveries d
             JOIN outbox_events e ON e.id = d.event_id
             JOIN payments p ON p.id = e.payment_id
             LEFT JOIN LATERAL (
                 SELECT jsonb_agg(to_jsonb(w) - 'delivery_id' ORDER BY w.attempt) AS attempts
                   FROM webhook_attempts w WHERE w.delivery_id = d.id) a ON true
            WHERE ($1::text IS NULL OR d.status = $1)
              AND ($2::uuid IS NULL OR d.merchant_id = $2)
              AND ($3::uuid IS NULL OR e.payment_id = $3)
            ORDER BY d.created_at DESC, d.id LIMIT $4""",
        status,
        merchant_id,
        payment_id,
        limit,
    )
    return [dict(row) for row in rows]


async def summary(conn: Connection, merchant_id: UUID) -> dict[str, int]:
    row = await conn.fetchrow(
        """SELECT (SELECT count(*) FROM outbox_events
                    WHERE merchant_id = $1 AND dispatched_at IS NULL) AS undispatched,
                  count(*) FILTER (WHERE status IN ('pending', 'in_flight')) AS open,
                  count(*) FILTER (WHERE status = 'delivered') AS delivered,
                  count(*) FILTER (WHERE status = 'dead') AS dead,
                  count(*) FILTER (WHERE status = 'lost') AS lost
             FROM webhook_deliveries WHERE merchant_id = $1""",
        merchant_id,
    )
    return dict(row) if row else {}
