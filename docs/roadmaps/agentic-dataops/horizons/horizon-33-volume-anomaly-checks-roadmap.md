# Horizon 33 — Halt stage/prod Pipelines on row-count anomalies

## Executive Summary

### 🎯 What are we trying to achieve?

Every Sync table in stage and prod gets a new built-in, skippable Check, `volume_anomaly`. It compares this load's row count with the median of that table's last 10 good loads. A load of at least 1,000 rows that is more than 10 times the median halts the run. For Full Refresh tables, a drop below a tenth of the median also halts the run, but only when the median is at least 1,000. The halt works like any other failed Check: that Step and every later Step stop, and the next deploy reruns from the halted Step.

### 🧠 Why does this change need to happen?

Today a Source that suddenly sends 50 times its usual rows, or a Full Refresh table that loses 95% of its rows, passes every built-in Check: the rows land and dbt builds on them. Stage and prod already record each table's row count per run in `adops._adops_load_history` (horizon 21), but nothing reads that history to judge a load. Horizons 21 and 22 both deferred this Check.

### At a glance

- **Phases:** 6
- **Complexity:** Medium. It is one new Check, but it touches every layer, plus a column migration on live history tables.
- **Main risk:** false halts in prod on bursty tables. The 1,000-row floor, the incremental no-drop rule and skip-with-reason exist to contain this.
- **Target:** 100% line and branch unit coverage. The Postgres e2e job stays under its 20-minute limit, or its limit is raised.
- **Testing focus:** exact threshold boundaries; dev and Branch runs emitting no result; only the backfill table skipping; a failed history read passing; a migration that keeps rows; a seeded-history spike on the Postgres Server.

## Implementation plan

### Order of work
```
Phase 1 — Add the volume anomaly Check rule
        ↓  (the run needs the pure rule to judge each load)
Phase 2 — Halt stage/prod Sync Steps on volume anomalies
        ↓  (the store implements the read port and backfill field from Phase 2)
Phase 3 — Add backfill column and history read to store
        ↓  (real runs need both the run-side check and the real store)
Phase 4 — Connect the volume check to real runs
        ↓  (docs describe the behaviour as wired)
Phase 5 — Document the volume anomaly Check
        ↓  (the Server test needs real stage runs to evaluate the Check)
Phase 6 — Test a volume spike halting the Postgres Server
```
```mermaid
graph TD
  volume_anomaly_domain_rule["Add the volume anomaly Check rule (volume-anomaly-domain-rule)"]
  volume_anomaly_in_run_pipeline["Halt stage/prod Sync Steps on volume anomalies (volume-anomaly-in-run-pipeline)"]
  load_history_baseline_store["Add backfill column and history read to store (load-history-baseline-store)"]
  wire_volume_check_into_runs["Connect the volume check to real runs (wire-volume-check-into-runs)"]
  document_volume_anomaly_check["Document the volume anomaly Check (document-volume-anomaly-check)"]
  volume_anomaly_server_e2e["Test a volume spike halting the Postgres Server (volume-anomaly-server-e2e)"]
  volume_anomaly_domain_rule --> volume_anomaly_in_run_pipeline
  volume_anomaly_in_run_pipeline --> load_history_baseline_store
  volume_anomaly_in_run_pipeline --> wire_volume_check_into_runs
  load_history_baseline_store --> wire_volume_check_into_runs
  wire_volume_check_into_runs --> document_volume_anomaly_check
  wire_volume_check_into_runs --> volume_anomaly_server_e2e
```

### Phase 1 — Add the volume anomaly Check rule

Technical ID: `volume-anomaly-domain-rule` · Built-in Checks · domain · small

**Goal** — Give the domain a pure, clock-free rule that says whether one Sync table's load is a Volume Anomaly. The rule compares this load's row count with the Load Baseline, which is the row counts of that table's past qualifying loads.

**Why** — Every Check verdict in this project comes from a pure domain function, and adapters only measure. So the rule that decides spike, drop or pass must exist and be fully tested before any code reads history or halts a run. Listing the new Check name also lets a table skip it with a written reason, the same way it skips other built-in Checks.

**Changes**

- Add CheckName.VOLUME_ANOMALY ('volume_anomaly') and list it in CHECKS_BY_MODE for both Incremental and Full Refresh Sync tables.
- Add a HISTORY_CHECKS tuple holding VOLUME_ANOMALY. Make evaluate_load_checks leave it out the same way it leaves out PREFLIGHT_CHECKS, so _LOAD_RULES never gets a KeyError for it.
- Add named domain constants: VOLUME_MULTIPLIER = 10, VOLUME_WINDOW = 10 (the most recent qualifying loads), VOLUME_MIN_HISTORY = 5 (fewer qualifying loads means pass), VOLUME_FLOOR_ROWS = 1000.
- Add a pure function evaluate_volume_check(table, rows_loaded, baseline). baseline is a newest-first list of past row counts. The function uses statistics.median over at most VOLUME_WINDOW entries and returns one CheckResult. It reuses _evaluate, so a skip_checks entry gives SKIPPED with '<table>: volume_anomaly skipped — <reason>'.
- Spike rule (Incremental and Full Refresh): fail only when rows_loaded >= VOLUME_FLOOR_ROWS and rows_loaded > VOLUME_MULTIPLIER x median. A load under 1,000 rows never halts, and this rule also covers a zero median without dividing by zero.
- Drop rule (Full Refresh only): judge only when median >= VOLUME_FLOOR_ROWS, and fail when rows_loaded < median / VOLUME_MULTIPLIER. An Incremental drop always passes.
- Pass when the baseline has fewer than VOLUME_MIN_HISTORY entries or when rows_loaded is None.
- Write the failure message with numbers only: table name, this load's count, the median and the threshold crossed. Never include row data.
- Update the exact applicable_checks tuples in tests/unit/domain/test_pipeline.py. Add tests for spike, drop, the Incremental-drop pass, the under-floor spike pass, the drop judged only at median >= 1,000, too little history, zero median, None count, skip with reason, and skip without a reason rejected. Add a regression test that the Step Fingerprint JSON of a Sync Step is unchanged, because no SyncTable field is added.

**Files / areas**

- src/adops/domain/checks.py
- tests/unit/domain/test_checks.py
- tests/unit/domain/test_pipeline.py

**How to verify**

- **Spike and drop thresholds hold at their exact boundaries** — In tests/unit/domain/test_checks.py there are tests where a baseline of five 100s gives PASS for rows_loaded 1000 (exactly 10x, not above) and FAIL for 1001
- **Only the newest 10 baseline entries count, and fewer than 5 passes** — A test passes a baseline of 10 recent entries of 100 followed by older entries of 100000 and shows rows_loaded 1001 FAILs, which is only true if the older entries are ignored
- **volume_anomaly is skippable with a reason and never reaches _LOAD_RULES** — A test builds a SyncTable with skip_checks {checks: [volume_anomaly], reason: 'bursty table'} and evaluate_volume_check returns status SKIPPED with message exactly '<table>: volume_anomaly skipped — bursty table' (the existing _evaluate format in src/adops/domain/checks.py)
- **The failure message has numbers and the table name only** — A spike test asserts the whole FAIL message string, which contains the table name, the load's row count, the median and the 10x threshold value
- **The rule stays pure domain code with no fingerprint change** — src/adops/domain/checks.py gains no import from adops.application, adops.infrastructure, dlt, dagster or os; uv run pytest tests/unit/domain/test_domain_purity.py passes

**Done when** — evaluate_volume_check in src/adops/domain/checks.py, with VOLUME_ANOMALY in CHECKS_BY_MODE, excluded from evaluate_load_checks, and covered at 100% line and branch coverage by unit tests. Every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g4: every new branch (spike, drop, Incremental drop, floor, minimum history, zero median, None, skip) has a unit test, so coverage stays at 100% with no pragma
- g11: the rule uses only statistics and arithmetic, never reads the clock and imports no framework, so test_domain_purity.py stays green
- g2: ruff check runs on the changed files (line length 100)
- g8: tests add no new pytest markers

