CREATE TABLE offers (
    id         uuid PRIMARY KEY,
    order_id   uuid NOT NULL REFERENCES orders (id) ON DELETE CASCADE,
    rider_id   uuid NOT NULL REFERENCES riders (id),
    status     text NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'ACCEPTED', 'EXPIRED')),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL
);

-- At most one live offer and one accepted offer per order, whatever the code does.
CREATE UNIQUE INDEX offers_one_pending_per_order ON offers (order_id) WHERE status = 'PENDING';
CREATE UNIQUE INDEX offers_one_accepted_per_order ON offers (order_id) WHERE status = 'ACCEPTED';

CREATE INDEX offers_rider_pending_idx ON offers (rider_id) WHERE status = 'PENDING';
CREATE INDEX offers_order_idx ON offers (order_id, created_at);
