"""Run scenarios against a shop and decide whether it kept its books straight.

The runner talks only HTTP, to the gateway's admin API and to the shop, so it
works the same from a laptop, a container or a CI job.
"""

import asyncio
import json
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx

from chaospay import signing
from chaospay.chaos import API_FAULTS, SCENARIOS, WEBHOOK_FAULTS, Profile, roll

type Verdict = Literal["passed", "failed", "error"]

FORGED = "forged_webhooks"
ALL_SCENARIOS = (*SCENARIOS, FORGED)
WEBHOOK_PATH = "/webhooks/chaospay"


class RunnerError(Exception):
    """The scenario could not be judged. This says nothing about the shop's logic."""


@dataclass(frozen=True)
class Options:
    gateway_url: str
    admin_token: str
    shop_url: str
    # The shop's address as the ChaosPay worker sees it, e.g. inside a Docker network.
    webhook_base_url: str
    shop_name: str
    seed: int = 1
    orders: int = 10
    concurrency: int = 5
    request_timeout_ms: int = 1000
    # Must be shorter than the 'late' webhook delay, and long enough for a slow CI machine.
    order_timeout_ms: int = 2500
    # How long a shop may keep disagreeing with the ledger after the last webhook.
    settle_s: float = 5.0
    deadline_s: float = 60.0


@dataclass
class ScenarioResult:
    scenario: str
    verdict: Verdict
    merchant_id: str | None
    orders: int = 0
    faults: dict[str, int] = field(default_factory=dict)
    findings: list[dict[str, Any]] = field(default_factory=list)
    ledger_balanced: bool | None = None
    error: str | None = None
    duration_s: float = 0.0


@dataclass
class SuiteResult:
    id: str
    shop_name: str
    seed: int
    results: list[ScenarioResult]

    @property
    def verdict(self) -> Verdict:
        verdicts = {result.verdict for result in self.results}
        if "failed" in verdicts:
            return "failed"
        return "error" if "error" in verdicts or not verdicts else "passed"

    @property
    def exit_code(self) -> int:
        return {"passed": 0, "failed": 1, "error": 2}[self.verdict]


async def run_suite(
    options: Options,
    scenarios: tuple[str, ...] = ALL_SCENARIOS,
    on_result: Callable[[ScenarioResult], None] = lambda _: None,
) -> SuiteResult:
    headers = {"Authorization": f"Bearer {options.admin_token}"}
    for url in (options.gateway_url, options.shop_url):
        _check_url(url)
    for scenario in scenarios:
        _check_timeouts(options, scenario)
    async with (
        httpx.AsyncClient(base_url=options.gateway_url, headers=headers, timeout=30) as admin,
        httpx.AsyncClient(base_url=options.shop_url, timeout=60) as shop,
    ):
        body = {"shop_name": options.shop_name, "seed": options.seed}
        suite = SuiteResult(
            id=(await _call(admin, "POST", "/admin/suites", json=body))["id"],
            shop_name=options.shop_name,
            seed=options.seed,
            results=[],
        )
        for scenario in scenarios:
            result = await _Scenario(options, scenario, admin, shop).run()
            suite.results.append(result)
            on_result(result)
            if result.merchant_id is not None:
                await _call(
                    admin,
                    "POST",
                    f"/admin/suites/{suite.id}/results",
                    json={
                        "scenario": scenario,
                        "merchant_id": result.merchant_id,
                        "verdict": result.verdict,
                        "report": vars(result),
                    },
                )
        await _call(
            admin, "POST", f"/admin/suites/{suite.id}/finish", json={"status": suite.verdict}
        )
    return suite


def _check_url(url: str) -> None:
    """Catch typing mistakes here; a bad port, for one, fails differently on each system."""
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL as error:
        raise RunnerError(f"{url!r} is not a valid URL: {error}") from error
    port_is_valid = parsed.port is None or 1 <= parsed.port <= 65535
    if parsed.scheme not in {"http", "https"} or not parsed.host or not port_is_valid:
        raise RunnerError(f"{url!r} is not a valid URL; it should look like http://my-shop:3000")


def _check_timeouts(options: Options, scenario: str) -> None:
    """Refuse timeouts so long that a fault would go unnoticed and prove nothing."""
    profile = SCENARIOS.get(scenario, Profile())
    if profile.timeout_after_success and options.request_timeout_ms >= profile.hang_ms:
        raise RunnerError(f"{scenario} needs a request timeout below {profile.hang_ms} ms")
    if profile.late_webhook and options.order_timeout_ms >= profile.late_ms:
        raise RunnerError(f"{scenario} needs an order timeout below {profile.late_ms} ms")