<details><summary>Reference — rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| threshold-boundaries-exact | evaluate_volume_check fails only on the confirmed rule: spike when rows_loaded >= 1,000 AND rows_loaded > 10 x median (both modes); drop only for Full Refresh, only when median >= 1,000, and when rows_loaded < median / 10. Boundaries are strict as stated. 10 = every boundary on both sides is a named test; 8 = the rule is right and each branch is tested but one boundary side is untested; below 7 = any boundary is off by one or uses the wrong comparison. | In tests/unit/domain/test_checks.py there are tests where a baseline of five 100s gives PASS for rows_loaded 1000 (exactly 10x, not above) and FAIL for 1001; A test with a baseline of five 50s and rows_loaded 999 (about 20x the median but under 1,000) returns PASS, proving the 1,000-row floor on spikes; A Full Refresh test with a baseline of five 999s and rows_loaded 0 returns PASS (median under 1,000, drop not judged); a baseline of five 1000s with rows_loaded 99 returns FAIL and rows_loaded 100 returns PASS; An Incremental test with a baseline of five 10000s and rows_loaded 0 returns PASS (an Incremental drop never halts); A zero-median test (baseline of five 0s) gives PASS for rows_loaded 999 and FAIL for rows_loaded 1000, and no ZeroDivisionError is possible: grep the function body for '/ median' or '/median' and confirm any division by the median is guarded by the median >= 1,000 condition; Constants VOLUME_MULTIPLIER = 10, VOLUME_WINDOW = 10, VOLUME_MIN_HISTORY = 5 and VOLUME_FLOOR_ROWS = 1000 exist as module-level names in src/adops/domain/checks.py and the function uses them, not literal 10 or 1000 | The spike test uses rows_loaded 5000 against a median of 100, so the >= vs > choice at exactly 10x is never pinned and a later edit to '>=' passes CI; The drop rule is written as 'median > 0' (the planning-time assumption) instead of the confirmed 'median >= 1,000', so a Full Refresh table with a median of 40 rows halts on a load of 3; The floor is applied to the median instead of rows_loaded, so a load of 999 rows against a median of 50 halts | 8 |
| window-and-history-semantics | The baseline is newest-first; the median is taken over at most the first VOLUME_WINDOW (10) entries, a baseline with fewer than VOLUME_MIN_HISTORY (5) entries passes, and a None row count passes. 10 = each of these is pinned by a test whose expected result would flip if the rule were wrong; 8 = tested but one test would pass under the wrong rule too; below 7 = the window is not applied or applied to the oldest entries. | A test passes a baseline of 10 recent entries of 100 followed by older entries of 100000 and shows rows_loaded 1001 FAILs, which is only true if the older entries are ignored; A test with exactly 4 entries returns PASS for a load that would otherwise fail, and a test with exactly 5 entries returns FAIL for the same load; A test with rows_loaded None returns a PASS CheckResult with check 'volume_anomaly'; evaluate_volume_check returns exactly one CheckResult (assert len == 1 or unpack into a single name) in every test | The window slices baseline[-10:], keeping the oldest loads, and the window test uses identical values everywhere so it still passes; The minimum-history check is written as 'len(baseline) <= VOLUME_MIN_HISTORY', so exactly 5 loads still pass and no test uses exactly 5 | 8 |
| skip-and-load-check-exclusion | VOLUME_ANOMALY is in CHECKS_BY_MODE for both Sync modes, so skip_checks accepts it; evaluate_load_checks leaves it out the same way it leaves out PREFLIGHT_CHECKS, so no load-check list gains it and no KeyError is possible. 10 = the skip message, the reason-less rejection and the exclusion are each asserted; 8 = exclusion and skip tested, rejection only covered by an existing generic test; below 7 = evaluate_load_checks can raise KeyError for a table that does not skip it. | A test builds a SyncTable with skip_checks {checks: [volume_anomaly], reason: 'bursty table'} and evaluate_volume_check returns status SKIPPED with message exactly '<table>: volume_anomaly skipped — bursty table' (the existing _evaluate format in src/adops/domain/checks.py); A test shows skip_checks [volume_anomaly] with a blank reason is rejected with the existing text 'must explain why these Checks are skipped'; A test calls evaluate_load_checks on both a Full Refresh and an Incremental table (no skip) and asserts 'volume_anomaly' is not among the returned check names; tests/unit/domain/test_pipeline.py's applicable_checks expectation for each mode ends with CheckName.VOLUME_ANOMALY | evaluate_load_checks still filters only PREFLIGHT_CHECKS, and the existing load-check tests all use tables that skip volume_anomaly or are not run, so the KeyError from _LOAD_RULES only appears in run_pipeline tests in the next phase; evaluate_volume_check builds its own SKIPPED message ('skipped: <reason>') instead of reusing _evaluate, so its text differs from every other built-in Check | 8 |
| sanitized-numeric-message | A FAIL message names the table, this load's count, the median and the threshold crossed, and says spike or drop; it holds no row values. 10 = the spike and drop messages are asserted with full equality; 8 = asserted with 'in' substrings covering all four numbers; below 7 = a message is missing the median or the threshold. | A spike test asserts the whole FAIL message string, which contains the table name, the load's row count, the median and the 10x threshold value; A drop test asserts a different whole message that says it is a drop and contains the 1/10 threshold value; The FAIL CheckResult has check == 'volume_anomaly' and table == the SyncTable's name | The message prints the median as a float like 'median 100.0' for an even-length window and the test only checks 'customers' in message, so an unreadable or inconsistent number goes unnoticed; Spike and drop share one message 'volume out of range', so a user cannot tell which way the load moved | 7 |
| domain-layer-purity | evaluate_volume_check reads no clock, no I/O and no application or infrastructure module, and adding the Check changes no Step Fingerprint because no SyncTable field is added. 10 = purity holds and the fingerprint regression test compares a fixed literal; 8 = purity holds and the fingerprint test compares two computed values; below 7 = the function imports from adops.application or adops.infrastructure or takes a 'now' argument. | src/adops/domain/checks.py gains no import from adops.application, adops.infrastructure, dlt, dagster or os; uv run pytest tests/unit/domain/test_domain_purity.py passes; evaluate_volume_check's signature is (table, rows_loaded, baseline) with no clock or datetime parameter; A test in tests/unit/domain asserts the Step Fingerprint (or the Step JSON fed to step_fingerprint) of an unchanged Sync Step equals a value recorded before this change, and SyncTable has no new field | The function accepts a LoadRecord list from adops.application.ports to read rows_loaded, making the domain depend inward on the application layer; The fingerprint regression test computes the fingerprint twice from the same new code and compares them, which can never fail | 8 |

Healer hint: If boundary tests fail, check the comparison operators against the confirmed rule (spike needs rows >= 1,000 and > 10x median; Full Refresh drop is judged only when median >= 1,000) and make sure the window takes baseline[:10], not the oldest entries.

</details>

### Phase 2 — Halt stage/prod Sync Steps on volume anomalies

Technical ID: `volume-anomaly-in-run-pipeline` · Built-in Checks · application · medium

**Goal** — Make a stage or prod Sync Step evaluate volume_anomaly after its load, for each table. The Step reads the Load Baseline through a new read port. A Volume Anomaly halts the Step with VolumeAnomalyError, and every later Step stops. A backfill's rewound table skips the Check, and its Load Record is marked as backfill.

**Why** — This is the use case that turns the domain rule into a halt. The run must read past loads, judge this load, and stop the run on a spike or drop, all without depending on a real database. That is why history is read through a port: an interface the application owns, which tests replace with an in-memory fake. The backfill marker on LoadRecord is the Load Record side of the Backfill Load term, owned here because only this Check consumes it.

**Changes**

- In ports.py, add a LoadBaselineReader Protocol with recent_loaded_rows(pipeline, step, table, limit) -> list[int]. It returns newest-first rows_loaded of LOADED, non-backfill, non-NULL Load Records.
- Add a trailing, defaulted field backfill: bool = False to LoadRecord, so the 7 positional call sites still compile.
- Add VolumeAnomalyError(CheckFailedError) next to EmptySourceTableError in run_pipeline.py. Do not add it to RETRYABLE_ERRORS, and add a unit assertion that it is never retried.
- Add keyword parameters to run_pipeline: load_baseline: LoadBaselineReader | None = None and backfill_table: str | None = None. In _build_plan, give them to PlannedStep only when saves_stage_fingerprint(environment) is true. dev and Branch runs get None and emit no volume_anomaly CheckResult at all.
- In PlannedStep.__call__, after sync.sync and evaluate_load_checks, read the baseline for each table and call evaluate_volume_check with result.rows_loaded[table]. Add the result to the Step's checks before _raise_if_failed. When volume_anomaly is among the failed Checks, raise VolumeAnomalyError so the Step becomes CHECK_FAILED and later Steps are skipped.
- For the table named by backfill_table, do not read history. Return a SKIPPED volume_anomaly result whose reason says it is a backfill run. Every other table in that run is checked normally.
- Wrap each baseline read in its own try/except, never _guard. On any error the Check passes with a type-only message (for example 'volume_anomaly: load history unreadable (WarehouseUnreachable); passed'). The Step is never failed or retried because of it.
- In load_records(), set backfill=True only on the Sync Load Record whose table equals backfill_table.
- Add a FakeLoadBaselineReader to fakes.py near FakeLoadHistory, with one variant that raises on read. Add unit tests for: a halt on spike with later Steps skipped; a pass; too little history; dev and Branch emitting no volume_anomaly result; backfill table skipped and marked, with other tables checked and unmarked; a read failure passing with the type-only message; and PASSED_EARLIER Steps on resume not being re-judged.

**Files / areas**

- src/adops/application/ports.py
- src/adops/application/run_pipeline.py
- tests/unit/application/fakes.py
- tests/unit/application/test_run_pipeline.py

**How to verify**

- **A Volume Anomaly halts the Step as CHECK_FAILED, never retried, and skips later Steps** — A unit test in tests/unit/application/test_run_pipeline.py runs environment 'stage' with a baseline of five 20s and a sync reporting rows_loaded 5000 for one table; the first Step's status is StepStatus.CHECK_FAILED and every later Step's status is StepStatus.SKIPPED
- **Only stage/prod evaluate it; only the backfill table skips it and is marked** — A dev-run test and a Branch-run test pass a FakeLoadBaselineReader and assert no CheckResult has check 'volume_anomaly' and the reader was never called
- **A failed history read passes with a type-only message and never fails or retries the Step** — A test uses the raising FakeLoadBaselineReader variant with WarehouseUnreachable and asserts the Step PASSED and the volume_anomaly result is PASS with message exactly 'volume_anomaly: load history unreadable (WarehouseUnreachable); passed' (or the exact chosen type-only wording)
- **Resumed Steps are not re-judged and the reader is asked for the right history** — FakeLoadBaselineReader in tests/unit/application/fakes.py records each call's (pipeline, step, table, limit), and a test asserts the list equals [('shop', 'sync_shop', 'customers', 10), ...] for the tables of the Step, in table order

**Done when** — run_pipeline with a LoadBaselineReader port that halts a stage/prod Sync Step with VolumeAnomalyError on a Volume Anomaly. Every branch is proven by unit tests using FakeLoadBaselineReader. Every check under *How to verify* passes its bar.

**Depends on** — Add the volume anomaly Check rule

**Guards**

- g4: the new port, error, backfill marker and read-failure branch are all covered by unit tests with fakes, so coverage stays at 100%
- g11: LoadBaselineReader is a typing Protocol in application/ports.py, and run_pipeline imports no framework or os.environ
- g7: dev runs emit no volume_anomaly CheckResult, so the exact Check lists in tests/connectors/test_checks_and_breaking_changes.py stay valid unchanged
- g2: ruff check runs on the changed files
- g8: tests add no new pytest markers

