from uuid import UUID

from psycopg import AsyncConnection

from app.auth import CurrentUser


async def add_event(
    conn: AsyncConnection,
    order_id: UUID,
    event: str,
    actor: CurrentUser | None = None,
    actor_role: str = "system",
) -> None:
    """Add a line to the order's history. Without an actor, the system did it."""
    await conn.execute(
        "INSERT INTO order_events (order_id, event, actor_id, actor_role) VALUES (%s, %s, %s, %s)",
        (order_id, event, actor and actor.id, actor.role if actor else actor_role),
    )
