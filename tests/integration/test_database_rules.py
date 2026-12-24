"""The database must refuse bad writes even from a superuser who skips our code."""

from uuid import UUID, uuid4

import asyncpg
import pytest

from chaospay import db, merchants, payments
from chaospay.db import Connection, Pool


@pytest.fixture
async def captured(pool: Pool) -> payments.Payment:
    async with pool.acquire() as conn, conn.transaction():
        merchant = await merchants.create(conn, name="shop")
        payment = await payments.create(
            conn,
            merchant_id=merchant.id,
            order_reference="o-1",
            amount=500,
            currency="USD",
            payment_method="tok_success",
        )
        await payments.authorise(conn, merchant.id, payment.id)
        return await payments.capture(conn, merchant.id, payment.id)


async def _open_transaction(conn: Connection, payment: payments.Payment) -> UUID:
    """Insert a refund-type ledger transaction without entries."""
    refund_id, transaction_id = uuid4(), uuid4()
    await conn.execute(
        "INSERT INTO refunds (id, payment_id, amount) VALUES ($1, $2, 5)", refund_id, payment.id
    )
    await conn.execute(
        """INSERT INTO ledger_transactions
               (id, merchant_id, payment_id, refund_id, kind, currency)
           VALUES ($1, $2, $3, $4, 'refund', 'USD')""",
        transaction_id,
        payment.merchant_id,
        payment.id,
        refund_id,
    )
    return transaction_id


async def _entry(conn: Connection, transaction_id: UUID, direction: str, amount: int) -> None:
    await conn.execute(
        """INSERT INTO ledger_entries (transaction_id, account, direction, amount)
           VALUES ($1, 'gateway_cash', $2, $3)""",
        transaction_id,
        direction,
        amount,
    )


@pytest.mark.parametrize("entries", [[], [("debit", 5)], [("debit", 5), ("credit", 4)]])
async def test_unbalanced_transaction_cannot_commit(
    owner_conn: Connection, captured: payments.Payment, entries: list[tuple[str, int]]
) -> None:
    with pytest.raises(asyncpg.CheckViolationError, match="unbalanced"):
        async with owner_conn.transaction():
            transaction_id = await _open_transaction(owner_conn, captured)
            for direction, amount in entries:
                await _entry(owner_conn, transaction_id, direction, amount)


async def test_running_the_check_early_does_not_open_a_loophole(
    owner_conn: Connection, captured: payments.Payment
) -> None:
    with pytest.raises(asyncpg.CheckViolationError, match="unbalanced"):
        async with owner_conn.transaction():
            transaction_id = await _open_transaction(owner_conn, captured)
            await _entry(owner_conn, transaction_id, "debit", 5)
            await _entry(owner_conn, transaction_id, "credit", 5)
            await owner_conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
            await owner_conn.execute("SET CONSTRAINTS ALL DEFERRED")
            await _entry(owner_conn, transaction_id, "debit", 1)


async def test_entries_cannot_be_added_after_commit(
    owner_conn: Connection, captured: payments.Payment
) -> None:
    existing = await owner_conn.fetchval(
        "SELECT id FROM ledger_transactions WHERE payment_id = $1 LIMIT 1", captured.id
    )
    with pytest.raises(asyncpg.RestrictViolationError, match="already closed"):
        await _entry(owner_conn, existing, "debit", 5)


@pytest.mark.parametrize("table", db.APPEND_ONLY_TABLES)
@pytest.mark.parametrize(
    "statement",
    ["UPDATE {} SET id = DEFAULT", "DELETE FROM {}", "TRUNCATE {} CASCADE"],
)
async def test_ledger_is_append_only(
    owner_conn: Connection, pool: Pool, captured: payments.Payment, table: str, statement: str
) -> None:
    with pytest.raises(asyncpg.RestrictViolationError, match="append-only"):
        await owner_conn.execute(statement.format(table))
    async with pool.acquire() as conn:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.execute(statement.format(table))


async def test_payment_cannot_be_captured_twice_in_the_ledger(
    owner_conn: Connection, captured: payments.Payment
) -> None:
    with pytest.raises(asyncpg.UniqueViolationError):
        await owner_conn.execute(
            """INSERT INTO ledger_transactions (id, merchant_id, payment_id, kind, currency)
               VALUES ($1, $2, $3, 'capture', 'USD')""",
            uuid4(),
            captured.merchant_id,
            captured.id,
        )


@pytest.mark.parametrize(
    "assignment",
    [
        "status = 'created', captured_amount = 0, version = version + 1",
        "status = 'refunded', version = version + 1",
        "refunded_amount = 501, status = 'partially_refunded', version = version + 1",
        "status = 'refunded', refunded_amount = 500",
        "amount = 1, version = version + 1",
    ],
)
async def test_illegal_payment_updates_are_refused(
    owner_conn: Connection, captured: payments.Payment, assignment: str
) -> None:
    with pytest.raises(asyncpg.CheckViolationError):
        await owner_conn.execute(
            f"UPDATE payments SET {assignment} WHERE id = $1",  # noqa: S608
            captured.id,
        )


async def test_migrating_again_changes_nothing(database: tuple[str, str]) -> None:
    assert await db.migrate(*database) == []


async def test_edited_migration_is_detected(
    database: tuple[str, str], owner_conn: Connection
) -> None:
    original = await owner_conn.fetchval("SELECT checksum FROM schema_migrations WHERE version = 1")
    await owner_conn.execute("UPDATE schema_migrations SET checksum = 'x' WHERE version = 1")
    try:
        with pytest.raises(db.MigrationError, match="edited"):
            await db.migrate(*database)
    finally:
        await owner_conn.execute(
            "UPDATE schema_migrations SET checksum = $1 WHERE version = 1", original
        )
