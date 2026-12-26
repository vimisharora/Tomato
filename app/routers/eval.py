"""Test hook: creates ready-to-use actors for the automated tests."""

import math
import random
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.auth import create_token
from app.config import settings
from app.connections import pool
from app.errors import AppError, ErrorResponse
from app.geo import Location

RESTAURANT_SPREAD_KM = 1.0
KM_PER_DEGREE = 111.32


async def eval_only() -> None:
    if not settings.eval_enabled:
        raise AppError(404, "NOT_FOUND", "Not Found")


router = APIRouter(
    prefix="/api/eval",
    tags=["eval"],
    dependencies=[Depends(eval_only)],
    responses={404: {"model": ErrorResponse, "description": "Test hooks are switched off"}},
)

Count = Annotated[int, Field(ge=0, le=1000)]


class ActorsRequest(BaseModel):
    riders: Count = 0
    restaurants: Count = 0
    customers: Count = 0
    near: Location = Location(lat=12.9716, lng=77.5946)
    rider_capacity: Annotated[int, Field(ge=1, le=20)] = 2


class Actor(BaseModel):
    id: UUID
    token: str


class RiderActor(Actor):
    capacity: int


class ActorsResponse(BaseModel):
    riders: list[RiderActor]
    restaurants: list[Actor]
    customers: list[Actor]


def random_point(near: Location, radius_km: float) -> Location:
    """A random point within radius_km of near, spread evenly over the circle."""
    distance = radius_km * math.sqrt(random.random())
    angle = random.uniform(0, 2 * math.pi)
    lat = near.lat + distance * math.cos(angle) / KM_PER_DEGREE
    km_per_degree_lng = KM_PER_DEGREE * max(math.cos(math.radians(near.lat)), 0.01)
    lng = near.lng + distance * math.sin(angle) / km_per_degree_lng
    return Location(lat=max(-90, min(90, lat)), lng=max(-180, min(180, lng)))


@router.post("/actors")
async def create_actors(body: ActorsRequest) -> ActorsResponse:
    """Create test actors with tokens. Riders come online after their first location ping."""
    riders = [uuid4() for _ in range(body.riders)]
    restaurants = [uuid4() for _ in range(body.restaurants)]
    customers = [uuid4() for _ in range(body.customers)]
    points = [random_point(body.near, RESTAURANT_SPREAD_KM) for _ in restaurants]

    async with pool.connection() as conn:
        for role, ids in (("rider", riders), ("restaurant", restaurants), ("customer", customers)):
            await conn.execute(
                "INSERT INTO users (id, role, name)"
                " SELECT id, %s, 'Eval ' || %s FROM unnest(%s::uuid[]) AS id",
                (role, role, ids),
            )
        await conn.execute(
            "INSERT INTO riders (id, capacity) SELECT id, %s FROM unnest(%s::uuid[]) AS id",
            (body.rider_capacity, riders),
        )
        await conn.execute(
            "INSERT INTO restaurants (id, lat, lng)"
            " SELECT * FROM unnest(%s::uuid[], %s::float8[], %s::float8[])",
            (restaurants, [p.lat for p in points], [p.lng for p in points]),
        )

    return ActorsResponse(
        riders=[
            RiderActor(id=id, token=create_token(id, "rider"), capacity=body.rider_capacity)
            for id in riders
        ],
        restaurants=[Actor(id=id, token=create_token(id, "restaurant")) for id in restaurants],
        customers=[Actor(id=id, token=create_token(id, "customer")) for id in customers],
    )
