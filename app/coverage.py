"""Core interval math for multi-station dimming opportunity analysis.

Time convention (all times/durations are integer milliseconds):

* Exposure and dimming intervals are half-open ``[start_ms, end_ms)``:
  the start instant is included, the end instant is excluded.
* The analyst's candidate start range is a CLOSED integer interval
  ``[start_from_ms, start_to_ms]`` (both endpoints are candidate starts).
* A station seamlessly records a dimming ``[x, x + duration_ms)`` iff one of
  its merged coverage segments ``[c, e)`` satisfies ``c <= x`` and
  ``x + duration_ms <= e``.  Adjacent or overlapping exposures of the SAME
  station are merged; different stations are never chained together.

The sweep is event-based and runs in O(N log N) time; it never iterates over
individual millisecond points.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Iterable, Sequence

# A half-open interval [start, end) in integer milliseconds.
Interval = tuple[int, int]


def merge_half_open(intervals: Iterable[Interval]) -> list[Interval]:
    """Merge half-open intervals that overlap or touch (are adjacent).

    ``[a, b)`` followed by ``[b, c)`` has no gap and merges into ``[a, c)``
    because the end of the first is excluded while the start of the second is
    included at the same millisecond boundary.
    """
    cleaned = [(int(s), int(e)) for s, e in intervals if e > s]
    cleaned.sort(key=lambda iv: (iv[0], iv[1]))

    merged: list[list[int]] = []
    for start, end in cleaned:
        if not merged or start > merged[-1][1]:
            # Disjoint (there is a real gap: start is strictly after the
            # current merged end).
            merged.append([start, end])
        elif end > merged[-1][1]:
            # Overlap or adjacency (start <= current_end): extend.
            merged[-1][1] = end
    return [(start, end) for start, end in merged]


def start_window_for_segment(
    segment: Interval, duration_ms: int
) -> tuple[int, int] | None:
    """Closed integer window of dimming starts fully covered by one segment.

    For a merged coverage segment ``[c, e)`` and dimming duration ``D``, a
    start ``x`` works iff ``c <= x`` and ``x + D <= e``, i.e.
    ``x in [c, e - D]`` as a closed integer range.  Returns ``None`` when the
    segment is shorter than the dimming duration.
    """
    c, e = segment
    lo = c
    hi = e - duration_ms
    if lo > hi:
        return None
    return lo, hi


def qualifying_start_runs(
    station_segments: Sequence[Sequence[Interval]],
    start_from_ms: int,
    start_to_ms: int,
    duration_ms: int,
    min_stations: int,
) -> list[tuple[int, int]]:
    """Find maximal CLOSED integer runs of qualifying start milliseconds.

    Parameters
    ----------
    station_segments:
        One list of merged half-open coverage segments per distinct station.
        Each station contributes at most one start window per segment (the
        merged segments of one station are disjoint), so summing event deltas
        counts distinct stations without double counting.
    start_from_ms / start_to_ms:
        Closed candidate-start range, ``start_from_ms <= start_to_ms``.
    duration_ms:
        Positive dimming duration in ms.
    min_stations:
        Minimum number of distinct stations that must fully cover the event
        (``>= 1``).

    Returns
    -------
    list of ``(lo, hi)`` tuples
        Maximal contiguous closed integer ranges of qualifying start values,
        e.g. ``(10, 29)`` means starts 10, 11, ..., 29 all qualify.
    """
    if duration_ms <= 0:
        raise ValueError("duration_ms must be positive")
    if min_stations < 1:
        raise ValueError("min_stations must be at least 1")
    if start_from_ms > start_to_ms:
        raise ValueError("start_from_ms must be <= start_to_ms")

    # Event coordinate -> active-station delta.  A closed start window
    # [lo, hi] is represented on the integer grid as the half-open event
    # span [lo, hi + 1): +1 at lo, -1 at hi + 1.
    events: dict[int, int] = defaultdict(int)
    for segments in station_segments:
        for segment in segments:
            window = start_window_for_segment(segment, duration_ms)
            if window is None:
                continue
            lo, hi = window
            lo = max(lo, start_from_ms)
            hi = min(hi, start_to_ms)
            if lo > hi:
                continue
            events[lo] += 1
            events[hi + 1] -= 1

    if not events:
        return []

    coords = sorted(events)
    runs: list[tuple[int, int]] = []
    active = 0
    run_lo: int | None = None

    for i, point in enumerate(coords):
        # Apply every event at this coordinate before evaluating the count
        # that holds for integer starts x >= point up to the next coordinate.
        active += events[point]
        if active >= min_stations:
            if run_lo is None:
                run_lo = point
        elif run_lo is not None:
            # The new count applies at ``point`` itself, so the qualifying
            # run that began at run_lo ends at point - 1 (closed).
            runs.append((run_lo, point - 1))
            run_lo = None

    if run_lo is not None:  # pragma: no cover - defensive, see note below
        # Every (+1, -1) pair sums to zero, so after the final coordinate the
        # active count is 0 < min_stations and the run is closed in the loop.
        runs.append((run_lo, coords[-1] - 1))

    return runs


def run_to_interval_dict(run: tuple[int, int]) -> dict[str, int]:
    """Convert a closed run ``(lo, hi)`` to the API interval representation.

    The primary fields use the same closed-interval convention as the
    analyst's start range.  ``exclusive_end_ms`` is the half-open boundary
    (``hi + 1``) for consumers that prefer the exposure/dimming convention.
    """
    lo, hi = run
    length_ms = hi - lo + 1
    return {
        "start_ms": lo,
        "end_ms": hi,
        "length_ms": length_ms,
        "exclusive_end_ms": hi + 1,
    }
