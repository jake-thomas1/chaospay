"""Dashboard pages. Every page except the login form needs a session."""

import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException

from chaospay import ledger, outbox, suites, webhook_log
from chaospay.api.deps import get_app_settings, get_pool, is_admin_token
from chaospay.web import queries, session

_HERE = Path(__file__).parent
STATIC_DIR = _HERE / "static"
PAGE_SIZE = 50
_API_PREFIXES = ("/v1/", "/admin/", "/static/", "/healthz", "/readyz")
# Currencies whose minor unit is not a hundredth.
_MINOR_DIGITS = {"JPY": 0, "KRW": 0, "VND": 0, "CLP": 0, "BHD": 3, "KWD": 3, "JOD": 3, "OMR": 3}

router = APIRouter(include_in_schema=False, default_response_class=HTMLResponse)
templates = Jinja2Templates(directory=_HERE / "templates")


def format_money(amount: int, currency: str) -> str:
    """Format minor units using integer arithmetic only."""
    digits = _MINOR_DIGITS.get(currency, 2)
    sign, value = ("-" if amount < 0 else ""), abs(amount)
    if digits == 0:
        return f"{sign}{value:,} {currency}"
    whole, fraction = divmod(value, 10**digits)
    return f"{sign}{whole:,}.{fraction:0{digits}d} {currency}"


def format_time(value: datetime | str | None, style: Literal["full", "clock"] = "full") -> str:
    if value is None:
        return ""
    moment = datetime.fromisoformat(value) if isinstance(value, str) else value
    moment = moment.astimezone(UTC)
    if style == "clock":
        return f"{moment:%H:%M:%S}.{moment.microsecond // 1000:03d}"
    return f"{moment:%Y-%m-%d %H:%M:%S} UTC"


templates.env.filters.update(
    money=format_money, when=format_time, words=lambda value: str(value).replace("_", " ")
)


def wants_page(request: Request) -> bool:
    return not request.url.path.startswith(_API_PREFIXES)


def error_page(request: Request, status_code: int, message: str) -> Response:
    context = {"status_code": status_code, "message": message, "signed_in": _signed_in(request)}
    return templates.TemplateResponse(request, "error.html", context, status_code=status_code)


def _secret(request: Request) -> str:
    return get_app_settings(request).admin_token.get_secret_value()


def _signed_in(request: Request) -> bool:
    return session.is_valid(_secret(request), request.cookies.get(session.COOKIE), time.time())


class _LoginRequiredError(HTTPException):
    def __init__(self) -> None:
        super().__init__(303, headers={"Location": "/login"})


def _require_session(request: Request) -> None:
    if not _signed_in(request):
        raise _LoginRequiredError


def _check_form(request: Request, csrf: str) -> None:
    _require_session(request)
    if not session.csrf_matches(_secret(request), request.cookies[session.COOKIE], csrf):
        raise HTTPException(403, "this form has expired; reload the page and try again")


def _render(request: Request, template: str, section: str, **context: Any) -> Response:
    csrf = session.csrf_token(_secret(request), request.cookies[session.COOKIE])
    page = {"section": section, "signed_in": True, "csrf": csrf, **context}
    return templates.TemplateResponse(request, template, page)


@router.get("/login")
async def login_form(request: Request) -> Response:
    if _signed_in(request):
        return RedirectResponse("/", 303)
    return templates.TemplateResponse(request, "login.html", {"signed_in": False})


@router.post("/login")
async def login(request: Request, token: Annotated[str, Form(max_length=500)] = "") -> Response:
    settings = get_app_settings(request)
    if not is_admin_token(settings, token):
        context = {"signed_in": False, "error": "That admin token is not correct."}
        return templates.TemplateResponse(request, "login.html", context, status_code=401)
    response = RedirectResponse("/", 303)
    response.set_cookie(
        session.COOKIE,
        session.issue(_secret(request), time.time()),
        max_age=session.LIFETIME_S,
        httponly=True,
        samesite="strict",
        secure=settings.secure_cookies,
    )
    return response


