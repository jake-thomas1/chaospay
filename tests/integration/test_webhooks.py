import asyncio
import json
import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from starlette.responses import Response

from chaospay import payments, signing
from chaospay.config import Settings
from chaospay.db import Pool
from chaospay.worker import Worker
from tests.conftest import ADMIN_TOKEN
from tests.receiver import Received, Receiver
from tests.servers import free_port, serve


@pytest.fixture
def receiver() -> Iterator[tuple[Receiver, str]]:
    receiver = Receiver()
    with serve(receiver.app()) as url:
        yield receiver, url


@asynccontextmanager
async def running_worker(pool: Pool, settings: Settings) -> AsyncIterator[Worker]:
    worker, stop = Worker(pool, settings), asyncio.Event()
    task = asyncio.create_task(worker.run(stop))
    try:
        yield worker
    finally:
        stop.set()
        await task
        await worker.close()


async def _merchant(admin: httpx.AsyncClient, url: str) -> dict[str, Any]:
    response = await admin.post("/admin/merchants", json={"name": "s", "webhook_url": url})
    assert response.status_code == 201, response.text
    created: dict[str, Any] = response.json()
    return created


async def _pay(api_url: str, merchant: dict[str, Any], count: int = 1) -> list[str]:
    """Create ``count`` payments and return their ids."""
    auth = {"Authorization": f"Bearer {merchant['api_key']}"}
    async with httpx.AsyncClient(base_url=api_url, headers=auth, timeout=30) as client:

        async def one(n: int) -> str:
            body = {
                "order_reference": f"o-{n}",
                "amount": 100,
                "currency": "EUR",
                "payment_method": "tok_success",
            }
            headers = {"Idempotency-Key": str(uuid4())}
            response = await client.post("/v1/payments", json=body, headers=headers)
            return str(response.json()["id"])

        return list(await asyncio.gather(*(one(n) for n in range(count))))


async def _event_ids(pool: Pool, merchant: dict[str, Any]) -> set[str]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id FROM outbox_events WHERE merchant_id = $1", UUID(merchant["id"])
        )
    return {str(row["id"]) for row in rows}


async def _deliveries(admin: httpx.AsyncClient, merchant: dict[str, Any]) -> list[dict[str, Any]]:
    response = await admin.get("/admin/webhooks/deliveries", params={"merchant_id": merchant["id"]})
    found: list[dict[str, Any]] = response.json()["data"]
    return found


async def _until_status(
    admin: httpx.AsyncClient, merchant: dict[str, Any], status: str, count: int = 1
) -> list[dict[str, Any]]:
    deadline = time.monotonic() + 15
    while True:
        found = await _deliveries(admin, merchant)
        if sum(d["status"] == status for d in found) >= count:
            return found
        assert time.monotonic() < deadline, found
        await asyncio.sleep(0.02)


async def test_delivery_is_signed_and_logged(
    pool: Pool,
    settings: Settings,
    api_url: str,
    admin: httpx.AsyncClient,
    receiver: tuple[Receiver, str],
) -> None:
    received, url = receiver
    merchant = await _merchant(admin, f"{url}/hook?x=1")
    [payment_id] = await _pay(api_url, merchant)
    async with running_worker(pool, settings):
        [delivery] = await _until_status(admin, merchant, "delivered")
    [request] = received.received
    signing.verify(
        merchant["webhook_secret"],
        request.headers["chaospay-signature"],
        request.body,
        now=time.time(),
    )
    event = json.loads(request.body)
    assert (event["type"], event["data"]["payment"]["id"]) == ("payment.created", payment_id)
    assert event["id"] == request.event_id == delivery["event_id"]
    assert request.headers["host"] == url.removeprefix("http://")
    assert [(a["outcome"], a["response_status"]) for a in delivery["attempts"]] == [
        ("succeeded", 200)
    ]


async def test_failures_are_retried_with_a_fresh_signature_until_success(
    pool: Pool,
    settings: Settings,
    api_url: str,
    admin: httpx.AsyncClient,
    receiver: tuple[Receiver, str],
) -> None:
    received, url = receiver
    received.respond = lambda _: Response("no", 503 if len(received.received) < 3 else 200)
    merchant = await _merchant(admin, url)
    await _pay(api_url, merchant)
    async with running_worker(pool, settings):
        [delivery] = await _until_status(admin, merchant, "delivered")
    assert [a["response_status"] for a in delivery["attempts"]] == [503, 503, 200]
    assert len(received.counts()) == 1


