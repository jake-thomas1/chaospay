"""Parts that both sample shops share: storage, HTTP routes and the gateway client.

The interesting differences live in ``buggy.py`` and ``correct.py``. The routes
are the contract that ``chaospay test`` expects from any shop:

    POST /chaospay/configure   start clean with new credentials (test-only hook)
    POST /checkout             take an order and pay for it
    POST /refund               give some money back
    GET  /orders               what the shop believes about every order
    POST /webhooks/chaospay    receive events
"""

import os
import sqlite3
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool


class Credentials(BaseModel):
    api_key: str
    webhook_secret: str
    request_timeout_ms: int = 1000
    order_timeout_ms: int = 2500


class Checkout(BaseModel):
    order_reference: str
    amount: int
    currency: str
    payment_method: str = "tok_success"


class Refund(BaseModel):
    order_reference: str
    amount: int


class GatewayUnavailableError(Exception):
    """A timeout, a dropped connection or a 5xx: we cannot know whether it worked."""


class GatewayRefusedError(Exception):
    """A 4xx: the gateway understood the request and said no."""


class Gateway:
    """A minimal ChaosPay client that makes no decisions about retries."""

    def __init__(self, base_url: str, credentials: Credentials) -> None:
        self._client = httpx.Client(
            base_url=base_url,
            headers={"Authorization": f"Bearer {credentials.api_key}"},
            timeout=credentials.request_timeout_ms / 1000,
        )

    def post(self, path: str, key: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._send("POST", path, json=body or {}, headers={"Idempotency-Key": key})

    def get(self, path: str, **params: str) -> dict[str, Any]:
        return self._send("GET", path, params=params)

    def _send(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            response = self._client.request(method, path, **kwargs)
        except httpx.TransportError as error:
            raise GatewayUnavailableError(str(error)) from error
        if response.is_server_error:
            raise GatewayUnavailableError(f"HTTP {response.status_code}")
        if response.is_client_error:
            raise GatewayRefusedError(response.text)
        result: dict[str, Any] = response.json()
        return result

    def close(self) -> None:
        self._client.close()


class Database:
    """SQLite behind one lock, so each ``with`` block is an exclusive transaction."""

    def __init__(self, schema: str) -> None:
        self._connection = sqlite3.connect(":memory:", check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.executescript(schema)
        self._lock = threading.Lock()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock, self._connection:
            yield self._connection

    def close(self) -> None:
        with self._lock:
            self._connection.close()


class Shop(ABC):
    schema: str

    def __init__(self, gateway: Gateway, credentials: Credentials) -> None:
        self.gateway = gateway
        self.webhook_secret = credentials.webhook_secret
        self.order_timeout_s = credentials.order_timeout_ms / 1000
        self.db = Database(self.schema)

    @abstractmethod
    def checkout(self, order: Checkout) -> None: ...

    @abstractmethod
    def refund(self, refund: Refund) -> None: ...

    @abstractmethod
    def handle_webhook(self, headers: dict[str, str], body: bytes) -> None: ...

    @abstractmethod
    def orders(self) -> list[dict[str, Any]]: ...

    def background_work(self) -> None:  # noqa: B027  # optional: the buggy shop has none
        """Called several times a second."""

    def close(self) -> None:
        self.gateway.close()
        self.db.close()


def create_app(shop_class: type[Shop]) -> FastAPI:
    gateway_url = os.environ.get("SHOP_GATEWAY_URL", "http://127.0.0.1:8000")
    current: dict[str, Shop] = {}
    lock = threading.Lock()
    stopping = threading.Event()

    def background() -> None:
        while not stopping.wait(0.2):
            with lock:
                if shop := current.get("shop"):
                    shop.background_work()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        thread = threading.Thread(target=background, daemon=True)
        thread.start()
        yield
        stopping.set()
        await run_in_threadpool(thread.join, 5)

    app = FastAPI(title=shop_class.__name__, lifespan=lifespan)

    def shop() -> Shop:
        if "shop" not in current:
            raise HTTPException(409, "call POST /chaospay/configure first")
        return current["shop"]

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/chaospay/configure", status_code=204)
    def configure(credentials: Credentials) -> None:
        replacement = shop_class(Gateway(gateway_url, credentials), credentials)
        with lock:
            previous = current.get("shop")
            current["shop"] = replacement
            if previous:
                previous.close()

    @app.post("/checkout", status_code=202)
    def checkout(order: Checkout) -> dict[str, str]:
        shop().checkout(order)
        return {"order_reference": order.order_reference}

    @app.post("/refund", status_code=202)
    def refund(body: Refund) -> dict[str, str]:
        shop().refund(body)
        return {"order_reference": body.order_reference}

    @app.get("/orders")
    def orders() -> dict[str, Any]:
        return {"orders": shop().orders()}

    @app.post("/webhooks/chaospay")
    async def webhook(request: Request) -> dict[str, str]:
        body = await request.body()
        await run_in_threadpool(shop().handle_webhook, dict(request.headers), body)
        return {"status": "ok"}

    return app


def now() -> float:
    return time.time()
