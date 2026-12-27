# Tomato

Backend for a food delivery service handling 50,000 orders a day in one city. When food is ready, it offers the order to the nearest available rider, who has 30 seconds to accept before it moves to the next one.

- **Safe dispatch:** an order never goes to two riders, and no rider gets more than they can carry
- **Live tracking:** customers see rider location, order status and ETA over SSE
- **Payments:** signed webhooks, verified and processed only once
- **AI support:** answers "where is my order?" from real order data
- **Rate limiting:** per-user request limits

**Live:** https://tomato-sigma-three.vercel.app ([API docs](https://tomato-sigma-three.vercel.app/docs), [health](https://tomato-sigma-three.vercel.app/health))

**Stack:** Python, FastAPI, Postgres (Neon), Redis (Upstash), Vercel Functions and Queues, Claude API

## How it fits together

```mermaid
flowchart LR
    C[Customer, restaurant] -->|orders| API[API]
    R[Rider] -->|location, accept| API
    P[Payment provider] -->|signed webhook| API
    API --> PG[(Postgres)]
    API -->|positions| RD[(Redis)]
    API -->|order is READY| Q[Queue]
    Q --> W[Dispatch worker]
    W -->|offers| PG
    W -->|nearest riders| RD
    W -->|check again in 30 s| Q
    RD -->|pub/sub| API
    API -->|SSE| C
```

It is one codebase with clear modules. On Vercel the API and the dispatch worker run as separate functions. [ARCHITECTURE.md](ARCHITECTURE.md) explains the design, the race conditions and the trade-offs.

| Part | Code |
|---|---|
| Orders and status rules | [app/orders.py](app/orders.py), [app/order_rules.py](app/order_rules.py) |
| Dispatch | [app/dispatch.py](app/dispatch.py), [worker.py](worker.py), [app/queue.py](app/queue.py) |
| Rider locations | [app/locations.py](app/locations.py) |
| Live tracking and ETA | [app/stream.py](app/stream.py), [app/eta.py](app/eta.py) |
| Payment webhook | [app/payments.py](app/payments.py) |
| AI support and delay reasons | [app/support.py](app/support.py), [app/assistant.py](app/assistant.py), [app/delays.py](app/delays.py) |

## Run it locally

You need Python 3.12 or newer, and Docker.

```bash
docker compose up -d
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

Fill in `.env`:

```
DATABASE_URL=postgresql://tomato:tomato@127.0.0.1:5432/tomato
REDIS_URL=redis://127.0.0.1:6379/0
JWT_SECRET=<any 32 or more characters>
PAYMENT_WEBHOOK_SECRET=<any text>
EVAL_ENABLED=true
```

Then create the tables, start the server and run the tests:

```bash
python scripts/migrate.py
uvicorn app.main:app --reload
python -m pytest
```

The dispatch worker starts with the server and uses an in-memory queue. Tests use their own database and never touch the one in `.env`.

| Variable | Needed | What it does |
|---|---|---|
| `DATABASE_URL`, `REDIS_URL` | yes | Connections |
| `JWT_SECRET` | yes | Signs login tokens. At least 32 characters |
| `PAYMENT_WEBHOOK_SECRET` | for payments | Without it, the webhook answers 503 |
| `ANTHROPIC_API_KEY` | no | Without it, support answers use a fixed template with the same facts |
| `EVAL_ENABLED` | no | `true` switches on `POST /api/eval/actors`, which hands out tokens. Keep it off in real use |
| `ADMIN_EMAIL`, `ADMIN_PASSWORD` | no | The build creates this admin account |

## Dispatch

```mermaid
sequenceDiagram
    participant R as Restaurant
    participant A as API
    participant Q as Queue
    participant W as Worker
    participant D as Rider
    R->>A: status READY
    A->>Q: dispatch this order
    A-->>R: 200 at once
    Q->>W: dispatch
    W->>W: lock order, take a slot from the nearest free rider, save offer
    W->>Q: check this offer in 30 s
    D->>A: list offers, accept
    alt accepted in time
        A->>A: lock order, check the clock, assign rider
    else ignored
        Q->>W: offer has run out
        W->>W: lock order, expire offer, free the slot, offer to the next rider
    end
