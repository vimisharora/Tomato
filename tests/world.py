"""Shortcuts for setting up and using the API in tests."""

import asyncio
import json
import time
from uuid import uuid4

from app import dispatch
from app.auth import create_token
from app.config import settings
from app.connections import worker_connections
from app.payments import sign

ITEMS = [
    {"name": "Masala dosa", "quantity": 2, "price": 100.10},
    {"name": "Filter coffee", "quantity": 1, "price": 50.30},
]


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def assert_error(response, status: int, code: str) -> dict:
    """Check the status, the code and the one error format."""
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message", "details"}
    assert body["error"]["code"] == code
    return body["error"]


def work(*messages: dict) -> None:
    """Handle these queue messages at the same time, each with its own connections."""

    async def one(message: dict) -> None:
        async with worker_connections() as (conn, redis):
            await dispatch.handle(conn, redis, message)

    async def everything() -> None:
        await asyncio.gather(*(one(message) for message in messages))

    asyncio.run(everything())


class World:
    """One customer, restaurant and rider, with shortcuts for the order endpoints."""

    def __init__(self, client, db, actors):
        self.client, self.db = client, db
        self.customer = actors["customers"][0]
        self.restaurant = actors["restaurants"][0]
        self.rider, self.other_rider = actors["riders"]
        self.admin = {"token": create_token(uuid4(), "admin")}

    def body(self, **changes) -> dict:
        body = {
            "restaurant_id": self.restaurant["id"],
            "items": ITEMS,
            "dropoff": {"lat": 12.98, "lng": 77.6},
        }
        return body | changes

    def create(self, key: str | None = None, actor: dict | None = None, **changes):
        headers = bearer((actor or self.customer)["token"])
        headers["Idempotency-Key"] = key or uuid4().hex
        return self.client.post("/api/orders", json=self.body(**changes), headers=headers)

    def order_at(self, status: str, paid: bool = True) -> str:
        """An order already in this status, with the rider assigned from READY onwards."""
        order_id = self.create().json()["id"]
        rider = self.rider["id"] if status in ("READY", "PICKED_UP", "DELIVERED") else None
        self.db.execute(
            "UPDATE orders SET status = %s, rider_id = %s, paid_at = CASE WHEN %s THEN now() END"
            " WHERE id = %s",
            (status, rider, paid, order_id),
        )
        if rider:
            self.db.execute("UPDATE riders SET load = 1 WHERE id = %s", (rider,))
        return order_id

    def read(self, order_id: str, actor: dict):
        return self.client.get(f"/api/orders/{order_id}", headers=bearer(actor["token"]))

    def move(self, order_id: str, status: str, actor: dict):
        return self.client.post(
            f"/api/orders/{order_id}/status",
            json={"status": status},
            headers=bearer(actor["token"]),
        )

    def saved(self, order_id: str) -> str:
        return self.db.execute("SELECT status FROM orders WHERE id = %s", (order_id,)).fetchone()[0]

    def events(self, order_id: str) -> list[tuple[str, str]]:
        return self.db.execute(
            "SELECT event, actor_role FROM order_events WHERE order_id = %s ORDER BY id", (order_id,)
        ).fetchall()

    # Payments

    def pay(self, order_id: str, event_id: str | None = None, amount: float = 250.5, **changes):
        event = {
            "id": event_id or uuid4().hex,
            "type": "payment.succeeded",
            "data": {"order_id": order_id, "amount": amount},
        }
        return self.send_event(json.dumps(event | changes).encode())

    def send_event(self, body: bytes, header: str | None = None, sent_at: float | None = None):
        secret = settings.payment_webhook_secret
        header = header or sign(secret, int(sent_at or time.time()), body)
        return self.client.post(
            "/api/payments/webhook", content=body, headers={"X-Signature": header}
        )

    # Riders and dispatch

    def ping(self, rider: dict, lat: float, lng: float):
        return self.client.post(
            f"/api/riders/{rider['id']}/location",
            json={"lat": lat, "lng": lng},
            headers=bearer(rider["token"]),
        )

    def ping_at_km(self, rider: dict, km: float) -> None:
        """Put a rider this far north of the restaurant."""
        lat, lng = self.db.execute(
            "SELECT lat, lng FROM restaurants WHERE id = %s", (self.restaurant["id"],)
        ).fetchone()
        assert self.ping(rider, lat + km / 111.19, lng).status_code == 200

    def ready_order(self) -> str:
        order_id = self.order_at("ACCEPTED")
        assert self.move(order_id, "READY", self.restaurant).status_code == 200
        return order_id

    def offers(self, rider: dict) -> list[dict]:
        response = self.client.get(
            f"/api/riders/{rider['id']}/offers", headers=bearer(rider["token"])
        )
        assert response.status_code == 200, response.text
        return response.json()["offers"]

    def accept(self, rider: dict, offer_id: str, rider_id: str | None = None):
        return self.client.post(
            f"/api/riders/{rider_id or rider['id']}/offers/{offer_id}/accept",
            headers=bearer(rider["token"]),
        )

    def end_offer_time(self, order_id: str) -> None:
        """Pretend 30 seconds have passed for the order's open offer."""
        self.db.execute(
            "UPDATE offers SET expires_at = now() - interval '1 second'"
            " WHERE order_id = %s AND status = 'PENDING'",
            (order_id,),
        )

    def load(self, rider: dict) -> int:
        return self.db.execute(
            "SELECT load FROM riders WHERE id = %s", (rider["id"],)
        ).fetchone()[0]

    def count_offers(self, order_id: str, status: str) -> int:
        return self.db.execute(
            "SELECT count(*) FROM offers WHERE order_id = %s AND status = %s", (order_id, status)
        ).fetchone()[0]

