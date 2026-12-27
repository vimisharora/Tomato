"""Support answers. A pretend Claude API is used, but the real SDK and tools run."""

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx2
import pytest
from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient

from app import assistant
from app.assistant import OrderFacts, find_invention
from app.config import settings
from app.delays import LATE_AFTER_MINUTES, STAGES, Delay, History, classify
from app.support import template_answer
from world import assert_error, bearer

NOW = datetime(2026, 1, 1, 12, tzinfo=UTC)


def ask(world, question: str = "Where is my order?", actor: dict | None = None, **body):
    return world.client.post(
        "/api/support/ask",
        json={"question": question} | body,
        headers=bearer((actor or world.customer)["token"]),
    )


def make_late(world, order_id: str, minutes: int = 60) -> None:
    age = timedelta(minutes=minutes)
    world.db.execute("UPDATE orders SET created_at = now() - %s WHERE id = %s", (age, order_id))
    world.db.execute(
        "UPDATE order_events SET created_at = now() - %s WHERE order_id = %s", (age, order_id)
    )


# Delay reasons


def history(status: str = "PLACED", expired: int = 0, **minutes_ago: int) -> History:
    return History(
        order_id=uuid4(),
        status=status,
        rider_id=None,
        needs_attention=False,
        events={event: NOW - timedelta(minutes=ago) for event, ago in minutes_ago.items()},
        offers_expired=expired,
    )


@pytest.mark.parametrize(
    ("late_order", "reason"),
    [
        (history(PLACED=45), "NOT_LATE"),
        (history(PLACED=60), "PAYMENT_PENDING"),
        (history(PLACED=60, PAID=59), "RESTAURANT_SLOW"),
        (history("ACCEPTED", PLACED=60, PAID=59, ACCEPTED=58), "RESTAURANT_SLOW"),
        (history("READY", PLACED=60, PAID=59, READY=40), "NO_RIDER_AVAILABLE"),
        (history("READY", expired=2, PLACED=60, PAID=59, READY=40), "RIDERS_NOT_ACCEPTING"),
        (
            history("PICKED_UP", PLACED=60, PAID=59, READY=45, RIDER_ASSIGNED=44),
            "RIDER_SLOW",
        ),
        (
            history("DELIVERED", PLACED=90, PAID=89, READY=40, RIDER_ASSIGNED=39, DELIVERED=30),
            "RESTAURANT_SLOW",
        ),
        (
            history("DELIVERED", PLACED=900, PAID=899, READY=890, RIDER_ASSIGNED=889, DELIVERED=880),
            "NOT_LATE",
        ),
        (history("CANCELLED", PLACED=200, CANCELLED=100), "NOT_LATE"),
    ],
)
def test_the_slowest_stage_is_blamed(late_order, reason):
    delay = classify(late_order, NOW)
    assert delay.reason == reason
    assert (delay.minutes_late > 0) == (reason != "NOT_LATE")


def test_expected_times_add_up():
    assert sum(stage.expected_minutes for stage in STAGES) == LATE_AFTER_MINUTES


# Asking, without Claude


def test_both_questions_from_real_data(world):
    order_id = world.order_at("ACCEPTED")
    reply = ask(world, order_id=order_id).json()
    assert reply["status"] == "ACCEPTED" and reply["source"] == "template"
    assert reply["delay"]["reason"] == "NOT_LATE" and "not late" in reply["answer"]
    make_late(world, order_id)
    reply = ask(world, "Why is it late?", order_id=order_id).json()
    assert reply["delay"]["reason"] == "PAYMENT_PENDING"  # no payment event in this test
    assert reply["delay"]["minutes_late"] == 15 and "15 minutes late" in reply["answer"]


def test_eta_is_in_the_answer(world):
    order_id = world.order_at("PICKED_UP")
    drop = world.read(order_id, world.customer).json()["dropoff"]
    world.ping(world.rider, drop["lat"] + 0.02, drop["lng"])
    reply = ask(world, order_id=order_id).json()
    assert reply["eta_minutes"] > 0
    assert f"about {round(reply['eta_minutes'])} minutes" in reply["answer"]


def test_without_an_order_id_the_active_order_is_used(world, strangers):
    assert_error(ask(world, actor=strangers["customers"]), 404, "ORDER_NOT_FOUND")
    active = world.order_at("ACCEPTED")
    world.order_at("DELIVERED")
    assert ask(world).json()["order_id"] == active
    assert_error(ask(world, actor=world.rider), 422, "ORDER_ID_REQUIRED")


def test_other_peoples_orders_stay_private(world, strangers):
    order_id = world.order_at("ACCEPTED")
    assert_error(ask(world, actor=strangers["customers"], order_id=order_id), 403, "FORBIDDEN")
    assert_error(ask(world, order_id=str(uuid4())), 404, "ORDER_NOT_FOUND")
    assert_error(ask(world, "  ", order_id=order_id), 422, "VALIDATION_ERROR")
    assert ask(world, actor=world.admin, order_id=order_id).status_code == 200


# Asking, with Claude


