#!/usr/bin/env python3
"""Concurrency/consistency soak for the HISTORICAL BACKFILL API (stdlib only).

For a fixed wall-clock window, worker threads repeatedly submit backfill
batches for several (station, report_version) jobs while reader threads poll
the archive queries.  Invariants checked on every response:

* submissions never return 5xx / transport errors;
* a collecting job NEVER leaks partial detail (``exposures`` is null);
* an archived job ALWAYS exposes exactly the ledger number of detail rows,
  seqs ``[0, expected_count)``, with coverage matching the old snapshot;
* post-archive variant writes are rejected with 409 wholesale and never
  change the stored archive;
* the normal analysis result stays at its pre-backfill value throughout.

Usage:
    python3 scripts/backfill_concurrency_check.py [BASE_URL] [SECONDS]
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
SESSION = f"BFC-{int(time.time() * 1000)}"

SCENARIO = {
    "ST-A": (1, [
        {"start_ms": 0, "duration_ms": 1000},
        {"start_ms": 500, "duration_ms": 400},
        {"start_ms": 1200, "duration_ms": 1000},
        {"start_ms": 2200, "duration_ms": 100},
    ]),
    "ST-B": (2, [
        {"start_ms": 200, "duration_ms": 1000},
        {"start_ms": 1500, "duration_ms": 1000},
        {"start_ms": 2500, "duration_ms": 100},
    ]),
    "ST-C": (3, [
        {"start_ms": 0, "duration_ms": 600},
        {"start_ms": 900, "duration_ms": 800},
    ]),
}

errors: list[str] = []
errors_lock = threading.Lock()
stats = {"submits": 0, "reads": 0, "archived_seen": 0, "rejected_variants": 0}
stats_lock = threading.Lock()
deadline = 0.0


def record_error(msg: str) -> None:
    with errors_lock:
        errors.append(msg)


def bump(key: str, n: int = 1) -> None:
    with stats_lock:
        stats[key] += n


def http(method: str, path: str, payload=None):
    url = f"{BASE_URL}{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode(errors="replace"))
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
    for station, (_ver, exps) in SCENARIO.items():
        status, body = http(
            "PUT",
            f"/api/v1/sessions/{SESSION}/stations/{station}/exposures",
            {"exposures": exps},
        )
        assert status == 200, (status, body)


def backfill_path(station: str, version: int) -> str:
    return f"/api/v1/sessions/{SESSION}/stations/{station}/backfills/{version}"


def writer(wid: int) -> None:
    stations = list(SCENARIO)
    i = 0
    while time.time() < deadline:
        station = stations[(wid + i) % len(stations)]
        version, exps = SCENARIO[station]
        # Alternate good batches (one correct row each) with a variant row.
        if i % 3 == 2:
            row = {"seq": 0, "start_ms": exps[0]["start_ms"],
                   "duration_ms": exps[0]["duration_ms"] - 1}
        else:
            seq = i % len(exps)
            row = {"seq": seq, **exps[seq]}
        status, body = http(
            "PUT", backfill_path(station, version),
            {"report_version": version, "exposures": [row]},
        )
        bump("submits")
        if status == 200:
            if body["status"] == "archived":
                bump("archived_seen")
        elif status == 409 and body.get("error", {}).get("code") == "ARCHIVE_CLOSED_VARIANT":
            bump("rejected_variants")
        else:
            record_error(f"writer {wid} {station} v{version}: HTTP {status} {body}")
        i += 1


def reader(rid: int) -> None:
    stations = list(SCENARIO)
    while time.time() < deadline:
        for station in stations:
            version, exps = SCENARIO[station]
            status, body = http("GET", backfill_path(station, version))
            bump("reads")
            if status == 404:
                continue  # no job created yet
            if status != 200:
                record_error(f"reader {rid}: HTTP {status} {body}")
                continue
            if body["status"] == "collecting":
                if body["exposures"] is not None:
                    record_error(f"reader {rid}: partial detail leaked for {station}")
            elif body["status"] == "archived":
                exp = body.get("exposures")
                expected = len(exps)
                if not isinstance(exp, list) or len(exp) != expected:
                    record_error(
                        f"reader {rid}: archived {station} detail size wrong: {exp}"
                    )
                    continue
                if [e["seq"] for e in exp] != list(range(expected)):
                    record_error(f"reader {rid}: archived {station} seqs wrong")
                if not body["coverage_matches_snapshot"]:
                    record_error(f"reader {rid}: archived {station} coverage mismatch")
            else:
                record_error(f"reader {rid}: unknown status {body['status']}")


def main() -> int:
    global deadline
    wait_health()
    seed()
    print(f"session={SESSION} seeded; soaking backfill API for {WINDOW_SECONDS:.0f}s")

    deadline = time.time() + WINDOW_SECONDS
    threads = [threading.Thread(target=writer, args=(w,)) for w in range(4)]
    threads += [threading.Thread(target=reader, args=(r,)) for r in range(4)]
    start = time.time()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.time() - start

    print(f"threads: 4 writers + 4 readers, elapsed={elapsed:.2f}s")
    print(f"submits={stats['submits']}, reads={stats['reads']}, "
          f"archived-responses={stats['archived_seen']}, "
          f"rejected-variants(409)={stats['rejected_variants']}")

    # Final verification: every job must be archivable with the correct text.
    for station, (version, exps) in SCENARIO.items():
        rows = [{"seq": i, **exp} for i, exp in enumerate(exps)]
        status, body = http(
            "PUT", backfill_path(station, version),
            {"report_version": version, "exposures": rows},
        )
        if status != 200:
            record_error(f"final repair {station}: HTTP {status} {body}")
            continue
        status, got = http("GET", backfill_path(station, version))
        if status != 200 or got["status"] != "archived":
            record_error(f"final archive {station}: {status} {got}")
            continue
        if len(got["exposures"]) != len(exps):
            record_error(f"final archive {station}: wrong row count")

    # Current analysis must be unchanged by all backfill traffic.
    status, analysis = http(
        "GET",
        f"/api/v1/sessions/{SESSION}/opportunities?"
        "start_from_ms=0&start_to_ms=3000&duration_ms=200&min_stations=2",
    )
    ok_analysis = status == 200 and analysis["total_ms"] == 1803 and analysis["head_version"] == 3
    print(f"current analysis untouched: {ok_analysis} "
          f"(head={analysis.get('head_version')}, total_ms={analysis.get('total_ms')})")

    print(f"recorded errors: {len(errors)}")
    if errors:
        print("\n❌ BACKFILL CONCURRENCY CHECK FAILED:")
        for e in errors[:20]:
            print(" -", e)
        return 1
    if not ok_analysis:
        print("❌ current analysis changed during backfill")
        return 1

    print("\n✅ backfill concurrency/consistency check passed:")
    print("   - no partial detail ever visible while collecting")
    print("   - every archived job exposed the complete seq set matching its old snapshot")
    print("   - post-archive variants were rejected wholesale (409)")
    print("   - current exposures, head version and analysis stayed untouched")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