async def test_dead_letter_then_manual_replay(
    pool: Pool,
    settings: Settings,
    api_url: str,
    admin: httpx.AsyncClient,
    receiver: tuple[Receiver, str],
) -> None:
    received, url = receiver
    received.respond = lambda _: Response("down\x00", 500)
    merchant = await _merchant(admin, url)
    await _pay(api_url, merchant)
    limited = settings.model_copy(update={"webhook_max_attempts": 3})
    async with running_worker(pool, limited):
        [dead] = await _until_status(admin, merchant, "dead")
        assert len(dead["attempts"]) == dead["attempt_count"] == 3
        assert dead["last_error"] == "receiver answered 500"

        received.respond = lambda _: Response("ok")
        replayed = await admin.post(f"/admin/webhooks/deliveries/{dead['id']}/replay")
        assert replayed.status_code == 201
        found = await _until_status(admin, merchant, "delivered")
    assert {d["status"] for d in found} == {"dead", "delivered"}
    assert len(received.counts()) == 1  # the replay carries the same event id
    missing = await admin.post(f"/admin/webhooks/deliveries/{uuid4()}/replay")
    assert missing.status_code == 404


async def test_a_pending_delivery_cannot_be_replayed(
    pool: Pool, settings: Settings, api_url: str, admin: httpx.AsyncClient
) -> None:
    merchant = await _merchant(admin, "http://127.0.0.1:1/")
    await _pay(api_url, merchant)
    worker = Worker(pool, settings)
    await worker.dispatch()
    await worker.close()
    [delivery] = await _deliveries(admin, merchant)
    response = await admin.post(f"/admin/webhooks/deliveries/{delivery['id']}/replay")
    assert response.status_code == 409


async def test_redirects_are_not_followed(
    pool: Pool,
    settings: Settings,
    api_url: str,
    admin: httpx.AsyncClient,
    receiver: tuple[Receiver, str],
) -> None:
    received, url = receiver
    received.respond = lambda _: Response(status_code=302, headers={"Location": f"{url}/secret"})
    merchant = await _merchant(admin, f"{url}/hook")
    await _pay(api_url, merchant)
    async with running_worker(pool, settings.model_copy(update={"webhook_max_attempts": 1})):
        await _until_status(admin, merchant, "dead")
    assert {r.path for r in received.received} == {"/hook"}


async def test_host_removed_from_allowlist_is_blocked_at_send_time(
    pool: Pool,
    settings: Settings,
    api_url: str,
    admin: httpx.AsyncClient,
    receiver: tuple[Receiver, str],
) -> None:
    received, url = receiver
    merchant = await _merchant(admin, url)
    await _pay(api_url, merchant)
    strict = settings.model_copy(update={"webhook_allowed_hosts": frozenset({"other.test"})})
    async with running_worker(pool, strict):
        [dead] = await _until_status(admin, merchant, "dead")
    assert dead["attempt_count"] == 1  # permanent, so no pointless retries
    assert dead["last_error"].startswith("blocked:")
    assert received.received == []


async def test_registering_a_forbidden_url_is_refused(admin: httpx.AsyncClient) -> None:
    body = {"name": "s", "webhook_url": "http://169.254.169.254/"}
    response = await admin.post("/admin/merchants", json=body)
    assert (response.status_code, response.json()["error"]["code"]) == (
        422,
        "webhook_url_not_allowed",
    )


