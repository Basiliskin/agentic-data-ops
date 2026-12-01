#!/usr/bin/env bash
# Soak Fault Script: injects one named Fault into the stage soak Server at the moment it is meant
# to hit, undoes the Fault's own damage, then runs check_invariants.py and exits with its code.
# Run on the Trial Machine as the ubuntu user (or against a local stage Server with the SOAK_*
# paths below set):
#   bash scripts/soak/faults.sh <fault> [options]
#   ssh <host> 'bash -s' -- <fault> [options] < scripts/soak/faults.sh
# reboot-in-retry and disk-full are driven from the Mac, because they need a hand from outside:
#   bash scripts/soak/faults.sh reboot-in-retry --host <ssh host>
# Every Fault prints its start and end UTC time, its own pass checks, then the checker's report.
# Secrets stay in the Server's .env: database commands run inside the containers, and no .env
# value is read into this script except the Dagster page and Warehouse ports.
# One group, so Bash reads the whole file before running any of it: a Fault can run for many
# minutes, and setup.sh may replace this file meanwhile.
{
set -euo pipefail

SOAK_HOME="${SOAK_HOME:-$HOME/soak}"
SERVER_DIR="${SOAK_SERVER_DIR:-$SOAK_HOME/server}"
CHECKOUT="${SOAK_CHECKOUT:-$SOAK_HOME/checkout}"
STATE_DIR="${SOAK_STATE_DIR:-/var/lib/adops-soak}"
PYTHON="${SOAK_PYTHON:-$SOAK_HOME/venv/bin/python}"
ALERTS="${SOAK_ALERTS:-$STATE_DIR/alerts.jsonl}"
STATE_FILE="${SOAK_STATE_FILE:-$STATE_DIR/soak-state.json}"
ENVIRONMENT="${SOAK_ENVIRONMENT:-stage}"
WAREHOUSE_DB="${SOAK_WAREHOUSE_DB:-warehouse_stage}"
MOMENT_TIMEOUT="${SOAK_FAULT_TIMEOUT:-900}"
TICK_TIMEOUT="${SOAK_TICK_TIMEOUT:-15}"
LOCK_BACKSTOP_SECONDS=$((MOMENT_TIMEOUT * 2 + 300))
if [[ -w "$STATE_DIR" ]]; then
  CLEANUP_LOG="${SOAK_CLEANUP_LOG:-$STATE_DIR/faults-cleanup.log}"
else
  CLEANUP_LOG="${SOAK_CLEANUP_LOG:-${TMPDIR:-/tmp}/adops-soak-faults-cleanup.log}"
fi
BACKUP_MIN_FREE_GB="${SOAK_BACKUP_MIN_FREE_GB:-2}"
FILL_FILE="${SOAK_FILL_FILE:-/var/tmp/adops-soak-fill}"
FILL_BYTES="${SOAK_FILL_BYTES:-}"
SUDO="${SOAK_SUDO-sudo -n}"
SELF="${BASH_SOURCE[0]:-}"
if [[ -f "$SELF" ]]; then
  SCRIPTS="${SOAK_SCRIPTS:-$(cd "$(dirname "$SELF")" && pwd)}"
else
  SCRIPTS="${SOAK_SCRIPTS:-$HOME/scripts/soak}"
fi

LOCK_APP=adops-warehouse-lock
FAULT_APP=adops-soak-fault
DBT_LOCK="x'6462745F'::int, 0"
RESTORE_PROJECT=adops-soak-restore
SOAK_UNITS=(adops-soak-writer.timer adops-soak-alerts.service adops-soak-sampler.service)
EXIT_FAIL=1
EXIT_SETUP=2
EXIT_REFUSED=4
RELOAD_QUERY='{"query": "mutation { reloadRepositoryLocation(repositoryLocationName: \"adops.interface.server:defs\") { __typename ... on WorkspaceLocationEntry { loadStatus locationOrLoadError { __typename } } } }"}'

FAULT="" PIPELINE="" TABLE="" HOST="" HOLD_MINUTES=11 STRETCH="" BACKFILL_FROM=""
MODEL=dbt/models/events.sql RELEASES=3
CHECK_FAULT="" CHECK_SINCE="" CHECK_ENDED=""
RUN="" FAULT_CHECKS_FAILED=0 KEEPER_PID=""
CLEANUP=()

usage() {
  cat >&2 <<'EOF'
usage: scripts/soak/faults.sh <fault> [options]

Faults run on the soak Server's machine:
  source-stop                  stop the shop Source during a scheduled run, start it again
                               inside the run's 300 s retry wait (default --pipeline events_sync)
  kill-worker                  kill -9 a run worker while its dlt package is pending
                               (Linux Trial Machine only; --stretch <rows> lengthens the Sync)
  backfill-overlap             adops backfill while a scheduled run holds the Pipeline Lock,
                               then a scheduled run while a backfill holds it
  backfill-kill                docker kill a backfill after its cursor rewind is written
  overlap-old-release          deploy while a run of the old release waits at its Transform
  overlap-queued-run           deploy while a scheduled run of the old code waits for its lock
  backup-under-load            back up and restore into a separate copy while runs go on
  duckdb-deploy-while-running  deploy during a long DuckDB run (--stretch customers rows)
Faults driven from the Mac (--host <ssh host> is required):
  reboot-in-retry              reboot while a run is in its retry wait, then re-arm the 72 h
                               shutdown and restart the Server
  disk-full                    fill the root disk with one file for --hold minutes (default 11)
Steps the Mac drivers run on the machine, also usable by hand:
  check --fault <name> --since <UTC> [--fault-ended <UTC>]   run the Invariant Checker
  start-server                 start the databases and the Server
  stop-source-until-retry, after-reboot, fill-disk

Options: --pipeline <name> (default shop_sync), --table <incremental table> (default orders),
  --stretch <rows>, --from <date> (backfill start, default today UTC), --model <dbt model in the
  deploy checkout> (default dbt/models/events.sql), --releases <n> (overlap-old-release, default 3)

Exit codes: 0 every Invariant passed; 1 an Invariant or the Fault's own pass check failed;
2 setup error; 3 an Invariant was not checked; 4 the Fault could not reach its moment and
undid what it had changed.
EOF
  exit "${1:-$EXIT_SETUP}"
}

say() {
  echo "$(utc_now) $*"
}

die() {
  echo "faults: $*" >&2
  exit "$EXIT_SETUP"
}

refuse() {
  echo "faults: $*" >&2
  exit "$EXIT_REFUSED"
}

utc_now() {
  date -u +%Y-%m-%dT%H:%M:%SZ
}

pause() {
  sleep "$1" &
  wait $!
}

undo() {
  CLEANUP+=("$*")
}

undo_all() {
  local i
  for ((i = ${#CLEANUP[@]} - 1; i >= 0; i--)); do
    eval "${CLEANUP[$i]}" || echo "faults: cleanup step failed: ${CLEANUP[$i]}" >&2
  done
  CLEANUP=()
}

on_exit() {
  local status=$?
  trap - EXIT INT TERM HUP
  exec 1>&7 2>&8
  # With the SSH link gone the output is a closed pipe, so the cleanup's record goes to a file.
  if ((${#CLEANUP[@]})) && ! say "cleaning up" 2>/dev/null; then
    exec 1>>"$CLEANUP_LOG" 2>&1
    say "output closed; cleaning up fault $FAULT, exit status $status"
  fi
  undo_all
  [[ -n "${WORK:-}" ]] && rm -rf "$WORK"
  exit "$status"
}

# A signal that lands inside a command whose output goes to /dev/null runs the cleanup with that
# redirect still in place, so the cleanup writes to the script's own output, saved here.
exec 7>&1 8>&2
# A Fault run through `ssh host 'bash -s'` gets no hangup when the link drops, only a closed pipe
# at its next write. Ignoring SIGPIPE turns that write into a failed command, so errexit runs the
# EXIT trap instead of the signal killing the script with its locks and stopped Source left.
trap '' PIPE
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

wait_for() {
  local deadline=$((SECONDS + $1))
  shift
  until "$@"; do
    ((SECONDS < deadline)) || return 1
    pause "${POLL_SECONDS:-2}"
  done
}

expect() {
  local what="$1"
  shift
  if "$@"; then
    echo "FAULT PASS: $what"
  else
    echo "FAULT FAIL: $what"
    FAULT_CHECKS_FAILED=1
  fi
}

plain_name() {
  [[ "$1" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || die "not a plain name: $1"
}

env_value() {
  { grep -E "^$1=" "$SERVER_DIR/.env" || true; } | tail -1 | cut -d= -f2- | tr -d "\"' \r"
}

compose() {
  (cd "$SERVER_DIR" && docker compose "$@")
}

warehouse_sql() {
  compose exec -T warehouse psql -v ON_ERROR_STOP=1 -qtA -U warehouse -d "$WAREHOUSE_DB" -c "$1"
}

dagster_sql() {
  compose exec -T dagster_meta sh -c 'psql -v ON_ERROR_STOP=1 -qtA -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<<"$1"
}

shop_sql() {
  compose exec -T shop psql -v ON_ERROR_STOP=1 -qtA -U shop -d shop -c "$1"
}

scheduled_run() {
  dagster_sql "SELECT r.run_id FROM runs r JOIN run_tags t ON t.run_id = r.run_id
    AND t.key = 'dagster/schedule_name' AND t.value = '${1}_schedule'
    WHERE r.status = 'STARTED' AND r.create_timestamp >= '${2:-1970-01-01}'
    ORDER BY r.create_timestamp DESC LIMIT 1"
}

first_scheduled_run_after() {
  dagster_sql "SELECT r.run_id FROM runs r JOIN run_tags t ON t.run_id = r.run_id
    AND t.key = 'dagster/schedule_name' AND t.value = '${1}_schedule'
    WHERE r.create_timestamp >= '$2' ORDER BY r.create_timestamp LIMIT 1"
}

# A query that starts while dbt swaps in a rebuilt table can count it as empty, so live row
# counts are taken only between runs.
live_counts() {
  wait_for "$MOMENT_TIMEOUT" no_server_run_started || refuse "a Server run was still going after ${MOMENT_TIMEOUT} s"
  table_counts compose
}
no_server_run_started() {
  ! any_server_run_started
}
any_server_run_started() {
  [[ "$(dagster_sql "SELECT count(*) FROM runs r JOIN run_tags t ON t.run_id = r.run_id
    AND t.key = 'adops/pipeline' WHERE r.status = 'STARTED'")" -gt 0 ]]
}

run_status() {
  dagster_sql "SELECT status FROM runs WHERE run_id = '$1'"
}

run_finished() {
  [[ "$(run_status "$1")" =~ ^(SUCCESS|FAILURE|CANCELED)$ ]]
}

run_release() {
  dagster_sql "SELECT value FROM run_tags WHERE run_id = '$1' AND key = 'adops/release'"
}

has_release_tag() {
  [[ -n "$(run_release "$1")" ]]
}

last_step_event() {
  dagster_sql "SELECT dagster_event_type FROM event_logs WHERE run_id = '$1'
    AND dagster_event_type LIKE 'STEP_%' ORDER BY id DESC LIMIT 1"
}

in_retry_wait_or_finished() {
  [[ "$(last_step_event "$1")" == STEP_UP_FOR_RETRY ]] || run_finished "$1"
}

worker_pid() {
  dagster_sql "SELECT event FROM event_logs WHERE run_id = '$1'
    AND event LIKE '%Started process for run (pid: %' ORDER BY id DESC LIMIT 1" |
    { grep -o 'pid: [0-9]*' || true; } | head -1 | cut -d' ' -f2
}

pipeline_key() {
  "$PYTHON" -c 'import sys
from adops.infrastructure.warehouse_lock import pipeline_lock_key
print("%d, %d" % pipeline_lock_key(sys.argv[1]))' "$1"
}

adops_lock_held() {
  local k1="${1%%,*}" k2="${1##*, }"
  [[ "$(warehouse_sql "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
    WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 2
    AND l.classid::bigint = ($k1)::bigint & 4294967295
    AND l.objid::bigint = ($k2)::bigint & 4294967295
    AND a.application_name = '$LOCK_APP'")" -gt 0 ]]
}

scheduled_run_in_lock() {
  RUN=$(scheduled_run "$1" "$FAULT_SINCE")
  [[ -n "$RUN" ]] && adops_lock_held "$2"
}

wait_scheduled_run_in_lock() {
  wait_for "$MOMENT_TIMEOUT" scheduled_run_in_lock "$1" "$2" ||
    refuse "no scheduled $1 run held its Pipeline Lock within ${MOMENT_TIMEOUT} s"
  say "scheduled run $RUN of $1 holds its Pipeline Lock"
}

fault_session_holds() {
  [[ "$(warehouse_sql "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
    WHERE a.application_name = '$FAULT_APP-$1' AND l.locktype = 'advisory' AND l.granted")" -gt 0 ]]
}

# A psql session holds the lock until release_lock ends it, so an interrupted Fault cannot leave
# it behind: the EXIT trap ends every session named after this script. If the script is killed
# outright, the session still ends after the longest any Fault holds a lock.
hold_lock() {
  local label="$1" args="$2"
  compose exec -T -e PGAPPNAME="$FAULT_APP-$label" warehouse \
    psql -qtA -U warehouse -d "$WAREHOUSE_DB" \
    -c "SELECT pg_advisory_lock($args)" -c "SELECT pg_sleep($LOCK_BACKSTOP_SECONDS)" >/dev/null 2>&1 &
  undo "release_lock $(printf %q "$label")"
  wait_for "$MOMENT_TIMEOUT" fault_session_holds "$label" ||
    refuse "could not take the $label within ${MOMENT_TIMEOUT} s"
  say "holding the $label"
}

release_lock() {
  warehouse_sql "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity
    WHERE application_name = '$FAULT_APP-$1'" >/dev/null
  say "released the $1"
}

start_shop() {
  compose up -d --wait shop >/dev/null 2>&1
  say "shop Source running"
}

start_server() {
  compose up -d --wait
  compose --profile server up -d --wait --no-build
  say "Server running"
}

served_pipelines() {
  local file
  for file in "$SERVER_DIR"/current/pipelines/*.yaml; do
    basename "$file" .yaml
  done
}

cursor_max() {
  warehouse_sql "SET TIME ZONE 'UTC';
    SELECT to_char(max(updated_at), 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"') FROM raw_shop.$TABLE"
}

stretch_source() {
  local rows="$1" sql
  case "$TABLE" in
    orders)
      sql="INSERT INTO orders (id, customer_id, amount, updated_at)
        SELECT next_id + n, n % 4 + 1, round((random() * 500 + 5)::numeric, 2), now()"
      ;;
    events)
      sql="INSERT INTO events (id, customer_id, kind, updated_at)
        SELECT next_id + n, (next_id + n) % 20 + 1, 'view', now()"
      ;;
    customers)
      sql="INSERT INTO customers (id, email, updated_at)
        SELECT next_id + n, 'soak' || (next_id + n) || '@example.com', now()"
      ;;
    *) die "--stretch works on orders, events or customers, not $TABLE" ;;
  esac
  shop_sql "$sql FROM (SELECT coalesce(max(id), 0) AS next_id FROM $TABLE) AS last,
    generate_series(1, $rows) AS n" >/dev/null
  say "added $rows rows to shop.$TABLE"
}

record_backfill_window() {
  "$PYTHON" - "$STATE_FILE" "$PIPELINE" "$TABLE" "$1" "$2" "$3" <<'PY'
import json
import sys
from pathlib import Path

path, pipeline, table, start, end, before = sys.argv[1:]
state = Path(path)
data = json.loads(state.read_text()) if state.exists() else {}
data.setdefault("cursors", {})
data.setdefault("backfills", []).append(
    {"pipeline": pipeline, "table": table, "start": start, "end": end, "cursor_before": before or None}
)
state.write_text(json.dumps(data, indent=2) + "\n")
PY
  say "backfill window $1 .. $2 recorded in $STATE_FILE (cursor before ${3:-unknown})"
}

start_backfill() {
  local name="$1"
  docker rm -f "$name" >/dev/null 2>&1 || true
  undo "stop_backfill $name"
  compose --profile server run --rm --no-deps -T --name "$name" dagster_daemon \
    adops backfill "$PIPELINE" "$TABLE" --from "$BACKFILL_FROM" --env "$ENVIRONMENT" \
    --project /project/current >"$WORK/$name.log" 2>&1 &
  BACKFILL_PID=$!
  say "started $name: adops backfill $PIPELINE $TABLE --from $BACKFILL_FROM"
}

backfill_running() {
  kill -0 "$BACKFILL_PID" 2>/dev/null
}

# A killed backfill leaves its Dagster run STARTED, and the Schedule skips every later tick of the
# Pipeline until that run is cleared, so on cleanup a backfill is let finish rather than killed.
stop_backfill() {
  if [[ -n "${BACKFILL_PID:-}" ]] && backfill_running; then
    release_fault_sessions
    say "letting $1 finish before cleanup"
    wait_for "$MOMENT_TIMEOUT" not backfill_running || say "$1 still running; removing it"
  fi
  docker rm -f "$1" >/dev/null 2>&1 || true
}

not() {
  ! "$@"
}

release_fault_sessions() {
  warehouse_sql "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity
    WHERE application_name LIKE '$FAULT_APP-%'" >/dev/null
}

unscheduled_run_since() {
  dagster_sql "SELECT r.run_id FROM runs r WHERE r.pipeline_name = '$PIPELINE'
    AND r.create_timestamp >= '$1' AND NOT EXISTS (SELECT 1 FROM run_tags t
    WHERE t.run_id = r.run_id AND t.key = 'dagster/schedule_name')
    ORDER BY r.create_timestamp LIMIT 1"
}

tick_skipped_since() {
  [[ "$(dagster_sql "SELECT count(*) FROM job_ticks WHERE status = 'SKIPPED'
    AND timestamp >= '$1'
    AND tick_body::json->>'skip_reason' = 'Pipeline $PIPELINE is still running'")" -gt 0 ]]
}

no_scheduled_run_since() {
  [[ -z "$(first_scheduled_run_after "$PIPELINE" "$1")" ]]
}

only_started_run() {
  [[ "$(dagster_sql "SELECT count(*) FROM runs WHERE status IN ('STARTING', 'STARTED')
    AND run_id <> '$1'")" -eq 0 ]]
}

# server-recover runs before the daemon starts, marks the dead run FAILURE and sends its alert.
# Restarting the daemon also ends the runs inside it, so it waits until no other run is going.
clear_dead_run() {
  [[ "$(run_status "$1")" =~ ^(STARTING|STARTED)$ ]] || return 0
  wait_for "$MOMENT_TIMEOUT" only_started_run "$1" ||
    { echo "faults: run $1 is still STARTED; restart dagster_daemon when no run is going" >&2; return 1; }
  compose --profile server restart dagster_daemon >/dev/null 2>&1
  wait_for 120 run_finished "$1"
  say "restarted dagster_daemon: server-recover marked run $1 $(run_status "$1")"
}

finish_backfill() {
  local name="$1" status=0
  wait "$BACKFILL_PID" || status=$?
  say "$name exited $status; last lines of its output:"
  tail -5 "$WORK/$name.log" | sed 's/^/  | /'
  return "$status"
}

make_release() {
  local model="$CHECKOUT/$MODEL"
  [[ -f "$model" ]] || die "no $MODEL in the deploy checkout $CHECKOUT"
  printf '{# soak release %s #}\n' "$(utc_now)" >>"$model"
  git -C "$CHECKOUT" -c user.name=soak -c user.email=soak@localhost \
    commit -q -am "Soak release $(utc_now)"
  git -C "$CHECKOUT" rev-parse HEAD
}

server_release() {
  compose --profile server run --rm --no-deps -T -v "$CHECKOUT:/checkout:ro" dagster_daemon \
    adops server-release --server-dir /project --from /checkout --commit "$1"
  say "released $1 into releases/$1"
}

reload_server() {
  local port response expected
  port=$(env_value DAGSTER_WEBSERVER_PORT)
  response=$(curl --fail --silent --show-error -X POST "http://127.0.0.1:$port/graphql" \
    -H 'Content-Type: application/json' --data "$RELOAD_QUERY")
  for expected in '"__typename": *"WorkspaceLocationEntry"' '"loadStatus": *"LOADED"' \
    '"locationOrLoadError": *\{ *"__typename": *"RepositoryLocation"'; do
    grep -Eq "$expected" <<<"$response" || die "the Server did not load the new release: $response"
  done
  say "Server reloaded its Pipelines and Schedules"
}

changed_run() {
  compose --profile server run --rm --no-deps -T dagster_daemon \
    adops run --all --changed --env "$ENVIRONMENT" --project /project/current
}

start_changed_run() {
  changed_run >"$WORK/deploy-run.log" 2>&1 &
  DEPLOY_PID=$!
  say "started the deploy's changed-only run"
}

finish_changed_run() {
  local status=0
  wait "$DEPLOY_PID" || status=$?
  say "deploy run exited $status; last lines of its output:"
  tail -5 "$WORK/deploy-run.log" | sed 's/^/  | /'
  return "$status"
}

fingerprints_match() {
  local saved current
  saved=$(warehouse_sql "SELECT step || ' ' || fingerprint FROM adops._adops_step_fingerprints
    WHERE pipeline = '$1' ORDER BY step COLLATE \"C\"")
  current=$("$PYTHON" - "$2" "$1" <<'PY' | LC_ALL=C sort
import sys
from pathlib import Path

from adops.application.run_pipeline import current_fingerprints
from adops.domain.loader import load_pipeline
from adops.infrastructure.step_fingerprint_store import ProjectTree

root, name = Path(sys.argv[1]), sys.argv[2]
pipeline = load_pipeline((root / "pipelines" / f"{name}.yaml").read_text())
for step, fingerprint in current_fingerprints(pipeline.steps, ProjectTree(root)):
    print(step, fingerprint)
PY
)
  [[ -n "$saved" && "$saved" == "$current" ]]
}

expect_fingerprints() {
  local pipeline
  for pipeline in $(served_pipelines); do
    expect "saved Step Fingerprints of $pipeline equal releases/$1" \
      fingerprints_match "$pipeline" "$SERVER_DIR/releases/$1"
  done
}

next_tick_on_release() {
  local run
  run=$(first_scheduled_run_after "$1" "$2")
  [[ -n "$run" ]] && has_release_tag "$run" && NEXT_RUN="$run"
}

expect_next_tick_release() {
  local after="$1" sha="$2" tag
  NEXT_RUN=""
  wait_for "$MOMENT_TIMEOUT" next_tick_on_release "$PIPELINE" "$after" ||
    refuse "no scheduled $PIPELINE run tagged with a release started after $after"
  tag=$(run_release "$NEXT_RUN")
  say "next scheduled run $NEXT_RUN of $PIPELINE carries adops/release $tag"
  expect "next tick runs releases/$sha" test "${tag##*/}" == "$sha"
}

lock_or_retry() {
  adops_lock_held "$1" || in_retry_wait_or_finished "$RUN"
}

# The scheduled run waits at a Pipeline Lock the Fault holds while the Source stops, so its Sync
# always meets a stopped Source; a stop timed against a running Sync of a few seconds misses.
stop_source_under_scheduled_run() {
  local key
  key=$(pipeline_key "$PIPELINE")
  wait_pipeline_idle
  hold_lock "Pipeline Lock" "$key"
  RUN=""
  wait_for "$MOMENT_TIMEOUT" scheduled_run_waiting ||
    refuse "no scheduled $PIPELINE run started within ${MOMENT_TIMEOUT} s"
  say "scheduled run $RUN of $PIPELINE waits at the Pipeline Lock the Fault holds"
  undo start_shop
  compose stop shop >/dev/null 2>&1
  say "stopped the shop Source"
  release_lock "Pipeline Lock"
  POLL_SECONDS=0.5 wait_for 120 lock_or_retry "$key" ||
    refuse "run $RUN did not take its Pipeline Lock after the Fault released it"
  say "run $RUN took its Pipeline Lock with the Source stopped"
  wait_for "$MOMENT_TIMEOUT" in_retry_wait_or_finished "$RUN" ||
    refuse "run $RUN reached neither its retry wait nor its end within ${MOMENT_TIMEOUT} s"
  run_finished "$RUN" &&
    refuse "run $RUN ended $(run_status "$RUN") instead of waiting to retry; the Fault missed its moment"
  say "run $RUN is in its retry wait"
}

fault_source_stop() {
  stop_source_under_scheduled_run
  start_shop
  wait_for "$MOMENT_TIMEOUT" run_finished "$RUN" || refuse "run $RUN did not end after the retry"
  say "run $RUN ended $(run_status "$RUN")"
}

stop_source_until_retry() {
  stop_source_under_scheduled_run
  say "the shop Source stays stopped for the reboot"
  CLEANUP=()
}

dlt_package_pending() {
  local dir
  for dir in "$SERVER_DIR/.adops/dlt/$ENVIRONMENT/adops_${PIPELINE}_"*; do
    if [[ -n "$(find "$dir/normalize/extracted" "$dir/load/new" "$dir/load/normalized" \
      -mindepth 1 -maxdepth 1 2>/dev/null | head -1)" ]]; then
      PENDING_DIR="$dir"
      return 0
    fi
  done
  return 1
}

pending_or_finished() {
  dlt_package_pending || run_finished "$1"
}

host_pid_of() {
  local host_pid
  for host_pid in $(docker top "$1" -eo pid | tail -n +2); do
    if [[ "$(awk '/^NSpid:/ { print $NF }' "/proc/$host_pid/status" 2>/dev/null)" == "$2" ]]; then
      echo "$host_pid"
      return 0
    fi
  done
  return 1
}

fault_kill_worker() {
  if [[ ! -r /proc/self/status ]] || ! command -v ss >/dev/null; then
    die "kill-worker runs on the Linux Trial Machine: it needs /proc and ss"
  fi
  local key pid host_pid port container connections
  key=$(pipeline_key "$PIPELINE")
  port=$(env_value WAREHOUSE_PORT)
  container=$(compose ps -q dagster_daemon)
  [[ -n "$STRETCH" ]] && stretch_source "$STRETCH"
  wait_scheduled_run_in_lock "$PIPELINE" "$key"
  pid=$(worker_pid "$RUN")
  [[ -n "$pid" ]] || refuse "run $RUN has no 'Started process for run' event; nothing was killed"
  host_pid=$(host_pid_of "$container" "$pid") ||
    refuse "worker pid $pid of run $RUN is not in the daemon container; nothing was killed"
  connections=$($SUDO ss -tnpH state established "( dport = :$port )")
  grep -q "pid=$host_pid," <<<"$connections" ||
    refuse "host pid $host_pid has no Warehouse connection; nothing was killed"
  say "run $RUN worker: pid $pid in the daemon container, host pid $host_pid, connected to the Warehouse"
  POLL_SECONDS=0.2 wait_for "$MOMENT_TIMEOUT" pending_or_finished "$RUN" || true
  dlt_package_pending ||
    refuse "no pending dlt package for $PIPELINE while run $RUN ran; nothing was killed"
  $SUDO kill -9 "$host_pid"
  say "killed host pid $host_pid with a pending dlt package in ${PENDING_DIR#"$SERVER_DIR"/}"
  wait_for "$MOMENT_TIMEOUT" run_finished "$RUN" || refuse "run $RUN still not ended after the kill"
  say "run $RUN ended $(run_status "$RUN")"
}

fault_backfill_overlap() {
  local key start end before since
  key=$(pipeline_key "$PIPELINE")
  before=$(cursor_max)
  wait_pipeline_idle
  hold_lock "dbt Lock" "$DBT_LOCK"
  wait_scheduled_run_in_lock "$PIPELINE" "$key"
  pause 15
  start=$(utc_now)
  start_backfill adops-soak-backfill
  pause 15
  expect "backfill waits while scheduled run $RUN holds the Pipeline Lock" kill -0 "$BACKFILL_PID"
  release_lock "dbt Lock"
  wait_for "$MOMENT_TIMEOUT" run_finished "$RUN" || refuse "run $RUN did not end"
  say "scheduled run $RUN ended $(run_status "$RUN")"
  expect "backfill that waited for the scheduled run passed" finish_backfill adops-soak-backfill
  end=$(utc_now)
  record_backfill_window "$start" "$end" "$before"

  before=$(cursor_max)
  wait_pipeline_idle
  hold_lock "dbt Lock" "$DBT_LOCK"
  start=$(utc_now)
  since=$(date -u '+%Y-%m-%d %H:%M:%S')
  start_backfill adops-soak-backfill
  wait_for 120 backfill_holds_lock "$key" || refuse "the backfill never took the Pipeline Lock"
  say "the backfill holds the Pipeline Lock; waiting for the next $PIPELINE schedule tick"
  wait_for "$MOMENT_TIMEOUT" tick_skipped_since "$since" ||
    refuse "no $PIPELINE schedule tick came while the backfill held the lock"
  say "the $PIPELINE tick was skipped: the backfill is a run of the same Pipeline"
  expect "no scheduled $PIPELINE run started while the backfill held the Pipeline Lock" \
    no_scheduled_run_since "$since"
  release_lock "dbt Lock"
  expect "backfill that held the Pipeline Lock through a tick passed" finish_backfill adops-soak-backfill
  end=$(utc_now)
  record_backfill_window "$start" "$end" "$before"
}

scheduled_run_waiting() {
  RUN=$(scheduled_run "$PIPELINE" "$FAULT_SINCE")
  [[ -n "$RUN" ]]
}

pipeline_idle() {
  [[ "$(dagster_sql "SELECT count(*) FROM runs WHERE pipeline_name = '$PIPELINE'
    AND status IN ('QUEUED', 'NOT_STARTED', 'STARTING', 'STARTED')")" -eq 0 ]]
}

# A run already going would wait at a lock the Fault holds, and the Schedule skips every tick
# while it waits, so a Fault that holds a lock starts only when the Pipeline is idle.
wait_pipeline_idle() {
  wait_for "$MOMENT_TIMEOUT" pipeline_idle || refuse "a $PIPELINE run was still going after ${MOMENT_TIMEOUT} s"
}

no_scheduled_run() {
  [[ -z "$(scheduled_run "$PIPELINE")" ]]
}

backfill_holds_lock() {
  no_scheduled_run && adops_lock_held "$1"
}

rewind_written() {
  backfill_holds_lock "$1" && [[ -n "$(find "$SERVER_DIR/.adops/dlt/$ENVIRONMENT/" -path "*adops_${PIPELINE}_*/state.json" \
    -newer "$WORK/backfill-start" 2>/dev/null | head -1)" ]]
}

fault_backfill_kill() {
  local key start end before since run
  key=$(pipeline_key "$PIPELINE")
  stretch_source "${STRETCH:-300000}"
  before=$(cursor_max)
  wait_pipeline_idle
  touch "$WORK/backfill-start"
  start=$(utc_now)
  since=$(date -u '+%Y-%m-%d %H:%M:%S')
  start_backfill adops-soak-backfill
  POLL_SECONDS=0.5 wait_for "$MOMENT_TIMEOUT" rewind_written "$key" ||
    refuse "the backfill never wrote its cursor rewind while holding the Pipeline Lock"
  docker kill adops-soak-backfill >/dev/null 2>&1 ||
    refuse "the backfill ended before it could be killed; add a larger --stretch"
  end=$(utc_now)
  say "killed the backfill container after its cursor rewind was written"
  finish_backfill adops-soak-backfill || true
  record_backfill_window "$start" "$end" "$before"
  run=$(unscheduled_run_since "$since")
  [[ -n "$run" ]] || refuse "the killed backfill left no Dagster run to check"
  undo "clear_dead_run $run"
  say "the killed backfill's Dagster run $run is $(run_status "$run")"
  expect "the killed backfill's run $run is not left STARTED (a STARTED run makes the Schedule skip $PIPELINE)" \
    not test "$(run_status "$run")" == STARTED
}

old_release_folder_kept() {
  [[ -d "$SERVER_DIR/releases/$1" ]]
}

fault_overlap_old_release() {
  local key old sha i
  key=$(pipeline_key "$PIPELINE")
  hold_lock "dbt Lock" "$DBT_LOCK"
  wait_scheduled_run_in_lock "$PIPELINE" "$key"
  wait_for 60 has_release_tag "$RUN" || refuse "run $RUN has no adops/release tag"
  old=$(run_release "$RUN")
  old="${old##*/}"
  pause 15
  say "run $RUN of releases/$old synced and waits for the dbt Lock at its Transform"
  for ((i = 1; i <= RELEASES; i++)); do
    sha=$(make_release)
    server_release "$sha"
  done
  say "release folders now: $(cd "$SERVER_DIR/releases" && echo *)"
  expect "releases/$old kept while run $RUN uses it, after $RELEASES newer releases" \
    old_release_folder_kept "$old"
  reload_server
  start_changed_run
  release_lock "dbt Lock"
  wait_for "$MOMENT_TIMEOUT" run_finished "$RUN" || refuse "run $RUN did not end"
  expect "run $RUN of the old release ended SUCCESS" test "$(run_status "$RUN")" == SUCCESS
  expect "deploy run passed" finish_changed_run
  expect_fingerprints "$sha"
}

fault_overlap_queued_run() {
  local key old sha after
  key=$(pipeline_key "$PIPELINE")
  wait_pipeline_idle
  hold_lock "Pipeline Lock" "$key"
  RUN=""
  wait_for "$MOMENT_TIMEOUT" scheduled_run_waiting || refuse "no scheduled $PIPELINE run started"
  wait_for 60 has_release_tag "$RUN" || refuse "run $RUN has no adops/release tag"
  old=$(run_release "$RUN")
  say "scheduled run $RUN of ${old##*/} waits for the Pipeline Lock"
  sha=$(make_release)
  server_release "$sha"
  reload_server
  release_lock "Pipeline Lock"
  wait_for "$MOMENT_TIMEOUT" adops_lock_held "$key" ||
    refuse "run $RUN never took the Pipeline Lock"
  say "run $RUN of the old code holds the Pipeline Lock; the deploy run goes next"
  start_changed_run
  wait_for "$MOMENT_TIMEOUT" run_finished "$RUN" || refuse "run $RUN did not end"
  expect "queued run $RUN of the old code ended SUCCESS" test "$(run_status "$RUN")" == SUCCESS
  expect "deploy run passed" finish_changed_run
  after=$(date -u '+%Y-%m-%d %H:%M:%S')
  expect_fingerprints "$sha"
  expect_next_tick_release "$after" "$sha"
}

table_counts() {
  local query="SELECT table_schema || '.' || table_name || ' ' ||
    (xpath('/row/c/text()', query_to_xml(format('SELECT count(*) AS c FROM %I.%I',
    table_schema, table_name), false, true, '')))[1]::text
    FROM information_schema.tables
    WHERE table_schema IN ('raw_shop', 'analytics', 'adops') AND table_type = 'BASE TABLE'
    AND table_name NOT LIKE '%\_\_dbt\_backup' AND table_name NOT LIKE '%\_\_dbt\_tmp'
    ORDER BY table_schema, table_name"
  local try
  # A dbt rebuild can still drop a table between listing and counting it, so try again.
  for try in 1 2 3; do
    "$@" exec -T warehouse psql -v ON_ERROR_STOP=1 -qtA -U warehouse -d "$WAREHOUSE_DB" \
      -c "$query" 2>/dev/null && return 0
    ((try == 3)) || pause 5
  done
  "$@" exec -T warehouse psql -v ON_ERROR_STOP=1 -qtA -U warehouse -d "$WAREHOUSE_DB" -c "$query"
}

load_record_keys() {
  "$@" exec -T warehouse psql -v ON_ERROR_STOP=1 -qtA -U warehouse -d "$WAREHOUSE_DB" -c \
    "SELECT k FROM (SELECT run_id || ' ' || step || ' ' || coalesce(table_name, '-') AS k
     FROM adops._adops_load_history) AS keys ORDER BY k COLLATE \"C\""
}

restore_compose() {
  (cd "$WORK/restore" && docker compose -p "$RESTORE_PROJECT" "$@")
}

remove_restore() {
  [[ -d "$WORK/restore" ]] || return 0
  restore_compose down -v --remove-orphans >/dev/null 2>&1
  say "removed the restored copy (compose project $RESTORE_PROJECT and its volumes)"
}

# A run deletes the fingerprints of the Steps it is about to run and saves them again as each
# passes, so this table may hold fewer rows mid-run; only its presence is compared.
REWRITTEN_TABLE="adops._adops_step_fingerprints"
no_restored_row_missing() {
  local name count live
  while read -r name count; do
    live=$(awk -v t="$name" '$1 == t { print $2 }' "$WORK/live-after.txt")
    if [[ -z "$live" || ("$name" != "$REWRITTEN_TABLE" && "$live" -lt "$count") ]]; then
      echo "  $name: restored $count, live ${live:-missing}"
      return 1
    fi
  done <"$WORK/restored.txt"
}

live_rows_kept() {
  local name count after
  while read -r name count; do
    after=$(awk -v t="$name" '$1 == t { print $2 }' "$WORK/live-after-restore.txt")
    [[ -n "$after" && ("$name" == "$REWRITTEN_TABLE" || "$after" -ge "$count") ]] || return 1
  done <"$WORK/live-before.txt"
}

fault_backup_under_load() {
  local free_gb live_project
  live_project=$(compose config --format json | "$PYTHON" -c 'import json, sys; print(json.load(sys.stdin)["name"])')
  [[ "$live_project" != "$RESTORE_PROJECT" ]] || die "the live Server is compose project $RESTORE_PROJECT"
  df -P "$SOAK_HOME"
  free_gb=$(df -Pk "$SOAK_HOME" | awk 'NR == 2 { print int($4 / 1024 / 1024) }')
  ((free_gb >= BACKUP_MIN_FREE_GB)) ||
    refuse "free disk ${free_gb} GB is below ${BACKUP_MIN_FREE_GB} GB; nothing was dumped"
  live_counts >"$WORK/live-before.txt"
  wait_for "$MOMENT_TIMEOUT" any_server_run_started || refuse "no Server run in progress"
  say "Server runs in progress; dumping without stopping the Server"
  compose exec -T dagster_meta sh -c 'pg_dump -Fc -U "$POSTGRES_USER" "$POSTGRES_DB"' >"$WORK/dagster.dump"
  compose exec -T warehouse pg_dump -Fc -U warehouse "$WAREHOUSE_DB" >"$WORK/warehouse.dump"
  live_counts >"$WORK/live-after.txt"
  say "dumped: $(du -h "$WORK/dagster.dump" "$WORK/warehouse.dump" | awk '{ print $2 " " $1 }' | xargs)"

  mkdir "$WORK/restore"
  cp "$SERVER_DIR/docker-compose.yml" "$WORK/restore/"
  cp -R "$SERVER_DIR/warehouse_init" "$SERVER_DIR/seed" "$WORK/restore/"
  awk -F= -v OFS== '$1 ~ /^(SHOP|WAREHOUSE|DAGSTER_PG)_PORT$/ { $2 = $2 + 100 } 1' \
    "$SERVER_DIR/.env" >"$WORK/restore/.env"
  undo remove_restore
  restore_compose up -d --wait warehouse dagster_meta >/dev/null 2>&1
  say "restore copy started as compose project $RESTORE_PROJECT, ports +100"
  restore_compose exec -T dagster_meta \
    sh -c 'pg_restore --clean --if-exists --no-owner -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
    <"$WORK/dagster.dump"
  restore_compose exec -T warehouse \
    pg_restore --clean --if-exists --no-owner -U warehouse -d "$WAREHOUSE_DB" <"$WORK/warehouse.dump"
  table_counts restore_compose >"$WORK/restored.txt"
  load_record_keys restore_compose >"$WORK/restored-loads.txt"
  load_record_keys compose >"$WORK/live-loads.txt"
  say "restored tables and row counts:"
  sed 's/^/  | /' "$WORK/restored.txt"
  expect "restored copy has every live table, none with more rows than the live one" \
    no_restored_row_missing
  expect "restored copy has $(wc -l <"$WORK/restored-loads.txt" | tr -d ' ') Load Records, all present live" \
    test -s "$WORK/restored-loads.txt" -a -z "$(LC_ALL=C comm -23 "$WORK/restored-loads.txt" "$WORK/live-loads.txt")"
  remove_restore
  rm -rf "$WORK/restore"
  live_counts >"$WORK/live-after-restore.txt"
  say "live row counts before the dump, then after the restore check:"
  LC_ALL=C join -a 1 -a 2 -e - -o 0,1.2,2.2 <(LC_ALL=C sort "$WORK/live-before.txt") \
    <(LC_ALL=C sort "$WORK/live-after-restore.txt") |
    sed 's/^/  | /'
  expect "live Warehouse lost no rows" live_rows_kept
  docker compose ls --all
  expect "only the live compose project is left" \
    test -z "$(docker compose ls --all --quiet --filter "name=$RESTORE_PROJECT")"
}

duckdb_lock_file() {
  "$PYTHON" - "$SERVER_DIR/current" "$ENVIRONMENT" <<'PY'
import sys
from pathlib import Path

import yaml

project, environment = Path(sys.argv[1]), sys.argv[2]
warehouse = yaml.safe_load((project / "adops.yaml").read_text())["environments"][environment]["warehouse"]
if warehouse.get("type") == "duckdb":
    print(project / (warehouse["path"] + ".lock"))
PY
}

duckdb_run_holds_lock() {
  RUN=$(scheduled_run "$PIPELINE" "$FAULT_SINCE")
  [[ -n "$RUN" ]] || return 1
  if [[ -r /proc/locks ]]; then
    grep -q ":$(stat -L -c %i "$LOCK_FILE") " /proc/locks
  else
    [[ "$(last_step_event "$RUN")" == STEP_START ]]
  fi
}

fault_duckdb_deploy_while_running() {
  local sha status=0 began took after first_id
  LOCK_FILE=$(duckdb_lock_file)
  [[ -n "$LOCK_FILE" ]] || die "$ENVIRONMENT is not on a DuckDB Warehouse in $SERVER_DIR/current/adops.yaml"
  if [[ -n "$STRETCH" ]]; then
    first_id=$(shop_sql "SELECT coalesce(max(id), 0) + 1 FROM $TABLE")
    undo "shop_sql 'DELETE FROM $TABLE WHERE id >= $first_id' >/dev/null && say 'removed the added shop.$TABLE rows'"
    stretch_source "$STRETCH"
  fi
  wait_for "$MOMENT_TIMEOUT" duckdb_run_holds_lock ||
    refuse "no scheduled $PIPELINE run held the DuckDB lock within ${MOMENT_TIMEOUT} s"
  say "scheduled run $RUN holds the DuckDB lock"
  sha=$(make_release)
  server_release "$sha"
  reload_server
  began=$SECONDS
  changed_run >"$WORK/deploy-run.log" 2>&1 || status=$?
  took=$((SECONDS - began))
  say "deploy run exited $status after $took s, while run $RUN was $(run_status "$RUN"); last lines:"
  tail -5 "$WORK/deploy-run.log" | sed 's/^/  | /'
  if [[ "$status" -eq 0 ]]; then
    say "the deploy run waited for the DuckDB lock and then ran"
  else
    say "the deploy run refused; check above that it names the held lock"
  fi
  wait_for "$MOMENT_TIMEOUT" run_finished "$RUN" || refuse "run $RUN did not end"
  expect "held run $RUN ended SUCCESS" test "$(run_status "$RUN")" == SUCCESS
  after=$(date -u '+%Y-%m-%d %H:%M:%S')
  expect_next_tick_release "$after" "$sha"
}

remote() {
  ssh -o BatchMode=yes "$HOST" bash -s -- "$@" <"$SELF"
}

ssh_up() {
  ssh -o BatchMode=yes -o ConnectTimeout=5 "$HOST" true 2>/dev/null
}

fault_reboot_in_retry() {
  undo "remote start-server >/dev/null 2>&1 || echo 'faults: start the Server on $HOST by hand' >&2"
  remote stop-source-until-retry --pipeline "$PIPELINE"
  say "rebooting $HOST"
  ssh -o BatchMode=yes "$HOST" 'sudo systemctl reboot' 2>/dev/null || true
  pause 30
  wait_for "$MOMENT_TIMEOUT" ssh_up || die "$HOST did not come back within ${MOMENT_TIMEOUT} s"
  say "$HOST is back"
  local status=0
  remote after-reboot || status=$?
  if ((status == EXIT_REFUSED)); then
    CLEANUP=()
    refuse "the 72 h credit guard is shutting $HOST down; no check was run"
  fi
  if ((status == 0)); then
    CLEANUP=()
  else
    FAULT_CHECKS_FAILED=1
  fi
}

after_reboot() {
  local boot running scheduled=unknown
  boot=$(date -u -d "$(uptime -s)" '+%Y-%m-%d %H:%M:%S')
  say "booted $boot UTC; waiting $((HOLD_MINUTES * 60)) s, one schedule tick, before starting anything"
  pause $((HOLD_MINUTES * 60))
  running=$(compose --profile server ps --status running --services 2>/dev/null | sort | xargs)
  say "containers running without help: ${running:-none}"
  if [[ " $running " == *" dagster_meta "* ]]; then
    scheduled=$(dagster_sql "SELECT count(*) FROM runs WHERE create_timestamp >= '$boot'")
  fi
  if [[ " $running " == *" dagster_daemon "* ]]; then
    echo "FINDING: the Server came back by itself after the reboot; runs created since boot: $scheduled"
  else
    echo "FINDING: the Server did not come back by itself after the reboot; runs created since boot: $scheduled"
  fi
  rearm_shutdown
  start_server
  expect "runs the reboot cut off were marked finished" wait_for "$MOMENT_TIMEOUT" no_run_left_from "$boot"
  expect "soak units active: ${SOAK_UNITS[*]}" systemctl is-active "${SOAK_UNITS[@]}"
  return "$FAULT_CHECKS_FAILED"
}
# The checker must not read the runs before server-recover has marked the cut-off ones failed.
no_run_left_from() {
  [[ "$(dagster_sql "SELECT count(*) FROM runs WHERE status IN ('STARTING', 'STARTED') AND create_timestamp < '$1'")" == 0 ]]
}

rearm_shutdown() {
  local first deadline left
  first=$(date -u -d "$(cat "$STATE_DIR/first-boot")" +%s)
  deadline=$((first + 72 * 3600))
  left=$(((deadline - $(date -u +%s)) / 60))
  say "first boot $(cat "$STATE_DIR/first-boot"); 72 h shutdown due $(date -u -d "@$deadline" '+%Y-%m-%d %H:%M') UTC; $left minutes left"
  if ((left <= 0)); then
    $SUDO shutdown -h now
    refuse "the 72 h credit guard has passed: shutting down now instead of arming a new 72 h"
  fi
  $SUDO shutdown -h "+$left"
  $SUDO shutdown --show 2>&1
}

close_keeper() {
  exec 3>&-
  [[ -n "$KEEPER_PID" ]] && wait "$KEEPER_PID" 2>/dev/null || true
  KEEPER_PID=""
}

remove_fill_via_keeper() {
  if [[ -n "$KEEPER_PID" ]] && kill -0 "$KEEPER_PID" 2>/dev/null &&
    echo "$SUDO rm -f $FILL_FILE; df -P /; echo keeper-done" >&3 2>/dev/null; then
    say "asked the pre-opened session to remove $FILL_FILE"
  else
    ssh -o BatchMode=yes "$HOST" "$SUDO rm -f $FILL_FILE" ||
      echo "faults: remove $FILL_FILE on $HOST by hand" >&2
  fi
}

keeper_ready() {
  grep -q keeper-ready "$WORK/keeper.log"
}

disk_recovered() {
  local avail_kb
  avail_kb=$(ssh -o BatchMode=yes "$HOST" df -Pk / | awk 'NR == 2 { print $4 }')
  ((avail_kb > 1024 * 1024))
}

fault_disk_full() {
  mkfifo "$WORK/keeper"
  ssh -o BatchMode=yes -T "$HOST" bash <"$WORK/keeper" >"$WORK/keeper.log" 2>&1 &
  KEEPER_PID=$!
  exec 3>"$WORK/keeper"
  undo close_keeper
  undo remove_fill_via_keeper
  echo 'echo keeper-ready' >&3
  wait_for 60 keeper_ready || die "the second SSH session to $HOST did not open"
  say "pre-opened SSH session ready"
  remote fill-disk --hold "$HOLD_MINUTES" || say "fill-disk ended with status $?"
  remove_fill_via_keeper
  close_keeper
  CLEANUP=()
  say "pre-opened session output:"
  sed 's/^/  | /' "$WORK/keeper.log"
  ssh -o BatchMode=yes "$HOST" df -P /
  expect "root disk on $HOST has more than 1 GB free again" disk_recovered
}

fill_disk() {
  local blocks size bytes
  # A container or VM on a Mac shares the Mac's disk, so the whole-disk fill runs only where
  # setup.sh made the Trial Machine; elsewhere SOAK_FILL_BYTES must give a size.
  [[ -n "$FILL_BYTES" || -f "$STATE_DIR/first-boot" ]] ||
    die "fill-disk fills the whole disk, so it runs only on the Trial Machine ($STATE_DIR/first-boot is missing here); set SOAK_FILL_BYTES to test it elsewhere"
  undo "$SUDO rm -f $FILL_FILE && say 'removed $FILL_FILE'"
  if [[ -n "$FILL_BYTES" ]]; then
    bytes="$FILL_BYTES"
  else
    read -r blocks size < <(stat -f -c '%f %S' "$(dirname "$FILL_FILE")")
    bytes=$((blocks * size))
  fi
  $SUDO fallocate -l "$bytes" "$FILL_FILE" ||
    $SUDO fallocate -l $((bytes - 64 * 1024 * 1024)) "$FILL_FILE"
  df -P "$(dirname "$FILL_FILE")"
  say "disk filled with $FILL_FILE; holding it for $HOLD_MINUTES minutes"
  pause $((HOLD_MINUTES * 60))
  undo_all
  df -P "$(dirname "$FILL_FILE")"
}

run_checker() {
  local status=0
  rm -f "$STATE_FILE.next"
  "$PYTHON" "$SCRIPTS/check_invariants.py" --server-dir "$SERVER_DIR" --fault "$1" \
    --since "$2" --fault-ended "$3" --state "$STATE_FILE" --save-samples "$STATE_FILE.next" \
    --alerts "$ALERTS" --tick-timeout "$TICK_TIMEOUT" || status=$?
  if [[ -f "$STATE_FILE.next" ]]; then
    mv "$STATE_FILE.next" "$STATE_FILE"
  fi
  return "$status"
}

inject() {
  local start end status=0
  start=$(utc_now)
  say "fault $FAULT started $start"
  "fault_${FAULT//-/_}"
  undo_all
  end=$(utc_now)
  say "fault $FAULT ended $end"
  if [[ -n "$HOST" ]]; then
    remote check --fault "$FAULT" --since "$start" --fault-ended "$end" || status=$?
  else
    run_checker "$FAULT" "$start" "$end" || status=$?
  fi
  if ((FAULT_CHECKS_FAILED && status == 0)); then
    status=$EXIT_FAIL
  fi
  return "$status"
}

FAULT="${1:-}"
[[ $# -gt 0 ]] && shift
while (($#)); do
  case "$1" in
    --pipeline) PIPELINE="$2" ;;
    --table) TABLE="$2" ;;
    --host) HOST="$2" ;;
    --hold) HOLD_MINUTES="$2" ;;
    --stretch) STRETCH="$2" ;;
    --from) BACKFILL_FROM="$2" ;;
    --model) MODEL="$2" ;;
    --releases) RELEASES="$2" ;;
    --fault) CHECK_FAULT="$2" ;;
    --since) CHECK_SINCE="$2" ;;
    --fault-ended) CHECK_ENDED="$2" ;;
    -h | --help) usage 0 ;;
    *) usage ;;
  esac
  [[ $# -ge 2 ]] || usage
  shift 2
done

case "$FAULT" in
  source-stop | reboot-in-retry) PIPELINE="${PIPELINE:-events_sync}" ;;
  duckdb-deploy-while-running) TABLE="${TABLE:-customers}" ;;
