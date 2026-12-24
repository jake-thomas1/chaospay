"""Double-entry ledger: posting rules and balance reports.

Accounts, each kept per merchant and currency:

* ``customer_hold``     money the customer's bank has reserved for us
* ``pending_capture``   the matching obligation while a hold is open
* ``gateway_cash``      money collected from customers
* ``merchant_payable``  money owed to the merchant
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal
from uuid import UUID, uuid4

from chaospay.db import Connection


class Account(StrEnum):
    CUSTOMER_HOLD = "customer_hold"
    PENDING_CAPTURE = "pending_capture"
    GATEWAY_CASH = "gateway_cash"
    MERCHANT_PAYABLE = "merchant_payable"


type Kind = Literal["authorise", "capture", "refund"]
type Line = tuple[Account, Literal["debit", "credit"]]

# Every line of a posting uses the full amount, so each rule balances by construction.
POSTING_RULES: dict[Kind, tuple[Line, ...]] = {
    "authorise": (
        (Account.CUSTOMER_HOLD, "debit"),
        (Account.PENDING_CAPTURE, "credit"),
    ),
    "capture": (
        (Account.PENDING_CAPTURE, "debit"),
        (Account.CUSTOMER_HOLD, "credit"),
        (Account.GATEWAY_CASH, "debit"),
        (Account.MERCHANT_PAYABLE, "credit"),
    ),
    "refund": (
        (Account.MERCHANT_PAYABLE, "debit"),
        (Account.GATEWAY_CASH, "credit"),
    ),
}


@dataclass(frozen=True)
class AccountTotal:
    currency: str
    account: str
    debits: int
    credits: int


@dataclass(frozen=True)
class LedgerCheck:
    """Result of checking the whole ledger, or one merchant's part of it."""

    transactions: int
    totals: list[AccountTotal]
    unbalanced_transactions: list[UUID]
    # Payments whose captured/refunded amounts disagree with their ledger entries.
    mismatched_payments: list[UUID]

    @property
    def ok(self) -> bool:
        return not self.unbalanced_transactions and not self.mismatched_payments


async def post(
    conn: Connection,
    *,
    kind: Kind,
    merchant_id: UUID,
    payment_id: UUID,
    amount: int,
    currency: str,
    refund_id: UUID | None = None,
) -> UUID:
    """Record one transaction. Must run inside the caller's database transaction."""
    transaction_id = uuid4()
    await conn.execute(
        """INSERT INTO ledger_transactions
               (id, merchant_id, payment_id, refund_id, kind, currency)
           VALUES ($1, $2, $3, $4, $5, $6)""",
        transaction_id,
        merchant_id,
        payment_id,
        refund_id,
        kind,
        currency,
    )
    lines = POSTING_RULES[kind]
    await conn.execute(
        """INSERT INTO ledger_entries (transaction_id, account, direction, amount)
           SELECT $1, line.account, line.direction, $4
             FROM unnest($2::text[], $3::text[]) WITH ORDINALITY AS line (account, direction, n)
            ORDER BY line.n""",
        transaction_id,
        [account.value for account, _ in lines],
        [direction for _, direction in lines],
        amount,
    )
    return transaction_id


async def check(conn: Connection, merchant_id: UUID | None = None) -> LedgerCheck:
    """Re-verify the ledger from its raw entries, trusting neither triggers nor caches."""
    totals = await conn.fetch(
        """SELECT t.currency, e.account,
                  coalesce(sum(e.amount) FILTER (WHERE e.direction = 'debit'), 0)::bigint
                      AS debits,
                  coalesce(sum(e.amount) FILTER (WHERE e.direction = 'credit'), 0)::bigint
                      AS credits
             FROM ledger_entries e JOIN ledger_transactions t ON t.id = e.transaction_id
            WHERE $1::uuid IS NULL OR t.merchant_id = $1
            GROUP BY t.currency, e.account ORDER BY t.currency, e.account""",
        merchant_id,
    )
    unbalanced = await conn.fetch(
        """SELECT t.id
             FROM ledger_transactions t LEFT JOIN ledger_entries e ON e.transaction_id = t.id
            WHERE $1::uuid IS NULL OR t.merchant_id = $1
            GROUP BY t.id
           HAVING count(e.id) < 2
               OR sum(CASE e.direction WHEN 'debit' THEN e.amount ELSE -e.amount END) <> 0""",
        merchant_id,
    )
    mismatched = await conn.fetch(
        """SELECT p.id
             FROM payments p
             LEFT JOIN ledger_transactions t ON t.payment_id = p.id
             LEFT JOIN ledger_entries e
                    ON e.transaction_id = t.id AND e.account = 'merchant_payable'
            WHERE $1::uuid IS NULL OR p.merchant_id = $1
            GROUP BY p.id
           HAVING coalesce(sum(e.amount) FILTER (WHERE e.direction = 'credit'), 0)
                      <> p.captured_amount
               OR coalesce(sum(e.amount) FILTER (WHERE e.direction = 'debit'), 0)
                      <> p.refunded_amount""",
        merchant_id,
    )
    count = await conn.fetchval(
        "SELECT count(*) FROM ledger_transactions WHERE $1::uuid IS NULL OR merchant_id = $1",
        merchant_id,
    )
    return LedgerCheck(
        transactions=count,
        totals=[AccountTotal(**dict(row)) for row in totals],
        unbalanced_transactions=[row["id"] for row in unbalanced],
        mismatched_payments=[row["id"] for row in mismatched],
    )
