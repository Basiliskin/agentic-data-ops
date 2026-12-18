# MAP — agentic-dataops

**Goal (vision.md):** ship v1 of `adops`, an open-source CLI/library that scaffolds YAML Pipelines (dlt Sync for Verified Sources, exact-pinned Airbyte connectors for Docker-free Community Sources, dbt Transform, Reverse Sync) compiled to Dagster and operated by the user's own Assistant — **v1 recorded as reached at horizon 48**; later horizons extend and harden what already works.
**Generated:** 2026-12-18 · **Ordering:** unblocks-the-most-first, ties toward retiring an open question, then the earliest visible capability · **User goal text:** none.
This is a regenerated view, not a plan. Only "Where the project stands" and "Done" are fact; every candidate is a guess until PLAN turns it into a horizon.

## Where the project stands

All 49 horizons are complete and on main; nothing is in flight, and nothing on main is unreleased (adops 0.12.0 is on PyPI). v1 is reached. What remains is the vision's post-v1 clause: Community Sources still lack pii: and Incremental Syncs, and a few heavy-read and load-safety gaps from horizons 43–44 are open. `next-horizon-brief.md` was written by horizon 44 planning and is stale, so there is no briefed next horizon.

## The ordered path

| # | What | Delivers | Unblocks | Status / Confidence |
|---|---|---|---|---|
| 1–49 | Horizons 1–49 | See **Done** | — | done — fact |
| 50 | Personal-data protection for Community tables | A user can mark Community Source columns pii: drop/hash/keep/redact and get the Sampled PII Warning on them, exactly as on SQL and Mongo tables, instead of validate refusing pii: there. | h48 deferral; h40 deferral: PII support for the Community/Airbyte Source kind 'when it is built'; h41 deferral: redact for Community (then PyAirbyte) Sources; h42 deferral: sampling for Sources not yet built; h48 deferral | candidate — likely |
| 51 | Incremental Syncs and backfill for Community tables | A Community stream (including a YAML-manifest HTTP API) syncs only new rows by cursor, merges by primary key, and can be rewound with adops backfill, instead of being Full Refresh only. | h48 deferral: Incremental Sync, cursors and adops backfill for Community tables; h49 deferral: new Community Source features (Incremental, PK retype guidance); open blocker h48; h48 deferral | candidate — possible |
| 52 | Judge Warehouse Switch reloads as Heavy Reads and fix heavy-read wording conflicts | A Warehouse Switch that rereads big tables whole gets the same heavy: approval, stop/alert and Staging Copy treatment as other big reloads, and the GLOSSARY and ADR-0018 stop describing behaviour adops does not have. | unlanded discovery h44; binding decision h43; unlanded discovery h44: 'conflict: GLOSSARY says unplanned big Incrementals are batched'; unlanded discovery h44 | candidate — possible |
| 53 | Keep Yesterday's Table for every replace load | A light Full Refresh table whose Checks fail keeps yesterday's rows instead of being emptied or half-replaced, as heavy tables already do through the Staging Copy and Swap. | open blocker h44; open blocker h44; h44 deferral; h46 deferral: moving pii reloads to the Staging Copy and Swap | candidate — possible (blocked by: binding decision h44 'pii reloads keep drop-first' — the pii-reload half needs the user to supersede it) |
| 54 | Deepen the dlt Sync load path before it grows further | The Sync load module, which every Source kind now passes through, is split along its real seams so the next Source-kind and load-path changes touch one small piece instead of one very large file. | h44 deferral; lowers the cost of the Community PII, Community Incremental and Keep Yesterday's Table themes, which all change the same load path | candidate — speculative |
| 55 | Branch slice for heavy Sync Steps | A pull request that changes a heavy Sync Step reads a bounded slice of the table in its Branch Environment, with whole-table Checks marked skipped for a partial read, instead of a full heavy read or a stop. | open blocker h43; h43, h44, h46, h47 deferrals of the Branch slice | candidate — speculative (blocked by: open blocker h43 on reconciling the slice with ADR-0013 Checks and the ADR-0022 keep-column Branch re-sync) |
| 56 | Mongo cursor-index accuracy | Only ascending/descending indexes led by the cursor count as a cursor index for Mongo, so a hashed or text index no longer hides a missing-index note and a full-scan match count. | open blocker h43 | candidate — speculative |