async def test_slow_drip_response_cannot_outlive_the_timeout(
    pool: Pool, settings: Settings, api_url: str, admin: httpx.AsyncClient
) -> None:
    async def drip(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read(100)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 400\r\n\r\n")
        try:
            for _ in range(400):
                writer.write(b"x")
                await writer.drain()
                await asyncio.sleep(0.1)
        except ConnectionError:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(drip, "127.0.0.1", port := free_port())
    async with server:
        merchant = await _merchant(admin, f"http://127.0.0.1:{port}/")
        await _pay(api_url, merchant)
        limits = {"webhook_max_attempts": 1, "webhook_timeout_s": 0.5}
        async with running_worker(pool, settings.model_copy(update=limits)):
            [dead] = await _until_status(admin, merchant, "dead")
    assert dead["last_error"] == "timed out"


async def test_many_workers_never_send_the_same_delivery_twice(
    pool: Pool,
    settings: Settings,
    api_url: str,
    admin: httpx.AsyncClient,
    receiver: tuple[Receiver, str],
) -> None:
    received, url = receiver
    merchant = await _merchant(admin, url)
    await _pay(api_url, merchant, count=60)
    # Generous limits, so that a repeat could only come from two workers sharing a delivery.
    patient = settings.model_copy(update={"webhook_timeout_s": 20, "worker_lease_s": 40})
    async with (
        running_worker(pool, patient),
        running_worker(pool, patient),
        running_worker(pool, patient),
    ):
        await _until_status(admin, merchant, "delivered", count=60)
    counts = received.counts()
    assert len(counts) == 60
    assert set(counts.values()) == {1}


def _start_worker_process(database_url: str) -> subprocess.Popen[bytes]:
    env = {
        **os.environ,
        "CHAOSPAY_DATABASE_URL": database_url,
        "CHAOSPAY_ADMIN_TOKEN": ADMIN_TOKEN,
        "CHAOSPAY_WEBHOOK_ALLOWED_HOSTS": "127.0.0.1",
        "CHAOSPAY_WEBHOOK_TIMEOUT_S": "0.9",
        "CHAOSPAY_WORKER_LEASE_S": "1",
        "CHAOSPAY_WORKER_POLL_INTERVAL_S": "0.02",
        "CHAOSPAY_WORKER_BATCH_SIZE": "5",
        "CHAOSPAY_WEBHOOK_BACKOFF_BASE_S": "0.05",
    }
    return subprocess.Popen(
        [sys.executable, "-m", "chaospay.cli", "worker"], env=env, stderr=subprocess.DEVNULL
    )


async def test_killing_the_worker_mid_delivery_loses_no_events(
    pool: Pool,
    database: tuple[str, str],
    api_url: str,
    admin: httpx.AsyncClient,
    receiver: tuple[Receiver, str],
) -> None:
    received, url = receiver
    merchant = await _merchant(admin, url)

    def slow(_: Received) -> Response:
        time.sleep(0.15)
        return Response("ok")

    received.respond = slow
    await _pay(api_url, merchant, count=30)
    events = await _event_ids(pool, merchant)
    assert len(events) == 30

    kills = 4
    for round_number in range(1, kills + 1):
        seen = len(received.received)
        process = _start_worker_process(database[1])
        # The receiver holds each request open for 150 ms, so killing the worker as soon
        # as requests arrive guarantees that deliveries are cut off part-way.
        received.wait_for(lambda r, seen=seen: len(r.received) >= seen + 3)  # type: ignore[misc]
        process.kill()  # SIGKILL on Linux, TerminateProcess on Windows: no cleanup runs
        process.wait()
        async with pool.acquire() as conn:
            stuck = await conn.fetchval(
                """SELECT count(*) FROM webhook_deliveries
                    WHERE merchant_id = $1 AND status = 'in_flight'""",
                UUID(merchant["id"]),
            )
        assert stuck > 0, f"round {round_number} did not kill the worker mid-delivery"

    process = _start_worker_process(database[1])
    try:
        found = await _until_status(admin, merchant, "delivered", count=30)
    finally:
        process.kill()
        process.wait()
    assert set(received.counts()) == events
    assert {d["status"] for d in found} == {"delivered"}
    assert any(a["outcome"] == "abandoned" for d in found for a in d["attempts"])


async def test_worker_survives_losing_its_database_connections(
    pool: Pool,
    settings: Settings,
    api_url: str,
    admin: httpx.AsyncClient,
    owner_conn: Any,
    receiver: tuple[Receiver, str],
) -> None:
    received, url = receiver
    merchant = await _merchant(admin, url)
    async with running_worker(pool, settings):
        await owner_conn.execute(
            """SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                WHERE datname = current_database() AND pid <> pg_backend_pid()"""
        )
        await asyncio.sleep(0.1)
        for _ in range(20):  # the API's own pool also has to replace its dead connections
            if await _pay_or_none(api_url, merchant):
                break
        await _until_status(admin, merchant, "delivered")
    assert len(received.counts()) >= 1


async def _pay_or_none(api_url: str, merchant: dict[str, Any]) -> str | None:
    try:
        return (await _pay(api_url, merchant))[0]
    except (httpx.HTTPError, KeyError):
        return None


async def test_events_of_one_payment_arrive_in_order_across_many_workers(
    pool: Pool,
    settings: Settings,
    api_url: str,
    admin: httpx.AsyncClient,
    receiver: tuple[Receiver, str],
) -> None:
    received, url = receiver
    merchant = await _merchant(admin, url)
    payment_ids = await _pay(api_url, merchant, count=20)
    async with pool.acquire() as conn:
        for payment_id in payment_ids:
            async with conn.transaction():
                await payments.authorise(conn, UUID(merchant["id"]), UUID(payment_id))
                await payments.capture(conn, UUID(merchant["id"]), UUID(payment_id))
                await payments.refund(conn, UUID(merchant["id"]), UUID(payment_id))
    patient = settings.model_copy(update={"webhook_timeout_s": 20, "worker_lease_s": 40})
    async with running_worker(pool, patient), running_worker(pool, patient):
        await _until_status(admin, merchant, "delivered", count=80)
    versions: dict[str, list[int]] = {}
    for item in received.received:
        payment = json.loads(item.body)["data"]["payment"]
        versions.setdefault(payment["id"], []).append(payment["version"])
    assert list(versions.values()) == [[1, 2, 3, 4]] * 20
