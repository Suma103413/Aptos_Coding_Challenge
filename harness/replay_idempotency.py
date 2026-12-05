"""Replay N random idempotency keys from the last load run and prove nothing changes.

    python -m harness.load_reserve --n 5000      # records harness/out/responses.json
    python -m harness.replay_idempotency --n 500

Pass = every replay returns the IDENTICAL status code and body, flagged Idempotent-Replayed, and the database
(reservation count, stock totals, ledger size) is unchanged afterwards.
"""
import argparse
import asyncio
import json
import os
import random
import sys
from pathlib import Path

import httpx
import psycopg

from harness import invariants
from harness.client import post_with_retry
from harness.generate_data import SCENARIO_PATH, Scenario
from harness.load_reserve import RESPONSES_PATH

DB_URL = os.environ.get("DATABASE_URL", "postgresql://app:app@localhost:5432/inventory")


def db_fingerprint():
    with psycopg.connect(DB_URL) as c:
        return c.execute(
            "SELECT (SELECT count(*) FROM reservations), (SELECT count(*) FROM stock_movements), "
            "(SELECT sum(available) FROM inventory), (SELECT sum(reserved) FROM inventory), "
            "(SELECT sum(sold) FROM inventory), (SELECT count(*) FROM orders)"
        ).fetchone()


async def run(args) -> int:
    recorded = json.loads(Path(args.file).read_text())
    picks = random.Random(args.seed).sample(recorded, min(args.n, len(recorded)))
    urls = args.urls.split(",")
    before = db_fingerprint()
    mismatches, not_flagged = [], 0
    sem = asyncio.Semaphore(100)

    async with httpx.AsyncClient(timeout=60) as client:
        async def one(i, rec):
            nonlocal not_flagged
            async with sem:
                r, _, _ = await post_with_retry(client, f"{urls[i % len(urls)]}{rec.get('path', '/reservations')}", rec["request"], rec["key"])
            if r is None:
                mismatches.append((rec["key"], rec["code"], "no response"))
                return
            if r.status_code != rec["code"] or r.json() != rec["response"]:
                mismatches.append((rec["key"], rec["code"], r.status_code))
            if r.headers.get("idempotent-replayed") != "true":
                not_flagged += 1

        await asyncio.gather(*[one(i, rec) for i, rec in enumerate(picks)])

    after = db_fingerprint()
    violations = invariants.check(DB_URL, Scenario.load(SCENARIO_PATH).expected())
    print(f"replayed {len(picks)} keys: mismatches={len(mismatches)} not_flagged_as_replay={not_flagged}")
    print(f"db before={before}\ndb after ={after}")
    ok = not mismatches and not not_flagged and before == after and not violations
    print("PASS: identical responses, nothing new created, invariants hold" if ok else "FAIL")
    for m in mismatches[:10]:
        print("  mismatch", m)
    for v in violations[:10]:
        print("  ", v)
    return 0 if ok else 1


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=500)
    ap.add_argument("--seed", type=int, default=5)
    ap.add_argument("--file", default=str(RESPONSES_PATH), help="responses file: harness/out/responses.json or responses_checkout.json")
    ap.add_argument("--urls", default="http://localhost:8001,http://localhost:8002")
    sys.exit(asyncio.run(run(ap.parse_args())))


if __name__ == "__main__":
    main()
