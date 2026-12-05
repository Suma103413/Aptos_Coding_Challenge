"""Deterministic data generator: 5 warehouses + 200 stores, 50 scarce SKUs, ~1,200 units in total.
Same --seed => identical scenario, so any failure is reproducible.

    python -m harness.generate_data --seed 42      # wipes the DB and loads a fresh scenario
The scenario is also saved to harness/out/scenario.json: the checker uses it as an oracle that does
not depend on what the database claims.
"""
import argparse
import json
import os
import random
from dataclasses import dataclass
from pathlib import Path

import psycopg

DB_URL = os.environ.get("DATABASE_URL", "postgresql://app:app@localhost:55432/inventory")
SCENARIO_PATH = Path(__file__).parent / "out" / "scenario.json"
LAT, LNG = (12.8, 13.2), (77.4, 77.8)  # a city-sized box


@dataclass
class Scenario:
    nodes: list   # [node_id, type, lat, lng]
    stock: list   # [sku_id, node_id, initial, safety_stock]

    def total_units(self) -> int:
        return sum(s[2] for s in self.stock)

    def skus(self) -> list[str]:
        return sorted({s[0] for s in self.stock})

    def expected(self) -> dict:
        return {(s[0], s[1]): (s[2], s[3]) for s in self.stock}

    def save(self, path: Path = SCENARIO_PATH) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"nodes": self.nodes, "stock": self.stock}))

    @classmethod
    def load(cls, path: Path = SCENARIO_PATH) -> "Scenario":
        d = json.loads(path.read_text())
        return cls(d["nodes"], d["stock"])


def generate(seed: int = 42, warehouses: int = 5, stores: int = 200, skus: int = 50,
             units_per_sku: int = 24) -> Scenario:
    rng = random.Random(seed)
    nodes = [[f"W{i}", "warehouse", rng.uniform(*LAT), rng.uniform(*LNG)] for i in range(1, warehouses + 1)]
    nodes += [[f"S{i:03d}", "store", rng.uniform(*LAT), rng.uniform(*LNG)] for i in range(1, stores + 1)]
    node_ids = [n[0] for n in nodes]
    stock = []
    for k in range(1, skus + 1):
        sku = f"SKU-{k:03d}"
        total = max(8, round(rng.gauss(units_per_sku, 5)))
        holders = rng.sample(node_ids, rng.randint(2, 6))
        parts = [1] * len(holders)
        for _ in range(total - len(holders)):
            parts[rng.randrange(len(holders))] += 1
        for node, qty in zip(holders, parts):
            safety = 0 if node.startswith("W") else rng.choice([0, 0, 1, 2])  # stores keep a safety buffer
            stock.append([sku, node, qty, safety])
    return Scenario(nodes, stock)


def make_carts(scenario: Scenario, n: int, seed: int = 1) -> list[dict]:
    """Request bodies for POST /reservations. 60% of demand lands on the 10 hottest SKUs (flash sale)."""
    rng = random.Random(seed)
    skus = scenario.skus()
    hot = skus[:10]
    carts = []
    for i in range(n):
        wanted: dict[str, int] = {}
        for _ in range(rng.choice([1, 1, 2, 3])):
            sku = rng.choice(hot) if rng.random() < 0.6 else rng.choice(skus)
            wanted[sku] = rng.choice([1, 1, 1, 2])
        carts.append({
            "cart_id": f"load-{seed}-{i}",
            "lines": [{"sku_id": s, "qty": q} for s, q in wanted.items()],
            "customer": {"lat": rng.uniform(*LAT), "lng": rng.uniform(*LNG)},
        })
    return carts


def load_into_db(scenario: Scenario, db_url: str = DB_URL) -> None:
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(
            "TRUNCATE stock_movements, reservation_lines, shipment_lines, shipments, payments, "
            "sagas, orders, reservations, inventory, nodes, idempotency_keys RESTART IDENTITY CASCADE"
        )
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO nodes VALUES (%s,%s,%s,%s)", scenario.nodes)
            cur.executemany(
                "INSERT INTO inventory (sku_id,node_id,initial,available,safety_stock) VALUES (%s,%s,%s,%s,%s)",
                [(s, n, init, init, safety) for s, n, init, safety in scenario.stock],
            )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()
    sc = generate(args.seed)
    load_into_db(sc)
    sc.save()
    sellable = sum(max(0, s[2] - s[3]) for s in sc.stock)
    print(f"loaded {len(sc.nodes)} nodes, {len(sc.stock)} stock rows, {sc.total_units()} units "
          f"({sellable} sellable online after safety stock); saved {SCENARIO_PATH}")


if __name__ == "__main__":
    main()
