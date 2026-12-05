"""A realistic client: if the connection drops before an answer arrives, the outcome is UNKNOWN, so retry with the
SAME Idempotency-Key. The server's idempotency layer guarantees the retry returns the original result and never
creates a second reservation."""
import asyncio

import httpx

MAX_ATTEMPTS = 5


async def post_with_retry(client: httpx.AsyncClient, url: str, body: dict, key: str):
    """Returns (response_or_None, attempts, last_error_name_or_None)."""
    last = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return await client.post(url, json=body, headers={"Idempotency-Key": key}), attempt, last
        except httpx.TransportError as exc:  # ReadError, ConnectError, timeouts...
            last = type(exc).__name__
            await asyncio.sleep(0.05 * attempt)
    return None, MAX_ATTEMPTS, last


async def post_with_failover(client: httpx.AsyncClient, urls: list[str], path: str, body: dict, key: str, first: int = 0):
    """Like a client behind a load balancer: if a replica dies (connection error), retry on the NEXT replica with the
    SAME Idempotency-Key. Returns (response_or_None, attempts, last_error_name_or_None)."""
    last = None
    for attempt in range(MAX_FAILOVER_ATTEMPTS):
        base = urls[(first + attempt) % len(urls)]
        try:
            return await client.post(f"{base}{path}", json=body, headers={"Idempotency-Key": key}), attempt + 1, last
        except httpx.TransportError as exc:
            last = type(exc).__name__
            await asyncio.sleep(min(0.05 * (attempt + 1), 0.5))
    return None, MAX_FAILOVER_ATTEMPTS, last


MAX_FAILOVER_ATTEMPTS = 8
