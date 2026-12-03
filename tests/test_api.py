"""End-to-end API tests against FastAPI + real SQLite (tmp file)."""

from __future__ import annotations

from conftest import (
    EXPECTED_K2_RUNS,
    EXPECTED_K2_TOTAL,
    EXPECTED_K3_RUNS,
    EXPECTED_K3_TOTAL,
    EXPECTED_COVERAGE,
    SESSION,
    runs_from_response,
    seed_scenario,
)


def test_health_and_root(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}

    r = client.get("/")
    assert r.status_code == 200
    assert "/docs" in r.json()["docs"]


def test_report_and_materialized_coverage(client):
    seed_scenario(client)

    for station, expected in EXPECTED_COVERAGE.items():
        r = client.get(
            f"/api/v1/sessions/{SESSION}/stations/{station}/coverage"
        )
        assert r.status_code == 200, r.text
        got = [(seg["start_ms"], seg["end_ms"]) for seg in r.json()["coverage"]]
        assert got == expected, (station, got)
        # length_ms agrees with half-open span.
        for seg in r.json()["coverage"]:
            assert seg["length_ms"] == seg["end_ms"] - seg["start_ms"]

    # Raw detail is persisted with duration/end both available.
    r = client.get(
        f"/api/v1/sessions/{SESSION}/stations/ST-A/exposures"
    )
    assert r.status_code == 200
    exposures = r.json()["exposures"]
    assert len(exposures) == 4
    assert all(e["end_ms"] == e["start_ms"] + e["duration_ms"] for e in exposures)

    detail = client.get(f"/api/v1/sessions/{SESSION}").json()
    assert detail["data_version"] == 3
    assert detail["station_count"] == 3
    assert detail["exposure_count"] == 9
    assert detail["coverage_segment_count"] == 6


