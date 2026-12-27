from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from redis.asyncio import Redis

from app.config import settings


def new_redis() -> Redis:
    return Redis.from_url(
        settings.redis_url,
        decode_responses=True,
        socket_connect_timeout=5,
        socket_timeout=5,
    )


# Used by the API, which opens and closes them in app.main
pool = AsyncConnectionPool(
    settings.database_url,
    min_size=1,
    max_size=10,
    timeout=10,
    open=False,
    check=AsyncConnectionPool.check_connection,
    kwargs={"prepare_threshold": None},
)
redis = new_redis()


@asynccontextmanager
async def worker_connections() -> AsyncIterator[tuple[AsyncConnection, Redis]]:
    """Connections for one queue message.

    On Vercel the worker is a separate function that never runs the API's startup code.
    """
    async with (
        await AsyncConnection.connect(
            settings.database_url, autocommit=True, prepare_threshold=None, connect_timeout=5
        ) as conn,
        new_redis() as worker_redis,
    ):
        yield conn, worker_redis


def redis_key(*parts: object) -> str:
    return ":".join([settings.environment, *map(str, parts)])
