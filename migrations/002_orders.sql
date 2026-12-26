CREATE TABLE orders (
    id              uuid PRIMARY KEY,
    customer_id     uuid NOT NULL REFERENCES users (id),
    restaurant_id   uuid NOT NULL REFERENCES restaurants (id),
    rider_id        uuid REFERENCES riders (id),
    status          text NOT NULL DEFAULT 'PLACED'
        CHECK (status IN ('PLACED', 'ACCEPTED', 'READY', 'PICKED_UP', 'DELIVERED', 'CANCELLED')),
    total           numeric(12, 2) NOT NULL CHECK (total >= 0),
    dropoff_lat     double precision CHECK (dropoff_lat BETWEEN -90 AND 90),
    dropoff_lng     double precision CHECK (dropoff_lng BETWEEN -180 AND 180),
    paid_at         timestamptz,
    refund_due      boolean NOT NULL DEFAULT false,
    dispatch_due_at timestamptz,
    needs_attention boolean NOT NULL DEFAULT false,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX orders_customer_idx ON orders (customer_id, created_at DESC);
CREATE INDEX orders_restaurant_idx ON orders (restaurant_id, created_at DESC);
CREATE INDEX orders_rider_idx ON orders (rider_id) WHERE rider_id IS NOT NULL;
CREATE INDEX orders_waiting_idx ON orders (dispatch_due_at)
    WHERE status = 'READY' AND rider_id IS NULL;

CREATE TABLE order_items (
    id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id uuid NOT NULL REFERENCES orders (id) ON DELETE CASCADE,
    name     text NOT NULL,
    quantity integer NOT NULL CHECK (quantity > 0),
    price    numeric(12, 2) NOT NULL CHECK (price >= 0)
);

CREATE INDEX order_items_order_idx ON order_items (order_id);

-- The history of an order: what happened, when, and who did it.
CREATE TABLE order_events (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id   uuid NOT NULL REFERENCES orders (id) ON DELETE CASCADE,
    event      text NOT NULL,
    actor_id   uuid,
    actor_role text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX order_events_order_idx ON order_events (order_id, id);
