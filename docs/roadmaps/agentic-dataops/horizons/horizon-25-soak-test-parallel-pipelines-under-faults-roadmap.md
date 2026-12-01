# Horizon 25 — Soak test of the parallel-Pipelines build with injected faults

## 🎯 What are we trying to achieve?

Run the horizon-24 build (parallel Pipelines on a Postgres Warehouse) unattended for about 48 hours on a throwaway AWS machine, while deliberately breaking things: stopping the Source, killing a run, rebooting the machine, filling its disk, overlapping backfills and deploys, and taking a backup under load. After each fault, a script checks fixed correctness rules. A short DuckDB session then tests deploying while a run is in progress. Small bugs found are fixed with unit tests; big ones are written up for the next horizon.

## 🧠 Why does this change need to happen?

Horizon 24 made Pipelines run in parallel and added `adops backfill`, but it was only proven by unit and short e2e tests. Twelve questions are still open: can dlt state hold a wrong cursor after a crash, does a killed load replay correctly, can a deploy leave saved Step Fingerprints out of step with the data, does disk usage grow without bound over days. Only a long run with real faults answers them. The answers feed the single-VM production playbook (MAP #28).

## At a glance

- **Phases:** 5
- **Complexity:** High (a multi-day run on a real machine under a 72-hour shutdown deadline, with fixes found as it goes)
- **Main risk:** the reboot fault drops the 72-hour auto-shutdown guard, and disk-full can wreck the machine. The fault script re-arms the guard for the remaining time, and disk-full runs last, after a fresh backup.
- **Target:** after every fault, all five rules hold: no duplicate primary keys, the Incremental Cursor never moves back, one alert per failed scheduled run, Load Records match the Steps that ran, and the next scheduled run succeeds.
- **Testing focus:** planted failures prove the checker can fail; faults clean up after themselves; evidence files back every recorded result; no hostnames, IPs or secrets reach committed docs.

## Order of work
```
Phase 1 — Add Trial Machine soak setup and sampler
        ↓  (the checker reads the soak Server, Pipelines and alert log that setup creates)
Phase 2 — Add the Invariant Checker for the Soak Trial
        ↓  (every fault ends by running the checker)
Phase 3 — Add the Fault Script with every Fault
        ↓  (the soak injects faults with the Fault Script)
Phase 4 — Run the Postgres Soak Trial with Faults
        ↓  (the record is written from the soak evidence plus the DuckDB session)
Phase 5 — Write the Trial Record after the DuckDB session
```
```mermaid
graph TD
  P0["Add Trial Machine soak setup and sampler (add-trial-machine-soak-setup)"]
  P1["Add the Invariant Checker for the Soak Trial (add-invariant-checker)"]
  P2["Add the Fault Script with every Fault (add-fault-script)"]
  P3["Run the Postgres Soak Trial with Faults (run-postgres-soak-trial)"]
  P4["Write the Trial Record after the DuckDB session (write-trial-record)"]
  P0 --> P1
  P1 --> P2
  P2 --> P3
  P3 --> P4
```

### Phase 1 — Add Trial Machine soak setup and sampler

Technical ID: `add-trial-machine-soak-setup` · Trial Machine soak setup · infrastructure · medium

**Goal** — One script turns a fresh Trial Machine (made by scripts/trial-ec2.sh up) into a running soak Server: a Postgres-Warehouse stage Server built from the current main wheel, two scheduled Pipelines sharing the shop Source, a Source writer, a webhook alert receiver and the resource sampler. All of these survive a reboot where the host allows it. The existing resource sampler is extended in the same phase so it fits 48 h (dated timestamps, interval option, per-path sizes, growth-per-hour trend).

**Why** — Discovery showed that user-data installs only Docker and git, the demo has one Pipeline with no schedule, the shop data is static, and no standalone alert receiver exists. Every later phase assumes this soak environment, so it is the shared foundation. The soak Project changes stay outside src/adops/templates so the e2e suite and the wheel template list are untouched. scripts/trial-sample.sh already samples memory, CPU, disk and one folder every 2 s. Its timestamps have no date, so they repeat after 24 h. It has no interval option, and it cannot show which store grows (dlt staging, Dagster compute logs, release folders, Docker volumes, container logs). 'Bounded' over 48 h must be shown as a trend, not only a peak, so the sampler is extended instead of replaced.

**Changes**
- Sampler: Change the timestamp to a full UTC date-time (date -u +%Y-%m-%dT%H:%M:%SZ), so 48 h of rows sort and never repeat.
- Sampler: Add an --interval <seconds> option. Keep 2 s as the default so the existing h20 `run <log> <adops-dir>` usage still works; the Soak Trial uses 60 s because `du` over a growing .adops folder is costly.
- Sampler: Add one size column per path, using `sudo du -sm` and leaving a missing path as an empty value: <server>/.adops/dlt, <server>/.adops/dagster/compute_logs, <server>/releases, each Docker named volume under /var/lib/docker/volumes (warehouse, dagster_meta, shop), and the total of /var/lib/docker/containers/*/*-json.log (container logs).
- Sampler: Add a `trend <log>` subcommand. For each column it prints the first value, the last value, the peak and the growth per hour (least-squares slope or last-minus-first over hours), so the Trial Record can quote whether each store levels off or grows without bound.
- Sampler: Keep the existing peak summary on stop, and add the new columns to it.
- Sampler: Check the script with `bash -n` and, if installed, shellcheck. CI has no shell lint gate.
- Write scripts/soak/setup.sh to run on the Trial Machine as the ubuntu user. It checks free disk with `df` first and stops if less than about 8 GB is free. It installs host tooling (uv or python3-venv, postgresql-client) and installs the wheel built from current main into a host venv. It runs `adops init <server-dir> --demo` and makes the release-folder layout (releases/local with relative .env/.adops links and a `current` link, as in docs/playbooks/run-stage-and-prod-on-a-mac.md). It switches stage to the Postgres Warehouse, builds the Server image with --build-arg ADOPS_PACKAGE, and starts the Server with `docker compose up -d --wait` then `--profile server up -d --wait --no-build`.
- Add the soak Project overlay under scripts/soak/project/ and have setup.sh copy it into the Server folder. It adds a `schedule:` to shop_sync (for example every 10 min). It adds a second Pipeline events_sync with its own `schedule:` (for example every 7 min), an incremental Sync of a new shop table `events` (primary key id, cursor updated_at) and its own Transform Step on the same dbt project. It adds a dbt model over raw_shop.events and its sources.yml entry. setup.sh creates the events table by SQL on the running shop database, because seeds run only on an empty volume. Run `adops validate` on the result.
- Write scripts/soak/source_writer.sh. On each systemd-timer tick (for example every 30 s) it INSERTs new rows and UPDATEs existing ids in shop.orders and shop.events with updated_at=now(), through `docker compose exec -T shop psql`. Updates of existing ids exercise merge-by-primary-key. When the shop container is down it exits 0 and logs the failure, so the Source-stop Fault does not break the timer. setup.sh installs the timer so it comes back after a reboot.
- Write scripts/soak/alert_receiver.py with the stdlib only (http.server). It listens on 127.0.0.1, appends each POSTed body with a UTC `received_at` to a JSONL file, and never prints the body's secrets. setup.sh installs it as a systemd unit that starts before Docker, so the StaleRunAlert sent by `adops server-recover` at daemon start after a reboot is captured. setup.sh writes ALERT_WEBHOOK_URL into the Server .env without echoing it.
- Have setup.sh install the extended trial-sample.sh as a systemd unit at --interval 60, with its log on the root disk, so sampling resumes after a reboot.
- Have setup.sh save the first-boot time (`uptime -s` before any reboot) to /var/lib/adops-soak/first-boot, so the Fault Script can re-arm the 72 h shutdown for the remaining time. Have it also create a host git checkout folder of the soak Project, which the Fault Script uses to replay deploys.
- Rehearse the overlay locally before any Trial Machine exists: on the Mac, stage Server from docs/playbooks/run-stage-and-prod-on-a-mac.md, apply the overlay, run `adops validate`, and run the writer and receiver by hand. Check setup.sh and source_writer.sh with `bash -n`/shellcheck and the receiver with ruff.
- Add soak-evidence/ to .gitignore, so raw Fault outputs, sampler logs and alert JSONL (which may hold hostnames or IPs) stay local and uncommitted.

**Files / areas**
- `scripts/trial-sample.sh`
- `scripts/soak/setup.sh`
- `scripts/soak/source_writer.sh`
- `scripts/soak/alert_receiver.py`
- `scripts/soak/project/`
- `.gitignore`

**How to verify**
- **Sampler fits a 48 h run and reports growth per hour** — `bash -n scripts/trial-sample.sh` exits 0, and `shellcheck scripts/trial-sample.sh` (if installed) reports no errors.
- **setup.sh is safe to rerun and refuses on low disk** — `bash -n scripts/soak/setup.sh` exits 0 and `shellcheck scripts/soak/setup.sh` reports no errors.
- **Writer, receiver and sampler come back after a reboot** — `systemctl is-enabled` returns `enabled` for the writer timer, the alert receiver service and the sampler service that setup.sh installs.
- **Soak overlay validates without touching shipped templates** — `git diff --stat main -- src/adops/templates` is empty.
- **Writer tolerates a stopped Source; receiver never leaks secrets** — With the shop container stopped (`docker compose stop shop`), `bash scripts/soak/source_writer.sh; echo $?` prints 0 and the writer's log gains a failure line.

**Done when** — scripts/soak/setup.sh, rehearsed locally, brings a fresh Ubuntu Trial Machine to a running stage soak Server on Postgres: two scheduled Pipelines (shop_sync, events_sync) plus the Source writer timer, alert receiver unit, a saved first-boot time and the extended trial-sample.sh sampler unit (whose `trend` subcommand prints growth per hour). — and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**
- g1: alert_receiver.py is under scripts/ and must pass `uv run ruff check` (E, F, W, I, B, UP, line length 100).
- g2: nothing is added under src/adops, so the 100% coverage gate is unchanged.
- g3: no e2e case is added. The soak overlay lives in scripts/soak/project/, so the e2e suite's assumption of exactly shop_sync plus stats_sync still holds.
- g4: src/adops/templates is not touched, so the CI list of templates shipped in the wheel does not change.

<details><summary>Reference — full rubric</summary>

#### Sampler fits a 48 h run and reports growth per hour (`sampler-48h-columns-and-trend`, minScore 8)

The extended scripts/trial-sample.sh writes dated, sortable rows at a chosen interval with one size column per named store, and its `trend` subcommand prints first, last, peak and growth per hour for every column, while the old `run <log> <adops-dir>` call keeps working. 10 = every column trended correctly, including empty values; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- `bash -n scripts/trial-sample.sh` exits 0, and `shellcheck scripts/trial-sample.sh` (if installed) reports no errors.
- Run `scripts/trial-sample.sh run /tmp/s.log <server>/.adops --interval 1` for about 5 s, then stop it: every data row in /tmp/s.log starts with a timestamp that matches `^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z`.
- The header of /tmp/s.log has one column each for .adops/dlt, .adops/dagster/compute_logs, releases, each Docker named volume (warehouse, dagster_meta, shop) and container logs. A path that does not exist gives an empty field, not a crash or a shifted row.
- `scripts/trial-sample.sh run /tmp/s2.log <server>/.adops` with no --interval still runs and samples every 2 s (two rows about 2 s apart).
- Feed `trend` a hand-made 3-row log where one column grows by 60 MB over 1 h: it prints growth per hour of about 60 for that column and about 0 for a flat column.

Failure examples:
- Plausible: the timestamp is dated, but `trend` divides by row count instead of by hours, so a 60 s interval log reports growth per sample as if it were per hour.
- Plausible: a missing path makes `du` print to stderr and the row gets one field fewer, so every later column is shifted under the wrong header.
- The --interval option is added as a positional argument and breaks the h20 `run <log> <adops-dir>` call.

#### setup.sh is safe to rerun and refuses on low disk (`setup-rerunnable-and-disk-guarded`, minScore 8)

scripts/soak/setup.sh can be run a second time on the same machine without failing, without duplicating units, timers or the events table, and without destroying the existing Warehouse; it stops before any install when free disk is below about 8 GB. 10 = fully idempotent with a clear refusal message; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- `bash -n scripts/soak/setup.sh` exits 0 and `shellcheck scripts/soak/setup.sh` reports no errors.
- `grep -n 'df' scripts/soak/setup.sh` shows the free-disk check runs before any apt, uv, docker build or `adops init` line.
- On the local rehearsal (or Trial Machine), run setup.sh twice: the second run exits 0, `systemctl list-units 'adops-soak*' --all` lists each unit once, and `SELECT count(*) FROM raw_shop.events` (via the warehouse psql) is not reset to 0 by the second run.
- Running setup.sh with the disk check threshold forced above free space (for example by the script's own override variable or on a nearly full disk) exits non-zero with a message naming free disk, and makes no change (no new venv folder, no new Server folder).

Failure examples:
- Plausible: `adops init <server-dir> --demo` is called unconditionally, so the second run fails because the folder exists, or worse, re-initialises the release links and points `current` at an empty release.
- Plausible: `CREATE TABLE events` without IF NOT EXISTS makes the rerun fail halfway, after the units were already re-copied.
- The disk check is done after building the Server image, so the build itself fills the disk.

#### Writer, receiver and sampler come back after a reboot (`units-survive-reboot`, minScore 8)

The Source writer timer, alert receiver unit and sampler unit are installed as enabled systemd units with the receiver ordered before Docker, and the first-boot time is saved once and never overwritten. 10 = all verified across a real reboot; 8 = verified by unit inspection plus one restart; minScore is the acceptable bar.

Pass criteria:
- `systemctl is-enabled` returns `enabled` for the writer timer, the alert receiver service and the sampler service that setup.sh installs.
- `systemctl show -p Before <receiver unit>` includes docker.service (or the unit has `Before=docker.service` in its file).
- `cat /var/lib/adops-soak/first-boot` prints a date-time equal to `uptime -s` at setup time; rerunning setup.sh after a reboot leaves the file unchanged.
- The sampler unit's ExecStart uses `--interval 60` and writes its log under the root disk (for example /var/lib/adops-soak/), not /tmp.

Failure examples:
- Plausible: setup.sh writes first-boot on every run, so a rerun after the reboot Fault records the new boot time and the 72 h shutdown is re-armed for a full 72 h past the credit guard.
- Plausible: the receiver unit is `After=network.target` only, so after a reboot Docker starts first, the StaleRunAlert from `adops server-recover` is POSTed to nothing and lost.
- Units are started with `systemctl start` but never enabled.

#### Soak overlay validates without touching shipped templates (`overlay-valid-and-templates-untouched`, minScore 8)

The soak Project in scripts/soak/project/ gives two scheduled Pipelines (shop_sync and events_sync) that share the shop Source but sync different tables, passes `adops validate`, and leaves src/adops/templates unchanged. 10 = validated and both Pipelines tick on the rehearsal Server; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- `git diff --stat main -- src/adops/templates` is empty.
- In the Server folder after setup, `adops validate` exits 0.
- `grep -l 'schedule:' <server>/pipelines/*.yaml` lists both shop_sync and events_sync, and their schedules differ.
- After about 15 min on the rehearsal Server, Dagster shows at least one SUCCESS run tagged with the schedule name for each Pipeline (check with the Dagster runs table or UI).

Failure examples:
- Plausible: events_sync also syncs orders, so `adops validate` refuses two Pipelines syncing the same source+table.
- Plausible: the dbt model over raw_shop.events is added but sources.yml is not, so events_sync's Transform Step fails on the first tick while validate still passes.

#### Writer tolerates a stopped Source; receiver never leaks secrets (`writer-receiver-fault-tolerant-and-quiet`, minScore 8)

source_writer.sh exits 0 and logs when the shop container is down, and alert_receiver.py appends each POST as one JSONL line with received_at while never printing the body or the webhook URL. 10 = both proven by commands below; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- With the shop container stopped (`docker compose stop shop`), `bash scripts/soak/source_writer.sh; echo $?` prints 0 and the writer's log gains a failure line.
- With the shop container up, two writer ticks raise `SELECT max(updated_at) FROM shop.orders` and change at least one existing id's updated_at (an UPDATE, not only INSERTs).
- `curl -s -XPOST -d '{"kind":"FailureAlert","token":"SECRET123"}' http://127.0.0.1:<port>/` adds exactly one line with a `received_at` field to the JSONL, and `journalctl -u <receiver unit> | grep -c SECRET123` prints 0.
- `bash -x scripts/soak/setup.sh 2>&1 | grep -c "$(grep ALERT_WEBHOOK_URL <server>/.env | cut -d= -f2-)"` prints 0 (the URL is never echoed); `uv run ruff check scripts/soak/alert_receiver.py` passes (g1).

Failure examples:
- Plausible: the writer uses `set -e`, so `docker compose exec` failing during the source-stop Fault makes the timer unit go to failed state and it stops writing for the rest of the soak.
- Plausible: the receiver uses BaseHTTPRequestHandler's default log_message, which is fine, but also logs the request body for debugging and leaves it in.
- The receiver listens on 0.0.0.0.

Healer hint: The most likely miss is setup.sh not being idempotent (unconditional `adops init`, CREATE TABLE, or first-boot overwrite); guard each step with an existence check and rerun setup.sh twice on the local rehearsal Server.

</details>

### Phase 2 — Add the Invariant Checker for the Soak Trial

Technical ID: `add-invariant-checker` · Invariant Checker · application · medium

**Goal** — Add a rerunnable Invariant Checker that reads the Warehouse, Dagster run storage and the alert JSONL directly, checks the five Invariants after a Fault, and exits non-zero naming each broken Invariant.

**Why** — The Soak Trial is only worth something if each Fault is followed by a fixed, mechanical check. A check by eye would miss duplicates or a cursor moving back. Discovery showed every needed store can be read without new adops CLI surface (_adops_load_history, _dlt_pipeline_state, Dagster runs/run_tags). Each rule must follow decisions.md wording exactly, or the checker passes falsely.

**Changes**
- Write scripts/soak/check_invariants.py. It runs in the host venv where the adops wheel and dlt are installed, and reads ports and passwords from the Server .env at runtime without printing them. Arguments: --server-dir, --since <UTC time the Fault started>, --fault <name>, --state <json file holding the previous cursor samples and backfill windows>, --tick-timeout <minutes>, plus three test overrides used for planted failures: --alerts <jsonl path> (default: the receiver JSONL), --load-history-table <schema.table> (default: adops._adops_load_history) and --dagster-dsn <dsn> (default: the Server dagster_meta database).
- Add scripts/soak/invariants.toml listing each checked table and its primary key: raw_shop.customers, raw_shop.orders, raw_shop.events and the Transformed dbt models of both Pipelines.
- Invariant 'no-duplicate-primary-keys': for each listed table, `SELECT pk, count(*) ... GROUP BY pk HAVING count(*) > 1` must return no rows.
- Invariant 'cursor-never-moves-back': decode the newest raw_shop._dlt_pipeline_state version per dlt pipeline (adops_<pipeline>_<step>) with dlt's decompress_state, and read sources.*.resources.<table>.incremental.updated_at.last_value. Compare it with the previous sample in --state and with max(updated_at) in the raw table. A lower value is allowed only inside a backfill window recorded in --state, and after the window ends the value must be at or above the value saved before the backfill.
- Invariant 'one-alert-per-failed-run': every scheduled Dagster run (tagged dagster/schedule_name) that ended FAILURE after --since must match exactly one FailureAlert or StaleRunAlert in the receiver JSONL, by pipeline and by a received_at inside the run's window plus a small grace. TableStaleAlert and TableRecoveredNotice are left out, and CLI or backfill runs are left out because they never alert. A kill -9 that gives 0 alerts is reported as a failure of this Invariant (a bug for the record, not an exemption in the checker).
- Invariant 'load-records-match': for each Dagster run after --since, the _adops_load_history rows of that pipeline whose started_at/finished_at fall inside the run window come in one set per attempt. Every Sync table of a passed attempt has outcome 'loaded', no row exists for UNCHANGED, DEFERRED or PASSED_EARLIER Steps, and no row names a Step the Pipeline does not have. Rows inside recorded backfill windows are matched to the backfill instead of a Dagster run.
- Invariant 'next-tick-succeeds': for each Pipeline, wait up to --tick-timeout for the first run tagged dagster/schedule_name <job>_schedule that starts after the Fault ended. Its status must be SUCCESS.
- On a DuckDB stage Warehouse, take its <file>.lock flock non-blocking (retry for a short bounded time, then report the Invariant as not checked rather than wait), read the file read-only and release the lock at once, so the checker never delays a scheduled run. Dagster storage and alerts are read the same way as on Postgres.
- Print one PASS/FAIL line per Invariant and exit 1 naming each failed Invariant. Do not import tests/e2e modules. Copy the SQL shapes from tests/e2e/test_server.py, and import pipeline_lock_key and current_fingerprints from adops where needed.
- Verify against the local Mac stage Server running the soak overlay. After some scheduled ticks the checker passes. Then insert a duplicate row into a raw table copy (or point invariants.toml at a deliberately duplicated scratch table) and check it exits 1 naming 'no-duplicate-primary-keys'. Then drop an alert line from a copied JSONL and check it names 'one-alert-per-failed-run'.

**Files / areas**
- `scripts/soak/check_invariants.py`
- `scripts/soak/invariants.toml`

**How to verify**
- **Each Invariant rule matches the binding decisions** — `grep -n 'PASSED_EARLIER\|UNCHANGED\|DEFERRED' scripts/soak/check_invariants.py` shows these outcomes are treated as 'must have no Load Record row', not as 'skip the check'.
- **Every Invariant is proven to fail on a planted fault** — Planted duplicate primary key in a scratch copy listed in invariants.toml: `python scripts/soak/check_invariants.py ...; echo $?` prints 1 and the output contains `FAIL no-duplicate-primary-keys` and no other FAIL line.
- **Healthy Server passes; exit code reflects only Invariants** — On the local stage Server running the soak overlay after at least 3 ticks per Pipeline: the output has exactly five lines starting with PASS, one per Invariant id, and `echo $?` prints 0.
- **Checker is read-only, rerunnable and never prints secrets** — `grep -niE 'insert|update|delete|create|drop|truncate' scripts/soak/check_invariants.py` matches only SELECT-side text or comments, never an executed write statement against the live stores.

**Done when** — scripts/soak/check_invariants.py passes on a healthy local stage Server running the soak overlay, and exits 1 naming the exact broken Invariant when a duplicate primary key or a missing alert is planted. — and every check under *How to verify* passes its bar.

**Depends on** — Add Trial Machine soak setup and sampler

**Guards**
- g1: check_invariants.py is Python under scripts/ and must pass `uv run ruff check`.
- g2: the checker lives under scripts/, outside the coverage source ['adops'], and adds no src/adops code, so the 100% gate is unchanged. It imports adops only as a library.
- g3: it is not an e2e test and does not import tests/e2e modules.

<details><summary>Reference — full rubric</summary>

#### Each Invariant rule matches the binding decisions (`rules-match-binding-decisions`, minScore 9)

Each of the five Invariant rules in check_invariants.py encodes the binding decisions exactly: h21 Load Records (one set per attempt, 'loaded' for passed Sync tables), h23 PASSED_EARLIER/UNCHANGED/DEFERRED Steps write no Load Record, only FailureAlert/StaleRunAlert count toward one-alert-per-failed-run (TableStaleAlert and TableRecoveredNotice excluded, CLI and backfill runs excluded), and the cursor rewind is allowed only inside a recorded backfill window. 10 = every rule traced to a decision and a planted case; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- `grep -n 'PASSED_EARLIER\|UNCHANGED\|DEFERRED' scripts/soak/check_invariants.py` shows these outcomes are treated as 'must have no Load Record row', not as 'skip the check'.
- `grep -n 'TableStaleAlert\|TableRecoveredNotice' scripts/soak/check_invariants.py` shows both are excluded from the alert count, and FailureAlert and StaleRunAlert are both counted.
- Only runs tagged dagster/schedule_name count for one-alert-per-failed-run: in a copied Dagster database passed with --dagster-dsn, a FAILURE run with no schedule tag and no alert still passes that Invariant.
- A FAILURE scheduled run with zero matching alerts (the kill -9 case) makes one-alert-per-failed-run FAIL; it is not exempted.
- A cursor value lower than the previous --state sample with no backfill window recorded makes cursor-never-moves-back FAIL; the same value inside a recorded window passes, and a value still below the pre-backfill value after the window end FAILs.

Failure examples:
- Plausible: the checker builds the expected Load Records from the Steps listed in the Pipeline YAML, so a PASSED_EARLIER Step's missing row is flagged as a failure, or worse, an extra row for it is accepted.
- Plausible: the alert matcher counts any alert with the right pipeline name, so a TableStaleAlert in the window satisfies a failed run that actually sent nothing — the checker passes falsely.
- The backfill exemption allows a lower cursor forever once any backfill window exists in --state.

#### Every Invariant is proven to fail on a planted fault (`planted-failure-per-invariant`, minScore 9)

For each of the five Invariants there is a reproducible planted failure that makes the checker exit 1 and print a FAIL line naming exactly that Invariant, and nothing else fails. 10 = all five planted with a script or documented command; 8 = all five demonstrated; minScore is the acceptable bar.

Pass criteria:
- Planted duplicate primary key in a scratch copy listed in invariants.toml: `python scripts/soak/check_invariants.py ...; echo $?` prints 1 and the output contains `FAIL no-duplicate-primary-keys` and no other FAIL line.
- A copied alert JSONL with one FailureAlert line removed, passed with --alerts: exit 1 naming `one-alert-per-failed-run` only.
- A --state file whose saved cursor is above the current dlt state value (no backfill window): exit 1 naming `cursor-never-moves-back` only.
- An extra row for a Step that did not run, in a scratch copy of _adops_load_history passed with --load-history-table: exit 1 naming `load-records-match` only.
- --tick-timeout 1 with the schedule paused (or a planted FAILURE tick): exit 1 naming `next-tick-succeeds` only.

Failure examples:
- Plausible: only the duplicate and missing-alert plants (the two named in the plan) are tried, and load-records-match has a bug where an empty result set passes, so it can never fail.
- Plausible: a planted duplicate makes the checker crash with a traceback (exit 1) instead of printing a named FAIL line, which looks like a pass of this test but names nothing.
- The planted row is left in the live raw table after the test.

#### Healthy Server passes; exit code reflects only Invariants (`healthy-pass-and-exit-contract`, minScore 8)

On a healthy stage Server after several scheduled ticks the checker prints one PASS line per Invariant and exits 0; exit 1 is used only for broken Invariants and a different non-zero code (or clear error) for setup errors such as an unreachable Warehouse. 10 = distinct codes documented in --help; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- On the local stage Server running the soak overlay after at least 3 ticks per Pipeline: the output has exactly five lines starting with PASS, one per Invariant id, and `echo $?` prints 0.
- With the Warehouse container stopped, the checker exits non-zero with an error that names the connection problem, not `PASS` and not a FAIL line for a specific Invariant.
- `python scripts/soak/check_invariants.py --help` lists --server-dir, --since, --fault, --state, --tick-timeout, --alerts, --load-history-table and --dagster-dsn.

Failure examples:
- Plausible: a connection error is caught per Invariant and reported as PASS because the query returned no rows.
- Plausible: next-tick-succeeds passes when no tick arrived before --tick-timeout, instead of failing.

#### Checker is read-only, rerunnable and never prints secrets (`read-only-quiet-rerunnable`, minScore 8)

The checker never writes to the Warehouse, Dagster storage or the JSONL, takes the DuckDB flock when the Warehouse is DuckDB, never prints .env values, and gives the same verdict when run twice with the same arguments. 10 = all four proven; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- `grep -niE 'insert|update|delete|create|drop|truncate' scripts/soak/check_invariants.py` matches only SELECT-side text or comments, never an executed write statement against the live stores.
- Running the checker twice in a row with the same --since and --state prints the same PASS/FAIL lines both times; the --state file's backfill windows are not removed by a run.
- `python scripts/soak/check_invariants.py ... 2>&1 | grep -cF -f <(grep -E 'PASSWORD|DSN|WEBHOOK' <server>/.env | cut -d= -f2- | grep -v '^$')` prints 0.
- With a DuckDB Warehouse, `grep -n 'flock\|LOCK_SH\|LOCK_EX' scripts/soak/check_invariants.py` shows the <file>.lock is taken before the Warehouse file is opened read-only; `uv run ruff check scripts/soak` passes (g1).

Failure examples:
- Plausible: the checker writes the new cursor sample into --state before comparing, so a second run compares the value with itself and a real rewind is hidden.
- Plausible: a psycopg connection error prints the full DSN including the password in the traceback.
- DuckDB file opened without the flock, so a scheduled run fails with a lock error while the checker runs.

Healer hint: The most likely failure is a checker that passes falsely because one rule has no planted failure (usually load-records-match or next-tick-succeeds); add a planted case for each of the five Invariants and fix any rule that cannot be made to fail.

</details>

### Phase 3 — Add the Fault Script with every Fault

Technical ID: `add-fault-script` · Fault Script · infrastructure · medium

**Goal** — Add a rerunnable Fault Script that injects each named Fault on the Trial Machine at a controlled moment, then runs the Invariant Checker. The Faults are the crash Faults, the backfill Faults, the two Forced Overlaps, backup-under-load and DuckDB deploy-while-running.

**Why** — No fault-injection tooling exists in the repo, and the risky moments (inside the 300 s retry wait, with a pending dlt package, while a deploy runs) cannot be waited for by chance. Discovery found a mechanism for each: advisory locks to force overlaps, pg_stat_activity to find the worker, the 3 deploy commands from adops-stage.yml to replay deploys. It also found two host gaps the script must cover after a reboot: the lost 72 h shutdown and containers that do not restart.

**Changes**
- Write scripts/soak/faults.sh with one subcommand per Fault. It runs on the Trial Machine (piped with `ssh host 'bash -s' -- <fault>`). The reboot and disk-full Faults have a Mac-side driver mode, because they need control from outside the machine. Each Fault records its start and end UTC time, then runs check_invariants.py --since <start> --fault <name> and returns the checker's exit code.
- source-stop: wait until a scheduled Sync is running (Dagster run STARTED plus a lock row in pg_stat_activity), `docker stop` the shop container, wait for the run to enter the 300 s retry wait, then start shop again within the retry budget.
- kill-worker: wait until .adops/dlt/stage/adops_<pipeline>_<step>/ has a non-empty normalize or load folder (a pending dlt package). Find the run worker through pg_stat_activity (application_name 'adops-warehouse-lock') joined to pg_locks on the target Pipeline's lock key (pipeline_lock_key), so the right one of two parallel runs is picked -> client_port -> `sudo ss -tnp` -> PID, then `sudo kill -9` it. The script refuses to run the kill if no pending package exists.
- reboot-in-retry (Mac-side driver): start source-stop, wait until the run is inside the 300 s retry wait, then `sudo reboot`. After SSH returns, first wait one schedule tick and record whether the Server and the next scheduled run came back without help (a finding for the record, not hidden). Then re-arm `sudo shutdown -h +<minutes left of 72 h from /var/lib/adops-soak/first-boot>` and check `shutdown --show` is set. Then restart the Server with `docker compose up -d --wait` and `--profile server up -d --wait --no-build`, and confirm the writer, receiver and sampler units are active.
- disk-full (Mac-side driver, meant to run late, after backup-under-load): open a second SSH session first and keep it open. Fill the root disk with a single removable file (`fallocate -l <free space> /var/tmp/adops-soak-fill`), hold it for a fixed window that covers a scheduled tick, then delete the file from the pre-opened session and confirm `df` has recovered. No separate volume and no trial-ec2.sh change.
- backfill-overlap: run `adops backfill <pipeline> orders --from <date> --env stage` in a compose-run container while a scheduled run holds that Pipeline's Lock, and the reverse. Record the backfill window in the checker's --state so the allowed cursor rewind is known.
- backfill-kill: start a backfill and wait until the rewind is written (stretch the Sync with a large batch from the Source writer, or hold the dbt Lock), then `docker kill` its compose-run container. Record the window in --state.
- overlap-old-release (Forced Overlap 1): hold the dbt Lock with `pg_advisory_lock(x'6462745F'::int, 0)` from a psql session so a scheduled run on the old release syncs and then waits at its Transform. Make a changed-only release by editing one dbt model in the host checkout. Replay the 3 deploy commands (adops server-release --from <checkout> --commit <sha>, the reloadRepositoryLocation GraphQL POST, `adops run --all --changed --env stage`), then release the dbt Lock. Pass when the old run's release folder was kept while in use and the saved Step Fingerprints equal current_fingerprints of the new release.
- overlap-queued-run (Forced Overlap 2, the restated h17 'plan_deploy before the lock' case): hold the Pipeline Lock (pg_advisory_lock with pipeline_lock_key(<pipeline>)) so a scheduled run launched on the OLD code location queues in STARTED. Replay the 3 deploy commands, then release the lock while the script controls the order. Pass when the final fingerprints equal the new release and the next tick carries the new adops/release tag.
- backup-under-load: follow docs/playbooks/back-up-and-restore-a-server.md but skip its 'stop the Server' step on purpose while both Pipelines run. Check `df` before dumping. Restore into a separate folder with a different compose project name and ports, so the live soak state is kept. Compare row counts and _adops_load_history between the live and restored Warehouses, then remove the restored copy.
- duckdb-deploy-while-running: during a stretched DuckDB run (large customers table), replay the 3 deploy commands. Record whether the deploy's run waits on the flock or refuses cleanly, that the held run finishes, and that the next tick uses the new release.
- Read secrets only from the Server .env and never echo them. Check the script with `bash -n` and shellcheck. Rehearse the non-destructive Faults (source-stop, backfill-overlap, both Forced Overlaps) against the local Mac stage Server.
- Document how to rerun the harness on a later release in a new 'Soak a Server under Faults' section of docs/playbooks/run-a-trial-server-on-aws.md: setup.sh, the order of Faults, the checker, and the reboot and disk-full cautions.

**Files / areas**
- `scripts/soak/faults.sh`
- `docs/playbooks/run-a-trial-server-on-aws.md`

**How to verify**
- **Every Fault undoes its own damage, even when interrupted** — `grep -n 'trap' scripts/soak/faults.sh` shows an EXIT/INT/TERM trap for disk-full that runs `rm -f /var/tmp/adops-soak-fill`, and the Mac-side driver also deletes it from the pre-opened SSH session.
- **Reboot Fault re-arms the 72 h shutdown for the remaining time** — The Fault's output contains the raw output of `sudo shutdown --show` after reboot, and its time equals first-boot + 72 h within a few minutes.
- **Faults refuse to fire outside their intended moment** — `faults.sh kill-worker` on an idle Server (no pending dlt package) exits non-zero with a message that no pending package exists, and no process is killed.
- **Non-destructive Faults rehearsed locally and rerun documented** — `bash -n scripts/soak/faults.sh` exits 0 and `shellcheck scripts/soak/faults.sh` reports no errors.

**Done when** — scripts/soak/faults.sh, documented in run-a-trial-server-on-aws.md, injects every named Fault on request and ends each one with an Invariant Checker run. The source-stop, backfill-overlap and both Forced Overlap Faults are rehearsed against the local stage Server with the checker passing. — and every check under *How to verify* passes its bar.

**Depends on** — Add the Invariant Checker for the Soak Trial

**Guards**
- g1: faults.sh is shell, so ruff does not apply. Any inline Python it runs stays a call into check_invariants.py, which ruff already covers. `bash -n` and shellcheck are run by hand.
- g2: no src/adops change.
- g3: no e2e case is added. The Fault Script is a rerunnable harness, not a CI job.
- g4: deploy replays edit a dbt model in the host checkout of the soak Project, never src/adops/templates.

<details><summary>Reference — full rubric</summary>

#### Every Fault undoes its own damage, even when interrupted (`cleanup-always-runs`, minScore 9)

Each Fault leaves no residue whether it ends normally, fails, or is interrupted: the disk-fill file is always removed, held advisory locks are released, a stopped shop container is restarted, and the restored backup copy is removed without touching the live soak state. 10 = trap-based cleanup proven by an interrupt test; 8 = cleanup on all normal and error paths; minScore is the acceptable bar.

Pass criteria:
- `grep -n 'trap' scripts/soak/faults.sh` shows an EXIT/INT/TERM trap for disk-full that runs `rm -f /var/tmp/adops-soak-fill`, and the Mac-side driver also deletes it from the pre-opened SSH session.
- Start `faults.sh source-stop` on the rehearsal Server and Ctrl-C it after the shop container is stopped: `docker compose ps shop` shows it running again within the script's exit.
- Start an overlap Fault and Ctrl-C it while it holds the dbt Lock: `SELECT count(*) FROM pg_locks WHERE locktype='advisory'` from a fresh psql shows no lock left by the Fault's session.
- backup-under-load uses a different compose project name and ports for the restore (`grep -n 'COMPOSE_PROJECT_NAME\|-p ' scripts/soak/faults.sh`), and after it ends `docker compose ls` shows only the live project and the live Warehouse row counts match those before the Fault.

Failure examples:
- Plausible: disk-full deletes the fill file in the script's normal path only, so when SSH drops at 100% disk the file stays and the machine stays full.
- Plausible: the restore reuses the playbook's default compose project name and its `down -v` removes the live soak's warehouse volume.
- The psql session holding the dbt Lock is backgrounded and never killed on error, so every later Transform gets TransformBusyError.

#### Reboot Fault re-arms the 72 h shutdown for the remaining time (`reboot-rearms-credit-guard`, minScore 9)

After the reboot-in-retry Fault, the 72 h shutdown is scheduled again for the time left since /var/lib/adops-soak/first-boot (never a fresh 72 h), the Server is restarted, the units are active, and whether the Server came back unaided is recorded rather than hidden. 10 = all shown in the Fault's output; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- The Fault's output contains the raw output of `sudo shutdown --show` after reboot, and its time equals first-boot + 72 h within a few minutes.
- The computation reads /var/lib/adops-soak/first-boot (`grep -n first-boot scripts/soak/faults.sh`), and if the remaining time is 0 or negative the script shuts down or stops with an error instead of arming a new 72 h.
- The Fault's output contains a line stating whether the Server and the next scheduled run came back before the manual `docker compose up`, recorded before the restart.
- After the Fault, `systemctl is-active` is `active` for the writer timer, receiver and sampler units.

Failure examples:
- Plausible: the script re-runs `shutdown -h +4320`, copying trial-ec2.sh, so the guard moves 72 h past the reboot and the instance overruns the credit budget.
- Plausible: the script runs `docker compose up` before checking whether the Server came back by itself, so the 'needs manual start' finding is lost.

#### Faults refuse to fire outside their intended moment (`faults-hit-the-risky-moment`, minScore 8)

Each Fault checks its precondition before injecting (a scheduled run STARTED with a lock row for source-stop, a non-empty dlt normalize or load folder for kill-worker, the run inside the 300 s retry wait for reboot-in-retry, the Lock held for the overlaps) and exits non-zero with a reason if it cannot reach it within a timeout. 10 = every Fault has a guarded precondition and timeout; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- `faults.sh kill-worker` on an idle Server (no pending dlt package) exits non-zero with a message that no pending package exists, and no process is killed.
- kill-worker finds the PID through pg_stat_activity application_name 'adops-warehouse-lock' and `ss -tnp`, not by `pkill`/process name (`grep -n 'adops-warehouse-lock' scripts/soak/faults.sh`).
- Each subcommand prints its start and end UTC time and then the checker's output, and `faults.sh <fault>; echo $?` returns the checker's exit code (plant a checker failure to see 1 propagate).
- overlap-old-release's output shows the old run's release folder still present while it ran and the saved Step Fingerprints equal current_fingerprints of the new release; overlap-queued-run's output shows the next tick's adops/release tag equals the new release.

Failure examples:
- Plausible: kill-worker waits a fixed `sleep 5` after the run starts and kills, so on a fast run the package was already loaded and the Fault tests nothing.
- Plausible: the script pipes the checker through `tee`, so `$?` is tee's 0 and a failing Invariant is reported as passed.
- source-stop restarts shop after the retry budget, turning a recoverable Fault into an expected FAILURE.

#### Non-destructive Faults rehearsed locally and rerun documented (`rehearsed-and-rerunnable`, minScore 8)

source-stop, backfill-overlap and both Forced Overlaps have been run against the local Mac stage Server with the checker passing, the script is lint-clean and never echoes secrets, and the playbook section names the commands needed to rerun the harness on a later release. 10 = a reader can rerun on a new release from the playbook alone; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- `bash -n scripts/soak/faults.sh` exits 0 and `shellcheck scripts/soak/faults.sh` reports no errors.
- For each of source-stop, backfill-overlap, overlap-old-release and overlap-queued-run, a saved file holds the raw output of `scripts/soak/faults.sh <fault>` from the local rehearsal ending with five PASS lines and exit 0.
- `bash -x scripts/soak/faults.sh source-stop 2>&1 | grep -cF -f <(cut -d= -f2- <server>/.env | grep -v '^$')` prints 0.
- docs/playbooks/run-a-trial-server-on-aws.md has a 'Soak a Server under Faults' section, and every faults.sh subcommand it names exists in `scripts/soak/faults.sh --help` (or its usage text); `git diff --stat main -- src/adops` is empty (g2).

Failure examples:
- Plausible: the playbook lists the Fault order but not that setup.sh must be rerun with the new wheel, so a reader on 0.5.0 soaks the old build.
- Plausible: the script reads .env with `set -a; source .env` under `set -x`, printing every password into the rehearsal log.

Healer hint: The most likely miss is cleanup that runs only on the happy path (fill file, advisory lock, restored compose project); move each cleanup into a trap and prove it by interrupting the Fault on the local rehearsal Server.

</details>

### Phase 4 — Run the Postgres Soak Trial with Faults

Technical ID: `run-postgres-soak-trial` · Postgres Soak Trial · cross-cutting · medium

**Goal** — Run about 48 h of unattended Scheduled runs of both Pipelines on the Postgres-Warehouse Server on the Trial Machine. Inject every group (a)-(c) Fault with the Fault Script, pass the Invariant Checker after each one, fix the small bugs found with unit tests, and record the big ones.

**Why** — This is the evidence the horizon exists for. The 12 open horizon-24 blockers can only be answered by real parallel runs on the real machine under Faults. The disk-full Fault runs last, after the backup Fault, so a fresh backup exists. Likely findings (dlt keeping every loaded package, containers not restarting after a reboot) are fixed only if the soak confirms them.

**Changes**
- After the user runs `scripts/trial-ec2.sh up`, copy the main wheel and scripts/soak to the Trial Machine over SSH and run setup.sh. Let both Pipelines tick for a quiet baseline (about 6 h), then run check_invariants.py once with no Fault.
- Inject the Faults with faults.sh in this order, spread over the 48 h, with ticks between them: source-stop, reboot-in-retry, kill-worker, backfill-overlap, backfill-kill, overlap-old-release, overlap-queued-run, backup-under-load, then disk-full last. Keep at least about 20 h of the 72 h guard for the DuckDB session and reruns.
- Time budget: no new src/adops fixes start after about hour 54 of the 72 h guard. If time runs short, drop Faults in this order: backfill-kill, then overlap-queued-run, then disk-full, and list every dropped Fault under Not tried in the record.
- After each Fault, save the Fault Script output, the checker output and the receiver JSONL lines into the uncommitted soak-evidence/horizon-25/ folder (git-ignored). Note how often the dlt _dlt_* first-creation race and TransformBusyError appear in run logs.
- Classify every Invariant failure as small (a local fix with unit tests, for example a dlt load-package prune or a container restart need) or big (for example cursor skip or duplicates after a pending-package replay). Report kill -9 giving 0 alerts as a bug, classified small or big by the usual rule.
- For each small bug: fix it in src/adops with unit tests and pass the unit gate locally (`ADOPS_TEST_POSTGRES_DSN=... uv run pytest tests/unit --cov`, 100% line and branch) plus `uv run ruff check`. Rebuild the wheel and the Server image on the Trial Machine after a `df` check, rerun the affected Fault, and get a passing checker run. Commit each fix on its own.
- For each big bug: write what happened, the evidence and the classification into the evidence folder for the Trial Record. Do not fix it.
- At the end, copy the sampler log off the machine and run `trial-sample.sh trend` on it. Check the evidence folder by hand for hostnames, IPs, account ids and .env values before anything from it is quoted.

**Files / areas**
- `soak-evidence/horizon-25/`
- `src/adops/ (only for confirmed small-bug fixes)`
- `tests/unit/ (only for confirmed small-bug fixes)`

**How to verify**
- **Every group (a)-(c) Fault ends in a recorded checker verdict** — `ls soak-evidence/horizon-25/` shows, per Fault, a file that is the raw output of `scripts/soak/faults.sh <fault>` and the checker output within it or beside it.
- **About 48 h of unattended ticks with bounded resources** — The evidence folder holds the sampler log copied off the machine; its first and last timestamps are at least 44 h apart.
- **Each small-bug fix is tested, gated and rerun** — For each fix commit, `git show --stat <sha>` touches both src/adops and tests/unit.
- **Credit guard, disk and live state stayed safe throughout** — The evidence folder holds the output of `sudo shutdown --show` after each reboot, each with a time at or before first-boot + 72 h.
- **Evidence holds no hostnames, IPs, account ids or .env values** — `grep -rnE 'ec2-[0-9-]+|compute[.]amazonaws[.]com' soak-evidence/horizon-25/` prints nothing.

**Done when** — An evidence folder covering about 48 h of the Postgres Soak Trial, with a passing Invariant Checker run after every group (a)-(c) Fault, or a classified failure with a committed small-bug fix and a passing rerun, or a big-bug write-up. It also holds the sampler trend. — and every check under *How to verify* passes its bar.

**Depends on** — Add the Fault Script with every Fault

**Guards**
- g1: every small-bug fix commit passes `uv run ruff check` on the whole repo.
- g2: every small-bug fix in src/adops ships with unit tests that keep 100% line and branch coverage, run with ADOPS_TEST_POSTGRES_DSN set so the Postgres-backed tests are counted.
- g3: a fix adds no e2e case unless it is needed as a regression check, and then it is timed against its matrix job's 20-minute budget.
- g4: if a fix touches src/adops/templates (for example a compose restart policy), any new template file is added to the CI wheel listing.

**Rollback** — Before disk-full: confirm the fresh backup from backup-under-load exists. If the Fault Script's own cleanup failed, delete /var/tmp/adops-soak-fill from the pre-opened session. If the live soak state is damaged, restore it with back-up-and-restore-a-server.md. A fix commit that breaks the Server is reverted with git revert, and the previous wheel is rebuilt. If the machine is lost or the 72 h guard nears, the user runs `scripts/trial-ec2.sh down` and the evidence gathered so far is kept.

<details><summary>Reference — full rubric</summary>

#### Every group (a)-(c) Fault ends in a recorded checker verdict (`every-fault-has-checker-verdict`, minScore 8)

For each of the nine Faults (source-stop, reboot-in-retry, kill-worker, backfill-overlap, backfill-kill, overlap-old-release, overlap-queued-run, backup-under-load, disk-full) the evidence folder holds the Fault Script's raw output and a checker run that either passed, or failed and is followed by a fix plus passing rerun or a big-bug write-up; any dropped Fault is listed as not tried. 10 = all nine passed or resolved; 8 = all nine with at most the planned drop order used; minScore is the acceptable bar.

Pass criteria:
- `ls soak-evidence/horizon-25/` shows, per Fault, a file that is the raw output of `scripts/soak/faults.sh <fault>` and the checker output within it or beside it.
- For each Fault, `grep -c '^PASS' <checker output>` is 5 and the recorded exit code is 0, or the folder holds a failing run plus either a later passing rerun after a fix commit or a big-bug write-up file naming the Fault.
- A baseline checker run with no Fault, taken after the quiet period, exists and has five PASS lines.
- The evidence folder holds the receiver JSONL lines for each Fault window, so each one-alert-per-failed-run verdict can be rechecked.

Failure examples:
- Plausible: a Fault's checker run failed, the bug was fixed and the Fault rerun, but the rerun's output was not saved, so the evidence shows only a failure.
- Plausible: the kill -9 run gave 0 alerts, the checker failed, and the run was marked passed because 'kill -9 cannot alert' — the plan says it is a bug.
- Disk-full was skipped silently with no not-tried note.

#### About 48 h of unattended ticks with bounded resources (`soak-duration-and-bounded-growth`, minScore 8)

The sampler log covers about 48 h of the soak, both Pipelines ticked on schedule throughout, and the trend output shows which stores level off and which grow without bound. 10 = full 48 h with every store trended and any unbounded one turned into a fix or big bug; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- The evidence folder holds the sampler log copied off the machine; its first and last timestamps are at least 44 h apart.
- The evidence folder holds the raw output of `scripts/trial-sample.sh trend <log>`, with growth per hour for memory, disk, dlt staging, Dagster compute logs, releases, each Docker volume and container logs.
- A saved query output counts SUCCESS scheduled runs per Pipeline over the soak; each Pipeline has at least 70% of the ticks its schedule implies over the soak window.
- Every store whose trend grows steadily to the end (no levelling off) appears in a fix commit or a big-bug write-up in the evidence folder.

Failure examples:
- Plausible: the sampler unit stopped after the reboot Fault because it was not enabled, so the log covers 18 h and the rest is missing.
- Plausible: dlt staging grows 40 MB/h for the whole soak, but the record only quotes the peak, which was under the disk limit, so the unbounded growth is never flagged.

#### Each small-bug fix is tested, gated and rerun (`small-fixes-gated-and-rerun`, minScore 8)

Every small bug classified in the evidence has its own commit in src/adops with unit tests, passes the unit gate and ruff, and is followed by a rerun of the affected Fault on the rebuilt Server with a passing checker. 10 = every fix has a regression test that fails without it; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- For each fix commit, `git show --stat <sha>` touches both src/adops and tests/unit.
- `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit --cov` passes at 100% line and branch on the final commit, and `uv run ruff check` passes (g1, g2).
- Reverting only the src/adops part of a fix commit makes at least one of its new unit tests fail.
- For each fix, the evidence folder holds a checker run for the affected Fault, dated after the fix commit's time, with five PASS lines.

Failure examples:
- Plausible: a dlt package prune fix is committed with a test that only covers the new helper, so reverting the call site leaves every test green.
- Plausible: the fix is committed and tested but the wheel on the Trial Machine was not rebuilt, so the 'passing rerun' ran the old code (the rerun's adops/release tag or wheel hash does not match the fix).

#### Credit guard, disk and live state stayed safe throughout (`machine-safety-held`, minScore 9)

Through the whole soak the 72 h shutdown stayed armed after every reboot, the fill file was gone after disk-full, a fresh backup existed before disk-full ran, and the live soak state was never replaced by the restored copy. 10 = each property shown by a saved command output; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- The evidence folder holds the output of `sudo shutdown --show` after each reboot, each with a time at or before first-boot + 72 h.
- The evidence holds `ls -l /var/tmp/adops-soak-fill` (no such file) and `df -h /` output taken after disk-full ended.
- The backup-under-load evidence file is timestamped before the disk-full evidence file and names the backup file that existed when disk-full started.
- Warehouse row counts saved just before and just after backup-under-load show the live tables were not rolled back (after >= before).

Failure examples:
- Plausible: the reboot-in-retry Fault was rerun after a fix and the second reboot's re-arm was not checked, so the guard was lost on the rerun.
- Plausible: disk-full ran before backup-under-load because the order was swapped to save time, so no fresh backup existed if Postgres was corrupted.

#### Evidence holds no hostnames, IPs, account ids or .env values (`evidence-free-of-identifiers`, minScore 9)

Nothing in the evidence folder that may be quoted in the record holds an ec2 hostname, an IP address, a 12-digit AWS account id or any value from the Server .env. 10 = all four greps return nothing; 8 = only documented false positives (e.g. 127.0.0.1); minScore is the acceptable bar.

Pass criteria:
- `grep -rnE 'ec2-[0-9-]+|compute[.]amazonaws[.]com' soak-evidence/horizon-25/` prints nothing.
- `grep -rnE '([0-9]{1,3}[.]){3}[0-9]{1,3}' <evidence>/` prints only 127.0.0.1 or 0.0.0.0 lines.
- `grep -rnwE '[0-9]{12}' <evidence>/` prints nothing that is an AWS account id.
- `grep -rnF -f <(cut -d= -f2- <server>/.env | grep -v '^$') <evidence>/` prints nothing.

Failure examples:
- Plausible: the reboot Fault's driver output includes the `ssh ubuntu@ec2-13-...` command line and is saved verbatim.
- Plausible: a Dagster run log saved for TransformBusyError counting contains the Warehouse DSN with its password.

Healer hint: The most likely failure is a missing or stale rerun after a fix (wheel not rebuilt, or rerun output not saved); rebuild the wheel and image after each fix commit, rerun just that Fault, and save its raw faults.sh output into the evidence folder.

</details>

### Phase 5 — Write the Trial Record after the DuckDB session

Technical ID: `write-trial-record` · Trial Record · cross-cutting · small

**Goal** — Stop the Postgres Server, run the short DuckDB deploy-while-running session on the same Trial Machine, have the user tear the machine down, and write the Trial Record with evidence-backed answers to the 12 open horizon-24 blockers.

**Why** — The DuckDB session is short, uses the Fault Script's existing duckdb-deploy-while-running Fault, and produces only evidence for the record. A separate phase for it would have no deliverable of its own, so it shares this phase. The record follows the existing promotion.md 'Recorded trials' format and the back-up-and-restore 'Recorded trial' section, so the results sit where readers already look.

**Changes**
- Stop the Postgres Server cleanly (one Server per machine). Switch the stage Warehouse block to DuckDB in the host checkout and deploy it as a release with the 3 deploy commands, then wait for the first full run (the settings marker changes, so it is full).
- Run `faults.sh duckdb-deploy-while-running` against a run stretched by a large customers table, then run check_invariants.py. Save the outputs to the evidence folder.
- Ask the user to run `scripts/trial-ec2.sh down` and record that report_leftovers shows no adops-trial-tagged resources.
- Add a dated row to '## Recorded trials' in docs/playbooks/promotion.md. It gives a bold overall result, the machine and wheel commit, a numbered check per Fault with pass/fail, the peak and growth-per-hour resource figures from the sampler trend, the fixes made, the big bugs deferred, and a 'Not tried:' sentence. Right under the table, add short evidence-backed answers to the 12 open horizon-24 blockers. They include how often the dlt _dlt_* first-creation race and TransformBusyError were seen, that a reboot needs a manual Server start, and whether automated backups, a crash-surviving resume tag or a retry e2e test are warranted.
- State plainly in the record that the horizon-17 'plan_deploy reads fingerprints before the lock' race is closed in code since horizon 18 (Deploy Plan built inside the lock), and that the queued old-release run was tested in its place.
- Add a 'Recorded trial' entry to docs/playbooks/back-up-and-restore-a-server.md for the backup taken under load. Say plainly that the 'stop the Server' step was skipped on purpose, how the restore was isolated, and the before/after comparison.
- Write each big bug as a short next-horizon brief inside the promotion.md answers (what failed, evidence, suggested scope).
- Check both docs by hand for ec2 hostnames, IPs, account ids and .env values before committing.

**Files / areas**
- `docs/playbooks/promotion.md`
- `docs/playbooks/back-up-and-restore-a-server.md`

**How to verify**
- **DuckDB deploy-while-running has its own evidence** — A file in the evidence folder is the raw output of `scripts/soak/faults.sh duckdb-deploy-while-running`, and it shows the Warehouse type is DuckDB (for example the stage block or the <file>.lock path).
- **Recorded results match the evidence files** — Each Fault marked pass in the promotion.md row has a checker output with five PASS lines in the evidence folder; each Fault marked fail or Not tried has none or a failing one.
- **Backup-under-load Recorded trial matches its evidence** — `grep -n 'Recorded trial' docs/playbooks/back-up-and-restore-a-server.md` finds the new dated entry.
- **Teardown leaves no adops-trial resources** — The evidence folder holds a file that is the raw output of `scripts/trial-ec2.sh down`, and its report_leftovers section lists no resources.
- **Committed docs hold no hostnames, IPs, account ids or .env values** — `grep -nE 'ec2-[0-9-]+|compute[.]amazonaws[.]com' docs/playbooks/promotion.md docs/playbooks/back-up-and-restore-a-server.md` prints nothing.

**Done when** — The Trial Record is committed: a dated Soak Trial row with the 12 blocker answers in promotion.md, plus the under-load 'Recorded trial' in back-up-and-restore-a-server.md. It includes the DuckDB deploy-while-running result and the empty teardown leftovers report, and contains no hostnames, IPs, account ids or .env values. — and every check under *How to verify* passes its bar.

**Depends on** — Run the Postgres Soak Trial with Faults

**Guards**
- g1: docs only, nothing for ruff to check.
- g2: no src/adops change in this phase.
- g4: the DuckDB switch is made in the host checkout of the soak Project, not in src/adops/templates.

**Rollback** — If the DuckDB session leaves the machine in a bad state, skip to teardown: the user runs `scripts/trial-ec2.sh down`, and the record says the DuckDB check was not finished. If report_leftovers lists resources, the user deletes them by their Project=adops-trial tag before the record is committed.

<details><summary>Reference — full rubric</summary>

#### DuckDB deploy-while-running has its own evidence (`duckdb-deploy-while-running-evidenced`, minScore 8)

The evidence folder holds the raw output of `scripts/soak/faults.sh duckdb-deploy-while-running` against a DuckDB stage Warehouse and a checker run after it, showing whether the deploy waited on the flock or refused cleanly, that the held run finished, and that the next tick used the new release. 10 = all three outcomes shown with the checker passing; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- A file in the evidence folder is the raw output of `scripts/soak/faults.sh duckdb-deploy-while-running`, and it shows the Warehouse type is DuckDB (for example the stage block or the <file>.lock path).
- The output states 'waited' or 'refused' for the deploy, and the held run's final status is SUCCESS.
- The next scheduled tick's adops/release tag in the output equals the release the deploy made.
- The checker run after the Fault has five PASS lines, or the record lists the failure as a big bug or Not tried.

Failure examples:
- Plausible: the DuckDB run was not stretched (the customers table was small), so the deploy finished before the run started and the flock was never contended — the output shows both succeeded but no overlap.
- Plausible: the Postgres Server was not stopped first, and the DuckDB session reused its ports, so the checker read the Postgres Warehouse.

#### Recorded results match the evidence files (`record-matches-evidence`, minScore 8)

The dated Soak Trial row in docs/playbooks/promotion.md gives a pass/fail per Fault, resource figures and blocker answers that each agree with a file in the evidence folder; no result is stated without one. 10 = every figure traceable; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- Each Fault marked pass in the promotion.md row has a checker output with five PASS lines in the evidence folder; each Fault marked fail or Not tried has none or a failing one.
- The peak and growth-per-hour figures in the row equal the numbers in the saved `trial-sample.sh trend` output.
- The counts given for the dlt _dlt_* first-creation race and TransformBusyError equal `grep -c` of those strings over the saved run logs in the evidence folder.
- The wheel commit named in the row exists (`git cat-file -t <sha>` prints `commit`), and each fix listed matches a commit in `git log`.
- There are 12 blocker answers under the table (count them), each citing a Fault, a figure or an evidence file.
- Every Fault resolved by a big-bug write-up is marked failed (not passed) in the promotion.md row, with the bug named.

Failure examples:
- Plausible: TransformBusyError is reported as 'seen twice' from memory while the saved logs contain five occurrences.
- Plausible: overlap-queued-run is marked pass, but it was dropped for time and has no evidence file.

#### Backup-under-load Recorded trial matches its evidence (`backup-recorded-trial-consistent`, minScore 8)

docs/playbooks/back-up-and-restore-a-server.md has a dated 'Recorded trial' entry for the under-load backup that says the stop step was skipped on purpose, how the restore was isolated, and gives before/after comparison figures equal to the saved backup-under-load output. 10 = figures and isolation method exactly match evidence; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- `grep -n 'Recorded trial' docs/playbooks/back-up-and-restore-a-server.md` finds the new dated entry.
- The row counts and _adops_load_history comparison in the entry equal those in the backup-under-load evidence file.
- The entry names the separate compose project and ports used for the restore, matching `grep -n 'COMPOSE_PROJECT_NAME\|-p ' scripts/soak/faults.sh`.

Failure examples:
- Plausible: the entry gives live row counts taken at the end of the soak instead of the counts at backup time, so they do not match the restored copy and look like data loss.

#### Teardown leaves no adops-trial resources (`teardown-clean`, minScore 9)

After the user runs `scripts/trial-ec2.sh down`, the leftovers report shows no adops-trial-tagged resources, and the record states this. 10 = raw down output saved and empty leftovers; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- The evidence folder holds a file that is the raw output of `scripts/trial-ec2.sh down`, and its report_leftovers section lists no resources.
- A fresh `scripts/trial-ec2.sh down` (or its leftovers check) run now prints no Project=adops-trial resources.

Failure examples:
- Plausible: the instance was terminated but the security group or key pair failed to delete with a dependency error, and the record says 'clean' from the instance state alone.

#### Committed docs hold no hostnames, IPs, account ids or .env values (`record-free-of-identifiers`, minScore 9)

Neither docs/playbooks/promotion.md nor docs/playbooks/back-up-and-restore-a-server.md contains an ec2 hostname, IP address, 12-digit AWS account id or .env value. 10 = every grep empty; 8 = only loopback addresses; minScore is the acceptable bar.

Pass criteria:
- `grep -nE 'ec2-[0-9-]+|compute[.]amazonaws[.]com' docs/playbooks/promotion.md docs/playbooks/back-up-and-restore-a-server.md` prints nothing.
- `grep -nE '([0-9]{1,3}[.]){3}[0-9]{1,3}' docs/playbooks/promotion.md docs/playbooks/back-up-and-restore-a-server.md` prints only 127.0.0.1 or version-like lines that were there before this phase (`git diff main` adds none).
- `git diff main -- docs/playbooks | grep -nwE '[0-9]{12}'` prints nothing.
- `git diff main -- docs/playbooks | grep -nF -f <(cut -d= -f2- <server>/.env | grep -v '^$')` prints nothing (run before the machine's .env copy is deleted, or against the saved local copy).

Failure examples:
- Plausible: the 'machine' column names the instance by its public DNS from the trial-ec2.sh up output instead of by type and region.
- Plausible: a quoted log line in a blocker answer includes the Warehouse port and password from the DSN.

Healer hint: The most likely failure is a record figure that does not match the evidence (a count or Fault result written from memory); recompute each number with grep or the trend output from the evidence folder and copy it in, then rerun the identifier greps.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| needs: Trial Machine create/delete script | present. scripts/trial-ec2.sh `up` makes one m7i-flex.large (line 13), Ubuntu 24.04, a 20 GB gp3 root disk with DeleteOnTermination (line 220), instance-initiated-shutdown-behavior stop (221), IMDSv2, and tags Project=adops-trial + Name=adops-trial on the instance and volume (12, 224). The security group allows SSH (22) only from the caller's /32 at `up` time (195-203). The ed25519 key goes to ~/.ssh/adops-trial.pem, and an optional $15 Budget is created with IncludeCredit=false. `down` terminates tagged instances, deletes tagged 'available' volumes, the SG, the key pair, the local key and the Budget, then runs report_leftovers (293-312). user-data installs only docker.io, docker-compose-v2, docker-buildx and git: no uv, pip, python3-venv or Postgres client. | `scripts/trial-ec2.sh` | Reuse up/down as they are for the machine and the final teardown check (success criterion 7). Host-side tooling (a Python venv for adops init or a checker, any webhook receiver) must be installed by the soak setup steps, because user-data does not install it. |
| conflict: credit guard does not survive the reboot Fault | The 72-hour guard is `shutdown -h +4320` inside USER_DATA (trial-ec2.sh:23). cloud-init runs user-data on first boot only, and a pending shutdown is lost on reboot. run-a-trial-server-on-aws.md:110-111 says it is 'set once at first boot' and is not re-armed. Nothing in the repo computes the remaining time. | `scripts/trial-ec2.sh` | After every reboot Fault, the Fault Script must re-run `sudo shutdown -h +<remaining minutes>`. It should work the remaining time out from the instance LaunchTime or first-boot time (for example `uptime -s` read before the first reboot and saved to a file on the machine), not reset it to 72 h. Add a check that `shutdown --show` (or /run/systemd/shutdown/scheduled) is set after each reboot. |
| conflict: Server containers do not come back after a host reboot | The demo docker-compose.yml sets no `restart:` policy on any service (shop, warehouse, dagster_meta, dagster_daemon, dagster_webserver). systemd restarts Docker after a reboot (user-data `systemctl enable --now docker`), but no container restarts. `adops server-recover` runs only when dagster_daemon starts (compose command). | `src/adops/templates/demo/docker-compose.yml` | The reboot Fault must run `docker compose up -d --wait` and then `docker compose --profile server up -d --wait --no-build` after the reboot (or the soak Server folder can add a restart policy as a local, uncommitted change). The 'next tick succeeds' Invariant is measured from that restart. Record in the trial record that a reboot needs a manual Server start; this matters for MAP #28's single-VM playbook. |
| needs: resource sampler fit for a 48-hour soak | present but not enough. scripts/trial-sample.sh `run <log> <adops-dir>` appends every 2 s: mem_used_mb (free -m), cpu_pct (/proc/stat), disk_used_mb (df /), adops_dir_mb (`sudo du -sm` of one dir) and `docker stats --no-stream` lines. On stop it prints only peaks. Timestamps are `date -u +%H:%M:%S` with no date (line 37), so they repeat every day. It has no interval option and no breakdown into dlt staging, Dagster compute logs, docker volumes, container logs or release folders. | `scripts/trial-sample.sh` | For 48 h, extend the sampler or add a soak sampler: date in the timestamp, a configurable interval (for example 30-60 s, because du every 2 s over a growing .adops is costly), and per-path sizes for .adops/dlt, .adops/dagster/compute_logs, releases/, /var/lib/docker volumes and container logs. 'Bounded' must be shown as a trend (growth per hour), not only a peak. Check with bash -n, as h20 did. |
| needs: a recorded trial format to reuse | present. Trial records are dated rows in the '## Recorded trials' table of docs/playbooks/promotion.md (line 490; the 2026-11-28 AWS DuckDB row is at 497). The row gives a bold overall result, the machine and wheel/commit, numbered checks each with pass/fail and peak memory / CPU / disk, the fixes found, and a 'Not tried:' sentence. back-up-and-restore-a-server.md has its own '## Recorded trial' section (158-200) with commands and a before/after table. There is no docs/trials folder. No soak, fault-injection or chaos tooling exists anywhere: grep finds those words only in roadmap docs. | `docs/playbooks/promotion.md` | Write the soak record in the same style: a promotion.md Recorded trials row or a new playbook section, plus a short 'Recorded trial' addition to back-up-and-restore-a-server.md for the under-load backup. The Fault Script and Invariant Checker are new code with no repo precedent. Keep the 12 blocker answers in roadmap memory (blockers.md:76-87). |
| needs: Server setup steps on the Trial Machine | present. run-a-trial-server-on-aws.md Step 2 says to wait for `cloud-init status --wait`, then set up the Server 'as in Promotion'. The local-wheel path is in run-stage-and-prod-on-a-mac.md:68-94 and 262-272: `uv build --wheel`, copy the wheel into the Project, make releases/local with relative .env/.adops links and a `current` link, then `docker compose --profile server build --build-arg ADOPS_PACKAGE=/build/adops-<v>-py3-none-any.whl` and `up -d --wait --no-build`. The Dockerfile (src/adops/templates/server/Dockerfile) installs ADOPS_PACKAGE from the bind-mounted folder. h20 ran `adops init --demo` from the scp'd wheel on the host, but no doc says how adops was installed on the host (the README uses `uv tool install`). | `docs/playbooks/run-stage-and-prod-on-a-mac.md` | The plan needs one explicit setup step: install uv (or python3-venv) on the host, install the 72eca1b wheel, run `adops init <dir> --demo`, make the release-folder layout, and build the image from the wheel. A GitHub runner is not needed, because deploys are driven over SSH (see the deploy finding). |
| needs: how a deploy happens on a Server without GitHub | present. adops-stage.yml shows the deploy as 3 commands, each run in a `docker compose --profile server run --rm --no-deps -T dagster_daemon` container: (1) `adops server-release --server-dir /project --from /checkout --commit <sha>`, which copies into releases/<commit>, switches `current` atomically (release_folders.py:59-84) and deletes all but KEEP_NEWEST=3 releases plus those in use (release_folders.py:21,107-124); (2) a GraphQL `reloadRepositoryLocation("adops.interface.server:defs")` POST to the webserver port; (3) `adops run --all --changed --env stage --project /project/current`. server-release refuses if docker-compose.yml or server/*.yaml differ between the Server folder and the checkout (release_command.py:91-99). | `src/adops/templates/github/workflows/adops-stage.yml` | The Fault Script can drive a 'changed-only deploy' over SSH by replaying these three commands from a local checkout folder (for example a git repo on the host with the edited dbt model). Server config files must stay identical, or server-release refuses. |
| needs: changed-only deploy preconditions | present. plan_deploy returns FULL when the settings marker changed, when there are unseen accepted records, when the Pipeline has no `schedule:`, or when there are no saved fingerprints (deploy_rerun.py:79). Otherwise it reruns from the first Step whose fingerprint changed. | `src/adops/domain/deploy_rerun.py` | Every soak Pipeline must have a `schedule:` and at least one successful stage run before a forced overlap. The deploy must change only Project files such as a dbt model (not adops.yaml, which changes the settings marker and forces a full deploy) so that the run is changed-only. |
| conflict: 'plan_deploy before the lock' overlap is already partly closed | Since h18 (commit 34cf2ab), run_in_environment builds the Deploy Plan inside the lock. It loads the deploy state and saved fingerprints and calls plan_deploy inside run(), which _holding_lock calls after taking the lock (run_command.py:616-671, 807-828). Since h24 the lock is a per-Pipeline exclusive key plus a shared Warehouse key (warehouse_lock.py:136-164). Fingerprints are keyed (pipeline, step) (step_fingerprint_store.py:14-17). The Project files are read before the lock (run_command.py:623), but from a resolved, immutable release folder. | `src/adops/interface/run_command.py` | Restate horizon-17 blocker 2 (blockers.md:80) for the soak: same-Pipeline staleness is now ordered by the Pipeline Lock. The case left to force is a scheduled run launched on the OLD code location that waits on the Pipeline Lock while the deploy runs, then runs old-release files and saves old fingerprints. Another-Pipeline concurrency can only affect Warehouse-wide state (settings marker, deploy_state). Design the Forced Overlap around that sequence, and do not count the 'before the lock' wording as a reproducible bug. |
| needs: a way to stretch a run so the h17 overlaps can be forced | present (test mechanisms, not product knobs). There is no sleep model, slow Source or delay knob in src/adops. Three tools exist: (a) hold a Pipeline Lock from outside with `SELECT pg_advisory_lock(ns, key)` using pipeline_lock_key(name) = (0x6164_6F70, first 4 bytes of sha256, signed) (warehouse_lock.py:126-129); tests/e2e/test_server.py:244-248 held_postgres_lock does this and keeps a scheduled run in STARTED before any Step. (b) Hold the dbt Lock with `pg_advisory_lock(0x6462_745F, 0)` (warehouse_lock.py:31): a run syncs, then waits up to DEFAULT_LOCK_TIMEOUT 30 min at its Transform and then gets TransformBusyError, not retried. (c) A large Source table: h20 used 2,000,020 customers for a run of about 2.5 min. A Project-level dbt model with pg_sleep() would also work, but it changes the Transform fingerprint. | `src/adops/infrastructure/warehouse_lock.py` | The Fault Script should force overlaps by holding advisory locks from a psql or Python session against warehouse_stage. Holding the dbt Lock gives an old-release run that has synced but not finished. Holding the Pipeline Lock gives a queued old-release run. Lock waits poll every 1 s with no FIFO order, so the script must control the release order. No adops change is needed. |
| needs: second Pipeline sharing the shop Source | missing in the demo. The demo ships 1 Pipeline (pipelines/shop_sync.yaml) with no `schedule:`. It has customers (full_refresh, pk id), orders (incremental, cursor updated_at, pk id), transform_shop (dbt project `dbt`) and reverse_sync_customer_stats into shop.customer_stats. The shop Source has only customers, orders and customer_stats (seed/01_shop.sql). dbt sources.yml lists only raw_shop.customers and raw_shop.orders. h24 e2e writes a second Pipeline `stats_sync` (full_refresh of customer_stats, every-minute schedule) at test_server.py:769-779. validate refuses two Pipelines syncing the same source+table (decisions.md:184). | `src/adops/templates/demo/pipelines/shop_sync.yaml` | The soak Project (in the trial's Server folder, not the templates) must add `schedule:` lines and a second Pipeline. To test Incremental and dbt Lock contention in Pipeline B, create a new shop table (for example events with updated_at) by SQL on the running shop DB, because the seeds run only on an empty volume. Give B its own incremental Sync plus a Transform Step on the same dbt project, and edit sources.yml if B's table feeds a model. stats_sync is a ready-made full_refresh-only fallback. |
| needs: Source that keeps inserting rows | missing. The seed data is static (20 customers, 100 orders, generated values), and nothing in the repo writes to shop on a timer. tests/e2e/demo_project.py:77-79 `shop(env, sql)` connects on SHOP_PORT 15432 as user shop. The orders cursor is updated_at timestamptz, and the seed values are in Feb 2026. | `src/adops/templates/demo/seed/01_shop.sql` | Add a small writer to the soak harness, for example a systemd timer or a loop running `docker compose exec -T shop psql` that INSERTs or UPDATEs orders (and B's table) with updated_at=now(). Updates of existing ids are needed to exercise merge-by-primary-key and the duplicate-PK Invariant. The writer must be restarted after a reboot. |
| needs: alert channel the checker can count | partly present. Alerts are POSTed as Slack-style JSON {text, ...asdict(alert)} to the URL in the .env variable named by `alert_webhook_env: ALERT_WEBHOOK_URL` (demo adops.yaml:4, .env.example ALERT_WEBHOOK_URL empty = off). The 4 kinds are FailureAlert{pipeline, environment, step, message}, StaleRunAlert{pipeline, environment, message='a run left running by a Server crash was marked failed'}, TableStaleAlert and TableRecoveredNotice (alerts.py, webhook_alerts.py:44-67). No payload carries a Dagster run id. The only receiver is the pytest fixture AlertReceiver (ThreadingHTTPServer on 127.0.0.1, test_server.py:327-354); it works because the Server uses network_mode host. There is no standalone receiver. | `src/adops/infrastructure/webhook_alerts.py` | The harness needs a tiny standalone webhook receiver on the Trial Machine that appends each body with a receive timestamp to a JSONL file. Run it as a systemd unit so it is up before the daemon restarts after a reboot, because server-recover sends StaleRunAlert at daemon start. The checker must match alerts to failed Dagster runs by pipeline plus time window, and must leave out Stale and Recovered freshness alerts. |
| conflict: 'exactly one alert per failed run' does not hold on every failure path | FailureAlert is sent only from inside the op when a run gives up (dagster_server.py:184-188), so a retryable failure that later succeeds sends none. StaleRunAlert is sent only by `adops server-recover` at daemon start for STARTING/STARTED runs (dagster_server.py:119-133, recover_command.py). A kill -9 of the run worker alone (h20 check 6) left the run FAILURE without server-recover marking it. Neither path sends an alert for that case, so the expected count is likely 0. `adops backfill` and hand-run `adops run` are CLI paths: they write a Run Log and Load Records but never alert (server.py _on_failure is Server-only). | `src/adops/infrastructure/dagster_server.py` | Define the Invariant precisely before the soak, against decisions.md: one alert per Dagster run that ends FAILURE, counting the StaleRunAlert after a crash. Treat kill -9 of the worker as a likely Invariant failure to observe and classify (small or big bug), not as a harness bug. Leave CLI backfill runs out of the alert Invariant. |
| needs: Load Records readable by the checker | present. The adops._adops_load_history table (load_history_store.py:12-30) has columns run_id, pipeline, environment, step, step_kind, table_name, outcome, started_at, finished_at, rows_loaded. It is written by _recording_loads (run_pipeline.py:698-715) once per adops run attempt. run_id is a fresh uuid4 per attempt, not the Dagster run id. Sync Steps write one row per table with outcome 'loaded' when passed, otherwise the Step status. UNCHANGED, DEFERRED and PASSED_EARLIER Steps write no row (run_pipeline.py:733). A failed write only adds a problem line. CLI and backfill runs also write rows. | `src/adops/infrastructure/load_history_store.py` | The checker cannot join Load Records to Dagster runs by id. It must match on pipeline and on started_at/finished_at inside the Dagster run's start_time/end_time. It must expect one record set per retry attempt and none for PASSED_EARLIER Steps of a resumed attempt. A kill -9 attempt leaves no rows. |
| needs: freshness and fingerprint state readable by the checker | present. adops._adops_freshness_state has (pipeline, table_name, first_seen_at, alerted_at, PK(pipeline, table_name)) (freshness_state_store.py:15-20) and is written by the freshness sensor every ADOPS_FRESHNESS_CHECK_SECONDS (default 60). adops._adops_step_fingerprints has (pipeline, step, fingerprint, saved_order) (step_fingerprint_store.py:13-17). adops._adops_deploy_state has (kind, pipeline, value) (deploy_state_store.py:13). | `src/adops/infrastructure/freshness_state_store.py` | The checker can confirm that fingerprints after a Forced Overlap match the current release (compare against adops.application.run_pipeline.current_fingerprints, as test_server.py:493 does). It can also confirm that freshness state holds no stuck alerted_at. Read these tables with psycopg on localhost:15433, database warehouse_stage. |
| needs: Incremental Cursor readable by the checker | present but encoded. The dlt pipeline is named `adops_<pipeline>_<step>`, with pipelines_dir .adops/dlt/<env>, dataset raw_<source>, and restore_from_destination pinned True (dlt_sync.py:236-251). The cursor is held twice: locally in .adops/dlt/stage/adops_shop_sync_sync_shop/state.json, and in raw_shop._dlt_pipeline_state.state as a compressed blob (decode with dlt.common.versioned_state.decompress_state), at sources.*.resources.<table>.incremental.<cursor>.last_value. The backfill rewind rewrites last_value/start_value through managed_state after sync_destination() (dlt_sync.py:292-309). Merge loads use the raw_<source>_staging companion schema. | `src/adops/infrastructure/dlt_sync.py` | The 'cursor never moves back' Invariant should record last_value per (pipeline_name, table) from the newest _dlt_pipeline_state version after each check and compare it with the previous sample. It should also compare it with max(updated_at) in the raw table. The checker needs dlt (or zlib+base64) to decode, so run it where adops' dependencies exist. |
| needs: Dagster run storage readable by the checker | present. The dagster_meta Postgres runs on localhost:15434 (DAGSTER_PG_* in .env). Tables `runs` (run_id, pipeline_name, status, start_time, end_time, create_timestamp) and `run_tags` (keys adops/pipeline, adops/release, dagster/schedule_name) are already queried by e2e helpers: scheduled_runs, run_windows and run_tag (test_server.py:166-176, 803-808, 437) through demo_project.dagster_meta (demo_project.py:93-95). The schedule name is `<job>_schedule` (dagster_server.py:212). | `tests/e2e/test_server.py` | Reuse these SQL shapes, not the pytest helpers themselves (they import pytest and e2e fixtures). The checker gets failed runs, same-Pipeline non-overlap (h24 e2e logic at test_server.py:851-870) and 'next scheduled tick after the Fault is SUCCESS' straight from runs plus run_tags. |
| needs: retry and resume behaviour as the soak assumes | present. MAX_RETRIES=3 and RETRY_DELAY_SECONDS=300 (dagster_server.py:41-42). A retryable result raises RetryRequested and stores the resume Step in an in-process dict keyed by Dagster run_id (dagster_server.py:178-186). RETRYABLE_ERRORS = SourceUnreachableError and WarehouseUnreachableError only (run_pipeline.py:136), and TransformBusyError is not retried. dagster.yaml sets max_resume_run_attempts 0, start_timeout_seconds 180, no max_runtime_seconds, max_concurrent_runs 4, adops/pipeline limit 1 per value, and adops/serial limit 1. | `src/adops/templates/server/dagster.yaml` | The 'Source stopped mid-Sync' Fault (docker stop shop) gives SourceUnreachable and opens the 300 s retry window that the reboot Fault must land in. Start the shop container again within about 15 min, or the run fails after 3 retries. A run waiting to retry stays STARTED and holds its Run Slot and release folder. |
| needs: way to kill -9 a Postgres-Server run worker with a pending dlt package | unknown for Postgres. h20 found the DuckDB worker through /proc/locks (flock) plus `docker top`. The Server image has no ps or pkill (h20 discoveries). On Postgres there is no flock, but lock connections use application_name 'adops-warehouse-lock' (warehouse_lock.py:32), so pg_stat_activity.client_port plus host `ss -tnp` (the Server is host-networked) can find the PID. A pending package sits under .adops/dlt/stage/adops_<pipeline>_<step>/ (normalize/load folders), and _finish_pending_load finishes it on the next run (dlt_sync.py:283-289). | `src/adops/infrastructure/dlt_sync.py` | The Fault Script needs a Postgres-specific worker finder (pg_stat_activity, then ss, then kill -9 from host with sudo). It must check that a pending package exists before the kill (non-empty load/normalized), so that the blocker in blockers.md:78 is really tested. |
| conflict: backup playbook requires a stopped Server | back-up-and-restore-a-server.md:11 says 'Back up when no run is in progress: stop the Server first'. Back up step 1 runs `docker compose --profile server stop dagster_daemon dagster_webserver`. Its recorded trial restored by `down -v` and deleting the whole Server folder. The dumps go to backup/ inside the Server folder on the same disk. The backup is three separate pg_dumps plus a tar, so it is not one consistent snapshot. | `docs/playbooks/back-up-and-restore-a-server.md` | The 'backup during parallel runs' Fault deliberately leaves out step 1, and the record must say so. Restore into a separate folder or compose project name, or after a state backup, so the soak's live state is not destroyed mid-trial. Plan the restore near the end of the Postgres phase and check free disk (df) before dumping. |
| conflict: dlt keeps every loaded package on disk | In the installed dlt, LoadStorageConfiguration.delete_completed_jobs defaults to False (.venv/.../dlt/common/storages/configuration.py:51), and truncate_staging_dataset defaults to False (dlt/load/configuration.py:21). adops sets neither (no DLT_ or LOAD__ config in src/adops), so each run's completed package stays under .adops/dlt/<env>/<pipeline>/load/loaded/. The raw_shop_staging schema is not truncated after load. | `src/adops/infrastructure/dlt_sync.py` | Expect .adops/dlt to grow with run count, a likely 'unbounded dlt staging' finding (blockers.md:87). Sample it separately. A fix (set delete_completed_jobs or prune loaded packages) is a small src/adops change that needs unit tests under guard g2. |
| conflict: no retention for Dagster storage or container logs | server/dagster.yaml has no run or event-log retention. Compute logs accumulate per run in .adops/dagster/compute_logs (dagster.yaml:41-45). The demo compose sets no `logging:` options, so Docker's default json-file driver has no rotation. The freshness sensor ticks every 60 s. Run Log files are pruned (KEPT_RUN_LOGS=20, run_log_store.py), and dbt target/ and logs/ go to a temporary folder (dbt_transform.py:109,154-155). | `src/adops/templates/server/dagster.yaml` | The sampler must track the dagster_meta volume size, compute_logs and /var/lib/docker/containers/*/*-json.log over 48 h. A growth found here is a sizing or config finding for MAP #28. Fix it in the trial only if it threatens the 20 GB disk. |
| needs: disk headroom numbers for the 20 GB root | present (DuckDB only). promotion.md:59-68 and 497 record 3.3 GB used after boot, 5.6 GB after the Server image build, peak 8.8 GB with a second image during a rebuild, idle Server memory 1.4 GB, peak memory 3.5 GB, and .adops at 530 MB with 2M rows. Docker data (images, the warehouse_data, dagster_meta_data and shop_data volumes) is in /var/lib/docker on the root disk, because user-data does not move it. .adops/, releases/ (up to 3 plus those in use) and dlt staging are all in the Server folder on root. There are no Postgres-Server numbers. | `docs/playbooks/promotion.md` | About 11 GB is free for 48 h of dlt packages, Dagster history, container logs, backup dumps and the disk-full Fault. A root-disk fill hits sshd, Docker and all three Postgres instances at once. Use a removable fallocate file with a pre-opened SSH session and immediate rm, or a loop-mounted file. A second EBS volume would need trial-ec2.sh changes (block-device mapping; `down` already deletes tagged available volumes). It would also test adops only if .adops or the Docker volumes were moved onto it. |
| needs: DuckDB Server session on the same machine | present as mechanism. The demo adops.yaml has commented stage/prod DuckDB blocks with paths under .adops/. On DuckDB every job carries adops/serial (one run at a time), and the lock is one flock on <file>.lock with a 10 s DuckDB-close grace (warehouse_lock.py:24,65-66). A DuckDB deploy-while-running case already runs in CI e2e (test_server.py:502 test_deploy_while_a_run_is_held_keeps_its_release_folder, parametrized for both Warehouses), but only with a lock-holder container, not a real long run. Changing the warehouse block changes the settings marker, so the first deploy is full. | `src/adops/templates/demo/adops.yaml` | The DuckDB phase must stop the Postgres Server cleanly, switch the stage warehouse block (a Project change, deployed as a release), and wait for a first full run. Then it stretches a run (for example a large customers table, as in h20) and replays the 3 deploy commands during it. `adops run --changed` should wait on the flock for up to 30 min. |
| needs: e2e helpers reusable by a harness | present but tied to pytest. tests/e2e/demo_project.py has connect, shop, warehouse and dagster_meta, which are plain psycopg/duckdb helpers reading ports from the .env dict. test_server.py has held_postgres_lock, stage_lock_is_free, run_windows, scheduled_runs, wait_for_window, reload_code_location, server_release and the AlertReceiver fixture, but they call pytest.fail and use pytest fixtures. The e2e suite assumes the demo has exactly shop_sync plus optional stats_sync (for example test_server.py:866 asserts set(by_pipeline) == {shop_sync, stats_sync}). | `tests/e2e/demo_project.py` | Copy the SQL and lock-key logic into the harness, or import pipeline_lock_key and current_fingerprints from adops. Do not import the e2e modules. Keep soak Project changes (schedules, second Pipeline) out of src/adops/templates, so the e2e suite and guard g4 are untouched. |
| guard g1: ruff covers any Python harness | pyproject.toml [tool.ruff] sets no include or exclude, and CI runs `uv run ruff check` on the whole repo (ci.yml unit job). So a Python Invariant Checker under scripts/ or a new top-level folder is linted with rules E, F, W, I, B, UP at line-length 100. No shellcheck or `bash -n` gate exists for scripts/*.sh. | `pyproject.toml` | Any Python checker must pass ruff. Shell scripts are not checked by CI: the phase gate must run `bash -n` (and shellcheck if available) by hand, as h20 did. |
| guard g2: 100% coverage applies only to the adops package | [tool.coverage.run] source = ['adops'] with branch = true and fail_under = 100. The wheel packages only src/adops, and the sdist has no scripts/. A checker under scripts/ is outside the coverage source and not shipped. Code under src/adops falls under the 100% line+branch gate (unit tests need ADOPS_TEST_POSTGRES_DSN) and would ship in the wheel. | `pyproject.toml` | Put the Fault Script and the Invariant Checker under scripts/ (not src/adops), which also matches 'no new adops CLI surface'. Every small bug fix in src/adops needs unit tests reaching 100% line+branch coverage, including the Postgres-backed tests. Unit tests for the checker are optional and do not count toward the gate, but tests placed in tests/unit will be run by the unit job. |
| guard g3/g4: e2e budget and template listing | The e2e matrix jobs each have timeout-minutes 20 (ci.yml). The CI unit job greps the built wheel for a fixed list of demo template files, including pipelines/shop_sync.yaml (ci.yml 'Project templates ship in the wheel'). | `.github/workflows/ci.yml` | Do not add a soak or retry e2e case (out of scope anyway). If a fix adds an e2e regression case, measure it against the 20-minute job. If a fix touches demo templates (for example adding a second Pipeline file), add it to the CI listing, but prefer keeping soak changes in the trial Server folder. |
| guard missing: no secrets or identifiers check for trial records | No hook or CI check stops AWS account ids, public IPs or hostnames, keys, or .env values (passwords, webhook URL) from reaching committed docs. h20 recorded this gap (discoveries.md:280), and MAP #28 lists it as unbuilt. There are no .claude hooks in the repo (only .claude/scheduled_tasks.lock). | `docs/roadmaps/agentic-dataops/discoveries.md` | The trial record and any committed harness output or sample logs must be checked by hand for ec2 hostnames, IPs, account ids and .env values. Harness scripts must read secrets from the Server's .env at runtime and never echo them. |
| conflict: backfill wait and kill behaviour | `adops backfill <pipeline> <table> --from <date> --env <env>` is CLI only (backfill_command.py). It goes through run_one, so it waits on the same Pipeline Lock for up to 30 min (DEFAULT_LOCK_TIMEOUT), runs the whole Pipeline from Step 1, writes a Run Log and Load Records, and sends no alert. The rewind is written into dlt state before pipeline.run (dlt_sync.py:261-263, 292-309). If the process is killed after the rewind and before the load commits, the local state.json can hold the rewound cursor, while the Warehouse copy has an older version. | `src/adops/interface/backfill_command.py` | 'Backfill overlapping a Scheduled run' is serialized by the Pipeline Lock, not run truly at the same time. The Fault should start backfill while a scheduled run holds the lock, and the reverse. 'Backfill killed mid-way' must be timed after the rewind (for example during a stretched Sync of a large table), with `docker kill` of its compose-run container. The checker must then show that the next scheduled run's cursor is back at or past the pre-backfill value. |

## Repo guards this plan works under

| Id | What it enforces | When | Defined in |
|---|---|---|---|
| g1 | ruff check must pass on the whole repo | on push / pull request (unit job) | `.github/workflows/ci.yml` |
| g2 | unit tests must cover 100% of adops package lines and branches; any new or changed src/adops code needs unit tests | on push / pull request (unit job) | `.github/workflows/ci.yml + pyproject.toml ([tool.coverage] branch = true, fail_under = 100)` |
| g3 | Docker end-to-end tests in two matrix jobs, each with timeout-minutes 20; a new e2e case must fit its job's 20-minute budget | on push / pull request | `.github/workflows/ci.yml (e2e matrix: 'sync and Server on DuckDB', 'Server on Postgres')` |
| g4 | project templates under src/adops/templates must be present in the built wheel | on push / pull request | `.github/workflows/ci.yml (unit job, 'Project templates ship in the wheel')` |

Every phase carries a guard note for each guard it touches (see per-phase **Guards**).

## Out of Scope

- A CI e2e job for the soak or the Faults: the user chose a rerunnable harness that is not a CI job, and the 20-min matrix budget cannot hold multi-day runs
- A retry e2e test or a retry-delay env knob: the brief leaves this to be decided from the soak evidence. It is built only if a Fault proves it is needed, otherwise it is recorded as a recommendation
- Automated backups or an `adops backup` command: the soak only decides from evidence whether they are worth building
- A crash-surviving resume tag (changing max_resume_run_attempts 0 or the in-process resume dict): h12/h23 decisions stand. The soak only checks that a crash gives FAILURE, one alert and a full run next tick
- Guards for dlt _dlt_* first-creation races or dbt Lock timeout tuning: they are only observed and counted; building a guard is a big fix for the next horizon
- Large fixes such as data-correctness redesigns or DuckDB lock rework: by the horizon 19/20 rule, big bugs are recorded and become the next horizon
- The single-VM production playbook and the dead-Server monitor (MAP #28): the soak results feed them, but writing them is a later horizon
- Soaking Branch Environments, the MCP server/Assistant, or GitHub Actions Promotion: the soak targets the stage/prod Server under Scheduled runs. Deploys are triggered directly over SSH
- A multi-day DuckDB soak or parallel runs on DuckDB: DuckDB keeps one flock and serial runs by decision. Only a short deploy-while-running session is in scope
- New Sources (Mongo, SQL Sources) or Heavy reads: these are separate MAP items (#24, #29)
- Running the Soak Trial on hosts other than the AWS Trial Machine (the Mac is used only to rehearse the harness; OrbStack VMs not at all): the user chose AWS, and OrbStack once filled the Mac's disk
- Network-partition Faults (iptables between Server and Warehouse) and Warehouse-Postgres crashes: not in the user's four Fault groups
- Cutting a PyPI release: release commits are a separate step on main, done after the horizon if the user wants one
- Same-Pipeline non-overlap as a sixth Invariant in the checker: gate 1 (not asked for). It is not one of the five agreed Invariants and the h24 e2e already checks it. Add it only if the soak shows an overlap.
- Pre-emptive fix of dlt delete_completed_jobs/loaded-package pruning and a compose restart policy: gate 2 (not proven needed yet). Fixed only in run-postgres-soak-trial if the soak confirms them.
- A separate EBS volume for the disk-full Fault and any trial-ec2.sh change: gate 1 (the user ruled it out; the root disk with a removable fallocate file is used).
- An automated hook that stops hostnames, IPs, account ids and .env values reaching committed docs: gate 1 (not asked for; MAP #28 owns it). The Trial Record is checked by hand.
- Unit tests for the harness scripts under tests/unit: gate 2 (not needed; scripts/ is outside the coverage source, and the checker is verified by planted failures instead).
- A shared Python library for the checker and Fault Script, or a pluggable Warehouse-reader interface: gate 3 (no real second user; the DuckDB read path is a small branch in the checker).
- Network-partition and Warehouse-Postgres crash Faults, and a multi-day DuckDB soak: gate 1 (outside the user's four Fault groups and the agreed scope).

## Required Materials

| Name | Kind | Why | How |
|---|---|---|---|
| AWS Trial Machine (scripts/trial-ec2.sh up) and an aws login session on profile adops-trial | tool | Run the Postgres Soak Trial and the DuckDB session on a credit-guarded EC2 machine | The user runs scripts/trial-ec2.sh up / down; Claude drives over SSH |
| Local Mac stage Server (docs/playbooks/run-stage-and-prod-on-a-mac.md) | tool | Rehearse setup, the Invariant Checker and the non-destructive Faults before the machine exists | Started locally on the Mac host per the playbook; check free disk on the Mac first (OrbStack once filled it) |
| Local Postgres at ADOPS_TEST_POSTGRES_DSN | tool | Unit gate for small-bug fixes (Postgres-backed tests count toward 100% coverage) | postgresql://postgres:adops@localhost:55432/postgres |

## Success Criteria

- Done when ALL hold: (1) A Fault Script and an Invariant Checker are committed in the repo (not a CI job). They run over SSH against a Server, are documented so they can be rerun on a later release, and the Invariant Checker exits non-zero, naming the broken rule, when any Invariant fails. (2) A Postgres-Warehouse Server with at least 2 Pipelines on their own Schedules, using the parallel Run Slots, runs unattended for about 48 hours on the m7i-flex.large Trial Machine. Memory, CPU and disk are sampled throughout and stay bounded: no unbounded growth in dlt staging, Dagster storage, logs or release folders. (3) Every Fault in groups (a)-(c) is injected at least once and the Invariant Checker passes after each one. The Faults are: Source database stopped mid-Sync; kill -9 of a run with a pending dlt load package; host reboot during the 300 s retry wait; disk filled to 100%; adops backfill overlapping a Scheduled run; adops backfill killed mid-way; an old-release run finishing after a changed-only deploy (forced); plan_deploy reading Step Fingerprints before taking the lock with a concurrent run (forced); a backup taken during parallel runs and restored with docs/playbooks/back-up-and-restore-a-server.md. The Invariants are: no duplicate primary keys in any synced or Transformed table; the Incremental Cursor never moves back, except during the deliberate backfill rewind, which must not persist after the backfill run; exactly one alert per failed run; Load Records match the Steps that actually ran and passed; the next Scheduled tick after each Fault succeeds. (4) A DuckDB Server session on the same machine, after the Postgres Server is stopped (one Server per machine), deploys a release while a run holds the DuckDB file lock. The deploy waits or refuses cleanly, the run finishes, the next tick uses the new release, and the Invariants pass. (5) Each of the 12 open horizon-24 blockers gets an evidence-backed answer in a written trial record, including whether the dlt _dlt_* first-creation race and dbt Lock TransformBusyError were observed and how often. The record also states whether automated backups, a crash-surviving resume tag or a retry e2e test are warranted. (6) Every small bug found has a fix with unit tests. The repo unit gate passes at 100% line+branch coverage, including Postgres-backed tests with ADOPS_TEST_POSTGRES_DSN, and the affected scenario is rerun and passes the Invariant Checker. Each big bug is written up as a blocker or next-horizon brief, not fixed. (7) After the trial, the user runs scripts/trial-ec2.sh down and no adops-trial-tagged AWS resources remain.
- Add Trial Machine soak setup and sampler: scripts/soak/setup.sh, rehearsed locally, brings a fresh Ubuntu Trial Machine to a running stage soak Server on Postgres: two scheduled Pipelines (shop_sync, events_sync) plus the Source writer timer, alert receiver unit, a saved first-boot time and the extended trial-sample.sh sampler unit (whose `trend` subcommand prints growth per hour).
- Add the Invariant Checker for the Soak Trial: scripts/soak/check_invariants.py passes on a healthy local stage Server running the soak overlay, and exits 1 naming the exact broken Invariant when a duplicate primary key or a missing alert is planted.
- Add the Fault Script with every Fault: scripts/soak/faults.sh, documented in run-a-trial-server-on-aws.md, injects every named Fault on request and ends each one with an Invariant Checker run. The source-stop, backfill-overlap and both Forced Overlap Faults are rehearsed against the local stage Server with the checker passing.
- Run the Postgres Soak Trial with Faults: An evidence folder covering about 48 h of the Postgres Soak Trial, with a passing Invariant Checker run after every group (a)-(c) Fault, or a classified failure with a committed small-bug fix and a passing rerun, or a big-bug write-up. It also holds the sampler trend.
- Write the Trial Record after the DuckDB session: The Trial Record is committed: a dated Soak Trial row with the 12 blocker answers in promotion.md, plus the under-load 'Recorded trial' in back-up-and-restore-a-server.md. It includes the DuckDB deploy-while-running result and the empty teardown leftovers report, and contains no hostnames, IPs, account ids or .env values.

## Alignment Preview

Shown once and accepted with no redirect. Concerns raised and how each was handled:
- No time cutoff in the soak phase → added: no new fixes after ~hour 54; drop order backfill-kill, overlap-queued-run, disk-full.
- Phase 1 grew when the sampler was merged in → accepted by the user, kept at 5 phases.
- kill -9 sends no alert → the user confirmed it is reported as a bug, not exempted.
- The "plan_deploy before the lock" race is closed in code since h18 → restated as a queued old-release run; the record says why.
- The reboot fault restarted containers by hand → now records first whether the Server came back unaided.
- Disk-full: user chose the EC2 root disk, late, after the backup fault.

## Quality Gate

- Path: full. One critic pass; 0 blockers raised, 0 discarded, no verification call.
- Healed (by the orchestrator, applied directly as a small patch): `testable-rubrics` (major, 6/7) — checker planted-failure tests needed `--alerts`, `--load-history-table`, `--dagster-dsn` overrides; the impossible "rolled-back transaction" plant removed; alert-exclusion rule aligned (scheduled runs only).
- Minor issues also fixed: duplicate `deferred` entries removed; out-of-scope wording narrowed to the soak host; Mac free-disk note; kill-worker picks the right Pipeline via pg_locks; DuckDB checker flock non-blocking; big-bug Faults marked failed in the record.
- Accepted debt (1 minor): phase 1 still bundles several artifacts (setup, overlay, writer, receiver, sampler) as one working soak Server, by user choice.
- Mechanical fixes before the gate: sampler phase merged into setup (6→5); two names shortened; evidence folder moved from the planning scratch dir (deleted after planning) to git-ignored `soak-evidence/horizon-25/`.
- Verdict: passed after heal.

## Cost

Agent calls: 6 of a stated 8–10 budget (Stage 1, Discovery, Stage 3, preview concerns, Stage 4, critic); no healer call, because the heal was applied directly as a small patch. Stage 3.5 was skipped because no phase was cut for size.

## Full analysis

**Domain shape:** technical — The objective is reliability testing of existing machinery: a fault-injection harness, a soak run on a VM, and checks on locks, dlt state and Server recovery. It adds no new DataOps rules, only checks that existing ones hold under faults.

| Term | Meaning |
|---|---|
| Soak Trial | The about 48-hour unattended run of Scheduled Pipelines on a Postgres-Warehouse Server on the Trial Machine, followed by a short DuckDB Server session, with Faults injected throughout. |
| Trial Machine | The single credit-guarded AWS m7i-flex.large created and deleted by scripts/trial-ec2.sh up/down, which hosts one Server at a time. |
| Fault | One deliberately injected failure (Source stop, kill -9, reboot, disk full, backfill overlap or kill, forced deploy overlap, backup under load, DuckDB deploy-while-running) run by the Fault Script. |
| Fault Script | The rerunnable script that injects each Fault on the Trial Machine over SSH at a controlled moment in a run. |
| Invariant Checker | The rerunnable script that checks the fixed Invariants after each Fault and exits non-zero, naming the rule, if one fails. |
| Invariant | A fixed correctness rule: no duplicate primary keys, the Incremental Cursor never moves back, one alert per failure, Load Records correct, and the next Scheduled tick recovers. |
| Forced Overlap | A horizon-17 race made to happen on purpose: an old-release run finishing after a changed-only deploy, or plan_deploy reading Step Fingerprints before taking the lock while another run is in progress. |
| Trial Record | The written result of the Soak Trial: each Fault's outcome, the resource samples, the answers to the horizon-24 blockers, and the bugs fixed or deferred. |

**Assumptions**
- confirmed: the soak runs on the AWS Trial Machine created by the existing scripts/trial-ec2.sh from horizon 20 (one m7i-flex.large, 2 vCPU/8 GB, 20 GB gp3, eu-north-1, 72-hour auto-shutdown, $15 AWS Budget alert); the user runs `up`/`down` and Claude drives the soak over SSH
- confirmed: one Server per machine at a time (h16 rule): the Postgres-Warehouse Server soak runs first, then a short DuckDB Server session on the same machine
- confirmed: all four Fault groups are in scope: (a) kill/crash (Source stopped mid-Sync, kill -9 with a pending dlt load package, reboot during the 300 s retry wait, disk filled to 100%); (b) backfill and deploy overlaps (backfill during Scheduled runs and killed mid-way, plus both horizon-17 overlaps forced on purpose); (c) backup under load restored with the existing playbook; (d) DuckDB deploy-while-running
- confirmed: small bugs are fixed in this horizon with unit tests and big ones are recorded and become the next horizon, the same rule as horizons 19/20
- confirmed: the harness is a Fault Script plus an Invariant Checker that checks fixed rules after each Fault, can be rerun on later releases, and is not a CI job
- confirmed: about 48 hours of unattended Scheduled runs on Postgres, leaving about a day before the 72-hour shutdown for the DuckDB session and reruns after fixes
- The soak runs the current main build (72eca1b, horizon 24 committed) installed on the Trial Machine as a local wheel, not a PyPI release. Server setup follows docs/playbooks/run-a-trial-server-on-aws.md
- The demo shop Postgres is the Source and is modified to keep inserting or updating rows on a timer, so Incremental Syncs have new data each tick. Schedules are short (e.g. every 5-15 min) so 48 hours gives hundreds of runs
- At least two Pipelines share one Source and raw_<source> schema but sync different tables (validate refuses two Pipelines syncing the same source+table). This exercises the shared-schema and dbt Lock paths
- The 300 s RETRY_DELAY_SECONDS and MAX_RETRIES 3 stay as they are. The reboot Fault is timed into the real 300 s window; no retry-delay knob is added unless a Fault proves it is needed
- The two horizon-17 overlaps are forced by making a run long (e.g. a slow dbt model or a large Sync) and deploying a changed-only release, or calling plan_deploy, while it runs. They are not waited for by chance
- Alerts are counted from the Server's configured alert channel or log on the Trial Machine. A real paging integration is not needed
- The Invariant Checker reads the Warehouse directly (adops._adops_load_history, adops._adops_freshness_state, _dlt_pipeline_state, target tables) and the Dagster run storage. It uses no new adops CLI surface
- Decisions in decisions.md are binding: per-Pipeline Lock plus shared Warehouse key on Postgres, one flock on DuckDB, Run Slots (adops/pipeline limit 1, max_concurrent_runs 4), dbt Lock with TransformBusyError not retried, resume dict in-process only, backfill CLI-only with a 30-min Pipeline Lock wait
- confirmed: disk-full fills the EC2 root disk with a removable file, late, after the backup-under-load Fault
- confirmed: kill -9 with 0 alerts is reported as a bug
- confirmed: soak phase cutoff ~hour 54 and the drop order above

**Risks**
- The reboot Fault cancels the credit guard. `shutdown -h +4320` from trial-ec2.sh up does not survive a reboot, so after each reboot the 72-hour shutdown must be re-armed or the instance runs past the guard. The Fault Script must re-schedule it for the remaining time
- Filling the 20 GB root disk to 100% also starves sshd, Docker, the Warehouse Postgres and the Dagster metadata Postgres. That can lose SSH access or corrupt Postgres instead of testing adops. The Fault must fill disk with a removable fallocate file, keep the SSH session open, and release space at once. A fault-only volume is an alternative
- The 72-hour shutdown is a hard deadline. Fixes that need reruns, plus the DuckDB session, can overrun the day of margin. A second `up` costs credits and loses the machine state unless a backup is taken first
- The forced horizon-17 overlaps may be hard to reproduce, because demo runs take about 10 s. If runs cannot be stretched reliably, the overlap answers stay unproven
- A big bug, for example cursor skip or duplicates after a dlt pending-package replay, or a DuckDB file-lock race, may block the remaining Faults. The horizon then ends with the soak only partly complete and the fix moved to the next horizon
- An Invariant Checker written alongside the soak may encode the same wrong assumptions as the code, for example what counts as one alert or a correct Load Record. If so it passes falsely. Its rules must be checked against decisions.md wording (h21 Load Records, h23 PASSED_EARLIER writes no Load Record, h21 one Stale Alert)
- Credit and memory on an 8 GB machine: four parallel Run Slots plus dbt, dlt, three Postgres containers and Dagster may run out of memory. That would be a sizing finding, not an adops bug, but it could stop the soak
- The machine uses short-lived aws login credentials, and the user must be available to run up/down. Claude cannot recreate the machine alone if it dies mid-soak
- Running the Fault Script on later releases means it must not depend on demo-specific timing or on internal function names that may change
