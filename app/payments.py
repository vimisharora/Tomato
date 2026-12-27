"""Checks the payment provider's signature and records each payment once."""

import hashlib
import hmac
import time
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints

from app import tracking
from app.connections import pool, redis
from app.errors import AppError
from app.events import add_event

TOLERANCE_SECONDS = 5 * 60
PAYMENT_SUCCEEDED = "payment.succeeded"


class PaymentData(BaseModel):
    order_id: UUID
    amount: Annotated[Decimal, Field(ge=0)]


class Event(BaseModel):
    id: Annotated[str, StringConstraints(min_length=1, max_length=255)]
    type: str


class PaymentEvent(Event):
    data: PaymentData


def sign(secret: str, timestamp: int, body: bytes) -> str:
    """The X-Signature header for a body."""
    signed = f"{timestamp}.".encode() + body
    return f"t={timestamp},v1={hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()}"


def verify_signature(
    secret: str, header: str | None, body: bytes, now: float | None = None
) -> None:
    fields = dict(part.strip().partition("=")[::2] for part in (header or "").split(","))
    timestamp, signature = fields.get("t", ""), fields.get("v1", "")
    if not (timestamp.isascii() and timestamp.isdigit() and len(timestamp) < 15 and signature):
        raise AppError(401, "INVALID_SIGNATURE", "Send X-Signature: t=<unix seconds>,v1=<hex>")
    signed = timestamp.encode() + b"." + body
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode(), signature.encode()):
        raise AppError(401, "INVALID_SIGNATURE", "The signature doesn't match the body")
    # Checked after the signature, so only the real provider learns why it was refused
    if abs((time.time() if now is None else now) - int(timestamp)) > TOLERANCE_SECONDS:
        raise AppError(401, "SIGNATURE_EXPIRED", "The signature is more than 5 minutes old")


async def apply_payment(event: PaymentEvent) -> bool:
    """Mark the order as paid. Return False if this event was already handled."""
    order_id = event.data.order_id
    async with pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT status, total, paid_at FROM orders WHERE id = %s FOR UPDATE", (order_id,)
        )
        order = await cursor.fetchone()
        if order is None:
            raise AppError(404, "ORDER_NOT_FOUND", "There is no order with this id")
        # The event id is the primary key, so of two copies only one gets past this line
        cursor = await conn.execute(
            "INSERT INTO payment_events (id, type, order_id, amount) VALUES (%s, %s, %s, %s)"
            " ON CONFLICT DO NOTHING",
            (event.id, event.type, order_id, event.data.amount),
        )
        if cursor.rowcount == 0:
            return False
        status, total, paid_at = order
        if event.data.amount != total:
            raise AppError(409, "AMOUNT_MISMATCH", "The amount doesn't match the order's total")
        if paid_at is not None:
            return True
        await conn.execute(
            "UPDATE orders SET paid_at = now(), refund_due = %s, updated_at = now() WHERE id = %s",
            (status == "CANCELLED", order_id),
        )
        await add_event(conn, order_id, "PAID", actor_role="payment_provider")
    await tracking.order_changed(redis, order_id)
    return True
