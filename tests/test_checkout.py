"""Steps 6-7 tests: checkout saga, undo on decline, payment UNKNOWN, idempotency and crash recovery.
Needs the stack running, including the mock payment provider (docker compose up). The mock's outcomes are scripted
through its admin API so every test is deterministic."""
import asyncio
import dataclasses
import json
import os
import time
import uuid

import httpx
import pytest

from app.api.checkout import CheckoutRequest
from app.domain import idempotency, payment, saga
from tests.helpers import run_with_pool

BASES = os.environ.get("API_URLS", "http://localhost:8001,http://localhost:8002").split(",")
MOCK = os.environ.get("MOCK_URL", "http://localhost:9000")


@pytest.fixture(autouse=True)
def mock_provider():
    """Reset the mock before each test; make 'unknown' last long enough to observe (settle 5s > client timeout)."""
    httpx.post(f"{MOCK}/admin/reset", timeout=10)
    httpx.post(f"{MOCK}/admin/config", json={"settle_seconds": 5, "timeout_sleep": 6}, timeout=10)
    yield
    httpx.post(f"{MOCK}/admin/config", json={"settle_seconds": 2, "timeout_sleep": 6}, timeout=10)


def script(*behaviors):
    httpx.post(f"{MOCK}/admin/script", json={"behaviors": list(behaviors)}, timeout=10)


def mock_stats():
    return httpx.get(f"{MOCK}/admin/stats", timeout=10).json()


def cart_body(w, sku, qty=1, cart=None):
    return {"cart_id": cart or w.cart(), "lines": [{"sku_id": sku, "qty": qty}], "customer": {"lat": 12.0, "lng": 77.0}}


async def checkout(client, base, key, body):
    return await client.post(f"{base}/checkout", json=body, headers={"Idempotency-Key": key})


def order_row(w, key):
    return w.conn.execute(
        "SELECT o.id, o.status, o.failure_reason, s.state, p.status FROM orders o JOIN sagas s ON s.order_id=o.id "
        "LEFT JOIN payments p ON p.order_id=o.id WHERE o.idempotency_key=%s", (key,)).fetchone()


async def wait_for(predicate, seconds=40):
    end = time.time() + seconds
    while time.time() < end:
        got = predicate()
        if got:
            return got
        await asyncio.sleep(0.3)
    return predicate()


async def test_happy_path_sells_stock_and_creates_shipments(w):
    n = w.node("n"); sku = w.stock("A", n, 10); key = w.key()
    script("approve")
    async with httpx.AsyncClient(timeout=30) as c:
        r = await checkout(c, BASES[0], key, cart_body(w, sku, qty=3))
        got = (await c.get(f"{BASES[1]}/orders/{r.json()['order_id']}")).json()
    assert r.status_code == 201 and r.json()["status"] == "CONFIRMED"
    assert r.json()["shipments"] == [{"node_id": n, "distance_km": r.json()["shipments"][0]["distance_km"],
                                      "lines": [{"sku_id": sku, "qty": 3}]}]
    assert w.row(sku, n) == (7, 0, 3)
    assert got["status"] == "CONFIRMED" and got["saga_state"] == "COMPLETED" and got["payment_status"] == "CHARGED"
    assert got["amount_minor"] == 3 * 1999  # integer minor units


async def test_decline_undoes_exactly_what_was_done(w):
    n = w.node("n"); sku = w.stock("A", n, 10); key = w.key()
    script("decline")
    async with httpx.AsyncClient(timeout=30) as c:
        r = await checkout(c, BASES[0], key, cart_body(w, sku, qty=4))
    assert r.status_code == 402 and r.json()["status"] == "PAYMENT_DECLINED"
    assert w.row(sku, n) == (10, 0, 0)                      # stock back to its prior level
    oid, status, reason, saga_state, pay = order_row(w, key)
    assert (status, saga_state, pay) == ("PAYMENT_DECLINED", "PAYMENT_DECLINED", "DECLINED")
    assert w.conn.execute("SELECT status FROM reservations WHERE cart_id LIKE %s", (w.prefix + "%",)).fetchone()[0] == "RELEASED"
    assert w.conn.execute("SELECT count(*) FROM shipments WHERE order_id=%s", (oid,)).fetchone()[0] == 0
    assert w.conn.execute("SELECT sum(delta_available), sum(delta_reserved), sum(delta_sold) FROM stock_movements "
                          "WHERE sku_id=%s", (sku,)).fetchone() == (0, 0, 0)


