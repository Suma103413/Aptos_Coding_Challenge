# STATE.md: Project memory and handoff (READ THIS FIRST)

> Any AI assistant (new account, new tool) must read STATE.md, DECISIONS.md and DESIGN.md before doing anything.
> Last updated: Dec 4 2026 | Current step: STEP 8 (kill -9 chaos) generated, waiting for my run; STEP 9 (allocator) next

## 0. HANDOFF PROMPT (paste this when starting in a new account)

```
I am building a take-home coding assessment for Aptos (Problem P1: Omnichannel inventory
reservation and allocation). I am using VS Code + Python + Postgres. I run out of AI credits
sometimes, so my project memory lives in 3 files: STATE.md, DECISIONS.md, DESIGN.md (attached).
Read all three fully. Then:
1. Tell me in 5 lines where we are (current step, last finished step, known bugs).
2. Continue from "Current step". Work ONE step at a time. Do not jump ahead.
3. I review all code myself. Give me complete files with full paths, never silent edits.
4. When a step finishes or I say "wrap up", output the FULL updated STATE.md (and DECISIONS.md /
   DESIGN.md if they changed) so I can paste them into my repo and commit.
Do not change decisions in DECISIONS.md unless you explain why and I agree.
```

**Important:** a new account does NOT remember anything. Progress is only saved if, after every step, I paste
the updated STATE.md/DECISIONS.md/DESIGN.md into the repo and commit. Re-upload the LATEST versions to the new account.

## 1. The assignment (summary of the 2 Aptos PDFs)

