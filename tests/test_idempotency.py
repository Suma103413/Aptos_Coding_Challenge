"""Step 5 tests: idempotency under replays, concurrency, crashes and zombies. Needs the stack running."""
import asyncio
import os
import uuid

import httpx
import pytest

from app.api.reservations import ReservationRequest, request_fingerprint
from app.domain import idempotency, reservations
from tests.helpers import run_with_pool

BASES = os.environ.get("API_URLS", "http://localhost:8001,http://localhost:8002").split(",")
ENDPOINT = "POST /reservations"


def payload(w, sku, qty=1, cart=None):
    return {"cart_id": cart or w.cart(), "lines": [{"sku_id": sku, "qty": qty}]}


def post(client, base, key, body):
    return client.post(f"{base}/reservations", json=body, headers={"Idempotency-Key": key})


def reservation_count(w):
    return w.conn.execute("SELECT count(*) FROM reservations WHERE cart_id LIKE %s", (w.prefix + "%",)).fetchone()[0]


async def test_missing_key_is_rejected(w):
    n = w.node("n"); sku = w.stock("A", n, 5)
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(f"{BASES[0]}/reservations", json=payload(w, sku))
    assert r.status_code == 400 and r.json()["error"] == "IDEMPOTENCY_KEY_REQUIRED"
    assert w.row(sku, n) == (5, 0, 0)


async def test_replay_returns_identical_response_and_holds_stock_once(w):
    n = w.node("n"); sku = w.stock("A", n, 10); key = w.key()
    body = payload(w, sku, qty=3)
    async with httpx.AsyncClient(timeout=15) as c:
        first = await post(c, BASES[0], key, body)
        second = await post(c, BASES[1], key, body)  # retry lands on the OTHER replica
    assert first.status_code == second.status_code == 201
    assert first.json() == second.json()
    assert "idempotent-replayed" not in first.headers and second.headers["idempotent-replayed"] == "true"
    assert w.row(sku, n) == (7, 3, 0) and reservation_count(w) == 1


async def test_30_concurrent_identical_requests_on_two_replicas_create_one_reservation(w):
    n = w.node("n"); sku = w.stock("A", n, 10); key = w.key()
    body = payload(w, sku, qty=2)
    async with httpx.AsyncClient(timeout=60) as c:
        results = await asyncio.gather(*[post(c, BASES[i % 2], key, body) for i in range(30)])
    assert {r.status_code for r in results} == {201}
    assert len({r.json()["reservation_id"] for r in results}) == 1
    assert w.row(sku, n) == (8, 2, 0) and reservation_count(w) == 1


async def test_same_key_different_request_is_rejected(w):
    n = w.node("n"); sku = w.stock("A", n, 10); key = w.key()
    async with httpx.AsyncClient(timeout=15) as c:
        assert (await post(c, BASES[0], key, payload(w, sku, qty=1))).status_code == 201
        r = await post(c, BASES[1], key, payload(w, sku, qty=5))
    assert r.status_code == 422 and r.json()["error"] == "IDEMPOTENCY_KEY_REUSED"
    assert w.row(sku, n) == (9, 1, 0)


async def test_original_409_is_replayed_even_after_stock_appears(w):
    n = w.node("n"); sku = w.stock("A", n, 0); key = w.key()
    body = payload(w, sku)
    async with httpx.AsyncClient(timeout=15) as c:
        first = await post(c, BASES[0], key, body)
        assert first.status_code == 409
        w.conn.execute("UPDATE inventory SET initial = 5, available = 5 WHERE sku_id = %s", (sku,))
        again = await post(c, BASES[1], key, body)
        fresh = await post(c, BASES[0], w.key("new"), payload(w, sku))
    assert again.status_code == 409 and again.json() == first.json()  # "original result"
    assert fresh.status_code == 201                                   # a NEW key is a new request
    assert w.row(sku, n) == (4, 1, 0)


async def test_crashed_owner_is_taken_over_and_stock_is_held_exactly_once(w):
    n = w.node("n"); sku = w.stock("A", n, 10); key = w.key()
    body = payload(w, sku, qty=2)
    fp = request_fingerprint(ReservationRequest(**body))
    # A replica claimed the key, then died: IN_PROGRESS with a lease that already expired.
    w.conn.execute(
        "INSERT INTO idempotency_keys (key, endpoint, request_hash, status, owner, lease_until) "
        "VALUES (%s, %s, %s, 'IN_PROGRESS', 'dead-replica', now() - interval '1 second')", (key, ENDPOINT, fp))
    async with httpx.AsyncClient(timeout=15) as c:
        r1 = await post(c, BASES[0], key, body)
        r2 = await post(c, BASES[1], key, body)
    assert r1.status_code == 201 and r2.json() == r1.json()
    assert w.row(sku, n) == (8, 2, 0) and reservation_count(w) == 1
    assert w.conn.execute("SELECT status FROM idempotency_keys WHERE key=%s", (key,)).fetchone()[0] == "DONE"


async def test_retry_waits_for_a_request_that_is_still_running(w):
    n = w.node("n"); sku = w.stock("A", n, 10); key = w.key()
    body = payload(w, sku)
    fp = request_fingerprint(ReservationRequest(**body))
    w.conn.execute(  # another request owns the key and its lease is valid for 30 s
        "INSERT INTO idempotency_keys (key, endpoint, request_hash, status, owner, lease_until) "
        "VALUES (%s, %s, %s, 'IN_PROGRESS', 'busy-replica', now() + interval '30 seconds')", (key, ENDPOINT, fp))
    async with httpx.AsyncClient(timeout=30) as c:
        retry = asyncio.create_task(post(c, BASES[0], key, body))
        await asyncio.sleep(0.7)
        assert not retry.done(), "the retry must WAIT, not run a second copy"
        stored = {"reservation_id": "from-the-first-call", "status": "ACTIVE", "expires_at": "x", "lines": []}
        w.conn.execute(
            "UPDATE idempotency_keys SET status='DONE', response_code=201, response_body=%s::jsonb WHERE key=%s",
            (__import__("json").dumps(stored), key))
        r = await retry
    assert r.status_code == 201 and r.json() == stored
    assert w.row(sku, n) == (10, 0, 0) and reservation_count(w) == 0  # the retry created nothing


def test_zombie_owner_cannot_commit_after_takeover(w):
    """The old owner was only SLOW, not dead. Its final write must fail and its stock hold must roll back."""
    n = w.node("n"); sku = w.stock("A", n, 5); key = w.key()

    async def body(pool):
        claim = await idempotency.begin(pool, key, ENDPOINT, "h")
        async with pool.connection() as c:  # someone else takes over
            await c.execute("UPDATE idempotency_keys SET owner = 'thief' WHERE key = %s", (key,))

        async def hook(conn, result):
            await idempotency.complete(conn, key, claim.owner, 201, result)

        with pytest.raises(idempotency.LostOwnership):
            await reservations.create_reservation(pool, w.cart(), {sku: 1}, None, None, 300, in_txn=hook)

    run_with_pool(None, body)
    assert w.row(sku, n) == (5, 0, 0)  # the zombie's hold was rolled back
    assert reservation_count(w) == 0


def test_unexpected_failure_frees_the_key_for_a_retry(w):
    key = w.key()

    async def body(pool):
        async def boom(owner):
            raise RuntimeError("bug")

        async def fine(owner):
            return 200, {"ok": 1}, False

        with pytest.raises(RuntimeError):
            await idempotency.run(pool, key, "E", "h", boom)
        return await idempotency.run(pool, key, "E", "h", fine)

    assert run_with_pool(None, body) == (200, {"ok": 1}, False)
