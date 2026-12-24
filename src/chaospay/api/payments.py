"""The merchant-facing payments API."""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel

from chaospay import idempotency, payments
from chaospay.api.deps import CurrentMerchant, IdempotencyKey, get_pool
from chaospay.api.schemas import CreatePaymentBody, EmptyBody, RefundBody
from chaospay.db import Connection
from chaospay.idempotency import Operation
from chaospay.merchants import Merchant

router = APIRouter(prefix="/v1/payments", tags=["payments"])


async def _run_command(
    request: Request,
    merchant: Merchant,
    key: str,
    body: BaseModel,
    operation: Operation,
    success_status: int = 200,
) -> Response:
    """Every state-changing call goes through here, so none can skip idempotency."""
    stored = await idempotency.run(
        get_pool(request),
        merchant_id=merchant.id,
        key=key,
        request_hash=idempotency.fingerprint(
            request.method, request.url.path, body.model_dump(mode="json")
        ),
        success_status=success_status,
        operation=operation,
    )
    return Response(
        content=stored.body,
        status_code=stored.status_code,
        media_type="application/json",
        headers={"Idempotent-Replayed": "true"} if stored.replayed else None,
    )


@router.post("", status_code=201)
async def create_payment(
    request: Request, body: CreatePaymentBody, merchant: CurrentMerchant, key: IdempotencyKey
) -> Response:
    async def operation(conn: Connection) -> dict[str, Any]:
        payment = await payments.create(conn, merchant_id=merchant.id, **body.model_dump())
        return payment.to_json()

    return await _run_command(request, merchant, key, body, operation, success_status=201)


@router.post("/{payment_id}/authorise")
async def authorise_payment(
    request: Request,
    payment_id: UUID,
    merchant: CurrentMerchant,
    key: IdempotencyKey,
    body: EmptyBody | None = None,
) -> Response:
    async def operation(conn: Connection) -> dict[str, Any]:
        return (await payments.authorise(conn, merchant.id, payment_id)).to_json()

    return await _run_command(request, merchant, key, body or EmptyBody(), operation)


@router.post("/{payment_id}/capture")
async def capture_payment(
    request: Request,
    payment_id: UUID,
    merchant: CurrentMerchant,
    key: IdempotencyKey,
    body: EmptyBody | None = None,
) -> Response:
    async def operation(conn: Connection) -> dict[str, Any]:
        return (await payments.capture(conn, merchant.id, payment_id)).to_json()

    return await _run_command(request, merchant, key, body or EmptyBody(), operation)


@router.post("/{payment_id}/refund")
async def refund_payment(
    request: Request,
    payment_id: UUID,
    merchant: CurrentMerchant,
    key: IdempotencyKey,
    body: RefundBody | None = None,
) -> Response:
    wanted = body or RefundBody()

    async def operation(conn: Connection) -> dict[str, Any]:
        payment, refund_id = await payments.refund(conn, merchant.id, payment_id, wanted.amount)
        return {**payment.to_json(), "refund_id": str(refund_id)}

    return await _run_command(request, merchant, key, wanted, operation)


@router.get("/{payment_id}")
async def get_payment(
    request: Request, payment_id: UUID, merchant: CurrentMerchant
) -> dict[str, Any]:
    async with get_pool(request).acquire() as conn:
        return (await payments.get(conn, merchant.id, payment_id)).to_json()


@router.get("")
async def list_payments(
    request: Request,
    merchant: CurrentMerchant,
    order_reference: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> dict[str, Any]:
    async with get_pool(request).acquire() as conn:
        found = await payments.list_for_merchant(
            conn, merchant.id, order_reference=order_reference, limit=limit
        )
    return {"data": [payment.to_json() for payment in found]}