esac
PIPELINE="${PIPELINE:-shop_sync}"
if [[ -z "$TABLE" ]]; then
  [[ "$PIPELINE" == events_sync ]] && TABLE=events || TABLE=orders
fi
plain_name "$PIPELINE"
plain_name "$TABLE"
[[ "$HOLD_MINUTES$RELEASES${STRETCH:-0}" =~ ^[0-9]+$ ]] || die "--hold, --releases and --stretch take whole numbers"
BACKFILL_FROM="${BACKFILL_FROM:-$(date -u +%Y-%m-%d)}"
# A Fault acts only on scheduled runs created after it started, never on one left from before.
FAULT_SINCE=$(date -u '+%Y-%m-%d %H:%M:%S')

WORK=$(mktemp -d "${TMPDIR:-/tmp}/adops-soak-fault.XXXXXX")

case "$FAULT" in
  source-stop | kill-worker | backfill-overlap | backfill-kill | overlap-old-release | \
    overlap-queued-run | backup-under-load | duckdb-deploy-while-running)
    [[ -z "$HOST" ]] || die "$FAULT runs on the soak Server's machine; pipe the script there with ssh"
    inject
    ;;
  reboot-in-retry | disk-full)
    [[ -n "$HOST" ]] || die "$FAULT is driven from the Mac: add --host <ssh host>"
    [[ -f "$SELF" ]] || die "run $FAULT from a file, not from stdin"
    inject
    ;;
  check)
    [[ -n "$CHECK_FAULT" && -n "$CHECK_SINCE" ]] || usage
    run_checker "$CHECK_FAULT" "$CHECK_SINCE" "${CHECK_ENDED:-$(utc_now)}"
    ;;
  start-server) start_server ;;
  stop-source-until-retry) stop_source_until_retry ;;
  after-reboot) after_reboot ;;
  fill-disk) fill_disk ;;
  -h | --help | help) usage 0 ;;
  *) usage ;;
esac
exit "$?"
}
