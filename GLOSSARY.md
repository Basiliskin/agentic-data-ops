# Agentic DataOps

An open-source, self-hosted tool for moving data into a warehouse, transforming it, and pushing results back out, operated interactively through the user's AI assistant.

## Language

### Pipelines

**Pipeline**:
A version-controlled definition of a chain of Steps that run together on a schedule or on demand.
_Avoid_: job, DAG, flow, workflow

**Schedule**:
How often a Pipeline runs by itself, written once in the Pipeline file (in plain words such as `daily at 02:00`, or cron) and read in the Project's time zone. It is used by both stage and prod and starts the whole Pipeline. dev and Branch Environments never run on a Schedule. A run that is due while the same Pipeline is still running is skipped.
_Avoid_: cron, trigger, timer

**Server**:
The always-on Linux machine that runs one Environment's Schedules (one for stage, one for prod) from its Project folder, a Git clone. It does not pull from Git: on a merge or release, its Self-hosted runner validates the new version, moves the folder to it and reloads the Server (ADR-0016). Its Dagster page is bound to 127.0.0.1 because Dagster's open-source page cannot be limited to "Run now" and "Pause" (ADR-0014 clarification).
_Avoid_: host, VM, worker, runner (when meaning the Server itself; the GitHub agent on it is the Self-hosted runner)

**Self-hosted runner**:
GitHub's runner program installed on a Server machine, labelled `adops-stage` or `adops-prod`, that runs the Project's workflow jobs there so they reach that Server's Warehouse with the secrets in its `.env`.
_Avoid_: agent, CI worker, Server (the Server is the machine and its Dagster)

**Run all**:
`adops run --all`: running every Pipeline of the Project one after another, each after the Pipelines it has a **Pipeline Dependency** on (name order breaks ties), stopping at the first failure. Branch runs and stage/prod deploys use it.
_Avoid_: full run, run everything, batch

**Pipeline Dependency**:
Pipeline X waits for Pipeline Y in **Run all** when a dbt project used by X's Transform reads a Source table that Y's Sync loads. Pipelines that depend on each other (a cycle, e.g. two Pipelines sharing one dbt project) load first, then build: every member's Steps before its first Transform run, then the rest, each part as its own locked run. Only Run all follows it; Server schedules do not. It does not make a Branch `run --all` of two Pipelines that share one Source correct.
_Avoid_: pipeline order, upstream pipeline

**Step**:
One unit of work inside a Pipeline: a Sync, a Transform, or a Reverse Sync.
_Avoid_: task, node, op

**Project**:
A user's own Git repository holding their Pipelines, dbt models and Environment settings, created by `adops init`.
_Avoid_: workspace, repo (when meaning this), app

**Source**:
An external system data is copied from, such as an application database.
_Avoid_: input, connector (a connector is the code, the Source is the configured system)

**Verified Source**:
A kind of Source covered by the tool's full end-to-end test suite in CI.
_Avoid_: supported, official, certified

**Connector Test Suite**:
One shared set of tests (`tests/connectors`) that every Source type other than Postgres runs against a real database (Community Sources against real pinned connectors instead): Full Refresh, Incremental Sync, built-in Checks, Breaking Changes, an unreachable Source and test-connection. A test is written once and runs for each Source type.
_Avoid_: integration tests, driver tests

**Connector Job**:
A CI job that runs the Connector Test Suite for one Source type against a real database service, or for Community Sources against real connectors installed from PyPI. It does not run Docker, Dagster or dbt, and it is separate from the Docker e2e jobs.
_Avoid_: e2e job, matrix entry

**Community Source**:
A Source read by an Airbyte connector that runs without Docker (a registry connector such as `source-faker`, or a YAML manifest in the Project), installed by adops at a Connector Version Pin and run as a separate program. Its tables are Full Refresh or, from 0.14.0, Incremental: the connector reads only rows after its own Connector Bookmark, and they are merged by primary key. `heavy:` is refused on its tables, which are never judged as Heavy Reads (from 0.12.0). Its tables take `pii:` on top-level columns like a SQL table (from 0.13.0).
_Avoid_: unsupported, experimental, beta, PyAirbyte source

**Connector Version Pin**:
The exact `version` a Community Source must name: the connector's version, or the `airbyte-cdk` version for a YAML manifest. Each pin gets its own Connector Install under `.adops/connectors/`, built on the first run that needs it (from 0.12.0).
_Avoid_: connector version range, latest

**Connector Install**:
The private Python environment one Connector Version Pin is installed into, at `.adops/connectors/<package>-<version>-py<major>.<minor>/`. It is deleted only when another version of the same package is installed, no run is using it, and it has not been used for 30 days.
_Avoid_: connector cache, venv

**Connector Bookmark**:
The position an Airbyte connector reports after reading an Incremental Community table: its own last state for that stream, which adops keeps in the table's dlt state and hands back on the next read, so the connector returns only the rows after it (from 0.14.0). It is saved in the Warehouse with the rows it belongs to and comes back from there when the local dlt state is lost. A reload clears it, so the next run reads the whole stream and replaces the table. A backfill can rewind it only when it holds one date or datetime value; a number, several values, a nested value, a bookmark shared by all streams (GLOBAL), an old-style one (LEGACY) or a table never synced Incrementally is refused before anything is read. A connector may read the rows at the bookmark again; the merge by primary key keeps one copy.
_Avoid_: cursor (an adops cursor filter, which Community tables do not use), Airbyte state, checkpoint

