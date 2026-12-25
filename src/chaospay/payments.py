"""Payment operations.

Each function must run inside a database transaction owned by the caller. The
payment row is locked first, so concurrent requests for one payment run one at a
time, and the state change, its ledger posting and its outbox event commit or roll
back together.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import asyncpg

from chaospay import ledger, outbox
from chaospay.db import Connection
from chaospay.errors import NotFoundError
from chaospay.state_machine import Action, Status, after_refund, check_action

# Fake payment methods. Real card data is never accepted anywhere.
METHOD_OK = "tok_success"
METHOD_DECLINED = "tok_declined"


@dataclass(frozen=True)
class Payment:
    id: UUID
    merchant_id: UUID
    order_reference: str
    order_attempt: int
    amount: int
    currency: str
    payment_method: str
    status: Status
    captured_amount: int
    refunded_amount: int
    version: int
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_row(cls, row: asyncpg.Record) -> "Payment":
        return cls(**{**dict(row), "status": Status(row["status"])})

    def to_json(self) -> dict[str, Any]:
        """The public representation used in API responses and webhook payloads."""
        return {
            "id": str(self.id),
            "order_reference": self.order_reference,
            "amount": self.amount,
            "currency": self.currency,
            "payment_method": self.payment_method,
            "status": self.status.value,
            "captured_amount": self.captured_amount,
            "refunded_amount": self.refunded_amount,
            "version": self.version,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


async def create(
    conn: Connection,
    *,
    merchant_id: UUID,
    order_reference: str,
    amount: int,
    currency: str,
    payment_method: str,
) -> Payment:
    # Payments for one order are numbered one at a time. Faults depend on the number, so
    # two concurrent payments that both became "1" would make a seeded run unrepeatable.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"{merchant_id}:{order_reference}"
    )
    row = await conn.fetchrow(
        """INSERT INTO payments
               (id, merchant_id, order_reference, order_attempt, amount, currency,
                payment_method, status)
           SELECT $1, $2, $3,
                  (SELECT count(*) + 1 FROM payments
                    WHERE merchant_id = $2 AND order_reference = $3),
                  $4, $5, $6, 'created'
           RETURNING *""",
        uuid4(),
        merchant_id,
        order_reference,
        amount,
        currency,
        payment_method,
    )
    assert row is not None  # noqa: S101  # INSERT ... RETURNING always yields a row
    payment = Payment.from_row(row)
    await _emit(conn, payment, "payment.created")
    return payment


async def get(conn: Connection, merchant_id: UUID, payment_id: UUID) -> Payment:
    row = await conn.fetchrow(
        "SELECT * FROM payments WHERE id = $1 AND merchant_id = $2", payment_id, merchant_id
    )
    if row is None:
        raise NotFoundError("no such payment", payment_id=str(payment_id))
    return Payment.from_row(row)


async def list_for_merchant(
    conn: Connection, merchant_id: UUID, *, order_reference: str | None = None, limit: int = 100
) -> list[Payment]:
    rows = await conn.fetch(
        """SELECT * FROM payments
            WHERE merchant_id = $1 AND ($2::text IS NULL OR order_reference = $2)
            ORDER BY created_at DESC, id LIMIT $3""",
        merchant_id,
        order_reference,
        limit,
    )
    return [Payment.from_row(row) for row in rows]


async def authorise(conn: Connection, merchant_id: UUID, payment_id: UUID) -> Payment:
    payment = await _lock(conn, merchant_id, payment_id)
    check_action(payment.status, Action.AUTHORISE)
    if payment.payment_method == METHOD_DECLINED:
        declined = await _update(conn, payment, status=Status.DECLINED)
        await _emit(conn, declined, "payment.declined")
        return declined
    await ledger.post(
        conn,
        kind="authorise",
        merchant_id=merchant_id,
        payment_id=payment.id,
        amount=payment.amount,
        currency=payment.currency,
    )
    authorised = await _update(conn, payment, status=Status.AUTHORISED)
    await _emit(conn, authorised, "payment.authorised")
    return authorised


async def capture(conn: Connection, merchant_id: UUID, payment_id: UUID) -> Payment:
    payment = await _lock(conn, merchant_id, payment_id)
    check_action(payment.status, Action.CAPTURE)
    await ledger.post(
        conn,
        kind="capture",
        merchant_id=merchant_id,
        payment_id=payment.id,
        amount=payment.amount,
        currency=payment.currency,
    )
    captured = await _update(conn, payment, status=Status.CAPTURED, captured=payment.amount)
    await _emit(conn, captured, "payment.captured")
    return captured


async def refund(
    conn: Connection, merchant_id: UUID, payment_id: UUID, amount: int | None = None
) -> tuple[Payment, UUID]:
    """Refund ``amount``, or everything that is left when ``amount`` is ``None``."""
    payment = await _lock(conn, merchant_id, payment_id)
    check_action(payment.status, Action.REFUND)
    if amount is None:
        amount = payment.captured_amount - payment.refunded_amount
    status = after_refund(
        payment.status,
        captured=payment.captured_amount,
        refunded=payment.refunded_amount,
        amount=amount,
    )
    refund_id = uuid4()
    await conn.execute(
        "INSERT INTO refunds (id, payment_id, amount) VALUES ($1, $2, $3)",
        refund_id,
        payment.id,
        amount,
    )
    await ledger.post(
        conn,
        kind="refund",
        merchant_id=merchant_id,
        payment_id=payment.id,
        amount=amount,
        currency=payment.currency,
        refund_id=refund_id,
    )
    updated = await _update(conn, payment, status=status, refunded=payment.refunded_amount + amount)
    await _emit(conn, updated, "payment.refunded", refund={"id": str(refund_id), "amount": amount})
    return updated, refund_id


async def _emit(conn: Connection, payment: Payment, event_type: str, **extra: Any) -> None:
    await outbox.emit(
        conn,
        event_type=event_type,
        merchant_id=payment.merchant_id,
        payment_id=payment.id,
        payment_version=payment.version,
        data={"payment": payment.to_json(), **extra},
    )


async def _lock(conn: Connection, merchant_id: UUID, payment_id: UUID) -> Payment:
    row = await conn.fetchrow(
        "SELECT * FROM payments WHERE id = $1 AND merchant_id = $2 FOR UPDATE",
        payment_id,
        merchant_id,
    )
    if row is None:
        raise NotFoundError("no such payment", payment_id=str(payment_id))
    return Payment.from_row(row)


async def _update(
    conn: Connection,
    payment: Payment,
    *,
    status: Status,
    captured: int | None = None,
    refunded: int | None = None,
) -> Payment:
    row = await conn.fetchrow(
        """UPDATE payments
              SET status = $2, captured_amount = $3, refunded_amount = $4, version = version + 1
            WHERE id = $1 RETURNING *""",
        payment.id,
        status.value,
        payment.captured_amount if captured is None else captured,
        payment.refunded_amount if refunded is None else refunded,
    )
    assert row is not None  # noqa: S101  # the row is locked by this transaction
    return Payment.from_row(row)
