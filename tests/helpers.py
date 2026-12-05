"""Shared test helpers."""
import asyncio
import os

from psycopg_pool import AsyncConnectionPool

DB_URL = os.environ.get("DATABASE_URL", "postgresql://app:app@localhost:55432/inventory")


def run_with_pool(schema, body):
    """Run `await body(pool)` on a SELECTOR event loop. psycopg's async mode cannot run on Windows' default
    Proactor loop, so tests that open an async pool must NOT use pytest-asyncio's loop.
    schema=None uses the real (public) tables; otherwise a scratch schema."""
    async def main():
        kwargs = {"options": f"-c search_path={schema},public"} if schema else {}
        pool = AsyncConnectionPool(DB_URL, kwargs=kwargs, min_size=2, max_size=25, open=False)
        await pool.open(wait=True, timeout=15)
        try:
            return await body(pool)
        finally:
            await pool.close()

    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        return runner.run(main())
