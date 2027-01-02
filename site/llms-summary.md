# adops

> adops is an open-source, self-hosted ELT tool: it copies data from an app's database (Postgres,
> MySQL/MariaDB, SQL Server or MongoDB), or from an API through a pinned Airbyte connector (from
> 0.12.0), into a Postgres or DuckDB warehouse, transforms it with dbt, runs
> data quality checks, schedules runs on Dagster and syncs results back (reverse ETL). Pipelines are
> YAML files in Git, promoted dev → stage → prod through pull requests, and an AI assistant (such as
> Claude Code, over MCP) builds and tests them in dev only.

- Install: `uv tool install adops` (Python 3.12+), then `adops init` to start a Project.
- For: a small team or startup that wants an analytics warehouse, dbt models and synced-back
  results with tests and environments, without running a data platform.
- Runs on your own machines; warehouse passwords stay in each machine's `.env` and never go to
  GitHub or the AI model. Licence: Apache-2.0.
- Personal data: a per-column `pii:` setting hashes (salted HMAC-SHA256), drops or keeps a value
  before it is loaded, and `redact:` rules (built-in email, phone, card, ip, iban, or your own
  regex) replace personal data inside free text. Unmarked columns get a warning when their names
  or a sample of their first 1,000 values look like personal data (counts only, never values).
- Community Sources (from 0.12.0): `type: airbyte` reads an API through an Airbyte registry
  connector that runs without Docker, or a YAML manifest in the Project, at an exact pinned
  version, Full Refresh or (from 0.14.0) Incremental; `heavy:` is refused on its tables, and `pii:`
  works on them from 0.13.0. An Incremental table names `cursor:`; the connector keeps its own
  Connector Bookmark, the first run replaces the table and later runs merge by primary key, and
  `adops backfill` rewinds only a bookmark holding one date or datetime value. An accepted retype
  of its primary key drops the table and reloads the whole stream (from 0.14.0). The first run of each pin installs it from PyPI into its own virtual
  environment under `.adops/connectors/`; `adops validate` and test-connection never install
  anything.
- Heavy Reads: a table read over `heavy_limit` (default 1 million rows or 1 GB) needs a `heavy:`
  approval on the table in its Pipeline file, such as
  `heavy: {reason: finance needs the full history, approved_at_size: 3M rows}`, agreed by a person
  and committed to Git. Its size is checked at Sync start from Source statistics. From
  0.11.0, an unapproved or stale read is a Heavy Read Stop (the Step fails,
  no switch to turn it off) in every Environment except stage and prod; there the run goes on and
  the Server sends a Heavy Read Alert before the read, on every run until the table is approved.
  `adops accept-schema` in dev or with `--branch` refuses such a reload too. Up to 0.10.0 these
  reads only added a warning Step note, as an unmeasured size still does. One Heavy Read runs per Server
  at a time. MongoDB reads heavy collections in Batches from one cursor.
- Yesterday's Table: a Full Refresh of a SQL or MongoDB table loads into a hidden Staging Copy and
  one Swap shows it after every Check passes, so a failed run keeps yesterday's rows. Up to 0.16.0
  this covers Heavy Reads only; light tables have it from 0.17.0. Not covered: reloads after a `pii:` or redaction change or a primary-key retype, Community
  tables and Incremental tables. On DuckDB a Free-Space Check needs 1.5x the staged size free or
  fails the Step before reading (skipped on Postgres).