async def test_unknown_payment_holds_stock_then_continues_when_provider_says_charged(w):
    n = w.node("n"); sku = w.stock("A", n, 10); key = w.key()
    script("timeout_charged")
    async with httpx.AsyncClient(timeout=60) as c:
        r = await checkout(c, BASES[0], key, cart_body(w, sku, qty=2))
    assert r.status_code == 202 and r.json()["status"] == "PAYMENT_UNKNOWN"
    assert w.row(sku, n) == (8, 2, 0)                       # NOT released, NOT sold: held while unknown
    final = await wait_for(lambda: (lambda x: x if x[1] == "CONFIRMED" else None)(order_row(w, key)))
    assert final is not None, order_row(w, key)
    assert final[3] == "COMPLETED" and final[4] == "CHARGED"
    assert w.row(sku, n) == (8, 0, 2)                       # charged -> continued to allocation


async def test_unknown_payment_releases_stock_when_provider_says_not_charged(w):
    n = w.node("n"); sku = w.stock("A", n, 10); key = w.key()
    script("timeout_not_charged")
    async with httpx.AsyncClient(timeout=60) as c:
        r = await checkout(c, BASES[1], key, cart_body(w, sku, qty=2))
    assert r.status_code == 202 and w.row(sku, n) == (8, 2, 0)
    final = await wait_for(lambda: (lambda x: x if x[1] == "FAILED" else None)(order_row(w, key)))
    assert final is not None, order_row(w, key)
    assert final[2] == "not_charged_after_unknown" and final[4] != "CHARGED"
    assert w.row(sku, n) == (10, 0, 0)


async def test_replayed_checkout_returns_same_order_and_charges_once(w):
    n = w.node("n"); sku = w.stock("A", n, 10); key = w.key(); body = cart_body(w, sku)
    script("approve", "approve", "approve")
    async with httpx.AsyncClient(timeout=30) as c:
        first = await checkout(c, BASES[0], key, body)
        again = await checkout(c, BASES[1], key, body)
    assert first.status_code == again.status_code == 201 and first.json() == again.json()
    assert w.conn.execute("SELECT count(*) FROM orders WHERE idempotency_key=%s", (key,)).fetchone()[0] == 1
    assert mock_stats()["approve"] == 1                     # the card was charged exactly once
    assert w.row(sku, n) == (9, 0, 1)


async def test_20_concurrent_identical_checkouts_make_one_order(w):
    n = w.node("n"); sku = w.stock("A", n, 10); key = w.key(); body = cart_body(w, sku)
    script("approve", "approve", "approve")
    async with httpx.AsyncClient(timeout=60) as c:
        rs = await asyncio.gather(*[checkout(c, BASES[i % 2], key, body) for i in range(20)])
    assert {r.status_code for r in rs} == {201} and len({r.json()["order_id"] for r in rs}) == 1
    assert mock_stats()["approve"] == 1 and w.row(sku, n) == (9, 0, 1)


async def test_last_unit_race_on_checkout_one_201_one_409(w):
    n = w.node("n"); sku = w.stock("B", n, 1)
    script("approve", "approve")
    async with httpx.AsyncClient(timeout=30) as c:
        r1, r2 = await asyncio.gather(checkout(c, BASES[0], w.key("a"), cart_body(w, sku)),
                                      checkout(c, BASES[1], w.key("b"), cart_body(w, sku)))
    assert sorted([r1.status_code, r2.status_code]) == [201, 409]
    assert w.row(sku, n) == (0, 0, 1)                       # sold 1, never 2


