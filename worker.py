import time

from vercel.queue import Message, subscribe


@subscribe(topic="dispatch")
async def handle_dispatch(message: Message[dict[str, object]]) -> None:
    sent_at = float(message.payload["sent_at"])
    waited = time.time() - sent_at
    print(f"WORKER got {message.message_id} after {waited:.1f}s", flush=True)
