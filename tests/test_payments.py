import json
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from app.config import settings
from app.payments import sign
from world import assert_error


def paid(world, order_id: str) -> bool:
    row = world.db.execute("SELECT paid_at IS NOT NULL FROM orders WHERE id = %s", (order_id,))
    return row.fetchone()[0]


def test_restaurant_can_accept_only_after_payment(world):
    order_id = world.create().json()["id"]
    assert_error(world.move(order_id, "ACCEPTED", world.restaurant), 409, "PAYMENT_REQUIRED")
    assert world.pay(order_id).json() == {"received": True, "duplicate": False}
    assert world.saved(order_id) == "PLACED"
    assert world.move(order_id, "ACCEPTED", world.restaurant).status_code == 200
    assert world.events(order_id)[1] == ("PAID", "payment_provider")


def test_signature_matches_the_brief():
    # Worked out separately with:
    # printf '1700000000.{}' | openssl dgst -sha256 -hmac whsec_aiopen_r2_test
    expected = "eda78f25831215c27d265419d51a01f5fcb1ef1d4bf861a4f51732df54378fa0"
    assert sign("whsec_aiopen_r2_test", 1700000000, b"{}") == f"t=1700000000,v1={expected}"


@pytest.mark.parametrize(
    "header",
    [
        "",
        "nonsense",
        "t=,v1=",
        "t=abc,v1=00",
        f"t={int(time.time())}",
        f"t={int(time.time())},v1=" + "0" * 64,
        f"t={int(time.time())},v1=é",
        "t=" + "9" * 5000 + ",v1=00",
    ],
)
def test_bad_signatures_are_refused(world, header):
    order_id = world.create().json()["id"]
    body = json.dumps(
        {"id": "x", "type": "payment.succeeded", "data": {"order_id": order_id, "amount": 250.5}}
    ).encode()
    response = world.client.post(
        "/api/payments/webhook", content=body, headers={"X-Signature": header.encode()}
    )
    assert_error(response, 401, "INVALID_SIGNATURE")
    assert not paid(world, order_id)


def test_changed_body_and_wrong_secret_are_refused(world):
    order_id = world.create().json()["id"]
    body = json.dumps(
        {"id": "x", "type": "payment.succeeded", "data": {"order_id": order_id, "amount": 250.5}}
    ).encode()
    now = int(time.time())
    good = sign(settings.payment_webhook_secret, now, body)
    assert_error(world.send_event(body + b" ", good), 401, "INVALID_SIGNATURE")
    assert_error(world.send_event(body, sign("wrong", now, body)), 401, "INVALID_SIGNATURE")
    # The time is signed too, so it can't be refreshed
    refreshed = good.replace(f"t={now}", f"t={now + 1}")
    assert_error(world.send_event(body, refreshed), 401, "INVALID_SIGNATURE")
    assert world.client.post("/api/payments/webhook", content=body).status_code == 401
    assert not paid(world, order_id)


@pytest.mark.parametrize("age", [301, 86400, -301])
def test_old_and_future_events_are_refused(world, age):
    order_id = world.create().json()["id"]
    body = json.dumps(
        {"id": "x", "type": "payment.succeeded", "data": {"order_id": order_id, "amount": 250.5}}
    ).encode()
    response = world.send_event(body, sent_at=time.time() - age)
    assert_error(response, 401, "SIGNATURE_EXPIRED")
    assert not paid(world, order_id)


def test_ten_copies_at_once_pay_once(world):
    order_id, event_id = world.create().json()["id"], uuid4().hex
    with ThreadPoolExecutor(10) as threads:
        responses = list(threads.map(lambda _: world.pay(order_id, event_id), range(10)))
    assert [response.status_code for response in responses] == [200] * 10
    assert sorted(response.json()["duplicate"] for response in responses) == [False] + [True] * 9
    assert world.events(order_id).count(("PAID", "payment_provider")) == 1


def test_second_event_for_a_paid_order_changes_nothing(world):
    order_id = world.create().json()["id"]
    assert world.pay(order_id).status_code == world.pay(order_id).status_code == 200
    assert world.events(order_id).count(("PAID", "payment_provider")) == 1


def test_wrong_amount_and_unknown_order(world):
    order_id, event_id = world.create().json()["id"], uuid4().hex
    assert_error(world.pay(order_id, event_id, amount=1), 409, "AMOUNT_MISMATCH")
    assert not paid(world, order_id)
    assert world.pay(order_id, event_id).json()["duplicate"] is False  # the id wasn't used up
    assert_error(world.pay(str(uuid4())), 404, "ORDER_NOT_FOUND")


def test_payment_after_cancelling_asks_for_a_refund(world):
    order_id = world.create().json()["id"]
    world.move(order_id, "CANCELLED", world.customer)
    assert world.pay(order_id).status_code == 200
    order = world.read(order_id, world.customer).json()
    assert (order["status"], order["refund_due"]) == ("CANCELLED", True)


def test_other_events_are_acknowledged_and_broken_ones_refused(world):
    assert world.send_event(b'{"id": "1", "type": "payment.failed"}').status_code == 200
    assert_error(world.send_event(b"not json"), 422, "VALIDATION_ERROR")
    broken = b'{"id": "1", "type": "payment.succeeded", "data": {"order_id": "x"}}'
    assert_error(world.send_event(broken), 422, "VALIDATION_ERROR")


def test_nothing_is_accepted_without_a_secret(world, monkeypatch):
    order_id = world.create().json()["id"]
    monkeypatch.setattr(settings, "payment_webhook_secret", "")
    body = json.dumps(
        {"id": "x", "type": "payment.succeeded", "data": {"order_id": order_id, "amount": 250.5}}
    ).encode()
    response = world.send_event(body, sign("", int(time.time()), body))
    assert_error(response, 503, "PAYMENTS_NOT_CONFIGURED")
