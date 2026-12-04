from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException

from app.config import settings
from app.db import pool
from app.migrate import run_migrations


@asynccontextmanager
async def lifespan(app: FastAPI):
    await pool.open(wait=True, timeout=30)
    await run_migrations(pool)
    yield
    await pool.close()


app = FastAPI(title="Inventory engine", lifespan=lifespan)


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
