"""The dispatch worker. Vercel Queues runs this in its own function, never in an API request."""

from typing import Any

from vercel.queue import Message, subscribe

from app import dispatch
from app.connections import worker_connections
from app.queue import TOPIC


@subscribe(topic=TOPIC, retry_after=5)
async def handle_dispatch(message: Message[dict[str, Any]]) -> None:
    async with worker_connections() as (conn, redis):
        await dispatch.handle(conn, redis, message.payload)
