"""Answers questions about an order from its real data."""

from uuid import UUID

from redis.exceptions import RedisError

from app.assistant import OrderFacts, ask_claude
from app.auth import CurrentUser
from app.config import settings
from app.connections import pool, redis
from app.delays import LATE_AFTER_MINUTES, Delay, classify, load_histories
from app.errors import AppError
from app.locations import silent_riders
from app.orders import read_order

WHERE = {
    "PLACED": "Your order has been placed",
    "ACCEPTED": "The restaurant has accepted your order and is preparing it",
    "READY": "Your food is ready",
    "PICKED_UP": "Your rider has picked up your order and is on the way",
    "DELIVERED": "Your order has been delivered",
    "CANCELLED": "Your order was cancelled",
}


def template_answer(facts: OrderFacts) -> str:
    """The same facts in fixed words, for when Claude is unavailable or its answer is rejected."""
    where = WHERE[facts.status]
    if facts.status == "PLACED":
        where += (
            " and the restaurant hasn't accepted it yet"
            if facts.paid
            else " and is waiting for payment"
        )
    elif facts.status == "READY":
        where += (
            " and a rider is on the way to collect it"
            if facts.rider_assigned
            else " and we are finding a rider"
        )
    sentences = [where + "."]
    if facts.eta_minutes is not None:
        minutes = max(1, round(facts.eta_minutes))
        sentences.append(f"It should arrive in about {minutes} minute{'s'[: minutes != 1]}.")
    if facts.delay.minutes_late:
        late = facts.delay.minutes_late
        verb = "arrived" if facts.status == "DELIVERED" else "is"
        sentences.append(f"It {verb} {late} minute{'s'[: late != 1]} late.")
        sentences.append(facts.delay.explanation)
    elif facts.status != "CANCELLED":
        sentences.append("It is not late.")
    return " ".join(sentences)


async def find_order(user: CurrentUser) -> UUID:
    """The customer's latest active order, or their latest order if none is active."""
    if user.role != "customer":
        raise AppError(422, "ORDER_ID_REQUIRED", "Send the order_id you are asking about")
    async with pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT id FROM orders WHERE customer_id = %s"
            " ORDER BY status IN ('DELIVERED', 'CANCELLED'), created_at DESC LIMIT 1",
            (user.id,),
        )
        row = await cursor.fetchone()
    if row is None:
        raise AppError(404, "ORDER_NOT_FOUND", "You don't have any orders yet")
    return row[0]


async def get_facts(order_id: UUID, user: CurrentUser) -> OrderFacts:
    order = await read_order(order_id, user)  # also refuses other people's orders
    async with pool.connection() as conn:
        (history,) = await load_histories(conn, [order_id])
    return OrderFacts(
        status=order.status,
        paid=order.paid_at is not None,
        rider_assigned=order.rider_id is not None,
        eta_minutes=order.eta_minutes,
        delay=classify(history),
    )


async def answer(
    question: str, order_id: UUID, user: CurrentUser
) -> tuple[str, OrderFacts, list[str]]:
    """Return the answer, the facts behind it, and the tools Claude used (none for a template)."""
    facts = await get_facts(order_id, user)
    if settings.anthropic_api_key:
        reply = await ask_claude(question, lambda: get_facts(order_id, user))
        if reply is not None:
            return reply[0], facts, reply[1]
    return template_answer(facts), facts, []


class LateOrder(Delay):
    order_id: UUID
    status: str
    needs_attention: bool
    rider_offline: bool


async def late_orders() -> list[LateOrder]:
    """Orders late now, or delivered late in the last day. The most late come first."""
    async with pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT id FROM orders WHERE status <> 'CANCELLED'"
            " AND CASE WHEN status = 'DELIVERED' THEN updated_at ELSE now() END - created_at"
            "   > make_interval(mins => %s)"
            " AND (status <> 'DELIVERED' OR updated_at > now() - interval '1 day')"
            " ORDER BY created_at DESC LIMIT 500",
            (LATE_AFTER_MINUTES,),
        )
        ids = [order_id for (order_id,) in await cursor.fetchall()]
        histories = await load_histories(conn, ids)
    working = {
        history.rider_id
        for history in histories
        if history.rider_id is not None and history.status in ("READY", "PICKED_UP")
    }
    try:
        silent = await silent_riders(redis, list(working))
    except RedisError:
        silent = set()
    orders = [
        LateOrder(
            **classify(history).model_dump(),
            order_id=history.order_id,
            status=history.status,
            needs_attention=history.needs_attention,
            rider_offline=history.rider_id in silent,
        )
        for history in histories
    ]
    return sorted(orders, key=lambda order: order.minutes_late, reverse=True)
