"""The headline claim: the buggy shop is caught, the correct one passes, books balance."""

import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from chaospay.chaos import SCENARIOS
from chaospay.config import Settings
from chaospay.runner.suite import FORGED, Options, run_suite
from tests.conftest import ADMIN_TOKEN
from tests.servers import free_port, serve

FAULTY = [name for name in (*SCENARIOS, FORGED) if name != "happy_path"]


@pytest.fixture
def worker_process(settings: Settings) -> Iterator[None]:
    env = {
        **os.environ,
        "CHAOSPAY_DATABASE_URL": settings.database_url.get_secret_value(),
        "CHAOSPAY_ADMIN_TOKEN": ADMIN_TOKEN,
        "CHAOSPAY_WEBHOOK_ALLOWED_HOSTS": "127.0.0.1",
        "CHAOSPAY_WORKER_POLL_INTERVAL_S": "0.05",
    }
    command = [sys.executable, "-m", "chaospay.cli", "worker"]
    process = subprocess.Popen(command, env=env, stderr=subprocess.PIPE)
    assert process.stderr is not None
    # Orders expire after a few seconds, so none may be placed before the worker is up.
    for line in process.stderr:
        if b"worker_started" in line:
            break
    # Keep reading, or the worker would block once the pipe is full.
    drain = threading.Thread(target=process.stderr.read, daemon=True)
    drain.start()
    yield
    process.kill()
    process.wait()
    drain.join()
    process.stderr.close()


