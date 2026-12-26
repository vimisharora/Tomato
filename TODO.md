# To do

## Setup
- [x] API deployed with a health check
- [x] Postgres and Redis connected
- [x] Queue worker with delayed messages

## Core
- [x] Database schema and migrations
- [x] Auth and roles: customer, restaurant, rider, admin
- [x] Input validation and one error format
- [ ] Orders with idempotent creation
- [ ] Order state machine and cancellation rules
- [ ] Signed payment webhook
- [ ] Rider locations and offline detection
- [ ] Dispatch: nearest rider, 30-second offers, retries
- [ ] Live tracking with ETA
- [ ] AI support and delay reasons

## Quality
- [ ] Race tests for dispatch
- [ ] Simulator: 200 orders, 100 moving riders
- [ ] Rate limiting
- [ ] Tests in CI
- [ ] API docs and README
