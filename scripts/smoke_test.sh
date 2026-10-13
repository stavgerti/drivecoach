#!/usr/bin/env bash
# Health check and end-to-end smoke test of a deployed DriveCoach.
# Usage: ./scripts/smoke_test.sh   (names come from `terraform output` in infra/)
#
# The smoke lesson is 1 second long, so it is INVALID and cannot change any
# student. It belongs to S-001, who is COMPLETED and so cannot change either.
# The lesson row and the file are deleted afterwards, even on failure.
set -euo pipefail
cd "$(dirname "$0")/.."
PY="$(command -v python3 || command -v python)"

out() { terraform -chdir=infra output -raw "$1"; }
BUCKET="$(out raw_bucket)"
LESSONS="$(out lessons_table)"
STUDENTS="$(out students_table)"
FUNCTION="$(out function_name)"

fail() { echo "FAIL: $*" >&2; exit 1; }

# ---- Health check: every part exists and is ready ----
status="$(aws lambda get-function-configuration --function-name "$FUNCTION" \
  --query '[State, LastUpdateStatus]' --output text)"
[ "$status" = "Active	Successful" ] || fail "function is '$status'"
for table in "$LESSONS" "$STUDENTS"; do
  status="$(aws dynamodb describe-table --table-name "$table" --query Table.TableStatus --output text)"
  [ "$status" = "ACTIVE" ] || fail "table $table is $status"
done
rules_prefix="$(aws lambda get-function-configuration --function-name "$FUNCTION" \
  --query Environment.Variables.RULES_PREFIX --output text)"
rules_files="$(aws s3api list-objects-v2 --bucket "$BUCKET" --prefix "$rules_prefix" \
  --query 'length(Contents || `[]`)' --output text)"
[ "$rules_files" -ge 1 ] || fail "no rules files under $rules_prefix"
echo "health: ok (function, tables, $rules_files rules file(s) under $rules_prefix)"

# ---- Smoke test: upload a lesson and wait for its decision ----
ID="SMOKE-${GITHUB_RUN_ID:-local}-$(date +%s)"
KEY="incoming/smoke/$ID.csv"
DB_KEY="{\"lesson_id\": {\"S\": \"$ID\"}}"
FILE="$(mktemp)"

cleanup() {
  aws s3 rm "s3://$BUCKET/$KEY" --only-show-errors || true
  aws dynamodb delete-item --table-name "$LESSONS" --key "$DB_KEY" || true
  rm -f "$FILE"
}
trap cleanup EXIT

now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
{
  echo "# lesson_id: $ID"
  echo "# student_id: S-001"
  echo "# instructor_id: I-SMOKE"
  echo "# car_id: CAR-SMOKE"
  echo "# lesson_type: REGULAR"
  echo "# started_at: $now"
  echo "# sample_rate_hz: 50"
  echo "# speed_unit: kmh"
  echo "# uploaded_at: $now"
  echo "# firmware: smoke-test"
  echo "t_ms,speed,accel_long_ms2,accel_lat_ms2,steering_deg,speed_limit_kmh"
  for i in $(seq 0 49); do echo "$((i * 20)),0,0,0,0,50"; done
} > "$FILE"
aws s3 cp "$FILE" "s3://$BUCKET/$KEY" --only-show-errors

item=""
for _ in $(seq 1 30); do
  item="$(aws dynamodb get-item --table-name "$LESSONS" --key "$DB_KEY" --output json)"
  [ -n "$item" ] && [ "$item" != "{}" ] && break
  sleep 2
done
[ -n "$item" ] && [ "$item" != "{}" ] || fail "no result for $ID after 60 seconds"

echo "$item" | "$PY" -c '
import json, sys
item = json.load(sys.stdin)["Item"]
assert item["result"]["S"] == "INVALID", "expected INVALID, got " + item["result"]["S"]
assert item["rules_version"]["S"], "no rules version in the audit record"
assert item["state_before"] == item["state_after"], "the smoke lesson changed a student"
' || fail "wrong result for $ID"
echo "smoke: ok ($ID was INVALID, audit recorded, student unchanged)"
