"""The live tracking stream (Server-Sent Events)."""

import json
import time
from collections.abc import AsyncIterator

from redis.asyncio import Redis
from redis.asyncio.client import PubSub

from app.auth import CurrentUser
from app.eta import eta_minutes
from app.locations import RiderLocation, rider_channel
from app.orders import Order, read_order
from app.tracking import order_channel

HEARTBEAT_SECONDS = 15
# Vercel stops a function after 300 seconds, so end cleanly before that and let the client reconnect
MAX_SECONDS = 280
RECONNECT_MS = 2000
FINAL = ("DELIVERED", "CANCELLED")


def sse(event: str, data: str) -> str:
    return f"event: {event}\ndata: {data}\n\n"


async def _subscribe(pubsub: PubSub, channel: str) -> None:
    """Subscribe and wait for Redis to confirm, so nothing sent after this is missed."""
    await pubsub.subscribe(channel)
    while True:
        message = await pubsub.get_message(timeout=5)
        if message is None:
            raise TimeoutError(f"Redis did not confirm the subscription to {channel}")
        if message["type"] == "subscribe" and message["channel"] == channel:
            return


async def track(redis: Redis, order: Order, user: CurrentUser) -> AsyncIterator[str]:
    """Send the order now, then every status change and rider movement until it ends."""
    deadline = time.monotonic() + MAX_SECONDS
    async with redis.pubsub() as pubsub:
        await _subscribe(pubsub, order_channel(order.id))
        yield f"retry: {RECONNECT_MS}\n\n"

        sent = following = None
        event = "snapshot"
        check_at = 0.0  # read the order straight away
        while True:
            if time.monotonic() >= check_at:
                order = await read_order(order.id, user)
                if order.rider_id is not None and order.rider_id != following:
                    following = order.rider_id
                    await _subscribe(pubsub, rider_channel(following))
                    order = await read_order(order.id, user)  # the rider may have just moved
                if (order.status, order.rider_id, order.paid_at) != sent:
                    sent = (order.status, order.rider_id, order.paid_at)
                    yield sse(event, order.model_dump_json())
                    event = "status"
                else:
                    yield ": heartbeat\n\n"
                if order.status in FINAL:
                    yield sse("end", json.dumps({"status": order.status}))
                    return
                check_at = time.monotonic() + HEARTBEAT_SECONDS
            if time.monotonic() >= deadline:
                return

            wait = min(check_at, deadline) - time.monotonic()
            message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=max(wait, 0))
            if message is None:
                continue
            if message["channel"] == order_channel(order.id):
                check_at = 0.0
                continue
            ping = json.loads(message["data"])
            location = RiderLocation(lat=ping["lat"], lng=ping["lng"], updated_at=ping["at"])
            eta = eta_minutes(order.status, location, order.pickup, order.dropoff)
            yield sse(
                "location",
                json.dumps(
                    {
                        "order_id": str(order.id),
                        "status": order.status,
                        "rider_location": location.model_dump(mode="json"),
                        "eta_minutes": eta,
                    }
                ),
            )
