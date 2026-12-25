"""Webhook delivery worker.

Deliveries are at-least-once. A worker leases a delivery before sending it; if the
worker dies, the lease runs out and another worker sends it again. The receiver
may therefore see an event twice, but never zero times.
"""

import asyncio
import hashlib
import signal
import time
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

import httpx

from chaospay import egress, idempotency, outbox, signing
from chaospay.config import Settings
from chaospay.db import Pool, create_pool
from chaospay.errors import WebhookUrlNotAllowedError
from chaospay.logs import get_logger

log = get_logger("worker")

_SNIPPET_BYTES = 500
_PURGE_INTERVAL_S = 600


@dataclass(frozen=True)
class Claim:
    delivery_id: UUID
    lease_token: UUID
    attempt: int
    max_attempts: int
    url: str
    event_id: UUID
    event_type: str
    payload: str
    secret: str


@dataclass(frozen=True)
class Outcome:
    ok: bool
    status: int | None = None
    snippet: str | None = None
    error: str | None = None
    permanent: bool = False


def backoff_s(attempt: int, *, base: float, cap: float, jitter: float) -> float:
    """Exponential backoff with equal jitter. ``jitter`` is in [0, 1)."""
    # Bounding the exponent keeps the float finite for any attempt number.
    ceiling = min(cap, base * 2.0 ** min(attempt - 1, 60))
    return ceiling / 2 + ceiling / 2 * jitter


def _jitter(delivery_id: UUID, attempt: int) -> float:
    digest = hashlib.sha256(delivery_id.bytes + attempt.to_bytes(4)).digest()
    return int.from_bytes(digest[:7]) / 2**56


