"""``chaospay loadtest``: measure API latency under a fixed number of concurrent clients.

Each client pays for one order after another: create, authorise, capture, then repeat the
capture with the same key. It is a closed loop: a client sends its next request only after
the last one is answered. The figures therefore describe latency at a given concurrency,
not at a given arrival rate.

``GET /healthz`` is measured first. It does no database work, so it shows how much of each
figure is the cost of the HTTP server and of this load generator.
"""

import asyncio
import math
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

import httpx

HEALTH = "healthz (baseline)"
OPERATIONS = ("create", "authorise", "capture", "replay")


class LoadTestError(Exception):
    """The load test could not run at all."""


@dataclass(frozen=True)
class LoadOptions:
    gateway_url: str
    admin_token: str
    concurrency: int = 8
    duration_s: float = 10.0
    warmup_s: float = 2.0


@dataclass(frozen=True)
class Latency:
    operation: str
    requests: int
    per_second: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float


@dataclass
class LoadResult:
    concurrency: int
    duration_s: float
    latencies: list[Latency]
    payment_requests_per_second: float
    # Every kind of failure, over the whole run including the warm-up.
    errors: dict[str, int]
    payments_captured: int
    ledger_ok: bool

    @property
    def ok(self) -> bool:
        return not self.errors and self.ledger_ok and self.payments_captured > 0


@dataclass
class _Recorder:
    """Keeps samples for requests that start inside the measurement window."""

    begins: float
    ends: float
    samples: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))
    errors: Counter[str] = field(default_factory=Counter)

    def add(self, operation: str, started: float, finished: float) -> None:
        if self.begins <= started < self.ends:
            self.samples[operation].append((finished - started) * 1000)


def percentile(ordered: list[float], percent: float) -> float:
    """Nearest-rank percentile of an ascending list: always a value that really occurred."""
    if not ordered:
        raise ValueError("no samples")
    return ordered[max(math.ceil(percent / 100 * len(ordered)), 1) - 1]


def summarise(operation: str, samples: list[float], duration_s: float) -> Latency:
    ordered = sorted(samples)
    return Latency(
        operation=operation,
        requests=len(ordered),
        per_second=round(len(ordered) / duration_s, 1),
        p50_ms=round(percentile(ordered, 50), 2),
        p95_ms=round(percentile(ordered, 95), 2),
        p99_ms=round(percentile(ordered, 99), 2),
        max_ms=round(ordered[-1], 2),
    )


async def run(options: LoadOptions) -> LoadResult:
    limits = httpx.Limits(
        max_connections=options.concurrency, max_keepalive_connections=options.concurrency
    )
    async with httpx.AsyncClient(
        base_url=options.gateway_url, timeout=30, limits=limits, trust_env=False
    ) as client:
        admin = {"Authorization": f"Bearer {options.admin_token}"}
        try:
            created = await client.post(
                "/admin/merchants", json={"name": "load test"}, headers=admin
            )
        except httpx.TransportError as error:
            raise LoadTestError(f"cannot reach {options.gateway_url}: {error!r}") from error
        if created.status_code != 201:
            raise LoadTestError(f"creating a merchant answered {created.status_code}")
        merchant = created.json()

        baseline = await _baseline(client, options)
        recorder, captured = await _payments(client, options, merchant["api_key"])

        check = await client.get(
            "/admin/ledger/check", params={"merchant_id": merchant["id"]}, headers=admin
        )
        ledger_ok = check.is_success and check.json()["ok"] is True
        if ledger_ok and not recorder.errors:
            # Each captured payment posts exactly twice; its replay must not post at all.
            ledger_ok = check.json()["transactions"] == 2 * captured

    empty = [name for name in OPERATIONS if not recorder.samples[name]]
    if empty:
        raise LoadTestError(
            f"no successful {', '.join(empty)} requests to measure; errors: {dict(recorder.errors)}"
        )
    latencies = [summarise(HEALTH, baseline, _baseline_seconds(options))] + [
        summarise(name, recorder.samples[name], options.duration_s) for name in OPERATIONS
    ]
    return LoadResult(
        concurrency=options.concurrency,
        duration_s=options.duration_s,
        latencies=latencies,
        payment_requests_per_second=round(
            sum(len(recorder.samples[name]) for name in OPERATIONS) / options.duration_s, 1
        ),
        errors=dict(recorder.errors),
        payments_captured=captured,
        ledger_ok=ledger_ok,
    )


