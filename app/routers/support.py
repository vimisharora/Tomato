from collections import Counter
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, StringConstraints

from app.auth import User, require_role
from app.delays import Delay
from app.errors import ErrorResponse
from app.order_rules import OrderStatus
from app.rate_limit import limit_user
from app.support import LateOrder, answer, find_order, late_orders

router = APIRouter(
    prefix="/api/support",
    tags=["support"],
    responses={status: {"model": ErrorResponse} for status in (401, 403)},
)


class AskRequest(BaseModel):
    question: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=1000),
        Field(examples=["Where is my order?"]),
    ]
    order_id: Annotated[
        UUID | None, Field(description="Leave out to ask about your latest active order")
    ] = None


class AskResponse(BaseModel):
    answer: str
    order_id: UUID
    status: OrderStatus
    eta_minutes: float | None
    delay: Delay
    source: Annotated[
        Literal["ai", "template"],
        Field(description="`template` when the AI was unavailable or its answer failed the checks"),
    ]
    tools_used: list[str]


class DelayReport(BaseModel):
    late_orders: int
    by_reason: dict[str, int]
    orders: list[LateOrder]


@router.post(
    "/ask",
    dependencies=[Depends(limit_user("support"))],
    responses={status: {"model": ErrorResponse} for status in (404, 429)},
)
async def ask(body: AskRequest, user: User) -> AskResponse:
    """Ask where an order is, or why it is late. `status` always comes from the database."""
    order_id = body.order_id or await find_order(user)
    text, facts, tools_used = await answer(body.question, order_id, user)
    return AskResponse(
        answer=text,
        order_id=order_id,
        status=facts.status,
        eta_minutes=facts.eta_minutes,
        delay=facts.delay,
        source="ai" if tools_used else "template",
        tools_used=tools_used,
    )


@router.get("/delays", dependencies=[Depends(require_role("admin"))])
async def delays() -> DelayReport:
    """For admins: late orders from the last day, and what held each one up."""
    orders = await late_orders()
    return DelayReport(
        late_orders=len(orders),
        by_reason=dict(Counter(order.reason for order in orders)),
        orders=orders,
    )