async def test_checkout_of_an_expired_reservation_is_refused(w):
    n = w.node("n"); sku = w.stock("A", n, 5)
    async with httpx.AsyncClient(timeout=30) as c:
        res = await c.post(f"{BASES[0]}/reservations", json=cart_body(w, sku), headers={"Idempotency-Key": w.key("r")})
        rid = res.json()["reservation_id"]
        w.conn.execute("UPDATE reservations SET expires_at = now() - interval '1 second' WHERE id=%s", (rid,))
        r = await c.post(f"{BASES[1]}/checkout", json={"reservation_id": rid}, headers={"Idempotency-Key": w.key("c")})
    assert r.status_code == 409 and r.json()["error"] == "RESERVATION_NOT_ACTIVE"


async def test_checkout_an_existing_reservation(w):
    n = w.node("n"); sku = w.stock("A", n, 5); script("approve")
    async with httpx.AsyncClient(timeout=30) as c:
        res = await c.post(f"{BASES[0]}/reservations", json=cart_body(w, sku, 2), headers={"Idempotency-Key": w.key("r")})
        r = await c.post(f"{BASES[1]}/checkout", json={"reservation_id": res.json()["reservation_id"]},
                         headers={"Idempotency-Key": w.key("c")})
    assert r.status_code == 201 and w.row(sku, n) == (3, 0, 2)


# ------------------------------------------------------------- crash recovery (simulated at each dangerous point)

async def run_pool(body):
    """run_with_pool from inside an async test: do it in a worker thread so it gets its own event loop."""
    return await asyncio.to_thread(run_with_pool, None, body)


async def crashed_checkout(w, sku, state, payment_row=None):
    """Make a checkout that a replica started and then DIED on: order+saga exist, lease expired."""
    key = w.key("crash")
    res = httpx.post(f"{BASES[0]}/reservations", json=cart_body(w, sku), headers={"Idempotency-Key": w.key("r")}, timeout=30)
    rid = res.json()["reservation_id"]

    async def body(pool):
        return await saga.start_for_reservation(pool, uuid.UUID(rid), key, "dead-replica:x")

    order_id, saga_id = await run_pool(body)
    if payment_row:
        w.conn.execute("INSERT INTO payments (payment_key, order_id, status) SELECT payment_key, id, %s FROM orders WHERE id=%s",
                       (payment_row, order_id))
    w.conn.execute("UPDATE sagas SET state=%s, lease_until = now() - interval '1 second' WHERE id=%s", (state, saga_id))
    return key, order_id


async def test_crash_right_after_order_creation_is_resumed_by_a_surviving_replica(w):
    n = w.node("n"); sku = w.stock("A", n, 10); script("approve")
    key, _ = await crashed_checkout(w, sku, "RESERVATION_CONFIRMED")
    final = await wait_for(lambda: (lambda x: x if x[1] == "CONFIRMED" else None)(order_row(w, key)))
    assert final is not None, order_row(w, key)
    assert w.row(sku, n) == (9, 0, 1) and mock_stats()["approve"] == 1


async def test_crash_after_payment_succeeded_before_allocation_finishes_without_charging_again(w):
    n = w.node("n"); sku = w.stock("A", n, 10)            # no script: any new charge would be a bug
    key, _ = await crashed_checkout(w, sku, "PAID", payment_row="CHARGED")
    final = await wait_for(lambda: (lambda x: x if x[1] == "CONFIRMED" else None)(order_row(w, key)))
    assert final is not None, order_row(w, key)
    assert w.row(sku, n) == (9, 0, 1)
    assert sum(mock_stats()[k] for k in ("approve", "decline", "timeout_charged", "timeout_not_charged")) == 0


async def test_crash_after_provider_charged_but_before_we_recorded_it_does_not_double_charge(w):
    n = w.node("n"); sku = w.stock("A", n, 10); script("approve")
    key, order_id = await crashed_checkout(w, sku, "PAYMENT_PENDING", payment_row="PENDING")
    pay_key = w.conn.execute("SELECT payment_key FROM orders WHERE id=%s", (order_id,)).fetchone()[0]
    first = httpx.post(f"{MOCK}/charge", json={"payment_key": pay_key, "amount_minor": 1999}, timeout=10).json()
    assert first["status"] == "CHARGED"                    # the provider charged; our replica died before noting it
    final = await wait_for(lambda: (lambda x: x if x[1] == "CONFIRMED" else None)(order_row(w, key)))
    assert final is not None, order_row(w, key)
    stats = mock_stats()
    assert stats["approve"] == 1 and stats["repeat_charge_calls"] >= 1   # the resume re-asked; provider did not charge again


