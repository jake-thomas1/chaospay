import re
import time
from collections.abc import AsyncIterator
from uuid import uuid4

import httpx
import pytest

from chaospay import merchants, outbox, payments, suites
from chaospay.config import Settings
from chaospay.db import Pool
from chaospay.payments import Payment
from chaospay.web import session
from chaospay.web.routes import format_money
from tests.conftest import ADMIN_TOKEN


@pytest.fixture
async def browser(api_url: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(base_url=api_url, follow_redirects=True) as client:
        page = await client.post("/login", data={"token": ADMIN_TOKEN})
        assert page.status_code == 200
        assert "Test runs" in page.text
        yield client


async def _payment(pool: Pool, name: str = "shop") -> Payment:
    async with pool.acquire() as conn, conn.transaction():
        merchant = await merchants.create(conn, name=name, webhook_url="http://127.0.0.1:1/")
        payment = await payments.create(
            conn,
            merchant_id=merchant.id,
            order_reference=f"o-{uuid4().hex[:8]}",
            amount=123456,
            currency="EUR",
            payment_method="tok_success",
        )
        await payments.authorise(conn, merchant.id, payment.id)
        return await payments.capture(conn, merchant.id, payment.id)


@pytest.mark.parametrize(
    "path", ["/", "/payments", "/ledger", "/webhooks", "/runs/00000000-0000-4000-8000-000000000000"]
)
async def test_pages_need_a_session(api_url: str, path: str) -> None:
    async with httpx.AsyncClient(base_url=api_url) as anonymous:
        response = await anonymous.get(path)
        assert (response.status_code, response.headers["location"]) == (303, "/login")
        now = int(time.time())
        for cookie in ("x", f"{now + 999}.00", session.issue("another-token", now)):
            forged = await anonymous.get(path, headers={"Cookie": f"{session.COOKIE}={cookie}"})
            assert forged.status_code == 303


async def test_wrong_token_and_cookie_flags(api_url: str) -> None:
    async with httpx.AsyncClient(base_url=api_url) as client:
        wrong = await client.post("/login", data={"token": "nope"})
        assert wrong.status_code == 401
        assert "not correct" in wrong.text
        right = await client.post("/login", data={"token": ADMIN_TOKEN})
        cookie = right.headers["set-cookie"].lower()
        assert "httponly" in cookie
        assert "samesite=strict" in cookie
        assert ADMIN_TOKEN not in cookie


def test_session_expires() -> None:
    cookie = session.issue("t", now=1000)
    assert session.is_valid("t", cookie, now=1000 + session.LIFETIME_S - 1)
    assert not session.is_valid("t", cookie, now=1000 + session.LIFETIME_S)


async def test_payment_page_shows_timeline_and_ledger(
    browser: httpx.AsyncClient, pool: Pool
) -> None:
    payment = await _payment(pool)
    page = (await browser.get(f"/payments/{payment.id}")).text
    assert "1,234.56 EUR" in page
    for text in ("payment.created", "payment.authorised", "payment.captured", "gateway cash"):
        assert text in page
    listed = (await browser.get("/payments", params={"q": payment.order_reference})).text
    assert str(payment.id) in listed
    assert payment.order_reference in (await browser.get("/ledger")).text
    assert "Balanced" in (await browser.get("/")).text


async def test_replay_button_needs_its_form_token(
    browser: httpx.AsyncClient, pool: Pool, settings: Settings
) -> None:
    payment = await _payment(pool)
    await outbox.dispatch(pool, batch_size=1000, max_attempts=1)
    async with pool.acquire() as conn:
        delivery = await conn.fetchval(
            """UPDATE webhook_deliveries SET status = 'dead' WHERE event_id =
                   (SELECT id FROM outbox_events WHERE payment_id = $1 AND payment_version = 3)
               RETURNING id""",
            payment.id,
        )
    refused = await browser.post(f"/webhooks/{delivery}/replay")
    assert refused.status_code == 403
    assert "expired" in refused.text
    page = (await browser.get("/webhooks", params={"status": "dead"})).text
    found = re.search(r'name="csrf" value="([0-9a-f]+)"', page)
    assert found is not None
    done = await browser.post(f"/webhooks/{delivery}/replay", data={"csrf": found.group(1)})
    assert done.url.path == f"/payments/{payment.id}"
    assert "replay" in done.text


async def test_run_report_and_html_escaping(browser: httpx.AsyncClient, pool: Pool) -> None:
    payment = await _payment(pool, name="<script>alert(1)</script>")
    finding = {
        "order_reference": "<img src=x>",
        "problem": "double_charge",
        "explanation": "the customer was charged 2 times",
        "payment_ids": [str(payment.id)],
    }
    report = {"orders": 1, "faults": {"late_webhook": 2}, "findings": [finding], "duration_s": 1.5}
    async with pool.acquire() as conn, conn.transaction():
        suite = await suites.create(conn, shop_name="<b>shop</b>", seed=9)
        await suites.add_result(
            conn,
            suite,
            scenario="late_webhooks",
            merchant_id=payment.merchant_id,
            verdict="failed",
            report=report,
        )
        await suites.finish(conn, suite, "failed")
    page = (await browser.get(f"/runs/{suite}")).text
    assert "double charge" in page
    assert "2 × late webhook" in page
    assert str(payment.id) in page
    for raw in ("<b>shop", "<img src=x", "<script>alert"):
        assert raw not in page
        assert raw not in (await browser.get("/payments")).text
        assert raw not in (await browser.get("/")).text


async def test_unknown_pages_and_security_headers(browser: httpx.AsyncClient) -> None:
    for path in (f"/payments/{uuid4()}", "/payments/not-an-id", "/nowhere"):
        missing = await browser.get(path)
        assert missing.status_code == 404
        assert "<h1>Not found</h1>" in missing.text
    for path in ("/v1/nowhere", "/static/nowhere.css"):
        missing = await browser.get(path)
        assert missing.json()["error"]["code"] == "not_found"
    headers = (await browser.get("/")).headers
    assert "default-src 'none'" in headers["content-security-policy"]
    assert headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize(
    ("amount", "currency", "text"),
    [
        (5, "EUR", "0.05 EUR"),
        (-123456, "USD", "-1,234.56 USD"),
        (1500, "JPY", "1,500 JPY"),
        (1234, "KWD", "1.234 KWD"),
        (10**17 + 1, "EUR", "1,000,000,000,000,000.01 EUR"),
    ],
)
def test_money_formatting(amount: int, currency: str, text: str) -> None:
    assert format_money(amount, currency) == text
