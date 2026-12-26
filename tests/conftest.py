"""Tests use their own local database, never the one in .env."""

import os

TEST_DATABASE = "tomato_test"
LOCAL_POSTGRES = os.environ.get("TEST_POSTGRES_URL", "postgresql://tomato:tomato@127.0.0.1:5432")

# Real environment variables win over .env, so set these before app is imported
os.environ["DATABASE_URL"] = f"{LOCAL_POSTGRES}/{TEST_DATABASE}"
os.environ["REDIS_URL"] = os.environ.get("TEST_REDIS_URL", "redis://127.0.0.1:6379/15")
os.environ["JWT_SECRET"] = "test-only-secret-that-is-long-enough"
os.environ["EVAL_ENABLED"] = "true"

import psycopg  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from migrate import migrate  # noqa: E402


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
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


@pytest.fixture
def db(database_url: str):
    with psycopg.connect(database_url, autocommit=True) as conn:
        yield conn


@pytest.fixture
def actors(client: TestClient) -> dict:
    body = {"riders": 2, "restaurants": 1, "customers": 1, "near": {"lat": 12.97, "lng": 77.59}}
    response = client.post("/api/eval/actors", json=body)
    assert response.status_code == 200, response.text
    return response.json()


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
