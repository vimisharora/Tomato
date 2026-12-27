# Architecture

How Tomato works inside, and why it is built this way. For setup and API examples, see the [README](README.md).

## Overview

```mermaid
flowchart TB
    subgraph clients [Clients]
        C[Customer]
        S[Restaurant]
        R[Rider]
        P[Payment provider]
    end
    subgraph vercel [Vercel]
        API["API function<br/>FastAPI"]
        Q["Vercel Queue<br/>topic: dispatch"]
        W["Worker function<br/>worker.py"]
    end
    PG[("Postgres<br/>orders, offers, payments")]
    RD[("Redis<br/>positions, pub/sub, rate limits")]
    AI[Claude API]

    C & S & R & P --> API
    API --> PG
    API <--> RD
    API -->|after commit| Q
    Q --> W
    W -->|delayed checks| Q
    W --> PG
    W --> RD
    API --> AI
```

It is one codebase, deployed as two functions: the API and the dispatch worker. They share modules but no memory, so everything they both need is in Postgres, Redis or the queue.

Each store has one job:

| Store | Holds | Why there |
|---|---|---|
| Postgres | Orders, offers, rider load, payments, history | Needs transactions and locks. It decides what is true |
| Redis | Latest rider positions, live messages, request counts | Changes constantly, and is rebuilt within seconds if lost |
| Queue | Work to do now or in 30 seconds | Survives a restart, which an in-process timer would not |

## Modules

| Module | Job |
|---|---|
| [app/routers/](app/routers) | HTTP only: read the request, check the role, call a module |
| [app/order_rules.py](app/order_rules.py) | Which status can follow which, and who may do it. No database code |
| [app/orders.py](app/orders.py) | Create, read and change orders |
| [app/payments.py](app/payments.py) | Check signatures and record payments |
| [app/dispatch.py](app/dispatch.py) | Make, expire and accept offers |
| [app/queue.py](app/queue.py), [worker.py](worker.py) | Send and receive dispatch messages |
| [app/locations.py](app/locations.py) | Store pings and find nearby online riders |
| [app/tracking.py](app/tracking.py), [app/stream.py](app/stream.py), [app/eta.py](app/eta.py) | Announce changes, stream them, estimate arrival |
| [app/support.py](app/support.py), [app/assistant.py](app/assistant.py), [app/delays.py](app/delays.py) | Gather facts, let Claude word them, classify delays |
| [app/rate_limit.py](app/rate_limit.py), [app/auth.py](app/auth.py), [app/errors.py](app/errors.py) | Limits, tokens and roles, one error format |

## Order lifecycle

```mermaid
stateDiagram-v2
    [*] --> PLACED: customer orders
    PLACED --> ACCEPTED: restaurant, only if paid
    PLACED --> CANCELLED: customer, restaurant or admin
    ACCEPTED --> READY: restaurant, starts dispatch
    READY --> PICKED_UP: assigned rider
    PICKED_UP --> DELIVERED: assigned rider, frees a slot
    DELIVERED --> [*]
    CANCELLED --> [*]
```

Any other move gets `409`. A status change locks the order's row first, so two changes at once take turns and the second is checked against the new status.

Being paid and having a rider are separate facts (`paid_at`, `rider_id`), not statuses. This keeps the list of statuses short.

**Creating an order twice.** The `Idempotency-Key` is saved in the same transaction as the order, with the customer and key as its primary key. If two copies arrive together, Postgres makes the second wait, and it then returns the first one's order. The same key with a different body gets `409`.

## Data model

```mermaid
erDiagram
    users ||--o| restaurants : "same id"
    users ||--o| riders : "same id"
    users ||--o{ orders : places
    restaurants ||--o{ orders : prepares
    riders |o--o{ orders : delivers
    orders ||--|{ order_items : contains
    orders ||--|{ order_events : history
    orders ||--o{ offers : "offered through"
    riders ||--o{ offers : receives
    orders ||--o{ payment_events : "paid by"
    orders ||--|| idempotency_keys : "created with"
```

Rules that must never break are also enforced by the database:

| Rule | Enforced by |
|---|---|
| One open offer per order | Unique index on `offers (order_id)` where `PENDING` |
| One accepted offer per order | Unique index on `offers (order_id)` where `ACCEPTED` |
| A rider's load stays within capacity | `CHECK (load BETWEEN 0 AND capacity)` |
| A payment event counts once | The provider's event id is the primary key |
| One order per idempotency key | Primary key on customer and key |

`order_events` records what happened, when and who did it. Delay reasons are worked out from it.

## Dispatch

Three kinds of message drive the worker:

| Message | Sent when | The worker then |
|---|---|---|
| `dispatch` | An order becomes `READY`, or 20 seconds after no rider was free | Offers the order to the nearest free rider |
| `offer_expiry` | 30 seconds after an offer is made | Expires it if nobody accepted, and asks the next rider |
| `slot_freed` | A rider delivers an order | Serves the longest-waiting order near that rider |

### Making an offer

1. Read online riders within 10 km from Redis, nearest first.
2. Start a transaction and lock the order. Stop if it isn't `READY`, has a rider, or has an open offer.
3. Leave out riders already asked in this round.
4. Lock the first rider with a free slot, and add 1 to their `load`.
5. Save the offer with `expires_at` 30 seconds from now, and commit.
6. Queue the expiry check.

If every free rider has been asked, a new round begins and all can be asked again.

### Races

