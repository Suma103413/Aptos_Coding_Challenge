"""All tunables come from environment variables, so both replicas are configured identically."""
import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_url: str
    replica_id: str
    reservation_ttl_seconds: int


def load_settings() -> Settings:
    return Settings(
        database_url=os.environ.get(
            "DATABASE_URL", "postgresql://app:app@localhost:5432/inventory"
        ),
        replica_id=os.environ.get("REPLICA_ID", "local"),
        reservation_ttl_seconds=int(os.environ.get("RESERVATION_TTL_SECONDS", "300")),
    )


settings = load_settings()
