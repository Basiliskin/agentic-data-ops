# Horizon 23 — Scheduled runs resume and recover their state

## 🎯 What are we trying to achieve?

When a scheduled stage/prod run fails on an outage, its Server Retry starts at the Failed Step instead of redoing every Step. Steps that already passed show as "passed in an earlier try". A dbt Transform that hits an unreachable Warehouse is now retried at all. An Incremental Sync keeps its cursor after `.adops/` is lost on a Postgres Warehouse, because the state is restored from the Warehouse. A playbook says what to back up on a Server and how to restore it, and it was tried once for real.

## 🧠 Why does this change need to happen?

Today a Server Retry reruns the whole Pipeline (h7), so a Sync that already finished loads again after a dbt outage, and a dbt outage is never retried in the first place. Nobody has proven that losing `.adops/` leaves Incremental Syncs correct, and nothing tells an operator which pieces of Server State they must keep. This is MAP #23, part 1. Parallel Pipelines, backfill and the soak test come next.

## At a glance

- **Phases:** 5
- **Complexity:** Medium. One new StepStatus and resume rule in application, the Dagster op keeps the resume Step per run, one adapter setting, one playbook
- **Main risk:** a lock-time failure in a later attempt could rewind the resume point to Step 1. The no-rewind rule `RunResult.resume_from(previous)` and its test guard this
- **Target:** 100% line+branch coverage kept; no new e2e (the 300 s retry delay is fixed); no secret in Dagster storage on a resumed attempt
- **Testing focus:** Dagster retry harness with `retry_delay_seconds=0`, Postgres-backed dlt restore tests, one real restore on the Mac host

## Order of work

```
Phase 1 — Report an unreachable Warehouse from dbt Transform
        ↓  (Phase 2 needs: nothing; runs in order)
Phase 2 — Add a resume start Step to Pipeline runs
        ↓  (Phase 3 needs: resume-start-for-pipeline-run)
Phase 3 — Start Server Retries at the Failed Step
        ↓  (Phase 4 needs: nothing; runs in order)
Phase 4 — Test Incremental Sync State restore after losing .adops/
        ↓  (Phase 5 needs: incremental-state-survives-lost-folder)
Phase 5 — Document Server backup and restore in a playbook
```

```mermaid
graph TD
  transform_reports_warehouse_unreachable["1. Report an unreachable Warehouse from dbt Transform (transform-reports-warehouse-unreachable)"]
  resume_start_for_pipeline_run["2. Add a resume start Step to Pipeline runs (resume-start-for-pipeline-run)"]
  server_retry_starts_at_failed_step["3. Start Server Retries at the Failed Step (server-retry-starts-at-failed-step)"]
  incremental_state_survives_lost_folder["4. Test Incremental Sync State restore after losing .adops/ (incremental-state-survives-lost-folder)"]
  backup_restore_playbook["5. Document Server backup and restore in a playbook (backup-restore-playbook)"]
  resume_start_for_pipeline_run --> server_retry_starts_at_failed_step
  incremental_state_survives_lost_folder --> backup_restore_playbook
```

### Phase 1 — Report an unreachable Warehouse from dbt Transform

Technical ID: `transform-reports-warehouse-unreachable` · Pipeline Run · cross-cutting · small blast radius

**Goal** — When a dbt Transform Step, or the Step Fingerprint store calls around it, cannot reach the Warehouse, the Step fails with WarehouseUnreachableError. A Server Retry then picks it up, the way it already does for an unreachable Sync.

**Why** — Today any dbt crash is turned into a generic crash and raises TransformFailedError, which is not retryable. So the main case this work is for ('dbt Transform failed on an unreachable Warehouse') is never retried at all. This is one small slice across layers: the adapter detects the outage and the run use case maps it to the retryable error. No other phase builds on its code, because the retry phases use test fakes that report the error directly.

**Changes**

- In DbtTransform.run, when dbt's result is CRASHED, or reports failed models (a Warehouse that drops mid-build usually shows up as failed models), and the Warehouse is a Postgres connection (ResolvedConnection), open one short test connection with the existing DriverConnectionProbe.postgres (src/adops/infrastructure/connection_probe.py). If it fails, raise the port exception WarehouseUnreachable instead of returning CRASHED. A DuckDB Warehouse keeps today's behaviour. Probe only after a crash or failed models, so a healthy run opens no extra connection.
- In PlannedTransformStep._run (run_pipeline.py ~439), catch WarehouseUnreachable before the catch-all and raise WarehouseUnreachableError(pipeline, step). Keep the rule that none of dbt's error text is kept, because it can hold the Warehouse password.
- In FingerprintSavingStep._in_store (run_pipeline.py ~247), map a WarehouseUnreachable from the Step Fingerprint store to WarehouseUnreachableError. Every other error still becomes SyncFailedError with only the error's type name.
- Add unit tests for: dbt crash with an unreachable Postgres Warehouse gives WarehouseUnreachableError and a retryable RunResult; dbt crash with a reachable Warehouse is still TransformFailedError (not retryable); failed models with an unreachable Postgres Warehouse (a mid-build outage) also give WarehouseUnreachableError; failed models with a reachable Warehouse stay ordinary failed-model Check failures, unchanged; the fingerprint store failing to reach the Warehouse before and after the Step is retryable. Every new branch must be covered.

**Files / areas**

- `src/adops/infrastructure/dbt_transform.py`
- `src/adops/application/run_pipeline.py`
- `tests/unit/infrastructure/test_dbt_transform.py`
- `tests/unit/application/test_run_pipeline.py`

**How to verify**

- **dbt outage on Postgres becomes a retryable WarehouseUnreachableError** — `uv run pytest tests/unit/infrastructure/test_dbt_transform.py tests/unit/application/test_run_pipeline.py -q` passes.
- **Reachable Warehouse, DuckDB and healthy runs behave as before** — A test shows a dbt crash with a reachable Postgres Warehouse still gives TransformFailedError and `RunResult.retryable is False`.
- **Step Fingerprint store outage around a Step is retryable** — test_run_pipeline.py has a test where the fingerprint store raises WarehouseUnreachable when read before the Step, and the RunResult is retryable with WarehouseUnreachableError.
- **No dbt error text kept; psycopg stays in infrastructure** — `grep -rnE '^(import|from) (psycopg|dbt)' src/adops/application/` finds nothing.

**Done when** — A unit test where a dbt Transform crashes because the Postgres Warehouse cannot be reached gets a RunResult whose Transform Step is FAILED with WarehouseUnreachableError and whose RunResult.retryable is True., and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g1: every new branch (probe false/true, DuckDB path, both store mappings) gets a unit test so coverage stays at 100%; ruff passes
- g4: run_pipeline.py only catches the port exception WarehouseUnreachable from application/ports.py. psycopg is used only inside infrastructure/dbt_transform.py and connection_probe.py, and there is no 'pragma: no cover'

<details><summary>Reference — full rubric</summary>

**outage-maps-to-retryable-error** (minScore 8) — When a dbt Transform crashes or reports failed models and the Postgres Warehouse cannot be reached, the Transform Step is FAILED with WarehouseUnreachableError and RunResult.retryable is True. 10 = both the crash path and the failed-models path are proven end to end through run_pipeline, with assertions on the Step status, the error type and RunResult.retryable; 8 = both paths proven, with one assertion checked only indirectly; minScore is the acceptable bar.

Pass:
- `uv run pytest tests/unit/infrastructure/test_dbt_transform.py tests/unit/application/test_run_pipeline.py -q` passes.
- tests/unit/infrastructure/test_dbt_transform.py has a test where dbt returns CRASHED, a Postgres ResolvedConnection is used, the probe reports the Warehouse down, and DbtTransform.run raises the port exception WarehouseUnreachable.
- It also has a test where dbt reports failed models (no crash), the Postgres probe reports the Warehouse down, and WarehouseUnreachable is raised.
- tests/unit/application/test_run_pipeline.py has a test where the Transform port raises WarehouseUnreachable, and the RunResult shows the Transform Step FAILED with WarehouseUnreachableError and `retryable is True`.

Fails if:
- Only the CRASHED path probes the Warehouse, so a Warehouse that drops mid-build (shown as failed models) is still reported as ordinary Check failures and is never retried.
- PlannedTransformStep._run catches WarehouseUnreachable after the generic `except Exception`, so it is still turned into TransformFailedError.
- The adapter returns a new status value instead of raising the port exception, and run_pipeline never maps it.

**healthy-and-reachable-paths-unchanged** (minScore 8) — The probe runs only after a crash or failed models on a Postgres Warehouse. A reachable Warehouse keeps today's result (TransformFailedError, or failed-model Check failures), DuckDB keeps today's behaviour, and a successful run opens no extra connection. 10 = all four cases are tested, including an assertion that the probe is not called on success and on DuckDB; 8 = all four cases tested, with the not-called assertion on one of them; minScore is the acceptable bar.

Pass:
- A test shows a dbt crash with a reachable Postgres Warehouse still gives TransformFailedError and `RunResult.retryable is False`.
- A test shows failed models with a reachable Warehouse still give the same failed-model Check failures as before (the existing failed-model tests in test_dbt_transform.py pass unchanged).
- A test shows a DuckDB Warehouse crash returns CRASHED / TransformFailedError and the probe is never called (for example a fake probe that records calls and is asserted empty).
- A test shows a successful dbt run does not call the probe.
- `grep -n 'probe' src/adops/infrastructure/dbt_transform.py` shows the probe call only inside the crash / failed-models branch.

Fails if:
- The probe runs before every dbt invocation, so each healthy run opens an extra Postgres connection.
- Any crash is now reported as WarehouseUnreachable without probing, so real dbt bugs become retryable and loop through 3 Server Retries.
- The DuckDB path tries to build a Postgres probe and fails with an AttributeError on the connection object.

**fingerprint-store-outage-retryable** (minScore 8) — In FingerprintSavingStep, a WarehouseUnreachable raised by the Step Fingerprint store before or after the Step becomes WarehouseUnreachableError; every other store error still becomes SyncFailedError naming only the error's type. 10 = before-Step, after-Step and other-error cases are all tested with exact error types and messages; 8 = all three tested; minScore is the acceptable bar.

Pass:
- test_run_pipeline.py has a test where the fingerprint store raises WarehouseUnreachable when read before the Step, and the RunResult is retryable with WarehouseUnreachableError.
- It has a test where the store raises WarehouseUnreachable when saving after the Step passed, and the result is retryable with WarehouseUnreachableError.
- It has a test where the store raises some other exception (for example RuntimeError('secret-text')) and the Step error is SyncFailedError whose message contains 'RuntimeError' but not 'secret-text'.

