"""Fire many concurrent POST /checkout (reserve + pay + allocate in one idempotent call) at BOTH replicas against the
mock payment provider (15% decline, 5% timeout/unknown), check invariants LIVE, wait for every saga to settle, then
check the final state: invariants hold AND no stock is still held AND no saga is unfinished.

    python -m harness.load_checkout --n 5000 --concurrency 100
"""
import argparse
import asyncio
import json
import os
import sys
import time
from collections import Counter

import httpx
import psycopg

from harness import invariants
from harness.client import post_with_retry
from harness.generate_data import SCENARIO_PATH, Scenario, make_carts

DB_URL = os.environ.get("DATABASE_URL", "postgresql://app:app@localhost:5432/inventory")
MOCK = os.environ.get("MOCK_URL", "http://localhost:9000")
RESPONSES_PATH = SCENARIO_PATH.parent / "responses_checkout.json"


def pct(vals, p):
    return vals[min(len(vals) - 1, int(len(vals) * p))] if vals else 0.0


def unfinished_sagas() -> int:
    with psycopg.connect(DB_URL) as c:
        return c.execute("SELECT count(*) FROM sagas WHERE state NOT IN ('COMPLETED','PAYMENT_DECLINED','FAILED')").fetchone()[0]


async def run(args) -> int:
    scenario = Scenario.load(SCENARIO_PATH)
    expected = scenario.expected()
    carts = make_carts(scenario, args.n, args.seed)
    urls = args.urls.split(",")
    sem = asyncio.Semaphore(args.concurrency)
    codes: Counter = Counter()
    latencies, recorded, retried, live_violations = [], [], [], []
    live_checks = 0
    stop = asyncio.Event()

    async def live_checker():
        nonlocal live_checks
        while not stop.is_set():
            live_violations.extend(await asyncio.to_thread(invariants.check, DB_URL, expected))
            live_checks += 1
            try:
                await asyncio.wait_for(stop.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass

    async with httpx.AsyncClient(timeout=120, limits=httpx.Limits(max_connections=args.concurrency)) as client:
        async def one(i, body):
            async with sem:
                t0 = time.perf_counter()
                key = f"co-{args.seed}-{i}"
                r, attempts, err = await post_with_retry(client, f"{urls[i % len(urls)]}/checkout", body, key)
                if attempts > 1:
                    retried.append(key)
                if r is None:
                    code = f"EXC:{err}"
                else:
                    code = r.status_code
                    recorded.append({"key": key, "path": "/checkout", "request": body, "code": code, "response": r.json()})
                latencies.append((time.perf_counter() - t0) * 1000)
                codes[code] += 1

        checker = asyncio.create_task(live_checker())
        started = time.perf_counter()
        await asyncio.gather(*[one(i, b) for i, b in enumerate(carts)])
        elapsed = time.perf_counter() - started
        stop.set()
        await checker

    RESPONSES_PATH.write_text(json.dumps(recorded))
    settle_start = time.time()
    while unfinished_sagas() and time.time() - settle_start < args.settle_timeout:
        await asyncio.sleep(1)
    settle_s = time.time() - settle_start
    final = invariants.check(DB_URL, expected, expect_no_reserved=True)
    with psycopg.connect(DB_URL) as c:
        orders = dict(c.execute("SELECT status, count(*) FROM orders GROUP BY status").fetchall())
    lat = sorted(latencies)
    print(f"requests={args.n} concurrency={args.concurrency} elapsed={elapsed:.1f}s throughput={args.n / elapsed:.0f} req/s")
    print(f"status codes: {dict(codes)}   (201 confirmed, 402 declined/failed, 202 payment unknown, 409 out of stock)")
    print(f"latency ms: p50={pct(lat, .5):.0f} p95={pct(lat, .95):.0f} p99={pct(lat, .99):.0f}")
    print(f"orders by final status: {orders}   (sagas settled {settle_s:.0f}s after the last request)")
    print(f"idempotent retries after dropped connections: {len(retried)}; live invariant checks: {live_checks}, "
          f"violations seen live: {len(live_violations)}")
    bad = {c: n for c, n in codes.items() if c not in (201, 202, 402, 409)}
    if final or live_violations or bad:
        print("FAIL")
        for x in (live_violations + final)[:25]:
            print("  ", x)
        if bad:
            print("  unexpected responses:", bad)
        return 1
    print("PASS: invariants held live; at the end all sagas settled, no stock held, money and orders consistent")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=5000)
    ap.add_argument("--concurrency", type=int, default=100)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--settle-timeout", type=int, default=180)
    ap.add_argument("--urls", default="http://localhost:8001,http://localhost:8002")
    sys.exit(asyncio.run(run(ap.parse_args())))


if __name__ == "__main__":
    main()
