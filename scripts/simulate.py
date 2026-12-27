"""Load test: moving riders, real orders, and a check that nothing was assigned twice.

    python scripts/simulate.py                                    # 200 orders, 100 riders, local
    python scripts/simulate.py --url https://... --orders 300 --duration 120

The server needs EVAL_ENABLED=true. PAYMENT_WEBHOOK_SECRET must match the server's.
Exits with an error if any check fails.
"""

import argparse
import asyncio
import hashlib
import hmac
import json
import math
import os
import random
import statistics
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from uuid import uuid4

import httpx
from dotenv import dotenv_values

PING_SECONDS = 5
POLL_SECONDS = 2
CAPACITY = 2
KM_PER_DEGREE = 111.32


class Simulation:
    def __init__(self, options: argparse.Namespace, http: httpx.AsyncClient) -> None:
        self.options = options
        self.http = http
        self.city = {"lat": random.uniform(-50, 50), "lng": random.uniform(-170, 170)}
        self.times = defaultdict(list)  # milliseconds, by kind of request
        self.failures = Counter()  # unexpected answers
        self.problems: list[str] = []  # broken promises
        self.ready_at: dict[str, float] = {}
        self.first_offer: dict[str, float] = {}
        self.accepted_by: dict[str, list[str]] = defaultdict(list)
        self.assigned_after: dict[str, float] = {}
        self.carrying: dict[str, set[str]] = defaultdict(set)
        self.ignored: set[str] = set()
        self.delivered: set[str] = set()
        self.streams = Counter()
        self.trips: set[asyncio.Task] = set()

    async def call(self, kind: str, method: str, path: str, token: str = "", **more):
        headers = more.pop("headers", {}) | ({"Authorization": f"Bearer {token}"} if token else {})
        started = time.perf_counter()
        try:
            response = await self.http.request(method, path, headers=headers, **more)
        except httpx.HTTPError as error:
            self.failures[f"{kind}: {type(error).__name__}"] += 1
            return None
        self.times[kind].append((time.perf_counter() - started) * 1000)
        if response.is_success:
            return response.json()
        try:
            code = response.json()["error"]["code"]
        except (ValueError, KeyError, TypeError):
            code = "?"
        self.failures[f"{kind}: {response.status_code} {code}"] += 1
        return None

    # Riders

    async def ride(self, rider: dict) -> None:
        """Ping while moving, and take offers, until every order is delivered."""
        await asyncio.gather(self.move(rider), self.watch_offers(rider))

    async def move(self, rider: dict) -> None:
        lat = self.city["lat"] + random.uniform(-3, 3) / KM_PER_DEGREE
        stretch = KM_PER_DEGREE * math.cos(math.radians(lat))
        lng = self.city["lng"] + random.uniform(-3, 3) / stretch
        await asyncio.sleep(random.uniform(0, PING_SECONDS) if self.started else 0)
        while not self.finished.is_set():
            lat += random.uniform(-0.03, 0.03) / KM_PER_DEGREE  # about 15-20 km/h
            lng += random.uniform(-0.03, 0.03) / stretch
            await self.call(
                "ping",
                "POST",
                f"/api/riders/{rider['id']}/location",
                rider["token"],
                json={"lat": lat, "lng": lng},
            )
            await self.pause(PING_SECONDS)

    async def watch_offers(self, rider: dict) -> None:
        path = f"/api/riders/{rider['id']}/offers"
        await asyncio.sleep(random.uniform(0, POLL_SECONDS))
        while not self.finished.is_set():
            held = set(self.carrying[rider["id"]])
            body = await self.call("list offers", "GET", path, rider["token"])
            offers = body["offers"] if body else []
            # Orders held both before and after the request were certainly held during it
            held &= self.carrying[rider["id"]]
            if len(held | {offer["order_id"] for offer in offers}) > rider["capacity"]:
                self.problems.append(f"rider {rider['id']} was offered more than they can carry")
            for offer in offers:
                order_id, offer_id = offer["order_id"], offer["offer_id"]
                self.first_offer.setdefault(order_id, time.monotonic())
                if offer_id in self.ignored:
                    continue
                if random.random() < self.options.ignore:
                    self.ignored.add(offer_id)
                    continue
                answer = await self.call(
                    "accept", "POST", f"{path}/{offer_id}/accept", rider["token"]
                )
                if answer:
                    self.accepted_by[order_id].append(rider["id"])
                    self.assigned_after[order_id] = time.monotonic() - self.ready_at[order_id]
                    self.carrying[rider["id"]].add(order_id)
                    trip = asyncio.create_task(self.deliver(rider, order_id))
                    self.trips.add(trip)
                    trip.add_done_callback(self.trips.discard)
            await self.pause(POLL_SECONDS)

    async def deliver(self, rider: dict, order_id: str) -> None:
        for status in ("PICKED_UP", "DELIVERED"):
            await asyncio.sleep(random.uniform(0.5, 1) * self.options.trip / 2)
            if status == "DELIVERED":
                self.carrying[rider["id"]].discard(order_id)
            await self.set_status(order_id, status, rider)
        self.delivered.add(order_id)

    # Orders

    async def set_status(self, order_id: str, status: str, actor: dict):
        return await self.call(
            "change status",
            "POST",
            f"/api/orders/{order_id}/status",
            actor["token"],
            json={"status": status},
        )

    async def order(self, delay: float, customer: dict, restaurant: dict, follow: bool) -> None:
        await asyncio.sleep(delay)
        dropoff = {axis: self.city[axis] + random.uniform(-0.02, 0.02) for axis in ("lat", "lng")}
        order = await self.call(
            "create order",
            "POST",
            "/api/orders",
            customer["token"],
            headers={"Idempotency-Key": uuid4().hex},
            json={
                "restaurant_id": restaurant["id"],
                "items": [{"name": "Masala dosa", "quantity": 2, "price": 120}],
                "dropoff": dropoff,
            },
        )
        if order is None:
            return
        order_id = order["id"]
        self.orders[order_id] = customer
        stream = asyncio.create_task(self.follow(order_id, customer)) if follow else None
        await self.pay(order)
        await self.set_status(order_id, "ACCEPTED", restaurant)
        self.ready_at[order_id] = time.monotonic()
        await self.set_status(order_id, "READY", restaurant)
        if stream:
            await stream

    async def pay(self, order: dict) -> None:
        event = {
            "id": f"evt_{uuid4().hex}",
            "type": "payment.succeeded",
            "data": {"order_id": order["id"], "amount": order["total"]},
        }
        body = json.dumps(event).encode()
        await self.call(
            "payment webhook",
            "POST",
            "/api/payments/webhook",
            content=body,
            headers={"X-Signature": sign(self.options.secret, int(time.time()), body)},
        )

    async def follow(self, order_id: str, customer: dict) -> None:
        """Track one order live, reconnecting the way a browser would."""
        headers = {"Authorization": f"Bearer {customer['token']}"}
        while not self.finished.is_set():
            try:
                async with self.http.stream(
                    "GET", f"/api/orders/{order_id}/track", headers=headers, timeout=30
                ) as response:
                    async for line in response.aiter_lines():
                        if line.startswith("event: "):
                            self.streams[line.removeprefix("event: ")] += 1
                        if line == "event: end":
                            return
            except httpx.HTTPError as error:
                self.failures[f"track: {type(error).__name__}"] += 1
            await self.pause(2)

    # The run

    async def pause(self, seconds: float) -> None:
        """Sleep, but wake at once when the run is over."""
        try:
            await asyncio.wait_for(self.finished.wait(), seconds)
        except TimeoutError:
            pass

    async def run(self) -> dict:
        self.finished, self.started, self.orders = asyncio.Event(), False, {}
        options = self.options
        actors = await self.call(
            "create actors",
            "POST",
            "/api/eval/actors",
            json={
                "riders": options.riders,
                "restaurants": 20,
                "customers": 50,
                "near": self.city,
                "rider_capacity": CAPACITY,
            },
        )
        if actors is None:
            sys.exit(f"Could not create actors: {dict(self.failures)}")
        began = time.monotonic()
        riders = [asyncio.create_task(self.ride(rider)) for rider in actors["riders"]]
        await asyncio.sleep(min(2, options.duration))  # let the first pings arrive
        self.started = True
        orders = [
            asyncio.create_task(
                self.order(
                    options.duration * index / options.orders,
                    random.choice(actors["customers"]),
                    random.choice(actors["restaurants"]),
                    follow=index < options.streams,
                )
            )
            for index in range(options.orders)
        ]
        deadline = began + options.duration + options.grace
        while len(self.delivered) < options.orders and time.monotonic() < deadline:
            await asyncio.sleep(1)
            if options.verbose:
                print(f"\r{len(self.orders)} placed, {len(self.delivered)} delivered", end="")
        took = time.monotonic() - began
        await asyncio.wait([*orders], timeout=5)
        self.finished.set()
        await asyncio.gather(*riders, *self.trips)
        return await self.report(took)

    async def report(self, took: float) -> dict:
        """Compare what riders were told with what the server has saved."""
        saved = Counter()
        limit = asyncio.Semaphore(20)

        async def check(order_id: str, customer: dict) -> None:
            async with limit:
                order = await self.call(
                    "read order", "GET", f"/api/orders/{order_id}", customer["token"]
                )
            if order is None:
                self.problems.append(f"order {order_id} could not be read")
                return
            saved[order["status"]] += 1
            riders = self.accepted_by[order_id]
            if len(set(riders)) > 1:
                self.problems.append(f"order {order_id} was given to {len(set(riders))} riders")
            if riders and order["rider_id"] != riders[0]:
                self.problems.append(f"order {order_id} has a different rider than the winner")

        await asyncio.gather(*(check(*item) for item in self.orders.items()))
        if saved["DELIVERED"] != self.options.orders:
            self.problems.append(f"{self.options.orders - saved['DELIVERED']} orders not delivered")
        to_offer = [at - self.ready_at[order] for order, at in self.first_offer.items()]
        return {
            "url": self.options.url,
            "orders": self.options.orders,
            "riders": self.options.riders,
            "placed_over_seconds": self.options.duration,
            "took_seconds": round(took, 1),
            "delivered": saved["DELIVERED"],
            "offers_ignored": len(self.ignored),
            "orders_given_to_two_riders": sum(
                len(set(riders)) > 1 for riders in self.accepted_by.values()
            ),
            "seconds_from_ready_to_offer_seen": percentiles(to_offer),
            "seconds_from_ready_to_rider": percentiles(list(self.assigned_after.values())),
            "request_milliseconds": {
                kind: {"count": len(times)} | percentiles(times)
                for kind, times in sorted(self.times.items())
            },
            "stream_events": dict(self.streams),
            "unexpected_answers": dict(self.failures),
            "problems": self.problems,
        }


