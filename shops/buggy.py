"""A shop that passes every normal test and still loses and double-charges money.

Each mistake below is common in real integrations and invisible until something
fails at the wrong moment.
"""

import json
from typing import Any
from uuid import uuid4

from fastapi import HTTPException

from shops.common import (
    Checkout,
    GatewayRefusedError,
    GatewayUnavailableError,
    Refund,
    Shop,
    create_app,
    now,
)

PAID = {"captured", "partially_refunded", "refunded"}


class BuggyShop(Shop):
    schema = """
        CREATE TABLE orders (
            order_reference TEXT PRIMARY KEY,
            amount          INTEGER NOT NULL,
            currency        TEXT NOT NULL,
            status          TEXT NOT NULL,
            payment_id      TEXT,
            amount_paid     INTEGER NOT NULL DEFAULT 0,
            amount_refunded INTEGER NOT NULL DEFAULT 0,
            created_at      REAL NOT NULL
        );
    """

    def checkout(self, order: Checkout) -> None:
        with self.db.transaction() as db:
            db.execute(
                """INSERT INTO orders (order_reference, amount, currency, status, created_at)
                   VALUES (?, ?, ?, 'pending', ?)""",
                (order.order_reference, order.amount, order.currency, now()),
            )
        for _ in range(5):
            try:
                # BUG 1: every retry starts a new payment with a new key. If the first one
                # did work and only its response was lost, the customer pays twice.
                payment = self.gateway.post("/v1/payments", str(uuid4()), order.model_dump())
                path = f"/v1/payments/{payment['id']}"
                self.gateway.post(f"{path}/authorise", str(uuid4()))
                self.gateway.post(f"{path}/capture", str(uuid4()))
            except GatewayUnavailableError:
                continue
            except GatewayRefusedError:
                return
            with self.db.transaction() as db:
                db.execute(
                    "UPDATE orders SET payment_id = ? WHERE order_reference = ?",
                    (payment["id"], order.order_reference),
                )
            return
        # BUG 2: after giving up, nothing ever checks what really happened.

    def refund(self, refund: Refund) -> None:
        with self.db.transaction() as db:
            row = db.execute(
                "SELECT payment_id FROM orders WHERE order_reference = ?",
                (refund.order_reference,),
            ).fetchone()
        if row is None or row["payment_id"] is None:
            raise HTTPException(409, "order is not paid")
        for _ in range(5):
            try:
                # BUG 1 again: a new key per retry can refund the customer twice.
                self.gateway.post(
                    f"/v1/payments/{row['payment_id']}/refund",
                    str(uuid4()),
                    {"amount": refund.amount},
                )
            except GatewayUnavailableError:
                continue
            except GatewayRefusedError:
                return
            return

    def handle_webhook(self, headers: dict[str, str], body: bytes) -> None:
        # BUG 3: the signature is never checked, so anyone can mark an order as paid.
        event = json.loads(body)
        payment = event["data"]["payment"]
        reference = payment["order_reference"]
        with self.db.transaction() as db:
            order = db.execute(
                "SELECT status, created_at FROM orders WHERE order_reference = ?", (reference,)
            ).fetchone()
            if order is None:
                return
            # BUG 4: a payment confirmed after the cart expired is silently dropped.
            expired = now() - order["created_at"] > self.order_timeout_s
            if expired and order["status"] not in PAID:
                return
            # BUG 5: events are trusted to arrive in order, so a late 'authorised'
            # overwrites 'captured' and the paid order looks unpaid.
            db.execute(
                "UPDATE orders SET status = ? WHERE order_reference = ?",
                (payment["status"], reference),
            )
            # BUG 6: amounts are added up without checking for repeated events.
            if event["type"] == "payment.captured":
                db.execute(
                    "UPDATE orders SET amount_paid = amount_paid + ? WHERE order_reference = ?",
                    (payment["captured_amount"], reference),
                )
            elif event["type"] == "payment.refunded":
                db.execute(
                    """UPDATE orders SET amount_refunded = amount_refunded + ?
                        WHERE order_reference = ?""",
                    (event["data"]["refund"]["amount"], reference),
                )

    def orders(self) -> list[dict[str, Any]]:
        with self.db.transaction() as db:
            rows = db.execute("SELECT * FROM orders ORDER BY order_reference").fetchall()
        return [
            {
                "order_reference": row["order_reference"],
                "amount": row["amount"],
                "currency": row["currency"],
                "amount_paid": row["amount_paid"] if row["status"] in PAID else 0,
                "amount_refunded": row["amount_refunded"] if row["status"] in PAID else 0,
            }
            for row in rows
        ]


app = create_app(BuggyShop)
