"""Dispatch rules and races. The worker runs for real, but only when a test says so."""

import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from app import dispatch, queue
from app.config import settings
from world import assert_error, bearer, work


def at_once(calls: list) -> list:
    with ThreadPoolExecutor(len(calls)) as threads:
        return [future.result() for future in [threads.submit(call) for call in calls]]


def expiry(offer: dict) -> dict:
    return dispatch.offer_expiry_message(offer["offer_id"])


def test_ready_only_queues_the_work(world, queued):
    world.ping_at_km(world.rider, 1)
    order_id = world.ready_order()
    assert queued == [(dispatch.dispatch_message(order_id), 0)]
    assert world.offers(world.rider) == []  # no rider is chosen inside the request


def test_nearest_free_rider_gets_the_offer(world, queued):
    world.ping_at_km(world.rider, 2)
    world.ping_at_km(world.other_rider, 1)
    order_id = world.ready_order()
    work(dispatch.dispatch_message(order_id))
    (offer,) = world.offers(world.other_rider)
    assert set(offer) == {"offer_id", "order_id"} and offer["order_id"] == order_id
    assert world.offers(world.rider) == []
    assert world.load(world.other_rider) == 1
    assert queued[-1] == (expiry(offer), 30)


def test_full_rider_is_skipped(world):
    world.ping_at_km(world.rider, 1)
    world.ping_at_km(world.other_rider, 2)
    world.db.execute("UPDATE riders SET load = capacity WHERE id = %s", (world.rider["id"],))
    work(dispatch.dispatch_message(world.ready_order()))
    assert world.offers(world.rider) == [] and len(world.offers(world.other_rider)) == 1


def test_accepting_assigns_the_rider(world):
    world.ping_at_km(world.rider, 1)
    order_id = world.ready_order()
    work(dispatch.dispatch_message(order_id))
    (offer,) = world.offers(world.rider)
    response = world.accept(world.rider, offer["offer_id"])
    assert response.status_code == 200 and response.json()["order_id"] == order_id
    assert world.read(order_id, world.rider).json()["rider_id"] == world.rider["id"]
    assert world.offers(world.rider) == []
    assert world.accept(world.rider, offer["offer_id"]).status_code == 200  # a repeat is harmless
    assert world.events(order_id)[-1] == ("RIDER_ASSIGNED", "rider")
    # Accepting used the slot that the offer already held
    assert world.load(world.rider) == 1
    # A late expiry message changes nothing
    work(expiry(offer))
    assert world.load(world.rider) == 1


def test_who_can_accept(world):
    world.ping_at_km(world.rider, 1)
    order_id = world.ready_order()
    work(dispatch.dispatch_message(order_id))
    offer_id = world.offers(world.rider)[0]["offer_id"]
    assert_error(world.accept(world.other_rider, offer_id), 403, "FORBIDDEN")
    assert_error(world.accept(world.other_rider, offer_id, world.rider["id"]), 403, "FORBIDDEN")
    assert_error(world.accept(world.customer, offer_id, world.rider["id"]), 403, "FORBIDDEN")
    assert_error(world.accept(world.rider, str(uuid4())), 404, "OFFER_NOT_FOUND")
    response = world.client.get(
        f"/api/riders/{world.rider['id']}/offers", headers=bearer(world.other_rider["token"])
    )
    assert_error(response, 403, "FORBIDDEN")


def test_ignored_offer_moves_to_the_next_rider(world):
    world.ping_at_km(world.rider, 1)
    world.ping_at_km(world.other_rider, 2)
    order_id = world.ready_order()
    work(dispatch.dispatch_message(order_id))
    (offer,) = world.offers(world.rider)
    world.end_offer_time(order_id)
    assert world.offers(world.rider) == []  # hidden even before the worker runs
    assert_error(world.accept(world.rider, offer["offer_id"]), 409, "OFFER_EXPIRED")
    work(expiry(offer))
    assert world.load(world.rider) == 0 and world.load(world.other_rider) == 1
    assert [o["order_id"] for o in world.offers(world.other_rider)] == [order_id]
    assert_error(world.accept(world.rider, offer["offer_id"]), 409, "OFFER_EXPIRED")


def test_early_expiry_message_waits(world, queued):
    world.ping_at_km(world.rider, 1)
    order_id = world.ready_order()
    work(dispatch.dispatch_message(order_id))
    (offer,) = world.offers(world.rider)
    work(expiry(offer))
    assert world.offers(world.rider) == [offer]
    message, delay = queued[-1]
    assert message == expiry(offer) and 25 < delay <= 30


