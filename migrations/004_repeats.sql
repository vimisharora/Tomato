-- The provider's event id is the primary key, so an event can only be recorded once.
CREATE TABLE payment_events (
    id          text PRIMARY KEY,
    type        text NOT NULL,
    order_id    uuid REFERENCES orders (id) ON DELETE CASCADE,
    amount      numeric(12, 2),
    received_at timestamptz NOT NULL DEFAULT now()
);

-- One order per customer and Idempotency-Key. The hash spots a key reused with a different body.
CREATE TABLE idempotency_keys (
    customer_id  uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    key          text NOT NULL,
    request_hash text NOT NULL,
    order_id     uuid NOT NULL REFERENCES orders (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED,
    created_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (customer_id, key)
);