- The home page shows a replay of a real terminal session and a Comparison section: a star
  scorecard (maintainer's own scores, as of 2026-12-04; connectors and observability re-checked 2026-12-07
  for 0.9, scores kept; re-checked 2026-12-11 for 0.10, scores kept: reliability for Heavy Reads,
  which keep Yesterday's Table on a failed heavy Full Refresh but still run on one VM, and data
  privacy for PII protection before load; re-checked 2026-12-13 for 0.11, scores kept: reliability
  for the Heavy Read Stop and the Heavy Read Alert, but still one VM and no failover; re-checked
  2026-12-14 for 0.12, score kept: connectors, as Community Sources read APIs through pinned
  Airbyte connectors but at 0.12 were Full Refresh only and only connectors that run without Docker;
  re-checked 2026-12-18 for 0.13, scores kept: data privacy, as pii: now also covers Community
  Source tables, and connectors, as Community Sources were Full Refresh only at 0.13; re-checked
  2026-12-21 for 0.14, score kept: connectors, as Community tables can now be Incremental but
  only connectors that run without Docker are supported and the warehouse is still Postgres or
  DuckDB only; re-checked 2026-12-24 for 0.15, scores kept: reliability, as after a Warehouse
  Switch a big SQL or MongoDB table read whole is a Heavy Read named for the switch, stopped in
  dev and Branch Environments until a heavy: approval is merged and alerted in stage and prod;
  Community tables are still not judged, and a Step whose dlt folder already exists in the new
  State Folder gets the plain first-run reason; still one VM and no failover; re-checked
  2026-12-26 for 0.16, scores kept: reliability, as Steps no longer share a staging schema, so one
  heavy load cannot drop another's rows, and rows left by a killed run no longer reach a heavy
  table before its Checks, but light tables still have no Yesterday's Table guarantee; still one VM
  and no failover; re-checked 2026-12-27 for 0.17, scores kept: reliability, as a failed Full Refresh
  of a small SQL or MongoDB table now keeps yesterday's rows too; still one VM and no failover;
  re-checked 2026-12-30 for 0.18, scores kept: reliability, as a SQL Sync now asks for one row
  instead of counting the whole table before it starts; still one VM and no failover;
  re-checked 2026-12-31 for 0.19, scores kept: reliability, as adops clean-staging now lists and drops
  staging copies left by renamed or removed Steps, but only when a person runs it; still one VM and
  no failover; re-checked 2027-01-02 for 0.20, scores kept: reliability, as on Postgres adops
  clean-staging now names views that read from a copy it drops, and stops dropping once it notices a
  lost Warehouse lock; on both Warehouses it reports each copy as dropped, not dropped or unknown;
  but it still works only when a person runs it; still one VM and no failover) against mature SaaS taken together, then
  a feature table against Fivetran, dbt Cloud, Dagster+, Hightouch, Monte Carlo and DIY Airbyte +
  Airflow.
- Scorecard, adops vs mature SaaS (out of 5): cost 5/2, self-hosting 5/1, data privacy 5/3,
  Git/PR workflow 5/3, AI integration 5/3, developer experience 4/4, connectors 2/5,
  reliability 3/5, observability 3/5, enterprise features 1/5, support 1/5, customization 5/3,
  small startup 5/3, large enterprise 2/5.
- Where adops is behind: self-hosted only with community support and no SLA; 4 database
  Sources (Postgres, MySQL/MariaDB, SQL Server, MongoDB) and a Postgres or DuckDB warehouse only;
  APIs only through Community Sources: an exact pinned version and only Airbyte connectors that
  run without Docker (Incremental from 0.14.0, with backfill only for a one-value date or datetime
  bookmark; pii: works on their tables from 0.13.0; no Heavy Approvals); volume checks cover synced tables in stage and prod only, with no
  lineage-wide incident view; no web app of its own (CLI, Dagster UI, Claude Code); no SSO or user roles.
- Prices as of 2026-12-04, from each vendor's public pricing page: Fivetran Free $0 up to 500,000
  MAR, paid plans quote only; dbt Cloud Developer free, Starter $100 per user per month; Dagster+
  Solo $10 per month plus $0.040 per credit, Starter $100 per month plus $0.035 per credit;
  Hightouch and Monte Carlo quote only; Airbyte Core free to self-host, Cloud Standard from $20 per
  month; Airflow free (Apache 2.0); Astronomer from $0.35 per deployment hour.
- Worked example on the home page (stated assumptions: 1 engineer at $75/hour, hourly 20-step
  Pipeline, 200,000 MAR): adops $470/month (incl. a $20 VM and 6 hours of the owner's time),
  DIY Airbyte + Airflow $940, a hosted Fivetran + dbt Cloud + Dagster+ stack $1,300.40 plus a
  Hightouch quote. A single hosted tool can be cheaper if it is all you need.
- Source: https://github.com/Basiliskin/agentic-data-ops · Package: https://pypi.org/project/adops/
