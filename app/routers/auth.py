import asyncio
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends
from psycopg.errors import UniqueViolation
from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.auth import CurrentUser, Role, User, create_token
from app.config import settings
from app.connections import pool
from app.errors import AppError, ErrorResponse
from app.geo import Location
from app.passwords import hash_password, verify_password
from app.rate_limit import limit_account

router = APIRouter(prefix="/api/auth", tags=["auth"])

Email = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, to_lower=True, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
    ),
]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class RegisterRequest(BaseModel):
    role: Literal["customer", "restaurant", "rider"]
    name: Name
    email: Email
    password: Annotated[str, Field(min_length=8, max_length=128)]
    location: Location | None = Field(None, description="Required for restaurants")
    capacity: Annotated[int, Field(ge=1, le=20)] = Field(
        2, description="Riders only: how many orders they can carry at once"
    )

    @model_validator(mode="after")
    def restaurant_needs_location(self) -> "RegisterRequest":
        if self.role == "restaurant" and self.location is None:
            raise ValueError("A restaurant needs a location")
        return self


class LoginRequest(BaseModel):
    email: Email
    password: Annotated[str, Field(min_length=1, max_length=128)]


class TokenResponse(BaseModel):
    id: UUID
    role: Role
    token: str
    token_type: str = "bearer"
    expires_in: int


def token_response(user_id: UUID, role: Role) -> TokenResponse:
    return TokenResponse(
        id=user_id,
        role=role,
        token=create_token(user_id, role),
        expires_in=settings.token_ttl_seconds,
    )


@router.post(
    "/register",
    status_code=201,
    dependencies=[Depends(limit_account)],
    responses={status: {"model": ErrorResponse} for status in (409, 429)},
)
async def register(body: RegisterRequest) -> TokenResponse:
    """Create a customer, restaurant or rider. Admins can't be created here."""
    user_id = uuid4()
    password_hash = await asyncio.to_thread(hash_password, body.password)
    try:
        async with pool.connection() as conn:
            await conn.execute(
                "INSERT INTO users (id, role, name, email, password_hash)"
                " VALUES (%s, %s, %s, %s, %s)",
                (user_id, body.role, body.name, body.email, password_hash),
            )
            if body.role == "restaurant":
                await conn.execute(
                    "INSERT INTO restaurants (id, lat, lng) VALUES (%s, %s, %s)",
                    (user_id, body.location.lat, body.location.lng),
                )
            elif body.role == "rider":
                await conn.execute(
                    "INSERT INTO riders (id, capacity) VALUES (%s, %s)", (user_id, body.capacity)
                )
    except UniqueViolation:
        raise AppError(409, "EMAIL_TAKEN", "An account with this email already exists") from None
    return token_response(user_id, body.role)


@router.post(
    "/login",
    dependencies=[Depends(limit_account)],
    responses={status: {"model": ErrorResponse} for status in (401, 429)},
)
async def login(body: LoginRequest) -> TokenResponse:
    async with pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT id, role, password_hash FROM users WHERE lower(email) = %s", (body.email,)
        )
        row = await cursor.fetchone()
    user_id, role, password_hash = row or (None, None, None)
    if not await asyncio.to_thread(verify_password, body.password, password_hash):
        raise AppError(401, "INVALID_CREDENTIALS", "Wrong email or password")
    return token_response(user_id, role)


@router.get("/me", responses={401: {"model": ErrorResponse}})
async def me(user: User) -> CurrentUser:
    """Show who a token belongs to."""
    return user
