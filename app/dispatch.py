"""Finds a rider for each READY order.

READY -> offer to the nearest free rider -> accepted within 30 seconds: the order has a rider
                                         -> not accepted: free the slot, ask the next rider

Three rules keep this safe when many workers run at once:

1. Everything that touches an order's offers locks the order row first, so it happens one
   at a time per order. Rider rows are always locked after the order, so there are no deadlocks.
2. An offer takes one of the rider's slots straight away. A slot is taken only while
   load < capacity, with the rider row locked.
3. The database clock decides whether an offer is still open, not the queue's timing.

Partial unique indexes and a CHECK on riders.load back this up inside Postgres.
Every step can safely run twice, because the queue may deliver a message more than once.
"""

import logging
import math
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from redis.asyncio import Redis

from app import queue, tracking
from app.auth import CurrentUser
from app.config import settings
from app.connections import pool
from app.connections import redis as api_redis
from app.errors import AppError
from app.events import add_event
from app.geo import Location, distance_km
from app.locations import nearest_riders, rider_location

logger = logging.getLogger(__name__)

# How late a queue message can be before another run takes over its order
OVERDUE_AFTER = timedelta(seconds=10)


# Messages


def dispatch_message(order_id: UUID) -> dict[str, str]:
    return {"kind": "dispatch", "order_id": str(order_id)}


def offer_expiry_message(offer_id: UUID) -> dict[str, str]:
    return {"kind": "offer_expiry", "offer_id": str(offer_id)}


def slot_freed_message(rider_id: UUID) -> dict[str, str]:
    return {"kind": "slot_freed", "rider_id": str(rider_id)}


async def handle(conn: AsyncConnection, redis: Redis, message: dict[str, Any]) -> None:
    """Process one queue message. conn must be in autocommit mode."""
    match message:
        case {"kind": "dispatch", "order_id": order_id}:
            await dispatch_order(conn, redis, UUID(order_id))
        case {"kind": "offer_expiry", "offer_id": offer_id}:
            await handle_expiry(conn, redis, UUID(offer_id))
        case {"kind": "slot_freed", "rider_id": rider_id}:
            await use_freed_slot(conn, redis, UUID(rider_id))
        case _:
            logger.error("Ignored an unknown message: %s", message)
    await recover_overdue(conn, redis)


# Making offers


async def dispatch_order(conn: AsyncConnection, redis: Redis, order_id: UUID) -> bool:
    """Offer the order to the nearest rider with a free slot. Return True if an offer was made."""
    await _expire_offer(conn, order_id)
    cursor = await conn.execute(
        "SELECT restaurants.lat, restaurants.lng"
        " FROM orders JOIN restaurants ON restaurants.id = orders.restaurant_id"
        " WHERE orders.id = %s AND orders.status = 'READY' AND orders.rider_id IS NULL",
        (order_id,),
    )
    row = await cursor.fetchone()
    if row is None:
        return False
    # Nearest first, so a close rider always comes before a far one
    nearby = await nearest_riders(
        redis, Location(lat=row[0], lng=row[1]), settings.search_radius_km
    )

    offer_id, retry = None, False
    async with conn.transaction():
        dispatch_round = await _lock_waiting_order(conn, order_id)
        if dispatch_round is None:
            return False
        cursor = await conn.execute(
            "SELECT rider_id FROM offers WHERE order_id = %s AND round = %s",
            (order_id, dispatch_round),
        )
        asked = {rider for (rider,) in await cursor.fetchall()}
        rider_id = await _take_slot(conn, [rider for rider in nearby if rider not in asked])
        if rider_id is None and asked.intersection(nearby):
            # Nobody new is free, so start a new round and allow everyone again
            dispatch_round += 1
            rider_id = await _take_slot(conn, nearby)
        if rider_id is None:
            retry = await _schedule_retry(conn, order_id)
        else:
            offer_id = await _insert_offer(conn, order_id, rider_id, dispatch_round)

    if offer_id is not None:
        await queue.publish_or_log(offer_expiry_message(offer_id), settings.offer_seconds)
    elif retry:
        await queue.publish_or_log(dispatch_message(order_id), settings.dispatch_retry_seconds)
    return offer_id is not None


