# Planning Brief — next horizon after horizon 23 (reliable scheduled runs, part 2)

Written 2026-11-30 by horizon 23's PLAN run (Stage 3.5). A scope hint for the next planner, not a phase list.

## Recommended scope

Finish MAP #23 with the three items the user deferred: parallel Pipelines on a Postgres Server, a backfill command, and the multi-day soak test with injected faults (Source drop mid-Sync, disk full, reboot). The soak test exercises this horizon's retry-from-Failed-Step, Incremental state restore from the Warehouse and the backup/restore playbook together. It also answers the two open h17 overlap questions and deploy-while-running on DuckDB. Concurrency has to start with an explicit user decision that replaces or keeps h8's Warehouse-wide lock and max_concurrent_runs 1. The planner may need to split this into two horizons: concurrency plus backfill as code, and the soak test as a trial. The soak findings should decide whether automated backups, a crash-surviving resume tag and a retry e2e test are worth building, and they feed MAP #28's single-VM playbook and dead-Server monitor.

## Unknowns

- Is the Warehouse lock really one per Warehouse (fixed Postgres ADVISORY_LOCK_KEY) and not one per Pipeline, as the h13/h18 discoveries say? If so, what would parallel Postgres Pipelines have to lock on instead?
- Can two Pipelines on one Postgres Warehouse run at once safely when they share the adops schema tables (load history, fingerprints, deploy state, snapshots) and dbt targets?
- Does a dbt Transform from Pipeline A conflict with a Sync or Transform from Pipeline B on shared models or raw schemas when both run at the same time?
- What does a backfill have to do: reset an Incremental cursor to a date, reload a window, or rerun dbt over a range? How does it work with dlt state kept in the Warehouse (_dlt_pipeline_state)?
- Must a backfill write Load Records, reset freshness or touch Step Fingerprints? And may it run in stage/prod while the Server is scheduling runs?
- Does restoring dlt state from the Warehouse hold up when a Source drops mid-Sync, the disk fills up or the host reboots, or can it leave an older cursor than the data and so duplicate rows?
- h17 overlap questions: does a scheduled run on an old release that finishes after a changed-only deploy leave fingerprints that do not match the data? And does plan_deploy running before the lock is taken matter?
- Does deploy-while-running work on a DuckDB Server (flock, release switch, DuckDB lock release race)? Nobody has tried it yet.
- Can the e2e budget (about 8 of 20 min left per job) fit a resume-from-Failed-Step case if the 300 s retry delay gets an env knob, or does it need its own CI job?
- Does the in-process resume dict, which is lost on a crash, behave as h12 assumes when a reboot hits during the retry wait in a soak test? That case should give FAILURE, one alert and a full run on the next tick.

## Research before planning

- Read decisions.md h7, h8, h12, h13 and h18 lock lines plus horizon 23's new superseded/Clarification entries before choosing a concurrency model.
- Read src/adops/infrastructure/warehouse_lock.py and where run_in_environment takes and releases the lock (run_command.py _holding_lock).
- Check Dagster 1.13.30 QueuedRunCoordinator tag_concurrency_limits and per-job limits, which could allow parallel runs while still serializing each Pipeline.
- Check dlt 1.32.0 for resetting or overriding incremental state (initial_value, end_value, dlt pipeline reset/drop) as the basis for a backfill.
- Read horizon-18 roadmap.md conflicts at lines ~454, 582 and 687 for the open scheduled-run vs deploy overlap questions the soak test must answer.
- Read the new docs/playbooks/back-up-and-restore-a-server.md and its recorded restore trial; the soak test should run it again under faults.
- Check free disk and the cost of a multi-day soak host (Mac host vs a credit-guarded AWS VM) before designing fault injection.

## Decisions the next horizon cannot avoid

- Concurrency model for Postgres Servers: keep h8's one Warehouse-wide lock, or move to a per-Pipeline lock (or a lock per shared resource), and what max_concurrent_runs becomes.
- Whether DuckDB Servers stay strictly serial (one writer file) while Postgres Servers allow parallel runs.
- What a backfill command does (cursor rewind vs window reload vs full refresh), in which Environments it runs, and whether it needs the Server paused.
- Whether resume-from-Failed-Step gets an e2e test, which means adding an env knob for the 300 s retry delay (h7 fixed it), or stays unit-only.
- Where the multi-day soak test runs (Mac host, Linux VM, AWS), how long it runs, which faults it injects, and whether it is a manual trial or automated.
- Whether the soak results trigger automated backups or a backup command (deferred because the user asked only for a playbook).

## Artifacts to inspect

- src/adops/infrastructure/warehouse_lock.py
- src/adops/interface/run_command.py (run_in_environment, _holding_lock, result_output)
- src/adops/infrastructure/dagster_server.py (run_pipeline op, resume dict, MAX_RETRIES/RETRY_DELAY_SECONDS)
- src/adops/templates/server/dagster.yaml (max_concurrent_runs 1, max_resume_run_attempts 0)
- src/adops/application/run_pipeline.py (resume_from, PASSED_EARLIER, _recording_loads run_id)
- src/adops/infrastructure/dlt_sync.py (_warehouse_pipeline, restore_from_destination, local_state_dir)
- src/adops/infrastructure/release_folders.py and src/adops/interface/server.py (release pinning per worker)
- tests/e2e/test_server.py and .github/workflows/ci.yml (e2e job times vs 20 min timeout)
- docs/playbooks/back-up-and-restore-a-server.md
- docs/roadmaps/agentic-dataops/horizons/horizon-18-deploys-rerun-only-changed-steps-roadmap.md (overlap conflicts)
