"""Wipe all data and load the worked examples from the assignment, so you can try the API by hand.

    python harness/seed_examples.py

Customer location for the examples: lat 12.0, lng 77.0.
Nodes sit due north of that point, so distances come out near: S7 5 km, W1 10 km, W2 40 km.
"""
import os

import psycopg

DB_URL = os.environ.get("DATABASE_URL", "postgresql://app:app@localhost:55432/inventory")

NODES = [  # node_id, type, lat, lng
    ("W1", "warehouse", 12.0899, 77.0),   # ~10 km
    ("S7", "store",     12.0450, 77.0),   # ~5 km
    ("W2", "warehouse", 12.3597, 77.0),   # ~40 km
]
INVENTORY = [  # sku, node, initial, safety
    ("SKU-A", "W1", 10, 0), ("SKU-B", "W1", 10, 0),
    ("SKU-C", "S7", 10, 0),
    ("SKU-A", "W2", 10, 0), ("SKU-B", "W2", 10, 0), ("SKU-C", "W2", 10, 0),
    ("SKU-S", "S7", 3, 2),   # safety-stock example: only 1 unit sellable online here
    ("SKU-S", "W2", 10, 0),
    ("SKU-LAST", "W1", 1, 0),  # last-unit race example
]


def main() -> None:
    with psycopg.connect(DB_URL, autocommit=True) as conn:
        conn.execute(
            "TRUNCATE stock_movements, reservation_lines, shipment_lines, shipments, payments, "
            "sagas, orders, reservations, inventory, nodes, idempotency_keys RESTART IDENTITY CASCADE"
        )
        for n in NODES:
            conn.execute("INSERT INTO nodes VALUES (%s,%s,%s,%s)", n)
        for sku, node, initial, safety in INVENTORY:
            conn.execute(
                "INSERT INTO inventory (sku_id,node_id,initial,available,safety_stock) VALUES (%s,%s,%s,%s,%s)",
                (sku, node, initial, initial, safety),
            )
    print("seeded", len(NODES), "nodes,", len(INVENTORY), "inventory rows")


if __name__ == "__main__":
    main()
