# Map — agentic-dataops

**Goal (vision.md):** ship v1 of `adops`, a self-hosted DataOps CLI whose YAML Pipelines (dlt and Docker-free PyAirbyte Syncs, dbt Transforms, Reverse Sync with Preview) run on Postgres or DuckDB across dev/stage/prod and Branch Environments, operated by the user's own Assistant through MCP and Skills, with GitOps Promotion.

Generated 2026-12-06 by MAP mode. Ordering: what unblocks the most remaining work first; ties go to retiring an open blocker, then to the earliest visible capability. No goal text was supplied.

_This is a regenerated view, not a plan. Only **Done** and **In flight** are fact; the candidates are guesses derived from deferred items and open questions, and none has been planned._

## Where the project stands

All 38 horizons are completed and nothing is in flight. Most of the v1 success definition is delivered and proven; two gaps remain: the PyAirbyte half of the objective has no code, and everything built since release 0.8.1 (horizons 32–38) is unreleased, with Incremental Mongo (horizon 38) still on an unmerged draft pull request. Past Heavy reads and PyAirbyte, the route to the vision is unclear.

## The ordered path

| # | What | Delivers | Unblocks | Status / Confidence |
|---|---|---|---|---|
| 1–38 | Horizons 1–38 | Everything listed under Done below | — | Done (fact) |
| 39 | Ship what is already built: land Incremental Mongo, fix the flaky e2e test, and release | Incremental Mongo (draft PR #4) merged to main with CI green. The flaky killed-CLI-backfill Postgres e2e test fixed, with set_schedule no longer hiding stderr. One PyPI release so users get the work since 0.8.1 (run --all dependency order, stale-load and unstamped-folder fixes, volume_anomaly, MongoDB Full Refresh and Incremental), and the site wording updated to match. | open blocker h29; h30/h31/h32/h34/h35/h36 deferrals; h32/h34/h35/h36/h37/h38 deferrals; h33 deferral; every later candidate below starts from a main branch that includes Incremental Mongo and a green, non-flaky e2e matrix | candidate — likely |
| 40 | Heavy reads for every Source (ADR-0018), including the cursor-index warning | A Sync table read above the Project limit runs only with a size-bound `heavy:` approval committed through Git. Heavy reads load batch by batch into a hidden staging copy (a separate staging file on DuckDB), check free space first, and run at most one per Server. Branch runs read a 100,000-row slice. adops warns when an Incremental cursor has no index. The rollout warns in one release and fails validate in the next. | h37 deferral; h38 deferrals; h37 deferral; h20 deferral; h27 deferral; h24/h25 deferrals; map decision 2026-11-28 | candidate — possible |
| 41 | Docker-free Community Sources through PyAirbyte | Airbyte Community Sources that run without Docker, behind the same Sync port as dlt and with the same built-in Checks, Breaking Change rules and test-connection. They are proven through the Connector Test Suite pattern. Docker-based connectors stay out (ADR-0012). | vision objective; h1 deferral; h2/h3 deferrals; h11 deferral; h1 deferral; h27/h37 deferrals | candidate — possible |
| 42 | Mongo shape guards and Assistant discovery | A wide-field guard (stop on more than ~200 new columns in one run or more than ~1,000 on a first run, unless a `wide:` approval is in Git, with validate's column cap). The Assistant can sample a Mongo collection to suggest field pins and spot shape drift before the first Sync. | h37 deferral; h37 deferral; h38 deferrals | candidate — speculative |
| 43 | CDC Sync that captures deletes | A change-data-capture Sync mode that also carries hard deletes into the Warehouse: logical replication for SQL Sources, and possibly change streams for Mongo. Today cursor-based Incremental cannot see deletes. | h1 deferrals; h2/h3 deferrals; h27 deferral; h37 deferral; h38 deferral | candidate — speculative |
| 44 | REST API Source | A Source whose HTTP endpoints, paging and cursor are described in Pipeline YAML, with the same Checks and the Connector Test Suite. | h27 deferral; h37 deferral | candidate — speculative |

**Why this order:** Ordered by how many carry-forward entries each candidate unblocks, with ties going to retiring an open blocker and then to the earliest visible capability. 'Ship what is already built' comes first: it retires the only open blocker that is a real defect (the h29 e2e flake, pushed aside by six horizons) and puts seven finished horizons (h32-h38) in users' hands. It is the cheapest visible step. Heavy reads (ADR-0018) comes before PyAirbyte, even though PyAirbyte is the vision's remaining named objective. ADR-0018 governs every Source, is cited by seven horizons' deferrals plus a map decision, and needs a two-release rollout, so building Community Sources first would mean fitting them to it later. The two Mongo-only themes (shape guards, CDC) and REST follow and are marked speculative. Binding decisions respected: PyAirbyte stays Docker-free only (ADR-0012/h1). No new Warehouse kinds (ADR-0004/0019). Reverse Sync stays Postgres-only (h27). Mongo stays Source-only (ADR-0017). The Assistant stays dev/Branch-only (ADR-0009). validate stays offline (h37). Backups stay a playbook (h25). Left off on purpose: the seven h37 blocker questions (answered by h38); the h8 and h13 open questions (they need real user feedback and real PR traffic, not a horizon); and smaller leftovers with thin evidence (load-history retention and a CLI view of it, h21/h33; Oracle, h27; Reverse Sync into non-Postgres databases, h5/h27), none of which a v1 criterion needs.

**Gap to the vision:** Against the 12 success criteria, most of v1 is delivered and proven: the CLI and scaffold, the demo on Postgres and DuckDB, the error paths, Branch Environments, secret safety, the MCP dev/Branch boundary, six Skills, GitOps Promotion, CI coverage plus e2e, and the playbooks. Two gaps are clear. First, the PyAirbyte half of the objective has no code. Second, everything since 0.8.1 (h32-h38) is unreleased, and Incremental Mongo is not merged. Criterion 10's 'every Verified Source passes the E2E suite' is met for MySQL/SQL Server/Mongo only through the per-Source connector CI jobs the user chose in h27/h37 instead of the Docker e2e matrix. Treat that as satisfied by decision, not as a gap. Beyond Heavy reads and PyAirbyte the route is unclear: the remaining themes are post-v1 Source breadth (CDC, REST, Mongo guards), and the open h8/h13 questions can only be settled by real users.

## Done

- **1** — Build the first horizon of adops v1 (7 phases). 7 phases, 1 amendment, 0 overrides — demo shop loads end-to-end via adops run; Docker E2E job in CI (no PR run yet)
- **2** — Horizon 2 (6 phases). 6 phases | 2 amendments (accept-schema relaxes dropped NOT NULL columns; demo seed email nullable) | 0 overrides
- **3** — Horizon 3 (6 phases). 6 phases | 1 amendment — dbt Transform Step, dbt tests as Checks, empty Source table Check, fixed Source/Warehouse unreachable and load-failed errors, dlt output silenced
- **4** — Horizon 4 (6 phases). 6 phases | 1 amendment — DuckDB Warehouse kind, kind read from settings, dlt[duckdb] + dbt-duckdb at runtime, demo E2E passes on Postgres and DuckDB in one stack (92s)
- **5** — Reverse Sync + Preview (7 phases). 7 phases | 1 amendment — Reverse Sync + Preview (writes only in stage/prod), per-Environment dlt state, demo stage Environment; E2E passes on Postgres and DuckDB (110s)
- **6** — Branch Environments (7 phases). 7 phases | 1 amendment — Branch Environments: run --branch defers unchanged Steps to stage by Step Fingerprint into br_<branch>__ schemas, drop-branch; E2E passes on Postgres and DuckDB (183s)
- **7** — Horizon 7 — Scheduling (Server slice) (7 phases). 7 phases — Schedules, run rules, Server profile, webhook alerts, Server E2E on both Warehouses
- **8** — Have adops init generate GitHub Actions workflows (6 phases). 6 phases — run --all, Warehouse lock, PR/stage/prod workflows, Promotion setup guide + ADR-0016; 2 amendments, 0 overrides
- **9** — Build the Assistant's MCP server (5 phases). 5 phases (run/preview/validate MCP tools for dev and Branch Environments only, shared-DB refusal, adops mcp over stdio, demo shop_dev, .mcp.json); 0 amendments, 0 overrides
- **10** — Add the drop-branch, dev-only accept-schema, project-view and list/read/edit file MCP tool (5 phases). 5 phases (MCP drop_branch, accept_schema, project_view, list/read/edit file tools)
- **11** — Finish the Assistant MCP tool set (5 phases). 5 phases (Run Log store, Run Logs from CLI/MCP runs, read-logs, connection check, test-connection MCP tool)
- **12** — Server recovers from runs left STARTED after a crash (3 phases). 3 phases, 1 amendment — Server stale-run recovery: adops server-recover before dagster-daemon, run_monitoring on, one stale-run webhook alert; crash E2E green on Postgres and DuckDB
- **13** — Horizon 13 (5 phases). 5 phases, 1 amendment — ADR-0015 accepted-change records: domain + cover(), applied in stage/prod/Branch Sync Steps, _adops_applied_records per Environment, loaded in runs, checked by adops validate
- **14** — Horizon 14 (7 phases). 7 phases; accept-schema writes the record in dev, other --env read-only record only, CLI --branch under stage lock, MCP returns record_path, demo E2E uses the dev record; ADRs 0015/0014/0006 clarified
- **15** — Horizon 15 of agentic-dataops (5 phases). 5 phases; 1 amendment (adops-share makes the starting commit on main), 0 overrides
- **16** — Run stage and prod locally on a Mac against Docker databases (3 phases). 3 phases | demo prod Environment, prod isolation E2E, Mac stage/prod guide (OrbStack trial passed; Linux-only rule narrowed to DuckDB Servers)
- **17** — MAP #18 (first half) (5 phases). 5 phases | 1 amendment (e2e Run Log evidence → Dagster step metadata, scheduled runs write no Run Log) | deploys switch release folders; held run keeps its folder (e2e)
- **18** — rerun only Changed Steps on stage and prod deploys (MAP #18 part 2, per next-horizon-brief (6 phases). 6 phases done; 1 amendment, 0 overrides; stage and prod deploys run `adops run --all --changed`, rerunning only Changed Steps
- **19** — Real-runner trial of changed-only deploys, plus first-run fixes (MAP #19) (4 phases). 4 phases | 1 amendment | real-runner trial passed: first push skipped, first PR full rebuild, changed-only stage+prod, failed-then-fixed reran from failed Step
- **20** — Horizon 20 — DuckDB Server trial on AWS (MAP #20) (2 phases). 2 phases | 0 amendments | DuckDB Server on AWS: all 7 checks passed after 2 small fixes (DuckDB close race after flock, dlt leftover load after kill -9); min size 2 vCPU/8 GB/20 GB
- **21** — freshness alerts (5 phases). 5 phases | 1 amendment (phase 5: CI e2e split into 2 matrix jobs) | 0 overrides
- **22** — OpenTelemetry profile (5 phases). 5 phases, 2 amendments, 0 overrides; OTel export proven end to end in CI (0b7b70e)
- **23** — reliable scheduled runs (MAP #23, part 1) (5 phases). 5 phases | 1 amendment (restore puts .env back first) | retry resumes at the Failed Step, Incremental state survives losing .adops/ on Postgres, backup/restore playbook tried on the Mac
- **24** — Finish MAP #23 (5 phases). 5 phases | 2 amendments (dbt Lock doc moved to phase 3; rewind without extract_state) | per-Pipeline locks + Run Slots on Postgres, dbt Lock, adops backfill; soak test is next
- **25** — soak test of the parallel-Pipelines build with injected faults (5 phases). 5 phases, 3 amendments, 1 override (24 h soak) — soak record in promotion.md; 3 big bugs deferred: killed CLI run left STARTED, no Dagster retention, Warehouse switch in place
- **26** — Fix the three big bugs the horizon-25 soak found (6 phases). 6 phases, 2 amendments, 1 override (switch e2e: plain switch does not reproduce the soak bug) — run liveness, History Purge, Warehouse Identity; uncommitted phases 4-6
- **27** — MAP #24 (5 phases). 5 phases, 0 amendments, 0 overrides; MySQL/MariaDB + SQL Server Sources, Connector Test Suite + 3 Connector Jobs (44-52 s); branch h27-sql-sources, draft PR #2, not merged
- **28** — MAP #25 (6 phases). 6 phases, 0 amendments, 0 overrides | plain scaffold (starter Pipeline, dbt, Sync example, grafana) + adops upgrade (owned files, Pin, compose Server blocks)
- **29** — MAP #29 (7 phases). 7 phases (Identifier Guard, Heartbeat, Disk Alert, Deploy State clear, server-rollback, rollback workflow, AWS-proven single-VM playbook); 0 amendments, 0 overrides
- **30** — MAP #30 (7 phases). 7 phases (1 replan to rev 1 after trial 1; 0 amendments, 0 overrides); headless >2 min dev run polled via run_status to success
- **31** — Build the adops project website per the agreed website plan (grilled 2026-12-04) (5 phases). 5 phases (1 amendment, 0 overrides); site live on GitHub Pages, adops 0.8.1 on PyPI with Homepage/Documentation links to it
- **32** — Fix the run-correctness gaps the soak left behind (6 phases). 6 phases, 1 amendment; run --all dependency order, stale load drop, unstamped folder move-aside; h24 Postgres tests found+fixed first-load race and empty full-refresh reads
- **33** — Volume-anomaly Checks over load history (6 phases). 6 phases; volume_anomaly halts stage/prod Sync tables on spikes/drops vs load history (ADR-0021); Postgres Server e2e proves halt (local 8/8, CI not yet run)
- **34** — h34 (6 phases). 6/6 phases (Environment Warehouse port; old build_* shims and copied fakes gone), 1 amendment; unit gate 100%; uncommitted, CI e2e not yet run
- **35** — Move the run lifecycle into application/ (refactor candidate 3 from the Environment Wareho (6 phases). 6/6 phases (run lifecycle + run --all in application/; interface thin adapters); unit gate 100%; pushed 4ff6032, CI 47563033621 green first run
- **36** — Merge the five adops-schema stores into one (refactor candidate 4 from the Environment War (4 phases). 4 phases, 0 amendments, 0 overrides; five adops-schema stores merged into adops_store.py; pushed 7f19107, CI green
- **37** — Add a MongoDB Source per ADR-0017/0018 (Heavy reads), covered by the Connector Test Suite (6 phases). 6 phases, 2 amendments, 0 overrides; MongoDB Source (Full Refresh) + connector-mongo CI job; on branch h37-mongodb-source, draft PR #3, CI run 47661307602 green
- **38** — Incremental MongoDB Syncs (6 phases). 6/6 phases (Incremental Mongo Syncs: cursor_field_present, $gte read + merge on _id, Mongo backfill, connector cases, docs); 0 amendments, 0 overrides

## Open questions blocking the path

- [open] horizon 29 — the e2e test `test_killed_cli_backfill_fails_alerts_once_and_frees_the_schedule[postgres]` failed once at `dagster schedule stop` (passed on rerun); `set_schedule` hides stderr. **Gates #39.**
- horizon 8 — what did first user feedback on Promotion say (runner setup, fork policy, 30-minute lock)? Needs real users; gates no candidate.
- horizon 13 — how often is a PR's accepted-change record exercised in its Branch before merge? Needs real PR traffic; gates no candidate.
- Seven horizon-37 questions (how Incremental Mongo reads, merges and backfills) were answered by horizon 38 but are not yet marked resolved in `blockers.md`; the next PLAN run should mark them.

## Beyond current visibility

- **Left out for thin evidence:** load-history retention and a CLI view of it (h21/h33), Oracle (h27), Reverse Sync into databases other than Postgres (h5/h27), a retry-delay setting, an `adops backup` command.
- **Criterion 10** ("every Verified Source passes the E2E suite") is treated as met by decision: the user chose per-Source connector CI jobs for MySQL, SQL Server and MongoDB in horizons 27 and 37.
- **Analytics Agent** is deferred to v1.1 (ADR-0010); a **big-data Warehouse** is deferred (ADR-0019); Snowflake, BigQuery, Redshift or a managed service would need REVISE-VISION first.
- This tail is re-derived on every run and gets sharper as horizons land.
