from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Response
from pydantic import BaseModel

from app.auth import CurrentUser, User, require_role
from app.errors import AppError, ErrorResponse
from app.order_rules import OrderStatus
from app.orders import Order, OrderRequest, change_status, create_order, read_order

router = APIRouter(
    prefix="/api/orders",
    tags=["orders"],
    responses={status: {"model": ErrorResponse} for status in (401, 403, 404)},
)


class StatusRequest(BaseModel):
    status: OrderStatus


@router.post(
    "", status_code=201, responses={status: {"model": ErrorResponse} for status in (400, 409)}
)
async def create(
    body: OrderRequest,
    response: Response,
    customer: Annotated[CurrentUser, Depends(require_role("customer"))],
    idempotency_key: Annotated[
        str | None,
        Header(description="Required. Any text of up to 255 characters, unique to this order"),
    ] = None,
) -> Order:
    """Place an order. Sending the same key and body again returns the same order."""
    key = (idempotency_key or "").strip()
    if not key or len(key) > 255:
        raise AppError(
            400,
            "IDEMPOTENCY_KEY_REQUIRED",
            "Send an Idempotency-Key header of 1 to 255 characters",
        )
    order, is_new = await create_order(customer, key, body)
    if not is_new:
        response.headers["Idempotent-Replayed"] = "true"
    return order


@router.get("/{order_id}")
async def read(order_id: UUID, user: User) -> Order:
    """For the order's customer, its restaurant, its rider and admins."""
    return await read_order(order_id, user)


@router.post("/{order_id}/status", responses={409: {"model": ErrorResponse}})
async def set_status(order_id: UUID, body: StatusRequest, user: User) -> Order:
    """Move an order to its next status.

    - Restaurant: `ACCEPTED` (once paid), then `READY`
    - Assigned rider: `PICKED_UP`, then `DELIVERED`
    - Customer, restaurant or admin: `CANCELLED`, only while the order is `PLACED`
    """
    return await change_status(order_id, body.status, user)
