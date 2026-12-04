"""Postgres connection pool. Every replica has its own pool; Postgres is the only shared state."""
from psycopg_pool import AsyncConnectionPool

from app.config import settings

pool = AsyncConnectionPool(
    conninfo=settings.database_url,
    min_size=2,
    max_size=20,
    open=False,  # opened explicitly at app startup (see main.py lifespan)
)
