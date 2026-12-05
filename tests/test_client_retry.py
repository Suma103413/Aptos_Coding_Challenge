"""The dangerous network case: the server DID the work, but the response was lost on the way back.
A retry with the same Idempotency-Key must return the original result and must not create a second hold."""
import os
import uuid

import httpx

from harness.client import post_with_retry

BASE = os.environ.get("API_URLS", "http://localhost:8001,http://localhost:8002").split(",")[0]


class LosesFirstResponse(httpx.AsyncBaseTransport):
    """Forwards every request to the real server, but for the FIRST attempt of each key it discards the
    response and raises ReadError, as if the connection dropped after the server finished."""

    def __init__(self):
        self.inner = httpx.AsyncHTTPTransport()
        self.seen = set()
        self.dropped = 0

    async def handle_async_request(self, request):
        response = await self.inner.handle_async_request(request)
        key = request.headers["idempotency-key"]
        if key not in self.seen:
            self.seen.add(key)
            self.dropped += 1
            await response.aclose()
            raise httpx.ReadError("simulated: response lost after the server committed")
        return response


async def test_lost_responses_are_recovered_by_idempotent_retry_without_double_holds(w):
    n = w.node("n")
    sku = w.stock("A", n, 10)
    transport = LosesFirstResponse()
    async with httpx.AsyncClient(transport=transport, timeout=30) as client:
        results = []
        for _ in range(10):
            body = {"cart_id": w.cart(), "lines": [{"sku_id": sku, "qty": 1}]}
            results.append(await post_with_retry(client, f"{BASE}/reservations", body, uuid.uuid4().hex))
    assert transport.dropped == 10                                   # every first attempt lost its response
    assert all(r.status_code == 201 for r, attempts, _ in results)
    assert all(attempts == 2 for _, attempts, _ in results)
    assert all(r.headers.get("idempotent-replayed") == "true" for r, _, _ in results)  # served from the stored answer
    assert w.row(sku, n) == (0, 10, 0)                               # 10 holds, NOT 20
    assert w.conn.execute("SELECT count(*) FROM reservations WHERE cart_id LIKE %s", (w.prefix + "%",)).fetchone()[0] == 10


async def test_failover_client_moves_to_the_other_replica_when_one_is_dead(w):
    """A dead replica (nothing listening) must not lose the request: the SAME key is retried on the next replica."""
    from harness.client import post_with_failover

    n = w.node("n")
    sku = w.stock("A", n, 5)
    dead, alive = "http://127.0.0.1:1", BASE
    body = {"cart_id": w.cart(), "lines": [{"sku_id": sku, "qty": 1}]}
    async with httpx.AsyncClient(timeout=10) as client:
        r, attempts, err = await post_with_failover(client, [dead, alive], "/reservations", body, uuid.uuid4().hex, first=0)
    assert r is not None and r.status_code == 201 and attempts == 2 and err is not None
    assert w.row(sku, n) == (4, 1, 0)