- Company: Aptos. Intern hiring, coding round 2. Take-home. **Pick ONE of 4 problems. I picked P1.**
- Time: 24h officially. Deadline confirmed with HR as **Dec 5 2026** (original PDF said Nov 28). My own target: **15 hours of build**.
- Submit: zip named `FullName_P1.zip` (e.g. `JoeDane_P1.zip`) emailed to **hr.india@aptos.com** before the deadline. Submit EARLY. Unzip it and run it once before sending.
- Zip must contain, in ONE project folder: (1) Design doc 1-2 pages, (2) Code + automated tests for the hard core, (3) `docker compose up` starts everything, (4) README (how to run, known limits, what I'd do with another week).
- Design doc must cover: assumptions, component diagram, data model, consistency model, what can fail + how handled, what was left out on purpose.
- Own GitHub repo. **Commit at least every 2 hours**; commit history is evidence.
- Build my own **harness/** folder (separate from app code): data generator, mock external services (payment), load script, invariant checker.
- AI tools allowed, but I must explain EVERY line in the interview. Design doc = my own reasoning. No copying. Don't share the problems.
- Open-source Docker images only (Postgres etc).

### Scoring (out of 100, pass = 60+ AND every Level 1 Definition-of-Done item met)
| Dimension | Weight |
|---|---|
| Architecture and design (name hard core BEFORE coding; pick consistency model on purpose; diagram matches code) | 25 |
| Correctness of hard core (harness invariants pass under concurrency + chaos; tests that try to BREAK the design) | 30 |
| Code quality and tests (clear modules, small surface, no dead abstractions) | 15 |
| Trade-offs and scoping (cut scope deliberately, defend choices) | 15 |
Level 2 = up to +5, any Level 3 item = up to +5 (cap 100).
**AUTOMATIC FAIL:** any broken invariant in the live harness run (oversell, money/stock not adding up, lost event), unless I find it and explain the cause before the panel does.

### P1 requirements (condensed)
- `POST /reservations`: hold a cart's lines for **5 min**. Expired holds return to stock with NO API call.
- `POST /checkout`: confirm reservation -> charge payment (mock: **15% decline, 5% timeout = unknown result**) -> allocate fulfilment nodes -> confirm order. Any failure must undo exactly what was done.
- Allocation: **fewest shipments first, then shortest total distance**. Each node has **safety stock** online orders can't use.
- Every write takes `Idempotency-Key`. Replay returns the original result, even if first call still running.
- Run on **two replicas**; one can be `kill -9`'d mid-checkout.
- Hard core: (a) zero oversell across replicas WITHOUT one global lock on inventory; (b) payment timeout = UNKNOWN, neither success nor failure; (c) allocation is set-cover-like, greedy is wrong, show better approach + its bound; (d) saga recovery after crash: what is persisted, who resumes.

### P1 Definition of Done (ALL mandatory)
1. Harness fires **5,000 concurrent checkouts**, 50 SKUs, ~1,200 units stock. For every SKU and node: `sold + reserved + available = initial`.
2. No node below safety stock. No order allocated to a node without stock.
3. Replay 500 random idempotency keys -> identical responses, no new orders.
4. Kill one replica mid-run. After 6 min reserved = 0 and invariant holds.
5. Split-shipment rate on harness allocation set <= greedy baseline (Level 2: strictly below).

### Worked examples the harness will test
Hold+expiry (10 avail, reserve 3 -> 7/3, after 5 min 10/0) | Last-unit race (1 unit, 2 replicas: one 201, one 409 OUT_OF_STOCK) |
Payment declined (release, state PAYMENT_DECLINED) | Payment unknown (state PAYMENT_UNKNOWN, don't release, reconcile) |
Fewest shipments (W2 40km has A,B,C beats W1 10km + S7 5km) | Safety stock (S7 has 3, safety 2, only 1 sellable) |
Idempotent replay (same key retried mid-flight: same order id + status, one order) | Crash mid-saga (killed after payment success before allocation: another replica finishes it).

## 2. Workflow (we go ONE step at a time; I confirm each step before the next)

Target total: ~15h. Commit at end of every step (and at least every 2h).

| Step | What | Done when | ~Time | Status |
|---|---|---|---|---|
| 0 | Create GitHub repo + local folder + commit these 3 files | pushed, first commit visible | 0.5h | DONE |
| 1 | Project skeleton: folders, requirements, Dockerfile, docker-compose (postgres + api1 + api2), `/health` | `docker compose up` shows both replicas healthy | 1h | DONE |
| 2 | DB schema (migrations) with CHECK constraints enforcing the invariants | tables created on boot; constraints reject bad rows | 1h | DONE |
| 3 | Reservations: atomic conditional UPDATE, sorted lock order, expiry sweeper; allocator v1 (greedy) as stub | reserve + expiry work; last-unit race test passes on 2 replicas | 2h | DONE |
| 4 | Harness v1: data generator + invariant checker + concurrent reserve load | invariant passes under load. Then "break on purpose" test (remove conditional update, checker must catch oversell) | 1.5h | DONE |
| 5 | Idempotency layer (in-progress waiting, request hash, stale lease takeover) | replay tests pass incl. replay while first call still running | 1.5h | DONE |
| 6 | Mock payment service (harness/) + checkout saga persisted as state machine; decline = undo | decline/success paths pass | 2h | DONE |
| 7 | PAYMENT_UNKNOWN: hold, reconcile via provider query using same payment key, deadline + fallback | unknown scenarios pass | 1h | DONE (merged into Step 6) |
| 8 | Saga recovery worker (lease + SKIP LOCKED); kill -9 test script | kill replica mid-run, 6 min later reserved = 0, invariant ok | 1.5h | GENERATED (verify on my machine with the real docker kill) |
| 9 | Real allocator: exact search (branch-and-bound / subset search) with time bound + greedy fallback; benchmark vs greedy | strictly below greedy split rate on harness set | 1.5h | |
| 10 | Level 3: "why this node" explain API (cheap); hot-SKU sharded counters ONLY if time remains | explain endpoint works | 0.5-1h | |
| 11 | Full DoD run (5000 checkouts, 500 replays, kill test) + fix | all 5 DoD items pass | 1h | |
| 12 | Rewrite DESIGN.md in my own words (1-2 pages), README, unzip-and-run test, send | zip emailed EARLY | 1.5h | |

Cut order if behind: Level 3 first, then hot-SKU, then explain API. NEVER cut: harness, kill -9 test, payment unknown, idempotency.

## 3. How to use these 3 files
- **STATE.md** (this): what/where/next. Update the table status + log after every step.
- **DECISIONS.md**: one entry per design decision with reason. Add, don't rewrite history.
- **DESIGN.md**: architecture, data model, file structure, failure modes. Becomes the final 1-2 page doc (rewritten in my own words).
- Ritual at end of each step: (1) tests pass, (2) ask assistant "output updated STATE.md", (3) paste into repo, (4) `git add . && git commit -m "step N: ..." && git push`.

## 4. Progress log (newest at bottom; append, never delete)
- [Dec 4] Read both PDFs. Chose P1. Deadline confirmed with HR = Dec 5. Chose Python + FastAPI + Postgres, VS Code, no autonomous coding agents (I review all code). Created the 3 memory files. NEXT: Step 0.
- [Dec 4] Step 0 DONE (repo on GitHub, first commit pushed). D-004 CONFIRMED and locked. Step 1 files generated (Dockerfile, compose with postgres+api1+api2, /health, /ready); 

## 5. Known bugs / open questions
- POST /checkout response semantics: 201 CONFIRMED, 402 PAYMENT_DECLINED or FAILED, 202 PAYMENT_UNKNOWN (poll GET /orders/{id}), 409 OUT_OF_STOCK / RESERVATION_NOT_ACTIVE. A replay of a 202 returns 202 (the original result); the live state is in GET /orders/{id}.
- Order amount = qty x UNIT_PRICE_MINOR (1999): placeholder, there is no price catalog in the assignment. State as an assumption in DESIGN.md.
- PAYMENT_UNKNOWN deadline default 600 s (env PAYMENT_UNKNOWN_DEADLINE_SECONDS), then void at provider + release + FAILED(deadline_void).
- ALLOCATING saga state exists in the schema but is unused (PAID -> COMPLETED is one transaction). Either drop it from the CHECK in a later migration or leave and mention in README.
- PERF PLAN (Step 11, only after Steps 6-9 work): (1) each hold runs ~15 DB round trips INSIDE one transaction while holding row locks: cut them (batch the per-row UPDATEs + ledger rows into one statement, or use psycopg pipeline mode) because lock-hold time is what limits hot-SKU throughput; (2) if using `uvicorn --workers N`, pool max_size x workers x replicas must stay under Postgres max_connections (100 default); (3) checker interval/cost during load; (4) report numbers honestly in README, with the machine they were measured on.
- Step 6 MUST handle checkout idempotency differently: a takeover must NOT re-run the saga from scratch. Use orders.reservation_id UNIQUE + saga state so a takeover resumes/waits; the saga's terminal step (whoever runs it, incl. recovery worker) calls idempotency.complete for the checkout key.
- idempotency_keys rows are never deleted (no TTL cleanup). Acceptable for the assignment; list in README limits.
- Waiting for an in-progress key uses 50 ms polling (simple, bounded 30 s). LISTEN/NOTIFY would be lower latency; deliberate cut.
- PERF (sandbox, 1 worker per replica, live checker on): ~120-150 req/s, p50 0.9-2.3 s at 200-400 concurrency for POST /reservations. Not a correctness issue but note for Step 11: consider uvicorn --workers, fewer round trips per hold (batch the per-row UPDATE+ledger), and checker interval. Do NOT optimise before Steps 5-9 are done.
- Idempotency-Key header is accepted but NOT enforced on POST /reservations yet (Step 5).
- Under extreme contention a request can get a false 409 after 8 re-plan attempts (stock exists but keeps being taken); this is a lost sale, never an oversell. Revisit at Step 11 load run.
- OQ-1: RESOLVED. D-004 confirmed.
- OQ-2: Distance source for allocator: assumed request carries customer lat/lng (see D-008).
- [Dec 4] Step 1 DONE (both replicas healthy, stopping api1 leaves api2 serving, committed + pushed). Step 2 files generated: migrations/001_init.sql (all tables + CHECK constraints), app/migrate.py (advisory-lock migration runner, wired into startup), tests/test_schema.py (8 tests, passed against Postgres 16 in sandbox). Waiting for me to run on my machine.
- [Dec 4] Step 2 DONE (8 schema tests pass on my machine, committed). Step 3 files generated: app/domain/{allocator,inventory,reservations}.py, app/workers/sweeper.py, app/api/reservations.py, harness/seed_examples.py, tests/test_reservations.py + test_allocator_greedy.py. In sandbox: 20 tests pass with two real uvicorn replicas on one Postgres; race tests re-run 5x with no flake. Waiting for me to run on my machine.
- [Dec 4] Step 3 DONE and pushed (note: Step 3 test total was 20, not 28). Accidentally committed __pycache__ .pyc files because .gitignore was malformed (PowerShell printf); fixed .gitignore in Step 4 + `git rm -r --cached .` then re-add. Step 4 files generated: harness/{__init__,generate_data,invariants,load_reserve}.py, tests/test_harness_generator.py, tests/test_break_on_purpose.py. Sandbox: 27 tests pass; 5000-request load x2 against 2 replicas, invariants held live (29-32 live checks) and at the end, only 201/409 responses, 0 server errors. Run harness from repo root with `python -m harness.<name>`.
- [Dec 4] Step 4 on my Windows machine: 23 passed, 4 errors in test_break_on_purpose (psycopg async cannot use Windows ProactorEventLoop). Fix: those tests now run their async body via asyncio.Runner(loop_factory=asyncio.SelectorEventLoop). App itself unaffected (runs on Linux in Docker). If any NEW test opens an async psycopg pool inside pytest, use run_with_pool() from test_break_on_purpose.py.
- [Dec 4] Step 4 DONE on my machine (27 tests, load PASS). Step 5 files generated: migrations/002_idempotency_owner.sql, app/domain/idempotency.py, in-txn hook in domain/reservations.py, api/reservations.py (Idempotency-Key now REQUIRED: 400 if missing), tests/{helpers,conftest,test_idempotency}.py, harness/replay_idempotency.py; load_reserve now records responses. Sandbox: 36 tests pass; load 5000 PASS; replay of 500 AND 2000 random keys: 0 mismatches, db unchanged (reservations, ledger rows, stock totals). Throughput dropped ~146 -> ~99 req/s (extra round trips); revisit in Step 11.
- [Dec 4] My Windows run of Step 5: 36 tests ok; load 5000 @200 conc: invariants held live (132 checks, 0 violations) but 5 'ReadError' (dropped connections) and only 19 req/s, p50 8s. Diagnosis: ReadError = outcome unknown; a real client retries with the SAME Idempotency-Key. Fix: harness/client.py post_with_retry (used by load + replay), tests/test_client_retry.py (transport that loses the response AFTER the server committed: 10 holds, not 20), Dockerfile `--timeout-keep-alive 75`. 37 tests pass in sandbox. Slow throughput on my laptop (Docker Desktop + 2 API + Postgres + client + live checker on few cores) is a PERF item for Step 11, not a correctness bug.
- [Dec 4] Step 5 DONE on my machine (37 tests, load + 500-key replay PASS, pushed). Steps 6+7 MERGED and generated: migrations/003_checkout.sql; app/domain/{payment,saga,checkout}.py; app/api/checkout.py (POST /checkout, GET /orders/{id}); app/workers/recovery.py (saga recovery + payment reconciler, runs on every replica); sell_rows in inventory.py; mock provider harness/mock_payment/ (own Dockerfile, compose service `payment` on :9000, scripted via /admin/*); invariants now also check money/order/shipment consistency + unfinished sagas; harness/load_checkout.py; replay script generalised (--file). Sandbox: 53 tests pass; checkout load 1500 PASS and 1200 PASS (17 real 202 PAYMENT_UNKNOWN, resolved by worker); provider charged 317 cards = 317 CONFIRMED orders exactly; replay of 400 checkout keys: identical, db unchanged. NEXT: Step 8 (kill -9 chaos script), then Step 9 allocator.
- [Dec 4] Steps 6+7 confirmed done on my machine and pushed. Step 8 generated: harness/client.py post_with_failover (retry on the OTHER replica with the SAME key), harness/load_checkout.py rewritten with --abandon-rate, --kill-after/--kill-service/--restart-after (runs `docker compose kill -s SIGKILL <svc>`), waits for reserved=0 + all sagas settled, prints resumed-sagas and expiry counts; replay uses failover; compose TTL is now ${RESERVATION_TTL_SECONDS:-300}. Sandbox (real kill -9 of api1 at +7s, TTL 15s): 1500 reqs, 632 failed over, 19 sagas resumed by another runner, 52 abandoned holds expired, reserved=0 after 12s, 20 live checks 0 violations, money matches, 0 server errors. 54 tests pass.
  HOW TO RUN ON MY MACHINE: quick (TTL 30s): set `$env:RESERVATION_TTL_SECONDS="30"` in the SAME terminal where `docker compose up` runs, then `python -m harness.generate_data --seed 42` and `python -m harness.load_checkout --n 3000 --concurrency 100 --abandon-rate 0.1 --kill-after 10 --kill-service api1`, then `docker compose start api1`. FULL DoD run (real 5-min TTL) is in Step 11.
