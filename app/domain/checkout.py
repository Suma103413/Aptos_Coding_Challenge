"""POST /checkout: confirm reservation -> charge -> allocate -> confirm order, run under an idempotency key.

Two request forms (both end in the same saga):
  {"reservation_id": ...}                      check out an existing 5-minute hold
  {"cart_id": ..., "lines": [...], customer}   reserve AND check out in one call (the hold, the order and the saga
                                               are created in ONE transaction)
RESUME, DON'T REPEAT: if the key already has an order (an earlier owner crashed after creating it), we find it by
key and continue its saga instead of creating a second order.
"""
import asyncio
import time
import uuid

from app.domain import saga
from app.domain.reservations import OutOfStock, create_reservation

WAIT_FOR_OTHER_RUNNER_SECONDS = 20


def response_for(order: dict) -> tuple[int, dict]:
    body = {k: order[k] for k in ("order_id", "status")}
    status = order["status"]
    if status == "CONFIRMED":
        body["shipments"] = order["shipments"]
        return 201, body
    if status == "PAYMENT_UNKNOWN":
        return 202, body                      # accepted; resolves later, see GET /orders/{id}
    if status in ("PAYMENT_DECLINED", "FAILED"):
        body["reason"] = order["failure_reason"]
        return 402, body
    return 202, body                          # still PROCESSING


async def checkout_work(pool, idem_key: str, req, runner: str):
    """Returns (status_code, body, completed_in_txn=False)."""
    found = await saga.find_by_key(pool, idem_key)
    if found is None:
        try:
            if req.reservation_id is not None:
                found = await saga.start_for_reservation(pool, req.reservation_id, idem_key, runner)
            else:
                box = {}

                async def create_order_in_same_txn(conn, result):
                    box["ids"] = await saga.confirm_and_create_order(
                        conn, uuid.UUID(result["reservation_id"]), idem_key, runner)

                demand: dict[str, int] = {}
                for line in req.lines:
                    demand[line.sku_id] = demand.get(line.sku_id, 0) + line.qty
                from app.config import settings
                await create_reservation(
                    pool, req.cart_id, demand,
                    req.customer.lat if req.customer else None, req.customer.lng if req.customer else None,
                    settings.reservation_ttl_seconds, in_txn=create_order_in_same_txn)
                found = box["ids"]
        except OutOfStock as exc:
            return 409, {"error": "OUT_OF_STOCK", "skus": exc.skus}, False
        except saga.ReservationNotActive:
            return 409, {"error": "RESERVATION_NOT_ACTIVE"}, False
    order_id, saga_id = found
    ran = await saga.run_saga(pool, saga_id, runner)
    if not ran:  # another runner (e.g. the recovery worker) holds the lease: wait for it to settle
        deadline = time.monotonic() + WAIT_FOR_OTHER_RUNNER_SECONDS
        while time.monotonic() < deadline:
            order = await saga.describe_order(pool, order_id)
            if order["status"] != "PROCESSING":
                break
            await asyncio.sleep(0.1)
    order = await saga.describe_order(pool, order_id)
    code, body = response_for(order)
    return code, body, False
