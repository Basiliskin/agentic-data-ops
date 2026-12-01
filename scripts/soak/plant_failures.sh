#!/usr/bin/env bash
# Proves the Invariant Checker can fail: plants one broken Invariant at a time and checks that
# check_invariants.py exits 1 with a FAIL line for exactly that Invariant. Every plant is made in
# a scratch copy (schema soak_scratch, databases dagster_copy and dagster_unchanged, temp files),
# never in the live tables, and the copies are removed on exit. Postgres Warehouse only.
#   bash scripts/soak/plant_failures.sh --server-dir <dir> --since <UTC time> [--alerts <jsonl>]
#     [--make-failure]
# Plants: a duplicate key, a cursor sample above the cursor, an extra Load Record row, no next
# tick, a Step marked unchanged that still has a row, a missing FailureAlert, and a run the Fault
# caught mid-flight (--since inside the failed run) whose alert is missing.
# The missing-alert plants need a FailureAlert in the JSONL after --since. --make-failure makes
# one: it sets one shop customer's email to NULL until shop_sync's not_null Check fails its next
# scheduled run, then restores it. Without it, that plant is skipped when there is no such alert.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="${SOAK_PYTHON:-$HOME/soak/venv/bin/python}"
WAREHOUSE_DB="${SOAK_WAREHOUSE_DB:-warehouse_stage}"
TICK_TIMEOUT="${SOAK_TICK_TIMEOUT:-15}"
FAILURE_WAIT_SECONDS="${SOAK_FAILURE_WAIT_SECONDS:-1500}"
SERVER_DIR="" SINCE="" ALERTS=/var/lib/adops-soak/alerts.jsonl MAKE_FAILURE=0
WORK="" EMAIL=""

usage() {
  echo "usage: scripts/soak/plant_failures.sh --server-dir <dir> --since <UTC time>" \
    "[--alerts <jsonl>] [--make-failure]" >&2
  exit 2
}

while (($#)); do
  case "$1" in
    --server-dir) SERVER_DIR="$2"; shift 2 ;;
    --since) SINCE="$2"; shift 2 ;;
    --alerts) ALERTS="$2"; shift 2 ;;
    --make-failure) MAKE_FAILURE=1; shift ;;
    *) usage ;;
  esac
done
[[ -n "$SERVER_DIR" && -n "$SINCE" ]] || usage

compose() {
  (cd "$SERVER_DIR" && docker compose "$@")
}

warehouse_sql() {
  compose exec -T warehouse psql -v ON_ERROR_STOP=1 -q -tA -U warehouse -d "$WAREHOUSE_DB" "$@"
}

dagster_sql() {
  compose exec -T dagster_meta psql -v ON_ERROR_STOP=1 -q -tA -U "$(env_value DAGSTER_PG_USER)" "$@"
}

shop_sql() {
  compose exec -T shop psql -v ON_ERROR_STOP=1 -q -tA -U shop -d shop "$@"
}

env_value() {
  grep "^$1=" "$SERVER_DIR/.env" | cut -d= -f2-
}

restore_email() {
  shop_sql -v email="$EMAIL" <<<"UPDATE customers SET email = :'email' WHERE id = 1"
}

cleanup() {
  if [[ -n "$EMAIL" ]]; then
    restore_email || true
  fi
  warehouse_sql -c "DROP SCHEMA IF EXISTS soak_scratch CASCADE" >/dev/null 2>&1 || true
  dagster_sql -d postgres -c "DROP DATABASE IF EXISTS dagster_copy" >/dev/null 2>&1 || true
  dagster_sql -d postgres -c "DROP DATABASE IF EXISTS dagster_unchanged" >/dev/null 2>&1 || true
  [[ -n "$WORK" ]] && rm -rf "$WORK"
}
trap cleanup EXIT

check() {
  "$PYTHON" "$HERE/check_invariants.py" --server-dir "$SERVER_DIR" --since "$SINCE" \
    --alerts "$ALERTS" --tick-timeout "$TICK_TIMEOUT" "$@"
}

