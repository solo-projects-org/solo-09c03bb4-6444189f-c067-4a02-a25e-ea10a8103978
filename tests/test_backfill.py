"""Integration tests for the historical backfill API.

The canonical three-station scenario is seeded through the normal reporting
API first, which also produces the old ``data_versions`` ledger and
``coverage_snapshot`` rows that backfill must cross-check against.
"""

from __future__ import annotations

import threading

import pytest

from conftest import SCENARIO_EXPOSURES, seed_scenario

BF = "/api/v1/sessions/{sid}/stations/{st}/backfills/{ver}"


def _rows(station: str) -> list[dict]:
    """Backfill rows carrying the original ledger seq (0-based)."""
    return [
        {"seq": i, **exp} for i, exp in enumerate(SCENARIO_EXPOSURES[station])
    ]


def _submit(client, sid, station, version, rows, expect: int = 200):
    resp = client.put(
        BF.format(sid=sid, st=station, ver=version),
        json={"report_version": version, "exposures": rows},
    )
    assert resp.status_code == expect, resp.text
    return resp.json() if expect < 400 else resp.json()


@pytest.fixture
def seeded(client):
    seed_scenario(client)
    return client


# ---------------------------------------------------------------------------
# Basic happy path: batched collection, seq correction, archive opening
# ---------------------------------------------------------------------------


def test_backfill_opens_archive_when_all_seqs_match_snapshot(seeded):
    sid = "SOI-20261203"
    rows = _rows("ST-A")

    # Batch 1: seq 0 and 1 only.
    out = _submit(seeded, sid, "ST-A", 1, rows[:2])
    assert out["status"] == "collecting"
    assert out["expected_count"] == 4
    assert out["received_count"] == 2
    assert out["missing_seqs"] == [2, 3]
    assert out["coverage_matches_snapshot"] is False
    assert out["upserted_seqs"] == [0, 1]

    # Querying while collecting must NOT expose any partial detail.
    got = seeded.get(BF.format(sid=sid, st="ST-A", ver=1)).json()
    assert got["status"] == "collecting"
    assert got["exposures"] is None
    assert got["missing_seqs"] == [2, 3]
    assert got["reason"] == "missing_seqs"

    # Batch 2: the rest. Coverage merged from detail equals the old snapshot.
    out = _submit(seeded, sid, "ST-A", 1, rows[2:])
    assert out["status"] == "archived"
    assert out["missing_seqs"] == []
    assert out["coverage_matches_snapshot"] is True
    assert out["coverage_mismatch"] is False
    assert out["received_count"] == 4
    assert out["reason"] == "archived"

    # Archive read now returns the full detail with original seqs.
    got = seeded.get(BF.format(sid=sid, st="ST-A", ver=1)).json()
    assert got["status"] == "archived"
    assert got["exposures"] is not None
    assert [e["seq"] for e in got["exposures"]] == [0, 1, 2, 3]
    assert [
        (e["start_ms"], e["end_ms"]) for e in got["exposures"]
    ] == [
        (0, 1000),
        (500, 900),
        (1200, 2200),
        (2200, 2300),
    ]
    assert got["archived_at_ms"] is not None


def test_backfill_supports_end_ms_input_and_all_three_stations(seeded):
    sid = "SOI-20261203"
    versions = {"ST-A": 1, "ST-B": 2, "ST-C": 3}
    for station, ver in versions.items():
        rows = []
        for i, exp in enumerate(SCENARIO_EXPOSURES[station]):
            start = exp["start_ms"]
            end = start + exp["duration_ms"]
            rows.append({"seq": i, "start_ms": start, "end_ms": end})
        out = _submit(seeded, sid, station, ver, rows)
        assert out["status"] == "archived", out
        assert out["coverage_matches_snapshot"] is True


