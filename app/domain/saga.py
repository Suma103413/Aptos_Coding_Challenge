"""The checkout saga as a persisted state machine.

  RESERVATION_CONFIRMED -> PAYMENT_PENDING -> PAID -> COMPLETED                      (happy path)
                                  |-> PAYMENT_DECLINED                                (stock released, atomically)
                                  |-> PAYMENT_UNKNOWN -> PAID | FAILED               (reconcile with the provider)

RULES THAT MAKE IT CRASH-SAFE
  1. Every transition is a compare-and-set UPDATE (WHERE state = expected) committed BEFORE the next step relies on it.
     A runner that loses the race gets SagaConflict, re-reads the state and carries on from there.
  2. State PAYMENT_PENDING is written BEFORE calling the provider; the provider call uses the order's deterministic
     payment_key, so repeating it after a crash can never charge twice.
  3. Money and stock change together: PAID -> COMPLETED (reserved->sold, shipments, order) is ONE transaction, and
     decline/failure (release stock, order, payment) is ONE transaction. No half-done states to recover from.
  4. A runner must hold the saga LEASE. If its replica dies, the lease expires and the recovery worker on any
     replica resumes the saga from the persisted state. The lease also schedules reconcile retries (backoff).
"""
import logging
import uuid

from app.config import settings
from app.domain import allocator, inventory, payment

log = logging.getLogger("saga")
TERMINAL = ("COMPLETED", "PAYMENT_DECLINED", "FAILED")
TERMINAL_SQL = "('COMPLETED', 'PAYMENT_DECLINED', 'FAILED')"


class SagaConflict(Exception):
    """Another runner advanced this saga first. Re-read the state and continue."""


class ReservationNotActive(Exception):
    """Reservation missing, expired, or already used by another checkout."""


# ---------------------------------------------------------------- creating the order

async def confirm_and_create_order(conn, reservation_id, idem_key: str, runner: str):
    """Inside ONE transaction: reservation ACTIVE -> CONFIRMED (so the sweeper can no longer expire it),
    create the order, create the saga. Returns (order_id, saga_id)."""
    row = await (
        await conn.execute(
            "UPDATE reservations SET status = 'CONFIRMED' WHERE id = %s AND status = 'ACTIVE' AND expires_at > now() "
            "RETURNING id",
            (reservation_id,),
        )
    ).fetchone()
    if row is None:
        raise ReservationNotActive(str(reservation_id))
    qty = (await (await conn.execute(
        "SELECT COALESCE(sum(qty), 0) FROM reservation_lines WHERE reservation_id = %s", (reservation_id,)
    )).fetchone())[0]
    order_id, saga_id = uuid.uuid4(), uuid.uuid4()
    await conn.execute(
        "INSERT INTO orders (id, reservation_id, status, payment_key, idempotency_key, amount_minor) "
        "VALUES (%s, %s, 'PROCESSING', %s, %s, %s)",
        (order_id, reservation_id, f"pay-{order_id}", idem_key, int(qty) * settings.unit_price_minor),
    )
    await conn.execute(
        "INSERT INTO sagas (id, order_id, state, lease_owner, lease_until) "
        "VALUES (%s, %s, 'RESERVATION_CONFIRMED', %s, now() + make_interval(secs => %s::float8))",
        (saga_id, order_id, runner, settings.saga_lease_seconds),
    )
    return order_id, saga_id


async def start_for_reservation(pool, reservation_id, idem_key: str, runner: str):
    async with pool.connection() as conn:
        async with conn.transaction():
            return await confirm_and_create_order(conn, reservation_id, idem_key, runner)


async def find_by_key(pool, idem_key: str):
    async with pool.connection() as conn:
        row = await (await conn.execute(
            "SELECT o.id, s.id FROM orders o JOIN sagas s ON s.order_id = o.id WHERE o.idempotency_key = %s",
            (idem_key,))).fetchone()
    return row  # (order_id, saga_id) or None


# ---------------------------------------------------------------- running the saga

async def _acquire(pool, saga_id, runner) -> bool:
    async with pool.connection() as conn:
        row = await (await conn.execute(
            f"UPDATE sagas SET lease_owner = %s, lease_until = now() + make_interval(secs => %s::float8), "
            f"attempts = attempts + 1 WHERE id = %s AND state NOT IN {TERMINAL_SQL} "
            f"AND (lease_until IS NULL OR lease_until < now() OR lease_owner = %s) RETURNING id",
            (runner, settings.saga_lease_seconds, saga_id, runner))).fetchone()
    return row is not None


async def _renew(pool, saga_id, runner):
    """Extend our lease and return the current state, or None if we no longer hold the lease."""
    async with pool.connection() as conn:
        row = await (await conn.execute(
            "UPDATE sagas SET lease_until = now() + make_interval(secs => %s::float8) "
            "WHERE id = %s AND lease_owner = %s RETURNING state",
            (settings.saga_lease_seconds, saga_id, runner))).fetchone()
    return row[0] if row else None


