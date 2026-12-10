#!/usr/bin/env python3
"""Seed a realistic stocktake database and check four concurrent inventory queries.

Acceptance target from the operations brief: with four operators querying the
inventory count concurrently, 95% of responses complete within 110 ms.

Usage:
    python3 scripts/check_concurrency.py [--db state/perf.sqlite3] [--boxes 800]
                                         [--streams 60] [--requests 25]
The script starts the real ThreadingHTTPServer on an ephemeral loopback port and
hits both the POST action and the GET route.  It exits non-zero when p95 misses.
"""
import argparse
import json
import statistics
import sys
import threading
import time
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from service.application import Application  # noqa: E402
from service.codec import encode, payload_hash  # noqa: E402
from service.domain import counter_kits as kit_rules  # noqa: E402
from service.domain.workflow import ACTIONS, READ_ACTIONS, configure  # noqa: E402
from service.http_api import ApiServer  # noqa: E402

TARGET_P95_MS = 110.0
CONCURRENCY = 4


def seed(app, boxes, streams):
    raw_rows = []
    for i in range(1, boxes + 1):
        hub = "foreshore" if i % 3 else "inland"
        raw_rows.append({"id": f"BOX-{i:04d}", "channels": ["ch-a", "ch-b"],
                         "firmware": "stable" if i % 4 else "beta",
                         "tested_until": 1796770000 + (i % 30) * 86400,
                         "battery": 50 + (i % 51), "frames_per_minute": 120, "hub": hub})
    # The staging admission caps one API batch at 100 rows; the benchmark builds a
    # large published catalog directly through the same normalized row contract.
    catalog_rows = [kit_rules.asset(row) for row in raw_rows]
    with app.storage.connection() as db:
        db.execute("INSERT INTO source_feeds(label, digest, accepted, rejected) VALUES (?,?,?,?)",
                   ("perf-sheet", payload_hash(catalog_rows), len(catalog_rows), "[]"))
        db.executemany("INSERT INTO feed_rows(label, identity, row) VALUES (?,?,?)",
                       [("perf-sheet", row["id"], encode(row)) for row in catalog_rows])
        db.execute("INSERT INTO feed_publications(version, label, reason) VALUES (1, 'perf-sheet', 'perf seed')")
    base_at = 1796760000
    for s in range(streams):
        measurements = []
        for j in range(20):
            box_index = (s * 7 + j * 3) % boxes + 1
            measurements.append({
                "event": f"trip{s:02d}-run{j:02d}", "box": f"BOX-{box_index:04d}",
                "channel": "ch-a", "activity": "count", "site": f"site-{j % 5}",
                "start_at": base_at + s * 600 + j * 100,
                "end_at": base_at + s * 600 + j * 100 + 60, "frames": 50})
        # Every third trip repeats the same unfamiliar relabeled new box.
        if s % 3 == 0:
            measurements.append({"event": f"trip{s:02d}-unknown", "box": "XH-NEW-DUP",
                                 "channel": "ch-a", "activity": "count", "site": "pad",
                                 "start_at": base_at + s * 600 + 1900,
                                 "end_at": base_at + s * 600 + 1960, "frames": 10})
        app.dispatch("measure-survey-channel-usage", {
            "stream": f"trip-{s:02d}", "inventory_version": 1, "revision": 1,
            "observed_at": base_at + s * 600, "measurements": measurements})


def one_request(port, method, path, body=None):
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        raw = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if raw else {}
        started = time.perf_counter()
        conn.request(method, path, body=raw, headers=headers)
        response = conn.getresponse()
        payload = response.read()
        elapsed_ms = (time.perf_counter() - started) * 1000
        if response.status != 200:
            raise RuntimeError(f"{method} {path} -> {response.status}: {payload[:200]!r}")
        return elapsed_ms
    finally:
        conn.close()


def run_load(port, method, path, body, requests_per_worker):
    barrier = threading.Barrier(CONCURRENCY)
    latencies = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        local = []
        for _ in range(requests_per_worker):
            local.append(one_request(port, method, path, body))
        with lock:
            latencies.extend(local)

    threads = [threading.Thread(target=worker) for _ in range(CONCURRENCY)]
    started = time.perf_counter()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    wall = (time.perf_counter() - started) * 1000
    latencies.sort()
    p95_index = min(len(latencies) - 1, int(round(0.95 * (len(latencies) - 1))))
    return {"n": len(latencies), "wall_ms": wall,
            "p50_ms": statistics.median(latencies), "p95_ms": latencies[p95_index],
            "p99_ms": latencies[min(len(latencies) - 1, int(round(0.99 * (len(latencies) - 1))))],
            "max_ms": latencies[-1], "mean_ms": statistics.fmean(latencies)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=str(ROOT / "state" / "perf.sqlite3"))
    parser.add_argument("--boxes", type=int, default=800)
    parser.add_argument("--streams", type=int, default=60)
    parser.add_argument("--requests", type=int, default=25, help="requests per worker")
    parser.add_argument("--keep-db", action="store_true")
    args = parser.parse_args()

    db_path = Path(args.db)
    if db_path.exists() and not args.keep_db:
        db_path.unlink()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    app = Application(db_path, configure, ACTIONS, read_actions=READ_ACTIONS)
    print(f"Seeding {args.boxes} boxes and {args.streams} trips ...")
    seed(app, args.boxes, args.streams)
    stock = app.dispatch("inventory-count", {})[0]
    print(f"Stocktake: {stock['catalog_box_count']} catalog boxes, "
          f"{stock['trip_count']} trips, {stock['unknown_box_count']} distinct unknown boxes")
    assert stock["unknown_box_count"] == 1, "repeated new box must count once"

    server = ApiServer(("127.0.0.1", 0), app)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        cases = [
            ("POST", "/v1/actions/inventory-count", {}),
            ("GET", "/v1/inventory-count?limit=100", None),
            ("POST", "/v1/actions/list-inventory-incidents", {"limit": 100}),
        ]
        all_ok = True
        for method, path, body in cases:
            # Warm up (connection/SQLite caches).
            one_request(port, method, path, body)
            report = run_load(port, method, path, body, args.requests)
            ok = report["p95_ms"] <= TARGET_P95_MS
            all_ok = all_ok and ok
            print(f"{method:4s} {path:42s} n={report['n']:3d} "
                  f"p50={report['p50_ms']:7.2f} p95={report['p95_ms']:7.2f} "
                  f"p99={report['p99_ms']:7.2f} max={report['max_ms']:7.2f} "
                  f"mean={report['mean_ms']:6.2f} wall={report['wall_ms']:7.0f}ms "
                  f"{'PASS' if ok else 'FAIL (>110ms p95)'}")
        server.shutdown()
    finally:
        server.server_close()
    print("CONCURRENCY", "PASS" if all_ok else "FAIL")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