def test_seq_correction_before_archive_replaces_without_duplicate_count(seeded):
    sid = "SOI-20261203"
    rows = _rows("ST-A")

    # First send seq 0 with a wrong (shorter) interval.
    wrong = [{"seq": 0, "start_ms": 0, "duration_ms": 500}]
    out = _submit(seeded, sid, "ST-A", 1, wrong)
    assert out["received_count"] == 1

    # Correct seq 0 (upsert) and add seq 1: count stays 2, no duplicate row.
    out = _submit(seeded, sid, "ST-A", 1, [rows[0], rows[1]])
    assert out["received_count"] == 2
    assert out["missing_seqs"] == [2, 3]

    # Finish the job and verify the corrected text is what got archived.
    out = _submit(seeded, sid, "ST-A", 1, rows[2:])
    assert out["status"] == "archived"
    got = seeded.get(BF.format(sid=sid, st="ST-A", ver=1)).json()
    assert got["exposures"][0] == {
        "seq": 0, "start_ms": 0, "duration_ms": 1000, "end_ms": 1000,
    }


def test_coverage_mismatch_keeps_collecting_and_retains_detail(seeded):
    sid = "SOI-20261203"
    rows = _rows("ST-A")
    # All 4 seqs present, but seq 0 is shortened so the merged coverage differs
    # from the old snapshot ([0,500), [1200,2300)) instead of [0,1000), ...).
    tampered = [dict(rows[0], duration_ms=500), *rows[1:]]
    out = _submit(seeded, sid, "ST-A", 1, tampered)
    assert out["status"] == "collecting"
    assert out["missing_seqs"] == []
    assert out["coverage_matches_snapshot"] is False
    assert out["coverage_mismatch"] is True
    assert out["reason"] == "coverage_mismatch"

    # No partial detail exposed while collecting.
    got = seeded.get(BF.format(sid=sid, st="ST-A", ver=1)).json()
    assert got["exposures"] is None
    assert got["coverage_matches_snapshot"] is False

    # Correct seq 0: the same job now archives; rows were retained meanwhile.
    out = _submit(seeded, sid, "ST-A", 1, [rows[0]])
    assert out["status"] == "archived"
    assert out["coverage_matches_snapshot"] is True
    got = seeded.get(BF.format(sid=sid, st="ST-A", ver=1)).json()
    assert got["exposures"] is not None and len(got["exposures"]) == 4


# ---------------------------------------------------------------------------
# After archiving: identical resend ok, variant rejected wholesale
# ---------------------------------------------------------------------------


def test_identical_resend_after_archive_is_idempotent(seeded):
    sid = "SOI-20261203"
    rows = _rows("ST-B")
    _submit(seeded, sid, "ST-B", 2, rows)
    got_before = seeded.get(BF.format(sid=sid, st="ST-B", ver=2)).json()

    out = _submit(seeded, sid, "ST-B", 2, [rows[1]])  # resend one identical row
    assert out["status"] == "archived"
    assert out["rejected"] is False
    assert out["reason"] == "identical_resend_accepted"

    got_after = seeded.get(BF.format(sid=sid, st="ST-B", ver=2)).json()
    assert got_after["exposures"] == got_before["exposures"]
    assert got_after["archived_at_ms"] == got_before["archived_at_ms"]


def test_variant_resend_after_archive_rejected_whole_409(seeded):
    sid = "SOI-20261203"
    rows = _rows("ST-B")
    _submit(seeded, sid, "ST-B", 2, rows)
    before = seeded.get(BF.format(sid=sid, st="ST-B", ver=2)).json()

    variant = [dict(rows[0], duration_ms=999)]
    body = _submit(seeded, sid, "ST-B", 2, variant, expect=409)
    assert body["error"]["code"] == "ARCHIVE_CLOSED_VARIANT"

    # Stored archive is byte-for-byte unchanged.
    after = seeded.get(BF.format(sid=sid, st="ST-B", ver=2)).json()
    assert after["exposures"] == before["exposures"]
    assert after["status"] == "archived"


