-- ready_at decides which waiting order is served first.
-- A round ends when every nearby rider has had a chance; then all can be asked again.
ALTER TABLE orders
    ADD COLUMN ready_at       timestamptz,
    ADD COLUMN dispatch_round integer NOT NULL DEFAULT 1;

ALTER TABLE offers ADD COLUMN round integer NOT NULL DEFAULT 1;
