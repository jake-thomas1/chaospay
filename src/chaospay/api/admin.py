"""Operator API, protected by the admin token."""

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request

from chaospay import egress, ledger, merchants, outbox, suites, webhook_log
from chaospay.api.deps import get_app_settings, get_pool, require_admin
from chaospay.api.schemas import (
    CreateMerchantBody,
    CreateSuiteBody,
    FinishSuiteBody,
    SuiteResultBody,
)

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])


@router.post("/merchants", status_code=201)
async def create_merchant(request: Request, body: CreateMerchantBody) -> dict[str, Any]:
    if body.webhook_url is not None:
        egress.check_url(body.webhook_url, get_app_settings(request).webhook_allowed_hosts)
    async with get_pool(request).acquire() as conn, conn.transaction():
        created = await merchants.create(
            conn,
            name=body.name,
            webhook_url=body.webhook_url,
            chaos=body.profile,
            chaos_seed=body.seed,
        )
    return {
        "id": str(created.id),
        "name": created.name,
        "api_key": created.api_key,
        "webhook_secret": created.webhook_secret,
    }


@router.get("/ledger/check")
async def check_ledger(request: Request, merchant_id: UUID | None = None) -> dict[str, Any]:
    async with get_pool(request).acquire() as conn, conn.transaction(isolation="repeatable_read"):
        result = await ledger.check(conn, merchant_id)
    return {
        "ok": result.ok,
        "transactions": result.transactions,
        "totals": [vars(total) for total in result.totals],
        "unbalanced_transactions": [str(i) for i in result.unbalanced_transactions],
        "mismatched_payments": [str(i) for i in result.mismatched_payments],
    }


@router.get("/chaos/log")
async def chaos_log(request: Request, merchant_id: UUID) -> dict[str, Any]:
    """Every fault injected for one merchant, in an order that does not depend on timing."""
    async with get_pool(request).acquire() as conn:
        rows = await conn.fetch(
            """SELECT order_reference, fault, target, created_at FROM chaos_log
                WHERE merchant_id = $1 ORDER BY order_reference, target, fault""",
            merchant_id,
        )
    return {"data": [dict(row) for row in rows]}


@router.get("/webhooks/deliveries")
async def list_deliveries(
    request: Request,
    status: Literal["pending", "in_flight", "delivered", "dead", "lost"] | None = None,
    merchant_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> dict[str, Any]:
    """List deliveries, newest first. ``status=dead`` is the dead-letter list."""
    async with get_pool(request).acquire() as conn:
        found = await webhook_log.list_deliveries(
            conn, status=status, merchant_id=merchant_id, limit=limit
        )
    return {"data": found}


@router.get("/webhooks/summary")
async def webhook_summary(request: Request, merchant_id: UUID) -> dict[str, int]:
    """Count one merchant's webhooks that are still on their way, and those that are not."""
    async with get_pool(request).acquire() as conn:
        return await webhook_log.summary(conn, merchant_id)


@router.post("/suites", status_code=201)
async def create_suite(request: Request, body: CreateSuiteBody) -> dict[str, str]:
    async with get_pool(request).acquire() as conn:
        suite_id = await suites.create(conn, shop_name=body.shop_name, seed=body.seed)
    return {"id": str(suite_id)}


@router.post("/suites/{suite_id}/results", status_code=204)
async def add_suite_result(request: Request, suite_id: UUID, body: SuiteResultBody) -> None:
    async with get_pool(request).acquire() as conn, conn.transaction():
        await suites.add_result(conn, suite_id, **body.model_dump())


@router.post("/suites/{suite_id}/finish", status_code=204)
async def finish_suite(request: Request, suite_id: UUID, body: FinishSuiteBody) -> None:
    async with get_pool(request).acquire() as conn:
        await suites.finish(conn, suite_id, body.status)


@router.post("/webhooks/deliveries/{delivery_id}/replay", status_code=201)
async def replay_delivery(request: Request, delivery_id: UUID) -> dict[str, str]:
    max_attempts = get_app_settings(request).webhook_max_attempts
    async with get_pool(request).acquire() as conn, conn.transaction():
        new_id = await outbox.replay(conn, delivery_id, max_attempts=max_attempts)
    return {"id": str(new_id), "replay_of": str(delivery_id)}
