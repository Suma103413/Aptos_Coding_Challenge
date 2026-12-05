import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException

from app.api import checkout, reservations
from app.config import settings
from app.db import pool
from app.domain import payment
from app.migrate import run_migrations
from app.workers.recovery import recovery_loop
from app.workers.sweeper import sweeper_loop

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await pool.open(wait=True, timeout=30)
    await run_migrations(pool)
    workers = [asyncio.create_task(sweeper_loop(pool, settings.sweep_interval_seconds)),
               asyncio.create_task(recovery_loop(pool))]
    yield
    for w in workers:
        w.cancel()
    for w in workers:
        with contextlib.suppress(asyncio.CancelledError):
            await w
    await payment.close()
    await pool.close()


app = FastAPI(title="Inventory engine", lifespan=lifespan)
app.include_router(reservations.router)
app.include_router(checkout.router)


@app.get("/health")
async def health():
    """Liveness: the process is up. Does not touch the database."""
    return {"status": "ok", "replica": settings.replica_id}


@app.get("/ready")
async def ready():
    """Readiness: the process can reach Postgres."""
    try:
        async with pool.connection() as conn:
            row = await (await conn.execute("SELECT 1")).fetchone()
    except Exception as exc:  # noqa: BLE001 - report any DB failure as not ready
        raise HTTPException(status_code=503, detail=f"db unavailable: {exc}")
    return {"status": "ready", "replica": settings.replica_id, "db": row[0] == 1}
