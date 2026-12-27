"""Which status can follow which, and who may make each move. No database code here."""

from typing import Literal

from app.auth import Role

OrderStatus = Literal["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]

# Any pair that isn't listed is an illegal move
MOVES: dict[tuple[OrderStatus, OrderStatus], frozenset[Role]] = {
    ("PLACED", "ACCEPTED"): frozenset({"restaurant"}),
    ("PLACED", "CANCELLED"): frozenset({"customer", "restaurant", "admin"}),
    ("ACCEPTED", "READY"): frozenset({"restaurant"}),
    ("READY", "PICKED_UP"): frozenset({"rider"}),
    ("PICKED_UP", "DELIVERED"): frozenset({"rider"}),
}


def is_legal(current: OrderStatus, new: OrderStatus) -> bool:
    return (current, new) in MOVES


def roles_for(current: OrderStatus, new: OrderStatus) -> frozenset[Role]:
    return MOVES.get((current, new), frozenset())
