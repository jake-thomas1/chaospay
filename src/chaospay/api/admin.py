"""Operator API, protected by the admin token."""

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request

from chaospay import ledger, merchants
from chaospay.api.deps import get_pool, require_admin
from chaospay.api.schemas import CreateMerchantBody

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])


@router.post("/merchants", status_code=201)
async def create_merchant(request: Request, body: CreateMerchantBody) -> dict[str, Any]:
    async with get_pool(request).acquire() as conn, conn.transaction():
        created = await merchants.create(conn, name=body.name)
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