def percentiles(values: list[float]) -> dict:
    if len(values) < 2:
        return {"p50": None, "p95": None, "max": None}
    cuts = statistics.quantiles(values, n=20, method="inclusive")
    return {"p50": round(cuts[9], 1), "p95": round(cuts[18], 1), "max": round(max(values), 1)}


def sign(secret: str, timestamp: int, body: bytes) -> str:
    # Written out again on purpose, so the simulator checks the server's version
    digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return f"t={timestamp},v1={digest.hexdigest()}"


async def main() -> None:
    parser = argparse.ArgumentParser(description="Tomato load test")
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--duration", type=float, default=60, help="seconds to place all orders in")
    parser.add_argument("--grace", type=float, default=120, help="extra seconds to finish in")
    parser.add_argument("--trip", type=float, default=20, help="longest delivery, in seconds")
    parser.add_argument("--ignore", type=float, default=0.1, help="share of offers left to expire")
    parser.add_argument("--streams", type=int, default=10, help="orders to track live")
    parser.add_argument("--out", type=Path, help="save the report as JSON")
    options = parser.parse_args()
    options.url = options.url.rstrip("/")
    options.verbose = sys.stdout.isatty()
    options.secret = os.environ.get("PAYMENT_WEBHOOK_SECRET") or dotenv_values(".env").get(
        "PAYMENT_WEBHOOK_SECRET"
    )
    if not options.secret:
        sys.exit("Set PAYMENT_WEBHOOK_SECRET to the server's value")

    # Drop idle connections before the server does, or a request can hit a closed one
    limits = httpx.Limits(
        max_connections=200, max_keepalive_connections=100, keepalive_expiry=2
    )
    async with httpx.AsyncClient(base_url=options.url, timeout=20, limits=limits) as http:
        report = await Simulation(options, http).run()
    text = json.dumps(report, indent=2)
    print("\n" + text)
    if options.out:
        options.out.write_text(text + "\n")
    sys.exit(1 if report["problems"] else 0)


if __name__ == "__main__":
    asyncio.run(main())