Fails if:
- Only the save after the Step is mapped; a store read failure before the Step is still SyncFailedError and not retried.
- The mapping catches all exceptions as WarehouseUnreachableError, so a programming error in the store becomes retryable.

**no-secret-leak-and-layering** (minScore 8) — The new error paths keep none of dbt's or the driver's error text (it can hold the Warehouse password), and application/ depends only on the port exception. 10 = a test feeds a password-bearing error message and asserts it appears nowhere in the RunResult or its printed output, and the import boundaries hold; 8 = the boundaries hold and the error construction visibly drops the message; minScore is the acceptable bar.

Pass:
- `grep -rnE '^(import|from) (psycopg|dbt)' src/adops/application/` finds nothing.
- `grep -n 'WarehouseUnreachable' src/adops/application/run_pipeline.py` shows it imported from adops.application.ports.
- A test makes the probe or dbt error carry a string like 'password=SENTINEL' and asserts 'SENTINEL' is absent from str(error) for every Step in the RunResult.
- `grep -rn 'pragma: no cover' src/adops/infrastructure/dbt_transform.py src/adops/application/run_pipeline.py` finds nothing new.

Fails if:
- WarehouseUnreachableError is built with `str(exc)` from the psycopg error, so the DSN with its password ends up in the Run Log.
- run_pipeline.py imports DriverConnectionProbe and probes the Warehouse itself, pulling an infrastructure dependency into application/.

Healer hint: If the mid-build outage case fails, the probe is probably only wired into the CRASHED branch; add the same Postgres probe to the failed-models branch and make sure PlannedTransformStep catches WarehouseUnreachable before its catch-all.

</details>

### Phase 2 — Add a resume start Step to Pipeline runs

Technical ID: `resume-start-for-pipeline-run` · Pipeline Run · application · medium blast radius

**Goal** — run_pipeline can start at a named Step. Every earlier Step gets a new Step status, 'passed in an earlier try', which counts as success, writes no Load Record and does not reset freshness. A pure rule picks the next resume Step without ever moving it back.

**Why** — A Server Retry needs a way to skip the Steps that already passed in the same scheduled run. The existing deploy skip path (DeployRun) also marks Accepted-Change Records as seen, so a scheduled retry must not use it. This phase adds a separate input that shares the same start-index path, plus the status and the 'furthest point' rule that the Server code will use. It lands after phase 0 because both edit run_pipeline.py and test_run_pipeline.py; run them in order, not in parallel.

**Changes**

- In ports.py add StepStatus.PASSED_EARLIER = 'passed_earlier' and add it to SUCCEEDED. Do not reuse UNCHANGED.
- In ports.py add a pure method on RunResult, for example resume_from(previous: str | None) -> str | None. It returns the name of the Failed Step (the first Step not in SUCCEEDED), but never an earlier Step than `previous`. A later attempt that fails at lock time or before any Step runs reports its first Step as FAILED, and must keep the earlier, further resume point.
- In run_pipeline add a keyword input resume_from: str | None = None. It sets the same `first` index that DeployRun.start_index sets today (run_pipeline.py ~626), but does not call _saving_seen_records and needs no DeployStateStore. Steps before it get PASSED_EARLIER through a helper next to _unchanged. A Step name that is not in the Pipeline starts at Step 1.
- Add PASSED_EARLIER to the load_records skip list (run_pipeline.py ~709, next to UNCHANGED and DEFERRED). Steps not run again then write no second Load Record, so freshness (which reads 'loaded' Sync records) is not reset.
- Keep one run_id per attempt: do not add a run_id input. _recording_loads still mints a new uuid4 per call.
- Add unit tests for: resume at Step 2 (Step 1 PASSED_EARLIER, Steps 2+ run, no Load Record for Step 1, no Accepted-Change Records marked seen); resume with stage/prod Step Fingerprints (after a failure in the resumed Step only the passed Steps stay saved, because the resumed Step and later ones are forgotten first); a Breaking Change halt and Reverse Sync writing only in stage/prod still behave the same when resumed; RunResult.resume_from covers first failure, a later failure, a lock-time first-Step failure after an earlier point (keeps the earlier point), and no failure.

**Files / areas**

- `src/adops/application/ports.py`
- `src/adops/application/run_pipeline.py`
- `tests/unit/application/test_run_pipeline.py`
- `tests/unit/application/fakes.py`

**How to verify**

- **Steps before the resume Step are PASSED_EARLIER and not run** — `uv run pytest tests/unit/application/test_run_pipeline.py -q` passes.
- **Resumed runs write no Load Record or seen marks for skipped Steps** — A stage/prod resume test asserts the fake load-history store received no row for the PASSED_EARLIER Step and did receive rows for the Steps that ran.
- **RunResult.resume_from picks the Failed Step and never moves back** — A test with Step 1 FAILED and previous=None returns Step 1's name.
- **Step Fingerprint, Breaking Change and Reverse Sync rules hold when resumed** — A stage/prod resumed-run test where the resumed Step fails asserts the fake fingerprint store holds fingerprints for the earlier passed Steps and none for the failed Step or later Steps.
- **Change stays pure application code** — `grep -rnE 'import (dagster|dlt|typer)|from (dagster|dlt|typer)|os\.environ' src/adops/application/` finds nothing.

**Done when** — run_pipeline(..., resume_from='<Step>') marks every earlier Step PASSED_EARLIER and writes no Load Record for them, and RunResult.resume_from never returns a Step earlier than the one it is given. Both are proven by unit tests in tests/unit/application/test_run_pipeline.py., and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g1: every new branch (resume_from set/unset/unknown, the no-rewind rule) is unit-tested; 100% line and branch coverage holds
- g4: the changes are pure Python in application/; nothing imports dagster, dlt or os.environ, and there is no 'pragma: no cover'

<details><summary>Reference — full rubric</summary>

**earlier-steps-passed-earlier** (minScore 8) — run_pipeline(..., resume_from='<Step>') runs no port for any earlier Step, marks each of them StepStatus.PASSED_EARLIER, and PASSED_EARLIER counts as success. 10 = tested for resume at a middle Step, at Step 1, and at an unknown Step name (starts at Step 1), with assertions that the fakes for skipped Steps were never called; 8 = middle-Step and unknown-name cases tested with never-called assertions; minScore is the acceptable bar.

Pass:
- `uv run pytest tests/unit/application/test_run_pipeline.py -q` passes.
- `grep -n 'PASSED_EARLIER' src/adops/application/ports.py` shows the member with value 'passed_earlier' and its inclusion in SUCCEEDED.
- A test resumes at Step 2 and asserts Step 1 is PASSED_EARLIER, the fake Sync for Step 1 recorded no call, and Steps 2+ ran.
- A test passes a resume_from name not in the Pipeline and asserts every Step ran from Step 1.
- A test with resume_from omitted asserts the result is the same as before this phase (no Step is PASSED_EARLIER).

Fails if:
- resume_from reuses UNCHANGED for skipped Steps, so output and telemetry cannot tell a retry skip from a deploy skip.
- An unknown resume Step name skips every Step and returns a run that looks fully successful.

**no-deploy-or-load-side-effects** (minScore 8) — A resumed run writes no Load Record for PASSED_EARLIER Steps (so freshness is not reset), does not mark Accepted-Change Records as seen, and needs no DeployStateStore. 10 = all three are asserted in tests against the stage/prod fakes, and a new run_id is still minted per call; 8 = Load Record and seen-record assertions present; minScore is the acceptable bar.

Pass:
- A stage/prod resume test asserts the fake load-history store received no row for the PASSED_EARLIER Step and did receive rows for the Steps that ran.
- The same or another test asserts the fake applied-records store had no 'seen' marking call during a resumed run.
- A test calls run_pipeline with resume_from and no DeployStateStore / DeployRun and it completes without error.
- `grep -n 'PASSED_EARLIER' src/adops/application/run_pipeline.py` shows it in the load_records skip set next to UNCHANGED and DEFERRED.
- Two resumed calls in one test produce different run_id values in their Load Records.

Fails if:
- resume_from is implemented by building a DeployRun internally, so a scheduled retry marks Accepted-Change Records as seen and later deploys skip them.
- PASSED_EARLIER is missing from the load_records skip list, so each retry writes a second 'loaded' Sync row and freshness looks newer than the data.

**resume-from-no-rewind-rule** (minScore 8) — RunResult.resume_from(previous) returns the first Step not in SUCCEEDED, but never a Step earlier than `previous`, and None when nothing failed. 10 = first failure, later failure, lock-time first-Step failure after an earlier point, and no-failure cases are each tested with exact Step names; 8 = all four tested; minScore is the acceptable bar.

Pass:
- A test with Step 1 FAILED and previous=None returns Step 1's name.
- A test with Steps 1-2 passed and Step 3 FAILED returns Step 3's name.
- A test with previous='<Step 3>' and a RunResult whose first Step is FAILED (lock-time failure) returns Step 3's name.
- A test with all Steps succeeded returns None.
- The method is a pure function on RunResult: `grep -n 'def resume_from' src/adops/application/ports.py` finds it and its body calls no port or store.

Fails if:
- resume_from returns the first FAILED Step without comparing to previous, so a lock-time failure in attempt 2 rewinds attempt 3 to Step 1 and redoes the finished Sync.
- A PASSED_EARLIER Step is treated as not succeeded, so the resume point never advances past it.

**fingerprint-and-halt-rules-hold-on-resume** (minScore 7) — Resuming keeps the h19 rule that only passed Steps keep Step Fingerprints, a Breaking Change still halts the run, and Reverse Sync still writes only in stage/prod. 10 = each rule has its own resumed-run test; 8 = fingerprint and Breaking Change tested on a resumed run; minScore is the acceptable bar.

Pass:
- A stage/prod resumed-run test where the resumed Step fails asserts the fake fingerprint store holds fingerprints for the earlier passed Steps and none for the failed Step or later Steps.
- A resumed-run test with a Breaking Change in the resumed Sync asserts the run halts with the same status as an unresumed run.
- A resumed-run test in a dev Environment asserts the Reverse Sync fake recorded no write.

Fails if:
- The resumed Step's old fingerprint is not forgotten before it runs, so a failed retry leaves a stale fingerprint and the next deploy skips a Step that never passed.
- PASSED_EARLIER Steps have their fingerprints re-saved with the new run, overwriting the original values.

**application-layer-purity** (minScore 8) — All changes live in application/ and tests, with no framework or environment access. 10 = no new import beyond the standard library and adops.application/domain, and fakes.py extended rather than real adapters used; 8 = no forbidden import; minScore is the acceptable bar.

