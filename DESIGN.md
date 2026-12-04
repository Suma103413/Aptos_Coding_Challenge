# DESIGN.md: P1 Omnichannel inventory reservation and allocation

> WORKING DRAFT written with AI help. Before submitting, REWRITE the final 1-2 page version in my own words
> (rubric: "design doc must be your own reasoning"). Keep this file in sync with the code.

## 1. The hard core (named before coding)
1. **Zero oversell across 2 replicas, no global lock** -> atomic conditional UPDATE per (sku,node) row + DB CHECK constraints.
2. **Payment timeout = UNKNOWN** -> persisted PAYMENT_UNKNOWN state, stock stays held, reconcile with provider.
3. **Allocation = set cover** -> exact bounded search (min shipments, then min distance), greedy fallback, measured vs greedy.
4. **Saga recovery after kill -9** -> saga state in Postgres + lease; recovery worker on every replica resumes it.
Plus: idempotency that survives crashes and in-flight replays.

## 2. Consistency model
Postgres is the single source of truth and the only coordination point. Strong consistency per (sku,node) row via
row locks; multi-row operations are single transactions with rows touched in sorted order. No cache, no Redis locks.
Replicas are stateless; any replica can resume any saga. Delivery semantics: at-least-once with idempotent steps = effectively once.

## 3. Assumptions
- One order = one reservation = one cart. Quantities are positive integers.
- Reservation TTL 5 min (configurable). Checkout confirms the hold (no TTL while saga runs).
- Customer location supplied on reservation request; distances via haversine (D-008).
- Payment provider is a mock HTTP service in harness/ with 15% decline, 5% timeout, supports "get payment status by key".
- Single Postgres instance (no HA); accepted limit.

## 4. Component diagram

```
           harness (load, chaos, invariant checker)
                     |  HTTP
              +------+------+
              |   nginx(opt) |
              +--+-------+--+
                 |       |
          +------v--+ +--v------+
          |  api1   | |  api2   |   FastAPI, identical, stateless
          | routes  | | routes  |
          | sweeper | | sweeper |   expiry worker (SKIP LOCKED)
          | recovery| | recovery|   saga recovery worker (lease + SKIP LOCKED)
          +----+----+ +----+----+
               \          /
             +--v--------v--+        +------------------+
             |  Postgres 16 | <----> | mock payment svc |  (harness/)
             +--------------+        +------------------+
```

## 5. Data model (draft; migrations/001_init.sql)
```
nodes(node_id PK, type warehouse|store, lat, lng)
inventory(sku_id, node_id, initial, available, reserved, sold, safety_stock,   PK(sku_id,node_id)
  CHECK available >= LEAST(safety_stock, initial) AND reserved >= 0 AND sold >= 0
  CHECK available + reserved + sold = initial)
reservations(id, cart_id, status ACTIVE|CONFIRMED|CONSUMED|RELEASED|EXPIRED, expires_at, customer_lat, customer_lng, created_at)
reservation_lines(reservation_id, sku_id, node_id, qty)
orders(id, reservation_id UNIQUE, status, payment_key UNIQUE, allocation_mode, created_at)
shipments(id, order_id, node_id, distance_km)  + shipment_lines(shipment_id, sku_id, qty)
sagas(id, order_id UNIQUE, state, lease_owner, lease_until, attempts, updated_at, payload jsonb)
payments(payment_key PK, order_id, status PENDING|CHARGED|DECLINED|UNKNOWN, provider_ref, updated_at)
idempotency_keys(key PK, endpoint, request_hash, status IN_PROGRESS|DONE, response_code, response_body, lease_until)
stock_movements(id, sku_id, node_id, delta_available, delta_reserved, delta_sold, reason, ref_id, at)  -- append-only ledger
```
Initial stock: `available = initial`, `reserved = sold = 0`. Safety stock is a floor that online reservation may not cross
(`available - qty >= safety_stock`). This keeps `sold + reserved + available = initial` exactly as the PDF states.