<details><summary>Reference — rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| halt-semantics | In a stage run with a FakeLoadBaselineReader, a spike makes the Sync Step CHECK_FAILED through VolumeAnomalyError (a CheckFailedError subclass), every later Step is SKIPPED, the Step's rows_loaded and full check list are kept on the report, and the error is not in RETRYABLE_ERRORS. 10 = all of that is asserted in one test plus a separate not-retryable assertion; 8 = halt and skipped Steps asserted, rows_loaded on the report not asserted; below 7 = the failure surfaces as FAILED or as a plain CheckFailedError. | A unit test in tests/unit/application/test_run_pipeline.py runs environment 'stage' with a baseline of five 20s and a sync reporting rows_loaded 5000 for one table; the first Step's status is StepStatus.CHECK_FAILED and every later Step's status is StepStatus.SKIPPED; The same test asserts the failed Step's checks contain a volume_anomaly FAIL for that table and its rows_loaded still holds 5000; A test asserts VolumeAnomalyError is a subclass of CheckFailedError and that VolumeAnomalyError is not in RETRYABLE_ERRORS (which stays '(SourceUnreachableError, WarehouseUnreachableError)'), and the StepReport for the halt has retryable False; When volume_anomaly and another load Check fail together, the Step still ends CHECK_FAILED and both FAIL results are on the report | The volume check is appended after _raise_if_failed, so a spike is reported as a FAIL result but the Step PASSES and later Steps run; VolumeAnomalyError is raised only when volume_anomaly is the sole failure, and when row_count_matches also fails a plain CheckFailedError hides the volume result; The halt is raised before self._save_shapes but the checks list passed to VolumeAnomalyError omits the preflight results, so the report loses earlier PASS lines | 8 |
| environment-and-backfill-scope | dev and Branch runs emit no volume_anomaly CheckResult at all; in a stage/prod backfill run only the backfill_table gets a SKIPPED volume_anomaly result and backfill=True on its Load Record, while every other table is checked and unmarked. 10 = dev, Branch, backfill-table and other-table cases each have their own assertion on both the check list and the Load Records; 8 = all cases asserted on check lists, Load Record marks asserted only for the backfill table; below 7 = a dev run emits a PASS or SKIPPED volume_anomaly line. | A dev-run test and a Branch-run test pass a FakeLoadBaselineReader and assert no CheckResult has check 'volume_anomaly' and the reader was never called; A stage-run test with backfill_table='orders' asserts orders has a SKIPPED volume_anomaly whose message mentions backfill, the reader was not called for orders, and customers in the same Step has a PASS volume_anomaly; The Load Records from that run have backfill=True only for table 'orders' and backfill=False for every other record, including non-Sync Step records; The new PlannedStep fields are trailing and defaulted, so tests/connectors/conftest.py and tests/unit/infrastructure/test_dlt_sync.py still construct PlannedStep positionally without edits; LoadRecord's new field is the last one with default False, so the existing 10-argument positional LoadRecord(...) calls in tests compile unchanged | _build_plan passes load_baseline to PlannedStep for every environment, so a dev run reports 'volume_anomaly: pass (too little history)' and the exact Check lists in tests/connectors/test_checks_and_breaking_changes.py break; load_records() sets backfill=True on every Load Record of a backfill run, so the transform and reverse-sync records, and the untouched customers table, are left out of future baselines; The backfill skip is implemented by skipping the Check for the whole Step, so other tables in the rewound Step lose protection | 8 |
| read-failure-passes-sanitized | Each baseline read is wrapped in its own try/except (not _guard); any exception gives a PASS volume_anomaly result whose message holds only the exception type name, the Step continues, and it is not retried. 10 = tests cover WarehouseUnreachable and an unexpected exception carrying a secret-looking string, both asserting the exact message; 8 = one exception type tested with exact message; below 7 = a read failure turns the Step FAILED or puts exception text in the message. | A test uses the raising FakeLoadBaselineReader variant with WarehouseUnreachable and asserts the Step PASSED and the volume_anomaly result is PASS with message exactly 'volume_anomaly: load history unreadable (WarehouseUnreachable); passed' (or the exact chosen type-only wording); A second test raises RuntimeError('postgresql://u:SECRET@host/db') and asserts 'SECRET' and 'postgresql://' appear nowhere in the run's check messages, step errors or problems; grep shows the baseline read in src/adops/application/run_pipeline.py is not called through self._guard | The read goes through self._guard, which maps WarehouseUnreachable to WarehouseUnreachableError, so the Server retries the Step and then marks it FAILED; The message uses str(error), which on a driver error includes the DSN with its password; Only WarehouseUnreachable is caught, so an AttributeError from a store lacking the method crashes the run | 8 |
| resume-and-baseline-call-shape | PASSED_EARLIER Steps on resume never call the reader or gain a volume_anomaly result, and every read passes the pipeline name, the Step name, the table name and limit VOLUME_WINDOW. 10 = the fake records its call arguments and a test asserts the exact tuple; 8 = call count asserted but not arguments; below 7 = a resumed Step is re-judged. | FakeLoadBaselineReader in tests/unit/application/fakes.py records each call's (pipeline, step, table, limit), and a test asserts the list equals [('shop', 'sync_shop', 'customers', 10), ...] for the tables of the Step, in table order; A resume test (resume_from a later Step) asserts the PASSED_EARLIER Sync Step's report has no volume_anomaly result and the fake recorded zero calls for it; The LoadBaselineReader Protocol in src/adops/application/ports.py is a typing Protocol with recent_loaded_rows(pipeline, step, table, limit) -> list[int], and src/adops/application imports no framework (test_domain_purity.py passes) | The read passes the Step's environment-specific name or omits the limit, so the store later returns every row and the window is applied twice or not at all; The Protocol is declared in run_pipeline.py instead of ports.py, so infrastructure has to import the use case module to implement it | 7 |

Healer hint: If dev/Branch or connector tests start seeing volume_anomaly lines, the fix is in _build_plan: pass load_baseline and backfill_table to PlannedStep only when saves_stage_fingerprint(environment) is true, and leave both None otherwise.

</details>

### Phase 3 — Add backfill column and history read to store

Technical ID: `load-history-baseline-store` · Load History · infrastructure · medium

**Goal** — Make WarehouseLoadHistoryStore implement LoadBaselineReader on Postgres and DuckDB. Its read returns the newest-first rows_loaded of LOADED, non-backfill records for one pipeline, step and table. Existing _adops_load_history tables gain a nullable is_backfill column through an idempotent migration, and keep every old row.

**Why** — The run needs real past row counts from each Environment's Warehouse, and must store which loads came from a backfill. Live stage and prod Warehouses already have the history table without that column. Because CREATE TABLE IF NOT EXISTS never adds columns, the table needs a safe add-column step that can run any number of times.

**Changes**

- In warehouse_schemas.py, add an ensure-columns step: ALTER TABLE ... ADD COLUMN IF NOT EXISTS <col> <type>. Run it inside create_adops_tables, under the same pg_advisory_xact_lock on Postgres, so that a table created before this change gains the new column.
- Add is_backfill BOOLEAN (nullable) to LOAD_HISTORY_COLUMNS, the store's COLUMNS and the INSERT, written from LoadRecord.backfill. Old rows keep NULL, which counts as non-backfill.
- Add recent_loaded_rows(pipeline, step, table, limit) to WarehouseLoadHistoryStore. It filters on environment, pipeline, step, table_name, outcome = LOADED, rows_loaded IS NOT NULL and is_backfill IS NOT TRUE, orders by finished_at DESC, and applies LIMIT. It opens and closes a scratch client per call.
- Return [] when the table does not exist (reuse the _table_exists guard pattern from freshness_state_store.py). Map driver errors to WarehouseUnreachable, which the application then turns into a passing Check.
- Update SELECT_ALL and _as_record in test_load_history_store.py for the 11th column. Add DuckDB and Postgres tests for the read filter, ordering and limit; for backfill and non-LOADED rows being excluded; for a missing table; and for the migration of an old 10-column table that keeps its rows and can run twice.
- recent_loaded_rows runs the same ensure-columns migration before reading (or treats a missing is_backfill column as 'no backfill rows'), because the first run after an upgrade reads during the Sync Step, before any Load Record is written; add a test that reads from an old 10-column table.
- Pass LoadRecord.backfill -> _adops_load_history.is_backfill -> recent_loaded_rows filter through src/adops/infrastructure/load_history_store.py, which drops it today.

**Files / areas**

- src/adops/infrastructure/warehouse_schemas.py
- src/adops/infrastructure/load_history_store.py
- tests/unit/infrastructure/test_warehouse_schemas.py
- tests/unit/infrastructure/test_load_history_store.py

**How to verify**

- **Old 10-column history tables gain is_backfill, keep every row, and the step can run twice** — A test in tests/unit/infrastructure/test_load_history_store.py (or test_warehouse_schemas.py) creates the table with the old 10 columns, inserts 3 rows, runs create_adops_tables twice, and asserts the 3 rows are unchanged and is_backfill is NULL for each, on both DuckDB and Postgres (the Postgres case uses the postgres_warehouse fixture with ADOPS_TEST_POSTGRES_DSN and does not skip)
- **recent_loaded_rows returns only qualifying loads, newest first, limited** — A test seeds, for one table, LOADED rows with distinct rows_loaded and finished_at, plus decoys: outcome 'check_failed', rows_loaded NULL, is_backfill TRUE, a different pipeline, a different step, a different table, a different environment; recent_loaded_rows returns exactly the LOADED values newest-first, on DuckDB and on Postgres
- **Reads work on a missing table and on an un-migrated table** — A test calls recent_loaded_rows on a Warehouse with no _adops_load_history table and gets [] (reusing the _table_exists pattern from src/adops/infrastructure/freshness_state_store.py)
- **Driver errors map to WarehouseUnreachable with no DSN or path** — A test builds WarehouseLoadHistoryStore with an unreachable Postgres warehouse and asserts recent_loaded_rows raises WarehouseUnreachable whose str() is empty and does not contain the password or host

**Done when** — WarehouseLoadHistoryStore with an is_backfill column, an idempotent migration and recent_loaded_rows, tested on both DuckDB and Postgres. Every check under *How to verify* passes its bar.

**Depends on** — Halt stage/prod Sync Steps on volume anomalies

**Guards**

- g4: every branch (missing table, migration of an old table, error mapping, filter) is unit-tested on DuckDB and on Postgres through the postgres_warehouse fixture with ADOPS_TEST_POSTGRES_DSN, which fails and never skips
- g2: ruff check runs on the changed files
- g8: tests add no new pytest markers

**Rollback** — The added is_backfill column is nullable and ignored by every older reader, so rolling back the code needs no column drop.

