"""Saga recovery. Runs on EVERY replica. Answers: "who resumes a saga after kill -9?"
Whichever replica's loop first sees an unfinished saga whose lease has expired. The lease is claimed with an atomic
UPDATE, so two replicas never run the same saga at once. It also drives PAYMENT_UNKNOWN reconciliation: after each
unresolved attempt the saga's lease is pushed out by the reconcile interval, which acts as the retry schedule."""
import asyncio
import logging
import uuid

from app.config import settings
from app.domain import saga

log = logging.getLogger("recovery")

FIND_SQL = f"""
SELECT id FROM sagas
 WHERE state NOT IN {saga.TERMINAL_SQL} AND (lease_until IS NULL OR lease_until < now())
 ORDER BY lease_until NULLS FIRST LIMIT 20
"""


async def recover_once(pool, runner: str) -> int:
    async with pool.connection() as conn:
        ids = [r[0] for r in await (await conn.execute(FIND_SQL)).fetchall()]
    for saga_id in ids:
        try:
            await saga.run_saga(pool, saga_id, runner)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("saga %s failed; will retry", saga_id)
    return len(ids)


async def recovery_loop(pool) -> None:
    runner = f"{settings.replica_id}:recovery:{uuid.uuid4().hex[:6]}"
    while True:
        try:
            await recover_once(pool, runner)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("recovery pass failed")
        await asyncio.sleep(settings.recovery_interval_seconds)
