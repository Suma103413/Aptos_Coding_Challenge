"""Concurrent checkout load against BOTH replicas + mock payment provider (15% decline, 5% unknown), with optional
CHAOS: kill -9 a replica in the middle of the run.

    python -m harness.load_checkout --n 5000 --concurrency 100
    python -m harness.load_checkout --n 5000 --concurrency 100 --abandon-rate 0.1 --kill-after 15 --kill-service api1

What it proves (exit code 0 only if ALL hold):
  * invariants hold LIVE during the run (sampled every second) and at the end
  * no request got a 5xx or an unanswered connection after failover (retries use the SAME Idempotency-Key)
  * every saga settles, and reserved stock returns to 0 (abandoned carts by expiry, killed checkouts by recovery)
  * money matches: every CONFIRMED order is CHARGED, no declined/failed order was charged
"""
import argparse
import asyncio
import json
import os
import random
import subprocess
import sys
import time
from collections import Counter

import httpx
import psycopg

from harness import invariants
from harness.client import post_with_failover
from harness.generate_data import SCENARIO_PATH, Scenario, make_carts

DB_URL = os.environ.get("DATABASE_URL", "postgresql://app:app@localhost:55432/inventory")
RESPONSES_PATH = SCENARIO_PATH.parent / "responses_checkout.json"


def pct(vals, p):
    return vals[min(len(vals) - 1, int(len(vals) * p))] if vals else 0.0


def scalar(sql):
    with psycopg.connect(DB_URL) as c:
        return c.execute(sql).fetchone()[0]


def docker(*args) -> str:
    try:
        out = subprocess.run(["docker", "compose", *args], capture_output=True, text=True, timeout=60)
        return (out.stdout + out.stderr).strip()
    except Exception as exc:  # noqa: BLE001
        return f"docker command failed: {exc}"