<details><summary>Reference — rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| idempotent-column-migration | A _adops_load_history created by the old 10-column DDL gains a nullable is_backfill column through ALTER TABLE ... ADD COLUMN IF NOT EXISTS, on DuckDB and Postgres, keeping every existing row, and running the migration again is a no-op. 10 = both engines tested with pre-seeded old rows, a second run, and a concurrent-safe path under the existing advisory lock; 8 = both engines tested for row survival and a second run; below 7 = only one engine tested or old rows are lost. | A test in tests/unit/infrastructure/test_load_history_store.py (or test_warehouse_schemas.py) creates the table with the old 10 columns, inserts 3 rows, runs create_adops_tables twice, and asserts the 3 rows are unchanged and is_backfill is NULL for each, on both DuckDB and Postgres (the Postgres case uses the postgres_warehouse fixture with ADOPS_TEST_POSTGRES_DSN and does not skip); On Postgres the ADD COLUMN runs inside the same transaction as the existing 'SELECT pg_advisory_xact_lock' in create_adops_tables; is_backfill is declared as BOOLEAN with no NOT NULL and no DEFAULT that rewrites old rows | is_backfill is only added to LOAD_HISTORY_COLUMNS, and since 'CREATE TABLE IF NOT EXISTS' never alters an existing table, every live stage/prod Warehouse keeps 10 columns and the first INSERT fails; The ALTER runs outside the advisory lock on Postgres, so two Pipelines starting together race and one fails with a duplicate-column catalog error; The migration test creates the old table but inserts no rows, so a drop-and-recreate implementation still passes | 8 |
| baseline-read-filter | recent_loaded_rows(pipeline, step, table, limit) returns rows_loaded of records matching this store's environment, the pipeline, step and table, with outcome 'loaded', rows_loaded not NULL and is_backfill not TRUE (NULL counts as non-backfill), ordered by finished_at DESC, at most limit entries. 10 = one test seeds a decoy for every filter and asserts the exact list on both engines; 8 = filters tested across several tests on both engines; below 7 = any filter missing or the order reversed. | A test seeds, for one table, LOADED rows with distinct rows_loaded and finished_at, plus decoys: outcome 'check_failed', rows_loaded NULL, is_backfill TRUE, a different pipeline, a different step, a different table, a different environment; recent_loaded_rows returns exactly the LOADED values newest-first, on DuckDB and on Postgres; A test with 12 qualifying rows and limit 10 returns the 10 newest; A row written before the migration (is_backfill NULL) is included in the result; The filter value for outcome is the existing LOADED constant ('loaded' in src/adops/application/ports.py), not a new literal | The query filters 'is_backfill = FALSE', which silently drops every pre-migration row whose is_backfill is NULL, so every table restarts with too little history after the upgrade; The environment filter is left out because each Environment has its own Warehouse, but a shared DuckDB file in tests holds stage and prod rows and the test never seeds the other environment; Rows are ordered by started_at, so a long-running older load sorts ahead of a newer one | 8 |
| first-read-after-upgrade | The first stage run after upgrading reads during the Sync Step, before any INSERT runs the migration, so recent_loaded_rows returns [] when the table does not exist and correct rows from an old 10-column table, without raising. 10 = both cases tested on both engines and the read leaves the table migrated or untouched by design; 8 = both cases tested on DuckDB and the old-table case on Postgres; below 7 = reading an old table raises a missing-column error. | A test calls recent_loaded_rows on a Warehouse with no _adops_load_history table and gets [] (reusing the _table_exists pattern from src/adops/infrastructure/freshness_state_store.py); A test creates the old 10-column table with 5 LOADED rows, calls recent_loaded_rows without any prior record() call, and gets the 5 values newest-first; Both tests run on DuckDB and on Postgres | recent_loaded_rows queries 'is_backfill IS NOT TRUE' directly, and the only old-table test calls record() first, so the read-before-write path in a real upgrade raises a missing-column error that becomes 'history unreadable' on every table for one run; A missing table is mapped to WarehouseUnreachable instead of [], so a brand-new Environment logs an unreadable-history line on its first run | 8 |
| errors-hold-no-driver-text | Any driver failure in recent_loaded_rows raises WarehouseUnreachable() with no message, the same way record() does today, and the scratch client is closed per call. 10 = tested with an unreachable Postgres DSN carrying a sentinel password and asserting the sentinel is absent from str(error) and from the exception chain's messages; 8 = type and empty message asserted; below 7 = the driver error propagates unmapped. | A test builds WarehouseLoadHistoryStore with an unreachable Postgres warehouse and asserts recent_loaded_rows raises WarehouseUnreachable whose str() is empty and does not contain the password or host; The is_backfill value written by record() comes from LoadRecord.backfill: a test records one backfill=True and one backfill=False record and reads back TRUE and FALSE from the table | recent_loaded_rows uses 'raise WarehouseUnreachable() from error', and a test only checks the type, so a logger that prints __cause__ would still show the DSN; INSERT writes is_backfill but the COLUMNS tuple and the placeholder count are updated in a different order, so backfill lands in rows_loaded and no test reads both back | 7 |

Healer hint: If the Postgres migration or read tests fail, check that ADD COLUMN IF NOT EXISTS runs inside the pg_advisory_xact_lock transaction and that the read filters 'is_backfill IS NOT TRUE' (never '= FALSE') and survives a table created before the column existed.

</details>

### Phase 4 — Connect the volume check to real runs

Technical ID: `wire-volume-check-into-runs` · Run entry points · interface · medium

**Goal** — Make real adops runs in stage and prod, both from the CLI and from the Server, evaluate volume_anomaly against the Environment's Warehouse history, with adops backfill marking only its rewound table.

**Why** — Until the CLI and the Server give run_pipeline the real history store and the backfill table name, the new Check never runs outside tests.

**Changes**

- In run_in_environment, pass load_baseline=build_load_history_store(...) for stage and prod, and backfill_table=rewind.table when rewind is set. The Server calls run_in_environment without a rewind, so it gets the Check with no backfill marker.
- Add unit tests: a stage run gets a baseline reader, a dev run gets none, and adops backfill passes its table name as backfill_table.
- Pass backfill table name (CursorRewind.table -> run_pipeline backfill_table) through src/adops/interface/run_command.py, which drops it today.

**Files / areas**

- src/adops/interface/run_command.py
- tests/unit/interface/test_run_command.py
- tests/unit/interface/test_backfill_command.py
- tests/unit/interface/test_server.py (Its fake run_pipeline at line 632 declares explicit keyword-only parameters (records, deploy, load_history, telemetry, resume_from, segment); once run_in_environment passes load_baseline and backfill_table it raises TypeError, so the fake must accept the new keywords)

**How to verify**

- **Stage/prod CLI and Server runs pass the Warehouse history as the Load Baseline** — A test in tests/unit/interface/test_run_command.py runs 'adops run --env stage' with run_pipeline captured and asserts kwargs['load_baseline'] is kwargs['load_history'] (the same object)
- **adops backfill passes its table as backfill_table, and only that table is marked** — In tests/unit/interface/test_backfill_command.py, 'adops backfill shop_sync orders --from 2026-03-01 --env stage' produces Load Records where only table 'orders' has backfill True (or, if test_backfill_command.py only captures run calls, the Load Record assertion lives in tests/unit/interface/test_run_command.py through run_in_environment with a rewind)
- **Unit coverage and lint stay green without weakening existing tests** — uv run pytest tests/unit --cov --cov-report=term-missing reports 100% with ADOPS_TEST_POSTGRES_DSN set

**Done when** — run_in_environment passes the Warehouse load history as the Load Baseline reader for stage and prod, and the backfill table name for adops backfill, proven by unit tests. Every check under *How to verify* passes its bar.

**Depends on** — Halt stage/prod Sync Steps on volume anomalies, Add backfill column and history read to store

**Guards**

- g4: the new wiring branches (stage versus dev, with and without rewind) are unit-tested, so coverage stays at 100%
- g2: ruff check runs on the changed files
- g8: tests add no new pytest markers

<details><summary>Reference — rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| real-runs-get-the-reader | run_in_environment passes the same WarehouseLoadHistoryStore instance it already builds for load_history as load_baseline for stage and prod, and the Branch run path passes none. 10 = tests assert identity of the two arguments, the dev/Branch absence, and unchanged built_for/lock ordering; 8 = presence and absence asserted; below 7 = dev runs get a reader or stage runs do not. | A test in tests/unit/interface/test_run_command.py runs 'adops run --env stage' with run_pipeline captured and asserts kwargs['load_baseline'] is kwargs['load_history'] (the same object); A dev-run test and the existing 'test_a_branch_run_never_builds_a_load_history_store' still pass, and load_history.built_for has exactly one entry per stage run (the store is not built twice); The autouse InMemoryLoadHistory fake in tests/unit/interface/test_run_command.py implements recent_loaded_rows, so stage-run tests do not silently go through the read-failure path; The keyword-only fake run_pipeline in tests/unit/interface/test_server.py accepts the new load_baseline and backfill_table keywords, and a Server test asserts backfill_table is None for a scheduled run | run_in_environment calls build_load_history_store a second time for load_baseline, so the 'build load history' lock-order event is recorded twice and an existing lock-ordering assertion breaks or is loosened; The InMemoryLoadHistory fake lacks recent_loaded_rows, so every stage test passes only because the read fails with AttributeError and the Check passes, hiding a broken wiring; The new keywords break the explicit-signature fake run_pipeline in tests/unit/interface/test_server.py and it is fixed with **kwargs, dropping the assertion that the Server never sends a backfill table | 8 |
| backfill-marks-only-rewound-table | When rewind is set, run_in_environment passes backfill_table=rewind.table; the resulting Load Records mark only that table. 10 = tests/unit/interface/test_backfill_command.py asserts both the keyword and the recorded marks end to end through the real run_pipeline; 8 = the keyword is asserted with a captured run_pipeline; below 7 = backfill_table is never set from the CLI. | In tests/unit/interface/test_backfill_command.py, 'adops backfill shop_sync orders --from 2026-03-01 --env stage' produces Load Records where only table 'orders' has backfill True (or, if test_backfill_command.py only captures run calls, the Load Record assertion lives in tests/unit/interface/test_run_command.py through run_in_environment with a rewind); The history fake used there (installed via monkeypatch of build_load_history_store) implements recent_loaded_rows, and the test asserts orders has a SKIPPED volume_anomaly while other tables of the same Step have a non-skipped one; A plain 'adops run --env stage' test asserts backfill_table is None | backfill_table is passed only on the _run_sync call (the rewind) and not to run_pipeline, so the rewound table is judged and a 10x reload halts the backfill it was meant to allow; The test asserts the keyword on a captured run_pipeline but never checks the Load Records, so a load_records() bug marking every table goes unnoticed | 8 |
| gates-green-without-loosening | The wiring keeps 100% line and branch coverage and ruff clean, and no existing interface test is loosened to fit the new keywords. 10 = full unit suite and ruff pass and every touched fake keeps explicit keyword parameters; 8 = gates pass, one fake gains **kwargs with an explicit assertion kept; below 7 = coverage drops or an existing assertion is removed. | uv run pytest tests/unit --cov --cov-report=term-missing reports 100% with ADOPS_TEST_POSTGRES_DSN set; uv run ruff check passes; git diff shows no removed assert lines in tests/unit/interface/test_run_command.py or tests/unit/interface/test_server.py | The explicit-signature fake run_pipeline in test_server.py is changed to **kwargs and the assertion that the Server sends no backfill table is dropped; A new branch for rewind=None in run_in_environment is only reached by the e2e suite, so unit coverage falls to 99.9% | 8 |

