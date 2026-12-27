"""Tells live trackers when something about an order changed."""

import logging
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.connections import redis_key

logger = logging.getLogger(__name__)


def order_channel(order_id: UUID) -> str:
    return redis_key("order", order_id)


async def order_changed(redis: Redis, order_id: UUID) -> None:
    """Call after a commit. Trackers then read the order again, so the message has no details."""
    try:
        await redis.publish(order_channel(order_id), "changed")
    except RedisError:
        # Trackers also check the order every few seconds, so a lost message only delays them
        logger.exception("Could not announce a change to order %s", order_id)
