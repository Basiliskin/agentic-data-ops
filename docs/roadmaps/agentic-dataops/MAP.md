# MAP — agentic-dataops

**Objective:** ship v1 of `adops` — a pip/uv-installable CLI that scaffolds a Project whose YAML Pipelines (Sync via dlt and Docker-free PyAirbyte, dbt Transform, Reverse Sync) run on Postgres or DuckDB across dev/stage/prod and Branch Environments, operated by the user's Assistant through MCP and skills with GitOps Promotion.  
**Date:** 2026-12-11 · **Ordering:** unblocks-the-most-first, ties toward retiring an open blocker · **User goal:** none supplied.  
*This is a regenerated view, not a plan. Only the Done and In-flight sections are fact; everything below “Done” in the path is a current best guess, re-derived each run.*

## Where the project stands

All 44 horizons are complete and merged to main; nothing is in flight. PyPI is at 0.9.0, so horizons 40–44 (PII protection, redaction rules, sampled PII warning, heavy reads parts 1–2) are built but not yet released. Against the vision's success list, v1 is close: the one named capability nobody has built is Docker-free Community Sources through PyAirbyte; the other candidates harden data that already flows.

## The ordered path

| # | What | Delivers | Unblocks | Status / Confidence |
|---|---|---|---|---|
| 1–44 | Horizons 1–44 | Everything listed under Done below | — | Done (fact) |
| 45 | Release the PII and heavy-read work | Install PII protection, redaction rules, the sampled PII warning and heavy reads (warn-only, Staging Copy + Swap, Free-Space Check) from PyPI; fix the flaky rollback timing test | the heavy-read stop round (ADR-0018: warn in one release, stop in the next); h40–h44 release deferrals | next — likely |
| 46 | Docker-free Community Sources through PyAirbyte | Sync from Airbyte Community Sources without Docker, behind the same Sync port, Checks, Breaking Change rules and test-connection | pii, redaction, sampling and heavy-read support for PyAirbyte Sources (h40–h43 deferrals); the last Source kind the vision names | candidate — likely |
| 47 | Stop unapproved heavy reads in dev and Branch, alert in stage and prod | Unapproved or stale heavy reads stop in dev/Branch; stage/prod keep running and send a webhook alert | open blocker: warning carrier in the alerts path; h43/h44 alert deferral | candidate — possible (after the release) |
| 48 | Keep Yesterday's Table for every replace load | A failed Check on a light table, or a failed pii reload, keeps yesterday's rows | open blockers: cost of routing light tables through the Swap; pii reload drop-first leaves a missing table | candidate — possible |
| 49 | Branch slice for heavy Sync Steps | A PR changing a heavy Sync Step reads a 100,000-row slice in its Branch; whole-table Checks marked skipped on Branch | open blocker: slice vs ADR-0013 Checks, Defer, ADR-0022 keep re-sync | candidate — possible |
| 50 | Mongo shape guards and Assistant discovery | A Mongo Sync stops on a flood of new columns without a `wide:` approval; the Assistant samples a collection to suggest field pins | h37/h38 deferrals; open blocker on Mongo cursor_indexed key kinds | candidate — speculative |
| 51 | REST API Source | HTTP endpoints, paging and a cursor described in Pipeline YAML, with the same Checks and the Connector Test Suite | h40/h41 deferrals for REST API Sources | candidate — speculative |

Why this order: the release is cheap, puts five finished horizons in users' hands, and must come before the heavy-read stop (ADR-0018 warns in one release and stops in the next). PyAirbyte is next because it is the last Source kind the vision names and four deferred PII/heavy-read items wait on it. The remaining ADR-0018 rounds follow, ranked by open blockers retired. Mongo shape guards and the REST API Source close the list. The separate DuckDB Staging File, the shorter DuckDB lock and the COUNT(*) estimate are not candidates: h44 measured no harm that would justify them.

## Done

