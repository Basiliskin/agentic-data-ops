# Heavy reads need a size-bound approval in Git and must never be the Server's bottleneck

A large Sync read slows the live Source, can fill the Server's disk, and can lock the Warehouse, whatever the Source is. So a Sync table read larger than a per-Project limit is a Heavy Read, and it should run only with a written approval committed through Git: `heavy: {reason: …, approved_at_size: 4 GB}` on the table's Pipeline entry. The limit is `heavy_limit: {rows: …, size: …}` in `adops.yaml`, and defaults to more than 1 million rows/documents or 1 GB. The Assistant must ask the user before writing that line, and merging the PR is the approval for stage and prod. It is a line in Git rather than a terminal prompt because scheduled runs have nobody at a terminal, and it matches how Breaking Changes and skipped Checks are already accepted (ADR-0013, ADR-0015).

It was built in rounds. The first round shipped the approval, the size check and one heavy read per Server, and only warned. The second round shipped the staged load path for heavy Full Refresh tables, MongoDB Batches and the Free-Space Check. Both shipped in 0.10.0. The third round stops a read without a valid approval everywhere except stage and prod, and makes the stage and prod Server send an alert before such a read. It shipped in 0.11.0; up to 0.10.0 these reads only warned. The fourth round, in 0.16.0, fixed faults in the staged load path. The fifth round loads light Full Refresh tables through a Staging Copy and a Swap too; it comes with 0.17.0.

## What the first round ships