Pass:
- `grep -rnE 'import (dagster|dlt|typer)|from (dagster|dlt|typer)|os\.environ' src/adops/application/` finds nothing.
- `git diff --stat` for this phase touches no file under src/adops/infrastructure/ or src/adops/interface/.
- `grep -rn 'pragma: no cover' src/adops/application/` shows only TYPE_CHECKING uses.

Fails if:
- The resume Step is read from an environment variable inside run_pipeline instead of a keyword input.
- run_pipeline imports the Dagster run_id to key retry state, leaking the Server framework into application/.

Healer hint: If the lock-time case fails, RunResult.resume_from is probably returning the first FAILED Step without comparing it to `previous`; compare Step positions in the Pipeline order and return the later of the two.

</details>

### Phase 3 — Start Server Retries at the Failed Step

Technical ID: `server-retry-starts-at-failed-step` · Server Scheduling · cross-cutting · medium blast radius

**Goal** — On a stage/prod Server, each Server Retry (up to 3, 300 s apart, still holding the single run slot) runs the Pipeline from its Failed Step. Steps that passed in an earlier try are shown as 'passed in an earlier try'. The run's retries keep reusing its pinned release folder.

**Why** — Today a retried scheduled run re-runs every Step, which redoes finished Syncs and Transforms after a short outage. Dagster's own per-op re-execution cannot help, because each Pipeline is one op on purpose. So the op remembers the furthest Failed Step for its Dagster run and passes it to the Pipeline run on the next try. Labelled cross-cutting: the core change is the Dagster op in infrastructure/dagster_server.py, plus its wiring in interface/server.py and interface/run_command.py, as one small slice of the Server Scheduling context.

**Changes**

- In dagster_server.py change the runner type from Callable[[str], RunResult] to one that also takes the resume Step (str | None). In the run_pipeline op (~135-146), keep an in-process dict, held by the job-building closure and keyed by context.run_id, that stores the resume Step. On a retryable failure with retries left, update it with result.resume_from(previous) and raise RetryRequested as today. Drop the entry when the run ends. If the process crashes the entry is lost, and max_resume_run_attempts 0 already turns that into a FAILURE and a full run on the next tick. Write no new run tag or metadata.
- Keep MAX_RETRIES, RETRY_DELAY_SECONDS, the retryable errors, the one-op-per-Pipeline job shape and in_process_executor unchanged. test_jobs_have_one_op_run_in_process_and_no_partitions must pass untouched.
- In server.py _runner (~106-117), accept the resume Step and pass it to run_in_environment. _run_once keeps reporting a lock-time or unexpected failure as first Step FAILED; the no-rewind rule in RunResult.resume_from keeps the furthest point.
- In run_command.py, give run_in_environment a resume_from keyword that it passes to run_pipeline. In result_output (~847-852), print 'step <name>: passed in an earlier try' for PASSED_EARLIER.
- Change the module docstring of dagster_server.py (lines 3-4) and the comment in templates/server/dagster.yaml that say a retry always re-runs the whole Pipeline. In docs/roadmaps/agentic-dataops/decisions.md, mark the first half of the h7 line (decisions.md:47) as superseded (a retry now starts at the Failed Step; holding the single run slot stays), and add a Clarification to the h12 max_resume_run_attempts 0 line (decisions.md:84) saying the decision stands with its reasoning updated.
- Extend the Server test harness in test_dagster_server.py (lines 83-106) to record the resume Step per call. Add tests for: Sync passed then dbt Transform WarehouseUnreachableError, so the retry starts at the Transform and runs only the Transform and the Reverse Sync; a first-Step failure, so the retry starts at Step 1; a non-retryable failure, so there is no retry; a lock-time first-Step failure in attempt 2 after a Transform failure in attempt 1, so attempt 3 still starts at the Transform. Use retry_delay_seconds=0.
- Extend test_a_run_and_its_retry_read_only_the_release_current_named_at_start (tests/unit/interface/test_server.py:508) for a retry that starts mid-Pipeline, and run test_no_secret_reaches_dagster_storage and the tags SENTINEL check (test_server.py:519) over a resumed attempt.
- In decisions.md, also add a Clarification under the h21 Load Record run id line: each Server Retry attempt mints its own run id (one trace per attempt, as in h22), and Steps that passed in an earlier try write no Load Record.

**Files / areas**

- `src/adops/infrastructure/dagster_server.py`
- `src/adops/interface/server.py`
- `src/adops/interface/run_command.py`
- `src/adops/templates/server/dagster.yaml`
- `docs/roadmaps/agentic-dataops/decisions.md`
- `tests/unit/infrastructure/test_dagster_server.py`
- `tests/unit/interface/test_server.py`

**How to verify**

- **Server Retry runs only from the Failed Step** — `uv run pytest tests/unit/infrastructure/test_dagster_server.py -q` passes.
- **In-process resume state is keyed per run and cleaned up** — A test runs a job to success after one retry and asserts the job-building closure's resume dict (or an exposed accessor) holds no entry for that run_id.
- **Resumed retries reuse the pinned release and leak no secret** — `uv run pytest tests/unit/interface/test_server.py -q` passes.
- **Operator sees 'passed in an earlier try' and docs no longer say full rerun** — A unit test renders result_output for a RunResult with a PASSED_EARLIER Step and asserts the line 'step <name>: passed in an earlier try'.
- **Dagster retry state stays in infrastructure; application gets only a Step name** — `git diff` for this phase adds no line importing a dagster module to src/adops/application/ or src/adops/interface/run_command.py (run_command.py already imports DagsterOrchestrator; that import stays as is).

**Done when** — A unit test in tests/unit/infrastructure/test_dagster_server.py where a scheduled run's Sync passes and its dbt Transform fails with WarehouseUnreachableError shows that the next Server Retry starts at the Transform Step., and every check under *How to verify* passes its bar.

**Depends on** — Phase 2 (`resume-start-for-pipeline-run`)

**Guards**

- g1: each new branch in dagster_server.py, server.py and run_command.py (resume Step set/unset, dict update and cleanup, the new printed line) is unit-tested with the retry_delay_seconds=0 harnesses; there is no e2e retry case because the 300 s delay has no knob
- g2: templates/server/dagster.yaml is only edited (a comment), so the wheel file list in ci.yml stays the same
- g3: no e2e test is added or changed, so the e2e matrix job times are unaffected
- g4: the dagster-specific retry state stays in infrastructure/dagster_server.py; application/ gets only the resume Step name

<details><summary>Reference — full rubric</summary>

**retry-starts-at-failed-step** (minScore 8) — In the Dagster job, after a Sync passes and the dbt Transform fails with WarehouseUnreachableError, the next Server Retry calls the runner with the Transform as resume Step, and only the Transform and Reverse Sync run. 10 = the harness records the resume Step per attempt and the tests cover Transform failure, first-Step failure, non-retryable failure and lock-time-after-Transform failure; 8 = the first three covered plus the Transform case asserts which Steps ran; minScore is the acceptable bar.

Pass:
- `uv run pytest tests/unit/infrastructure/test_dagster_server.py -q` passes.
- A test with retry_delay_seconds=0 records resume Steps [None, '<transform>'] for attempts 1 and 2 when attempt 1's Sync passes and Transform raises WarehouseUnreachableError.
- A test where Step 1 fails retryably records resume Steps [None, '<step 1>'] (or [None, None]) and Step 1 runs again.
- A test with a non-retryable failure (for example TransformFailedError) records exactly one runner call.
- A test where attempt 1 fails at the Transform and attempt 2 fails at lock time (first Step FAILED) records attempt 3's resume Step as the Transform.
- `uv run pytest tests/unit/infrastructure/test_dagster_server.py -k test_jobs_have_one_op_run_in_process_and_no_partitions` passes with that test unchanged.

Fails if:
- The op stores the resume Step in a local variable inside the op body, so it resets on every Dagster retry and each retry still starts at Step 1.
- The op keeps the result.failed Step directly instead of calling result.resume_from(previous), so a lock-time failure in attempt 2 rewinds attempt 3 to Step 1.

**retry-state-lifecycle** (minScore 8) — The resume Step lives only in an in-process dict keyed by Dagster run_id, is dropped when the run ends (success, non-retryable failure, or retries used up), and is never written to Dagster storage as a tag or metadata. 10 = tests assert the dict is empty after each end path, two concurrent run_ids do not share state, and no new tag/metadata exists; 8 = cleanup after success and after retries exhausted asserted, and no tag/metadata; minScore is the acceptable bar.

Pass:
- A test runs a job to success after one retry and asserts the job-building closure's resume dict (or an exposed accessor) holds no entry for that run_id.
- A test runs out of retries (MAX_RETRIES attempts all retryable) and asserts the entry is gone and the run status is FAILURE.
- `grep -nE 'add_output_metadata|tags=|RunTag' src/adops/infrastructure/dagster_server.py` shows no new tag or metadata carrying the resume Step.
- `grep -n 'MAX_RETRIES\|RETRY_DELAY_SECONDS' src/adops/infrastructure/dagster_server.py` shows the values 3 and 300 unchanged.

Fails if:
- The dict entry is only deleted on success, so a run that exhausts its retries leaves an entry and a later run that reuses the closure grows memory forever.
- The resume Step is stored as a module-level global keyed by Pipeline name, so the next scheduled run of the same Pipeline starts mid-Pipeline.

**release-pin-and-secret-safety** (minScore 8) — A retry that starts mid-Pipeline reads only the release folder named at the run's start, and no secret reaches Dagster storage or tags in a resumed attempt. 10 = the release-pin test and both secret checks run over a resumed attempt with assertions specific to that attempt; 8 = release-pin test extended and secret check covers a resumed attempt; minScore is the acceptable bar.

Pass:
- `uv run pytest tests/unit/interface/test_server.py -q` passes.
- test_a_run_and_its_retry_read_only_the_release_current_named_at_start has a case where the retry starts at a later Step and, after 'current' is repointed between attempts, the retry still reads the original release.
- test_no_secret_reaches_dagster_storage and the tags SENTINEL check run over a run whose second attempt was resumed and find no SENTINEL value.

Fails if:
- server.py _runner re-resolves releases/current on each call, so a deploy between attempts makes the resumed retry run new code against old state.
- The resume Step is logged in a Dagster event message together with the resolved connection, putting the DSN into Dagster storage.

**operator-output-and-docs** (minScore 8) — run_command's result output prints 'step <name>: passed in an earlier try' for PASSED_EARLIER Steps, and the user-facing docstring and the Server dagster.yaml template no longer claim a retry re-runs the whole Pipeline. 10 = output tested with exact text and both shipped texts updated with the new behaviour stated; 8 = output tested and both claims removed; minScore is the acceptable bar.

