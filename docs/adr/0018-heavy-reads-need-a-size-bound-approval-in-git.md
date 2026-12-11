# Heavy reads need a size-bound approval in Git and must never be the Server's bottleneck

A large Sync read slows the live Source, can fill the Server's disk, and can lock the Warehouse, whatever the Source is. So a Sync table read larger than a per-Project limit is a Heavy Read, and it should run only with a written approval committed through Git: `heavy: {reason: …, approved_at_size: 4 GB}` on the table's Pipeline entry. The limit is `heavy_limit: {rows: …, size: …}` in `adops.yaml`, and defaults to more than 1 million rows/documents or 1 GB. The Assistant must ask the user before writing that line, and merging the PR is the approval for stage and prod. It is a line in Git rather than a terminal prompt because scheduled runs have nobody at a terminal, and it matches how Breaking Changes and skipped Checks are already accepted (ADR-0013, ADR-0015).

This is being built in rounds. The first round (below) ships the approval, the size check and one heavy read per Server, and only warns. The second round ships the staged load path for heavy Full Refresh tables, MongoDB Batches and the Free-Space Check. Later rounds turn warnings into stops.

## What the first round ships

**Size is measured at Sync start, from the Source's own statistics.** Before any row is read, each table's size comes from statistics the Source already keeps: `pg_class` on Postgres, `information_schema.tables` on MySQL and MariaDB, `sys.dm_db_partition_stats` on SQL Server, and `$collStats` on MongoDB (a collection's Child tables are covered by it). Nothing reads table rows to measure size. `adops validate` stays offline: it checks only that a `heavy:` line has the right form (a reason, and a size such as `2M rows` or `40 GB`), and never connects to a Source. A size that cannot be read (no permission, a view, statistics never gathered) gives a warning that the table is treated as heavy, never a failed Step.

**What needs approval:** a Full Refresh, an Incremental table's first run, and every automatic reload that reads a whole table: a reload after a `pii` setting gets stricter, after a Redaction Rule changes, after an accepted `pii` change (ADR-0022, ADR-0023), after a Warehouse switch, and a backfill whose rewound window is over the limit. These are judged exactly like a first run. The `pii`, redaction and backfill warnings say why the table was read whole; after a Warehouse switch no cursor is saved yet, so each Incremental table is simply judged as a first run.

**Incremental runs are judged every run.** When the cursor leads an index on the Source, adops counts the rows the cursor filter matches. A run over the limit is an Unplanned Big Incremental Run (a migration touched every row): it needs no approval, but it holds the Heavy Read Slot and warns ("`orders`: 20,000,000 rows changed this run"). When the cursor has no index, adops does not count, because counting would scan the whole table; instead it gives a Cursor Index Warning, since every Incremental run of that table scans the whole table.

**Approvals go stale** when a table grows past 3× its `approved_at_size`. The warning asks for the line to be renewed in a PR.

**Everything only warns in this round, in every Environment, dev and Branch included.** An unapproved, stale, unmeasured, unplanned big or unindexed read adds a Step note, shown in the run output, the Run Log and the Assistant's replies. Runs, Step results and exit codes do not change, and no webhook alert is sent for a warning. Which outcome warns and which stops is one policy table in the domain, so the release that starts stopping changes only that table.

**Approvals never rerun Steps.** The `heavy:` line is left out of the Step Fingerprint and `heavy_limit` is left out of the Settings Marker, so adding or renewing an approval, or changing the limit, does not make a deploy rerun a Sync.

**The Heavy Read Slot: one heavy read per Server at a time.** A Step that reads any table over the limit, approved or not, or a table whose size could not be measured, takes the Heavy Read Slot once, before its first heavy table, and holds it until the Step ends. When the Dagster metadata Postgres settings are present it is a session advisory lock there, in its own key space, shared by the Server and every CLI run that has those settings. Without them it is a file lock in the Project's `.adops` folder, which only keeps CLI runs on the same machine apart and is not shared with the Server. While a run waits for the slot it steps aside from its Warehouse-wide lock, so a waiting heavy read never blocks light runs. `adops run`, `adops backfill` and the Server wait up to 2 hours and print one waiting line; the Assistant's runs try once and reply that the slot is busy. A Step that does not get the slot fails without retry, naming its heavy tables.

## What the second round ships

Decided from a measured trial on dlt 1.32.0 and DuckDB 1.5.6: a 1,000,000-row Postgres Source table (5 columns, 128 MB by `pg_total_relation_size`), loaded into a Postgres Warehouse and into a DuckDB Warehouse. The connector suite proves the staged path on MySQL 8.4, MariaDB 11.4, SQL Server 2022 and MongoDB 8 into DuckDB: a Swap, a failed Check that keeps yesterday's rows, and a Free-Space refusal.

**What it gains.** A heavy Full Refresh table now loads all or nothing: the Source is read into a hidden Staging Copy, the Checks run on it, and only then does one transaction replace the visible table. A failed Check, a Breaking Change, an error or a killed run keeps Yesterday's Table. It does not shorten any lock: a run still holds the DuckDB Warehouse lock for its whole length, exactly as before.

**Which reads use it.** Only a heavy Full Refresh table (approved, unapproved, stale or of unknown size) loads through a Staging Copy. Light tables load as today, straight into the visible table, so a failed Check on a light table still leaves that run's rows in place: the Yesterday's Table guarantee is for heavy tables only. `pii` reloads keep dropping the table first. A MongoDB Incremental table's first run loads through the Step's own pipeline as today, because it has no yesterday's table to keep.

**The Staging Copy.** The heavy table is read in one streamed dlt run (the SQL reader already fetches 50,000 rows at a time) into a schema of its own:

- **Schema name: `heavy_<source>`**, made with the same Branch prefix as the raw schema, so `raw_shop` gets `heavy_shop` and a Branch's `br_feature_x__raw_shop` gets `br_feature_x__heavy_shop`. It never ends in `_staging`, because dlt empties `<dataset>_staging` at the start of every load. It never starts with `raw_`, because `raw_shop_heavy` would be the raw schema of a Source named `shop_heavy`. `heavy_` is 6 bytes, which fits the 8 bytes the Branch name budget keeps for `_staging`. Dropping a Branch's schemas by prefix drops its Staging Copies too.
- **Pipeline name: `adops_<pipeline>_<step>-heavy`.** Names must match `^[a-z][a-z0-9_]*$`, so the hyphen means this name can never be a Step's own pipeline name. Its local folder is separate, so the Pending Load replay, which only looks at the Step's own pipeline, never sees it: right after a Staging Copy load, the Step's own pipeline had no pending data. Its local folder is deleted before each Staging Copy load and after each Swap or discard, so a killed Staging Copy load is never replayed. Its loaded package is deleted as soon as the Staging Copy load finishes (see the Free-Space multiplier).
- **It loads with `replace_strategy="truncate-and-insert"`**, so dlt creates no `heavy_<source>_staging` schema. In the trial, only the Staging Copy appeared next to the raw schemas.

**The Swap.** Once every Check has passed, one transaction makes the Staging Copy visible. Columns come from the Staging Copy in its own order, and are always listed by name:

```sql
-- Postgres
BEGIN;
ALTER TABLE raw_shop.orders ADD COLUMN "channel" character varying;  -- only for a Staging Copy column the visible table lacks
TRUNCATE raw_shop.orders;
INSERT INTO raw_shop.orders ("id", "customer", "amount", "created_at", "note", "channel", "_dlt_load_id", "_dlt_id")
  SELECT "id", "customer", "amount", "created_at", "note", "channel", "_dlt_load_id", "_dlt_id" FROM heavy_shop.orders;
COMMIT;

-- DuckDB
BEGIN TRANSACTION;
ALTER TABLE raw_shop.orders ADD COLUMN "channel" VARCHAR;  -- only for a Staging Copy column the visible table lacks
DELETE FROM raw_shop.orders;
INSERT INTO raw_shop.orders ("id", "customer", "amount", "created_at", "note", "channel", "_dlt_load_id", "_dlt_id")
  SELECT "id", "customer", "amount", "created_at", "note", "channel", "_dlt_load_id", "_dlt_id" FROM heavy_shop.orders;
COMMIT;
```

Added column types come from the Staging Copy (`format_type` on Postgres, `information_schema.columns` on DuckDB). A column the visible table has and the Staging Copy lacks is left in place and gets NULLs, because dlt never drops columns either. When the visible table does not exist yet, the transaction starts with `CREATE TABLE raw_shop.orders AS SELECT * FROM heavy_shop.orders WITH NO DATA` on Postgres, which the trial ran (`... LIMIT 0` on DuckDB). When the read found no rows, dlt creates no table in the Staging Copy, and the Swap empties the visible table, as a light Full Refresh of an empty table does. After a successful Swap the Staging Copy is dropped with `DROP SCHEMA heavy_shop CASCADE`. A failed Check, a Breaking Change or an error drops it the same way, and yesterday's table is kept. A run killed before that leaves the schema behind; the Step's next staged load drops it first.

| Measured on 1,000,000 rows | Postgres | DuckDB |
|---|---|---|
| Staging Copy load (one streamed dlt run) | 32.5 s | 66.0 s |
| Swap | 3.34 s | 0.14 s |
| Swap after a Source column was added between runs | 3.12 s, new column filled on all rows | 0.15 s, new column filled on all rows |
| Process killed after the INSERT, before COMMIT | 1,000,000 rows kept, the 1,000 changed rows not visible, table OID unchanged | 1,000,000 rows kept, the 1,000 changed rows not visible; the Swap retried after reopening took 0.16 s |

**Why not `staging-optimized`.** dlt's own staged replace is not used because it drops the visible table. On Postgres the Swap kept the visible table's OID, a `GRANT SELECT` and a dependent view (which still returned all 1,000,000 rows) through both Swaps. dlt's replace changed the table's OID and lost the grant. With a view on the table it failed with `cannot drop table ... because other objects depend on it`. The Step's own pipeline keeps `insert-from-staging` for light tables.

**dlt state.** Dropping the Staging Copy schema also removes its `_dlt_loads`, `_dlt_version` and `_dlt_pipeline_state` rows. Afterwards the Step's own pipeline still restored its state from its raw schema (one state row, version unchanged), so nothing the Step's pipeline keeps lives in the Staging Copy. The visible rows keep the Staging Copy's `_dlt_load_id`. adops never reads `_dlt_loads`, so that load id points nowhere and harms nothing. The Step's own dlt schema learns a table or column the Swap created on its next load: after the Swap created `customers`, and later after it added `tier` to it, a light load through the Step's own pipeline succeeded both times. dlt compares its schema with the Warehouse's real columns and adds only what is missing, so no schema copying is needed, and a table can move from the staged path back to the light path and back again. Because the Staging Copy holds no cursor, a table that keeps a cursor never loads through it: a MongoDB Incremental table's first-run cursor is written to the Step's own pipeline state, saved in its raw schema's `_dlt_pipeline_state`, where the next Incremental run reads it.

**DuckDB disk use.** Warehouse file size, measured with its WAL:

| Moment | File |
|---|---|
| Before the heavy run (the visible table already loaded) | 85.5 MB |
| After the Staging Copy load | 129.2 MB |
| After the Swap | 170.9 MB |
| After dropping the Staging Copy | 170.9 MB |
| After dropping it and running `CHECKPOINT` | 170.9 MB (unchanged) |
| After a second heavy run, drop and `CHECKPOINT` | 129.0 MB |

DuckDB does not give back the blocks of deleted rows and the dropped schema, and `CHECKPOINT` did not shrink the file. The next heavy run reuses those blocks: after a second heavy run the file was 129.0 MB, and after a third Staging Copy load it was 172.8 MB. So it stayed between 1.5× and 2× the visible table's size instead of growing with each run. *A separate DuckDB Staging File is deferred to the next round.* The extra space is real but bounded, and it would not shorten the Warehouse lock.

**Free-Space multiplier.** The trial deleted dlt's loaded package right after the Staging Copy load. With that order, the peak extra disk was 91.2 MB during the load (the Staging Copy plus the 47.4 MB load package) and 85.5 MB during the Swap (the Staging Copy plus the new rows), or **0.71×** the Source-statistics size. If the package were kept until after the Swap, the peak would be 43.7 + 41.7 + 47.4 = 132.8 MB, or **1.04×**. So the loaded package is deleted as soon as the Staging Copy load finishes, before the Checks and the Swap.

**The Free-Space Check.** Before any row is read, a Step that stages tables into DuckDB compares the free disk by the Warehouse file and by the Environment's dlt state folder (the smaller of the two) with **`DUCKDB_PEAK_MULTIPLIER = 1.5`** × the staged tables' summed Source-statistics size. That is about twice the measured 0.71× peak, and still 1.44× the worst order, because data that compresses worse than the trial rows, or Source statistics that undercount, would need more. When the disk is short, the Step fails before reading the Source, without retry, naming the tables, the needed and the free size, and keeping Yesterday's Table. This refusal is a new rule of its own, not the warn-to-stop flip of the heavy-read policy table: unapproved and stale reads still only warn. When the Source size or the free disk cannot be measured, the read goes ahead with a Step note. On a Postgres Warehouse the check is skipped, with a Step note saying so. The check runs again when a `pii` reload turns a table heavy mid-Step.

**MongoDB Batches.** A heavy collection, staged or an Incremental first run, is never held in memory whole. It is read twice, each time through one `find()` cursor: the first pass only tallies document shapes (so the Child tables and Breaking Changes are known before loading), and the load pass hands dlt one Batch of documents at a time. The Batch size is fixed at 10,000 documents (`MONGO_BATCH_SIZE`); it is not an `adops.yaml` setting, and only tests lower it. Neither pass pages with `sort`/`skip`/`limit`, which is slow on big collections and can miss or repeat documents written meanwhile. A collection's Child tables load into the same Staging Copy and are swapped in the same transaction as the collection. SQL Sources need no Batch loop: dlt's SQL reader already streams 50,000 rows at a time into one Staging Copy load.

## Deferred to later rounds

- **A separate DuckDB Staging File.** The Staging Copy stays a schema inside the Warehouse file. The extra space it leaves is bounded (see DuckDB disk use), and a separate file would not shorten the Warehouse lock.
- **Releasing the DuckDB Warehouse lock while a heavy table loads.** dlt state restore and the readers that expect the whole-run lock (dbt, read-only checks, the Assistant) would all need to change.
- **Routing every replace table through the Swap,** so a failed Check keeps Yesterday's Table for light tables too. Its cost in time and disk, and its effect on Step Fingerprints and Run Log output, are not measured yet.
- **Throttling:** low CPU priority for heavy Steps and a per-table `max_docs_per_second`.
- **A Branch slice:** when a PR changes a heavy Sync Step, the Branch would read only 100,000 rows spread across the oldest, the newest and random ones, and mark whole-table Checks "skipped on Branch: partial read".
- **Stopping.** The next round stops unapproved and stale heavy reads in dev and Branch runs while stage and prod keep warning, so a scheduled prod run never fails at 02:00 over growth.
- **An alert** for heavy-read warnings in stage and prod, which needs a warning carrier the alerts module does not have yet (it sends only failures).

**Considered Options:** a terminal prompt on each run (scheduled runs have nobody to answer it); measuring size in `adops validate` (validate would need Source credentials and a live connection, and the size can change between validate and the run); a warning only, for ever (nobody approves the cost); approving every first run whatever its size (approvals become routine and go unread); an approval without a size (a table approved at 2M rows silently covers 50M a year later); letting automatic reloads skip approval (a `pii` change would quietly read a 50M-row table whole); blocking unplanned big Incremental runs (fails normal nights); counting changed rows without a cursor index (the count itself is the full scan it warns about); stopping runs in the first round (it would change existing Pipelines without notice); refusing heavy reads into DuckDB (full DuckDB support is required); reading the whole table on every Branch push; in the second round, dlt's own staged replace (it drops the visible table, breaking views and grants), a SQL Batch loop (dlt already streams), paging MongoDB with `skip`/`limit`, and turning the heavy-read warnings into stops at the same time as the Free-Space refusal.
