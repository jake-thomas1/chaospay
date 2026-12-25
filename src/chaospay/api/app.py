"""Application factory."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import asyncpg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException

from chaospay import __version__, db
from chaospay.api import admin, payments, reconcile
from chaospay.api.middleware import (
    BodyLimitMiddleware,
    RequestContextMiddleware,
    SecurityHeadersMiddleware,
)
from chaospay.config import Settings, get_settings
from chaospay.errors import DomainError
from chaospay.logs import configure_logging, get_logger
from chaospay.web import routes as web

log = get_logger("api")

# Room for the largest reconciliation request, which is 10,000 orders.
MAX_BODY_BYTES = 3_000_000


def _error(status: int, code: str, message: str, details: Any = None) -> JSONResponse:
    body = {"error": {"code": code, "message": message, "details": details or {}}}
    return JSONResponse(body, status_code=status)


async def _on_domain_error(request: Request, error: Exception) -> Response:
    assert isinstance(error, DomainError)  # noqa: S101  # registered for this type only
    if web.wants_page(request):
        return web.error_page(request, error.status_code, error.message)
    headers = {"WWW-Authenticate": "Bearer"} if error.status_code == 401 else None
    return JSONResponse(error.to_body(), status_code=error.status_code, headers=headers)


async def _on_invalid_request(request: Request, error: Exception) -> Response:
    assert isinstance(error, RequestValidationError)  # noqa: S101
    if web.wants_page(request):
        return web.error_page(request, 404, "there is no such page")
    # FastAPI's default handler echoes the input back; leave it out in case it was sensitive.
    problems = [
        {"field": ".".join(str(part) for part in e["loc"]), "problem": e["msg"]}
        for e in error.errors()
    ]
    return _error(422, "invalid_request", "the request is not valid", {"problems": problems})


async def _on_http_error(request: Request, error: Exception) -> Response:
    assert isinstance(error, HTTPException)  # noqa: S101
    if error.status_code < 400:  # a redirect to the login page
        return Response(status_code=error.status_code, headers=error.headers)
    if web.wants_page(request):
        message = "there is no such page" if error.status_code == 404 else str(error.detail)
        return web.error_page(request, error.status_code, message)
    code = {404: "not_found", 405: "method_not_allowed"}.get(error.status_code, "http_error")
    response = _error(error.status_code, code, str(error.detail))
    response.headers.update(error.headers or {})
    return response


async def _on_database_unavailable(_: Request, error: Exception) -> JSONResponse:
    log.error("database_unavailable", error=repr(error))
    return _error(503, "unavailable", "the database is unavailable; retry with the same key")


async def _on_unstorable_text(request: Request, _: Exception) -> Response:
    message = "text must not contain NUL characters"
    if web.wants_page(request):
        return web.error_page(request, 422, message)
    return _error(422, "invalid_request", message)


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings or get_settings()
    configure_logging(resolved.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.pool = await db.create_pool(resolved)
        try:
            yield
        finally:
            await app.state.pool.close()

    app = FastAPI(title="ChaosPay", version=__version__, lifespan=lifespan, redoc_url=None)
    app.state.settings = resolved
    app.add_middleware(BodyLimitMiddleware, max_bytes=MAX_BODY_BYTES)
    # The last one added runs first, so even an unexpected error gets the security headers.
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_exception_handler(DomainError, _on_domain_error)
    app.add_exception_handler(RequestValidationError, _on_invalid_request)
    app.add_exception_handler(HTTPException, _on_http_error)
    for unavailable in (
        asyncpg.PostgresConnectionError,
        asyncpg.CannotConnectNowError,
        asyncpg.QueryCanceledError,
        asyncpg.InterfaceError,
        ConnectionError,
    ):
        app.add_exception_handler(unavailable, _on_database_unavailable)
    for unstorable in (asyncpg.CharacterNotInRepertoireError, asyncpg.UntranslatableCharacterError):
        app.add_exception_handler(unstorable, _on_unstorable_text)

    @app.get("/healthz", tags=["health"])
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", tags=["health"])
    async def readyz(request: Request) -> dict[str, str]:
        async with request.app.state.pool.acquire() as conn:
            await conn.fetchval("SELECT 1 FROM schema_migrations LIMIT 1")
        return {"status": "ready"}

    app.include_router(payments.router)
    app.include_router(reconcile.router)
    app.include_router(admin.router)
    app.include_router(web.router)
    app.mount("/static", StaticFiles(directory=web.STATIC_DIR), name="static")
    return app