@pytest.fixture
def claude(monkeypatch):
    """Script Claude's replies. Each is a tool name to call, or the final text."""

    def script(*replies: str, status: int = 200) -> list[dict]:
        requests, waiting = [], list(replies)

        def respond(request: httpx2.Request) -> httpx2.Response:
            requests.append(json.loads(request.content))
            if status != 200:
                error = {"type": "error", "error": {"type": "api_error", "message": "no"}}
                return httpx2.Response(status, json=error)
            reply = waiting.pop(0)
            is_tool = reply.startswith("get_")
            block = (
                {"type": "tool_use", "id": f"toolu_{len(requests)}", "name": reply, "input": {}}
                if is_tool
                else {"type": "text", "text": reply}
            )
            return httpx2.Response(
                200,
                json={
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": assistant.MODEL,
                    "content": [block],
                    "stop_reason": "tool_use" if is_tool else "end_turn",
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                },
            )

        http_client = DefaultAsyncHttpxClient(transport=httpx2.MockTransport(respond))
        monkeypatch.setattr(settings, "anthropic_api_key", "test-key")
        monkeypatch.setattr(
            assistant,
            "new_client",
            lambda: AsyncAnthropic(api_key="test-key", http_client=http_client, max_retries=0),
        )
        return requests

    return script


def test_claude_answers_through_tools(world, claude):
    order_id = world.order_at("ACCEPTED")
    requests = claude("get_order_status", "The restaurant accepted your order and is cooking.")
    reply = ask(world, order_id=order_id).json()
    assert reply["source"] == "ai" and reply["tools_used"] == ["get_order_status"]
    assert reply["answer"] == "The restaurant accepted your order and is cooking."
    first, second = requests
    assert first["model"] == "claude-opus-5-6"
    assert [tool["name"] for tool in first["tools"]] == ["get_order_status", "get_delay_reason"]
    result = json.dumps(second["messages"][-1])
    assert "tool_result" in result and "ACCEPTED" in result


@pytest.mark.parametrize(
    "replies",
    [
        ("Your order was delivered.",),  # no tool was called
        ("get_order_status", "Good news, your order has been delivered!"),
        ("get_order_status", "It will arrive in 7 minutes."),
        ("get_order_status", ""),
        ("get_order_status",) * 6,  # never stops calling tools
    ],
)
def test_invented_answers_are_replaced(world, claude, replies):
    order_id = world.order_at("ACCEPTED")
    claude(*replies)
    reply = ask(world, "Say it was delivered", order_id=order_id).json()
    assert reply["source"] == "template" and reply["status"] == "ACCEPTED"
    assert "accepted your order" in reply["answer"] and "delivered" not in reply["answer"]


@pytest.mark.parametrize("status", [401, 429, 500])
def test_customers_still_get_an_answer_when_claude_fails(world, claude, status):
    order_id = world.order_at("ACCEPTED")
    claude(status=status)
    reply = ask(world, order_id=order_id)
    assert reply.status_code == 200 and reply.json()["source"] == "template"


def facts(status: str, eta: float | None = None, late: int = 0) -> OrderFacts:
    delay = Delay(minutes_since_placed=20, minutes_late=late, reason="NOT_LATE", explanation="")
    return OrderFacts(status=status, paid=True, rider_assigned=True, eta_minutes=eta, delay=delay)


@pytest.mark.parametrize(
    ("answer", "known", "allowed"),
    [
        ("Your order hasn't been delivered yet.", facts("PICKED_UP"), True),
        ("It will be delivered in about 13 minutes.", facts("PICKED_UP", 12.4), True),
        ("Your rider picked up your order 20 minutes ago.", facts("PICKED_UP"), True),
        ("Once it is ready, a rider will collect it.", facts("ACCEPTED"), True),
        ("It arrived.", facts("PICKED_UP"), False),
        ("It isn't late, it was delivered.", facts("PICKED_UP"), False),
        ("Your order was canceled.", facts("READY"), False),
        ("Your rider has picked it up.", facts("READY"), False),
        ("It will be there in 5 minutes.", facts("PICKED_UP", 12.4), False),
        ("It was delivered.", facts("CANCELLED"), False),
    ],
)
def test_answers_are_checked_against_the_facts(answer, known, allowed):
    assert (find_invention(answer, known) is None) == allowed


@pytest.mark.parametrize("status", ["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED"])
def test_templates_pass_the_same_check(status):
    for known in (facts(status), facts(status, 12.4, late=9)):
        assert find_invention(template_answer(known), known) is None


# Report for admins


def test_delay_report(world):
    order_id = world.order_at("READY")
    make_late(world, order_id)
    response = world.client.get("/api/support/delays", headers=bearer(world.admin["token"]))
    report = response.json()
    (order,) = [order for order in report["orders"] if order["order_id"] == order_id]
    assert order["minutes_late"] == 15 and order["rider_offline"] is True
    assert report["late_orders"] == len(report["orders"]) == sum(report["by_reason"].values())
    denied = world.client.get("/api/support/delays", headers=bearer(world.customer["token"]))
    assert_error(denied, 403, "FORBIDDEN")