async def _backoff(pool, saga_id, runner):
    """Nothing to do right now (waiting for the provider): ask to be retried after the reconcile interval."""
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE sagas SET lease_until = now() + make_interval(secs => %s::float8) WHERE id = %s AND lease_owner = %s",
            (settings.reconcile_interval_seconds, saga_id, runner))


async def _cas(conn, saga_id, frm: str, to: str) -> None:
    cur = await conn.execute(
        "UPDATE sagas SET state = %s, updated_at = now() WHERE id = %s AND state = %s", (to, saga_id, frm))
    if cur.rowcount != 1:
        raise SagaConflict(f"{saga_id}: expected {frm}")


async def _load(pool, saga_id) -> dict:
    async with pool.connection() as conn:
        o = await (await conn.execute(
            "SELECT o.id, o.reservation_id, o.payment_key, o.amount_minor FROM sagas s "
            "JOIN orders o ON o.id = s.order_id WHERE s.id = %s", (saga_id,))).fetchone()
    return {"saga_id": saga_id, "order_id": o[0], "reservation_id": o[1], "payment_key": o[2], "amount": o[3]}


async def run_saga(pool, saga_id, runner: str) -> bool:
    """Drive the saga as far as it can go. Returns False if another runner holds the lease."""
    if not await _acquire(pool, saga_id, runner):
        return False
    d = await _load(pool, saga_id)
    while True:
        state = await _renew(pool, saga_id, runner)
        if state is None or state in TERMINAL:
            return True
        try:
            if state == "RESERVATION_CONFIRMED":
                await _to_payment_pending(pool, d)
            elif state == "PAYMENT_PENDING":
                await _charge(pool, d)
            elif state == "PAYMENT_UNKNOWN":
                if not await _reconcile(pool, d):
                    await _backoff(pool, saga_id, runner)
                    return True
            elif state == "PAID":
                await _allocate(pool, d)
            else:
                raise RuntimeError(f"unknown saga state {state}")
        except SagaConflict:
            continue


async def _to_payment_pending(pool, d):
    async with pool.connection() as conn:
        async with conn.transaction():
            await _cas(conn, d["saga_id"], "RESERVATION_CONFIRMED", "PAYMENT_PENDING")
            await conn.execute(
                "INSERT INTO payments (payment_key, order_id, status) VALUES (%s, %s, 'PENDING') ON CONFLICT DO NOTHING",
                (d["payment_key"], d["order_id"]))


async def _charge(pool, d):
    outcome = await payment.charge(d["payment_key"], d["amount"])  # NOT inside a DB transaction
    async with pool.connection() as conn:
        async with conn.transaction():
            if outcome == "CHARGED":
                await _cas(conn, d["saga_id"], "PAYMENT_PENDING", "PAID")
                await conn.execute("UPDATE payments SET status='CHARGED', updated_at=now() WHERE payment_key=%s",
                                   (d["payment_key"],))
            elif outcome == "DECLINED":
                await _release_and_finish(conn, d, "PAYMENT_PENDING", "PAYMENT_DECLINED", "PAYMENT_DECLINED",
                                          "DECLINED", "payment_declined")
            else:  # UNKNOWN: neither success nor failure. Keep the stock held.
                await _cas(conn, d["saga_id"], "PAYMENT_PENDING", "PAYMENT_UNKNOWN")
                await conn.execute("UPDATE payments SET status='UNKNOWN', updated_at=now() WHERE payment_key=%s",
                                   (d["payment_key"],))
                await conn.execute("UPDATE orders SET status='PAYMENT_UNKNOWN', updated_at=now() WHERE id=%s",
                                   (d["order_id"],))


async def _mark_paid_from_unknown(pool, d):
    async with pool.connection() as conn:
        async with conn.transaction():
            await _cas(conn, d["saga_id"], "PAYMENT_UNKNOWN", "PAID")
            await conn.execute("UPDATE payments SET status='CHARGED', updated_at=now() WHERE payment_key=%s",
                               (d["payment_key"],))
            await conn.execute("UPDATE orders SET status='PROCESSING', updated_at=now() WHERE id=%s", (d["order_id"],))


async def _fail_from_unknown(pool, d, reason: str):
    async with pool.connection() as conn:
        async with conn.transaction():
            await _release_and_finish(conn, d, "PAYMENT_UNKNOWN", "FAILED", "FAILED", "DECLINED", reason)


async def _reconcile(pool, d) -> bool:
    """Resolve PAYMENT_UNKNOWN by asking the provider. Returns True if the saga advanced."""
    s = await payment.status(d["payment_key"])
    if s == "CHARGED":
        await _mark_paid_from_unknown(pool, d)
        return True
    if s in ("DECLINED", "NOT_CHARGED"):
        await _fail_from_unknown(pool, d, "not_charged_after_unknown")
        return True
    if s == "PROCESSING" or s == "UNREACHABLE":
        async with pool.connection() as conn:
            waited = (await (await conn.execute(
                "SELECT extract(epoch FROM now() - updated_at) FROM payments WHERE payment_key = %s",
                (d["payment_key"],))).fetchone())[0]
        if waited < settings.payment_unknown_deadline_seconds:
            return False  # keep waiting; stock stays held
        reason = "deadline_void"
    else:  # NOT_FOUND: the provider never saw it, or the request is still in flight. Void to fence a late arrival.
        reason = "provider_never_received"
    v = await payment.void(d["payment_key"])
    if v == "VOIDED":
        await _fail_from_unknown(pool, d, reason)
        return True
    if v == "CHARGED":
        await _mark_paid_from_unknown(pool, d)
        return True
    return False


