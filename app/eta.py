"""How long until the food arrives. Straight-line distance x 1.5, at 15 km/h."""

from app.geo import Location, distance_km
from app.order_rules import OrderStatus

ROAD_FACTOR = 1.5
SPEED_KMH = 15
MINUTES_PER_KM = ROAD_FACTOR / SPEED_KMH * 60


def eta_minutes(
    status: OrderStatus, rider: Location | None, pickup: Location, dropoff: Location | None
) -> float | None:
    """None until a rider is assigned and has sent a location, and after the order ends."""
    if rider is None or dropoff is None:
        return None
    if status == "READY":
        distance = distance_km(rider, pickup) + distance_km(pickup, dropoff)
    elif status == "PICKED_UP":
        distance = distance_km(rider, dropoff)
    else:
        return None
    return round(distance * MINUTES_PER_KM, 1)
