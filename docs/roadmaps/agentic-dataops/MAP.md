# Map — agentic-dataops

**Goal (vision.md):** ship v1 of `adops`, an Apache-2.0 CLI that scaffolds a Project whose YAML
Pipelines (Sync, dbt Transform, Reverse Sync with Preview) run on Postgres or DuckDB across dev,
stage, prod and Branch Environments, operated by the user's own Assistant through MCP and six Skills,
with Promotion through GitHub Actions.

**As of:** 2026-11-29 · **Ordering:** whatever unblocks the most remaining work comes first; ties go
to whatever closes an open question, then to the earliest visible capability. The user's own order
for the production-readiness themes is kept: freshness alerts (done, h21), OpenTelemetry (done,
h22), then reliable scheduled runs, then the SQL Source family. · **User goal:** none given this run;
the vision is the whole goal.

This file is regenerated on every run. It is a view, not a plan. Only the "Done" rows are fact; every
row marked `candidate` is a current best guess.

## Where the project stands

All 22 horizons are complete and nothing is in flight. Since the last map, horizon 21 added
freshness alerts and a Load Record for every stage/prod run, and horizon 22 added OpenTelemetry
export with a demo Grafana profile, proven end to end in CI. Both shipped to PyPI as adops 0.4.0.
Vision criteria 2 and 6 now have their OTel/Grafana part. What remains for v1: reliability beyond
short trials, more Sources, a plain scaffold with an upgrade path for existing Projects, a prod
approval that works on private repos, a confirmed single-VM production playbook, and two
Assistant-safety questions. Nothing is briefed as the next horizon.

## The ordered path

