#!/usr/bin/env bash
set -euo pipefail

BASE_URL="${1:-http://127.0.0.1:8787}"

auth_args=()
if [[ -n "${SQL_API_TOKEN:-}" ]]; then
  auth_args=(-H "Authorization: Bearer ${SQL_API_TOKEN}")
fi

echo "[1/3] GET ${BASE_URL}/health"
health_response="$(curl -fsS "${BASE_URL}/health")"
printf '%s\n' "$health_response"
printf '%s' "$health_response" | python3 -c 'import json, sys; data = json.load(sys.stdin); assert data["ok"] is True, data'

echo "[2/3] POST ${BASE_URL}/v1/query"
query_response="$(curl -fsS "${auth_args[@]}" -H 'Content-Type: application/json' -d '{"sql":"SELECT 1 AS ok","max_rows":5,"request_id":"smoke-test"}' "${BASE_URL}/v1/query")"
printf '%s\n' "$query_response"
printf '%s' "$query_response" | python3 -c 'import json, sys; data = json.load(sys.stdin); assert data["ok"] is True, data; assert data["rows"][0]["ok"] == 1, data'

echo "[3/3] POST write query should be rejected"
tmp_file="$(mktemp)"
status_code="$(curl -sS -o "$tmp_file" -w '%{http_code}' "${auth_args[@]}" -H 'Content-Type: application/json' -d '{"sql":"INSERT INTO demo(id) VALUES (1)","max_rows":1,"request_id":"write-check"}' "${BASE_URL}/v1/query")"
cat "$tmp_file"
rm -f "$tmp_file"
[[ "$status_code" == "400" ]]

echo "Smoke test passed"