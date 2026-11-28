# Map — agentic-dataops

**Goal (vision.md):** ship v1 of `adops`, an Apache-2.0 CLI that scaffolds a Project whose YAML
Pipelines (Sync, dbt Transform, Reverse Sync with Preview) run on Postgres or DuckDB across dev,
stage, prod and Branch Environments, operated by the user's own Assistant through MCP and six Skills,
with Promotion through GitHub Actions.

**As of:** 2026-11-28 · **Ordering:** whatever unblocks the most remaining work comes first; ties go
to whatever closes an open question, then to the earliest visible capability. The user's own order
for the production-readiness themes (decisions.md, 2026-11-26) is kept. · **User goal:** none given;
the vision is the whole goal. · **User ordering (2026-11-28):** OTel split out of run
metrics/anomaly Checks and placed right after freshness alerts; then reliable scheduled runs, then
the SQL Source family, both added from a comparison scorecard against mature SaaS tools (Connectors
1★, Reliability 2★).

This file is regenerated on every run. It is a view, not a plan. Only the "Done" rows are fact; every
row marked `candidate` is a current best guess.

## Where the project stands

All 20 horizons are complete and nothing is in flight. Since the last map, horizon 19 added the
real-runner trial of changed-only deploys and the first-run fixes. Horizon 20 proved a DuckDB Server
on AWS with all 7 checks after 2 small fixes. adops is on PyPI as 0.3.3. Nothing is briefed as the
next horizon: `next-horizon-brief.md` still describes horizon 18. Sources are Postgres only today.
What remains for v1 is more Sources (SQL databases, then MongoDB, REST APIs and PyAirbyte), the
plain scaffold and an upgrade path for existing Projects, the OTel/Grafana profile, a prod approval
that works on private repos, and two Assistant-safety questions. Reliability beyond a single short
trial is not yet proven. Freshness alerts lead the user's production-readiness themes.

## The ordered path

