"""Unit tests for the event-sweep algorithm, including a brute-force cross-check."""

from __future__ import annotations

import random

import pytest

from app.coverage import merge_half_open, qualifying_start_runs


def test_merge_overlap_adjacent_and_disjoint():
    # Overlapping + touching (adjacent) intervals all merge into [0, 2300).
    assert merge_half_open(
        [(0, 1000), (500, 1100), (1000, 1200), (1200, 2300)]
    ) == [(0, 2300)]
    # A real gap (end < next start) stays split.
    assert merge_half_open([(0, 10), (11, 20)]) == [(0, 10), (11, 20)]
    # Zero-length / inverted inputs are dropped.
    assert merge_half_open([(5, 5), (10, 8), (0, 3)]) == [(0, 3)]
    # Unsorted input is handled.
    assert merge_half_open([(20, 30), (0, 10), (10, 20)]) == [(0, 30)]


def test_exact_fit_boundary_half_open():
    # Segment [100, 200), dimming D=50 -> starts 100..150 inclusive;
    # x=150 gives [150, 200), exactly touching the exclusive end.
    runs = qualifying_start_runs([[(100, 200)]], 0, 1000, 50, 1)
    assert runs == [(100, 150)]

    # D=100 -> only x=100 fits exactly.
    assert qualifying_start_runs([[(100, 200)]], 0, 1000, 100, 1) == [(100, 100)]

    # D=101 -> no start fits.
    assert qualifying_start_runs([[(100, 200)]], 0, 1000, 101, 1) == []


def test_same_station_adjacent_exposures_merge_across_boundary():
    # Two adjacent exposures of the SAME station join into [0, 15).
    merged = merge_half_open([(0, 10), (10, 15)])
    assert merged == [(0, 15)]
    assert qualifying_start_runs([merged], 0, 100, 15, 1) == [(0, 0)]
    assert qualifying_start_runs([merged], 0, 100, 16, 1) == []


def test_different_stations_cannot_relay():
    # Station A covers [0, 100), station B covers [100, 200): they touch but
    # belong to different stations, so no single station covers [50, 150).
    runs_k1 = qualifying_start_runs([[(0, 100)], [(100, 200)]], 0, 300, 100, 1)
    assert runs_k1 == [(0, 0), (100, 100)]
    runs_k2 = qualifying_start_runs([[(0, 100)], [(100, 200)]], 0, 300, 100, 2)
    assert runs_k2 == []


def test_canonical_three_station_scenario():
    """The shared demo scenario; numbers are hand-derived in the README."""
    stations = [
        [(0, 1000), (1200, 2300)],   # A (overlap/adjacency merged)
        [(200, 1200), (1500, 2600)],  # B
        [(0, 600), (900, 1700)],      # C
    ]
    runs = qualifying_start_runs(stations, 0, 3000, 200, 2)
    assert runs == [(0, 800), (900, 1000), (1200, 2100)]
    # 801 + 101 + 901 = 1803
    assert sum(hi - lo + 1 for lo, hi in runs) == 1803

    runs_k3 = qualifying_start_runs(stations, 0, 3000, 200, 3)
    assert runs_k3 == [(200, 400), (1500, 1500)]
    assert sum(hi - lo + 1 for lo, hi in runs_k3) == 202

    # Start range closed and clipped; dimming may end beyond start_to.
    clipped = qualifying_start_runs(stations, 0, 500, 200, 2)
    assert clipped == [(0, 500)]
    assert 500 - 0 + 1 == 501


def test_large_range_is_instant():
    # A billion-millisecond query must be event-driven, not point-wise.
    stations = [[(0, 10**12)]]
    runs = qualifying_start_runs(stations, 0, 10**12 - 1, 1000, 1)
    assert runs == [(0, 10**12 - 1000)]


@pytest.mark.parametrize("seed", range(120))
def test_sweep_matches_brute_force(seed):
    rng = random.Random(seed)
    n_stations = rng.randint(1, 4)
    stations = []
    for _ in range(n_stations):
        segs = []
        for _ in range(rng.randint(1, 4)):
            a = rng.randint(0, 120)
            b = a + rng.randint(1, 80)
            segs.append((a, b))
        stations.append(merge_half_open(segs))

    left = rng.randint(0, 40)
    right = rng.randint(left, 220)
    duration = rng.randint(1, 40)
    k = rng.randint(1, n_stations + 1)

    got = qualifying_start_runs(stations, left, right, duration, k)

    # Brute force: evaluate every integer start in the closed range.
    expected_flags = []
    for x in range(left, right + 1):
        covering = 0
        for segs in stations:
            if any(c <= x and x + duration <= e for c, e in segs):
                covering += 1
        expected_flags.append(covering >= k)

    expected_runs: list[tuple[int, int]] = []
    i = 0
    while i < len(expected_flags):
        if not expected_flags[i]:
            i += 1
            continue
        j = i
        while j + 1 < len(expected_flags) and expected_flags[j + 1]:
            j += 1
        expected_runs.append((left + i, left + j))
        i = j + 1

    assert got == expected_runs, (
        f"seed={seed} params=({left},{right},D={duration},K={k}) "
        f"stations={stations} got={got} expected={expected_runs}"
    )


def test_invalid_parameters_raise():
    with pytest.raises(ValueError):
        qualifying_start_runs([[(0, 10)]], 0, 10, 0, 1)
    with pytest.raises(ValueError):
        qualifying_start_runs([[(0, 10)]], 0, 10, 5, 0)
    with pytest.raises(ValueError):
        qualifying_start_runs([[(0, 10)]], 10, 0, 5, 1)
