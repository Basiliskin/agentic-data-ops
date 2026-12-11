# Horizon 44 — Heavy reads part 2: safe loading for heavy tables

## 🎯 What are we trying to achieve?

Large tables (the ones horizon 43 marks as heavy) should never leave a half-loaded or bad table in the Warehouse. Each heavy Full Refresh loads into a hidden copy first. Every check runs on that copy, and only then does one all-or-nothing database transaction (the **Swap**) make the new rows visible. If anything fails, yesterday's table stays as it was. On a DuckDB Warehouse, the load is refused before any row is read when the disk is too small. Heavy MongoDB collections are read in batches, so memory stays bounded. Small tables load exactly as today.

## 🧠 Why does this change need to happen?

Today a load replaces the visible table first, and the data checks run afterwards, so a failed check leaves bad data live. On DuckDB, dlt (the load library) deletes the old rows before inserting the new ones, so a crash mid-load leaves an empty or half-filled table. MongoDB loads keep the whole collection in memory. Nothing checks free disk before a big DuckDB load.

## At a glance

- **Phases:** 6
- **Complexity:** High (the load path changes on both Warehouses plus MongoDB; the gate healed the success criteria and added one round-trip test)
- **Main risk:** the Swap creates or alters tables outside dlt's own schema, so a table moving between the heavy and light paths could break. Phase 1 measures this, and phase 3 tests the round trip.
- **Target:** 100% unit coverage; real-database tests on MySQL 8.4, MariaDB 11.4, SQL Server 2022 and MongoDB 8 within 15 minutes; draft PR with green CI; no release
- **Testing focus:** the check runs before the Swap; yesterday's table survives a failure or a kill; no leftovers after either outcome; column drift; bounded MongoDB memory; refusal before any read

---

## Order of work

```
Phase 1 — Measure Swap and Staging Copy options
        ↓  (the step runner needs the measured Swap design)
Phase 2 — Add staged load and Swap to Sync port
        ↓  (the SQL load implements the port that phase 2 added)
Phase 3 — Add SQL Staging Copy load and Swap
        ↓  (the free-space check uses the staged-table set from phase 2)
Phase 4 — Add Free-Space Check before heavy DuckDB reads
        ↓  (MongoDB reuses the Staging Copy load and Swap from phase 3)
Phase 5 — Add batched MongoDB loads into the Staging Copy
        ↓  (the real-database proof needs every piece in place)
Phase 6 — Test staged loads on real Sources and document
```

```mermaid
graph TD
  measure_swap_and_staging_copy_options["Measure Swap and Staging Copy options (measure-swap-and-staging-copy-options)"]
  add_staged_load_to_sync_port["Add staged load and Swap to Sync port (add-staged-load-to-sync-port)"]
  add_sql_staging_copy_and_swap["Add SQL Staging Copy load and Swap (add-sql-staging-copy-and-swap)"]
  add_free_space_check["Add Free-Space Check before heavy DuckDB reads (add-free-space-check)"]
  add_batched_mongo_loads["Add batched MongoDB loads into the Staging Copy (add-batched-mongo-loads)"]
  test_staged_loads_on_real_sources["Test staged loads on real Sources and document (test-staged-loads-on-real-sources)"]
  measure_swap_and_staging_copy_options --> add_staged_load_to_sync_port
  add_staged_load_to_sync_port --> add_sql_staging_copy_and_swap
  add_staged_load_to_sync_port --> add_free_space_check
  add_sql_staging_copy_and_swap --> add_batched_mongo_loads
  add_free_space_check --> test_staged_loads_on_real_sources
  add_batched_mongo_loads --> test_staged_loads_on_real_sources
```

### Phase 1 — Measure Swap and Staging Copy options

Technical ID: `measure-swap-and-staging-copy-options` · Heavy replace reads (Warehouse loading) · cross-cutting · small

**Goal** — Settle, with a short throwaway script against a local Postgres and DuckDB, how one streamed dlt run loads a heavy replace table into an adops-owned Staging Copy, and how ONE Swap SQL (TRUNCATE/DELETE + INSERT SELECT in one transaction) makes it visible on both Warehouses. Then write the chosen design into ADR-0018 so phases 1, 2 and 4 all build the same mechanism. Result: ADR-0018 has a committed 'Staging design' section naming the Staging Copy naming rule, the staging pipeline name and the one Swap SQL used on Postgres and DuckDB, each backed by a measured result from the spike, including the measured DuckDB main-file bloat.

**Why** — dlt (the load library adops uses) empties its own '<dataset>_staging' tables at the start of every load, and its 'staging-optimized' replace drops and recreates the visible Postgres table, which breaks dbt views built on raw tables. On DuckDB, deleted rows and dropped tables may not give space back inside the Warehouse file. The plan needs measured answers before production code is written; a wrong guess would mean rewriting three later phases. It is a design spike whose output is a decision in ADR-0018, not production code, so it sits outside the layer ranking.

