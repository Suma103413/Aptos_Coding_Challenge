"""Invariant checker: an INDEPENDENT judge of the inventory database.

It does not trust the application code, and (when given the generator's scenario) it does not even trust the
`initial` column. It runs all checks inside ONE repeatable-read snapshot, so it can run WHILE load is hitting
the system and still see a consistent picture.

    python -m harness.invariants                    # check the live database
    python -m harness.invariants --expect-no-reserved   # also demand that no stock is still held
"""
import argparse
import os
import sys
from dataclasses import dataclass

import psycopg

DB_URL = os.environ.get("DATABASE_URL", "postgresql://app:app@localhost:55432/inventory")


@dataclass(frozen=True)
class Violation:
    kind: str
    sku: str
    node: str
    detail: str

    def __str__(self) -> str:
        return f"{self.kind}: {self.sku}@{self.node} {self.detail}"


def check(db_url: str = DB_URL, expected: dict | None = None, expect_no_reserved: bool = False,
          schema: str | None = None) -> list[Violation]:
    """expected: {(sku, node): (initial, safety_stock)} from the generator, or None.
    schema: check a scratch schema instead of the real tables (used by the break-on-purpose tests)."""
    kwargs = {"options": f"-c search_path={schema},public"} if schema else {}
    with psycopg.connect(db_url, **kwargs) as conn:
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        with conn.transaction():
            return _run_checks(conn, expected, expect_no_reserved)


def _rows(conn, sql):
    return conn.execute(sql).fetchall()


