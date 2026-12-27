import pytest
from psycopg.errors import CheckViolation, UniqueViolation

from app.connections import pool
from migrate import MIGRATIONS, migrate


def test_health(client):
    assert client.get("/health").json() == {"status": "ok", "postgres": "ok", "redis": "ok"}


def test_unknown_url_and_wrong_method_use_the_error_format(client):
    missing = client.get("/api/nothing")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "NOT_FOUND"
    wrong_method = client.get("/api/auth/login")
    assert wrong_method.status_code == 405
    assert wrong_method.json()["error"]["code"] == "METHOD_NOT_ALLOWED"


def test_unexpected_errors_reveal_nothing(client, monkeypatch):
    def broken():
        raise RuntimeError("secret detail")

    monkeypatch.setattr(pool, "connection", broken)
    response = client.post("/api/eval/actors", json={})
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "secret detail" not in response.text


def test_docs_are_served(client):
    assert client.get("/docs").status_code == 200
    assert "/api/eval/actors" in client.get("/openapi.json").json()["paths"]


def test_migrations_run_only_once(database_url, db):
    assert migrate(database_url) == []
    names = [row[0] for row in db.execute("SELECT name FROM schema_migrations ORDER BY name")]
    assert names == sorted(path.name for path in MIGRATIONS.glob("*.sql"))


def test_database_refuses_to_go_over_capacity(db, actors):
    rider = actors["riders"][0]["id"]
    db.execute("UPDATE riders SET load = 2 WHERE id = %s", (rider,))
    for load in (3, -1):
        with pytest.raises(CheckViolation):
            db.execute("UPDATE riders SET load = %s WHERE id = %s", (load, rider))


@pytest.mark.parametrize("status", ["PENDING", "ACCEPTED"])
def test_database_allows_one_live_and_one_accepted_offer(db, actors, status):
    order = db.execute(
        "INSERT INTO orders (id, customer_id, restaurant_id, total)"
        " VALUES (gen_random_uuid(), %s, %s, 100) RETURNING id",
        (actors["customers"][0]["id"], actors["restaurants"][0]["id"]),
    ).fetchone()[0]

    def offer(rider: dict, offer_status: str) -> None:
        db.execute(
            "INSERT INTO offers (id, order_id, rider_id, status, expires_at)"
            " VALUES (gen_random_uuid(), %s, %s, %s, now() + interval '30 seconds')",
            (order, rider["id"], offer_status),
        )

    first, second = actors["riders"]
    offer(first, "EXPIRED")
    offer(first, "EXPIRED")
    offer(first, status)
    with pytest.raises(UniqueViolation):
        offer(second, status)


def test_home_opens_the_docs(client):
    response = client.get("/", follow_redirects=False)
    assert (response.status_code, response.headers["location"]) == (307, "/docs")