async def _call(client: httpx.AsyncClient, method: str, path: str, **kwargs: Any) -> Any:
    """Send a request that must work, and return its JSON body if it has one."""
    try:
        response = await client.request(method, path, **kwargs)
    except httpx.TransportError as error:
        raise RunnerError(f"{method} {client.base_url}{path}: {error!r}") from error
    where = f"{method} {client.base_url}{path}"
    if not response.is_success:
        # Shown in terminals and written to XML, neither of which should get control characters.
        text = "".join(c if c.isprintable() else " " for c in response.text[:300])
        raise RunnerError(f"{where} answered {response.status_code}: {text}")
    try:
        return response.json() if response.content else None
    except ValueError as error:
        raise RunnerError(f"{where} did not answer with JSON") from error


class _Scenario:
    def __init__(
        self, options: Options, name: str, admin: httpx.AsyncClient, shop: httpx.AsyncClient
    ) -> None:
        self.options = options
        self.name = name
        self.admin = admin
        self.shop = shop
        self.merchant: dict[str, Any] = {}
        self.charges = 0
        self.stage = "starting"  # says what was going on if time runs out

    async def run(self) -> ScenarioResult:
        started = time.monotonic()
        result = ScenarioResult(self.name, "error", None)
        try:
            async with asyncio.timeout(self.options.deadline_s):
                await self._run(result)
        except RunnerError as error:
            result.error = str(error)
        except TimeoutError:
            result.error = f"did not finish within {self.options.deadline_s:g} s while {self.stage}"
        if result.error is not None:
            result.verdict = "error"
        result.duration_s = round(time.monotonic() - started, 2)
        return result

    async def _run(self, result: ScenarioResult) -> None:
        self.merchant = await _call(
            self.admin,
            "POST",
            "/admin/merchants",
            json={
                "name": f"{self.options.shop_name} / {self.name}",
                "webhook_url": self.options.webhook_base_url.rstrip("/") + WEBHOOK_PATH,
                "scenario": "happy_path" if self.name == FORGED else self.name,
                "seed": self.options.seed,
            },
        )
        result.merchant_id = self.merchant["id"]
        await _call(
            self.shop,
            "POST",
            "/chaospay/configure",
            json={
                "api_key": self.merchant["api_key"],
                "webhook_secret": self.merchant["webhook_secret"],
                "request_timeout_ms": self.options.request_timeout_ms,
                "order_timeout_ms": self.options.order_timeout_ms,
            },
        )
        self.stage = "placing orders"
        await self._place_orders()
        result.orders = self.options.orders
        await self._wait_for_webhooks()
        if self.name == FORGED:
            result.orders += await self._forge_payments()
        self.stage = "comparing the shop with the ledger"
        result.findings = await self._reconcile_until_settled()
        result.faults = await self._count_faults()
        ledger = await _call(
            self.admin, "GET", "/admin/ledger/check", params={"merchant_id": result.merchant_id}
        )
        result.ledger_balanced = ledger["ok"]
        if not ledger["ok"]:
            raise RunnerError("the ChaosPay ledger does not balance; this is a gateway bug")
        if not self.charges and not result.findings:
            raise RunnerError("no money was collected; check that the shop uses this gateway")
        if result.findings:
            result.verdict = "failed"
        elif self._expects_faults() and not result.faults:
            raise RunnerError("this seed injected no faults; use more orders or another seed")
        else:
            result.verdict = "passed"

    def _expects_faults(self) -> bool:
        profile = SCENARIOS.get(self.name)
        return profile is not None and any(
            profile.rate(fault) for fault in (*API_FAULTS, *WEBHOOK_FAULTS)
        )

    async def _place_orders(self) -> None:
        limit = asyncio.Semaphore(self.options.concurrency)

        async def one(number: int) -> None:
            async with limit:
                reference = f"order-{number:03d}"
                amount = 500 + int(roll(self.options.seed, "amount", number) * 20_000)
                await self._checkout(reference, amount)
                if number % 3 == 0:
                    await self._refund(reference, amount // 3)
                elif number % 4 == 1:
                    await self._refund(reference, amount)

        try:
            async with asyncio.TaskGroup() as tasks:
                for number in range(1, self.options.orders + 1):
                    tasks.create_task(one(number))
        except* RunnerError as group:
            problem = group.exceptions[0]  # one reason is enough to stop
        else:
            return
        raise problem

    async def _checkout(self, reference: str, amount: int, method: str = "tok_success") -> None:
        body = {
            "order_reference": reference,
            "amount": amount,
            "currency": "EUR",
            "payment_method": method,
        }
        await _call(self.shop, "POST", "/checkout", json=body)

    async def _refund(self, reference: str, amount: int) -> None:
        # Refund only once the shop itself shows the order as paid, as a person would.
        # A shop that never notices the payment is judged on that, not on the refund.
        give_up = time.monotonic() + self.options.settle_s
        while not any(
            o["order_reference"] == reference and o["amount_paid"] > 0 for o in await self._orders()
        ):
            if time.monotonic() > give_up:
                return
            await asyncio.sleep(0.1)
        body = {"order_reference": reference, "amount": amount}
        try:
            await self.shop.post("/refund", json=body)
        except httpx.TransportError as error:
            raise RunnerError(f"POST /refund: {error!r}") from error

    async def _orders(self) -> list[dict[str, Any]]:
        answer = await _call(self.shop, "GET", "/orders")
        orders = answer.get("orders") if isinstance(answer, dict) else None
        if not isinstance(orders, list):
            raise RunnerError("GET /orders must return a list under 'orders'")
        for order in orders:
            if not (
                isinstance(order, dict)
                and isinstance(order.get("order_reference"), str)
                and type(order.get("amount_paid")) is int
            ):
                raise RunnerError(
                    "GET /orders: each order needs a text order_reference and a whole-number"
                    " amount_paid"
                )
        return orders

    async def _forge_payments(self) -> int:
        """Claim that two declined orders were paid: one badly signed claim, one stale one.

        Returns the number of extra orders placed.
        """
        forgeries = (("order-forged", False), ("order-stale", True))
        for reference, _ in forgeries:
            await self._checkout(reference, 5000, "tok_declined")
        # Otherwise the genuine 'declined' event could arrive last and hide the forgery.
        await self._wait_for_webhooks()
        for reference, stale in forgeries:
            now = int(time.time())
            payment = {
                "id": "00000000-0000-4000-8000-000000000000",
                "order_reference": reference,
                "amount": 5000,
                "currency": "EUR",
                "payment_method": "tok_success",
                "status": "captured",
                "captured_amount": 5000,
                "refunded_amount": 0,
                "version": 99,
            }
            event = {
                "id": f"forged-{reference}",
                "type": "payment.captured",
                "data": {"payment": payment},
            }
            body = json.dumps(event).encode()
            secret = self.merchant["webhook_secret"] if stale else "not-the-secret"
            header = signing.sign(secret, now - 3600 if stale else now, body)
            headers = {"Content-Type": "application/json", signing.HEADER: header}
            try:
                # Any answer is acceptable here; only the shop's books are judged.
                await self.shop.post(WEBHOOK_PATH, content=body, headers=headers)
            except httpx.TransportError as error:
                raise RunnerError(f"POST {WEBHOOK_PATH}: {error!r}") from error
        return len(forgeries)

    async def _wait_for_webhooks(self) -> None:
        self.stage = "waiting for the shop to accept its webhooks"
        params = {"merchant_id": self.merchant["id"]}
        while True:
            summary = await _call(self.admin, "GET", "/admin/webhooks/summary", params=params)
            if summary["undispatched"] == 0 and summary["open"] == 0:
                return
            await asyncio.sleep(0.1)

    async def _reconcile_until_settled(self) -> list[dict[str, Any]]:
        """Give the shop time to notice and repair problems by itself."""
        headers = {"Authorization": f"Bearer {self.merchant['api_key']}"}
        give_up = time.monotonic() + self.options.settle_s
        fields = ("order_reference", "amount", "currency", "amount_paid", "amount_refunded")
        while True:
            orders = [{name: order.get(name) for name in fields} for order in await self._orders()]
            report = await _call(
                self.admin, "POST", "/v1/reconcile", json={"orders": orders}, headers=headers
            )
            findings: list[dict[str, Any]] = report["findings"]
            self.charges = report["charges_checked"]
            if not findings or time.monotonic() > give_up:
                return findings
            await asyncio.sleep(0.2)

    async def _count_faults(self) -> dict[str, int]:
        params = {"merchant_id": self.merchant["id"]}
        log = await _call(self.admin, "GET", "/admin/chaos/log", params=params)
        return dict(sorted(Counter(row["fault"] for row in log["data"]).items()))
