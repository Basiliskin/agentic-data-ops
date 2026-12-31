# MAP — agentic-dataops

**Goal (vision.md):** ship v1 of `adops`, an open-source CLI/library that turns YAML Pipelines (Sync, dbt Transform, Reverse Sync) into runs operated by the user's own Assistant — **v1 recorded as reached at horizon 48**; later horizons extend and harden what already works.
**Generated:** 2026-12-30 · **Ordering:** unblocks-the-most-first, ties toward retiring an open question, then the earliest visible capability · **User goal text:** none.
This is a regenerated view, not a plan. Only "Where the project stands" and "Done" are fact; every candidate is a guess until PLAN turns it into a horizon.

## Where the project stands

All 63 horizons are complete and on main. Nothing is in flight or unreleased: adops 0.18.0 is on PyPI. v1 is reached, and the later work the vision names has shipped too. Project memory supports only three more themes, all small or unsettled. No next horizon is briefed.

## The ordered path

| # | What | Delivers | Unblocks | Status / Confidence |
|---|---|---|---|---|
| 1–63 | Horizons 1–63 | See **Done** | — | done — fact |
| 64 | Safe clean-up of leftover Staging Copies | adops shows, and safely removes, hidden staging schemas left by renamed or removed Steps. Today a person runs a query, judges the names and types a `DROP SCHEMA`. | deferrals in h60 and h61; part of the untested README query (h61, h63) | candidate — possible (blocked by: a design that proves a schema is a leftover and not in use; your choice of a command or automatic clean-up) |
| 65 | Automatic guards for releases and upgrade notes | A release refuses to publish unless CI is green on the tagged commit. Tests catch a broken README link or a wrong clean-up query. The outdated ADR-0017 line is fixed. | deferrals in h61 and h63: `release.yml` does not check CI; README wording, SQL and anchors are untested; the ADR-0017 fix | candidate — possible (nothing blocks it; small enough to fold into other work) |
| 66 | Branch slice for heavy Sync Steps | A pull request that changes a heavy Sync Step reads about 100,000 rows, with whole-table Checks marked as skipped. | open question h43; deferrals in h43, h44, h46, h47, h62 | candidate — speculative (blocked by: how a slice fits ADR-0013 Checks, Defer and the Branch re-sync rule; a user who needs it) |

**Why this order:** no remaining theme unlocks many others, so the order is weak. Clean-up is first because the gap is real today, and since 0.17.0 every Full Refresh table of a SQL or MongoDB Source goes through a Staging Copy. The guards are second: ready and small, but insurance, since no bad release has come from the gap. If clean-up goes first, the query to test may change. The Branch slice is last: its rules are unsettled, partial data can hide real problems, and nobody has asked for it.

## Done

