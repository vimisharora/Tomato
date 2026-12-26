import asyncio
import time
from uuid import uuid4

import jwt
import pytest

from app.auth import CurrentUser, create_token, require_role
from app.config import settings
from app.errors import AppError
from seed_admin import AdminSettings, seed_admin

PASSWORD = "correct horse battery"


def new_account(**changes) -> dict:
    body = {
        "role": "customer",
        "name": "Asha",
        "email": f"{uuid4().hex}@example.com",
        "password": PASSWORD,
    }
    return body | changes


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def assert_error(response, status: int, code: str) -> dict:
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message", "details"}
    assert body["error"]["code"] == code
    return body["error"]


@pytest.mark.parametrize(
    "extra",
    [
        {"role": "customer"},
        {"role": "restaurant", "location": {"lat": 12.97, "lng": 77.59}},
        {"role": "rider", "capacity": 3},
    ],
)
def test_register_login_and_me(client, extra):
    account = new_account(**extra)
    registered = client.post("/api/auth/register", json=account)
    assert registered.status_code == 201, registered.text

    # Email is not case sensitive
    login = {"email": account["email"].upper(), "password": PASSWORD}
    logged_in = client.post("/api/auth/login", json=login)
    assert logged_in.status_code == 200, logged_in.text
    assert logged_in.json()["id"] == registered.json()["id"]

    me = client.get("/api/auth/me", headers=bearer(logged_in.json()["token"]))
    assert me.json() == {"id": registered.json()["id"], "role": extra["role"]}


def test_register_saves_details_and_hashes_the_password(client, db):
    rider = client.post("/api/auth/register", json=new_account(role="rider", capacity=3)).json()
    assert db.execute(
        "SELECT capacity, load FROM riders WHERE id = %s", (rider["id"],)
    ).fetchone() == (3, 0)
    stored = db.execute(
        "SELECT password_hash FROM users WHERE id = %s", (rider["id"],)
    ).fetchone()[0]
    assert stored.startswith("$argon2id$") and PASSWORD not in stored


def test_same_email_twice_is_rejected(client):
    account = new_account()
    assert client.post("/api/auth/register", json=account).status_code == 201
    account["email"] = account["email"].upper()
    assert_error(client.post("/api/auth/register", json=account), 409, "EMAIL_TAKEN")


@pytest.mark.parametrize(
    "changes",
    [
        {"role": "admin"},
        {"role": "restaurant"},  # no location
        {"email": "not-an-email"},
        {"password": "short"},
        {"name": "   "},
        {"role": "restaurant", "location": {"lat": 91, "lng": 0}},
    ],
)
def test_bad_registrations_are_rejected(client, changes):
    response = client.post("/api/auth/register", json=new_account(**changes))
    error = assert_error(response, 422, "VALIDATION_ERROR")
    assert error["details"]
    assert PASSWORD not in response.text  # input is never echoed back


def test_wrong_password_and_unknown_email_look_the_same(client):
    account = new_account()
    client.post("/api/auth/register", json=account)
    wrong = client.post(
        "/api/auth/login", json={"email": account["email"], "password": "wrong password"}
    )
    unknown = client.post(
        "/api/auth/login", json={"email": "nobody@example.com", "password": "wrong password"}
    )
    assert_error(wrong, 401, "INVALID_CREDENTIALS")
    assert wrong.json() == unknown.json()


def test_actor_without_a_password_cannot_log_in(client, db, actors):
    email = f"{uuid4().hex}@example.com"
    db.execute("UPDATE users SET email = %s WHERE id = %s", (email, actors["customers"][0]["id"]))
    response = client.post(
        "/api/auth/login", json={"email": email, "password": "not a real password"}
    )
    assert_error(response, 401, "INVALID_CREDENTIALS")


def make_token(secret: str = settings.jwt_secret, algorithm: str = "HS256", **changes) -> str:
    claims = {"sub": str(uuid4()), "role": "customer", "exp": int(time.time()) + 60} | changes
    claims = {name: value for name, value in claims.items() if value is not None}
    return jwt.encode(claims, secret, algorithm=algorithm)


@pytest.mark.parametrize(
    "token",
    [
        "nonsense",
        make_token(exp=int(time.time()) - 1),
        make_token(exp=None),
        make_token(secret="some-other-secret-that-is-long-enough"),
        make_token(role="superuser"),
        make_token(role=None),
        make_token(sub="not-a-uuid"),
        make_token(secret="", algorithm="none"),
    ],
    ids=["nonsense", "expired", "no-expiry", "forged", "bad-role", "no-role", "bad-id", "unsigned"],
)
def test_bad_tokens_are_rejected(client, token):
    response = client.get("/api/auth/me", headers=bearer(token))
    assert_error(response, 401, "UNAUTHORIZED")
    assert response.headers["www-authenticate"] == "Bearer"


def test_missing_token_is_rejected(client):
    assert_error(client.get("/api/auth/me"), 401, "UNAUTHORIZED")


def test_require_role():
    check = require_role("rider", "admin")
    rider = CurrentUser(id=uuid4(), role="rider")
    assert asyncio.run(check(rider)) == rider
    with pytest.raises(AppError) as error:
        asyncio.run(check(CurrentUser(id=uuid4(), role="customer")))
    assert (error.value.status, error.value.code) == (403, "FORBIDDEN")


def test_seed_admin_can_run_twice_and_updates_the_password(client, database_url):
    email = f"{uuid4().hex}@example.com"
    for password in ("first admin password", "second admin password"):
        config = AdminSettings(
            database_url=database_url, admin_email=email, admin_password=password
        )
        assert seed_admin(config)
    old = client.post("/api/auth/login", json={"email": email, "password": "first admin password"})
    new = client.post("/api/auth/login", json={"email": email, "password": "second admin password"})
    assert old.status_code == 401
    assert new.json()["role"] == "admin"


def test_seed_admin_is_skipped_without_a_login(database_url):
    config = AdminSettings(database_url=database_url, admin_email="", admin_password=None)
    assert not seed_admin(config)


def test_create_token_expires_after_the_configured_time():
    token = create_token(uuid4(), "rider")
    claims = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])
    assert claims["exp"] - claims["iat"] == settings.token_ttl_seconds