**Changes**
- Measure free disk on the machine first (guard g9), note the number in the spike output, and stop if under about 20 GB free.
- Write a throwaway script in the session scratchpad (never committed) using the repo's pinned dlt 1.32.0 and duckdb 1.5.6.
- Staging Copy load: run today's single streamed sql_table resource (it already reads 50k-row chunks, dlt_sync.py:745) once, with write_disposition replace, into an adops-owned staging dataset whose name does not end in '_staging' and that follows Branch schema names, under a separate staging pipeline name. Confirm that h32 Pending Load replay (dlt_sync._finish_pending_load) never touches that pipeline.
- Swap on Postgres: create a dependent view and a GRANT on the visible table, then run TRUNCATE visible + INSERT INTO visible SELECT * FROM staging in one transaction. Record that the view, the grant and the table OID survive, and the time on about 1M rows. Compare with dlt staging-optimized replace only to record why it is not used.
- Swap on DuckDB: put the Staging Copy in a schema inside the Warehouse file and run DELETE FROM visible + INSERT INTO visible SELECT * FROM staging in one transaction. Record the time on about 1M rows.
- Column drift: add a column at the Source between two heavy runs and prove the Swap adds the new Staging Copy column to the visible table first, then inserts with an explicit column list (never SELECT *).
- Measure the DuckDB peak disk ratio (Staging Copy + new rows + unreclaimed old blocks + local load package, divided by the Source-statistics size) and record it as the Free-Space multiplier phase 3 uses.
- Measure main-file bloat on DuckDB: the Warehouse file size before the load, after the Swap, and after dropping the Staging Copy schema (with and without CHECKPOINT). If the file keeps real extra size, record the numbers and the decision 'separate DuckDB Staging File deferred to the next round'. Do not add a phase for it.
- Record how the main pipeline's dlt schema learns tables and columns the Swap created (first-ever creation, drift column), and the chosen fix, so a table can move from the staged path back to today's dlt path and back again.
- Record that the Staging Copy schema, including its _dlt_loads, _dlt_version and _dlt_pipeline_state rows, can be dropped after a successful Swap and that the main pipeline's dlt state stays correct. Record where a Mongo first-run cursor must be written so the next Incremental run finds it.
- Kill the process in the middle of the Swap transaction and record that yesterday's table is intact afterwards.
- Add a 'Staging design' section to ADR-0018 (marked as this round's work in progress; phase 5 finishes the ADR): the one Swap SQL per Warehouse, the Staging Copy naming rule, the staging pipeline name, drop-after-Swap, dlt state handling, measured timings and the measured DuckDB bloat result. Append matching dated decision lines to decisions.md. No machine paths, hostnames or DSNs.

**Files / areas**
- `docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md`
- `docs/roadmaps/agentic-dataops/decisions.md`

**How to verify**
- ADR names the exact Swap SQL for each Warehouse: docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md contains a section headed 'Staging design' with a Postgres Swap (TRUNCATE + INSERT ... SELECT in one transaction) and a DuckDB Swap (DELETE FROM + INSERT ... SELECT in one transaction)
- Each design choice cites a measured result: The ADR section gives a Swap duration with a row count for Postgres and for DuckDB
- Staging Copy naming, pipeline name and dlt state rules are pinned down: The ADR names a Staging Copy schema rule whose example name does not end in '_staging' (dlt empties '<dataset>_staging' at the start of every load)
- Spike leaves only docs, with no machine identifiers: git diff --stat for the phase lists only docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md and docs/roadmaps/agentic-dataops/decisions.md

**Done when** — ADR-0018 has a committed 'Staging design' section naming the Staging Copy naming rule, the staging pipeline name and the one Swap SQL used on Postgres and DuckDB, each backed by a measured result from the spike, including the measured DuckDB main-file bloat. Every check under *How to verify* meets its bar.

**Depends on** — nothing — can start immediately

**Guards**
- g9: free disk is measured and recorded before the spike runs
- g3: the ADR section and decision lines contain no machine paths, hostnames, IPs or DSNs; Identifier Guard run on the staged files before commit
- g1: no src/ or tests/unit/ code is committed, so coverage is unaffected
- g4: CI Identifier Guard passes on the ADR and decisions.md

<details><summary>Reference: full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| ADR names the exact Swap SQL for each Warehouse | The new 'Staging design' section of ADR-0018 states the ONE Swap transaction for Postgres and the ONE for DuckDB as literal statements a developer could copy (empty-table statement, column-add for drift, INSERT with an explicit column list), and replaces the old line that says Postgres uses dlt's staging-optimized replace. 10 = both statements written out plus the reason staging-optimized was rejected; 8 = both statements clear, rejection reason brief; below 7 = prose only or one Warehouse missing. | docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md contains a section headed 'Staging design' with a Postgres Swap (TRUNCATE + INSERT ... SELECT in one transaction) and a DuckDB Swap (DELETE FROM + INSERT ... SELECT in one transaction)<br>Both INSERT statements use an explicit column list; neither uses 'SELECT *'<br>The section says a column the Staging Copy has and the visible table lacks is added to the visible table before the INSERT<br>The earlier ADR-0018 sentence 'On Postgres this is dlt's `staging-optimized` replace.' is removed or marked superseded, with the measured reason (dependent view or grant or table OID lost)<br>grep -n "minutes rather than hours" on the ADR either finds nothing or finds it marked superseded, since the DuckDB file lock is held for the whole run | The section says 'swap the tables atomically' without naming TRUNCATE/DELETE + INSERT SELECT, so phase 2 has to re-decide<br>The Swap is written as INSERT INTO visible SELECT * FROM staging, which breaks when a Source column is added between runs<br>The new section is added but the old 'staging-optimized' sentence a few lines above still stands, so the ADR contradicts itself | 7 |
| Each design choice cites a measured result | Every design claim in the Staging design section is backed by a number or observed outcome from the spike: Swap time on about 1M rows per Warehouse, view/grant/OID survival on Postgres, the DuckDB peak disk multiplier, DuckDB main-file size before load / after Swap / after dropping the Staging Copy (with and without CHECKPOINT), and the kill-mid-Swap outcome. 10 = all six measured with units; 8 = all present, one only qualitative; below 7 = the Free-Space multiplier or the bloat numbers are missing. | The ADR section gives a Swap duration with a row count for Postgres and for DuckDB<br>The ADR section gives a single numeric DuckDB peak-disk multiplier (Staging Copy + new rows + unreclaimed blocks + load package, over Source-statistics size) that phase 3 can copy as a constant<br>The ADR section gives three DuckDB Warehouse file sizes (before load, after Swap, after dropping the Staging Copy) and says whether CHECKPOINT changed them<br>If the file kept real extra size, the section records 'separate DuckDB Staging File deferred' and no new phase is added<br>The section records the observed result of killing the process mid-Swap (yesterday's rows intact, row count before = after) | The multiplier is written as 'about 3x as ADR-0018 already said' with no measurement behind it<br>Bloat is measured only after the Swap, not after the Staging Copy is dropped, so it is unknown whether space comes back<br>The kill test is described as 'safe because it is one transaction' instead of being run | 7 |
| Staging Copy naming, pipeline name and dlt state rules are pinned down | The ADR pins the Staging Copy naming rule (never '<raw>_staging', derived from the raw schema so Branch schemas get their own), the separate staging pipeline name (distinct from 'adops_<pipeline>_<step>'), that dropping the Staging Copy schema after a Swap also removes its _dlt_loads/_dlt_version/_dlt_pipeline_state rows without harming the main pipeline's state, that h32 Pending Load replay never touches the staging pipeline, and where a Mongo first-run cursor must live. 10 = every rule plus a Branch example; 8 = all rules, no example; below 7 = naming collides with dlt's own '_staging' dataset or the pipeline name is left open. | The ADR names a Staging Copy schema rule whose example name does not end in '_staging' (dlt empties '<dataset>_staging' at the start of every load)<br>The ADR names a staging pipeline name different from the main pipeline name pattern adops_<pipeline>_<step><br>The ADR states the Staging Copy schema is dropped after a successful Swap and on discard<br>The ADR states what was observed about the main pipeline's dlt state after the staging schema was dropped<br>The ADR states where a Mongo first-run cursor is written so the next Incremental run finds it | Staging Copy named raw_shop_staging, which dlt wipes on the next merge load into raw_shop<br>The same pipeline name is reused with a different dataset, so a killed staging load is replayed by _finish_pending_load into the visible table<br>The rule is given for the main Environment only and says nothing about Branch schemas | 7 |
| Spike leaves only docs, with no machine identifiers | The phase commits only the ADR and decisions file; the throwaway script stays out of the repo, and the committed text carries no machine paths, hostnames, IPs or DSNs. Free disk was measured before the spike ran. 10 = diff touches only the two docs and the disk number appears in the spike notes; 8 = same, disk number recorded only in the session; below 7 = a script or a local path is committed. | git diff --stat for the phase lists only docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md and docs/roadmaps/agentic-dataops/decisions.md<br>uv run python scripts/identifier_guard.py --staged passes on the phase's staged files<br>grep -nE "postgresql://\|/Users/\|localhost:[0-9]+" on the ADR finds nothing | The spike script is committed under scripts/ 'for reuse'<br>The timing table includes the test DSN postgresql://postgres:...@localhost:55432 copied from the terminal | 8 |

Healer hint: If a measurement is missing (most often the DuckDB file size after dropping the Staging Copy, or the kill-mid-Swap check), rerun only that step of the scratchpad script and add the number to ADR-0018 instead of reasoning about what it would be.

</details>

### Phase 2 — Add staged load and Swap to Sync port

Technical ID: `add-staged-load-to-sync-port` · Heavy replace reads (Warehouse loading) · cross-cutting · medium

**Goal** — Teach the run-a-Step use case (PlannedStep) to load heavy replace tables into a Staging Copy, judge every whole-table Check on that copy, and only then call a Swap. A failed Check or Breaking Change calls discard instead, so yesterday's table and its schema snapshot stay. Light tables keep today's exact call sequence. Result: Unit tests in tests/unit/application/test_heavy_reads.py prove, with RecordingSync's ordered events, that a heavy replace table is swapped only after every Check passed and before the schema snapshot is saved, and discarded on any failure.

**Why** — Today PlannedStep._sync calls sync.sync, which makes new rows visible at once, and only afterwards runs the Built-in, declared, Child and volume Checks, so a failed Check leaves bad data live. The rule 'Check first, then Swap' belongs in the application layer behind the Sync port, so the infrastructure phases only supply load-to-staging, swap and discard. It is one small slice: the domain predicate, the port change and a no-op DltSync stub that keeps the Protocol satisfied and coverage at 100%.

**Changes**
- Add a pure predicate needs_staging_load(verdict, read kind) next to needs_heavy_slot in domain/heavy_read.py: true for APPROVED, UNAPPROVED, STALE and SIZE_UNKNOWN Heavy Verdicts on FULL_REFRESH reads (incl. pii reloads, which keep drop-first); false for LIGHT, Incremental first runs (SQL and Mongo — no Yesterday's Table), every cursor/merge read and backfill.
- Expose the set of tables to stage from HeavyReads (application/heavy_reads.py) as a public read-only property, recomputed after rejudge_reloads.
- Change the Sync port in ports.py: sync(step, source, warehouse, staged: frozenset[str]) loads staged tables into their Staging Copy and measures LoadFacts there; add swap(step, warehouse, staged) and discard(step, warehouse, staged).
- In PlannedStep._sync pass the staged set to sync.sync, call sync.swap after _raise_if_failed and before _save_shapes, and call sync.discard when any Check or Breaking Change fails, then re-raise the original error.
- Keep pii reloads drop-first: _reload_for_pii is unchanged.
- Make DltSync accept the new argument and implement swap/discard as no-ops that load exactly as today, so behaviour is unchanged until phase 2 (unit-tested so coverage stays 100%).
- Extend RecordingSync in tests/unit/application/fakes.py to record ordered events (sync-staged, swap, discard) and add tests: Checks pass -> swap before snapshot save; Check fails -> discard, no swap, snapshot unchanged; light-only Step -> no swap or discard events.
- Pass staged table set through tests/unit/application/test_sampled_pii_notes.py, which drops it today.
- Pass staged table set through tests/unit/infrastructure/test_dagster_orchestrator.py, which drops it today.

**Files / areas**
- `src/adops/domain/heavy_read.py`
- `src/adops/application/ports.py`
- `src/adops/application/heavy_reads.py`
- `src/adops/application/run_pipeline.py`
- `src/adops/infrastructure/dlt_sync.py`
- `tests/unit/application/fakes.py`
- `tests/unit/application/test_heavy_reads.py`
- `tests/unit/domain/test_heavy_read.py`
- `tests/unit/application/test_run_pipeline.py` (Heavy-table tests (around lines 5093-5232) assert exact RecordingSync.events lists for BIG Full Refresh reads; the new swap event changes those lists)
- `tests/unit/application/test_sampled_pii_notes.py` (SamplingSync overrides RecordingSync.sync(step, source, warehouse) and must accept the new staged argument PlannedStep passes)
- `tests/unit/infrastructure/test_dagster_orchestrator.py` (Its own RecordingSync.sync(step, source, warehouse) is called through run_pipeline/PlannedStep and must accept the staged argument (and offer swap/discard to satisfy the port))

**How to verify**
- needs_staging_load returns the right answer for every Heavy Verdict and read kind: tests/unit/domain/test_heavy_read.py has a test for needs_staging_load with each of APPROVED, UNAPPROVED, STALE, SIZE_UNKNOWN on a Full Refresh returning True
- Swap happens after all Checks pass and before the schema snapshot is saved: A test in tests/unit/application/test_heavy_reads.py asserts RecordingSync.events for a heavy Full Refresh ends with ('sync', ...), ('swap', ...) and that the snapshot store's save happens after the swap event
- Light-only Steps make exactly today's calls: A test with only LIGHT tables asserts RecordingSync.events contains no 'swap' and no 'discard' entries
- The Check-then-Swap rule lives behind the port, not in infrastructure: HeavyReads in src/adops/application/heavy_reads.py exposes the staged table set as a read-only property

**Done when** — Unit tests in tests/unit/application/test_heavy_reads.py prove, with RecordingSync's ordered events, that a heavy replace table is swapped only after every Check passed and before the schema snapshot is saved, and discarded on any failure. Every check under *How to verify* meets its bar.

**Depends on** — Measure Swap and Staging Copy options

**Guards**
- g1: every new branch (swap, discard, light-only, failure) has a unit test; 100% line+branch coverage kept
- g2: ruff clean, lines <= 100; application purity test: run_pipeline.py and heavy_reads.py import only domain and ports, no os/pathlib/shutil/framework imports

**Rollback** — The port change is internal (one adapter, one fake); revert the commit to restore the old sync signature.

<details><summary>Reference: full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| needs_staging_load returns the right answer for every Heavy Verdict and read kind | The pure predicate in domain/heavy_read.py returns true exactly for APPROVED, UNAPPROVED, STALE and SIZE_UNKNOWN outcomes on FULL_REFRESH and pii-reload reads, and false for LIGHT, Incremental first runs, cursor/merge reads and backfill. 10 = a parametrized test enumerates every HeavyOutcome x ReadKind pair; 8 = every outcome and every excluded kind tested at least once; below 7 = SIZE_UNKNOWN or the pii reload kind untested. | tests/unit/domain/test_heavy_read.py has a test for needs_staging_load with each of APPROVED, UNAPPROVED, STALE, SIZE_UNKNOWN on a Full Refresh returning True<br>The same tests show LIGHT, INCREMENTAL_FIRST_RUN, an Incremental cursor read and a backfill read returning False<br>A pii-reload read kind (RELOAD_PII_CLEANUP) with a heavy outcome returns True<br>needs_staging_load lives in src/adops/domain/heavy_read.py next to needs_heavy_slot and imports nothing outside adops.domain | SIZE_UNKNOWN is treated like needs_heavy_slot treats it (true unless a cursor run), so a size-unknown Incremental first run gets staged even though it has no Yesterday's Table<br>The predicate keys on HeavyOutcome only and forgets read kind, so a heavy Incremental merge is routed to a Staging Copy | 8 |
| Swap happens after all Checks pass and before the schema snapshot is saved | In PlannedStep._sync, sync.swap is called only after _raise_if_failed has passed for Built-in, declared, Child and volume Checks, and strictly before _save_shapes; any CheckFailedError or Breaking Change calls sync.discard and then re-raises the original error with its notes intact. 10 = ordered-event tests for pass, Check fail, Child Check fail, volume Check fail and Breaking Change; 8 = pass, one Check failure and Breaking Change covered; below 7 = discard is not shown to precede the re-raise or snapshot order is untested. | A test in tests/unit/application/test_heavy_reads.py asserts RecordingSync.events for a heavy Full Refresh ends with ('sync', ...), ('swap', ...) and that the snapshot store's save happens after the swap event<br>A test with a failing declared Check asserts a ('discard', ...) event, no ('swap', ...) event, and the snapshot store unchanged<br>A test with a failing volume or Child Check asserts discard as well (not only declared Checks)<br>The raised error in the failure tests is the original CheckFailedError type and still carries its sampled-PII notes<br>Today's line order holds: _raise_if_failed(self.name, checks, result.rows_loaded) runs before self._save_shapes(shapes, accepted), with swap inserted between them | discard is called in a finally block that also runs after a successful swap<br>swap is placed after _save_shapes, so a failed swap leaves a new schema snapshot over yesterday's rows<br>discard raises its own error and masks the CheckFailedError the user needs to see<br>Only declared Checks are wrapped; a volume Check failure leaves the Staging Copy undiscarded | 8 |
| Light-only Steps make exactly today's calls | A Step whose tables are all LIGHT (or Incremental) records no swap or discard events and the same preflight/sync sequence as before; DltSync's swap/discard are no-ops in this phase so real loads are unchanged. 10 = explicit light-only and mixed light+heavy tests plus DltSync no-op tests; 8 = light-only test and DltSync no-op test; below 7 = no test proves light Steps are untouched. | A test with only LIGHT tables asserts RecordingSync.events contains no 'swap' and no 'discard' entries<br>A test of DltSync.swap and DltSync.discard shows they change nothing in the Warehouse (row counts before == after)<br>Existing tests in tests/unit/application/test_run_pipeline.py that assert sync.events for heavy Steps are updated to include the new swap event rather than deleted | swap is called with an empty staged set for every Step, adding an event to every existing light test<br>The heavy event-order tests in test_run_pipeline.py are loosened to sync.events[:4] so the new swap event is never checked | 8 |
| The Check-then-Swap rule lives behind the port, not in infrastructure | The decision of which tables are staged comes from HeavyReads (application) using the domain predicate, and the Sync port only gains staged/swap/discard; run_pipeline.py and heavy_reads.py still import only domain and ports. 10 = staged set is a read-only property recomputed after rejudge_reloads with a test proving the recompute; 8 = property exists and port is clean; below 7 = DltSync decides staging on its own from HeavyFacts. | HeavyReads in src/adops/application/heavy_reads.py exposes the staged table set as a read-only property<br>A test calls rejudge_reloads with a pii reload and shows the staged set changes accordingly<br>The Sync Protocol in src/adops/application/ports.py declares swap(step, warehouse, staged) and discard(step, warehouse, staged)<br>grep -n "adops.infrastructure" src/adops/application/run_pipeline.py src/adops/application/heavy_reads.py finds nothing | The staged set is computed once in __post_init__ and not refreshed after rejudge_reloads, so a pii reload of a heavy table is loaded directly<br>DltSync re-judges heaviness itself, so the application and adapter can disagree on which tables are staged | 7 |

Healer hint: If existing event-order tests break, update the fake Syncs (RecordingSync, SamplingSync, the Dagster test's RecordingSync) to accept the staged argument and fix the exact heavy event lists in test_run_pipeline.py to include the swap event, rather than loosening the assertions.

</details>

### Phase 3 — Add SQL Staging Copy load and Swap

Technical ID: `add-sql-staging-copy-and-swap` · Heavy replace reads (Warehouse loading) · infrastructure · medium

**Goal** — Make DltSync load a heavy SQL replace table with today's single streamed dlt run pointed at an adops-owned Staging Copy, and implement the ONE Swap SQL (TRUNCATE/DELETE + INSERT SELECT in one transaction) and discard on both Postgres and DuckDB, with the DuckDB Staging Copy as a schema inside the Warehouse file. After a successful Swap the Staging Copy, including its _dlt_loads rows, is dropped. Result: tests/unit/infrastructure/test_staging_load.py passes on Postgres and DuckDB, showing a heavy SQL Full Refresh loaded into a Staging Copy and made visible by one Swap transaction, a failed Check leaving yesterday's table unchanged, and no Staging Copy left after either outcome.

**Why** — A heavy Full Refresh must never empty or half-fill yesterday's table: today dlt's replace deletes the old rows before the new ones arrive. sql_table already streams 50k-row chunks inside one dlt run, so no per-Batch loop or batch size is needed for SQL. dlt_sync.py is already about 980 lines, so the Staging Copy naming, Swap and cleanup live in a new module and dlt_sync.py only dispatches to it.

**Changes**
- Create infrastructure/staging_load.py holding: the Staging Copy naming rule from phase 0 (never '<raw>_staging', built from SchemaLayout.raw so Branch schemas work), the separate staging pipeline name, and a function that runs the existing sql_table resource (same PII treatment and sample counter steps) once into the Staging Copy. No per-Batch pipeline.run loop and no BATCH_SIZE for SQL.
- Measure LoadFacts on the Staging Copy instead of the visible table, so every Check judges the new rows before they are visible.
- Implement swap as one transaction per Step: for each staged table TRUNCATE (Postgres) or DELETE FROM (DuckDB) the visible table, add any column the Staging Copy has that the visible table lacks, then INSERT INTO visible (<explicit column list>) SELECT <same list> FROM staging; create the visible table on the first ever load. The same code path serves both Warehouses; only the empty-table statement differs.
- After a successful Swap drop the Staging Copy schema, which removes its _dlt_loads, _dlt_version and _dlt_pipeline_state rows; implement discard as the same drop without a Swap.
- Clean up at Step start, before loading (crash recovery): any leftover Staging Copy for the Step's tables and the staging pipeline's local pending load packages (abort them or remove its working folder), so a killed run's package is never replayed.
- In dlt_sync.py only add the dispatch: tables in the staged set go to staging_load, all others keep the current _load_table path byte-identical; keep dlt_sync.py under about 1000 lines.
- Make drop-Branch cleanup (warehouse_schemas.py) also drop the Branch's Staging Copy schema.
- Do not change warehouse_lock.py: the DuckDB file lock is still held for the whole run; the gain is an all-or-nothing load, not a shorter lock.
- If phase 0 recorded real DuckDB main-file bloat, leave it as recorded; the separate Staging File is deferred, not built here.
- Add unit tests against test Postgres (ADOPS_TEST_POSTGRES_DSN) and a temporary DuckDB file: successful Swap keeps a dependent view and (Postgres) the table OID; a failed Check keeps yesterday's rows; Staging Copy and its _dlt_loads rows are gone after the Swap; leftover Staging Copy removed at next Step start; light table untouched. Also test: a column added at the Source between two heavy runs is swapped in correctly; a leftover staging pending package is removed at Step start.
- Apply the phase 0 fix so the main dlt pipeline's schema knows every table and column the Swap created; test the staged -> light -> staged round trip on both Warehouses.

**Files / areas**
- `src/adops/infrastructure/staging_load.py`
- `src/adops/infrastructure/dlt_sync.py`
- `src/adops/infrastructure/warehouse_schemas.py`
- `tests/unit/infrastructure/test_staging_load.py`

**How to verify**
- A failed Check or a crash never changes yesterday's visible table: tests/unit/infrastructure/test_staging_load.py has a test, run for Postgres (ADOPS_TEST_POSTGRES_DSN) and DuckDB, where discard follows a load and the visible table still holds yesterday's rows
- The Swap keeps views, grants and the table identity, and copes with new columns: A Postgres test creates a view on the visible table, runs a Swap, and selects from the view successfully; the same test shows pg_class OID of the visible table is the same before and after
- No Staging Copy or staging dlt rows remain after either outcome: After a Swap, a query listing schemas in the Warehouse shows no Staging Copy schema for the Step
- One streamed dlt run per table and Checks measure the Staging Copy: A test reads LoadFacts for a staged table before swap and shows warehouse_rows_after equals the Staging Copy count while the visible table still holds yesterday's count

**Done when** — tests/unit/infrastructure/test_staging_load.py passes on Postgres and DuckDB, showing a heavy SQL Full Refresh loaded into a Staging Copy and made visible by one Swap transaction, a failed Check leaving yesterday's table unchanged, and no Staging Copy left after either outcome. Every check under *How to verify* meets its bar.

**Depends on** — Add staged load and Swap to Sync port

**Guards**
- g1: Postgres paths run with ADOPS_TEST_POSTGRES_DSN; Swap, discard and Step-start cleanup branches tested on both Warehouses; 100% coverage kept
- g2: ruff clean; existing test_dlt_sync.py light-path assertions (including raw_schemas) stay unchanged

**Rollback** — Revert the dispatch line in dlt_sync.py to send every table down the old path; leftover Staging Copy schemas are dropped by the Step-start cleanup or drop-Branch.

<details><summary>Reference: full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| A failed Check or a crash never changes yesterday's visible table | On both Postgres and DuckDB, a heavy SQL Full Refresh whose Check fails leaves the visible table's rows and columns exactly as before, and a Staging Copy left by a killed run is removed at the next Step start before loading, along with the staging pipeline's pending load package, so it is never replayed. 10 = both Warehouses x (failed Check, leftover Staging Copy, leftover pending package) tested; 8 = failed Check on both plus leftover Staging Copy on one; below 7 = only the happy path is tested on DuckDB. | tests/unit/infrastructure/test_staging_load.py has a test, run for Postgres (ADOPS_TEST_POSTGRES_DSN) and DuckDB, where discard follows a load and the visible table still holds yesterday's rows<br>A test creates a leftover Staging Copy schema, runs the next Step, and shows the leftover is gone before new rows load<br>A test leaves a pending load package in the staging pipeline folder and shows the next Step does not replay it into the visible table<br>The light-table path in dlt_sync.py is unchanged: existing tests in tests/unit/infrastructure/test_dlt_sync.py pass without edits | The leftover-package cleanup only runs after a successful load, so a killed run's package is replayed by dlt on the next pipeline.run<br>Step-start cleanup drops the Staging Copy for every table in the Warehouse schema, including another Step's in-flight copy<br>The failure test only checks row count, not that a column added in the failed run did not reach the visible table | 8 |
| The Swap keeps views, grants and the table identity, and copes with new columns | The Swap is one transaction per Step that empties the visible table (TRUNCATE on Postgres, DELETE FROM on DuckDB), adds Staging Copy columns the visible table lacks, then INSERTs with an explicit column list; a dependent view keeps working and on Postgres the table OID is unchanged; the first ever load creates the visible table. 10 = view, OID, drift and first-load tests on both Warehouses plus a test that a mid-Swap failure rolls back; 8 = view, drift, first-load on both, OID on Postgres; below 7 = drift untested or SELECT * used. | A Postgres test creates a view on the visible table, runs a Swap, and selects from the view successfully; the same test shows pg_class OID of the visible table is the same before and after<br>A test adds a column at the Source between two heavy runs and shows the visible table has the new column with values after the second Swap<br>A test runs the first ever heavy load (no visible table yet) and shows the visible table is created with the rows<br>grep -n "SELECT \*" src/adops/infrastructure/staging_load.py finds nothing<br>All staged tables of one Step are swapped inside a single transaction (a test that fails the second table's INSERT shows the first table unchanged)<br>On Postgres and DuckDB, a test loads one table heavy through the Swap (first-ever creation plus a drift column), then LIGHT through today's _load_table, then heavy again; every run succeeds with the right rows and columns. | Swap uses DROP TABLE + ALTER TABLE RENAME, which breaks the dbt view built on the raw table<br>A new Source column is in the Staging Copy but the INSERT column list is taken from the visible table, silently dropping the new column<br>Each table is swapped in its own transaction, so a multi-table Step can leave one table new and one old<br>The Swap creates the visible table outside the main dlt pipeline's schema, so the next LIGHT run fails trying to CREATE an existing table or ADD an existing column. | 8 |
| No Staging Copy or staging dlt rows remain after either outcome | After a successful Swap and after discard, the Staging Copy schema is gone, with its _dlt_loads, _dlt_version and _dlt_pipeline_state rows; dropping a Branch also drops the Branch's Staging Copy schema; the main pipeline's _dlt_loads and state still match today. 10 = asserted on both Warehouses for Swap, discard and drop-Branch; 8 = Swap and discard on both; below 7 = cleanup only checked by table existence, not _dlt rows. | After a Swap, a query listing schemas in the Warehouse shows no Staging Copy schema for the Step<br>After a Swap, the main raw schema's _dlt_loads has no row with the staging pipeline's name<br>A drop-Branch test in tests/unit/infrastructure shows the Branch's Staging Copy schema is dropped with the Branch (WarehouseSchemaAdmin in src/adops/infrastructure/warehouse_schemas.py)<br>The Staging Copy schema name is built from the Step's raw schema (SchemaLayout.raw), and a Branch-layout test shows it differs from the main Environment's | The staging tables are dropped one by one but the schema and its _dlt_* tables stay behind<br>drop-Branch only lists schemas with the Branch prefix and misses a Staging Copy schema named with a suffix | 8 |
| One streamed dlt run per table and Checks measure the Staging Copy | staging_load reuses the existing sql_table resource (same PII column exclusion, PII treatment and sample counter steps) for one dlt run into the Staging Copy with no per-Batch loop, and LoadFacts for staged tables are measured on the Staging Copy so Checks see the new rows before they are visible; dlt_sync.py only adds a dispatch line and stays under about 1000 lines. 10 = a test shows LoadFacts row count equals Staging Copy rows while the visible table still has the old count, and PII-hashed columns arrive hashed in the Staging Copy; 8 = LoadFacts-from-staging test only; below 7 = LoadFacts read from the visible table. | A test reads LoadFacts for a staged table before swap and shows warehouse_rows_after equals the Staging Copy count while the visible table still holds yesterday's count<br>A test with pii: hash on a staged column shows the Staging Copy holds hashed values (same as today's _resource with apply_row)<br>grep -n "BATCH_SIZE" src/adops/infrastructure/staging_load.py finds nothing<br>wc -l src/adops/infrastructure/dlt_sync.py reports at most about 1000 lines | staging_load builds a new sql_table call without excluded_columns=dropped(pii.columns), so a pii: drop column is loaded into the Staging Copy<br>LoadFacts are still measured on the visible table, so a declared row-count Check passes on yesterday's rows | 8 |

Healer hint: If tests show a view breaking or rows missing after a drift run, check that staging_load builds the INSERT column list from the Staging Copy columns after the ALTER TABLE ADD COLUMN step, inside the same transaction, never with SELECT *.

</details>

### Phase 4 — Add Free-Space Check before heavy DuckDB reads

Technical ID: `add-free-space-check` · Heavy replace reads (Free-Space Check) · cross-cutting · medium

**Goal** — Before preflight reads any row, judge whether the Server disk can hold a heavy replace read on a DuckDB Warehouse (the Source-statistics size times the multiplier measured in phase 0). SHORT fails the Step with a clear non-retried message and yesterday's table stays; UNKNOWN warns and continues; on Postgres the check is skipped with a Step note. Result: Unit tests show a heavy DuckDB Step whose Source-statistics size times the measured multiplier exceeds free disk fails as NotEnoughDiskSpaceError before preflight runs, with yesterday's table untouched.

**Why** — A heavy read into DuckDB needs room at once for the Staging Copy inside the Warehouse file, the local dlt load package and the rows the Swap inserts, and a full disk mid-load can damage the Server. This is one small slice across layers (a pure domain rule, an application port with a fake, a free-bytes adapter and the wiring), about 200 changed lines, and nothing else in this horizon consumes its pieces, so it is one phase.

**Changes**
- Add domain/free_space.py: judge_free_space(source_bytes: int | None, free_bytes: int | None) -> ENOUGH | SHORT | UNKNOWN with the multiplier measured in phase 0 (ADR-0018's about 3x if the measurement agrees); no os/shutil/pathlib imports.
- Add a FreeSpace port to ports.py (free_bytes(warehouse) -> int | None) and a FakeFreeSpace in tests/unit/application/fakes.py.
- Add infrastructure/disk_space.py measuring free bytes with shutil.disk_usage on the DuckDB file's folder and on .adops/dlt/<env>, returning the smaller.
- Add NotEnoughDiskSpaceError (a non-retried StepError, like HeavyReadSlotUnavailable) whose message names the tables, needed bytes and free bytes.
- In PlannedStep.__call__ run the check right after HeavyReads is built and before preflight, summing HeavyFacts.bytes over the staged tables; re-run it after heavy.rejudge_reloads; on a Postgres Warehouse add the Step note 'Free-Space Check skipped on Postgres'; on UNKNOWN add a warning note and continue.
- Inject the adapter through RunContext in run_lifecycle.py (same route as heavy_slot) and build it where the run context is built (interface layer, run_command.py).
- Unit-test the rule's three outcomes, the SHORT failure before any preflight call (RecordingSync shows no preflight), the UNKNOWN note, the Postgres skip note, and the re-check after a pii reload.

**Files / areas**
- `src/adops/domain/free_space.py`
- `src/adops/application/ports.py`
- `src/adops/application/run_pipeline.py`
- `src/adops/application/run_lifecycle.py`
- `src/adops/infrastructure/disk_space.py`
- `src/adops/interface/run_command.py`
- `tests/unit/domain/test_free_space.py`
- `tests/unit/application/fakes.py`

**How to verify**
- judge_free_space returns ENOUGH, SHORT or UNKNOWN correctly at the boundary: tests/unit/domain/test_free_space.py tests ENOUGH, SHORT and UNKNOWN, including free bytes exactly equal to the needed bytes
- SHORT fails the Step before preflight, never retried, yesterday's table untouched: A test with FakeFreeSpace returning fewer bytes than needed shows RecordingSync.events has ('heavy_facts', ...) but no ('preflight', ...) and the error raised is NotEnoughDiskSpaceError
- Postgres skip and UNKNOWN produce Step notes and continue: A test with a Postgres Warehouse and a heavy table asserts the outcome notes contain 'Free-Space Check skipped on Postgres' and the FakeFreeSpace was never called
- shutil stays in infrastructure and the adapter reaches PlannedStep through RunContext: grep -rn "shutil" src/adops/domain src/adops/application finds no new import

**Done when** — Unit tests show a heavy DuckDB Step whose Source-statistics size times the measured multiplier exceeds free disk fails as NotEnoughDiskSpaceError before preflight runs, with yesterday's table untouched. Every check under *How to verify* meets its bar.

**Depends on** — Add staged load and Swap to Sync port

**Guards**
- g1: all three outcomes, Postgres skip and re-check branches covered; domain/application purity tests: shutil only in infrastructure/disk_space.py, the domain rule takes plain ints
- g2: ruff clean; HEAVY_POLICY stays all-WARN, this is a separate rule

<details><summary>Reference: full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| judge_free_space returns ENOUGH, SHORT or UNKNOWN correctly at the boundary | The pure rule multiplies the Source-statistics size by the multiplier recorded in ADR-0018's Staging design section and compares it with free bytes; either input None gives UNKNOWN. 10 = tests at needed-1, needed and needed+1 bytes plus both None cases and a zero-size table; 8 = three outcomes and one boundary; below 7 = the multiplier differs from the ADR or None handling is untested. | tests/unit/domain/test_free_space.py tests ENOUGH, SHORT and UNKNOWN, including free bytes exactly equal to the needed bytes<br>Tests cover source_bytes None and free_bytes None separately, both giving UNKNOWN<br>The multiplier constant in src/adops/domain/free_space.py equals the number in ADR-0018's Staging design section<br>grep -nE "^(import\|from) (os\|shutil\|pathlib)" src/adops/domain/free_space.py finds nothing (the domain purity test does not ban shutil, so this grep is the check) | The rule hard-codes 3 while the spike measured a different ratio<br>A table with bytes=None is treated as 0 bytes and judged ENOUGH<br>SHORT is computed with < where the ADR says needed must fit, so equal-size disks flip the wrong way | 8 |
| SHORT fails the Step before preflight, never retried, yesterday's table untouched | On a DuckDB Warehouse, SHORT raises NotEnoughDiskSpaceError (a StepError subclass not in RETRYABLE_ERRORS) before sync.preflight is called; the message names the tables, needed bytes and free bytes; the check sums HeavyFacts.bytes over the staged tables only and runs again after heavy.rejudge_reloads. 10 = tests prove no preflight event, non-retry, message content, and re-check after a pii reload turns a light table heavy; 8 = no-preflight, message and re-check; below 7 = check runs after preflight. | A test with FakeFreeSpace returning fewer bytes than needed shows RecordingSync.events has ('heavy_facts', ...) but no ('preflight', ...) and the error raised is NotEnoughDiskSpaceError<br>NotEnoughDiskSpaceError is a StepError and is not added to RETRYABLE_ERRORS in src/adops/application/run_pipeline.py<br>The error message contains each staged table name and both byte counts in the same human format as format_bytes<br>A test where a pii reload makes a table staged after the first check shows the second check runs and can refuse<br>Light tables' bytes are not counted: a test with one heavy and one big LIGHT-judged table sums only the heavy one | The check is placed inside _sync after the first preflight, so a refused Step has already read Source rows<br>Bytes are summed over every table in the Step, refusing a Step whose only big table is an Incremental merge<br>The re-check after rejudge_reloads is forgotten, so a pii reload of a 50 GB table bypasses the check | 8 |
| Postgres skip and UNKNOWN produce Step notes and continue | On a Postgres Warehouse the check is skipped and the Step note 'Free-Space Check skipped on Postgres' is added; UNKNOWN adds a warning note and the load continues; neither changes HEAVY_POLICY. 10 = both notes asserted verbatim and shown only when a staged table exists; 8 = both notes asserted; below 7 = Postgres skip is silent. | A test with a Postgres Warehouse and a heavy table asserts the outcome notes contain 'Free-Space Check skipped on Postgres' and the FakeFreeSpace was never called<br>A test with FakeFreeSpace returning None asserts a warning note and that ('sync', ...) still appears in RecordingSync.events<br>A test with only light tables asserts neither note appears<br>HEAVY_POLICY in src/adops/domain/heavy_read.py still maps every non-LIGHT outcome to HeavyAction.WARN | The Postgres skip note is added to every Step, including light-only ones<br>UNKNOWN on DuckDB is treated as SHORT, refusing every run on a machine where disk_usage fails | 7 |
| shutil stays in infrastructure and the adapter reaches PlannedStep through RunContext | disk_space.py is the only new file importing shutil; it measures the DuckDB file's folder and the Environment's .adops/dlt folder and returns the smaller; the FreeSpace port is wired through RunContext (same route as heavy_slot) from run_command.run_context to PlannedStep. 10 = adapter tested with two folders on different free values (monkeypatched disk_usage) and an end-to-end test from run_context; 8 = adapter min-of-two test and wiring present; below 7 = PlannedStep builds the adapter itself. | grep -rn "shutil" src/adops/domain src/adops/application finds no new import<br>A test of src/adops/infrastructure/disk_space.py with disk_usage monkeypatched to give different values for the two folders returns the smaller<br>RunContext in src/adops/application/run_lifecycle.py has a free-space field defaulting to None, and run_context in src/adops/interface/run_command.py sets it next to heavy_slot=build_heavy_read_slot(...)<br>A missing .adops/dlt/<env> folder (first run) does not raise; the adapter measures its nearest existing parent or returns None | The adapter measures only the DuckDB file's folder, ignoring that the dlt load package is written under .adops/dlt<br>shutil.disk_usage on a not-yet-created folder raises FileNotFoundError on a fresh Project's first heavy run | 7 |

Healer hint: If the refusal test still shows a preflight event, move the check to directly after HeavyReads is built in PlannedStep.__call__ (before _take_heavy_slot's preflight call) and add the second call right after heavy.rejudge_reloads in _sync.

</details>

### Phase 5 — Add batched MongoDB loads into the Staging Copy

Technical ID: `add-batched-mongo-loads` · Heavy replace reads (Warehouse loading) · infrastructure · medium

**Goal** — Load heavy MongoDB collections (main and Child tables) through the staged path without holding the whole collection in memory: each pass streams ONE open find() cursor (with batch_size) into a generator; a shape pass only tallies document shapes, then a load pass redacts, flattens and yields one Batch at a time into the Staging Copy. Never sort/skip/limit paging. Result: tests/unit/infrastructure/test_mongo_batches.py passes, showing a heavy MongoDB collection with Child tables read through one find() cursor per pass with batch_size, loaded into Staging Copies and swapped together, with at most one Batch of documents in memory and no skip/limit/sort calls.

**Why** — MongoFeed.preflight keeps every document in memory until load, and FedTable.resource builds a second flattened copy, so a large collection can exhaust Server memory. Variant and Child-table hints need whole-collection shape facts, so the shape pass streams first and the load pass second. Paging with skip/limit is slow on big collections and can miss or repeat documents, so each pass reads through one cursor.

**Changes**
- Add a fixed internal constant MONGO_BATCH_SIZE = 10_000 in infrastructure/mongo_batches.py, overridable only through a constructor argument used by tests; it is not an adops.yaml setting and not part of the Step Fingerprint.
- In mongo_source.py pass batch_size=MONGO_BATCH_SIZE to the existing collection.find() call and expose the documents as a generator over that one open cursor; no sort(), skip() or limit() is added.
- Create infrastructure/mongo_batches.py: a shape pass that iterates one find() cursor and tallies DocumentFacts without keeping documents, and a load pass that iterates a second single find() cursor and yields flattened main and Child rows lazily, Batch by Batch, into the staging_load path from phase 2 (one dlt run per table, as for SQL).
- In mongo_feed.py make preflight keep documents only for non-staged tables (light path unchanged) and hand staged tables to mongo_batches.
- Share one PiiSampleCounter per table across Batches so the Sampled PII Warning still counts only the first 1,000 rows.
- Make child_load_facts measure the Child tables' Staging Copies so Child Checks run before the Swap; swap and discard main and Child tables together in the same transaction.
- Mongo INCREMENTAL_FIRST_RUN has no Yesterday's Table, so it uses the one-cursor Batch reading (bounded memory) but loads straight into the main pipeline as today, with no Staging Copy and no Swap; no dlt state is hand-written.
- Extend FakeCollection in mongo_fakes.py to record find() calls and batch_size and to fail on skip/limit/sort, so tests assert one cursor per pass and at most one Batch of documents held.
- Unit-test: a heavy collection with Child tables loads through one cursor per pass and swaps; a failed Check keeps yesterday's main and Child tables; light collection output byte-identical.

**Files / areas**
- `src/adops/infrastructure/mongo_batches.py`
- `src/adops/infrastructure/mongo_source.py`
- `src/adops/infrastructure/mongo_feed.py`
- `tests/unit/infrastructure/mongo_fakes.py`
- `tests/unit/infrastructure/test_mongo_batches.py`
- `src/adops/infrastructure/dlt_sync.py` (_sync_documents/_load_documents is the Mongo load path; phase 2's dispatch covers SQL _load_table only, so staged collections and their Child tables must be routed to staging_load here)

**How to verify**
- Each pass reads one find() cursor with batch_size and holds at most one Batch: tests/unit/infrastructure/test_mongo_batches.py asserts the FakeCollection saw exactly 2 find() calls for a heavy collection, each with batch_size equal to the configured size
- Child tables load into Staging Copies, are Checked before Swap, and swap with the main table: A test with a heavy collection having a Child table shows both main and Child visible tables updated after the Swap
- PII sampling, redaction and Incremental first runs behave as before: A test with batch size 2 and more than 2 rows containing an email shows SampledPiiCount equal to the matches in the first PII_SAMPLE_ROWS rows, not per-Batch
- Light collections keep today's in-memory path; batching stays in infrastructure: A test loads the same light collection through the changed code and compares all rows and column names with the expected rows from today's path

**Done when** — tests/unit/infrastructure/test_mongo_batches.py passes, showing a heavy MongoDB collection with Child tables read through one find() cursor per pass with batch_size, loaded into Staging Copies and swapped together, with at most one Batch of documents in memory and no skip/limit/sort calls. Every check under *How to verify* meets its bar.

**Depends on** — Add SQL Staging Copy load and Swap

**Guards**
- g1: streaming, batched, failure and light branches covered; 100% coverage
- g2: ruff clean; existing test_mongo_feed.py, test_mongo_source.py and test_mongo_feed_pii_sample.py pass unchanged

**Rollback** — Revert the staged hand-off in mongo_feed.py; heavy collections then load through the old in-memory path.

<details><summary>Reference: full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| Each pass reads one find() cursor with batch_size and holds at most one Batch | A heavy collection is read by exactly two find() calls (shape pass, load pass), each with batch_size=MONGO_BATCH_SIZE and no sort/skip/limit, and no more than one Batch of documents is held at once. 10 = the fake records find calls, batch_size and peak documents held, with a test using batch size 2 over 7 documents; 8 = find count, batch_size and no skip/limit asserted; below 7 = memory bound not asserted. | tests/unit/infrastructure/test_mongo_batches.py asserts the FakeCollection saw exactly 2 find() calls for a heavy collection, each with batch_size equal to the configured size<br>FakeCollection in tests/unit/infrastructure/mongo_fakes.py raises if sort(), skip() or limit() is called, and the heavy-collection test passes<br>A test with batch size 2 over an odd number of documents (e.g. 7) shows the last partial Batch is loaded and the Staging Copy has all 7 rows<br>A test asserts the maximum number of documents held at once never exceeds the batch size (e.g. by a counting generator in the fake)<br>MONGO_BATCH_SIZE = 10_000 is defined in src/adops/infrastructure/mongo_batches.py and does not appear in any adops.yaml schema or Step Fingerprint code | The load pass calls list(cursor) 'to count rows', holding the whole collection again<br>The last partial Batch is dropped because the generator yields only when a Batch is full<br>The shape pass keeps the documents to avoid a second read, defeating the memory bound | 8 |
| Child tables load into Staging Copies, are Checked before Swap, and swap with the main table | child_load_facts measures the Child tables' Staging Copies; main and Child tables are swapped in the same transaction and discarded together; a failed Check keeps yesterday's main and Child tables. 10 = tests for swap, main-Check failure and Child-Check failure, each asserting main and Child row counts; 8 = swap and one failure case; below 7 = Child tables loaded directly into visible tables. | A test with a heavy collection having a Child table shows both main and Child visible tables updated after the Swap<br>A test where a Child Check fails shows both the main and the Child visible tables still hold yesterday's rows<br>child_load_facts for a staged collection reads row counts from the Child Staging Copy (a test shows the counts before swap match the new data while visible Child rows are old) | Main table goes through the Staging Copy but Child tables keep loading straight into the visible schema, so a failed Check leaves new Child rows under old parents<br>Variant columns discovered in the shape pass are not applied as hints in the load pass, so Child table shape differs from today's | 8 |
| PII sampling, redaction and Incremental first runs behave as before | One PiiSampleCounter per table is shared across Batches so the Sampled PII Warning still counts only the first PII_SAMPLE_ROWS (1,000) rows; redaction and pii treatments apply in every Batch; a Mongo INCREMENTAL_FIRST_RUN uses one-cursor Batch reading but loads straight into the main pipeline with no Staging Copy and its cursor saved as today. 10 = tests for sample count across Batch boundaries, a redacted value in a later Batch, and a first run whose next Incremental run reads only newer documents; 8 = sample count and first run; below 7 = sample counter re-created per Batch. | A test with batch size 2 and more than 2 rows containing an email shows SampledPiiCount equal to the matches in the first PII_SAMPLE_ROWS rows, not per-Batch<br>A test shows a pii: hash or redaction rule applied to a document that arrives in the second or later Batch<br>A test runs a Mongo Incremental first run through batched reading, then a second run, and shows the second run filters on the saved cursor (FakeCollection.filters shows a cursor bound)<br>Existing tests tests/unit/infrastructure/test_mongo_feed.py, test_mongo_source.py and test_mongo_feed_pii_sample.py pass unchanged | A new PiiSampleCounter is built for each Batch, so a collection of 10,000 rows reports matches from 10 x 1,000 rows<br>The Incremental first run is routed to the Staging Copy and Swap, so the main pipeline never records its cursor and the next run reads everything again | 8 |
| Light collections keep today's in-memory path; batching stays in infrastructure | MongoFeed.preflight keeps documents only for non-staged tables and hands staged tables to mongo_batches; light-collection Warehouse output is identical to before; pymongo and batching logic live only in infrastructure. 10 = a byte-identical comparison of a light collection's rows and columns before vs after plus a grep showing no new domain/application imports; 8 = light output test only; below 7 = light path also switched to two-pass reading. | A test loads the same light collection through the changed code and compares all rows and column names with the expected rows from today's path<br>A light collection still causes exactly 1 find() call (as in tests/unit/infrastructure/test_dlt_sync.py's find_calls == 1 assertions)<br>grep -rn "mongo_batches\\|pymongo" src/adops/domain src/adops/application finds nothing | Every collection now takes the two-pass path, doubling find() calls and breaking test_dlt_sync.py's find_calls == 1<br>batch_size is passed to find() for light collections too but FakeCollection.find does not accept it, so the light tests are edited to hide the failure | 7 |

Healer hint: If sample counts or Child shapes drift, make the shape pass build DocumentFacts and hints before the load pass starts, and create one PiiSampleCounter per table outside the Batch loop and pass it into every Batch.

</details>

### Phase 6 — Test staged loads on real Sources and document

Technical ID: `test-staged-loads-on-real-sources` · Heavy replace reads (Warehouse loading) · cross-cutting · medium

**Goal** — Prove the staged path on real MySQL 8.4, MariaDB 11.4, SQL Server 2022 and MongoDB 8 with a lowered Heavy Limit (successful Swap, failed Check keeping Yesterday's Table, Free-Space refusal), finish ADR-0018 and the GLOSSARY, and open a draft PR with green CI; nothing merged or released. Result: A draft PR on a horizon branch whose CI is green, including tests/connectors/test_staged_loads.py passing on MySQL 8.4, MariaDB 11.4, SQL Server 2022 and MongoDB 8.

**Why** — Unit tests use fakes and a local Postgres; only real Source drivers show that the Staging Copy, the Swap, the Mongo cursor batching and the Free-Space refusal work end to end. The h43 precedent put the connector proof, ADR amendment and GLOSSARY in one closing phase.

**Changes**
- Add tests/connectors/test_staged_loads.py using ProjectOnDisk with heavy_limit lowered on tiny tables: a successful heavy Full Refresh Swap, a failed declared Check that keeps yesterday's rows, and a Free-Space refusal via a fake FreeSpace injected through the run context; run for SQL (MySQL, MariaDB, SQL Server) and MongoDB (main + Child, with the test-only MONGO_BATCH_SIZE override set to 2 so several Batches flow through one cursor).
- Extend conftest.py only with the MONGO_BATCH_SIZE and FreeSpace seams; keep each connector job under 15 minutes.
- Keep the existing tests/connectors/test_heavy_reads.py passing (its heavy tables now take the staged path).
- Finish ADR-0018: move the Staging Copy, the one Swap SQL on Postgres and DuckDB, drop-after-Swap and the Free-Space Check to decided; state that the whole-run DuckDB lock is unchanged and the gain is an all-or-nothing load (remove any 'locked minutes rather than hours' wording); state plainly that a failed Check keeps Yesterday's Table for heavy tables only while light tables behave as today, and that routing every replace table through the Swap is deferred; record the measured DuckDB bloat result and, if real, that a separate Staging File is deferred; state that the refusal is not the warn-to-stop flip; keep throttling, Branch slice, stopping and alert deferred.
- Add GLOSSARY entries for Staging Copy, Swap, Batch (Mongo only, one cursor, fixed internal size), Free-Space Check and Yesterday's Table (with the heavy-only rule); fix the Heavy Read entry that wrongly says unplanned big Incrementals are batched.
- Push a horizon branch and open a draft PR; CI must be green (unit 100%, ruff, Identifier Guard, wheel, e2e matrix, connector jobs).

**Files / areas**
- `tests/connectors/test_staged_loads.py`
- `tests/connectors/conftest.py`
- `docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md`
- `GLOSSARY.md`

**How to verify**
- Real Sources prove Swap, failed-Check keep and Free-Space refusal: ADOPS_TEST_MYSQL_DSN / ADOPS_TEST_MSSQL_DSN and the Mongo connector service set: uv run pytest tests/connectors/test_staged_loads.py passes, with test ids covering mysql, mariadb, mssql and mongo for swap, failed-check and free-space-refusal
- ADR-0018 and GLOSSARY describe what the code now does: grep -n "minutes rather than hours" docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md finds nothing
- Draft PR is green within job limits and nothing is released: gh pr view <number> --json isDraft,statusCheckRollup shows isDraft true and every check SUCCESS

**Done when** — A draft PR on a horizon branch whose CI is green, including tests/connectors/test_staged_loads.py passing on MySQL 8.4, MariaDB 11.4, SQL Server 2022 and MongoDB 8. Every check under *How to verify* meets its bar.

**Depends on** — Add Free-Space Check before heavy DuckDB reads, Add batched MongoDB loads into the Staging Copy

**Guards**
- g7: tiny tables, MONGO_BATCH_SIZE 2 and a fake FreeSpace keep each connector job under 15 min
- g3: ADR and GLOSSARY text contains no hosts, IPs or DSNs; Identifier Guard run before commit
- g4: CI Identifier Guard must pass on the PR
- g6: e2e matrix must stay green; no e2e changes planned
- g8: no v* tag is pushed; no release

<details><summary>Reference: full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| Real Sources prove Swap, failed-Check keep and Free-Space refusal | tests/connectors/test_staged_loads.py runs, for MySQL, MariaDB, SQL Server and MongoDB (main + Child), a successful heavy Full Refresh Swap, a failed declared Check that keeps yesterday's rows, and a Free-Space refusal through a fake FreeSpace, with a lowered Heavy Limit on tiny tables; Mongo uses batch size 2 so several Batches flow through one cursor. 10 = every Source x every outcome, each asserting visible row values not just counts, and Mongo Child rows after Swap; 8 = every Source x every outcome with counts; below 7 = any Source or outcome missing. | ADOPS_TEST_MYSQL_DSN / ADOPS_TEST_MSSQL_DSN and the Mongo connector service set: uv run pytest tests/connectors/test_staged_loads.py passes, with test ids covering mysql, mariadb, mssql and mongo for swap, failed-check and free-space-refusal<br>The failed-Check case asserts the visible table's rows equal the first run's rows after the second run fails<br>The Free-Space refusal case asserts the Source saw no row read (or the visible table and Staging Copy are unchanged) and the error is NotEnoughDiskSpaceError<br>The Mongo case sets the test-only batch size to 2 and asserts the Child table rows after the Swap<br>tests/connectors/test_heavy_reads.py passes without edits | The refusal case runs on a Postgres Warehouse, where the check is skipped, so it passes for the wrong reason<br>The Heavy Limit is lowered but the tables are judged LIGHT because heavy_limit was set after the run context was built, so no Swap happens and the test still passes<br>The Mongo case uses the default 10,000 batch size, so only one Batch ever flows | 8 |
| ADR-0018 and GLOSSARY describe what the code now does | ADR-0018 marks Staging Copy, the one Swap SQL per Warehouse, drop-after-Swap and the Free-Space Check as decided; says the whole-run DuckDB lock is unchanged; says a failed Check keeps Yesterday's Table only for heavy tables; records the bloat result and deferrals; GLOSSARY has entries for Staging Copy, Swap, Batch, Free-Space Check and Yesterday's Table, and the Heavy read entry no longer claims unplanned big Incrementals are batched. 10 = every item present and the two GLOSSARY Heavy Read entries agree; 8 = all items present; below 7 = any stale claim remains. | grep -n "minutes rather than hours" docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md finds nothing<br>grep -n "staging-optimized" on the ADR finds it only in a 'not used because' sentence<br>grep -n "including an unplanned big Incremental Sync" GLOSSARY.md finds nothing<br>GLOSSARY.md has entries headed **Staging Copy**:, **Swap**:, **Batch**:, **Free-Space Check**: and **Yesterday's Table**:, and the Batch entry says it applies to MongoDB only with a fixed internal size<br>The ADR states the Free-Space refusal is not the warn-to-stop flip and that routing every replace table through the Swap is deferred | The new GLOSSARY entries are added but the old 'Heavy read' entry near the top still says every run over the limit is written batch by batch<br>The ADR says 'a failed Check keeps yesterday's table' without saying light tables still load directly, overstating the guarantee | 8 |
| Draft PR is green within job limits and nothing is released | A draft PR from a horizon branch has every CI job green (unit 100%, ruff, Identifier Guard, wheel, e2e matrix, four connector jobs), each connector job finishes under 15 minutes, no e2e files changed and no v* tag pushed. 10 = green on first push with connector job times well under limit; 8 = green after fix-ups, times under limit; below 7 = any job red or a tag pushed. | gh pr view <number> --json isDraft,statusCheckRollup shows isDraft true and every check SUCCESS<br>gh run view for the PR's CI run shows each connector job duration under 15 minutes<br>git diff main...HEAD --stat lists no file under tests/e2e/<br>git ls-remote --tags origin shows no new v* tag | The connector conftest seam for FreeSpace is added by monkeypatching a module global, which leaks into test_heavy_reads.py and makes it flaky in CI<br>The Mongo connector job goes over 15 minutes because batch size 2 is used on a large fixture collection | 8 |

Healer hint: If a connector case passes without a Swap happening, assert a positive signal (a Staging Copy existed during the run, or a Step note about the staged load) so a table silently judged LIGHT fails the test.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| dlt_sync load path today | dlt_sync.py is 979 lines; test_dlt_sync.py 2630. DltSync.sync (301-335) runs _load_table per table via _guarded. _load_table (519-540): _reach_source; source_rows COUNT(*) for FULL_REFRESH (530, _source_row_count 847-850); _finish_pending_load (531); _save_cursor on rewind; _measure_warehouse before (534); _save_marker; _run single pipeline.run over the whole sql_table resource (536, 604-613); _remove_loaded_packages; _measure_warehouse after on the VISIBLE table (538). _load_documents (543-569) same for Mongo plus child_load_facts. | src/adops/infrastructure/dlt_sync.py | Put the batched path in a NEW infrastructure module (e.g. infrastructure/staging_load.py), selected per table; light path byte-identical; do not grow dlt_sync.py past ~1000 lines. |
| replace strategy per destination | Postgres pinned to insert-from-staging (dlt_sync.py:154-169; test 1610-1613): TRUNCATE + INSERT SELECT from <dataset>_staging in one transaction. DuckDB factory (172-177) sets none, so dlt uses truncate-and-insert: DELETE at storage init before inserts — NOT atomic. | src/adops/infrastructure/dlt_sync.py | Today a failed DuckDB Full Refresh can leave yesterday's table emptied — the baseline the Staging File fixes. Do not change the DuckDB strategy for light tables. |
| dlt staging across several pipeline.run calls | dlt 1.32.0 truncates replace staging tables at the start of every load (dlt/load/utils.py:147-175); only merge staging can be kept. sql_table chunk_size=50000 streams extract, but the whole table lands as one local load package under .adops/dlt/<env>/ before load. | .venv/lib/python3.12/site-packages/dlt/load/utils.py | A replace resource cannot accumulate in dlt's staging across runs. Options: (a) one pipeline.run of a batch-yielding generator (one package; Checks cannot run before dlt's swap) or (b) adops-owned staging: append each Batch into a separate staging dataset/Staging File, then an adops Swap — the only option letting whole-table Checks run before the Swap. Count local package files in the free-space estimate. |
| dlt staging-optimized replace on Postgres | PostgresStagingReplaceJob (postgres.py:32-54): DROP TABLE (no CASCADE), ALTER TABLE SET SCHEMA, CREATE TABLE LIKE. A dependent view makes the DROP fail; grants lost; new OID. adops issues no GRANTs. dbt templates default materialized: table (templates/{demo,plain}/dbt/dbt_project.yml:9) but users can write views. | .venv/lib/python3.12/site-packages/dlt/destinations/impl/postgres/postgres.py | staging-optimized breaks Pipelines with dbt views on raw tables. Likely Swap: adops' own TRUNCATE + INSERT INTO visible SELECT FROM staging in one transaction (keeps OID, views, grants). ADR-0018:25 must be amended. |
| conflict: Incremental first run and backfill not replace loads for SQL | SQL _disposition (dlt_sync.py:777-783): every INCREMENTAL table is merge incl. first run and backfill. Mongo FedTable._disposition (mongo_feed.py:258-268): replace+incremental for first run (no cursor), merge for cursor runs and backfill. Full Refresh replace on both. | src/adops/infrastructure/dlt_sync.py | Batched replace path = FULL_REFRESH (SQL+Mongo) and Mongo INCREMENTAL_FIRST_RUN; SQL Incremental first run is merge into an empty table (nothing to swap); backfill stays out. |
| conflict: pii reloads drop yesterday's table before the load | PlannedStep._reload_for_pii (run_pipeline.py:521-547) calls sync.drop_tables_for_reload before sync.sync; DltSync.drop_tables_for_reload (dlt_sync.py:349-360) -> pii_reset.reset_table: pipeline_drop of root, Child, staging tables, schema and cursor. | src/adops/infrastructure/pii_reset.py | For pii reloads yesterday's table is gone before any Batch is read; decide drop-first vs drop-at-Swap explicitly. |
| conflict: RELOAD_WAREHOUSE_SWITCH never produced | Appears only in domain/heavy_read.py:176,336; reload_causes (heavy_reads.py:65-83) yields only pii kinds. A switch moves the dlt State Folder aside; next run is an ordinary Full Refresh/first run. | src/adops/application/heavy_reads.py | No Warehouse Switch path to batch; covered by FULL_REFRESH handling. |
| needs: Heavy Verdict available before load | present but not reachable by the loader: PlannedStep.__call__ (run_pipeline.py:417-437) builds HeavyReads before preflight; verdicts private (heavy_reads.py:117); Sync.sync(step, source, warehouse) (ports.py:176-178) gets no verdict. | src/adops/application/heavy_reads.py | Add a pure domain predicate needs_staging_load(verdict, read kind) next to needs_heavy_slot (heavy_read.py:265-270); expose batched tables from HeavyReads; pass to Sync (port change); update RecordingSync (tests/unit/application/fakes.py:218-318). |
| Built-in Checks and Breaking Change ordering | PlannedStep._sync (run_pipeline.py:446-519): Breaking Changes found BEFORE load (SQL preflight 459-470; Mongo DocumentTally 472-476); _relax_dropped; pii reloads (477-486); sync.sync makes the table LIVE (490); then evaluate_load_checks/declared checks on the visible table (491-497), child_checks (498-504), volume (505), _raise_if_failed (507-511), _save_shapes (512). | src/adops/application/run_pipeline.py | Today a failed Check leaves NEW data visible. Split loading into load-to-staging (facts measured on the Staging Copy) and swap/discard called by PlannedStep after _raise_if_failed and before _save_shapes. |
| Step failure with a note | run_step (run_pipeline.py:882-908): CheckFailedError -> CHECK_FAILED with notes; other StepError -> FAILED with error text, no notes, retryable per RETRYABLE_ERRORS. HeavyReadSlotUnavailable (216-222) is the precedent: a non-retried StepError naming tables. | src/adops/application/run_pipeline.py | Free-Space refusal = new non-retryable StepError (e.g. NotEnoughDiskSpaceError) whose message is the Step text. |
| needs: disk measurement | present but Dagster-bound and percent-only: disk_used_percent (dagster_server.py:505-509) via shutil.disk_usage; pure rule domain/disk_alert.py; no free-bytes function; dagster_server imports Dagster. | src/adops/infrastructure/dagster_server.py | Add infrastructure/disk_space.py free_bytes(path), an application FreeSpace port + fake, a pure domain rule (domain/free_space.py) ENOUGH/SHORT/UNKNOWN; measure the DuckDB file's folder and .adops/dlt/<env>; inject like heavy_slot via RunContext (run_lifecycle.py:94-102) -> PlannedStep (_build_plan 1279-1320). |
| Free-Space Check placement | HeavyFacts measured at Step start (run_pipeline.py:418-420) before slot and preflight (427-429); Mongo preflight reads every document; SQL preflight exact COUNT(*); verdicts re-judged after pii reloads (478) then second preflight (482-484). | src/adops/application/run_pipeline.py | Run the check right after HeavyReads is built, before preflight (~426); re-check after the pii re-judge (478); skip on Postgres with a note. |
| MongoDB whole-collection memory | MongoFeed.preflight (mongo_feed.py:91-140) holds all documents (112) in self._read until take() (166-168); FedTable.resource (217-256) builds a second full flattened list (243); variants/Child hints depend on whole-collection DocumentFacts (234-253). PiiSampleCounter (pii_sample.py:12-75) is per-table stateful and works across Batches if shared. child_load_facts (281-312) queries loaded Child tables. mongo_fakes FakeCollection.find (59) has no sort/limit/batch_size. | src/adops/infrastructure/mongo_feed.py | Batched Mongo needs a streaming shape pass (tally only) then a batched load pass yielding rows lazily; child_load_facts must read the Staging Copy; extend FakeCollection. |
| DuckDB Warehouse lock and dlt state | DuckDB flock on <file>.lock (warehouse_lock.py:141-142, 264-282) held for the WHOLE run (environment_warehouse.py:259-292); step_aside is a nullcontext. dlt duckdb credentials = project_dir/path (dlt_sync.py:172-177). Local state .adops/dlt/<env>/adops_<pipeline>_<step>; restore_from_destination=True so cursor/schema live in the main file's _dlt tables. duckdb sql_client has attach() (sql_client.py:165-173); duckdb==1.5.6. | src/adops/infrastructure/warehouse_lock.py | 'Lock held only for the copy-in' conflicts with the whole-run flock; the Staging File gives atomicity and a short in-file write window unless the lock model changes. A separate dlt destination writes its own _dlt tables in the Staging File; Mongo first-run cursor state must reach the main file. Spike: load Batches into the Staging File, ATTACH, CREATE OR REPLACE AS SELECT in one transaction, update main dlt schema/state. |
| conflict: ADR-0018 Staging File lock wording | ADR-0018:26 says the Warehouse is locked minutes rather than hours, but the run holds the flock throughout. | docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md | Amend the ADR, or plan releasing the flock during batching (out of scope). |
| Pending Load interaction | _finish_pending_load (dlt_sync.py:643-670) replays/aborts leftover packages of the Step's main pipeline only (should_replay 635-640). | src/adops/infrastructure/dlt_sync.py | Use a separate staging pipeline name/dataset so h32 replay never touches it; add leftover Staging Copy/File cleanup at Step start. |
| _drop_not_null / staging dataset naming | _drop_not_null (957-964) relaxes NOT NULL in visible and <dataset>_staging (tests 1524-1537, 1648-1701). dlt names staging '<dataset>_staging'; Branch 'br_x__raw_shop_staging'; enable_dataset_name_normalization=False for Branch (208-211); raw_schemas assertions at test_dlt_sync.py:1697-1699. | src/adops/infrastructure/dlt_sync.py | Staging Copy name must not collide with <raw>_staging, must respect Branch Schema names (SchemaLayout.raw), and be covered by drop-Branch cleanup (warehouse_schemas.py). |
| tests: connector harness | tests/connectors/conftest.py ProjectOnDisk (177-266) writes dev/stage on DuckDB only, accepts heavy_limit, runs via run_context/run_and_record; ConnectorProject.sync builds DltSync directly (125). MariaDB is in the connector-mysql matrix. Each job 15 min. test_heavy_reads.py (184 lines) uses LIMIT rows 2 and asserts PASSED with warn notes. | tests/connectors/conftest.py | Connectors prove only the DuckDB Staging File; Postgres Swap proven in unit tests with ADOPS_TEST_POSTGRES_DSN. Batch Size needs a test-only override (not adops.yaml). Existing heavy connector tests will take the batched path and must still pass. |
| tests: unit fakes | RecordingSync (fakes.py:218-318) records events; RecordingHeavyReadSlot (874), FakeEnvironmentWarehouse (915), FakeRunHandle.sync (1018); test_heavy_reads.py (598 lines). | tests/unit/application/fakes.py | Every Sync port change goes into RecordingSync with ordered events so 'checks before swap' and 'free-space before preflight' can be asserted; FreeSpace fake here. |
| needs: Source size for the estimate | present: HeavyFacts.bytes (heavy_read.py:184-192) from source_statistics.table_size (Postgres pg_total_relation_size, MySQL data+index, MSSQL query; 32-38, 87-122); Mongo $collStats storageStats.size (mongo_source.py:165-170), None for views/capped/failures. | src/adops/infrastructure/source_statistics.py | bytes None -> size unknown: warn and still batch; domain rule takes bytes only. |
| guard g1 | branch=true, fail_under=100 (pyproject.toml:86,90); Postgres paths need ADOPS_TEST_POSTGRES_DSN. | pyproject.toml | Each phase ships its unit tests; Postgres Swap covered against test Postgres; crash/cleanup branches tested. |
| guard g7 | connector jobs timeout-minutes 15 (ci.yml:101-189). | .github/workflows/ci.yml | Tiny tables, lowered heavy_limit, small Batch Size; fake free-space via an injectable seam. |
| guard g3/g4 | Identifier Guard scans ADR, GLOSSARY, docs/roadmaps json, discoveries. | scripts/identifier_guard.py | Spike notes must not include machine paths, hostnames or DSNs. |
| guard missing: layer purity tests | tests/unit/application/test_application_purity.py and tests/unit/domain/test_domain_purity.py fail on framework/os/pathlib imports in application/domain. | tests/unit/application/test_application_purity.py | Free-Space rule in domain without shutil/pathlib; application calls a port; disk, ATTACH, Swap SQL, file removal in infrastructure. |
| conflict: GLOSSARY says unplanned big Incrementals are batched | GLOSSARY.md:82 Heavy Read entry says any run over the limit including an unplanned big Incremental is written batch by batch into a hidden copy. | GLOSSARY.md | Correct the wording in the docs phase; add Staging Copy, Staging File, Swap, Batch, Free-Space Check. |
| needs: ADR-0018 deferred items | present: ADR-0018:23-32 Deferred section; blockers.md:110,115 hold the open h43 questions this horizon answers. | docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md | Docs phase moves the first three items to decided (Postgres = skipped with a note); close blockers with the spike result. |

## Repo guards this plan works under

| Guard | Enforces | When | Defined in | Phases |
|---|---|---|---|---|
| g1 | Unit tests pass with 100% line+branch coverage; needs ADOPS_TEST_POSTGRES_DSN |  | .github/workflows/ci.yml + pyproject.toml [tool.coverage] | 1, 2, 3, 4, 5 |
| g2 | ruff check E,F,W,I,B,UP, line-length 100 |  | pyproject.toml [tool.ruff] | 2, 3, 4, 5 |
| g3 | Blocks staged .md, docs/**/*.json and site files with IPs, private hostnames, AWS account ids or .env values |  | .githooks/pre-commit -> scripts/identifier_guard.py | 1, 6 |
| g4 | Identifier Guard over every tracked in-scope file |  | .github/workflows/ci.yml (Identifier Guard) | 1, 6 |
| g5 | Wheel contains every template file |  | .github/workflows/ci.yml (wheel listing) | — |
| g6 | Docker e2e passes in two matrix jobs within 20 min each |  | .github/workflows/ci.yml (e2e matrix) | 6 |
| g7 | Connector suite passes on MySQL 8.4, MariaDB 11.4, SQL Server 2022, MongoDB 8 within 15 min each |  | .github/workflows/ci.yml (connector jobs) | 6 |
| g8 | A v* tag publishes to PyPI |  | .github/workflows/release.yml | 6 |
| g9 | Measure free disk before VMs or big builds/spikes |  | user auto-memory check-disk-before-vms.md | 1 |

## Out of Scope
- Throttling (CPU priority, max_docs_per_second) — user excluded; stays deferred in ADR-0018
- Branch slice — user excluded; needs its own horizon to reconcile with ADR-0013 Checks and the ADR-0022 keep-column Branch re-sync
- Stopping (HEAVY_POLICY WARN->STOP in dev/Branch) — user excluded; an explicit release decision
- Heavy-read webhook alert — user excluded; tied to the stop release
- Batched or all-or-nothing Incremental merge loads — scope is replace loads; merge loads have no yesterday's table to keep
- Batched staging for LIGHT reads — user answer: small tables load as today
- Free-Space Check on a Postgres Warehouse — user answer: skipped with a note
- Refusing size-unknown heavy reads — user answer: warn and still batch
- A user-facing Batch Size setting or Batch Size in the Step Fingerprint — not requested; h43 precedent
- Replacing the SQL preflight exact COUNT(*) with a statistics estimate — known gap, not required
- Splitting/refactoring dlt_sync.py beyond what the batch path needs — its own audit horizon
- PyAirbyte Sources — none exist yet (MAP #41)
- Merging the PR or a PyPI release — done bar is a draft PR, no release
- AWS or real-Server soak of heavy loads — connector cases are the proof
- Separate DuckDB Staging File beside the Warehouse file — only in a later round and only if phase 0 measures real main-file bloat
- Routing every replace table (light ones too) through the Staging Copy and Swap
- Per-Batch pipeline.run loop and a BATCH_SIZE for SQL Sources — rejected: sql_table already streams 50k-row chunks
- Shorter DuckDB lock held only for the copy-in — whole-run lock stays

## Success Criteria
- 1) A Full Refresh read (SQL or Mongo, including pii reloads, which keep drop-first) whose Heavy Verdict is APPROVED, UNAPPROVED, STALE or SIZE_UNKNOWN loads into a Staging Copy: SQL by one streamed dlt run, Mongo by one-cursor Batches. Mongo Incremental first runs use one-cursor Batches but no Staging Copy or Swap. SQL Incremental first runs, backfill, merge runs and LIGHT reads keep today's path and output, proven by unchanged existing tests; a Warehouse Switch reload is covered as an ordinary Full Refresh. 2) The Staging Copy replaces the visible table only after every whole-table Check (shape/Breaking Change, ADR-0013 Built-in, declared, Child, volume) passes; a failure or a killed run leaves Yesterday's Table, its rows and schema snapshot unchanged; the next Step start removes a leftover Staging Copy and the staging pipeline's pending load packages. 3) The first phase is a recorded spike that fixes the one Swap SQL per Warehouse (TRUNCATE or DELETE + ALTER for new columns + INSERT with an explicit column list, in one transaction), the Staging Copy naming and staging pipeline name, measures DuckDB main-file bloat and the peak disk ratio, and records how the main dlt pipeline's schema learns tables and columns the Swap created; the result is a 'Staging design' section in ADR-0018. 4) On DuckDB the whole-run Warehouse lock is unchanged (the gain is an all-or-nothing load); a separate Staging File is deferred and built only in a later round if the spike measures real bloat; dlt state in the main file stays correct, and a table can move between the staged and light paths in either direction. 5) A Free-Space Check runs before a heavy replace read on a DuckDB Warehouse: Server disk vs the Source-statistics size times the multiplier measured in the spike; SHORT fails the Step before any row is read with a clear message, Yesterday's Table stays; size unknown warns and continues; Postgres is skipped with a Step note; the verdict is a pure domain rule; HEAVY_POLICY stays warn-only. 6) MongoDB heavy collections (main and Child tables) load without holding the whole collection in memory; at most one Batch (fixed internal size 10,000) is held. 7) Gates: 100% unit line+branch coverage (ADOPS_TEST_POSTGRES_DSN), ruff, Identifier Guard; connector cases with a lowered Heavy Limit pass on MySQL 8.4, MariaDB 11.4, SQL Server 2022 and MongoDB 8 within 15 min, covering a successful Swap, a failed Check keeping Yesterday's Table and a Free-Space refusal; the e2e matrix stays green. 8) ADR-0018 records the staging design, the Free-Space Check as decided, the Staging File as deferred, and throttling, Branch slice, stopping and alert as still deferred; GLOSSARY gains the new terms. 9) A draft PR on a horizon branch has green CI; nothing merged or released.
- Measure Swap and Staging Copy options: ADR-0018 has a committed 'Staging design' section naming the Staging Copy naming rule, the staging pipeline name and the one Swap SQL used on Postgres and DuckDB, each backed by a measured result from the spike, including the measured DuckDB main-file bloat.
- Add staged load and Swap to Sync port: Unit tests in tests/unit/application/test_heavy_reads.py prove, with RecordingSync's ordered events, that a heavy replace table is swapped only after every Check passed and before the schema snapshot is saved, and discarded on any failure.
- Add SQL Staging Copy load and Swap: tests/unit/infrastructure/test_staging_load.py passes on Postgres and DuckDB, showing a heavy SQL Full Refresh loaded into a Staging Copy and made visible by one Swap transaction, a failed Check leaving yesterday's table unchanged, and no Staging Copy left after either outcome.
- Add Free-Space Check before heavy DuckDB reads: Unit tests show a heavy DuckDB Step whose Source-statistics size times the measured multiplier exceeds free disk fails as NotEnoughDiskSpaceError before preflight runs, with yesterday's table untouched.
- Add batched MongoDB loads into the Staging Copy: tests/unit/infrastructure/test_mongo_batches.py passes, showing a heavy MongoDB collection with Child tables read through one find() cursor per pass with batch_size, loaded into Staging Copies and swapped together, with at most one Batch of documents in memory and no skip/limit/sort calls.
- Test staged loads on real Sources and document: A draft PR on a horizon branch whose CI is green, including tests/connectors/test_staged_loads.py passing on MySQL 8.4, MariaDB 11.4, SQL Server 2022 and MongoDB 8.

## Candid Review

- **Final verdict: Go** (second review). The first review returned **Rethink**: its biggest worry was a per-Batch SQL loop that dlt's streamed `sql_table` already makes unnecessary, together with two Swap mechanisms, a separate DuckDB Staging File holding copied dlt state, and MongoDB paging. The user chose the simpler path, which cut the plan from 7 phases to 6: one streamed dlt run for SQL, one shared Swap SQL, the DuckDB Staging Copy as a schema in the Warehouse file, and MongoDB read through one cursor.
- **Biggest worry (second review):** `INSERT ... SELECT *` breaks on column drift. Fixed: the Swap adds new columns, then inserts with an explicit column list.
- **Size checks:**
  - MongoDB memory: one Batch of 10,000 docs × 1–16 KB is 10–160 MB, against the whole collection today. Within single-VM Server RAM — ok.
  - DuckDB disk: Staging Copy, new rows, unreclaimed blocks and the local package come to about 3–4× the Source size. The free-space check uses the multiplier phase 1 measures. 86 GiB was free locally at planning — ok.
  - Staging pending package after a killed run: at most 1× the table size, and Step-start cleanup removes it — ok.

## Alignment Preview

- The user redirected once (1 of 2), choosing the simpler path after the Rethink.
- The second review's 4 concerns were folded in with the user's yes:
  - explicit column list in the Swap;
  - MongoDB Incremental first runs batch but skip the Swap;
  - cleanup of staging pending packages;
  - the free-space multiplier comes from the spike measurement.

## Quality Gate

- **Path:** full. The critic ran once.
- **Blockers:** 1 raised, 0 discarded on evidence, 0 downgraded, 1 confirmed. `success-coverage`: the success criteria still described the plan from before the Rethink.
- **Majors:** 1, `testable-rubrics`. No rubric covered a table moving between the staged and light paths.
- **Healed directly** (every fix proposal was explicit and mechanical, so no separate healer call was made):
  - rewrote the objective, the success definition and success criterion 1;
  - updated the ubiquitous language (Batch is MongoDB-only; Staging File is deferred);
  - added a staged → light → staged round-trip test to phase 3 and a matching spike step to phase 1;
  - relabelled phase 2 as cross-cutting;
  - added the g4 guard note to phase 1;
  - named the MongoDB service in phase 6's check;
  - removed duplicate deferred entries.
- **Accepted debt:** none of the minors were left unaddressed.
- **Verification call:** not run.
- **Final verdict:** passed after heal.

## Cost

- Agent calls: 13 against a budget of 9–11.
- What ran over: the Rethink redirect added a Stage 3 re-run and a second candid review.
- What was saved: the gate was healed directly, without a healer call.

## Full analysis

**Domain shape:** business — The objective is data-platform domain rules (which reads are heavy, when a reload may replace yesterday's table, when a Step must refuse for lack of space) expressed as pure domain verdicts in the project's DDD layering, even though much of the work sits in infrastructure adapters.

| Term | Meaning |
|---|---|
| Heavy Verdict | The h43 domain outcome for a Sync table read; approved, unapproved, stale and size unknown on a Full Refresh send the table down the staged path. |
| Staging Copy | The hidden adops-owned table (a schema in the Warehouse) a heavy Full Refresh loads into, invisible until the Swap and dropped after it or on any failure. |
| Batch | MongoDB only: a bounded group of documents (fixed internal size 10,000) read through one open find() cursor, so at most one Batch is held in memory. |
| Swap | One all-or-nothing transaction that empties the visible table, adds any new columns, and inserts the Staging Copy's rows with an explicit column list, after every whole-table Check passed. |
| Staging File | Deferred: a separate DuckDB file beside the Warehouse, built in a later round only if the spike measures real main-file bloat. |
| Free-Space Check | A pure domain rule before a heavy Full Refresh on DuckDB comparing free Server disk with the Source-statistics size times the multiplier measured in the spike; fails the Step before any read when short. |
| Yesterday's Table | The visible table and its schema snapshot as before the run; a failed, refused or killed heavy load leaves them untouched. |
| Heavy Limit | The rows/bytes threshold above which a read is heavy; connector cases lower it. |

**Assumptions**
- confirmed: scope this round = staging loads + DuckDB Staging File + Free-Space Check; throttling, Branch slice, stopping, alert out
- confirmed: only heavy reads (APPROVED, UNAPPROVED, STALE, SIZE_UNKNOWN on replace-kind reads) take the batched path; heaviness reuses domain/heavy_read.judge_heavy_read
- confirmed: Postgres Swap mechanism decided by a spike in the first phase; adops copy+rename is the fallback
- confirmed: not enough free space stops that table's Step before reading; a new rule separate from HEAVY_POLICY (stays all-WARN)
- confirmed: MongoDB included; heavy collections load in Batches
- confirmed: size unknown warns and still batches
- confirmed: Postgres Warehouse skips the Free-Space Check with a note
- confirmed: done bar as h41-h43 (100% coverage, connector cases, ADR-0018, GLOSSARY, draft PR green, no release)
- Incremental merge loads are not batched or swapped; a backfill over the limit is batched only if it is a replace load in code (the spike records which)
- Batch Size is a fixed internal default (overridable only in tests), not a Project setting, not in the Step Fingerprint
- Free-space estimate from HeavyFacts.bytes (rows as fallback only if the spike shows bytes is usually missing); ~3x DuckDB multiplier from ADR-0018
- Whole-table Checks are judged on the full Staging Copy before the Swap; per-Batch work is shape/Breaking Change only; schema snapshot saved only after the Swap
- SQL preflight exact COUNT(*) gap stays unless batching makes it free
- Batch loop, Swap, Staging File and disk measurement live in infrastructure behind ports with fakes
- Free disk is measured before any spike or big local build
- At most 7 phases, the first being the swap spike
- confirmed: pii reloads keep drop-first semantics; a failed heavy pii reload leaves the table missing until the next run (forbidden values never stay visible)
- confirmed: DuckDB lock model unchanged (whole-run flock); the Staging File gives an all-or-nothing load, ADR-0018 lock-time wording corrected
- Batched replace path = FULL_REFRESH (SQL+Mongo) and Mongo INCREMENTAL_FIRST_RUN; SQL Incremental first run (merge into empty) and backfill keep today's path; Warehouse Switch is covered as an ordinary Full Refresh
- confirmed: candid Rethink accepted — simpler path: SQL one streamed dlt run into the Staging Copy (no Batch loop), one shared Swap SQL on Postgres and DuckDB, Mongo batches through one find() cursor, 6 phases
- confirmed: Swap adds new Staging Copy columns to the visible table, then inserts with an explicit column list
- confirmed: Mongo Incremental first runs batch through one cursor but skip the Staging Copy and Swap (no Yesterday's Table)
- confirmed: Step-start cleanup also removes the staging pipeline's pending load packages
- confirmed: Free-Space multiplier set from the spike's measured DuckDB peak ratio
- confirmed: MONGO_BATCH_SIZE = 10,000, test-only override

**Risks**
- dlt may not support loading one resource across several packages into a staging dataset kept between pipeline.run calls; adops may need its own staging tables and a hand-rolled Swap, growing dlt_sync.py (~979 lines)
- dlt staging-optimized replace drops/renames or recreates the table, which can break dependent views (dbt models) and grants; the rename fallback must handle OID-bound views
- The dlt DuckDB destination may not accept a separate file for one table without splitting _dlt_ state tables; the copy-in may hold the lock too long for multi-GB tables
- Crash recovery mid-staging interacts with Pending Load replay/abort (h32), the pii marker, Warehouse Switch move-aside; a half-written Staging Copy could be replayed or swapped by mistake
- Removing Mongo's read-everything preflight touches MongoFeed.preflight/take, Sampled PII Warning, Child flattening, redaction and Heavy Read Slot ordering
- Source-statistics size estimates may differ a lot from DuckDB's size, giving false refusals or a disk that fills anyway
- A killed run can leave a Staging Copy occupying disk and trigger the h29 Disk Alert
- Connector CI jobs must cover batched, failure and refusal cases within 15 min; lowered limits must not leak into production defaults
- Light-table behaviour, Step Fingerprints and Run Log output must stay byte-identical or Changed Steps reruns everywhere
- The free-space refusal is the first heavy-read-related Step failure while h43 decided heavy reads only warn; ADR-0018 must say clearly it is not the warn-to-stop flip
- Vision drift: these horizons harden production Sources beyond the v1 success list (accepted by the user)
