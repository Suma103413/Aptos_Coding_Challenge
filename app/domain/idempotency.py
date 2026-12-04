"""Crash-safe idempotency keys.

A key is in one of two states: IN_PROGRESS (someone owns it, with a time-limited lease) or DONE (the stored
response is returned to every later caller). Rules:

  claim     INSERT ... ON CONFLICT DO NOTHING. Exactly one caller wins the insert.
  replay    Same key + same request + DONE      -> return the stored status code and body.
  wait      Same key + IN_PROGRESS + lease valid -> poll until DONE (bounded), then return it.
  takeover  Same key + IN_PROGRESS + lease expired (owner crashed) -> one caller wins an atomic UPDATE
            that changes `owner` and becomes the new owner.
  reuse     Same key + DIFFERENT request        -> KeyReused (HTTP 422). A key identifies ONE request.
  fencing   The final write (`complete`) is `WHERE owner = me`. It runs in the SAME transaction as the
            business side effects. If someone took over meanwhile it matches 0 rows, raises LostOwnership,
            and the whole transaction (including held stock) rolls back. A slow "zombie" can never commit.
"""
import asyncio
import hashlib
import json
import time
import uuid
from dataclasses import dataclass

from psycopg.types.json import Jsonb

from app.config import settings

POLL_SECONDS = 0.05
MAX_OWNERSHIP_LOSSES = 3


class KeyReused(Exception):
    """Same Idempotency-Key sent with a different request."""


class StillInProgress(Exception):
    """Another request owns this key and did not finish within the wait limit."""


class LostOwnership(Exception):
    """Our lease was taken over; our transaction must not commit."""


@dataclass(frozen=True)
class Claim:
    owner: str


@dataclass(frozen=True)
class Replay:
    code: int
    body: dict


def fingerprint(endpoint: str, body: dict) -> str:
    canonical = json.dumps({"endpoint": endpoint, "body": body}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


CLAIM_SQL = """
INSERT INTO idempotency_keys (key, endpoint, request_hash, status, owner, lease_until)
VALUES (%s, %s, %s, 'IN_PROGRESS', %s, now() + make_interval(secs => %s::float8))
ON CONFLICT (key) DO NOTHING RETURNING key
"""

READ_SQL = """
SELECT endpoint, request_hash, status, response_code, response_body, lease_until <= now()
  FROM idempotency_keys WHERE key = %s
"""

TAKEOVER_SQL = """
UPDATE idempotency_keys
   SET owner = %s, lease_until = now() + make_interval(secs => %s::float8)
 WHERE key = %s AND status = 'IN_PROGRESS' AND lease_until <= now()
RETURNING key
"""


async def begin(pool, key: str, endpoint: str, request_hash: str) -> Claim | Replay:
    """Decide what this request is: the owner (Claim) or a duplicate (Replay). May wait."""
    owner = uuid.uuid4().hex
    deadline = time.monotonic() + settings.idempotency_wait_seconds
    lease = settings.idempotency_lease_seconds
    while True:
        async with pool.connection() as conn:
            async with conn.transaction():
                won = await (await conn.execute(CLAIM_SQL, (key, endpoint, request_hash, owner, lease))).fetchone()
                if won:
                    return Claim(owner)
                row = await (await conn.execute(READ_SQL, (key,))).fetchone()
                if row is not None:
                    ep, h, status, code, body, expired = row
                    if ep != endpoint or h != request_hash:
                        raise KeyReused(key)
                    if status == "DONE":
                        return Replay(code, body)
                    if expired:  # owner crashed or stalled: try to take over (only one caller can win)
                        took = await (await conn.execute(TAKEOVER_SQL, (owner, lease, key))).fetchone()
                        if took:
                            return Claim(owner)
        if time.monotonic() > deadline:
            raise StillInProgress(key)
        await asyncio.sleep(POLL_SECONDS)


async def complete(conn, key: str, owner: str, code: int, body: dict) -> None:
    """Store the final response. Call this INSIDE the transaction that commits the side effects."""
    cur = await conn.execute(
        "UPDATE idempotency_keys SET status = 'DONE', response_code = %s, response_body = %s "
        "WHERE key = %s AND owner = %s AND status = 'IN_PROGRESS'",
        (code, Jsonb(body), key, owner),
    )
    if cur.rowcount != 1:
        raise LostOwnership(key)


async def _complete_standalone(pool, key, owner, code, body) -> None:
    async with pool.connection() as conn:
        async with conn.transaction():
            await complete(conn, key, owner, code, body)


async def _abandon(pool, key, owner) -> None:
    """Our attempt failed unexpectedly and committed nothing: free the key so a retry can run."""
    async with pool.connection() as conn:
        await conn.execute(
            "DELETE FROM idempotency_keys WHERE key = %s AND owner = %s AND status = 'IN_PROGRESS'", (key, owner)
        )


async def run(pool, key: str, endpoint: str, request_hash: str, work) -> tuple[int, dict, bool]:
    """Run `work(owner)` at most once per key. Returns (status_code, body, replayed).

    `work` returns (code, body, completed_in_txn). If it already called `complete()` inside its own
    transaction, completed_in_txn is True; otherwise (no side effects, e.g. a 409) we store the result here.
    """
    for _ in range(MAX_OWNERSHIP_LOSSES):
        decision = await begin(pool, key, endpoint, request_hash)
        if isinstance(decision, Replay):
            return decision.code, decision.body, True
        try:
            code, body, completed = await work(decision.owner)
            if not completed:
                await _complete_standalone(pool, key, decision.owner, code, body)
            return code, body, False
        except LostOwnership:
            continue  # someone took over; loop to wait for / replay THEIR result
        except BaseException:
            await _abandon(pool, key, decision.owner)
            raise
    raise StillInProgress(key)
