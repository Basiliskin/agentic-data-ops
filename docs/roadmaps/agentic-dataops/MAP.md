# Map — agentic-dataops

**Goal (vision.md):** ship v1 of `adops`, an Apache-2.0 CLI that scaffolds a Project whose YAML
Pipelines (Sync, dbt Transform, Reverse Sync with Preview) run on Postgres or DuckDB across dev,
stage, prod and Branch Environments, operated by the user's own Assistant through MCP and six Skills,
with Promotion through GitHub Actions.

**As of:** 2026-12-03 · **Ordering:** the work that unblocks the most remaining work comes first.
Ties go to the work that closes an open question, then to the earliest visible capability. ·
**User goal:** none given this run, so the vision is the whole goal.

This file is regenerated on every run. It is a view, not a plan. Only the "Done" rows are fact; every
row marked `candidate` is a current best guess.

## Where the project stands

All 28 horizons are complete and nothing is in flight. Since the last map:
- Horizons 23–26 made scheduled runs reliable, ran a 24 h fault-injection soak on AWS, and fixed the
  three bugs the soak found.
- Horizon 27 added MySQL/MariaDB and SQL Server Sources.
- Horizon 28 gave plain Projects a full scaffold and added `adops upgrade`.
- All of it is on PyPI, up to adops 0.7.0.

What remains for v1:
- a confirmed single-VM production playbook with outside monitoring and rollback (criterion 11);
- closing the `dbt/profiles.yml` hole in the Assistant's dev-only boundary (criterion 7);
- a few run-correctness leftovers from the soak;
- the PyAirbyte half of the vision, which has no code yet.

Nothing is briefed as the next horizon.

## The ordered path

| # | What | Delivers | Unblocks | Status / Confidence |
|---|---|---|---|---|
| 1–22 | Horizons 1–22 | Everything listed under Done below | — | Done (fact) |
| 23 | Retry resume, Incremental state, backup playbook | A Server Retry resumes at the Failed Step; Incremental state survives losing `.adops/`; a backup/restore playbook | Parallel runs, soak | Done (fact) |
| 24 | Parallel Pipelines and backfill | Per-Pipeline locks and Run Slots on Postgres, dbt Lock, `adops backfill` | Soak | Done (fact) |
| 25 | 24 h soak on AWS | Fault Script + Invariant Checker; soak record; 3 big bugs found | Horizon 26 | Done (fact, 1 override: 24 h instead of 48 h) |
| 26 | Soak bug fixes | Run Liveness Lock + Dead Run Sensor, History Purge, Warehouse Identity | — | Done (fact, 1 override) |
| 27 | SQL Source family | MySQL/MariaDB and SQL Server Sources; Connector Test Suite in its own CI jobs | Mongo/REST/PyAirbyte harness | Done (fact) |
| 28 | Plain scaffold and `adops upgrade` | Starter Pipeline, dbt, dev warehouse, Sync example, grafana profile; upgrade of owned files, Pin and compose Server services | Later releases reach existing Projects | Done (fact) |
| 29 | Production operations for a single-VM Server | Confirmed single-VM playbook; an outside monitor that reports a dead Server or a filling disk; a prod rollback command; a guard keeping hostnames, IPs, account ids and `.env` values out of committed docs | h21/h23/h25 dead-Server monitor, h23 rollback, h25 secrets-in-docs hook, h26 disk alert, backup-command decision, vision criterion 11 | candidate — likely |
| 30 | Assistant dev-safety and lock-safe reads | The Assistant can't point dev at stage/prod data through a `dbt/` profiles file; long dev/Branch runs don't silently pass the tool-call timeout; read-only DuckDB checks don't collide with a running file holder | Open blockers h9 ×2, h28 deferral, h20 DuckDB read-only opens and path check, vision criterion 7 | candidate — likely |
| 31 | Run-correctness gaps the soak left behind | `run --all` orders Pipelines whose Transform needs another Pipeline's tables; upgrade + Warehouse switch and a pending dlt package across a release switch no longer break the first Sync | h26 deferral (real deploy failure), open blockers h26 and h24 ×3 | candidate — possible |
| 32 | Volume-anomaly Checks over load history | A stage/prod Pipeline halts when a load's row count is far outside that table's history | h21/h22 deferrals, load-history retention | candidate — possible |
| 33 | MongoDB Source, then a REST API Source and CDC Sync | Mongo per ADR-0017/0018, then a YAML-described REST API and deletes through CDC, each in the Connector Test Suite | h27 deferral, Heavy-read tuning | candidate — speculative |
| 34 | Docker-free Community Sources through PyAirbyte | Airbyte Community Sources behind the same Sync port and Checks | The vision's PyAirbyte objective (no code yet), criterion 10 | candidate — speculative |

Numbers 29–34 are positions on this path, not horizon numbers. A PLAN run assigns the real number.

## Done