def test_analyze_get_canonical_k2(client):
    seed_scenario(client)
    r = client.get(
        f"/api/v1/sessions/{SESSION}/opportunities",
        params={
            "start_from_ms": 0,
            "start_to_ms": 3000,
            "duration_ms": 200,
            "min_stations": 2,
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert runs_from_response(body) == EXPECTED_K2_RUNS
    assert body["total_ms"] == EXPECTED_K2_TOTAL
    assert body["qualified_start_count"] == EXPECTED_K2_TOTAL
    assert body["candidate_start_count"] == 3001  # closed range [0, 3000]
    assert body["served_version"] == 3
    assert body["head_version"] == 3
    assert body["pinned"] is False
    assert body["station_count"] == 3
    # Interval representation: inclusive closed start range + half-open end.
    first = body["intervals"][0]
    assert first == {
        "start_ms": 0,
        "end_ms": 800,
        "length_ms": 801,
        "exclusive_end_ms": 801,
    }
    # total_ms equals sum of run lengths.
    assert sum(i["length_ms"] for i in body["intervals"]) == body["total_ms"]


def test_analyze_post_and_alias(client):
    seed_scenario(client)
    payload = {
        "start_from_ms": 0,
        "start_to_ms": 3000,
        "duration_ms": 200,
        "min_stations": 3,
    }
    r = client.post(
        f"/api/v1/sessions/{SESSION}/opportunities", json=payload
    )
    assert r.status_code == 200, r.text
    assert runs_from_response(r.json()) == EXPECTED_K3_RUNS
    assert r.json()["total_ms"] == EXPECTED_K3_TOTAL

    # Body-based alias endpoint.
    r = client.post(
        "/api/v1/analyses", json={**payload, "session_id": SESSION}
    )
    assert r.status_code == 200, r.text
    assert runs_from_response(r.json()) == EXPECTED_K3_RUNS


def test_closed_start_range_and_event_end_outside_query(client):
    seed_scenario(client)
    # Query range ends at 500; dimming starting at 500 ends at 700, which is
    # outside the start range (and beyond any "query horizon" interpretation).
    r = client.get(
        f"/api/v1/sessions/{SESSION}/opportunities",
        params={
            "start_from_ms": 0,
            "start_to_ms": 500,
            "duration_ms": 200,
            "min_stations": 2,
        },
    )
    assert r.status_code == 200, r.text
    assert runs_from_response(r.json()) == [(0, 500)]
    assert r.json()["total_ms"] == 501

    # Single-point closed range at a known qualifying boundary.
    r = client.get(
        f"/api/v1/sessions/{SESSION}/opportunities",
        params={
            "start_from_ms": 900,
            "start_to_ms": 1000,
            "duration_ms": 200,
            "min_stations": 2,
        },
    )
    assert runs_from_response(r.json()) == [(900, 1000)]
    assert r.json()["total_ms"] == 101


def test_duration_and_station_count_change_results(client):
    seed_scenario(client)
    base = {"start_from_ms": 0, "start_to_ms": 3000}

    r = client.get(
        f"/api/v1/sessions/{SESSION}/opportunities",
        params={**base, "duration_ms": 100, "min_stations": 2},
    )
    assert r.status_code == 200
    d100 = r.json()
    assert d100["total_ms"] > EXPECTED_K2_TOTAL  # shorter dimming -> more starts

    r = client.get(
        f"/api/v1/sessions/{SESSION}/opportunities",
        params={**base, "duration_ms": 5000, "min_stations": 1},
    )
    assert r.status_code == 200
    assert r.json()["intervals"] == []
    assert r.json()["total_ms"] == 0

    r = client.get(
        f"/api/v1/sessions/{SESSION}/opportunities",
        params={**base, "duration_ms": 200, "min_stations": 4},
    )
    assert r.status_code == 200
    assert r.json()["intervals"] == []


def test_batch_uses_one_snapshot_and_matches_single_calls(client):
    seed_scenario(client)
    body = {
        "items": [
            {"start_from_ms": 0, "start_to_ms": 3000,
             "duration_ms": 200, "min_stations": 2},
            {"start_from_ms": 0, "start_to_ms": 3000,
             "duration_ms": 200, "min_stations": 3},
            {"start_from_ms": 0, "start_to_ms": 500,
             "duration_ms": 200, "min_stations": 2},
        ]
    }
    r = client.post(
        f"/api/v1/sessions/{SESSION}/analyses/batch", json=body
    )
    assert r.status_code == 200, r.text
    batch = r.json()
    assert batch["served_version"] == 3
    assert [r_["total_ms"] for r_ in batch["results"]] == [
        EXPECTED_K2_TOTAL,
        EXPECTED_K3_TOTAL,
        501,
    ]
    assert runs_from_response(batch["results"][0]) == EXPECTED_K2_RUNS
    assert runs_from_response(batch["results"][1]) == EXPECTED_K3_RUNS


def test_full_correction_replaces_only_that_station_and_is_atomic_versioned(client):
    seed_scenario(client)

    # A bad correction must be rejected by validation and leave old data.
    bad = client.put(
        f"/api/v1/sessions/{SESSION}/stations/ST-B/exposures",
        json={"exposures": [{"start_ms": 200, "duration_ms": 0}]},
    )
    assert bad.status_code == 422

    before = client.get(
        f"/api/v1/sessions/{SESSION}/opportunities",
        params={"start_from_ms": 0, "start_to_ms": 3000,
                "duration_ms": 200, "min_stations": 2},
    ).json()
    assert before["total_ms"] == EXPECTED_K2_TOTAL
    assert before["served_version"] == 3

    # Another invalid shape: duration and end both missing.
    bad2 = client.put(
        f"/api/v1/sessions/{SESSION}/stations/ST-B/exposures",
        json={"exposures": [{"start_ms": 1, "duration_ms": 10, "end_ms": 11}]},
    )
    assert bad2.status_code == 422

    # Successful full correction of ST-C (whole-list replacement).
    new_c = [{"start_ms": 0, "end_ms": 3000}]
    r = client.put(
        f"/api/v1/sessions/{SESSION}/stations/ST-C/exposures",
        json={"exposures": new_c},
    )
    assert r.status_code == 200, r.text
    assert r.json()["data_version"] == 4
    assert r.json()["coverage_segments"] == [
        {"seg_index": 0, "start_ms": 0, "end_ms": 3000, "length_ms": 3000}
    ]

    # Only ST-C coverage changed; A and B are untouched.
    cov_a = client.get(
        f"/api/v1/sessions/{SESSION}/stations/ST-A/coverage"
    ).json()["coverage"]
    assert [(s["start_ms"], s["end_ms"]) for s in cov_a] == EXPECTED_COVERAGE["ST-A"]
    cov_b = client.get(
        f"/api/v1/sessions/{SESSION}/stations/ST-B/coverage"
    ).json()["coverage"]
    assert [(s["start_ms"], s["end_ms"]) for s in cov_b] == EXPECTED_COVERAGE["ST-B"]

    # New default analysis reflects corrected C: runs [(0,1000),(1200,2400)].
    after = client.get(
        f"/api/v1/sessions/{SESSION}/opportunities",
        params={"start_from_ms": 0, "start_to_ms": 3000,
                "duration_ms": 200, "min_stations": 2},
    ).json()
    assert after["served_version"] == 4
    assert runs_from_response(after) == [(0, 1000), (1200, 2400)]
    assert after["total_ms"] == 2202

    # Pinning v3 reproduces the original submitted dataset exactly.
    pinned = client.get(
        f"/api/v1/sessions/{SESSION}/opportunities",
        params={"start_from_ms": 0, "start_to_ms": 3000,
                "duration_ms": 200, "min_stations": 2, "version": 3},
    )
    assert pinned.status_code == 200, pinned.text
    pj = pinned.json()
    assert pj["pinned"] is True
    assert pj["served_version"] == 3
    assert runs_from_response(pj) == EXPECTED_K2_RUNS
    assert pj["total_ms"] == EXPECTED_K2_TOTAL

    # Pinning the new version matches current.
    pinned4 = client.get(
        f"/api/v1/sessions/{SESSION}/opportunities",
        params={"start_from_ms": 0, "start_to_ms": 3000,
                "duration_ms": 200, "min_stations": 2, "version": 4},
    ).json()
    assert runs_from_response(pinned4) == [(0, 1000), (1200, 2400)]

    # Unknown version -> 404.
    missing_v = client.get(
        f"/api/v1/sessions/{SESSION}/opportunities",
        params={"start_from_ms": 0, "start_to_ms": 3000,
                "duration_ms": 200, "min_stations": 2, "version": 99},
    )
    assert missing_v.status_code == 404


def test_empty_correction_clears_station(client):
    seed_scenario(client)
    r = client.put(
        f"/api/v1/sessions/{SESSION}/stations/ST-C/exposures",
        json={"exposures": []},
    )
    assert r.status_code == 200
    assert r.json()["coverage_segments"] == []

    cov = client.get(
        f"/api/v1/sessions/{SESSION}/stations/ST-C/coverage"
    ).json()["coverage"]
    assert cov == []

    body = client.get(
        f"/api/v1/sessions/{SESSION}/opportunities",
        params={"start_from_ms": 0, "start_to_ms": 3000,
                "duration_ms": 200, "min_stations": 2},
    ).json()
    # A + B only: [(200,800),(1500,2100)] -> 601 + 601 = 1202.
    assert runs_from_response(body) == [(200, 800), (1500, 2100)]
    assert body["total_ms"] == 1202
    assert body["station_count"] == 2


def test_report_endpoint_and_session_listing(client):
    r = client.post(
        "/api/v1/reports",
        json={
            "session_id": "SESSION-X",
            "station_id": "ST-1",
            "exposures": [{"start_ms": 10, "end_ms": 110}],
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["data_version"] == 1
    assert r.json()["coverage_segments"] == [
        {"seg_index": 0, "start_ms": 10, "end_ms": 110, "length_ms": 100}
    ]

    sessions = client.get("/api/v1/sessions").json()["sessions"]
    assert [s["session_id"] for s in sessions] == ["SESSION-X"]
    assert sessions[0]["station_count"] == 1

    detail = client.get("/api/v1/sessions/SESSION-X").json()
    assert detail["stations"][0]["station_id"] == "ST-1"
    assert client.get("/api/v1/sessions/SESSION-X/versions").json()["versions"][0][
        "version"
    ] == 1


def test_unknown_session_and_bad_query_params(client):
    assert client.get("/api/v1/sessions/NOPE/opportunities", params={
        "start_from_ms": 0, "start_to_ms": 10,
        "duration_ms": 5, "min_stations": 1,
    }).status_code == 404
    assert client.get("/api/v1/sessions/NOPE").status_code == 404
    assert client.get("/api/v1/sessions/NOPE/versions").status_code == 404

    seed_scenario(client)
    base = {"start_from_ms": 0, "start_to_ms": 100}
    assert client.get(
        f"/api/v1/sessions/{SESSION}/opportunities",
        params={**base, "duration_ms": 0, "min_stations": 1},
    ).status_code == 422
    assert client.get(
        f"/api/v1/sessions/{SESSION}/opportunities",
        params={**base, "duration_ms": 5, "min_stations": 0},
    ).status_code == 422
    assert client.get(
        f"/api/v1/sessions/{SESSION}/opportunities",
        params={"start_from_ms": 100, "start_to_ms": 0,
                "duration_ms": 5, "min_stations": 1},
    ).status_code == 422
    assert client.get(
        f"/api/v1/sessions/{SESSION}/opportunities",
        params={"start_from_ms": "abc", "start_to_ms": 100,
                "duration_ms": 5, "min_stations": 1},
    ).status_code == 422
    assert client.get(
        f"/api/v1/sessions/{SESSION}/opportunities",
        params={"start_from_ms": 0, "start_to_ms": 100,
                "duration_ms": 5, "min_stations": 1, "version": 0},
    ).status_code == 422


def test_post_body_range_validation(client):
    seed_scenario(client)
    r = client.post(
        f"/api/v1/sessions/{SESSION}/opportunities",
        json={"start_from_ms": 10, "start_to_ms": 5,
              "duration_ms": 200, "min_stations": 2},
    )
    assert r.status_code == 422


def test_id_path_rejects_slash_and_whitespace(client):
    r = client.get("/api/v1/sessions/a%2Fb/opportunities", params={
        "start_from_ms": 0, "start_to_ms": 1,
        "duration_ms": 1, "min_stations": 1,
    })
    assert r.status_code in (404, 422)
