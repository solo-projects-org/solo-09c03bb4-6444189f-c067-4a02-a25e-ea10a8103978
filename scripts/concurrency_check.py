#!/usr/bin/env python3
"""Concurrency/consistency check against a LIVE API server (stdlib only).

For a fixed wall-clock window, writer threads repeatedly replace ST-A's whole
exposure set with one of two valid shapes while reader threads continuously
query the same analysis.  Afterwards, for every distinct data_version the
readers observed, we re-request that pinned version and compare the result:
each output must be a self-consistent read of one committed snapshot, and no
request may fail with a 5xx / transport error.

Usage:
    python3 scripts/concurrency_check.py [BASE_URL] [SECONDS]
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request

BASE_URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8011"
WINDOW_SECONDS = float(sys.argv[2]) if len(sys.argv) > 2 else 8.0
SESSION = f"CONC-{int(time.time() * 1000)}"

SHAPE_A_ORIG = {"exposures": [
    {"start_ms": 0, "duration_ms": 1000},
    {"start_ms": 500, "duration_ms": 400},
    {"start_ms": 1200, "duration_ms": 1000},
    {"start_ms": 2200, "duration_ms": 100},
]}
SHAPE_A_LONG = {"exposures": [{"start_ms": 0, "duration_ms": 5000}]}

# Fixed query shared by all readers.
QUERY = "start_from_ms=0&start_to_ms=3000&duration_ms=200&min_stations=2"
# Expected totals for the two ST-A shapes with fixed ST-B/ST-C from seed.
EXPECTED_TOTALS = {1803, 2401}

errors: list[str] = []
errors_lock = threading.Lock()
observed: dict[int, dict] = {}
observed_lock = threading.Lock()
deadline = 0.0
read_counts: list[int] = []


def record_error(msg: str) -> None:
    with errors_lock:
        errors.append(msg)


def http(method: str, path: str, payload=None):
    url = f"{BASE_URL}{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode()
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, {"_raw": raw[:200]}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode(errors="replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"_raw": raw[:200]}
    except (OSError, TimeoutError) as exc:
        return 0, {"_transport_error": repr(exc)}


def wait_health() -> None:
    for _ in range(60):
        status, _ = http("GET", "/healthz")
        if status == 200:
            return
        time.sleep(0.5)
    raise SystemExit("server not reachable")


def seed() -> None:
    for station, body in [
        ("ST-A", SHAPE_A_ORIG),
        ("ST-B", {"exposures": [
            {"start_ms": 200, "duration_ms": 1000},
            {"start_ms": 1500, "duration_ms": 1000},
            {"start_ms": 2500, "duration_ms": 100},
        ]}),
        ("ST-C", {"exposures": [
            {"start_ms": 0, "duration_ms": 600},
            {"start_ms": 900, "duration_ms": 800},
        ]}),
    ]:
        status, body_out = http(
            "PUT", f"/api/v1/sessions/{SESSION}/stations/{station}/exposures", body
        )
        assert status == 200, (status, body_out)


def writer(wid: int) -> None:
    i = 0
    while time.time() < deadline:
        shape = SHAPE_A_ORIG if (i + wid) % 2 == 0 else SHAPE_A_LONG
        status, body = http(
            "PUT", f"/api/v1/sessions/{SESSION}/stations/ST-A/exposures", shape
        )
        if status != 200:
            record_error(f"writer {wid} write {i}: HTTP {status} {body}")
        i += 1


def reader(rid: int) -> None:
    n = 0
    while time.time() < deadline:
        status, body = http(
            "GET", f"/api/v1/sessions/{SESSION}/opportunities?{QUERY}"
        )
        n += 1
        if status != 200:
            record_error(f"reader {rid} read {n}: HTTP {status} {body}")
            continue
        version = body.get("served_version")
        total = body.get("total_ms")
        if total not in EXPECTED_TOTALS:
            record_error(
                f"reader {rid}: unexpected total_ms={total} version={version}"
            )
        with observed_lock:
            observed.setdefault(version, body)
    read_counts[rid] = n


def main() -> int:
    global deadline
    wait_health()
    seed()
    print(f"session={SESSION} seeded; soaking for {WINDOW_SECONDS:.0f}s")

    n_readers = 6
    read_counts.extend([0] * n_readers)
    deadline = time.time() + WINDOW_SECONDS
    threads = [threading.Thread(target=writer, args=(w,)) for w in range(3)]
    threads += [threading.Thread(target=reader, args=(r,)) for r in range(n_readers)]

    started = time.time()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.time() - started

    total_reads = sum(read_counts)
    print(f"writers=3 threads, readers={n_readers} threads, "
          f"total reads={total_reads}, elapsed={elapsed:.2f}s")
    print(f"distinct observed served_versions: {sorted(observed)}")

    # Verify every observed version is a stable, self-consistent snapshot.
    mismatches = 0
    for version, recorded in sorted(observed.items()):
        status, pinned = http(
            "GET",
            f"/api/v1/sessions/{SESSION}/opportunities?{QUERY}&version={version}",
        )
        if status != 200:
            record_error(f"pin v{version}: HTTP {status} {pinned}")
            mismatches += 1
            continue
        if (pinned.get("intervals"), pinned.get("total_ms")) != (
            recorded.get("intervals"),
            recorded.get("total_ms"),
        ):
            mismatches += 1
            record_error(f"version {version} snapshot differs from observed read")
        if pinned.get("pinned") is not True or pinned.get("served_version") != version:
            record_error(f"version {version}: pin flags wrong")

    totals_seen = sorted({b["total_ms"] for b in observed.values()})
    print(f"totals observed across versions: {totals_seen}")
    print(f"snapshot consistency mismatches: {mismatches}")
    print(f"recorded errors: {len(errors)}")

    if errors:
        print("\n❌ CONCURRENCY CHECK FAILED:")
        for e in errors[:20]:
            print(" -", e)
        return 1
    if not observed or total_reads < 10:
        print("❌ insufficient successful reads")
        return 1

    print("\n✅ concurrency/consistency check passed:")
    print("   - all concurrent queries and corrections returned 200")
    print("   - every output matched its pinned committed snapshot")
    print(f"   - totals stayed within the two valid ST-A shapes {sorted(EXPECTED_TOTALS)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
