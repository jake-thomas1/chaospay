import asyncio
from collections import Counter
from typing import Any
from uuid import uuid4

import httpx
import pytest

from chaospay import idempotency
from chaospay.db import Pool

ORDER: dict[str, Any] = {
    "order_reference": "order-1",
    "amount": 2500,
    "currency": "EUR",
    "payment_method": "tok_success",
}


def key(value: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": value or str(uuid4())}


async def test_lifecycle_over_http(shop: httpx.AsyncClient, admin: httpx.AsyncClient) -> None:
    created = await shop.post("/v1/payments", json=ORDER, headers=key())
    assert created.status_code == 201
    path = f"/v1/payments/{created.json()['id']}"
    assert (await shop.post(f"{path}/authorise", headers=key())).json()["status"] == "authorised"
    assert (await shop.post(f"{path}/capture", headers=key())).json()["status"] == "captured"
    partial = await shop.post(f"{path}/refund", json={"amount": 500}, headers=key())
    assert partial.json()["status"] == "partially_refunded"
    assert (await shop.post(f"{path}/refund", headers=key())).json()["status"] == "refunded"
    assert (await shop.get(path)).json()["refunded_amount"] == 2500
    listed = await shop.get("/v1/payments", params={"order_reference": "order-1"})
    assert [p["status"] for p in listed.json()["data"]] == ["refunded"]
    assert (await admin.get("/admin/ledger/check")).json()["ok"] is True


async def test_100_concurrent_requests_with_one_key_create_one_payment(
    shop: httpx.AsyncClient,
) -> None:
    headers = key("same-key")
    responses = await asyncio.gather(
        *(shop.post("/v1/payments", json=ORDER, headers=headers) for _ in range(100))
    )
    assert Counter(r.status_code for r in responses) == {201: 100}
    assert len({r.content for r in responses}) == 1
    assert sum("idempotent-replayed" not in r.headers for r in responses) == 1
    assert len((await shop.get("/v1/payments")).json()["data"]) == 1


async def test_100_concurrent_refunds_with_one_key_refund_once(shop: httpx.AsyncClient) -> None:
    payment = (await shop.post("/v1/payments", json=ORDER, headers=key())).json()
    path = f"/v1/payments/{payment['id']}"
    await shop.post(f"{path}/authorise", headers=key())
    await shop.post(f"{path}/capture", headers=key())
    headers = key("refund-once")
    await asyncio.gather(
        *(shop.post(f"{path}/refund", json={"amount": 100}, headers=headers) for _ in range(100))
    )
    assert (await shop.get(path)).json()["refunded_amount"] == 100


async def test_same_key_with_a_different_request_is_rejected(shop: httpx.AsyncClient) -> None:
    headers = key("k")
    first = await shop.post("/v1/payments", json=ORDER, headers=headers)
    changed = await shop.post("/v1/payments", json={**ORDER, "amount": 1}, headers=headers)
    assert (changed.status_code, changed.json()["error"]["code"]) == (422, "idempotency_key_reused")
    other_path = await shop.post(f"/v1/payments/{first.json()['id']}/authorise", headers=headers)
    assert other_path.status_code == 422
    reordered = dict(reversed(ORDER.items()))
    assert (
        await shop.post("/v1/payments", json=reordered, headers=headers)
    ).content == first.content


async def test_business_errors_are_replayed_too(shop: httpx.AsyncClient) -> None:
    payment = (await shop.post("/v1/payments", json=ORDER, headers=key())).json()
    path = f"/v1/payments/{payment['id']}"
    early = await shop.post(f"{path}/capture", headers=key("capture"))
    assert (early.status_code, early.json()["error"]["code"]) == (409, "invalid_transition")
    await shop.post(f"{path}/authorise", headers=key())
    again = await shop.post(f"{path}/capture", headers=key("capture"))
    assert (again.status_code, again.content) == (409, early.content)
    assert again.headers["idempotent-replayed"] == "true"


async def test_keys_are_private_to_each_merchant(
    shop: httpx.AsyncClient, admin: httpx.AsyncClient, api_url: str
) -> None:
    other = (await admin.post("/admin/merchants", json={"name": "other"})).json()
    mine = await shop.post("/v1/payments", json=ORDER, headers=key("shared"))
    async with httpx.AsyncClient(base_url=api_url) as client:
        auth = {"Authorization": f"Bearer {other['api_key']}"}
        theirs = await client.post("/v1/payments", json=ORDER, headers={**auth, **key("shared")})
        assert theirs.json()["id"] != mine.json()["id"]
        assert (
            await client.get(f"/v1/payments/{mine.json()['id']}", headers=auth)
        ).status_code == 404


async def test_a_crash_mid_operation_leaves_the_key_usable(pool: Pool, shop: Any) -> None:
    async with pool.acquire() as conn:
        merchant_id = await conn.fetchval(
            "SELECT id FROM merchants ORDER BY created_at DESC LIMIT 1"
        )
    calls = 0

    async def operation(_: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionResetError("simulated crash")
        return {"ok": True}

    async def attempt() -> idempotency.StoredResponse:
        return await idempotency.run(
            pool,
            merchant_id=merchant_id,
            key="crash",
            request_hash=idempotency.fingerprint("POST", "/x", {}),
            success_status=200,
            operation=operation,
        )

    with pytest.raises(ConnectionResetError):
        await attempt()
    assert (await attempt()).replayed is False
    assert (await attempt()).replayed is True
    assert calls == 2


async def test_expired_keys_are_purged(pool: Pool, shop: httpx.AsyncClient) -> None:
    await shop.post("/v1/payments", json=ORDER, headers=key("old"))
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE idempotency_keys SET created_at = now() - interval '25 hours' WHERE key = 'old'"
        )
        assert await idempotency.purge_expired(conn, 24) == 1
        assert await idempotency.purge_expired(conn, 24) == 0


@pytest.mark.parametrize(
    "change",
    [
        {"amount": 10.5},
        {"amount": 10.0},
        {"amount": "10"},
        {"amount": True},
        {"amount": 0},
        {"amount": -5},
        {"amount": 10**12},
        {"currency": "eur"},
        {"payment_method": "4242424242424242"},
        {"order_reference": "4242424242424242"},
        {"order_reference": "card-4242-4242-4242-4242"},
        {"order_reference": "../etc"},
        {"card_number": "4242424242424242"},
    ],
)
async def test_bad_bodies_are_rejected_without_echoing_input(
    shop: httpx.AsyncClient, change: dict[str, Any]
) -> None:
    response = await shop.post("/v1/payments", json={**ORDER, **change}, headers=key())
    assert response.status_code == 422
    assert "4242" not in response.text
    assert (await shop.get("/v1/payments")).json()["data"] == []


async def test_missing_key_auth_and_oversized_body(shop: httpx.AsyncClient, api_url: str) -> None:
    assert (await shop.post("/v1/payments", json=ORDER)).status_code == 400
    assert (
        await shop.post("/v1/payments", content=b"x" * 3_100_000, headers=key())
    ).status_code == 413
    async with httpx.AsyncClient(base_url=api_url) as anonymous:
        assert (await anonymous.get("/v1/payments")).status_code == 401
        assert (await anonymous.get("/admin/ledger/check")).status_code == 401
        wrong = {"Authorization": "Bearer nope"}
        assert (await anonymous.get("/admin/ledger/check", headers=wrong)).status_code == 401
        assert (await anonymous.get("/readyz")).json() == {"status": "ready"}
        hostile = await anonymous.get("/healthz", headers={"X-Request-Id": "bad id!"})
        assert hostile.headers["x-request-id"] != "bad id!"