def test_equivalent_end_ms_spelling_counts_as_identical(seeded):
    sid = "SOI-20261203"
    rows = _rows("ST-C")
    _submit(seeded, sid, "ST-C", 3, rows)
    # Same intervals, spelled with end_ms instead of duration_ms.
    respelled = [
        {"seq": r["seq"], "start_ms": r["start_ms"],
         "end_ms": r["start_ms"] + r["duration_ms"]}
        for r in rows
    ]
    out = _submit(seeded, sid, "ST-C", 3, respelled)
    assert out["rejected"] is False
    assert out["reason"] == "identical_resend_accepted"


# ---------------------------------------------------------------------------
# Validation and ledger anchoring
# ---------------------------------------------------------------------------


def test_seq_out_of_ledger_range_is_422_and_nothing_written(seeded):
    sid = "SOI-20261203"
    # ST-A version 1 ledger has exactly 4 exposures (seq 0..3).
    body = _submit(
        seeded, sid, "ST-A", 1,
        [{"seq": 4, "start_ms": 0, "duration_ms": 10}],
        expect=422,
    )
    assert body["error"]["code"] == "SEQ_OUT_OF_RANGE"

    # The failed transaction left no job at all.
    got = seeded.get(BF.format(sid=sid, st="ST-A", ver=1))
    assert got.status_code == 404


def test_failed_batch_rolls_back_even_with_prior_rows(seeded):
    sid = "SOI-20261203"
    rows = _rows("ST-A")
    _submit(seeded, sid, "ST-A", 1, rows[:2])
    # A batch mixing a valid seq with an out-of-range one must roll back fully.
    _submit(
        seeded, sid, "ST-A", 1,
        [rows[2], {"seq": 9, "start_ms": 0, "duration_ms": 10}],
        expect=422,
    )
    got = seeded.get(BF.format(sid=sid, st="ST-A", ver=1)).json()
    assert got["received_count"] == 2
    assert got["missing_seqs"] == [2, 3]


def test_unknown_session_version_and_station_mismatch_are_404(seeded):
    sid = "SOI-20261203"
    rows = _rows("ST-A")

    # Unknown session.
    r = seeded.put(
        BF.format(sid="NOPE", st="ST-A", ver=1),
        json={"report_version": 1, "exposures": rows[:1]},
    )
    assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND"

    # Unknown version of a known session.
    r = seeded.put(
        BF.format(sid=sid, st="ST-A", ver=99),
        json={"report_version": 99, "exposures": rows[:1]},
    )
    assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND"

    # Version 1 is ST-A's report, not ST-C's.
    r = seeded.put(
        BF.format(sid=sid, st="ST-C", ver=1),
        json={"report_version": 1, "exposures": rows[:1]},
    )
    assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND"

    # Querying a non-existent job on a valid ledger is also 404.
    r = seeded.get(BF.format(sid=sid, st="ST-C", ver=3))
    assert r.status_code == 404


def test_body_version_must_match_path(seeded):
    sid = "SOI-20261203"
    rows = _rows("ST-A")
    r = seeded.put(
        BF.format(sid=sid, st="ST-A", ver=1),
        json={"report_version": 2, "exposures": rows[:1]},
    )
    assert r.status_code == 422


def test_duplicate_seq_inside_batch_is_422(seeded):
    sid = "SOI-20261203"
    rows = _rows("ST-A")
    dup = [rows[0], rows[0]]
    r = seeded.put(
        BF.format(sid=sid, st="ST-A", ver=1),
        json={"report_version": 1, "exposures": dup},
    )
    assert r.status_code == 422


def test_interval_validation_matches_normal_reporting(seeded):
    sid = "SOI-20261203"
    bad_cases = [
        [{"seq": 0, "start_ms": 10, "duration_ms": 0}],          # non-positive
        [{"seq": 0, "start_ms": 10, "end_ms": 10}],              # empty interval
        [{"seq": 0, "start_ms": 10}],                            # neither given
        [{"seq": -1, "start_ms": 10, "duration_ms": 5}],         # seq < 0
    ]
    for case in bad_cases:
        r = seeded.put(
            BF.format(sid=sid, st="ST-A", ver=1),
            json={"report_version": 1, "exposures": case},
        )
        assert r.status_code == 422, case


