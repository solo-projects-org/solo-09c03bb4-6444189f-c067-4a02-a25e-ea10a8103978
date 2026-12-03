#!/usr/bin/env bash
# Trial-run requests for the multi-station dimming opportunity API.
#
# Usage:
#   1) Start the API:   docker compose up --build   (or: uvicorn app.main:app --port 8000)
#   2) Run this script: bash examples/try_requests.sh
#      Optional: BASE_URL=http://127.0.0.1:8000 bash examples/try_requests.sh
#
# The script seeds one fixed demo session DEMO-S01 and walks through reporting,
# merging, analysis, a rejected correction, a valid correction and version pin.
# It only prints responses; for assertion-based self-check run:
#   python3 examples/demo_stdlib.py

set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
SID="DEMO-S01"

echo "== waiting for ${BASE_URL}/healthz =="
for i in $(seq 1 40); do
  if curl -fsS "${BASE_URL}/healthz" >/dev/null 2>&1; then break; fi
  sleep 0.5
done
curl -sS "${BASE_URL}/healthz"; echo

echo; echo "== 1) Report ST-A exposures (overlap + adjacent merge -> [0,1000), [1200,2300)) =="
curl -sS -X PUT "${BASE_URL}/api/v1/sessions/${SID}/stations/ST-A/exposures" \
  -H 'Content-Type: application/json' \
  -d '{
    "exposures": [
      {"start_ms": 0, "duration_ms": 1000},
      {"start_ms": 500, "duration_ms": 400},
      {"start_ms": 1200, "duration_ms": 1000},
      {"start_ms": 2200, "duration_ms": 100}
    ]
  }'; echo

echo; echo "== 2) Report ST-B exposures (adjacent merge -> [200,1200), [1500,2600)) =="
curl -sS -X PUT "${BASE_URL}/api/v1/sessions/${SID}/stations/ST-B/exposures" \
  -H 'Content-Type: application/json' \
  -d '{
    "exposures": [
      {"start_ms": 200, "duration_ms": 1000},
      {"start_ms": 1500, "duration_ms": 1000},
      {"start_ms": 2500, "duration_ms": 100}
    ]
  }'; echo

echo; echo "== 3) Report ST-C exposures -> [0,600), [900,1700) =="
curl -sS -X PUT "${BASE_URL}/api/v1/sessions/${SID}/stations/ST-C/exposures" \
  -H 'Content-Type: application/json' \
  -d '{
    "exposures": [
      {"start_ms": 0, "duration_ms": 600},
      {"start_ms": 900, "duration_ms": 800}
    ]
  }'; echo

echo; echo "== 4) Inspect merged continuous coverage of ST-A =="
curl -sS "${BASE_URL}/api/v1/sessions/${SID}/stations/ST-A/coverage"; echo

echo; echo "== 5) Analyze: closed start range [0,3000], D=200ms, >=2 stations =="
echo "    expected runs (closed start ranges): [0,800] [900,1000] [1200,2100], total_ms=1803"
curl -sS "${BASE_URL}/api/v1/sessions/${SID}/opportunities?start_from_ms=0&start_to_ms=3000&duration_ms=200&min_stations=2" | python3 -m json.tool

echo; echo "== 6) Re-check with >=3 stations (different station count) =="
echo "    expected runs: [200,400] [1500,1500], total_ms=202"
curl -sS -X POST "${BASE_URL}/api/v1/sessions/${SID}/opportunities" \
  -H 'Content-Type: application/json' \
  -d '{"start_from_ms":0,"start_to_ms":3000,"duration_ms":200,"min_stations":3}' | python3 -m json.tool

echo; echo "== 7) Start range clipped at 500; dimming may end outside the query range =="
echo "    expected run: [0,500], total_ms=501"
curl -sS "${BASE_URL}/api/v1/sessions/${SID}/opportunities?start_from_ms=0&start_to_ms=500&duration_ms=200&min_stations=2" | python3 -m json.tool

echo; echo "== 8) Invalid correction (duration_ms=0) -> HTTP 422, old data kept =="
curl -sS -o /tmp/skywatch-bad.json -w 'HTTP %{http_code}\n' \
  -X PUT "${BASE_URL}/api/v1/sessions/${SID}/stations/ST-B/exposures" \
  -H 'Content-Type: application/json' \
  -d '{"exposures":[{"start_ms":200,"duration_ms":0}]}'
cat /tmp/skywatch-bad.json; echo

echo; echo "== 9) Valid whole-station correction of ST-C (replaces all its exposures) =="
curl -sS -X PUT "${BASE_URL}/api/v1/sessions/${SID}/stations/ST-C/exposures" \
  -H 'Content-Type: application/json' \
  -d '{"exposures":[{"start_ms":0,"end_ms":3000}]}' | python3 -m json.tool

echo; echo "== 10) Analyze again on current data (ST-C corrected) =="
echo "     expected runs: [0,1000] [1200,2400], total_ms=2202"
curl -sS "${BASE_URL}/api/v1/sessions/${SID}/opportunities?start_from_ms=0&start_to_ms=3000&duration_ms=200&min_stations=2" | python3 -m json.tool

echo; echo "== 11) Pin version 3 (pre-correction committed dataset) and re-check =="
echo "     expected: same as step 5, total_ms=1803"
curl -sS "${BASE_URL}/api/v1/sessions/${SID}/opportunities?start_from_ms=0&start_to_ms=3000&duration_ms=200&min_stations=2&version=3" | python3 -m json.tool

echo; echo "== 12) Batch re-check several D/K combos against one snapshot read =="
curl -sS -X POST "${BASE_URL}/api/v1/sessions/${SID}/analyses/batch" \
  -H 'Content-Type: application/json' \
  -d '{"version":3,"items":[
        {"start_from_ms":0,"start_to_ms":3000,"duration_ms":200,"min_stations":2},
        {"start_from_ms":0,"start_to_ms":3000,"duration_ms":200,"min_stations":3},
        {"start_from_ms":0,"start_to_ms":3000,"duration_ms":100,"min_stations":2}
      ]}' | python3 -m json.tool

echo; echo "== 13) Session detail and version ledger =="
curl -sS "${BASE_URL}/api/v1/sessions/${SID}" | python3 -m json.tool
curl -sS "${BASE_URL}/api/v1/sessions/${SID}/versions" | python3 -m json.tool

echo; echo "All requests done."
