"""The same shop, done properly. Compare each FIX with the matching BUG in ``buggy.py``."""

import hashlib
import hmac
import json
import sqlite3
import time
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

MAX_TRIES = 6
SIGNATURE_TOLERANCE_S = 300


class CorrectShop(Shop):
    schema = """
        CREATE TABLE orders (
            order_reference TEXT PRIMARY KEY,
            amount          INTEGER NOT NULL,
            currency        TEXT NOT NULL,
            payment_version INTEGER NOT NULL DEFAULT 0,
            amount_paid     INTEGER NOT NULL DEFAULT 0,
            amount_refunded INTEGER NOT NULL DEFAULT 0,
            payment_id      TEXT,
            created_at      REAL NOT NULL
        );
        CREATE TABLE seen_events (event_id TEXT PRIMARY KEY);
    """

    def checkout(self, order: Checkout) -> None:
        with self.db.transaction() as db:
            # Saved before the gateway is called, so a crash cannot leave a payment
            # that the shop has never heard of.
            db.execute(
                """INSERT INTO orders (order_reference, amount, currency, created_at)
                   VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING""",
                (order.order_reference, order.amount, order.currency, now()),
            )
        # FIX 1: each key comes from the order, so every retry repeats the same request
        # and the gateway returns the first result instead of charging again.
        key = order.order_reference
        try:
            payment = self._post_with_retries("/v1/payments", f"{key}:create", order.model_dump())
            path = f"/v1/payments/{payment['id']}"
            if self._post_with_retries(f"{path}/authorise", f"{key}:authorise")["status"] == (
                "authorised"
            ):
                self._post_with_retries(f"{path}/capture", f"{key}:capture")
        except (GatewayUnavailableError, GatewayRefusedError):
            return  # background_work finds out what really happened

    def refund(self, refund: Refund) -> None:
        with self.db.transaction() as db:
            row = db.execute(
                "SELECT payment_id FROM orders WHERE order_reference = ? AND amount_paid > 0",
                (refund.order_reference,),
            ).fetchone()
        if row is None:
            raise HTTPException(409, "order is not paid")
        # FIX 1 again: one key for this refund, reused by every retry of it. A real shop
        # would also save the key first, so that it survives a restart.
        self._post_with_retries(
            f"/v1/payments/{row['payment_id']}/refund", str(uuid4()), {"amount": refund.amount}
        )

    def _post_with_retries(
        self, path: str, key: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        for attempt in range(MAX_TRIES):
            try:
                payment = self.gateway.post(path, key, body)
            except GatewayUnavailableError:
                if attempt == MAX_TRIES - 1:
                    raise
                time.sleep(0.05 * 2**attempt)
            else:
                self._apply(payment)
                return payment
        raise AssertionError("unreachable")

    def background_work(self) -> None:
        # FIX 2 and FIX 4: when an order is still unpaid after a while, ask the gateway
        # instead of assuming. This recovers lost and late webhooks.
        with self.db.transaction() as db:
            rows = db.execute(
                "SELECT order_reference FROM orders WHERE amount_paid = 0 AND created_at < ?",
                (now() - self.order_timeout_s,),
            ).fetchall()
        for row in rows:
            try:
                found = self.gateway.get("/v1/payments", order_reference=row["order_reference"])
            except (GatewayUnavailableError, GatewayRefusedError):
                continue
            for payment in found["data"]:
                self._apply(payment)

    def handle_webhook(self, headers: dict[str, str], body: bytes) -> None:
        # FIX 3: check the signature over the raw bytes before believing anything.
        self._verify(headers.get("chaospay-signature", ""), body)
        event = json.loads(body)
        with self.db.transaction() as db:
            # FIX 6: remember event ids, so a repeated event changes nothing.
            is_new = db.execute(
                "INSERT INTO seen_events (event_id) VALUES (?) ON CONFLICT DO NOTHING",
                (event["id"],),
            ).rowcount
            # In the same transaction: if this fails, the id is forgotten too, and the
            # gateway's next retry is not mistaken for a repeat.
            if is_new:
                self._update_order(db, event["data"]["payment"])

    def _apply(self, payment: dict[str, Any]) -> None:
        with self.db.transaction() as db:
            self._update_order(db, payment)

    @staticmethod
    def _update_order(db: sqlite3.Connection, payment: dict[str, Any]) -> None:
        # FIX 5: the version only moves forward, so an old event cannot undo a newer
        # one. Amounts are copied, never added, so applying twice is harmless.
        db.execute(
            """UPDATE orders
                  SET payment_id = ?, payment_version = ?, amount_paid = ?, amount_refunded = ?
                WHERE order_reference = ? AND payment_version < ?""",
            (
                payment["id"],
                payment["version"],
                payment["captured_amount"],
                payment["refunded_amount"],
                payment["order_reference"],
                payment["version"],
            ),
        )

    def _verify(self, header: str, body: bytes) -> None:
        fields = dict(part.split("=", 1) for part in header.split(",") if "=" in part)
        stamp, signature = fields.get("t", ""), fields.get("v1", "")
        expected = hmac.new(
            self.webhook_secret.encode(), stamp.encode() + b"." + body, hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected.encode(), signature.encode()):
            raise HTTPException(401, "bad signature")
        # The stamp is now known to be genuine, so it is safe to parse.
        if abs(now() - int(stamp)) > SIGNATURE_TOLERANCE_S:
            raise HTTPException(401, "signature is too old")

    def orders(self) -> list[dict[str, Any]]:
        with self.db.transaction() as db:
            rows = db.execute(
                """SELECT order_reference, amount, currency, amount_paid, amount_refunded
                     FROM orders ORDER BY order_reference"""
            ).fetchall()
        return [dict(row) for row in rows]


app = create_app(CorrectShop)