async def run(args) -> int:
    scenario = Scenario.load(SCENARIO_PATH)
    expected = scenario.expected()
    carts = make_carts(scenario, args.n, args.seed)
    rng = random.Random(args.seed + 99)
    abandon = {i for i in range(args.n) if rng.random() < args.abandon_rate}
    urls = args.urls.split(",")
    sem = asyncio.Semaphore(args.concurrency)
    codes: Counter = Counter()
    latencies, recorded, retried, live_violations = [], [], [], []
    live_checks, events = 0, []
    stop = asyncio.Event()
    t_start = time.time()

    async def live_checker():
        nonlocal live_checks
        while not stop.is_set():
            live_violations.extend(await asyncio.to_thread(invariants.check, DB_URL, expected))
            live_checks += 1
            try:
                await asyncio.wait_for(stop.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass

    async def chaos():
        await asyncio.sleep(args.kill_after)
        out = await asyncio.to_thread(docker, "kill", "-s", "SIGKILL", args.kill_service)
        events.append(f"t+{time.time() - t_start:.0f}s: KILLED {args.kill_service} with SIGKILL ({out[:80]})")
        if args.restart_after:
            await asyncio.sleep(args.restart_after)
            out = await asyncio.to_thread(docker, "start", args.kill_service)
            events.append(f"t+{time.time() - t_start:.0f}s: restarted {args.kill_service}")

    async with httpx.AsyncClient(timeout=120, limits=httpx.Limits(max_connections=args.concurrency)) as client:
        async def one(i, body):
            async with sem:
                t0 = time.perf_counter()
                is_abandon = i in abandon
                path = "/reservations" if is_abandon else "/checkout"   # abandoned cart = reserve, never check out
                key = f"{'ab' if is_abandon else 'co'}-{args.seed}-{i}"
                r, attempts, err = await post_with_failover(client, urls, path, body, key, first=i)
                if attempts > 1:
                    retried.append(key)
                if r is None:
                    code = f"EXC:{err}"
                else:
                    code = r.status_code
                    recorded.append({"key": key, "path": path, "request": body, "code": code, "response": r.json()})
                latencies.append((time.perf_counter() - t0) * 1000)
                codes[(path[1:3], code)] += 1

        checker = asyncio.create_task(live_checker())
        chaos_task = asyncio.create_task(chaos()) if args.kill_after is not None else None
        started = time.perf_counter()
        await asyncio.gather(*[one(i, b) for i, b in enumerate(carts)])
        elapsed = time.perf_counter() - started
        stop.set()
        await checker
        if chaos_task is not None:
            if chaos_task.done():
                await chaos_task
            else:
                chaos_task.cancel()
                events.append("kill never fired: the load finished before --kill-after seconds")

    RESPONSES_PATH.write_text(json.dumps(recorded))
    # Wait for everything to settle: sagas finish (recovery) and abandoned holds expire (sweeper).
    t0 = time.time()
    while time.time() - t0 < args.reserved_timeout:
        unfinished = scalar("SELECT count(*) FROM sagas WHERE state NOT IN ('COMPLETED','PAYMENT_DECLINED','FAILED')")
        reserved = scalar("SELECT COALESCE(sum(reserved), 0) FROM inventory")
        if unfinished == 0 and reserved == 0:
            break
        await asyncio.sleep(1)
    settle_s = time.time() - t0
    unfinished = scalar("SELECT count(*) FROM sagas WHERE state NOT IN ('COMPLETED','PAYMENT_DECLINED','FAILED')")
    reserved = scalar("SELECT COALESCE(sum(reserved), 0) FROM inventory")
    final = invariants.check(DB_URL, expected, expect_no_reserved=True)
    with psycopg.connect(DB_URL) as c:
        orders = dict(c.execute("SELECT status, count(*) FROM orders GROUP BY status").fetchall())
        resumed = c.execute("SELECT count(*) FROM sagas WHERE attempts > 1").fetchone()[0]
        expired = c.execute("SELECT count(*) FROM reservations WHERE status = 'EXPIRED'").fetchone()[0]

    lat = sorted(latencies)
    print(f"requests={args.n} (abandoned carts={len(abandon)}) concurrency={args.concurrency} elapsed={elapsed:.1f}s "
          f"throughput={args.n / elapsed:.0f} req/s")
    for e in events:
        print("CHAOS", e)
    print("responses [endpoint, code]:", {f"{k[0]}:{k[1]}": n for k, n in sorted(codes.items(), key=str)})
    print(f"latency ms: p50={pct(lat, .5):.0f} p95={pct(lat, .95):.0f} p99={pct(lat, .99):.0f}")
    print(f"orders by final status: {orders}")
    print(f"requests that failed over to another replica / retried with the same key: {len(retried)}")
    print(f"sagas resumed by a different runner (attempts>1): {resumed}; holds released by expiry: {expired}")
    print(f"settled in {settle_s:.0f}s after the last request: reserved stock={reserved}, unfinished sagas={unfinished}")
    print(f"live invariant checks: {live_checks}, violations seen live: {len(live_violations)}")
    bad = {k: n for k, n in codes.items() if k[1] not in (201, 202, 402, 409)}
    if final or live_violations or bad or reserved or unfinished:
        print("FAIL")
        for x in (live_violations + final)[:25]:
            print("  ", x)
        if bad:
            print("  unexpected responses:", bad)
        return 1
    print("PASS: invariants held live and at the end; reserved stock is 0; every saga settled; money matches")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=5000)
    ap.add_argument("--concurrency", type=int, default=100)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--abandon-rate", type=float, default=0.0, help="fraction of carts that reserve and never check out")
    ap.add_argument("--kill-after", type=float, default=None, help="seconds into the run to kill -9 a replica")
    ap.add_argument("--kill-service", default="api1")
    ap.add_argument("--restart-after", type=float, default=0, help="seconds after the kill to restart it (0 = leave it dead)")
    ap.add_argument("--reserved-timeout", type=int, default=420, help="max seconds to wait for reserved stock to reach 0")
    ap.add_argument("--urls", default="http://localhost:8001,http://localhost:8002")
    sys.exit(asyncio.run(run(ap.parse_args())))


if __name__ == "__main__":
    main()