def test_everyone_is_asked_again_after_a_full_round(world):
    world.ping_at_km(world.rider, 1)
    world.ping_at_km(world.other_rider, 2)
    order_id = world.ready_order()
    asked = []
    work(dispatch.dispatch_message(order_id))
    for _ in range(4):
        for rider in (world.rider, world.other_rider):
            for offer in world.offers(rider):
                asked.append(rider["id"])
                world.end_offer_time(order_id)
                work(expiry(offer))
    first, second = world.rider["id"], world.other_rider["id"]
    assert asked[:4] == [first, second, first, second]
    flagged = world.db.execute("SELECT needs_attention FROM orders WHERE id = %s", (order_id,))
    assert flagged.fetchone() == (True,)


def test_no_rider_means_one_retry_later(world, queued):
    order_id = world.ready_order()
    message = dispatch.dispatch_message(order_id)
    queued.clear()
    work(message)
    assert queued == [(message, settings.dispatch_retry_seconds)]
    work(message)  # an extra run doesn't start a second chain of retries
    assert len(queued) == 1
    world.ping_at_km(world.rider, 6)
    work(message)
    assert len(world.offers(world.rider)) == 1


def test_far_and_silent_riders_are_not_asked(world):
    world.ping_at_km(world.rider, 11)
    order_id = world.ready_order()
    work(dispatch.dispatch_message(order_id))
    assert world.count_offers(order_id, "PENDING") == 0


def test_delivery_frees_the_slot_for_the_longest_waiting_order(world, queued):
    world.db.execute("UPDATE riders SET capacity = 1 WHERE id = %s", (world.rider["id"],))
    world.ping_at_km(world.rider, 1)
    first, second, third = (world.ready_order() for _ in range(3))
    for order_id in (first, second, third):
        work(dispatch.dispatch_message(order_id))
    world.accept(world.rider, world.offers(world.rider)[0]["offer_id"])
    assert world.move(first, "PICKED_UP", world.rider).status_code == 200
    assert world.move(first, "DELIVERED", world.rider).status_code == 200
    assert world.load(world.rider) == 0
    assert queued[-1] == (dispatch.slot_freed_message(world.rider["id"]), 0)
    work(queued[-1][0])
    assert [offer["order_id"] for offer in world.offers(world.rider)] == [second]


def test_order_with_a_lost_message_is_recovered(world):
    world.ping_at_km(world.rider, 1)
    order_id = world.ready_order()
    # Well overdue, so it comes before anything other tests left behind
    world.db.execute(
        "UPDATE orders SET dispatch_due_at = now() - interval '1 day' WHERE id = %s", (order_id,)
    )
    work(dispatch.slot_freed_message(uuid4()))  # any other message
    assert [offer["order_id"] for offer in world.offers(world.rider)] == [order_id]


def test_ready_succeeds_when_the_queue_is_down(world, monkeypatch):
    async def broken(message: dict, delay: int = 0) -> None:
        raise ConnectionError

    monkeypatch.setattr(queue, "publish", broken)
    order_id = world.ready_order()
    assert world.saved(order_id) == "READY"


def test_unknown_messages_are_ignored():
    work({"kind": "nonsense"}, {}, dispatch.offer_expiry_message(uuid4()))


# Races


def test_race_twenty_accepts_for_one_offer(world):
    world.ping_at_km(world.rider, 1)
    order_id = world.ready_order()
    work(dispatch.dispatch_message(order_id))
    offer_id = world.offers(world.rider)[0]["offer_id"]
    calls = [lambda: world.accept(world.rider, offer_id)] * 20
    calls += [lambda: world.accept(world.other_rider, offer_id)] * 5
    codes = [response.status_code for response in at_once(calls)]
    assert codes == [200] * 20 + [403] * 5
    assert world.count_offers(order_id, "ACCEPTED") == 1
    assert world.events(order_id).count(("RIDER_ASSIGNED", "rider")) == 1
    assert world.load(world.rider) == 1


def test_race_many_orders_never_exceed_capacity(world):
    world.ping_at_km(world.rider, 1)
    world.ping_at_km(world.other_rider, 2)
    orders = [world.ready_order() for _ in range(12)]
    work(*(dispatch.dispatch_message(order_id) for order_id in orders))
    for rider in (world.rider, world.other_rider):
        assert world.load(rider) == 2 and len(world.offers(rider)) == 2
    assert sum(world.count_offers(order_id, "PENDING") for order_id in orders) == 4


