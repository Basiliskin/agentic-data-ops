# Next-horizon brief (written by horizon 43 planning, 2026-12-09)

## Recommended scope

The next horizon should do only the batch-by-batch staging load for heavy replace reads (Full Refresh, Incremental first run, auto reloads), on both Postgres and DuckDB Warehouses. That includes the DuckDB separate staging file copied in under the Warehouse lock, crash cleanup of half-written staging, and the free-space check that protects it. It should be driven by the h43 Heavy Verdict and not re-decide heaviness. Start with a short spike, or a first phase, that proves the dlt mechanism for the swap on each Warehouse, because the ADR's 'staging-optimized' differs from today's insert-from-staging, and the rest of the plan depends on what dlt can do. Mongo streaming (removing the read-everything preflight) belongs in this round only if the spike shows a batched Mongo load cannot work without it; otherwise defer it. Hold off on the 100,000-row Branch slice, throttling and the warn-to-stop flip with its webhook alert. The Branch slice needs its own horizon, after the swap path exists, because it must be reconciled with ADR-0013 Checks and the ADR-0022 keep-column Branch re-sync. The stop flip is a release decision the user should make explicitly.

## Unknowns
- Can dlt load a heavy Full Refresh 'one batch at a time into a hidden staging copy, swapped in only after every batch passes' with adops' current flow? Today _load_table (src/adops/infrastructure/dlt_sync.py:479) makes one pipeline.run over the whole resource. Postgres already uses replace_strategy='insert-from-staging' (dlt_sync.py:164), not the 'staging-optimized' that ADR-0018 names. Does a per-batch staging copy need several extract/normalize steps into one load package, a dlt staging dataset kept across pipeline.run calls, or adops-owned staging tables plus a final swap?
- What does 'a Breaking Change or failure in any batch discards the copy and keeps yesterday's table' mean for Incremental merge loads and Child tables (Mongo nested tables)? Is only the replace path (Full Refresh, first run, reload) batched, or must merge loads also be all-or-nothing?
- How do the shape check and the Built-in Checks (ADR-0013: source_rows, duplicate/null keys, accepted values, freshness) run per batch, and which of them can only be judged on the whole staging copy before the swap? Today _measure_warehouse runs on the visible table after the load.
- Mongo preflight (mongo_feed.py:88-137, line 108) loads every document into memory and keeps it until load. Can a batched Mongo load keep memory flat without first redesigning MongoFeed.preflight/take, and how does that interact with the Heavy Read Slot ordering set in h43?
- How does the existing Pending Load / killed-run recovery (_finish_pending_load, should_replay, the pii marker, Warehouse Switch move-aside) behave when a run dies halfway through batched staging? Who cleans up a half-written staging copy or a leftover DuckDB staging file on the next run?
- For DuckDB, can a separate staging file (e.g. warehouse.heavy-<table>.duckdb) be copied into the Warehouse file in one transaction under the existing flock (warehouse_lock.py:239-256) with acceptable lock time, using ATTACH plus CREATE OR REPLACE TABLE ... AS SELECT? Does dlt's DuckDB destination accept a different credentials path for one table's load without breaking its _dlt_ state tables in the main file?
- How should free space be measured for each Warehouse? A Postgres Warehouse may be a remote host with no filesystem access (pg_database_size against what limit?). DuckDB uses the Server's disk: shutil.disk_usage as in dagster_server.disk_used_percent. Which size estimate is used: HeavyFacts.bytes from Source statistics, which may be None or a compressed/on-disk size that does not equal the Warehouse size?
- Does the h43 known gap still hold when batched loads start: the SQL preflight exact COUNT(*) (dlt_sync.py _source_row_count, and again in _load_table for source_rows)? Can the source_rows Check take a statistics estimate or a count taken during batching instead?
- For the Branch slice: how do the 100,000-row slice (oldest/newest/random) and 'skipped on Branch: partial read' fit with ADR-0013 Built-in Checks, with Defer, and with the h40 rule that a Branch re-syncs Steps from first_keep_sync_index (run_pipeline.py:1082-1092)? Would a keep-column re-sync of a heavy table be a full read or a slice?