# Runs one plant's check in the background; its output lands in $WORK/<name>.out.
plant() {
  local name="$1"
  shift
  (
    set +e
    check --fault "plant-$name" "$@" >"$WORK/$name.out" 2>&1
    echo "exit $?" >>"$WORK/$name.out"
  ) &
}

verdict() {
  local name="$1" invariant="$2" failed
  failed=$(grep -E '^(FAIL|NOT CHECKED) ' "$WORK/$name.out" | awk '{ print $2 }' | paste -sd, -)
  if [[ "$(tail -1 "$WORK/$name.out")" == "exit 1" && "$failed" == "$invariant" ]]; then
    echo "plant $name: ok, only $invariant failed"
  else
    echo "plant $name: WRONG, expected only $invariant to fail; got [$failed]," \
      "$(tail -1 "$WORK/$name.out")"
    sed 's/^/    /' "$WORK/$name.out"
    WRONG=1
  fi
}

make_failure() {
  local before
  before=0
  [[ -f "$ALERTS" ]] && before=$(wc -l <"$ALERTS")
  EMAIL=$(shop_sql -c "SELECT email FROM customers WHERE id = 1")
  shop_sql -c "UPDATE customers SET email = NULL WHERE id = 1"
  echo "waiting up to ${FAILURE_WAIT_SECONDS} s for shop_sync to fail its not_null Check"
  local deadline=$((SECONDS + FAILURE_WAIT_SECONDS))
  until grep -q '"step": "sync_shop"' <(tail -n +"$((before + 1))" "$ALERTS" 2>/dev/null); do
    ((SECONDS < deadline)) || { echo "no FailureAlert arrived" >&2; exit 1; }
    sleep 10
  done
  restore_email
  EMAIL=""
}

[[ -x "$PYTHON" ]] || { echo "no Python with adops at $PYTHON (set SOAK_PYTHON)" >&2; exit 2; }
WORK=$(mktemp -d)
WRONG=0

((MAKE_FAILURE)) && make_failure

echo "taking a cursor sample"
check --fault baseline --tick-timeout 0.05 --save-samples "$WORK/state.json" >/dev/null || true
[[ -s "$WORK/state.json" ]] || { echo "the baseline check wrote no cursor sample" >&2; exit 1; }

warehouse_sql <<'SQL'
DROP SCHEMA IF EXISTS soak_scratch CASCADE;
CREATE SCHEMA soak_scratch;
CREATE TABLE soak_scratch.orders AS SELECT * FROM raw_shop.orders;
INSERT INTO soak_scratch.orders SELECT * FROM raw_shop.orders ORDER BY id LIMIT 1;
CREATE TABLE soak_scratch.load_history AS SELECT * FROM adops._adops_load_history;
INSERT INTO soak_scratch.load_history
SELECT * FROM adops._adops_load_history
WHERE step = 'transform_shop' AND started_at = (
  SELECT max(started_at) FROM adops._adops_load_history WHERE step = 'transform_shop');
SQL

cp "$HERE/invariants.toml" "$WORK/invariants.toml"
printf '\n[[table]]\nname = "soak_scratch.orders"\nprimary_key = ["id"]\n' >>"$WORK/invariants.toml"

"$PYTHON" - "$WORK/state.json" "$WORK/state-high.json" <<'PY'
import json, sys
state = json.load(open(sys.argv[1]))
for sample in state["cursors"].values():
    sample["value"] = "2999-01-01T00:00:00+00:00"
json.dump(state, open(sys.argv[2], "w"))
PY

