-- One id per person. restaurants and riders share the id of their user row,
-- so the id in a token is also the restaurant or rider id used in URLs.
CREATE TABLE users (
    id            uuid PRIMARY KEY,
    role          text NOT NULL CHECK (role IN ('customer', 'restaurant', 'rider', 'admin')),
    name          text NOT NULL,
    email         text,
    password_hash text,
    created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX users_email_key ON users (lower(email));

CREATE TABLE restaurants (
    id  uuid PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
    lat double precision NOT NULL CHECK (lat BETWEEN -90 AND 90),
    lng double precision NOT NULL CHECK (lng BETWEEN -180 AND 180)
);

-- load counts slots in use: live offers plus undelivered orders.
-- The CHECK is the last line of defence against going over capacity.
CREATE TABLE riders (
    id       uuid PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
    capacity integer NOT NULL DEFAULT 2 CHECK (capacity > 0),
    load     integer NOT NULL DEFAULT 0,
    CONSTRAINT riders_load_within_capacity CHECK (load BETWEEN 0 AND capacity)
);
