"""Read-only queries behind the dashboard pages."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from chaospay.db import Connection
from chaospay.errors import NotFoundError
from chaospay.webhook_log import list_deliveries


@dataclass(frozen=True)
class TimelineItem:
    at: datetime
    kind: str  # event, fault, ledger or webhook
    title: str
    detail: str = ""
    tone: str = "neutral"  # neutral, good, bad or warn
    rank: int = field(default=0)


async def overview(conn: Connection) -> dict[str, Any]:
    row = await conn.fetchrow(
        """SELECT (SELECT count(*) FROM payments) AS payments,
                  (SELECT count(*) FROM webhook_deliveries WHERE status = 'delivered')
                      AS delivered,
                  (SELECT count(*) FROM webhook_deliveries
                    WHERE status IN ('pending', 'in_flight')) AS waiting,
                  (SELECT count(*) FROM webhook_deliveries WHERE status = 'dead') AS dead,
                  (SELECT count(*) FROM chaos_log) AS faults"""
    )
    return dict(row) if row else {}


async def payments_page(
    conn: Connection, *, search: str, merchant_id: UUID | None, limit: int, offset: int
) -> list[dict[str, Any]]:
    rows = await conn.fetch(
        """SELECT p.*, m.name AS merchant_name
             FROM payments p JOIN merchants m ON m.id = p.merchant_id
            WHERE ($1 = '' OR p.order_reference = $1 OR p.id::text = $1)
              AND ($2::uuid IS NULL OR p.merchant_id = $2)
            ORDER BY p.created_at DESC, p.id LIMIT $3 OFFSET $4""",
        search,
        merchant_id,
        limit,
        offset,
    )
    return [dict(row) for row in rows]


async def payment_detail(conn: Connection, payment_id: UUID) -> dict[str, Any]:
    payment = await conn.fetchrow(
        """SELECT p.*, m.name AS merchant_name
             FROM payments p JOIN merchants m ON m.id = p.merchant_id WHERE p.id = $1""",
        payment_id,
    )
    if payment is None:
        raise NotFoundError("no such payment")
    entries = await conn.fetch(
        """SELECT t.id AS transaction_id, t.kind, t.currency, t.created_at,
                  e.account, e.direction, e.amount
             FROM ledger_transactions t JOIN ledger_entries e ON e.transaction_id = t.id
            WHERE t.payment_id = $1 ORDER BY t.created_at, e.id""",
        payment_id,
    )
    events = await conn.fetch(
        "SELECT * FROM outbox_events WHERE payment_id = $1 ORDER BY payment_version", payment_id
    )
    faults = await conn.fetch(
        """SELECT fault, target, created_at FROM chaos_log
            WHERE merchant_id = $1 AND order_reference = $2 ORDER BY created_at, id""",
        payment["merchant_id"],
        payment["order_reference"],
    )
    siblings = await conn.fetch(
        """SELECT id, status, order_attempt FROM payments
            WHERE merchant_id = $1 AND order_reference = $2 AND id <> $3 ORDER BY order_attempt""",
        payment["merchant_id"],
        payment["order_reference"],
        payment_id,
    )
    deliveries = await list_deliveries(conn, payment_id=payment_id, limit=500)
    entry_dicts = [dict(row) for row in entries]
    return {
        "payment": dict(payment),
        "entries": entry_dicts,
        "deliveries": deliveries,
        "siblings": [dict(row) for row in siblings],
        "timeline": _timeline([dict(e) for e in events], [dict(f) for f in faults], deliveries),
    }


def _timeline(
    events: list[dict[str, Any]], faults: list[dict[str, Any]], deliveries: list[dict[str, Any]]
) -> list[TimelineItem]:
    items = [
        TimelineItem(e["created_at"], "event", e["type"], f"version {e['payment_version']}")
        for e in events
    ]
    items += [
        TimelineItem(
            f["created_at"], "fault", f["fault"].replace("_", " "), f["target"], "warn", rank=1
        )
        for f in faults
    ]
    for delivery in deliveries:
        if delivery["status"] == "lost":
            items.append(
                TimelineItem(
                    delivery["created_at"],
                    "webhook",
                    f"webhook lost: {delivery['event_type']}",
                    "never sent, on purpose",
                    "bad",
                    rank=2,
                )
            )
        items += [_attempt_item(delivery, attempt) for attempt in delivery["attempts"]]
    return sorted(items, key=lambda item: (item.at, item.rank))


def _attempt_item(delivery: dict[str, Any], attempt: dict[str, Any]) -> TimelineItem:
    outcome = attempt["outcome"]
    parts = [f"attempt {attempt['attempt']}"]
    if delivery["reason"] != "original":
        parts.append(delivery["reason"])
    if attempt["response_status"] is not None:
        parts.append(f"HTTP {attempt['response_status']}")
    if attempt["duration_ms"] is not None:
        parts.append(f"{attempt['duration_ms']} ms")
    if attempt["error"]:
        parts.append(attempt["error"])
    return TimelineItem(
        datetime.fromisoformat(attempt["started_at"]),
        "webhook",
        f"webhook {outcome.replace('_', ' ')}: {delivery['event_type']}",
        ", ".join(parts),
        {"succeeded": "good", "failed": "bad", "abandoned": "bad"}.get(outcome, "neutral"),
        rank=2,
    )


async def ledger_transactions(
    conn: Connection, *, merchant_id: UUID | None, limit: int, offset: int
) -> list[dict[str, Any]]:
    rows = await conn.fetch(
        """SELECT t.id, t.kind, t.currency, t.created_at, t.payment_id, p.order_reference,
                  jsonb_agg(jsonb_build_object('account', e.account, 'direction', e.direction,
                                               'amount', e.amount) ORDER BY e.id) AS entries
             FROM (SELECT * FROM ledger_transactions
                    WHERE $1::uuid IS NULL OR merchant_id = $1
                    ORDER BY created_at DESC, id LIMIT $2 OFFSET $3) t
             JOIN payments p ON p.id = t.payment_id
             JOIN ledger_entries e ON e.transaction_id = t.id
            GROUP BY t.id, t.kind, t.currency, t.created_at, t.payment_id, p.order_reference
            ORDER BY t.created_at DESC, t.id""",
        merchant_id,
        limit,
        offset,
    )
    return [dict(row) for row in rows]
