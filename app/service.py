"""Application use cases: reporting/correction and analysis."""

from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from typing import Any

from .coverage import qualifying_start_runs, run_to_interval_dict
from .schemas import AnalysisSpec, ExposureIn


class NotFoundError(Exception):
    """Requested session/version does not exist."""


@contextmanager
def read_transaction(conn: sqlite3.Connection):
    """Run read-only use cases inside ONE deferred transaction.

    Connections run in autocommit mode (``isolation_level=None``), so without
    this wrapper two SELECTs in one use case could straddle a concurrent write
    commit and pair a stale head version with newer coverage rows.  A deferred
    ``BEGIN`` makes SQLite (in WAL mode) take one read snapshot at the first
    SELECT and hold it until ``COMMIT``; readers never block writers.
    """
    conn.execute("BEGIN")
    try:
        yield
    finally:
        conn.execute("COMMIT")


def now_ms() -> int:
    return int(time.time() * 1000)


def replace_station_exposures(
    conn: sqlite3.Connection,
    session_id: str,
    station_id: str,
    exposures: list[ExposureIn],
) -> tuple[int, list[tuple[int, int]]]:
    """Fully replace one station's exposures and recompute ONLY its coverage.

    Raw rows, merged coverage, version ledger and the frozen snapshot are all
    written in one ``BEGIN IMMEDIATE`` transaction.  Any failure rolls the
    station (and the whole commit) back, leaving the previous committed data
    observable.  Returns ``(new_data_version, merged_segments)``.
    """
    normalized: list[tuple[int, int, int]] = [
        (e.start_ms, e.duration_resolved, e.end_resolved) for e in exposures
    ]
    # Merge is computed from the validated payload; the same segments are what
    # gets persisted, so stored coverage always matches submitted exposures.
    merged = _merge(normalized)
    ts = now_ms()

    try:
        conn.execute("BEGIN IMMEDIATE")

        conn.execute(
            "INSERT INTO sessions (session_id, created_at_ms, data_version) "
            "VALUES (?, ?, 0) ON CONFLICT(session_id) DO NOTHING",
            (session_id, ts),
        )
        conn.execute(
            "INSERT INTO stations (session_id, station_id, created_at_ms) "
            "VALUES (?, ?, ?) ON CONFLICT(session_id, station_id) DO NOTHING",
            (session_id, station_id, ts),
        )

        # Full correction: drop this station's old raw rows and coverage only.
        conn.execute(
            "DELETE FROM exposures WHERE session_id = ? AND station_id = ?",
            (session_id, station_id),
        )
        conn.executemany(
            "INSERT INTO exposures "
            "(session_id, station_id, start_ms, duration_ms, end_ms, seq) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (session_id, station_id, start, duration, end, seq)
                for seq, (start, duration, end) in enumerate(normalized)
            ],
        )

        conn.execute(
            "DELETE FROM coverage WHERE session_id = ? AND station_id = ?",
            (session_id, station_id),
        )
        conn.executemany(
            "INSERT INTO coverage "
            "(session_id, station_id, seg_index, start_ms, end_ms) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (session_id, station_id, seg_index, start, end)
                for seg_index, (start, end) in enumerate(merged)
            ],
        )

        row = conn.execute(
            "SELECT data_version FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        new_version = int(row["data_version"]) + 1

        conn.execute(
            "UPDATE sessions SET data_version = ? WHERE session_id = ?",
            (new_version, session_id),
        )
        conn.execute(
            "INSERT INTO data_versions "
            "(session_id, version, station_id, committed_at_ms, "
            " exposure_count, coverage_segment_count) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                session_id,
                new_version,
                station_id,
                ts,
                len(normalized),
                len(merged),
            ),
        )

        # Freeze the ENTIRE session coverage at this version so later
        # parameter re-checks can pin exactly this committed dataset.
        conn.execute(
            "DELETE FROM coverage_snapshot WHERE session_id = ? AND version = ?",
            (session_id, new_version),
        )
        conn.execute(
            "INSERT INTO coverage_snapshot "
            "(session_id, version, station_id, seg_index, start_ms, end_ms) "
            "SELECT session_id, ?, station_id, seg_index, start_ms, end_ms "
            "FROM coverage WHERE session_id = ?",
            (new_version, session_id),
        )

        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return new_version, merged


