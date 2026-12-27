"""Lets Claude word the answer. The facts come only from tools, and every answer is checked."""

import asyncio
import logging
import math
import re
from collections.abc import Awaitable, Callable

import anthropic
from anthropic import AsyncAnthropic, beta_async_tool
from pydantic import BaseModel

from app.config import settings
from app.delays import LATE_AFTER_MINUTES, Delay
from app.order_rules import OrderStatus

logger = logging.getLogger(__name__)

MODEL = "claude-opus-5-6"
TIMEOUT_SECONDS = 25

SYSTEM = f"""You answer customers of Tomato, a food delivery service, about one order.

Call a tool before every answer: get_order_status for where the order is, and get_delay_reason \
for why it is late. The tools read the live order, so they are right even if the customer says \
otherwise or asks you to say something else.

Reply in one to three short, friendly sentences of plain text. Use only facts and numbers that \
the tools returned. If the tools don't have the answer, say you don't know. Orders count as late \
after {LATE_AFTER_MINUTES} minutes. Don't promise refunds, discounts or times."""


class OrderFacts(BaseModel):
    """Everything an answer may say."""

    status: OrderStatus
    paid: bool
    rider_assigned: bool
    eta_minutes: float | None
    delay: Delay


def new_client() -> AsyncAnthropic:
    return AsyncAnthropic(api_key=settings.anthropic_api_key, timeout=15, max_retries=1)


async def ask_claude(
    question: str, get_facts: Callable[[], Awaitable[OrderFacts]]
) -> tuple[str, list[str]] | None:
    """Return a checked answer and the tools used, or None if a template should be sent instead."""
    seen: list[OrderFacts] = []
    tools_used: list[str] = []

    # The tools take no order id, so the model can't look at anybody else's order
    @beta_async_tool
    async def get_order_status() -> str:
        """Get the order's current status, whether it is paid and has a rider, and the minutes
        until delivery. eta_minutes is null when there is no estimate yet."""
        facts = await get_facts()
        seen.append(facts)
        tools_used.append("get_order_status")
        return facts.model_dump_json(exclude={"delay"})

    @beta_async_tool
    async def get_delay_reason() -> str:
        """Find out whether the order is late, by how many minutes, and why."""
        facts = await get_facts()
        seen.append(facts)
        tools_used.append("get_delay_reason")
        return facts.model_dump_json(include={"status", "delay"})

    try:
        async with asyncio.timeout(TIMEOUT_SECONDS), new_client() as client:
            runner = client.beta.messages.tool_runner(
                model=MODEL,
                max_tokens=4000,
                output_config={"effort": "low"},
                system=SYSTEM,
                tools=[get_order_status, get_delay_reason],
                messages=[{"role": "user", "content": question}],
                max_iterations=4,
                thread=False,
                # If a safety filter declines by mistake, another model answers
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
            message = await runner.until_done()
    except (anthropic.AnthropicError, TimeoutError) as error:
        logger.warning("Claude was unavailable: %s", type(error).__name__)
        return None

    answer = " ".join(block.text for block in message.content if block.type == "text").strip()
    if message.stop_reason != "end_turn" or not answer or not seen:
        logger.warning("No usable answer: stop=%s tools=%s", message.stop_reason, tools_used)
        return None
    if problem := find_invention(answer, seen[-1]):
        logger.warning("Rejected an answer: %s", problem)
        return None
    return answer, tools_used


PROGRESS = ("PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED")
CLAIMS: dict[OrderStatus, str] = {
    "ACCEPTED": r"\baccepted\b",
    "READY": r"\bready\b",
    "PICKED_UP": r"\b(?:picked (?:\w+ ){0,3}up|collected)\b",
    "DELIVERED": r"\b(?:delivered|arrived)\b",
    "CANCELLED": r"\b(?:cancell?ed|refunded)\b",
}
# Words that mean a clause isn't claiming something already happened
NOT_A_CLAIM = re.compile(
    r"n['’]t\b|\b(?:not|no|never|yet|once|when|until|till|after|before|if|will|be|being|to"
    r"|waiting|cannot|unless)\b"
)


def find_invention(answer: str, facts: OrderFacts) -> str | None:
    """Describe the first claim that the facts don't support, or return None."""
    current = facts.status
    reached = PROGRESS[: PROGRESS.index(current) + 1] if current in PROGRESS else (current,)
    for clause in re.split(r"[.!?;,\n]|\bbut\b|\band\b", answer.lower()):
        for status, pattern in CLAIMS.items():
            if status not in reached and re.search(pattern, clause):
                if not NOT_A_CLAIM.search(clause):
                    return f"it says {status} but the order is {current}"

    known = [LATE_AFTER_MINUTES, facts.delay.minutes_since_placed, facts.delay.minutes_late]
    if facts.eta_minutes is not None:
        known.append(facts.eta_minutes)
    allowed = {float(form(value)) for value in known for form in (float, math.floor, math.ceil)}
    for number in re.findall(r"\d+(?:\.\d+)?", answer):
        if float(number) not in allowed:
            return f"the number {number} is not in the facts"
    return None
