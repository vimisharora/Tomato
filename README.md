# Tomato

Backend for a food delivery service handling 50,000 orders a day in one city. When food is ready, it offers the order to the nearest available rider, who has 30 seconds to accept before it moves to the next one.

- **Safe dispatch:** an order never goes to two riders, and no rider gets more than they can carry
- **Live tracking:** customers see rider location, order status and ETA over SSE
- **Payments:** signed webhooks, verified and processed only once
- **AI support:** answers "where is my order?" from real order data
- **Rate limiting:** per-user request limits

**Stack:** Python, FastAPI, Postgres (Neon), Redis (Upstash), Vercel Functions and Queues

**Status:** in development. 