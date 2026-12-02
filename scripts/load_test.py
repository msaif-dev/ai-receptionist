"""Latency and concurrency check for the booking service (NFR-02, NFR-18).

    python scripts/load_test.py --base http://localhost:8000 --concurrency 50 --requests 400

Fires check_availability (and a share of bookings) through the authenticated tools API with
an API key created via the admin API, then prints p50/p95/max latency. Target: p95 < 800 ms.
Creates real bookings on the chosen tenant; run it against a test tenant or a fresh database.
"""

from __future__ import annotations

import argparse
import os
import random
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

import httpx
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8000")
    ap.add_argument("--tenant", default="demo-plumbing")
    ap.add_argument("--service", default="estimate")
    ap.add_argument("--concurrency", type=int, default=50)
    ap.add_argument("--requests", type=int, default=400)
    ap.add_argument("--book-share", type=float, default=0.2)
    ap.add_argument("--think-s", type=float, default=0.0,
                    help="pause per simulated caller between requests; 0 = stress test, ~3 = realistic calls")
    a = ap.parse_args()
    admin = {"X-Admin-Key": os.environ["ADMIN_API_KEY"]}
    key = httpx.post(f"{a.base}/admin/tenants/{a.tenant}/api-keys", json={"label": "load-test"}, headers=admin,
                     timeout=10).json()["api_key"]
    h = {"X-API-Key": key}
    days = [date.today() + timedelta(days=i) for i in range(1, 15)]
    client = httpx.Client(base_url=a.base, headers=h, timeout=30,
                          limits=httpx.Limits(max_connections=a.concurrency))

    server_ms: list[float] = []

    def one(i: int) -> tuple[str, float, str]:
        if a.think_s:
            time.sleep(random.uniform(0.5, 1.5) * a.think_s)
        t0 = time.perf_counter()
        d = random.choice(days).isoformat()
        r = client.post("/api/v1/tools/check_availability", json={"service": a.service, "date": d})
        status = r.json().get("status", str(r.status_code))
        server_ms.append(float(r.headers.get("x-response-time-ms", "nan")))
        kind = "check"
        if random.random() < a.book_share and r.json().get("slots"):
            slot = random.choice(r.json()["slots"])["start"]
            if a.think_s:
                time.sleep(random.uniform(0.5, 1.5) * a.think_s)
            t0 = time.perf_counter()
            r = client.post("/api/v1/tools/book_appointment", json={
                "service": a.service, "start": slot, "caller_name": f"Load Test {i}",
                "caller_phone": f"+1212555{random.randint(1000, 1999)}"}, headers={"Idempotency-Key": f"lt-{i}"})
            status, kind = r.json().get("status", str(r.status_code)), "book"
        return kind, (time.perf_counter() - t0) * 1000, status

    t_start = time.perf_counter()
    with ThreadPoolExecutor(a.concurrency) as pool:
        results = list(pool.map(one, range(a.requests)))
    wall = time.perf_counter() - t_start
    for kind in ("check", "book"):
        lat = sorted(x[1] for x in results if x[0] == kind)
        if not lat:
            continue
        p95 = lat[int(0.95 * (len(lat) - 1))]
        statuses: dict[str, int] = {}
        for x in results:
            if x[0] == kind:
                statuses[x[2]] = statuses.get(x[2], 0) + 1
        print(f"{kind:5s} n={len(lat):4d} p50={statistics.median(lat):6.0f}ms p95={p95:6.0f}ms max={lat[-1]:6.0f}ms "
              f"{'PASS' if p95 < 800 else 'FAIL'} (target p95 < 800 ms) statuses={statuses}")
    srv = sorted(x for x in server_ms if x == x)
    if srv:
        print(f"server-side (X-Response-Time-ms) p50={statistics.median(srv):.0f}ms "
              f"p95={srv[int(0.95 * (len(srv) - 1))]:.0f}ms  - the rest is network/client queueing")
    print(f"{len(results)} requests at concurrency {a.concurrency} in {wall:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