Locks are always taken in the same order, the order's row and then the rider's, so two transactions can't block each other forever.

| Race | What stops it | Test |
|---|---|---|
| The same message handled twice at once | The second waits for the order lock, then sees the open offer and stops | `test_race_repeated_messages_make_one_offer` |
| Many orders want the same rider | The rider's row is locked, and `load < capacity` is checked again after waiting | `test_race_many_orders_never_exceed_capacity` |
| A rider accepts many times at once | The order lock. Repeats get the same success and change nothing | `test_race_twenty_accepts_for_one_offer` |
| An accept meets an expiry | Both need the order lock. The accept reads the offer again once it has it | `test_accept_waits_its_turn_then_checks_again` |
| An expiry handled twice | Only a `PENDING` offer can expire, so the slot is returned once | `test_race_repeated_expiry_frees_one_slot` |

These tests are in [tests/test_dispatch.py](tests/test_dispatch.py). Removing the matching lock or check makes them fail.

**One clock.** `expires_at` is set and compared using the Postgres clock. Functions on different machines may disagree about the time, and a queue message may be late, but neither changes who wins.

## Rider locations

Each ping is three Redis commands in one round trip, with no Postgres write:

| Command | Purpose |
|---|---|
| `GEOADD riders:geo` | Latest position, searchable by distance |
| `ZADD riders:seen` | Time of the last ping |
| `PUBLISH rider:<id>` | Tells anyone tracking this rider |

A search skips riders silent for over 60 seconds and removes them. This needs no timer, and one new ping brings a rider back.

Every key starts with the environment name, because previews and production share one Redis.

## Live tracking

```mermaid
sequenceDiagram
    participant C as Customer
    participant A as API
    participant X as Redis
    participant P as Postgres
    C->>A: GET /api/orders/:id/track
    A->>P: is this their order?
    A->>X: subscribe to the order
    A->>P: read the order
    A-->>C: snapshot
    X-->>A: order changed
    A->>P: read it again
    A-->>C: status
    X-->>A: rider moved
    A-->>C: location and ETA
```

It subscribes before reading the snapshot, so a change between the two isn't missed. "Order changed" messages carry no details: the stream reads the order again, so it always shows saved data. It also checks every 15 seconds in case a message was lost.

SSE was chosen over WebSockets because the data only flows one way.

## Payments

The webhook checks the HMAC over the exact bytes received, before reading the JSON. The timestamp is part of what is signed, so an old event can't be given a new time. Then, in one transaction, it locks the order, saves the event id, compares the amount with the total and marks the order as paid. If the amount is wrong, everything is undone, including the event id.

## AI support

```mermaid
flowchart LR
    Q[Question] --> A{Allowed to see<br/>this order?}
    A -->|no| E[403 or 404]
    A -->|yes| M[Claude]
    M <-->|tool calls| F[Facts from Postgres and Redis]
    M --> K{Matches<br/>the facts?}
    K -->|yes| R[Claude's answer]
    K -->|no, or Claude failed| T[Template from the same facts]
```

Access is checked before Claude is called. The tools take no order id, so no wording of the question can reach another order. The check on the answer is a set of simple text rules, so it may reject a correct answer, which then becomes a template. The response always includes the saved `status`, whatever the text says.

Delay reasons don't use AI. They compare the time spent in each stage with what is expected: payment 5 minutes, restaurant 20, finding a rider 2, delivery 18.

## When something fails

| Failure | What happens |
|---|---|
| A queue message can't be sent | The status change still succeeds. A later worker run finds the overdue order |
| A queue message arrives twice, or late | Every step checks the saved state first, so repeats do nothing |
| The worker crashes midway | The transaction is undone and the queue delivers the message again |
| The rider goes silent after accepting | The order stays with them, and admins see `rider_offline` once it is late |
| Redis is down | Orders can still be created, paid and changed. Pings, new offers and live tracking stop |
| Postgres is down or too busy | Requests fail with an error. No free connection within 10 seconds gives `503` |
| Claude is slow, down or wrong | The customer gets the template |

## Scale

50,000 orders a day is about 0.6 a second on average. If the busiest hour is 10 times that, it is about 6 a second. The load test placed 2.5 a second against one local process, with 95% of order requests under 20 ms, so the peak has **not** been tested yet. Full results are in the [README](README.md#load-test).

Pings are the largest load. For example, 2,000 riders would send 400 a second, or 1,200 Redis commands. That is why they stay out of Postgres.

What would need work first as it grows:

1. **Open streams.** Each one holds a Redis connection and a running function. A shared subscription per process would cut the connections.
2. **Worker connections.** Each message opens its own database connection. This is simple and safe, but slower than reusing them.
3. **More cities.** All riders share one geo index. One index per city would keep searches small.

## Choices and their costs

| Choice | Instead of | Gain | Cost |
|---|---|---|---|
| Lock rows in Postgres | Locks in Redis | The lock and the data can't disagree, and a crash releases it | Work on one order waits its turn |
| Take the slot when offering | When accepting | A rider can always accept what they are offered | An ignored offer holds a slot for 30 seconds |
| Ask one rider at a time | Ask several at once | The nearest rider gets first chance, and nobody loses a race | Each ignored offer adds 30 seconds |
| Delayed queue messages | A timer or a scheduled job | Works with functions that start and stop | The next offer can be a few seconds late |
| Plain SQL | An ORM | The locks are visible in the code | More SQL to write |
| One codebase | Separate services | One deploy, shared rules | The parts are released together |
