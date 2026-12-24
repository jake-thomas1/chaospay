import asyncio
import json
import time
from collections import Counter
from typing import Any
from uuid import uuid4

import httpx
import pytest

from chaospay.chaos import Profile, webhook_fault
from chaospay.config import Settings
from chaospay.db import Pool
from tests.integration.test_webhooks import _until_status, receiver, running_worker
from tests.receiver import Receiver

__all__ = ["receiver"]


async def _merchant(
    admin: httpx.AsyncClient, chaos: dict[str, Any], url: str | None = None, seed: int = 1
) -> dict[str, Any]:
    body = {"name": "s", "webhook_url": url, "chaos": chaos, "seed": seed}
    response = await admin.post("/admin/merchants", json=body)
    assert response.status_code == 201, response.text
    created: dict[str, Any] = response.json()
    return created


def _client(api_url: str, merchant: dict[str, Any], timeout: float = 10) -> httpx.AsyncClient:
    headers = {"Authorization": f"Bearer {merchant['api_key']}"}
    return httpx.AsyncClient(base_url=api_url, headers=headers, timeout=timeout)


def _order(reference: str = "o-1") -> dict[str, Any]:
    return {
        "order_reference": reference,
        "amount": 100,
        "currency": "EUR",
        "payment_method": "tok_success",
    }


async def _pay(client: httpx.AsyncClient, reference: str = "o-1") -> None:
    async def post(path: str, body: dict[str, Any] | None = None) -> Any:
        response = await client.post(path, json=body, headers={"Idempotency-Key": str(uuid4())})
        assert response.is_success, response.text
        return response.json()

    payment = await post("/v1/payments", _order(reference))
    await post(f"/v1/payments/{payment['id']}/authorise")
    await post(f"/v1/payments/{payment['id']}/capture")


async def test_timeout_after_success_commits_and_the_retry_replays(
    admin: httpx.AsyncClient, api_url: str
) -> None:
    chaos = {"timeout_after_success": 1.0, "hang_ms": 700, "max_faulty_attempts": 1}
    merchant = await _merchant(admin, chaos)
    async with _client(api_url, merchant, timeout=0.3) as client:
        headers = {"Idempotency-Key": "k"}
        with pytest.raises(httpx.ReadTimeout):
            await client.post("/v1/payments", json=_order(), headers=headers)
        assert len((await client.get("/v1/payments")).json()["data"]) == 1
        retry = await client.post("/v1/payments", json=_order(), headers=headers)
        assert (retry.status_code, retry.headers["idempotent-replayed"]) == (201, "true")
        assert len((await client.get("/v1/payments")).json()["data"]) == 1


@pytest.mark.parametrize(
    ("fault", "payments_after_error"), [("server_error_before", 0), ("server_error_after", 1)]
)
async def test_server_errors_before_and_after_the_commit(
    admin: httpx.AsyncClient, api_url: str, fault: str, payments_after_error: int
) -> None:
    merchant = await _merchant(admin, {fault: 1.0, "max_faulty_attempts": 1})
    async with _client(api_url, merchant) as client:
        headers = {"Idempotency-Key": "k"}
        failed = await client.post("/v1/payments", json=_order(), headers=headers)
        assert failed.status_code == 500
        assert "chaos" not in failed.text.lower()
        listed = (await client.get("/v1/payments")).json()["data"]
        assert len(listed) == payments_after_error
        retry = await client.post("/v1/payments", json=_order(), headers=headers)
        assert retry.status_code == 201
        assert len((await client.get("/v1/payments")).json()["data"]) == 1


async def test_duplicate_webhooks(
    pool: Pool,
    settings: Settings,
    admin: httpx.AsyncClient,
    api_url: str,
    receiver: tuple[Receiver, str],
) -> None:
    received, url = receiver
    merchant = await _merchant(admin, {"duplicate_webhook": 1.0}, url)
    async with _client(api_url, merchant) as client:
        await _pay(client)
    async with running_worker(pool, settings):
        await _until_status(admin, merchant, "delivered", count=6)
    assert sorted(received.counts().values()) == [2, 2, 2]


async def test_lost_webhooks_are_never_sent_but_can_be_replayed(
    pool: Pool,
    settings: Settings,
    admin: httpx.AsyncClient,
    api_url: str,
    receiver: tuple[Receiver, str],
) -> None:
    received, url = receiver
    merchant = await _merchant(admin, {"lost_webhook": 1.0}, url)
    async with _client(api_url, merchant) as client:
        await _pay(client)
    async with running_worker(pool, settings):
        lost = await _until_status(admin, merchant, "lost", count=3)
        await asyncio.sleep(0.2)
        assert received.received == []
        await admin.post(f"/admin/webhooks/deliveries/{lost[0]['id']}/replay")
        await _until_status(admin, merchant, "delivered")
    assert len(received.received) == 1


async def test_late_webhooks_wait(
    pool: Pool,
    settings: Settings,
    admin: httpx.AsyncClient,
    api_url: str,
    receiver: tuple[Receiver, str],
) -> None:
    received, url = receiver
    merchant = await _merchant(admin, {"late_webhook": 1.0, "late_ms": 600}, url)
    async with running_worker(pool, settings):
        async with _client(api_url, merchant) as client:
            started = time.monotonic()
            await client.post("/v1/payments", json=_order(), headers={"Idempotency-Key": "k"})
        await _until_status(admin, merchant, "delivered")
        assert time.monotonic() - started >= 0.6
    assert len(received.received) == 1