Pass:
- A unit test renders result_output for a RunResult with a PASSED_EARLIER Step and asserts the line 'step <name>: passed in an earlier try'.
- `grep -niE 'whole Pipeline|re-runs? (the )?(whole|entire|every)' src/adops/infrastructure/dagster_server.py src/adops/templates/server/dagster.yaml` finds no claim that a retry reruns the whole Pipeline.
- `uv build --wheel && unzip -l dist/*.whl | grep -F adops/templates/server/dagster.yaml` still lists the template.

Fails if:
- result_output falls through to the generic status branch and prints 'step load_orders: passed_earlier', the raw enum value.
- The docstring is updated but the comment in templates/server/dagster.yaml still tells operators a retry reruns every Step.

**interface-layer-boundary** (minScore 8) — Dagster-specific types and the run_id-keyed state stay in infrastructure/dagster_server.py; interface code passes a plain str | None down to run_pipeline, and application/ is not changed to know about Dagster. 10 = the only application-facing input is the resume_from keyword and no Dagster type crosses into interface/run_command.py or application/; 8 = no Dagster import outside infrastructure/ and interface server wiring; minScore is the acceptable bar.

Pass:
- `git diff` for this phase adds no line importing a dagster module to src/adops/application/ or src/adops/interface/run_command.py (run_command.py already imports DagsterOrchestrator; that import stays as is).
- The runner type in dagster_server.py takes (str, str | None) and returns RunResult — check with `grep -n 'Callable\[' src/adops/infrastructure/dagster_server.py`.
- `git diff` for this phase changes no file under src/adops/application/.

Fails if:
- run_in_environment takes the Dagster OpExecutionContext to read retry_number, coupling the CLI run path to Dagster.
- A new field is added to RunResult to carry the Dagster run_id.

Healer hint: If retries still start at Step 1, the resume dict is probably created inside the op instead of the job-building closure, or keyed by something other than context.run_id; move it to the closure and update it with result.resume_from(previous) before raising RetryRequested.

</details>

### Phase 4 — Test Incremental Sync State restore after losing .adops/

Technical ID: `incremental-state-survives-lost-folder` · Incremental Sync · infrastructure · small blast radius

**Goal** — On a Postgres Warehouse, an Incremental Sync whose .adops/dlt/<env> folder has been deleted loads only rows past the last saved cursor: no duplicates, no full reload and no lost rows. Full Refresh tables and Branch runs keep working. dlt's restore-from-Warehouse setting is set explicitly, not left to its default.

**Why** — Incremental Sync State (the dlt cursor) is kept locally in .adops/dlt/<env>, and an operator can lose that folder. dlt also stores a copy of the state in the Warehouse (_dlt_pipeline_state) and restores it by default, but nothing in adops tests or pins that. So a dlt upgrade or config change could silently cause full reloads or duplicate rows.

**Changes**

- In DltSync._warehouse_pipeline (dlt_sync.py ~220-231), set restore_from_destination to True explicitly on the dlt pipeline (for example on pipeline.config right after dlt.pipeline()), so the restore behaviour no longer depends on dlt's default.
- Add a Postgres-Warehouse unit test using the ADOPS_TEST_POSTGRES_DSN fixture (tests/unit/conftest.py:95). Load an Incremental table, assert the state row exists in raw_<source>._dlt_pipeline_state, delete .adops/dlt/<env> (and, in a second case, the whole .adops/ folder), add Source rows, sync again with a fresh adapter, and assert that only the new rows were loaded and that no primary key appears twice.
- Add the same delete-and-resync case for a Full Refresh table (row count equals the Source) and for a Branch Environment (state restored from the Branch's prefixed dataset, and the main Environment's cursor untouched).
- Assert that the restore setting is True on the built pipeline, so changing it fails a test.
- If any case fails, fix it inside dlt_sync.py, for example where _finish_pending_load or _measure_warehouse runs before pipeline.run() on an empty folder. Do not add new state storage.

**Files / areas**

- `src/adops/infrastructure/dlt_sync.py`
- `tests/unit/infrastructure/test_dlt_sync.py`

**How to verify**

- **Incremental Sync loads only new rows after .adops/dlt/<env> is deleted** — `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit/infrastructure/test_dlt_sync.py -q` passes and the new tests are reported as passed, not skipped.
- **dlt restore-from-Warehouse is set explicitly and guarded by a test** — `grep -n 'restore_from_destination' src/adops/infrastructure/dlt_sync.py` shows it assigned True in _warehouse_pipeline.
- **Full Refresh and Branch Environment survive folder loss correctly** — A test deletes .adops/dlt/<env> between two Full Refresh syncs and asserts the Warehouse row count equals the Source row count.
- **Any fix stays in dlt_sync.py with no new state store** — `git diff --stat` for this phase adds no new file that imports dlt, and no file under src/adops/domain/ or src/adops/application/ imports dlt (`grep -rlnE '^(import|from) dlt' src/adops/domain src/adops/application` finds nothing).

**Done when** — A unit test in tests/unit/infrastructure/test_dlt_sync.py, run against the real Postgres Warehouse, that deletes .adops/dlt/<env> (and in one case the whole .adops/ folder) between two Incremental Syncs and asserts that only the new rows were loaded, with no duplicate keys., and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g1: the new tests run in the CI unit job against the Postgres service; any fix branch in dlt_sync.py is covered so coverage stays at 100%
- g4: dlt stays in infrastructure/; this phase touches no domain or application file

<details><summary>Reference — full rubric</summary>

**incremental-resumes-after-folder-loss** (minScore 8) — Against the real Postgres Warehouse, an Incremental Sync whose .adops/dlt/<env> folder (and in a second case the whole .adops/ folder) was deleted loads only rows past the saved cursor, with no duplicate primary key and no lost row. 10 = both deletion cases tested, the test asserts the state row exists in raw_<source>._dlt_pipeline_state before deletion, and it asserts both the new-row count and that no key appears twice; 8 = both cases with new-row and no-duplicate assertions; minScore is the acceptable bar.

Pass:
- `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit/infrastructure/test_dlt_sync.py -q` passes and the new tests are reported as passed, not skipped.
- A test loads an Incremental table, asserts a row exists in raw_<source>._dlt_pipeline_state, deletes .adops/dlt/<env>, adds Source rows, syncs with a fresh DltSync, and asserts the loaded-row count equals the number of new rows.
- The same test queries `SELECT key, count(*) ... GROUP BY key HAVING count(*) > 1` (or equivalent) and asserts no rows.
- A second case deletes the whole .adops/ folder and asserts the same.

Fails if:
- The test deletes the folder but reuses the same DltSync instance, whose in-memory pipeline still holds the cursor, so it passes without proving restore.
- The test runs against DuckDB inside .adops/, where deleting .adops/ also deletes the Warehouse, so it proves nothing about restore.
- The second sync does a full reload and the table is replaced, so there are no duplicates but the test never checks that only new rows were loaded.

**restore-setting-pinned** (minScore 8) — DltSync sets dlt's restore_from_destination to True on the pipeline it builds, and a test fails if that changes. 10 = set right after pipeline creation and a test asserts the value on the built pipeline object; 8 = set and asserted; minScore is the acceptable bar.

Pass:
- `grep -n 'restore_from_destination' src/adops/infrastructure/dlt_sync.py` shows it assigned True in _warehouse_pipeline.
- A test builds the pipeline via DltSync and asserts `pipeline.config.restore_from_destination is True`.
- Editing the value to False locally makes that test fail (check by temporarily flipping it and rerunning the test).

Fails if:
- The value is set via an environment variable in conftest.py, so tests pass but real Server runs still depend on dlt's default.
- The test only asserts dlt's global default, not the setting on the pipeline adops builds.

**full-refresh-and-branch-unaffected** (minScore 7) — After deleting the dlt folder, a Full Refresh table's row count equals the Source, and a Branch Environment restores its cursor from its own prefixed dataset without touching the main Environment's cursor. 10 = both cases tested and the Branch test asserts the main Environment's state row is byte-identical before and after; 8 = both cases tested with row-count assertions; minScore is the acceptable bar.

Pass:
- A test deletes .adops/dlt/<env> between two Full Refresh syncs and asserts the Warehouse row count equals the Source row count.
- A test runs an Incremental Sync in a Branch Environment, deletes its dlt folder, adds rows, syncs again and asserts only new rows landed in the Branch's prefixed dataset.
- The Branch test reads the main Environment's _dlt_pipeline_state row (or cursor) before and after and asserts it is unchanged.

Fails if:
- The Branch restores state from the main Environment's dataset, so the Branch skips rows the main Environment already loaded.
- Full Refresh after folder loss appends instead of replacing, doubling the table.

**fix-stays-in-dlt-adapter** (minScore 8) — If restore needed a fix, it lives inside infrastructure/dlt_sync.py and adds no new state storage; dlt stays inside infrastructure/. 10 = no change outside dlt_sync.py and its test, and no new table, file or port for state; 8 = no dlt import outside dlt_sync.py and no new store; minScore is the acceptable bar.

Pass:
- `git diff --stat` for this phase adds no new file that imports dlt, and no file under src/adops/domain/ or src/adops/application/ imports dlt (`grep -rlnE '^(import|from) dlt' src/adops/domain src/adops/application` finds nothing).
- `git diff --stat` for this phase touches only src/adops/infrastructure/dlt_sync.py and tests/unit/infrastructure/test_dlt_sync.py.
- `grep -n '_adops_' src/adops/infrastructure/dlt_sync.py` shows no new adops-owned state table.

Fails if:
- The cursor is copied into a new _adops_sync_state table and read back manually, duplicating what dlt already restores.
- _finish_pending_load crashes on an empty folder and the fix is a broad `except Exception: pass` that also hides real load errors.

Healer hint: If the restore test reloads everything, a step like _finish_pending_load or _measure_warehouse is probably touching the pipeline before pipeline.run() and creating fresh local state; make the test use a new DltSync and let the first pipeline.run() sync state from the Warehouse first.

</details>

### Phase 5 — Document Server backup and restore in a playbook

Technical ID: `backup-restore-playbook` · Server Operations · cross-cutting · small blast radius

**Goal** — A new Backup/Restore Playbook lists every piece of Server State, where it lives, what is lost without it, how to back it up and in what order to restore it. Its restore steps have been run once on a real Postgres-Warehouse Server on the Mac host, and the outcome is written into the playbook.

**Why** — No playbook covers backup or restore today, and an operator cannot tell which of .env, .adops/, the Warehouse adops tables, the Dagster metadata Postgres, server/ and releases/ matter. The playbook comes after the state test because it can then state truthfully that .adops/dlt can be lost safely on a Postgres Warehouse.