## Research
- Read src/adops/infrastructure/dlt_sync.py end to end, mainly _load_table, _run, _finish_pending_load, _measure_warehouse, _drop_not_null (with_staging_dataset use) and the destination factories, to see where a batch loop and a swap could go without growing a ~939-line file further.
- Read the dlt docs/source for the installed dlt version on replace strategies (truncate-and-insert, insert-from-staging, staging-optimized) per destination (postgres, duckdb), and on whether a resource can be loaded in several packages into one staging dataset before a single replace.
- Read src/adops/infrastructure/mongo_feed.py (preflight/take/_whole_collection) and mongo_source.py to see what streaming Mongo reads would need.
- Re-read ADR-0013 (built-in checks on every Sync), ADR-0015 (breaking changes accepted through Git), ADR-0022 (PII, Branch keep re-sync) and the amended ADR-0018 from h43 before planning the Branch slice.
- Look at how h43 actually landed: domain/heavy_read.py (HeavyFacts.bytes, needs_heavy_slot, heavy_action), application/heavy_reads.py, infrastructure/source_statistics.py and heavy_read_slot.py, so staging loads reuse the verdict ('is this read heavy') instead of re-deciding it.
- Check the known-gap entries h43 recorded in docs/roadmaps/agentic-dataops/discoveries.md (preflight COUNT(*), any statistics surprises from the connector cases).
- Run a throwaway spike against DuckDB: dlt-load a table into a separate file, then ATTACH it and copy it into the main Warehouse file in one transaction. Time how long the lock is held for a few million rows. Measure free disk first, per the user's disk-safety rule.
- Check how the e2e and connector jobs could exercise a batched load with a lowered Heavy Limit and a small batch size, within the 15/20-minute job limits.

## Decisions needed
- Which reads take the batched staging path: only heavy verdicts (approved, unapproved, stale, size unknown), every replace load, or heavy merge loads too?
- The swap mechanism on a Postgres Warehouse: dlt's built-in staging replace (switching insert-from-staging to staging-optimized, which changes behaviour for every table and for views or grants that depend on it) or an adops-owned staging table plus a rename/swap.
- The DuckDB staging design: a separate staging file and a copy under the lock (as ADR-0018 says) or an alternative, and who owns its cleanup after a crash.
- Batch size and how it is set: a fixed default, a per-Project setting, or per table. Should it be in the Step Fingerprint?
- What free space is checked against which disk or database, the multipliers (1x Postgres, about 3x DuckDB per ADR-0018), what happens when the size is unknown (refuse, warn, or skip the check), and whether a refusal fails the Step under the current warn-only policy.
- Whether the source_rows Check keeps its exact COUNT(*) or moves to a statistics estimate or a count taken during batching, once heavy reads are batched.
- Whether this round also flips heavy_action from WARN to STOP and adds the heavy-read webhook alert (ADR-0018 rollout says the next release stops), or keeps those for a separate release.
- For the Branch slice: how slice rows are chosen per Source (SQL ORDER BY with an index vs TABLESAMPLE; Mongo $sample), which Checks are marked 'skipped on Branch: partial read', and how a slice works with keep-column Branch re-syncs (ADR-0022).
- Whether throttling (max_docs_per_second, low CPU priority) goes in the staging round or stays a separate later round.

## Artifacts to inspect
- docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md (as amended by h43)
- docs/adr/0013-built-in-checks-on-every-sync.md
- docs/adr/0015-breaking-changes-accepted-through-git.md
- docs/adr/0022-pii-column-protection-before-load.md
- src/adops/infrastructure/dlt_sync.py
- src/adops/infrastructure/mongo_feed.py
- src/adops/infrastructure/mongo_source.py
- src/adops/infrastructure/mongo_cursor.py
- src/adops/infrastructure/warehouse_lock.py
- src/adops/infrastructure/environment_warehouse.py
- src/adops/infrastructure/dagster_server.py (disk_used_percent, _disk_sensor)
- src/adops/application/run_pipeline.py (PlannedStep, _reload_for_pii, _branch_start/first_keep_sync_index)
- src/adops/application/pii_cleanup.py
- src/adops/domain/checks.py (SourceFacts, LoadFacts)
- src/adops/domain/heavy_read.py, src/adops/application/heavy_reads.py, src/adops/infrastructure/source_statistics.py, src/adops/infrastructure/heavy_read_slot.py (created in h43)
- tests/connectors/test_heavy_reads.py and tests/connectors/dialects/*.py (created/extended in h43)
- tests/e2e/conftest.py and tests/e2e/test_demo_sync.py
- docs/roadmaps/agentic-dataops/discoveries.md
