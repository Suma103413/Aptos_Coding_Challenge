"""Background expiry: returns overdue holds to stock with NO API call. Runs on every replica."""
import asyncio
import logging

from app.domain.reservations import expire_one

log = logging.getLogger("sweeper")


async def sweeper_loop(pool, interval_seconds: float) -> None:
    while True:
        try:
            while await expire_one(pool):  # drain everything overdue, then sleep
                pass
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a failed sweep must never kill the loop
            log.exception("sweep failed; will retry")
        await asyncio.sleep(interval_seconds)
