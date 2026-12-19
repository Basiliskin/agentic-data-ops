# MAP — agentic-dataops

**Goal (vision.md):** ship v1 of `adops`, an open-source CLI/library that scaffolds YAML Pipelines (dlt Sync for Verified Sources, exact-pinned Airbyte connectors for Docker-free Community Sources, dbt Transform, Reverse Sync) compiled to Dagster and operated by the user's own Assistant — **v1 recorded as reached at horizon 48**; later horizons extend and harden what already works.
**Generated:** 2026-12-19 · **Ordering:** unblocks-the-most-first, ties toward retiring an open question, then the earliest visible capability · **User goal text:** none.
This is a regenerated view, not a plan. Only "Where the project stands" and "Done" are fact; every candidate is a guess until PLAN turns it into a horizon.

## Where the project stands

All 51 horizons are complete and on main; nothing is in flight, and nothing on main is unreleased (adops 0.13.0 is on PyPI, with pii: on Community tables). v1 is reached. What remains is post-v1 hardening: Community Sources are still Full Refresh only, Warehouse Switch reloads are not judged as Heavy Reads although a binding decision says they must be, and a failed load can still leave a light table empty. `next-horizon-brief.md` briefed the 0.13.0 release, which is now done, so no next horizon is briefed.

## The ordered path

| # | What | Delivers | Unblocks | Status / Confidence |
|---|---|---|---|---|
| 1–51 | Horizons 1–51 | See **Done** | — | done — fact |
| 52 | Guide or refuse a Community primary-key retype that cannot convert | When a Community Source changes a primary key's type and the old values cannot convert, accept-schema refuses or explains it plainly instead of the run ending in a bare "load failed". | open blockers h48 and h50 on the retype; the gate in front of Community Incremental; h50 deferral of the retype fix | candidate — likely |
| 53 | Incremental Syncs and backfill for Community tables | A Community stream (including a YAML-manifest HTTP API) syncs only new rows, merges by primary key and can be rewound with adops backfill, instead of always reading the whole stream. | h48/h50/h51 deferrals of Community Incremental; open h50 questions on the state model, pii reloads of Incremental tables and connector-community CI time | candidate — possible (blocked by: the retype item above; your choice of state model — Airbyte STATE, an adops cursor, or both — and whether these tables stay unjudged for heavy reads; a spike on a real stream with STATE first) |
| 54 | Treat Warehouse Switch reloads as Heavy Reads and make the docs match the code | A Warehouse Switch that rereads big tables whole gets heavy: approval, stop/alert and the Staging Copy like other big reloads, and GLOSSARY, ADR-0018 and the older ADRs that still mention PyAirbyte stop describing behaviour adops does not have. | binding h43 decision (Switch reloads need heavy: approval — today the reload kind is defined but never produced); h44 GLOSSARY conflict; h50/h51 deferrals of the stale ADR rewrite | candidate — possible |
| 55 | Split the dlt Sync load path along its real seams | The load module every Source kind passes through is broken into smaller pieces, so the next load-path change touches one small piece instead of a 1,177-line file. | lowers the cost of #53, #54 and #56, which change the same load path; the h50 question on whether to split first | candidate — speculative |
| 56 | Keep Yesterday's Table for light Full Refresh loads | A light Full Refresh table whose Checks fail keeps yesterday's rows instead of being emptied or half-replaced, as heavy tables already do. | two open h44 blockers; h50 deferral of Staging Copy for pii reloads | candidate — speculative (blocked by: binding h44 and h50 "pii reloads keep drop-first" decisions — only the light-table half can be planned without you superseding them) |
| 57 | Count only ascending or descending Mongo indexes as a cursor index | A hashed or text index led by the cursor no longer hides the missing-index note and the full-scan match count. | open blocker h43 on Mongo cursor_indexed | candidate — speculative |
| 58 | Branch slice for heavy Sync Steps | A pull request that changes a heavy Sync Step reads a bounded slice in its Branch Environment, with whole-table Checks marked skipped, instead of a full heavy read or a stop. | h43, h44, h46, h47 deferrals of the Branch slice | candidate — speculative (blocked by: open h43 question on how the slice fits ADR-0013 Checks, Defer and the ADR-0022 keep-column Branch re-sync) |

