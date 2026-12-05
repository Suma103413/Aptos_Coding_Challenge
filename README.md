# P1: Omnichannel inventory reservation and allocation

Python 3.12, FastAPI, PostgreSQL 16. Two identical API replicas share one Postgres. A mock payment provider lives in `harness/`.

## Run
```
docker compose up --build
```
Starts Postgres, the mock payment provider (:9000), and two replicas (api1 :8001, api2 :8002). Migrations run on startup.

Check: `curl localhost:8001/ready` and `curl localhost:8002/ready` return `"db": true`.

**Port note:** if another Postgres already uses port 5432 on your machine, create a `.env` file with `POSTGRES_PORT=55432` and set `DATABASE_URL=postgresql://app:app@localhost:55432/inventory` in the terminal you run tests and harness scripts from.

## API
- `POST /reservations`: hold a cart for 5 minutes (stock is held at specific nodes). Needs an `Idempotency-Key` header.
- `POST /checkout`: reserve and pay in one call (cart body), or check out an existing hold (`{"reservation_id": ...}`). Returns 201 CONFIRMED, 402 PAYMENT_DECLINED/FAILED, 202 PAYMENT_UNKNOWN, 409 OUT_OF_STOCK.
- `GET /orders/{id}`: order, saga and payment state, shipments. `GET /reservations/{id}`.
- Interactive docs: http://localhost:8001/docs

## Tests (need the stack running; run from the project root)
```
python -m venv .venv ; .\.venv\Scripts\Activate.ps1 ; pip install -r requirements.txt
python -m pytest tests -v
```
Tests cover the hard parts: last-unit race across two replicas, opposite-order deadlock, safety stock, idempotent replays and concurrent duplicates, zombie owner fencing, payment decline/unknown/void paths, three simulated crash points in the saga, and "break on purpose" mutation tests (remove the stock guard; the invariant checker must catch the oversell).

## Harness (`harness/`)
```
python -m harness.generate_data --seed 42                  # 5 warehouses, 200 stores, 50 SKUs, ~1,200 units
python -m harness.load_reserve --n 5000 --concurrency 100  # reservation load + live invariant checks
python -m harness.load_checkout --n 5000 --concurrency 100 --abandon-rate 0.1 --kill-after 15 --kill-service api1
python -m harness.replay_idempotency --n 500               # replay random keys, nothing may change
python -m harness.invariants                               # check the database any time
```
`load_checkout` with `--kill-after` sends SIGKILL to a replica mid-run (`docker compose kill -s SIGKILL api1`; restart it with `docker compose start api1`). It passes only if invariants hold live and at the end, every saga settles, reserved stock returns to 0, and money matches orders. For a quick run, set `RESERVATION_TTL_SECONDS=30` before `docker compose up`.

## Known limits (honest list)
- **Allocator is greedy** (nearest node first per SKU). It can split shipments where one node could fill the whole order; a unit test documents this. The exact allocator is not built, so the "strictly fewer splits than greedy" goal is not met.
- Prices are a placeholder (qty x 1999 minor units); the assignment has no price catalog.
- Customer distance uses haversine from lat/lng sent on the request (assumption).
- Idempotency keys are never cleaned up; waiting for an in-progress key polls every 50 ms.
- Single Postgres (no HA). No authentication. Payment provider is a mock.
- Throughput was measured only on a laptop under Docker Desktop and was modest; hold creation does many round trips inside one transaction and was not optimised.
- `ALLOCATING` saga state exists in the schema but is unused.

## With another week
1. Exact allocator: search node subsets by increasing size (fewest shipments), then least distance, with pruning, a time bound, and greedy fallback; benchmark report vs greedy; "why this node" explain endpoint.
2. Cut round trips in the hold transaction (batched UPDATEs or pipeline mode) and sharded counters for hot SKUs, with measured throughput.
3. Idempotency key TTL cleanup and LISTEN/NOTIFY instead of polling.
4. CI pipeline, and a full 6-minute kill-and-expire run in CI.