## 6. Key flows
**Reserve:** idempotency begin -> allocator picks (sku,node,qty) plan from candidate rows -> one txn: for rows in sorted order run conditional UPDATE; any 0-row result -> rollback -> 409 OUT_OF_STOCK (if plan failed due to race, re-plan once or twice) -> insert reservation+lines (expires_at = now+5m) -> ledger rows -> store idempotent response -> 201.
**Checkout saga:** create order+saga (STARTED) -> conditional confirm hold (ACTIVE->CONFIRMED, not expired) -> PAYMENT_PENDING -> charge with payment_key = order id ->
 - success: PAID -> ALLOCATING (reserved->sold at held nodes, create shipments) -> COMPLETED
 - decline: PAYMENT_DECLINED -> RELEASING (reserved->available) -> done
 - timeout: PAYMENT_UNKNOWN -> reconciler -> PAID path or release path
**Recovery:** every N s each replica claims sagas with `lease_until < now()` and non-terminal state, `FOR UPDATE SKIP LOCKED`, sets new lease, resumes from state.
**Expiry:** sweeper releases ACTIVE holds past expires_at.

## 7. Failure modes and handling
| Failure | Handling |
|---|---|
| Two replicas race on last unit | conditional UPDATE: one gets 1 row, other 0 -> 409 |
| Replica killed mid-saga | lease expires; other replica resumes from persisted state; steps idempotent |
| Killed after payment success, before allocation | payment row/state persisted first; recovery continues to ALLOCATING |
| Payment timeout | PAYMENT_UNKNOWN, hold stock, query provider by payment_key, deadline fallback = void + release |
| Duplicate/replayed request | idempotency table returns stored response; in-flight waits |
| Idempotency owner crashes | stale lease -> another request takes over |
| Deadlock on multi-line cart | sorted lock order + retry on serialization/deadlock error |
| Sweeper and checkout race on same hold | conditional status update; only one wins |
| Code bug tries to oversell | DB CHECK constraint rejects |
| Allocator too slow | time bound, greedy fallback, flagged in order |

## 8. Deliberately left out (fill in honestly at the end)
- Postgres HA / multi-region; auth; real payment provider; carrier/shipping integration; partial fulfilment; returns after shipment.
- Hot-SKU sharding (only if Level 3 time remains).

## 9. FILE STRUCTURE (create in VS Code)
```
aptos-p1-inventory/
├── README.md                 # how to run, known limits, next steps
├── STATE.md  DECISIONS.md  DESIGN.md
├── docker-compose.yml        # postgres, mock-payment, api1, api2 (+ optional nginx)
├── Dockerfile
├── requirements.txt
├── .env.example
├── .gitignore
├── migrations/
│   └── 001_init.sql
├── app/
│   ├── main.py               # FastAPI app, startup (migrate, start workers)
│   ├── config.py             # env settings (TTL, safety, timeouts)
│   ├── db.py                 # connection pool, transaction helper, retry on deadlock
│   ├── api/
│   │   ├── reservations.py   # POST /reservations
│   │   ├── checkout.py       # POST /checkout, GET /orders/{id}
│   │   └── explain.py        # GET /orders/{id}/allocation (Level 3)
│   ├── domain/
│   │   ├── inventory.py      # conditional UPDATE reserve/release/commit + ledger
│   │   ├── allocator.py      # greedy baseline + exact bounded search
│   │   ├── saga.py           # state machine + step handlers
│   │   ├── payment.py        # client for mock provider (charge, status, void)
│   │   └── idempotency.py    # begin/complete/wait/takeover
│   └── workers/
│       ├── sweeper.py        # expiry
│       └── recovery.py       # saga recovery + payment reconciler
├── tests/
│   ├── test_inventory_race.py
│   ├── test_allocator.py        # worked examples + property tests
│   ├── test_idempotency.py
│   ├── test_saga_payment.py     # decline, unknown, crash points
│   └── test_break_on_purpose.py # proves checker catches oversell
└── harness/
    ├── generate_data.py      # nodes, SKUs, stock, carts
    ├── mock_payment/         # mock provider service (own Dockerfile)
    ├── load_checkouts.py     # 5000 concurrent checkouts
    ├── invariants.py         # sold+reserved+available=initial, safety, ledger reconcile
    ├── replay_idempotency.py # 500 random key replays
    ├── chaos_kill.py         # kill -9 a replica mid-run, wait, verify
    └── allocation_report.py  # split-shipment rate: exact vs greedy
```