def _run(
    api_url: str,
    kind: str,
    tmp_path: Path,
    scenarios: list[str],
    monkeypatch: pytest.MonkeyPatch,
    *extra: str,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    monkeypatch.setenv("SHOP_GATEWAY_URL", api_url)
    from shops import buggy, common, correct  # noqa: PLC0415  # reads the variable set above

    app = common.create_app(buggy.BuggyShop if kind == "buggy" else correct.CorrectShop)
    report, junit = tmp_path / "report.json", tmp_path / "junit.xml"
    with serve(app, free_port()) as shop_url:
        command = [
            *(sys.executable, "-m", "chaospay.cli", "test", "--gateway-url", api_url),
            *("--shop-url", shop_url, "--name", kind, "--seed", "7"),
            *("--json", str(report), "--junit", str(junit)),
            *(part for name in scenarios for part in ("--scenario", name)),
            *extra,
        ]
        env = {**os.environ, "CHAOSPAY_ADMIN_TOKEN": ADMIN_TOKEN}
        finished = subprocess.run(
            command, env=env, capture_output=True, text=True, timeout=180, check=False
        )
    assert report.exists(), finished.stdout + finished.stderr
    assert ET.parse(junit).getroot().get("tests") == str(len(scenarios))  # noqa: S314
    loaded: dict[str, Any] = json.loads(report.read_text())
    return finished, loaded


@pytest.mark.usefixtures("worker_process")
@pytest.mark.parametrize("scenario", FAULTY)
def test_buggy_shop_fails(
    api_url: str, tmp_path: Path, scenario: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    finished, report = _run(api_url, "buggy", tmp_path, [scenario], monkeypatch)
    [result] = report["results"]
    assert finished.returncode == 1, finished.stdout + finished.stderr
    assert result["findings"]
    assert result["ledger_balanced"] is True


@pytest.mark.usefixtures("worker_process")
@pytest.mark.parametrize("scenario", [*SCENARIOS, FORGED])
def test_correct_shop_passes(
    api_url: str, tmp_path: Path, scenario: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    finished, report = _run(api_url, "correct", tmp_path, [scenario], monkeypatch)
    [result] = report["results"]
    assert finished.returncode == 0, finished.stdout + finished.stderr
    assert result["ledger_balanced"] is True
    if scenario not in {"happy_path", FORGED}:
        assert sum(result["faults"].values()) > 0


@pytest.mark.usefixtures("worker_process")
def test_buggy_shop_looks_fine_when_nothing_goes_wrong(
    api_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # This shop breaks when things are slow, which is the point of the other scenarios. Here
    # nothing should be slow, so do not let a busy test machine count as a fault.
    patient = ("--request-timeout-ms", "30000", "--order-timeout-ms", "60000")
    finished, _ = _run(api_url, "buggy", tmp_path, ["happy_path"], monkeypatch, *patient)
    assert finished.returncode == 0, finished.stdout + finished.stderr


@pytest.mark.parametrize(
    ("scenario", "option"),
    [("timeout_after_success", "--request-timeout-ms"), ("late_webhooks", "--order-timeout-ms")],
)
def test_timeouts_that_would_hide_the_fault_are_refused(scenario: str, option: str) -> None:
    command = [
        *(sys.executable, "-m", "chaospay.cli", "test", "--shop-url", "http://127.0.0.1:1"),
        *("--scenario", scenario, option, "9000"),
    ]
    env = {**os.environ, "CHAOSPAY_ADMIN_TOKEN": ADMIN_TOKEN}
    finished = subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=60, check=False
    )
    assert finished.returncode == 2
    assert "below" in finished.stderr


def test_unreachable_shop_is_an_error_not_a_verdict(api_url: str) -> None:
    command = [
        *(sys.executable, "-m", "chaospay.cli", "test", "--gateway-url", api_url),
        *("--shop-url", f"http://127.0.0.1:{free_port()}", "--scenario", "happy_path"),
    ]
    env = {**os.environ, "CHAOSPAY_ADMIN_TOKEN": ADMIN_TOKEN}
    finished = subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=60, check=False
    )
    assert finished.returncode == 2, finished.stdout + finished.stderr


def _bad_shop(orders: Any = None, checkout_status: int = 202, body: str = "") -> Starlette:
    """A shop that breaks the contract instead of losing money."""

    async def configure(_: Request) -> Response:
        return Response(status_code=204)

    async def checkout(_: Request) -> Response:
        return Response(body, status_code=checkout_status)

    async def list_orders(_: Request) -> Response:
        return orders if isinstance(orders, Response) else JSONResponse(orders)

    async def ignore(_: Request) -> Response:
        return Response("ok")

    return Starlette(
        routes=[
            Route("/chaospay/configure", configure, methods=["POST"]),
            Route("/checkout", checkout, methods=["POST"]),
            Route("/orders", list_orders),
            Route("/{path:path}", ignore, methods=["POST"]),
        ]
    )


@pytest.mark.parametrize(
    "shop",
    [
        _bad_shop(checkout_status=500, body="\x1b[31mboom\x00\x1b[0m"),
        _bad_shop(orders=Response("<html>not json</html>")),
        _bad_shop(orders={}),
        _bad_shop(orders=[]),
        _bad_shop(orders={"orders": ["order-001"]}),
        _bad_shop(orders={"orders": [{"order_reference": "order-001"}]}),
        _bad_shop(orders={"orders": [{"order_reference": "order-001", "amount_paid": "lots"}]}),
    ],
    ids=["checkout-500", "not-json", "no-orders", "a-list", "not-objects", "no-amount", "text"],
)
def test_a_shop_that_breaks_the_contract_is_an_error_not_a_verdict(
    api_url: str, tmp_path: Path, shop: Starlette
) -> None:
    junit = tmp_path / "junit.xml"
    with serve(shop) as shop_url:
        command = [
            *(sys.executable, "-m", "chaospay.cli", "test", "--gateway-url", api_url),
            *("--shop-url", shop_url, "--scenario", "happy_path", "--junit", str(junit)),
        ]
        env = {**os.environ, "CHAOSPAY_ADMIN_TOKEN": ADMIN_TOKEN}
        finished = subprocess.run(
            command, env=env, capture_output=True, text=True, timeout=60, check=False
        )
    assert finished.returncode == 2, finished.stdout + finished.stderr
    assert "Traceback" not in finished.stderr
    assert "ERROR  happy_path" in finished.stdout
    assert ET.parse(junit).getroot().get("errors") == "1"  # noqa: S314


def _options(api_url: str, shop_url: str, **changes: Any) -> Options:
    return Options(
        gateway_url=api_url,
        admin_token=ADMIN_TOKEN,
        shop_url=shop_url,
        webhook_base_url=shop_url,
        shop_name="s",
        **changes,
    )


async def test_running_out_of_time_says_what_it_was_waiting_for(
    api_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SHOP_GATEWAY_URL", api_url)
    from shops import common, correct  # noqa: PLC0415  # reads the variable set above

    # No worker is running, so the webhooks stay undelivered.
    with serve(common.create_app(correct.CorrectShop)) as shop_url:
        options = _options(api_url, shop_url, orders=1, deadline_s=8, request_timeout_ms=20_000)
        suite = await run_suite(options, ("happy_path",))
    assert suite.exit_code == 2
    assert "waiting for the shop to accept its webhooks" in str(suite.results[0].error)


_UNPAID = {"amount": 1, "currency": "EUR", "amount_paid": 0, "amount_refunded": 0}


@pytest.mark.parametrize("known", [[], [{"order_reference": "order-001", **_UNPAID}]])
async def test_a_shop_that_never_collects_money_does_not_pass(
    api_url: str, known: list[dict[str, Any]]
) -> None:
    # Its books agree with the ledger, but only because both are empty.
    with serve(_bad_shop(orders={"orders": known})) as shop_url:
        options = _options(api_url, shop_url, orders=1, settle_s=0.1)
        suite = await run_suite(options, ("happy_path",))
    assert suite.exit_code == 2
    assert "no money was collected" in str(suite.results[0].error)


@pytest.mark.parametrize("url", ["http://[bad", "not-a-url", "http://127.0.0.1:99999"])
def test_a_bad_shop_url_is_an_error_not_a_verdict(api_url: str, url: str) -> None:
    command = [
        *(sys.executable, "-m", "chaospay.cli", "test", "--gateway-url", api_url),
        *("--shop-url", url, "--scenario", "happy_path"),
    ]
    env = {**os.environ, "CHAOSPAY_ADMIN_TOKEN": ADMIN_TOKEN}
    finished = subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=60, check=False
    )
    assert finished.returncode == 2, finished.stdout + finished.stderr
    assert "Traceback" not in finished.stderr
    assert "error" in (finished.stdout + finished.stderr).lower()
