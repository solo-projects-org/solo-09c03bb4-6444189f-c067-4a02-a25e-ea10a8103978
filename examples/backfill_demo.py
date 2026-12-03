#!/usr/bin/env python3
"""Runnable end-to-end trial for the HISTORICAL BACKFILL API (stdlib only).

Scenarios covered, against a live server started with Docker Compose or
uvicorn:

    # Terminal 1: start the API
    docker compose up --build        # or: uvicorn app.main:app --port 8000

    # Terminal 2: run this trial
    python3 examples/backfill_demo.py
    python3 examples/backfill_demo.py http://127.0.0.1:8000

Flow:
  1. seed a normal three-station session (this creates the old version ledger
     and coverage snapshots the backfill must cross-check);
  2. backfill ST-A's report version 1 in two batches, watching the collecting
     status, missing seqs and the "no partial detail" read isolation;
  3. send all seqs of ST-B version 2 with wrong text -> coverage mismatch,
     correct it -> archive opens;
  4. identical resend is accepted, a variant resend is rejected with 409;
  5. out-of-range seq -> 422, unknown version -> 404;
  6. prove current exposures, head version and analysis results are unchanged;
  7. hammer the API concurrently (4 submitters + 4 readers): no partial detail
     ever leaks and every observed state is one of the legal states.

Exit code is non-zero if any assertion fails.
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

BASE_URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
SESSION = f"BF-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"

# Canonical scenario (same as the main demo); report versions are assigned in
# submission order: ST-A -> 1, ST-B -> 2, ST-C -> 3.
EXPOSURES = {
    "ST-A": [
        {"start_ms": 0, "duration_ms": 1000},
        {"start_ms": 500, "duration_ms": 400},
        {"start_ms": 1200, "duration_ms": 1000},
        {"start_ms": 2200, "duration_ms": 100},
    ],
    "ST-B": [
        {"start_ms": 200, "duration_ms": 1000},
        {"start_ms": 1500, "duration_ms": 1000},
        {"start_ms": 2500, "duration_ms": 100},
    ],
    "ST-C": [
        {"start_ms": 0, "duration_ms": 600},
        {"start_ms": 900, "duration_ms": 800},
    ],
}
VERSIONS = {"ST-A": 1, "ST-B": 2, "ST-C": 3}

CHECKS = 0


def call(method: str, path: str, payload: dict | None = None, expect: int = 200):
    url = f"{BASE_URL}{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    print(f"\n$ {method} {path}")
    if payload is not None:
        print(f"  body: {json.dumps(payload, ensure_ascii=False)[:400]}")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            status = resp.status
            body = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        status = exc.code
        body = json.loads(exc.read().decode())
    print(f"  -> HTTP {status}")
    print(f"  resp: {json.dumps(body, ensure_ascii=False)[:900]}")
    assert status == expect, f"expected HTTP {expect}, got {status}: {body}"
    global CHECKS
    CHECKS += 1
    return body


def bf_path(station: str, version: int) -> str:
    return f"/api/v1/sessions/{SESSION}/stations/{station}/backfills/{version}"


def backfill_rows(station: str):
    return [{"seq": i, **exp} for i, exp in enumerate(EXPOSURES[station])]


def wait_for_health(retries: int = 40) -> None:
    for _ in range(retries):
        try:
            with urllib.request.urlopen(f"{BASE_URL}/healthz", timeout=2) as r:
                if r.status == 200:
                    print(f"server healthy at {BASE_URL}")
                    return
        except OSError:
            pass
        time.sleep(0.5)
    raise SystemExit(f"server not reachable at {BASE_URL}/healthz after waiting")


def main() -> int:
    wait_for_health()

    # 1) Seed the session through the normal reporting API.
    for station, exps in EXPOSURES.items():
        call(
            "PUT",
            f"/api/v1/sessions/{SESSION}/stations/{station}/exposures",
            {"exposures": exps},
        )
    analysis_before = call(
        "GET",
        f"/api/v1/sessions/{SESSION}/opportunities?"
        "start_from_ms=0&start_to_ms=3000&duration_ms=200&min_stations=2",
    )
    assert analysis_before["total_ms"] == 1803
    assert analysis_before["head_version"] == 3

    # 2) ST-A backfill, split into two batches.
    rows_a = backfill_rows("ST-A")
    out = call("PUT", bf_path("ST-A", 1),
               {"report_version": 1, "exposures": rows_a[:2]})
    assert out["status"] == "collecting"
    assert out["expected_count"] == 4 and out["received_count"] == 2
    assert out["missing_seqs"] == [2, 3]
    assert out["coverage_matches_snapshot"] is False

    # While collecting the archive query must hide the partial detail.
    got = call("GET", bf_path("ST-A", 1))
    assert got["status"] == "collecting" and got["exposures"] is None
    assert got["missing_seqs"] == [2, 3]

    out = call("PUT", bf_path("ST-A", 1),
               {"report_version": 1, "exposures": rows_a[2:]})
    assert out["status"] == "archived"
    assert out["missing_seqs"] == []
    assert out["coverage_matches_snapshot"] is True

    got = call("GET", bf_path("ST-A", 1))
    assert got["status"] == "archived" and len(got["exposures"]) == 4
    assert [e["seq"] for e in got["exposures"]] == [0, 1, 2, 3]

    # 3) ST-B: all seqs present but seq 0 shortened -> coverage mismatch.
    rows_b = backfill_rows("ST-B")
    wrong = [dict(rows_b[0], duration_ms=500), *rows_b[1:]]
    out = call("PUT", bf_path("ST-B", 2),
               {"report_version": 2, "exposures": wrong})
    assert out["status"] == "collecting"
    assert out["missing_seqs"] == []
    assert out["coverage_mismatch"] is True
    got = call("GET", bf_path("ST-B", 2))
    assert got["exposures"] is None  # retained, but not visible

    # Correct seq 0 (same seq re-send = correction, no duplicate counting).
    out = call("PUT", bf_path("ST-B", 2),
               {"report_version": 2, "exposures": [rows_b[0]]})
    assert out["status"] == "archived"
    assert out["received_count"] == 3

    # 4) Post-archive resend rules.
    out = call("PUT", bf_path("ST-B", 2),
               {"report_version": 2, "exposures": [rows_b[1]]})
    assert out["rejected"] is False and out["reason"] == "identical_resend_accepted"
    variant = call(
        "PUT", bf_path("ST-B", 2),
        {"report_version": 2,
         "exposures": [dict(rows_b[0], duration_ms=999)]},
        expect=409,
    )
    assert variant["error"]["code"] == "ARCHIVE_CLOSED_VARIANT"
    # Archive unchanged after the rejected variant.
    got = call("GET", bf_path("ST-B", 2))
    assert got["exposures"][0]["duration_ms"] == 1000

    # 5) Validation: out-of-range seq (ledger has 3 rows for ST-B, seq 0..2).
    bad = call(
        "PUT", bf_path("ST-B", 2),
        {"report_version": 2,
         "exposures": [{"seq": 3, "start_ms": 0, "duration_ms": 10}]},
        expect=422,
    )
    assert bad["error"]["code"] == "SEQ_OUT_OF_RANGE"
    # Unknown report version and station mismatch are 404.
    call(
        "PUT", bf_path("ST-B", 99),
        {"report_version": 99, "exposures": rows_b[:1]},
        expect=404,
    )
    call(
        "PUT", bf_path("ST-C", 2),
        {"report_version": 2, "exposures": rows_b[:1]},
        expect=404,
    )

    # 6) Backfill ST-C too, then prove current data/analysis never moved.
    out = call("PUT", bf_path("ST-C", 3),
               {"report_version": 3, "exposures": backfill_rows("ST-C")})
    assert out["status"] == "archived"
    detail = call("GET", f"/api/v1/sessions/{SESSION}")
    assert detail["data_version"] == 3
    analysis_after = call(
        "GET",
        f"/api/v1/sessions/{SESSION}/opportunities?"
        "start_from_ms=0&start_to_ms=3000&duration_ms=200&min_stations=2",
    )
    assert analysis_after == analysis_before

    # The job list gives summaries only.
    jobs = call("GET", f"/api/v1/sessions/{SESSION}/backfills")
    assert len(jobs["jobs"]) == 3
    assert all(j["status"] == "archived" for j in jobs["jobs"])
    assert all("exposures" not in j for j in jobs["jobs"])

    # 7) Concurrency: a fresh job filled by 4 simultaneous submitters while
    #    4 readers poll; no partial detail may ever be observed.
    fresh = f"{SESSION}-C"
    for station, exps in EXPOSURES.items():
        call(
            "PUT",
            f"/api/v1/sessions/{fresh}/stations/{station}/exposures",
            {"exposures": exps},
        )
    rows = backfill_rows("ST-A")
    errors: list[str] = []
    barrier = threading.Barrier(8)
    stop = threading.Event()

    def submitter(i):
        barrier.wait()
        r = http_raw(
            "PUT", f"/api/v1/sessions/{fresh}/stations/ST-A/backfills/1",
            {"report_version": 1, "exposures": [rows[i]]},
        )
        if r[0] != 200:
            errors.append(f"submitter {i}: {r}")

    def reader():
        barrier.wait()
        while not stop.is_set():
            status, body = http_raw(
                "GET", f"/api/v1/sessions/{fresh}/stations/ST-A/backfills/1"
            )
            if status == 404:
                continue
            if status != 200:
                errors.append(f"reader: {status} {body}")
                continue
            if body["status"] == "collecting" and body["exposures"] is not None:
                errors.append("partial detail leaked while collecting")
            if body["status"] == "archived" and (
                body["exposures"] is None or len(body["exposures"]) != 4
            ):
                errors.append("archived job without full detail")

    threads = [threading.Thread(target=submitter, args=(i,)) for i in range(4)]
    readers = [threading.Thread(target=reader) for _ in range(4)]
    for t in threads + readers:
        t.start()
    for t in threads:
        t.join()
    time.sleep(0.5)
    stop.set()
    for t in readers:
        t.join()
    assert errors == [], errors

    status, final = http_raw(
        "GET", f"/api/v1/sessions/{fresh}/stations/ST-A/backfills/1"
    )
    assert status == 200 and final["status"] == "archived"
    assert len(final["exposures"]) == 4

    print(f"\n✅ ALL {CHECKS} HTTP CHECKS + CONCURRENCY ASSERTIONS PASSED")
    print(f"   sessions used: {SESSION}, {fresh}")
    print("   backfill never changed current exposures, head version or analysis")
    return 0


def http_raw(method: str, path: str, payload: dict | None = None):
    url = f"{BASE_URL}{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as exc:
        print(f"\n❌ TRIAL FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1)
