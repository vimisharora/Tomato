# Tomato

Backend for a food delivery service handling 50,000 orders a day in one city. When food is ready, it offers the order to the nearest available rider, who has 30 seconds to accept before it moves to the next one.

- **Safe dispatch:** an order never goes to two riders, and no rider gets more than they can carry
- **Live tracking:** customers see rider location, order status and ETA over SSE
- **Payments:** signed webhooks, verified and processed only once
- **AI support:** answers "where is my order?" from real order data
- **Rate limiting:** per-user request limits

**Live:** https://tomato-sigma-three.vercel.app ([API docs](https://tomato-sigma-three.vercel.app/docs), [health](https://tomato-sigma-three.vercel.app/health))

**Stack:** Python, FastAPI, Postgres (Neon), Redis (Upstash), Vercel Functions and Queues, Claude API

## Feature status

| Requirement | Status | Where |
|---|---|---|
| M1 Login, four roles, validation, one error format | Done | [auth.py](app/auth.py), [errors.py](app/errors.py) |
| M2 Order statuses and idempotent creation | Done | [orders.py](app/orders.py), [order_rules.py](app/order_rules.py) |
| M3 Rider locations, offline after 60 seconds | Done | [locations.py](app/locations.py) |
| M4 Dispatch, 30-second offers, safe in parallel | Done | [dispatch.py](app/dispatch.py), [worker.py](worker.py) |
| M5 Live tracking with ETA | Done, over SSE | [stream.py](app/stream.py), [eta.py](app/eta.py) |
| M6 Signed, idempotent payments | Done | [payments.py](app/payments.py) |
| M7 AI support and delay reasons | Done. The live site answers from the template until a Claude API key is added | [support.py](app/support.py), [assistant.py](app/assistant.py), [delays.py](app/delays.py) |
| G1 Tests for dispatch races | Done | [test_dispatch.py](tests/test_dispatch.py) |
| G2 Simulator: 200 orders, 100 riders | Done | [simulate.py](scripts/simulate.py) |
| Bonus: rate limiting | Done | [rate_limit.py](app/rate_limit.py) |
| Bonus: batching, surge-aware assignment | Not built | |

## Test access

One request gives you working tokens for riders, restaurants and customers, so no password is needed:

```bash
curl -X POST https://tomato-sigma-three.vercel.app/api/eval/actors -H "Content-Type: application/json" -d '{"riders": 2, "restaurants": 1, "customers": 1, "near": {"lat": 12.97, "lng": 77.59}, "rider_capacity": 2}'
```

In the [API docs](https://tomato-sigma-three.vercel.app/docs), click **Authorize** and paste a `token`. Each token works for 24 hours.

To test registering and logging in, use `POST /api/auth/register` with a name, email, password and role (restaurants also need a `location`), then `POST /api/auth/login`. An admin can't be registered this way, and the admin login isn't published here.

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

Results for 300 orders placed over 2 minutes with 100 moving riders. "Live" is the deployed site, tested over the internet. "Local" is one server process on a laptop.

| Measure | Live | Local |
|---|---|---|
| Orders delivered | 300 of 300 | 300 of 300 |
| Orders given to two riders | 0 | 0 |
| Riders over capacity | 0 | 0 |
| Failed requests | 0 | 0 |
| Offers left to expire on purpose | 37 | 41 |
| `READY` until the rider sees the offer, typical | 1.4 s | 1.1 s |
| `READY` until the rider sees the offer, longest | 2.5 s | 2.1 s |
| Create an order, 95th percentile | 226 ms | 20 ms |
| Accept an offer, 95th percentile | 175 ms | 13 ms |
| Location ping, 95th percentile | 305 ms | 38 ms |

Riders look for offers every 2 seconds, which is part of the time to see one. The slowest single live request was a ping that took 5.6 s.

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

## AI usage log

I built this with Claude Code (Claude Opus 5.6). Most of the code was written by Claude. I made the product decisions, set up the services, and tested each stage on Vercel.

| Date | Stage | What Claude did | What I did |
|---|---|---|---|
| 25 Dec | Planning | Asked questions about the brief and split it into small tasks | Chose the stack and hosting, and set rules such as the ETA formula and the 20-second retry |
| 25 Dec | Setup: health check, Docker, Postgres, Redis | Suggested the code and checked each step | Added the code, created the Vercel, Neon and Upstash services, and deployed |
| 26 Dec | Queue worker | Edited the code and helped find a failed deployment | Fixed the Vercel settings and confirmed delayed messages live |
| 26 Dec | Database, login and roles | Wrote the code and tests | Practised row locks in Postgres, fixed the build settings, tested the preview and merged |
| 26 Dec | Orders and status rules | Wrote the code and tests | Decided the payment and cancellation rules, then committed the work |
| 27 Dec | Payments, dispatch, tracking, AI support, rate limits, simulator, documents | Wrote the code, tests and documents, ran the load tests, pushed and merged | Decided the rules, set the secrets and tested the preview |

**How the AI's work was checked:** automated tests, and nine deliberate breaks to the locks and checks to confirm the tests notice. One break wasn't caught at first, so a test was added for it.

**AI inside the product:** support answers can use the Claude API. See [AI support](#ai-support).

## Known limits

- The offer check relies on delayed queue messages, so moving to the next rider can take a few seconds more than 30.
- The overdue check runs with other queue messages. If the queue were completely quiet, a lost message would wait for the next one.
- The ETA ignores roads and traffic.
- Riders find offers by asking for them. There is no push to the rider.