class Worker:
    def __init__(self, pool: Pool, settings: Settings) -> None:
        self._pool = pool
        self._settings = settings
        # No proxies from the environment and no redirects: both would bypass egress checks.
        # No connection reuse: httpx pools by address, so a TLS connection whose certificate
        # was checked for one host would be reused for another host on the same address.
        self._client = httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            timeout=settings.webhook_timeout_s,
            limits=httpx.Limits(max_keepalive_connections=0),
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def run(self, stop: asyncio.Event) -> None:
        """Work until ``stop`` is set, then finish the deliveries already started."""
        running: set[asyncio.Task[None]] = set()
        # Set when a delivery ends, because that can make the payment's next event due.
        wake = asyncio.Event()

        def finished(task: asyncio.Task[None]) -> None:
            running.discard(task)
            wake.set()

        stop_wait = asyncio.create_task(stop.wait())
        stop_wait.add_done_callback(lambda _: wake.set())
        next_purge = time.monotonic()
        log.info("worker_started")
        while not stop.is_set():
            busy = False
            wake.clear()
            try:
                if time.monotonic() >= next_purge:
                    await self._purge()
                    next_purge = time.monotonic() + _PURGE_INTERVAL_S
                await self.recover_expired_leases()
                busy = await self.dispatch() > 0
                if free := self._settings.worker_batch_size - len(running):
                    for claim in await self.claim(free):
                        task = asyncio.create_task(self._deliver_safely(claim))
                        running.add(task)
                        task.add_done_callback(finished)
                        busy = True
                if self._settings.worker_heartbeat_file is not None:
                    self._settings.worker_heartbeat_file.touch()
            except Exception as error:  # a database outage must not end the worker
                log.error("worker_cycle_failed", error=repr(error))  # noqa: TRY400
            if not busy and not stop.is_set():
                try:
                    await asyncio.wait_for(wake.wait(), self._settings.worker_poll_interval_s)
                except TimeoutError:
                    continue
        if running:
            await asyncio.gather(*running)
        stop_wait.cancel()
        log.info("worker_stopped")

    async def _purge(self) -> None:
        async with self._pool.acquire() as conn:
            removed = await idempotency.purge_expired(conn, self._settings.idempotency_ttl_hours)
        if removed:
            log.info("idempotency_keys_purged", count=removed)

    async def dispatch(self) -> int:
        return await outbox.dispatch(
            self._pool,
            batch_size=self._settings.worker_batch_size,
            max_attempts=self._settings.webhook_max_attempts,
        )

    async def recover_expired_leases(self) -> int:
        """Take back deliveries whose worker died or stalled."""
        async with self._pool.acquire() as conn, conn.transaction():
            rows = await conn.fetch(
                """UPDATE webhook_deliveries d
                      SET status = CASE WHEN attempt_count >= max_attempts
                                        THEN 'dead' ELSE 'pending' END,
                          completed_at = CASE WHEN attempt_count >= max_attempts
                                              THEN clock_timestamp() END,
                          next_attempt_at = clock_timestamp(),
                          last_error = 'worker stopped before recording a result',
                          lease_token = NULL, lease_until = NULL
                    WHERE id IN (SELECT id FROM webhook_deliveries
                                  WHERE status = 'in_flight' AND lease_until < clock_timestamp()
                                  FOR UPDATE SKIP LOCKED)
                RETURNING id, attempt_count, status"""
            )
            if rows:
                await conn.execute(
                    """UPDATE webhook_attempts SET outcome = 'abandoned'
                        WHERE outcome = 'in_flight' AND delivery_id = ANY($1::uuid[])""",
                    [row["id"] for row in rows],
                )
        for row in rows:
            log.warning(
                "lease_expired",
                delivery_id=str(row["id"]),
                attempt=row["attempt_count"],
                status=row["status"],
            )
        return len(rows)

    async def claim(self, limit: int) -> list[Claim]:
        """Lease up to ``limit`` due deliveries. No two workers can get the same one."""
        async with self._pool.acquire() as conn, conn.transaction():
            rows = await conn.fetch(
                """WITH due AS (
                       SELECT d.id
                         FROM webhook_deliveries d JOIN outbox_events e ON e.id = d.event_id
                        WHERE d.status = 'pending' AND d.next_attempt_at <= clock_timestamp()
                          -- Out-of-order events wait for a later event of the same payment.
                          AND (d.held_until IS NULL OR d.held_until <= clock_timestamp()
                               OR EXISTS (
                                   SELECT 1
                                     FROM outbox_events later
                                     JOIN webhook_deliveries sent ON sent.event_id = later.id
                                    WHERE later.payment_id = e.payment_id
                                      AND later.payment_version > e.payment_version
                                      AND sent.status = 'delivered'))
                          -- Everything else goes out in event order: wait until each earlier
                          -- event has been tried once. Later retries do not hold others up.
                          AND NOT EXISTS (
                              SELECT 1
                                FROM outbox_events earlier
                                LEFT JOIN webhook_deliveries first
                                       ON first.event_id = earlier.id AND first.in_sequence
                               WHERE earlier.payment_id = e.payment_id
                                 AND earlier.payment_version < e.payment_version
                                 AND (earlier.dispatched_at IS NULL
                                      OR (first.status = 'pending' AND first.attempt_count = 0)
                                      OR (first.status = 'in_flight' AND first.attempt_count = 1)))
                        ORDER BY d.next_attempt_at LIMIT $1 FOR UPDATE OF d SKIP LOCKED
                   ), leased AS (
                       UPDATE webhook_deliveries d
                          SET status = 'in_flight', attempt_count = attempt_count + 1,
                              lease_token = $2, lease_until = clock_timestamp() + $3::interval
                         FROM due WHERE d.id = due.id
                       RETURNING d.*
                   )
                   SELECT l.id, l.attempt_count, l.max_attempts, l.url, l.event_id,
                          e.type, e.payload, m.webhook_secret
                     FROM leased l
                     JOIN outbox_events e ON e.id = l.event_id
                     JOIN merchants m ON m.id = l.merchant_id
                    ORDER BY e.created_at, e.payment_version""",
                limit,
                token := uuid4(),
                timedelta(seconds=self._settings.worker_lease_s),
            )
            await conn.executemany(
                "INSERT INTO webhook_attempts (delivery_id, attempt) VALUES ($1, $2)",
                [(row["id"], row["attempt_count"]) for row in rows],
            )
        return [
            Claim(
                delivery_id=row["id"],
                lease_token=token,
                attempt=row["attempt_count"],
                max_attempts=row["max_attempts"],
                url=row["url"],
                event_id=row["event_id"],
                event_type=row["type"],
                payload=row["payload"],
                secret=row["webhook_secret"],
            )
            for row in rows
        ]

    async def _deliver_safely(self, claim: Claim) -> None:
        try:
            await self.deliver(claim)
        except Exception as error:  # the lease will expire and be retried
            log.error(  # noqa: TRY400
                "delivery_not_recorded", delivery_id=str(claim.delivery_id), error=repr(error)
            )

    async def deliver(self, claim: Claim) -> None:
        started = time.perf_counter()
        outcome = await self._send(claim)
        duration_ms = round((time.perf_counter() - started) * 1000)
        await self._record(claim, outcome, duration_ms)

    async def _send(self, claim: Claim) -> Outcome:
        body = claim.payload.encode()
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "ChaosPay-Webhooks/1",
            "ChaosPay-Event-Id": str(claim.event_id),
            "ChaosPay-Event-Type": claim.event_type,
            "ChaosPay-Delivery-Attempt": str(claim.attempt),
            # Signed per attempt, so a slow retry is not rejected as an old request.
            signing.HEADER: signing.sign(claim.secret, int(time.time()), body),
        }
        try:
            target = egress.check_url(claim.url, self._settings.webhook_allowed_hosts)
            # httpx timeouts are per read; this bounds the whole exchange, which must
            # end before the lease does.
            async with asyncio.timeout(self._settings.webhook_timeout_s):
                address = await egress.resolve(target)
                request = egress.build_request(self._client, target, address, body, headers)
                response = await self._client.send(request, stream=True)
                try:
                    snippet = await self._read_snippet(response)
                finally:
                    await response.aclose()
        except (WebhookUrlNotAllowedError, egress.EgressBlockedError) as error:
            return Outcome(ok=False, error=f"blocked: {error}", permanent=True)
        except TimeoutError:
            return Outcome(ok=False, error="timed out")
        except (httpx.HTTPError, OSError) as error:
            return Outcome(ok=False, error=f"{type(error).__name__}: {error}"[:_SNIPPET_BYTES])
        if response.is_success:
            return Outcome(ok=True, status=response.status_code, snippet=snippet)
        return Outcome(
            ok=False,
            status=response.status_code,
            snippet=snippet,
            error=f"receiver answered {response.status_code}",
        )

    @staticmethod
    async def _read_snippet(response: httpx.Response) -> str:
        """Read only the start of the response, however much the receiver sends."""
        data = b""
        async for chunk in response.aiter_raw(_SNIPPET_BYTES):
            data += chunk
            if len(data) >= _SNIPPET_BYTES:
                break
        # Postgres text cannot hold NUL characters.
        return data[:_SNIPPET_BYTES].decode("utf-8", "replace").replace("\x00", "\ufffd")

    async def _record(self, claim: Claim, outcome: Outcome, duration_ms: int) -> None:
        delay = 0.0
        if outcome.ok:
            status = "delivered"
        elif outcome.permanent or claim.attempt >= claim.max_attempts:
            status = "dead"
        else:
            status = "pending"
            delay = backoff_s(
                claim.attempt,
                base=self._settings.webhook_backoff_base_s,
                cap=self._settings.webhook_backoff_cap_s,
                jitter=_jitter(claim.delivery_id, claim.attempt),
            )
        async with self._pool.acquire() as conn, conn.transaction():
            # The token check means a worker that lost its lease cannot overwrite the
            # result of the worker that took over.
            still_ours = await conn.fetchval(
                """UPDATE webhook_deliveries
                      SET status = $3, last_error = $4,
                          next_attempt_at = clock_timestamp() + $5::interval,
                          completed_at = CASE WHEN $3 = 'pending' THEN NULL
                                              ELSE clock_timestamp() END,
                          lease_token = NULL, lease_until = NULL
                    WHERE id = $1 AND lease_token = $2 RETURNING true""",
                claim.delivery_id,
                claim.lease_token,
                status,
                outcome.error,
                timedelta(seconds=delay),
            )
            if still_ours:
                await conn.execute(
                    """UPDATE webhook_attempts
                          SET outcome = $3, duration_ms = $4, response_status = $5,
                              response_snippet = $6, error = $7
                        WHERE delivery_id = $1 AND attempt = $2""",
                    claim.delivery_id,
                    claim.attempt,
                    "succeeded" if outcome.ok else "failed",
                    duration_ms,
                    outcome.status,
                    outcome.snippet,
                    outcome.error,
                )
        log.info(
            "webhook_attempt",
            delivery_id=str(claim.delivery_id),
            event_id=str(claim.event_id),
            attempt=claim.attempt,
            status=status if still_ours else "lease_lost",
            response_status=outcome.status,
            error=outcome.error,
            duration_ms=duration_ms,
        )


async def run_forever(settings: Settings) -> None:
    """Run a worker until SIGINT or SIGTERM."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: loop.call_soon_threadsafe(stop.set))
    pool = await create_pool(settings)
    worker = Worker(pool, settings)
    try:
        await worker.run(stop)
    finally:
        await worker.close()
        await pool.close()