DB=$(env_value DAGSTER_PG_DB)
copy_dagster() {
  dagster_sql -d postgres -c "DROP DATABASE IF EXISTS $1" -c "CREATE DATABASE $1"
  compose exec -T dagster_meta pg_dump -U "$(env_value DAGSTER_PG_USER)" "$DB" \
    | dagster_sql -d "$1" >/dev/null
}
dsn() {
  echo "postgresql://$(env_value DAGSTER_PG_USER):$(env_value DAGSTER_PG_PASSWORD)@127.0.0.1:$(env_value DAGSTER_PG_PORT)/$1"
}
copy_dagster dagster_copy
copy_dagster dagster_unchanged
# The newest successful shop_sync run now says transform_shop was unchanged, yet its row stays.
UNCHANGED=$(dagster_sql -d dagster_unchanged <<'SQL'
WITH changed AS (
  UPDATE event_logs SET event = replace(event,
    '"text": "passed"}, "label": "transform_shop"', '"text": "unchanged"}, "label": "transform_shop"')
  WHERE dagster_event_type = 'STEP_OUTPUT' AND run_id = (
    SELECT r.run_id FROM runs r JOIN run_tags t ON t.run_id = r.run_id
    WHERE t.key = 'dagster/schedule_name' AND r.pipeline_name = 'shop_sync'
      AND r.status = 'SUCCESS'
    ORDER BY r.end_time DESC LIMIT 1)
  RETURNING 1)
SELECT count(*) FROM changed;
SQL
)
# A moment inside the newest failed scheduled run: as if the Fault began while it was running.
KILLED_SINCE=$(dagster_sql -d "$DB" -c "SELECT to_char(to_timestamp((r.start_time + r.end_time) / 2)
  AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"') FROM runs r JOIN run_tags t
  ON t.run_id = r.run_id WHERE t.key = 'dagster/schedule_name' AND r.status = 'FAILURE'
  ORDER BY r.end_time DESC LIMIT 1")

LAST_FAILURE=""
if [[ -f "$ALERTS" ]]; then
  LAST_FAILURE=$(grep -n '"step": ' "$ALERTS" | tail -1 | cut -d: -f1 || true)
fi
if [[ -n "$LAST_FAILURE" ]]; then
  sed "${LAST_FAILURE}d" "$ALERTS" >"$WORK/alerts-missing.jsonl"
fi

echo "running the plants (each waits for the next scheduled runs, up to ${TICK_TIMEOUT} min)"
plant duplicate --state "$WORK/state.json" --invariants "$WORK/invariants.toml"
plant cursor --state "$WORK/state-high.json"
plant load-records --state "$WORK/state.json" --load-history-table soak_scratch.load_history
plant tick --state "$WORK/state.json" --dagster-dsn "$(dsn dagster_copy)" --tick-timeout 1
if [[ "$UNCHANGED" == 1 ]]; then
  plant unchanged --state "$WORK/state.json" --dagster-dsn "$(dsn dagster_unchanged)" \
    --tick-timeout 1
fi
if [[ -n "$LAST_FAILURE" ]]; then
  plant alert --state "$WORK/state.json" --alerts "$WORK/alerts-missing.jsonl"
  if [[ -n "$KILLED_SINCE" ]]; then
    plant killed --state "$WORK/state.json" --alerts "$WORK/alerts-missing.jsonl" \
      --since "$KILLED_SINCE"
  fi
fi
wait

verdict duplicate no-duplicate-primary-keys
verdict cursor cursor-never-moves-back
verdict load-records load-records-match
verdict tick next-tick-succeeds
if [[ "$UNCHANGED" == 1 ]]; then
  # Its copied Dagster storage gets no new runs, so the tick check fails too.
  verdict unchanged load-records-match,next-tick-succeeds
else
  echo "plant unchanged: skipped, no successful scheduled shop_sync run to rewrite"
  WRONG=1
fi
if [[ -n "$LAST_FAILURE" ]]; then
  verdict alert one-alert-per-failed-run
  if [[ -n "$KILLED_SINCE" ]]; then
    verdict killed one-alert-per-failed-run
  else
    echo "plant killed: skipped, no failed scheduled run"
    WRONG=1
  fi
else
  echo "plant alert: skipped, no FailureAlert in $ALERTS (pass --make-failure)"
  WRONG=1
fi
cleanup
trap - EXIT
exit "$WRONG"
