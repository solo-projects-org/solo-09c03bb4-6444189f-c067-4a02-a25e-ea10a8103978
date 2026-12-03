"""Shared fixtures and the canonical three-station scenario."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.db import init_db
from app.main import create_app

SESSION = "SOI-20261203"

# Raw reported exposures (integer ms).  Within each station overlapping /
# adjacent segments must merge into the expected coverage below.
SCENARIO_EXPOSURES: dict[str, list[dict]] = {
    "ST-A": [
        {"start_ms": 0, "duration_ms": 1000},    # [0, 1000)
        {"start_ms": 500, "duration_ms": 400},   # [500, 900) contained overlap
        {"start_ms": 1200, "duration_ms": 1000},  # [1200, 2200)
        {"start_ms": 2200, "duration_ms": 100},   # [2200, 2300) adjacent touch
    ],
    "ST-B": [
        {"start_ms": 200, "duration_ms": 1000},   # [200, 1200)
        {"start_ms": 1500, "duration_ms": 1000},  # [1500, 2500)
        {"start_ms": 2500, "duration_ms": 100},   # [2500, 2600) adjacent touch
    ],
    "ST-C": [
        {"start_ms": 0, "duration_ms": 600},     # [0, 600)
        {"start_ms": 900, "duration_ms": 800},   # [900, 1700)
    ],
}

EXPECTED_COVERAGE: dict[str, list[tuple[int, int]]] = {
    "ST-A": [(0, 1000), (1200, 2300)],
    "ST-B": [(200, 1200), (1500, 2600)],
    "ST-C": [(0, 600), (900, 1700)],
}

# D=200, K=2, start range [0, 3000] -> closed runs.
# Lengths: 801 + 101 + 901 = 1803 qualifying integer start milliseconds.
EXPECTED_K2_RUNS = [(0, 800), (900, 1000), (1200, 2100)]
EXPECTED_K2_TOTAL = 1803

# D=200, K=3 -> runs including the exact-fit point x=1500 for ST-C.
EXPECTED_K3_RUNS = [(200, 400), (1500, 1500)]
EXPECTED_K3_TOTAL = 202


@pytest.fixture
def client(tmp_path):
    db_path = tmp_path / "pytest-skywatch.db"
    init_db(str(db_path))
    app = create_app(str(db_path))
    with TestClient(app) as test_client:
        yield test_client


def seed_scenario(client: TestClient, session_id: str = SESSION) -> None:
    for station, exposures in SCENARIO_EXPOSURES.items():
        resp = client.put(
            f"/api/v1/sessions/{session_id}/stations/{station}/exposures",
            json={"exposures": exposures},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data_version"] == {"ST-A": 1, "ST-B": 2, "ST-C": 3}[station]


def runs_from_response(payload: dict) -> list[tuple[int, int]]:
    return [(i["start_ms"], i["end_ms"]) for i in payload["intervals"]]