@router.post("/logout")
async def logout(request: Request, csrf: Annotated[str, Form()] = "") -> Response:
    _check_form(request, csrf)
    response = RedirectResponse("/login", 303)
    response.delete_cookie(session.COOKIE)
    return response


@router.get("/")
async def home(request: Request) -> Response:
    _require_session(request)
    async with get_pool(request).acquire() as conn:
        return _render(
            request,
            "home.html",
            "runs",
            totals=await queries.overview(conn),
            ledger=await ledger.check(conn),
            suites=await suites.list_recent(conn),
        )


@router.get("/runs/{suite_id}")
async def run_report(request: Request, suite_id: UUID) -> Response:
    _require_session(request)
    async with get_pool(request).acquire() as conn:
        suite = await suites.get(conn, suite_id)
    return _render(request, "run.html", "runs", suite=suite)


@router.get("/payments")
async def payment_list(
    request: Request,
    q: Annotated[str, Query(max_length=100)] = "",
    merchant: UUID | None = None,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
) -> Response:
    _require_session(request)
    async with get_pool(request).acquire() as conn:
        found = await queries.payments_page(
            conn,
            search=q.strip(),
            merchant_id=merchant,
            limit=PAGE_SIZE + 1,
            offset=(page - 1) * PAGE_SIZE,
        )
    return _render(
        request,
        "payments.html",
        "payments",
        payments=found[:PAGE_SIZE],
        has_next=len(found) > PAGE_SIZE,
        page=page,
        filters={"q": q, "merchant": merchant or ""},
    )


@router.get("/payments/{payment_id}")
async def payment_page(request: Request, payment_id: UUID) -> Response:
    _require_session(request)
    async with get_pool(request).acquire() as conn:
        detail = await queries.payment_detail(conn, payment_id)
    return _render(request, "payment.html", "payments", **detail)


@router.get("/ledger")
async def ledger_page(
    request: Request,
    merchant: UUID | None = None,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
) -> Response:
    _require_session(request)
    async with get_pool(request).acquire() as conn:
        found = await queries.ledger_transactions(
            conn, merchant_id=merchant, limit=PAGE_SIZE + 1, offset=(page - 1) * PAGE_SIZE
        )
        check = await ledger.check(conn, merchant)
    return _render(
        request,
        "ledger.html",
        "ledger",
        transactions=found[:PAGE_SIZE],
        has_next=len(found) > PAGE_SIZE,
        check=check,
        page=page,
        filters={"merchant": merchant or ""},
    )


@router.get("/webhooks")
async def webhooks_page(
    request: Request,
    status: Literal["", "pending", "in_flight", "delivered", "dead", "lost"] = "",
    merchant: UUID | None = None,
) -> Response:
    _require_session(request)
    async with get_pool(request).acquire() as conn:
        found = await webhook_log.list_deliveries(
            conn, status=status or None, merchant_id=merchant, limit=100
        )
    return _render(
        request,
        "webhooks.html",
        "webhooks",
        deliveries=found,
        filters={"status": status, "merchant": merchant or ""},
    )


@router.post("/webhooks/{delivery_id}/replay")
async def replay(
    request: Request, delivery_id: UUID, csrf: Annotated[str, Form()] = ""
) -> Response:
    _check_form(request, csrf)
    max_attempts = get_app_settings(request).webhook_max_attempts
    async with get_pool(request).acquire() as conn, conn.transaction():
        await outbox.replay(conn, delivery_id, max_attempts=max_attempts)
        payment_id = await conn.fetchval(
            """SELECT e.payment_id FROM webhook_deliveries d
                 JOIN outbox_events e ON e.id = d.event_id WHERE d.id = $1""",
            delivery_id,
        )
    return RedirectResponse(f"/payments/{payment_id}#webhooks", 303)