- **Horizon 1** — 7 phases, 1 amendment, 0 overrides — demo shop loads end-to-end via adops run; Docker E2E job in CI (no PR run yet)
- **Horizon 2** — 6 phases | 2 amendments (accept-schema relaxes dropped NOT NULL columns; demo seed email nullable) | 0 overrides
- **Horizon 3** — 6 phases | 1 amendment — dbt Transform Step, dbt tests as Checks, empty Source table Check, fixed Source/Warehouse unreachable and load-failed errors, dlt output silenced
- **Horizon 4** — 6 phases | 1 amendment — DuckDB Warehouse kind, kind read from settings, dlt[duckdb] + dbt-duckdb at runtime, demo E2E passes on Postgres and DuckDB in one stack (92s)
- **Horizon 5** — 7 phases | 1 amendment — Reverse Sync + Preview (writes only in stage/prod), per-Environment dlt state, demo stage Environment; E2E passes on Postgres and DuckDB (110s)
- **Horizon 6** — 7 phases | 1 amendment — Branch Environments: run --branch defers unchanged Steps to stage by Step Fingerprint into br_<branch>__ schemas, drop-branch; E2E passes on Postgres and DuckDB (183s)
- **Horizon 7** — 7 phases — Schedules, run rules, Server profile, webhook alerts, Server E2E on both Warehouses
- **Horizon 8** — 6 phases — run --all, Warehouse lock, PR/stage/prod workflows, Promotion setup guide + ADR-0016; 2 amendments, 0 overrides
- **Horizon 9** — 5 phases (run/preview/validate MCP tools for dev and Branch Environments only, shared-DB refusal, adops mcp over stdio, demo shop_dev, .mcp.json); 0 amendments, 0 overrides
- **Horizon 10** — 5 phases (MCP drop_branch, accept_schema, project_view, list/read/edit file tools)
- **Horizon 11** — 5 phases (Run Log store, Run Logs from CLI/MCP runs, read-logs, connection check, test-connection MCP tool)
- **Horizon 12** — 3 phases, 1 amendment — Server stale-run recovery: adops server-recover before dagster-daemon, run_monitoring on, one stale-run webhook alert; crash E2E green on Postgres and DuckDB
- **Horizon 13** — 5 phases, 1 amendment — ADR-0015 accepted-change records: domain + cover(), applied in stage/prod/Branch Sync Steps, _adops_applied_records per Environment, loaded in runs, checked by adops validate
- **Horizon 14** — 7 phases; accept-schema writes the record in dev, other --env read-only record only, CLI --branch under stage lock, MCP returns record_path, demo E2E uses the dev record; ADRs 0015/0014/0006 clarified
- **Horizon 15** — 5 phases; 1 amendment (adops-share makes the starting commit on main), 0 overrides
- **Horizon 16** — 3 phases | demo prod Environment, prod isolation E2E, Mac stage/prod guide (OrbStack trial passed; Linux-only rule narrowed to DuckDB Servers)
- **Horizon 17** — 5 phases | 1 amendment (e2e Run Log evidence → Dagster step metadata, scheduled runs write no Run Log) | deploys switch release folders; held run keeps its folder (e2e)
- **Horizon 18** — 6 phases done; 1 amendment, 0 overrides; stage and prod deploys run `adops run --all --changed`, rerunning only Changed Steps
- **Horizon 19** — 4 phases | 1 amendment | real-runner trial passed: first push skipped, first PR full rebuild, changed-only stage+prod, failed-then-fixed reran from failed Step
- **Horizon 20** — 2 phases | 0 amendments | DuckDB Server on AWS: all 7 checks passed after 2 small fixes (DuckDB close race after flock, dlt leftover load after kill -9); min size 2 vCPU/8 GB/20 GB
- **Horizon 21** — 5 phases | 1 amendment (phase 5: CI e2e split into 2 matrix jobs) | 0 overrides
- **Horizon 22** — 5 phases, 2 amendments, 0 overrides; OTel export proven end to end in CI (0b7b70e)
- **Horizon 23** — 5 phases | 1 amendment (restore puts .env back first) | retry resumes at the Failed Step, Incremental state survives losing .adops/ on Postgres, backup/restore playbook tried on the Mac
- **Horizon 24** — 5 phases | 2 amendments (dbt Lock doc moved to phase 3; rewind without extract_state) | per-Pipeline locks + Run Slots on Postgres, dbt Lock, adops backfill; soak test is next
- **Horizon 25** — 5 phases, 3 amendments, 1 override (24 h soak) — soak record in promotion.md; 3 big bugs deferred: killed CLI run left STARTED, no Dagster retention, Warehouse switch in place
- **Horizon 26** — 6 phases, 2 amendments, 1 override (switch e2e: plain switch does not reproduce the soak bug) — run liveness, History Purge, Warehouse Identity; uncommitted phases 4-6
- **Horizon 27** — 5 phases, 0 amendments, 0 overrides; MySQL/MariaDB + SQL Server Sources, Connector Test Suite + 3 Connector Jobs (44-52 s); branch h27-sql-sources, draft PR #2, not merged
- **Horizon 28** — 6 phases, 0 amendments, 0 overrides | plain scaffold (starter Pipeline, dbt, Sync example, grafana) + adops upgrade (owned files, Pin, compose Server blocks)
- **Horizon 29** — 7 phases (Identifier Guard, Heartbeat, Disk Alert, Deploy State clear, server-rollback, rollback workflow, AWS-proven single-VM playbook); 0 amendments, 0 overrides
- **Horizon 30** — 7 phases (1 replan to rev 1 after trial 1; 0 amendments, 0 overrides); headless >2 min dev run polled via run_status to success
- **Horizon 31** — 5 phases (1 amendment, 0 overrides); site live on GitHub Pages, adops 0.8.1 on PyPI with Homepage/Documentation links to it
- **Horizon 32** — 6 phases, 1 amendment; run --all dependency order, stale load drop, unstamped folder move-aside; h24 Postgres tests found+fixed first-load race and empty full-refresh reads
- **Horizon 33** — 6 phases; volume_anomaly halts stage/prod Sync tables on spikes/drops vs load history (ADR-0021); Postgres Server e2e proves halt (local 8/8, CI not yet run)
- **Horizon 34** — 6/6 phases (Environment Warehouse port; old build_* shims and copied fakes gone), 1 amendment; unit gate 100%; uncommitted, CI e2e not yet run
- **Horizon 35** — 6/6 phases (run lifecycle + run --all in application/; interface thin adapters); unit gate 100%; pushed 4ff6032, CI 47563033621 green first run
- **Horizon 36** — 4 phases, 0 amendments, 0 overrides; five adops-schema stores merged into adops_store.py; pushed 7f19107, CI green
- **Horizon 37** — 6 phases, 2 amendments, 0 overrides; MongoDB Source (Full Refresh) + connector-mongo CI job; on branch h37-mongodb-source, draft PR #3, CI run 47661307602 green
- **Horizon 38** — 6/6 phases (Incremental Mongo Syncs: cursor_field_present, $gte read + merge on _id, Mongo backfill, connector cases, docs); 0 amendments, 0 overrides
- **Horizon 39** — 3 phases; adops 0.9.0 on PyPI from tag v0.9.0 (55ec3ae), ci 47848933460 green, release run 47852762355 (attempt 2 after PyPI upload outage)
- **Horizon 40** — 8 phases (2 replans, 1 amendment); pii: drop/hash/keep before load, reloads on accepted/tightened pii, ADR-0022; draft PR #5 CI green, not merged, no release
- **Horizon 41** — 7 phases (1 amendment); pii: {redact: [rules]}, pii_rules + Built-in Rules, 0.1 s Rule Time Limit, reload on any redaction change, ADR-0023; draft PR #6 CI green, not merged, no release
- **Horizon 42** — 5 phases (3 amendments); counts-only Sampled PII Warning, SQL + Mongo main/Child, first 1,000 rows, Built-in Rules; ADR-0022/0023 amended; draft PR #7 CI green, not merged, no release
- **Horizon 43** — 6 phases | 2 amendments | heavy: approval, Source-statistics size check, Heavy Read Slot, warn-only notes; branch h43-heavy-reads-approval (a45a90b), draft PR #8 CI green, not merged
- **Horizon 44** — 6/6 phases done, 2 amendments, 0 overrides; heavy Full Refresh via Staging Copy + Swap, Free-Space Check, Mongo Batches; draft PR #9 CI green, not merged

