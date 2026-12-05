"""Mock payment provider (lives in harness/, per the assignment rules).

Default behaviour (seeded): 15% decline, 5% 'timeout with unknown result', 80% approve.
A timeout hides the truth: the response is delayed past the client's timeout, and the real outcome (charged or
not, 50/50) only becomes visible through GET /payments/{key} after MOCK_SETTLE_SECONDS.

Real-provider properties it models: charges are idempotent per payment_key; a void blocks late charges.
Tests can script outcomes: POST /admin/script {"behaviors": ["approve","decline","timeout_charged","timeout_not_charged"]}
"""
import asyncio
import os
import random
import time

from fastapi import FastAPI
from fastapi.responses import JSONResponse

app = FastAPI(title="mock payment provider")
RNG = random.Random(int(os.environ.get("MOCK_SEED", "1")))
DECLINE_RATE = float(os.environ.get("MOCK_DECLINE_RATE", "0.15"))
TIMEOUT_RATE = float(os.environ.get("MOCK_TIMEOUT_RATE", "0.05"))
TIMEOUT_SLEEP = float(os.environ.get("MOCK_TIMEOUT_SLEEP", "6"))
SETTLE_SECONDS = float(os.environ.get("MOCK_SETTLE_SECONDS", "2"))

payments: dict[str, dict] = {}   # key -> {"truth": CHARGED|DECLINED|NOT_CHARGED, "settle_at": epoch}
voided: set[str] = set()
script: list[str] = []
stats = {"approve": 0, "decline": 0, "timeout_charged": 0, "timeout_not_charged": 0, "repeat_charge_calls": 0}


def next_behavior() -> str:
    if script:
        return script.pop(0)
    r = RNG.random()
    if r < DECLINE_RATE:
        return "decline"
    if r < DECLINE_RATE + TIMEOUT_RATE:
        return "timeout_charged" if RNG.random() < 0.5 else "timeout_not_charged"
    return "approve"


@app.post("/charge")
async def charge(body: dict):
    key = body["payment_key"]
    if key in voided:
        return {"status": "DECLINED"}
    existing = payments.get(key)
    if existing:  # idempotent: the same key never creates a second charge
        stats["repeat_charge_calls"] += 1
        if existing["settle_at"] > time.time():
            return JSONResponse(status_code=409, content={"status": "PROCESSING"})
        return {"status": "CHARGED" if existing["truth"] == "CHARGED" else "DECLINED"}
    behavior = next_behavior()
    stats[behavior] += 1
    if behavior == "approve":
        payments[key] = {"truth": "CHARGED", "settle_at": 0}
        return {"status": "CHARGED"}
    if behavior == "decline":
        payments[key] = {"truth": "DECLINED", "settle_at": 0}
        return {"status": "DECLINED"}
    truth = "CHARGED" if behavior == "timeout_charged" else "NOT_CHARGED"
    payments[key] = {"truth": truth, "settle_at": time.time() + SETTLE_SECONDS}
    await asyncio.sleep(TIMEOUT_SLEEP)  # longer than the client's timeout: the caller never learns the result
    return {"status": "CHARGED" if truth == "CHARGED" else "DECLINED"}


@app.get("/payments/{key}")
async def payment_status(key: str):
    if key in voided:
        return {"status": "NOT_CHARGED"}
    p = payments.get(key)
    if p is None:
        return {"status": "NOT_FOUND"}
    if p["settle_at"] > time.time():
        return {"status": "PROCESSING"}
    return {"status": p["truth"]}


@app.post("/payments/{key}/void")
async def void(key: str):
    p = payments.get(key)
    if p is not None and p["truth"] == "CHARGED":
        return {"status": "CHARGED"}  # too late to void
    voided.add(key)                    # any charge arriving later for this key is refused
    return {"status": "VOIDED"}


@app.post("/admin/script")
async def set_script(body: dict):
    script[:] = body.get("behaviors", [])
    return {"queued": len(script)}


@app.post("/admin/config")
async def config(body: dict):
    global SETTLE_SECONDS, TIMEOUT_SLEEP
    SETTLE_SECONDS = float(body.get("settle_seconds", SETTLE_SECONDS))
    TIMEOUT_SLEEP = float(body.get("timeout_sleep", TIMEOUT_SLEEP))
    return {"settle_seconds": SETTLE_SECONDS, "timeout_sleep": TIMEOUT_SLEEP}


@app.post("/admin/reset")
async def reset():
    payments.clear(); voided.clear(); script.clear()
    for k in stats:
        stats[k] = 0
    return {"ok": True}


@app.get("/admin/stats")
async def get_stats():
    return {**stats, "known_payments": len(payments), "queued_script": len(script)}


@app.get("/health")
async def health():
    return {"status": "ok"}
