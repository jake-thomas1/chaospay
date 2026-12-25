import asyncio
from collections import Counter
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import structlog
from structlog.testing import LogCapture

from chaospay import idempotency, payments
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


async def test_text_the_database_cannot_store_is_a_client_error(
    shop: httpx.AsyncClient, admin: httpx.AsyncClient
) -> None:
    suite = (await admin.post("/admin/suites", json={"shop_name": "s", "seed": 1})).json()["id"]
    merchant = (await admin.post("/admin/merchants", json={"name": "m"})).json()["id"]
    result = {"scenario": "x", "merchant_id": merchant, "verdict": "error"}
    responses = [
        await shop.get("/v1/payments", params={"order_reference": "a\x00b"}),
        await admin.post("/admin/merchants", json={"name": "a\x00b"}),
        await admin.post("/admin/suites", json={"shop_name": "a\x00b", "seed": 1}),
        await admin.post(
            f"/admin/suites/{suite}/results", json={**result, "report": {"error": "a\x00b"}}
        ),
    ]
    assert [r.status_code for r in responses] == [422] * 4


async def test_idempotency_keys_must_not_hold_card_numbers(shop: httpx.AsyncClient) -> None:
    response = await shop.post("/v1/payments", json=ORDER, headers=key("4242424242424242"))
    assert response.status_code == 400
    assert "4242" not in response.text


async def test_concurrent_payments_for_one_order_are_numbered(
    pool: Pool, shop: httpx.AsyncClient
) -> None:
    """Webhook faults depend on this number, so a repeat would make runs differ."""
    created = await asyncio.gather(
        *(shop.post("/v1/payments", json=ORDER, headers=key()) for _ in range(20))
    )
    ids = [UUID(r.json()["id"]) for r in created]
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT order_attempt FROM payments WHERE id = ANY($1)", ids)
    assert sorted(row["order_attempt"] for row in rows) == list(range(1, 21))


async def test_the_host_header_cannot_change_which_request_a_key_belongs_to(
    shop: httpx.AsyncClient,
) -> None:
    payment = (await shop.post("/v1/payments", json=ORDER, headers=key())).json()
    path = f"/v1/payments/{payment['id']}"
    confusing = {"Host": "x/same?", **key("k")}
    first = await shop.post(f"{path}/authorise", headers=confusing)
    second = await shop.post(f"{path}/capture", headers=confusing)
    assert first.status_code == 200
    assert second.json()["error"]["code"] == "idempotency_key_reused"


async def test_unexpected_errors_keep_the_request_id(
    shop: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    logs = LogCapture()
    before = structlog.get_config()
    structlog.configure(processors=[structlog.contextvars.merge_contextvars, logs])

    async def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("secret detail")

    monkeypatch.setattr(payments, "list_for_merchant", broken)
    try:
        response = await shop.get("/v1/payments", headers={"X-Request-Id": "trace-me"})
    finally:
        structlog.configure(**before)
    assert response.status_code == 500
    assert response.headers["x-request-id"] == "trace-me"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "secret detail" not in response.text
    [logged] = [entry for entry in logs.entries if entry["event"] == "unhandled_error"]
    assert logged["request_id"] == "trace-me"
    assert logged["exc_info"]


async def test_private_responses_are_not_cached(shop: httpx.AsyncClient) -> None:
    assert (await shop.get("/v1/payments")).headers["cache-control"] == "no-store"
    assert "no-store" not in (await shop.get("/static/app.css")).headers.get("cache-control", "")


@pytest.mark.parametrize("path", ["/docs", "/docs-of-something-else", "/redoc"])
async def test_api_docs_pages_cannot_be_framed(shop: httpx.AsyncClient, path: str) -> None:
    policy = (await shop.get(path)).headers["content-security-policy"]
    assert "frame-ancestors 'none'" in policy
    assert "default-src 'none'" in policy
