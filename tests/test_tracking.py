"""Rider locations, the ETA and the live stream."""

import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from app import dispatch, stream
from app.connections import new_redis
from app.eta import eta_minutes
from app.geo import Location, distance_km
from app.locations import (
    GEO_KEY,
    OFFLINE_AFTER_SECONDS,
    nearest_riders,
    record_ping,
    rider_location,
)
from world import assert_error, bearer, work


def with_redis(use):
    async def run():
        async with new_redis() as redis:
            return await use(redis)

    return asyncio.run(run())


# Locations


def test_riders_only_move_themselves(world):
    assert world.ping(world.rider, 12.97, 77.59).json() == {"online": True}
    response = world.client.post(
        f"/api/riders/{world.rider['id']}/location",
        json={"lat": 1, "lng": 1},
        headers=bearer(world.other_rider["token"]),
    )
    assert_error(response, 403, "FORBIDDEN")
    assert_error(world.ping(world.rider, 91, 0), 422, "VALIDATION_ERROR")
    assert_error(world.ping(world.rider | {"token": "bad"}, 1, 1), 401, "UNAUTHORIZED")


def test_nearest_first_within_the_radius_and_online():
    here = Location(lat=-70, lng=10)
    near, middle, far, silent = (uuid4() for _ in range(4))
    now = time.time()

    def north(km: float) -> Location:
        return Location(lat=here.lat + km / 111.19, lng=here.lng)

    async def use(redis):
        await record_ping(redis, middle, north(2))
        await record_ping(redis, near, north(1))
        await record_ping(redis, far, north(8))
        await record_ping(redis, silent, north(0.5), at=now - OFFLINE_AFTER_SECONDS - 1)
        assert await nearest_riders(redis, here, 3) == [near, middle]
        assert await nearest_riders(redis, here, 10) == [near, middle, far]
        assert (await redis.geopos(GEO_KEY, str(silent)))[0] is None  # cleaned up
        await record_ping(redis, silent, north(0.5))  # back online with one ping
        assert (await nearest_riders(redis, here, 3))[0] == silent
        # Only the latest position counts
        await record_ping(redis, near, north(20))
        assert near not in await nearest_riders(redis, here, 10)
        assert (await rider_location(redis, near)).lat == pytest.approx(north(20).lat, abs=1e-4)
        assert await rider_location(redis, uuid4()) is None

    with_redis(use)


# ETA


def test_distance():
    delhi, mumbai = Location(lat=28.6139, lng=77.2090), Location(lat=19.0760, lng=72.8777)
    assert distance_km(delhi, mumbai) == pytest.approx(1148, abs=5)
    assert distance_km(delhi, delhi) == 0


def test_eta_is_six_minutes_per_kilometre():
    pickup = Location(lat=0, lng=0)
    one_km = 1 / 111.195
    dropoff, rider = Location(lat=2 * one_km, lng=0), Location(lat=-one_km, lng=0)
    assert eta_minutes("READY", rider, pickup, dropoff) == pytest.approx(18, abs=0.1)
    assert eta_minutes("PICKED_UP", rider, pickup, dropoff) == pytest.approx(18, abs=0.1)
    assert eta_minutes("PICKED_UP", pickup, pickup, dropoff) == pytest.approx(12, abs=0.1)
    assert eta_minutes("PICKED_UP", dropoff, pickup, dropoff) == 0
    for status in ("PLACED", "ACCEPTED", "DELIVERED", "CANCELLED"):
        assert eta_minutes(status, rider, pickup, dropoff) is None
    assert eta_minutes("READY", None, pickup, dropoff) is None


def test_order_shows_the_eta_shrinking(world):
    order_id = world.order_at("PICKED_UP")
    order = world.read(order_id, world.customer).json()
    assert order["eta_minutes"] is None and order["rider_location"] is None
    drop, etas = order["dropoff"], []
    for away in (0.05, 0.02, 0.01):
        world.ping(world.rider, drop["lat"] + away, drop["lng"])
        etas.append(world.read(order_id, world.customer).json()["eta_minutes"])
    assert etas == sorted(etas, reverse=True) and etas[0] > etas[-1] > 0