Healer hint: If interface tests fail with TypeError or unexpected volume_anomaly lines, add recent_loaded_rows to the in-test history fakes and accept the new keywords in the explicit-signature fake run_pipeline in tests/unit/interface/test_server.py, passing the one store instance to both load_history and load_baseline.

</details>

### Phase 5 — Document the volume anomaly Check

Technical ID: `document-volume-anomaly-check` · Built-in Checks · cross-cutting · small

**Goal** — Write down the Volume Anomaly Check's rule, defaults, backfill behaviour and how to skip it, in the ADRs, glossary, README and promotion playbook.

**Why** — A false halt stops prod until someone adds a skip with a reason, and a halt does not undo the loaded rows; users and future engine authors need the confirmed rule written where they look.

**Changes**

- Write ADR-0021 'Volume anomaly Check over load history': median of last 10 qualifying loads, 10x multiplier, minimum history 5, 1,000-row floor on spikes, Full Refresh drop judged only at median >= 1,000, Incremental never halts on a drop, stage/prod only, only the rewound backfill table skipped and marked, a failed read passes, a halt does not roll back loaded rows. Add an 'Amended by ADR-0021' paragraph to ADR-0013.
- State in ADR-0021 the contract for future Sync engines: report rows_loaded per table as rows extracted in this load, never None for a LOADED table.
- Explain in ADR-0021 and promotion.md that after a legitimate step change in volume, the skip must stay in place until at least 6 of the last 10 LOADED records reflect the new volume, because halted loads record check_failed and never enter the baseline.
- Add GLOSSARY terms Volume Anomaly Check, Load Baseline, Spike, Drop and Backfill Load, and update Load Record with the backfill marker.
- List volume_anomaly with the built-in Checks in README.md. In docs/playbooks/promotion.md, show a skip_checks block with checks: [volume_anomaly] and a reason, and say a backfill skips it only for the reloaded table.
- Use made-up table names and row counts in all doc examples.

**Files / areas**

- docs/adr/0021-volume-anomaly-check-over-load-history.md
- docs/adr/0013-built-in-checks-on-every-sync.md
- GLOSSARY.md
- README.md
- docs/playbooks/promotion.md

**How to verify**

- **ADR-0021, ADR-0013, GLOSSARY, README and promotion playbook state the confirmed rule** — docs/adr/0021-volume-anomaly-check-over-load-history.md exists and contains the numbers 10 (multiplier and window), 5 (minimum history) and 1,000 (floor), and the phrases about backfill, failed read and no rollback
- **Docs pass the Identifier Guard with invented examples** — uv run python scripts/identifier_guard.py exits 0
- **Docs explain the baseline catch-up and the engine contract** — ADR-0021 or promotion.md says the skip stays until at least 6 of the last 10 LOADED loads reflect the new volume, and why (halted loads never enter the baseline)

**Done when** — docs/adr/0021-volume-anomaly-check-over-load-history.md plus updated ADR-0013, GLOSSARY.md, README.md and docs/playbooks/promotion.md stating the confirmed rule. Every check under *How to verify* passes its bar.

**Depends on** — Connect the volume check to real runs

**Guards**

- g1: doc examples use invented names and counts only; the staged docs pass scripts/identifier_guard.py --staged in the pre-commit hook
- g3: ADR, GLOSSARY.md, README.md and promotion.md pass uv run python scripts/identifier_guard.py

<details><summary>Reference — rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| docs-match-confirmed-rules | User docs state exactly the confirmed values and behaviour: median of the last 10 qualifying loads, 10x multiplier, minimum history 5, 1,000-row floor on spikes, Full Refresh drop judged only at median >= 1,000, Incremental never halts on a drop, stage/prod only with no dev/Branch result, only the rewound backfill table skipped and marked, a failed history read passes, and a halt does not roll back loaded rows. 10 = every value appears and a skip_checks YAML example with a reason is given; 8 = every value present, skip explained in prose only; below 7 = any value contradicts the code (for example a minimum history of 3). | docs/adr/0021-volume-anomaly-check-over-load-history.md exists and contains the numbers 10 (multiplier and window), 5 (minimum history) and 1,000 (floor), and the phrases about backfill, failed read and no rollback; docs/adr/0013-built-in-checks-on-every-sync.md has a new '**Amended by ADR-0021' paragraph next to the existing '**Amended by ADR-0017' one; GLOSSARY.md defines Volume Anomaly Check, Load Baseline, Spike, Drop and Backfill Load, and the existing '**Load Record**' entry mentions the backfill marker; README.md lists volume_anomaly with the built-in Checks, and docs/playbooks/promotion.md shows a skip_checks block with checks: [volume_anomaly] and a reason | The ADR copies the planning assumption 'minimum history 3' or 'drops judged when the median is above 0' instead of the user-confirmed 5 and >= 1,000; The docs say 'adops backfill runs skip the Check', implying the whole run skips it, when only the rewound table does; The playbook explains how to skip but not that a halt leaves the anomalous rows loaded, so a user assumes the load was rolled back | 8 |
| identifier-guard-clean | Every changed doc passes the Identifier Guard, and examples use invented table names and counts. 10 = guard passes and no example matches a real demo or soak value; 8 = guard passes; below 7 = guard fails or is bypassed. | uv run python scripts/identifier_guard.py exits 0; The commit was made without --no-verify (the pre-commit hook ran) | An example halt message is pasted from a real soak run log and includes a hostname; The guard fails on a .env value copied into a skip example and the commit uses --no-verify | 8 |
| upgrade-and-engine-guidance | The docs tell users how long a skip must stay after a legitimate volume change, and tell engine authors what rows_loaded must mean. 10 = both stated with a worked made-up example; 8 = both stated in prose; below 7 = either missing. | ADR-0021 or promotion.md says the skip stays until at least 6 of the last 10 LOADED loads reflect the new volume, and why (halted loads never enter the baseline); ADR-0021 states that a Sync engine reports rows_loaded per table as rows extracted in this load and never None for a LOADED table | The playbook says 'remove the skip after the next run', so the next run halts again because the baseline still holds the old volume; The engine contract is phrased as 'rows in the table', which contradicts how dlt counts Incremental loads | 7 |

Healer hint: If doc criteria fail, compare every number in ADR-0021 with the constants in src/adops/domain/checks.py and the confirmed assumptions; never copy the planning-time minimum of 3 or 'median > 0'.

</details>

### Phase 6 — Test a volume spike halting the Postgres Server

Technical ID: `volume-anomaly-server-e2e` · Server end-to-end proof · cross-cutting · small

**Goal** — Prove end to end on the Postgres Server that a load far above a table's history halts the Sync Step and skips every later Step. Keep the test inside the CI job's remaining time budget.

**Why** — Unit tests use fakes, so only a real Server run shows that the history read, the migration and the halt work together in a scheduled stage run. The Postgres e2e job has about 4 minutes left of its 20-minute limit, so the case must build history by seeding rows, not by waiting for many scheduled runs.

**Changes**

- Add a test parametrized demo=['postgres'] that uses the existing `server` fixture (stage, every-minute schedule), next to the freshness case.
- After the first scheduled success, INSERT 5 LOADED, non-backfill Load Records for pipeline shop_sync (the e2e PIPELINE constant, the demo YAML name), environment stage, step sync_shop, table customers (rows_loaded 20) into adops._adops_load_history.
- Insert at least 1,200 extra rows into the Source customers table (Full Refresh, 20 seeded rows), so the next load is at least 1,000 rows and more than 10x the median.
- Wait for the next scheduled run, with one wait capped at about 120 s. Assert that sync_shop is check_failed with a volume_anomaly message naming customers, that transform_shop and reverse_sync_customer_stats are skipped, and that the new Load Record outcome is check_failed.
- Print the test's duration, and confirm that the Postgres matrix job still finishes under 20 minutes in CI.

**Files / areas**

