import math

import pytest

from app.config import settings

NEAR = {"lat": 12.9716, "lng": 77.5946}


def test_actors_match_the_brief(client):
    body = {"riders": 3, "restaurants": 2, "customers": 4, "near": NEAR, "rider_capacity": 5}
    response = client.post("/api/eval/actors", json=body)
    assert response.status_code == 200, response.text
    actors = response.json()
    assert set(actors) == {"riders", "restaurants", "customers"}
    assert [len(actors[kind]) for kind in ("riders", "restaurants", "customers")] == [3, 2, 4]
    assert all(set(rider) == {"id", "token", "capacity"} for rider in actors["riders"])
    assert all(rider["capacity"] == 5 for rider in actors["riders"])
    assert all(set(a) == {"id", "token"} for a in actors["restaurants"] + actors["customers"])


def test_every_actor_token_works(client, actors):
    for kind, role in (("riders", "rider"), ("restaurants", "restaurant"), ("customers", "customer")):
        for actor in actors[kind]:
            headers = {"Authorization": f"Bearer {actor['token']}"}
            me = client.get("/api/auth/me", headers=headers)
            assert me.json() == {"id": actor["id"], "role": role}


def test_restaurants_are_near_the_given_point(client, db):
    actors = client.post("/api/eval/actors", json={"restaurants": 50, "near": NEAR}).json()
    ids = [restaurant["id"] for restaurant in actors["restaurants"]]
    rows = db.execute("SELECT lat, lng FROM restaurants WHERE id = ANY(%s::uuid[])", (ids,)).fetchall()
    assert len(rows) == 50
    for lat, lng in rows:
        north = (lat - NEAR["lat"]) * 111.32
        east = (lng - NEAR["lng"]) * 111.32 * math.cos(math.radians(NEAR["lat"]))
        assert math.hypot(north, east) <= 1.01


def test_load_test_size_and_empty_request(client):
    big = client.post("/api/eval/actors", json={"riders": 100, "restaurants": 20, "customers": 300})
    assert len(big.json()["riders"]) == 100 and len(big.json()["customers"]) == 300
    empty = client.post("/api/eval/actors", json={})
    assert empty.json() == {"riders": [], "restaurants": [], "customers": []}


@pytest.mark.parametrize("body", [{"riders": -1}, {"riders": 1001}, {"rider_capacity": 0}])
def test_bad_requests_are_rejected(client, body):
    response = client.post("/api/eval/actors", json=body)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_hidden_when_switched_off(client, monkeypatch):
    monkeypatch.setattr(settings, "eval_enabled", False)
    response = client.post("/api/eval/actors", json={"riders": 1})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"