async def _lock_waiting_order(conn: AsyncConnection, order_id: UUID) -> int | None:
    """Lock the order and return its round, or None if it doesn't need an offer now."""
    cursor = await conn.execute(
        "SELECT status, rider_id, dispatch_round FROM orders WHERE id = %s FOR UPDATE",
        (order_id,),
    )
    status, rider_id, dispatch_round = await cursor.fetchone()
    if status != "READY" or rider_id is not None:
        return None
    # A separate query, so it sees offers committed while this one waited for the lock
    cursor = await conn.execute(
        "SELECT 1 FROM offers WHERE order_id = %s AND status = 'PENDING'", (order_id,)
    )
    return None if await cursor.fetchone() else dispatch_round


async def _take_slot(conn: AsyncConnection, riders: list[UUID]) -> UUID | None:
    """Take one slot from the first rider in the list who has one free."""
    if not riders:
        return None
    # If another worker holds the row, this waits, checks load again and moves on if it is full
    cursor = await conn.execute(
        "SELECT riders.id FROM unnest(%s::uuid[]) WITH ORDINALITY AS near (id, place)"
        " JOIN riders ON riders.id = near.id WHERE riders.load < riders.capacity"
        " ORDER BY near.place LIMIT 1 FOR UPDATE OF riders",
        (riders,),
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    await conn.execute("UPDATE riders SET load = load + 1 WHERE id = %s", row)
    return row[0]


async def _insert_offer(
    conn: AsyncConnection, order_id: UUID, rider_id: UUID, dispatch_round: int
) -> UUID:
    offer_id = uuid4()
    cursor = await conn.execute(
        "INSERT INTO offers (id, order_id, rider_id, round, expires_at)"
        " VALUES (%s, %s, %s, %s, clock_timestamp() + %s) RETURNING expires_at",
        (offer_id, order_id, rider_id, dispatch_round, timedelta(seconds=settings.offer_seconds)),
    )
    (expires_at,) = await cursor.fetchone()
    await conn.execute(
        "UPDATE orders SET dispatch_round = %s, dispatch_due_at = %s,"
        " needs_attention = needs_attention OR %s WHERE id = %s",
        (dispatch_round, expires_at, dispatch_round > 1, order_id),
    )
    return offer_id


async def _schedule_retry(conn: AsyncConnection, order_id: UUID) -> bool:
    """Flag the order for admins. Return False if a retry is already on its way."""
    cursor = await conn.execute(
        "UPDATE orders SET needs_attention = true, dispatch_due_at = CASE"
        " WHEN dispatch_due_at > clock_timestamp() + interval '2 seconds' THEN dispatch_due_at"
        " ELSE clock_timestamp() + %s END"
        " FROM (SELECT dispatch_due_at AS before FROM orders WHERE id = %s) AS previous"
        " WHERE id = %s RETURNING dispatch_due_at IS DISTINCT FROM previous.before",
        (timedelta(seconds=settings.dispatch_retry_seconds), order_id, order_id),
    )
    return (await cursor.fetchone())[0]


# Expiry and freed slots


async def _expire_offer(conn: AsyncConnection, order_id: UUID) -> None:
    """If the order's offer has run out, close it and give the rider the slot back."""
    async with conn.transaction():
        await conn.execute("SELECT 1 FROM orders WHERE id = %s FOR UPDATE", (order_id,))
        cursor = await conn.execute(
            "UPDATE offers SET status = 'EXPIRED' WHERE order_id = %s AND status = 'PENDING'"
            " AND expires_at <= clock_timestamp() RETURNING rider_id",
            (order_id,),
        )
        row = await cursor.fetchone()
        if row is not None:
            await conn.execute("UPDATE riders SET load = load - 1 WHERE id = %s", row)
            await add_event(conn, order_id, "OFFER_EXPIRED")


async def handle_expiry(conn: AsyncConnection, redis: Redis, offer_id: UUID) -> None:
    cursor = await conn.execute(
        "SELECT order_id, rider_id, status,"
        " extract(epoch FROM expires_at - clock_timestamp())::float8 FROM offers WHERE id = %s",
        (offer_id,),
    )
    row = await cursor.fetchone()
    if row is None:
        return
    order_id, rider_id, status, seconds_left = row
    if status == "ACCEPTED":
        return
    if status == "PENDING" and seconds_left > 0:  # the message came early
        await queue.publish(offer_expiry_message(offer_id), math.ceil(seconds_left))
        return
    await dispatch_order(conn, redis, order_id)
    await use_freed_slot(conn, redis, rider_id)


async def use_freed_slot(conn: AsyncConnection, redis: Redis, rider_id: UUID) -> None:
    """A rider has room again, so serve the order that has waited longest near them."""
    cursor = await conn.execute(
        "SELECT 1 FROM riders WHERE id = %s AND load < capacity", (rider_id,)
    )
    position = await rider_location(redis, rider_id)
    if await cursor.fetchone() is None or position is None:
        return
    cursor = await conn.execute(
        "SELECT orders.id, restaurants.lat, restaurants.lng"
        " FROM orders JOIN restaurants ON restaurants.id = orders.restaurant_id"
        " WHERE orders.status = 'READY' AND orders.rider_id IS NULL AND NOT EXISTS ("
        "  SELECT 1 FROM offers WHERE offers.order_id = orders.id AND offers.status = 'PENDING')"
        " ORDER BY orders.ready_at LIMIT 100"
    )
    waiting = [
        order_id
        for order_id, lat, lng in await cursor.fetchall()
        if distance_km(position, Location(lat=lat, lng=lng)) <= settings.search_radius_km
    ]
    # Another worker may take the first one, so allow a few attempts
    for order_id in waiting[:5]:
        if await dispatch_order(conn, redis, order_id):
            return


async def recover_overdue(conn: AsyncConnection, redis: Redis) -> None:
    """Pick up a few orders whose queue message never arrived."""
    cursor = await conn.execute(
        "SELECT id FROM orders WHERE status = 'READY' AND rider_id IS NULL"
        " AND dispatch_due_at < now() - %s ORDER BY dispatch_due_at LIMIT 3",
        (OVERDUE_AFTER,),
    )
    for (order_id,) in await cursor.fetchall():
        logger.warning("Order %s was overdue for dispatch", order_id)
        await dispatch_order(conn, redis, order_id)


# Used by the API


async def live_offers(rider_id: UUID) -> list[tuple[UUID, UUID]]:
    async with pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT id, order_id FROM offers WHERE rider_id = %s AND status = 'PENDING'"
            " AND expires_at > clock_timestamp() ORDER BY created_at",
            (rider_id,),
        )
        return await cursor.fetchall()


