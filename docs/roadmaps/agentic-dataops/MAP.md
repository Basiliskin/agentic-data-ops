# MAP — agentic-dataops

**Goal (vision.md):** ship v1 of `adops`, an open-source CLI/library that scaffolds YAML Pipelines (dlt Sync for Verified Sources, exact-pinned Airbyte connectors for Docker-free Community Sources, dbt Transform, Reverse Sync) compiled to Dagster and operated by the user's own Assistant — **v1 recorded as reached at horizon 48**; later horizons extend and harden what already works.
**Generated:** 2026-12-14 · **Ordering:** unblocks-the-most-first, ties toward retiring an open question, then the earliest visible capability · **User goal text:** none.
This is a regenerated view, not a plan. Only "Where the project stands" and "Done" are fact; every candidate is a guess until PLAN turns it into a horizon.

## Where the project stands

All 48 horizons are complete and on main; nothing is in flight. adops 0.11.0 is on PyPI; h48 (Community Sources) is merged as 637010a but not released. v1 is reached; what remains is the vision's post-v1 clause: Community Sources are less capable than the other Sources (no pii:, no Incremental, no heavy: guard), plus a few open hardening questions from h43–h45. The next-horizon brief (written at h44) is stale, so nothing is briefed next.

## The ordered path

| # | What | Delivers | Unblocks | Status / Confidence |
|---|---|---|---|---|
| 1–48 | Horizons 1–48 | See **Done** | — | done — fact |
| 49 | Ship Community Sources as 0.12.0, flaky timing tests steadied first | Community Sources on PyPI; CI stops failing at random on the Heavy Read Slot waiter test and other wall-clock asserts | h48 release deferral; open h45 wall-clock question; green-CI bar of every later horizon | candidate — likely (loosening asserts reopens an h45 user choice) |
| 50 | Personal-data protection for Community tables | pii: drop/hash/keep/redact and the sampled PII warning on Community tables, as on SQL and Mongo | h40, h41, h42, h48 PII deferrals for Community Sources | candidate — likely |
| 51 | Incremental Syncs for Community tables | A Community stream (incl. a YAML-manifest HTTP API) syncs only new rows by cursor and can be backfilled | h48 Incremental deferral; replaces the old REST API Source candidate; open h48 key-retype question | candidate — possible (Airbyte state vs adops cursor/merge rules unexplored) |
| 52 | Guarded heavy reads for Community Sources | heavy: approval, Heavy Read Slot and Staging Copy/Swap for big Community streams | h43, h44, h48 heavy-read deferrals for Community Sources | candidate — possible (no Source statistics, so size is 'unknown' → note only) |
| 53 | Keep Yesterday's Table for every replace load | A light Full Refresh table whose Checks fail keeps yesterday's rows; optionally PII reloads too | two open h44 questions | candidate — possible (PII half needs the user to supersede the h44 drop-first decision) |
| 54 | Branch slice for heavy Sync Steps | A PR changing a heavy Sync Step reads a bounded slice in its Branch; whole-table Checks marked skipped | open h43 slice question; deferred h43–h47 | candidate — speculative |
| 55 | Mongo cursor-index accuracy and shape guards | Only range-capable indexes count as cursor indexes; a flood of new Mongo columns needs a wide: approval | open h43 cursor_indexed question; h37/h38 wide-field and discovery deferrals | candidate — speculative |

**Why this order:** The release comes first: h48 is on main but not on PyPI, the user ships after every feature horizon, and a 1-in-4 unit flake on main threatens the green-CI bar of every later horizon. The three Community themes follow because h48 deferred exactly these by user choice, and together they close deferrals from h40–h44 and h48. PII ranks above Incremental because it closes four horizons' deferrals and reuses finished machinery. Incremental absorbs the old REST API Source candidate: with airbyte-cdk YAML manifests already running, a separate REST API Source kind is dropped. Community heavy reads rank lower because these Sources have no Source statistics, so every size is "unknown", which stays a note only (h46). Keep Yesterday's Table, the Branch slice and Mongo accuracy each retire an open question but have no new demand.

