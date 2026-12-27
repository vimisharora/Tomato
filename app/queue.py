"""Sends work to the dispatch worker through Vercel Queues.

Away from Vercel, the same worker runs against the queue library's in-memory server,
so local development uses the same delivery path.
"""

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from vercel.queue import QueueClient

logger = logging.getLogger(__name__)

TOPIC = "dispatch"
ON_VERCEL = any(os.environ.get(name) for name in ("VERCEL", "VERCEL_ENV", "VERCEL_REGION"))

_local_client: QueueClient | None = None


async def publish(message: dict[str, Any], delay: int = 0) -> None:
    client = _local_client or QueueClient()
    await client.send(TOPIC, message, delay=delay or None)


async def publish_or_log(message: dict[str, Any], delay: int = 0) -> None:
    """For use after a commit, when it is too late to fail the request.

    A lost message is not a lost order: the worker also looks for overdue orders.
    """
    try:
        await publish(message, delay)
    except Exception:
        logger.exception("Could not queue %s", message)


@asynccontextmanager
async def local_queue() -> AsyncIterator[None]:
    global _local_client
    if ON_VERCEL:
        yield
        return
    from vercel.queue.embedded import embedded_queue_service

    import worker  # noqa: F401  (registers the subscriber)

    async with embedded_queue_service() as service:
        _local_client = service.get_async_client()
        try:
            yield
        finally:
            _local_client = None