async def accept_offer(rider: CurrentUser, offer_id: UUID) -> UUID:
    """Give the order to the rider and return its id. The slot was taken when the offer was made."""
    async with pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT order_id, rider_id FROM offers WHERE id = %s", (offer_id,)
        )
        row = await cursor.fetchone()
        if row is None:
            raise AppError(404, "OFFER_NOT_FOUND", "There is no offer with this id")
        order_id, offered_to = row
        if offered_to != rider.id:
            raise AppError(403, "FORBIDDEN", "This offer was made to another rider")

        await conn.execute("SELECT 1 FROM orders WHERE id = %s FOR UPDATE", (order_id,))
        # Read the offer only now that nothing else can change it
        cursor = await conn.execute(
            "SELECT status, expires_at > clock_timestamp() FROM offers WHERE id = %s", (offer_id,)
        )
        status, still_open = await cursor.fetchone()
        if status == "ACCEPTED":
            return order_id  # the same rider asked twice
        if status == "EXPIRED" or not still_open:
            raise AppError(409, "OFFER_EXPIRED", "This offer has expired")
        await conn.execute("UPDATE offers SET status = 'ACCEPTED' WHERE id = %s", (offer_id,))
        await conn.execute(
            "UPDATE orders SET rider_id = %s, needs_attention = false, dispatch_due_at = NULL,"
            " updated_at = now() WHERE id = %s",
            (rider.id, order_id),
        )
        await add_event(conn, order_id, "RIDER_ASSIGNED", rider)
    await tracking.order_changed(api_redis, order_id)
    return order_id