- tests/e2e/test_server.py
- .github/workflows/ci.yml (Conditional, user-confirmed: if the Postgres e2e matrix job runs past timeout-minutes 20 (line 82) with the new case, raise that job's timeout-minutes)

**How to verify**

- **A seeded history plus a 1,000+ row spike halts sync_shop on the Postgres Server** — tests/e2e/test_server.py has a test decorated @pytest.mark.parametrize('demo', ['postgres'], indirect=True) that inserts exactly 5 rows into adops._adops_load_history with pipeline 'shop_sync', environment 'stage', outcome 'loaded', step 'sync_shop', table_name 'customers', rows_loaded 20 and is_backfill false or NULL
- **The case fits the Postgres e2e job's time limit with one capped wait** — The test contains no loop that waits for more than one scheduled run before the spike, and its halt wait has an explicit deadline of at most about 120 s that fails with the daemon log tail
- **The spike case leaves the other Server e2e cases unaffected** — The full Postgres selection (-k 'test_server and postgres') passes in one CI run, and the fixture stops the schedule after the halt

**Done when** — A passing Postgres-only Server e2e test in tests/e2e/test_server.py, in which a seeded customers history plus a spike of at least 1,000 rows halts sync_shop and skips the later Steps. Every check under *How to verify* passes its bar.

**Depends on** — Connect the volume check to real runs

**Guards**

- g6: history is seeded, never built from minute ticks, with one capped wait, so the Postgres e2e job stays under timeout-minutes 20; the existing DuckDB and Postgres cases are unaffected because no demo load reaches 1,000 rows
- g8: uses only the registered e2e marker

<details><summary>Reference — rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| spike-halts-scheduled-run | The e2e test, parametrized to demo 'postgres' only and using the existing `server` fixture, seeds 5 LOADED non-backfill Load Records (rows_loaded 20) for shop_sync/sync_shop/customers, adds enough Source rows that the next load is >= 1,000 and > 10x the median, and asserts the next scheduled run halts. 10 = the asserts cover Step status, the message naming customers and the numbers, the skipped later Steps, and the new Load Record outcome; 8 = all but the message numbers; below 7 = the test only asserts the Dagster run failed. | tests/e2e/test_server.py has a test decorated @pytest.mark.parametrize('demo', ['postgres'], indirect=True) that inserts exactly 5 rows into adops._adops_load_history with pipeline 'shop_sync', environment 'stage', outcome 'loaded', step 'sync_shop', table_name 'customers', rows_loaded 20 and is_backfill false or NULL; The test asserts the newest Load Record for sync_shop/customers has outcome 'check_failed' (StepStatus.CHECK_FAILED) and that transform_shop and reverse_sync_customer_stats were reported 'skipped' or have no 'loaded'/'passed' record in that run; The test asserts a volume_anomaly failure message naming customers (read from the run's step error, check metadata or logs); uv run pytest tests/e2e -m e2e -k 'test_server and postgres' passes locally or in CI, and the test is not selected by the DuckDB matrix entry | The test waits with the existing wait_for_scheduled_success, which calls pytest.fail as soon as it sees a FAILURE run, so the expected halt makes the test fail; The test picks up a scheduled run that started before the extra Source rows were inserted, sees a 20-row load pass, and times out or asserts on the wrong run; The seeded rows use pipeline 'shop' (the unit-test fixture name) while the Server writes Load Records under 'shop_sync', so the read finds fewer than 5 qualifying loads and the spike passes as 'too little history' | 8 |
| ci-time-budget | History is seeded, never built from minute ticks; there is one wait for the halted run capped at about 120 s; the test prints its duration; and the Postgres matrix job still finishes within its timeout. Per the user-confirmed rule, if the job exceeds 20 minutes, timeout-minutes in .github/workflows/ci.yml is raised rather than the test being weakened. 10 = duration printed and the CI job's elapsed time is shown under its timeout; 8 = duration printed, CI time not shown; below 7 = the test loops over several scheduled runs to build history. | The test contains no loop that waits for more than one scheduled run before the spike, and its halt wait has an explicit deadline of at most about 120 s that fails with the daemon log tail; The test prints a line like 'volume anomaly case [postgres] took Ns' in a finally block, matching the freshness case's pattern; The Postgres e2e job in the CI run for this change finishes under its timeout-minutes (20 today in .github/workflows/ci.yml); if it does not, that job's timeout-minutes is raised in the same change | The halt wait reuses SCHEDULED_RUN_DEADLINE_SECONDS, which may be several minutes, so a missed halt burns the rest of the job budget and the whole matrix entry times out; The job runs 21 minutes and the fix is to mark the test skip-in-CI instead of raising the timeout as the user confirmed | 7 |
| no-cross-test-leakage | The seeded history and the extra Source rows do not leak into other e2e cases (each case uses its own `server` fixture instance or cleans up), and no existing DuckDB or Postgres case reaches a 1,000-row load. 10 = the test cleans its Source rows and seeded records in a finally block and the full Postgres selection passes in one CI run; 8 = full selection passes; below 7 = another case fails after this one runs. | The full Postgres selection (-k 'test_server and postgres') passes in one CI run, and the fixture stops the schedule after the halt; The schedule is stopped or the Server torn down by the fixture after the halt, so no further ticks keep failing while later cases start | The `server` fixture is module-scoped in a later refactor, the 1,220-row customers table stays, and the freshness case's next run halts on a drop or spike; The test leaves the schedule running after the halt, and every minute a new CHECK_FAILED run writes Load Records that a later case counts | 7 |

Healer hint: If the e2e case fails on 'no scheduled shop_sync run succeeded', replace wait_for_scheduled_success with a wait for the first run started after the Source insert that ends FAILURE, ignoring runs already seen, capped at about 120 s.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| built-in Check listing and evaluation | Built-in Sync Checks are listed in CHECKS_BY_MODE (checks.py:43-59), split into PREFLIGHT_CHECKS and post-load rules in _LOAD_RULES (checks.py:280-286), which take only LoadFacts. evaluate_load_checks (checks.py:153-157) runs table.applicable_checks() minus preflight through _LOAD_RULES. Skip handling is in _evaluate (checks.py:190-217): CheckStatus.SKIPPED with '<table>: <check> skipped — <reason>'. | src/adops/domain/checks.py | volume_anomaly needs past row counts + mode + this load's count; give it its own pure evaluate function (e.g. evaluate_volume_check(table, rows_loaded, baseline)) reusing _evaluate for skips. No clock. |
| conflict: adding VOLUME_ANOMALY to CHECKS_BY_MODE breaks evaluate_load_checks | evaluate_load_checks indexes _LOAD_RULES for every non-preflight applicable Check, so adding the name to CHECKS_BY_MODE raises KeyError (in dev too). SyncTable._unknown_skipped_checks (pipeline.py:161-181) accepts a skip only for names in applicable_checks() or declared Checks. | src/adops/domain/pipeline.py | Add VOLUME_ANOMALY to CHECKS_BY_MODE and exclude a new HISTORY_CHECKS tuple from evaluate_load_checks like PREFLIGHT_CHECKS; update tests/unit/domain/test_pipeline.py:205-228 (exact applicable_checks tuples). |
| where Checks run | PlannedStep.__call__ (run_pipeline.py:328-359): preflight -> preflight Checks -> _raise_if_failed -> sync.sync -> per table evaluate_load_checks + evaluate_declared_checks -> _raise_if_failed(self.name, checks, result.rows_loaded) -> save schema snapshots. PlannedStep has no history access; it has the environment string. _build_plan (run_pipeline.py:933-987) builds PlannedStep positionally. | src/adops/application/run_pipeline.py | Inject a history reader + backfill marker into PlannedStep via _build_plan only when saves_stage_fingerprint(environment); evaluate volume_anomaly after the load using result.rows_loaded[table], before _raise_if_failed, so a failure becomes CHECK_FAILED and later Steps skip. |
| history read error handling | PlannedStep._guard (run_pipeline.py:427-441) maps WarehouseUnreachable to retryable WarehouseUnreachableError and other errors to SyncFailedError; both fail the Step. A Step can only return StepOutcome.notes (ports.py:281-285); RunResult.problems is set only in _recording_loads after the run. | src/adops/application/run_pipeline.py | A failed history read must not use _guard: catch it, pass the Check with a type-only message/note, never fail or retry the Step; unit-test the branch. |
| CheckFailedError family | CheckFailedError(StepError) lives in application/run_pipeline.py:115-122 (not domain/errors.py), message 'Step <step>: Checks failed: ...'. Subclass EmptySourceTableError (125-129). run_step (601-622) maps CheckFailedError to StepStatus.CHECK_FAILED. RETRYABLE_ERRORS matches exact type (150). | src/adops/application/run_pipeline.py | Define VolumeAnomalyError(CheckFailedError) next to EmptySourceTableError; message has table, count, median, threshold — numbers only. Never retried. |
| needs: rows_loaded per Sync table | present. DltSync is the only Sync engine (postgres/mysql/mssql/sqlite Sources). rows_loaded = dlt last_normalize_info.row_counts, 0 when missing (dlt_sync.py:312-339): rows extracted this run. Full Refresh ~ all Source rows; Incremental = rows since cursor (inserts+updates). SyncResult.rows_loaded never None; LoadRecord.rows_loaded is int\|None, None only on FAILED/preflight failure. LOADED always has an int. | src/adops/infrastructure/dlt_sync.py | Rule input is rows_loaded; reader filters NULL rows. Pending-package replays are not counted in this run. |
| conflict: PyAirbyte and Mongo engines do not exist | No PyAirbyte or Mongo code in src/. | docs/roadmaps/agentic-dataops/MAP.md | Drop the per-engine risk; docs say future engines must report rows_loaded the same way. |
| _adops_load_history schema and writer | WarehouseLoadHistoryStore.record (load_history_store.py:49-57) runs create_adops_tables(client, {LOAD_HISTORY_TABLE: LOAD_HISTORY_COLUMNS}) then INSERTs 10 columns (run_id, pipeline, environment, step, step_kind, table_name, outcome, started_at, finished_at, rows_loaded) in one transaction; errors -> WarehouseUnreachable. No PK, no index. | src/adops/infrastructure/load_history_store.py | Add backfill column to LOAD_HISTORY_COLUMNS, COLUMNS and INSERT; existing Warehouses need a migration since CREATE TABLE IF NOT EXISTS adds no columns. |
| needs: idempotent column migration | missing. create_adops_tables (warehouse_schemas.py:50-70) only CREATE SCHEMA / CREATE TABLE IF NOT EXISTS, under pg_advisory_xact_lock on Postgres, no lock on DuckDB. No adops table was ever ALTERed. duckdb 1.5.6 and Postgres both support ALTER TABLE ... ADD COLUMN IF NOT EXISTS. | src/adops/infrastructure/warehouse_schemas.py | Add an ensure-columns step (ADD COLUMN IF NOT EXISTS <col> BOOLEAN) under the same lock; test on both Warehouses against an old-shape table; old rows NULL = non-backfill. Reader must cope with a missing column or migrate first. |
| needs: a read port for load history | missing. LoadHistory port (ports.py:359-361) is write-only. Precedent reader: LastLoadedReader.last_loaded(pipeline, tables) (ports.py:196-200) in WarehouseFreshnessStore (freshness_state_store.py:43-44, 91-106): WHERE pipeline AND step_kind='sync' AND outcome=LOADED AND finished_at IS NOT NULL; returns {} when the table doesn't exist (_table_exists). otel_export reads only in-memory LoadRecords. | src/adops/application/ports.py | Add a separate Protocol, e.g. LoadBaselineReader.recent_loaded_rows(pipeline, step, table, limit) -> newest-first rows_loaded of LOADED, non-backfill, non-NULL records; implement in infrastructure with scratch_client; _table_exists guard; fake in tests/unit/application/fakes.py near FakeLoadHistory (294-304) and FakeLastLoadedReader (528). |
| needs: backfill marker reaching run_pipeline and Load Record | missing. backfill_command.backfill (backfill_command.py:26-58) builds CursorRewind(table, start) (infrastructure type, dlt_sync.py:190-195), passed via run_one/run_project/_run_and_log/_run_project/run_in_environment (run_command.py:521-894) to _run_sync -> DltSync(rewind=...). run_pipeline() has no backfill parameter; LoadRecord has no backfill field. Backfill is CLI only. | src/adops/interface/backfill_command.py | Add a framework-free marker to run_pipeline (e.g. backfill_table: str \| None), derived from rewind in run_in_environment; use it to skip volume_anomaly and set a new trailing defaulted LoadRecord field in load_records(). LoadRecord is built positionally in 7 files, so the default keeps them compiling. |
| needs: decision on backfill scope | unknown. A backfill runs the whole Pipeline from Step 1; only the named table's cursor is rewound. | docs/playbooks/promotion.md | Narrowest correct: skip the Check and mark only the rewound table's record (user decision pending). |
| needs: Load Record outcome values | present. load_records (run_pipeline.py:757-793) writes no record for UNCHANGED, DEFERRED, PASSED_EARLIER. Sync outcome LOADED when Step PASSED, else failed/check_failed/skipped. Records are written once after the run in _recording_loads (729-746), so a run never reads its own records. | src/adops/application/run_pipeline.py | Filter outcome='loaded'; a volume_anomaly halt writes check_failed and never poisons the baseline. |
| needs: stage/prod gating helper | present. saves_stage_fingerprint(env) (branch_environment.py:12, 50-51) is true only for stage/prod; Branch br_* and dev excluded; run_pipeline uses it for history recording (run_pipeline.py:710). | src/adops/domain/branch_environment.py | Gate reader injection and Check evaluation on it; dev/Branch emit no volume_anomaly result. |
| guard g7: connector tests assert exact Check lists in dev | tests/connectors/test_checks_and_breaking_changes.py:12-42 asserts the exact (check, status) list per table after a dev run. | tests/connectors/test_checks_and_breaking_changes.py | If dev emits no volume_anomaly result, connector jobs stay green unchanged; otherwise update these lists in the same phase. |
| Step Fingerprint unaffected | present. canonical_step_json = json.dumps(step.model_dump(mode='json')) (branch_environment.py:110-111); CHECKS_BY_MODE is not a model field. skip_checks is a field. stale_after excluded via Field(exclude=True) (pipeline.py:123-125). | src/adops/domain/branch_environment.py | No upgrade-time rerun; add no SyncTable field; optional regression test. |
| skip_checks requires a reason | present. SkipChecks (checks.py:71-84) requires names and a non-blank reason; validate_command._skipped_checks (validate_command.py:204-223) lists skips. | src/adops/interface/validate_command.py | Only need volume_anomaly as an accepted skip name; add unit cases with/without reason. |
| needs: zero/small median and minimum history rule | unknown. Demo orders is Incremental; with static Source data each later stage tick loads 0 rows, so its median is 0 and a 1-row floor would halt any load of >10 rows. Soak adds Source rows every minute (scripts/soak/source_writer.sh). | src/adops/templates/demo/pipelines/shop_sync.yaml | Domain rule must state zero-median behaviour and minimum history as named constants with tests; ADR/GLOSSARY text; ensure existing every-minute Server e2e cases cannot trip it. |
| precedent: in-Step Warehouse read | PlannedStep already reads the Warehouse in a Step (snapshot_store.load, applied_record_ids, run_pipeline.py:366-371, 390-392) on scratch connections; Dagster runs Steps in-process (dagster_orchestrator.py:84-99). | src/adops/infrastructure/dagster_orchestrator.py | A history read after the load is not a new DuckDB pattern; open/close a scratch_client per call. |
| needs: Postgres Server e2e template and time budget | present. Freshness case tests/e2e/test_server.py:730-757, parametrize demo=['postgres'], `server` fixture (stage, every-minute schedule, test_server.py:146-178), wait_for_scheduled_success 240 s. CI selects -k 'test_server and postgres' (ci.yml:84-99). Last CI: Postgres job 16m03s of 20 min. | tests/e2e/test_server.py | ~4 min left: don't build history from minute ticks. Seed LOADED rows into adops._adops_load_history directly or run a few quick 'adops run --env stage' via compose run, then insert >10x customers rows (Full Refresh, 20 seeded rows, seed/01_shop.sql:23-27; 181+ extra rows). Assert sync_shop check_failed and transform_shop, reverse_sync_customer_stats skipped. Print duration. |
| guard g6: existing e2e cases | test_demo_sync stage runs load stage only a few times (<3 qualifying records before any insert); backfill goes via adops backfill; test_server cases insert no Source rows. | tests/e2e/test_demo_sync.py | With minimum history >=3 and backfill skip, existing e2e stays green; recheck if those numbers change. |
| guard g4: 100% coverage | test_load_history_store.py tests the store on DuckDB and Postgres (SELECT_ALL lists 10 columns, lines 23-27); test_run_pipeline.py uses FakeLoadHistory (~2659); postgres_warehouse fixture tests/unit/conftest.py:173. | tests/unit/infrastructure/test_load_history_store.py | Unit-test reader on both Warehouses, missing table/column, migration, reader failure, backfill plumbing; update SELECT_ALL and _as_record. |
| guard g11: purity and no clock reads | test_domain_purity.py allows only stdlib minus os/sys/io/pathlib/random/time/subprocess/socket/sqlite3, plus pydantic, yaml, adops.domain; bans now/utcnow/today. | tests/unit/domain/test_domain_purity.py | Rule uses statistics.median/plain arithmetic; ordering in adapter SQL; Protocol in application/ports.py; SQL in infrastructure. |
| other Load Record consumers | otel_export uses outcome/step/step_kind/table labels and rows_loaded (otel_export.py:138-162); scripts/soak scripts SELECT * / named columns. | src/adops/infrastructure/otel_export.py | No change needed for an extra nullable column; defaulted LoadRecord field keeps positional calls working. |
| Server retry and resume | Only SourceUnreachableError/WarehouseUnreachableError retried; resume marks earlier Steps PASSED_EARLIER; server.py:209 never passes a rewind. | src/adops/interface/server.py | No extra code; one unit assertion VolumeAnomalyError is not retryable. |
| docs listing built-in Checks | ADR-0013 lists built-in Sync Checks (has an 'Amended by ADR-0017' paragraph); GLOSSARY.md Check (121-122), Loaded (234-236), Load Record (238-240); README.md:132-133; docs/playbooks/promotion.md:434-454 'Backfill one table'; site/index.html:51-52,140 list check kinds. No template Skill names built-in Checks. Highest ADR is 0020. | docs/adr/0013-built-in-checks-on-every-sync.md | New ADR-0021 or ADR-0013 amendment; GLOSSARY terms; promotion.md backfill/skip text; site optional; no Skill edit (g12). |
| guard g1/g3: Identifier Guard | docs/**, *.md, site/** pass scripts/identifier_guard.py. | scripts/identifier_guard.py | Doc examples use made-up counts/names only. |
| guard g10: site deploy | site/index.html changes deploy on push to main. | site/index.html | Keep site wording change optional and small; no tags (g9). |

## Repo guards this plan works under

| Id | Enforces | When | Defined in | Phases |
|---|---|---|---|---|
| g1 | Blocks commits whose staged docs/**/*.md/json, *.md or site text contain IPv4s, EC2/compute hostnames, 12-digit AWS account ids, or values from git-ignored .env files | pre-commit | .githooks/pre-commit -> scripts/identifier_guard.py | 5 |
| g2 | ruff check passes (E,F,W,I,B,UP; line-length 100; py312) | on pull request / push to main | .github/workflows/ci.yml (job unit) | 1, 2, 3, 4 |
| g3 | Identifier Guard passes on all tracked in-scope files | on pull request / push to main | .github/workflows/ci.yml (job unit) | 5 |
| g4 | tests/unit pass with 100% line+branch coverage of adops (fail_under=100; only 'if TYPE_CHECKING:' excluded), with a Postgres service at ADOPS_TEST_POSTGRES_DSN | on pull request / push to main | .github/workflows/ci.yml (job unit) + pyproject.toml [tool.coverage] | 1, 2, 3, 4 |
| g5 | Built wheel contains every listed demo/plain/server/github template file | on pull request / push to main | .github/workflows/ci.yml (job unit) | all (repo-wide) or none |
| g6 | Docker e2e (sync + Server on DuckDB; Server on Postgres) passes, each job within timeout-minutes 20 | on pull request / push to main | .github/workflows/ci.yml (job e2e, 2-entry matrix) | 6 |
| g7 | Connector Test Suite passes on MySQL 8.4, MariaDB 11.4 and SQL Server 2022 | on pull request / push to main | .github/workflows/ci.yml (connector-mysql, connector-mssql) | 2 |
| g8 | --strict-markers: only the registered e2e marker may be used | on test run | pyproject.toml [tool.pytest.ini_options] | 1, 2, 3, 4, 6 |
| g9 | Pushing a v* tag publishes adops to PyPI; phases must not create or push tags | push of a v* tag | .github/workflows/release.yml | all (repo-wide) or none |
| g10 | Builds site/ via scripts/build_site.py and deploys to GitHub Pages | push to main | .github/workflows/pages.yml | all (repo-wide) or none |
| g11 | Domain and application layers import no framework (dlt, dagster, typer, os.environ) | on unit tests | decisions.md (h1) + tests/unit/domain/test_domain_purity.py | 1, 2 |
| g12 | Skills are byte-identical in demo and plain templates and never quote banned commands (git add -A, --env stage/prod, gh release) | on unit tests | decisions.md (h15) | all (repo-wide) or none |

## Out of Scope

- Volume Checks on dbt models or Reverse Sync results — user confirmed Sync tables only; Reverse Sync already has max_change.
- Per-table tuning of the multiplier, window or minimum history in YAML — skipping with a reason is the only override this horizon (YAGNI).
- Statistical methods beyond the median multiple (z-score, seasonality, ML).
- Volume-anomaly Checks that use OTel metric history (deferred in h22).
- Retention or pruning of _adops_load_history (deferred in h21).
- A CLI/MCP view of load history or anomaly verdicts (deferred in h21).
- Rolling back or quarantining the anomalous load.
- Evaluating the Check in dev or Branch Environments — no Load Records there.
- Alerting beyond the existing failed-run path.
- A DuckDB Server e2e case — proof is unit tests plus one Postgres Server e2e case.
- Site (site/index.html) wording listing volume_anomaly: YAGNI 'not needed now'; deploys on push (g10).

## Success Criteria

- All of these hold. (1) A pure domain rule evaluate_volume_check halts a load when rows_loaded >= 1,000 and > 10x the median of the last 10 qualifying loads (both modes), or, for Full Refresh only and only when the median >= 1,000, when rows_loaded < median/10; fewer than 5 qualifying loads or a None count passes. (2) It runs by default for every Sync table in stage and prod only; dev and Branch runs emit no volume_anomaly result. A failure raises VolumeAnomalyError (a CheckFailedError), is never retried, and skips every later Step. (3) A table can skip it with skip_checks plus a written reason. (4) In an adops backfill run only the rewound table skips the Check and has its Load Record marked backfill; other tables are checked and count normally. Backfill-marked, non-LOADED and NULL-count records never enter the baseline. (5) A failed history read passes with a type-only message and never fails or retries the Step. (6) Existing _adops_load_history tables gain a nullable is_backfill column idempotently, keeping every row, and reads work before the migration. (7) Unit tests keep 100% line and branch coverage; one Postgres Server e2e case seeds 5 history rows, injects a spike of 1,000+ rows and shows sync_shop check_failed with later Steps skipped. (8) ADR-0021, ADR-0013, GLOSSARY, README and the promotion playbook describe the confirmed rule.
- Add the volume anomaly Check rule: evaluate_volume_check in src/adops/domain/checks.py, with VOLUME_ANOMALY in CHECKS_BY_MODE, excluded from evaluate_load_checks, and covered at 100% line and branch coverage by unit tests.
- Halt stage/prod Sync Steps on volume anomalies: run_pipeline with a LoadBaselineReader port that halts a stage/prod Sync Step with VolumeAnomalyError on a Volume Anomaly. Every branch is proven by unit tests using FakeLoadBaselineReader.
- Add backfill column and history read to store: WarehouseLoadHistoryStore with an is_backfill column, an idempotent migration and recent_loaded_rows, tested on both DuckDB and Postgres.
- Connect the volume check to real runs: run_in_environment passes the Warehouse load history as the Load Baseline reader for stage and prod, and the backfill table name for adops backfill, proven by unit tests.
- Document the volume anomaly Check: docs/adr/0021-volume-anomaly-check-over-load-history.md plus updated ADR-0013, GLOSSARY.md, README.md and docs/playbooks/promotion.md stating the confirmed rule.
- Test a volume spike halting the Postgres Server: A passing Postgres-only Server e2e test in tests/e2e/test_server.py, in which a seeded customers history plus a spike of at least 1,000 rows halts sync_shop and skips the later Steps.

## Alignment Preview

The user accepted the first preview, with no redirect. Three concerns were raised. (1) The e2e seeds history rows instead of real loads: the user confirmed this. (2) The first read after an upgrade hits a table without the is_backfill column: folded into Phase 3. (3) The e2e time budget: the user confirmed the job's timeout is raised if needed.

## Quality Gate

Full path, one iteration. Critic: 0 blockers, 3 majors, 7 minors; 0 discarded on evidence; no verification call. The 3 majors were healed by the orchestrator as direct edits, with no healer call. (1) The e2e seeded pipeline name is fixed from `shop` to `shop_sync`; the repo shows `name: shop_sync`. (2) successCriteria[0] is rewritten to the user-confirmed rules. (3) The wiring-plus-docs phase is split in two, which the user confirmed. Minor fixes: placeholder glossary terms replaced, duplicate deferred entries removed, the e2e leakage and backfill test criteria made checkable, and the backfill-marker ownership noted. Accepted debt: the rest of the minor notes. Verdict: passed after healing.

## Cost

Agent calls: 8 (memory brief, Stage 1, Discovery, Stage 3, preview concerns, Stage 4, critic; healer replaced by direct edits) against a budget of 9–11. No stage overran.

## Full analysis

**Domain shape:** business — A DataOps rule a data engineer recognizes, extending the existing built-in Check domain (ADR-0013).

| Term | Definition |
|---|---|
| Volume Anomaly Check | Built-in, skippable Check volume_anomaly on every stage/prod Sync table; fails when this load's row count is above 10x, or (Full Refresh only) below 1/10, of the Load Baseline median. |
| Load Baseline | Row counts of a table's last 10 LOADED, non-backfill Load Records in the same Environment's adops._adops_load_history. |
| Load Record | One row in adops._adops_load_history per Step per stage/prod run (per table for Sync), with run_id, outcome, times, rows_loaded and now a backfill marker. |
| Spike | A load above 10x the Load Baseline median; halts Incremental and Full Refresh tables. |
| Drop | A load below 1/10 of the median; halts only Full Refresh tables. |
| Backfill Load | A load made by adops backfill; its Volume Anomaly Check is skipped and its Load Record never enters the Load Baseline. |
| Skip Reason | The written reason a skip_checks entry must give to switch off a built-in Check. |
| Halt | A failed Check raises a CheckFailedError; the Step and every later Step stop and forget saved fingerprints. |
| Load History | The adops._adops_load_history table of Load Records in each stage/prod Warehouse, read to build the Load Baseline. |
| Run entry points | The CLI and Server code that starts a Pipeline run in an Environment (run_in_environment). |

**Assumptions**

- confirmed: Sync tables only (not dbt models)
- confirmed: on by default for every Sync table in stage/prod, skippable per table with a written reason like other built-in Checks
- confirmed: rule = a multiple of the median of recent loads (e.g. halt if > 10x or < 1/10 of the last 10 loads' median)
- confirmed: incremental tables halt only on a spike, full-refresh tables halt on a spike or a drop
- confirmed: adops backfill runs skip the check automatically and backfill loads are kept out of the history baseline
- confirmed: proof = unit tests + one Postgres Server e2e case
- The measured count is LoadRecord.rows_loaded, which already exists. For Incremental tables it is the rows this load merged; for Full Refresh it is the table's rows after the load. The adapter only measures; the verdict is a pure domain rule (decision 2026-11-17 h1).
- The baseline is the last 10 LOADED, non-backfill Load Records for the same pipeline + environment + step + table, ordered by finished_at. Records from a different Environment never mix, since each Environment has its own Warehouse.
- With fewer than a minimum number of qualifying loads (assumed 3), the Check passes. A brand-new table cannot halt on its first loads.
- A zero or near-zero median is handled explicitly so it can never divide by zero or give a hair-trigger. Assumed: if the median is 0, a spike is judged against a floor of 1 row, and Full Refresh drops are only judged when the median is above 0. The planner may refine this, but must state it in the domain rule.
- The multiplier (10) and window (10) are built-in defaults, held as constants in the domain. No per-table tuning key is added this horizon; skipping is the only per-table override.
- The backfill marker is a new nullable column (for example is_backfill BOOLEAN) on _adops_load_history. It is added with an idempotent ALTER/ADD COLUMN in create_adops_tables, and old rows count as non-backfill.
- The Check runs after the load, like row_count_matches/no_row_loss. A halted load's data stays in the Warehouse, and its Load Record carries the failed Step status, not LOADED. So it does not poison the baseline, and the next run compares against the earlier good history.
- Like other Check failures, a volume_anomaly halt makes the Step and every later Step forget their saved fingerprints (decision 2026-11-28 h19), so the next deploy reruns from that Step.
- Reading history goes through the LoadHistory port (application/ports.py), extended with a read method. Domain/application import no framework (decision 2026-11-17 h1), and 'now' is never read in domain code.
- Adding the Check name to a table's built-in set does not change its Step Fingerprint unless skip_checks text changes, which follows the existing skip_checks behaviour. The Check must not by itself force a rerun of every Sync Step on the first deploy after upgrading.
- confirmed: only the rewound table of an adops backfill run skips volume_anomaly and is marked backfill
- confirmed: loads under 1,000 rows never halt; Full Refresh drop judged only when median >= 1,000; minimum history 5
- confirmed: e2e seeds 5 history rows directly instead of real loads
- confirmed: if the Postgres e2e job exceeds 20 minutes, raise its timeout-minutes rather than weaken the test
- confirmed: a failed history read passes with a type-only message
- confirmed: decision recorded as new ADR-0021 plus an amendment note on ADR-0013

**Risks**

- If a failed write to _adops_load_history never fails the run (decision h21), history can be sparse or missing. The Check must then pass (too little history) instead of erroring, and a read failure must not become a false halt. Assumed to pass, with a type-only problem line.
- The migration adds a column to an existing _adops_load_history on live stage/prod Warehouses (Postgres and DuckDB). A non-idempotent ALTER, or a DuckDB single-writer clash, could break deploys after an upgrade.
- Bursty incremental tables could get false halts at 10x; a false halt stops prod until someone adds a skip. Docs must say how to skip, with a reason.
- rows_loaded meaning differs between Full Refresh (total rows) and Incremental (merged rows), and maybe between engines (dlt vs PyAirbyte vs SQL Sources). If an engine reports None, the Check must pass on None and stay consistent per table.
- A halted run still leaves the anomalous rows loaded, because Checks run after the load. Docs must say it halts later Steps; it does not roll back.
- Retries: PASSED_EARLIER Steps must not be re-judged; a volume_anomaly failure must not be retried (only Source/Warehouse unreachable are, decision h7).
- Concurrency: parallel Run Slots on Postgres (h24) read/write load history at once; each reads only its own pipeline+table rows, and validate refuses two Pipelines syncing the same source+table.
- The e2e case must build history then inject a spike; it could push the Postgres matrix job past its 20-minute timeout if not kept small.
