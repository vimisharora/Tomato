from psycopg_pool import AsyncConnectionPool
from redis.asyncio import Redis

from app.config import settings

pool = AsyncConnectionPool(
    settings.database_url,
    min_size=1,
    max_size=5,
    timeout=5,
    open=False,
    check=AsyncConnectionPool.check_connection,
    kwargs={"prepare_threshold": None},
)

redis = Redis.from_url(
    settings.redis_url,
    decode_responses=True,
    socket_connect_timeout=5,
    socket_timeout=5,
)