**Conflict to note:** moving PII reloads onto the Swap (#53) contradicts the binding h44 decision "pii reloads keep drop-first"; that half needs the user to supersede it.

**Dropped since the last map:** REST API Source (absorbed by #51); heavy-read throttling (no blocker, no demand since h43).

## Done

- **h1** (2026-11-18) — 7 phases, 1 amendment, 0 overrides — demo shop loads end-to-end via adops run; Docker E2E job in CI (no PR run yet)
- **h2** (2026-11-18) — 6 phases ; 2 amendments (accept-schema relaxes dropped NOT NULL columns; demo seed email nullable) ; 0 overrides
- **h3** (2026-11-18) — 6 phases ; 1 amendment — dbt Transform Step, dbt tests as Checks, empty Source table Check, fixed Source/Warehouse unreachable and load-failed…
- **h4** (2026-11-19) — 6 phases ; 1 amendment — DuckDB Warehouse kind, kind read from settings, dlt[duckdb] + dbt-duckdb at runtime, demo E2E passes on Postgres and DuckDB…
- **h5** (2026-11-19) — 7 phases ; 1 amendment — Reverse Sync + Preview (writes only in stage/prod), per-Environment dlt state, demo stage Environment; E2E passes on…
- **h6** (2026-11-20) — 7 phases ; 1 amendment — Branch Environments: run --branch defers unchanged Steps to stage by Step Fingerprint into br_<branch>__ schemas,…
- **h7** (2026-11-21) — 7 phases — Schedules, run rules, Server profile, webhook alerts, Server E2E on both Warehouses
- **h8** (2026-11-21) — 6 phases — run --all, Warehouse lock, PR/stage/prod workflows, Promotion setup guide + ADR-0016; 2 amendments, 0 overrides
- **h9** (2026-11-21) — 5 phases (run/preview/validate MCP tools for dev and Branch Environments only, shared-DB refusal, adops mcp over stdio, demo shop_dev, .mcp.json); 0…
- **h10** (2026-11-21) — 5 phases (MCP drop_branch, accept_schema, project_view, list/read/edit file tools)
- **h11** (2026-11-22) — 5 phases (Run Log store, Run Logs from CLI/MCP runs, read-logs, connection check, test-connection MCP tool)
- **h12** (2026-11-22) — 3 phases, 1 amendment — Server stale-run recovery: adops server-recover before dagster-daemon, run_monitoring on, one stale-run webhook alert; crash…
- **h13** (2026-11-22) — 5 phases, 1 amendment — ADR-0015 accepted-change records: domain + cover(), applied in stage/prod/Branch Sync Steps, _adops_applied_records per…
- **h14** (2026-11-23) — 7 phases; accept-schema writes the record in dev, other --env read-only record only, CLI --branch under stage lock, MCP returns record_path, demo E2E…
- **h15** (2026-11-23) — 5 phases; 1 amendment (adops-share makes the starting commit on main), 0 overrides
- **h16** (2026-11-23) — 3 phases ; demo prod Environment, prod isolation E2E, Mac stage/prod guide (OrbStack trial passed; Linux-only rule narrowed to DuckDB Servers)
- **h17** (2026-11-27) — 5 phases ; 1 amendment (e2e Run Log evidence → Dagster step metadata, scheduled runs write no Run Log) ; deploys switch release folders; held run…
- **h18** (2026-11-27) — 6 phases done; 1 amendment, 0 overrides; stage and prod deploys run `adops run --all --changed`, rerunning only Changed Steps
- **h19** (2026-11-28) — 4 phases ; 1 amendment ; real-runner trial passed: first push skipped, first PR full rebuild, changed-only stage+prod, failed-then-fixed reran from…
- **h20** (2026-11-28) — 2 phases ; 0 amendments ; DuckDB Server on AWS: all 7 checks passed after 2 small fixes (DuckDB close race after flock, dlt leftover load after kill…
- **h21** (2026-11-29) — 5 phases ; 1 amendment (phase 5: CI e2e split into 2 matrix jobs) ; 0 overrides
- **h22** (2026-11-29) — 5 phases, 2 amendments, 0 overrides; OTel export proven end to end in CI (0b7b70e)
- **h23** (2026-11-30) — 5 phases ; 1 amendment (restore puts .env back first) ; retry resumes at the Failed Step, Incremental state survives losing .adops/ on Postgres,…
- **h24** (2026-11-30) — 5 phases ; 2 amendments (dbt Lock doc moved to phase 3; rewind without extract_state) ; per-Pipeline locks + Run Slots on Postgres, dbt Lock, adops…
- **h25** (2026-12-02) — 5 phases, 3 amendments, 1 override (24 h soak) — soak record in promotion.md; 3 big bugs deferred: killed CLI run left STARTED, no Dagster retention,…
- **h26** (2026-12-02) — 6 phases, 2 amendments, 1 override (switch e2e: plain switch does not reproduce the soak bug) — run liveness, History Purge, Warehouse Identity;…
- **h27** (2026-12-02) — 5 phases, 0 amendments, 0 overrides; MySQL/MariaDB + SQL Server Sources, Connector Test Suite + 3 Connector Jobs (44-52 s); branch h27-sql-sources,…
- **h28** (2026-12-03) — 6 phases, 0 amendments, 0 overrides ; plain scaffold (starter Pipeline, dbt, Sync example, grafana) + adops upgrade (owned files, Pin, compose Server…
- **h29** (2026-12-03) — 7 phases (Identifier Guard, Heartbeat, Disk Alert, Deploy State clear, server-rollback, rollback workflow, AWS-proven single-VM playbook); 0…
- **h30** (2026-12-04) — 7 phases (1 replan to rev 1 after trial 1; 0 amendments, 0 overrides); headless >2 min dev run polled via run_status to success
- **h31** (2026-12-04) — 5 phases (1 amendment, 0 overrides); site live on GitHub Pages, adops 0.8.1 on PyPI with Homepage/Documentation links to it
- **h32** (2026-12-04) — 6 phases, 1 amendment; run --all dependency order, stale load drop, unstamped folder move-aside; h24 Postgres tests found+fixed first-load race and…
- **h33** (2026-12-05) — 6 phases; volume_anomaly halts stage/prod Sync tables on spikes/drops vs load history (ADR-0021); Postgres Server e2e proves halt (local 8/8, CI not…
- **h34** (2026-12-05) — 6/6 phases (Environment Warehouse port; old build_* shims and copied fakes gone), 1 amendment; unit gate 100%; uncommitted, CI e2e not yet run
- **h35** (2026-12-05) — 6/6 phases (run lifecycle + run --all in application/; interface thin adapters); unit gate 100%; pushed 4ff6032, CI 47563033621 green first run
- **h36** (2026-12-06) — 4 phases, 0 amendments, 0 overrides; five adops-schema stores merged into adops_store.py; pushed 7f19107, CI green
- **h37** (2026-12-06) — 6 phases, 2 amendments, 0 overrides; MongoDB Source (Full Refresh) + connector-mongo CI job; on branch h37-mongodb-source, draft PR #3, CI run…
- **h38** (2026-12-06) — 6/6 phases (Incremental Mongo Syncs: cursor_field_present, $gte read + merge on _id, Mongo backfill, connector cases, docs); 0 amendments, 0 overrides
- **h39** (2026-12-07) — 3 phases; adops 0.9.0 on PyPI from tag v0.9.0 (55ec3ae), ci 47848933460 green, release run 47852762355 (attempt 2 after PyPI upload outage)
- **h40** (2026-12-08) — 8 phases (2 replans, 1 amendment); pii: drop/hash/keep before load, reloads on accepted/tightened pii, ADR-0022; draft PR #5 CI green, not merged, no…
- **h41** (2026-12-09) — 7 phases (1 amendment); pii: {redact: [rules]}, pii_rules + Built-in Rules, 0.1 s Rule Time Limit, reload on any redaction change, ADR-0023; draft PR…
- **h42** (2026-12-09) — 5 phases (3 amendments); counts-only Sampled PII Warning, SQL + Mongo main/Child, first 1,000 rows, Built-in Rules; ADR-0022/0023 amended; draft PR…
- **h43** (2026-12-10) — 6 phases ; 2 amendments ; heavy: approval, Source-statistics size check, Heavy Read Slot, warn-only notes; branch h43-heavy-reads-approval (a45a90b),…
- **h44** (2026-12-11) — 6/6 phases done, 2 amendments, 0 overrides; heavy Full Refresh via Staging Copy + Swap, Free-Space Check, Mongo Batches; draft PR #9 CI green, not…
- **h45** (2026-12-11) — 3 phases; adops 0.10.0 on PyPI from tag v0.10.0 (da51fd4), ci 48809018617 green, release run 48812218149 (first attempt)
- **h46** (2026-12-12) — 6 phases, no amendments or overrides; merged to main as 8b379f2 (PR #10), CI green
- **h47** (2026-12-13) — 3 phases, no amendments or overrides; adops 0.11.0 on PyPI, tag v0.11.0 on cb10061; ci 49080588071, pages 49080587994, release 49082274391 green
- **h48** (2026-12-14) — 7 phases, 2 amendments, 0 overrides; Community Sources (pinned Airbyte connectors run directly, Full Refresh); merged to main as 637010a (PR #11), CI green; not released

## Open questions blocking the path

Open entries in `blockers.md`, tagged with the candidate each one gates. The h37 and most h43 entries look answered by h38 and h44; marking them resolved is housekeeping, not a horizon.

- [bookkeeping — likely answered by h38] 2026-12-06 | horizon 37 | Does dlt 1.32 merge on `_id` with root_key propagation really remove every Child row of a re-merged parent when the Child key columns are our own (parent `_id` plus list position, or — see horizon-37 roadmap.md
- [bookkeeping — likely answered by h38] 2026-12-06 | horizon 37 | On Incremental, how does `adops backfill` find the cursor's type (date, datetime, ObjectId, number) for a Mongo table without sa.inspect? Can the type of the saved last_value be — see — see horizon-37 roadmap.md
- [bookkeeping — likely answered by h38] 2026-12-06 | horizon 37 | When a Child table goes missing on an Incremental run, is that a Breaking Change? The document rules count a missing column as dropped only on Full Refresh. Does the same mode rule — see horizon-37 roadmap.md
- [bookkeeping — likely answered by h38] 2026-12-06 | horizon 37 | Do the 'no row loss' and 'cursor not backwards' built-in Checks for an Incremental Mongo main table work over the facts the Full Refresh reader already measures, or do they need new — see horizon-37 roadmap.md
- [bookkeeping — likely answered by h38] 2026-12-06 | horizon 37 | Do the h32 stale-dlt-load drop, the Pending Load Package replay and the unstamped-folder move-aside behave correctly for a resource that is a custom @dlt.resource generator rather — see horizon-37 roadmap.md
- [bookkeeping — likely answered by h38] 2026-12-06 | horizon 37 | What did the Full Refresh horizon actually ship? Did the Child-table snapshot rows, DocumentFacts and the Child Checks land as planned, and is there a temporary fixed-reason refusal — see horizon-37 roadmap.md
- [bookkeeping — likely answered by h44] 2026-12-09 | horizon 43 | Can dlt load a heavy Full Refresh 'one batch at a time into a hidden staging copy, swapped in only after every batch passes' with adops' current flow? Today _load_table — see horizon-43 roadmap.md
- [bookkeeping — likely answered by h44] 2026-12-09 | horizon 43 | What does 'a Breaking Change or failure in any batch discards the copy and keeps yesterday's table' mean for Incremental merge loads and Child tables (Mongo nested tables)? Is only — see horizon-43 roadmap.md
- [bookkeeping — likely answered by h44] 2026-12-09 | horizon 43 | How do the shape check and the Built-in Checks (ADR-0013: source_rows, duplicate/null keys, accepted values, freshness) run per batch, and which of them can only be judged on the — see horizon-43 roadmap.md
- [bookkeeping — likely answered by h44] 2026-12-09 | horizon 43 | Mongo preflight (mongo_feed.py:88-137, line 108) loads every document into memory and keeps it until load. Can a batched Mongo load keep memory flat without first redesigning — see horizon-43 roadmap.md
- [bookkeeping — likely answered by h44] 2026-12-09 | horizon 43 | How does the existing Pending Load / killed-run recovery (_finish_pending_load, should_replay, the pii marker, Warehouse Switch move-aside) behave when a run dies halfway through — see horizon-43 roadmap.md
- [bookkeeping — likely answered by h44] 2026-12-09 | horizon 43 | For DuckDB, can a separate staging file (e.g. warehouse.heavy-<table>.duckdb) be copied into the Warehouse file in one transaction under the existing flock (warehouse_lock.py:239-256) — see horizon-43 roadmap.md
- [bookkeeping — likely answered by h44] 2026-12-09 | horizon 43 | How should free space be measured for each Warehouse? A Postgres Warehouse may be a remote host with no filesystem access (pg_database_size against what limit?). DuckDB uses the — see horizon-43 roadmap.md
- [bookkeeping — likely answered by h44] 2026-12-09 | horizon 43 | Does the h43 known gap still hold when batched loads start: the SQL preflight exact COUNT(*) (dlt_sync.py _source_row_count, and again in _load_table for source_rows)? Can the — see horizon-43 roadmap.md
- [#54] 2026-12-09 | horizon 43 | For the Branch slice: how do the 100,000-row slice (oldest/newest/random) and 'skipped on Branch: partial read' fit with ADR-0013 Built-in Checks, with Defer, and with the h40 rule — see horizon-43 roadmap.md
- [#55] 2026-12-10 | horizon 43 | Mongo cursor_indexed counts a hashed/text index led by the cursor, which cannot serve $gte, so the match count could full-scan; should only ascending/descending keys count?
- [not a candidate — h44 measured no harm] 2026-12-10 | horizon 44 | How large is the gap between Source-statistics size and peak DuckDB disk use measured in h44; does the Free-Space multiplier give false refusals or let a disk fill?
- [#53] 2026-12-10 | horizon 44 | What would routing light replace tables through the Staging Copy + Swap cost in time and disk, and would it change Step Fingerprints, Run Log output or test expectations?
- [not a candidate — h44 measured no harm] 2026-12-10 | horizon 44 | Can the DuckDB Warehouse flock be released while a heavy table loads, given dlt state restore and readers (dbt, WarehouseBusy checks, Assistant) that expect the whole-run lock?
- [not a candidate — h44 measured no harm] 2026-12-10 | horizon 44 | Can the SQL preflight exact COUNT(*) be replaced by a statistics estimate now that the Staging Copy row count is measured before the Swap, without weakening source_rows?
- [#53] 2026-12-10 | horizon 44 | With drop-first kept, a failed heavy pii reload leaves the table missing until the next run; is that acceptable, or should pii reloads also use the Swap?
- [#49] 2026-12-11 | horizon 45 | Loosen or rework these wall-clock asserts if they flake on CI? test_pii_redact.py:102,159; test_otel_export.py:379,428,438; test_connection_probe.py:78; test_run_command.py:2940-2945
- [#51] 2026-12-14 | horizon 48 | A Community primary-key retype whose values cannot convert to the new type still fails the load with "load failed"; refuse or guide it in accept-schema later?

## Beyond current visibility

- Past #55, memory holds no further evidenced direction. New Warehouses, Reverse Sync to SaaS, CDC and the Analytics Agent are deferred by binding ADRs or have no user demand; the longer tail needs a fresh user goal or a REVISE-VISION pass.
- Not candidates: DuckDB Staging File, shorter lock, Free-Space multiplier, COUNT(*) estimate (h44 measured no harm); Docker-based Airbyte connectors (ruled out by ADR-0004/ADR-0012).
- This tail is re-derived on every MAP run and gets sharper as horizons land.