- Horizon 1: demo shop loads end to end via `adops run` (7 phases)
- Horizon 2: Breaking Changes, `accept-schema`, user-declared Checks (6)
- Horizon 3: dbt Transform Step and dedicated Sync errors (6)
- Horizon 4: DuckDB Warehouse runs the demo end to end (6)
- Horizon 5: Reverse Sync with Preview, stage Environment (7)
- Horizon 6: Branch Environments with `--branch` and `drop-branch` (7)
- Horizon 7: Schedules on a Server, run rules, webhook alerts (7)
- Horizon 8: GitHub Actions Promotion workflows, Warehouse lock, `run --all`, ADR-0016 (6)
- Horizon 9: Assistant MCP server; run, Preview and validate for dev/Branch only (5)
- Horizon 10: MCP drop-branch, accept-schema, project view, file tools (5)
- Horizon 11: Run Logs, read-logs, test-connection (5)
- Horizon 12: Server recovers runs a crash left running (3)
- Horizon 13: Breaking Changes accepted through Git records (5)
- Horizon 14: `accept-schema` writes accepted-change records (7)
- Horizon 15: six Assistant Skills shipped by `adops init` (5)
- Horizon 16: stage and prod run locally on a Mac (3)
- Horizon 17: deploys switch release folders; a held run keeps its folder (5)
- Horizon 18: deploys rerun only Changed Steps; prod saves fingerprints (6)
- Horizon 19: real-runner trial of changed-only deploys plus first-run fixes (4)
- Horizon 20: DuckDB Server trial on AWS, minimum Server size (2)
- Horizon 21: freshness alerts and Load Records (5)
- Horizon 22: OpenTelemetry export and demo Grafana profile (5)
- Horizon 23: Server Retry resumes at the Failed Step; backup/restore playbook (5)
- Horizon 24: parallel Pipelines on Postgres, dbt Lock, `adops backfill` (5)
- Horizon 25: 24 h fault-injection soak on AWS (5, 1 override)
- Horizon 26: run liveness, History Purge, Warehouse Identity (6, 1 override)
- Horizon 27: MySQL/MariaDB and SQL Server Sources, Connector Test Suite (5)
- Horizon 28: plain Project scaffold and `adops upgrade` (6)
- Outside a horizon: Promotion proven on real self-hosted runners; adops on PyPI (0.1.0 → 0.7.0)

## Open questions blocking the path

| Question (from blockers.md) | Gates |
|---|---|
| h9: can `dbt/` hold a `profiles.yml` that redirects dev to stage/prod data? | 30 |
| h9: Claude Code's MCP tool-call timeout versus long dev/Branch runs | 30 |
| h26: upgrade + Warehouse switch in one step adopts an unstamped `.adops/dlt/<env>`, so a pending package can break the first Sync | 31 |
| h24: a killed load's pending dlt package across a release switch (the soak tried it only within one release) | 31 |
| h24: a Sync of Pipeline B's raw tables while Pipeline A's Transform reads them (the dbt Lock covers only Transforms) | 31 |
| h24: two brand-new Pipelines loading into one fresh `raw_<source>` at the same moment (0 races in the soak, never forced) | 31 |
| h24: a dbt build near 30 min pushing other Transforms into TransformBusyError (0 in 24 h, never forced) | 31 |
| h8: what did first user feedback on Promotion say? | needs real users, not a horizon |
| h13: how often is a PR's accepted-change record exercised in its Branch before merge? | needs real users, not a horizon |

**Housekeeping for the next PLAN run (MAP does not edit memory):** blockers.md lists as open 17 questions
that finished work already answers. Mark them `— resolved`:
- the h1/h2 e2e-budget questions: answered by the h21 matrix split and h27's separate Connector Jobs;
- the h2 NOT NULL question: answered by the h2 amendment;
- both h17 deploy questions: settled by h18/h19 and soak Faults 6–7;
- both h23 questions: answered by soak Faults and the DuckDB deploy-while-running session;
- nine h24 questions about state restore, reboot in retry, backfill overlap, backup under load,
  memory/disk, deploy-while-running and the h17 overlaps: answered by the soak and h26;
- the h24 pending-package question: answered within one release; the release-switch case moves to #31;
- the h24 dbt Lock wait question: partly answered (0 TransformBusyError in 24 h); the rest moves to #31.

The `[open]` discovery about the first-PR red Branch run was resolved in h19 but is still marked `[open]`.

## Beyond current visibility

- **How many Sources v1 needs** is unclear. Criterion 10 says "every Verified Source passes the E2E
  suite", but the vision never lists them. How much of #33/#34 (and Oracle) v1 needs is the user's
  call. The answer may also call for a REVISE-VISION run.
- **Dropped for now:** MySQL/SQL Server as Reverse Sync targets, Oracle, a retry-delay setting, and an
  `adops backup` command. Nothing in memory asks for them now, and backup-under-load passed with the
  playbook alone.
- **Analytics Agent** is deferred to v1.1 by ADR-0010. The **big-data Warehouse** is deferred by ADR-0019.
- **Snowflake, BigQuery, Redshift or a managed cloud service** would need REVISE-VISION first.
- This tail is re-derived on every run and gets sharper as horizons land.