| # | What | Delivers | Unblocks | Status / Confidence |
|---|---|---|---|---|
| 1–20 | Horizons 1–20 | Everything listed under Done below | — | Done (fact) |
| 21 | Freshness alerts and Load Records | Each Sync table can declare `stale_after`; the Server sends one stale alert and one recovery notice; every stage/prod run records its loads in `adops._adops_load_history` | Volume-anomaly Checks' history; OTel export | Done (horizon 21) |
| 22 | OpenTelemetry export and demo Grafana profile | stage/prod runs send traces, step metrics and masked result-line logs when `OTEL_EXPORTER_OTLP_ENDPOINT` is set; demo `grafana` profile with a collector and dashboard; read back through Grafana in CI | Vision criteria 2 and 6; something for the soak test to measure | Done (horizon 22) |
| 23 | Reliable scheduled runs | A failed scheduled run resumes from its failed Step; Incremental state survives losing `.adops/`; a backfill command; Postgres Servers run more than one Pipeline at a time; a backup/restore playbook; a multi-day soak test with injected faults (Source drop mid-Sync, disk full, reboot) | The soak test h22 deferred; the backup/restore playbook and through it the single-VM playbook (vision 11); a first try of deploy-while-running on DuckDB; a real check of the two h17 overlap questions; what an outside dead-Server monitor must catch | next candidate · likely · user-requested. Two binding decisions PLAN must put to the user: h8's per-run Warehouse lock vs. concurrent Pipelines on Postgres, and h7/h12's "a retry re-runs the whole Pipeline" |
| 24 | SQL Source family plus a connector test harness | MySQL/MariaDB and SQL Server (maybe Oracle) Sources with the same Checks and Breaking Change detection, each proven in its own CI job instead of the shared 20-minute e2e | Settles the h1/h2 e2e-budget questions; MongoDB/REST/CDC (#29) and PyAirbyte reuse the harness; a MySQL Reverse Sync target; vision 10 | candidate · likely · user-requested |
| 25 | Full plain Project scaffold and an upgrade path for existing Projects | Plain `adops init` gives a dbt project and starter Pipelines; an existing Project picks up a new release's Skills, workflows, Server config and `adops==` pin without hand edits | Vision 1; h12/h15/h19 deferred upgrade work; h22's Grafana profile for plain Projects; every release (now 0.4.0) reaching existing Projects; the h1 dbt raw-table and h3 source-test questions; the first-PR red Branch run and early adops-stage discoveries | candidate · possible. **Has the most unblocks of any candidate**; it sits third only so the user's ranking stands. Moving it up is the user's call |
| 26 | Assistant dev-safety and lock-safe reads | The Assistant can't point dev at stage/prod data through a `profiles.yml` under `dbt/`; long dev/Branch runs don't silently hit the MCP timeout; `validate` refuses a stage/prod DuckDB path outside `.adops/`; read-only DuckDB opens take the lock | Both h9 questions; the h20 lock bug (MCP test-connection, non-dev accept-schema); the user-requested read-only `select` tool; vision 7 against the `dbt/` redirect gap | candidate · possible |
| 27 | Volume-anomaly Checks over load history | A stage/prod Pipeline halts when a load's row count is far outside that table's own history | The volume-anomaly Checks h21 and h22 deferred (their row-count history now exists); load history retention | candidate · possible |
| 28 | Promotion and production operations | Rollback command; prod approval on private repos without GitHub Enterprise; confirmed single-VM production playbook; an outside monitor that reports a dead Server; a guard keeping account ids, IPs, tokens and `.env` values out of committed docs | Vision 9 and 11; the dead-Server monitor h21 deferred | candidate · speculative; waits on #23's playbook and soak findings |
| 29 | MongoDB, a generic REST API Source, and CDC Sync | MongoDB (ADR-0017/0018, with its DuckDB Heavy-read check); a SaaS REST API described in YAML; CDC so deleted rows are seen | PyAirbyte (Beyond current visibility); vision 10 beyond SQL databases | candidate · speculative · user-requested; waits on #24's harness |

Numbers 23–29 are positions on this path, not horizon numbers. A PLAN run assigns the real number.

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
- Horizon 21 — freshness alerts and Load Records (5)
- Horizon 22 — OpenTelemetry export and demo Grafana profile; e2e found and fixed a dropped OTLP Content-Type (5)
- Outside a horizon — Promotion proven on real self-hosted runners (2026-11-26/27); adops on PyPI (0.1.0 → 0.4.0)

## Open questions blocking the path

| Question (from blockers.md) | Gates |
|---|---|
| h1/h2: how long and stable is the Docker E2E job, and does it fit the 20-minute budget as Sources are added? | 24 (settles it), 29, PyAirbyte |
| h1: how do dbt models reference dlt's raw tables, and does adops generate `sources.yml`? | 25 |
| h3: DbtTransform reports a dbt source test under the source name, not its table | 25 |
| h9: can `dbt/` hold a `profiles.yml` that redirects dev to stage/prod data? | 26 |
| h9: Claude Code's MCP tool-call timeout versus long dev/Branch runs | 26 |
| h17: first-prod-deploy fingerprint side effects; changed-only deploy vs. scheduled run overlap (previous map: answered by h18/h19) | 23 (soak test confirms) |
| h8: what did first user feedback on Promotion say? | — needs real users, not a horizon |
| h13: how often is a PR's accepted-change record actually exercised in its Branch before merge? | — needs real users, not a horizon |

**Housekeeping for the next PLAN run (MAP does not edit memory):**
- blockers.md still lists as open questions that later work answered: the h2 NOT NULL relaxation
  question (answered by the h2 amendment) and the two h17 questions (settled by h18/h19 decisions
  and the h19 trial). They should be marked `— resolved`.
- Record the user's 2026-11-28 production-readiness order in decisions.md (freshness alerts, OTel,
  reliable scheduled runs, SQL Source family); it lives only in this map's header today.
- The `[open]` discoveries tagged "outside a horizon" (first-PR red Branch run, early adops-stage
  run, disk use of trial VMs, untried DuckDB deploy-while-running) are carried by #23 and #25.

## Beyond current visibility

- **Docker-free Community Sources through PyAirbyte** (vision objective, ADR-0012): waits on #24's
  harness and #29. Its shape past the harness is still vague.
- **More Reverse Sync targets than Postgres** (at least MySQL): becomes cheap once #24 has a MySQL
  test service.
- **How many Sources v1 needs** is unclear: the vision names "Verified Sources" without a list. The
  SQL, Mongo and REST Sources are user-requested, not literal vision items.
- **Honest ceiling on Connectors:** mature tools maintain hundreds of connectors. The SQL family,
  REST API and PyAirbyte together aim at roughly 3★ on the scorecard, not 5★.
- **Analytics Agent:** ADR-0010 defers it to v1.1 (user-requested). **Big-data Warehouse:** deferred
  in ADR-0019.
- **Snowflake, BigQuery, Redshift or a managed cloud service** would need REVISE-VISION first. The
  vision fixes Warehouses to Postgres or DuckDB and keeps adops self-hosted.
- This tail is re-derived on every run and gets sharper as horizons land.
