# DECISIONS.md: one entry per decision (append only)

Format: ID | Decision | Why | Alternatives rejected | Risk that remains | Status

## D-001 Problem choice: P1 (inventory reservation and allocation)
Why: I like it; hard core maps well onto Postgres; worked examples are precise.
Fallback was P3 (promotion engine). Decision locked after hour 1, no switching.
Status: LOCKED

## D-002 Stack: Python 3.12 + FastAPI + psycopg3 (raw SQL) + Postgres 16, docker compose
Why: I am fluent in Python; raw SQL keeps concurrency behaviour visible and explainable line by line
(an ORM would hide the exact UPDATE statements the panel will ask about).
Rejected: Redis locks (extra failure mode, can't be atomic with DB), Node/Java (less comfortable).
Status: LOCKED

## D-003 Zero oversell = row-level atomic conditional UPDATE, no global lock
`UPDATE inventory SET available=available-:q, reserved=reserved+:q WHERE sku=:s AND node=:n AND available-safety_stock >= :q`
Check rows affected = 1. Postgres row lock serialises only writers of the SAME (sku,node) row.
Plus DB CHECK constraints: `available >= safety_stock`, `reserved >= 0`, `sold >= 0`, `available+reserved+sold = initial`.
So even a code bug cannot silently oversell: the database rejects it.
Multi-line carts: touch rows in sorted (sku,node) order to avoid deadlocks; one transaction, all-or-nothing.
Rejected: SELECT then UPDATE (race), global table lock (forbidden), Redis counters (split brain with DB).
Risk: hot SKU = contention on one row (handled in Level 3 via sharded counters, only if time).
Status: LOCKED

## D-004 Stock is held at NODE level at reservation time (PROPOSED, needs confirmation)
Problem: DoD invariant is per SKU AND node, but PDF lists "allocate" after payment.
Decision: `POST /reservations` runs the allocator and holds specific units at specific nodes
(reservation_lines has sku,node,qty). The checkout "allocate" step then converts reserved -> sold at those
nodes and creates shipments. So allocation quality is decided at reservation time; payment can't fail because
of stock.
Rejected: pooled hold per SKU then pick nodes after payment (breaks per-node invariant, and after payment
there might be no good node combination left, forcing refund).
Risk: optimal plan can go stale if other carts take stock between reserve and checkout; mitigated because
the hold itself already took the stock.
Status: LOCKED (confirmed by me, Dec 4)

## D-005 Expiry without API calls
Background sweeper loop in each replica: `SELECT ... WHERE status='ACTIVE' AND expires_at < now() FOR UPDATE SKIP LOCKED`,
release stock, mark EXPIRED. Safe to run on both replicas at once (SKIP LOCKED). Reads also treat expired-but-unswept
holds correctly (sweeper lag is only a delay, never a correctness issue because stock numbers come from rows, and
checkout re-validates `expires_at`).
Checkout flips reservation ACTIVE -> CONFIRMED atomically (conditional update on status and expires_at), so the
sweeper cannot expire a hold that checkout is already using.
Status: LOCKED

## D-006 Checkout saga persisted as a state machine in Postgres
Table `sagas` (state, step data, lease_owner, lease_until, attempts). Every state transition is a committed DB write
BEFORE the side effect is repeated or relied on. Recovery worker on each replica claims sagas whose lease expired
using `FOR UPDATE SKIP LOCKED`, and resumes from the persisted state. Each step is idempotent (payment uses
deterministic key = order id; stock moves guarded by status checks).
States: STARTED, RESERVATION_CONFIRMED, PAYMENT_PENDING, PAYMENT_UNKNOWN, PAID, ALLOCATING, COMPLETED,
PAYMENT_DECLINED, RELEASING, FAILED.
Answers "who resumes after kill -9?": whichever replica's recovery worker sees the expired lease first.
Status: LOCKED

## D-007 Payment UNKNOWN is a first-class state
On timeout: set PAYMENT_UNKNOWN, KEEP stock held (don't release, don't confirm). Reconciler asks the provider
"what happened to payment key X?" (same deterministic key, so provider can answer and a re-charge can never
double charge). Charged -> continue to allocation. Not charged -> release stock, state FAILED/PAYMENT_DECLINED.
Still unknown after deadline (e.g. 10 min) -> request void at provider, then release; flagged for manual review.
Risk: stock held longer during provider outage; accepted (safer than oversell or double charge).
Status: LOCKED (deadline value tunable)

## D-008 Distances: request carries customer location; distance computed with haversine from node lat/lng
ASSUMPTION (not stated in PDF). Harness examples use fixed km values, so also support an explicit
`node_distances` override in harness data. Document as assumption in DESIGN.md.
Status: ASSUMPTION

## D-009 Allocation algorithm: exact search with bound, greedy fallback
Candidate nodes pruned first (nodes that hold >= 1 needed unit above safety stock). Search over node subsets in
increasing size k = 1,2,3...: first k that can fully cover the cart = minimum shipments; among all covers of that k,
choose lowest total distance; tie-break deterministic (lower node id). Bounded by max subset size and a time
limit (e.g. 50 ms); on timeout fall back to greedy set-cover and mark `allocation_mode=greedy_fallback`.
Cost: C(n,k) subsets, pruned by per-node coverage; typical n is small after pruning.
Greedy baseline is implemented separately so the harness can print split-shipment rate of both.
Status: LOCKED (details at Step 9)

## D-010 Idempotency
Table `idempotency_keys(key, endpoint, request_hash, status, response_code, response_body, lease_until)`.
First caller INSERTs atomically (ON CONFLICT DO NOTHING). Loser: if DONE -> return stored response;
if IN_PROGRESS -> wait/poll until DONE (bounded), or take over if lease is stale (crashed replica).
Same key + different body -> 422. Response stored in the same transaction that commits the result.
Status: LOCKED

## D-011 Autonomous coding agents NOT used
I want to review every change (limits + risk of silent edits). Using chat assistant with complete files; I paste and run.
Status: LOCKED

## D-012 How we stand out (strategy)
1. Invariants enforced by DB CHECK constraints, not only by code.
2. "Break on purpose" tests: harness proves it catches oversell when the safe update is removed.
3. Append-only `stock_movements` ledger: every stock change is auditable; checker can reconcile it.
4. Exact allocator with stated bound + printed comparison report vs greedy.
5. Crash-recovery proven with a real kill -9 script, not just reasoning.
6. Payment-unknown reconciler with a defined fallback.
7. Honest README: known limits and next steps.
Status: LOCKED

## D-013 Schema enforces the invariants itself (Step 2)
CHECKs on inventory: conservation (available+reserved+sold=initial), reserved>=0, sold>=0, and safety floor
`available >= LEAST(safety_stock, initial)`. LEAST() lets a node that starts below its safety level exist
(nothing sellable online there) instead of failing at insert. stock_movements has `movement_conserves`
(deltas sum to 0). Migrations run at startup under a transaction-level advisory lock, so two replicas booting
together apply each migration exactly once (tested).
Rejected: relying on app code alone for invariants (a single bug = oversell = automatic fail).
Status: LOCKED

## D-014 Reservation = snapshot, plan, conditional UPDATE, retry (Step 3)
1. Read a lock-free snapshot of sellable stock (available - safety_stock > 0).
2. Plan with the allocator (pure function; greedy for now, exact in Step 9).
3. One transaction: INSERT reservation, then conditional UPDATE per row in sorted (sku,node) order.
   Any row matching 0 rows => stale snapshot => rollback and re-plan (max 8 attempts, small random jitter).
Correctness never depends on the snapshot: only the atomic UPDATE decides. READ COMMITTED is enough because
Postgres re-checks the WHERE clause against the newest row version after waiting for a row lock.
Deadlock: sorted order + retry_on_deadlock safety net. Expiry timestamps use the DB clock (now()), not replica clocks.
Rejected: SERIALIZABLE (retries everywhere, hurts throughput), SELECT ... FOR UPDATE then UPDATE (holds locks
longer, no benefit), planning inside the lock (would serialise all carts).
Status: LOCKED

## D-015 Expiry sweeper: one reservation per transaction, SKIP LOCKED, runs on every replica
Overdue ACTIVE holds are released one per transaction (`FOR UPDATE SKIP LOCKED LIMIT 1`). Keeps each transaction's
row set small and sorted so two sweepers cannot deadlock; SKIP LOCKED means replicas never wait on each other.
Sweep interval 1s (env SWEEP_INTERVAL_SECONDS). Unswept-but-expired holds are only a delay in returning stock;
checkout (Step 6) re-validates expires_at atomically, so correctness doesn't depend on sweeper speed.
Tests simulate "5 minutes later" by moving expires_at into the past; the full real-time 6-minute wait is in the
Step 8/11 kill test.
Status: LOCKED

## D-016 Harness design: independent oracle, snapshot checker, mutation test (Step 4)
- Generator is seeded and deterministic (same seed = same scenario/carts), so any failure is reproducible.
  It saves scenario.json; the checker compares the DB to that file, so it does not trust the DB's own `initial`.
- Checker runs ALL checks in one REPEATABLE READ snapshot, so it is safe to run live during load.
  Checks: negative buckets, conservation, OVERSELL (reserved+sold > initial), safety floor, ledger audit
  (bucket == initial + sum of movements), reserved explained by live reservation lines, sold explained by
  CONSUMED lines, scenario match, optional "no reserved left" (for the kill -9 test).
- Break-on-purpose = MUTATION TEST of the real code: scratch schema with no CHECK constraints, 30 carts forced to
  plan from the same stale snapshot (asyncio.Barrier). Guard present -> exactly 5 of 30 win, checker green.
  Guard removed (HOLD_SQL monkeypatched) -> 30 of 30 "win", checker reports OVERSELL. Proves the checker can see
  an oversell and that the WHERE guard (not luck, not the CHECKs) is what stops it.
Status: LOCKED

## D-017 Idempotency: claim, lease, atomic completion, fencing (Step 5)
Table idempotency_keys(key PK, endpoint, request_hash, status IN_PROGRESS|DONE, response_code, response_body,
lease_until, owner). Flow in app/domain/idempotency.py:
- claim: INSERT ... ON CONFLICT DO NOTHING (exactly one winner), commits at once so others can see it.
- replay: DONE + same request fingerprint -> stored status code and body, header Idempotent-Replayed: true.
- wait: IN_PROGRESS with valid lease -> poll every 50 ms, up to 30 s, then 409 REQUEST_IN_PROGRESS + Retry-After.
- takeover: IN_PROGRESS with expired lease (15 s) -> atomic UPDATE changes `owner`; only one caller can win.
- reuse: same key, different endpoint/body (sha256 of canonical JSON) -> 422 IDEMPOTENCY_KEY_REUSED.
- ATOMIC COMPLETION: the response is stored by an in-transaction hook in the SAME transaction that holds stock.
  Crash before commit = nothing exists, takeover redoes it once. Crash after commit = DONE stored, replay answers.
  This removes the "held stock but never recorded the answer" gap that would cause a double hold.
- FENCING: complete() is `WHERE owner = me AND status='IN_PROGRESS'`. If a slow ("zombie") owner lost its lease, it
  matches 0 rows, raises LostOwnership, and its whole transaction (incl. stock hold) rolls back. Then it loops and
  replays the new owner's result.
- Any outcome is replayable, including 409 OUT_OF_STOCK ("returns the original result"); a NEW key is a new request.
- Unexpected exception before commit -> claim is deleted so a client retry can run.
Rejected: Redis SETNX locks (cannot be atomic with the DB write), storing the response in a separate transaction
(crash window = double hold), no fencing (zombie could double-hold).
Risks: no TTL cleanup of old keys; polling instead of LISTEN/NOTIFY; lease must exceed worst-case handler time
(reservation handler is milliseconds; checkout will use saga state instead, see Step 6 note in STATE.md).
Status: LOCKED

## D-018 Checkout saga: compare-and-set transitions, atomic money+stock steps, lease (Steps 6-8)
States: RESERVATION_CONFIRMED -> PAYMENT_PENDING -> PAID -> COMPLETED; PAYMENT_PENDING -> PAYMENT_DECLINED;
PAYMENT_PENDING -> PAYMENT_UNKNOWN -> PAID | FAILED. (ALLOCATING unused.)
- Each transition is `UPDATE sagas SET state=new WHERE id=? AND state=old`; losing the race = SagaConflict = re-read.
- PAYMENT_PENDING is persisted BEFORE the provider call; the call carries payment_key = "pay-<order id>" (deterministic),
  so repeating it after a crash is safe. The provider call is never inside a DB transaction.
- PAID -> COMPLETED is ONE transaction: reserved->sold, reservation CONSUMED, shipments per node, order CONFIRMED.
  Decline/failure is ONE transaction: reserved->available, reservation RELEASED, payment, order, saga.
  So there is no half-undone state to recover from ("undo exactly what was done").
- Per-saga LEASE (lease_owner, lease_until, 15 s). The creating request owns it; if its replica dies the lease expires and the
  recovery worker on ANY replica claims it with an atomic UPDATE and resumes from the persisted state. Answers
  "what is persisted, who resumes": the saga row + payments row in Postgres; the recovery loop on each replica.
- Checkout idempotency: orders.idempotency_key (UNIQUE). A takeover of the idempotency key FINDS the existing order by key and
  resumes its saga; it never creates a second order. The cart form of /checkout creates hold + order + saga in ONE transaction.
Rejected: a distributed lock/Redis; running the provider call inside a DB transaction (holds row locks during network I/O);
separate "release" saga states (crash windows).
Status: LOCKED

## D-019 Payment UNKNOWN (Step 7)
Timeout/5xx/connection error => UNKNOWN, never "failed". Stock stays HELD (reserved), order PAYMENT_UNKNOWN, API returns 202.
Reconciler (same recovery loop; retry schedule = lease backoff 2 s) asks the provider by payment_key:
CHARGED -> PAID -> allocate; DECLINED/NOT_CHARGED -> release, order FAILED; NOT_FOUND -> VOID first (fences a late-arriving
charge at the provider) then release; PROCESSING/unreachable -> keep waiting until the deadline, then VOID: VOIDED -> release,
CHARGED -> continue. Tradeoff: stock is held longer during a provider outage; chosen over overselling or double charging.
Invariant checked by the harness: an order is CONFIRMED iff its payment is CHARGED (no charge without goods, no goods without charge).
Status: LOCKED

## D-020 Mock provider lives in harness/ and models real-provider behaviour
Idempotent per payment_key, void tombstones late charges, timeouts hide the truth (settles after N s), outcomes scriptable via /admin
for deterministic tests. Default seeded rates 15% decline, 5% timeout (50/50 charged).
Status: LOCKED

## D-021 How crash-recovery is PROVED (Step 8)
Not by reasoning alone: harness/load_checkout.py runs 5000-style checkout load with 10% abandoned carts and sends SIGKILL to a
replica mid-run (`docker compose kill -s SIGKILL api1`). Client behaviour is realistic: on a connection error it retries on the
other replica with the SAME Idempotency-Key. Pass criteria: no 5xx/unanswered request, invariants hold in live samples every
second and at the end, every saga settles (resumed by the surviving replica's recovery worker), reserved stock returns to 0
(killed checkouts by recovery, abandoned holds by the 5-min expiry sweeper), money matches orders.
Timeline of a kill: lease (saga 15 s, idempotency 15 s) expires -> surviving replica takes over the idempotency key / recovery worker
claims the saga -> resumes from persisted state. Worst-case delay before a killed checkout resumes = lease length.
Status: LOCKED
