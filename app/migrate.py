"""Tiny migration runner: applies migrations/*.sql in filename order, exactly once each.

Both replicas boot at the same time. A transaction-level advisory lock makes the second one wait
until the first has finished, then it sees the migration as already applied and skips it.
"""
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
MIGRATION_LOCK_ID = 727001  # arbitrary constant shared by all replicas


async def run_migrations(pool) -> list[str]:
    applied_now: list[str] = []
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        async with pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK_ID,))
                await conn.execute(
                    "CREATE TABLE IF NOT EXISTS schema_migrations ("
                    "version TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
                )
                row = await (
                    await conn.execute(
                        "SELECT 1 FROM schema_migrations WHERE version = %s", (path.name,)
                    )
                ).fetchone()
                if row:
                    continue
                await conn.execute(path.read_text(encoding="utf-8"))
                await conn.execute(
                    "INSERT INTO schema_migrations (version) VALUES (%s)", (path.name,)
                )
                applied_now.append(path.name)
    return applied_now