| # | What | Delivers | Unblocks | Status / Confidence |
|---|---|---|---|---|
| 1–18 | Horizons 1–18 | Everything listed under Done below | — | Done (fact) |
| 19 | Real-runner trial of changed-only deploys, plus first-run fixes | First push skipped, first PR rebuilds everything, changed-only stage and prod, a failed deploy reruns from the failed Step | — | Done (horizon 19) |
| 20 | DuckDB Server trial on AWS | All 7 checks on one `m7i-flex.large`. Fixed the DuckDB close race after the lock and the dlt leftover load after `kill -9`. Minimum size 2 vCPU / 8 GB / 20 GB | Closed the DuckDB single-writer and type-mapping questions; Mongo can now start | Done (horizon 20) |
| 21 | Freshness alerts | Each table declares how stale it may get. The Server alerts when a table hasn't loaded in time, including when a Schedule silently stops or is paused, and sends a recovery notice | First on the user's production-readiness list; staleness depends only on Schedules since h18; answers the h7 no-Schedule run question. Plan it to record per-run load time and row counts in a form #22 can export, so they aren't recorded twice | candidate · likely · user-requested |
| 22 | OpenTelemetry profile, run metrics and secret-safe spans | Runs export traces and metrics (load time, rows, duration per Step) through a local OTel collector, shown in an optional Grafana compose profile, with tests that no span, metric or log carries a secret value | Vision criteria 2 and 6, which have nothing built yet; the metric history volume-anomaly Checks need as a baseline; gives the soak test in #23 something to measure | candidate · likely · user-requested; placed here by the user 2026-11-28 |
| 23 | Reliable scheduled runs | A failed scheduled run retries from its failed Step, not the whole Pipeline. Incremental state survives losing `.adops/`. A backfill command. Postgres Servers run more than one Pipeline at a time. A backup/restore playbook. A multi-day soak test on the AWS trial machine with injected faults (Source drops mid-Sync, disk full, reboot) | The 2026-11-26 production-readiness items (resume, backfill, more than one run at a time, Incremental cursor restore); reuses horizon 19's forget-fingerprints-before-rerun for retries (Server `dagster.yaml` says today "No resuming"); scorecard Reliability | candidate · possible · user-requested 2026-11-28; DuckDB stays one writer at a time |
| 24 | SQL Source family plus a connector test harness | MySQL/MariaDB and SQL Server (maybe Oracle) as Sources through the same dlt `sql_table` path, with the same Checks and Breaking Change detection, each tested in its own CI job instead of the 20-minute Docker e2e | Scorecard Connectors; settles the h1/h2 e2e budget question for every later Source; MongoDB/REST (#26) and PyAirbyte reuse the harness | candidate · possible · user-requested 2026-11-28 |
| 25 | Assistant dev-safety and lock-safe reads | The Assistant can't point dev at stage/prod data through config under `dbt/`. Long dev/Branch runs don't silently hit the MCP timeout. `validate` refuses a stage/prod DuckDB path outside `.adops/` | h9 `dbt/profiles.yml` and MCP-timeout questions; the h20 known bug of read-only DuckDB opens that take no lock (MCP test-connection, non-dev accept-schema); makes the user-requested read-only `select` tool safe to add | candidate · possible |
| 26 | MongoDB, a generic REST API Source, and CDC Sync | MongoDB (ADR-0017/0018, with its DuckDB Heavy-read check); dlt `rest_api` so a SaaS API is described in YAML, not code; CDC so deleted rows are seen | Vision criterion 10 beyond SQL databases; PyAirbyte (Beyond current visibility) | candidate · speculative · user-requested |
| 27 | Full plain Project scaffold and an upgrade path for existing Projects | Plain `adops init` gives a dbt project and starter Pipelines. An existing Project picks up a new version's Skills, workflows and `adops==` pin without hand edits | Vision criterion 1; h15 and h19 deferred upgrade work; h12 stale-run recovery for old Projects; every release after 0.3.3 reaching existing Projects; the h1 dbt raw-table question, the h3 source-test naming bug, and h19's Transform-first first Branch run | candidate · speculative. Has the most unblocks; it sits low only so the user's ranking stands. Moving it up is the user's call |

Numbers 21–27 are positions on this path, not horizon numbers. A PLAN run assigns the real number.

## Done

- Horizon 1 — demo shop loads end to end via `adops run` (7 phases)
- Horizon 2 — Breaking Changes, `accept-schema`, user-declared Checks (6)
- Horizon 3 — dbt Transform Step and dedicated Sync errors (6)
- Horizon 4 — DuckDB Warehouse runs the demo end to end (6)
- Horizon 5 — Reverse Sync with Preview, stage Environment (7)
- Horizon 6 — Branch Environments with `--branch` and `drop-branch` (7)
- Horizon 7 — Schedules on a Server, run rules, webhook alerts (7)
- Horizon 8 — GitHub Actions Promotion workflows, Warehouse lock, `run --all`, ADR-0016 (6)
- Horizon 9 — Assistant MCP server: run, Preview, validate for dev/Branch only (5)
- Horizon 10 — MCP drop-branch, accept-schema, project view, file tools (5)
- Horizon 11 — Run Logs, read-logs, test-connection (5)
- Horizon 12 — Server recovers runs a crash left running (3)
- Horizon 13 — Breaking Changes accepted through Git records (5)
- Horizon 14 — `accept-schema` writes accepted-change records (7)
- Horizon 15 — six Assistant Skills shipped by `adops init` (5)
- Horizon 16 — stage and prod run locally on a Mac (3)
- Horizon 17 — deploys switch release folders; a held run keeps its folder (5)
- Horizon 18 — deploys rerun only Changed Steps; prod saves fingerprints; Deploy State table (6)
- Horizon 19 — real-runner trial of changed-only deploys plus first-run fixes (4)
- Horizon 20 — DuckDB Server trial on AWS, two small fixes, minimum Server size (2)
- Outside a horizon — Promotion proven on real self-hosted runners (2026-11-26/27); adops on PyPI (0.1.0 → 0.3.3)

## Open questions blocking the path

| Question (from blockers.md) | Gates |
|---|---|
| h7: do runs started right after a version is accepted queue behind scheduled runs, and does a no-Schedule Pipeline run only then? | 21 |
| h9: can `dbt/` hold a `profiles.yml` that redirects dev to stage/prod data? | 25 |
| h9: Claude Code's MCP tool-call timeout versus long dev/Branch runs | 25 |
| h1/h2: how long and stable is the Docker E2E job, and does it fit the 20-minute budget as Sources are added? | 24 (settles it), 26, PyAirbyte |
| h1: how do dbt models reference dlt's raw tables, and does adops generate `sources.yml`? | 27 |
| h3: DbtTransform reports a dbt source test under the source name, not its table | 27 |
| h8: what did first user feedback on Promotion say? | Promotion operations (Beyond current visibility) |
| h13: how often is a PR's accepted-change record actually exercised in its Branch before merge? | — |

**Housekeeping for the next PLAN run (MAP does not edit memory):**
- blockers.md still lists as open several questions that later work answered: the two h17
  questions on first-prod-deploy side effects and deploy/schedule overlap (settled by the h18/h19
  decisions and the h19 trial), and the h1/h2 questions on the Environment model, dbtRunner reuse,
  dbt crash-vs-failure, dbt output leaks, dlt error types, NOT NULL relaxation and the h2 names.
  They should be marked `— resolved`.
- `next-horizon-brief.md` briefs horizon 18, so it is stale.
- Record the user's 2026-11-28 ordering in decisions.md: freshness alerts, OTel, reliable
  scheduled runs, SQL Source family.
- The horizon 20 lines in discoveries.md are not yet marked `[landed]`.

## Beyond current visibility

- **Cut by the 7-candidate cap, in rough order:**
  - Volume-anomaly Checks: halt a Pipeline when a load's row count is far outside its recent
    history; needs #22's metric history.
  - Promotion and production operations: rollback command, a prod approval that works on private
    repos without GitHub Enterprise (vision criterion 9), a guard keeping account ids, IPs, tokens
    and `.env` values out of committed docs, a confirmed single-VM production playbook.
  - Docker-free Community Sources through PyAirbyte (vision objective, ADR-0012): waits on #24's
    harness and #26.
  - More Reverse Sync targets than Postgres (at least MySQL).
- **Known gaps with no theme yet:** a deploy while a run is in progress on DuckDB (not tried), and
  the promotion.md wording that says one machine per Server.
- **Honest ceiling on Connectors:** mature tools maintain hundreds of connectors. The SQL family,
  REST API and PyAirbyte together aim at roughly 3★ on the scorecard, not 5★.
- **Analytics Agent:** ADR-0010 defers it to v1.1 (user-requested). **Big-data Warehouse:** deferred
  in ADR-0019.
- **Snowflake, BigQuery, Redshift or a managed cloud service** would need REVISE-VISION first. The
  vision fixes Warehouses to Postgres or DuckDB and keeps adops self-hosted.
- This tail is re-derived on every run and gets sharper as horizons land.
