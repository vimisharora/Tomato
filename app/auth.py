"""Tokens and role checks."""

import time
from collections.abc import Callable
from typing import Annotated, Literal
from uuid import UUID

import jwt
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ValidationError

from app.config import settings
from app.errors import AppError

ALGORITHM = "HS256"

Role = Literal["customer", "restaurant", "rider", "admin"]

bearer = HTTPBearer(auto_error=False, description="Token from register, login or eval actors")


class CurrentUser(BaseModel):
    id: UUID
    role: Role


def create_token(user_id: UUID, role: Role) -> str:
    now = int(time.time())
    claims = {
        "sub": str(user_id),
        "role": role,
        "iat": now,
        "exp": now + settings.token_ttl_seconds,
    }
    return jwt.encode(claims, settings.jwt_secret, algorithm=ALGORITHM)


def read_token(token: str) -> CurrentUser:
    try:
        claims = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[ALGORITHM],
            options={"require": ["sub", "exp"]},
        )
        return CurrentUser(id=claims["sub"], role=claims.get("role"))
    except (jwt.InvalidTokenError, ValidationError):
        raise unauthorized("The token is invalid or has expired") from None


def unauthorized(message: str) -> AppError:
    return AppError(401, "UNAUTHORIZED", message, headers={"WWW-Authenticate": "Bearer"})


async def current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> CurrentUser:
    if credentials is None:
        raise unauthorized("Send a token in the Authorization header")
    return read_token(credentials.credentials)


User = Annotated[CurrentUser, Depends(current_user)]


def require_role(*roles: Role) -> Callable[..., object]:
    """A dependency that lets only these roles in."""

    async def check(user: User) -> CurrentUser:
        if user.role not in roles:
            raise AppError(403, "FORBIDDEN", f"Only these roles can do this: {', '.join(roles)}")
        return user

    return check
