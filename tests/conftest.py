"""Tests use their own local database, never the one in .env."""

import os
import random

TEST_DATABASE = "tomato_test"
LOCAL_POSTGRES = os.environ.get("TEST_POSTGRES_URL", "postgresql://tomato:tomato@127.0.0.1:5432")

# Real environment variables win over .env, so set these before app is imported
os.environ["DATABASE_URL"] = f"{LOCAL_POSTGRES}/{TEST_DATABASE}"
os.environ["REDIS_URL"] = os.environ.get("TEST_REDIS_URL", "redis://127.0.0.1:6379/15")
os.environ["JWT_SECRET"] = "test-only-secret-that-is-long-enough"
os.environ["EVAL_ENABLED"] = "true"
os.environ["PAYMENT_WEBHOOK_SECRET"] = "test-webhook-secret"
os.environ["ANTHROPIC_API_KEY"] = ""  # tests never call the real API
os.environ["VERCEL_ENV"] = "test"  # also keeps the local worker off, so tests decide when it runs

import psycopg  # noqa: E402
import pytest  # noqa: E402
import redis  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app import queue  # noqa: E402
from migrate import migrate  # noqa: E402
from world import World  # noqa: E402


@pytest.fixture(scope="session")
def database_url() -> str:
    """A fresh database with every migration applied."""
    with psycopg.connect(f"{LOCAL_POSTGRES}/postgres", autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {TEST_DATABASE} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {TEST_DATABASE}")
    url = os.environ["DATABASE_URL"]
    migrate(url)
    return url


@pytest.fixture(scope="session")
def client(database_url: str):
    redis.Redis.from_url(os.environ["REDIS_URL"]).flushdb()
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


@pytest.fixture
def db(database_url: str):
    with psycopg.connect(database_url, autocommit=True) as conn:
        yield conn


@pytest.fixture
def actors(client: TestClient) -> dict:
    # Somewhere random, so riders from other tests are never nearby
    near = {"lat": random.uniform(-60, 60), "lng": random.uniform(-170, 170)}
    body = {"riders": 2, "restaurants": 1, "customers": 1, "near": near}
    response = client.post("/api/eval/actors", json=body)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture(autouse=True)
def queued(monkeypatch) -> list[tuple[dict, int]]:
    """Messages sent to the queue, as (message, delay). Nothing is really sent."""
    messages = []

    async def record(message: dict, delay: int = 0) -> None:
        messages.append((message, delay))

    monkeypatch.setattr(queue, "publish", record)
    return messages


@pytest.fixture
def world(client, db, actors) -> World:
    return World(client, db, actors)


@pytest.fixture
def strangers(client) -> dict:
    body = {"riders": 1, "restaurants": 1, "customers": 1}
    actors = client.post("/api/eval/actors", json=body).json()
    return {kind: group[0] for kind, group in actors.items()}
