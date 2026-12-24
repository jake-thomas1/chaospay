"""Reconciliation endpoint: a shop sends its orders and gets back every disagreement."""

from typing import Any

from fastapi import APIRouter, Request

from chaospay import reconcile
from chaospay.api.deps import CurrentMerchant, get_pool
from chaospay.api.schemas import ReconcileBody

router = APIRouter(prefix="/v1", tags=["reconciliation"])


@router.post("/reconcile")
async def reconcile_orders(
    request: Request, body: ReconcileBody, merchant: CurrentMerchant
) -> dict[str, Any]:
    async with get_pool(request).acquire() as conn:
        charges = await reconcile.charges_for(conn, merchant.id)
    findings = reconcile.compare(
        (reconcile.ShopOrder(**order.model_dump()) for order in body.orders), charges
    )
    return {
        "ok": not findings,
        "orders_checked": len(body.orders),
        "charges_checked": len(charges),
        "findings": [finding.to_json() for finding in findings],
    }
