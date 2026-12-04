"""Postgres connection pool + a small retry helper. Every replica has its own pool;
Postgres is the only shared state."""
import asyncio
import random

from psycopg import errors
from psycopg_pool import AsyncConnectionPool

from app.config import settings

pool = AsyncConnectionPool(
    conninfo=settings.database_url,
    min_size=2,
    max_size=20,
    open=False,  # opened explicitly at app startup (see main.py lifespan)
)


async def retry_on_deadlock(fn, attempts: int = 5):
    """Run `fn` (an async callable that opens its own transaction). If Postgres picks it as a
    deadlock victim, the whole transaction was rolled back, so it is safe to simply run it again.
    We lock rows in a fixed order so this should be rare; this is the safety net."""
    for i in range(attempts):
        try:
            return await fn()
        except (errors.DeadlockDetected, errors.SerializationFailure):
            if i == attempts - 1:
                raise
            await asyncio.sleep(random.uniform(0.005, 0.03) * (i + 1))
