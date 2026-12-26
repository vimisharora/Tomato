import itertools
from concurrent.futures import ThreadPoolExecutor
from typing import get_args
from uuid import uuid4

import pytest

from app.auth import create_token
from app.order_rules import OrderStatus, is_legal, roles_for
from conftest import assert_error, bearer

STATUSES = get_args(OrderStatus)
ITEMS = [
    {"name": "Masala dosa", "quantity": 2, "price": 100.10},
    {"name": "Filter coffee", "quantity": 1, "price": 50.30},
]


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


@pytest.fixture
def world(client, db, actors) -> World:
    return World(client, db, actors)


@pytest.fixture
def strangers(client) -> dict:
    body = {"riders": 1, "restaurants": 1, "customers": 1}
    actors = client.post("/api/eval/actors", json=body).json()
    return {kind: group[0] for kind, group in actors.items()}


# Creating


def test_create_an_order(world):
    response = world.create()
    assert response.status_code == 201, response.text
    order = response.json()
    assert order["status"] == "PLACED"
    assert order["total"] == 250.5 and isinstance(order["total"], float)
    assert order["items"] == ITEMS
    assert order["customer_id"] == world.customer["id"]
    assert order["rider_id"] is None and order["paid_at"] is None
    assert world.events(order["id"]) == [("PLACED", "customer")]


def test_total_from_the_client_is_ignored(world):
    assert world.create(total=1).json()["total"] == 250.5


def test_largest_possible_order_is_accepted(world):
    items = [{"name": "Feast", "quantity": 100, "price": 100_000}] * 100
    assert world.create(items=items).json()["total"] == 1_000_000_000


@pytest.mark.parametrize("key", [None, "", "   ", "x" * 256])
def test_missing_or_bad_key_is_refused(world, key):
    headers = bearer(world.customer["token"]) | ({} if key is None else {"Idempotency-Key": key})
    response = world.client.post("/api/orders", json=world.body(), headers=headers)
    assert_error(response, 400, "IDEMPOTENCY_KEY_REQUIRED")


@pytest.mark.parametrize(
    "changes",
    [
        {"items": []},
        {"items": [{"name": "Tea", "quantity": 0, "price": 10}]},
        {"items": [{"name": "Tea", "quantity": 1.5, "price": 10}]},
        {"items": [{"name": "Tea", "quantity": 1, "price": -1}]},
        {"items": [{"name": "Tea", "quantity": 1, "price": 1.005}]},
        {"items": [{"name": " ", "quantity": 1, "price": 10}]},
        {"items": [{"name": "Tea\x00", "quantity": 1, "price": 10}]},
        {"dropoff": {"lat": 91, "lng": 0}},
        {"dropoff": None},
        {"restaurant_id": "not-a-uuid"},
    ],
)
def test_bad_orders_are_refused(world, changes):
    assert_error(world.create(**changes), 422, "VALIDATION_ERROR")


def test_unknown_restaurant_leaves_the_key_free(world):
    key = uuid4().hex
    assert_error(world.create(key, restaurant_id=str(uuid4())), 404, "RESTAURANT_NOT_FOUND")
    assert world.create(key).status_code == 201


def test_only_customers_can_order(world):
    for actor in (world.restaurant, world.rider, world.admin):
        assert_error(world.create(actor=actor), 403, "FORBIDDEN")
    response = world.client.post(
        "/api/orders", json=world.body(), headers={"Idempotency-Key": "no-token"}
    )
    assert_error(response, 401, "UNAUTHORIZED")


def test_token_for_a_deleted_customer_is_refused(world):
    ghost = {"token": create_token(uuid4(), "customer")}
    assert_error(world.create(actor=ghost), 401, "UNAUTHORIZED")


# Repeats


def test_same_key_and_body_returns_the_first_order(world):
    key = uuid4().hex
    first, repeat = world.create(key), world.create(key)
    assert repeat.status_code == 201 and repeat.json() == first.json()
    assert "idempotent-replayed" not in first.headers
    assert repeat.headers["idempotent-replayed"] == "true"
    # 100.1 and 100.10 are the same price
    same = [ITEMS[0] | {"price": "100.10"}, ITEMS[1]]
    assert world.create(key, items=same).json()["id"] == first.json()["id"]


def test_same_key_with_another_body_is_refused(world):
    key = uuid4().hex
    world.create(key)
    changed = world.create(key, dropoff={"lat": 12.99, "lng": 77.6})
    assert_error(changed, 409, "IDEMPOTENCY_KEY_REUSED")


def test_two_customers_can_use_the_same_key(world, strangers):
    key = uuid4().hex
    first = world.create(key)
    second = world.create(key, actor=strangers["customers"])
    assert second.status_code == 201 and second.json()["id"] != first.json()["id"]


