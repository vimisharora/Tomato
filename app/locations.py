"""Rider positions. They live only in Redis: Postgres is never written on a ping.

riders:geo   a geo index with each rider's latest position
riders:seen  a sorted set with the time of each rider's last ping
"""

import json
import time
from datetime import UTC, datetime
from uuid import UUID

from redis.asyncio import Redis

from app.connections import redis_key
from app.geo import Location

OFFLINE_AFTER_SECONDS = 60

GEO_KEY = redis_key("riders", "geo")
SEEN_KEY = redis_key("riders", "seen")


class RiderLocation(Location):
    updated_at: datetime


def rider_channel(rider_id: UUID) -> str:
    return redis_key("rider", rider_id)


async def record_ping(
    redis: Redis, rider_id: UUID, location: Location, at: float | None = None
) -> None:
    """Three commands in one round trip: position, last-seen time, and a note to live trackers."""
    at = time.time() if at is None else at
    message = json.dumps({"lat": location.lat, "lng": location.lng, "at": at})
    async with redis.pipeline(transaction=False) as pipe:
        pipe.geoadd(GEO_KEY, (location.lng, location.lat, str(rider_id)))
        pipe.zadd(SEEN_KEY, {str(rider_id): at})
        pipe.publish(rider_channel(rider_id), message)
        await pipe.execute()


async def nearest_riders(redis: Redis, near: Location, radius_km: float) -> list[UUID]:
    """Online riders within the radius, nearest first. Riders found to be silent are removed."""
    riders = await redis.geosearch(
        GEO_KEY,
        longitude=near.lng,
        latitude=near.lat,
        radius=radius_km,
        unit="km",
        sort="ASC",
    )
    if not riders:
        return []
    last_seen = await redis.zmscore(SEEN_KEY, riders)
    cutoff = time.time() - OFFLINE_AFTER_SECONDS
    online, silent = [], []
    for rider, seen in zip(riders, last_seen, strict=True):
        (online if seen is not None and seen >= cutoff else silent).append(rider)
    if silent:
        async with redis.pipeline(transaction=False) as pipe:
            pipe.zrem(GEO_KEY, *silent)
            pipe.zrem(SEEN_KEY, *silent)
            await pipe.execute()
    return [UUID(rider) for rider in online]


async def rider_location(redis: Redis, rider_id: UUID) -> RiderLocation | None:
    """The last known position, even if the rider has just gone silent."""
    async with redis.pipeline(transaction=False) as pipe:
        pipe.geopos(GEO_KEY, str(rider_id))
        pipe.zscore(SEEN_KEY, str(rider_id))
        positions, seen = await pipe.execute()
    if not positions or positions[0] is None or seen is None:
        return None
    lng, lat = positions[0]
    return RiderLocation(
        lat=round(lat, 6), lng=round(lng, 6), updated_at=datetime.fromtimestamp(seen, UTC)
    )


async def silent_riders(redis: Redis, rider_ids: list[UUID]) -> set[UUID]:
    """Which of these riders have not sent a location for 60 seconds."""
    if not rider_ids:
        return set()
    last_seen = await redis.zmscore(SEEN_KEY, [str(rider_id) for rider_id in rider_ids])
    cutoff = time.time() - OFFLINE_AFTER_SECONDS
    return {
        rider_id
        for rider_id, seen in zip(rider_ids, last_seen, strict=True)
        if seen is None or seen < cutoff
    }
