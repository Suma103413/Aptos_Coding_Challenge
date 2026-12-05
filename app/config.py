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
    payment_url: str
    payment_timeout_seconds: float
    unit_price_minor: int
    saga_lease_seconds: float
    recovery_interval_seconds: float
    reconcile_interval_seconds: float
    payment_unknown_deadline_seconds: float


def load_settings() -> Settings:
    return Settings(
        database_url=os.environ.get(
            "DATABASE_URL", "postgresql://app:app@localhost:55432/inventory"
        ),
        replica_id=os.environ.get("REPLICA_ID", "local"),
        reservation_ttl_seconds=int(os.environ.get("RESERVATION_TTL_SECONDS", "300")),
        sweep_interval_seconds=float(os.environ.get("SWEEP_INTERVAL_SECONDS", "1.0")),
        idempotency_lease_seconds=float(os.environ.get("IDEMPOTENCY_LEASE_SECONDS", "15")),
        idempotency_wait_seconds=float(os.environ.get("IDEMPOTENCY_WAIT_SECONDS", "30")),
        payment_url=os.environ.get("PAYMENT_URL", "http://localhost:9000"),
        payment_timeout_seconds=float(os.environ.get("PAYMENT_TIMEOUT_SECONDS", "3")),
        unit_price_minor=int(os.environ.get("UNIT_PRICE_MINOR", "1999")),  # assumption: flat price, no catalog
        saga_lease_seconds=float(os.environ.get("SAGA_LEASE_SECONDS", "15")),
        recovery_interval_seconds=float(os.environ.get("RECOVERY_INTERVAL_SECONDS", "1")),
        reconcile_interval_seconds=float(os.environ.get("RECONCILE_INTERVAL_SECONDS", "2")),
        payment_unknown_deadline_seconds=float(os.environ.get("PAYMENT_UNKNOWN_DEADLINE_SECONDS", "600")),
    )


settings = load_settings()