**Changes**

- Write docs/playbooks/back-up-and-restore-a-server.md. Cover each piece of Server State: the Server-root .env and .adops/ (dlt state, DuckDB Warehouse files and their .lock, Run Logs in .adops/logs/<env>, compute logs in .adops/dagster/compute_logs); each Environment's Warehouse database and its adops schema tables (_adops_schema_snapshots, _adops_applied_records, _adops_deploy_state, _adops_load_history, _adops_freshness_state, _adops_step_fingerprints, and '<prefix>adops' for Branches); the Dagster metadata Postgres volume; server/ (dagster.yaml, workspace.yaml); and releases/ with the relative 'current' link.
- For each piece, say what is lost without it (for example: lost Step Fingerprints or deploy state cause a full deploy rerun, lost snapshots re-baseline Breaking Change detection, lost load history resets freshness, and on Postgres lost .adops/dlt is restored from the Warehouse). Then give the backup steps (pg_dump for the Postgres databases, copying files with the Server stopped for DuckDB).
- Give the restore order: restore the Dagster metadata Postgres before the daemon starts; restore the Warehouse; copy back .env and .adops/ at the Server root; recreate releases/<commit> with relative ../../.env and ../../.adops links and a relative 'current' link (a copy that follows symlinks breaks the layout); then start the Server. Explain the DuckDB difference: the Warehouse file is inside .adops/, so losing .adops/ loses the data, and the .lock file need not be restored.
- Measure free disk first, then run the restore steps once on a Postgres-Warehouse Server on the Mac host (no VMs), and write the date, the commands used and the outcome into the playbook.
- Link the new playbook from the README.md playbook list (~248-250) and from run-stage-and-prod-on-a-mac.md, run-a-trial-server-on-aws.md and promotion.md.

**Files / areas**

- `docs/playbooks/back-up-and-restore-a-server.md`
- `README.md`
- `docs/playbooks/run-stage-and-prod-on-a-mac.md`
- `docs/playbooks/run-a-trial-server-on-aws.md`
- `docs/playbooks/promotion.md`

**How to verify**

- **Every piece of Server State is listed with location and loss impact** — docs/playbooks/back-up-and-restore-a-server.md exists.
- **Restore order and release links are exact and runnable** — The restore steps are a numbered list in the order: Dagster metadata Postgres, Warehouse, .env and .adops/, releases/ links, start the Server.
- **A real restore on a Mac-host Postgres-Warehouse Server is recorded** — `grep -nE '20[0-9]{2}-[0-9]{2}-[0-9]{2}' docs/playbooks/back-up-and-restore-a-server.md` finds the trial date.
- **Playbook is linked from README and the Server playbooks** — `grep -l 'back-up-and-restore-a-server.md' README.md docs/playbooks/run-stage-and-prod-on-a-mac.md docs/playbooks/run-a-trial-server-on-aws.md docs/playbooks/promotion.md` lists all four files.

**Done when** — docs/playbooks/back-up-and-restore-a-server.md, linked from README.md and the Server playbooks, with a recorded outcome of one real restore on a Postgres-Warehouse Server on the Mac host., and every check under *How to verify* passes its bar.

**Depends on** — Phase 4 (`incremental-state-survives-lost-folder`)

**Guards**

- g1: docs only, so ruff and unit coverage are unaffected
- g3: the restore trial is manual on the Mac host and adds no e2e case

<details><summary>Reference — full rubric</summary>

**complete-state-inventory** (minScore 8) — The playbook lists each piece of Server State, where it lives, and what an operator loses without it. 10 = every item below is present with a concrete loss consequence that matches the code (for example lost Step Fingerprints cause a full deploy rerun); 8 = every item present with a loss consequence; minScore is the acceptable bar.

Pass:
- docs/playbooks/back-up-and-restore-a-server.md exists.
- `grep -c` finds each of: '.env', '.adops/dlt', '.adops/logs', 'compute_logs', '_adops_schema_snapshots', '_adops_applied_records', '_adops_deploy_state', '_adops_load_history', '_adops_freshness_state', '_adops_step_fingerprints', 'dagster.yaml', 'workspace.yaml', 'releases/', 'current' in the file.
- The file names the Dagster metadata Postgres and the Branch '<prefix>adops' schema.
- Each listed item has a 'lost without it' statement; on a Postgres Warehouse it says .adops/dlt is restored from the Warehouse.

Fails if:
- The playbook lists the Warehouse as one item and never names the adops schema tables, so an operator who restores only the data schemas loses Step Fingerprints and triggers full reruns.
- It says losing .adops/ is always safe, missing that on a DuckDB Warehouse the Warehouse file lives in .adops/.

**restore-order-and-links-correct** (minScore 8) — The restore section gives an ordered, copy-pasteable sequence: Dagster metadata Postgres before the daemon, then Warehouse, then .env and .adops/, then releases/<commit> with relative ../../.env and ../../.adops links and a relative 'current' link, then Server start; backups use pg_dump for Postgres and a stopped-Server copy for DuckDB. 10 = every step has an exact command and the symlink warning is explicit; 8 = order correct with commands for each Postgres and file step; minScore is the acceptable bar.

Pass:
- The restore steps are a numbered list in the order: Dagster metadata Postgres, Warehouse, .env and .adops/, releases/ links, start the Server.
- The file contains `pg_dump` and a matching restore command (`pg_restore` or `psql`).
- The file contains `ln -s ../../.env` and `ln -s ../../.adops` (or equivalent relative links) and a relative `current` link command.
- It warns that a copy that follows symlinks (for example `cp -L` or a plain tar without preserving links) breaks the layout.
- It says DuckDB files are copied with the Server stopped and the .lock file need not be restored.

Fails if:
- The playbook says to start the Server and then restore the Dagster database, so the daemon creates fresh empty tables and the restore conflicts.
- The release link example uses absolute paths, which break when the Server root is restored to another directory.

**real-restore-evidence** (minScore 7) — The playbook records one real run of its restore steps on a Postgres-Warehouse Server on the Mac host (no VM), with the date, the commands used and the outcome. 10 = the record shows free disk measured first, the exact commands, and an observed check after restore (for example `adops` run output or a query showing preserved Step Fingerprints and Load Records); 8 = date, commands and outcome present; minScore is the acceptable bar.

Pass:
- `grep -nE '20[0-9]{2}-[0-9]{2}-[0-9]{2}' docs/playbooks/back-up-and-restore-a-server.md` finds the trial date.
- The trial section shows the commands run, including a free-disk check (`df -h`) before starting.
- The trial section states a concrete observed outcome after restore, such as the next scheduled run skipping unchanged Steps or a query count of _adops_load_history rows matching before and after.
- The trial section names a Postgres Warehouse and the Mac host, and mentions no VM.

Fails if:
- The section says 'restore tested successfully' with no date, command or observed check.
- The trial was done on a DuckDB Warehouse, so it never exercised the dlt-state-from-Warehouse claim the playbook makes.

**playbook-discoverable** (minScore 8) — Operators can reach the playbook from README.md and from each Server playbook. 10 = all four links present with working relative paths and context sentences saying when to use it; 8 = all four links resolve; minScore is the acceptable bar.

Pass:
- `grep -l 'back-up-and-restore-a-server.md' README.md docs/playbooks/run-stage-and-prod-on-a-mac.md docs/playbooks/run-a-trial-server-on-aws.md docs/playbooks/promotion.md` lists all four files.
- Each link's relative path resolves to the file from the linking file's directory (README uses docs/playbooks/..., playbooks use the bare filename).

Fails if:
- The playbooks link to `docs/playbooks/back-up-and-restore-a-server.md` from inside docs/playbooks/, which resolves to a missing path on GitHub.