## Open questions blocking the path

- [gates none (needs real users)] 2026-11-21 | horizon 8 | What did the first user feedback on Promotion say (runner setup, fork policy, 30-minute lock), and does any of it change horizon-8 choices?
- [gates none (needs real usage)] 2026-11-22 | horizon 13 | With fresh Branch baselines and deferred Sync Steps, how often will a PR's record actually be exercised in its Branch before merge? Is the extended E2E enough proof?
- [likely answered by h37–h38, not marked resolved] 2026-12-06 | horizon 37 | How will the Mongo shape check measure Incremental documents before writing? Preflight has to read only the documents past the stored cursor, so preflight must read dlt state from — see horizon-37 roadmap
- [likely answered by h37–h38, not marked resolved] 2026-12-06 | horizon 37 | Does dlt 1.32 merge on `_id` with root_key propagation really remove every Child row of a re-merged parent when the Child key columns are our own (parent `_id` plus list position, or — see horizon-37 road
- [likely answered by h37–h38, not marked resolved] 2026-12-06 | horizon 37 | On Incremental, how does `adops backfill` find the cursor's type (date, datetime, ObjectId, number) for a Mongo table without sa.inspect? Can the type of the saved last_value be — see — see horizon-37 roa
- [likely answered by h37–h38, not marked resolved] 2026-12-06 | horizon 37 | When a Child table goes missing on an Incremental run, is that a Breaking Change? The document rules count a missing column as dropped only on Full Refresh. Does the same mode rule — see horizon-37 roadma
- [likely answered by h37–h38, not marked resolved] 2026-12-06 | horizon 37 | Do the 'no row loss' and 'cursor not backwards' built-in Checks for an Incremental Mongo main table work over the facts the Full Refresh reader already measures, or do they need new — see horizon-37 roadm
- [likely answered by h37–h38, not marked resolved] 2026-12-06 | horizon 37 | Do the h32 stale-dlt-load drop, the Pending Load Package replay and the unstamped-folder move-aside behave correctly for a resource that is a custom @dlt.resource generator rather — see horizon-37 roadmap
- [likely answered by h37–h38, not marked resolved] 2026-12-06 | horizon 37 | What did the Full Refresh horizon actually ship? Did the Child-table snapshot rows, DocumentFacts and the Child Checks land as planned, and is there a temporary fixed-reason refusal — see horizon-37 roadm
- [likely answered by h44, not marked resolved] 2026-12-09 | horizon 43 | Can dlt load a heavy Full Refresh 'one batch at a time into a hidden staging copy, swapped in only after every batch passes' with adops' current flow? Today _load_table — see horizon-43 roadmap.md
- [likely answered by h44, not marked resolved] 2026-12-09 | horizon 43 | What does 'a Breaking Change or failure in any batch discards the copy and keeps yesterday's table' mean for Incremental merge loads and Child tables (Mongo nested tables)? Is only — see horizon-43 roadma
- [likely answered by h44, not marked resolved] 2026-12-09 | horizon 43 | How do the shape check and the Built-in Checks (ADR-0013: source_rows, duplicate/null keys, accepted values, freshness) run per batch, and which of them can only be judged on the — see horizon-43 roadmap.
- [likely answered by h44, not marked resolved] 2026-12-09 | horizon 43 | Mongo preflight (mongo_feed.py:88-137, line 108) loads every document into memory and keeps it until load. Can a batched Mongo load keep memory flat without first redesigning — see horizon-43 roadmap.md
- [likely answered by h44, not marked resolved] 2026-12-09 | horizon 43 | How does the existing Pending Load / killed-run recovery (_finish_pending_load, should_replay, the pii marker, Warehouse Switch move-aside) behave when a run dies halfway through — see horizon-43 roadmap.
- [gates none (no measured harm)] 2026-12-09 | horizon 43 | For DuckDB, can a separate staging file (e.g. warehouse.heavy-<table>.duckdb) be copied into the Warehouse file in one transaction under the existing flock (warehouse_lock.py:239-256) — see horizon-43 roa
- [likely answered by h44, not marked resolved] 2026-12-09 | horizon 43 | How should free space be measured for each Warehouse? A Postgres Warehouse may be a remote host with no filesystem access (pg_database_size against what limit?). DuckDB uses the — see horizon-43 roadmap.m
- [gates none (no measured harm)] 2026-12-09 | horizon 43 | Does the h43 known gap still hold when batched loads start: the SQL preflight exact COUNT(*) (dlt_sync.py _source_row_count, and again in _load_table for source_rows)? Can the — see horizon-43 roadmap.md
- [gates #49] 2026-12-09 | horizon 43 | For the Branch slice: how do the 100,000-row slice (oldest/newest/random) and 'skipped on Branch: partial read' fit with ADR-0013 Built-in Checks, with Defer, and with the h40 rule — see horizon-43 roadma
- [gates #50] 2026-12-10 | horizon 43 | Mongo cursor_indexed counts a hashed/text index led by the cursor, which cannot serve $gte, so the match count could full-scan; should only ascending/descending keys count?
- [gates none (h44 measured it)] 2026-12-10 | horizon 44 | How large is the gap between Source-statistics size and peak DuckDB disk use measured in h44; does the Free-Space multiplier give false refusals or let a disk fill?
- [gates #48] 2026-12-10 | horizon 44 | What would routing light replace tables through the Staging Copy + Swap cost in time and disk, and would it change Step Fingerprints, Run Log output or test expectations?
- [gates none (no measured harm)] 2026-12-10 | horizon 44 | Can the DuckDB Warehouse flock be released while a heavy table loads, given dlt state restore and readers (dbt, WarehouseBusy checks, Assistant) that expect the whole-run lock?
- [gates none (no measured harm)] 2026-12-10 | horizon 44 | Can the SQL preflight exact COUNT(*) be replaced by a statistics estimate now that the Staging Copy row count is measured before the Swap, without weakening source_rows?
- [gates #48] 2026-12-10 | horizon 44 | With drop-first kept, a failed heavy pii reload leaves the table missing until the next run; is that acceptable, or should pii reloads also use the Swap?
- [gates #47] 2026-12-10 | horizon 44 | Does the alerts path (application/alerts.py, webhook_alerts.py) need a warning carrier before a stage/prod heavy-read alert can exist? Today it sends only failures.

## Beyond current visibility

- CDC Sync that captures deletes (previous map #43) — left out as the least evidenced; no current blocker or deferral depends on it.
- Past PyAirbyte the route to the vision is unclear: the vision may need revising to say whether PII and heavy-read hardening count as v1 (see REVISE-VISION).
- The tail is re-derived on every run and sharpens as horizons land.