def test_ten_parallel_repeats_make_one_order(world):
    key = uuid4().hex
    with ThreadPoolExecutor(10) as threads:
        responses = list(threads.map(lambda _: world.create(key), range(10)))
    assert [response.status_code for response in responses] == [201] * 10
    assert len({response.json()["id"] for response in responses}) == 1
    assert sum("idempotent-replayed" not in response.headers for response in responses) == 1
    count = world.db.execute(
        "SELECT count(*) FROM orders WHERE customer_id = %s", (world.customer["id"],)
    ).fetchone()[0]
    assert count == 1


# Reading


def test_only_the_people_on_an_order_can_use_it(world, strangers):
    order_id = world.order_at("READY")
    for actor in (world.customer, world.restaurant, world.rider, world.admin):
        assert world.read(order_id, actor).json()["id"] == order_id
    for stranger in (*strangers.values(), world.other_rider):
        assert_error(world.read(order_id, stranger), 403, "FORBIDDEN")
        assert_error(world.move(order_id, "PICKED_UP", stranger), 403, "FORBIDDEN")
    assert world.saved(order_id) == "READY"


def test_rider_cannot_use_an_order_with_no_rider(world):
    order_id = world.create().json()["id"]
    assert_error(world.read(order_id, world.rider), 403, "FORBIDDEN")


def test_unknown_order(world):
    assert_error(world.read(str(uuid4()), world.customer), 404, "ORDER_NOT_FOUND")
    assert_error(world.move(str(uuid4()), "READY", world.restaurant), 404, "ORDER_NOT_FOUND")
    assert_error(world.read("abc", world.customer), 422, "VALIDATION_ERROR")


# Status changes


def test_rules_cover_every_pair_of_statuses():
    legal = {pair for pair in itertools.product(STATUSES, STATUSES) if is_legal(*pair)}
    assert legal == {
        ("PLACED", "ACCEPTED"),
        ("ACCEPTED", "READY"),
        ("READY", "PICKED_UP"),
        ("PICKED_UP", "DELIVERED"),
        ("PLACED", "CANCELLED"),
    }
    assert roles_for("PLACED", "CANCELLED") == {"customer", "restaurant", "admin"}
    assert roles_for("DELIVERED", "PLACED") == frozenset()


def test_every_move_by_every_role(world):
    """All 6 x 6 pairs for all 4 roles, through the API."""
    actors = {
        "customer": world.customer,
        "restaurant": world.restaurant,
        "rider": world.rider,
        "admin": world.admin,
    }
    for current, new in itertools.product(STATUSES, STATUSES):
        for role, actor in actors.items():
            if role == "rider" and current in ("PLACED", "ACCEPTED", "CANCELLED"):
                continue  # no rider is assigned yet, which is tested above
            order_id = world.order_at(current)
            response = world.move(order_id, new, actor)
            if not is_legal(current, new):
                assert_error(response, 409, "ILLEGAL_TRANSITION")
            elif role not in roles_for(current, new):
                assert_error(response, 403, "FORBIDDEN")
            else:
                assert response.status_code == 200, response.text
                assert response.json()["status"] == new
                assert world.events(order_id)[-1] == (new, role)
                continue
            assert world.saved(order_id) == current
            assert len(world.events(order_id)) == 1


def test_unpaid_order_cannot_be_accepted(world):
    order_id = world.order_at("PLACED", paid=False)
    assert_error(world.move(order_id, "ACCEPTED", world.restaurant), 409, "PAYMENT_REQUIRED")
    assert world.saved(order_id) == "PLACED"


@pytest.mark.parametrize("paid", [True, False])
def test_cancelling_asks_for_a_refund_only_if_paid(world, paid):
    order = world.move(world.order_at("PLACED", paid), "CANCELLED", world.customer).json()
    assert (order["status"], order["refund_due"]) == ("CANCELLED", paid)


def test_unknown_status_is_refused(world):
    order_id = world.create().json()["id"]
    assert_error(world.move(order_id, "EATEN", world.restaurant), 422, "VALIDATION_ERROR")


def test_accept_and_cancel_at_once_has_one_winner(world):
    for _ in range(10):
        order_id = world.order_at("PLACED")
        moves = [("ACCEPTED", world.restaurant), ("CANCELLED", world.customer)] * 3
        with ThreadPoolExecutor(6) as threads:
            responses = list(threads.map(lambda move: world.move(order_id, *move), moves))
        assert sorted(response.status_code for response in responses) == [200] + [409] * 5
        assert len(world.events(order_id)) == 2
