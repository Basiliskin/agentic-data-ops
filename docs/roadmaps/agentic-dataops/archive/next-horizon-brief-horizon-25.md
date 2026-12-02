# Planning Brief — next horizon after horizon 24 (soak test)

Written 2026-11-30 by horizon 24's PLAN run (Stage 3.5). A scope hint for the next planner, not a phase list.

## Recommended scope

Run a user-scoped, multi-day soak trial of a Server on the parallel-Pipelines build, at minimum on Postgres with two or more Pipelines on their own Schedules plus a DuckDB Server for deploy-while-running. Inject the faults the user named: Source drop mid-Sync, disk full, reboot, and a killed load with a pending dlt package. Also run a backfill against live scheduled runs. Force the two h17 overlaps (an old-release run finishing after a changed-only deploy; plan_deploy before the lock) instead of waiting for them. Use the faults to exercise h23's retry-from-Failed-Step, the restore of Incremental state from the Warehouse, and the backup/restore playbook. Also observe what this horizon deferred: dlt _dlt_* first-creation races and dbt Lock wait timeouts. Judge each scenario by fixed checks: no duplicate primary keys, cursor never moves back, one alert per failure, Load Records correct, next tick recovers. Fix only what breaks, then decide from the evidence whether automated backups, a crash-surviving resume tag or a retry e2e test (with a retry-delay knob) are worth building. If the fixes are large, split them into a follow-up horizon. Results feed MAP #28's single-VM playbook and dead-Server monitor.

## Unknowns

- When two brand-new Pipelines load into the same fresh raw_<source> at once, can dlt's own first-time creation of _dlt_loads/_dlt_version/_dlt_pipeline_state race? This horizon deferred it to the soak test.
- If a Source drops mid-Sync, the disk fills or the host reboots, can dlt state restored from the Warehouse hold an older cursor than the loaded data (duplicates) or a newer one (skipped rows)? Still unproven.
- Killed load with a pending dlt package in .adops/dlt/<env>: on the next run (or after a release switch), does dlt replay it, drop it or fail? And does the restored Incremental Cursor agree with the replayed data?
- h17 overlap: a scheduled run on an old release finishes after a changed-only deploy. Does it save Step Fingerprints that no longer match the data? Parallel Pipelines now make this overlap more likely.
- h17 overlap: plan_deploy reads fingerprints before it takes the lock. Can a concurrent run of another Pipeline, or of the same one, make the changed-only plan stale?
- Deploy-while-running on a DuckDB Server (flock, release switch, DuckDB file-lock release race): still never tried.
- Under parallel Postgres runs, does a long dbt build push other Pipelines' Transforms past the 30-min dbt Lock wait into TransformBusyError (not retried)? How often over days?
- Can a Sync from Pipeline B that loads raw tables while Pipeline A's Transform reads them give half-loaded inputs or lock waits? The dbt Lock serializes only Transforms.
- If a reboot hits during the 300 s retry wait, the in-process resume dict is lost. Does that really give FAILURE, one alert and a full run on the next tick, as h12/h23 assume?
- Does a backfill that overlaps a scheduled run of the same Pipeline, or a crash mid-backfill, leave the Incremental Cursor rewound, which would mean repeated reloads on later runs?
- Does the back-up-and-restore playbook still restore a consistent Server (adops schema, _dlt_pipeline_state, release folders) when the backup is taken during parallel runs?
- With Run Slots per Pipeline, does the Postgres Server's memory and disk (dbt, dlt staging, Dagster storage, logs) stay bounded over a multi-day run?

## Research before planning

