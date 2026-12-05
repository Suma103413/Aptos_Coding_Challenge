# P1: Inventory reservation and checkout

## What this version does

The service accepts reservations and checkout requests while protecting stock across two API replicas. PostgreSQL is the source of truth for stock, orders, payments, and recovery state. The API replicas are stateless and coordinate through the database. A separate mock payment service is included for testing.

```text
Clients / harness
       |
  +----+----+
  | API 1   | -------- Mock payment service
  | API 2   |
  +----+----+
       |
   PostgreSQL
```

## Data and consistency

Inventory is tracked for each `(sku_id, node_id)` as `available`, `reserved`, and `sold`, alongside the initial quantity and safety stock. The database checks that the quantities are non-negative, that available stock respects the safety floor, and that:

`available + reserved + sold = initial`

Reservations and their lines record which nodes are holding stock. Orders, payment records, saga state, shipments, and stock movements persist checkout progress and stock changes. Idempotency keys store the request identity and response so a retry can return the original result.

PostgreSQL provides the coordination between replicas. To reserve stock, the service reads a stock snapshot to make a plan, then updates each selected inventory row with a conditional update that only succeeds if enough sellable stock remains. Cart rows are processed in sorted order. If a row update fails because another request took the stock, the transaction is rolled back and the plan is retried. The snapshot helps choose a plan; the conditional update is what prevents overselling. No global inventory lock is used.

## Reservation, payment, and recovery

At reservation time, the service selects specific fulfilment nodes and holds their stock. This keeps the reservation tied to stock that has actually been reserved. Active holds expire through a background sweeper; checkout checks that a hold is still active before using it.

Checkout progress is stored as a saga in PostgreSQL. The service records the payment-pending state before calling the mock provider, and uses a stable payment key when retrying. Provider calls happen outside database transactions. A decline releases the held stock. If the result is unknown, the order remains pending and stock stays held while a worker checks the provider. A confirmed payment converts reserved stock to sold and records shipments in a database transaction.

Each replica runs workers for expired reservations and unfinished sagas. Workers claim work using database leases and `SKIP LOCKED`, so another replica can continue after a process stops. Inventory and order state changes are guarded so retrying a completed step does not apply the stock movement twice. Idempotency ownership is also fenced: an old request owner cannot commit after another owner has taken over.

## Allocation and known limitation

The current allocator is greedy: for each SKU it uses the nearest eligible nodes first, respecting sellable stock after safety stock. This is a baseline, not the requested optimization. It can choose more shipment nodes than necessary; for example, it may use nearby nodes for separate items even when a farther node can supply all items. The exact “fewest shipments, then shortest total distance” search and comparison report have **not** been implemented in this version. Therefore this submission does not claim to meet that allocation requirement.

Node distance is calculated from the customer's supplied location using haversine distance. This is an assumption because the request does not define a distance source. Unit prices are also a placeholder because there is no price catalog.

## Failure handling and scope

- Concurrent requests for the last unit compete on the same conditional inventory update; only a request that updates the row can reserve it.
- If an API process stops during checkout, the persisted saga can be claimed and resumed by the other replica.
- A payment timeout is treated as unknown, not as a decline. Stock remains held until the provider is reconciled or the configured deadline path is applied.
- Repeated requests with the same idempotency key return the stored response; reusing a key for a different request is rejected.
- The invariant checker and tests exercise stock conservation, safety stock, retries, payment outcomes, and recovery paths.

This is a local prototype with one PostgreSQL instance and a mock payment service. It does not include database high availability, authentication, a real payment integration, or shipping-provider integration. The README documents how to run it and the current limitations.
