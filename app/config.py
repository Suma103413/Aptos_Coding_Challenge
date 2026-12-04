"""All tunables come from environment variables, so both replicas are configured identically."""
import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_url: str
    replica_id: str
    reservation_ttl_seconds: int
    sweep_interval_seconds: float
    idempotency_lease_seconds: float
    idempotency_wait_seconds: float


def load_settings() -> Settings:
    return Settings(
        database_url=os.environ.get(
            "DATABASE_URL", "postgresql://app:app@localhost:5432/inventory"
        ),
        replica_id=os.environ.get("REPLICA_ID", "local"),
        reservation_ttl_seconds=int(os.environ.get("RESERVATION_TTL_SECONDS", "300")),
        sweep_interval_seconds=float(os.environ.get("SWEEP_INTERVAL_SECONDS", "1.0")),
        idempotency_lease_seconds=float(os.environ.get("IDEMPOTENCY_LEASE_SECONDS", "15")),
        idempotency_wait_seconds=float(os.environ.get("IDEMPOTENCY_WAIT_SECONDS", "30")),
    )


settings = load_settings()