Healer hint: The likeliest gap is the recorded trial: run the restore once on the Mac host against a Postgres Warehouse after `df -h`, then paste the date, the exact commands and one observed check (for example matching _adops_load_history counts) into the playbook.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| needs: Server retry path (Q1) | present. RetryRequested is raised only in src/adops/infrastructure/dagster_server.py:143-144 (`if result.retryable and context.retry_number < MAX_RETRIES`). MAX_RETRIES=3, RETRY_DELAY_SECONDS=300 (lines 38-39). server.py raises none; it builds `run(name)->RunResult` (_runner, server.py:106-117) and turns any exception into a first-Step FAILED report (server.py:120-140). | `src/adops/infrastructure/dagster_server.py` | Resume logic hooks into run_pipeline op at dagster_server.py:135-146 plus the `run` callable signature (now Callable[[str], RunResult]); that signature must grow a start Step or a previous result. |
| needs: job shape (Q1) | present. One Dagster job per Pipeline with ONE op `run_{name}` and in_process_executor (dagster_server.py:127-152); the op runs the whole Pipeline through InOrderOrchestrator (server.py:129-131). Per-Step ops exist only in the hand-run DagsterOrchestrator (dagster_orchestrator.py:91). Unit test test_jobs_have_one_op_run_in_process_and_no_partitions pins this. | `src/adops/infrastructure/dagster_server.py` | Resume cannot use Dagster's per-op re-execution; it must be adops-level: the retried op calls run_pipeline with a start index. Keep the one-op shape (test pins it). |
| needs: state surviving between retry attempts (Q1) | present. Attempts re-execute the same op in the same worker process (in_process_executor), so closure state in _pipeline_job/_runner survives; context.retry_number and context.run_id are available; run tags via context.instance.add_run_tags (line 137). On failure, Step statuses go to Failure metadata (line 139,146); on retry no metadata is written. Dagster 1.13.30 (uv.lock:620). | `src/adops/infrastructure/dagster_server.py` | Plan must pick: in-process dict keyed by run_id (simplest, lost on crash, which max_resume_run_attempts 0 already makes fatal) or a run tag such as adops/resume_step (survives, visible in UI). Either must hold only a Step name, never secrets. |
| needs: retry_delay_seconds injection (Q1) | present. build_server_definitions(..., retry_delay_seconds=RETRY_DELAY_SECONDS) keyword (dagster_server.py:61); load_definitions in server.py:79-94 never passes it, and there is no env-var knob. Tests inject 0 via Server harness (test_dagster_server.py:105) or partial() monkeypatch (tests/unit/interface/test_server.py:485). | `src/adops/interface/server.py` | A real e2e retry case would wait 3x300 s; prove resume in unit tests using the existing retry_delay_seconds=0 harnesses, not e2e. |
| needs: release folder pinned per run (Q1) | present. load_definitions resolves ADOPS_PROJECT (`/project/current`) with Path.resolve() once at worker load (server.py:67) and passes release=str(project); op tags RELEASE_TAG adops/release each attempt (dagster_server.py:137). Test test_a_run_and_its_retry_read_only_the_release_current_named_at_start (tests/unit/interface/test_server.py:508) proves retries reuse the folder. | `src/adops/interface/server.py` | Resume inherits release pinning for free; extend that test (ReleaseServer) for a mid-Pipeline retry rather than inventing new pinning. |
| needs: Step skip mechanism (Q2) | present. run_pipeline(..., deploy: DeployRun\|None) takes start via DeployRun(start_index, store) (run_pipeline.py:212-220, 626); earlier Steps get StepStatus.UNCHANGED via _unchanged (634, 660, 820). DeployPlan.from_step in src/adops/domain/deploy_rerun.py:49. StepStatus: PASSED, FAILED, CHECK_FAILED, SKIPPED, DEFERRED, UNCHANGED (ports.py:234-243); SUCCEEDED includes UNCHANGED/DEFERRED. | `src/adops/application/run_pipeline.py` | Reuse `first` index plumbing, but see conflict below: DeployRun is not a neutral start parameter. |
| conflict: DeployRun carries deploy side effects | Passing DeployRun makes run_pipeline call _saving_seen_records (run_pipeline.py:662-663), marking Accepted-Change Records seen in _adops_deploy_state on success, and requires a DeployStateStore. Also run_in_environment only builds it when changed=True (run_command.py:592-609). | `src/adops/application/run_pipeline.py` | A scheduled retry must not mark records seen. Add a separate start-index input (e.g. `resume_from`) to run_pipeline/run_in_environment, sharing the `first`/not_rerun path, instead of faking a DeployRun. |
| needs: printed lines for skipped Steps (Q2) | present. result_output prints `step X: unchanged in <env>` for UNCHANGED and `deferred to stage` for DEFERRED (run_command.py:847-852); _summary_lines says 'Pipeline P unchanged, nothing rerun' when all UNCHANGED (878-879). Server sends these lines only to OTel via export_run_lines (run_command.py:522-540); Dagster metadata is str(step.status) per Step. | `src/adops/interface/run_command.py` | 'unchanged in stage' is wrong wording for a passed-earlier Step; PLAN question for user: new StepStatus (e.g. PASSED_EARLIER) in SUCCEEDED plus a line, or reuse UNCHANGED. A new status must be added to load_records' skip list too. |
| conflict: dbt Transform never reports Warehouse unreachable | PlannedTransformStep._run swallows every exception into CRASHED (run_pipeline.py:439-444) and raises TransformFailedError, which is not in RETRYABLE_ERRORS (run_pipeline.py:135). The fingerprint forget before it raises non-retryable SyncFailedError (run_pipeline.py:247-256). So today 'dbt Transform failed on an unreachable Warehouse' is NOT retried at all. | `src/adops/application/run_pipeline.py` | Plan needs a phase making Transform (and FingerprintSavingStep store errors) report WarehouseUnreachableError when the Warehouse cannot be reached, e.g. a reachability probe in DbtTransform, before the success example can hold. |
| conflict: lock-time unreachable is reported as first Step | _holding_lock maps WarehouseUnreachable at lock acquisition to _warehouse_unreachable -> first Step FAILED retryable, rest SKIPPED (run_command.py:744-781); server._run_once does the same for RUN_ERRORS/any exception with first_step (server.py:132-140). | `src/adops/interface/run_command.py` | If the retry tracks 'failed Step' from the latest attempt's result, a lock-time failure in attempt 2 would rewind the resume point to Step 1. Plan must keep the furthest resume point (or not move it on pre-Step failures) and test this. |
| needs: run_id and Load Records (Q3) | present. run_id=str(uuid4()) minted in _recording_loads per run_pipeline call (run_pipeline.py:681), so every retry attempt gets a new run_id (one trace per attempt, documented in run-stage-and-prod-on-a-mac.md:239). load_records skips UNCHANGED and DEFERRED (run_pipeline.py:709); FAILED and SKIPPED Steps do write records. | `src/adops/application/run_pipeline.py` | Steps not rerun on retry write no second record if they get UNCHANGED or a new status added to that skip list. Decide whether attempts should share one run_id (would need a run_id input) or keep one per attempt. |
| needs: freshness vs skipped Steps (Q3) | present. Freshness reads max(finished_at) from _adops_load_history WHERE step_kind='sync' AND outcome='loaded' (freshness_state_store.py:90-100). A Sync that passed in attempt 1 already wrote its 'loaded' record, and writes none on the retry. | `src/adops/infrastructure/freshness_state_store.py` | Freshness stays correct with no change, as long as skipped Steps write no record. |
| needs: h19 fingerprint forgetting (Q3) | present. FingerprintSavingStep.__call__ forgets self+later Steps before running, saves after passing (run_pipeline.py:223-245); wrapped only for plan.steps from `first` (_saving_fingerprints, 798-813), table _adops_step_fingerprints (step_fingerprint_store.py:17). | `src/adops/application/run_pipeline.py` | A mid-Pipeline start keeps the rule: earlier passed Steps stay saved from attempt 1, and the resumed Step forgets itself and later Steps. Add a unit test that asserts the saved set after the resumed failure. |
| needs: dlt pipelines_dir and naming (Q4) | present. local_state_dir = <project>/.adops/dlt/<environment> (dlt_sync.py:78-80); pipeline_name=f'adops_{pipeline}_{step.name}', dataset_name=SchemaLayout.raw(source) = '<prefix>raw_<source>' (dlt_sync.py:220-231, branch_environment.py:68). Branch runs use the Branch env name for the dir and a prefixed dataset. The adops stores use the same dir with fixed names (adops_load_history etc.). | `src/adops/infrastructure/dlt_sync.py` | pipeline_name is the same across Environments. Separation comes from each Environment's own Warehouse database and the Branch dataset prefix, so remote state lookup is per Environment and Branch. |
| needs: dlt restore_from_destination default (Q4) | present. dlt 1.32.0 (uv.lock:893-894). PipelineConfiguration.restore_from_destination=True (dlt/pipeline/configuration.py:44); adops never sets it. pipeline.run calls _sync_destination once when not dev_mode (pipeline.py:790-797). Remote state wins if its _state_version >= local. get_stored_state reads newest _dlt_pipeline_state row for pipeline_name joined to _dlt_loads status=0 (job_client_impl.py:576-603). | `.venv/lib/python3.12/site-packages/dlt/pipeline/pipeline.py` | With an empty .adops/dlt/<env>, run() should restore the cursor from the Warehouse. Plan should prove it with a test and pin the setting, not build new storage. _load_table calls _finish_pending_load and _measure_warehouse before run(); check these do not break on an empty dir. |
| unknown: _dlt_pipeline_state on Warehouse | unknown (not queried live). The h2 discovery records dlt creating _dlt_loads/_dlt_version/_dlt_pipeline_state in raw_<source> (horizon-02 roadmap.json:162). No test in tests/ references _dlt_pipeline_state. | `docs/roadmaps/agentic-dataops/horizons/horizon-02-breaking-changes-and-declared-checks-roadmap.json` | The new test should assert the state row exists in raw_shop._dlt_pipeline_state on Postgres, then delete .adops/ and re-sync. |
| needs: existing second-incremental tests (Q4) | present but DuckDB-only, local state kept: test_second_incremental_sync_loads_only_advanced_rows_with_a_fresh_adapter (test_dlt_sync.py:169), killed-run case (201), dev/stage cursor isolation (751, notes 'a fresh dataset makes dlt drop its local state'). Shop fixture uses sqlite source and warehouse.duckdb (test_dlt_sync.py:75-78). Postgres DSN fixture is in tests/unit/conftest.py:95. | `tests/unit/infrastructure/test_dlt_sync.py` | Add a Postgres-Warehouse unit test using ADOPS_TEST_POSTGRES_DSN: load, rmtree .adops/dlt/<env>, add rows, sync, assert only new rows and no duplicates. Add a Full Refresh case and a Branch case too. This fits g1 and avoids e2e cost. |
| needs: DuckDB Warehouse location and lock (Q5) | present. Demo Warehouses are Postgres by default. DuckDB is a commented alternative at .adops/warehouse.duckdb, .adops/warehouse_stage.duckdb, .adops/warehouse_prod.duckdb (templates/demo/adops.yaml). The path is relative to the Project (duckdb_file, dlt_sync.py:83-85). The lock file is '<file>.lock' next to it (warehouse_lock.py:67-68, flock). Postgres uses a pg advisory lock instead. | `src/adops/templates/demo/adops.yaml` | Playbook: on DuckDB, losing .adops/ loses the Warehouse. Back up the .duckdb file with the Server stopped. The .lock file need not be restored. |
| needs: Server state inventory (Q6) | present. Compose (templates/demo/docker-compose.yml): volumes shop_data, warehouse_data, dagster_meta_data (Dagster metadata Postgres), lgtm_data. Daemon and webserver bind-mount ./ at /project with DAGSTER_HOME=/project/server and ADOPS_PROJECT=/project/current. server/ holds dagster.yaml and workspace.yaml from init (init_command.py:14,62-67). Compute logs go to /project/.adops/dagster/compute_logs (templates/server/dagster.yaml). | `src/adops/templates/demo/docker-compose.yml` | The playbook must cover each item with its restore order: Dagster metadata Postgres before starting the daemon, otherwise the run history is lost. |
| needs: releases/current and shared state (Q6) | present. releases/<commit> plus a relative 'current' link. .env and .adops/ are ONE shared copy at the Server folder root, linked into each release as ../../.env and ../../.adops (release_folders.py:1-20,61-74). KEEP_NEWEST=3. Run Logs go to .adops/logs/<env> (run_log_store.py:10); the Server writes none (server.py:108). | `src/adops/infrastructure/release_folders.py` | Back up the Server-root .adops/ and .env, not the per-release links. Restore must recreate the relative links: a copy that follows symlinks breaks the layout (layout()/current_release checks). |
| needs: adops schema tables (Q6) | present, all in the Environment's adops schema: _adops_schema_snapshots, _adops_applied_records (schema_snapshot_store.py:25-26), _adops_deploy_state (deploy_state_store.py:17), _adops_load_history (load_history_store.py:16), _adops_freshness_state (freshness_state_store.py:19), _adops_step_fingerprints (step_fingerprint_store.py:17). Branch Environments use the '<prefix>adops' schema. | `src/adops/infrastructure/step_fingerprint_store.py` | The playbook lists these with what each loss means. Lost fingerprints or deploy state cause a full deploy rerun. Lost snapshots re-baseline Breaking Change detection. Lost load history resets freshness. |
| needs: playbooks (Q7) | present: docs/playbooks/promotion.md, run-a-trial-server-on-aws.md, run-stage-and-prod-on-a-mac.md, try-the-assistant.md. None covers backup or restore (grep backup/restore/pg_dump: no hits). README.md:248-250 links three of them (not the AWS one). run-stage-and-prod-on-a-mac.md:63-72 documents the manual releases/current layout. | `docs/playbooks/run-stage-and-prod-on-a-mac.md` | Add a new docs/playbooks/back-up-and-restore-a-server.md (name TBD), linked from README.md:248-250 and from the three Server playbooks. |
| needs: retry unit tests (Q8) | present. tests/unit/infrastructure/test_dagster_server.py: Server harness (lines 83-106) feeds RunResults in order. Tests at 221 (retries 3 times then alerts once), 234 (retry then pass), 244 (check failure not retried), 313 (release tag). tests/unit/interface/test_server.py:210 (lock timeout, no retry), 508/522 (release pinning across retry). | `tests/unit/infrastructure/test_dagster_server.py` | Extend the Server harness to record the start Step per call. Add: Sync passed then Transform unreachable (retry starts at Transform), first-Step failure (retry starts at Step 1), non-retryable failure (no retry). |
| needs: e2e crash/retry coverage (Q8) | present: tests/e2e/test_server.py crash_and_restart (313, docker compose kill) and test_server_recovers_from_crash_and_next_tick_succeeds (363). No e2e case covers retries, and no helper makes a Warehouse unreachable mid-run. Last split e2e jobs took 11:51 (DuckDB) and 11:06 (Postgres) of 20 min (discoveries.md:323). Server cases run once per Warehouse. | `tests/e2e/test_server.py` | No retry e2e case: the 300 s fixed delay has no env knob, and about 8 min is left per job. Prove resume in unit tests. Any e2e for state loss should be Postgres-only and short. |
| needs: run_monitoring and server-recover (Q9) | present. templates/server/dagster.yaml sets run_monitoring enabled, start_timeout 180, poll 120, max_resume_run_attempts 0, and its comment says 'No resuming: a retry always re-runs the whole Pipeline'. adops server-recover (recover_command.py) marks STARTING/STARTED runs FAILURE before the daemon starts and sends one alert per run (dagster_server.py:86-102). | `src/adops/templates/server/dagster.yaml` | A crash during the retry wait still means FAILURE plus an alert, and the next tick runs the full Pipeline. Resume does not change this if its state is per-run. Update the dagster.yaml comment and the module docstring (dagster_server.py:3-4). h12 decision stays. |
| conflict: h7 and h12 decision texts | decisions.md:47 (h7) says 'A Server retry re-runs the whole Pipeline and holds the single run slot while waiting'. decisions.md:84 (h12) justifies max_resume_run_attempts 0 partly by 'a retry re-runs the whole Pipeline'. The same claim is in dagster_server.py:3-4 and templates/server/dagster.yaml. | `docs/roadmaps/agentic-dataops/decisions.md` | Record the first half of h7 as superseded and clarify h12's reason. Edit both code comments in the same phase. The template change ships in the wheel (g2: the file list is unchanged). |
| guard g1: 100% coverage with Postgres | Applies to every change in run_pipeline.py, dagster_server.py, server.py, run_command.py and dlt_sync.py. CI provides ADOPS_TEST_POSTGRES_DSN (tests/unit/conftest.py:95). | `pyproject.toml` | Each new branch (resume start, a new status, the unreachable Transform probe) needs unit tests. The dlt restore test can use the Postgres fixture. |
| guard g4: layering | Applies. Resume-start logic in application/run_pipeline.py must not import dagster. The retry-state choice (tag or in-process dict) belongs in infrastructure/dagster_server.py. Note RunResult.retryable is already computed in application/ports.py:307-309. | `src/adops/application/ports.py` | Put 'which Step to resume from' as a pure function on RunResult or in the domain (e.g. next to DeployPlan). Dagster code only stores it and passes it on. |
| guard g3: e2e budget | Applies only if an e2e case is added (for example deleting .adops/ on a Postgres Server). The two jobs are at about 11-12 of 20 min. | `.github/workflows/ci.yml` | Put any new case in the 'Server on Postgres' job only, keep it under about 3 min, and measure before and after. |
| guard missing: no-secret-in-Dagster-storage tests | Unwritten guard: tests test_no_secret_reaches_dagster_storage (test_dagster_server.py:283), the tags SENTINEL check (tests/unit/interface/test_server.py:519) and test_dagster_orchestrator.py:363 assert that no secret or cursor value reaches Dagster storage. 'Secret Scan' in the success definition means this test pattern (decisions.md:170). The CI has no separate secret-scan or type-check job. | `tests/unit/infrastructure/test_dagster_server.py` | Any new run tag or metadata for the resume Step must be added to these secret-sentinel tests. The 'type checks' gate in success item 5 does not exist in the repo (only ruff), so the plan should not promise it. |

