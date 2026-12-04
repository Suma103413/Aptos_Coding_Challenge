"""'Tests that try to break the design' (rubric). MUTATION TESTING of the anti-oversell guard.

We build a scratch schema whose tables have NO CHECK constraints (so the database cannot save us),
then run the REAL application code (create_reservation -> hold_rows) in a deliberate stampede:
30 carts all plan from the SAME stale snapshot ("5 units available") and all try to take 1 unit.

  * Guard present  -> exactly 5 succeed; the invariant checker passes.
  * Guard removed  -> all 30 succeed (25 units oversold); the invariant checker MUST scream.

The second case proves the harness can actually see an oversell, so a green run elsewhere means something.
"""
import asyncio
import os
import uuid

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from harness import invariants
from app.domain import inventory, reservations

DB_URL = os.environ.get("DATABASE_URL", "postgresql://app:app@localhost:5432/inventory")
STAMPEDE = 30
STOCK = 5
TABLES = ("nodes", "inventory", "reservations", "reservation_lines", "stock_movements")
UNGUARDED_SQL = (
    "UPDATE inventory SET available = available - %(q)s, reserved = reserved + %(q)s "
    "WHERE sku_id = %(sku)s AND node_id = %(node)s"  # <- the 'AND available - safety_stock >= q' guard is gone
)


@pytest.fixture
def scratch():
    """Create a scratch schema (sync). Yields the schema name; the async pool is opened inside each test's loop."""
    schema = "scratch_" + uuid.uuid4().hex[:8]
    admin = psycopg.connect(DB_URL, autocommit=True)
    admin.execute(f"CREATE SCHEMA {schema}")
    for t in TABLES:  # LIKE without INCLUDING CONSTRAINTS => same columns, none of the CHECKs
        admin.execute(f"CREATE TABLE {schema}.{t} (LIKE public.{t} INCLUDING DEFAULTS)")
    admin.execute(f"INSERT INTO {schema}.nodes VALUES ('N1','store',12.9,77.5)")
    admin.execute(
        f"INSERT INTO {schema}.inventory (sku_id,node_id,initial,available,safety_stock) VALUES ('S','N1',{STOCK},{STOCK},0)"
    )
    yield schema
    admin.execute(f"DROP SCHEMA {schema} CASCADE")
    admin.close()


def run_with_pool(schema, body):
    """Run `await body(pool)` on a SELECTOR event loop. psycopg's async mode cannot run on Windows' default
    Proactor loop, so we do not use pytest-asyncio's loop for these tests."""
    async def main():
        pool = AsyncConnectionPool(DB_URL, kwargs={"options": f"-c search_path={schema},public"},
                                   min_size=2, max_size=25, open=False)
        await pool.open(wait=True, timeout=15)
        try:
            return await body(pool)
        finally:
            await pool.close()

    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        return runner.run(main())


def force_same_stale_snapshot(monkeypatch):
    """Make the first STAMPEDE carts all read stock BEFORE any of them writes: maximum staleness."""
    original = reservations._load_candidates
    barrier = asyncio.Barrier(STAMPEDE)
    calls = {"n": 0}

    async def synced(*args, **kwargs):
        out = await original(*args, **kwargs)
        mine = calls["n"]
        calls["n"] += 1
        if mine < STAMPEDE:
            await barrier.wait()
        return out

    monkeypatch.setattr(reservations, "_load_candidates", synced)


async def stampede(pool):
    async def one(i):
        try:
            await reservations.create_reservation(pool, f"cart-{i}", {"S": 1}, None, None, 300)
            return True
        except reservations.OutOfStock:
            return False

    return await asyncio.gather(*[one(i) for i in range(STAMPEDE)])


def test_guard_present_survives_stampede_and_checker_passes(scratch, monkeypatch):
    async def body(pool):
        force_same_stale_snapshot(monkeypatch)
        return await stampede(pool)

    results = run_with_pool(scratch, body)
    assert sum(results) == STOCK  # exactly the stock, no more
    assert invariants.check(DB_URL, schema=scratch) == []


def test_guard_removed_oversells_and_checker_detects_it(scratch, monkeypatch):
    async def body(pool):
        force_same_stale_snapshot(monkeypatch)
        monkeypatch.setattr(inventory, "HOLD_SQL", UNGUARDED_SQL)  # the deliberate bug
        return await stampede(pool)

    results = run_with_pool(scratch, body)
    assert sum(results) == STAMPEDE  # every cart "succeeded": 25 units oversold
    kinds = {v.kind for v in invariants.check(DB_URL, schema=scratch)}
    assert "OVERSELL" in kinds and "NEGATIVE_BUCKET" in kinds and "BELOW_SAFETY_STOCK" in kinds


def test_checker_detects_stock_that_silently_disappears(scratch):
    with psycopg.connect(DB_URL, autocommit=True) as c:  # a bug that moves stock to 'reserved' with no record
        c.execute(f"UPDATE {scratch}.inventory SET available = available - 2, reserved = reserved + 2")
    kinds = {v.kind for v in invariants.check(DB_URL, schema=scratch)}
    assert {"LEDGER_MISMATCH", "RESERVED_NOT_EXPLAINED"} <= kinds


def test_checker_flags_leaked_reservations_when_none_expected(scratch):
    async def body(pool):
        await reservations.create_reservation(pool, "leaky", {"S": 2}, None, None, 300)

    run_with_pool(scratch, body)
    assert invariants.check(DB_URL, schema=scratch) == []                       # consistent while held
    kinds = {v.kind for v in invariants.check(DB_URL, schema=scratch, expect_no_reserved=True)}
    assert kinds == {"LEAKED_RESERVATION"}