async def test_out_of_order_webhooks_arrive_after_a_later_event(
    pool: Pool,
    settings: Settings,
    admin: httpx.AsyncClient,
    api_url: str,
    receiver: tuple[Receiver, str],
) -> None:
    received, url = receiver
    chaos = {"out_of_order_webhook": 0.5, "hold_ms": 60_000}

    def held(seed: int, version: int) -> bool:
        profile = Profile.model_validate(chaos)
        fault = webhook_fault(
            profile, seed, order_reference="o-1", order_attempt=1, version=version
        )
        return fault is not None

    # A seed that holds back version 2 but lets version 3 through on time.
    seed = next(s for s in range(1000) if held(s, 2) and not held(s, 3))
    merchant = await _merchant(admin, chaos, url, seed)
    async with _client(api_url, merchant) as client:
        await _pay(client)
    async with running_worker(pool, settings):
        await _until_status(admin, merchant, "delivered", count=3)
    versions = [json.loads(r.body)["data"]["payment"]["version"] for r in received.received]
    assert sorted(versions) == [1, 2, 3]
    assert versions[-1] != 3


async def test_same_seed_gives_the_same_faults_even_under_concurrency(
    pool: Pool,
    settings: Settings,
    admin: httpx.AsyncClient,
    api_url: str,
    receiver: tuple[Receiver, str],
) -> None:
    _, url = receiver
    chaos = {"duplicate_webhook": 0.3, "lost_webhook": 0.3, "server_error_after": 0.4}

    async def run(seed: int) -> list[tuple[str, str, str]]:
        merchant = await _merchant(admin, chaos, url, seed)

        async def buy(client: httpx.AsyncClient, reference: str) -> None:
            async def post(path: str, step: str, body: Any = None) -> Any:
                while True:
                    headers = {"Idempotency-Key": f"{reference}-{step}"}
                    response = await client.post(path, json=body, headers=headers)
                    if response.is_success:
                        return response.json()

            payment = await post("/v1/payments", "create", _order(reference))
            await post(f"/v1/payments/{payment['id']}/authorise", "authorise")
            await post(f"/v1/payments/{payment['id']}/capture", "capture")

        async with _client(api_url, merchant) as client:
            await asyncio.gather(*(buy(client, f"o-{n}") for n in range(12)))
        await _until_no_open_events(pool, merchant["id"])
        log = (await admin.get("/admin/chaos/log", params={"merchant_id": merchant["id"]})).json()
        return [(row["order_reference"], row["fault"], row["target"]) for row in log["data"]]

    async with running_worker(pool, settings):
        first, second, other = await run(5), await run(5), await run(6)
    assert first == second != other
    assert set(Counter(fault for _, fault, _ in first)) == set(chaos)


async def _until_no_open_events(pool: Pool, merchant_id: str) -> None:
    for _ in range(500):
        async with pool.acquire() as conn:
            if not await conn.fetchval(
                """SELECT count(*) FROM outbox_events
                    WHERE merchant_id = $1::text::uuid AND dispatched_at IS NULL""",
                merchant_id,
            ):
                return
        await asyncio.sleep(0.02)
    raise AssertionError("events were not dispatched")


async def test_reconcile_endpoint(admin: httpx.AsyncClient, api_url: str) -> None:
    merchant = await _merchant(admin, {})
    row = {"amount": 100, "currency": "EUR"}
    async with _client(api_url, merchant) as client:
        for reference in ("ok", "twice", "twice", "lost"):
            await _pay(client, reference)
        orders = [
            {**row, "order_reference": "ok", "amount_paid": 100},
            {**row, "order_reference": "twice", "amount_paid": 100},
            {**row, "order_reference": "lost", "amount_paid": 0},
            {**row, "order_reference": "ghost", "amount_paid": 100},
        ]
        result = (await client.post("/v1/reconcile", json={"orders": orders})).json()
        assert {f["order_reference"]: f["problem"] for f in result["findings"]} == {
            "twice": "double_charge",
            "lost": "unrecorded_payment",
            "ghost": "missing_payment",
        }
        repeated = await client.post("/v1/reconcile", json={"orders": [orders[0], orders[0]]})
        assert repeated.status_code == 422

        many = [
            {**row, "order_reference": f"{'x' * 90}-{n}", "amount_paid": 0} for n in range(10_000)
        ]
        largest = await client.post("/v1/reconcile", json={"orders": many}, timeout=30)
        assert largest.json()["orders_checked"] == 10_000


@pytest.mark.parametrize(
    "body", [{"scenario": "nope"}, {"scenario": "mayhem", "chaos": {}}, {"chaos": {"typo": 1}}]
)
async def test_bad_chaos_settings(admin: httpx.AsyncClient, body: dict[str, Any]) -> None:
    response = await admin.post("/admin/merchants", json={"name": "s", **body})
    assert response.status_code == 422