**Why this order:** The Community primary-key retype fix comes first: it is small, retires two open blockers (h48, h50), and the last map named it as the gate in front of Community Incremental. Community Incremental is next — the largest visible gap left in Community Sources, settling three open h50 questions — but it waits on your choice of state model and on a spike with a real stream. Warehouse Switch heavy judging is third: a binding h43 decision already requires it and GLOSSARY tells users it exists, so it needs no new decision and could even go first if you want a quick consistency fix. The dlt Sync split cuts the cost of three themes but gates none; the brief said to move it forward only if h50 grew the file, and h50 added just 10 lines (1,167 → 1,177). Keep Yesterday's Table retires two h44 blockers, but its pii-reload half goes against binding decisions. Mongo cursor-index accuracy and the Branch slice each touch one item, and the Branch slice is also blocked by an open design question. Releases are not listed: nothing on main is unreleased, and a release is its own short horizon after a feature horizon.

**Conflict to note:** the pii-reload half of "Keep Yesterday's Table" contradicts the binding h44 and h50 decisions "pii reloads keep drop-first"; that half needs you to supersede them.

**New since the last map:** Community pii (#50) shipped in h50 and was released as 0.13.0 by h51. The Community primary-key retype is now its own first candidate instead of only a blocker under Community Incremental. The stale-ADR rewrite (PyAirbyte mentions, deferred by h49–h51) folds into the Warehouse Switch / docs theme.

**Dropped since the last map:** Personal-data protection for Community tables (done, h50 + h51).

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

## Open questions blocking the path

- *A Community primary-key retype whose values cannot convert still fails with "load failed"; does it get worse once rows merge by primary key?* (h48, h50) → gates **#52** and through it **#53**
- *Community Incremental: Airbyte STATE vs adops cursor; what a pii reload means for an Incremental table; connector-community CI time vs its 15-minute limit* (h50, 3 questions) → gates **#53**
- *Should the dlt Sync split come before Community Incremental?* (h50) → **#55**; answered "not required" by h50's +10 lines, still a cost choice for you
- *Cost of routing light replace tables through Staging Copy + Swap; failed heavy pii reload leaves the table missing* (h44, 2 questions) → gates **#56**
- *Should Mongo cursor_indexed count only ascending/descending keys?* (h43) → gates **#57**
- *How the 100,000-row slice fits ADR-0013 Checks, Defer and the keep-column Branch re-sync* (h43) → gates **#58**
- *Free-Space multiplier accuracy, DuckDB lock during heavy loads, COUNT(*) vs statistics estimate* (h44), *wall-clock asserts* (h45), *float vs decimal hash joins and nested-field pii:* (h50) → no candidate; known limits until a user or CI run hits them
- The h37 Mongo questions and several h43 questions in blockers.md were answered by later horizons (h38, h44) but are not marked resolved — housekeeping for the next PLAN run, not a horizon.

## Beyond current visibility

- v1 was recorded as reached at horizon 48 and all twelve success items hold. What remains is open-ended hardening with no defined end. Past these seven themes memory holds no evidenced direction; new Warehouses, Reverse Sync to SaaS, CDC and the Analytics Agent are deferred by binding ADRs or have no user demand, so a longer tail needs a fresh user goal or real user feedback.
- Not candidates (deferred by binding ADRs or no demand): heavy-read approval for Community tables (no Source statistics), heavy-read throttling, salt rotation, Oracle and non-Postgres Reverse Sync targets, Docker-based Airbyte connectors (ADR-0004/0012), the Analytics Agent (ADR-0010, v1.1).
- This tail is re-derived on every MAP run and gets sharper as horizons land.