```

**Why an order can't go to two riders.** Every step that touches an order's offers first locks the order's row, so those steps run one at a time. Under the lock, an offer is made only if the order has no rider and no open offer. Two unique indexes in Postgres (one open and one accepted offer per order) would refuse a second one even if the code were wrong.

**Why a rider never goes over capacity.** Making an offer takes one of the rider's slots straight away, with the rider's row locked and only while `load < capacity`. Accepting keeps that slot. Expiry or delivery gives it back. A database check also refuses a load above capacity.

**What happens to a late accept.** The accept waits for the order lock, then compares `expires_at` with the database clock. After 30 seconds it gets `409 OFFER_EXPIRED`, even if the worker hasn't processed the expiry yet.

**When nobody accepts.** Once every free rider within 10 km has been asked, a new round starts and all can be asked again. If nobody is free, the order is flagged for admins and tried again every 20 seconds, or as soon as a nearby rider has room.

**If a queue message is lost or repeated.** Every step is safe to run twice. Each worker run also looks for a few overdue orders and picks them up.

## Rider locations

A ping is one Redis round trip and never touches Postgres. It updates the rider's position in a geo index and their last-seen time, and tells anyone tracking that rider. Only the latest position is kept. A rider with no ping for 60 seconds is skipped and removed the next time a search finds them, so no timer is needed.

## Live tracking

```bash
curl -N -H "Authorization: Bearer $TOKEN" https://tomato-sigma-three.vercel.app/api/orders/$ORDER_ID/track
```

| Event | When | Data |
|---|---|---|
| `snapshot` | On connecting | The whole order |
| `status` | The status, rider or payment changed | The whole order |
| `location` | The rider moved | `order_id`, `status`, `rider_location`, `eta_minutes` |
| `end` | Delivered or cancelled | `status`. Don't reconnect after this |

A stream closes after 280 seconds because Vercel stops functions at 300. Connect again for a new snapshot. The token goes in a header, so browsers need `fetch` rather than `EventSource`.

The ETA is straight-line distance x 1.5 at 15 km/h. Before pickup it covers rider to restaurant to customer, and after pickup rider to customer. It is `null` until a rider with a known position is assigned.

## Payments

`POST /api/payments/webhook` checks the HMAC over the raw body, refuses signatures more than 5 minutes old, and saves each event id once. Send a signed test event with:

```bash
python scripts/pay.py ORDER_ID AMOUNT --url https://tomato-sigma-three.vercel.app
```

## AI support

`POST /api/support/ask` with `{"question": "Where is my order?"}`, and an `order_id` if it isn't your latest order.

Claude gets two tools, `get_order_status` and `get_delay_reason`. They take no order id, so it can only see the order the caller is allowed to see. Its answer is replaced by a fixed template if it called no tool, names a status the order hasn't reached, uses a number that isn't in the facts, or takes too long. The real `status` is always returned next to the text.

An order is late 45 minutes after it was placed. The delay reason is the stage that went furthest over its expected time, worked out by plain rules. Admins see all late orders and counts by reason at `GET /api/support/delays`.

## Rate limits

| What | Limit per minute |
|---|---|
| Register and log in | 60 per IP address |
| Create and change orders | 1,200 per user |
| Support questions | 20 per user |

Over the limit, the API answers `429 RATE_LIMITED` with a `Retry-After` header. Location pings aren't limited, because counting one would cost about as much as storing it. To see a 429:

```bash
for i in $(seq 65); do curl -s -o /dev/null -w "%{http_code}\n" -X POST https://tomato-sigma-three.vercel.app/api/auth/login -H "Content-Type: application/json" -d '{"email":"nobody@example.com","password":"wrong-password"}'; done | sort | uniq -c
```

## Load test

The simulator moves riders, places and pays for orders, ignores 10% of offers, delivers the rest, and then checks every order against what the riders were told.

```bash
python scripts/simulate.py
python scripts/simulate.py --url https://tomato-sigma-three.vercel.app --orders 300 --duration 120
```

The first line runs the default 200 orders with 100 riders. `PAYMENT_WEBHOOK_SECRET` must match the server's.

Result on a laptop (one server process, local Postgres and Redis), with 300 orders placed over 2 minutes and 100 moving riders:

| Measure | Result |
|---|---|
| Orders delivered | 300 of 300 |
| Orders given to two riders | 0 |
| Riders over capacity | 0 |
| Offers left to expire on purpose | 41 |
| Failed requests | 0 |
| `READY` until the rider sees the offer | 1.1 s typical, 2.1 s at most. Riders look every 2 s |
| Create an order, 95th percentile | 20 ms |
| Accept an offer, 95th percentile | 13 ms |
| Location ping, 95th percentile | 38 ms |

## Assumptions

| Rule | Why |
|---|---|
| Riders are online after their first location ping | Dispatch can't use a rider without a position |
| A payment doesn't change the status. The restaurant can accept only a paid order | Keeps "paid" and "accepted" as separate facts |
| A repeated webhook event gets 200 and has no effect | Otherwise the provider would keep sending it |
| Orders can be cancelled only while `PLACED` | After that, the restaurant is cooking |
| A paid order that is cancelled gets `refund_due: true` | Sending the refund is outside this project |
| Prices come from the request, in whole currency units | There is no menu in the brief |
| A rider who goes silent after accepting keeps the order, and admins see `rider_offline` once it is late | They may be carrying the food |

## Known limits

- The offer check relies on delayed queue messages, so moving to the next rider can take a few seconds more than 30.
- The overdue check runs with other queue messages. If the queue were completely quiet, a lost message would wait for the next one.
- The ETA ignores roads and traffic.
- Riders find offers by asking for them. There is no push to the rider.
