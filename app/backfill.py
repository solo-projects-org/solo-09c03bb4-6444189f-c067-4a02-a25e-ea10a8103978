"""Historical backfill use cases.

A backfill job reconstructs, for one ``(session, station, report_version)``,
the ORIGINAL per-seq exposure detail that the old system only kept after
merging into coverage.  The archivist submits detail rows in batches; every
row carries its original ledger seq (starting at 0).

Rules enforced here
-------------------
* The job is keyed by the station's OWN submitted report version.  That
  version must exist in the old ``data_versions`` ledger, and its
  ``exposure_count`` is the authoritative ledger size: all seqs
  ``[0, exposure_count)`` must be collected before the archive can open.
* Re-sending the same seq upserts the row: corrections before archiving are
  allowed and never double-count.  Seqs outside the ledger range are rejected
  before anything is written.
* The archive opens (``collecting -> archived``) only when every ledger seq is
  present AND the coverage merged from the collected detail equals the
  station's old ``coverage_snapshot`` at that version.  Otherwise the job
  stays ``collecting`` and only the missing-seq / coverage-mismatch status is
  reported; received rows are retained for later correction.
* After archiving, an identical resend is accepted as a no-op; ANY differing
  text is rejected wholesale (409) without touching stored rows.
* Backfill data lives in dedicated tables.  Nothing here writes to
  sessions/exposures/coverage/data_versions/coverage_snapshot, so current
  exposures, version numbers and past analysis results are never changed.
* All writes run in one ``BEGIN IMMEDIATE`` transaction and all reads in one
  deferred read transaction, so concurrent submitters and archive readers can
  never observe a half-applied batch or a partial detail set.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .coverage import merge_half_open
from .schemas import BackfillExposureIn
from .service import NotFoundError, now_ms

JOB_COLLECTING = "collecting"
JOB_ARCHIVED = "archived"


class BackfillSeqError(Exception):
    """A submitted seq is outside the ledger range [0, expected_count)."""


class ArchivedVariantError(Exception):
    """A resend after archiving differs from the stored text."""


def _normalize(items: list[BackfillExposureIn]) -> list[tuple[int, int, int, int]]:
    return [
        (item.seq, item.start_ms, item.duration_resolved, item.end_resolved)
        for item in items
    ]


def _load_ledger(
    conn: sqlite3.Connection,
    session_id: str,
    station_id: str,
    report_version: int,
) -> tuple[int, list[tuple[int, int]]]:
    """Return (expected_count, old snapshot coverage) for the report version.

    Raises NotFoundError when the session/version is unknown or the version
    belongs to a different station (the tuple itself is then not a report of
    this station).
    """
    sess = conn.execute(
        "SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)
    ).fetchone()
    if sess is None:
        raise NotFoundError(
            f"session {session_id!r} does not exist; report exposures first"
        )
    vrow = conn.execute(
        "SELECT station_id, exposure_count FROM data_versions "
        "WHERE session_id = ? AND version = ?",
        (session_id, report_version),
    ).fetchone()
    if vrow is None:
        raise NotFoundError(
            f"report version {report_version} of session {session_id!r} "
            "does not exist in the version ledger"
        )
    if vrow["station_id"] != station_id:
        raise NotFoundError(
            f"report version {report_version} of session {session_id!r} belongs "
            f"to station {vrow['station_id']!r}, not {station_id!r}"
        )
    expected_count = int(vrow["exposure_count"])

    snap_rows = conn.execute(
        "SELECT start_ms, end_ms FROM coverage_snapshot "
        "WHERE session_id = ? AND version = ? AND station_id = ? "
        "ORDER BY seg_index",
        (session_id, report_version, station_id),
    ).fetchall()
    snapshot = [(int(r["start_ms"]), int(r["end_ms"])) for r in snap_rows]
    return expected_count, snapshot


def _load_job(
    conn: sqlite3.Connection,
    session_id: str,
    station_id: str,
    report_version: int,
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM backfill_jobs WHERE session_id = ? AND station_id = ? "
        "AND report_version = ?",
        (session_id, station_id, report_version),
    ).fetchone()


def _load_detail_rows(
    conn: sqlite3.Connection,
    session_id: str,
    station_id: str,
    report_version: int,
) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT seq, start_ms, duration_ms, end_ms FROM backfill_exposures "
        "WHERE session_id = ? AND station_id = ? AND report_version = ? "
        "ORDER BY seq",
        (session_id, station_id, report_version),
    ).fetchall()


def _evaluate(
    rows: list[sqlite3.Row],
    expected_count: int,
    snapshot: list[tuple[int, int]],
) -> dict[str, Any]:
    """Compute collection progress and the coverage cross-check."""
    received_seqs = sorted(int(r["seq"]) for r in rows)
    missing_seqs = sorted(set(range(expected_count)) - set(received_seqs))
    merged = merge_half_open(
        [(int(r["start_ms"]), int(r["end_ms"])) for r in rows]
    )
    coverage_matches = merged == snapshot
    complete = not missing_seqs
    return {
        "received_seqs": received_seqs,
        "missing_seqs": missing_seqs,
        "merged_coverage": merged,
        "coverage_matches_snapshot": coverage_matches,
        "complete": complete,
    }


def submit_backfill_batch(
    conn: sqlite3.Connection,
    session_id: str,
    station_id: str,
    report_version: int,
    items: list[BackfillExposureIn],
) -> dict[str, Any]:
    """Upsert one batch of backfilled detail and re-evaluate the job.

    Returns the job view after the batch.  Raises NotFoundError (404) for an
    unknown session/version, BackfillSeqError (422) for seqs outside the
    ledger range and ArchivedVariantError (409) when an archived job receives
    differing text; in the error cases nothing is written.
    """
    normalized = _normalize(items)
    ts = now_ms()
    upserted_seqs = sorted(seq for seq, _s, _d, _e in normalized)

    try:
        conn.execute("BEGIN IMMEDIATE")

        expected_count, snapshot = _load_ledger(
            conn, session_id, station_id, report_version
        )
        if expected_count == 0:
            raise BackfillSeqError(
                "the ledger records 0 exposures for this report version: "
                "there is no detail to backfill"
            )
        out_of_range = [seq for seq in upserted_seqs if seq >= expected_count]
        if out_of_range:
            raise BackfillSeqError(
                f"seq values {out_of_range} are outside the ledger range "
                f"[0, {expected_count - 1}] for report version {report_version}"
            )

        job = _load_job(conn, session_id, station_id, report_version)
        if job is not None and job["status"] == JOB_ARCHIVED:
            stored = {
                int(r["seq"]): (int(r["start_ms"]), int(r["end_ms"]))
                for r in _load_detail_rows(
                    conn, session_id, station_id, report_version
                )
            }
            incoming = {seq: (start, end) for seq, start, _d, end in normalized}
            # Identical resend (may be a partial re-send of archived rows):
            # every incoming seq must already exist with the exact same
            # interval.  Any unknown seq or differing interval is a variant
            # and the whole batch is rejected without touching stored rows.
            variant = any(stored.get(seq) != interval for seq, interval in incoming.items())
            if not variant:
                conn.execute("COMMIT")
                return _job_view(
                    conn,
                    session_id,
                    station_id,
                    report_version,
                    expected_count=expected_count,
                    snapshot=snapshot,
                    rejected=False,
                    reason="identical_resend_accepted",
                    upserted_seqs=upserted_seqs,
                )
            raise ArchivedVariantError(
                "the archive for this report version is already closed; the "
                "resend contains text differing from the stored detail (or a "
                "seq not present in the archive), so the whole batch is "
                "rejected and the archive is unchanged"
            )

        if job is None:
            conn.execute(
                "INSERT INTO backfill_jobs "
                "(session_id, station_id, report_version, expected_count, "
                " status, created_at_ms, updated_at_ms, archived_at_ms) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                (
                    session_id,
                    station_id,
                    report_version,
                    expected_count,
                    JOB_COLLECTING,
                    ts,
                    ts,
                ),
            )

        conn.executemany(
            "INSERT INTO backfill_exposures "
            "(session_id, station_id, report_version, seq, start_ms, "
            " duration_ms, end_ms, updated_at_ms) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(session_id, station_id, report_version, seq) DO UPDATE SET "
            " start_ms = excluded.start_ms, duration_ms = excluded.duration_ms, "
            " end_ms = excluded.end_ms, updated_at_ms = excluded.updated_at_ms",
            [
                (
                    session_id,
                    station_id,
                    report_version,
                    seq,
                    start,
                    duration,
                    end,
                    ts,
                )
                for seq, start, duration, end in normalized
            ],
        )

        rows = _load_detail_rows(conn, session_id, station_id, report_version)
        state = _evaluate(rows, expected_count, snapshot)
        new_status = JOB_COLLECTING
        archived_at = None
        if state["complete"] and state["coverage_matches_snapshot"]:
            new_status = JOB_ARCHIVED
            archived_at = ts
        conn.execute(
            "UPDATE backfill_jobs SET status = ?, updated_at_ms = ?, "
            "archived_at_ms = ? WHERE session_id = ? AND station_id = ? "
            "AND report_version = ?",
            (
                new_status,
                ts,
                archived_at,
                session_id,
                station_id,
                report_version,
            ),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return _job_view(
        conn,
        session_id,
        station_id,
        report_version,
        expected_count=expected_count,
        snapshot=snapshot,
        rejected=False,
        reason=None,
        upserted_seqs=upserted_seqs,
    )


def _job_view(
    conn: sqlite3.Connection,
    session_id: str,
    station_id: str,
    report_version: int,
    expected_count: int,
    snapshot: list[tuple[int, int]],
    rejected: bool,
    reason: str | None,
    upserted_seqs: list[int],
) -> dict[str, Any]:
    """Read back the committed job state for a submission response."""
    conn.execute("BEGIN")
    try:
        job = _load_job(conn, session_id, station_id, report_version)
        rows = _load_detail_rows(conn, session_id, station_id, report_version)
    finally:
        conn.execute("COMMIT")
    assert job is not None
    state = _evaluate(rows, expected_count, snapshot)
    if reason is None:
        if job["status"] == JOB_ARCHIVED:
            reason = "archived"
        elif not state["complete"]:
            reason = "missing_seqs"
        else:
            reason = "coverage_mismatch"
    return {
        "session_id": session_id,
        "station_id": station_id,
        "report_version": report_version,
        "status": job["status"],
        "expected_count": expected_count,
        "received_count": len(state["received_seqs"]),
        "missing_seqs": state["missing_seqs"],
        "coverage_matches_snapshot": state["coverage_matches_snapshot"],
        "coverage_mismatch": state["complete"]
        and not state["coverage_matches_snapshot"],
        "rejected": rejected,
        "reason": reason,
        "upserted_seqs": upserted_seqs,
        "received_seqs": state["received_seqs"],
    }


def get_backfill_archive(
    conn: sqlite3.Connection,
    session_id: str,
    station_id: str,
    report_version: int,
) -> dict[str, Any]:
    """Return one backfill job.

    Full detail is exposed only when the job is archived; a collecting job
    reports progress (received/missing seqs, coverage match) but never the
    partial detail rows.
    """
    # One deferred read transaction: every SELECT sees the same committed
    # snapshot, even while a writer is committing another batch concurrently.
    conn.execute("BEGIN")
    try:
        job = _load_job(conn, session_id, station_id, report_version)
        if job is None:
            # Still validate the ledger so unknown reports answer 404 rather
            # than looking like empty backfill jobs.
            _load_ledger(conn, session_id, station_id, report_version)
            raise NotFoundError(
                f"no backfill job exists for session {session_id!r}, station "
                f"{station_id!r}, report version {report_version}"
            )
        expected_count = int(job["expected_count"])
        _expected, snapshot = _load_ledger(
            conn, session_id, station_id, report_version
        )
        rows = _load_detail_rows(conn, session_id, station_id, report_version)
        state = _evaluate(rows, expected_count, snapshot)
        view = {
            "session_id": session_id,
            "station_id": station_id,
            "report_version": report_version,
            "status": job["status"],
            "expected_count": expected_count,
            "received_count": len(state["received_seqs"]),
            "missing_seqs": state["missing_seqs"],
            "coverage_matches_snapshot": state["coverage_matches_snapshot"],
            "created_at_ms": int(job["created_at_ms"]),
            "updated_at_ms": int(job["updated_at_ms"]),
            "archived_at_ms": (
                int(job["archived_at_ms"])
                if job["archived_at_ms"] is not None
                else None
            ),
            "exposures": None,
            "reason": None,
        }
        if job["status"] == JOB_ARCHIVED:
            view["exposures"] = [
                {
                    "seq": int(r["seq"]),
                    "start_ms": int(r["start_ms"]),
                    "duration_ms": int(r["duration_ms"]),
                    "end_ms": int(r["end_ms"]),
                }
                for r in rows
            ]
            view["reason"] = "archived"
        elif not state["complete"]:
            view["reason"] = "missing_seqs"
        else:
            view["reason"] = "coverage_mismatch"
        return view
    finally:
        conn.execute("COMMIT")


def list_backfill_jobs(
    conn: sqlite3.Connection, session_id: str
) -> list[dict[str, Any]]:
    """List backfill jobs of one session (summaries only; never detail rows)."""
    conn.execute("BEGIN")
    try:
        sess = conn.execute(
            "SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if sess is None:
            raise NotFoundError(
                f"session {session_id!r} does not exist; report exposures first"
            )
        job_rows = conn.execute(
            "SELECT * FROM backfill_jobs WHERE session_id = ? "
            "ORDER BY station_id, report_version",
            (session_id,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for job in job_rows:
            station_id = job["station_id"]
            report_version = int(job["report_version"])
            expected_count = int(job["expected_count"])
            _expected, snapshot = _load_ledger(
                conn, session_id, station_id, report_version
            )
            rows = _load_detail_rows(
                conn, session_id, station_id, report_version
            )
            state = _evaluate(rows, expected_count, snapshot)
            out.append(
                {
                    "session_id": session_id,
                    "station_id": station_id,
                    "report_version": report_version,
                    "status": job["status"],
                    "expected_count": expected_count,
                    "received_count": len(state["received_seqs"]),
                    "missing_seqs": state["missing_seqs"],
                    "coverage_matches_snapshot": state["coverage_matches_snapshot"],
                    "created_at_ms": int(job["created_at_ms"]),
                    "updated_at_ms": int(job["updated_at_ms"]),
                    "archived_at_ms": (
                        int(job["archived_at_ms"])
                        if job["archived_at_ms"] is not None
                        else None
                    ),
                }
            )
        return out
    finally:
        conn.execute("COMMIT")