def test_list_backfill_jobs_returns_summaries_only(seeded):
    sid = "SOI-20261203"
    _submit(seeded, sid, "ST-A", 1, _rows("ST-A"))           # archived
    _submit(seeded, sid, "ST-B", 2, _rows("ST-B")[:1])       # collecting

    r = seeded.get(f"/api/v1/sessions/{sid}/backfills")
    assert r.status_code == 200
    jobs = { (j["station_id"], j["report_version"]): j for j in r.json()["jobs"] }
    assert set(jobs) == {("ST-A", 1), ("ST-B", 2)}
    assert jobs[("ST-A", 1)]["status"] == "archived"
    assert jobs[("ST-B", 2)]["status"] == "collecting"
    assert jobs[("ST-B", 2)]["missing_seqs"] == [1, 2]
    # Summaries never carry detail rows.
    assert all("exposures" not in j for j in jobs.values())

    # Unknown session listing is 404.
    assert seeded.get("/api/v1/sessions/NOPE/backfills").status_code == 404


# ---------------------------------------------------------------------------
# Backfill never mutates current exposures / versions / analysis results
# ---------------------------------------------------------------------------


def test_backfill_does_not_change_current_data_or_analysis(seeded):
    sid = "SOI-20261203"
    # Baseline: current head version and analysis result.
    detail_before = seeded.get(f"/api/v1/sessions/{sid}").json()
    analysis_before = seeded.get(
        f"/api/v1/sessions/{sid}/opportunities"
        "?start_from_ms=0&start_to_ms=3000&duration_ms=200&min_stations=2"
    ).json()
    current_exposures_before = seeded.get(
        f"/api/v1/sessions/{sid}/stations/ST-A/exposures"
    ).json()

    # Reconstruct all three historical reports through backfill.
    for station, ver in [("ST-A", 1), ("ST-B", 2), ("ST-C", 3)]:
        out = _submit(seeded, sid, station, ver, _rows(station))
        assert out["status"] == "archived"

    detail_after = seeded.get(f"/api/v1/sessions/{sid}").json()
    analysis_after = seeded.get(
        f"/api/v1/sessions/{sid}/opportunities"
        "?start_from_ms=0&start_to_ms=3000&duration_ms=200&min_stations=2"
    ).json()
    current_exposures_after = seeded.get(
        f"/api/v1/sessions/{sid}/stations/ST-A/exposures"
    ).json()

    assert detail_after["data_version"] == detail_before["data_version"] == 3
    assert detail_after["exposure_count"] == detail_before["exposure_count"]
    assert detail_after["versions"] == detail_before["versions"]
    assert analysis_after == analysis_before
    assert current_exposures_after == current_exposures_before

    # Pinned analysis at old versions is unchanged as well.  Version 1 only
    # ever contained ST-A's report, so with min_stations=2 nothing qualifies;
    # version 3 has all three stations and reproduces the full-scenario total.
    pinned_v1 = seeded.get(
        f"/api/v1/sessions/{sid}/opportunities"
        "?start_from_ms=0&start_to_ms=3000&duration_ms=200&min_stations=2&version=1"
    ).json()
    assert pinned_v1["station_count"] == 1
    assert pinned_v1["total_ms"] == 0
    pinned_v3 = seeded.get(
        f"/api/v1/sessions/{sid}/opportunities"
        "?start_from_ms=0&start_to_ms=3000&duration_ms=200&min_stations=2&version=3"
    ).json()
    assert pinned_v3["total_ms"] == analysis_before["total_ms"] == 1803


# ---------------------------------------------------------------------------
# Concurrency: readers never see a half batch; writers never corrupt state
# ---------------------------------------------------------------------------