- **h1** (2026-11-18) — 7 phases, 1 amendment, 0 overrides — demo shop loads end-to-end via adops run; Docker E2E job in CI (no PR run yet)
- **h2** (2026-11-18) — 6 phases | 2 amendments (accept-schema relaxes dropped NOT NULL columns; demo seed email nullable) | 0 overrides
- **h3** (2026-11-18) — 6 phases | 1 amendment — dbt Transform Step, dbt tests as Checks, empty Source table Check, fixed Source/Warehouse unreachable and load-failed errors, dlt output silenced
- **h4** (2026-11-19) — 6 phases | 1 amendment — DuckDB Warehouse kind, kind read from settings, dlt[duckdb] + dbt-duckdb at runtime, demo E2E passes on Postgres and DuckDB in one stack (92s)
- **h5** (2026-11-19) — 7 phases | 1 amendment — Reverse Sync + Preview (writes only in stage/prod), per-Environment dlt state, demo stage Environment; E2E passes on Postgres and DuckDB (110s)
- **h6** (2026-11-20) — 7 phases | 1 amendment — Branch Environments: run --branch defers unchanged Steps to stage by Step Fingerprint into br_<branch>__ schemas, drop-branch; E2E passes on…
- **h7** (2026-11-21) — 7 phases — Schedules, run rules, Server profile, webhook alerts, Server E2E on both Warehouses
- **h8** (2026-11-21) — 6 phases — run --all, Warehouse lock, PR/stage/prod workflows, Promotion setup guide + ADR-0016; 2 amendments, 0 overrides
- **h9** (2026-11-21) — 5 phases (run/preview/validate MCP tools for dev and Branch Environments only, shared-DB refusal, adops mcp over stdio, demo shop_dev, .mcp.json); 0 amendments, 0…
- **h10** (2026-11-21) — 5 phases (MCP drop_branch, accept_schema, project_view, list/read/edit file tools)
- **h11** (2026-11-22) — 5 phases (Run Log store, Run Logs from CLI/MCP runs, read-logs, connection check, test-connection MCP tool)
- **h12** (2026-11-22) — 3 phases, 1 amendment — Server stale-run recovery: adops server-recover before dagster-daemon, run_monitoring on, one stale-run webhook alert; crash E2E green on…
- **h13** (2026-11-22) — 5 phases, 1 amendment — ADR-0015 accepted-change records: domain + cover(), applied in stage/prod/Branch Sync Steps, _adops_applied_records per Environment, loaded in…
- **h14** (2026-11-23) — 7 phases; accept-schema writes the record in dev, other --env read-only record only, CLI --branch under stage lock, MCP returns record_path, demo E2E uses the dev…
- **h15** (2026-11-23) — 5 phases; 1 amendment (adops-share makes the starting commit on main), 0 overrides
- **h16** (2026-11-23) — 3 phases | demo prod Environment, prod isolation E2E, Mac stage/prod guide (OrbStack trial passed; Linux-only rule narrowed to DuckDB Servers)
- **h17** (2026-11-27) — 5 phases | 1 amendment (e2e Run Log evidence → Dagster step metadata, scheduled runs write no Run Log) | deploys switch release folders; held run keeps its folder (e2e)
- **h18** (2026-11-27) — 6 phases done; 1 amendment, 0 overrides; stage and prod deploys run `adops run --all --changed`, rerunning only Changed Steps
- **h19** (2026-11-28) — 4 phases | 1 amendment | real-runner trial passed: first push skipped, first PR full rebuild, changed-only stage+prod, failed-then-fixed reran from failed Step
- **h20** (2026-11-28) — 2 phases | 0 amendments | DuckDB Server on AWS: all 7 checks passed after 2 small fixes (DuckDB close race after flock, dlt leftover load after kill -9); min size 2…
- **h21** (2026-11-29) — 5 phases | 1 amendment (phase 5: CI e2e split into 2 matrix jobs) | 0 overrides
- **h22** (2026-11-29) — 5 phases, 2 amendments, 0 overrides; OTel export proven end to end in CI (0b7b70e)
- **h23** (2026-11-30) — 5 phases | 1 amendment (restore puts .env back first) | retry resumes at the Failed Step, Incremental state survives losing .adops/ on Postgres, backup/restore…
- **h24** (2026-11-30) — 5 phases | 2 amendments (dbt Lock doc moved to phase 3; rewind without extract_state) | per-Pipeline locks + Run Slots on Postgres, dbt Lock, adops backfill; soak…
- **h25** (2026-12-02) — , 5 phases, 3 amendments, 1 override (24 h soak) — soak record in promotion.md; 3 big bugs deferred: killed CLI run left STARTED, no Dagster retention, Warehouse…
- **h26** (2026-12-02) — , 6 phases, 2 amendments, 1 override (switch e2e: plain switch does not reproduce the soak bug) — run liveness, History Purge, Warehouse Identity; uncommitted phases 4-6
- **h27** (2026-12-02) — 5 phases, 0 amendments, 0 overrides; MySQL/MariaDB + SQL Server Sources, Connector Test Suite + 3 Connector Jobs (44-52 s); branch h27-sql-sources, draft PR #2, not…
- **h28** (2026-12-03) — 6 phases, 0 amendments, 0 overrides | plain scaffold (starter Pipeline, dbt, Sync example, grafana) + adops upgrade (owned files, Pin, compose Server blocks)
- **h29** (2026-12-03) — 7 phases (Identifier Guard, Heartbeat, Disk Alert, Deploy State clear, server-rollback, rollback workflow, AWS-proven single-VM playbook); 0 amendments, 0 overrides
- **h30** (2026-12-04) — 7 phases (1 replan to rev 1 after trial 1; 0 amendments, 0 overrides); headless >2 min dev run polled via run_status to success
- **h31** (2026-12-04) — 5 phases (1 amendment, 0 overrides); site live on GitHub Pages, adops 0.8.1 on PyPI with Homepage/Documentation links to it
- **h32** (2026-12-04) — 6 phases, 1 amendment; run --all dependency order, stale load drop, unstamped folder move-aside; h24 Postgres tests found+fixed first-load race and empty full-refresh…
- **h33** (2026-12-05) — 6 phases; volume_anomaly halts stage/prod Sync tables on spikes/drops vs load history (ADR-0021); Postgres Server e2e proves halt (local 8/8, CI not yet run)
- **h34** (2026-12-05) — 6/6 phases (Environment Warehouse port; old build_* shims and copied fakes gone), 1 amendment; unit gate 100%; uncommitted, CI e2e not yet run
- **h35** (2026-12-05) — 6/6 phases (run lifecycle + run --all in application/; interface thin adapters); unit gate 100%; pushed 4ff6032, CI 47563033621 green first run
- **h36** (2026-12-06) — 4 phases, 0 amendments, 0 overrides; five adops-schema stores merged into adops_store.py; pushed 7f19107, CI green
- **h37** (2026-12-06) — 6 phases, 2 amendments, 0 overrides; MongoDB Source (Full Refresh) + connector-mongo CI job; on branch h37-mongodb-source, draft PR #3, CI run 47661307602 green
- **h38** (2026-12-06) — 6/6 phases (Incremental Mongo Syncs: cursor_field_present, $gte read + merge on _id, Mongo backfill, connector cases, docs); 0 amendments, 0 overrides
- **h39** (2026-12-07) — 3 phases; adops 0.9.0 on PyPI from tag v0.9.0 (55ec3ae), ci 47848933460 green, release run 47852762355 (attempt 2 after PyPI upload outage)
- **h40** (2026-12-08) — 8 phases (2 replans, 1 amendment); pii: drop/hash/keep before load, reloads on accepted/tightened pii, ADR-0022; draft PR #5 CI green, not merged, no release
- **h41** (2026-12-09) — 7 phases (1 amendment); pii: {redact: [rules]}, pii_rules + Built-in Rules, 0.1 s Rule Time Limit, reload on any redaction change, ADR-0023; draft PR #6 CI green, not…
- **h42** (2026-12-09) — 5 phases (3 amendments); counts-only Sampled PII Warning, SQL + Mongo main/Child, first 1,000 rows, Built-in Rules; ADR-0022/0023 amended; draft PR #7 CI green, not…
- **h43** (2026-12-10) — 6 phases | 2 amendments | heavy: approval, Source-statistics size check, Heavy Read Slot, warn-only notes; branch h43-heavy-reads-approval (a45a90b), draft PR #8 CI…
- **h44** (2026-12-11) — 6/6 phases done, 2 amendments, 0 overrides; heavy Full Refresh via Staging Copy + Swap, Free-Space Check, Mongo Batches; draft PR #9 CI green, not merged
- **h45** (2026-12-11) — 3 phases; adops 0.10.0 on PyPI from tag v0.10.0 (da51fd4), ci 48809018617 green, release run 48812218149 (first attempt)
- **h46** (2026-12-12) — 6 phases, no amendments or overrides; merged to main as 8b379f2 (PR #10), CI green
- **h47** (2026-12-13) — 3 phases, no amendments or overrides; adops 0.11.0 on PyPI, tag v0.11.0 on cb10061; ci 49080588071, pages 49080587994, release 49082274391 green
- **h48** (2026-12-14) — 7 phases, 2 amendments, 0 overrides; connector-community suite green on draft PR #11 (8bc5f6c)
- **h49** (2026-12-14) — 3 phases, 0 amendments, 0 overrides; adops 0.12.0 on PyPI from tag v0.12.0 on ce486aa (ci 49287659412, pages 49287659419, release 49291561986 green)
- **h50** (2026-12-18) — 4 phases, 0 amendments, 0 overrides; pii: drop/hash/keep/redact on Community tables, merged to main as 7d24aae (PR #12), CI green
- **h51** (2026-12-18) — 2 phases, 0 amendments, 0 overrides; adops 0.13.0 on PyPI from tag v0.13.0 on 7c2e0c1 (ci 50339064232, pages 50339064211, release 50342566986); llms.txt wording fix pushed as 5d0d1b1
- **h52** (2026-12-19) — 3 phases, 0 amendments, 0 overrides; Community key retype reloads drop-first; connector-proved; since merged, released in 0.14.0
- **h53** (2026-12-21) — 6/6 phases (Community Incremental + backfill via Connector Bookmark), 1 amendment; since merged, released in 0.14.0
- **h54** (2026-12-22) — 2 phases; 0.14.0 on PyPI, tag v0.14.0 on 261cee8, ci 50874275509 + pages 50874275217 + release 50973631402 green first run
- **h55** (2026-12-24) — 3 phases, 1 amendment | branch h55-warehouse-switch-heavy-reads (198f1b2 code + 2322c51 docs), PR #16 merged to main 79b67e2 (CI green); no release
- **h56** (2026-12-25) — 2 phases; 0.15.0 on PyPI, tag v0.15.0 on 9204857, ci 51735186347 + pages 51735186585 + release 51737490440 green first run
- **h57** (2026-12-25) — 5 phases | dlt_sync.py split 1,202 -> 486 lines into 6 modules; PR #17 merged to main cf0f3d2, CI green, no release
- **h58** (2026-12-26) — 5 phases | 2 amendments, 1 Rethink redone | Staging Copy faults fixed and proved on real Sources; PR #18 merged to main 2c72fc9, CI green, no release
- **h59** (2026-12-26) — 2 phases | 0.16.0 released (h57 + h58): tag v0.16.0 on 85ea42f, ci 51975990798, pages 51975990854, release 51978556217 green first run
- **h60** (2026-12-27) — 6 phases | small Full Refresh tables keep yesterday's rows; PR #19 merged to main ef061c8, all 8 CI jobs green first run (52080965043); no release
- **h61** (2026-12-28) — 2 phases | 0.17.0 released (h60): tag v0.17.0 on 7a7782d, ci 52157938989, pages 52157939019, release 52239614627 green first run
- **h62** (2026-12-28) — 3 phases | one-row check before a SQL Sync, only usable cursor indexes count; PR #20 merged to main f8b8e25, CI green
- **h63** (2026-12-30) — 2 phases | 0.18.0 released (h62): tag v0.18.0 on f2704a8, ci 52729997873, pages 52729997773, release 52751090416 green first run

## Open questions blocking the path

- *How do 100,000 sampled rows fit the Built-in Checks, Defer and the Branch re-sync rule?* (h43) → gates **#66**
- *Accuracy of the disk-space multiplier* (h44), *wall-clock test asserts* (h45), *float and decimal hashes that do not join* (h50) → no candidate; known limits until someone meets them.
- Twelve other open lines in `blockers.md` look answered by later horizons but are not marked resolved: three from h37, seven from h43, the DuckDB lock line from h44, and the file-split line from h50. This was judged from the recorded decisions, not re-tested. The weakest match is the h37 line about stale-load replay for MongoDB. It is housekeeping for the next PLAN run.

## Beyond current visibility

- Past these three themes the direction is unclear. No user feedback is recorded, and GitHub has no open issues or pull requests (checked 2026-12-30), so a longer list would be padding. The most useful input is a new goal, or feedback from someone running adops on real data. It could outrank all three.
- Needs you to change a recorded decision first: publishing the site only after PyPI has the new version (h31 chose deploy on every push to main; the site was ahead by about 2 hours for 0.18.0 and 11 hours for 0.17.0), and stopping `accept-schema` on one MongoDB table from replaying a neighbour's leftover rows (h60 kept it as a documented gap).
- Waiting for a request: throttling heavy reads, a separate DuckDB staging file, file Sources, CDC, secret stores, a big-data Warehouse (ADR-0019), the Analytics Agent (ADR-0010).
- This tail is re-derived on every MAP run and gets sharper as horizons land.
