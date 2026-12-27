"""Counts requests per person per minute in Redis. Every server shares the same count."""

import logging
import time
from collections.abc import Callable

from fastapi import Request
from redis.exceptions import RedisError

from app.auth import User
from app.connections import redis, redis_key
from app.errors import AppError

logger = logging.getLogger(__name__)

WINDOW_SECONDS = 60

# Requests per minute. Strict where guessing or cost is a risk, loose where bursts are normal.
# Location pings have no limit: counting them would cost almost as much as storing them.
LIMITS = {
    "account": 60,  # register and log in, per IP address
    "orders": 1200,  # create and change orders, per user
    "support": 20,  # AI questions, per user
}


async def check_limit(group: str, who: str) -> None:
    now = time.time()
    window = int(now // WINDOW_SECONDS)
    key = redis_key("rate", group, who, window)
    try:
        async with redis.pipeline(transaction=False) as pipe:
            pipe.incr(key)
            pipe.expire(key, 2 * WINDOW_SECONDS)
            count, _ = await pipe.execute()
    except RedisError:
        # Better to serve everyone for a while than to refuse everyone
        logger.exception("Rate limit check failed")
        return
    if count > LIMITS[group]:
        retry_after = max(1, int((window + 1) * WINDOW_SECONDS - now))
        raise AppError(
            429,
            "RATE_LIMITED",
            f"Too many requests. Try again in {retry_after} seconds",
            {"limit": LIMITS[group], "window_seconds": WINDOW_SECONDS},
            headers={"Retry-After": str(retry_after)},
        )


def limit_user(group: str) -> Callable[..., object]:
    async def check(user: User) -> None:
        await check_limit(group, str(user.id))

    return check


async def limit_account(request: Request) -> None:
    # Vercel sets x-real-ip itself, so a client can't fake it there
    address = request.headers.get("x-real-ip") or (request.client.host if request.client else "")
    await check_limit("account", address)
