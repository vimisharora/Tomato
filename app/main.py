import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response
from fastapi.responses import RedirectResponse

from app.connections import pool, redis
from app.errors import ErrorResponse, add_error_handlers
from app.queue import local_queue
from app.routers import auth, eval, orders, payments, riders, support

logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(app: FastAPI):
    await pool.open()
    async with local_queue():
        yield
    await pool.close()
    await redis.aclose()


app = FastAPI(
    title="Tomato",
    version="1.0.0",
    description=(
        "Backend for a food delivery service.\n\n"
        "1. Get tokens from `POST /api/eval/actors`, or register and log in.\n"
        "2. Click **Authorize** and paste a customer's token, then create an order.\n"
        "3. Send a signed payment event, or run `scripts/pay.py`.\n"
        "4. As the restaurant, set the status to `ACCEPTED`, then `READY`.\n"
        "5. As a rider who has sent a location, list your offers and accept one.\n\n"
        "Every error looks like `{\"error\": {\"code\", \"message\", \"details\"}}`."
    ),
    lifespan=lifespan,
    responses={422: {"model": ErrorResponse, "description": "The request is not valid"}},
)
add_error_handlers(app)
app.include_router(auth.router)
app.include_router(orders.router)
app.include_router(payments.router)
app.include_router(riders.router)
app.include_router(support.router)
app.include_router(eval.router)


@app.get("/", include_in_schema=False)
async def home() -> RedirectResponse:
    return RedirectResponse("/docs")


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