async def _release_and_finish(conn, d, frm, saga_state, order_status, payment_status, reason):
    """Undo EXACTLY what was done: stock reserved -> available, reservation RELEASED, order and payment marked.
    One transaction, so a crash can never leave stock released but the order still open (or the reverse)."""
    await _cas(conn, d["saga_id"], frm, saga_state)
    lines = await (await conn.execute(
        "SELECT sku_id, node_id, qty FROM reservation_lines WHERE reservation_id = %s", (d["reservation_id"],))).fetchall()
    await inventory.release_rows(conn, d["reservation_id"], lines, "RELEASE")
    cur = await conn.execute(
        "UPDATE reservations SET status='RELEASED' WHERE id = %s AND status = 'CONFIRMED'", (d["reservation_id"],))
    if cur.rowcount != 1:
        raise RuntimeError("reservation was not CONFIRMED during release")
    await conn.execute("UPDATE payments SET status=%s, updated_at=now() WHERE payment_key=%s",
                       (payment_status, d["payment_key"]))
    await conn.execute("UPDATE orders SET status=%s, failure_reason=%s, updated_at=now() WHERE id=%s",
                       (order_status, reason, d["order_id"]))


async def _allocate(pool, d):
    """Payment succeeded: turn the held stock into sold stock and create shipments (one per node)."""
    async with pool.connection() as conn:
        async with conn.transaction():
            await _cas(conn, d["saga_id"], "PAID", "COMPLETED")
            rows = await (await conn.execute(
                "SELECT rl.sku_id, rl.node_id, rl.qty, n.lat, n.lng, r.customer_lat, r.customer_lng "
                "FROM reservation_lines rl JOIN nodes n ON n.node_id = rl.node_id "
                "JOIN reservations r ON r.id = rl.reservation_id WHERE rl.reservation_id = %s "
                "ORDER BY rl.sku_id, rl.node_id", (d["reservation_id"],))).fetchall()
            await inventory.sell_rows(conn, d["reservation_id"], [(r[0], r[1], r[2]) for r in rows])
            cur = await conn.execute(
                "UPDATE reservations SET status='CONSUMED' WHERE id = %s AND status = 'CONFIRMED'", (d["reservation_id"],))
            if cur.rowcount != 1:
                raise RuntimeError("reservation was not CONFIRMED during allocation")
            by_node: dict[str, list] = {}
            for sku, node, qty, nlat, nlng, clat, clng in rows:
                dist = allocator.haversine_km(clat, clng, nlat, nlng) if clat is not None else 0.0
                by_node.setdefault(node, [dist, []])[1].append((sku, qty))
            for node, (dist, items) in sorted(by_node.items()):
                sid = (await (await conn.execute(
                    "INSERT INTO shipments (order_id, node_id, distance_km) VALUES (%s, %s, %s) RETURNING id",
                    (d["order_id"], node, dist))).fetchone())[0]
                for sku, qty in items:
                    await conn.execute("INSERT INTO shipment_lines (shipment_id, sku_id, qty) VALUES (%s,%s,%s) "
                                       "ON CONFLICT (shipment_id, sku_id) DO UPDATE SET qty = shipment_lines.qty + EXCLUDED.qty",
                                       (sid, sku, qty))
            await conn.execute("UPDATE orders SET status='CONFIRMED', updated_at=now() WHERE id=%s", (d["order_id"],))


# ---------------------------------------------------------------- reading results

async def describe_order(pool, order_id) -> dict | None:
    async with pool.connection() as conn:
        o = await (await conn.execute(
            "SELECT o.id, o.status, o.failure_reason, o.amount_minor, s.state, p.status "
            "FROM orders o LEFT JOIN sagas s ON s.order_id = o.id LEFT JOIN payments p ON p.order_id = o.id "
            "WHERE o.id = %s", (order_id,))).fetchone()
        if o is None:
            return None
        ships = await (await conn.execute(
            "SELECT sh.id, sh.node_id, sh.distance_km, sl.sku_id, sl.qty FROM shipments sh "
            "JOIN shipment_lines sl ON sl.shipment_id = sh.id WHERE sh.order_id = %s ORDER BY sh.id, sl.sku_id",
            (order_id,))).fetchall()
    shipments: dict[int, dict] = {}
    for sid, node, dist, sku, qty in ships:
        shipments.setdefault(sid, {"node_id": node, "distance_km": round(dist, 3), "lines": []})["lines"].append(
            {"sku_id": sku, "qty": qty})
    return {"order_id": str(o[0]), "status": o[1], "failure_reason": o[2], "amount_minor": o[3],
            "saga_state": o[4], "payment_status": o[5], "shipments": list(shipments.values())}
