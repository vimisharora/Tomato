"""Pretend to be the payment provider: sign a payment event and send it.

    python scripts/pay.py ORDER_ID AMOUNT [--url https://...] [--event-id ID]
"""

import argparse
import json
import os
import sys
import time
from uuid import uuid4

import httpx
from dotenv import dotenv_values

from simulate import sign

parser = argparse.ArgumentParser(description="Send a signed payment event")
parser.add_argument("order_id")
parser.add_argument("amount", type=float, help="the order's total")
parser.add_argument("--url", default="http://127.0.0.1:8000")
parser.add_argument("--event-id", default=None, help="send the same id again to test repeats")
options = parser.parse_args()

secret = os.environ.get("PAYMENT_WEBHOOK_SECRET") or dotenv_values(".env").get(
    "PAYMENT_WEBHOOK_SECRET"
)
if not secret:
    sys.exit("Set PAYMENT_WEBHOOK_SECRET to the server's value")

event = {
    "id": options.event_id or f"evt_{uuid4().hex}",
    "type": "payment.succeeded",
    "data": {"order_id": options.order_id, "amount": options.amount},
}
body = json.dumps(event).encode()
signature = sign(secret, int(time.time()), body)
response = httpx.post(
    f"{options.url.rstrip('/')}/api/payments/webhook",
    content=body,
    headers={"Content-Type": "application/json", "X-Signature": signature},
)
print(f"Event {event['id']}: {response.status_code} {response.text}")
sys.exit(not response.is_success)