**Warehouse**:
The analytical database where synced and transformed data lives.
_Avoid_: destination (ambiguous with Reverse Sync targets), DWH, cache

**Sync**:
Copying selected tables/streams from a Source into the Warehouse (through dlt for every Source; a Community Source's rows come from its pinned Airbyte connector, run as a separate program). A document database's collection counts as a table; its nested fields become columns and its lists become child tables.
_Avoid_: ingestion run, extract, load, import

**Incremental Sync**:
A Sync that copies only rows changed since the last run, found by a cursor column such as `updated_at`; it does not see deleted rows. For a document collection the cursor is a top-level field that is not renamed: documents at or after the saved cursor are read again and merged on `_id`, and a merged document's Child table rows are replaced.
_Avoid_: delta load, append sync

**Full Refresh**:
A Sync that copies a whole table every run, replacing the previous copy.
_Avoid_: reload, snapshot sync

**CDC Sync**:
A Sync that reads the Source database's own change log, so it also captures deletes.
_Avoid_: replication, streaming sync

**Heavy read**:
A Sync table read larger than the Project's limit (by default more than 1 million rows or documents, or 1 GB), from any Source (ADR-0018); see **Heavy Read** under Heavy reads for the full rules. A Full Refresh or a first run should carry a written approval committed through Git, recording the size it was approved for; without one a **Heavy Read Stop** refuses it, except in stage and prod, where the run goes on and the Server sends a **Heavy Read Alert**. Only one runs per Server at a time. A heavy Full Refresh loads into a **Staging Copy** that replaces the visible table through one **Swap** only after every Check has passed, and so does a light one from 0.17.0; an Incremental run, however big, loads straight into the visible table.
_Avoid_: big sync, large load, expensive query

**Child table**:
The Warehouse table made from a list inside a document collection's documents (for example `orders__items`), one row per list item. Its key is the parent document's key plus the item's position in the list, unless the Pipeline names its own key (such as the parent key plus `sku`).
_Avoid_: nested table, sub-table, array table

**Breaking Change**:
A change to a Source table's shape (renamed or dropped column, changed type) since the last successful run. It halts the whole Sync Step before any Warehouse table changes, and every later Step, until resolved. In dev it is resolved by running `accept-schema` by hand; in stage, prod and Branch Environments, by a committed Accepted-change record, which dev's `accept-schema` writes. A Branch Environment can also be hand-accepted with `accept-schema --branch <name>`, which writes no record. An added column is not a Breaking Change. For a document database, a field seen with a new type is always a Breaking Change, but a field missing from the documents read counts as dropped only on a Full Refresh; a field present in only some documents is never one.
_Avoid_: schema drift (covers harmless changes too), schema error

**Accepted-change record**:
A YAML file in `pipelines/accepted/`, committed through Git, that names one Pipeline table and the Breaking Changes accepted for it, written as `<column> dropped` or `<column> retyped (<from> -> <to>)`. Its id is the file name. Each Environment applies a record at most once, and records are never removed. `accept-schema` in dev writes one (as does any other `--env`, read-only); it can also be written by hand and checked with `adops validate`.
_Avoid_: schema approval, migration, waiver

**Variant Column**:
The column dlt adds beside a loaded column when an accepted Breaking Change retypes it, named `<column>__v_<type>` (`amount__v_text`). adops never changes a loaded column's type, so old rows keep their values in the old column and new rows fill the Variant Column. This holds for every Source, for direct loads and loads through a Staging Copy, and also when a decimal grows past the size it was loaded with (`price__v_decimal`). The old column is empty for new rows, and after a Full Refresh for all rows, so dbt models and declared Checks that read it must move to the new one. A primary key is different: a retyped SQL key keeps its own column, a retyped MongoDB key gets a Variant Column and then fails `primary_key_not_null`, and a retyped Community key gets none because it is a Primary-Key Retype.
_Avoid_: shadow column, retyped copy

**Primary-Key Retype**:
An accepted Breaking Change that retypes a Community table's primary key, for example `id retyped (bigint -> text)`. Because the key must stay one column, it reloads the table instead of adding a Variant Column: the table and its dlt state are dropped first (by `accept-schema` in dev or with `--branch`, or when stage, prod or a Branch Environment applies the record, unattended), and the next run reads the whole stream again. If that run fails, the table stays missing until the next good run. A SQL or MongoDB primary key that changes type does not reload: a SQL key stays in its own column, so the load fails if a new value does not fit it, and a MongoDB key gets a Variant Column and then fails `primary_key_not_null`. A Project that accepted one before this rule existed (adops 0.13.0 or earlier) gets no automatic reload; a Branch Environment whose only change is the record reruns no Step until a Step changes.
_Avoid_: key migration, id change

**accept-schema**:
The command (`adops accept-schema <pipeline> <table>`) that accepts an intended Breaking Change. In dev it writes an Accepted-change record and saves the table's current shape as dev's baseline. With any other `--env` it only reads that Environment and writes the record. With `--branch <name>` it saves the Branch Environment's baseline under stage's Warehouse lock and writes no record. In dev and with `--branch` it refuses a change whose reload is a Heavy Read without a valid Heavy Approval, with nothing changed and no record written (from 0.11.0); any other `--env` still only reads and writes the record. The Assistant's `accept_schema` tool runs it in dev only.
_Avoid_: approve schema, schema migrate

**Transform**:
Turning Warehouse data into new tables using dbt models and their tests.
_Avoid_: model run, job

**Reverse Sync**:
Copying data from the Warehouse back into an operational database.
_Avoid_: reverse ETL, writeback, activation

**Reverse Sync target**:
The existing table in an operational Postgres database that a Reverse Sync writes to, matched row by row on a key column. adops never creates it.
_Avoid_: destination, sink

**Diff**:
The rows a Reverse Sync would insert, update or delete to make its target match the dbt result, matched by key. Rows missing from the dbt result are deleted only when the Step sets `delete_missing: true`; otherwise they are kept and reported. The Preview and the real write use the same Diff.
_Avoid_: changeset, delta, plan

**Max-change guard**:
The `max_change` Check: it stops a Reverse Sync when the rows it would update or delete exceed a set share of the target's rows (half by default). An empty target always passes.
_Avoid_: circuit breaker, blast-radius limit

**Check**:
A fixed rule run before or after a Step that gives the same pass or fail for the same data (for example: the primary key is unique, no rows were lost). A failed Check fails its Step and stops every later Step; a Check can be skipped for one table only with a written reason.
_Avoid_: test, assertion, validation, data quality rule

**Cursor-field Check**:
The built-in Check `cursor_field_present` of an Incremental document collection. Before the Sync writes anything, it counts the documents in the whole collection whose cursor field is missing or null, since an Incremental Sync would never load them, and fails when there are any. It can be skipped for the table only with a written reason.
_Avoid_: missing-cursor test, cursor validation

**Preview**:
A Reverse Sync run that reports the changes it would make, with a sample, without writing anything. Only the Environments named exactly `stage` and `prod` write; every other Environment, including every Branch Environment, gets a Preview.
_Avoid_: dry run, simulation, plan

### Environments

**Environment**:
A fully separate place a Pipeline runs, with its own Warehouse location and secrets: dev, stage or prod.
_Avoid_: stage (as a generic word), target, profile

**Branch Environment**:
A disposable Environment for a single Git branch or pull request, built from stage's settings by `adops run --branch` and removed with `adops drop-branch` when it is no longer needed. It lives in Branch Schemas in stage's Warehouse.
_Avoid_: preview env, ephemeral env, sandbox

**Branch Schema**:
One of a Branch Environment's schemas in stage's Warehouse, named `br_<branch>__<schema>` (e.g. `br_add_refunds__analytics`), beside stage's own schema of the same kind.
_Avoid_: env schema, branch database

**Step Fingerprint**:
A hash of everything that defines a Step: its definition in the Pipeline file and, for a Transform, every file of its dbt project. stage saves one per Step after the Step's Checks pass.
_Avoid_: checksum, version, hash (alone)

**Changed Step**:
A Step whose Step Fingerprint differs from the one saved by stage's last successful run. A Branch Environment rebuilds the first Changed Step and every Step after it.
_Avoid_: dirty Step, modified Step

**Defer**:
What a Branch Environment does with a Step that has not changed: it skips the Step and reads stage's result instead. A Branch where no Step changed defers every Step and uses stage as it is.
_Avoid_: skip (a skipped Step is one that did not run because an earlier one failed), reuse, cache

**Drop**:
Removing a Branch Environment with `adops drop-branch <branch>`: every Branch Schema starting with exactly `br_<branch>__` and its local dlt state. stage's own schemas are never dropped.
Not to be confused with a Drop (volume), a load far smaller than a table's Load Baseline.
_Avoid_: delete, clean up, teardown

**Promotion**:
Moving a reviewed change from one Environment to the next (Branch Environment → stage → prod) through Git.
_Avoid_: deploy (when meaning this), release, push to prod

**Fork PR**:
A pull request whose branch lives in a copy of the repository under another account. It gets only `adops validate`, on a GitHub-hosted machine, with no secrets and no Branch run; GitHub's fork approval setting, not the workflow, keeps its code off the Servers.
_Avoid_: external PR, untrusted PR

**Environment Warehouse**:
An Environment's or Branch Environment's Warehouse, opened for one purpose: a run (waiting for the Warehouse lock and holding it until the run ends), a read (trying the lock once and answering busy if a run holds it) or a repair (waiting for the whole Warehouse). It is opened by a named opener (a person, the Server or the Assistant), and it keeps the Step Fingerprints, Deploy State, Load Records, schema snapshots and Alerted State under that Environment's name. A Branch Environment's Warehouse is stage's Warehouse: it takes stage's lock and reads stage's Step Fingerprints, but its own tables live in its Branch Schema.
_Avoid_: warehouse connection, session, context

**Warehouse lock**:
The lock every Warehouse-writing run takes on one Warehouse before it writes. On DuckDB it is one lock per Warehouse file, so one run at a time. On Postgres a run of one Pipeline takes that Pipeline's **Pipeline Lock**, and runs of different Pipelines go on at once; `adops drop-branch`, `adops clean-staging --delete` (from 0.19.0) and saving the Settings Marker take it for the whole Warehouse and wait for every running Pipeline. A run waits up to 30 minutes for it, then fails without retry; `adops clean-staging --delete` gives up after 5 minutes. If the lock is lost during a delete, adops drops nothing more once it notices and says so (from the release after 0.19.0; 0.19.0 does not notice). Branch runs and Drop use stage's lock.
_Avoid_: mutex, run lock, concurrency limit

**Pipeline Lock**:
The Postgres form of the Warehouse lock for one Pipeline, known by its `name:`: two runs of the same Pipeline (a Branch run included, in stage's Warehouse) never hold it at once, while other Pipelines keep running. A run waits up to 30 minutes for it, then fails without retry.
_Avoid_: pipeline mutex, per-pipeline lock

**dbt Lock**:
The one lock per Postgres Warehouse a Transform Step holds while dbt builds, taken after its run's Pipeline Lock, so only one Transform builds the dbt project at a time; Syncs of other Pipelines keep running. A Transform waits up to 30 minutes for it, then fails with TransformBusyError (`another Transform is building the dbt project on this Warehouse; try again when it finishes`), not retried. DuckDB needs none.
_Avoid_: transform lock, build lock

**Run Liveness Lock**:
A lock an `adops run` or `adops backfill` holds in the Server's Dagster database for as long as its process lives, so the Server can tell a live run from one whose process was killed. Only runs on a Postgres-backed Dagster database take it; those runs are tagged `adops/liveness`.
_Avoid_: run lock (that is the Warehouse lock), heartbeat (that is the Server's ping to an outside monitor)

**Dead Run Sensor**:
The `adops_dead_run_check` sensor on the stage and prod Server. Every `ADOPS_DEAD_RUN_CHECK_SECONDS` (default 60) it looks at each `adops/liveness` run still shown as running; when no process holds its Run Liveness Lock, it marks the run failed and sends one alert (`a run whose process stopped was marked failed`). It never touches a run the Server itself started.
_Avoid_: watchdog, reaper, zombie check

**Retention Period**:
How long the stage and prod Server keeps Dagster run history: `ADOPS_RUN_HISTORY_DAYS` days (default 30), counted from when a run finished. Set in `.env`, not in `adops.yaml`.
_Avoid_: TTL, history limit

**History Purge**:
The `adops_history_purge` sensor on the stage and prod Server. Every hour it deletes up to 200 runs that finished before the Retention Period, with their event logs and Step output, and Schedule ticks older than it. It never deletes a queued or running run and starts no run of its own.
_Avoid_: cleanup job, vacuum

**Rollback**:
Running `adops server-rollback` on a stage or prod Server: `current` is pointed back at the release folder deployed before it, and that Environment's Step Fingerprints and Deploy State are cleared, so the next deploy reruns every Pipeline. Only code is switched back; Warehouse data, Sync cursors and dbt models stay as the newer release left them. It refuses, changing nothing, when there is no older release, the older release needs different Server config, a run is unfinished or the Warehouse lock is held.
_Avoid_: revert, undo deploy, restore

**Heartbeat**:
The ping the stage and prod Server sends while it is alive: the `adops_heartbeat` sensor GETs the URL in `ADOPS_HEARTBEAT_URL` once a minute, so an outside dead-man's-switch service the user picks reports a dead daemon, container or VM. The URL is read from `.env` on every tick and masked like a secret; with it unset nothing is sent, and a failed ping shows only its error type.
_Avoid_: health check, Run Liveness Lock, uptime probe

**Disk Alert**:
The one alert the stage and prod Server sends through its alert webhook when the disk holding the Server folder reaches `ADOPS_DISK_ALERT_PERCENT` used (1–99, default 85, rounded up as `df` shows it). Later checks stay silent until use drops below that level, which sends one Recovery Notice. Whether an alert is outstanding is kept by the `adops_disk_alert` sensor, so a daemon restart does not alert again. The alert carries only the used percent and the level, never a path.
_Avoid_: disk warning, storage alarm, low-space alert

**dlt State Folder**:
The local folder `.adops/dlt/<env>` where dlt keeps an Environment's state, the Incremental cursors included. A Branch Environment has its own (`.adops/dlt/br_<branch>`), stamped with stage's Warehouse. A Pending Load Package left in it is replayed or dropped by the next Sync; a drop prints `Dropped an unfinished load for <table>: …` under the Step.
_Avoid_: dlt cache, pipeline folder

**Pending Load Package**:
The rows a Sync killed before its load finished leaves in the dlt State Folder, with the Incremental cursor already moved past them. The next Sync of that Step replays it when the current Warehouse has every one of its tables (dlt's own `_dlt_` tables aside). Otherwise it drops it with dlt's abort, which moves the cursor back, prints `Dropped an unfinished load for <table>: its tables are not in this Warehouse; the rows will be read again`, and reads those rows from the Source again.
_Avoid_: leftover load, stuck package

**Warehouse Identity**:
A hash of where an Environment's Warehouse is: its type, host, port and database, or its DuckDB path as written. The user and the password variable are left out, and a DuckDB path is not resolved, so a new password or a new Server release keeps it. Each dlt State Folder records the identity it belongs to.
_Avoid_: warehouse id, connection hash

**Warehouse Switch**:
A change to an Environment's `warehouse:` block in `adops.yaml` that changes its Warehouse Identity, for example from Postgres to DuckDB. On the next run adops renames the old dlt State Folder to `<env>.moved-<UTC time>`, keeps it, prints `Warehouse changed for <env>: old dlt state kept at …; starting fresh` and starts dlt state afresh. A folder with no Warehouse Identity stamp (made before adops stamped them) counts as a Warehouse Switch only when none of the running Pipeline's raw tables are in the Warehouse; otherwise it is adopted and stamped. For a Branch, an unstamped folder is always adopted, and a folder stamped for another Warehouse is moved aside the same way. The next run of each Step after a Warehouse Switch judges each big SQL or MongoDB table it reads whole (a Full Refresh, or an Incremental table with no saved cursor) as a Heavy Read "reloaded whole because the Warehouse changed"; Community tables are not judged. Only the first run of the Step after the change gives this reason; if that run fails or is stopped after it starts loading, the next whole read of the table is still judged as a Heavy Read but with plain first-run wording.
_Avoid_: migration, warehouse move

**Secret Reference**:
The name of a secret (e.g. `APP_DB_PASSWORD`) used in configuration in place of its value.
_Avoid_: credential, secret (when meaning the name)

### Freshness

**Stale Limit**:
How long a Sync table may go without being Loaded before the Server sends a Stale Alert, written as `stale_after: 30m`, `6h` or `2d` on the table in the Pipeline file. It needs a Schedule on the Pipeline (otherwise `stale_after needs a Schedule on this Pipeline`), is checked only on the stage and prod Server, and is not part of the Step Fingerprint, so changing it never reruns a Step.
Not to be confused with the `freshness` Check, which runs inside a run and fails the Step when a column's newest value is older than `max_age_hours`.
_Avoid_: freshness (alone), SLA, staleness threshold

**Loaded**:
A table is Loaded when its Sync Step passed its Checks in a stage or prod run, even with 0 rows. A Step that was not rerun (`unchanged` or deferred) does not count, so a deploy that reruns nothing does not reset the Stale Limit.
_Avoid_: refreshed, synced, updated

**Load Record**:
One row in `adops._adops_load_history` in the stage or prod Warehouse per Step per run (per table for Sync), with the run id, outcome, start and finish time and rows loaded. dev and Branch runs record nothing. A Sync table's record also carries `is_backfill`, true only for the table an `adops backfill` rewound (a Backfill Load); older rows have it empty, which counts as not a backfill.
_Avoid_: run log (the Run Log is the printed text), audit row

**Freshness Checker**:
The `adops_freshness_check` sensor on the stage and prod Server. Every `ADOPS_FRESHNESS_CHECK_SECONDS` (default 60) it compares each table's last Loaded time with its Stale Limit and sends a Stale Alert or Recovery Notice. A Server that is down checks nothing and sends nothing.
_Avoid_: freshness job, monitor, watchdog

**Stale Alert**:
The one webhook message sent when a table has not been Loaded within its Stale Limit (`... is stale: last Loaded <time>, Stale Limit <limit>`). No repeat follows while the table stays stale.
Not to be confused with the stale-run alert, which `adops server-recover` sends when it marks a run left running by a Server crash as failed.
_Avoid_: freshness failure, staleness warning

**Recovery Notice**:
The one webhook message sent when a table that got a Stale Alert is Loaded again (`... has recovered: last Loaded <time>, Stale Limit <limit>`).
_Avoid_: all-clear, resolved alert

**Alerted State**:
What the Freshness Checker remembers per table between checks: when it first saw the table and whether a Stale Alert is outstanding. It lives in `adops._adops_freshness_state` in that Environment's Warehouse, not in Dagster, so stage and prod sharing one Dagster database never mix it up.
_Avoid_: sensor cursor, alert status

### Load volume

**Volume Anomaly Check**:
The built-in `volume_anomaly` Check on every Sync table in stage and prod runs (ADR-0021). After the load it fails on a Spike, or, for a Full Refresh table, on a Drop (volume), judged against the table's Load Baseline. It passes with fewer than 5 past loads or when the Load Baseline cannot be read. dev and Branch runs give no result for it. After a halt a Full Refresh table loaded through a Staging Copy still holds **Yesterday's Table**; an Incremental or Community table keeps the rows just loaded. A table being reloaded after a `pii:` or redaction change is not judged by this Check itself. A heavy one was dropped before the reload, so when another table or Check in its Step halts, it is missing until the next good run; a light one keeps the rows just loaded. Skipped per table with `skip_checks` and a reason.
_Avoid_: row-count alert, volume monitor, anomaly detection

**Load Baseline**:
The `rows_loaded` of the last 10 Load Records with outcome `loaded` for the same Environment, Pipeline, Step and table, leaving out Backfill Loads, newest first. A halted load is recorded `check_failed`, so it never enters the Load Baseline.
_Avoid_: history window, moving average

**Spike**:
A load that writes at least 1,000 rows and more than 10x the Load Baseline median. It halts any Sync table, Incremental or Full Refresh.
_Avoid_: surge, outlier

**Drop (volume)**:
A Full Refresh load that writes fewer than a tenth of the Load Baseline median, judged only when that median is at least 1,000. An Incremental table never halts on a drop.
Not to be confused with Drop, which removes a Branch Environment.
_Avoid_: shrink, data loss (that is the `no_row_loss` Check)

**Backfill Load**:
The load of the one table an `adops backfill` rewound. It skips the Volume Anomaly Check, and its Load Record is marked `is_backfill`, so it never enters the Load Baseline. Every other table in the same backfill run is checked and counted as usual. A document collection can be backfilled only when its cursor holds dates or ObjectIds (an ObjectId is matched by its creation time) and it has been synced Incrementally at least once. A Community table can be backfilled only when its Connector Bookmark holds one date or datetime value.
_Avoid_: backfill run (the whole run is not exempt), reload

### Personal data

**PII Setting**:
A Sync table's `pii:` entry for one column, `drop`, `hash`, `keep` (ADR-0022) or `{redact: [rule names]}` (ADR-0023), applied to each row before it is loaded. A Child-table column is named `<child_table>.<column>`. Refused on the primary key, the Incremental cursor, a MongoDB `_id`, a type-pinned column and a rename target.
_Avoid_: PII policy; masking rule (a mask is one Replacement Style of a Redaction Rule, not a PII Setting)

**PII Salt**:
The one secret every Hashed Column is keyed with, named by `pii_salt_env` in `adops.yaml` and the same in every Environment, so hashed values still join. A run that hashes without it stops before any row is written.
_Avoid_: pepper, hash key

**Hashed Column**:
A column loaded as the HMAC-SHA256 of each value's text form under the PII Salt: 64 hex characters in a `text` column, NULL kept as NULL. One-way: the raw value cannot be read back.
_Avoid_: masked column, encrypted column, tokenized column

**Dropped Column**:
A column with `pii: drop`: it is never read into a load, so it never exists in the Warehouse.
Not to be confused with a Breaking Change's `<column> dropped`, which a Dropped Column added to a loaded table causes.
_Avoid_: excluded column, hidden column

**Hashing Environment**:
An Environment where a `keep` column is hashed: dev, every Branch Environment, and any Environment not named stage or prod. Only stage and prod load `keep` raw.
_Avoid_: non-prod, safe environment

**Likely-PII Name**:
A column name with a whole word that usually means personal data, such as `email`, `phone`, `address`, `birth`, `ip` or `first_name`. `adops validate` and each Sync run warn about one with no PII Setting; the warning never fails anything. It reads names only; the Sampled PII Warning is the one that reads values.
_Avoid_: PII detection, PII scan

**Unmarked Column**:
A column of a Sync table that no PII Setting covers, directly or through an entry on its object, and that is not the primary key, the cursor or `_id`. Only Unmarked Columns are sampled for the Sampled PII Warning.
_Avoid_: unprotected column

**Sampled PII Warning**:
A Sync Step note that counts how many of the first 1,000 rows loaded into each table have an Unmarked Column value a Built-in Rule matches, such as `orders.memo email 3 of 1000`. It reports names and counts only, never a value, skips a rule on a column when the rule hits its time limit, and never fails a run (ADR-0022).
_Avoid_: PII scan, PII detection

**Redaction Rule**:
A named regular expression whose matches inside a text value are replaced before load by a column with `pii: {redact: [...]}` (ADR-0023). It has a Replacement Style, an optional Validator and optional `match` / `no_match` examples that `adops validate` checks. Defined under `pii_rules:` in `adops.yaml`, or one of the Built-in Rules. Any change to a column's rules reloads its table.
_Avoid_: masking rule, PII pattern, scrubber

**Built-in Rule**:
A Redaction Rule adops ships: `email`, `phone`, `card` (with the Luhn Validator), `ip` and `iban` (with the IBAN Validator). A `pii_rules:` entry with the same name replaces it, and `adops validate` warns that it does.
_Avoid_: default rule, standard pattern

**Replacement Style**:
What a Redaction Rule writes in place of a match: `token` (`<rule name>`, the default), `hash` (the HMAC of the match under the PII Salt), `mask` (all but the last `keep` characters replaced by `char`) or `fixed` (a set `text`).
_Avoid_: mask (that is one style), replacement mode

**Validator**:
A checksum, `luhn` or `iban`, that a Redaction Rule's match must pass to be replaced. A match that fails it, such as a 16-digit number that is not a card number, stays as it is.
_Avoid_: check (a Check is a data test on a loaded table), filter

**Rule Time Limit**:
The 0.1 s a Redaction Rule may spend on one value. A value that takes longer fails the Sync Step before anything is loaded, with an error naming the rule and never the value.
_Avoid_: regex timeout, catastrophic backtracking guard

**Branch Re-sync**:
The rule that a Branch Environment that runs at all starts no later than the first Sync Step with a `keep` column, loading it hashed itself instead of deferring to stage's raw table.
_Avoid_: forced rebuild, keep re-sync

**PII Reload**:
Dropping a loaded table, its Child tables, dlt stored schema and saved cursor, then loading it again from the Source, so no old row keeps a raw value. It happens when a Breaking Change that a PII Setting caused is accepted, and, with no record, when a column's treatment tightens (raw to hashed, or to dropped) on an unchanged type. Loosening never reloads. Rows only the Warehouse still held are lost.
_Avoid_: re-hash, scrub, backfill (a backfill rewinds one cursor and keeps the table)

### Heavy reads

**Heavy Read**:
A Sync table read bigger than the Heavy Limit (ADR-0018): a Full Refresh, an Incremental first run, or a reload that reads the whole table (after a stricter `pii` setting, a changed Redaction Rule, an accepted `pii` change, a Warehouse switch, or a backfill window over the limit). Its size is measured from the Source's own statistics at Sync start, before any row is read. It needs a Heavy Approval: without a valid one it meets a Heavy Read Stop or, in stage and prod, a Heavy Read Alert from the Server. A heavy Full Refresh loads through a Staging Copy and a Swap, as a light one does from 0.17.0; only a heavy MongoDB read loads in Batches.
_Avoid_: big table, large sync, full scan

**Heavy Limit**:
The size above which a read is a Heavy Read: `heavy_limit: {rows: …, size: …}` in `adops.yaml`, by default more than 1,000,000 rows or documents or more than 1 GB. Changing it never makes a deploy rerun a Sync.
_Avoid_: threshold, quota

**Heavy Approval**:
A table's `heavy: {reason: …, approved_at_size: …}` line in its Pipeline, committed through a PR, saying why the table may be read whole and at what size (`2M rows` or `40 GB`). `adops validate` checks only its form, and from 0.11.0 a reason that is still the sample text adops shows (`<why it may be read whole>` or `...`) makes the Pipeline invalid in every Environment. It is not part of the Step Fingerprint.
_Avoid_: heavy flag, override

**Stale Approval**:
A Heavy Approval whose table has grown to more than 3x its `approved_at_size`. It counts as no approval until the line is renewed: a Heavy Read Stop outside stage and prod, a Heavy Read Alert from the stage and prod Server.
_Avoid_: expired approval

**Heavy Verdict**:
What adops decides about one table's read before reading it: light, approved, unapproved, stale, size unknown, or an Unplanned Big Incremental Run. Unapproved and stale cause a Heavy Read Stop outside stage and prod; in stage and prod they are a Step note, and a Heavy Read Alert on the Server. Size unknown and an Unplanned Big Incremental Run are a Step note everywhere. Up to 0.10.0 every outcome was a note only.
_Avoid_: heavy check (it is not a Check: it is decided before the read, and `skip_checks` does not apply to it)

**Heavy Read Stop**:
The refusal that fails a Sync Step with an unapproved or stale Heavy Read in every Environment except stage and prod, so also in dev, a Branch Environment and any other name (from 0.11.0). A Full Refresh, a first run, a Warehouse Switch reload or a backfill is refused before the Source is read; a `pii` or redaction reload, found later, before the Step drops or loads anything (a MongoDB Step may first finish an interrupted earlier load). It is never retried and cannot be switched off: the message shows the `heavy:` line to add once a person agrees to the read.
_Avoid_: heavy block, heavy read error, size check failure

**Heavy Read Alert**:
The webhook message the stage and prod Server sends before a Step starts an unapproved or stale Heavy Read, naming the tables, their sizes and what their approval lacks (from 0.11.0). The run goes on. It repeats on every Server run until the table is approved, but a retry does not repeat one that was sent. CLI, deploy and Assistant runs never send it.
_Avoid_: heavy warning, size alert, Stale Alert (that is about a table not being loaded)

**Unplanned Big Incremental Run**:
An Incremental run whose cursor filter matches more rows than the Heavy Limit, counted only when the cursor leads a usable index on the Source: one that can serve the filter "cursor at or after the saved value" (from 0.18.0; before, any index led by the cursor). It needs no approval, holds the Heavy Read Slot and gives a note naming the changed-row count.
_Avoid_: big delta, catch-up run

**Heavy Read Slot**:
The lock that lets one Heavy Read run per Server at a time, taken once per Sync Step before its first heavy table. It lives in the Dagster metadata Postgres when its settings are present, else in a file lock in the Project's `.adops` folder. CLI and Server runs wait up to 2 hours; the Assistant's runs try once and get a busy reply.
_Avoid_: heavy lock, heavy queue

**Cursor Index Warning**:
The note an Incremental table gets when its cursor column or field leads no usable index on the Source, so every run scans the whole table to find changed rows. Such a table's changed rows are never counted. From 0.18.0 an index that cannot serve the cursor filter, such as a hash or most partial ones, counts as no index.
_Avoid_: missing index check

**Staging Copy**:
The hidden schema `heavy_<source>_<token>` (with the Branch prefix in a Branch) that a Full Refresh table of a SQL or MongoDB Source, light or heavy, is read into before anyone can see it (up to 0.16.0, only a heavy one). The five-character token comes from the Pipeline, Step and Source names, so every Step has a schema of its own and no run can drop another run's rows. The Checks run on it; a Swap then makes it visible, and it is dropped after the Swap or when the Step fails. If it could not be dropped, the Step's next staged load drops it; after the Step is renamed or removed, `adops clean-staging --delete` drops it (from 0.19.0). Community tables, Incremental tables and light tables reloaded after a `pii` or redaction change never use one.
_Avoid_: staging table, shadow table, `_staging` schema (dlt's own, emptied at each load)

**Dependent View**:
A view or materialized view outside a Staging Copy that reads from it, directly or through other views. On Postgres it is removed when the copy is dropped; on DuckDB it stays but stops working. On Postgres, `adops clean-staging` names these views in its list and in its delete result (from the release after 0.19.0; 0.19.0 does not name them).
_Avoid_: child view, linked view

**Old Shared Schema**:
The schema `heavy_<source>`, without a five-character token, that adops before 0.16.0 used for the Staging Copies of several Steps. An older adops may still load there, and `adops clean-staging --delete` drops it all the same, so do not use `--delete` until nothing older than 0.19.0 uses the Warehouse. The list of `adops clean-staging` marks a name that may be one (from the release after 0.19.0; 0.19.0 does not mark it).
_Avoid_: legacy schema, shared staging

**Staging Marker**:
The proof inside a schema that adops made it as a Staging Copy: the pipeline names dlt writes to its `_dlt_version` table, every one of which starts with `adops_` and ends with `_heavy`. `adops clean-staging` (from 0.19.0) drops a schema only when its name and its Staging Marker both fit, because a Step named `orders_heavy` leaves the same marker in its raw schema. A `heavy_...` schema without this proof is **Not Proven** and is never dropped.
_Avoid_: tag, label, ownership flag

**Swap**:
The one transaction that replaces a visible table's rows with its Staging Copy's after every Check has passed: add any new columns, empty the visible table, insert the Staging Copy's rows by column name. It keeps the table itself, so its views and grants survive. A MongoDB collection's Child tables are swapped in the same transaction. A missing Staging Copy empties the visible table only when the read had no rows; after a read with rows it fails the Swap, and every table keeps yesterday's rows.
_Avoid_: rename, table switch, staging-optimized replace

**Batch**:
One group of documents a heavy MongoDB read hands to the load, all read through a single cursor, so a big collection is never held in memory whole. Its size is fixed inside adops (10,000 documents) and is not a setting. MongoDB only: SQL Sources stream rows without Batches.
_Avoid_: page, chunk (and not the `skip`/`limit` paging it replaces)

**Free-Space Check**:
The check, before a Step reads its Full Refresh tables into a DuckDB Warehouse, that the disk has at least 1.5x the summed Source-statistics size of all its staged tables free, light and heavy together (up to 0.16.0, only the heavy ones). When it is short, the Step fails without reading the Source and keeps Yesterday's Table. When a size cannot be measured, the read goes ahead with a note; on a Postgres Warehouse it is skipped, with a note when the Step stages a heavy table. It is its own rule, not a Heavy Read Stop: it applies in stage and prod too, and a Heavy Approval does not lift it.
_Avoid_: disk alert (that watches the Server's disk all the time), quota

**Yesterday's Table**:
The visible table as the last successful run left it. A Full Refresh table of a SQL or MongoDB Source, light or heavy, keeps it whenever its Step fails, a Check fails, a Breaking Change halts it, or the disk is short, because the new rows never left the Staging Copy (up to 0.16.0, only a heavy one). It is not kept by a reload after a `pii` or redaction change or a primary-key retype, which drops the table first, nor by Community and Incremental tables, whose new rows are already in place when a Check fails. A new Warehouse has none until its first good run.
_Avoid_: backup, previous version, snapshot

### Repo tooling

**Identifier Guard**:
The `scripts/identifier_guard.py` check in the adops tool repo. It fails when tracked docs (`docs/**` Markdown and JSON, and every Markdown file) contain a public IPv4 address, an EC2 or AWS private hostname, or a 12-digit AWS account id; loopback, private and documentation addresses, version strings and Canonical's AMI owner id pass. CI runs it after Lint; the `.githooks/pre-commit` hook runs it on staged files and also blocks values from git-ignored `.env` files. Hits are printed masked.
_Avoid_: secret scanner, leak check

### Actors

**Assistant**:
The user's own AI coding tool (e.g. Claude Code) that operates the product through its MCP server and skills.
_Avoid_: agent (ambiguous), bot

**Skill**:
A SKILL.md file that `adops init` writes to `.claude/skills/<name>/` and that tells the Assistant how to carry out one workflow step by step in plain words.
_Avoid_: playbook, prompt

**Analytics Agent**:
The optional built-in AI that answers business questions about warehouse data; it can read, never write.
_Avoid_: agent (unqualified), chatbot
