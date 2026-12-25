import logging
import time

from contextlib import asynccontextmanager
from fastapi import FastAPI, Response
from vercel.queue import send
from app.connections import pool, redis

logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(app: FastAPI):
    await pool.open()
    yield
    await pool.close()
    await redis.aclose()


app = FastAPI(title="Tomato", version="0.1.0", lifespan=lifespan)


@app.get("/health")
async def health(response: Response) -> dict[str, str]:
    checks = {"postgres": "ok", "redis": "ok"}

    try:
        async with pool.connection() as conn:
            await conn.execute("SELECT 1")
    except Exception:
        logger.exception("Postgres check failed")
        checks["postgres"] = "error"

    try:
        await redis.ping()
    except Exception:
        logger.exception("Redis check failed")
        checks["redis"] = "error"

    healthy = all(value == "ok" for value in checks.values())
    if not healthy:
        response.status_code = 503
    return {"status": "ok" if healthy else "error", **checks}


# Temporary: remove in A11
@app.post("/debug/queue", include_in_schema=False)
async def debug_queue(delay: int = 0) -> dict[str, str | None]:
    message_id = await send("dispatch", {"sent_at": time.time()}, delay=delay)
    return {"message_id": message_id}