- Read horizon-24's roadmap.md plus its status and discoveries once it lands. Check what shipped in practice versus stage3-phases.json: the Pipeline Lock keys, the dbt Lock, the Run Slot tags and the backfill rewind.
- Read docs/roadmaps/agentic-dataops/horizons/horizon-18-deploys-rerun-only-changed-steps-roadmap.md conflicts (~lines 454, 582, 687) for the exact overlap questions to turn into soak scenarios.
- Read docs/playbooks/back-up-and-restore-a-server.md and its recorded restore trial. The soak test should rerun it under load and faults.
- Read the horizon-20 AWS DuckDB trial and the h16/h19 real-runner trial docs. Reuse their host setup, credit guards and teardown for a multi-day host.
- Check dlt 1.32.0 behavior for pending load packages after a kill (pipeline.has_pending_data, the load folder) and how restore_from_destination treats a local state dir that is ahead of or behind the Warehouse.
- Check how to inject faults on each candidate host: Source drop (docker stop/pause Postgres source or iptables), disk full (small loop/tmpfs volume or fallocate), reboot (VM restart vs docker restart), kill -9 of the Dagster run subprocess.
- Measure free disk and estimate a multi-day host's cost (Mac/OrbStack vs credit-guarded AWS VM) before designing anything (user memory: OrbStack VMs once filled the disk).
- Read decisions.md for the new h24 lines superseding h8 lock scope and the h7/h23 single run slot on Postgres, so soak expectations match the current rules.

## Decisions the next horizon cannot avoid

- Where the soak runs (Mac, local Linux VM, AWS), how many days, and whether it runs on Postgres, DuckDB or both Servers.
- Manual trial with a written log vs scripted fault-injection harness, and whether any of it becomes a CI e2e case.
- Which faults are in scope and the pass criterion for each (no duplicate PKs, cursor not backwards, one alert, Load Record correctness, next tick recovers).
- Whether resume-from-Failed-Step gets an e2e test via an env knob for the fixed 300 s RETRY_DELAY_SECONDS (h7), or stays unit-only plus soak observation.
- How to make the h17 overlaps happen on purpose (stretch a run, deploy mid-run) vs only observing them if they occur.
- What soak findings trigger building automated backups/a backup command, a crash-surviving resume tag, or a guard for dlt _dlt_* first-creation races.
- Whether a backfill runs during the soak (concurrent with scheduled runs, and killed mid-way) as part of the fault matrix.
- Whether soak fixes ship in the same horizon or are split into a follow-up horizon, as h19/h20 did with trial plus fixes.

## Artifacts to inspect

- src/adops/infrastructure/warehouse_lock.py (pipeline_lock_key, dbt_lock, shared Warehouse-wide key)
- src/adops/infrastructure/dagster_server.py (MAX_RETRIES 3, RETRY_DELAY_SECONDS 300, resume dict, job tags adops/pipeline, adops/serial)
- src/adops/templates/server/dagster.yaml (max_concurrent_runs, tag_concurrency_limits, max_resume_run_attempts 0)
- src/adops/infrastructure/dlt_sync.py (CursorRewind, restore_from_destination, local_state_dir, pipeline_name per Step)
- src/adops/application/run_pipeline.py (resume_from, PASSED_EARLIER, TransformBusyError, RETRYABLE_ERRORS)
- src/adops/interface/run_command.py (_holding_lock, plan_deploy ordering, save_settings_marker, run --all --changed)
- src/adops/interface/backfill_command.py and src/adops/infrastructure/dbt_transform.py (LockedTransform)
- src/adops/infrastructure/{step_fingerprint_store,load_history_store,deploy_state_store,schema_snapshot_store,freshness_state_store}.py
- src/adops/infrastructure/release_folders.py and src/adops/interface/server.py (release pinning, freshness tick, DuckDB lock wait)
- docs/playbooks/back-up-and-restore-a-server.md, docs/playbooks/promotion.md (lock and backfill sections)
- tests/e2e/test_server.py, tests/e2e/test_demo_sync.py, .github/workflows/ci.yml (20-min timeout per matrix job)
- docs/roadmaps/agentic-dataops/horizons/horizon-18-deploys-rerun-only-changed-steps-roadmap.md and horizon-23-reliable-scheduled-runs-roadmap.md