def test_race_repeated_messages_make_one_offer(world):
    world.ping_at_km(world.rider, 1)
    world.ping_at_km(world.other_rider, 2)
    order_id = world.ready_order()
    work(*[dispatch.dispatch_message(order_id)] * 12)
    assert world.count_offers(order_id, "PENDING") == 1
    assert (world.load(world.rider), world.load(world.other_rider)) == (1, 0)


def test_race_repeated_expiry_frees_one_slot(world):
    world.ping_at_km(world.rider, 1)
    kept, ignored = world.ready_order(), world.ready_order()
    work(dispatch.dispatch_message(kept))
    work(dispatch.dispatch_message(ignored))
    offers = {offer["order_id"]: offer for offer in world.offers(world.rider)}
    world.ping_at_km(world.other_rider, 2)
    world.end_offer_time(ignored)
    work(*[expiry(offers[ignored])] * 12)
    assert (world.load(world.rider), world.load(world.other_rider)) == (1, 1)
    assert world.count_offers(ignored, "EXPIRED") == 1
    assert world.count_offers(ignored, "PENDING") == 1


@pytest.mark.parametrize("attempt", range(5))
def test_race_accept_against_expiry(world, attempt):
    """The offer runs out while both are in flight. One wins, and the slot is counted once."""
    world.ping_at_km(world.rider, 1)
    world.ping_at_km(world.other_rider, 2)
    order_id = world.ready_order()
    work(dispatch.dispatch_message(order_id))
    (offer,) = world.offers(world.rider)
    world.db.execute(
        "UPDATE offers SET expires_at = clock_timestamp() + interval '15 milliseconds'"
        " WHERE id = %s",
        (offer["offer_id"],),
    )
    calls = [lambda: world.accept(world.rider, offer["offer_id"])] * 5
    *responses, _ = at_once([*calls, lambda: work(*[expiry(offer)] * 5)])
    won = any(response.status_code == 200 for response in responses)
    work(expiry(offer))  # the message that arrives after the offer has certainly run out
    rider_id = world.read(order_id, world.customer).json()["rider_id"]
    if won:
        assert rider_id == world.rider["id"]
        assert (world.load(world.rider), world.load(world.other_rider)) == (1, 0)
    else:
        assert rider_id is None
        assert (world.load(world.rider), world.load(world.other_rider)) == (0, 1)
    assert world.count_offers(order_id, "ACCEPTED") == int(won)


def test_accept_waits_its_turn_then_checks_again(world):
    """The worker is expiring the offer when the accept arrives, so the accept must lose."""
    world.ping_at_km(world.rider, 1)
    order_id = world.ready_order()
    work(dispatch.dispatch_message(order_id))
    (offer,) = world.offers(world.rider)
    with ThreadPoolExecutor(1) as threads:
        with world.db.transaction():
            world.db.execute("SELECT 1 FROM orders WHERE id = %s FOR UPDATE", (order_id,))
            accept = threads.submit(world.accept, world.rider, offer["offer_id"])
            time.sleep(0.3)
            assert not accept.done()
            world.db.execute(
                "UPDATE offers SET status = 'EXPIRED' WHERE id = %s", (offer["offer_id"],)
            )
        assert_error(accept.result(timeout=5), 409, "OFFER_EXPIRED")
    assert world.read(order_id, world.customer).json()["rider_id"] is None


def test_race_riders_accept_different_offers_for_one_order(world):
    """The first rider is late and the second is on time: only the second can win."""
    world.ping_at_km(world.rider, 1)
    world.ping_at_km(world.other_rider, 2)
    order_id = world.ready_order()
    work(dispatch.dispatch_message(order_id))
    (late,) = world.offers(world.rider)
    world.end_offer_time(order_id)
    work(expiry(late))
    (fresh,) = world.offers(world.other_rider)
    calls = [
        lambda: world.accept(world.rider, late["offer_id"]),
        lambda: world.accept(world.other_rider, fresh["offer_id"]),
    ] * 5
    codes = [response.status_code for response in at_once(calls)]
    assert codes == [409, 200] * 5
    assert world.read(order_id, world.customer).json()["rider_id"] == world.other_rider["id"]