**Size is measured at Sync start, from the Source's own statistics.** Before any row is read, each table's size comes from statistics the Source already keeps: `pg_class` on Postgres, `information_schema.tables` on MySQL and MariaDB, `sys.dm_db_partition_stats` on SQL Server, and `$collStats` on MongoDB (a collection's Child tables are covered by it). Nothing reads table rows to measure size. `adops validate` stays offline: it checks only that a `heavy:` line has the right form (a real reason, and a size such as `2M rows` or `40 GB`), and never connects to a Source. From 0.11.0 a reason that is still the sample text adops shows, `<why it may be read whole>` or `...`, makes the Pipeline invalid in every Environment. A size that cannot be read (no permission, a view, statistics never gathered) gives a warning that the table is treated as heavy, never a failed Step.

**What needs approval:** a Full Refresh, an Incremental table's first run, and every automatic reload that reads a whole table: a reload after a `pii` setting gets stricter, after a Redaction Rule changes, after an accepted `pii` change (ADR-0022, ADR-0023), after a Warehouse switch, and a backfill whose rewound window is over the limit. These are judged exactly like a first run. The `pii`, redaction, backfill and Warehouse switch warnings say why the table was read whole. After a Warehouse Switch, each SQL or MongoDB table of a Step that has not run since the change and that will be read whole, a Full Refresh or an Incremental table with no saved cursor, is judged with its own reason: "reloaded whole because the Warehouse changed". An Incremental table whose saved cursor dlt restores from the new Warehouse (for example after switching back to a Warehouse it loaded before) keeps reading from that cursor, so it is not a reload. Community tables are still not judged. An explicit cause wins over the Switch: a reload after a `pii` or redaction change or a primary-key retype keeps its own reason, and a backfill stays a backfill.

**Incremental runs are judged every run.** When the cursor leads a usable index on the Source, adops counts the rows the cursor filter matches. A run over the limit is an Unplanned Big Incremental Run (a migration touched every row): it needs no approval, but it holds the Heavy Read Slot and warns ("`orders`: 20,000,000 rows changed this run"). When the cursor has no usable index, adops does not count, because counting would scan the whole table; instead it gives a Cursor Index Warning, since every Incremental run of that table scans the whole table.

**Which index is usable** (from 0.18.0; up to 0.17.0 any index led by the cursor counted, so some counts scanned the whole table). The cursor must be the first column or key, and the index must be able to serve the filter "cursor at or after the saved value". Any other index is treated exactly like no index. A primary key led by the cursor is usable.

- **Postgres:** B-tree and BRIN indexes count. Other kinds, such as hash, do not. Neither do an invalid index, nor one with a special operator class on the cursor, such as `text_pattern_ops`.
- **MySQL and MariaDB:** ordinary indexes count; FULLTEXT and SPATIAL ones do not.
- **SQL Server:** ordinary clustered and nonclustered indexes count; columnstore, hash, XML and spatial ones do not.
- **MongoDB:** ascending and descending indexes count, sparse ones included, since the filter never matches a missing field. An index with a hashed cursor, one that also has a text or 2dsphere key, and a hidden one do not.
- **Partial (filtered) indexes** do not count, with one exception: the whole condition is that the cursor is not null (Postgres, SQL Server) or exists (MongoDB `{cursor: {$exists: true}}`). Real query plans on all three show that such an index serves the filter.

A backfill feels this rule too. With no usable index its window cannot be counted, so it is judged by the size of the whole table. A small backfill of a big table without an approval, whose only cursor index is not usable, therefore stops everywhere except stage and prod. Up to 0.17.0 it ran in every Environment.

**Known limits of the index rule.** adops judges what the database libraries report and sends no extra catalog query.

- An index can look usable when it is not, and then the count may scan the whole table: a MySQL invisible index, a MySQL index whose first part is an expression, a MySQL MEMORY-table hash index or VECTOR index, a disabled SQL Server index, a SQL Server hash primary key, and a Postgres or MongoDB index with its own collation when the cursor is text (dates, numbers and ObjectIds are not affected).
- A BRIN index counts, but when the cursor does not follow the order rows are stored in, it can still read most of the table.
- An index can give a warning it does not deserve: a MongoDB index led by the cursor with a hashed key after it, and a Postgres index with a special operator class that would work, such as BRIN `minmax_multi`. On a partitioned SQL Server table the partitioning column may be reported first, with the same result; this was not tested.

**Approvals go stale** when a table grows past 3× its `approved_at_size`. adops then asks for the line to be renewed in a PR.

**Community Source tables are never judged** (ADR-0024). An Airbyte connector reports no table size, so a Community table has no Source statistics to measure. Its Full Refresh, its Incremental runs (the first one included), its backfills and its reloads (after a `pii` or redaction change, an accepted primary-key retype or a Warehouse switch) need no `heavy:` approval, get no heavy note, never meet a Heavy Read Stop or send a Heavy Read Alert, and `heavy:` on such a table is refused by `adops validate`. This was the user's decision when Community tables gained Incremental reads in 0.14.0: treating every unmeasured table as heavy would stop every Community run outside stage and prod, and the connector, not adops, chooses how much each Incremental read returns.

**The first round (up to 0.10.0) warned in every Environment, dev and Branch included.** An unapproved, stale, unmeasured, unplanned big or unindexed read added a Step note, shown in the run output, the Run Log and the Assistant's replies, and changed no Step result, exit code or alert. The third round replaced this for unapproved and stale reads (see What the third round ships); the other three are still notes. The first round expected that stopping would change only one policy table in the domain. It took more: the rule now also depends on the Environment, the Step had to be judged again before a reload drops anything, and `accept-schema` had to apply the same rule.

**Approvals never rerun Steps.** The `heavy:` line is left out of the Step Fingerprint and `heavy_limit` is left out of the Settings Marker, so adding or renewing an approval, or changing the limit, does not make a deploy rerun a Sync.

**The Heavy Read Slot: one heavy read per Server at a time.** A Step that reads any table over the limit, approved or not, or a table whose size could not be measured, takes the Heavy Read Slot once, before its first heavy table, and holds it until the Step ends. When the Dagster metadata Postgres settings are present it is a session advisory lock there, in its own key space, shared by the Server and every CLI run that has those settings. Without them it is a file lock in the Project's `.adops` folder, which only keeps CLI runs on the same machine apart and is not shared with the Server. While a run waits for the slot it steps aside from its Warehouse-wide lock, so a waiting heavy read never blocks light runs. `adops run`, `adops backfill` and the Server wait up to 2 hours and print one waiting line; the Assistant's runs try once and reply that the slot is busy. A Step that does not get the slot fails without retry, naming its heavy tables.

## What the second round ships

Decided from a measured trial on dlt 1.32.0 and DuckDB 1.5.6: a 1,000,000-row Postgres Source table (5 columns, 128 MB by `pg_total_relation_size`), loaded into a Postgres Warehouse and into a DuckDB Warehouse. The connector suite proves the staged path on MySQL 8.4, MariaDB 11.4, SQL Server 2022 and MongoDB 8 into DuckDB: a Swap, a failed Check that keeps yesterday's rows, and a Free-Space refusal.

**What it gains.** A heavy Full Refresh table now loads all or nothing: the Source is read into a hidden Staging Copy, the Checks run on it, and only then does one transaction replace the visible table. A failed Check, a Breaking Change, an error or a killed run keeps Yesterday's Table. It does not shorten any lock: a run still holds the DuckDB Warehouse lock for its whole length, exactly as before.

**Which reads use it.** *(True up to 0.16.0. Light Full Refresh tables use it too since the fifth round; see What the fifth round ships.)* Only a heavy Full Refresh table (approved, unapproved, stale or of unknown size) loads through a Staging Copy. Light tables load as today, straight into the visible table, so a failed Check on a light table still leaves that run's rows in place: the Yesterday's Table guarantee is for heavy tables only. `pii` reloads keep dropping the table first. A MongoDB Incremental table's first run loads through the Step's own pipeline as today, because it has no yesterday's table to keep.

**The Staging Copy.** The heavy table is read in one streamed dlt run (the SQL reader already fetches 50,000 rows at a time) into a schema of its own:

- **Schema name: `heavy_<source>_<token>`**, made with the same Branch prefix as the raw schema, so `raw_shop` gets a name like `heavy_shop_k3f7q` and a Branch's `br_feature_x__raw_shop` gets `br_feature_x__heavy_shop_k3f7q`. The token is the first five lowercase base32 characters of a SHA-256 over the Pipeline, Step and Source names, so each Step has a schema of its own. (It was one shared `heavy_<source>` before; see What the fourth round fixes.) It never ends in `_staging`, because dlt empties `<dataset>_staging` at the start of every load. It never starts with `raw_`, because `raw_shop_heavy` would be the raw schema of a Source named `shop_heavy`. `heavy_<source>_<token>` is exactly as long as `raw_<source>_staging`, the name the Branch name budget already keeps room for. A Source name over 51 characters is cut in this name to fit the 63 bytes Postgres allows; the token still tells it apart. dlt's own rewriting of dataset names is off for this schema, so it is created under exactly this name. Dropping a Branch's schemas by prefix drops its Staging Copies too.
- **Pipeline name: `adops_<pipeline>_<step>-heavy`.** Names must match `^[a-z][a-z0-9_]*$`, so the hyphen means this name can never be a Step's own pipeline name. Its local folder is separate, so the Pending Load replay, which only looks at the Step's own pipeline, never sees it: right after a Staging Copy load, the Step's own pipeline had no pending data. Its local folder is deleted before each Staging Copy load and after each Swap or discard, so a killed Staging Copy load is never replayed. Its loaded package is deleted as soon as the Staging Copy load finishes (see the Free-Space multiplier).
- **It loads with `replace_strategy="truncate-and-insert"`**, so dlt creates no second `..._staging` schema for it. In the trial, only the Staging Copy appeared next to the raw schemas.

**The Swap.** Once every Check has passed, one transaction makes the Staging Copy visible. Columns come from the Staging Copy in its own order, and are always listed by name:

```sql
-- Postgres
BEGIN;
ALTER TABLE raw_shop.orders ADD COLUMN "channel" character varying;  -- only for a Staging Copy column the visible table lacks
TRUNCATE raw_shop.orders;
INSERT INTO raw_shop.orders ("id", "customer", "amount", "created_at", "note", "channel", "_dlt_load_id", "_dlt_id")
  SELECT "id", "customer", "amount", "created_at", "note", "channel", "_dlt_load_id", "_dlt_id" FROM heavy_shop_k3f7q.orders;
COMMIT;

-- DuckDB
BEGIN TRANSACTION;
ALTER TABLE raw_shop.orders ADD COLUMN "channel" VARCHAR;  -- only for a Staging Copy column the visible table lacks
DELETE FROM raw_shop.orders;
INSERT INTO raw_shop.orders ("id", "customer", "amount", "created_at", "note", "channel", "_dlt_load_id", "_dlt_id")
  SELECT "id", "customer", "amount", "created_at", "note", "channel", "_dlt_load_id", "_dlt_id" FROM heavy_shop_k3f7q.orders;
COMMIT;
```

Added column types come from the Staging Copy (`format_type` on Postgres, `information_schema.columns` on DuckDB). A column the visible table has and the Staging Copy lacks is left in place and gets NULLs, because dlt never drops columns either. When the visible table does not exist yet, the transaction starts with `CREATE TABLE raw_shop.orders AS SELECT * FROM heavy_shop_k3f7q.orders WITH NO DATA` on Postgres, which the trial ran (`... LIMIT 0` on DuckDB). When the read found no rows, dlt creates no table in the Staging Copy, and the Swap empties the visible table, as a light Full Refresh of an empty table does. When the copy is missing although the load reported rows, the Swap fails instead and every table keeps yesterday's rows. After a successful Swap the Staging Copy is dropped with `DROP SCHEMA IF EXISTS heavy_shop_k3f7q CASCADE`; if that fails, the Step still passes, because the new rows are visible, and a Step note names the schema. A failed Check, a Breaking Change or an error drops it the same way, and yesterday's table is kept. A run killed before that leaves the schema behind; the Step's next staged load drops it first.

| Measured on 1,000,000 rows | Postgres | DuckDB |
|---|---|---|
| Staging Copy load (one streamed dlt run) | 32.5 s | 66.0 s |
| Swap | 3.34 s | 0.14 s |
| Swap after a Source column was added between runs | 3.12 s, new column filled on all rows | 0.15 s, new column filled on all rows |
| Process killed after the INSERT, before COMMIT | 1,000,000 rows kept, the 1,000 changed rows not visible, table OID unchanged | 1,000,000 rows kept, the 1,000 changed rows not visible; the Swap retried after reopening took 0.16 s |

**Why not `staging-optimized`.** dlt's own staged replace is not used because it drops the visible table. On Postgres the Swap kept the visible table's OID, a `GRANT SELECT` and a dependent view (which still returned all 1,000,000 rows) through both Swaps. dlt's replace changed the table's OID and lost the grant. With a view on the table it failed with `cannot drop table ... because other objects depend on it`. The Step's own pipeline keeps `insert-from-staging` for the replaces that do not go through a Swap: light tables up to 0.16.0, and since the fifth round only Community tables, first runs of Incremental tables and light `pii` or redaction reloads.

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

**The Free-Space Check.** Before any row is read, a Step that stages tables into DuckDB compares the free disk by the Warehouse file and by the Environment's dlt state folder (the smaller of the two) with **`DUCKDB_PEAK_MULTIPLIER = 1.5`** × the staged tables' summed Source-statistics size. That is about twice the measured 0.71× peak, and still 1.44× the worst order, because data that compresses worse than the trial rows, or Source statistics that undercount, would need more. When the disk is short, the Step fails before reading the Source, without retry, naming the tables, the needed and the free size, and keeping Yesterday's Table. This refusal is a rule of its own, separate from the Heavy Read Stop: it applies in every Environment, stage and prod included, and an approval does not lift it. The Heavy Read Stop is decided first, so a read that is refused never reaches this check. When the Source size or the free disk cannot be measured, the read goes ahead with a Step note. On a Postgres Warehouse the check is skipped, with a Step note saying so when the Step stages a heavy table. Since the fifth round the staged tables are the light and the heavy ones together. The check runs again when a Step has to reload a table: if that reload needs the Heavy Read Slot, the Step first takes the slot, then checks the free disk, and only then drops the table, so a wait that runs out or a disk that is too short keeps the loaded table. A load that fails after the drop still leaves the table missing until a later run succeeds.

**MongoDB Batches.** A heavy collection, staged or an Incremental first run, is never held in memory whole. It is read twice, each time through one `find()` cursor: the first pass only tallies document shapes (so the Child tables and Breaking Changes are known before loading), and the load pass hands dlt one Batch of documents at a time. The Batch size is fixed at 10,000 documents (`MONGO_BATCH_SIZE`); it is not an `adops.yaml` setting, and only tests lower it. Neither pass pages with `sort`/`skip`/`limit`, which is slow on big collections and can miss or repeat documents written meanwhile. A collection's Child tables load into the same Staging Copy and are swapped in the same transaction as the collection. SQL Sources need no Batch loop: dlt's SQL reader already streams 50,000 rows at a time into one Staging Copy load.

## What the third round ships

It starts in 0.11.0. A dev run or an `accept-schema` that passed on 0.10.0 with a warning can be refused after the upgrade; approving the read is the fix.

**The Heavy Read Stop.** A Sync Step with an unapproved or stale Heavy Read fails in every Environment except the ones named `stage` and `prod`: dev, a Branch Environment (although it uses stage's settings) and any other name in `adops.yaml`, such as `ci`. The person who adds a big table or lets one grow is there to approve it, while a scheduled prod run never fails at 02:00 over growth. One refused table fails the whole Step, so its other tables are not loaded and later Steps are skipped. The error names every refused table with its size and the limit, and shows the `heavy:` line to add. Its reason is sample text that adops refuses as it stands, in every Environment including stage and prod, so the person who agrees to the read must replace it with the real one before the line counts as an approval. A refused Step is never retried, because only a changed Pipeline can fix it. There is no setting or flag that turns the stop off: the two ways on are approving the read, or raising `heavy_limit` in `adops.yaml`, and both are reviewed in Git.

**When it stops.** There are two moments, and they promise different things:

- **A Full Refresh, an Incremental first run, a reload after a Warehouse Switch or a backfill** is refused at the start of the Step, before the Source is read. Only its statistics have been looked at. Nothing was dropped or loaded, and the Heavy Read Slot was not taken.
- **A reload after a `pii` or redaction change** is found later, once the Step has compared the Source with what was loaded before. It is refused before this Step drops or loads anything, so the loaded table stays as it was. By then the Source has been read for that comparison: its columns on a SQL Source, its documents' shapes on MongoDB. A MongoDB Step may also first finish a load that an earlier run was interrupted in, so that run's rows can appear although this Step is refused.

**Known limits of the Warehouse Switch reason.** adops tells that a Step is switched by finding its dlt folder in a moved-aside State Folder stamped for another Warehouse and not yet in the new one. A Step whose dlt folder already exists in the new State Folder, for example when a switched run reached the load and then failed or was killed, falls back to first-run wording ("Full Refresh" or "Incremental first run"). The heavy judgment is still correct: the table is still read whole, measured and approved or refused the same way; only the reason in the message is the plain one. Also, `adops drop-branch` adopts an unstamped stage State Folder without checking whether the raw tables exist, so nothing is moved aside and the next stage run is judged with plain first-run wording. When `adops drop-branch` moves a stamped stage folder aside, the next stage run keeps the Switch reason.

**What is still only a Step note, in every Environment:** a size that could not be measured, an Unplanned Big Incremental Run and a Cursor Index Warning. None of them is a read somebody forgot to approve.

**`accept-schema` applies the same size rule.** In dev and for a Branch (`--branch`), accepting a change that makes adops reload the table drops that table at once, and the next run would then refuse to read it again. So `accept-schema` refuses such a change when the reload has no valid approval: nothing is dropped, accepted or recorded, and running it again after the approval is added works. With any other `--env` it only reads that Environment and still writes the accepted-change record, whatever the size. It judges only the table being accepted. When another table of the same Step is heavy and unapproved, the accepted table is dropped and the next run refuses the whole Step, so the table stays missing until the other one is approved too.

**The Heavy Read Alert.** In stage and prod the read goes ahead and keeps its Step note, and the Server also sends one webhook message for the Step, naming the tables, their sizes and what their approval lacks. It goes out before the read starts, while there is still time to act on it. A `pii` or redaction reload found later in the Step gets its own message, before the table is dropped. The alert repeats on every Server run until the table is approved, so an hourly Full Refresh sends 24 a day. A retry of the same run does not repeat an alert that was sent, and tries again one that could not be sent. An alert that cannot be sent never fails the run. Only Server runs send it: `adops run` and `adops backfill` typed by hand, deploys and the Assistant's runs never do, and without an alert webhook there is only the Step note.

## What the fourth round fixes

These were faults in the staged path as first shipped. Each one was reproduced in a test before it was fixed.

- **One schema per Step.** All Steps on a Source shared `heavy_<source>`. Two Pipelines on one Source can run at once on Postgres, and one run's clean-up could drop the rows the other had just loaded; both runs still passed. Now only one Step uses a schema, and the Pipeline Lock stops a second run of the same Pipeline.
- **Tables only a Swap ever filled.** dlt does not know them, so a `pii` reload left them in place with their plain values, and a MongoDB list that became empty kept its old Child rows. adops now looks tables up in the Warehouse itself.
- **Changed column types.** New values of an accepted type change go to a Variant Column on direct and staged loads, chosen by comparing the Source's types with the Warehouse's real columns. A decimal that outgrows its Variant Column fails the Step with a message naming both columns. When the Incremental cursor itself changes type, `cursor_not_backwards` compares the values in the column they now load into, for SQL, MongoDB and Community Sources.
- **Unfinished loads.** A killed run leaves its rows in a local dlt package, and a later run writes them into the visible table. When the package holds a table that now loads through a Staging Copy, it is dropped before the Staging Copy is opened, with a Step note, and its rows are read again. An Incremental table in the same package has its cursor moved back, so it loses nothing.

**What an upgrade changes, and what to do:**

1. **A type change you accepted earlier may now show a new column.** Where new values happened to fit the old column (text `12` in a `bigint` column), they used to go on loading into it. They now go to `<column>__v_<type>`, except for a primary key. Point dbt models and declared Checks at the new column: on a Full Refresh table a `not_null` Check on the old one fails, and an `accepted_values` Check on it passes without judging anything.
2. **An old shared `heavy_<source>` schema may remain.** A Step's next heavy load (since the fifth round, its next staged load, light or heavy) drops only its own tables from it, because an older adops version may still be loading there. Once every Server and Project runs the new version, `adops clean-staging --delete` drops it (from 0.19.0; see Cleaning up leftover Staging Copies).
3. **A dev table may still be stuck on an accepted `pii: hash`.** If hashing a number column was accepted under an older version on a table only a Swap had filled, that setting is already saved, so nothing reloads the table and its load keeps failing. Drop the table by hand once (`DROP TABLE raw_<source>.<table>`); the next run loads it hashed.

**Known limits.** A Step that is renamed, removed or no longer heavy (since the fifth round: renamed, removed or left without a Full Refresh table) never runs the load that would drop a leftover Staging Copy, so it stays until `adops clean-staging --delete` drops it (from 0.19.0; see Cleaning up leftover Staging Copies). A Step note names the schema only when the clean-up after a Swap failed; a killed run leaves no such note. Removing `pii: hash` from a loaded number column sends the new plain values to a Variant Column (`phone__v_bigint`) and leaves the old one empty. A MongoDB cursor whose type was changed with a `columns:` pin loads correctly, but its saved cursor stays where it was, so each run reads everything since the change again.

## What the fifth round ships

Decided on 2026-12-26. It comes with 0.17.0; in 0.16.0 and earlier only heavy tables work this way.

**The rule.** Every Full Refresh table of a SQL or MongoDB Source, light or heavy, loads into its Step's Staging Copy, and one Swap makes all the Step's staged tables visible after every Check has passed. So when a Step fails in its load, on a built-in, declared or volume Check, on a Breaking Change or because the run was killed, each of those tables keeps exactly yesterday's rows, a MongoDB collection's Child tables included. A light table read whole after a Warehouse Switch is loaded the same way. There is no setting to turn it off.

**What light tables still do not get.** No Heavy Read Slot, no Batches, no approval, no Heavy Read Stop or Alert, and no heavy Step note. Those protect the Source from a big read, and a light read is not one.

**What it costs.** Whole runs were timed on 2026-12-26 (Apple Silicon Mac, Postgres 17 and MongoDB 8 in Docker as Sources), staged against direct. Staged runs took **0.95x to 1.46x** the direct time. The worst case is the first run of one 100-row table: 0.71 s instead of 0.49 s.

| Source and tables | DuckDB, first / repeat run | Postgres, first / repeat run |
|---|---|---|
| Postgres, 1 x 100 rows | 1.46x / 1.14x | 1.36x / 1.32x |
| Postgres, 10 x 1,000 rows | 1.04x / 1.03x | 0.98x / 1.01x |
| Postgres, 1 x 50,000 rows | 1.07x / 1.02x | 1.00x / 0.98x |
| Postgres, 1 x 300,000 rows (one repeat only) | 1.02x / 1.00x | 0.95x / 0.96x |
| MongoDB, 1 x 100 documents | 1.43x / 1.19x | 1.37x / 1.14x |
| MongoDB, 1 x 10,000 documents | 1.07x / 1.07x | 0.97x / 1.03x |
| MongoDB, 5 x 1,000 documents | 1.10x / 1.09x | 0.98x / 1.04x |

A DuckDB file ends larger, because DuckDB keeps the freed blocks for the next run: 38.0 MB instead of 14.4 MB for the 300,000-row table. Over 12 runs of a 40,000-row table it did not keep growing (4.5 to 7.6 MB). Not measured: a table close to the 1-million-row limit, the time of a failed run, and MySQL, MariaDB and SQL Server Sources. The connector suite proves the behaviour on MySQL 8.4, MariaDB 11.4, SQL Server 2022 and MongoDB 8 into DuckDB: a good run makes one Swap, and a failed declared Check and a load that fails after its rows arrived both keep yesterday's rows.

**What does not keep Yesterday's Table:**

- **A reload after a `pii` or redaction change** still drops the table first, so that no old value remains. If the load after the drop fails, the table is missing until a run succeeds.
- **Community tables** load straight into the visible table, and a primary-key-retype reload, which only they have, drops the table first.
- **Incremental tables**, their first runs and backfills load straight into the visible table, also when a Full Refresh table of the same Step is staged. A Staging Copy would lose the saved cursor.
- **A new Warehouse after a Warehouse Switch** has no Yesterday's Table until its first good run. The old rows are still in the old Warehouse.

**An empty Source.** `source_not_empty` fails before any load, so yesterday's rows stay. When that Check is skipped, a SQL table that is now empty is emptied by the Swap. An empty MongoDB collection also fails `source_tables_exist`, and all its fields read as dropped, so skipping `source_not_empty` alone never empties its table.

**The Free-Space Check covers light tables.** On DuckDB the free disk must be at least 1.5x the summed Source size of *all* the Step's staged tables, light and heavy. So a Step with only small tables can now stop before it reads, with the same message as a heavy one. On Postgres a Step that stages only light tables gets no "skipped" note.

**Swaps on Postgres.** A Swap locks all its visible tables at once, in name order, before it changes the first one. When it still clashes with another transaction (a deadlock, or two first runs creating one schema) it starts again, up to 5 attempts. The locks are held until the whole Swap commits, so a query on a small table waits while a big table of the same Step is copied, and a Swap waits for a long query that is already reading one of its tables. Put a big table in a Step of its own when its readers cannot wait.

**A heavy reload waits before it drops.** It takes the Heavy Read Slot, then checks the free disk, and only then drops its table (see The Free-Space Check).

**Known limits.** `accept-schema` on one Incremental MongoDB table first finishes a load that a killed run left behind. When that leftover also holds rows of a Full Refresh table of the same Step, they can reach that table without its Checks; the Step's next good run replaces them. A normal run never does this. The rows of a swapped table carry a `_dlt_load_id` that is not in `raw_<source>._dlt_loads`, and a new Warehouse whose tables are all staged has no `_dlt_loads` table; adops keeps its own load history in `adops._adops_load_history`. On Postgres, the second copy that 0.16.0 and earlier kept of each light table in `raw_<source>_staging` stays there with its last rows, because nothing loads it any more. `TRUNCATE` it by hand; do not drop it, because dlt expects the table if its mode changes later.

## Cleaning up leftover Staging Copies

Decided on 2026-12-31. It comes with 0.19.0. A Step that is renamed, removed or left without a Full Refresh table never runs the load that would drop its last Staging Copy. Up to 0.18.0 a person had to find that schema with a query, judge its name and type the `DROP SCHEMA`. `adops clean-staging` replaces that.

- **By command only.** No run, deploy or Schedule drops a leftover. A dropped schema cannot be restored, so a person decides when.
- **List first, delete only with `--delete`.** The plain command changes nothing. The option is the only confirmation, so the command also works without a terminal.
- **The name and the marker must both match.** The name must be `heavy_...`, with or without a Branch prefix. The Staging Marker, the pipeline names dlt writes to `_dlt_version` inside the schema, must hold at least one name, and every one must start with `adops_` and end with `_heavy`. Neither is enough alone. A person can name a schema `heavy_users_daily`. And a Step named `orders_heavy` loads through the pipeline `adops_<pipeline>_orders_heavy`, so its *raw* schema, with real data, holds a marker with the same ending. The rule is checked again inside the drop itself. Anything else with a `heavy_...` name is shown as Not Proven and never dropped.
- **Under the existing Warehouse-wide lock.** A run opens a Staging Copy only while it holds the Warehouse lock (its shared side on Postgres), so a copy that is there while `--delete` holds the whole lock belongs to no run. That is why adops does not compare the copies with the Steps in the Project: it need not know them, and other Projects may share the Warehouse. It waits up to 5 minutes, less than the 30 minutes of a run, so runs queued behind it do not give up first. On Postgres a waiting request holds back new runs, so adops lists first and asks for the lock only when there is something to drop. On DuckDB, where a run keeps the file to itself, it takes the lock first.

**Its limits.** `DROP SCHEMA ... CASCADE` also removes a table a person put in the copy and, on Postgres, a view elsewhere that reads from it; the output does not name that view. On Postgres each lock a statement needs is waited for at most 10 seconds, so a copy with several tables locked one after another can take longer. If the database session that holds the Warehouse lock is killed during a delete, adops does not notice and goes on; a load that starts at that moment can lose its Staging Copy and fail, but visible tables are not touched. If a connection breaks just after a drop has succeeded, that schema is reported as not dropped; running the command again corrects this.

**Rejected:** dropping leftovers at the end of each run (a Project cannot tell another Project's copy from its own leftover); trusting the name alone or the marker alone (each matches real data, as above); a yes/no question (a Server job has nobody to answer it).

## Deferred to later rounds

- **A separate DuckDB Staging File.** The Staging Copy stays a schema inside the Warehouse file. The extra space it leaves is bounded (see DuckDB disk use), and a separate file would not shorten the Warehouse lock.
- **Releasing the DuckDB Warehouse lock while a heavy table loads.** dlt state restore and the readers that expect the whole-run lock (dbt, read-only checks, the Assistant) would all need to change.
- **Dropping a leftover Staging Copy without a person asking.** No later load of a renamed or removed Step runs, so its copy stays until someone runs `adops clean-staging --delete` (from 0.19.0; see Cleaning up leftover Staging Copies).
- **Throttling:** low CPU priority for heavy Steps and a per-table `max_docs_per_second`.
- **A Branch slice:** when a PR changes a heavy Sync Step, the Branch would read only 100,000 rows spread across the oldest, the newest and random ones, and mark whole-table Checks "skipped on Branch: partial read".
- **Judging a whole Step in `accept-schema`.** It judges only the table it accepts (see What the third round ships).
- **Judging the reason.** adops checks that `heavy:` has a reason and, from 0.11.0, that it is not the sample text adops shows (`<why it may be read whole>` or `...`). It does not judge whether a reason is good.

**Considered Options:** a terminal prompt on each run (scheduled runs have nobody to answer it); measuring size in `adops validate` (validate would need Source credentials and a live connection, and the size can change between validate and the run); a warning only, for ever (nobody approves the cost); approving every first run whatever its size (approvals become routine and go unread); an approval without a size (a table approved at 2M rows silently covers 50M a year later); letting automatic reloads skip approval (a `pii` change would quietly read a 50M-row table whole); blocking unplanned big Incremental runs (fails normal nights); counting changed rows without a cursor index (the count itself is the full scan it warns about); stopping runs in the first round (it would change existing Pipelines without notice); refusing heavy reads into DuckDB (full DuckDB support is required); reading the whole table on every Branch push; in the second round, dlt's own staged replace (it drops the visible table, breaking views and grants), a SQL Batch loop (dlt already streams), paging MongoDB with `skip`/`limit`, and turning the heavy-read warnings into stops at the same time as the Free-Space refusal; in the third round, stopping stage and prod too (a scheduled run would fail over growth), a flag to skip the stop (it would become the habit, and leave nothing in Git), refusing only the heavy table and loading the rest of its Step (a Step passes or fails as a whole), alerting once per table (one missed message would hide the read for ever), alerting after the run (too late to act), and alerting from CLI and deploy runs (somebody is already reading their output); in the fifth round, a setting to load light tables directly (nobody asked for it, and it keeps a second path alive), giving light tables the Heavy Read Slot or a heavy note (those protect the Source from big reads), and staging `pii` reloads (the old values must be gone before new ones load).
