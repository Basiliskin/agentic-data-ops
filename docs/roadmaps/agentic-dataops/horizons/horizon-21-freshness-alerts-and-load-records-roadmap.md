# Horizon 21 — Freshness alerts and Load Records

## 🎯 What are we trying to achieve?

Each Sync table can say how stale it may get (`stale_after: 6h`). The stage or prod Server watches every such table and sends one webhook alert when a table has not loaded within its limit, whatever the cause (failed runs, a paused or stopped Schedule). It then sends one recovery notice when the table loads again. Every stage/prod run also writes a Load Record per Step (run id, table, start/finish time, rows loaded) into `adops._adops_load_history`, so the next horizon (OpenTelemetry) can export load times and row counts without recording them twice.

## 🧠 Why does this change need to happen?

Today a table can silently stop refreshing. The existing `freshness` Check only runs *inside* a run, so it cannot fire when no run happens: a paused Schedule, a Schedule that stopped, or a Pipeline that keeps failing before its Checks. Nothing records when each table last loaded, how long Steps took, or how many rows came in.

## At a glance

- **Phases:** 5
- **Complexity:** Medium. It touches the shared run path, two new Warehouse tables, a Dagster sensor and one e2e case.
- **Main risk:** adding `stale_after` to the Sync table model must not change existing Step Fingerprints. If it did, every Sync Step would rerun on the next deploy.
- **Target:** one Stale Alert, then silence, then one Recovery Notice, surviving a Server restart. 100% line+branch coverage, and the e2e job stays under 20 minutes.
- **Testing focus:** the stale/recovery state machine (restart, failed send, load-then-stale-again), final-status Load Records, DuckDB try-once lock, and no secrets in alert payloads.

## Order of work

```
Phase 1 — Add Stale Limit key to Sync tables
        ↓  (Load Records are independent of it, but both feed the freshness check)
Phase 2 — Add Load Records to stage and prod runs
        ↓  (the freshness check reads the Stale Limit and the load-history table)
Phase 3 — Add freshness check with stored Alerted State
        ↓  (the Server sensor calls check_freshness and its store)
Phase 4 — Connect Freshness Checker to the Server
        ↓  (the e2e case needs the running sensor)
Phase 5 — Test freshness alerts end to end, add docs
```

```mermaid
graph TD
  stale_limit_on_sync_tables["Add Stale Limit key to Sync tables (stale-limit-on-sync-tables)"]
  load_records_for_stage_and_prod_runs["Add Load Records to stage and prod runs (load-records-for-stage-and-prod-runs)"]
  freshness_check["Add freshness check with stored Alerted State (freshness-check)"]
  freshness_checker_on_server["Connect Freshness Checker to the Server (freshness-checker-on-server)"]
  freshness_alert_e2e_and_docs["Test freshness alerts end to end, add docs (freshness-alert-e2e-and-docs)"]
  stale_limit_on_sync_tables --> freshness_check
  load_records_for_stage_and_prod_runs --> freshness_check
  freshness_check --> freshness_checker_on_server
  freshness_checker_on_server --> freshness_alert_e2e_and_docs
```

### Phase 1 — Add Stale Limit key to Sync tables

Technical ID: `stale-limit-on-sync-tables` · Pipeline Definition · domain · small

**Goal** — A Sync table in Pipeline YAML accepts an optional `stale_after: <n>m|<n>h|<n>d` (the Stale Limit). The model refuses a malformed value, and it refuses a Stale Limit on a Pipeline with no Schedule with the message 'stale_after needs a Schedule on this Pipeline'. Adding or editing a Stale Limit does not change the Step Fingerprint.

**Why** — Every later phase needs to know how stale each table may get, and that value comes from the Pipeline YAML. The rule goes in the Pipeline model's validator, so `adops validate`, every run and Server start all enforce it the same way. The Step Fingerprint is a hash of each Step's JSON that deploys use to rerun only Changed Steps. If stale_after became part of that hash, editing only a Stale Limit would rerun the Step, and adding a null field would mark every existing Sync Step Changed. So the key must be left out of the hash.

**Changes**

- Add `stale_after: str | None = Field(default=None, exclude=True)` to SyncTable in domain/pipeline.py. Parse it with a field_validator that accepts only a whole positive number followed by m, h or d (1m is the smallest value). Any other value raises a RuleViolation with a clear message such as 'stale_after must look like 30m, 6h or 2d'.
- Add a pure SyncTable property `stale_limit -> timedelta | None` that turns the parsed value into a timedelta, so later code never parses the text again.
- In Pipeline's model_validator, refuse any Sync table with stale_after when `self.schedule is None`. Report it at location steps[i].tables[j].stale_after with the exact message 'stale_after needs a Schedule on this Pipeline'.
- Keep stale_after out of canonical_step_json (branch_environment.py). Use the Field(exclude=True) above, or an explicit exclude in model_dump. Do NOT use exclude_none: it would drop the existing cursor/skip_checks nulls and change every hash.
- Add unit tests: valid values (1m, 6h, 2d), invalid values (0m, 1.5h, 6, 6w, -1h), the no-Schedule refusal (assert the message is contained, because the loader adds a path prefix), the existing `freshness` declared Check unchanged, and a pinned existing Step Fingerprint that stays the same with and without stale_after.
- Keep 100% line and branch coverage with no new pragma.

**Files / areas**

- `src/adops/domain/pipeline.py`
- `src/adops/domain/branch_environment.py`
- `tests/unit/domain/test_pipeline.py`
- `tests/unit/domain/test_branch_environment.py`

**How to verify**

- **Stale Limit value parsing and timedelta property** — `uv run pytest tests/unit/domain/test_pipeline.py -k stale -v` passes and lists cases for 1m, 6h, 2d accepted and 0m, 1.5h, 6, 6w, -1h refused
- **No-Schedule refusal at the right location** — `uv run pytest tests/unit/domain/test_pipeline.py -k schedule -v` shows a refusal case without a Schedule and an accepting case with one
- **Step Fingerprint ignores stale_after** — `uv run pytest tests/unit/domain/test_branch_environment.py -k fingerprint -v` includes a test comparing a literal hex fingerprint captured from main before this phase
- **Stays in the domain layer** — `git diff --stat main -- src/` lists only src/adops/domain/pipeline.py and src/adops/domain/branch_environment.py

**Done when** — tests/unit/domain/test_pipeline.py and test_branch_environment.py pass, covering Stale Limit parsing, the 'stale_after needs a Schedule on this Pipeline' refusal and an unchanged pinned Step Fingerprint, and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g2: the new parser and validator branches are fully covered by the new unit tests
- g5: no pragma: no cover is added
- g6: domain code uses only pydantic, re and datetime, the same as the existing domain modules

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| stale-after-parsing | SyncTable.stale_after accepts only a whole positive number followed by m, h or d, refuses everything else with a RuleViolation whose message shows the expected shape, and exposes a stale_limit timedelta so no caller parses the text again. 10 = every listed valid and invalid value is a parametrized test, the refusal message is asserted, stale_limit is asserted for each unit, and whitespace or uppercase variants (' 6h', '6H') are covered and decided explicitly; 8 = the valid set (1m, 6h, 2d) and invalid set (0m, 1.5h, 6, 6w, -1h) are tested with stale_limit checked; minScore is the bar where no malformed value can get through. | `uv run pytest tests/unit/domain/test_pipeline.py -k stale -v` passes and lists cases for 1m, 6h, 2d accepted and 0m, 1.5h, 6, 6w, -1h refused<br>Each refused value raises the project's RuleViolation (not a bare ValueError leaking pydantic text) with a message containing an example like '30m, 6h or 2d'<br>`SyncTable(..., stale_after='6h').stale_limit == timedelta(hours=6)`, '2d' gives timedelta(days=2), and a table without stale_after gives None<br>`grep -n 'stale_after' src/adops/domain/pipeline.py` shows the regex is anchored (fullmatch or ^...$) so '6hx' or '16h ' is refused | The regex uses re.match without an end anchor, so '6hours' or '6h30m' is accepted<br>'0m' passes because the pattern is \d+ rather than requiring a positive number<br>stale_limit re-parses with a different rule than the validator, so '2d' gives 2 hours<br>Invalid input surfaces as a raw pydantic ValidationError string instead of the RuleViolation message | 7 |
| schedule-required-refusal | A Pipeline with no Schedule and any Sync table carrying stale_after is refused by the Pipeline model_validator with the exact message 'stale_after needs a Schedule on this Pipeline', located at steps[i].tables[j].stale_after. 10 = the test asserts both the message and the steps[i].tables[j] location for a non-first Step and non-first table, plus a passing case with a Schedule; 8 = the message and refusal are tested for one table and the scheduled case passes; minScore requires the exact message. | `uv run pytest tests/unit/domain/test_pipeline.py -k schedule -v` shows a refusal case without a Schedule and an accepting case with one<br>The refusal text contains exactly 'stale_after needs a Schedule on this Pipeline' (assert uses `in`, since the loader adds a path prefix)<br>The reported location names the real step and table index, e.g. steps[1].tables[2].stale_after for the third table of the second Step<br>`uv run adops validate` on a sample Project YAML with stale_after and no schedule exits non-zero and prints the message | The check is placed in a field_validator on SyncTable, which cannot see the Pipeline Schedule, so it never fires<br>The location always reports tables[0] because the loop index is not used<br>The message wording drifts ('stale_after requires a schedule') so the later docs and users' greps do not match<br>Only the first offending table is checked because the loop returns early on Steps that are not Sync | 8 |
| fingerprint-unchanged | canonical_step_json and the Step Fingerprint are byte-identical with and without stale_after, and existing Sync Steps keep their pinned fingerprints (cursor/skip_checks nulls still present). 10 = a hard-coded pinned hash literal from before the change is asserted, plus equality across stale_after None/'1m'/'2d', plus a check that canonical JSON still contains the cursor null; 8 = pinned hash plus with/without equality; minScore requires that editing only stale_after never marks a Step Changed. | `uv run pytest tests/unit/domain/test_branch_environment.py -k fingerprint -v` includes a test comparing a literal hex fingerprint captured from main before this phase<br>The same Step built with stale_after=None, '1m' and '2d' yields one identical fingerprint<br>`grep -n 'exclude_none' src/adops/domain/branch_environment.py` finds nothing new; canonical JSON still contains '"cursor": null'<br>`git diff main -- src/adops/domain/branch_environment.py` shows only an explicit exclude (or none if Field(exclude=True) suffices) | exclude_none=True is used to drop stale_after, which also drops cursor/skip_checks nulls and changes every existing Sync fingerprint<br>The pinned hash in the test is regenerated after the change, so it proves nothing about stability<br>Field(exclude=True) is set but canonical_step_json builds its dict by hand and still includes stale_after | 8 |
| domain-layer-purity | All Stale Limit logic lives in src/adops/domain using only pydantic, re and datetime, with no new imports of dlt, dagster, typer, os or the application layer. 10 = the diff touches only the two domain modules and their tests and adds no import beyond re/datetime; 8 = domain-only with stdlib imports; below minScore if any framework or os.environ use appears. | `git diff --stat main -- src/` lists only src/adops/domain/pipeline.py and src/adops/domain/branch_environment.py<br>`git diff main -- src/adops/domain \| grep '^+.*import'` shows only re, datetime/timedelta or pydantic imports<br>`grep -rn 'os.environ\\|dagster\\|dlt\\|adops.application' src/adops/domain/pipeline.py` returns nothing new<br>The existing declared `freshness` Check tests in tests/unit/domain/test_pipeline.py still pass unchanged | A helper for parsing durations is put in application/ or a shared utils module that imports os<br>The stale_limit conversion is done in the interface loader instead of the domain model<br>The existing `freshness` Check key is renamed or reused for stale_after, breaking its tests | 8 |

