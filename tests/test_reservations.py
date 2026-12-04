"""Step 3 tests, over real HTTP against BOTH replicas and one Postgres.

Needs the stack running: docker compose up (api1 on :8001, api2 on :8002).
Each test creates its own uniquely-named stock and removes it afterwards.
"""
import asyncio
import os
import time
import uuid

import httpx
import psycopg
import pytest

DB_URL = os.environ.get("DATABASE_URL", "postgresql://app:app@localhost:5432/inventory")
BASES = os.environ.get("API_URLS", "http://localhost:8001,http://localhost:8002").split(",")


class World:
    def __init__(self):
        self.conn = psycopg.connect(DB_URL, autocommit=True)
        self.prefix = "t" + uuid.uuid4().hex[:8]
        self._carts = 0

    def node(self, name, lat=12.0, lng=77.0):
        node_id = f"{self.prefix}-{name}"
        self.conn.execute("INSERT INTO nodes VALUES (%s,'store',%s,%s) ON CONFLICT DO NOTHING", (node_id, lat, lng))
        return node_id

    def stock(self, sku, node_id, initial, safety=0):
        sku = f"{self.prefix}-{sku}"
        self.conn.execute(
            "INSERT INTO inventory (sku_id,node_id,initial,available,safety_stock) VALUES (%s,%s,%s,%s,%s)",
            (sku, node_id, initial, initial, safety),
        )
        return sku

    def cart(self):
        self._carts += 1
        return f"{self.prefix}-cart{self._carts}"

    def row(self, sku, node_id):
        return self.conn.execute(
            "SELECT available, reserved, sold FROM inventory WHERE sku_id=%s AND node_id=%s", (sku, node_id)
        ).fetchone()

    def close(self):
        like = self.prefix + "%"
        for sql in (
            "DELETE FROM stock_movements WHERE sku_id LIKE %s",
            "DELETE FROM reservation_lines WHERE sku_id LIKE %s",
            "DELETE FROM reservations WHERE cart_id LIKE %s",
            "DELETE FROM inventory WHERE sku_id LIKE %s",
            "DELETE FROM nodes WHERE node_id LIKE %s",
        ):
            self.conn.execute(sql, (like,))
        self.conn.close()


@pytest.fixture
def w():
    world = World()
    yield world
    world.close()


async def reserve(client, base, cart, lines, customer=None):
    body = {"cart_id": cart, "lines": [{"sku_id": s, "qty": q} for s, q in lines]}
    if customer:
        body["customer"] = customer
    return await client.post(f"{base}/reservations", json=body)


async def test_hold_then_expiry_without_any_api_call(w):
    n = w.node("n")
    sku = w.stock("A", n, 10)
    async with httpx.AsyncClient(timeout=15) as c:
        r = await reserve(c, BASES[0], w.cart(), [(sku, 3)])
    assert r.status_code == 201
    assert w.row(sku, n) == (7, 3, 0)  # worked example: immediately 7 available, 3 reserved

    # Simulate 5 minutes passing by moving the deadline into the past, then make NO API call.
    w.conn.execute("UPDATE reservations SET expires_at = now() - interval '1 second' WHERE id = %s", (r.json()["reservation_id"],))
    deadline = time.time() + 15
    while time.time() < deadline and w.row(sku, n) != (10, 0, 0):
        await asyncio.sleep(0.2)
    assert w.row(sku, n) == (10, 0, 0)
    status = w.conn.execute("SELECT status FROM reservations WHERE id=%s", (r.json()["reservation_id"],)).fetchone()[0]
    assert status == "EXPIRED"
    # ledger: reserve and expire cancel out exactly
    assert w.conn.execute(
        "SELECT sum(delta_available), sum(delta_reserved) FROM stock_movements WHERE sku_id=%s", (sku,)
    ).fetchone() == (0, 0)


