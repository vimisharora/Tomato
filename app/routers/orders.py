from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.auth import CurrentUser, User, require_role
from app.connections import redis
from app.errors import AppError, ErrorResponse
from app.order_rules import OrderStatus
from app.orders import Order, OrderRequest, change_status, create_order, read_order
from app.rate_limit import limit_user
from app.stream import track

router = APIRouter(
    prefix="/api/orders",
    tags=["orders"],
    responses={status: {"model": ErrorResponse} for status in (401, 403, 404)},
)


class StatusRequest(BaseModel):
    status: OrderStatus


@router.post(
    "",
    status_code=201,
    dependencies=[Depends(limit_user("orders"))],
    responses={status: {"model": ErrorResponse} for status in (400, 409, 429)},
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


@router.get(
    "/{order_id}/track",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}, "description": "Server-Sent Events"}},
)
async def track_order(order_id: UUID, user: User) -> StreamingResponse:
    """Follow an order live, as Server-Sent Events.

    - `snapshot`: the whole order, sent at once
    - `status`: the whole order, each time its status, rider or payment changes
    - `location`: `rider_location` and `eta_minutes`, each time the rider moves
    - `end`: the order was delivered or cancelled, so don't reconnect

    A stream lasts up to 280 seconds. If there was no `end`, connect again for a new snapshot.
    """
    order = await read_order(order_id, user)  # refuses strangers before the stream starts
    return StreamingResponse(
        track(redis, order, user),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )


@router.post(
    "/{order_id}/status",
    dependencies=[Depends(limit_user("orders"))],
    responses={status: {"model": ErrorResponse} for status in (409, 429)},
)
async def set_status(order_id: UUID, body: StatusRequest, user: User) -> Order:
    """Move an order to its next status.

    - Restaurant: `ACCEPTED` (once paid), then `READY`
    - Assigned rider: `PICKED_UP`, then `DELIVERED`
    - Customer, restaurant or admin: `CANCELLED`, only while the order is `PLACED`
    """
    return await change_status(order_id, body.status, user)
