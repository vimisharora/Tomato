from typing import Annotated

from fastapi import APIRouter, Header, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError

from app.config import settings
from app.errors import AppError, ErrorResponse
from app.payments import (
    PAYMENT_SUCCEEDED,
    Event,
    PaymentEvent,
    apply_payment,
    verify_signature,
)

router = APIRouter(prefix="/api/payments", tags=["payments"])


class WebhookResponse(BaseModel):
    received: bool = True
    duplicate: bool = False


@router.post(
    "/webhook",
    responses={status: {"model": ErrorResponse} for status in (401, 404, 409, 503)},
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": PaymentEvent.model_json_schema()}},
        }
    },
)
async def webhook(
    request: Request,
    x_signature: Annotated[
        str | None,
        Header(description='`t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`'),
    ] = None,
) -> WebhookResponse:
    """Called by the payment provider. Sending the same event twice has no second effect."""
    if not settings.payment_webhook_secret:
        raise AppError(503, "PAYMENTS_NOT_CONFIGURED", "PAYMENT_WEBHOOK_SECRET is not set")
    body = await request.body()  # the exact bytes that were signed
    verify_signature(settings.payment_webhook_secret, x_signature, body)
    try:
        if Event.model_validate_json(body).type != PAYMENT_SUCCEEDED:
            return WebhookResponse()  # nothing to do for other events
        event = PaymentEvent.model_validate_json(body)
    except ValidationError as error:
        raise RequestValidationError(
            [{**detail, "loc": ("body", *detail["loc"])} for detail in error.errors()]
        ) from None
    return WebhookResponse(duplicate=not await apply_payment(event))