def _baseline_seconds(options: LoadOptions) -> float:
    return min(2.0, options.duration_s)


async def _baseline(client: httpx.AsyncClient, options: LoadOptions) -> list[float]:
    begins = time.perf_counter() + min(0.5, options.warmup_s)
    recorder = _Recorder(begins, begins + _baseline_seconds(options))

    async def loop() -> None:
        while (started := time.perf_counter()) < recorder.ends:
            response = await client.get("/healthz")
            finished = time.perf_counter()
            if response.status_code != 200:
                raise LoadTestError(f"/healthz answered {response.status_code}")
            recorder.add(HEALTH, started, finished)

    try:
        await asyncio.gather(*(loop() for _ in range(options.concurrency)))
    except httpx.TransportError as error:
        raise LoadTestError(f"/healthz failed: {error!r}") from error
    return recorder.samples[HEALTH]


async def _payments(
    client: httpx.AsyncClient, options: LoadOptions, api_key: str
) -> tuple[_Recorder, int]:
    begins = time.perf_counter() + options.warmup_s
    recorder = _Recorder(begins, begins + options.duration_s)
    auth = {"Authorization": f"Bearer {api_key}"}
    captured = 0

    async def send(operation: str, path: str, key: str, body: Any = None) -> dict[str, Any] | None:
        headers = {**auth, "Idempotency-Key": key}
        started = time.perf_counter()
        try:
            response = await client.post(path, json=body, headers=headers)
        except httpx.TransportError as error:
            recorder.errors[f"{operation}: {type(error).__name__}"] += 1
            return None
        finished = time.perf_counter()
        if not response.is_success:
            recorder.errors[f"{operation}: HTTP {response.status_code}"] += 1
            return None
        if (operation == "replay") != ("idempotent-replayed" in response.headers):
            recorder.errors[f"{operation}: wrong replay marker"] += 1
        recorder.add(operation, started, finished)
        result: dict[str, Any] = response.json()
        return result

    async def client_loop() -> None:
        nonlocal captured
        while time.perf_counter() < recorder.ends:
            order = uuid4().hex
            body = {
                "order_reference": f"load-{order}",
                "amount": 1000,
                "currency": "EUR",
                "payment_method": "tok_success",
            }
            payment = await send("create", "/v1/payments", f"{order}:create", body)
            if payment is None:
                continue
            path = f"/v1/payments/{payment['id']}"
            if await send("authorise", f"{path}/authorise", f"{order}:authorise") is None:
                continue
            if await send("capture", f"{path}/capture", f"{order}:capture") is None:
                continue
            captured += 1
            await send("replay", f"{path}/capture", f"{order}:capture")

    await asyncio.gather(*(client_loop() for _ in range(options.concurrency)))
    return recorder, captured


def to_text(result: LoadResult) -> str:
    lines = [
        f"{result.concurrency} concurrent client(s), {result.duration_s:g} s measured",
        f"{'operation':<20}{'requests':>10}{'req/s':>10}"
        f"{'p50 ms':>10}{'p95 ms':>10}{'p99 ms':>10}{'max ms':>10}",
    ]
    lines += [
        f"{row.operation:<20}{row.requests:>10}{row.per_second:>10}"
        f"{row.p50_ms:>10}{row.p95_ms:>10}{row.p99_ms:>10}{row.max_ms:>10}"
        for row in result.latencies
    ]
    errors = ", ".join(f"{name} x{count}" for name, count in sorted(result.errors.items()))
    lines.append(
        f"{result.payment_requests_per_second} payment requests/s, "
        f"{result.payments_captured} payments captured, errors: {errors or 'none'}, "
        f"ledger {'balanced' if result.ledger_ok else 'BROKEN'}"
    )
    return "\n".join(lines)