Healer hint: If existing Sync fingerprints changed, you used exclude_none or forgot exclude=True on the field; restore exclusion of only stale_after and re-pin the hash captured from main.

</details>

### Phase 2 — Add Load Records to stage and prod runs

Technical ID: `load-records-for-stage-and-prod-runs` · Run History · cross-cutting · medium

**Goal** — Every run that saves Step results to a stage or prod Warehouse (Server scheduled runs and `adops run --all --changed` deploy runs) writes one Load Record per Step per run into adops._adops_load_history. Each record holds the run id, Pipeline, Step, table, outcome, start and finish time, and rows_loaded.

**Why** — Freshness needs to know when each table last Loaded, and the later OpenTelemetry work (MAP #22) needs per-run load times and row counts. Today nothing records either: there is no run id, and Step start and finish times are never measured. This is one small slice across layers: a run id and Step timing in the application run path, a write port, its Warehouse adapter, and a one-line hook in the shared run entry. No other phase calls this code. They only read the table it writes.

**Changes**

- In application/ports.py, add a frozen LoadRecord dataclass (run_id, pipeline, environment, step, step_kind, table | None, outcome, started_at | None, finished_at | None, rows_loaded | None) and a LoadHistory Protocol with `record(records: Sequence[LoadRecord]) -> None`.
- In run_pipeline.py, mint one run id with uuid.uuid4() per run_pipeline call. Do not reuse the Dagster run_id: Dagster retries keep the same run_id, so attempts would collide.
- Add a timing wrapper around each StepTask, following the FingerprintSavingStep pattern (run_pipeline.py:206-238). It reads the injected Clock before and after the Step and puts start and finish times into a per-run sink. Apply it through the same path as _saving_fingerprints, so the InOrder and Dagster orchestrators both get it.
- After execute() returns, build Load Records from the FINAL RunResult.steps, not from inside the wrapper, because the status can still change after a Step returns. For a Sync Step write one row per table, with rows_loaded taken from StepReport.rows_loaded. A PASSED Sync Step with 0 rows is outcome Loaded. For a Transform or Reverse Sync Step write one row with table and rows_loaded NULL. Steps reported UNCHANGED or DEFERRED never ran and get no row. Halted Steps get a row with their outcome and NULL times.
- Write the records only when saves_stage_fingerprint(env) is true, so only stage and prod record. Wrap the write so that any exception never fails the run or changes Step statuses: instead add one problem line naming only the error type (e.g. 'load records could not be saved (WarehouseUnreachable)') through the shared result_lines, so the CLI text and the Run Log stay equal and a later false Stale Alert can be traced.
- Add infrastructure/load_history_store.py with WarehouseLoadHistoryStore. Copy the connection pattern of WarehouseDeployStateStore (deploy_state_store.py:22-122): open warehouse_client on DEFAULT_LAYOUT.adops, create the schema and the `_adops_load_history` table lazily with CREATE TABLE IF NOT EXISTS, and turn any driver error into WarehouseUnreachable. Export the table name as a constant for the later reader.
- In run_command.py run_in_environment, build the store inside the run() closure while the Warehouse lock is held, and pass it to run_pipeline. Branch runs (_run_branch_locked) pass nothing.
- Add FakeLoadHistory and a ticking fake clock to tests/unit/application/fakes.py. Test the record shapes, the 0-rows-is-Loaded rule, the final-status rule (a fingerprint save failure turns into FAILED), that dev and branch runs write nothing, that a failing store leaves the result and printed lines unchanged, and the store on DuckDB and Postgres, including a Warehouse that has no table yet.
- Add a run-level `problems: tuple[str, ...] = ()` field to RunResult (application/ports.py) and render it after the Step lines in run_command.py result_lines/result_output, so the 'load records could not be saved (<ErrorType>)' line reaches both the CLI text and the Run Log through the one shared renderer.

**Files / areas**

- `src/adops/application/ports.py`
- `src/adops/application/run_pipeline.py`
- `src/adops/infrastructure/load_history_store.py`
- `src/adops/interface/run_command.py`
- `tests/unit/application/fakes.py`
- `tests/unit/application/test_run_pipeline.py`
- `tests/unit/infrastructure/test_load_history_store.py`
- `tests/unit/interface/test_run_command.py`

**How to verify**

- **Load Record rows built from the final RunResult** — `uv run pytest tests/unit/application/test_run_pipeline.py -k load -v` shows cases for multi-table Sync, Transform, Reverse Sync, UNCHANGED, DEFERRED, halted, and 0 rows
- **Step timing applied on both orchestrators** — `grep -n 'datetime.now\|time.time' src/adops/application/run_pipeline.py` finds nothing new; times come from the Clock port
- **Writes only for stage/prod and never break the run** — `uv run pytest tests/unit/interface/test_run_command.py -k load -v` shows a stage run writing records and dev and branch runs leaving FakeLoadHistory empty
- **WarehouseLoadHistoryStore on DuckDB and Postgres** — `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit/infrastructure/test_load_history_store.py -v` runs Postgres cases (not skipped) and DuckDB cases
- **Each file stays in its layer** — `git diff main -- src/adops/application | grep '^+.*import'` shows only stdlib (uuid, dataclasses, datetime, collections.abc, typing) or adops.domain/adops.application imports

**Done when** — A stage or prod run (unit-tested through run_in_environment with a real DuckDB and Postgres Warehouse) leaves one Load Record per Step and table in adops._adops_load_history, with run id, outcome, start and finish time and rows_loaded, and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g2: the new wrapper, store and failure branches are covered by unit tests, and ADOPS_TEST_POSTGRES_DSN covers the Postgres store path
- g5: no pragma: no cover is added
- g6: application code uses only stdlib uuid and the Clock port. dlt and SQL stay in infrastructure/load_history_store.py
- g9: a Load Record write failure adds one problem line through the shared result_lines (so Run Log text still equals CLI text) naming only the error type, never the error message

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| record-shape-from-final-result | After execute() returns, records are built from the final RunResult.steps: one row per table for Sync Steps with rows_loaded, one row with NULL table/rows for Transform and Reverse Sync, no row for UNCHANGED or DEFERRED, halted Steps with NULL times, and a PASSED 0-row Sync table recorded as Loaded. 10 = every rule is a separate named test and a fingerprint-save failure turning PASSED into FAILED is reflected in the stored outcome; 8 = all shape rules tested including the 0-rows rule; minScore requires the final-status rule. | `uv run pytest tests/unit/application/test_run_pipeline.py -k load -v` shows cases for multi-table Sync, Transform, Reverse Sync, UNCHANGED, DEFERRED, halted, and 0 rows<br>A test where the fingerprint save fails asserts the Load Record outcome is FAILED, not Loaded<br>All records of one run_pipeline call share one run_id, which is a uuid4 string distinct between two calls (and not the Dagster run_id)<br>started_at < finished_at for run Steps when using the ticking fake clock from tests/unit/application/fakes.py | Records are written inside the timing wrapper, so a Step later marked FAILED by a fingerprint-save error is stored as Loaded<br>A Sync Step that loaded 0 rows is recorded as 'skipped' or omitted, so freshness later raises a false Stale Alert<br>The Dagster run_id is reused, so retry attempts produce duplicate run ids<br>UNCHANGED Steps get a row with NULL times, so the reader later treats them as fresh loads | 8 |
| timing-on-both-orchestrators | Start and finish times come from the injected Clock via a wrapper applied on the same path as _saving_fingerprints, so the InOrder and Dagster orchestrators both produce timed records. 10 = tests run the same Pipeline through both orchestrators and assert identical record sets apart from run_id and times; 8 = the wrapper is wired in the shared path and at least the InOrder path is tested with times asserted; below minScore if wall-clock time (datetime.now) is read directly. | `grep -n 'datetime.now\\|time.time' src/adops/application/run_pipeline.py` finds nothing new; times come from the Clock port<br>`grep -n '_saving_fingerprints' src/adops/application/run_pipeline.py` shows the timing wrapper applied at the same call site<br>A unit test asserts the recorded started_at/finished_at equal the fake clock's ticks | Timing is only added in the InOrder orchestrator, so Server scheduled runs (Dagster) write NULL times<br>datetime.utcnow() is used, making tests flaky and bypassing the Clock port<br>The sink is a module-level dict shared across runs, so concurrent runs mix timings | 7 |
| stage-prod-only-and-failure-isolation | Records are written only when saves_stage_fingerprint(env) is true; dev and branch runs write nothing; a failing store never changes Step statuses or exit code and adds exactly one problem line naming only the error type through shared result_lines. 10 = tests cover dev, branch, stage and prod and assert the CLI text equals the Run Log text with the problem line and no error message text; 8 = dev/branch write-nothing and failing-store tests exist with the type-only line; minScore requires the run result unchanged on store failure. | `uv run pytest tests/unit/interface/test_run_command.py -k load -v` shows a stage run writing records and dev and branch runs leaving FakeLoadHistory empty<br>A test where the store raises WarehouseUnreachable('secret dsn ...') asserts the output contains 'load records could not be saved (WarehouseUnreachable)' and not the message text<br>The same test asserts Step statuses and the exit code are the same as with a working store<br>`grep -n '_run_branch_locked' -A20 src/adops/interface/run_command.py` shows no load-history store passed | The store exception propagates and turns a successful deploy into a failed exit code<br>The problem line is printed with print() in run_command.py instead of going through result_lines, so the Run Log differs from CLI output<br>The problem line includes str(exc), leaking a DSN<br>Branch runs build the store because they share run_in_environment's closure | 8 |
| warehouse-store-on-both-engines | infrastructure/load_history_store.py creates adops._adops_load_history lazily, inserts all fields, exports the table-name constant, and converts driver errors to WarehouseUnreachable, tested against real DuckDB and Postgres. 10 = tests read rows back with SQL on both engines including a fresh Warehouse with no adops schema, check NULL columns round-trip, and the store holds no open DuckDB handle after record(); 8 = round trip on both engines plus missing-table and unreachable cases; minScore requires both engines. | `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit/infrastructure/test_load_history_store.py -v` runs Postgres cases (not skipped) and DuckDB cases<br>A test on an empty Warehouse calls record() and then `SELECT count(*) FROM adops._adops_load_history` returns the record count<br>`grep -n 'LOAD_HISTORY_TABLE\\|_adops_load_history' src/adops/infrastructure/load_history_store.py` shows a module constant<br>A test with an unreachable Warehouse asserts WarehouseUnreachable is raised | CREATE TABLE without IF NOT EXISTS, so the second run fails on a Warehouse that already has the table<br>timestamps stored as naive text on DuckDB and timestamptz on Postgres, so the later max(finished_at) reader compares differently<br>The Postgres tests are silently skipped because the DSN env var is not set in the verification run<br>The DuckDB connection is left open, so the next run fails to take the Warehouse file | 7 |
| cross-cutting-layer-placement | LoadRecord and LoadHistory live in application/ports.py with stdlib only; run_pipeline.py uses only stdlib (uuid), domain and ports; SQL/dlt/warehouse_client appear only in infrastructure/load_history_store.py; wiring sits in interface/run_command.py. 10 = an import scan of every changed application file shows only stdlib/adops.domain/adops.application imports and the store is injected via constructor parameter; 8 = no framework imports in application; below minScore if application imports infrastructure. | `git diff main -- src/adops/application \| grep '^+.*import'` shows only stdlib (uuid, dataclasses, datetime, collections.abc, typing) or adops.domain/adops.application imports<br>`grep -rn 'adops.infrastructure\\|dlt\\|dagster\\|sql' src/adops/application/run_pipeline.py src/adops/application/ports.py` finds no new matches<br>WarehouseLoadHistoryStore is constructed only in src/adops/interface/run_command.py (`grep -rn WarehouseLoadHistoryStore src/`) | run_pipeline.py imports WarehouseLoadHistoryStore directly instead of receiving a LoadHistory port<br>LoadRecord is defined in infrastructure and imported back into application<br>The store is built outside the Warehouse lock in run_command.py, racing a DuckDB run | 8 |

Healer hint: Most likely the records are built inside the Step wrapper and miss final-status changes (fingerprint-save failure); move record building after execute() returns and iterate the final RunResult.steps.

</details>

### Phase 3 — Add freshness check with stored Alerted State

Technical ID: `freshness-check` · Freshness Monitoring · cross-cutting · medium

**Goal** — One Freshness Checker pass for one Environment works end to end below the Server: a pure domain rule decides Stale Alert / Recovery Notice / nothing per table, an application use case check_freshness applies it to every Sync table with a Stale Limit and sends the new alert types through the existing AlertSender, and a Warehouse store reads last Loaded times from adops._adops_load_history and keeps Alerted State in adops._adops_freshness_state.

**Why** — This is one small slice across layers (domain rule, use case, Warehouse adapter), merged on the user's choice because the three parts are only used together and each is hard to judge alone; the files stay separate by layer. The one-alert, silence, then one-recovery behavior is the business rule of this feature, so it stays pure and fully tested. Alerted State lives in each Environment's Warehouse, not in a Dagster sensor cursor, because stage and prod on one machine share one Dagster database with the same sensor names. The alert type names must not be confused with the existing StaleRunAlert, which means a run left running by a Server crash.

**Changes**

- Create domain/freshness.py with a frozen AlertedState value: pipeline, table, first_seen_at, and alerted_at (None when no Stale Alert is outstanding).
- Add a FreshnessVerdict enum: SEND_STALE_ALERT, SEND_RECOVERY_NOTICE, NOTHING.
- Add `judge_freshness(last_loaded: datetime | None, state: AlertedState, stale_limit: timedelta, now: datetime) -> FreshnessVerdict`. The table's clock starts at last_loaded, or at first_seen_at when it has never Loaded. The table is stale when now minus that start is more than the Stale Limit. Stale with no alert outstanding gives SEND_STALE_ALERT. Stale with an alert outstanding gives NOTHING. An alert outstanding and last_loaded later than alerted_at (the table Loaded after the alert was sent) gives SEND_RECOVERY_NOTICE, even if it is stale again by now; then, if it is still stale, the next check sends a fresh Stale Alert. Otherwise NOTHING.
- Add pure transition helpers: after_sent(state, verdict, now) returns the next AlertedState, and first_seen(pipeline, table, now) builds the state for a table seen for the first time. A state changes only after a send succeeds, so a failed send is tried again on the next check.
- Test every branch: a new table does not alert at once, one alert then silence, recovery after a Load, a repeat stale after recovery, a restart rebuilt from a stored state (no re-send), a failed send kept for retry, and the exact limit boundary. Also test the case where a table Loads after the alert and goes stale again before the next check: it still gets its Recovery Notice.
- In ports.py, add a LastLoadedReader Protocol, `last_loaded(pipeline, tables) -> Mapping[str, datetime]` (only Loaded Sync records count), and an AlertedStateStore Protocol with `load(pipeline) -> Mapping[str, AlertedState]`, `save(state)` and `forget(pipeline, tables)`.
- In alerts.py, add frozen TableStaleAlert and TableRecoveredNotice dataclasses. Each carries pipeline, table, environment, last_loaded (ISO text or None), stale_limit text and a fixed message. They hold no secret, DSN or URL. Add both to the Alert union and add notify_table_stale and notify_table_recovered helpers that reuse _notify, which returns a problem line instead of raising.
- Create application/freshness_check.py with `check_freshness(pipelines, environment, reader, state_store, sender: AlertSender | None, clock) -> list[str]`. Return the problem lines and never raise for a failed send.
- For each Pipeline, take only the Sync tables with a current stale_limit. Create a first-seen state for any new table. Call forget() for stored states of tables that no longer have a Stale Limit, so removed or renamed tables neither keep alerting nor hang unrecovered.
- Save a state change only after the send succeeds. When sender is None (no webhook set), still record first-seen states but never mark a table alerted, so the first real webhook still gets the alert.
- Add FakeLastLoadedReader and FakeAlertedStateStore to fakes.py. Test alert, silence, recovery, restart, failed send then retry, no webhook, removed tables, and that the alert payload fields hold no secret value.
- Create infrastructure/freshness_state_store.py with WarehouseFreshnessStore, opened like WarehouseDeployStateStore (warehouse_client on DEFAULT_LAYOUT.adops, errors turned into WarehouseUnreachable).
- Implement last_loaded(): SELECT max(finished_at) per table from the load-history table (use the table-name constant from load_history_store.py), for outcome Loaded and Sync Steps only. Return an empty mapping when the table does not exist yet.
- Implement load(), save() and forget() over `_adops_freshness_state` (pipeline, table, first_seen_at, alerted_at), with primary key (pipeline, table). Create the table lazily with CREATE TABLE IF NOT EXISTS on the first save, and treat a missing table as no state on load.
- Take no lock in the store. The caller (the Server checker) holds the try-once lock on DuckDB. Keep each call short, open and close the connection inside it, and never leave a DuckDB handle open.
- Add unit tests on DuckDB and Postgres: a Warehouse with no tables, last Loaded ignoring failed records and non-Sync records, the save/load round trip, forget, and unreachable errors.

**Files / areas**

- `src/adops/domain/freshness.py`
- `tests/unit/domain/test_freshness.py`
- `src/adops/application/freshness_check.py`
- `src/adops/application/alerts.py`
- `src/adops/application/ports.py`
- `tests/unit/application/fakes.py`
- `tests/unit/application/test_freshness_check.py`
- `tests/unit/application/test_alerts.py`
- `src/adops/infrastructure/freshness_state_store.py`
- `tests/unit/infrastructure/test_freshness_state_store.py`

**How to verify**

- **Pure Stale Alert / Recovery Notice rule** — `uv run pytest tests/unit/domain/test_freshness.py -v` lists cases: new table not alerting at once, alert then silence, recovery after Load, repeat stale after recovery, boundary at exactly the limit, Load-then-stale-again recovers
- **check_freshness saves state only after a successful send** — `uv run pytest tests/unit/application/test_freshness_check.py -v` shows a failed send followed by a second check that sends again
- **New alert types distinct and secret-free** — `uv run pytest tests/unit/application/test_alerts.py -k 'table_stale or recovered' -v` passes
- **WarehouseFreshnessStore reads and state round trip** — `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit/infrastructure/test_freshness_state_store.py -v` runs Postgres and DuckDB cases
- **Domain, application and infrastructure kept apart** — `grep -n '^from\|^import' src/adops/domain/freshness.py` shows only stdlib modules (datetime, dataclasses, enum)

**Done when** — tests/unit/domain/test_freshness.py, tests/unit/application/test_freshness_check.py and tests/unit/infrastructure/test_freshness_state_store.py pass, showing check_freshness sends exactly one TableStaleAlert and one TableRecoveredNotice per table across restarts, failed sends and Load-then-stale-again, on DuckDB and Postgres Warehouses that may have no tables yet, and every check under *How to verify* passes its bar.

**Depends on** — Add Stale Limit key to Sync tables, Add Load Records to stage and prod runs

**Guards**

- g2: every branch of the rule, use case and store is covered by unit tests; Postgres store cases run with ADOPS_TEST_POSTGRES_DSN
- g5: no pragma: no cover is added
- g6: domain/freshness.py imports only stdlib and takes `now` as an argument; application/freshness_check.py imports only stdlib, domain and ports and reads time from the injected Clock; SQL and dlt stay in infrastructure/freshness_state_store.py

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| judge-freshness-rule | judge_freshness returns SEND_STALE_ALERT once when stale with no alert outstanding, NOTHING while alerted, SEND_RECOVERY_NOTICE when last_loaded is later than alerted_at even if stale again, and uses first_seen_at as the clock start for never-Loaded tables, with 'stale' meaning strictly more than the limit. 10 = table-driven tests cover each branch plus the exact boundary (now - start == limit gives NOTHING, +1s gives alert) and Load-then-stale-again; 8 = all branches and the boundary tested; minScore requires the recovery-while-stale-again case. | `uv run pytest tests/unit/domain/test_freshness.py -v` lists cases: new table not alerting at once, alert then silence, recovery after Load, repeat stale after recovery, boundary at exactly the limit, Load-then-stale-again recovers<br>judge_freshness takes now as an argument; `grep -n 'datetime.now\\|utcnow' src/adops/domain/freshness.py` returns nothing<br>after_sent and first_seen are pure functions returning new frozen AlertedState values (dataclass frozen=True) | Recovery is decided by 'not stale now' instead of last_loaded > alerted_at, so a table that Loaded then went stale again between checks never gets its Recovery Notice and is silenced forever<br>A never-Loaded table alerts on the very first check because the clock starts at epoch instead of first_seen_at<br>'>=' is used at the boundary so a table exactly at its limit alerts<br>AlertedState is mutated in place, so a failed send still marks the table alerted | 8 |
| use-case-send-then-save | check_freshness applies the rule to every Sync table with a stale_limit, sends via AlertSender, saves a state change only after the send succeeds, records first-seen states but never marks alerted when sender is None, forgets states for tables without a Stale Limit, and returns problem lines instead of raising. 10 = tests cover alert, silence, recovery, restart from stored state, failed send then retry, no webhook then webhook added, removed and renamed tables, and Pipelines without a Schedule ignored; 8 = all but the renamed-table and no-schedule cases; minScore requires failed-send retry and no-webhook behavior. | `uv run pytest tests/unit/application/test_freshness_check.py -v` shows a failed send followed by a second check that sends again<br>With sender=None, FakeAlertedStateStore holds first-seen states with alerted_at None; a later call with a sender sends the Stale Alert<br>After a table loses stale_after, a check calls forget() for it and sends nothing for it<br>Two consecutive checks on a stale table send exactly one TableStaleAlert (count asserted on the fake sender)<br>Time is read only from the injected clock; `grep -n 'datetime.now' src/adops/application/freshness_check.py` returns nothing | State is saved before sending, so a webhook outage silently swallows the alert forever<br>With no webhook configured the table is marked alerted, so configuring the webhook later never produces the alert<br>Stored states for deleted tables are never forgotten, so the table hangs unrecovered and its state row grows forever<br>An exception from the sender escapes check_freshness and stops checks for the remaining Pipelines | 8 |
| alert-types-no-secrets | TableStaleAlert and TableRecoveredNotice are frozen dataclasses in the Alert union carrying pipeline, table, environment, last_loaded ISO text or None, stale_limit text and a fixed message, with no DSN/URL/secret, sent via notify helpers that reuse _notify. 10 = tests assert the exact field set, that serialised payload contains no configured secret value, and that the names never collide with StaleRunAlert; 8 = field set and no-secret asserted; minScore requires helpers to return a problem line rather than raise. | `uv run pytest tests/unit/application/test_alerts.py -k 'table_stale or recovered' -v` passes<br>`python -c "import dataclasses, adops.application.alerts as a; print([f.name for f in dataclasses.fields(a.TableStaleAlert)])"` prints only pipeline, table, environment, last_loaded, stale_limit, message and no dsn/url fields<br>notify_table_stale with a sender that raises returns a problem line string and does not raise | The new alert reuses StaleRunAlert with a different message, so the webhook renders it as a crashed-run alert<br>last_loaded is a datetime object, making the payload non-JSON-serialisable in the webhook sender<br>The Environment's Warehouse DSN is included 'for context' in the alert | 7 |
| freshness-store-sql | last_loaded returns max(finished_at) per table counting only Loaded Sync records, returns empty when _adops_load_history does not exist; load/save/forget round trip over _adops_freshness_state keyed by (pipeline, table) with lazy creation; no lock held and no DuckDB handle left open. 10 = DuckDB and Postgres tests include failed and Transform records being ignored, saving the same key twice upserting, and opening the DuckDB file from another connection right after each call succeeding; 8 = both engines with empty Warehouse, filtering, round trip and forget; minScore requires both engines and the missing-table cases. | `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit/infrastructure/test_freshness_state_store.py -v` runs Postgres and DuckDB cases<br>A test inserts FAILED and Transform records later than a Loaded record and asserts last_loaded returns the Loaded finished_at<br>save() called twice for the same (pipeline, table) leaves one row (`SELECT count(*)` = 1)<br>load() and last_loaded() on a fresh Warehouse with no adops tables return empty mappings without raising<br>The store imports the load-history table-name constant from load_history_store.py instead of repeating the string | save() uses plain INSERT, so the second Stale Alert state raises a primary key violation<br>last_loaded counts FAILED records, so a failing pipeline looks fresh and never alerts<br>Missing _adops_load_history raises WarehouseUnreachable instead of returning empty, so a new Server reports errors every tick<br>A DuckDB connection is cached on the instance, blocking the next scheduled run | 7 |
| layer-split-freshness | domain/freshness.py imports only stdlib; application/freshness_check.py imports only stdlib, adops.domain and adops.application ports; SQL and warehouse_client live only in infrastructure/freshness_state_store.py. 10 = an import listing of each new file shows exactly these and the use case receives reader, store, sender and clock as parameters only; 8 = no forbidden imports; below minScore if application touches infrastructure or the domain reads the clock. | `grep -n '^from\\|^import' src/adops/domain/freshness.py` shows only stdlib modules (datetime, dataclasses, enum)<br>`grep -n '^from\\|^import' src/adops/application/freshness_check.py` shows only stdlib, adops.domain.* and adops.application.*<br>`grep -rn 'SELECT\\|warehouse_client' src/adops/application src/adops/domain` finds nothing new | check_freshness constructs WarehouseFreshnessStore itself instead of receiving the port<br>domain/freshness.py imports the Pipeline pydantic model and reads stale_after text instead of taking a timedelta<br>LastLoadedReader is typed against the concrete store class from infrastructure | 8 |

Healer hint: The usual bug is recovery decided by 'fresh now' instead of 'last_loaded > alerted_at', which loses the Recovery Notice for a Load-then-stale-again table; compare last_loaded with alerted_at first in judge_freshness.

</details>

### Phase 4 — Connect Freshness Checker to the Server

Technical ID: `freshness-checker-on-server` · Freshness Monitoring · interface · medium

**Goal** — The stage and prod Server's Dagster Definitions include a RUNNING freshness sensor. On each tick it runs check_freshness for the Server's Environment and sends Stale Alerts and Recovery Notices to the configured webhook with their own text. On DuckDB it skips the tick when a run holds the Warehouse lock.

**Why** — This is the entry point that makes the Freshness Checker real. dagster-daemon already runs Schedules, and a Dagster sensor (a function the daemon calls on a fixed interval) catches every cause of a stale table, including a paused Schedule. The Server entry point (server.py) is where the project, the Environment and the webhook are known, so the checker callable is built there, the same way the run-failure alert is. The webhook payload today formats every non-failure alert as stale-run text, so it needs explicit branches for the new types.

**Changes**

- In dagster_server.py, give build_server_definitions an optional `check_freshness: Callable[[], str | None]` and `freshness_interval_seconds`. When check_freshness is given, add a sensor with minimum_interval_seconds set to the interval and default_status=DefaultSensorStatus.RUNNING. The sensor calls the callable and returns a SkipReason carrying the returned text. It never raises out of the sensor. Check that a sensor with no job target loads in dagster 1.13.30, and target a no-op job only if it does not.
- In webhook_alerts.py payload(), match on each Alert type with an assert_never fallback. Write distinct Stale Alert and Recovery Notice text (Pipeline, table, Environment, last Loaded time and Stale Limit), kept apart from the stale-run text.
- In server.py load_definitions (stage and prod only), build the checker callable. It loads the Pipelines that have a Schedule, builds WarehouseFreshnessStore and, per tick, a WebhookAlertSender from the webhook env var (None when unset), then calls check_freshness with SystemClock.
- On a DuckDB Warehouse, wrap each tick in warehouse_lock(..., timeout=0). On WarehouseLocked return 'skipped: a run holds the Warehouse lock'. Open DuckDB only while the lock is held, and close it before the lock is released. On Postgres, take no lock.
- Read the interval from ADOPS_FRESHNESS_CHECK_SECONDS (default 60) in server.py. It sits outside environments[env], so the Settings Marker does not change.
- Turn any unexpected error into a problem line that names only the error type, so a broken Warehouse or webhook never crashes the daemon or leaks a secret.
- Add unit tests: the sensor in the Definitions with a RUNNING status and the right interval, build_sensor_context ticks for the sent, skipped and error paths, the lock-held skip on DuckDB using a real held lock, no lock on Postgres, the interval env var, and payload branches for both new types with no secret in the body.

**Files / areas**

- `src/adops/infrastructure/dagster_server.py`
- `src/adops/infrastructure/webhook_alerts.py`
- `src/adops/interface/server.py`
- `tests/unit/infrastructure/test_dagster_server.py`
- `tests/unit/infrastructure/test_webhook_alerts.py`
- `tests/unit/interface/test_server.py`

**How to verify**

- **RUNNING freshness sensor in stage/prod Definitions** — `uv run pytest tests/unit/infrastructure/test_dagster_server.py -k freshness -v` asserts `defs.get_sensor_def(...).default_status == DefaultSensorStatus.RUNNING` and minimum_interval_seconds
- **Ticks return SkipReason and never crash the daemon** — Tests use `dagster.build_sensor_context()` and assert the returned object is a SkipReason with the expected skip_message
- **DuckDB lock-held skip and no lock on Postgres** — `uv run pytest tests/unit/interface/test_server.py -k lock -v` includes a test that acquires the real warehouse_lock and then ticks, getting 'skipped: a run holds the Warehouse lock'
- **Distinct webhook text per alert type** — `uv run pytest tests/unit/infrastructure/test_webhook_alerts.py -v` has cases for TableStaleAlert and TableRecoveredNotice asserting Pipeline, table, Environment and Stale Limit in the text
- **Framework code only in infrastructure and interface** — `git diff --stat main -- src/adops/application src/adops/domain` is empty for this phase

**Done when** — tests/unit/infrastructure/test_dagster_server.py, test_webhook_alerts.py and tests/unit/interface/test_server.py pass, showing the stage and prod Server Definitions contain a RUNNING freshness sensor that sends the new alerts and skips a tick when the DuckDB lock is held, and every check under *How to verify* passes its bar.

**Depends on** — Add freshness check with stored Alerted State

**Guards**

- g2: the sensor, lock-skip, no-webhook and error branches are covered by unit tests with fakes and build_sensor_context
- g5: no pragma: no cover is added
- g6: dagster, os.environ and the lock stay in infrastructure and interface. The application use case is called through a plain callable

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| sensor-in-definitions | build_server_definitions adds a sensor with default_status RUNNING and minimum_interval_seconds from ADOPS_FRESHNESS_CHECK_SECONDS (default 60) only when a check_freshness callable is given, and load_definitions passes it for stage and prod only. 10 = tests assert sensor presence, status, interval for default and env override, absence when no callable, and that the Definitions load in dagster 1.13.30 via Definitions validation; 8 = presence, status and interval asserted; minScore requires that the sensor actually loads without a job target error. | `uv run pytest tests/unit/infrastructure/test_dagster_server.py -k freshness -v` asserts `defs.get_sensor_def(...).default_status == DefaultSensorStatus.RUNNING` and minimum_interval_seconds<br>`uv run pytest tests/unit/interface/test_server.py -k freshness -v` covers ADOPS_FRESHNESS_CHECK_SECONDS unset (60) and set (e.g. 10)<br>A test validates the full Definitions (e.g. Definitions.validate_loadable or loading the repository) without error<br>Settings Marker for environments is unchanged: `git diff main -- src/adops/interface/server.py` shows the env var read outside environments[env]<br>A unit test asserts settings_marker(...) returns the same value with and without ADOPS_FRESHNESS_CHECK_SECONDS set | The sensor defaults to STOPPED, so nothing runs until a user flips it in the UI<br>A sensor with no job target fails to load in dagster 1.13.30 and the whole Server Definitions break<br>The interval is read inside the settings block, changing the Settings Marker and forcing a re-setup | 8 |
| tick-never-raises | Each tick calls the checker and returns a SkipReason with the returned text; any unexpected exception becomes a problem line naming only the error type. 10 = build_sensor_context tests cover sent, nothing-to-do, skipped-for-lock and raising-checker paths, and assert the error message text (e.g. a DSN) is absent from the SkipReason; 8 = sent, skipped and error paths tested with type-only text; below minScore if any exception can escape the sensor. | Tests use `dagster.build_sensor_context()` and assert the returned object is a SkipReason with the expected skip_message<br>A checker that raises RuntimeError('postgresql://user:pw@host') yields a message containing 'RuntimeError' and not 'pw'<br>No `raise` path exists in the sensor body (`grep -n raise` on the sensor function shows none outside tests) | The sensor returns None when there is nothing to report, losing the tick log text<br>str(exc) is placed in the SkipReason, leaking a DSN into the Dagster UI<br>The webhook sender is built once at import time, so a webhook env var added later is never picked up | 8 |
| duckdb-lock-skip | On DuckDB each tick takes warehouse_lock(timeout=0), returns 'skipped: a run holds the Warehouse lock' on WarehouseLocked, opens DuckDB only while locked and closes before release; on Postgres no lock is taken. 10 = a test holds a real lock in another process or thread and asserts the skip text and that no store call happened, plus a Postgres test asserting warehouse_lock is never entered; 8 = real held lock test plus Postgres no-lock test; minScore requires the real-lock skip test. | `uv run pytest tests/unit/interface/test_server.py -k lock -v` includes a test that acquires the real warehouse_lock and then ticks, getting 'skipped: a run holds the Warehouse lock'<br>A Postgres-configured test asserts warehouse_lock is not called (spy or monkeypatch)<br>After a DuckDB tick, a fresh duckdb.connect on the same file succeeds (no lingering handle) | warehouse_lock is called with the default blocking timeout, so the sensor hangs for a whole scheduled run and the daemon misses ticks<br>The store is constructed outside the lock and opens DuckDB eagerly, conflicting with a running load<br>Postgres also takes the file lock, which fails because no Warehouse file path exists | 7 |
| webhook-payload-branches | webhook_alerts.payload matches each Alert type explicitly with an assert_never fallback, giving Stale Alert and Recovery Notice their own text with Pipeline, table, Environment, last Loaded time and Stale Limit, and no secret. 10 = tests assert exact payload bodies for both new types including last_loaded None ('never'), and that the stale-run payload is byte-identical to before; 8 = both new bodies asserted and stale-run text unchanged; minScore requires the new types not rendered as stale-run text. | `uv run pytest tests/unit/infrastructure/test_webhook_alerts.py -v` has cases for TableStaleAlert and TableRecoveredNotice asserting Pipeline, table, Environment and Stale Limit in the text<br>`grep -n 'assert_never' src/adops/infrastructure/webhook_alerts.py` shows the fallback<br>The existing stale-run and run-failure payload tests pass unmodified (`git diff main -- tests/unit/infrastructure/test_webhook_alerts.py` only adds lines) | An else branch still formats every non-failure alert as stale-run text, so a Stale Alert says 'a run was left running'<br>last_loaded None is rendered as 'None' instead of a readable 'never Loaded'<br>The webhook URL is echoed into the body | 7 |
| interface-infra-boundary | dagster, os.environ and the lock stay in infrastructure/dagster_server.py, infrastructure/webhook_alerts.py and interface/server.py; build_server_definitions receives a plain Callable[[], str \| None] and knows nothing about Warehouses or check_freshness internals. 10 = dagster_server.py imports nothing from adops.application.freshness_check and no application file changed; 8 = no framework leaks into application or domain; below minScore if application code gains dagster or os.environ. | `git diff --stat main -- src/adops/application src/adops/domain` is empty for this phase<br>`grep -n 'freshness_check\\|WarehouseFreshnessStore' src/adops/infrastructure/dagster_server.py` returns nothing<br>`grep -rn 'os.environ' src/adops/interface/server.py` shows the ADOPS_FRESHNESS_CHECK_SECONDS read there and nowhere in application | check_freshness is edited to read ADOPS_FRESHNESS_CHECK_SECONDS from os.environ<br>dagster_server.py imports and builds WarehouseFreshnessStore, coupling the Dagster adapter to the Warehouse<br>The sensor is added unconditionally, so dev Servers also run freshness checks | 8 |

Healer hint: If the Server fails to load, the target-less sensor is rejected by dagster 1.13.30; target a no-op job, and if alerts never arrive check the sensor's default_status is RUNNING.

</details>

### Phase 5 — Test freshness alerts end to end, add docs

Technical ID: `freshness-alert-e2e-and-docs` · Freshness Monitoring · cross-cutting · medium

**Goal** — One Postgres-only Server e2e case proves the whole feature on a real Server. After a first Loaded run with a 2-minute stale_after, the Schedule is paused and the test webhook receiver gets a Stale Alert. After the Schedule is unpaused and a run Loads, it gets a Recovery Notice. The user docs describe stale_after and the new alerts.

**Why** — Only a real Server shows the daemon-run sensor, the Load Records written by scheduled runs, and the pause/unpause path working together. One Postgres-only case keeps the e2e job inside its 20-minute limit. The docs keep the new Stale Limit apart from the existing `freshness` declared Check and from the stale-run alert, which users could confuse with it.

**Changes**

- Before adding the case, record how long the current e2e job takes on CI (last green runs via gh run list/view) in the phase notes; add the case only if about 4-5 more minutes fit under 20 minutes, otherwise shorten its waits (checker interval, poll deadlines) until it fits.
- In tests/e2e/test_server.py, add a test marked @pytest.mark.parametrize('demo', ['postgres'], indirect=True). Reuse the server and alert_receiver fixtures, write `stale_after: 2m` on the demo shop_sync table next to the existing add_schedule call, and set ADOPS_FRESHNESS_CHECK_SECONDS=10 with set_env.
- Make the case deterministic against the every-minute Schedule: use `stale_after: 2m` (not 1m) so the normal ~60 s gap between scheduled loads can never pass the limit, pause the Schedule right after the first Loaded run is seen, and assert no Stale Alert body exists before pausing.
- Wait for one Loaded scheduled run. Pause shop_sync_schedule with `compose exec -T dagster_daemon dagster schedule stop ...` (or the GraphQL stopRunningSchedule mutation). Poll the receiver for a body of the Stale Alert type, filtering out failure alerts. Then start the Schedule again and poll for the Recovery Notice. Print 'took Ns' like the other cases, and keep the deadlines bounded (about 5 minutes in total).
- GLOSSARY.md: add Stale Limit, Loaded, Load Record, Freshness Checker, Stale Alert, Recovery Notice and Alerted State, and say how they differ from the `freshness` Check and the stale-run alert.
- ADR-0014: add a dated (2026-11-29) clarification. The Server also runs a Freshness Checker sensor, stale_after needs a Schedule, and pausing the sensor carries across stage and prod because they share one Dagster database.
- Playbook run-stage-and-prod-on-a-mac.md: add a section on setting stale_after, what each alert looks like, ADOPS_FRESHNESS_CHECK_SECONDS, the DuckDB late-alert note (up to one run attempt), that a deploy which reruns nothing does not reset freshness, and that a Server that is down sends no alerts.
- README.md: word the feature list so stale_after (Server-side Stale Limit) and the `freshness` Check (checked inside a run) read as two different things.
- The docs part is done when written, independent of e2e timing tuning; the phase is done when both are.

**Files / areas**

- `tests/e2e/test_server.py`
- `GLOSSARY.md`
- `docs/adr/0014-schedules-run-on-a-pull-based-server.md`
- `docs/playbooks/run-stage-and-prod-on-a-mac.md`
- `README.md`

**How to verify**

- **Real Server sends Stale Alert then Recovery Notice** — `uv run pytest tests/e2e -m e2e -k 'stale or freshness' -v` passes locally with Docker
- **Bounded waits inside the 20-minute e2e job** — `grep -n 'took' tests/e2e/test_server.py` shows the new case prints its duration
- **Docs keep Stale Limit apart from the freshness Check and stale-run alert** — `for t in 'Stale Limit' 'Loaded' 'Load Record' 'Freshness Checker' 'Stale Alert' 'Recovery Notice' 'Alerted State'; do grep -c "$t" GLOSSARY.md; done` prints non-zero for each
- **Playbook and ADR match the shipped behavior** — `grep -n 'ADOPS_FRESHNESS_CHECK_SECONDS' docs/playbooks/run-stage-and-prod-on-a-mac.md src/adops/interface/server.py` shows the same name and default
- **Test and docs files only, no tag** — `git diff --stat <phase base commit>..HEAD -- src/` is empty for this phase

**Done when** — The new Postgres-only e2e case in tests/e2e/test_server.py receives one Stale Alert after the Schedule is paused and one Recovery Notice after it is unpaused, and the full e2e job still finishes within 20 minutes; GLOSSARY.md, the dated ADR-0014 clarification, the playbook section and README describe stale_after, the Stale Alert and the Recovery Notice, and every check under *How to verify* passes its bar.

**Depends on** — Connect Freshness Checker to the Server

**Guards**

- g4: the case is limited to Postgres through indirect parametrize and uses a 10-second checker interval, so the e2e job stays within its 20-minute limit
- g10: no tag is created or pushed
- g1: the test code passes ruff with line length 100

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| e2e-stale-then-recovery | A Postgres-only e2e case with stale_after: 2m and ADOPS_FRESHNESS_CHECK_SECONDS=10 waits for a Loaded scheduled run, pauses the Schedule, receives a Stale Alert body, unpauses, and receives a Recovery Notice, filtering out failure alerts. 10 = it also asserts exactly one Stale Alert arrived before recovery (no repeat while paused) and the bodies name shop_sync's table and the Environment; 8 = both alert types are received in order with type-filtered polling; minScore requires both alerts from the real daemon. | `uv run pytest tests/e2e -m e2e -k 'stale or freshness' -v` passes locally with Docker<br>`grep -n "parametrize('demo', \['postgres'\], indirect=True)\\|parametrize(\"demo\", \[\"postgres\"\], indirect=True)" tests/e2e/test_server.py` matches the new test<br>The test polls the alert_receiver for a body containing the Stale Alert text before unpausing, and for the Recovery Notice text after<br>The test asserts the Stale Alert count is 1 at the moment the Recovery Notice is seen | The test unpauses before the Stale Alert is seen and only checks for 'any alert', so a run-failure alert satisfies it<br>stale_after is written on a table name that does not exist in the demo shop_sync, so validation refuses it and no Server starts<br>The Schedule is paused with a command against the wrong container, so it keeps running and no Stale Alert ever arrives<br>Recovery is polled before a new scheduled run Loaded, timing out intermittently | 8 |
| e2e-time-budget | The case prints 'took Ns', every poll has a finite deadline totalling about 5 minutes, and the CI e2e job still finishes under 20 minutes. 10 = measured local runtime is printed and well under the budget (<= 4 minutes) and the last CI e2e job duration is under 20 minutes; 8 = bounded deadlines and 'took Ns' printed, CI green; below minScore if any loop can wait unbounded. | `grep -n 'took' tests/e2e/test_server.py` shows the new case prints its duration<br>Every while/poll loop in the new case has an explicit deadline (`grep -n 'deadline\\|timeout' ` near the test)<br>`gh run list --workflow ci.yml --limit 3` then `gh run view <id>` shows the e2e job under 20 minutes after this change | A `while True` poll with no deadline hangs the CI job until its hard timeout<br>The test runs for both DuckDB and Postgres because indirect parametrize was missed, doubling time<br>Sleep-based waits of fixed minutes are used instead of polling, adding needless minutes | 7 |
| docs-disambiguate-terms | GLOSSARY.md defines Stale Limit, Loaded, Load Record, Freshness Checker, Stale Alert, Recovery Notice and Alerted State and contrasts them with the `freshness` Check and the stale-run alert; README feature list reads them as two different things. 10 = each glossary term has a one-line definition and an explicit 'not to be confused with' line, and README links to the playbook section; 8 = all seven terms defined and both contrasts stated; minScore requires the freshness Check contrast. | `for t in 'Stale Limit' 'Loaded' 'Load Record' 'Freshness Checker' 'Stale Alert' 'Recovery Notice' 'Alerted State'; do grep -c "$t" GLOSSARY.md; done` prints non-zero for each<br>`grep -n 'stale_after' README.md` and `grep -n 'freshness' README.md` show both features described separately<br>GLOSSARY.md text mentions the stale-run alert as a different thing near Stale Alert | README says 'freshness alerts' without saying the `freshness` Check is a different in-run Check, so users set the wrong key<br>Glossary adds 'Stale Alert' but omits Alerted State and Load Record<br>Docs describe stale_after as working without a Schedule | 7 |
| operator-docs-accuracy | The playbook section and the dated ADR-0014 clarification state the real behavior: stale_after needs a Schedule, ADOPS_FRESHNESS_CHECK_SECONDS default 60, DuckDB alerts can be late by up to one run attempt, a deploy rerunning nothing does not reset freshness, a down Server sends no alerts, and sensor pause is shared across stage and prod. 10 = every stated value matches the code (env var name, default, exact refusal message) and the alert text examples are copied from webhook_alerts.py; 8 = all six points present and consistent with code; minScore requires the env var and Schedule requirement to be correct. | `grep -n 'ADOPS_FRESHNESS_CHECK_SECONDS' docs/playbooks/run-stage-and-prod-on-a-mac.md src/adops/interface/server.py` shows the same name and default<br>`grep -n '2026-11-29' docs/adr/0014-schedules-run-on-a-pull-based-server.md` finds the clarification<br>`grep -n 'stale_after needs a Schedule on this Pipeline' docs/playbooks/run-stage-and-prod-on-a-mac.md` or GLOSSARY.md matches the code message<br>Playbook mentions the shared Dagster database for stage and prod in the pause note | Playbook documents ADOPS_FRESHNESS_INTERVAL while the code reads ADOPS_FRESHNESS_CHECK_SECONDS<br>Docs claim a deploy resets freshness, which it does not when it reruns nothing<br>ADR text is rewritten rather than given a dated clarification, losing the original decision | 7 |
| phase-file-scope | This cross-cutting phase changes only tests/e2e/test_server.py and the listed docs, with no change under src/ and no tag created. 10 = `git diff --stat` lists only the five named files and no v* tag exists beyond 0.3.3; 8 = no src changes and no tag; below minScore if production code is edited to make the e2e pass without a matching unit test. | `git diff --stat <phase base commit>..HEAD -- src/` is empty for this phase<br>`git diff --stat <phase base commit>..HEAD` lists only tests/e2e/test_server.py, GLOSSARY.md, docs/adr/0014-*.md, docs/playbooks/run-stage-and-prod-on-a-mac.md, README.md<br>`git tag --list 'v*' --contains HEAD` prints nothing | A src fix needed by the e2e is slipped in here without unit tests, breaking 100% coverage<br>A release tag is pushed to ship the feature, publishing to PyPI | 8 |

Healer hint: If no Stale Alert arrives, the Schedule pause likely hit the wrong container or name; run `dagster schedule stop shop_sync_schedule` inside the dagster_daemon service and filter receiver bodies by the Stale Alert text.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| run path: shared entry | interface/run_command.py:492 run_in_environment is the one path for both Server runs (interface/server.py:81, InOrderOrchestrator) and `adops run --all --changed --env stage\|prod` deploy runs (run_command.py:428, DagsterOrchestrator). It calls application run_pipeline (run_pipeline.py:561) inside _holding_lock (run_command.py:665). Branch runs use _run_branch_locked, a separate path. | src/adops/interface/run_command.py | Write Load Records from run_pipeline (application) behind a new LoadHistory port, built in run_in_environment's run() closure while the Warehouse lock is held. Branch runs get nothing because they never pass the store. |
| run path: precedent wrapper | run_pipeline.py:206-238 FingerprintSavingStep wraps every StepTask when saves_stage_fingerprint(env) (stage/prod only, branch_environment.py:50). _saving_fingerprints (run_pipeline.py:695) applies it. Both orchestrators call the wrapped task through run_step (run_pipeline.py:522). | src/adops/application/run_pipeline.py | Copy this pattern: add a timing wrapper (Clock.now() before and after) that puts start/finish into a sink, then write the Load Records once execute() returns, using the final StepReport statuses. Gate it on saves_stage_fingerprint/FINGERPRINT_ENVIRONMENTS. |
| run path: final status changes after the Step | Status can change after a Step's task returns. FingerprintSavingStep.save failure turns it into SyncFailedError (run_pipeline.py:224-238). _saving_seen_records (run_pipeline.py:618) can rewrite the last StepReport to FAILED. run_step turns exceptions into CHECK_FAILED/FAILED reports. | src/adops/application/run_pipeline.py | Take each Load Record's outcome from the final RunResult.steps, not from inside a wrapper. A Sync Step counts as Loaded only when its final StepReport.status is PASSED. |
| run path: run id | No run id exists in RunPlan, RunResult or StepReport (ports.py:268-288). The Server op has context.run_id (dagster_server.py:121), but the `run` callable is Callable[[str], RunResult]. DagsterOrchestrator.execute discards execute_in_process's run_id (dagster_orchestrator.py:72). Dagster RetryRequested reuses one run_id for all attempts. | src/adops/infrastructure/dagster_server.py | Mint a uuid4 per run_pipeline call (stdlib, allowed in application). Optionally also store the Dagster run id and attempt number. Do not key the history on the Dagster run_id alone: retries would collide. |
| run path: timing | Step start/finish times are not measured anywhere. Clock.now() is used only for declared Checks in PlannedStep (run_pipeline.py:271) and for Run Log naming. The Clock port is at ports.py:208 and SystemClock at infrastructure/clock.py:4. The FixedClock test fake is at tests/unit/application/fakes.py:263. | src/adops/application/ports.py | Add Step timing through the injected Clock. FixedClock returns one fixed time, so tests need a ticking fake clock to check durations. |
| run path: rows_loaded | StepReport.rows_loaded is a per-table Mapping[str,int]. Only Sync Steps fill it (PASSED: run_pipeline.py:281, CHECK_FAILED: CheckFailedError). Transform and Reverse Sync return {} (run_pipeline.py:418,463). Reverse Sync counts are in preview (inserts/updates/deletes). EmptySourceTableError gives {}. | src/adops/application/ports.py | Write the Load Record per table for Sync Steps (one row per Step+table), with table NULL and rows_loaded NULL for other Step kinds. Decide whether a Reverse Sync's preview counts are recorded for MAP #22. |
| run path: runs that never start | A Warehouse lock timeout (WarehouseLocked) or an unreachable lock returns a synthetic first-Step FAILED result before run_pipeline runs (run_command.py:665-701). Unchanged/deferred Steps get UNCHANGED/DEFERRED reports without running. server._runner builds a synthetic failed result on RUN_ERRORS (server.py:80-88). | src/adops/interface/run_command.py | These cases write no Load Record. That is correct for freshness: UNCHANGED Steps did not Load. Document that a deploy which reruns nothing does not reset freshness. |
| stores: connection pattern | WarehouseFingerprintStore (step_fingerprint_store.py:22-121) and WarehouseDeployStateStore (deploy_state_store.py:22-122) open warehouse_client(dlt.pipeline(pipelines_dir=local_state_dir(project, env), destination=warehouse_destination(kind, wh, project), dataset_name=DEFAULT_LAYOUT.adops)). They create the schema and the table lazily (has_dataset/create_dataset, CREATE TABLE IF NOT EXISTS) and turn any error into WarehouseUnreachable. Both work on Postgres and DuckDB. | src/adops/infrastructure/deploy_state_store.py | Copy this pattern for _adops_load_history and a _adops_freshness_state table. Readers must treat a missing table as empty (_table_exists check), so an old Warehouse keeps working. |
| stores: lock | None of the stores take the Warehouse lock themselves. Callers do: run_in_environment holds it for the whole run, and save_settings_marker wraps the call in build_warehouse_lock (run_command.py:339). | src/adops/infrastructure/step_fingerprint_store.py | Writes during a run are already covered by the run's lock. The Freshness Checker must take the lock itself around its reads and its alert-state writes on DuckDB. |
| stores: read-only precedent | WarehouseSnapshotStore read_only mode (schema_snapshot_store.py:127-140,177-186) uses a TemporaryDirectory for dlt state and DuckDbCredentials(read_only=True). It treats a missing DuckDB file or table as nothing saved, and creates nothing. | src/adops/infrastructure/schema_snapshot_store.py | The checker's history reads can copy this pattern so they never touch the run's dlt local state dir. Alert-state writes still need a writable client. |
| DuckDB lock: try-once | There is no separate non-blocking API. warehouse_lock(wh, project, env, timeout=0) tries flock once (wait_until returns False immediately) and raises WarehouseLocked (warehouse_lock.py:44-55). With timeout 0, settle also checks the DuckDB file once. timeout=0 works the same on the Postgres advisory lock. | src/adops/infrastructure/warehouse_lock.py | The sensor can call warehouse_lock(..., timeout=0) and treat WarehouseLocked as 'skip this tick'. No new lock code is needed, but a unit test must cover the timeout=0 path. |
| DuckDB lock: concurrent open | DuckDB lets only one process open the file. Opening it, even read_only, while another process has it open fails with 'Could not set lock on file' (warehouse_lock.py:155-163). A run that gets the flock waits up to 10 s (DUCKDB_CLOSE_GRACE_SECONDS) for the file to be free. | src/adops/infrastructure/warehouse_lock.py | The checker must open DuckDB only while it holds the flock, and close it within well under 10 s. Otherwise the run that gets the lock next fails to open the Warehouse. |
| conflict: lock held during retry waits | The analysis assumes a run holds the DuckDB lock through its 3x300 s retry waits. In fact _holding_lock exits when run_in_environment returns, before RetryRequested is raised (dagster_server.py:128-129). So the lock is free between attempts. | src/adops/infrastructure/dagster_server.py | A Stale Alert can be late by at most one attempt's length, not by the whole retry sequence. Fix the risk wording. |
| fingerprint: stale_after changes it | canonical_step_json = json.dumps(step.model_dump(mode='json'), sort_keys=True) (branch_environment.py:110-111). It is the only model_dump of a Step. Adding a `stale_after: ... = None` field to SyncTable would add "stale_after":null to every Sync Step's JSON. That changes every existing fingerprint and makes every Sync Step Changed on the next deploy. | src/adops/domain/branch_environment.py | Leave stale_after out of the fingerprint: use Field(exclude=True), or pass model_dump(exclude=...) in canonical_step_json. Do not use exclude_none: it drops cursor/skip_checks nulls and changes existing hashes. Add a unit test that pins an existing fingerprint unchanged with and without stale_after. |
| settings marker | settings_marker (deploy_rerun.py:54-64) hashes only environments[env].model_dump plus timezone and alert_webhook_env from adops.yaml. Pipeline YAML is not part of it, so stale_after leaves it alone. | src/adops/domain/deploy_rerun.py | No marker impact. A new adops.yaml key (for example a checker interval) under environments[env] would change the marker and force full reruns. Keep any such key out of it, or accept that on purpose. |
| Dagster wiring | build_server_definitions returns Definitions(jobs, schedules) (dagster_server.py:48-69). Schedules use default_status=RUNNING. server.load_definitions reads ADOPS_ENVIRONMENT (set in .env through env_file), refuses anything but stage/prod (server.py:45-47), and wires _on_failure with the webhook read on each failure (server.py:93-109). | src/adops/infrastructure/dagster_server.py | Add a sensors= parameter (or a freshness callable) to build_server_definitions. Build the checker callable in server.py from project, environment and webhook, as _on_failure is built, and read the webhook URL per tick so it never enters Dagster config. |
| Dagster version | uv.lock pins dagster 1.13.30. Its SensorDefinition has minimum_interval_seconds and default_status (sensor_definition.py:675-679, default STOPPED). DefaultSensorStatus, SensorEvaluationContext and SkipReason are exported from dagster. | uv.lock | Use @sensor or SensorDefinition with minimum_interval_seconds=60 and default_status=DefaultSensorStatus.RUNNING. Have it return SkipReason. Check that a sensor with no job target is accepted in 1.13 (believed yes), or target a no-op. |
| Dagster: sensor state shared across Environments | The playbook says stage and prod on one machine share the Dagster DB, and the Schedule on/off state carries over (run-stage-and-prod-on-a-mac.md:135-141). The sensor's name and cursor would be shared the same way. | docs/playbooks/run-stage-and-prod-on-a-mac.md | This confirms the analysis: keep Alerted State in the Environment's Warehouse, not in the sensor cursor. Docs must say that pausing the sensor carries over too. |
| stale-run alert path | recover_command.py runs `adops server-recover` before dagster-daemon starts. It sends StaleRunAlert (alerts.py:17-24, STALE_RUN_MESSAGE 'a run left running by a Server crash...') through notify_stale_run and WebhookAlertSender. | src/adops/application/alerts.py | Add new Alert union members (for example TableStaleAlert and RecoveryNotice) to alerts.py, with notify_* helpers that reuse _notify, which returns a problem line instead of raising. |
| conflict: naming collision | 'stale run' / StaleRunAlert / STALE / STALE_RUN_FAILURE already mean a crashed run (alerts.py:17-27, dagster_server.py:43-44). webhook_alerts.payload (webhook_alerts.py:37-45) formats every non-FailureAlert as the stale-run text. | src/adops/infrastructure/webhook_alerts.py | Pick type names that cannot be confused with StaleRunAlert. payload() needs explicit branches (match/assert_never) for the new types. The current else-branch would send wrong text. |
| validate: where the rule fits | validate_project loads each Pipeline through load_pipeline (validate_command.py:65). A RuleViolation from the Pipeline model_validator (pipeline.py:208-218) comes out as '<file>: <path>: <msg>' (format_path, loader.py:43). The Server also calls validate_project at start (server.py:48). | src/adops/domain/pipeline.py | Put 'stale_after needs a Schedule on this Pipeline' in Pipeline's model_validator, at location steps[i].tables[j].stale_after. It then holds for validate, run and the Server. Tests should check the message is contained, because of the path prefix. Parse the stale_after format with a SyncTable field_validator. |
| validate: dev runs | Because load_pipeline is used in every run (run_pipeline.py:578), a model-validator rule also refuses dev runs of such a Pipeline. | src/adops/domain/loader.py | This is fine and consistent. Note in the plan that the rule is enforced everywhere, not only in `adops validate`. |
| e2e: harness | tests/e2e/test_server.py starts a real compose Server on stage with its own Dagster DB (fixture `server`, line 129). It adds a '* * * * *' schedule (line 134). alert_receiver (line 322) is a host ThreadingHTTPServer, reachable because of host networking, that sets ALERT_WEBHOOK_URL. Tests print 'took Ns' (lines 377,534). CI e2e timeout-minutes: 20 (.github/workflows/ci.yml:72). | tests/e2e/test_server.py | Reuse server plus alert_receiver. Filter receiver.bodies by alert type, because failure alerts share the receiver. Print the case duration the same way. |
| e2e: runs twice by default | The demo fixture is params=['postgres','duckdb'] (tests/e2e/conftest.py:38), and server_demo/server build on it. So every Server test runs for both Warehouses. There is no Postgres-only marker. | tests/e2e/conftest.py | Use @pytest.mark.parametrize('demo', ['postgres'], indirect=True) on the new case to keep it Postgres-only and within the 20-minute budget. |
| e2e: pause/unpause | The test already posts GraphQL mutations to the webserver (reload_code_location, test_server.py:454-463, DAGSTER_WEBSERVER_PORT from .env). It also uses `compose exec -T dagster_daemon` (line 466). ADR-0014 allows 'Pause' on the page. | tests/e2e/test_server.py | Pause with GraphQL stopRunningSchedule/startSchedule, or with `compose exec -T dagster_daemon dagster schedule stop shop_sync_schedule -w /project/server/workspace.yaml`. Wait for one Loaded run first, then pause, wait more than 1 m plus the sensor interval, then unpause. |
| e2e: timing | SCHEDULED_RUN_DEADLINE_SECONDS=240 and POLL_SECONDS=5 (test_server.py:35-36). No explicit budget comment exists beyond the CI timeout. Existing Server cases run twice each (pg and duckdb). | tests/e2e/test_server.py | Estimate the new case: about 1 min first load, plus about 2 min to stale alert (1m limit plus 60 s sensor), plus about 1-2 min to recovery, so roughly 5 min. Allow a shorter minimum_interval_seconds for the test through an env/config knob, or the job risks overrunning. |
| docs to update | Server and Schedule alerts are described in docs/playbooks/run-stage-and-prod-on-a-mac.md (Step 3-4, server-recover notes at 142-146), docs/playbooks/promotion.md:393, GLOSSARY.md (Schedule:13, Server:17, Check:109) and ADR-0014 lines 11-12. README.md:31 mentions the freshness Check. | GLOSSARY.md | Add glossary terms (Stale Limit, Load Record, Stale Alert, Recovery Notice), a dated ADR-0014 clarification, a playbook section on stale_after, and README wording that keeps it apart from the freshness Check. Close the horizon-7 blocker (blockers.md:37). |
| guard g6: purity | tests/unit/application/test_application_purity.py:21 enforces that application imports only stdlib, domain and itself. domain has its own purity test. | tests/unit/application/test_application_purity.py | The freshness verdict goes in a new domain module (pure, taking the time as an argument). Ports (LoadHistoryStore, FreshnessStateStore) go in application/ports.py. The dagster sensor and SQL stay in infrastructure. |
| guard g2/g5: coverage | Fakes for every store live in tests/unit/application/fakes.py (FakeFingerprintStore:416, FakeDeployStateStore:445). There are store unit tests per adapter (tests/unit/infrastructure/test_*_store.py) and dagster_server tests that use a DagsterInstance fixture. | tests/unit/application/fakes.py | Add a FakeLoadHistory, a ticking clock, and sensor unit tests built with build_sensor_context, to reach 100% branch coverage without pragma. |
| guard g9: run_command | Run Log text must equal the CLI output through result_lines, and store errors must report only the error type (run_command.py:759; FingerprintSavingStep message pattern). | src/adops/interface/run_command.py | A Load Record write failure must not change the printed result or the Run Log. Swallow it and report only the error type, like the Run Log's suppress(Exception), so a successful run never turns into a failure. |
| needs: Schedule model | present: Pipeline.schedule: Schedule \| None (pipeline.py:206). runs_on_schedule and SCHEDULED_ENVIRONMENTS are in domain/schedule.py:11,45. | src/adops/domain/schedule.py | The validate rule and the 'Server only on stage/prod' rule can reuse these. |
| needs: webhook alert port | present: AlertSender protocol (alerts.py:30) and WebhookAlertSender (webhook_alerts.py:17). It sends Slack-compatible {'text', **asdict(alert)}. | src/adops/infrastructure/webhook_alerts.py | Extend them rather than building a new channel. asdict sends every field, so the new alert fields must hold no secret (no DSN or URL). |
| needs: try-once Warehouse lock | present: warehouse_lock with timeout=0 (warehouse_lock.py:33) for both DuckDB and Postgres. | src/adops/infrastructure/warehouse_lock.py | No new lock primitive is needed. Only tests for timeout=0. |
| needs: run id across both run kinds | missing: there is no run identifier in the application model (ports.py RunPlan/RunResult). | src/adops/application/ports.py | The plan must add one (a uuid minted in run_pipeline, or an injected id) and decide whether to also record the Dagster run_id and retry attempt. |
| needs: Step timing | missing: no Step start/finish measurement exists. The Clock port exists (ports.py:208). | src/adops/application/ports.py | Add timing through the Clock, either in a StepTask wrapper or in both orchestrators, and keep InOrderOrchestrator and DagsterOrchestrator consistent. |
| needs: adops-schema history and alert-state tables | missing: only _adops_step_fingerprints, _adops_deploy_state, _adops_schema_snapshots and _adops_applied_records exist. | src/adops/infrastructure/step_fingerprint_store.py | Create the new tables lazily with CREATE TABLE IF NOT EXISTS. Readers handle a missing table, so old Warehouses work without a migration. |

## Repo guards this plan works under

| Id | Enforces | Paths | Phases |
|---|---|---|---|
| g1 | ruff check passes (E,F,W,I,B,UP, line length 100) | whole repo | 5 |
| g2 | unit tests pass with 100% line+branch coverage of the adops package | src/adops/** | 1, 2, 3, 4 |
| g3 | project templates ship in the built wheel | src/adops/templates/** | all (repo-wide gate) |
| g4 | demo Project end to end in Docker passes within the 20-minute e2e job | whole repo | 5 |
| g5 | no pragma: no cover except TYPE_CHECKING | src/adops/** | 1, 2, 3, 4 |
| g6 | domain and application layers import no framework (dlt, dagster, typer, os.environ); engines sit behind ports | src/adops/domain/**, src/adops/application/** | 1, 2, 3, 4 |
| g7 | generated workflows are verified by parsing the generated YAML in unit tests | src/adops/templates/github/workflows/** | all (repo-wide gate) |
| g8 | Skills never quote a banned command (git add -A, --env stage/prod, gh release), even inside a warning | src/adops/templates/*/.claude/skills/** | all (repo-wide gate) |
| g9 | Run Log text equals the CLI's printed text through one shared result_lines, masked with Secret values; store/driver errors report only the error type | src/adops/interface/run_command.py | 2 |
| g10 | pushing a v* tag publishes the adops package to PyPI; phases must not create or push tags | whole repo | 5 |
| g11 | demo and plain templates ship byte-identical Skills | src/adops/templates/*/.claude/skills/** | all (repo-wide gate) |

## Out of Scope

- Exporting Load Records as OpenTelemetry traces or metrics, the collector, and the Grafana profile: that is MAP #22, which will read adops._adops_load_history.
- Volume-anomaly Checks built on row-count history: later work.
- Watching the Server itself (heartbeat or dead-man's switch for a Server or daemon that is down): a Server cannot alert about its own death, so this needs an outside monitor.
- Freshness for dbt models or Reverse Sync targets: stale_after is a Sync-table key per the scoping answers.
- Freshness checks or alerts in dev or Branch Environments: they never run on a Schedule (ADR-0014, horizon 7).
- Changing the existing `freshness` declared Check (column + max_age_hours inside a run): the user said it stays unchanged.
- A second Server e2e on DuckDB or prod: one Postgres-only case protects the 20-minute e2e job.
- Alert channels other than the existing webhook, or repeated or escalating reminders: one alert, silence, then one recovery notice.
- A CLI or MCP tool to view freshness status or load history: not asked for, and the MCP may not act on stage or prod anyway (ADR-0009).
- Retention or pruning of load history, and backfilling history from past Dagster runs: nothing needs it yet.
- Recording loads from scheduled runs as Run Logs: scheduled Server runs still write no Run Log. Load Records are a separate Warehouse table.
- Reverse Sync preview counts (inserts/updates/deletes) in Load Records: gate 2 (needed now). Nothing in this horizon reads them, so MAP #22 can add nullable columns when it needs them.
- Storing the Dagster run id and retry attempt next to the minted run id: gate 1 (asked for). The objective asks only for a run id per run, and MAP #22 has not asked for Dagster ids.
- A read-only DuckDB path (TemporaryDirectory dlt state) for checker reads: gate 4 (simplest thing). The checker already holds the try-once flock and opens DuckDB only briefly, so a separate read-only mode adds nothing.
- Running the freshness e2e case on DuckDB or prod: gate 1 (asked for). The scoping answers ask for one Postgres-only case to protect the 20-minute e2e job.
- A CLI or MCP view of freshness status or load history: gate 1 (asked for). It is out of scope per the analysis, and ADR-0009 bars the MCP from stage and prod.
- Pruning or retention of _adops_load_history, and backfilling history from past Dagster runs: gate 2 (needed now). Nothing needs it yet.
- Repeated or escalating reminders while a table stays stale: gate 1 (asked for). The user chose one alert, then silence, then one Recovery Notice.
- A heartbeat or dead-man's switch for a Server that is down: gate 3 (belongs elsewhere). A Server cannot report its own death, so this needs an outside monitor in a later horizon.
- A new adops.yaml key for the checker interval: gate 4 (simplest thing). An env var avoids changing the Settings Marker, which would force full reruns.

## Success Criteria

- Done when ALL hold: (1) A Sync table in Pipeline YAML accepts an optional `stale_after: <n>m|<n>h|<n>d`. `adops validate` refuses a malformed value with a clear error, and refuses `stale_after` on a Pipeline with no Schedule with the exact message 'stale_after needs a Schedule on this Pipeline'. The existing `freshness` declared Check (column + max_age_hours) behaves exactly as before. (2) Every run that saves Step results to an Environment's Warehouse (Server scheduled runs and deploy runs started with `adops run --all --changed`) writes Load Records to adops._adops_load_history in that Environment's adops schema. A Load Record holds at least the run id, Pipeline, Step/table, outcome (Loaded or not), start and finish time (load duration) and rows_loaded, and it is shaped so MAP #22 can read it without a schema change. A Sync Step that finishes with its Checks passed counts as Loaded even when it loaded 0 rows. (3) The Server (stage or prod only) runs a Freshness Checker. The verdict comes from a pure domain rule over the last Loaded time, the Stale Limit and an injected Clock (no clock reads in domain code). The rule sends exactly one Stale Alert per table when it passes its limit, sends nothing more while it stays stale, and sends exactly one Recovery Notice when it next Loads. This alerted state is kept outside the process, so restarting the Server neither re-sends nor loses an alert. (4) On a DuckDB Warehouse the checker takes the Warehouse lock only briefly, tries it once, and skips that check when a run holds the lock. It never waits 30 minutes or blocks a run. (5) Stale Alerts and Recovery Notices go through application/alerts.py and the webhook adapter, carry Pipeline, table, Environment, last Loaded time and Stale Limit, and contain no secret value (asserted by a test). (6) Unit tests cover the Stale Limit parsing and validate rules, the stale/recovery state machine (including restart and an alert send that fails), the load-history store and the checker wiring, at 100% line+branch coverage with no new `pragma: no cover`. (7) ONE Postgres-only Server e2e case passes inside the existing 20-minute e2e job: with a 2-minute stale_after and the Schedule paused, the test webhook receiver gets a Stale Alert; after the Schedule is unpaused and a run Loads, it gets a Recovery Notice. (8) The existing unit and e2e suites still pass, and the docs/playbooks describe `stale_after` and the alerts.
- Add Stale Limit key to Sync tables: tests/unit/domain/test_pipeline.py and test_branch_environment.py pass, covering Stale Limit parsing, the 'stale_after needs a Schedule on this Pipeline' refusal and an unchanged pinned Step Fingerprint
- Add Load Records to stage and prod runs: A stage or prod run (unit-tested through run_in_environment with a real DuckDB and Postgres Warehouse) leaves one Load Record per Step and table in adops._adops_load_history, with run id, outcome, start and finish time and rows_loaded
- Add freshness check with stored Alerted State: tests/unit/domain/test_freshness.py, tests/unit/application/test_freshness_check.py and tests/unit/infrastructure/test_freshness_state_store.py pass, showing check_freshness sends exactly one TableStaleAlert and one TableRecoveredNotice per table across restarts, failed sends and Load-then-stale-again, on DuckDB and Postgres Warehouses that may have no tables yet
- Connect Freshness Checker to the Server: tests/unit/infrastructure/test_dagster_server.py, test_webhook_alerts.py and tests/unit/interface/test_server.py pass, showing the stage and prod Server Definitions contain a RUNNING freshness sensor that sends the new alerts and skips a tick when the DuckDB lock is held
- Test freshness alerts end to end, add docs: The new Postgres-only e2e case in tests/e2e/test_server.py receives one Stale Alert after the Schedule is paused and one Recovery Notice after it is unpaused, and the full e2e job still finishes within 20 minutes; GLOSSARY.md, the dated ADR-0014 clarification, the playbook section and README describe stale_after, the Stale Alert and the Recovery Notice

## Alignment Preview

- The first cut had 7 phases. The user chose to merge the freshness rule, the check use case and the Alerted State store into one phase, giving 5.
- Concerns adopted from the preview review: recovery means "Loaded after the alert was sent"; a failed Load Record write adds a type-only problem line; the e2e phase measures the current job time first; the docs part is done independently of e2e timing tuning.

## Quality Gate

- Path: full. One critic pass, with 11 dimensions: 0 blockers, 1 major (`grounded-in-discovery`, 5/10), 10 minor passes.
- Healed by the orchestrator, with no scope change:
  - Phase 2 now names where the run-level problem line lives (a `RunResult.problems` field shown by `result_lines`).
  - The e2e case uses `stale_after: 2m` and checks that no alert arrives before the pause, so the every-minute Schedule cannot trigger an early alert.
  - The DuckDB late-alert risk is reworded ("up to one run attempt").
  - The phase 5 expectedResult names the docs, and the e2e's redundant dependency edges were dropped.
  - The alert field-set check is exact, and a Settings Marker unit assertion was added.
- Accepted debt (minor):
  - The merged freshness-check phase sits at the 10-file limit and probably exceeds ~250 changed lines (the user's choice). Review it in layer order.
  - `freshness-checker-on-server` is labelled interface but also edits two infrastructure adapters.
  - `deferred` repeats a few out-of-scope items in different words.
- No verification call was needed. Final verdict: passed after heal.

## Cost

Agent calls: 6 (analysis, discovery, decomposition, preview concerns, rubrics, critic) against a budget of 8–10. No patch, verify or healer calls were needed.

## Full analysis

**Domain shape:** business — The objective models DataOps rules a data-engineering expert recognizes: how stale a table may get, what counts as Loaded, when to send an alert and when a recovery notice, and that only scheduled Pipelines can promise freshness.

| Term | Meaning |
|---|---|
| Stale Limit | The optional `stale_after` value on a Sync table (n m/h/d) that says how long the table may go without Loading, allowed only on a Pipeline with a Schedule. |
| Loaded | A table is Loaded when its Sync Step finishes with all its Checks passed in a run, even if it loaded 0 rows. |
| Load Record | One row in adops._adops_load_history for a Step in a run, holding run id, Pipeline, Step/table, outcome, start/finish time and rows loaded, which MAP #22 will export. |
| Freshness Checker | The Server-side periodic check (stage/prod only) that compares each table's last Loaded time with its Stale Limit using a pure domain rule and an injected Clock. |
| Stale Alert | The single webhook alert sent when a table passes its Stale Limit without Loading, whatever the cause. |
| Recovery Notice | The single webhook message sent when a table that had a Stale Alert Loads again. |
| Alerted State | The stored record of which tables currently have a Stale Alert outstanding, kept in the Environment's Warehouse so a Server restart neither re-sends nor loses alerts. |
| Schedule | A Pipeline's existing run timetable on the Server, which a Stale Limit depends on and which may be paused or stop firing. |

**Assumptions**

- The scoping answers in .tmp/h21/step0-answers.md are binding: the history table is adops._adops_load_history per Environment Warehouse, the YAML key is `stale_after`, 'Loaded' means the Sync Step finished with its Checks passed (0 rows counts), alerts are one-then-silence-then-recovery and survive a restart, validate refuses stale_after with no Schedule, and the proof is unit tests plus one Postgres-only Server e2e case.
- The Freshness Checker runs inside dagster-daemon as a Dagster sensor on a fixed interval (about 60 s), since the daemon already runs the sensor daemon. It is built in infrastructure/dagster_server.py and holds no business rules.
- Alerted state (which tables are currently alerted, and when each was first seen) is kept in the Environment's Warehouse next to the load history, for example a small adops._adops_freshness_state table or columns in the same store. It is not kept in a Dagster sensor cursor, because stage and prod Servers share one DAGSTER_PG_DB with identical job and schedule names (horizon 16), so a cursor would leak between Environments.
- A table with a Stale Limit but no Loaded record yet starts its clock when the checker first sees it, so a new table or a fresh Server does not alert at once. It alerts only if it still has not Loaded one Stale Limit after that.
- Load Records are written from the shared run path (run_pipeline / run_in_environment), so scheduled Server runs and `docker compose run ... adops run --all --changed` deploy runs both record. That way a deploy run that Loads a table also resets its freshness and can trigger a Recovery Notice.
- One Load Record is written per Step per run, with every Step kind recorded and rows_loaded null for Steps that load no rows, so MAP #22 gets per-Step durations from the same rows. Failed and halted Steps are recorded with their outcome, but only Loaded Sync Steps count for freshness.
- A Stale Alert or Recovery Notice counts as sent only after the webhook accepts it. A failed send is tried again on the next check and never crashes the sensor. When no alert webhook is set, the checker still tracks state but sends nothing.
- stale_after accepts whole positive numbers with the units m, h and d, with 1m the smallest value. It applies to Full Refresh and Incremental Sync tables alike.
- On a Postgres Warehouse the checker reads the history without taking the advisory Warehouse lock, because reads do not conflict with runs there.
- The horizon-7 blocker about no-Schedule Pipelines is answered for freshness by refusing stale_after on them, and the blocker record should say so.

**Risks**

- Step Fingerprints: if stale_after becomes part of a Sync Step's fingerprint, editing only a Stale Limit would mark the Step Changed and rerun it on the next deploy (horizon 18). stale_after must be left out of the fingerprint, or the rerun must be accepted on purpose.
- DuckDB lock skipping: while a run holds the DuckDB lock the checker skips its checks, so a Stale Alert can arrive late by up to one run attempt (the lock is released between Dagster retry attempts).
- Sensor cursor versus shared Dagster DB: keeping alerted state in a Dagster cursor would break the no-re-send rule when one machine switches between stage and prod on the same DAGSTER_PG_DB (horizon 16 decision). The state must live in the Environment's Warehouse.
- Pausing a Schedule from the e2e test needs a dependable control path (dagster CLI `schedule stop`/`start` inside the Server container, or GraphQL). A 1-minute limit plus the sensor interval and daemon timing could make the test flaky or push the e2e job past its 20-minute budget.
- Domain purity and coverage: the freshness verdict must use the injected Clock port and stay free of frameworks. Sensor, lock-try and webhook code paths all need fakes to reach 100% branch coverage without pragma.
- Write path on failure: if writing a Load Record fails (Warehouse unreachable at the end of a run), it must not turn a successful run into a failure or hide the original error. It also must not wrongly mark a table as Loaded.
- Upgrade path: existing Projects' adops schemas do not have the new table yet. It must be created lazily, like _adops_schema_snapshots, and tests must check that an old Warehouse works.
- Removed or renamed tables and Pipelines: alerted-state rows for tables the YAML no longer has could keep alerting or never recover. The checker must check only tables with a current stale_after.
- Wording overlap with the existing `freshness` declared Check and the horizon-12 'stale-run' alert could confuse users. Docs and alert text must keep 'Stale Limit/Stale Alert' clearly apart from both.
- The Server is only checked while it runs: if the Server itself is down, no Stale Alert is sent. Users may assume 'Schedule stopped' also covers 'Server stopped'.
