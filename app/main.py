import logging

from contextlib import asynccontextmanager
from fastapi import FastAPI, Response
from app.connections import pool, redis
from app.errors import ErrorResponse, add_error_handlers
from app.routers import auth, eval, orders

logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(app: FastAPI):
    await pool.open()
    yield
    await pool.close()
    await redis.aclose()


app = FastAPI(
    title="Tomato",
    version="0.1.0",
    lifespan=lifespan,
    responses={422: {"model": ErrorResponse, "description": "The request is not valid"}},
)
add_error_handlers(app)
app.include_router(auth.router)
app.include_router(orders.router)
app.include_router(eval.router)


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

