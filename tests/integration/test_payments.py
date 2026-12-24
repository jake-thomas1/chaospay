import asyncio
from uuid import uuid4

import pytest

from chaospay import ledger, merchants, payments
from chaospay.db import Pool
from chaospay.errors import DomainError, InvalidTransitionError, NotFoundError, RefundTooLargeError
from chaospay.payments import Payment
from chaospay.state_machine import Status


async def _merchant(pool: Pool) -> merchants.NewMerchant:
    async with pool.acquire() as conn:
        return await merchants.create(conn, name="test shop")


async def _create(
    pool: Pool, merchant: merchants.NewMerchant, method: str = "tok_success"
) -> Payment:
    async with pool.acquire() as conn, conn.transaction():
        return await payments.create(
            conn,
            merchant_id=merchant.id,
            order_reference=f"order-{uuid4()}",
            amount=1000,
            currency="EUR",
            payment_method=method,
        )


async def _captured(pool: Pool, merchant: merchants.NewMerchant) -> Payment:
    payment = await _create(pool, merchant)
    async with pool.acquire() as conn, conn.transaction():
        await payments.authorise(conn, merchant.id, payment.id)
        return await payments.capture(conn, merchant.id, payment.id)


async def test_full_lifecycle_posts_to_the_ledger(pool: Pool) -> None:
    merchant = await _merchant(pool)
    payment = await _captured(pool, merchant)
    assert (payment.status, payment.captured_amount) == (Status.CAPTURED, 1000)

    async with pool.acquire() as conn:
        async with conn.transaction():
            partial, _ = await payments.refund(conn, merchant.id, payment.id, 300)
        async with conn.transaction():
            full, _ = await payments.refund(conn, merchant.id, payment.id)
        report = await ledger.check(conn, merchant.id)

    assert (partial.status, partial.refunded_amount) == (Status.PARTIALLY_REFUNDED, 300)
    assert (full.status, full.refunded_amount) == (Status.REFUNDED, 1000)
    assert full.version == 5
    assert report.ok
    assert report.transactions == 4
    # Everything was returned, so every account nets to zero.
    assert all(total.debits == total.credits for total in report.totals)


async def test_declined_payment_moves_no_money(pool: Pool) -> None:
    merchant = await _merchant(pool)
    payment = await _create(pool, merchant, "tok_declined")
    async with pool.acquire() as conn:
        async with conn.transaction():
            declined = await payments.authorise(conn, merchant.id, payment.id)
        assert declined.status is Status.DECLINED
        with pytest.raises(InvalidTransitionError):
            async with conn.transaction():
                await payments.capture(conn, merchant.id, payment.id)
        assert (await ledger.check(conn, merchant.id)).transactions == 0


async def test_concurrent_captures_succeed_exactly_once(pool: Pool) -> None:
    merchant = await _merchant(pool)
    payment = await _create(pool, merchant)
    async with pool.acquire() as conn, conn.transaction():
        await payments.authorise(conn, merchant.id, payment.id)

    async def capture() -> bool:
        try:
            async with pool.acquire() as conn, conn.transaction():
                await payments.capture(conn, merchant.id, payment.id)
        except InvalidTransitionError:
            return False
        return True

    results = await asyncio.gather(*(capture() for _ in range(30)))
    assert results.count(True) == 1


async def test_concurrent_refunds_never_exceed_the_capture(pool: Pool) -> None:
    merchant = await _merchant(pool)
    payment = await _captured(pool, merchant)

    async def refund() -> int:
        try:
            async with pool.acquire() as conn, conn.transaction():
                await payments.refund(conn, merchant.id, payment.id, 300)
        except (RefundTooLargeError, InvalidTransitionError):
            return 0
        return 300

    refunded = sum(await asyncio.gather(*(refund() for _ in range(20))))
    assert refunded == 900  # three refunds of 300 fit into 1000; a fourth does not
    async with pool.acquire() as conn:
        final = await payments.get(conn, merchant.id, payment.id)
        assert final.refunded_amount == 900
        assert (await ledger.check(conn, merchant.id)).ok


async def test_a_merchant_cannot_touch_another_merchants_payment(pool: Pool) -> None:
    owner, stranger = await _merchant(pool), await _merchant(pool)
    payment = await _create(pool, owner)
    async with pool.acquire() as conn:
        for operation in (payments.get, payments.authorise, payments.capture, payments.refund):
            with pytest.raises(NotFoundError):
                async with conn.transaction():
                    await operation(conn, stranger.id, payment.id)


async def test_authentication(pool: Pool) -> None:
    merchant = await _merchant(pool)
    async with pool.acquire() as conn:
        assert (await merchants.authenticate(conn, merchant.api_key)).id == merchant.id
        with pytest.raises(DomainError, match="unknown API key"):
            await merchants.authenticate(conn, "cp_test_wrong")
