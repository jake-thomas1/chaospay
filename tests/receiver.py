"""A real HTTP server that records the webhooks it is sent."""

import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field

import anyio.to_thread
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route


@dataclass
class Received:
    path: str
    headers: dict[str, str]
    body: bytes

    @property
    def event_id(self) -> str:
        return self.headers["chaospay-event-id"]

    @property
    def event_type(self) -> str:
        return self.headers["chaospay-event-type"]


@dataclass
class Receiver:
    """Set ``respond`` to control the answer to each request."""

    received: list[Received] = field(default_factory=list)
    respond: Callable[[Received], Response] = lambda _: Response("ok")
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def app(self) -> Starlette:
        async def handle(request: Request) -> Response:
            body = await request.body()
            item = Received(request.url.path, dict(request.headers), body)
            with self._lock:
                self.received.append(item)
            # In a thread, so a deliberately slow answer does not stall the server.
            return await anyio.to_thread.run_sync(self.respond, item)

        return Starlette(routes=[Route("/{path:path}", handle, methods=["GET", "POST"])])

    def counts(self) -> Counter[str]:
        with self._lock:
            return Counter(item.event_id for item in self.received)

    def wait_for(self, condition: Callable[["Receiver"], bool], timeout: float = 15) -> None:
        deadline = time.monotonic() + timeout
        while not condition(self):
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out; received {len(self.received)} requests")
            time.sleep(0.01)
