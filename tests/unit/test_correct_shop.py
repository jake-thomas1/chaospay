"""The model answer has to survive a crash between two steps of its webhook handler."""

import json
import sqlite3
import time
from typing import Any

import pytest

from chaospay import signing
from shops.common import Checkout, Credentials, Gateway, GatewayUnavailableError
from shops.correct import CorrectShop

SECRET = "whsec_test"


def test_failed_update_does_not_mark_the_event_as_seen(monkeypatch: pytest.MonkeyPatch) -> None:
    credentials = Credentials(api_key="k", webhook_secret=SECRET)
    shop = CorrectShop(Gateway("http://127.0.0.1:1", credentials), credentials)

    def offline(*_: Any, **__: Any) -> dict[str, Any]:
        raise GatewayUnavailableError

    monkeypatch.setattr(shop, "_post_with_retries", offline)
    shop.checkout(Checkout(order_reference="o-1", amount=100, currency="EUR"))

    payment = {
        "id": "p",
        "order_reference": "o-1",
        "version": 3,
        "captured_amount": 100,
        "refunded_amount": 0,
    }
    body = json.dumps({"id": "evt", "data": {"payment": payment}}).encode()
    headers = {"chaospay-signature": signing.sign(SECRET, int(time.time()), body)}

    def crash(*_: Any) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as broken:
        broken.setattr(CorrectShop, "_update_order", staticmethod(crash))
        with pytest.raises(sqlite3.OperationalError):
            shop.handle_webhook(headers, body)
    assert shop.orders()[0]["amount_paid"] == 0

    shop.handle_webhook(headers, body)  # the gateway's retry
    assert shop.orders()[0]["amount_paid"] == 100
    shop.close()