async def test_retry_after_crashed_checkout_resumes_the_same_order_not_a_second_one(w):
    n = w.node("n"); sku = w.stock("A", n, 10); script("approve")
    res = httpx.post(f"{BASES[0]}/reservations", json=cart_body(w, sku), headers={"Idempotency-Key": w.key("r")}, timeout=30)
    rid = res.json()["reservation_id"]
    key = w.key("crash")

    async def body(pool):
        return await saga.start_for_reservation(pool, uuid.UUID(rid), key, "dead-replica:x")

    order_id, saga_id = await run_pool(body)
    w.conn.execute("UPDATE sagas SET lease_until = now() - interval '1 second' WHERE id=%s", (saga_id,))
    fp = idempotency.fingerprint("POST /checkout", CheckoutRequest(reservation_id=rid).model_dump(mode="json"))
    w.conn.execute("INSERT INTO idempotency_keys (key, endpoint, request_hash, status, owner, lease_until) "
                   "VALUES (%s, 'POST /checkout', %s, 'IN_PROGRESS', 'dead-replica', now() - interval '1 second')", (key, fp))
    async with httpx.AsyncClient(timeout=60) as c:
        r = await checkout(c, BASES[1], key, {"reservation_id": rid})
    assert r.status_code == 201 and r.json()["order_id"] == str(order_id)
    assert w.conn.execute("SELECT count(*) FROM orders WHERE reservation_id=%s", (rid,)).fetchone()[0] == 1


# ------------------------------------------------------------- the unknown-payment fallbacks and provider fencing

def test_unknown_forever_falls_back_to_void_then_release(w, monkeypatch):
    """Provider never answers: after the deadline we void at the provider, then release the stock."""
    n = w.node("n"); sku = w.stock("A", n, 10)
    res = httpx.post(f"{BASES[0]}/reservations", json=cart_body(w, sku, 2), headers={"Idempotency-Key": w.key("r")}, timeout=30)
    rid = res.json()["reservation_id"]
    voided = []

    async def body(pool):
        order_id, saga_id = await saga.start_for_reservation(pool, uuid.UUID(rid), w.key("k"), "test-runner")
        async with pool.connection() as c:
            await c.execute("INSERT INTO payments (payment_key, order_id, status, updated_at) "
                            "SELECT payment_key, id, 'UNKNOWN', now() - interval '1 hour' FROM orders WHERE id=%s", (order_id,))
            await c.execute("UPDATE sagas SET state='PAYMENT_UNKNOWN' WHERE id=%s", (saga_id,))

        async def never_answers(key): return "UNREACHABLE"
        async def void_ok(key): voided.append(key); return "VOIDED"
        monkeypatch.setattr(payment, "status", never_answers)
        monkeypatch.setattr(payment, "void", void_ok)
        monkeypatch.setattr(saga, "settings", dataclasses.replace(saga.settings, payment_unknown_deadline_seconds=60))
        await saga.run_saga(pool, saga_id, "test-runner")
        return order_id

    order_id = run_with_pool(None, body)
    row = w.conn.execute("SELECT status, failure_reason FROM orders WHERE id=%s", (order_id,)).fetchone()
    assert row == ("FAILED", "deadline_void") and len(voided) == 1
    assert w.row(sku, n) == (10, 0, 0)


def test_provider_refuses_a_late_charge_after_void():
    key = "late-" + uuid.uuid4().hex
    assert httpx.post(f"{MOCK}/payments/{key}/void", timeout=10).json()["status"] == "VOIDED"
    assert httpx.post(f"{MOCK}/charge", json={"payment_key": key, "amount_minor": 1}, timeout=10).json()["status"] == "DECLINED"
