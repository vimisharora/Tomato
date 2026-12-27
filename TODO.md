# To do

## Setup
- [x] API deployed with a health check
- [x] Postgres and Redis connected
- [x] Queue worker with delayed messages

## Core
- [x] Database schema and migrations
- [x] Auth and roles: customer, restaurant, rider, admin
- [x] Input validation and one error format
- [x] Orders with idempotent creation
- [x] Order state machine and cancellation rules
- [x] Signed payment webhook
- [x] Rider locations and offline detection
- [x] Dispatch: nearest rider, 30-second offers, retries
- [x] Live tracking with ETA
- [x] AI support and delay reasons

## Quality
- [x] Race tests for dispatch
- [x] Simulator: 200 orders, 100 moving riders
- [x] Rate limiting
- [x] Tests in CI
- [x] API docs and README
