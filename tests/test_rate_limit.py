from uuid import uuid4

from redis.exceptions import ConnectionError as RedisConnectionError

from app import rate_limit
from world import assert_error


def log_in(client, address: str):
    body = {"email": "nobody@example.com", "password": "wrong password"}
    return client.post("/api/auth/login", json=body, headers={"X-Real-IP": address})


def test_too_many_logins_from_one_address(client, monkeypatch):
    monkeypatch.setitem(rate_limit.LIMITS, "account", 3)
    monkeypatch.setattr(rate_limit, "WINDOW_SECONDS", 3600)  # so no new window starts mid-test
    address = uuid4().hex
    assert [log_in(client, address).status_code for _ in range(3)] == [401] * 3
    response = log_in(client, address)
    error = assert_error(response, 429, "RATE_LIMITED")
    assert error["details"]["limit"] == 3
    assert 1 <= int(response.headers["retry-after"]) <= 3600
    assert log_in(client, uuid4().hex).status_code == 401  # other addresses are unaffected


def test_a_new_window_starts_from_zero(client, monkeypatch):
    monkeypatch.setitem(rate_limit.LIMITS, "account", 1)
    address, now = uuid4().hex, 1_000_000.0
    monkeypatch.setattr(rate_limit.time, "time", lambda: now)
    assert log_in(client, address).status_code == 401
    assert log_in(client, address).status_code == 429
    monkeypatch.setattr(rate_limit.time, "time", lambda: now + 60)
    assert log_in(client, address).status_code == 401


def test_a_busy_simulator_is_not_limited(world):
    """The brief's load test may send every order from one customer."""
    assert rate_limit.LIMITS["orders"] >= 600
    assert {world.create().status_code for _ in range(50)} == {201}


def test_everyone_is_served_when_redis_is_down(client, monkeypatch):
    def broken(**_):
        raise RedisConnectionError

    monkeypatch.setitem(rate_limit.LIMITS, "account", 0)
    monkeypatch.setattr(rate_limit.redis, "pipeline", broken)
    assert log_in(client, uuid4().hex).status_code == 401
