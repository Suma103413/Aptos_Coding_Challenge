import os
import uuid

import psycopg
import pytest

DB_URL = os.environ.get("DATABASE_URL", "postgresql://app:app@localhost:55432/inventory")


class World:
    """Creates uniquely-named nodes/stock for one test and removes them afterwards."""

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

    def key(self, name="k"):
        return f"{self.prefix}-{name}"

    def row(self, sku, node_id):
        return self.conn.execute(
            "SELECT available, reserved, sold FROM inventory WHERE sku_id=%s AND node_id=%s", (sku, node_id)
        ).fetchone()

    def close(self):
        like = self.prefix + "%"
        my_orders = ("SELECT o.id FROM orders o JOIN reservations r ON r.id = o.reservation_id "
                     "WHERE r.cart_id LIKE %s")
        for sql in (
            f"DELETE FROM shipment_lines WHERE shipment_id IN (SELECT id FROM shipments WHERE order_id IN ({my_orders}))",
            f"DELETE FROM shipments WHERE order_id IN ({my_orders})",
            f"DELETE FROM sagas WHERE order_id IN ({my_orders})",
            f"DELETE FROM payments WHERE order_id IN ({my_orders})",
            f"DELETE FROM orders WHERE id IN ({my_orders})",
        ):
            self.conn.execute(sql, (like,))
        for sql in (
            "DELETE FROM stock_movements WHERE sku_id LIKE %s",
            "DELETE FROM reservation_lines WHERE sku_id LIKE %s",
            "DELETE FROM reservations WHERE cart_id LIKE %s",
            "DELETE FROM idempotency_keys WHERE key LIKE %s",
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