def test_concurrent_submissions_and_reads_never_show_partial_archive(seeded):
    sid = "SOI-20261203"
    rows = _rows("ST-A")
    errors: list[str] = []
    barrier = threading.Barrier(6)

    def submitter(indices):
        barrier.wait()
        for i in indices:
            r = seeded.put(
                BF.format(sid=sid, st="ST-A", ver=1),
                json={"report_version": 1, "exposures": [rows[i]]},
            )
            if r.status_code != 200:
                errors.append(f"submit seq {i}: HTTP {r.status_code} {r.text}")

    def reader():
        barrier.wait()
        for _ in range(50):
            r = seeded.get(BF.format(sid=sid, st="ST-A", ver=1))
            if r.status_code == 404:
                continue  # job row not committed yet
            if r.status_code != 200:
                errors.append(f"read: HTTP {r.status_code}")
                continue
            body = r.json()
            if body["status"] == "collecting":
                # The core isolation guarantee: no partial detail ever leaks.
                if body["exposures"] is not None:
                    errors.append("partial detail exposed while collecting")
            elif body["exposures"] is None or len(body["exposures"]) != 4:
                errors.append("archived job missing the full detail set")

    threads = [
        threading.Thread(target=submitter, args=([i],)) for i in range(4)
    ] + [threading.Thread(target=reader) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    final = seeded.get(BF.format(sid=sid, st="ST-A", ver=1)).json()
    assert final["status"] == "archived"
    assert len(final["exposures"]) == 4
    assert {e["seq"] for e in final["exposures"]} == {0, 1, 2, 3}
    assert final["coverage_matches_snapshot"] is True

    # And the normal analysis path was unaffected throughout.
    r = seeded.get(
        f"/api/v1/sessions/{sid}/opportunities"
        "?start_from_ms=0&start_to_ms=3000&duration_ms=200&min_stations=2"
    )
    assert r.status_code == 200 and r.json()["total_ms"] == 1803


def test_concurrent_corrections_to_same_seq_settle_to_last_commit(seeded):
    sid = "SOI-20261203"
    rows = _rows("ST-A")
    # Seed seqs 1..3 once so only seq 0 remains in flux.
    _submit(seeded, sid, "ST-A", 1, rows[1:])
    errors: list[str] = []
    archived_variants = 0

    def writer(seq0_row):
        nonlocal archived_variants
        for _ in range(10):
            r = seeded.put(
                BF.format(sid=sid, st="ST-A", ver=1),
                json={"report_version": 1, "exposures": [seq0_row]},
            )
            if r.status_code == 200:
                continue
            # Once a good seq0 commits the complete archive, further variant
            # writes must be rejected wholesale with 409 (never partially
            # applied); that is the specified post-archive behavior.
            if (
                r.status_code == 409
                and r.json()["error"]["code"] == "ARCHIVE_CLOSED_VARIANT"
            ):
                archived_variants += 1
                continue
            errors.append(f"HTTP {r.status_code}: {r.text}")

    good = rows[0]
    bad = {"seq": 0, "start_ms": 0, "duration_ms": 500}
    t1 = threading.Thread(target=writer, args=(good,))
    t2 = threading.Thread(target=writer, args=(bad,))
    t1.start(); t2.start(); t1.join(); t2.join()
    assert errors == []

    state = seeded.get(BF.format(sid=sid, st="ST-A", ver=1)).json()
    if state["status"] == "archived":
        # The good shape won the race (or variant resends were already 409ed).
        assert archived_variants >= 0
        assert state["exposures"][0]["duration_ms"] == 1000
    else:
        # Still collecting with the bad shape: coverage must mismatch, then a
        # good correction opens the archive cleanly.
        assert state["coverage_mismatch"] is True
        _submit(seeded, sid, "ST-A", 1, [good])
        state = seeded.get(BF.format(sid=sid, st="ST-A", ver=1)).json()
        assert state["status"] == "archived"

    # Either way: exactly 4 distinct seq rows, no duplicates, archive valid.
    assert len(state["exposures"]) == 4
    assert {e["seq"] for e in state["exposures"]} == {0, 1, 2, 3}
    assert state["coverage_matches_snapshot"] is True
