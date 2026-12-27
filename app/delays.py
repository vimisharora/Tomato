"""Works out from an order's history whether it is late, and which stage held it up."""

from datetime import UTC, datetime
from typing import Literal, NamedTuple
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from pydantic import BaseModel

from app.order_rules import OrderStatus

LATE_AFTER_MINUTES = 45

DelayReason = Literal[
    "NOT_LATE",
    "PAYMENT_PENDING",
    "RESTAURANT_SLOW",
    "NO_RIDER_AVAILABLE",
    "RIDERS_NOT_ACCEPTING",
    "RIDER_SLOW",
]

EXPLANATIONS: dict[DelayReason, str] = {
    "NOT_LATE": "The order is not late.",
    "PAYMENT_PENDING": "The payment took longer than usual to be confirmed.",
    "RESTAURANT_SLOW": "The restaurant took longer than usual to prepare the food.",
    "NO_RIDER_AVAILABLE": "It took longer than usual to find a free rider nearby.",
    "RIDERS_NOT_ACCEPTING": "Nearby riders were asked but didn't accept in time.",
    "RIDER_SLOW": "The rider took longer than usual to collect and deliver the food.",
}


class Stage(NamedTuple):
    start: str
    end: str
    expected_minutes: int  # these add up to LATE_AFTER_MINUTES
    reason: DelayReason


STAGES = (
    Stage("PLACED", "PAID", 5, "PAYMENT_PENDING"),
    Stage("PAID", "READY", 20, "RESTAURANT_SLOW"),
    Stage("READY", "RIDER_ASSIGNED", 2, "NO_RIDER_AVAILABLE"),
    Stage("RIDER_ASSIGNED", "DELIVERED", 18, "RIDER_SLOW"),
)


class Delay(BaseModel):
    minutes_since_placed: int
    minutes_late: int
    reason: DelayReason
    explanation: str


class History(BaseModel):
    order_id: UUID
    status: OrderStatus
    rider_id: UUID | None
    needs_attention: bool
    events: dict[str, datetime]  # the first time each thing happened
    offers_expired: int


def classify(history: History, now: datetime | None = None) -> Delay:
    """Blame the stage that ran furthest over its expected time."""
    events = history.events
    end = events.get("DELIVERED") or events.get("CANCELLED") or now or datetime.now(UTC)

    def minutes(start: datetime, stop: datetime) -> float:
        return (stop - start).total_seconds() / 60

    elapsed = minutes(events["PLACED"], end)
    late_by = elapsed - LATE_AFTER_MINUTES
    reason: DelayReason = "NOT_LATE"
    if late_by > 0 and history.status != "CANCELLED":
        overruns = {
            stage.reason: minutes(events[stage.start], events.get(stage.end, end))
            - stage.expected_minutes
            for stage in STAGES
            if stage.start in events
        }
        reason = max(overruns, key=overruns.__getitem__)
        if reason == "NO_RIDER_AVAILABLE" and history.offers_expired:
            reason = "RIDERS_NOT_ACCEPTING"
    return Delay(
        minutes_since_placed=int(elapsed),
        minutes_late=0 if reason == "NOT_LATE" else max(1, int(late_by)),
        reason=reason,
        explanation=EXPLANATIONS[reason],
    )


async def load_histories(conn: AsyncConnection, order_ids: list[UUID]) -> list[History]:
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            "SELECT orders.id AS order_id, status, rider_id, needs_attention,"
            " (SELECT json_object_agg(event, first_at) FROM ("
            "   SELECT event, min(created_at) AS first_at FROM order_events"
            "   WHERE order_id = orders.id GROUP BY event) AS firsts) AS events,"
            " (SELECT count(*) FROM offers"
            "   WHERE order_id = orders.id AND offers.status = 'EXPIRED') AS offers_expired"
            " FROM orders WHERE orders.id = ANY(%s) ORDER BY orders.created_at",
            (order_ids,),
        )
        return [History(**row) for row in await cursor.fetchall()]
