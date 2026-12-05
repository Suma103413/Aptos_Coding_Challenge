"""Client for the payment provider. Every call carries the order's deterministic payment_key, so repeating a call
can never charge twice. Anything that is not a clear answer (timeout, connection error, 5xx) is UNKNOWN, never
'failed': the card may or may not have been charged."""
import httpx

from app.config import settings

_client: httpx.AsyncClient | None = None


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(base_url=settings.payment_url, timeout=settings.payment_timeout_seconds)
    return _client


async def close() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


async def charge(payment_key: str, amount_minor: int) -> str:
    """'CHARGED' | 'DECLINED' | 'UNKNOWN'"""
    try:
        r = await _http().post("/charge", json={"payment_key": payment_key, "amount_minor": amount_minor})
    except httpx.HTTPError:
        return "UNKNOWN"
    if r.status_code == 200 and r.json().get("status") in ("CHARGED", "DECLINED"):
        return r.json()["status"]
    return "UNKNOWN"  # includes 409 PROCESSING and 5xx


async def status(payment_key: str) -> str:
    """'CHARGED' | 'DECLINED' | 'NOT_CHARGED' | 'NOT_FOUND' | 'PROCESSING' | 'UNREACHABLE'"""
    try:
        r = await _http().get(f"/payments/{payment_key}")
    except httpx.HTTPError:
        return "UNREACHABLE"
    return r.json().get("status", "UNREACHABLE") if r.status_code == 200 else "UNREACHABLE"


async def void(payment_key: str) -> str:
    """Cancel the payment at the provider and block any late-arriving charge for this key.
    'VOIDED' (safe: definitely not charged) | 'CHARGED' (too late, it was charged) | 'UNREACHABLE'"""
    try:
        r = await _http().post(f"/payments/{payment_key}/void")
    except httpx.HTTPError:
        return "UNREACHABLE"
    return r.json().get("status", "UNREACHABLE") if r.status_code == 200 else "UNREACHABLE"