## Repo guards this plan works under

| Id | Enforces | When | Defined in |
|---|---|---|---|
| g1 | ruff check passes and tests/unit reach 100% line and branch coverage of the adops package (fail_under = 100), with a Postgres service at ADOPS_TEST_POSTGRES_DSN | on pull request and push to main | `.github/workflows/ci.yml (job unit) + pyproject.toml [tool.coverage]` |
| g2 | every listed demo/plain/server/github template file is present in the built wheel; a new template file must be added to this list | on pull request and push to main | `.github/workflows/ci.yml (job unit, step 'Project templates ship in the wheel')` |
| g3 | Docker e2e runs as two matrix jobs ('sync and Server on DuckDB': -k 'test_demo_sync or (test_server and duckdb)'; 'Server on Postgres': -k 'test_server and postgres'), each with timeout-minutes 20; the Postgres job took ~12m30s on the last run | on pull request and push to main | `.github/workflows/ci.yml (job e2e, 2-job matrix)` |
| g4 | domain and application layers import no framework (dlt, dagster, typer, os.environ) and engines sit behind ports; no 'pragma: no cover' except TYPE_CHECKING | on every change | `docs/roadmaps/agentic-dataops/decisions.md (horizon 1 lines)` |

## Out of Scope

- Running several Pipelines at once on a Postgres Server: deferred to the next horizon by the user, so max_concurrent_runs: 1 and the h8 per-run Warehouse lock (30 min wait) stay unchanged.
- A backfill command: deferred to the next horizon by the user.
- The multi-day soak test with injected faults (Source drop mid-Sync, disk full, reboot): deferred to the next horizon by the user, where it will test retry-from-failed-Step, state survival and the playbook together.
- Retrying more errors or changing the retry count or delay (for example retrying an unreachable Reverse Sync target): the h7 decision lists only SourceUnreachableError/WarehouseUnreachableError for 3 tries 300 s apart, and the user asked only for where a retry starts.
- Resuming inside a Step (per-model dbt resume, per-table Sync resume): the user chose 'start at the failed Step', and a Step is the unit of rerun everywhere else (h18/h19).
- Resuming a run after a Server crash (max_resume_run_attempts > 0): h12's decision stands. Only its reasoning is checked, and the soak test exercises reboots next horizon.
- Retries for CLI adops run, MCP runs or the deploy workflows: they have no retry today, and h19 already reruns a failed deploy from its failed Step.
- Automated backups (cron jobs, a backup command, cloud snapshots): the user asked for a playbook. A tool feature can follow if the soak test shows it is needed.
- Making a DuckDB Warehouse file survive losing .adops/: the file lives inside .adops/ by design (h4/h20), so the playbook covers it as a backup.
- Finishing the single-VM production playbook, an outside dead-Server monitor and a rollback command: these belong to MAP #28, which waits on this horizon's playbook and next horizon's soak findings.
- Deploy-while-running on DuckDB and the two open h17 overlap questions: MAP #23 lists them as things the soak test checks, so they go with the deferred soak test.
- An e2e test for resume-from-Failed-Step — fails gate 2 (Needed now): the 300 s retry delay has no knob and each e2e job has about 8 minutes left; unit tests with retry_delay_seconds=0 prove it (user decision 8)
- An e2e test that deletes .adops/ on a Postgres Server — fails gate 2 (Needed now): the Postgres unit test against ADOPS_TEST_POSTGRES_DSN already proves state survival, and the playbook's manual restore covers a real Server
- Keeping the resume Step in a Dagster run tag so it survives a crash — fails gate 3 (Not speculative): a crash already ends the run as FAILURE because max_resume_run_attempts is 0, and the next tick runs the whole Pipeline, so the in-process dict is enough
- A separate type-check gate — fails gate 1 (Asked for): the repo has no type-check gate (ruff and pytest coverage only)
- A backup command or automated backups — fails gate 1 (Asked for): the user asked only for a playbook
- Sharing one run_id across retry attempts — fails gate 1 (Asked for): the user kept one run_id per attempt (one trace per attempt)
- A phase 3 case where a killed load leaves a pending dlt load and then .adops/dlt is lost: moved to the soak test (next horizon), which injects kill -9 and reboots; phase 3 covers clean folder loss only.

## Success Criteria

