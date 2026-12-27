"""Creating orders, reading them and changing their status."""

import hashlib
import logging
from datetime import datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from psycopg.errors import ForeignKeyViolation
from psycopg.rows import DictRow, dict_row
from pydantic import AfterValidator, BaseModel, Field, PlainSerializer, StringConstraints
from redis.exceptions import RedisError

from app import queue, tracking
from app.auth import CurrentUser, unauthorized
from app.connections import pool, redis
from app.dispatch import dispatch_message, slot_freed_message
from app.errors import AppError
from app.eta import eta_minutes
from app.events import add_event
from app.geo import Location
from app.locations import RiderLocation, rider_location
from app.order_rules import OrderStatus, is_legal, roles_for

logger = logging.getLogger(__name__)

CENT = Decimal("0.01")

# Exact decimals inside the app, plain numbers in the JSON
Money = Annotated[Decimal, PlainSerializer(float, return_type=float, when_used="json")]
Price = Annotated[
    Money,
    Field(ge=0, le=100_000, decimal_places=2),
    AfterValidator(lambda price: price.quantize(CENT)),  # so 10 and 10.00 are the same request
]


class OrderItem(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    quantity: Annotated[int, Field(ge=1, le=100)]
    price: Annotated[Price, Field(description="Price of one, in whole currency units")]


class OrderRequest(BaseModel):
    restaurant_id: UUID
    items: Annotated[
        list[OrderItem],
        Field(
            min_length=1,
            max_length=100,
            examples=[[{"name": "Masala dosa", "quantity": 2, "price": 120}]],
        ),
    ]
    dropoff: Annotated[Location, Field(examples=[{"lat": 12.98, "lng": 77.6}])]

    def total(self) -> Decimal:
        return sum((item.price * item.quantity for item in self.items), Decimal(0))

    def fingerprint(self) -> str:
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()


class Order(BaseModel):
    id: UUID
    status: OrderStatus
    total: Money
    customer_id: UUID
    restaurant_id: UUID
    rider_id: UUID | None
    items: list[OrderItem]
    pickup: Annotated[Location, Field(description="Where the restaurant is")]
    dropoff: Location | None
    rider_location: RiderLocation | None = None
    eta_minutes: Annotated[
        float | None,
        Field(description="Minutes until delivery. Null until a rider is on the way"),
    ] = None
    paid_at: datetime | None
    refund_due: bool
    created_at: datetime
    updated_at: datetime


async def create_order(
    customer: CurrentUser, key: str, request: OrderRequest
) -> tuple[Order, bool]:
    """Return the order, and whether it is new.

    The key and the order are saved in one transaction. A second request with the same
    key waits on the key's primary key until the first commits, then finds its order.
    """
    order_id = uuid4()
    fingerprint = request.fingerprint()
    try:
        async with pool.connection() as conn:
            cursor = await conn.execute(
                "INSERT INTO idempotency_keys (customer_id, key, request_hash, order_id)"
                " VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (customer.id, key, fingerprint, order_id),
            )
            if cursor.rowcount == 0:
                return await _find_repeat(conn, customer, key, fingerprint), False
            await _insert_order(conn, order_id, customer, request)
            return await _load(conn, order_id), True
    except ForeignKeyViolation:
        # The restaurant is checked first, so only the customer can be missing
        raise unauthorized("This account no longer exists") from None


async def _find_repeat(
    conn: AsyncConnection, customer: CurrentUser, key: str, fingerprint: str
) -> Order:
    cursor = await conn.execute(
        "SELECT request_hash, order_id FROM idempotency_keys WHERE customer_id = %s AND key = %s",
        (customer.id, key),
    )
    saved_fingerprint, order_id = await cursor.fetchone()
    if saved_fingerprint != fingerprint:
        raise AppError(
            409,
            "IDEMPOTENCY_KEY_REUSED",
            "This Idempotency-Key was already used for a different order",
        )
    return await _load(conn, order_id)


async def _insert_order(
    conn: AsyncConnection, order_id: UUID, customer: CurrentUser, request: OrderRequest
) -> None:
    cursor = await conn.execute(
        "SELECT 1 FROM restaurants WHERE id = %s", (request.restaurant_id,)
    )
    if await cursor.fetchone() is None:
        raise AppError(404, "RESTAURANT_NOT_FOUND", "There is no restaurant with this id")
    await conn.execute(
        "INSERT INTO orders (id, customer_id, restaurant_id, total, dropoff_lat, dropoff_lng)"
        " VALUES (%s, %s, %s, %s, %s, %s)",
        (
            order_id,
            customer.id,
            request.restaurant_id,
            request.total(),
            request.dropoff.lat,
            request.dropoff.lng,
        ),
    )
    await conn.execute(
        "INSERT INTO order_items (order_id, name, quantity, price)"
        " SELECT %s, * FROM unnest(%s::text[], %s::int[], %s::numeric[])",
        (
            order_id,
            [item.name for item in request.items],
            [item.quantity for item in request.items],
            [item.price for item in request.items],
        ),
    )
    await add_event(conn, order_id, "PLACED", customer)


async def read_order(order_id: UUID, user: CurrentUser) -> Order:
    async with pool.connection() as conn:
        order = await _load(conn, order_id)
    _check_access(order.model_dump(), user)
    return await _with_tracking(order)


async def change_status(order_id: UUID, new: OrderStatus, user: CurrentUser) -> Order:
    async with pool.connection() as conn:
        # The lock makes simultaneous changes to one order take turns
        order = await _fetch(conn, order_id, lock=True)
        _check_access(order, user)
        _check_move(order, new, user)
        await conn.execute(
            "UPDATE orders SET status = %s, refund_due = %s, updated_at = now() WHERE id = %s",
            (new, new == "CANCELLED" and order["paid_at"] is not None, order_id),
        )
        if new == "READY":
            await conn.execute(
                "UPDATE orders SET ready_at = now(), dispatch_due_at = now() WHERE id = %s",
                (order_id,),
            )
        elif new == "DELIVERED":
            await conn.execute("UPDATE riders SET load = load - 1 WHERE id = %s", (user.id,))
        await add_event(conn, order_id, new, user)
        changed = await _load(conn, order_id)

    # Only after the commit, so the worker and the trackers see the new status
    if new == "READY":
        await queue.publish_or_log(dispatch_message(order_id))
    elif new == "DELIVERED":
        await queue.publish_or_log(slot_freed_message(user.id))
    await tracking.order_changed(redis, order_id)
    return await _with_tracking(changed)


async def _with_tracking(order: Order) -> Order:
    """Add the rider's position and the ETA while the order is on its way."""
    if order.rider_id is None or order.status not in ("READY", "PICKED_UP"):
        return order
    try:
        order.rider_location = await rider_location(redis, order.rider_id)
    except RedisError:
        logger.exception("Could not read the rider's position")
        return order
    order.eta_minutes = eta_minutes(
        order.status, order.rider_location, order.pickup, order.dropoff
    )
    return order


def _check_access(order: DictRow, user: CurrentUser) -> None:
    """Only the order's own customer, restaurant and rider can use it, plus admins."""
    if user.role != "admin" and order.get(f"{user.role}_id") != user.id:
        raise AppError(403, "FORBIDDEN", "This order belongs to someone else")


def _check_move(order: DictRow, new: OrderStatus, user: CurrentUser) -> None:
    current = order["status"]
    if not is_legal(current, new):
        raise AppError(
            409, "ILLEGAL_TRANSITION", f"An order can't go from {current} to {new}"
        )
    allowed = roles_for(current, new)
    if user.role not in allowed:
        raise AppError(
            403,
            "FORBIDDEN",
            f"Only these roles can set {new}: {', '.join(sorted(allowed))}",
        )
    if new == "ACCEPTED" and order["paid_at"] is None:
        raise AppError(409, "PAYMENT_REQUIRED", "The order can't be accepted until it is paid")


async def _fetch(conn: AsyncConnection, order_id: UUID, lock: bool = False) -> DictRow:
    query = (
        "SELECT orders.*, restaurants.lat AS pickup_lat, restaurants.lng AS pickup_lng"
        " FROM orders JOIN restaurants ON restaurants.id = orders.restaurant_id"
        " WHERE orders.id = %s"
    ) + (" FOR UPDATE OF orders" if lock else "")
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(query, (order_id,))
        order = await cursor.fetchone()
    if order is None:
        raise AppError(404, "ORDER_NOT_FOUND", "There is no order with this id")
    return order


async def _load(conn: AsyncConnection, order_id: UUID) -> Order:
    order = await _fetch(conn, order_id)
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            "SELECT name, quantity, price FROM order_items WHERE order_id = %s ORDER BY id",
            (order_id,),
        )
        items = await cursor.fetchall()
    dropoff = None
    if order["dropoff_lat"] is not None:
        dropoff = {"lat": order["dropoff_lat"], "lng": order["dropoff_lng"]}
    pickup = {"lat": order["pickup_lat"], "lng": order["pickup_lng"]}
    return Order(**order, items=items, pickup=pickup, dropoff=dropoff)
