"""Create reservations (hold stock at specific nodes, decision D-004) and expire them.

Flow of create_reservation:
  1. READ a snapshot of sellable stock (no locks).
  2. PLAN with the allocator, using that snapshot.
  3. In ONE transaction: insert the reservation, then run the conditional UPDATE for each planned row.
     If any row fails, the snapshot was stale (someone took the stock first): roll back, go to 1.
The snapshot can be stale, but the conditional UPDATE can never be fooled, so we can never oversell.
"""
import asyncio
import random

from app.db import retry_on_deadlock
from app.domain import allocator, inventory

MAX_PLAN_ATTEMPTS = 8

CANDIDATES_SQL = """
SELECT i.sku_id, i.node_id, i.available - i.safety_stock AS sellable, n.lat, n.lng
  FROM inventory i JOIN nodes n ON n.node_id = i.node_id
 WHERE i.sku_id = ANY(%s) AND i.available - i.safety_stock > 0
"""


class OutOfStock(Exception):
    def __init__(self, skus):
        super().__init__(f"out of stock: {skus}")
        self.skus = sorted(skus)


class _StalePlan(Exception):
    """The snapshot we planned on was outdated; our transaction was rolled back."""


async def _load_candidates(pool, skus, lat, lng):
    async with pool.connection() as conn:
        rows = await (await conn.execute(CANDIDATES_SQL, (list(skus),))).fetchall()
    out = []
    for sku, node, sellable, nlat, nlng in rows:
        dist = allocator.haversine_km(lat, lng, nlat, nlng) if lat is not None else 0.0
        out.append(allocator.Candidate(sku, node, sellable, dist))
    return out


async def _try_hold(pool, cart_id, plan, lat, lng, ttl_seconds, in_txn=None):
    async with pool.connection() as conn:
        async with conn.transaction():
            # Expiry uses the DATABASE clock (now()), so replicas with skewed clocks agree.
            rid, expires_at = await (
                await conn.execute(
                    "INSERT INTO reservations (cart_id, status, expires_at, customer_lat, customer_lng) "
                    "VALUES (%s, 'ACTIVE', now() + make_interval(secs => %s::float8), %s, %s) "
                    "RETURNING id, expires_at",
                    (cart_id, ttl_seconds, lat, lng),
                )
            ).fetchone()
            if not await inventory.hold_rows(conn, rid, plan):
                raise _StalePlan()
            for line in plan:
                await conn.execute(
                    "INSERT INTO reservation_lines (reservation_id, sku_id, node_id, qty) VALUES (%s,%s,%s,%s)",
                    (rid, line.sku_id, line.node_id, line.qty),
                )
            result = {
                "reservation_id": str(rid),
                "status": "ACTIVE",
                "expires_at": expires_at.isoformat(),
                "lines": [{"sku_id": l.sku_id, "node_id": l.node_id, "qty": l.qty} for l in plan],
            }
            if in_txn is not None:
                # Runs INSIDE this transaction: used to store the idempotent response atomically with the
                # stock hold. If it raises, the hold rolls back too.
                await in_txn(conn, result)
    return result


async def create_reservation(pool, cart_id, demand, lat, lng, ttl_seconds, in_txn=None):
    for _ in range(MAX_PLAN_ATTEMPTS):
        candidates = await _load_candidates(pool, demand.keys(), lat, lng)
        plan = allocator.plan_greedy(demand, candidates)
        if plan is None:
            raise OutOfStock(allocator.shortfall(demand, candidates))
        try:
            return await retry_on_deadlock(
                lambda: _try_hold(pool, cart_id, plan, lat, lng, ttl_seconds, in_txn)
            )
        except _StalePlan:
            await asyncio.sleep(random.uniform(0, 0.01))  # de-synchronise racing replicas, then re-plan
    raise OutOfStock(sorted(demand))  # stock kept vanishing under us: report as unavailable


async def get_reservation(pool, reservation_id):
    async with pool.connection() as conn:
        head = await (
            await conn.execute(
                "SELECT id, cart_id, status, expires_at FROM reservations WHERE id = %s", (reservation_id,)
            )
        ).fetchone()
        if head is None:
            return None
        lines = await (
            await conn.execute(
                "SELECT sku_id, node_id, qty FROM reservation_lines WHERE reservation_id = %s "
                "ORDER BY sku_id, node_id",
                (reservation_id,),
            )
        ).fetchall()
    return {
        "reservation_id": str(head[0]),
        "cart_id": head[1],
        "status": head[2],
        "expires_at": head[3].isoformat(),
        "lines": [{"sku_id": s, "node_id": n, "qty": q} for s, n, q in lines],
    }


async def _expire_one(pool) -> bool:
    """Expire at most ONE overdue hold per transaction. SKIP LOCKED lets both replicas sweep at the
    same time without blocking each other. One hold per transaction keeps the set of inventory rows
    locked small and sorted, so two sweepers can't deadlock each other."""
    async with pool.connection() as conn:
        async with conn.transaction():
            row = await (
                await conn.execute(
                    "SELECT id FROM reservations WHERE status = 'ACTIVE' AND expires_at <= now() "
                    "ORDER BY expires_at LIMIT 1 FOR UPDATE SKIP LOCKED"
                )
            ).fetchone()
            if row is None:
                return False
            rid = row[0]
            lines = await (
                await conn.execute(
                    "SELECT sku_id, node_id, qty FROM reservation_lines WHERE reservation_id = %s", (rid,)
                )
            ).fetchall()
            await inventory.release_rows(conn, rid, lines, "EXPIRE")
            await conn.execute("UPDATE reservations SET status = 'EXPIRED' WHERE id = %s", (rid,))
            return True


async def expire_one(pool) -> bool:
    return await retry_on_deadlock(lambda: _expire_one(pool))