def _merge(normalized: list[tuple[int, int, int]]) -> list[tuple[int, int]]:
    # Local import keeps the algorithm module the single source of truth.
    from .coverage import merge_half_open

    return merge_half_open([(start, end) for start, _duration, end in normalized])


def _load_coverage(
    conn: sqlite3.Connection, session_id: str, version: int | None
) -> tuple[int, int, bool, dict[str, list[tuple[int, int]]], int]:
    """Load the coverage substrate for one committed version.

    Returns ``(head_version, served_version, pinned, groups, segment_count)``.
    All rows are fetched in a single SELECT, so one analysis (or a whole batch)
    reads one consistent committed dataset and never reads raw exposure detail.
    """
    sess = conn.execute(
        "SELECT data_version FROM sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    if sess is None:
        raise NotFoundError(
            f"session {session_id!r} does not exist; report exposures first"
        )
    head_version = int(sess["data_version"])

    if version is not None:
        vrow = conn.execute(
            "SELECT 1 FROM data_versions WHERE session_id = ? AND version = ?",
            (session_id, version),
        ).fetchone()
        if vrow is None:
            raise NotFoundError(
                f"version {version} of session {session_id!r} does not exist"
            )
        rows = conn.execute(
            "SELECT station_id, start_ms, end_ms FROM coverage_snapshot "
            "WHERE session_id = ? AND version = ? "
            "ORDER BY station_id, seg_index",
            (session_id, version),
        ).fetchall()
        served_version = version
        pinned = True
    else:
        rows = conn.execute(
            "SELECT station_id, start_ms, end_ms FROM coverage "
            "WHERE session_id = ? ORDER BY station_id, seg_index",
            (session_id,),
        ).fetchall()
        served_version = head_version
        pinned = False

    groups: dict[str, list[tuple[int, int]]] = {}
    for r in rows:
        groups.setdefault(r["station_id"], []).append(
            (int(r["start_ms"]), int(r["end_ms"]))
        )
    return head_version, served_version, pinned, groups, len(rows)


def run_analysis(
    conn: sqlite3.Connection,
    session_id: str,
    spec: AnalysisSpec,
    version: int | None = None,
) -> dict[str, Any]:
    """Compute qualifying runs for one parameter set from committed coverage."""
    with read_transaction(conn):
        head, served, pinned, groups, segment_count = _load_coverage(
            conn, session_id, version
        )
        runs = qualifying_start_runs(
            list(groups.values()),
            spec.start_from_ms,
            spec.start_to_ms,
            spec.duration_ms,
            spec.min_stations,
        )
        intervals = [run_to_interval_dict(run) for run in runs]
        total_ms = sum(item["length_ms"] for item in intervals)
        return {
            "session_id": session_id,
            "head_version": head,
            "served_version": served,
            "pinned": pinned,
            "params": spec.model_dump(),
            "station_count": len(groups),
            "coverage_segment_count": segment_count,
            "candidate_start_count": spec.start_to_ms - spec.start_from_ms + 1,
            "intervals": intervals,
            "total_ms": total_ms,
            "qualified_start_count": total_ms,
        }


def run_analysis_batch(
    conn: sqlite3.Connection,
    session_id: str,
    specs: list[AnalysisSpec],
    version: int | None = None,
) -> dict[str, Any]:
    """Run many parameter re-checks against a single coverage read/snapshot."""
    with read_transaction(conn):
        head, served, pinned, groups, segment_count = _load_coverage(
            conn, session_id, version
        )
        results: list[dict[str, Any]] = []
        for spec in specs:
            runs = qualifying_start_runs(
                list(groups.values()),
                spec.start_from_ms,
                spec.start_to_ms,
                spec.duration_ms,
                spec.min_stations,
            )
            intervals = [run_to_interval_dict(run) for run in runs]
            total_ms = sum(item["length_ms"] for item in intervals)
            results.append(
                {
                    "session_id": session_id,
                    "head_version": head,
                    "served_version": served,
                    "pinned": pinned,
                    "params": spec.model_dump(),
                    "station_count": len(groups),
                    "coverage_segment_count": segment_count,
                    "candidate_start_count": spec.start_to_ms - spec.start_from_ms + 1,
                    "intervals": intervals,
                    "total_ms": total_ms,
                    "qualified_start_count": total_ms,
                }
            )
        return {
            "session_id": session_id,
            "head_version": head,
            "served_version": served,
            "pinned": pinned,
            "results": results,
        }


# ---------------------------------------------------------------------------
# Read-model helpers for inspection / listing
# ---------------------------------------------------------------------------

def list_sessions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    with read_transaction(conn):
        rows = conn.execute(
            """
            SELECT s.session_id, s.created_at_ms, s.data_version,
                   COALESCE(v.updated_at_ms, s.created_at_ms) AS updated_at_ms,
                   (SELECT COUNT(*) FROM stations st WHERE st.session_id = s.session_id)
                       AS station_count,
                   (SELECT COUNT(*) FROM exposures e WHERE e.session_id = s.session_id)
                       AS exposure_count,
                   (SELECT COUNT(*) FROM coverage c WHERE c.session_id = s.session_id)
                       AS coverage_segment_count
            FROM sessions s
            LEFT JOIN (
                SELECT session_id, MAX(committed_at_ms) AS updated_at_ms
                FROM data_versions GROUP BY session_id
            ) v ON v.session_id = s.session_id
            ORDER BY s.created_at_ms, s.session_id
            """
        ).fetchall()
        return [dict(r) for r in rows]


def get_session_detail(conn: sqlite3.Connection, session_id: str) -> dict[str, Any] | None:
    with read_transaction(conn):
        summary = conn.execute(
            """
            SELECT s.session_id, s.created_at_ms, s.data_version,
                   COALESCE(v.updated_at_ms, s.created_at_ms) AS updated_at_ms,
                   (SELECT COUNT(*) FROM stations st WHERE st.session_id = s.session_id)
                       AS station_count,
                   (SELECT COUNT(*) FROM exposures e WHERE e.session_id = s.session_id)
                       AS exposure_count,
                   (SELECT COUNT(*) FROM coverage c WHERE c.session_id = s.session_id)
                       AS coverage_segment_count
            FROM sessions s
            LEFT JOIN (
                SELECT session_id, MAX(committed_at_ms) AS updated_at_ms
                FROM data_versions GROUP BY session_id
            ) v ON v.session_id = s.session_id
            WHERE s.session_id = ?
            """,
            (session_id,),
        ).fetchone()
        if summary is None:
            return None

        stations = conn.execute(
            """
            SELECT st.station_id,
                   (SELECT COUNT(*) FROM exposures e
                     WHERE e.session_id = st.session_id AND e.station_id = st.station_id)
                       AS exposure_count,
                   (SELECT COUNT(*) FROM coverage c
                     WHERE c.session_id = st.session_id AND c.station_id = st.station_id)
                       AS coverage_segment_count
            FROM stations st WHERE st.session_id = ? ORDER BY st.station_id
            """,
            (session_id,),
        ).fetchall()
        versions = conn.execute(
            """
            SELECT version, station_id, committed_at_ms, exposure_count,
                   coverage_segment_count
            FROM data_versions WHERE session_id = ? ORDER BY version
            """,
            (session_id,),
        ).fetchall()

        detail = dict(summary)
        detail["stations"] = [dict(r) for r in stations]
        detail["versions"] = [dict(r) for r in versions]
        return detail


def list_exposures(
    conn: sqlite3.Connection, session_id: str, station_id: str
) -> list[dict[str, Any]]:
    with read_transaction(conn):
        rows = conn.execute(
            "SELECT seq, start_ms, duration_ms, end_ms FROM exposures "
            "WHERE session_id = ? AND station_id = ? ORDER BY seq, start_ms",
            (session_id, station_id),
        ).fetchall()
        return [dict(r) for r in rows]


def list_coverage(
    conn: sqlite3.Connection, session_id: str, station_id: str
) -> list[dict[str, Any]]:
    with read_transaction(conn):
        rows = conn.execute(
            "SELECT seg_index, start_ms, end_ms FROM coverage "
            "WHERE session_id = ? AND station_id = ? ORDER BY seg_index",
            (session_id, station_id),
        ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["length_ms"] = int(r["end_ms"]) - int(r["start_ms"])
            out.append(item)
        return out


def list_versions(conn: sqlite3.Connection, session_id: str) -> list[dict[str, Any]]:
    with read_transaction(conn):
        rows = conn.execute(
            "SELECT version, station_id, committed_at_ms, exposure_count, "
            "coverage_segment_count FROM data_versions "
            "WHERE session_id = ? ORDER BY version",
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]
