"""Compare what a shop believes with what the ledger recorded."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from uuid import UUID

from chaospay.db import Connection


class Problem(StrEnum):
    DOUBLE_CHARGE = "double_charge"
    MISSING_PAYMENT = "missing_payment"
    UNRECORDED_PAYMENT = "unrecorded_payment"
    WRONG_AMOUNT = "wrong_amount"
    WRONG_CURRENCY = "wrong_currency"


@dataclass(frozen=True)
class ShopOrder:
    """One order as the shop sees it. Amounts are in minor units."""

    order_reference: str
    amount: int
    currency: str
    amount_paid: int
    amount_refunded: int


@dataclass(frozen=True)
class Charge:
    """One captured payment as the ledger sees it."""

    payment_id: UUID
    order_reference: str
    currency: str
    captured: int
    refunded: int


@dataclass(frozen=True)
class Finding:
    problem: Problem
    order_reference: str
    explanation: str
    shop_paid: int
    shop_refunded: int
    ledger_captured: int
    ledger_refunded: int
    payment_ids: tuple[str, ...]

    def to_json(self) -> dict[str, Any]:
        return {**vars(self), "problem": self.problem.value, "payment_ids": list(self.payment_ids)}


def compare(orders: Iterable[ShopOrder], charges: Iterable[Charge]) -> list[Finding]:
    """Return every disagreement, sorted by order reference."""
    by_reference = {order.order_reference: order for order in orders}
    charged: dict[str, list[Charge]] = defaultdict(list)
    for charge in charges:
        charged[charge.order_reference].append(charge)
    findings = []
    for reference in sorted(by_reference.keys() | charged.keys()):
        finding = _compare_one(reference, by_reference.get(reference), charged.get(reference, []))
        if finding is not None:
            findings.append(finding)
    return findings


def _compare_one(reference: str, order: ShopOrder | None, charges: list[Charge]) -> Finding | None:
    paid = order.amount_paid if order else 0
    refunded = order.amount_refunded if order else 0

    def finding(problem: Problem, explanation: str, about: list[Charge]) -> Finding:
        return Finding(
            problem=problem,
            order_reference=reference,
            explanation=explanation,
            shop_paid=paid,
            shop_refunded=refunded,
            ledger_captured=sum(c.captured for c in about),
            ledger_refunded=sum(c.refunded for c in about),
            payment_ids=tuple(str(c.payment_id) for c in about),
        )

    # A payment that was refunded in full no longer costs the customer anything, so a
    # shop that noticed its own double charge and gave the money back is not flagged.
    live = [c for c in charges if c.captured > c.refunded]
    if len(live) > 1:
        return finding(Problem.DOUBLE_CHARGE, f"the customer was charged {len(live)} times", live)
    relevant = live or charges
    if not relevant:
        if paid > 0:
            return finding(
                Problem.MISSING_PAYMENT, "the shop says paid, but no money was collected", []
            )
        return None
    if order is None:
        return finding(
            Problem.UNRECORDED_PAYMENT, "money was collected for an unknown order", relevant
        )
    if any(c.currency != order.currency for c in relevant):
        return finding(
            Problem.WRONG_CURRENCY,
            f"the order is in {order.currency}, the payment is not",
            relevant,
        )
    if live and paid == 0:
        return finding(
            Problem.UNRECORDED_PAYMENT, "money was collected, but the shop says unpaid", relevant
        )
    return _compare_amounts(order, relevant, finding)


def _compare_amounts(order: ShopOrder, charges: list[Charge], finding: Any) -> Finding | None:
    captured = sum(c.captured for c in charges)
    refunded = sum(c.refunded for c in charges)
    if any(c.captured != order.amount for c in charges):
        explanation = f"the order costs {order.amount}, but {captured} was collected"
    elif len(charges) == 1 and order.amount_paid != captured:
        explanation = f"the shop recorded {order.amount_paid}, but {captured} was collected"
    elif len(charges) == 1 and order.amount_refunded != refunded:
        explanation = (
            f"the shop recorded {order.amount_refunded} refunded, but {refunded} was returned"
        )
    elif order.amount_paid - order.amount_refunded != captured - refunded:
        explanation = "the shop's balance for this order does not match the ledger"
    else:
        return None
    result: Finding = finding(Problem.WRONG_AMOUNT, explanation, charges)
    return result


async def charges_for(conn: Connection, merchant_id: UUID) -> list[Charge]:
    """Read captured payments from ledger entries, not from the payments table."""
    rows = await conn.fetch(
        """SELECT p.id AS payment_id, p.order_reference, t.currency,
                  coalesce(sum(e.amount) FILTER (WHERE e.direction = 'credit'), 0)::bigint
                      AS captured,
                  coalesce(sum(e.amount) FILTER (WHERE e.direction = 'debit'), 0)::bigint
                      AS refunded
             FROM ledger_entries e
             JOIN ledger_transactions t ON t.id = e.transaction_id
             JOIN payments p ON p.id = t.payment_id
            WHERE t.merchant_id = $1 AND e.account = 'merchant_payable'
            GROUP BY p.id, p.order_reference, p.order_attempt, t.currency
            ORDER BY p.order_reference, p.order_attempt""",
        merchant_id,
    )
    return [Charge(**dict(row)) for row in rows]