- Done when ALL hold: (1) On a Server, when a run fails with SourceUnreachableError or WarehouseUnreachableError, each of the up to 3 retries (300 s apart, same single run slot) starts at the Step that failed. Steps that already passed in that run are not run again and are shown as passed, not failed. Unit tests prove the example 'Sync passed, dbt Transform failed on an unreachable Warehouse, so the retry runs only the dbt Transform and the Reverse Sync', plus a failure in the first Step (the retry runs every Step) and a failure that cannot be retried (no retry). (2) A retry that starts mid-Pipeline keeps the existing guarantees. Steps that are not run again write no second Load Record and do not reset freshness. The h19 rule that a Step and every later Step forget their Step Fingerprints before running still leaves only passed Steps saved. Breaking Change halts and Reverse Sync writing only in stage/prod are unchanged. The run's retries reuse its release folder. (3) After the whole .adops/ folder (or just .adops/dlt/<env>) of a Postgres-Warehouse stage/prod Project is deleted, the next run of an Incremental Sync loads only rows past the last saved cursor: no duplicate rows, no full reload, no lost rows. This is shown by an automated test against a real Warehouse (unit or e2e, as the repo's gates allow). Full Refresh tables and Branch/dev state keep working. (4) A new playbook in docs/playbooks/ names every piece of state a Server holds, where it lives and how to back it up and restore it. That covers .env, .adops/ (dlt state, DuckDB Warehouse files and their .lock, Run Logs, compute logs), the Warehouse databases and their adops schema tables, the Dagster metadata Postgres, server/ and releases/ plus the current link. It also says what is lost if each one is not backed up. Its restore steps are run at least once on a real Postgres-Warehouse Server (Mac host or Linux, disk checked first), and the outcome is written into the playbook. (5) The repo gates pass: 100% line and branch coverage on adops code, ruff lint (the repo has no type-check gate), the no-secret-in-Dagster-storage tests, and both CI e2e matrix jobs green within their 20-minute timeouts. Decisions that are superseded or clarified (h7 'A Server retry re-runs the whole Pipeline', h12's max_resume_run_attempts reasoning) are recorded in decisions.md.
- Report an unreachable Warehouse from dbt Transform: A unit test where a dbt Transform crashes because the Postgres Warehouse cannot be reached gets a RunResult whose Transform Step is FAILED with WarehouseUnreachableError and whose RunResult.retryable is True.
- Add a resume start Step to Pipeline runs: run_pipeline(..., resume_from='<Step>') marks every earlier Step PASSED_EARLIER and writes no Load Record for them, and RunResult.resume_from never returns a Step earlier than the one it is given. Both are proven by unit tests in tests/unit/application/test_run_pipeline.py.
- Start Server Retries at the Failed Step: A unit test in tests/unit/infrastructure/test_dagster_server.py where a scheduled run's Sync passes and its dbt Transform fails with WarehouseUnreachableError shows that the next Server Retry starts at the Transform Step.
- Test Incremental Sync State restore after losing .adops/: A unit test in tests/unit/infrastructure/test_dlt_sync.py, run against the real Postgres Warehouse, that deletes .adops/dlt/<env> (and in one case the whole .adops/ folder) between two Incremental Syncs and asserts that only the new rows were loaded, with no duplicate keys.
- Document Server backup and restore in a playbook: docs/playbooks/back-up-and-restore-a-server.md, linked from README.md and the Server playbooks, with a recorded outcome of one real restore on a Postgres-Warehouse Server on the Mac host.

## Alignment Preview

- Concerns raised: (1) success item asked for type checks the repo doesn't have, reworded to ruff; (2) the state test now deletes the whole `.adops/` in one case; (3) the dbt reachability probe also runs when dbt reports failed models (a mid-build outage).
- User chose "Build it, with both fixes". No redirect.

## Quality Gate

- Path: full. One critic pass: 0 blockers, 1 major, 10 minor/pass.
- Healed (orchestrator, exact fix, no healer call): testable-rubrics. Three grep checks matched today's code (run_command.py already imports a Dagster module; 8 infrastructure files import dlt; ports.py docstrings say "dbt"), so they now check only this phase's diff or use anchored import greps. Also: phase 3's g4 note corrected; phase 2 relabelled cross-cutting; phase 2 adds an h21 run-id Clarification; phase 1 notes it lands after phase 0; duplicated deferred entries removed; the pending-load-after-kill case moved to the soak test.
- Accepted debt (minor): phase 2 is the widest (7 files including decisions.md).
- Verification call: not needed. Verdict: passed after heal.

## Cost

- Agent calls: 7 (Stage 1, Discovery, Stage 3, preview concerns, Stage 4, Stage 3.5, critic) against a budget of 8–10. Healer call skipped (fixes applied directly).

## Full analysis

**Domain shape:** business — The objective is about DataOps rules a data engineer would recognize: which Steps a retried scheduled run may skip, that an Incremental Sync never reloads or loses rows, and what an operator must back up to restore a Server. These rules sit on the existing Pipeline/Step/Environment domain model, and the Dagster and dlt pieces are only adapters.

| Term | Meaning |
|---|---|
| Server Retry | One of up to 3 automatic re-attempts, 300 s apart, that a stage/prod Server makes inside the same scheduled run after a SourceUnreachableError or WarehouseUnreachableError, holding the single run slot. |
| Failed Step | The first Step of a Pipeline run whose status is not passed. A Server Retry starts there, and every Step before it counts as already passed in that run. |
| Step | One Sync, Transform (dbt) or Reverse Sync unit of a Pipeline, run whole. It is the smallest unit a retry or deploy rerun can start at. |
| Incremental Sync State | The dlt cursor per Sync table and Environment that records how far an Incremental Sync has loaded. Today it is kept locally in .adops/dlt/<env>, and it must be recoverable when that folder is lost. |
| Server State | Everything a stage/prod Server needs to carry on after a restore: .env, .adops/ (dlt state, DuckDB files, logs), the Warehouse and its adops schema tables, the Dagster metadata Postgres, server/ and releases/ with the current link. |
| Backup/Restore Playbook | The operator document in docs/playbooks/ that lists each piece of Server State, how to back it up, how to restore it, and what is lost without it. |
| Load Record | The per-Step row in adops._adops_load_history that a stage/prod run writes. A Step skipped on retry must not write it twice or reset freshness. |
| Step Fingerprint | The saved hash of a passed Step in stage/prod that deploy reruns compare against. A retry must keep the h19 rule that only passed Steps stay saved. |
| Pipeline Run | Running one Pipeline's Steps in order in one Environment, including where a run starts and how each Step's result is recorded. |
| Server Scheduling | How a stage/prod Server starts scheduled runs through Dagster and retries them. |
| Incremental Sync | A Sync that loads only rows past the saved cursor instead of the whole table. |
| Server Operations | What an operator does to keep a stage/prod Server running: backups, restores, upgrades. |

**Assumptions**

- confirmed: this horizon covers resume-from-failed-Step retries, Incremental state surviving loss of .adops/, and a backup/restore playbook; parallel Pipelines on Postgres, a backfill command and the multi-day soak test go to the next horizon (user choice 2026-11-30)
- confirmed: a Server retry starts at the Step that failed instead of re-running the whole Pipeline; supersedes the h7 'retry re-runs the whole Pipeline' half, the 'holds the single run slot' half stays (user choice 2026-11-30)
- 'Retry' means only the in-run Dagster RetryRequested path in src/adops/infrastructure/dagster_server.py (3 tries, 300 s apart, only SourceUnreachableError/WarehouseUnreachableError). Hand-typed adops run, MCP runs and deploy workflows get no new retry behaviour.
- A Step is the smallest unit a retry can start at. A dbt Transform Step is rerun whole (no per-model resume), and a Sync Step is rerun whole, all its tables included.
- The retry learns which Step failed from data that survives between op attempts, such as Dagster run tags or event metadata, or a value kept in the in-process executor. The plan picks one and tests it. The h17 finding that Dagster caches the job per worker process means the retry keeps the release folder pinned at worker start.
- Retry start uses the same skip mechanics as deploy reruns (DeployPlan.from_step in domain/deploy_rerun.py and h18's Step statuses), so no third way of skipping Steps is invented. Whether a skipped-on-retry Step shows as UNCHANGED or as a new status is a PLAN question to put to the user.
- dlt keeps a copy of pipeline state, including the Incremental cursor, in the destination (_dlt_pipeline_state). By default it can restore that copy when the local pipelines_dir is empty. So making Incremental state survive may mostly be proving and pinning that behaviour (and the dataset/pipeline naming per Environment and Branch) rather than building new storage. A PLAN probe confirms this against the pinned dlt version.
- 'Losing .adops/' is about a Postgres Warehouse. With a DuckDB Warehouse the Warehouse file itself lives under .adops/, so losing .adops/ loses the data, and the playbook treats that as a restore-from-backup case, not a self-healing one.
- The single-VM production playbook (vision 11) is not finished here. The backup/restore playbook is one part of it and links from the existing playbooks (promotion.md, run-stage-and-prod-on-a-mac.md, run-a-trial-server-on-aws.md).
- Unit tests need ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres, as in earlier horizons. Free disk is measured before any VM or image build.
- confirmed: dbt Transform reports WarehouseUnreachableError when a crash or failed models coincide with an unreachable Postgres Warehouse, so it is retried; folded in as the first phase (user choice 2026-11-30)
- confirmed: Steps skipped on a retry get a new success status printed 'passed in an earlier try', writing no Load Record (user choice 2026-11-30)
- confirmed: the resume Step lives in the Server process keyed by Dagster run id; a crash still means FAILURE and a full run next tick (h12 stands)
- confirmed: each retry attempt keeps its own run id and trace (h22 stands); an unknown resume Step name starts at Step 1; DuckDB Warehouses skip the dbt reachability probe
- confirmed: the restore trial runs on the Mac host after a disk check, no VMs

**Risks**

- Decision conflict: the h7 decision 'A Server retry re-runs the whole Pipeline and holds the single run slot while waiting' is superseded in its first half by the user's binding answer. It must be recorded as superseded in decisions.md. The 'holds the single run slot' half stays and must not change by accident.
- Decision conflict: the reason given for the h12 decision 'max_resume_run_attempts 0' is partly that 'a retry re-runs the whole Pipeline', and that reason no longer holds. The decision itself stays (not reopened). PLAN must check that keeping it is still right when a crash happens mid-retry, and record a Clarification rather than change it.
- The h21 decision says Load Records carry a run id that 'retries reuse'. The h22 discovery says each retry mints a new uuid4 run_id, and h22 says 'a retried scheduled run gives one trace per attempt'. A partial retry makes this mismatch matter: Steps skipped on retry must not write Load Records or telemetry twice, and the run id meaning must be settled without breaking h21/h22 decisions.
- dlt's state restore from the destination may not behave as assumed. It may restore only on the first run of a pipeline name, may be keyed by dataset/pipeline name in a way the per-Environment or Branch layouts (h5 per-Environment state, h6 disabled '__' normalization) break, or may not run when the failed-load leftovers from h20 (a leftover load after kill -9) are present. Any of these could mean the fix needs real state storage.
- Restoring state from the Warehouse could load an older cursor than the data (a load that was committed but whose state was not saved), which would cause duplicate rows. Incremental merge/primary keys must make reloading safe, or the test must show the order of state and data commits.
- The Warehouse lock (h8: one per Pipeline run, 30 min wait) is released when run_in_environment returns (h21 discovery), so another run can take it between retry attempts. A partial retry must then run against whatever that other run changed. With concurrency deferred this stays narrow, but it can happen when a Branch or deploy run collides with a scheduled run.
- A scheduled run could retry from its failed Step while a deploy has meanwhile switched the 'current' release. The retry stays on its pinned folder (h17), but its later Steps could then save fingerprints or Load Records for a release that is no longer current. This adds to the open h17 blocker on overlap between changed-only deploys and scheduled runs.
- A real restore trial needs a Server. OrbStack VMs filled the disk before, and AWS costs credits. The trial must run on the Mac host or be credit-guarded, after a disk check.
- Adding Steps that are skipped on retry must keep 100% branch coverage and fit e2e inside each CI job's 20-minute timeout. A real 300 s retry wait cannot be part of the e2e, so the delay must stay injectable (retry_delay_seconds already is).