async def test_last_unit_race_across_two_replicas_20_rounds(w):
    n = w.node("n")
    async with httpx.AsyncClient(timeout=30) as c:
        for i in range(20):
            sku = w.stock(f"LAST{i}", n, 1)
            r1, r2 = await asyncio.gather(
                reserve(c, BASES[0], w.cart(), [(sku, 1)]),
                reserve(c, BASES[1], w.cart(), [(sku, 1)]),
            )
            assert sorted([r1.status_code, r2.status_code]) == [201, 409], f"round {i}"
            assert w.row(sku, n) == (0, 1, 0)  # sold 1, never 2


async def test_crowd_of_40_buyers_for_10_units(w):
    n = w.node("n")
    sku = w.stock("HOT", n, 10)
    async with httpx.AsyncClient(timeout=60) as c:
        results = await asyncio.gather(
            *[reserve(c, BASES[i % 2], w.cart(), [(sku, 1)]) for i in range(40)]
        )
    codes = [r.status_code for r in results]
    assert codes.count(201) == 10 and codes.count(409) == 30
    assert w.row(sku, n) == (0, 10, 0)


async def test_opposite_line_order_does_not_deadlock(w):
    n = w.node("n")
    a, b = w.stock("A", n, 500), w.stock("B", n, 500)
    async with httpx.AsyncClient(timeout=60) as c:
        jobs = [
            reserve(c, BASES[i % 2], w.cart(), [(a, 1), (b, 1)] if i % 4 < 2 else [(b, 1), (a, 1)])
            for i in range(80)
        ]
        results = await asyncio.gather(*jobs)
    assert all(r.status_code == 201 for r in results), [r.status_code for r in results if r.status_code != 201]
    assert w.row(a, n) == (420, 80, 0) and w.row(b, n) == (420, 80, 0)


async def test_multi_line_cart_is_all_or_nothing(w):
    n = w.node("n")
    a = w.stock("A", n, 5)
    b = w.stock("B", n, 0)  # no stock at all
    cart = w.cart()
    async with httpx.AsyncClient(timeout=15) as c:
        r = await reserve(c, BASES[0], cart, [(a, 1), (b, 1)])
    assert r.status_code == 409 and r.json()["error"] == "OUT_OF_STOCK" and r.json()["skus"] == [b]
    assert w.row(a, n) == (5, 0, 0)  # A untouched
    assert w.conn.execute("SELECT count(*) FROM reservations WHERE cart_id=%s", (cart,)).fetchone()[0] == 0


async def test_safety_stock_is_never_sold_online(w):
    n = w.node("n")
    sku = w.stock("S", n, 3, safety=2)  # worked example: only 1 unit sellable
    async with httpx.AsyncClient(timeout=15) as c:
        assert (await reserve(c, BASES[0], w.cart(), [(sku, 2)])).status_code == 409
        assert (await reserve(c, BASES[1], w.cart(), [(sku, 1)])).status_code == 201
        assert (await reserve(c, BASES[0], w.cart(), [(sku, 1)])).status_code == 409
    assert w.row(sku, n) == (2, 1, 0)


async def test_one_line_is_split_across_nodes_nearest_first(w):
    near, far = w.node("near", lat=12.01), w.node("far", lat=12.5)
    sku = w.stock("A", near, 2)
    w.conn.execute("INSERT INTO inventory (sku_id,node_id,initial,available) VALUES (%s,%s,5,5)", (sku, far))
    async with httpx.AsyncClient(timeout=15) as c:
        r = await reserve(c, BASES[0], w.cart(), [(sku, 4)], customer={"lat": 12.0, "lng": 77.0})
    assert r.status_code == 201
    assert sorted((l["node_id"], l["qty"]) for l in r.json()["lines"]) == sorted([(near, 2), (far, 2)])


async def test_validation_rejects_bad_input():
    async with httpx.AsyncClient(timeout=15) as c:
        assert (await c.post(f"{BASES[0]}/reservations", json={"cart_id": "x", "lines": []})).status_code == 422
        assert (await reserve(c, BASES[0], "x", [("S", 0)])).status_code == 422
