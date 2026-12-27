from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.auth import CurrentUser, require_role
from app.connections import redis
from app.dispatch import accept_offer, live_offers
from app.errors import AppError, ErrorResponse
from app.geo import Location
from app.locations import record_ping

router = APIRouter(
    prefix="/api/riders/{rider_id}",
    tags=["riders"],
    responses={status: {"model": ErrorResponse} for status in (401, 403)},
)


async def own_account(
    rider_id: UUID, rider: Annotated[CurrentUser, Depends(require_role("rider"))]
) -> CurrentUser:
    if rider.id != rider_id:
        raise AppError(403, "FORBIDDEN", "Riders can only use their own account")
    return rider


Rider = Annotated[CurrentUser, Depends(own_account)]


class Ping(Location):
    lat: Annotated[float, Field(ge=-85, le=85)]  # Redis can't index the poles


class PingResponse(BaseModel):
    online: bool = True


class Offer(BaseModel):
    offer_id: UUID
    order_id: UUID


class OffersResponse(BaseModel):
    offers: list[Offer]


class AcceptResponse(Offer):
    rider_id: UUID
    status: str = "ACCEPTED"


@router.post("/location")
async def ping(body: Ping, rider: Rider) -> PingResponse:
    """Send every 5 seconds. A rider goes offline after 60 seconds without one."""
    await record_ping(redis, rider.id, body)
    return PingResponse()


@router.get("/offers")
async def offers(rider: Rider) -> OffersResponse:
    """The rider's open offers. Each one lasts 30 seconds."""
    rows = await live_offers(rider.id)
    return OffersResponse(offers=[Offer(offer_id=row[0], order_id=row[1]) for row in rows])


@router.post(
    "/offers/{offer_id}/accept",
    responses={status: {"model": ErrorResponse} for status in (404, 409)},
)
async def accept(offer_id: UUID, rider: Rider) -> AcceptResponse:
    """Take the order. After 30 seconds this returns 409 with the code `OFFER_EXPIRED`."""
    order_id = await accept_offer(rider, offer_id)
    return AcceptResponse(offer_id=offer_id, order_id=order_id, rider_id=rider.id)