# Live stream


def parse(text: str) -> list[tuple[str, dict]]:
    events = []
    for block in text.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        if fields.get("event"):
            events.append((fields["event"], json.loads(fields["data"])))
    return events


def follow(world, order_id: str, actor: dict):
    return world.client.get(f"/api/orders/{order_id}/track", headers=bearer(actor["token"]))


def test_stream_follows_an_order_to_the_door(world):
    order_id = world.order_at("ACCEPTED")
    world.ping_at_km(world.rider, 1)
    with ThreadPoolExecutor(1) as threads:
        response = threads.submit(follow, world, order_id, world.customer)
        time.sleep(0.3)
        world.move(order_id, "READY", world.restaurant)
        time.sleep(0.1)
        work(dispatch.dispatch_message(order_id))
        world.accept(world.rider, world.offers(world.rider)[0]["offer_id"])
        time.sleep(0.2)
        world.ping(world.other_rider, 1, 1)  # must not appear
        world.ping_at_km(world.rider, 0.5)
        time.sleep(0.1)
        world.move(order_id, "PICKED_UP", world.rider)
        time.sleep(0.1)
        world.ping_at_km(world.rider, 0.2)
        time.sleep(0.1)
        world.move(order_id, "DELIVERED", world.rider)
        response = response.result(timeout=10)
    assert response.headers["content-type"].startswith("text/event-stream")
    events = parse(response.text)
    assert [(name, data["status"]) for name, data in events] == [
        ("snapshot", "ACCEPTED"),
        ("status", "READY"),
        ("status", "READY"),  # a rider was assigned
        ("location", "READY"),
        ("status", "PICKED_UP"),
        ("location", "PICKED_UP"),
        ("status", "DELIVERED"),
        ("end", "DELIVERED"),
    ]
    assert events[2][1]["rider_id"] == world.rider["id"]
    assert events[2][1]["eta_minutes"] > events[3][1]["eta_minutes"] > 0
    assert set(events[3][1]) == {"order_id", "status", "rider_location", "eta_minutes"}


def test_stream_of_a_finished_order_ends_at_once(world):
    events = parse(follow(world, world.order_at("DELIVERED"), world.customer).text)
    assert [name for name, _ in events] == ["snapshot", "end"]


def test_strangers_cannot_follow(world):
    order_id = world.order_at("READY")
    assert_error(follow(world, order_id, world.other_rider), 403, "FORBIDDEN")
    assert_error(follow(world, str(uuid4()), world.customer), 404, "ORDER_NOT_FOUND")


def test_stream_heartbeats_and_stops_before_the_time_limit(world, monkeypatch):
    monkeypatch.setattr(stream, "HEARTBEAT_SECONDS", 0.2)
    monkeypatch.setattr(stream, "MAX_SECONDS", 1)
    text = follow(world, world.order_at("ACCEPTED"), world.customer).text
    assert text.startswith("retry: 2000\n\n")
    assert text.count(": heartbeat") >= 3
    assert [name for name, _ in parse(text)] == ["snapshot"]


def test_stream_notices_a_change_that_was_never_announced(world, monkeypatch):
    monkeypatch.setattr(stream, "HEARTBEAT_SECONDS", 0.2)
    order_id = world.order_at("PLACED")
    with ThreadPoolExecutor(1) as threads:
        response = threads.submit(follow, world, order_id, world.customer)
        time.sleep(0.3)
        world.db.execute("UPDATE orders SET status = 'CANCELLED' WHERE id = %s", (order_id,))
        events = parse(response.result(timeout=10).text)
    assert [name for name, _ in events] == ["snapshot", "status", "end"]
