"""All stock movements live here. Every function takes an OPEN transaction (conn) and never commits;
the caller owns the transaction so that stock changes and reservation rows commit or roll back together.

LOCK ORDER RULE: rows are always touched sorted by (sku_id, node_id). Two carts that need the same
rows in opposite order therefore queue instead of deadlocking.
"""
from app.domain.allocator import PlanLine

HOLD_SQL = """
UPDATE inventory
   SET available = available - %(q)s, reserved = reserved + %(q)s
 WHERE sku_id = %(sku)s AND node_id = %(node)s
   AND available - safety_stock >= %(q)s
"""

RELEASE_SQL = """
UPDATE inventory
   SET available = available + %(q)s, reserved = reserved - %(q)s
 WHERE sku_id = %(sku)s AND node_id = %(node)s
"""

LEDGER_SQL = """
INSERT INTO stock_movements (sku_id, node_id, delta_available, delta_reserved, delta_sold, reason, ref_id)
VALUES (%s, %s, %s, %s, 0, %s, %s)
"""


async def hold_rows(conn, reservation_id, plan: list[PlanLine]) -> bool:
    """Move stock available -> reserved, ATOMICALLY CHECKING stock in the same statement.

    The WHERE clause is the whole anti-oversell mechanism: Postgres locks the row, and if another
    transaction changed it while we waited, re-evaluates the condition on the new value. So of two
    racers for the last unit, exactly one UPDATE matches a row; the other matches 0 rows.
    Returns False if any row could not be held; the caller must then roll back the transaction.
    """
    for line in sorted(plan, key=lambda l: (l.sku_id, l.node_id)):
        cur = await conn.execute(HOLD_SQL, {"q": line.qty, "sku": line.sku_id, "node": line.node_id})
        if cur.rowcount != 1:
            return False
        await conn.execute(
            LEDGER_SQL,
            (line.sku_id, line.node_id, -line.qty, line.qty, "RESERVE", str(reservation_id)),
        )
    return True


async def release_rows(conn, reservation_id, lines, reason: str) -> None:
    """Move stock reserved -> available (expiry, decline, cancel). `lines` = (sku, node, qty) tuples."""
    for sku, node, qty in sorted(lines):
        await conn.execute(RELEASE_SQL, {"q": qty, "sku": sku, "node": node})
        await conn.execute(LEDGER_SQL, (sku, node, qty, -qty, reason, str(reservation_id)))


SELL_SQL = """
UPDATE inventory
   SET reserved = reserved - %(q)s, sold = sold + %(q)s
 WHERE sku_id = %(sku)s AND node_id = %(node)s
"""

LEDGER_SELL_SQL = """
INSERT INTO stock_movements (sku_id, node_id, delta_available, delta_reserved, delta_sold, reason, ref_id)
VALUES (%s, %s, 0, %s, %s, 'SELL', %s)
"""


async def sell_rows(conn, reservation_id, lines) -> None:
    """Move stock reserved -> sold (payment succeeded). `lines` = (sku, node, qty). Sorted lock order again.
    The CHECK constraints guarantee we can never sell more than was reserved."""
    for sku, node, qty in sorted(lines):
        await conn.execute(SELL_SQL, {"q": qty, "sku": sku, "node": node})
        await conn.execute(LEDGER_SELL_SQL, (sku, node, -qty, qty, str(reservation_id)))