def _run_checks(conn, expected, expect_no_reserved) -> list[Violation]:
    v: list[Violation] = []

    for sku, node, a, r, s in _rows(conn, "SELECT sku_id, node_id, available, reserved, sold FROM inventory "
                                          "WHERE available < 0 OR reserved < 0 OR sold < 0"):
        v.append(Violation("NEGATIVE_BUCKET", sku, node, f"available={a} reserved={r} sold={s}"))

    for sku, node, init, a, r, s in _rows(conn, "SELECT sku_id, node_id, initial, available, reserved, sold "
                                                "FROM inventory WHERE available + reserved + sold <> initial"):
        v.append(Violation("CONSERVATION", sku, node, f"sold+reserved+available={a + r + s} != initial={init}"))

    for sku, node, init, r, s in _rows(conn, "SELECT sku_id, node_id, initial, reserved, sold FROM inventory "
                                             "WHERE reserved + sold > initial"):
        v.append(Violation("OVERSELL", sku, node, f"reserved+sold={r + s} exceeds initial={init}"))

    for sku, node, a, safety, init in _rows(conn, "SELECT sku_id, node_id, available, safety_stock, initial "
                                                  "FROM inventory WHERE available < LEAST(safety_stock, initial)"):
        v.append(Violation("BELOW_SAFETY_STOCK", sku, node, f"available={a} < safety={min(safety, init)}"))

    # Independent audit: every bucket must equal initial + the sum of its ledger movements.
    for sku, node, a, r, s, da, dr, ds in _rows(conn, """
        SELECT i.sku_id, i.node_id, i.available, i.reserved, i.sold,
               i.initial + COALESCE(m.da, 0), COALESCE(m.dr, 0), COALESCE(m.ds, 0)
          FROM inventory i
          LEFT JOIN (SELECT sku_id, node_id, sum(delta_available) da, sum(delta_reserved) dr, sum(delta_sold) ds
                       FROM stock_movements GROUP BY sku_id, node_id) m USING (sku_id, node_id)
         WHERE i.available <> i.initial + COALESCE(m.da, 0)
            OR i.reserved <> COALESCE(m.dr, 0) OR i.sold <> COALESCE(m.ds, 0)"""):
        v.append(Violation("LEDGER_MISMATCH", sku, node,
                           f"row=({a},{r},{s}) but ledger says ({da},{dr},{ds})"))

    # Every reserved unit must be explained by a live reservation line; no phantom or leaked holds.
    for sku, node, held, lines in _rows(conn, """
        SELECT i.sku_id, i.node_id, i.reserved, COALESCE(l.q, 0)
          FROM inventory i
          LEFT JOIN (SELECT rl.sku_id, rl.node_id, sum(rl.qty) q
                       FROM reservation_lines rl JOIN reservations r ON r.id = rl.reservation_id
                      WHERE r.status IN ('ACTIVE', 'CONFIRMED') GROUP BY rl.sku_id, rl.node_id) l
               USING (sku_id, node_id)
         WHERE i.reserved <> COALESCE(l.q, 0)"""):
        v.append(Violation("RESERVED_NOT_EXPLAINED", sku, node, f"reserved={held} but live reservation lines={lines}"))

    for sku, node, sold, lines in _rows(conn, """
        SELECT i.sku_id, i.node_id, i.sold, COALESCE(l.q, 0)
          FROM inventory i
          LEFT JOIN (SELECT rl.sku_id, rl.node_id, sum(rl.qty) q
                       FROM reservation_lines rl JOIN reservations r ON r.id = rl.reservation_id
                      WHERE r.status = 'CONSUMED' GROUP BY rl.sku_id, rl.node_id) l
               USING (sku_id, node_id)
         WHERE i.sold <> COALESCE(l.q, 0)"""):
        v.append(Violation("SOLD_NOT_EXPLAINED", sku, node, f"sold={sold} but consumed reservation lines={lines}"))

    # MONEY: a confirmed order must be paid; a declined/failed order must NEVER have been charged.
    for oid, status, pay in _rows(conn, """
        SELECT o.id, o.status, p.status FROM orders o LEFT JOIN payments p ON p.order_id = o.id
         WHERE (o.status = 'CONFIRMED' AND COALESCE(p.status, '') <> 'CHARGED')
            OR (o.status IN ('FAILED', 'PAYMENT_DECLINED') AND p.status = 'CHARGED')"""):
        v.append(Violation("ORDER_PAYMENT_MISMATCH", str(oid), "-", f"order={status} payment={pay}"))

    # STOCK <-> ORDER: an order is CONFIRMED exactly when its reservation was CONSUMED (stock sold).
    for oid, ostatus, rstatus in _rows(conn, """
        SELECT o.id, o.status, r.status FROM orders o JOIN reservations r ON r.id = o.reservation_id
         WHERE (o.status = 'CONFIRMED') <> (r.status = 'CONSUMED')"""):
        v.append(Violation("ORDER_STOCK_MISMATCH", str(oid), "-", f"order={ostatus} reservation={rstatus}"))

    # Shipments must cover exactly the reserved lines, and only from nodes that held the stock.
    for (oid,) in _rows(conn, """
        SELECT o.id FROM orders o WHERE o.status = 'CONFIRMED' AND
          (SELECT COALESCE(sum(sl.qty), 0) FROM shipment_lines sl JOIN shipments s ON s.id = sl.shipment_id
            WHERE s.order_id = o.id) <> (SELECT COALESCE(sum(rl.qty), 0) FROM reservation_lines rl
            WHERE rl.reservation_id = o.reservation_id)"""):
        v.append(Violation("SHIPMENT_QTY_MISMATCH", str(oid), "-", "shipped units differ from reserved units"))
    for oid, node in _rows(conn, """
        SELECT o.id, s.node_id FROM shipments s JOIN orders o ON o.id = s.order_id
         WHERE NOT EXISTS (SELECT 1 FROM reservation_lines rl
                            WHERE rl.reservation_id = o.reservation_id AND rl.node_id = s.node_id)"""):
        v.append(Violation("ALLOCATED_TO_NODE_WITHOUT_STOCK", str(oid), node, "shipment node held no reserved stock"))

    if expected is not None:
        seen = {}
        for sku, node, init, safety in _rows(conn, "SELECT sku_id, node_id, initial, safety_stock FROM inventory"):
            seen[(sku, node)] = (init, safety)
        for key, want in expected.items():
            got = seen.get(key)
            if got is None:
                v.append(Violation("MISSING_ROW", key[0], key[1], "in scenario but not in database"))
            elif got != tuple(want):
                v.append(Violation("INITIAL_MISMATCH", key[0], key[1], f"db={got} scenario={tuple(want)}"))

    if expect_no_reserved:
        for sku, node, r in _rows(conn, "SELECT sku_id, node_id, reserved FROM inventory WHERE reserved > 0"):
            v.append(Violation("LEAKED_RESERVATION", sku, node, f"reserved={r} but none should remain"))
        for sid, state in _rows(conn, "SELECT id, state FROM sagas WHERE state NOT IN "
                                      "('COMPLETED', 'PAYMENT_DECLINED', 'FAILED')"):
            v.append(Violation("UNFINISHED_SAGA", str(sid), "-", f"state={state} but all sagas should be settled"))
    return v


def main() -> int:
    from harness.generate_data import SCENARIO_PATH, Scenario

    ap = argparse.ArgumentParser()
    ap.add_argument("--expect-no-reserved", action="store_true")
    args = ap.parse_args()
    expected = Scenario.load(SCENARIO_PATH).expected() if SCENARIO_PATH.exists() else None
    violations = check(DB_URL, expected, args.expect_no_reserved)
    if violations:
        print(f"FAIL: {len(violations)} violation(s)")
        for x in violations[:25]:
            print("  ", x)
        return 1
    print("PASS: all invariants hold" + (" (checked against generator scenario)" if expected else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