**Why this order:** With 0.12.0 published and nothing unreleased, the largest pile of live carry-forward is what h48 deferred for Community Sources, and PII comes first because it closes deferrals from four horizons (h40, h41, h42, h48) on machinery already proven for SQL and Mongo. Community Incremental follows: it is the other h48 deferral, absorbs the old REST API Source idea, and makes the open primary-key retype question matter, but Airbyte state versus adops cursor rules is unexplored. Judging Warehouse Switch reloads as Heavy Reads ranks third because the shipped code contradicts a binding h43 decision and two docs describe behaviour that does not exist; it is small and retires three unlanded conflicts. Keep Yesterday's Table retires two open h44 questions, but its pii-reload half contradicts the binding h44 'pii reloads keep drop-first' decision and needs the user to supersede it. The dlt Sync load-path deepening was deferred by h44 as its own horizon and lowers the cost of positions 1, 2 and 4; it is placed after them because it shows nothing to users, though a PLAN run may pull it earlier. The Branch slice and Mongo cursor-index accuracy each retire one open question with no demand behind them. Not candidates: guarded heavy reads for Community Sources (no Source statistics, so every size is 'unknown', which h46 keeps as a note only, little to gain), the h45 wall-clock asserts (the user chose three times, in h45, h47 and h49, to leave them; only a real CI flake should reopen it), throttling, salt rotation, Oracle and non-Postgres Reverse Sync targets (no demand since they were deferred), Docker-based Airbyte connectors (ruled out by ADR-0004/ADR-0012), and the Analytics Agent (ADR-0010, v1.1). Closing the answered h37 and h43 blockers and refreshing the stale next-horizon brief is housekeeping, not a horizon.

**Conflict to note:** the pii-reload half of "Keep Yesterday's Table for every replace load" contradicts the binding h44 decision "pii reloads keep drop-first"; that half needs the user to supersede it.

**New since the last map:** Warehouse Switch reloads are not judged as Heavy Reads. `ReadKind.RELOAD_WAREHOUSE_SWITCH` exists only in `src/adops/domain/heavy_read.py` (checked 2026-12-18), so the binding h43 decision that Switch reloads need heavy: approval is not enforced. Splitting `dlt_sync.py` (now 1,167 lines) is back as a candidate.

**Dropped since the last map:** release 0.12.0 (done as h49); guarded heavy reads for Community Sources (no Source statistics, so every size is 'unknown', which h46 keeps as a note only).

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

## Open questions blocking the path

- *A Community primary-key retype whose values cannot convert still fails with "load failed"* (h48) → gates **Incremental Syncs and backfill for Community tables**
- *Cost of routing light replace tables through Staging Copy + Swap; failed heavy pii reload leaves the table missing* (h44, 2 questions) → gates **Keep Yesterday's Table for every replace load**
- *How the 100,000-row slice fits ADR-0013 Checks, Defer and the keep-column Branch re-sync* (h43) → gates **Branch slice for heavy Sync Steps**
- *Should Mongo cursor_indexed count only ascending/descending keys?* (h43) → gates **Mongo cursor-index accuracy**
- *Free-Space multiplier accuracy, DuckDB flock during heavy loads, COUNT(*) vs statistics estimate* (h44, 3 questions) → no candidate; reopen only if measurements show they hurt
- *Loosen wall-clock asserts if they flake on CI* (h45) → no candidate; the user chose three times to leave them until a real flake
- The h37 and several h43 questions in blockers.md were answered by later horizons (h38, h44) but are not marked resolved — housekeeping for the next PLAN run, not a horizon.

## Beyond current visibility

- v1 was recorded as reached at horizon 48, and all twelve success items hold, so no v1 work remains. What is left is the vision's post-v1 clause: extend and harden what already works. The clearest gap is that Community Sources are less capable than the other Sources (no pii:, no Incremental), then a few consistency and hardening questions from h43–h44. Past these seven themes memory holds no evidenced direction; new Warehouses, Reverse Sync to SaaS, CDC and the Analytics Agent are deferred by binding ADRs or have no user demand, so the longer tail needs a fresh user goal or real user feedback.
- Not candidates (deferred by binding ADRs or no demand): heavy-read throttling, salt rotation, Oracle and non-Postgres Reverse Sync targets, Docker-based Airbyte connectors (ADR-0004/0012), the Analytics Agent (ADR-0010, v1.1).
- This tail is re-derived on every MAP run and gets sharper as horizons land.
