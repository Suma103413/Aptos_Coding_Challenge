"""Step 2 tests: prove the DATABASE itself rejects states that would mean oversell or leaked stock.

Needs the stack running (docker compose up) so Postgres is on localhost:55432 and migrated.
Every test runs inside a transaction that is rolled back, so it leaves no data behind.
"""
import os

import psycopg
import pytest
from psycopg import errors

DB_URL = os.environ.get("DATABASE_URL", "postgresql://app:app@localhost:55432/inventory")


@pytest.fixture
def conn():
    c = psycopg.connect(DB_URL)
    c.execute("INSERT INTO nodes VALUES ('T-N1', 'store', 12.9, 77.5)")
    yield c
    c.rollback()
    c.close()


def add_stock(conn, initial, safety, sku="T-SKU"):
    conn.execute(
        "INSERT INTO inventory (sku_id, node_id, initial, available, safety_stock) "
        "VALUES (%s, 'T-N1', %s, %s, %s)",
        (sku, initial, initial, safety),
    )


def violated(exc_info) -> str:
    return exc_info.value.diag.constraint_name


def test_valid_reserve_is_accepted(conn):
    add_stock(conn, initial=10, safety=2)
    conn.execute("UPDATE inventory SET available = available - 3, reserved = reserved + 3 WHERE sku_id='T-SKU'")
    row = conn.execute("SELECT available, reserved, sold FROM inventory WHERE sku_id='T-SKU'").fetchone()
    assert row == (7, 3, 0)


def test_oversell_by_decrementing_only_available_is_rejected(conn):
    add_stock(conn, initial=3, safety=0)
    with pytest.raises(errors.CheckViolation) as e:
        with conn.transaction():
            conn.execute("UPDATE inventory SET available = available - 5 WHERE sku_id='T-SKU'")
    assert violated(e) in ("inv_conserved", "inv_safety_floor")


def test_moving_more_than_available_is_rejected(conn):
    add_stock(conn, initial=3, safety=0)
    with pytest.raises(errors.CheckViolation) as e:
        with conn.transaction():
            # units conserved (-5 +5) but available would be -2
            conn.execute("UPDATE inventory SET available = available - 5, reserved = reserved + 5 WHERE sku_id='T-SKU'")
    assert violated(e) == "inv_safety_floor"


def test_dipping_into_safety_stock_is_rejected(conn):
    add_stock(conn, initial=10, safety=2)
    with pytest.raises(errors.CheckViolation) as e:
        with conn.transaction():
            # conserved, but leaves 1 available, below the safety stock of 2
            conn.execute("UPDATE inventory SET available = available - 9, reserved = reserved + 9 WHERE sku_id='T-SKU'")
    assert violated(e) == "inv_safety_floor"


def test_safety_stock_example_only_one_unit_sellable(conn):
    # Worked example: S7 has 3 units, safety stock 2 -> only 1 unit sellable online.
    add_stock(conn, initial=3, safety=2)
    conn.execute("UPDATE inventory SET available = available - 1, reserved = reserved + 1 WHERE sku_id='T-SKU'")
    with pytest.raises(errors.CheckViolation):
        with conn.transaction():
            conn.execute("UPDATE inventory SET available = available - 1, reserved = reserved + 1 WHERE sku_id='T-SKU'")


def test_node_with_less_stock_than_safety_level_is_allowed_but_unsellable(conn):
    add_stock(conn, initial=1, safety=2)  # must not be rejected at insert
    with pytest.raises(errors.CheckViolation):
        with conn.transaction():
            conn.execute("UPDATE inventory SET available = 0, reserved = 1 WHERE sku_id='T-SKU'")


def test_negative_reserved_is_rejected(conn):
    add_stock(conn, initial=5, safety=0)
    with pytest.raises(errors.CheckViolation) as e:
        with conn.transaction():
            conn.execute("UPDATE inventory SET available = available + 1, reserved = reserved - 1 WHERE sku_id='T-SKU'")
    assert violated(e) == "inv_reserved_nonneg"


def test_stock_movement_must_conserve_units(conn):
    with pytest.raises(errors.CheckViolation) as e:
        with conn.transaction():
            conn.execute(
                "INSERT INTO stock_movements (sku_id, node_id, delta_available, delta_reserved, delta_sold, reason) "
                "VALUES ('T-SKU', 'T-N1', -3, 2, 0, 'bad')"
            )
    assert violated(e) == "movement_conserves"
