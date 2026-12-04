"""Fire many concurrent POST /reservations at BOTH replicas, check invariants WHILE it runs and after.
(Step 11 adds the full checkout flow; this is the reservation-only load.)

    python -m harness.load_reserve --n 5000 --concurrency 200
"""
import argparse
import asyncio
import os
import sys
import time
from collections import Counter

import httpx

from harness import invariants
from harness.generate_data import SCENARIO_PATH, Scenario, make_carts

DB_URL = os.environ.get("DATABASE_URL", "postgresql://app:app@localhost:5432/inventory")


def pct(sorted_vals, p):
    return sorted_vals[min(len(sorted_vals) - 1, int(len(sorted_vals) * p))] if sorted_vals else 0.0


async def run(args) -> int:
    scenario = Scenario.load(SCENARIO_PATH)
    expected = scenario.expected()
    carts = make_carts(scenario, args.n, args.seed)
    urls = args.urls.split(",")
    sem = asyncio.Semaphore(args.concurrency)
    codes: Counter = Counter()
    latencies: list[float] = []
    live_violations: list = []
    live_checks = 0
    stop = asyncio.Event()

    async def live_checker():
        nonlocal live_checks
        while not stop.is_set():
            found = await asyncio.to_thread(invariants.check, DB_URL, expected)
            live_checks += 1
            live_violations.extend(found)
            try:
                await asyncio.wait_for(stop.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass

    async with httpx.AsyncClient(timeout=120, limits=httpx.Limits(max_connections=args.concurrency)) as client:
        async def one(i, body):
            async with sem:
                t0 = time.perf_counter()
                try:
                    r = await client.post(f"{urls[i % len(urls)]}/reservations", json=body,
                                          headers={"Idempotency-Key": f"load-{args.seed}-{i}"})
                    code = r.status_code
                except Exception as exc:  # noqa: BLE001
                    code = f"EXC:{type(exc).__name__}"
                latencies.append((time.perf_counter() - t0) * 1000)
                codes[code] += 1

        checker = asyncio.create_task(live_checker())
        started = time.perf_counter()
        await asyncio.gather(*[one(i, b) for i, b in enumerate(carts)])
        elapsed = time.perf_counter() - started
        stop.set()
        await checker

    final = invariants.check(DB_URL, expected)
    lat = sorted(latencies)
    print(f"requests={args.n} concurrency={args.concurrency} elapsed={elapsed:.1f}s "
          f"throughput={args.n / elapsed:.0f} req/s")
    print(f"status codes: {dict(codes)}")
    print(f"latency ms: p50={pct(lat, .5):.0f} p95={pct(lat, .95):.0f} p99={pct(lat, .99):.0f}")
    print(f"live invariant checks during load: {live_checks}, violations seen: {len(live_violations)}")
    bad_codes = {c: n for c, n in codes.items() if c not in (201, 409)}
    if final or live_violations or bad_codes:
        print("FAIL")
        for x in (live_violations + final)[:25]:
            print("  ", x)
        if bad_codes:
            print("  unexpected responses:", bad_codes)
        return 1
    print("PASS: invariants held live and at the end; only 201/409 responses")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=5000)
    ap.add_argument("--concurrency", type=int, default=200)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--urls", default="http://localhost:8001,http://localhost:8002")
    sys.exit(asyncio.run(run(ap.parse_args())))


if __name__ == "__main__":
    main()
