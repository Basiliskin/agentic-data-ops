# adops — open-source, self-hosted ELT pipelines with an AI assistant

[![PyPI](https://img.shields.io/pypi/v/adops)](https://pypi.org/project/adops/)
[![Python](https://img.shields.io/pypi/pyversions/adops)](https://pypi.org/project/adops/)
[![CI](https://github.com/Basiliskin/agentic-data-ops/actions/workflows/ci.yml/badge.svg)](https://github.com/Basiliskin/agentic-data-ops/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](https://github.com/Basiliskin/agentic-data-ops/blob/main/LICENSE)

![adops overview: Sources flow through dlt extract and load, dbt transform, Dagster orchestration, data quality checks and reverse ETL, with an AI assistant on top](https://raw.githubusercontent.com/Basiliskin/agentic-data-ops/main/assets/agentic-dataops-platform-overview.png)

**adops** is an open-source **ELT / ETL tool** for data engineering that you run on your own
machines. It copies data from your app's database (Postgres, MySQL/MariaDB, SQL Server or MongoDB), or
from an API through a pinned Airbyte connector (a Community Source, from 0.12.0), into a
**data warehouse** (Postgres or DuckDB), transforms it with **dbt**, runs **data quality checks**
that stop bad data before it spreads, and sends the results back into your app (**reverse ETL**).
Pipelines are YAML files in Git, scheduled by **Dagster**, promoted from dev to stage to prod through
pull requests, and you can build them by talking to your AI assistant (such as Claude Code, over **MCP**).

One `uv tool install adops` gives you the whole data pipeline: extract and load, transform, test,
schedule, deploy and reverse sync, already wired together. You don't have to connect a loader (such
as Airbyte), dbt, an orchestrator (such as Airflow) and a reverse-ETL service yourself.

> **Status: 0.20.x.** Works end to end on the demo shop, in dev, stage and prod. Promotion
> through GitHub (pull request → stage → release → prod) is proven on real self-hosted runners.
> `adops init` starts your own Project with a working Starter Pipeline, and `adops upgrade` keeps
> it current. Docs and a comparison with SaaS tools: https://basiliskin.github.io/agentic-data-ops/

## Why adops

- **The whole ELT pipeline in one tool.** Extract and load with [dlt](https://dlthub.com)
  (full refresh or incremental by cursor), transform with plain [dbt](https://www.getdbt.com)
  models, reverse ETL back into Postgres, and schedules on [Dagster](https://dagster.io).
- **Data quality checks built in.** Unique keys, not-null, accepted values, minimum row counts,
  freshness, no row loss, a max-change guard on reverse sync, and `volume_anomaly`, which halts a
  stage or prod load that is far bigger (or, for a full refresh, far smaller) than that table's last
  10 loads. A failed check stops the run, so later steps never see bad data.
- **Alerts when a table stops loading.** Separate from the `freshness` check (which runs inside a
  run), `stale_after: 6h` on a table makes the stage and prod Server send one alert when that table
  hasn't loaded in time, for example because its schedule stopped or was paused, and one recovery
  notice once it loads again. Each run also records its load times and row counts in the warehouse.
  See [freshness alerts](docs/playbooks/run-stage-and-prod-on-a-mac.md#freshness-alerts).
- **Run traces and metrics over OpenTelemetry.** Set one endpoint and stage and prod runs send a
  trace per run, Step durations, rows loaded and outcomes over OTLP, with secrets masked. The demo
  has an optional Grafana dashboard for them. See
  [telemetry](docs/playbooks/run-stage-and-prod-on-a-mac.md#telemetry-opentelemetry-and-grafana).
- **Schema change detection.** When a source table drops or changes a column (schema drift), adops
  stops before loading anything. You accept intended changes with one command, and that acceptance
  reaches stage and prod through Git.
- **CI/CD for data (DataOps).** Separate dev, stage and prod environments, plus a disposable
  **branch environment for every pull request** that rebuilds only the changed steps. Deploys rerun
  only what changed.
- **Personal data kept out of the Warehouse.** Mark a column `pii: hash` (salted, so joins still
  work), `drop` or `keep`, or redact emails, card numbers and your own patterns inside free text.
  Each row is changed before it is loaded, so the raw value never reaches the Warehouse, and columns
  you haven't marked get a warning when their names or first 1,000 values look like personal data.
  See [personal data](#keep-personal-data-out-of-the-warehouse).
- **Heavy Reads are approved in Git.** A table read bigger than `heavy_limit` (by default 1
  million rows or 1 GB) is a Heavy Read and needs a `heavy:` approval committed through Git. Its
  size is checked at Sync start from the Source's own statistics, without reading rows. From
  0.11.0, a read whose approval is missing or stale is refused in every Environment except stage
  and prod (a Heavy Read Stop); there the run goes on and the Server sends a Heavy Read Alert
  before the read. Up to 0.10.0 both only got a warning Step note. See
  [approve a Heavy Read](#approve-a-heavy-read). Only one Heavy Read runs per Server at a time.
  MongoDB reads a heavy collection in Batches from one cursor. See
  [ADR-0018](https://github.com/Basiliskin/agentic-data-ops/blob/main/docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md).
- **A failed Full Refresh keeps yesterday's table.** A Full Refresh of a SQL or MongoDB table loads
  into a hidden Staging Copy, and one Swap makes it visible only after every Check passes, so a
  failed Check, a Breaking Change, an error or a killed run keeps Yesterday's Table. Up to 0.16.0
  this holds for Heavy Reads only; small tables have it from 0.17.0.
  A reload after a `pii:` or redaction change or a primary-key retype drops the table first, and
  Community and Incremental tables load straight into the visible table, so these are not covered.
  On a DuckDB Warehouse a Free-Space Check first needs 1.5x the staged size free, and otherwise
  fails the Step before reading the Source (on Postgres it is skipped).
- **Self-hosted, secrets stay with you.** No hosted data service to sign up for: it runs on your
  machines, with GitHub only for pull requests and deploys. Warehouse passwords stay in each
  machine's `.env` and never go to GitHub or to the AI model.
- **An AI data engineering assistant that can't touch prod.** Claude Code (or any MCP client) builds
  and tests pipelines in dev. Changes reach stage and prod only through a reviewed pull request.
- **Postgres or DuckDB warehouse.** Use DuckDB for a local data warehouse in a single file, with no
  setup.

### Is it a fit?

**Good fit:** a small team or startup whose app runs on Postgres and wants an analytics warehouse,
dbt models and synced-back results, with tests and environments, without running a data platform.

**Not a fit yet:** you need many SaaS connectors (Sources are Postgres, MySQL/MariaDB, SQL Server
and MongoDB today), a Snowflake, BigQuery or Redshift warehouse, or a managed cloud service.

## What you need

- **Docker**, running. [OrbStack](https://orbstack.dev) or Docker Desktop both work. The demo starts
  its databases in Docker.
- **[uv](https://docs.astral.sh/uv/)**, which installs adops and the Python it needs.
- Optional: **Claude Code** (or another assistant that speaks MCP) for the
  [assistant part](#now-try-it-with-your-assistant).

You don't need to know Git or Docker. Once you're set up, your assistant handles both for you.

## Install

```sh
uv tool install adops
adops --version
```

To install the latest code from GitHub instead: `uv tool install git+https://github.com/Basiliskin/agentic-data-ops`.

## Quickstart: the demo shop (about 10 minutes)

The demo is a small online shop: a `shop` database with 20 customers and 100 orders, and an empty
warehouse. One Pipeline, `shop_sync`, does three Steps:

1. **Sync**: copies `customers` and `orders` into the warehouse.
2. **Transform**: dbt models build `customer_stats` (orders and money spent per customer).
3. **Reverse Sync**: sends `customer_stats` back into the shop database.

### 1. Create the demo Project and start its databases

```sh
adops init --demo shop-demo
cd shop-demo
cp .env.example .env
docker compose up --wait
```

`adops init` also makes the folder a Git repository and saves the starting files in it, so later
your assistant can share each change on its own. (If Git isn't installed, it skips this and says
so; `--no-git` turns it off.)

> **Docker isn't running?** `docker compose` fails with an error about the Docker daemon.
> Open OrbStack or Docker Desktop, wait until it says it's running, and run the command again.

### 2. Run it

```sh
adops run --all
```

It prints a summary of every Step:

```text
step sync_shop: passed — customers 20 rows, orders 100 rows
  check customers primary_key_unique: pass
  check customers not_null(email): pass
  check orders no_row_loss: pass
  ...
step transform_shop: passed
step reverse_sync_customer_stats: passed
  check customer_stats max_change: pass
  ...
  Preview: would insert 20, would update 0, would delete 0
  sample insert keys: 1, 2, 3, 4, 5
Pipeline shop_sync passed in Environment dev.
```

Every Step runs **Checks**, fixed rules such as "no rows were lost" or "the key is unique". A
failed Check stops the run, so later Steps never see bad data.

The last Step shows a **Preview**: in dev, adops only *reports* what it would write back to the
shop. Only the `stage` and `prod` Environments really write.

### 3. Look at the result

```sh
docker compose exec warehouse psql -U warehouse -d warehouse \
  -c 'select * from analytics.customer_stats order by total_amount desc limit 3'
```

```text
 customer_id | order_count | total_amount |     last_order_at
-------------+-------------+--------------+------------------------
          13 |           5 |      1832.65 | 2026-02-01 15:30:00+00
           7 |           5 |      1722.35 | 2026-02-01 14:30:00+00
          12 |           5 |      1647.60 | 2026-02-01 15:20:00+00
```

### 4. Watch adops stop a breaking change

Pretend your app team adds a column to `customers` and later removes it again. Adding a column is
harmless:

```sh
docker compose exec shop psql -U shop -d shop -c 'ALTER TABLE customers ADD COLUMN phone text'
adops run shop_sync          # passes
```

Removing a column is a **Breaking Change**, because anything downstream that used it would break
silently. adops stops the run before loading anything:

```sh
docker compose exec shop psql -U shop -d shop -c 'ALTER TABLE customers DROP COLUMN phone'
adops run shop_sync
```

```text
step sync_shop: failed
  Step sync_shop: Breaking Change in customers: phone dropped
step transform_shop: skipped
step reverse_sync_customer_stats: skipped
Pipeline shop_sync failed in Environment dev.
```

If the change was intended, accept it:

```sh
adops accept-schema shop_sync customers
```

```text
Accepted the current shape of customers (3 columns, Step sync_shop) for Pipeline shop_sync in Environment dev.
These columns are no longer in the Source and may now be NULL in the Warehouse: phone
Wrote accepted-change record pipelines/accepted/<time>-shop_sync-customers.yaml (phone dropped). Commit it so stage and prod accept the change on their next run.
```

```sh
adops run shop_sync          # passes again
```

The record file is how stage and prod learn the change was intended: it reaches them through Git,
just like your code does.

### More to try

- **Make a Check fail.** Blank out one email (`UPDATE customers SET email = NULL WHERE id = 1` in
  the `shop` database) and run again. The `not_null(email)` Check fails with "1 rows with no value",
  and the later Steps are skipped. Put an email back to make it pass.
- **Use DuckDB as the warehouse.** `adops.yaml` has a commented-out block for each Environment
  that keeps the warehouse in a local file instead of Postgres.
- **Check your files without running anything:** `adops validate`.

## Now try it with your assistant

The demo Project already includes everything Claude Code needs: `.mcp.json` connects it to adops,
and six Skills in `.claude/skills/` teach it the workflows. Open Claude Code in `shop-demo/` and
ask:

> *Add a dbt model with the top 10 customers by total spent, and test it in dev.*

It writes a new model with tests (in our try, `dbt/models/top_customers.sql`), runs the
Pipeline in dev and tells you in plain words whether everything passed. It can't read Warehouse
tables itself, so look at the rows yourself, using the model name it reports:

```sh
docker compose exec warehouse psql -U warehouse -d warehouse \
  -c 'select * from analytics.top_customers'
```

The Assistant acts only in dev and in Branch Environments. Changes reach stage and prod only through
a reviewed pull request.

| Skill | What it does |
|---|---|
| `adops-setup` | First-time setup: checks Docker, free ports, `.env`, Git and the GitHub CLI, then starts the databases and tests the connections. |
| `adops-build` | Adds or changes a Pipeline (a new table, Steps, a Schedule) and its dbt models. |
| `adops-test-in-dev` | Runs a Pipeline in dev, previews what it would change and explains any failure. |
| `adops-breaking-change` | Accepts a Breaking Change in dev and opens the pull request that lets stage and prod accept it too. |
| `adops-share` | Puts a finished change on its own branch, opens a pull request and runs it in its Branch Environment. |
| `adops-promote` | After a merge: removes the Branch Environment and explains how the change moves to stage and prod. |

## Start your own Project

Run `adops init my-project`. Besides the settings file, Docker setup, workflows, Skills and
`.mcp.json`, it creates a dbt project in `dbt/` and a Starter Pipeline, `pipelines/starter.yaml`,
that builds one model reading no Source, so `adops run --all` works before you add anything. Two
example files show your first Sync and stay ignored until you rename them:
`pipelines/example_sync.yaml.example` and `dbt/models/sources.yml.example`. The comment at the top
of the first one lists the steps; your assistant can do them with `adops-build`. Keep the schema
line of `sources.yml` as the example writes it, through the `adops_raw_schema_<source>` variable,
or a Branch run cannot rebuild that Source. To start from a working example with data instead,
run `adops init --demo my-project` and replace the `shop` Source, its tables and the models with
your own.

A Source can be Postgres (`type: postgres`), MySQL or MariaDB (`type: mysql`), SQL Server
(`type: mssql`) or MongoDB (`type: mongodb`). The SQL Sources are set the same way:

```yaml
    sources:
      shop:
        type: mysql
        host: localhost
        port: 3306
        database: shop
        user: shop
        password_env: SHOP_PASSWORD
      billing:
        type: mssql
        host: localhost
        port: 1433
        database: billing
        user: adops
        password_env: BILLING_PASSWORD
```

A MongoDB Source takes the whole connection string from one variable, plus the database name:

```yaml
    sources:
      events:
        type: mongodb
        connection_string_env: EVENTS_MONGO   # in .env: EVENTS_MONGO=mongodb://user:pass@mongo.example/
        database: events
```

Each collection listed under a Step's `tables:` (with `primary_key: _id`) is flattened into a
main table, with nested fields as columns (`customer__name`) and lists as Child tables
(`orders__items`). A collection syncs by Full Refresh or Incrementally by a top-level cursor
field, such as a date:

```yaml
        tables:
          - name: orders
            mode: incremental
            primary_key: _id
            cursor: updated_at
```

Each run reads the documents whose `updated_at` is at or after the last one loaded and merges
them on `_id`, replacing a changed document's Child table rows. The `cursor_field_present` Check
stops the Sync when any document in the collection has no `updated_at` or a null one. Deleted
documents are not seen; run a Full Refresh to catch them. To reload from a date, run
`adops backfill <pipeline> <table> --from <date> --env <env>` (for example
`adops backfill events orders --from 2026-01-01 --env dev`); it works for date and ObjectId
cursors only, and needs one Incremental run first. A capped collection is refused when the Sync
starts, before any document is read; views and time-series collections are read by Full Refresh
only.

Passwords never go in `adops.yaml`. Each `*_env` setting names a variable in `.env`, so your files
can be committed safely.

### Read an API with a Community Source

From 0.12.0, a Community Source (`type: airbyte`) reads an API or SaaS app through an Airbyte connector that runs
without Docker: a connector from the Airbyte registry, or a YAML manifest you keep in the Project.
Each needs an exact `version`: the connector's own, or for a manifest the `airbyte-cdk` version that
runs it. In `config`, a key ending in `_env` names a variable in `.env`:

```yaml
    sources:
      faker:
        type: airbyte
        connector: source-faker
        version: 7.2.4
        config: {count: 1000, seed: 7}
      shop_api:
        type: airbyte
        manifest: connectors/shop_api.yaml
        version: 7.51.0
        config:
          base_url: https://api.example.com
          api_token_env: SHOP_API_TOKEN   # in .env: SHOP_API_TOKEN=...
```

Each stream is a table under the Step's `tables:`, synced by Full Refresh or, from 0.14.0,
Incremental:

```yaml
        tables:
          - name: users
            mode: full_refresh
            primary_key: id
          - name: purchases
            mode: incremental
            primary_key: id
            cursor: updated_at
```

The first run that uses a pinned version installs it from PyPI into `.adops/connectors/`, so that
run needs internet access; later runs reuse it. `adops validate` and test-connection never install
anything. Nested objects arrive as one JSON column. The usual Checks and Breaking Change rules apply.

An Incremental Community table (from 0.14.0) needs `primary_key` and `cursor:`, the column as dlt
writes it (`updatedAt` is `updated_at`). The connector decides which rows are new: adops keeps its
own last position for the stream, the Connector Bookmark, and hands it back on the next read. The
first run replaces the table; later runs merge by the primary key, so a row read twice is kept once.
Before reading, the run checks the connector's catalog and fails the Step if the stream cannot be
read Incrementally or its key or cursor differs. `adops backfill <pipeline> <table> --from <date>`
rewinds the bookmark only when it holds one date or datetime value; a number, several values, a
nested value, a bookmark shared by all streams (GLOBAL), an old-style one (LEGACY) or a table never
synced Incrementally is refused before anything is read. These runs, backfills and reloads are never
judged as Heavy Reads.

An accepted retype of a Community table's primary key (from 0.14.0), such as
`id retyped (bigint -> text)`, reloads the table instead of adding a Variant Column beside the key:
the table and its dlt state (its bookmark too) are dropped, and the next run reads the whole stream
again, with no `heavy:` approval. In dev and with `--branch`, `adops accept-schema` drops the table
when it accepts; stage, prod and a Branch Environment drop it by themselves when they apply the
accepted-change record. If that run fails, the table stays missing until the next good run. Two
cases get no reload: a key retype accepted with adops 0.13.0 or earlier, and a Branch Environment
whose only change is the new record, which reloads at its next run that has a changed Step.

On a Community Source table, `adops validate` refuses a `cursor` on a `full_refresh` table,
`heavy:`, the MongoDB settings (`columns`, `rename`, `max_depth`, `child_keys`) and skipping
`cursor_field_present`. A missing version, or one like `7.2` or `>=7`, is refused too. The details
are in
[ADR-0024](https://github.com/Basiliskin/agentic-data-ops/blob/main/docs/adr/0024-community-sources-run-as-separate-connector-programs.md).

### Keep personal data out of the Warehouse

Mark the columns that hold personal data with `pii:` on their Sync table. Each row is changed
before it is loaded, so the raw value never reaches the Warehouse:

```yaml
        tables:
          - name: customers
            mode: incremental
            primary_key: id
            cursor: updated_at
            pii:
              email: hash        # a salted hash, the same in every Environment, so joins still work
              phone: drop        # never loaded
              full_name: keep    # raw in stage and prod, hashed in dev, Branches and the rest
```

Hashing needs a salt. Name its variable once in `adops.yaml` with `pii_salt_env: PII_SALT` and put
a long random value in `.env` (`PII_SALT=...`); a run that hashes without it stops before writing
anything. `pii:` cannot be set on the primary key, the cursor or a MongoDB `_id`. A MongoDB
Child-table column is written `orders__items.card_number: hash`. On a Community Source table
(from 0.13.0), `pii:` names top-level columns as they land in the Warehouse (`firstName` is written `first_name`);
fields inside a nested JSON column cannot be named. `adops validate` and each Sync run
warn about columns whose names look like personal data (`email`, `phone`, `birth_date`, ...) and
have no `pii:` entry.

Adding `pii:` to a column that is already loaded reloads that table from the Source, so no old row
keeps the raw value: when the change shows as a Breaking Change (a `bigint` column now hashed to
text), once you accept it; when it does not (a text column now hashed), on the next run by itself.
A table loaded by a release without `pii:` counts as untreated, so this also holds for the first
run after an upgrade. A reload loses rows the Source has already deleted. Backups and tables `pii:` never
touched are not scrubbed. The details are in
[ADR-0022](https://github.com/Basiliskin/agentic-data-ops/blob/main/docs/adr/0022-pii-column-protection-before-load.md).

Every such reload, a redaction change below included, reads the whole table. When the table is a
Heavy Read, the reload needs [an approval](#approve-a-heavy-read) like any other. A Community
Source table (from 0.13.0) reloads with no approval, since it has no Source statistics to judge; a
column it reloads after a `hash` comes back as text, with no second column beside it.

A free-text column (a support note, a comment) can keep its text and lose only the personal data
inside it. `redact:` names the Redaction Rules to run on it, in order; each match is replaced before
the row is loaded. The Built-in Rules are `email`, `phone`, `card` (only numbers that pass the Luhn
check), `ip` and `iban` (only numbers that pass the IBAN check). Add your own in `adops.yaml` under
`pii_rules:`; a rule with a Built-in Rule's name replaces it:

```yaml
# adops.yaml
pii_rules:
  order_ref:
    pattern: 'ORD-\d{6}'
    replace: {style: mask, keep: 2}  # or token (<order_ref>), hash, {style: fixed, text: "..."}
    match: ["see ORD-123456"]        # adops validate checks the rule finds these...
    no_match: ["ORD-12"]             # ...and finds nothing in these

# pipelines/shop.yaml, on a Sync table
            pii:
              notes: {redact: [email, card, order_ref]}
```

Redaction is the same in every Environment. Any change to what a column's redaction does (a rule
added, removed or reordered, or a used rule's definition edited, examples included) reloads that
table from the Source on the next run, so no row keeps text redacted the old way, and only the
Pipelines whose Steps use an edited rule count as changed. Each rule gets 0.1 s per value; a value
that takes longer fails the Sync with a message naming the rule, never the value. A MongoDB object
or list column is not searched: name its text fields (`customer__note`, `orders__items.note`)
instead. The details are in
[ADR-0023](https://github.com/Basiliskin/agentic-data-ops/blob/main/docs/adr/0023-redaction-rules-for-free-text-columns.md).

Columns with no `pii:` entry are sampled too: each Sync run checks the first 1,000 rows it loads
into a table against the Built-in Rules and adds a note to the Step, such as
`orders.memo email 3 of 1000`. The note gives only table, column, rule and count, never a value,
changes nothing and never fails the run. Mark the column, or leave it if the matches are expected.

### Approve a Heavy Read

A table read whole that is bigger than `heavy_limit` (by default 1 million rows or 1 GB) needs an
approval. **From 0.11.0**, a Sync Step without one is refused in dev, in a pull request's Branch
Environment and in every other Environment except stage and prod, so a run that only gave a
warning on 0.10.0 can fail after you upgrade:

```text
Step sync_shop: Heavy Read refused. Once a person agrees to the read, put the heavy: line shown on the table in its Pipeline:
  orders: 3,100,000 rows and 1.4 GB, limit 1,000,000 rows or 1.0 GB; it has no Heavy Approval; add: heavy: {reason: <why it may be read whole>, approved_at_size: 3100000 rows}
```

First let a person agree that the live Source can take the read. Then add the line to that table's
entry in its Pipeline file, with the real reason in place of the `<...>` text, and commit it.
A `heavy:` line whose reason is still the sample text (`<why it may be read whole>`, or `...` as
0.10.0 showed it) is not an approval: `adops validate` and every run refuse the whole Pipeline file,
in every Environment, stage and prod included. That is a different rule from the refusal above,
which stops only the read and never in stage or prod.

```yaml
# pipelines/shop_sync.yaml, on the table's entry in its Sync Step
        tables:
          - name: orders
            mode: full_refresh
            primary_key: id
            heavy: {reason: finance needs the full order history, approved_at_size: 3M rows}
```

The size can be rows or bytes (`3M rows`, `40 GB`). Once the table grows past 3x that size, the
approval is stale and the read is refused again until you renew the line. Merging the pull request
is the approval for stage and prod. There is no switch that turns the refusal off; to change what
counts as heavy for the whole Project, set `heavy_limit: {rows: ..., size: ...}` in `adops.yaml`.

`adops accept-schema` in dev or with `--branch` refuses in the same way, with nothing changed and no
record written, when accepting the change would reload a heavy table without a valid approval. With
any other `--env` it still only reads that Environment and writes the record.

In stage and prod the run goes on, and the Server sends a Heavy Read Alert to your alert webhook
before each such read, on every run until the table is approved. The exact rules are in
[ADR-0018](https://github.com/Basiliskin/agentic-data-ops/blob/main/docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md).

### Clean up leftover Staging Copies

*`adops clean-staging` comes with 0.19.0; 0.18.0 and earlier do not have it.*

A Full Refresh table loads into a hidden schema named `heavy_...`, its Staging Copy, before its rows
become visible. A copy left by a killed run is dropped by the Step's next staged load. A Step that
you rename or remove has no such load, so its last copy can stay. List what is left, then drop it:

```sh
adops clean-staging --env stage            # only lists, changes nothing
adops clean-staging --env stage --delete   # drops the proven copies, without asking
```

Without `--env` it looks at dev. `--env stage` covers Branch Environments too. Both forms look
through the **whole Warehouse**, also when other Environments or Projects share it. They sort the
`heavy_...` schemas into groups:

- **Staging Copies that adops can prove it made.** The name fits, and every entry in the marker that
  adops's loads leave inside (the `_dlt_version` table) is an adops one. Only these are ever dropped.
  A listed copy may be in use by a load that is running now. (On DuckDB you see no list during a
  run: the command stops with `warehouse busy, try again later`.)
- **Not proven.** The name fits but the proof is missing, or your database user may not read it. An
  example is a schema of your own, such as `heavy_users_daily`. adops never deletes these; look
  inside and decide yourself.
- **In use.** On Postgres, another database session kept the schema locked for 10 seconds.

A schema whose name starts with `raw_`, with or without a Branch prefix, is never listed or dropped.

Before you use `--delete`:

- **It drops every proven copy in the whole Warehouse**, those of other Environments and Projects
  too, and cannot leave one out. So wait with it while the list shows an old shared schema,
  `heavy_<source>` without the five-character token at the end, and any Server or Project on that
  Warehouse is older than 0.19.0: an older adops may still be loading there.
- **It cannot be undone, and it takes everything in or on the copy.** A table you put in a proven
  copy goes with it. On Postgres, so does a view elsewhere that reads from the copy, directly or
  through another view. The output of 0.19.0 does not name that view; from 0.20.0 it does, as below.
- **It waits up to 5 minutes for running Pipelines**, and holds back new runs while it waits and
  drops. If the wait ends first, nothing is dropped. On Postgres it does not wait when there is
  nothing to drop.
- **A copy that another program is using is skipped** after about 10 seconds (longer if several of
  its tables are locked one after another) and named in the output. The others are still dropped.
- **The exit code is 1 when a copy could not be dropped.** Run the same command again to try it
  again. It is also 1, from 0.20.0, when a result is unknown or, on Postgres, when the Warehouse lock
  was lost.

**What the output adds from 0.20.0; 0.19.0 does not do this:**

- **Views on Postgres.** Under each proven copy, the list prints `would also remove the view
  <schema>.<view>` for every view elsewhere that reads from it, materialized views and views on
  views included. After a delete, `also removed the view <schema>.<view>` names the ones that went.
  A view that reads two copies is listed under both, and after the delete only under the one dropped
  first. If adops cannot read which views a copy has, it does not drop that copy and goes on with the
  others. The list is stricter: if it cannot read them, it stops with an error, such as
  `Environment stage: Warehouse is unreachable`, shows no copies and ends with exit code 1.
- **A hint about old schemas.** In the list, `may be an old shared schema` marks a proven copy whose
  name has no five-character token at the end. It is only a hint: `--delete` still drops that copy.
- **A lost lock, on Postgres.** The Warehouse lock keeps runs out during a delete. adops checks it
  before each drop and once after the last. If it is gone, adops drops nothing more, says so (`The
  Warehouse lock was lost ...`) and lists the copies it did not try. Check the runs that started in
  that time, and run a failed one again.
- **What really happened after an error.** When a drop ends with an error, adops looks again. A copy
  that is gone counts as dropped. One that is still there is listed under `Not dropped, because the
  Warehouse did not complete the drop`. If adops could not look, the copy is listed under `Unknown`.

What this output cannot promise:

- **A lock lost during a drop is reported, not prevented.** A run that started in that moment can
  lose its Staging Copy and fail. Visible tables are not touched, so run it again.
- **On a silently dead network `--delete` can hang**, because the lock check on Postgres has no time
  limit. Stop it and list again.
- **`Not dropped` after an error is what adops saw at that moment.** Postgres may still finish the
  drop later, so list again before you rely on it.
- **After `Unknown`, adops names no views for that copy.** List again. If the copy is gone, the
  views named under it in your earlier list are most likely gone too, so check those.
- **The named views are not everything a drop removes.** Tables and functions that people put in the
  copy go too, and so does a view that uses only a table's row type or a function from the copy. A
  view made just before the drop can go unnamed. Look inside a copy you are not sure about.
- **No old-schema hint is no proof that a schema is new.** In `heavy_shop_users`, the end of the
  Source name looks like a token. Check the names yourself while an older adops still uses the
  Warehouse.
- **On DuckDB no view is named.** A view that reads a dropped copy stays there, but stops working.

Two things it does not do. A DuckDB file does not get smaller; DuckDB reuses the freed space for later
loads. And a killed run of a removed Step can also leave the local folder
`.adops/dlt/<env>/adops_<pipeline>_<step>-heavy`, which you can delete yourself while no run is in
progress.

## Upgrade a Project to a new adops release

### Upgrading from 0.19.0: clearer clean-staging results

Nothing reloads on upgrade, no existing run changes, there is nothing to edit, and there is no new
command or option. Only `adops clean-staging` changes: what it prints, and when it stops. A Server has
this only after you rebuild it for 0.20.0.

- **Views are named, on Postgres.** The list names the views elsewhere that read from a copy and would
  go with it, and the delete result names the ones that went. A few rare kinds of view go unnamed.
- **A possible old shared schema is marked.** In the list, `may be an old shared schema` stands under a
  proven copy whose name has no five-character token at the end.
- **A lost lock stops the delete, on Postgres.** Once adops notices that it lost the Warehouse lock,
  which keeps runs out, it drops nothing more and lists the copies it did not try.
- **The result after an error is checked.** When a drop that was already sent ends with an error,
  adops looks again and reports the copy as dropped, not dropped or unknown. 0.19.0 could report a
  copy as not dropped although it was gone.

If a script reads the exit code: 1 from `--delete` can now also mean that a result is unknown or, on
Postgres, that the Warehouse lock was lost, even if every copy was dropped. On Postgres the list can
now also stop with 1, when it cannot read a copy's views. Read the output before you run it again.

**`--delete` is as dangerous as before.** It covers the whole Warehouse, including other Environments
and Projects, does not ask and cannot be undone. It still drops copies that have named views or the
old-schema mark, and a lost lock is reported, not prevented. All other limits are in
[Clean up leftover Staging Copies](#clean-up-leftover-staging-copies).

### Upgrading from 0.18.0: clean up leftover Staging Copies

0.19.0 adds one command, `adops clean-staging`. Nothing reloads on upgrade, no existing run changes,
and there is nothing to edit. A Server has the command only after you rebuild it for 0.19.0 or later.

The command finds hidden `heavy_...` schemas that adops left in the Warehouse. No later run cleans up
these two kinds:

- **A Step that you renamed, removed or left without a Full Refresh table.** Its last Staging Copy,
  `heavy_<source>_<token>`, can stay behind.
- **adops before 0.16.0.** Its Steps shared one schema, `heavy_<source>` without the five-character
  token at the end, and that old shared schema may remain.

It replaces the query and the manual drop that older upgrade notes gave for these schemas. List them
first, with `adops clean-staging`. Without `--env` it looks at dev. The list covers the whole
Warehouse, including schemas of other Environments and Projects that share it, but only what your
database user can see.

`adops clean-staging --delete` drops **every** copy adops can prove it made. "Proven" means that adops
made the schema, not that nobody needs what is in it:

- **It covers the whole Warehouse**, so copies of other Environments and Projects go too.
- **It does not ask, it cannot leave one copy out, and it cannot be undone.** It takes everything in a
  copy, including tables people added. On Postgres it also removes any view elsewhere that reads from
  a dropped copy. The output of 0.19.0 does not name that view; from 0.20.0 it does. What 0.20.0 adds
  to the output is in [Clean up leftover Staging Copies](#clean-up-leftover-staging-copies).
- **Wait with `--delete` while the list shows an old shared schema** and any Server or Project on that
  Warehouse is older than 0.19.0. An older adops may still be loading there, and `--delete` would
  drop that schema with the others.
- **It can wait up to 5 minutes for running Pipelines**, and holds back new runs meanwhile.

It does not clean `raw_<source>_staging`. What each group in the output means, and the other limits,
are in [Clean up leftover Staging Copies](#clean-up-leftover-staging-copies).

### Upgrading from 0.17.0: fewer whole-table counts

From 0.18.0 adops reads less before each Sync of a SQL Source, and before each Incremental run of a
MongoDB Source. Nothing reloads on upgrade.

- **Big SQL tables are no longer counted before a Sync.** adops asks for one row to learn whether a
  table is empty. A Full Refresh still counts the table once while it loads, because a Check
  compares that number with the loaded rows. On MongoDB an Incremental run no longer counts every
  document; it still counts the ones that lack the cursor. After a table's first load, adops also
  still counts the changed rows before each Incremental run when the cursor has a usable index, so
  seeing that count on your Source is normal.
- **A cursor index counts only when it can find the changed rows.** Up to 0.17.0 any index led by the
  cursor was trusted, and some led to a count of the whole table. Most hash indexes, full-text
  indexes, hidden MongoDB indexes and most partial ones now count as no index. Each Incremental run
  of a table with no other usable index has this note:

  ```text
  orders: cursor updated_at has no usable index on the Source; every Incremental run scans the whole table to find changed rows
  ```

- **A small backfill can newly stop.** Without a usable index adops can't tell how many rows a
  backfill will read, so it judges the whole table. This is new for a table whose only indexes led by
  the cursor now count as unusable, such as those above. A table with no index led by the cursor was
  already judged whole. If the table is over `heavy_limit` and has no valid `heavy:` approval,
  `adops backfill` stops with a Heavy Read refusal in every Environment except stage and prod,
  Branch Environments included.

Two things clear the way for such a backfill:

1. **Add a usable index on the Source**, such as
   `CREATE INDEX CONCURRENTLY ON orders (updated_at)` on Postgres, where writes to the table can go
   on while the index builds. Run it outside a transaction, and if the build fails, drop the invalid
   index and try again. The index also removes the note and lets an Incremental run read just the
   changed rows. adops never changes your Source, so this is yours to do.
2. **Approve the read.** Once a person agrees that the whole table may be read, put the `heavy:` line
   from the message on the table, as in [Approve a Heavy Read](#approve-a-heavy-read). The note stays.

Which indexes count on each Source, and the cases adops can't detect, are in
[ADR-0018](https://github.com/Basiliskin/agentic-data-ops/blob/main/docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md).

### Upgrading from 0.16.0: small tables keep yesterday's rows

From 0.17.0 every Full Refresh table of a SQL or MongoDB Source loads into a hidden Staging
Copy, and one Swap makes the Step's tables visible after every Check has passed. Up to 0.16.0 only
[Heavy Reads](#approve-a-heavy-read) did. A failed run leaves such a table, however small, with
yesterday's rows. Nothing reloads on upgrade, there is nothing to edit, and there is no setting to
turn it off. Small tables still need no `heavy:` approval. In our tests whole runs took 0.95 to 1.46
times as long as before; the worst case was a 100-row table's first run, 0.2 seconds slower.

Upgrade the Server first, as in
[Upgrade a Server](https://github.com/Basiliskin/agentic-data-ops/blob/main/docs/playbooks/upgrade-a-server.md).
Then check these four things:

1. **On DuckDB, a Step can now stop because the disk is too full.** Before it reads the Source, the
   Step needs 1.5 times the Source size of all its Full Refresh tables together, small ones
   included. That space must be free on the disk with the DuckDB file and on the one with the
   Project's `.adops` folder. Otherwise it stops, and yesterday's tables stay:

   ```text
   Step sync_shop: not enough free disk to read customers, orders: needs 6.0 GB (1.5 x 4.0 GB Source size), 2.1 GB free; yesterday's table is kept
   ```

   Free some disk, or split the Step into smaller Steps: each Step is checked by itself. An
   approval does not lift this rule. The DuckDB file also ends larger than before, because it keeps
   the space of the dropped copy for the next run.

   The check can also be skipped. When the Source can't give the size of even one of these tables,
   however small, or the free disk can't be measured, adops skips the check for the whole Step, not
   only for that table. The read goes ahead, and the disk can still fill up. A Step note then lists
   all the Step's Full Refresh tables that load through a Staging Copy, not only the unmeasured one:

   ```text
   Free-Space Check could not measure the Source size or the free disk for customers, orders; the read went ahead
   ```
2. **`_dlt_load_id` no longer leads to `_dlt_loads`.** The rows of a swapped table keep a
   `_dlt_load_id`, but `raw_<source>._dlt_loads` has no row for it, and on a new Warehouse that table
   may not exist at all. If a dbt model joins the two, use adops's own load history,
   `adops._adops_load_history`, instead.
3. **A renamed or removed Step can leave a schema behind.** A Staging Copy is dropped at the end of
   each run, and one left by a killed run is dropped by the Step's next run. A Step that you rename
   or remove has no next run. From 0.19.0, `adops clean-staging` lists what is left and
   `adops clean-staging --delete` drops the copies adops can prove it made. Read
   [Clean up leftover Staging Copies](#clean-up-leftover-staging-copies) first. 0.18.0 and earlier do
   not have this command; until then the schema only takes up space.
4. **On Postgres, old copies of small tables stay in `raw_<source>_staging`.** 0.16.0 and earlier kept
   a second copy of each small Full Refresh table there, and nothing refreshes it any more. To free
   the space, run `TRUNCATE raw_<source>_staging.<table>` while no run is in progress. Do not drop
   the table or the schema: Incremental tables still use the schema.

Not every failed run keeps yesterday's rows:

- A reload after a `pii:` or redaction change, or after a Community table's primary-key retype, drops
  the table first. If that load fails, the table is missing until the next good run.
- Community tables and Incremental tables load straight into the visible table.
- After a Warehouse Switch the new Warehouse has no yesterday's rows until its first good run.

Two more limits: on Postgres, queries on a Step's tables wait while its Swap copies them, all of them
until the last one is done; and `adops accept-schema` on one Incremental MongoDB table can still
finish a killed run's load, which can bring in unchecked rows of a Full Refresh table in the same
Step until its next good run. The details are in
[ADR-0018](https://github.com/Basiliskin/agentic-data-ops/blob/main/docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md).

### Upgrading from 0.15.0: staged loads and type changes

0.16.0 fixes faults in how a heavy Full Refresh table loads through its hidden Staging Copy, and in
how an accepted type change loads. Unlike 0.15.0, this upgrade can change a table without any edit
from you. It reloads nothing by itself, and a Project that never accepted a type change sees no new
column.

Upgrade the Server first: rebuild it for 0.16.0 as in
[Upgrade a Server](https://github.com/Basiliskin/agentic-data-ops/blob/main/docs/playbooks/upgrade-a-server.md).
There is nothing to edit before the rebuild. Then check these three things:

1. **A type change you accepted earlier may now show a new column.** New values that happened to fit
   the old column (text `12` in a `bigint` column) used to go on loading into it. From the first run
   on 0.16.0 they go to `<column>__v_<type>`, for example `amount__v_text`. A decimal column that
   grew works the same way (`price__v_decimal`). The old column stays but gets no new values: on a
   Full Refresh table it is empty in every row, on an Incremental table only in the new rows. So
   point dbt models and declared Checks at the new column. Until you do, a `not_null` Check on the
   old column fails (on an Incremental table from the first run that loads new rows), and an
   `accepted_values` Check on it passes without judging the new values. The exception is the primary
   key of a SQL or Community table, which keeps its own column; a MongoDB `_id` does not. To find
   the columns before you upgrade, run `grep -rn retyped pipelines/accepted/` in the Project: type
   changes accepted for dev, stage or prod are recorded there. One accepted with
   `adops accept-schema --branch` is not, so check that Branch Environment's tables yourself.
2. **An old shared `heavy_<source>` schema may remain.** Each Step now has a staging schema of its
   own, `heavy_<source>_<token>`. A Step's next heavy load drops only its own tables from the old
   schema, because an older adops version may still be loading there. Once every Server and Project
   that uses the Warehouse runs 0.19.0 or later, drop it with `adops clean-staging --delete`,
   as in [Clean up leftover Staging Copies](#clean-up-leftover-staging-copies). 0.18.0 and earlier do
   not have this command; until then the schema only takes up space.
3. **A dev table may be stuck on an accepted `pii: hash`.** This happens when the hash of a number
   column was accepted under an older version, on a table that only a heavy load had ever filled: its
   load keeps failing. Drop the table by hand once (`DROP TABLE raw_<source>.<table>`); the next run
   loads it hashed.

The known limits:

- A Step that is renamed, removed or no longer heavy does not drop a Staging Copy it left behind;
  `adops clean-staging --delete` (from 0.19.0) does.
- Removing `pii: hash` from a loaded number column sends the new plain values to a new column
  (`phone__v_bigint`) and leaves the old one empty.
- A MongoDB cursor whose type was changed with a `columns:` pin loads the right rows, but each run
  reads everything since the change again.

To find a leftover schema, run `adops clean-staging`, as in
[Clean up leftover Staging Copies](#clean-up-leftover-staging-copies). The reasons behind these
limits are in
[ADR-0018](https://github.com/Basiliskin/agentic-data-ops/blob/main/docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md).
One older MongoDB limit is not fixed in 0.16.0 either: a field with a double underscore in its name
(`Region__c`) loads into `region__c` but also gets an empty `region_c` column, and a `not_null` Check
on `region_c` fails.

### Upgrading from 0.14.0: the Warehouse Switch reason

0.15.0 says why a table is read whole after a Warehouse Switch, a change to an Environment's
`warehouse:` block in `adops.yaml` (for example from Postgres to DuckDB). Nothing reloads and
nothing changes on upgrade: a Project that edits no `warehouse:` block sees no difference.

Upgrade the Server first: rebuild it for 0.15.0 as in
[Upgrade a Server](https://github.com/Basiliskin/agentic-data-ops/blob/main/docs/playbooks/upgrade-a-server.md).
There is nothing to edit before the rebuild.

After a Warehouse Switch, the first run of each Step judges every SQL or MongoDB table it reads
whole (a Full Refresh, or an Incremental table with no saved cursor) as a
[Heavy Read](#approve-a-heavy-read) with the reason "reloaded whole because the Warehouse changed".
0.14.0 already judged these tables, but called them a plain Full Refresh or Incremental first run.
In dev, a Branch Environment and any other Environment except stage and prod, a table over
`heavy_limit` without a valid approval is a Heavy Read Stop: the Step note shows the `heavy:` line
to add, and the fix is that same approval in the Pipeline file, merged through a pull request, as
for any Heavy Read. In stage and prod the run goes on and the Server sends a Heavy Read Alert before
the read. A reload after a `pii:` or redaction change or a primary-key retype keeps its own reason,
and a backfill stays a backfill. Community tables are still not judged and need no `heavy:`.

The known limit: a Step whose dlt folder already exists in the new State Folder, for example after
a switched run that reached the load and then failed, gets the plain first-run reason. The table is
still judged the same way. The details are in
[ADR-0018](https://github.com/Basiliskin/agentic-data-ops/blob/main/docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md).

### Upgrading from 0.13.0: Incremental Community tables

0.14.0 lets a [Community Source](#read-an-api-with-a-community-source) table say
`mode: incremental` with a `cursor:`, adds `adops backfill` for such tables, and reloads a Community
table when a retype of its primary key is accepted. A Project that adds no Incremental line and
accepts no key retype gets no reload from the upgrade, and nothing needs fixing before it.

Do it in this order:

1. Upgrade the Server first: rebuild it for 0.14.0 as in
   [Upgrade a Server](https://github.com/Basiliskin/agentic-data-ops/blob/main/docs/playbooks/upgrade-a-server.md).
   A 0.13.0 Server refuses `mode: incremental` and `cursor:` on a Community table.
2. Then add the `mode: incremental` and `cursor:` lines, or an accepted key retype, in a pull
   request.

The first Incremental run of a table loaded by Full Refresh has no bookmark yet, so it reads the
whole stream and replaces the table; later runs read only new rows and merge them by the primary
key. Every reload clears the bookmark with the table, so the next run reads the whole stream again,
with no `heavy:` approval: a `pii:` or redaction change, an accepted key retype, or a Warehouse
switch. A key retype is applied by `adops accept-schema` in dev and with `--branch`, and by the
accepted-change record in stage, prod and a Branch Environment, unattended. If a reload fails, the
table stays missing until the next good run, so make such a change at a quiet hour. Two cases get no
reload: a key retype accepted with adops 0.13.0 or earlier, and a Branch Environment whose only
change is the new record, until its next run that has a changed Step.

The limits: a backfill rewinds only a bookmark that holds one date or datetime value, and refuses a
number, several values, a nested value, a GLOBAL or LEGACY bookmark or a table never synced
Incrementally before reading anything. Community tables still take no `heavy:`.

### Upgrading from 0.12.0: pii: on Community tables

0.13.0 lets a [Community Source](#read-an-api-with-a-community-source) table take
[`pii:`](#keep-personal-data-out-of-the-warehouse) (`drop`, `hash`, `keep` and `redact:`) like a
SQL table. A Project with no `pii:` on Community tables gets no reload from the upgrade, and nothing
needs fixing before it.

Do it in this order:

1. Upgrade the Server first: rebuild it for 0.13.0 as in
   [Upgrade a Server](https://github.com/Basiliskin/agentic-data-ops/blob/main/docs/playbooks/upgrade-a-server.md).
   A 0.12.0 Server refuses `pii:` on a Community table.
2. Then add the `pii:` lines in a pull request.

A Community table loaded by 0.12.0 counts as untreated. So in each Environment, the first run with a
new `drop`, `hash` or `redact:` line on it drops the table and its dlt state and reads the whole
stream again, with no `heavy:` approval. A `keep` line reloads the table outside stage and prod,
where `keep` means a hash, but not in stage or prod, where the column stays raw. If that reload
fails, the table stays missing until the next good run, so add the line at a quiet hour. A `hash` on
a column that was loaded as a number halts the run as a Breaking Change until you run `adops
accept-schema`; the next run then reloads the column as text, with no second column beside it.

The limits: `pii:` names top-level columns as dlt writes them (`firstName` is written
`first_name`); a field inside a nested JSON column cannot be named, and `redact:` does not search
one. A hash is taken of the value's text, so a Community number `10.0` hashes differently from a
SQL decimal `10.00`: those hashed columns do not join. In 0.13.0, Community tables still took no
`mode: incremental` or `cursor`; `heavy:` is still refused.

### Upgrading from 0.11.0: Community Sources need PyPI once per pin

0.12.0 adds [Community Sources](#read-an-api-with-a-community-source). Nothing changes for a Project
that has none: upgrading it forces no extra full rerun.

If you add one, the first run of each pinned connector version installs it from PyPI into its own
virtual environment under `.adops/connectors/`. The machine doing that run (your laptop, the GitHub
runner, or the stage and prod Server) needs access to PyPI for that first run only; later runs of the
same pin reuse the install. `adops validate` and test-connection never install anything.

Community Source entries are not part of the Settings Marker, the digest of `adops.yaml` whose change
reruns every Pipeline. Editing one reruns only the Steps that read that Source, not the whole Project.

### Upgrading from 0.10.0: fix sample reasons first

0.10.0 suggested `heavy: {reason: ..., approved_at_size: ...}`. If someone filled in the size and
left the reason as `...`, 0.10.0 accepted the line, but 0.11.0 refuses the whole Pipeline file.
Only such lines are affected. Before you upgrade, while stage and prod still run 0.10.0:

1. Search the Pipeline files for the sample reason, quoted or not, for example
   `grep -rnE "reason: *[\"']?\.\.\.[\"']?(,|\}| *$)" pipelines/`.
2. Write the real reason on each line you find, in place of `...`.
3. Merge that change and deploy it to stage, and publish a release so it reaches prod.
4. Only then run `pip install --upgrade adops` and the steps below.

The order matters because of how a Server is upgraded. When you rebuild it for the new release, it
first loads the release folder it already has, which is the last version you deployed. One `heavy:`
line with a sample reason there makes the whole folder invalid for 0.11.0, so every Pipeline on that
Server stops loading, and nothing is scheduled, until a fixed version is deployed. The upgrade pull
request's checks do not catch it: they run on the stage Server's current image, which is still
0.10.0. If you are already past this point, see
[Upgrade a Server](https://github.com/Basiliskin/agentic-data-ops/blob/main/docs/playbooks/upgrade-a-server.md#if-the-upgrade-is-merged-and-the-servers-version-breaks-the-new-rules).

From 0.11.0, a dev or Branch run that only warned about a Heavy Read can be refused:
[approve the read](#approve-a-heavy-read) to let it run again.

### Upgrade steps

After `pip install --upgrade adops`, run `adops upgrade` in the Project folder. It replaces the
files adops owns with the installed release's versions: the six `adops-*` Skills, the
`.github/workflows/adops-*.yml` workflows, `server/dagster.yaml`, `server/workspace.yaml`,
`.mcp.json`, and the adops Pin, the `ARG ADOPS_PACKAGE=adops==<version>` line of the `Dockerfile`
(its other lines are kept). In `docker-compose.yml` it replaces only the `x-logging` block and the
`dagster_meta`, `dagster_daemon` and `dagster_webserver` services; your other services and comments
stay as they are. If it cannot find those blocks cleanly, it leaves the file unchanged and says why.
Each file whose content changed is saved first as `<file>.before-upgrade`, and the command lists
them. Your Pipelines, `dbt/`, `adops.yaml`, `.env` and your own Skills and workflows are never
touched. Running it again changes nothing.

If the `Dockerfile` has no readable Pin, for example because `ADOPS_PACKAGE` points at a local
wheel or the line was removed, `adops upgrade` backs the `Dockerfile` up, writes the installed Pin
and says so. It refuses, changing nothing, outside a Project or when the Project pins a newer adops
than the one installed. Starter files added in later releases come only with `adops init`; copy any
you want from a fresh `adops init` by hand.

`adops validate` and `adops run` print one warning line when the Project's Pin differs from the
installed adops, or cannot be read. Commit the upgrade, open a pull request, and after it merges
update the Server with [Upgrade a Server](https://github.com/Basiliskin/agentic-data-ops/blob/main/docs/playbooks/upgrade-a-server.md).

## Going further

- **Run stage and prod**: [Run stage and prod locally on a Mac](https://github.com/Basiliskin/agentic-data-ops/blob/main/docs/playbooks/run-stage-and-prod-on-a-mac.md)
- **Back up a Server, or move it to a new machine**: [Back up and restore a Server](https://github.com/Basiliskin/agentic-data-ops/blob/main/docs/playbooks/back-up-and-restore-a-server.md)
- **Pull request → stage → prod through GitHub**: [Promotion](https://github.com/Basiliskin/agentic-data-ops/blob/main/docs/playbooks/promotion.md)
- **Check the quickstart and Assistant example still work**: [Try the Assistant on the demo](https://github.com/Basiliskin/agentic-data-ops/blob/main/docs/playbooks/try-the-assistant.md)
- **Why it's built this way**: [Architecture decisions](https://github.com/Basiliskin/agentic-data-ops/blob/main/docs/adr/)
- **What the words mean**: [Glossary](https://github.com/Basiliskin/agentic-data-ops/blob/main/GLOSSARY.md)

## How it works (for data engineers)

- **Pipelines** are YAML files in your own Git repo (the **Project**), compiled to
  [Dagster](https://dagster.io) jobs. The tool is a separate package, so upgrading is just a version bump.
- **Sync** uses [dlt](https://dlthub.com) for Verified Sources (full refresh, incremental by
  cursor); **Transform** is plain [dbt](https://www.getdbt.com); **Reverse Sync** writes a keyed
  Diff to an existing Postgres table, protected by a max-change guard.
- **Sources**: Postgres, MySQL/MariaDB, SQL Server or MongoDB (Full Refresh or Incremental).
- **Warehouse**: Postgres, or DuckDB for a no-setup file.
- **Personal data**: a per-column `pii:` setting drops or hashes (HMAC-SHA256) a value before it
  is loaded, or redacts emails, cards and your own patterns inside free text; `keep` is raw only in
  stage and prod. Unmarked columns are sampled and get a counts-only warning.
- **Heavy Reads**: a table over `heavy_limit` is sized at Sync start from Source statistics and
  needs a `heavy:` approval in Git. From 0.11.0, an unapproved or stale read is a Heavy Read Stop
  everywhere except stage and prod, where the read goes on and the Server sends a Heavy Read Alert
  before it (up to 0.10.0 both only added a Step note). An unmeasured size, an unplanned big
  Incremental run and a cursor without a usable index stay Step notes everywhere. The Heavy Read Slot
  allows one Heavy Read per Server at a time. MongoDB loads heavy collections in Batches of 10,000
  documents from one cursor.
- **Yesterday's Table**: a Full Refresh of a SQL or MongoDB table loads into a Staging Copy
  (`heavy_<source>_<token>`, one per Step), and a Swap after the Checks replaces the visible rows, so
  a failure keeps Yesterday's Table (up to 0.16.0 for heavy tables only; light ones have it from
  0.17.0).
  A reload after a `pii:` or redaction change or a primary-key retype drops the table first, and
  Community and Incremental tables load straight into the visible table, so these are not covered.
  On DuckDB a Free-Space Check (1.5x the size of all the Step's staged tables) fails the Step before
  reading; on Postgres it is skipped, with a note when a heavy table is staged.
- **Environments**: dev, stage and prod are fully separate. **Branch Environments** build a pull
  request into `br_<branch>__*` schemas in stage's warehouse, rebuild only changed Steps and read
  stage's results for the rest.
- **Schedules** run on an always-on **Server** per Environment. Promotion runs on a self-hosted
  GitHub runner on that Server, so warehouse secrets stay in the machine's `.env` and never go to
  GitHub.
- **The Assistant** works through an MCP server (`adops mcp`). The AI proposes, plain code runs it,
  and secrets never reach the model.

## Develop adops

Working on adops itself? Turn on the repo's pre-commit hook once per clone:

```sh
git config core.hooksPath .githooks
```

It runs the Identifier Guard (`uv run python scripts/identifier_guard.py --staged`), which refuses a
commit whose docs contain a public IP, an EC2 hostname, an AWS account id or a value from a
git-ignored `.env` file. CI runs the same scan over every tracked doc.

## License

[Apache-2.0](https://github.com/Basiliskin/agentic-data-ops/blob/main/LICENSE)
