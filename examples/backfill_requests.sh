#!/usr/bin/env bash
# Historical-backfill trial requests (batched detail submission + archive reads).
#
# Usage:
#   1) Start the API:   docker compose up --build   (or: uvicorn app.main:app --port 8000)
#   2) Run this script: bash examples/backfill_requests.sh
#      Optional: BASE_URL=http://127.0.0.1:8000 bash examples/backfill_requests.sh
#
# It seeds a fresh session BF-DEMO through the normal reporting API (which
# creates the old version ledger + coverage snapshots), then reconstructs
# ST-A's report version 1 in batches via the backfill API and exercises the
# collecting / coverage-mismatch / archived / variant-rejected states.

set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
SID="BF-DEMO"
BF="${BASE_URL}/api/v1/sessions/${SID}/stations/ST-A/backfills/1"

echo "== waiting for ${BASE_URL}/healthz =="
for i in $(seq 1 40); do
  if curl -fsS "${BASE_URL}/healthz" >/dev/null 2>&1; then break; fi
  sleep 0.5
done
curl -sS "${BASE_URL}/healthz"; echo

echo; echo "== 0) Seed current data the normal way (report versions 1/2/3, snapshots) =="
curl -sS -X PUT "${BASE_URL}/api/v1/sessions/${SID}/stations/ST-A/exposures" \
  -H 'Content-Type: application/json' \
  -d '{"exposures":[{"start_ms":0,"duration_ms":1000},{"start_ms":500,"duration_ms":400},{"start_ms":1200,"duration_ms":1000},{"start_ms":2200,"duration_ms":100}]}' >/dev/null
curl -sS -X PUT "${BASE_URL}/api/v1/sessions/${SID}/stations/ST-B/exposures" \
  -H 'Content-Type: application/json' \
  -d '{"exposures":[{"start_ms":200,"duration_ms":1000},{"start_ms":1500,"duration_ms":1000},{"start_ms":2500,"duration_ms":100}]}' >/dev/null
curl -sS -X PUT "${BASE_URL}/api/v1/sessions/${SID}/stations/ST-C/exposures" \
  -H 'Content-Type: application/json' \
  -d '{"exposures":[{"start_ms":0,"duration_ms":600},{"start_ms":900,"duration_ms":800}]}' >/dev/null
echo "seeded; ST-A's own report version is 1, ledger exposure_count = 4"

echo; echo "== 1) Backfill batch A: original seqs 0 and 1 (status stays collecting) =="
curl -sS -X PUT "${BF}" -H 'Content-Type: application/json' -d '{
    "report_version": 1,
    "exposures": [
      {"seq": 0, "start_ms": 0,    "duration_ms": 1000},
      {"seq": 1, "start_ms": 500,  "duration_ms": 400}
    ]
  }' | python3 -m json.tool

echo; echo "== 2) Archive query while collecting: progress only, exposures = null =="
curl -sS "${BF}" | python3 -m json.tool

echo; echo "== 3) Backfill batch B: seqs 2 and 3 -> all seqs present, coverage matches old snapshot =="
curl -sS -X PUT "${BF}" -H 'Content-Type: application/json' -d '{
    "report_version": 1,
    "exposures": [
      {"seq": 2, "start_ms": 1200, "duration_ms": 1000},
      {"seq": 3, "start_ms": 2200, "duration_ms": 100}
    ]
  }' | python3 -m json.tool

echo; echo "== 4) Archive query after archiving: full per-seq detail is now open =="
curl -sS "${BF}" | python3 -m json.tool

echo; echo "== 5) Identical resend of one archived row: accepted as idempotent no-op =="
curl -sS -X PUT "${BF}" -H 'Content-Type: application/json' -d '{
    "report_version": 1,
    "exposures": [{"seq": 1, "start_ms": 500, "duration_ms": 400}]
  }' | python3 -m json.tool

echo; echo "== 6) Variant resend after archiving: HTTP 409, whole batch rejected, archive unchanged =="
curl -sS -o /tmp/bf-variant.json -w 'HTTP %{http_code}\n' \
  -X PUT "${BF}" -H 'Content-Type: application/json' -d '{
    "report_version": 1,
    "exposures": [{"seq": 1, "start_ms": 500, "duration_ms": 401}]
  }'
cat /tmp/bf-variant.json | python3 -m json.tool

echo; echo "== 7) Seq outside the ledger range [0,3]: HTTP 422, nothing written =="
curl -sS -o /tmp/bf-seq.json -w 'HTTP %{http_code}\n' \
  -X PUT "${BF}" -H 'Content-Type: application/json' -d '{
    "report_version": 1,
    "exposures": [{"seq": 4, "start_ms": 0, "duration_ms": 10}]
  }'
cat /tmp/bf-seq.json | python3 -m json.tool

echo; echo "== 8) Coverage-mismatch path on ST-B (all seqs sent, seq 0 shortened) =="
BFB="${BASE_URL}/api/v1/sessions/${SID}/stations/ST-B/backfills/2"
curl -sS -X PUT "${BFB}" -H 'Content-Type: application/json' -d '{
    "report_version": 2,
    "exposures": [
      {"seq": 0, "start_ms": 200, "duration_ms": 500},
      {"seq": 1, "start_ms": 1500, "duration_ms": 1000},
      {"seq": 2, "start_ms": 2500, "duration_ms": 100}
    ]
  }' | python3 -m json.tool
echo "    (collecting, missing_seqs empty, coverage_mismatch=true, exposures hidden)"
curl -sS "${BFB}" | python3 -m json.tool

echo; echo "== 9) Correct ST-B seq 0 -> archive opens =="
curl -sS -X PUT "${BFB}" -H 'Content-Type: application/json' -d '{
    "report_version": 2,
    "exposures": [{"seq": 0, "start_ms": 200, "duration_ms": 1000}]
  }' | python3 -m json.tool

echo; echo "== 10) List all backfill jobs of the session (summaries only) =="
curl -sS "${BASE_URL}/api/v1/sessions/${SID}/backfills" | python3 -m json.tool

echo; echo "== 11) Confirm current data/analysis is untouched by backfill =="
curl -sS "${BASE_URL}/api/v1/sessions/${SID}/opportunities?start_from_ms=0&start_to_ms=3000&duration_ms=200&min_stations=2" \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print("head_version=",d["head_version"],"total_ms=",d["total_ms"])'

echo; echo "All backfill requests done."
