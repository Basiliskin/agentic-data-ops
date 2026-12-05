# Horizon 35 — Run lifecycle use case

## Executive Summary

### 🎯 What are we trying to achieve?

Move everything that happens around a Pipeline run — opening the Environment Warehouse, the dlt State Folder notice, changed-only deploy planning, Branch runs, Load Records, the Run Log, telemetry export, run --all ordering and the Settings Marker save — out of the CLI file `src/adops/interface/run_command.py` into one shared, framework-free use case in `src/adops/application/`. The CLI, the Server and the MCP tools then become thin adapters over it. Nothing a user sees changes; done means 100% unit coverage and both CI end-to-end jobs green.

### 🧠 Why does this change need to happen?

Today the run sequence lives in a 935-line CLI module that reads files, swaps the process environment and prints with typer, and the Server and MCP reach into it for parts of the run. That makes the core run hard to test without the CLI, and each adapter repeats a slice of the lifecycle (the Server builds its own telemetry and skips the Run Log by taking a different path). One application entry with explicit per-adapter choices removes the copies and puts the run under the same purity rule as the rest of `application/`.

### At a glance

- **Phases:** 6
- **Complexity:** Medium–High (a behaviour-preserving move of ~400 lines and ~110 tests across three adapters)
- **Main risk:** a moved test drops a failure-path assertion, so 100% coverage hides a behaviour change (Run Log on failure, telemetry silence, lock-time failure shapes)
- **Quality target:** unit tests at 100% line+branch, local Docker e2e `test_server and duckdb` after phases 2–5, both CI e2e jobs green on the pushed commit
- **Testing focus:** lock-boundary ordering, per-adapter choices (Run Log, lock wait, Opener), exact error texts, no compatibility shims

## Implementation plan

### Order of work
```
Phase 1 — Move changed-deploy planning into application
        ↓  (builds on the new module phase 1 created)
Phase 2 — Move the single-Environment run into application
        ↓  (Branch runs reuse the run context phase 2 added)
Phase 3 — Move Branch runs and run dispatch into application
        ↓  (Run Log and telemetry wrap the single run entry from phase 3)
Phase 4 — Move Run Log and telemetry export into application
        ↓  (the Server adopts the entry phase 4 finished for CLI and MCP)
Phase 5 — Move Server runs onto the shared run entry
        ↓  (run --all calls the per-Pipeline entry; last phase pushes to CI)
Phase 6 — Move run --all ordering and marker save
```
```mermaid
graph TD
  P0["Move changed-deploy planning into application (move-deploy-planning-to-application)"]
  P1["Move the single-Environment run into application (move-environment-run-to-use-case)"]
  P0 --> P1
  P2["Move Branch runs and run dispatch into application (move-branch-run-and-dispatch)"]
  P1 --> P2
  P3["Move Run Log and telemetry export into application (move-run-log-and-telemetry)"]
  P2 --> P3
  P4["Move Server runs onto the shared run entry (move-server-run-onto-use-case)"]
  P3 --> P4
  P5["Move run --all ordering and marker save (move-run-all-and-prove-in-ci)"]
  P4 --> P5
```

### Phase 1 — Move changed-deploy planning into application

Technical ID: `move-deploy-planning-to-application` · Run Lifecycle (changed-only deploy planning) · application · small

**Goal** — Create src/adops/application/run_lifecycle.py and move into it the pure changed-deploy planning and early-failure reports (_deploy_run, _start_index, _deploy_state_unreadable, _warehouse_unreachable, _first_step_failed); run_command.run_in_environment keeps its signature and calls them.

**Why** — A changed-only deploy (adops run --all --changed --env stage|prod) reruns each Pipeline from its first changed Step. The code deciding that is pure logic but lives in the CLI module; it depends on nothing CLI-specific, so it is the smallest safe first move and creates the module later phases extend.

**Changes**
- Create flat src/adops/application/run_lifecycle.py importing only adops.domain, adops.application and allowed stdlib (no os, pathlib, typer, dotenv, opentelemetry, infrastructure).
- Move _deploy_run, _start_index, _deploy_state_unreadable, _warehouse_unreachable, _first_step_failed there unchanged under public names (plan_deploy_run, deploy_state_unreadable, warehouse_unreachable, first_step_failed); they take pipeline/settings text, DeployState, saved fingerprints, StepFingerprinting, Accepted-Change Records and return DeployRun or RunResult, never a Path.
- Change run_command.run_in_environment and _holding_lock to call the moved functions; delete the old private copies, no re-export shim.
- Add tests/unit/application/test_run_lifecycle_deploy.py on fakes.py: FULL plan -> start 0, partial plan -> start index, changed Settings Marker, unseen records for this Pipeline only, deploy-state error reports only its type and is not retryable, unreachable Warehouse reported as first Step failing retryable with the rest skipped.
- Move the pure-planning assertions (test_run_command.py ~2444-2722) and unreachable/first-step-failed assertions to the new file; CLI tests that prove --changed wiring stay, slimmed.
- Run the unit gate with ADOPS_TEST_POSTGRES_DSN set and ruff.

**Files / areas**
- `src/adops/application/run_lifecycle.py (new)`
- `src/adops/interface/run_command.py`
- `tests/unit/application/test_run_lifecycle_deploy.py (new)`
- `tests/unit/interface/test_run_command.py`

**How to verify**
- **Changed-deploy planning gives the same start Step** — A FULL plan gives start index 0 and a partial plan gives plan.start_index (today run_command.py returns 0 for DeployPlanKind.FULL); tests/unit/application/test_run_lifecycle_deploy.py asserts both with exact integers
- **First-Step failure reports keep their text, retryability and skipped rest** — deploy_state_unreadable's failed Step error is exactly `Step <name>: deploy state store: <ExceptionType>` and retryable is False; a test raises an exception whose message holds a fake secret and asserts the secret is absent from every StepReport
- **Old private copies deleted, CLI calls the moved functions** — `grep -nE "def (_deploy_run|_start_index|_deploy_state_unreadable|_warehouse_unreachable|_first_step_failed)" src/adops/interface/run_command.py` prints nothing

**Done when** — src/adops/application/run_lifecycle.py holds the changed-deploy planning and first-Step failure reports, used by run_command.run_in_environment, with the unit gate at 100% line+branch. Every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**
- g1: every moved branch (FULL vs partial plan, deploy-state unreadable, unreachable) gets an application test in this phase; no pragma: no cover
- g2: ruff passes, imports sorted
- g3: run_lifecycle.py is a top-level application/*.py file importing only domain, application and allowed stdlib
- g11: no new pytest markers

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| deploy-plan-parity | run_lifecycle.plan_deploy_run returns the same DeployRun start index that the old run_command._deploy_run did, for every plan kind. 10 = every branch below is pinned by an application test with exact expected values; 8 = all branches are covered but one is asserted only loosely (e.g. 'is not None'); below 7 = any branch is changed or untested. | A FULL plan gives start index 0 and a partial plan gives plan.start_index (today run_command.py returns 0 for DeployPlanKind.FULL); tests/unit/application/test_run_lifecycle_deploy.py asserts both with exact integers<br>Only Accepted-Change Records whose pipeline equals this Pipeline's name and whose id is not in DeployState.seen_record_ids count as unseen (today's filter `record.pipeline == pipeline.name`); a test passes a record for another Pipeline and a seen record, and asserts that neither forces a rerun<br>A changed Settings Marker (marker differs from DeployState.settings_marker) forces a full rerun, asserted in a test<br>`pytest tests/unit/application/test_run_lifecycle_deploy.py --cov=adops.application.run_lifecycle --cov-branch --cov-report=term-missing` shows 100% for run_lifecycle.py from the application tests alone<br>For a 10: the tests build fingerprints through StepFingerprinting on tests/unit/application/fakes.py (FakeFingerprintStore / FakeProjectFiles), not by stubbing current_fingerprints | The unseen-record filter drops the `record.pipeline == pipeline.name` check, so a record for another Pipeline makes this one rerun from Step 0. No test catches it because every fixture record names the same Pipeline<br>Coverage reaches 100% only because the old interface tests still run the moved code; the application test file alone leaves the partial-plan branch uncovered | 8 |
| early-failure-report-shape | deploy_state_unreadable and warehouse_unreachable return a RunResult whose first Step failed with the same message and retryable flag as today, with every later Step SKIPPED. 10 = message text, retryable flag and every SKIPPED status are asserted exactly; 8 = all are asserted but the skipped rest is checked only by count; below 7 = the text or the retryable flag differs. | deploy_state_unreadable's failed Step error is exactly `Step <name>: deploy state store: <ExceptionType>` and retryable is False; a test raises an exception whose message holds a fake secret and asserts the secret is absent from every StepReport<br>warehouse_unreachable's failed Step is retryable=True (so the Server retries it) and its error equals str(WarehouseUnreachableError(pipeline name, first step))<br>Every Step after the first has StepStatus.SKIPPED, and RunResult.environment equals the environment passed in<br>None of the moved functions takes or returns a pathlib.Path (their signatures take text, DeployState, mappings, StepFingerprinting and records) | The moved deploy_state_unreadable formats str(error) instead of type(error).__name__, leaking a Warehouse password from a driver error into the Run Log<br>warehouse_unreachable is ported with retryable=False, so the Server stops retrying an unreachable Warehouse; unit tests still pass because only the CLI path was asserted | 8 |
| single-copy-no-shim | run_command.py keeps no copy or re-export of the moved planning functions, and run_in_environment still produces identical --changed behaviour. 10 = grep is clean and one interface wiring test proves --changed reaches plan_deploy_run; 8 = grep is clean, wiring proven only indirectly; below 7 = a copy or alias remains. | `grep -nE "def (_deploy_run\|_start_index\|_deploy_state_unreadable\|_warehouse_unreachable\|_first_step_failed)" src/adops/interface/run_command.py` prints nothing<br>`grep -nE "^(_deploy_run\|_warehouse_unreachable\|_first_step_failed) *=" src/adops/interface/run_command.py` prints nothing (no alias shims)<br>run_command.run_in_environment's signature is unchanged (`git diff` shows no change to its def line or keyword defaults)<br>tests/unit/interface/test_run_command.py still contains at least one `adops run --all --changed --env stage` CLI test, and it passes | `_warehouse_unreachable = warehouse_unreachable` is left in run_command.py 'for the tests', which is the compatibility shim the plan forbids<br>The whole --changed CLI test block is moved, leaving no interface test that proves `adops run --all --changed` still plans a deploy | 8 |

Healer hint: If the application-only coverage run shows missing branches, add fakes-based tests in test_run_lifecycle_deploy.py for the FULL/partial and unreadable/unreachable cases instead of keeping the interface tests as their only cover.

</details>

### Phase 2 — Move the single-Environment run into application

Technical ID: `move-environment-run-to-use-case` · Run Lifecycle (single-Environment run) · application · medium

**Goal** — Move the body of run_command.run_in_environment (read settings and Pipeline, Assistant env filter, open the Environment Warehouse, load Accepted-Change Records and plan a changed deploy inside the lock, run_pipeline, State Folder notice before the first Step) into run_lifecycle.run_in_environment with project files, Warehouse opener, Clock, Orchestrator, notice callback and lock timeout injected.

**Why** — Every run in a named Environment (dev/stage/prod) goes through this sequence; the Server and CLI share it, yet it lives in the CLI module and reads files and prints with typer directly. Behind small injected interfaces the core run sits in one framework-free place that the Server, CLI, backfill and Assistant share.

**Changes**
- Add a ProjectSource Protocol to application/ports.py: settings_text(), pipeline_text(stem), accepted_records(), env(). Add ProjectReadError base in ports.py; interface ProjectFileError subclasses it. RUN_ERRORS and all error texts unchanged.
- Add a ProjectFolder adapter in run_command.py implementing ProjectSource over read_settings, read_project_files, load_project_records, project_env (helpers stay; same error texts).
- Add a frozen RunContext dataclass in run_lifecycle.py: source, open_warehouse (settings, environment, branch, opener, env) -> EnvironmentWarehouse, clock, orchestrator, notice (one-line callable, called with opened.state_folder_message before the run), lock_timeout (required, no default in application).
- Move the sequence into run_lifecycle.run_in_environment(context, pipeline, environment, *, changed, telemetry, resume_from, rewind, opener, segment) keeping the exact order: files read before the lock, records + deploy plan inside the lock, Clock.now inside the run, Assistant-only own_environment_env filter.
- Make run_command.run_in_environment a thin adapter building RunContext from ProjectFolder(project), a lambda resolving run_command.build_environment_warehouse at call time (keeps the conftest warehouses patch working), build_clock(), the given orchestrator, typer.echo as notice, and the caller's lock timeout (CLI/Server DEFAULT_LOCK_TIMEOUT, MCP 0). The Server still calls this wrapper.
- Add FakeProjectSource and a notice recorder to tests/unit/application/run_lifecycle_fakes.py on fakes.py's FakeEnvironmentWarehouse, FakeRunHandle, FakeLocks, FixedClock, FakeDeployStateStore.
- Move to test_run_lifecycle_environment.py: lock scope/release (~1676-1815), records inside the lock (~2137-2273), Load Records (~2749-2912), lock wait per opener (~3186-3273, asserting lock_timeout reaches for_run), State Folder notice order (~3290-3374). Interface keeps only wiring tests.
- Retarget test_server.py run_command.run_pipeline patches (~252, 283, 732, 1217) to adops.application.run_lifecycle.run_pipeline; update setattr(run_command, run_pipeline/load_project_records/build_clock) uses in test_run_command.py.
- Run the unit gate with ADOPS_TEST_POSTGRES_DSN set and ruff.
- Check free disk first (df -h), then run the local Docker e2e subset `pytest -m e2e tests/e2e -k 'test_server and duckdb'` and record its pass count in the ledger notes.

**Files / areas**
- `src/adops/application/run_lifecycle.py`
- `src/adops/application/ports.py`
- `src/adops/interface/run_command.py`
- `src/adops/interface/server.py`
- `tests/unit/application/run_lifecycle_fakes.py (new)`
- `tests/unit/application/test_run_lifecycle_environment.py (new)`
- `tests/unit/interface/test_run_command.py`
- `tests/unit/interface/test_server.py`
- `tests/unit/interface/conftest.py`

**How to verify**
- **Read, lock, plan, run and notice happen in today's order** — A test in tests/unit/application/test_run_lifecycle_environment.py with a missing Pipeline file asserts that ProjectReadError is raised and FakeLocks.timeouts is empty (no lock taken)
- **Lock wait is a required parameter chosen by each adapter** — `grep -n "lock_timeout" src/adops/application/run_lifecycle.py` shows no `= DEFAULT_LOCK_TIMEOUT` and no numeric default on RunContext.lock_timeout
- **Existing test seams and error texts keep working** — `monkeypatch.setattr(run_command, "build_environment_warehouse", ...)` in tests/unit/interface/conftest.py still controls the Warehouse that `adops run` uses (no test opens a real DuckDB file it did not open before)
- **Server runs still go through the shared core with the Server's choices** — server.py still passes `opener=Opener.SERVER` and resume_from to run_in_environment

**Done when** — run_lifecycle.run_in_environment runs a Pipeline in a named Environment through injected ProjectSource, Warehouse opener, Clock, Orchestrator, notice and lock timeout, with run_command.run_in_environment a thin adapter over it; unit gate at 100% line+branch. Every check under *How to verify* passes its bar.

**Depends on** — Move changed-deploy planning into application

**Guards**
- g1: each moved branch (lock unreachable, notice present/absent, changed vs not, rewind vs not, Assistant filter) covered by an application test in this phase; no pragma
- g2: ruff passes
- g3: ProjectSource and RunContext take no Path; run_lifecycle.py imports no os, pathlib, typer or infrastructure; DEFAULT_LOCK_TIMEOUT stays in infrastructure, passed in by adapters
- g7: ProjectEnvironmentWarehouse.for_run keeps calling module-global warehouse_lock and cli.app is untouched, so LOCK_PROBE still works
- g11: no new pytest markers
- g7: the local e2e subset 'test_server and duckdb' passes before the phase closes

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| lifecycle-order-preserved | run_lifecycle.run_in_environment reads the project files before taking the lock, loads Accepted-Change Records and plans the deploy inside it, reads the Clock inside the run, and calls notice after the lock and before the first Step. 10 = each ordering is pinned by a FakeLocks.events / mark() test; 8 = all orderings are tested, one only by call count; below 7 = any step moved across the lock boundary. | A test in tests/unit/application/test_run_lifecycle_environment.py with a missing Pipeline file asserts that ProjectReadError is raised and FakeLocks.timeouts is empty (no lock taken)<br>A test where FakeProjectSource.accepted_records() calls locks.mark('records') asserts the events order enter -> records -> exit (today records load inside the lock at run_command.py `records = load_project_records(project)`)<br>With state_folder_message set, the notice recorder receives exactly that one line after ('enter', env) and before the first Step runs; with it None, notice is never called<br>A WarehouseUnreachable from for_run returns the retryable first-Step failure, runs no Step and calls no notice<br>For a 10: the Assistant secret filter test shows that another Environment's secret is absent from the env passed to the Sync, and present for Opener.PERSON | accepted_records() is called before entering for_run, so a records file written while waiting for a 30-minute lock is missed; the records-inside-lock test was not moved<br>notice is called before for_run, so the State Folder message prints even when the lock is refused | 8 |
| lock-timeout-adapter-choice | RunContext.lock_timeout has no default in application/, and each adapter's existing wait reaches for_run unchanged: CLI and Server 30 min, MCP 0. 10 = one test per adapter asserts FakeLocks.timeouts; 8 = an application test plus the existing MCP test; below 7 = a default creeps into application/ or MCP waits. | `grep -n "lock_timeout" src/adops/application/run_lifecycle.py` shows no `= DEFAULT_LOCK_TIMEOUT` and no numeric default on RunContext.lock_timeout<br>An application test sets lock_timeout=7 on RunContext and asserts FakeLocks.timeouts == [7]<br>tests/unit/interface/test_mcp_server.py's busy test still asserts `locks.timeouts == [0]` (MCP passes ASSISTANT_LOCK_TIMEOUT = 0) and passes<br>test_run_project_keeps_the_cli_wait_by_default in test_mcp_server.py still asserts [DEFAULT_LOCK_TIMEOUT] and passes | The adapter builds RunContext with DEFAULT_LOCK_TIMEOUT whatever the lock_timeout argument is, so an MCP run blocks for 30 minutes instead of replying busy<br>RunContext.lock_timeout gets `= 30 * 60` as a default 'for convenience', copying an infrastructure constant into application/ | 8 |
| seams-resolved-at-call-time | The thin adapter resolves run_command.build_environment_warehouse and build_clock when a run starts, ProjectFileError subclasses ProjectReadError, and every file error text is unchanged. 10 = all bullets hold and no interface test was weakened to pass; 8 = all hold, with one test assertion loosened for a stated reason; below 7 = a seam is bound early or a text changes. | `monkeypatch.setattr(run_command, "build_environment_warehouse", ...)` in tests/unit/interface/conftest.py still controls the Warehouse that `adops run` uses (no test opens a real DuckDB file it did not open before)<br>A missing Pipeline file still raises ProjectFileError with the text `pipelines/<name>.yaml: file not found` (run_command.py `_read`), and `issubclass(ProjectFileError, ProjectReadError)` holds<br>test_server.py patches `adops.application.run_lifecycle.run_pipeline` (not run_command.run_pipeline), and its four patched tests pass<br>RUN_ERRORS still lists the same five error types | RunContext is given `open_warehouse=build_environment_warehouse` bound at import time, so the conftest monkeypatch no longer applies and interface tests quietly open real DuckDB files<br>ProjectReadError is added but ProjectFileError is left a plain Exception, so the use case's `except ProjectReadError` misses CLI file errors | 8 |
| server-path-unchanged | server._run_once still reaches run_pipeline through run_command.run_in_environment with Opener.SERVER and resume_from, and the local Docker subset proves it. 10 = unit tests plus a passing local e2e subset on this phase's tree; 8 = unit tests plus e2e after one rerun of a known unrelated flake; below 7 = e2e not run or failing. | server.py still passes `opener=Opener.SERVER` and resume_from to run_in_environment<br>A test_server.py test asserts that a Retry's resume_from reaches the patched run_lifecycle.run_pipeline<br>After `df -h` shows enough free disk, `pytest -m e2e tests/e2e -k 'test_server and duckdb'` exits 0 on this phase's working tree | The Server wrapper drops resume_from when it builds the new call, so a Retry reruns from the first Step; unit tests still pass because the retry test only checks the result status<br>The e2e subset is skipped because Docker was down, leaving the real Server path unproven | 7 |

Healer hint: When interface tests start hitting real infrastructure, the adapter bound a build_* factory too early: wrap it in a lambda that looks up run_command.<name> at call time.

</details>

### Phase 3 — Move Branch runs and run dispatch into application

Technical ID: `move-branch-run-and-dispatch` · Run Lifecycle (Branch runs and dispatch) · application · medium

**Goal** — Move _run_branch/_run_branch_locked and the Branch-vs-Environment choice from run_command._run_project into run_lifecycle.run_once; the adapter still swaps os.environ through an injected environ-scope callable.

**Why** — A Branch run rebuilds only the Steps that differ from stage, in the Branch's own schemas; it is the second way a run can go, and the choice between the two is still made in the CLI module. Moving both means CLI, backfill and the Assistant reach every kind of run through one entry; only Dagster's process-environment swap stays in interface.

**Changes**
- Add run_lifecycle.run_once(context, pipeline, environment, branch, *, changed, telemetry, rewind, opener, segment): compute own_environment (the run's Environment, or stage for a Branch; only for an Assistant opener), enter context.environ_scope(own_environment) (new RunContext field returning a context manager), dispatch to run_in_environment or a moved run_on_branch.
- Move _run_branch/_run_branch_locked as run_on_branch: reads source.env() inside the scope, Assistant filter, opens STAGE + branch, Clock inside the lock, plan_branch_run, transform/reverse_sync from plan.first_changed, records and segment; Branch runs still take no telemetry.
- Pass the Orchestrator via RunContext, built once by the adapter (DagsterOrchestrator.__init__ only stores arguments, so building before the lock changes no behaviour); delete build_orchestrator calls inside the lock.
- Keep _scoped_environ, _dagster_environ, _own_env in run_command.py; the CLI/MCP adapter builds environ_scope as own_environment -> _scoped_environ(_own_env(project, own_environment, {**os.environ, **_dagster_environ(project)})); the Server passes a no-op scope.
- Replace run_command._run_project with a call to run_once; delete _run_branch, _run_branch_locked, _filtered from interface, no shims.
- Move Branch tests (~1127-1293) to test_run_lifecycle_branch.py; add tests that the scope gets the right own_environment for PERSON vs ASSISTANT and Branch vs named Environment. Interface keeps dotenv/Dagster env and Assistant secret-filter/env-restore tests (~408-460, ~3508-3600).
- Retarget test_backfill_command.py patches of run_in_environment (~100, 229) and build_orchestrator (~101, 230, 257), and test_mcp_server.py SEAMS build_orchestrator (~278-307).
- Run the unit gate with ADOPS_TEST_POSTGRES_DSN set and ruff.
- Check free disk first (df -h), then run the local Docker e2e subset `pytest -m e2e tests/e2e -k 'test_server and duckdb'` and record its pass count in the ledger notes.
- run_command.run_in_environment, which the Server still calls until the Server phase (move-server-run-onto-use-case), builds its RunContext with a no-op environ_scope; add a test_server.py test that os.environ is unchanged before, during and after a Server run.

**Files / areas**
- `src/adops/application/run_lifecycle.py`
- `src/adops/interface/run_command.py`
- `tests/unit/application/test_run_lifecycle_branch.py (new)`
- `tests/unit/interface/test_run_command.py`
- `tests/unit/interface/test_backfill_command.py`
- `tests/unit/interface/test_mcp_server.py`
- `tests/unit/interface/test_server.py`

**How to verify**
- **Environ scope gets the right own Environment for each Opener** — Tests record the argument passed to a fake environ_scope for (PERSON, dev), (PERSON, Branch), (ASSISTANT, dev) and (ASSISTANT, Branch), and assert None, None, 'dev', 'stage'
- **Branch run opens stage's Warehouse and rebuilds only changed Steps** — A Branch test asserts that FakeEnvironmentWarehouse.first_changed equals the plan's first changed index for both transform and reverse_sync
- **Process-env swap stays in interface/ and the Server never swaps it** — _scoped_environ, _dagster_environ and _own_env are still defined in src/adops/interface/run_command.py
- **Orchestrator built once by the adapter, dispatch helpers gone** — `grep -nE "def (_run_project|_run_branch|_run_branch_locked|_filtered)\b" src/adops/interface/run_command.py` prints nothing

**Done when** — run_lifecycle.run_once chooses between a Branch run and a named-Environment run inside an injected environ scope, and run_command._run_project and _run_branch* are gone; unit gate at 100% line+branch. Every check under *How to verify* passes its bar.

**Depends on** — Move the single-Environment run into application

**Guards**
- g1: Branch path, dispatch and own_environment choice each get application tests in this phase; no pragma
- g2: ruff passes
- g3: environ_scope is a plain callable returning a context manager; run_lifecycle.py imports no os and never touches os.environ
- g11: no new pytest markers
- g7: the local e2e subset 'test_server and duckdb' passes before the phase closes

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| own-environment-choice | run_once passes environ_scope the run's Environment for an Assistant run in a named Environment, 'stage' for an Assistant Branch run, and None for person or Server runs, exactly as run_command.py's `own_environment = (environment if branch is None else STAGE) if _filtered(opener) else None`. 10 = all four combinations asserted in tests/unit/application/test_run_lifecycle_branch.py; 8 = three of the four; below 7 = Server or person runs get filtered. | Tests record the argument passed to a fake environ_scope for (PERSON, dev), (PERSON, Branch), (ASSISTANT, dev) and (ASSISTANT, Branch), and assert None, None, 'dev', 'stage'<br>The scope is entered before any ProjectSource.env() read and exited after the run returns or raises (a test raises from the fake Orchestrator and asserts the scope exited)<br>`grep -n "os\.\\|environ\[" src/adops/application/run_lifecycle.py` finds no os.environ access | own_environment is computed as the Branch's own name (br_feat) instead of stage, so an Assistant Branch run loses stage's Secret References and cannot open the Warehouse<br>SERVER is treated like ASSISTANT, which filters a scheduled run's secrets | 8 |
| branch-run-parity | run_on_branch opens STAGE with the branch, holds stage's lock under the stage-branch name, plans with plan_branch_run inside the lock, and passes plan.first_changed to transform and reverse_sync, with no telemetry. 10 = each fact asserted with FakeEnvironmentWarehouse.first_changed / sync_calls; 8 = all but no-telemetry asserted; below 7 = any of them differs. | A Branch test asserts that FakeEnvironmentWarehouse.first_changed equals the plan's first changed index for both transform and reverse_sync<br>The failed-to-lock case reports under the Branch Environment's name (stage_branch_name), e.g. `br_feat`, not under `stage`<br>run_on_branch passes no telemetry to run_pipeline (a FakeTelemetry passed into the context receives no export call for a Branch run)<br>Accepted-Change Records and Clock.now are read inside the lock (FakeLocks events show enter before the marks)<br>segment reaches run_pipeline for a Branch run (a Segment.LOADS Branch test runs only the Steps before the first Transform) | The ported Branch path reuses run_in_environment's warehouse_unreachable call with environment='stage', so the reported Environment changes from br_feat to stage<br>plan_branch_run is called before for_run to 'fail fast', reading stage fingerprints without the lock | 8 |
| adapter-process-env | The CLI/MCP adapter's environ_scope is _scoped_environ over _own_env(project, own_environment, {**os.environ, **_dagster_environ(project)}); the Server passes a no-op scope; Dagster and dotenv tests stay in interface/. 10 = the Server's no-op scope is pinned by a test and local e2e is green; 8 = both, but the Server scope is checked only by reading the code; below 7 = the Server swaps os.environ. | _scoped_environ, _dagster_environ and _own_env are still defined in src/adops/interface/run_command.py<br>A test_server.py test asserts that os.environ has the same contents before a Server run, during it (inside the patched run_pipeline) and after it<br>test_run_command.py still has the dotenv / DAGSTER_HOME env tests and the Assistant env-restore test, and they pass<br>`pytest -m e2e tests/e2e -k 'test_server and duckdb'` exits 0 on this phase's tree after `df -h` | The Server is given the CLI scope, so two Postgres Run Slots swap the process-wide os.environ under each other; unit tests pass because they run one Pipeline at a time<br>The adapter evaluates _own_env once, when it builds RunContext, from a stale os.environ snapshot, so it misses a .env edited between runs | 8 |
| orchestrator-built-once | build_orchestrator is called once per run by the adapter and never inside the lock; _run_project, _run_branch, _run_branch_locked and _filtered are gone from interface/. 10 = grep is clean and the MCP exact seam-order test is updated to the new order and passes; 8 = grep is clean, the seam test relaxed to a membership check; below 7 = old helpers remain. | `grep -nE "def (_run_project\|_run_branch\|_run_branch_locked\|_filtered)\b" src/adops/interface/run_command.py` prints nothing<br>`grep -n "build_orchestrator" src/adops/application/run_lifecycle.py` prints nothing<br>test_mcp_server.py's exact `seams.calls == ...` assertion for a busy Branch run lists build_orchestrator once, in its new position, and passes<br>test_backfill_command.py patches the new seam (a run_lifecycle function or RunContext) instead of run_command.run_in_environment / build_orchestrator, and its rewind assertions still pass | The seam-order assertion is replaced by `assert 'build_environment_warehouse' in seams.calls`, hiding that build_clock is now called twice<br>A Branch run still calls build_orchestrator inside run_on_branch through a leftover import, so the orchestrator is built twice | 8 |

Healer hint: If Assistant Branch runs cannot resolve secrets, check that run_once passes 'stage' (not the Branch name) as own_environment and that source.env() is read inside the entered scope.

</details>

### Phase 4 — Move Run Log and telemetry export into application

Technical ID: `move-run-log-and-telemetry` · Run Lifecycle (Run Log and telemetry) · application · medium

**Goal** — Move run_project's wrapping steps (telemetry decision: none for Branch, stage/prod only; secret-masked Run Log on success and known failures; reporting its name; exporting result lines; exporter shutdown) into run_lifecycle.run_and_record, called by the CLI and MCP (incl. the assistant-run child); RunContext.run_log may be None, which the Server uses from the next phase.

**Why** — Each run ends by writing a cleaned Run Log and, on stage/prod, sending result lines as OpenTelemetry logs; today this lives in the CLI module's run_project wrapper. Moving it for the CLI and MCP first keeps this change to one pair of adapters, and makes the 'no Run Log file' rule an explicit RunContext choice the Server can take next.

**Changes**
- Extend RunTelemetry in ports.py with export_result_lines(run_id, pipeline, environment, lines, secrets) and shutdown(timeout_seconds) (OtlpRunTelemetry already has both); FakeTelemetry records both with a fail_with option. Add a RunLogWriter Protocol write(environment, pipeline, timestamp, text) -> str | None returning the name only if the file still exists after pruning.
- Add ProjectSource.secret_values() (best effort, empty on read errors) implemented in ProjectFolder over project_secrets.project_secret_values; add a RunLogWriter adapter in run_command.py over build_run_log_writer() resolved at call time.
- Add the fixed per-adapter choices to RunContext (lines and error_lines formatters, run_log: RunLogWriter | None with None for the Server, telemetry_for, telemetry_timeout) and add run_lifecycle.run_and_record(context, pipeline, environment, branch, *, changed, rewind, opener, segment, resume_from, run_log_written) taking only per-run values; telemetry_for is called only when branch is None and environment is in FINGERPRINT_ENVIRONMENTS.
- Keep the order exactly: Run Log on success and on known run errors under the safely named Environment/Pipeline; write and Clock failures suppressed; result lines exported only when run_id is set; exporter shut down after export, and shut down + re-raise on any exception; no decision depends on which adapter called.
- Move run_environment_name into run_lifecycle (PipelineValidationError and ProjectReadError mean 'cannot be named'); mcp_server.py imports it from there.
- Make run_command.run_project a thin adapter passing result_lines/error_lines, the Run Log writer, telemetry_for over build_otel_export (endpoint check stays; stage/prod check moves in), and OTEL_TIMEOUT_SECONDS read at call time; delete _run_and_log, _report_run_log, _log_failure, _write_run_log. Leave run_command.run_in_environment, export_run_lines and _shut_down in place: server._runner/_run_once still use them until move-server-run-onto-use-case.
- Move Run Log tests (~1842-2072) and telemetry tests (~2953-3156) to test_run_lifecycle_records.py with FakeRunLogWriter; add a test that run_log=None writes nothing but still exports lines.
- Retarget test_cli.py build_run_log_writer (~104, 208) and run_project (~224, 248; still asserting lock_timeout==0 and Opener.ASSISTANT), and test_mcp_server.py SEAMS build_run_log_writer/build_clock and run_project (~550). test_server.py is not touched in this phase.
- Run the unit gate with ADOPS_TEST_POSTGRES_DSN set and ruff.
- Check free disk first (df -h), then run the local Docker e2e subset `pytest -m e2e tests/e2e -k 'test_server and duckdb'` and record its pass count in the ledger notes.

**Files / areas**
- `src/adops/application/run_lifecycle.py`
- `src/adops/application/ports.py`
- `src/adops/interface/run_command.py`
- `src/adops/interface/mcp_server.py`
- `tests/unit/application/fakes.py`
- `tests/unit/application/run_lifecycle_fakes.py`
- `tests/unit/application/test_run_lifecycle_records.py (new)`
- `tests/unit/interface/test_run_command.py`
- `tests/unit/interface/test_mcp_server.py`
- `tests/unit/interface/test_cli.py`

**How to verify**
- **Run Log written by CLI and MCP only, with the same text and naming** — With run_log=None, a test asserts that FakeRunLogWriter got no call and FakeTelemetry still received the result lines
- **Telemetry only on stage/prod, lines only with a run_id, always shut down** — Tests assert that telemetry_for is not called for a dev run or a Branch run, and is called for stage and prod (FINGERPRINT_ENVIRONMENTS = {stage, prod})
- **CLI and MCP reach run_and_record with their own choices** — tests/unit/interface/test_cli.py still asserts that the assistant-run child calls run_project with lock_timeout == 0 and Opener.ASSISTANT, and passes

**Done when** — run_lifecycle.run_and_record is the per-Pipeline entry used by CLI run/backfill and MCP run/preview (incl. the assistant-run child), with Run Log writing and telemetry decided inside it; unit gate at 100% line+branch. Every check under *How to verify* passes its bar.

**Depends on** — Move Branch runs and run dispatch into application

**Guards**
- g1: Run Log success/failure/unnamed/write-failure/clock-failure, telemetry none/no-run_id/export-failure/shutdown-on-exception and run_log=None covered by application tests in this phase; export_run_lines/_shut_down stay covered by the untouched test_server.py tests; no pragma
- g2: ruff passes
- g3: RunLogWriter returns a str name, never a Path; run_lifecycle.py imports no opentelemetry or infrastructure; OTLP endpoint/header parsing stays in run_command.build_otel_export
- g11: no new pytest markers
- g7: the local e2e subset 'test_server and duckdb' passes before the phase closes

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| run-log-per-adapter | run_and_record writes one secret-masked Run Log for a finished run or a known run error when context.run_log is set, and none when it is None (the Server's choice, wired in the next phase); unexpected errors and Environments/Pipelines that cannot be named safely write none. 10 = every case pinned in tests/unit/application/test_run_lifecycle_records.py with exact text; 8 = all cases tested, one only by count; below 7 = a run_log=None context writes a Run Log or an unexpected error writes one. | With run_log=None, a test asserts that FakeRunLogWriter got no call and FakeTelemetry still received the result lines<br>A known run error (one of the adapter-supplied known errors, e.g. WarehouseLocked) writes the error lines; an unexpected RuntimeError writes nothing and is re-raised (today only RUN_ERRORS write a Run Log, and RUN_ERRORS includes the infrastructure JobCompileError, so the tuple must be injected, not imported)<br>A Pipeline or Environment name that fails is_plain_name writes no Run Log (today run_command.py `if name is None or not is_plain_name(pipeline)`)<br>The written text equals the redacted result_lines joined with newlines; a test puts a ProjectSource.secret_values() value into a Step error and asserts it is absent from the text<br>run_log_written receives the name only when RunLogWriter.write returned one (the adapter keeps `written.name if written is not None and written.is_file()`) | run_and_record catches Exception instead of the injected known-errors tuple, so an unexpected error now writes a Run Log containing unredacted str(error)<br>run_and_record falls back to a default RunLogWriter when context.run_log is None, so a context built with run_log=None still writes .adops/logs/ files | 8 |
| telemetry-decision-and-shutdown | telemetry_for is called only when branch is None and the Environment is in FINGERPRINT_ENVIRONMENTS; result lines are exported only when run_id is set; the exporter shuts down exactly once after export, and on any exception before re-raising; export failures are swallowed. 10 = each rule pinned with FakeTelemetry call logs and fail_with; 8 = all but the shutdown-on-exception count; below 7 = a dev or Branch run builds an exporter, or an exception skips shutdown. | Tests assert that telemetry_for is not called for a dev run or a Branch run, and is called for stage and prod (FINGERPRINT_ENVIRONMENTS = {stage, prod})<br>A RunResult with run_id None exports no lines but shuts down once (today `if result.run_id is not None`)<br>With FakeTelemetry(fail_with=...) on export_result_lines, the RunResult is unchanged and shutdown is still called once<br>An exception from the run calls shutdown once and re-raises the same exception object<br>`isinstance(OtlpRunTelemetry.to_endpoint(...), RunTelemetry)` in tests/unit/infrastructure/test_otel_export.py still passes after RunTelemetry gains export_result_lines and shutdown | shutdown is called in a finally block and again after export, so a stage run flushes twice and doubles its 5-second timeout<br>The stage/prod check stays only in build_otel_export, and run_and_record calls telemetry_for for Branch runs, building an exporter that never exports | 8 |
| mcp-and-cli-wiring | run_command.run_project is a thin adapter over run_and_record, and MCP's run and preview (including the assistant-run child) reach it with lock_timeout 0 and Opener.ASSISTANT, reporting the Run Log name. 10 = the MCP background-run status shows the Run Log name and test_cli asserts lock_timeout==0 and Opener.ASSISTANT; 8 = one of these asserted; below 7 = MCP loses its Run Log name. | tests/unit/interface/test_cli.py still asserts that the assistant-run child calls run_project with lock_timeout == 0 and Opener.ASSISTANT, and passes<br>test_mcp_server.py's 'writes one Run Log of the CLI output' test passes with the same expected text<br>mcp_server.py imports run_environment_name from adops.application.run_lifecycle, and the background-run failure reply still names the Environment<br>`pytest -m e2e tests/e2e -k 'test_server and duckdb'` exits 0 on this phase's tree after `df -h` | run_environment_name is moved but still catches RUN_ERRORS by importing run_command, an application->interface import that the purity test flags<br>The adapter does not pass run_log_written through, so MCP status files report run_log: null for every run | 8 |

Healer hint: If a CLI or MCP test regresses, check which RunContext field differs per adapter (run_log, telemetry_for called per run, lock_timeout) instead of adding adapter checks inside run_and_record.

</details>

### Phase 5 — Move Server runs onto the shared run entry

Technical ID: `move-server-run-onto-use-case` · Run Lifecycle (Server adapter) · interface · medium

**Goal** — Make server._runner/_run_once run each scheduled Pipeline through run_lifecycle.run_and_record with run_log=None, Opener.SERVER, resume_from and DEFAULT_LOCK_TIMEOUT, building one exporter per run attempt and keeping the Server's error-to-failed-RunResult mapping; then delete run_command.run_in_environment, export_run_lines and _shut_down.

**Why** — Scheduled Server runs still take their own path: they call the CLI module's run_in_environment and export result lines themselves. Putting the Server on the same use case as the CLI and MCP removes the last lifecycle copy from interface/, while the Server's own choices (no Run Log file, Retry resume, one exporter per attempt) stay explicit RunContext values.

**Changes**
- Build the Server's RunContext in server.py: no-op environ_scope, run_log=None, typer.echo notice as today, lock_timeout=DEFAULT_LOCK_TIMEOUT, InOrderOrchestrator, and telemetry_for resolving run_command.build_otel_export at call time so each run attempt (including a Retry) gets its own exporter.
- Make server._runner/_run_once call run_lifecycle.run_and_record(context, pipeline, environment, None, opener=Opener.SERVER, resume_from=...); keep _run_once's mapping of RUN_ERRORS and unexpected errors to a failed first-Step RunResult carrying only the exception type name.
- Delete run_command.run_in_environment, export_run_lines and _shut_down and any helper left only for them; update server.py imports; no compatibility shims.
- Retarget test_server.py: patches of run_command.run_pipeline/build_environment_warehouse/OTEL_TIMEOUT_SECONDS (~252, 282, 283, 732, 1217, 1267) and export_run_lines move to the new seams; keep the check that exported lines equal result_lines(result) (~1231); add a test counting one exporter per run attempt including a Retry; keep the os.environ-unchanged test from move-branch-run-and-dispatch.
- Move the remaining direct run_command.run_in_environment tests in test_run_command.py to run_project or the application tests; keep the Server State Folder notice order test (~3315) passing.
- Run the unit gate with ADOPS_TEST_POSTGRES_DSN set and ruff.
- Check free disk first (df -h), then run the local Docker e2e subset `pytest -m e2e tests/e2e -k 'test_server and duckdb'` and record its pass count in the ledger notes.

**Files / areas**
- `src/adops/interface/server.py`
- `src/adops/interface/run_command.py`
- `tests/unit/interface/test_server.py`
- `tests/unit/interface/test_run_command.py`

**How to verify**
- **Server keeps one exporter per retry and its failure mapping** — A test_server.py test with a patched OtlpRunTelemetry.to_endpoint counts one exporter per run attempt, including a Retry
- **Server runs write no Run Log, keep resume and leave os.environ alone** — A test_server.py test runs a Pipeline through the Server path and asserts no file exists under the project's .adops/logs/ afterwards
- **Old Server helpers gone and the real Server path proven** — `grep -nE "def (run_in_environment|export_run_lines|_shut_down)\b" src/adops/interface/run_command.py` prints nothing

**Done when** — server._runner/_run_once run every scheduled Pipeline through run_lifecycle.run_and_record with run_log=None, and run_command.run_in_environment, export_run_lines and _shut_down are gone; unit gate at 100% line+branch. Every check under *How to verify* passes its bar.

**Depends on** — Move Run Log and telemetry export into application

**Guards**
- g1: the Server error mapping (known and unexpected errors), per-attempt exporter and run_log=None path each covered by test_server.py tests in this phase; deleted run_command functions leave no uncovered branch; no pragma
- g2: ruff passes, imports sorted
- g7: ProjectEnvironmentWarehouse.for_run keeps calling module-global warehouse_lock and cli.app is untouched, so LOCK_PROBE still works; after `df -h`, the local e2e subset 'test_server and duckdb' passes before the phase closes
- g11: no new pytest markers

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| server-telemetry-per-retry | server._runner/_run_once call run_and_record with run_log=None, Opener.SERVER, resume_from and DEFAULT_LOCK_TIMEOUT, build one exporter per run call, and still map a known or unknown error to a failed first-Step RunResult. 10 = both the exporter-count test and the mapping test exist; 8 = mapping tested, exporter count checked by reading the code; below 7 = one exporter is shared across retries. | A test_server.py test with a patched OtlpRunTelemetry.to_endpoint counts one exporter per run attempt, including a Retry<br>test_server.py still asserts that the exported lines equal result_lines(result) for a stage Server run<br>An unexpected error inside a Server run gives a RunResult whose first Step failed with only the exception type name<br>`grep -nE "export_run_lines\|_run_and_log\|_write_run_log\|_log_failure\|_shut_down\|def run_in_environment" src/adops/interface/*.py` prints nothing | telemetry_for is resolved once when the Server builds its RunContext, so every retry reuses an exporter that was already shut down and exports nothing<br>_run_once's error mapping is removed because run_and_record 'handles errors', so a Server run with a missing Pipeline file crashes the Dagster op | 8 |
| server-choices-preserved | A scheduled Server run goes through run_and_record with run_log=None, Opener.SERVER, resume_from and DEFAULT_LOCK_TIMEOUT, writes no Run Log file, never swaps os.environ and still prints the State Folder notice before the first Step. 10 = each fact pinned by a test_server.py or test_run_command.py test; 8 = all but one pinned, that one checked by reading server.py; below 7 = the Server writes a Run Log or loses resume_from. | A test_server.py test runs a Pipeline through the Server path and asserts no file exists under the project's .adops/logs/ afterwards<br>A Retry test asserts that resume_from reaches the patched adops.application.run_lifecycle.run_pipeline and that the opener is Opener.SERVER<br>The test asserting os.environ is unchanged before, during and after a Server run still passes<br>The Server State Folder notice order test (~3315) still passes, and FakeLocks.timeouts for a Server run equals [DEFAULT_LOCK_TIMEOUT] | The Server reuses the CLI's RunContext builder, so scheduled runs start writing .adops/logs/ files and swap the process-wide os.environ under concurrent Run Slots<br>resume_from is dropped when the Server switches to run_and_record, so a Retry reruns from the first Step; the retry test only checks the final status | 8 |
| server-path-proven-locally | run_command.py keeps no run_in_environment, export_run_lines or _shut_down, server.py imports none of them, and the local Docker subset passes on this phase's tree. 10 = grep clean and the e2e subset passes first time; 8 = grep clean and e2e passes after one rerun of a known unrelated flake; below 7 = e2e not run or failing, or a shim remains. | `grep -nE "def (run_in_environment\|export_run_lines\|_shut_down)\b" src/adops/interface/run_command.py` prints nothing<br>`grep -nE "run_in_environment\|export_run_lines" src/adops/interface/server.py` prints nothing<br>After `df -h` shows enough free disk, `pytest -m e2e tests/e2e -k 'test_server and duckdb'` exits 0 on this phase's working tree | `run_in_environment = ...` is kept in run_command.py as an alias 'for the backfill tests', the shim the plan forbids<br>The e2e subset is skipped because Docker was down, leaving the real scheduled-run path unproven | 8 |

Healer hint: If retries export nothing, telemetry_for was resolved once when the Server built its RunContext; resolve run_command.build_otel_export inside telemetry_for so each attempt builds its own exporter.

</details>

### Phase 6 — Move run --all ordering and marker save

Technical ID: `move-run-all-and-prove-in-ci` · Run Lifecycle (run --all ordering and deploy marker) · application · medium

**Goal** — Move run --all ordering (Pipeline Dependency order, cycles split into loads-then-builds Segments, each part its own locked run, stop at first failure) into application/run_all.py and the Settings Marker save after a fully passed changed deploy into run_lifecycle; the CLI run command keeps only argument checks, printing and exit codes. Push and record both CI e2e jobs green.

**Why** — adops run --all decides which Pipeline runs first and stops at the first failure; a changed-only deploy then saves a fingerprint of the Environment's settings so the next deploy can skip unchanged work. Both still live in the CLI module; moving them finishes the refactor, and the end-to-end CI jobs show the real CLI and Server behave the same.

**Changes**
- Add ProjectSource.pipeline_stems() (pipelines/*.yaml stems in name order) implemented in ProjectFolder over pipeline_files; Pipeline parse errors re-raised as PipelineValidationError with the same 'pipelines/<x>.yaml: <problem>' prefix so the CLI prints the same lines fail() does today.
- Add application/run_all.py: run_all(source, files: ProjectFiles, run_one: (stem, Segment) -> RunResult, report: RunResult -> None) -> bool; loads every Pipeline, computes dbt_source_reads per dbt project, walks run_all_order groups, runs LOADS for every cycle member whose first_transform_index != 0 then BUILDS for every member, reports each result, stops at the first failure. Never used by the Server.
- Move save_settings_marker into run_lifecycle.save_settings_marker(source, open_warehouse, environment, lock_timeout): opens for_repair with Opener.PERSON, saves settings_marker(settings, environment). CLI keeps _save_settings_marker_or_fail's message mapping and saves only after every Pipeline passed.
- Make run_command.run() call run_all with run_one bound to run_project and report printing result_output, raising typer.Exit(1) on False. Keep 'No Pipelines in pipelines/', the --all/--branch/--changed refusals and warn_about_pin in the CLI. Delete _pipelines_by_stem, _load_pipeline_file, _dbt_reads, _run_group.
- Move ordering/cycle-split tests (~1402-1618, incl. one-exporter-per-Pipeline ~3057) and marker-save tests (~2694-2709) to test_run_all.py and the run_lifecycle tests; rewrite the run_project_calls fixture (~1310-1340) as a run_one fake. Interface keeps refusal/help tests (~2376-2437) and one wiring test per CLI path.
- Run the unit gate with ADOPS_TEST_POSTGRES_DSN set and ruff; confirm run_command.py now holds only presentation, adapters, refusals, process env and the shared reader helpers.
- Commit on main with the attribution line and push; confirm both e2e matrix jobs ('test_demo_sync or (test_server and duckdb)', 'test_server and postgres') plus unit, connector and wheel-template jobs pass on the pushed commit; record the run id and job results in the horizon's evidence note. If only the known killed-CLI-backfill Postgres flake fails, rerun once and record both runs.

**Files / areas**
- `src/adops/application/run_all.py (new)`
- `src/adops/application/run_lifecycle.py`
- `src/adops/application/ports.py`
- `src/adops/interface/run_command.py`
- `tests/unit/application/test_run_all.py (new)`
- `tests/unit/interface/test_run_command.py`
- `docs/roadmaps/agentic-dataops/horizons/ (CI evidence note)`

**How to verify**
- **run --all order, cycle split and stop-at-first-failure unchanged** — tests/unit/application/test_run_all.py asserts the exact list of (stem, Segment) calls for a project without cycles, and for a two-member cycle where one member starts with a Transform (no LOADS call for it)
- **Settings Marker saved only after every Pipeline passed** — An application test asserts that FakeDeployStateStore holds the marker after the save and that FakeLocks recorded the passed lock_timeout
- **Same messages, refusals and exit codes from adops run** — An empty pipelines/ folder prints `No Pipelines in pipelines/` to stderr and exits 1
- **Both e2e matrix jobs green on the pushed commit** — `gh run view <run id> --json headSha,jobs` shows headSha equal to `git rev-parse origin/main` at verification time, and conclusion success for the jobs 'test_demo_sync or (test_server and duckdb)' and 'test_server and postgres'

**Done when** — application/run_all.py runs adops run --all: Pipeline Dependency order, loads-then-builds cycle split, stop at first failure, and the all-passed result that gates the Settings Marker save hand-off. Every check under *How to verify* passes its bar.

**Depends on** — Move Server runs onto the shared run entry

**Guards**
- g1: ordering, cycle split, stop-at-first-failure, marker save success/failure each covered in application tests; no pragma
- g2: ruff passes
- g3: run_all.py is a flat application/*.py file importing only domain, application and allowed stdlib
- g5: evidence note holds only the CI run id and job names (no hostnames, IPs, account ids, .env values) so the pre-commit Identifier Guard passes
- g6: same content passes the CI Identifier Guard step
- g7: cli.app and adops.infrastructure.environment_warehouse.warehouse_lock keep their names; both e2e matrix jobs must be green on the pushed commit
- g8: no template files touched
- g9: connector jobs must stay green on the pushed commit
- g10: pages.yml runs on the push; site/ unchanged
- g11: no new pytest markers

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| order-and-cycle-split | application/run_all.run_all walks the run_all_order groups; a cycle group runs Segment.LOADS for each member whose first_transform_index != 0, then Segment.BUILDS for every member; it stops at the first failed result and returns False. 10 = each rule asserted with a run_one fake's exact call list; 8 = rules asserted but the LOADS skip for a member that starts with a Transform is untested; below 7 = order or split differs. | tests/unit/application/test_run_all.py asserts the exact list of (stem, Segment) calls for a project without cycles, and for a two-member cycle where one member starts with a Transform (no LOADS call for it)<br>After a failing result, run_one is not called again and run_all returns False; report received every result up to and including the failure<br>One Pipeline gets one telemetry exporter per run part (the old ~3057 one-exporter-per-Pipeline test still passes in its new home)<br>`grep -nE "def (_pipelines_by_stem\|_load_pipeline_file\|_dbt_reads\|_run_group)" src/adops/interface/run_command.py` prints nothing | LOADS runs for every cycle member, including one whose first Step is a Transform (first_transform_index == 0), so that member runs its Transform twice<br>run_all goes on to the next group after a failure because it checks result.succeeded only inside a group | 8 |
| marker-save-after-full-pass | run_lifecycle.save_settings_marker opens for_repair as Opener.PERSON with the given lock_timeout and saves settings_marker(settings, environment); the CLI calls it only for --changed with --env, after every Pipeline passed, and keeps its message mapping. 10 = success, failure mapping and not-saved-after-failure all tested; 8 = two of the three; below 7 = a marker is saved after a failed run. | An application test asserts that FakeDeployStateStore holds the marker after the save and that FakeLocks recorded the passed lock_timeout<br>A CLI test where one Pipeline fails asserts that no marker was saved (the FakeDeployStateStore marker is unchanged)<br>A store error prints `Settings Marker not saved in <env>: deploy state store: <ExceptionType>; the next deploy reruns every Pipeline in full` and exits 1 (text unchanged from run_command.py) | save_settings_marker is called inside run_all after the loop whatever its return value, so a failed deploy records the marker and the next deploy skips the failed Pipeline<br>The moved function opens with the run's Opener instead of Opener.PERSON | 8 |
| cli-output-parity | With run_all in application/, `adops run` prints the same lines and exit codes for an empty project, a broken Pipeline file and --changed misuse. 10 = CliRunner tests pin each text and exit code; 8 = texts pinned, one exit code only implied; below 7 = a traceback or changed text. | An empty pipelines/ folder prints `No Pipelines in pipelines/` to stderr and exits 1<br>A broken pipelines/x.yaml under --all prints `pipelines/x.yaml: <problem>` lines to stderr and exits 1, and the output contains no `Traceback`<br>The --changed refusals (with --branch, with a Pipeline name, without --all, without --env, with --env dev) still raise typer.BadParameter with the `use \`adops run --all --changed --env stage\` or \`--env prod\`` hint<br>run_command.py no longer imports run_all_order, first_transform_index or dbt_source_reads | ProjectFolder raises PipelineValidationError for a broken file but run() calls run_all outside any except, so the user gets a Python traceback instead of the prefixed problem lines<br>The file prefix is lost because the parse error is re-raised with error.problems unchanged | 8 |
| ci-green-on-pushed-commit | The pushed commit's CI run shows the unit, connector, wheel-template and both e2e matrix jobs successful, and the evidence note names that run. 10 = the first run is green; 8 = green after one recorded rerun of only the known killed-CLI-backfill Postgres flake; below 7 = any job red, or the run is for another commit. | `gh run view <run id> --json headSha,jobs` shows headSha equal to `git rev-parse origin/main` at verification time, and conclusion success for the jobs 'test_demo_sync or (test_server and duckdb)' and 'test_server and postgres'<br>The same run shows the unit, connector-mysql, connector-mssql and wheel-template jobs successful<br>The evidence note under docs/roadmaps/agentic-dataops/horizons/ contains that run id, and `python scripts/identifier_guard.py` (the Identifier Guard) passes on it<br>If a rerun was needed, both runs' ids are in the note, and the only failing test in the failed run is the killed-CLI backfill on Postgres | The recorded run id belongs to the previous commit because the push was rejected and the developer copied the latest run from the Actions page<br>A Postgres e2e failure in a different test is rerun and labelled 'the known flake' | 8 |

Healer hint: If `adops run --all` prints a traceback for a bad Pipeline file, wrap the run_all call in run() with the same RUN_ERRORS -> fail(*error_lines(error)) mapping that run_one uses.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| run_command function map: lifecycle (moves) | Lifecycle: _pipelines_by_stem/_load_pipeline_file/_dbt_reads/_run_group (234-274, run --all order + loads-then-builds cycle split via run_all_order/first_transform_index/Segment); save_settings_marker (309-318, for_repair + deploy_state.save_marker); run_project (381-424, telemetry decision: none for Branch, build_otel_export only stage/prod + endpoint; export after run, shutdown on exception); _run_and_log/_report_run_log (427-470, Run Log on success and on RUN_ERRORS, suppress(Exception)); _filtered (515); _log_failure/run_environment_name/_write_run_log (528-554); export_run_lines/_shut_down (557-580); run_in_environment (602-675: read files, own_environment_env filter, open warehouse, load_project_records inside lock, changed-deploy plan inside lock, run_pipeline); _deploy_run/_start_index/_deploy_state_unreadable (678-718); _run_branch/_run_branch_locked (721-771); _holding_lock/_warehouse_unreachable/_first_step_failed (774-810). Path is a parameter of nearly all; _load_pipeline_file calls fail() (typer.Exit); _holding_lock calls typer.echo (788); _run_project uses os.environ (486). | src/adops/interface/run_command.py | ~405 lines move. Under g3 the use case cannot take pathlib.Path: project must be an opaque handle / ports. fail() and typer.echo need replacing by exceptions or callbacks. |
| run_command function map: presentation / CLI adapter (stays) | Presentation: OutputLine/result_lines/result_output/_summary_lines/_preview_lines/_sample_key_lines/fail (855-935, ~81 lines, pure except typer in fail). CLI adapter: run() typer command (165-231; lines 214-223 run --all orchestration and 230-231 marker save are lifecycle), run_one (356-378, catches RUN_ERRORS, echoes, Exit 1), _save_settings_marker_or_fail (295-306). Error mapping: ProjectFileError/RUN_ERRORS/error_lines (105-122). | src/adops/interface/run_command.py | CLI run --all loop and marker save must call the use case; CLI keeps arg parsing, run_one printing, fail(). |
| run_command function map: process env (stays) | _run_project (473-512) mixes the os.environ swap (_scoped_environ with {**os.environ, **_dagster_environ}) with Branch/non-Branch dispatch. _own_env (520-525) filters env for the Assistant. _dagster_environ (591-599). _scoped_environ (842-852). Branch path re-reads project_env inside the swap (508). | src/adops/interface/run_command.py | Split _run_project: interface sets the scoped environ then calls the use case inside it; Branch vs Environment dispatch moves into the use case. |
| run_command function map: adapter refusals (stay) | _refuse_changed_misuse (277-292, typer.BadParameter); --branch with --env refusal (210-211); --all with a Pipeline name / no-Pipeline refusals (214-227); 'No Pipelines in pipelines/' fail (220-221). | src/adops/interface/run_command.py | Stay in interface. |
| run_command function map: project-file reading | pipeline_files/accepted_record_files/load_project_records/_load_record/_relative (321-353, Path.glob, .yml refusal); read_project_files/read_settings/project_env/_read (820-839, Path.read_text, dotenv_values, os.environ); _secret_values (583-588 via interface/project_secrets.py which calls back into run_command.read_settings/project_env); resolve_environment_warehouse (813-817, only tests/unit/interface/conftest.py:64). | src/adops/interface/run_command.py | Use case needs a project-source port (settings text, pipeline text by stem, stems, accepted records, env, secret values); readers need a stable interface home since many commands import them. |
| run_command function map: factories (wiring, stay) | build_environment_warehouse (125-134), build_clock (137), RunLogWriter alias + build_run_log_writer (141-145), build_orchestrator (148, DagsterOrchestrator(release=project)), build_otel_export (152-158, OTEL env vars, FINGERPRINT_ENVIRONMENTS gate, 5s timeout), build_project_files (161, ProjectTree). Called lazily: build_clock() inside the lock (660,763,553); build_orchestrator inside the Branch lock (764) but outside it for non-Branch (493). | src/adops/interface/run_command.py | Factories become adapter wiring passed as ports; tests that monkeypatch run_command.build_* move to injecting fakes. Building the Branch orchestrator before the lock is a small timing change to note. |
| conflict: presentation needed by the lifecycle | Run Log text is result_lines(result) (463) and error_lines(error) (534); OTel export sends result_lines(result) (571). Server tests check exported lines equal run_command.result_lines (test_server.py:1231). | src/adops/interface/run_command.py | Either inject a line formatter (RunResult->lines, Exception->lines) into the use case, or move the pure result_lines/error_lines to application. Plan must pick one. |
| conflict: State Folder line printed from the lifecycle | _holding_lock prints opened.state_folder_message with typer.echo (787-788) before run(). Tests pin order: test_run_command.py:3290 and 3315 (Server). | src/adops/interface/run_command.py | Use case needs a notice callback invoked before run_pipeline. |
| State Folder check location | Already behind the Environment Warehouse: ProjectEnvironmentWarehouse.for_run calls _check_state_folder inside warehouse_lock (infrastructure/environment_warehouse.py:263-264, 332-345); surfaces as RunWarehouse.state_folder_message. | src/adops/infrastructure/environment_warehouse.py | No new State Folder port; only forward the message to the notice callback. |
| needs: Environment Warehouse port + Opener | present: EnvironmentWarehouse/RunWarehouse/RepairWarehouse with for_run(pipeline, lock_timeout), for_repair(wait), deploy_state, load_history, load_baseline, fingerprinting, sync(pipeline_file, rewind); Opener PERSON/SERVER/ASSISTANT; SyncRewind. | src/adops/application/environment_warehouse.py | Use case takes an EnvironmentWarehouse factory (settings, environment, branch, opener, env) since it opens one per Pipeline and per Segment. |
| needs: Clock / Orchestrator / ProjectFiles / DeployStateStore / LoadHistory ports | present: Clock (ports.py:243), Orchestrator (389), ProjectFiles.read_tree (236), DeployStateStore load/save_seen_records/save_marker (219), LoadHistory (369), LoadBaselineReader (374). | src/adops/application/ports.py | Reuse; Settings Marker save already goes through RepairWarehouse deploy_state.save_marker, no new marker port. |
| needs: telemetry port covering result-line export and shutdown | missing (partly): RunTelemetry (ports.py:384) has only export(records). export_run_lines/_shut_down use OtlpRunTelemetry.export_result_lines(run_id, pipeline, environment, lines, secrets) and shutdown(timeout) (infrastructure/otel_export.py:164,190), typed against the concrete class (run_command.py:557,577). | src/adops/application/ports.py | Extend the telemetry port with export_result_lines and shutdown; the build decision (endpoint, stage/prod only, none for Branch) needs a factory port or per-run argument; run --all needs one exporter per Pipeline (test 3057). |
| needs: Run Log writer port | missing as a Protocol: RunLogWriter is a Callable alias in interface (run_command.py:141) over write_run_log(project: Path, environment, pipeline, timestamp, text) -> Path \| None (infrastructure/run_log_store.py:13); lifecycle uses written.name and written.is_file() (554). | src/adops/infrastructure/run_log_store.py | Add a Path-free Run Log port returning the name if present; its absence expresses the Server's 'no Run Log'. |
| needs: secret values for masking | missing: _secret_values -> interface/project_secrets.project_secret_values(project), best effort; redact_secret_values already in application/secrets.py. | src/adops/interface/project_secrets.py | Port/callable for secret values; project_secrets imports run_command so moving readers updates it. |
| needs: Pipeline YAML / project file / Accepted Records loading port | missing: read_project_files, pipeline_files, load_project_records in interface with Path. Pure cores exist: domain.loader.load_pipeline/load_project_settings, domain.accepted_change_record.load_accepted_record, domain.pipeline_dependency.run_all_order/dbt_source_reads. | src/adops/interface/run_command.py | Add a project-source port; keep error text exactly (ProjectFileError 'pipelines/x.yaml: file not found', relative-path prefixes). |
| needs: DEFAULT_LOCK_TIMEOUT reachable from application | missing in application: DEFAULT_LOCK_TIMEOUT=30*60 in infrastructure/warehouse_lock.py:21, imported by run_command (83-85) as default. | src/adops/infrastructure/warehouse_lock.py | Make lock timeout a required parameter chosen by each adapter (CLI/Server 30 min, MCP 0). |
| importers: other interface commands | cli.py:14 run; backfill_command.py:14 PIPELINES_DIR, RUN_ERRORS, error_lines, fail, read_project_files, run_one; server.py:47-57 RUN_ERRORS, build_clock, build_environment_warehouse, build_otel_export, error_lines, export_run_lines, pipeline_files, project_env, read_settings, run_in_environment; mcp_server.py:77,91 RUN_ERRORS, error_lines, read_settings, project_env, build_environment_warehouse, ProjectFileError, run_project, run_environment_name, pipeline_files; accept_schema_command.py ACCEPTED_RECORDS_DIR, BRANCH_WITH_ENV, PIPELINES_DIR, ProjectFileError, fail, read_project_files, project_env, build_environment_warehouse, load_project_records, build_clock; rollback_command.py RUN_ERRORS, error_lines, fail, project_env, read_settings, build_environment_warehouse; drop_branch_command.py ProjectFileError, fail, read_settings, project_env, build_environment_warehouse; recover_command.py project_env, read_settings; validate_command.py ACCEPTED_RECORDS_DIR, accepted_record_files; assistant_files.py ProjectFileError; project_secrets.py read_settings, project_env. | src/adops/interface/run_command.py | Shared helpers are needed by non-run commands: keep in run_command or move to a small interface module (interface/project_files.py exists, 38 lines) and update every importer without shims; tests monkeypatch run_command.<name> attributes. |
| importers: tests outside test_run_command.py | tests/unit/interface/conftest.py:76 patches run_command.build_environment_warehouse (warehouses fixture) and uses resolve_environment_warehouse (64). test_server.py patches run_command.run_pipeline (252,283,732,1217), build_environment_warehouse (282), OTEL_TIMEOUT_SECONDS (1267). test_mcp_server.py SEAMS patch build_environment_warehouse/build_orchestrator/build_project_files/build_run_log_writer/build_clock (278-307), spy read_settings/read_project_files (1716-1717), use load_project_records (1542), run_project (550). test_cli.py patches build_run_log_writer (104,208), run_project (224,248) asserting lock_timeout==0 and opener is Opener.ASSISTANT. test_backfill_command.py patches run_in_environment (100,229) with fake (project, pipeline, environment, orchestrator, **options), build_orchestrator (101,230,257). test_rollback (325), test_validate (446), test_accept_schema (105) also patch run_command. test_init_command imports DAGSTER_FILE and pipeline_files. | tests/unit/interface/conftest.py | Each phase moving a seam updates these patch targets; budget for test_server, test_mcp_server, test_cli, test_backfill too. |
| Server path | _runner (server.py:182-191) builds telemetry per run with build_otel_export(project_env(project), environment), calls _run_once, then export_run_lines; no Run Log. _run_once (195-219) calls run_in_environment(project, pipeline, environment, InOrderOrchestrator(), telemetry=..., resume_from=..., opener=Opener.SERVER) with default 30-min lock; no env swap; maps RUN_ERRORS/unexpected errors to a failed first-step RunResult. Server freshness (309-320) uses build_environment_warehouse/build_clock. server._pipelines reads files with Path.read_text (175-179). | src/adops/interface/server.py | Single-Pipeline entry needs resume_from, injected orchestrator, optional telemetry, optional Run Log writer (None for Server). Server keeps its error-to-RunResult mapping and per-retry telemetry. |
| MCP path | _guarded_run (mcp_server.py:728-746) calls run_command.run_project(project, pipeline, environment, branch, lock_timeout=ASSISTANT_LOCK_TIMEOUT (=0), opener=Opener.ASSISTANT, run_log_written=callback). background_run (749-777) called by the hidden assistant_run child (984-1003) wrapped in background_runs.hold_alive/write_status; infrastructure/background_runs.py never touches the run. _sanitized_errors maps WarehouseLocked to busy. run_environment_name used for failed status (764). | src/adops/interface/mcp_server.py | MCP takes the same path as the CLI (env swap + Run Log + telemetry decision) with lock 0, ASSISTANT, run_log_written. Interface run_project wrapper (env swap + use case) can stay as the CLI/MCP entry; background_runs unchanged. |
| guard g7: LOCK_PROBE seam | LOCK_PROBE (tests/e2e/test_demo_sync.py:578-597) replaces adops.infrastructure.environment_warehouse.warehouse_lock and calls adops.interface.cli.app; it patches nothing in run_command (guard text stale). | tests/e2e/test_demo_sync.py | g7 holds if ProjectEnvironmentWarehouse.for_run/for_repair keep calling module-global warehouse_lock (lines 254, 312) and cli.app exists; neither may be renamed. |
| guard g3: application purity | test_application_purity.py bans os, sys, io, pathlib, subprocess, socket, sqlite3 and third-party imports in src/adops/application/*.py (AST scan, top-level glob only). | tests/unit/application/test_application_purity.py | Use case takes everything through ports/callables, no Path in signatures; must be a flat file (e.g. application/run_lifecycle.py) or the scan extended. |
| guard g1: 100% branch coverage | Lifecycle branches covered today only through CLI tests: Run Log write failure ignored (1995-2041), clock failure (2072), telemetry shutdown on exception (3071-3084), deploy-state unreadable (2722), warehouse unreachable (1799,1815,3230), marker save failure type-only (2694-2709). | tests/unit/interface/test_run_command.py | Each moved branch needs an application test on fakes.py in the same phase; no pragma. |
| test_run_command.py structure | 3606 lines, 178 tests (139 via cli.app invoke helpers, 25 direct run_project/run_in_environment). Autouse fixtures depend on conftest warehouses fixture. 21 setattr(run_command, ...) calls: run_pipeline x4, build_orchestrator x3, build_run_log_writer x3, load_project_records x3, run_project x3, build_clock x2, build_environment_warehouse x1, run_in_environment x1, OTEL_TIMEOUT_SECONDS x1. run --all tests use a run_project_calls fixture (1310-1340) with positional fake (project_dir, pipeline, environment, branch=None, *, changed, rewind, segment); pipeline_calls (2831) captures run_pipeline kwargs. | tests/unit/interface/test_run_command.py | Positional-signature fakes break when signatures change; each phase updates them with its move. |
| test_run_command.py groups: move vs stay | Move to application tests (~110): Branch runs (1127-1293), run --all ordering + cycle split (1402-1618), lock scope/release (1676-1815), Run Log (1842-2072), Accepted Records loading inside lock (2137-2273), changed deploys excl. refusals (2444-2722), Load Records (2749-2912), telemetry export (2953-3156), lock wait per opener (3186-3273), state folder notice (3290-3374). Stay (~65): printing/format (280-405, 946-1025, 2082-2109), dotenv + Dagster env (408-460), real-adapter DuckDB integration (523-861), --changed refusals/help (2376-2437), pin warnings (3401-3440), Assistant secret filter/env restore (3508-3600). | tests/unit/interface/test_run_command.py | One test-migration slice per lifecycle area alongside its code move. fakes.py has FakeEnvironmentWarehouse/FakeRunHandle/FakeRepairHandle/FakeLocks/FakeTelemetry/FakeDeployStateStore/FakeProjectFiles/FixedClock/TickingClock; need FakeRunLogWriter, fake project source, result-line telemetry fake. |
| needs: Run Liveness Lock stays CLI/Server-only | present and outside run_command: infrastructure/run_liveness.py used by recover_command and dagster orchestrator; run_command does not reference liveness. | src/adops/infrastructure/run_liveness.py | No liveness wiring to move; risk removed. |
| size estimate per category | run_command.py 935 lines: imports/constants ~120; factories ~38; CLI command + run_one ~90; refusals 16; marker wrapper 12; lifecycle ~405; process env ~65; project-file reading ~60; presentation ~81. | src/adops/interface/run_command.py | Suggested cut: (1) ports + project-source + result-line seam; (2) single-Environment run (run_in_environment + deploy + holding_lock, ~210 lines; Server, backfill); (3) Branch run (~50); (4) Run Log + telemetry wrapper (~110; CLI, MCP); (5) run --all order + cycle split + marker save (~55). run_command ends ~450-500 lines. |

## Repo guards this plan works under

| Id | Enforces | When | Defined in | Phases |
|---|---|---|---|---|
| g1 | Unit tests must pass with 100% line+branch coverage of the adops package (fail_under=100, branch=true; only 'if TYPE_CHECKING:' excluded), with ADOPS_TEST_POSTGRES_DSN set (local: postgresql://postgres:adops@localhost:55432/postgres). | on pull request and push to main | .github/workflows/ci.yml (job unit) + pyproject.toml [tool.coverage] | 1, 2, 3, 4, 5, 6 |
| g2 | ruff check E,F,W,I,B,UP, line length 100. | on lint / CI unit job | pyproject.toml [tool.ruff] + ci.yml Lint step | 1, 2, 3, 4, 5, 6 |
| g3 | src/adops/application/*.py may import only adops.domain, adops.application and stdlib except os, sys, io, pathlib, subprocess, socket, sqlite3 (no third-party). | on unit tests | tests/unit/application/test_application_purity.py | 1, 2, 3, 4, 6 |
| g4 | src/adops/domain/ may import only adops.domain and stdlib except os, sys, io, pathlib, random, time, subprocess, socket, sqlite3. | on unit tests | tests/unit/domain/test_domain_purity.py | all (repo-wide) |
| g5 | Blocks commits whose staged docs contain machine identifiers (IPs, EC2 hostnames, account ids) or .env values. | pre-commit | .githooks/pre-commit -> scripts/identifier_guard.py | 6 |
| g6 | Identifier Guard scans tracked files and fails on any hit. | on pull request and push to main | .github/workflows/ci.yml (Identifier Guard step) | 6 |
| g7 | Docker e2e 2-job matrix ('test_demo_sync or (test_server and duckdb)'; 'test_server and postgres'), 20 min each; tests/e2e/test_demo_sync.py LOCK_PROBE monkeypatches a run_command seam. | on pull request and push to main | .github/workflows/ci.yml (job e2e) | 2, 3, 4, 5, 6 |
| g8 | Built wheel contains every listed template file. | on pull request and push to main | .github/workflows/ci.yml ('Project templates ship in the wheel') | 6 |
| g9 | Connector Test Suite passes on MySQL 8.4, MariaDB 11.4, SQL Server 2022. | on pull request and push to main | .github/workflows/ci.yml (connector-mysql, connector-mssql) | 6 |
| g10 | Site builds and deploys on every push to main. | on push to main | .github/workflows/pages.yml | 6 |
| g11 | --strict-markers: only the 'e2e' marker. | on pytest | pyproject.toml [tool.pytest.ini_options] | 1, 2, 3, 4, 5, 6 |

## Out of Scope

- Merging the five adops-schema stores (candidate 4): excluded by the task; stores stay separate per h18/h21.
- The os.environ swap, Dagster process env setup and Run Liveness Lock wiring: stay in interface (h9/h30/h26, h1, g3).
- Printing/presentation (typer.echo, result_lines/result_output/_preview_lines): stays in interface by the user's scope answer.
- Adapter-specific refusals (MCP stage/prod refusal, --changed misuse, invalid --env/Pipeline names): stay in adapters (h9).
- Any behaviour change (new timeouts, DuckDB lock->busy on snapshot reads, Server run --all ordering, Server Run Logs): behaviour-preserving refactor.
- A port for the five non-Warehouse factories and moving WarehouseSchemas/LocalBranchState out of the Environment Warehouse: YAGNI per h34.
- Local Server run, AWS trial, PyPI release: user's quality bar.
- Fixing the open e2e flake blocker: separate.
- Refactoring other interface commands (drop-branch, freshness, accept-schema, check-connection, read-logs) beyond import updates.
- Moving the shared reader helpers (read_settings, project_env, read_project_files, pipeline_files, load_project_records, ProjectFileError, fail, RUN_ERRORS, error_lines, *_DIR) out of run_command.py into their own interface module: not needed by any phase (YAGNI)
- A port for the non-Warehouse factories and moving WarehouseSchemas/LocalBranchState out of the Environment Warehouse: YAGNI, as in horizon 34
- Ordering Server runs like run --all, Run Logs for Server runs, DuckDB busy-instead-of-wait for snapshot reads: behaviour changes
- Fixing the open killed-CLI-backfill Postgres e2e flake: separate blocker; last phase only reruns once and records it
- Local Server run, AWS trial and PyPI release: outside the user's done bar
- Refactoring other interface commands beyond import or patch-target updates

## Success Criteria

- (1) One application use case owns the run sequence; CLI run/run --all/backfill, Server run_in_environment/_run_once and MCP run/preview (incl. the hidden assistant-run child) all reach run_pipeline through it, and no adapter duplicates any lifecycle step. (2) interface/ keeps only argument reading, printing (typer.echo, result_lines/result_output formatting), the os.environ swap (_scoped_environ) and Dagster process env setup, adapter-specific refusals (MCP dev/Branch-only refusal, MCP busy-on-first-try vs CLI 30-min lock wait, --changed misuse refusal), and wiring real infrastructure into ports; run_command.py shrinks accordingly. (3) Every file/IO touch of the use case (Run Log writer, State Folder stamp/move-aside, Settings Marker, Deploy State, Load Records, telemetry, project file reads, Clock) goes through application/ ports; guards g3 and g4 pass; no new pragma: no cover. (4) Observable behaviour unchanged: same result lines, exit codes, Run Log text/naming; Run Logs only for CLI and MCP runs (scheduled Server runs write none but still export result lines as OTel logs on stage/prod); Load Records and telemetry only stage/prod; uuid4 run id per run; per-Pipeline lock scope and Postgres Warehouse-wide + Pipeline Lock identity; fingerprints forgotten from the failing Step on; Server Retry resume semantics; run --all dependency order and cycle split, Server not ordered; backfill rewind and is_backfill only on the rewound table; Assistant-only secret filter and External Access off. (5) Unit gate at 100% line+branch with ADOPS_TEST_POSTGRES_DSN set; ruff passes; lifecycle tests move to application-level tests on tests/unit/application/fakes.py, interface tests only check adapter wiring. (6) Both CI e2e matrix jobs green on the pushed commit. No local Server run, AWS trial or release.
- Move changed-deploy planning into application: src/adops/application/run_lifecycle.py holds the changed-deploy planning and first-Step failure reports, used by run_command.run_in_environment, with the unit gate at 100% line+branch.
- Move the single-Environment run into application: run_lifecycle.run_in_environment runs a Pipeline in a named Environment through injected ProjectSource, Warehouse opener, Clock, Orchestrator, notice and lock timeout, with run_command.run_in_environment a thin adapter over it; unit gate at 100% line+branch.
- Move Branch runs and run dispatch into application: run_lifecycle.run_once chooses between a Branch run and a named-Environment run inside an injected environ scope, and run_command._run_project and _run_branch* are gone; unit gate at 100% line+branch.
- Move Run Log and telemetry export into application: run_lifecycle.run_and_record is the per-Pipeline entry used by CLI run/backfill and MCP run/preview (incl. the assistant-run child), with Run Log writing and telemetry decided inside it; unit gate at 100% line+branch.
- Move Server runs onto the shared run entry: server._runner/_run_once run every scheduled Pipeline through run_lifecycle.run_and_record with run_log=None, and run_command.run_in_environment, export_run_lines and _shut_down are gone; unit gate at 100% line+branch.
- Move run --all ordering and marker save: application/run_all.py runs adops run --all: Pipeline Dependency order, loads-then-builds cycle split, stop at first failure, and the all-passed result that gates the Settings Marker save hand-off.

## Alignment Preview

Accepted on the first preview (no redirect). Two concerns raised and taken: per-adapter fixed choices moved onto the run context (phase 4 entry takes only per-run values); the local Docker e2e subset `test_server and duckdb` runs at the end of each middle phase (user-confirmed).

## Quality Gate

Full path, one iteration. Critic: 0 blockers, 1 major (`phase-blast-radius`: old phase 4 bundled CLI, MCP and Server; old phase 5 named three results), minors otherwise passing (scores 8–9). Healed: the Server move split into its own phase (user-confirmed), the last phase's expected result reduced to one artifact with the CI proof kept inside it. Fixed mechanically: duplicate out-of-scope entries removed; phase 3 states the Server's no-op environment scope; one phase renamed to a plain name. No verification call. Accepted debt: none. Verdict: passed.

## Cost

Budget 9–11 Agent calls (full path with Discovery). Made 8: memory brief, analysis, Discovery, decomposition, preview concerns, rubrics (+1 short resume to file its output), critic, healer. Within budget.

## Full analysis

**Domain shape:** technical — An internal layering refactor moving existing orchestration from interface/ into application/ behind ports, with no new DataOps business rule.

| Term | Meaning |
|---|---|
| Run Lifecycle | The ordered sequence around one or many Pipeline runs: open the Environment Warehouse, Settings Marker and Deploy State checks, run --all order and cycle split, dlt State Folder check, run_pipeline, Load Records, Run Log, telemetry export, Settings Marker save. |
| Run Use Case | The single application/ entry point owning the Run Lifecycle, shared by CLI, Server and MCP. |
| Thin Adapter | An interface/ caller that only reads arguments, sets process env, applies its refusals and lock policy, wires infrastructure into ports, and prints. |
| Environment Warehouse | The h34 port, opened once with an Opener, through which every Warehouse store, lock and connection is reached. |
| Opener | Who starts the run (person, Server, Assistant); decides the Assistant-only secret filter and dbt External Access off. |
| Run Log | Secret-masked per-Pipeline log in .adops/logs/<env>/, written only by CLI and MCP runs; text equals printed result lines; failed write never changes outcome. |
| Settings Marker | sha256 of an Environment's canonical settings saved in Deploy State; changed-only deploys compare it. |
| Lifecycle Port | A new application/ports.py protocol (Run Log writer, State Folder, Settings Marker/Deploy State, telemetry, project files) keeping the Run Use Case free of os, pathlib, typer, dagster. |

**Assumptions**
- confirmed: scope moves the whole run lifecycle incl. run --all ordering, changed deploys, Branch runs, telemetry decision
- confirmed: done = unit tests 100% + both CI e2e jobs green; no local Server run, AWS trial or release
- Horizon 34 is committed as 86e4bba with CI green; the use case opens Warehouses only through the Environment Warehouse port and Opener.
- The use case lives in application/ next to run_pipeline.py; 'one use case' means one shared entry point, possibly a small module cluster.
- Lifecycle needs not yet behind ports (Run Log writer, State Folder stamp/move-aside, Settings Marker read/save, Deploy State, telemetry export, project file / Pipeline YAML loading, secret values for masking) get thin ports in application/ports.py, implemented by existing infrastructure modules unchanged.
- os.environ swap and Dagster process env setup (_scoped_environ, _dagster_environ, _own_env) stay in interface (h9/h30); the use case receives a ready Orchestrator/env.
- Per-adapter differences (Run Log on/off, lock timeout/busy, Opener) are explicit parameters chosen by each adapter, never detected in the use case.
- Pipeline YAML parsing and Pipeline Dependency computation get pure cores; file reading stays behind a ProjectFiles-style port.
- The e2e LOCK_PROBE seam now patches adops.infrastructure.environment_warehouse.warehouse_lock and adops.interface.cli.app (to verify in Discovery), so guard g7 holds if those names stay.
- Public helpers imported from run_command may move; every importer is updated in this horizon, no compatibility shims (h34 precedent).
- confirmed: preview accepted as 5 phases
- confirmed: phases 2-4 end with the local Docker e2e subset 'test_server and duckdb'
- Per-adapter fixed choices (formatters, Run Log writer or None, telemetry factory/timeout) live on RunContext; run_and_record takes only per-run values
- Presentation stays in interface; the use case gets line formatters and a notice callback injected
- Lock timeout is a required parameter: CLI/Server 30 min, MCP 0
- Shared reader helpers stay in run_command.py; no compatibility shims
- If only the known Postgres flake fails in CI, rerun once and record both runs

**Risks**
- h1 decision + guard g3: Path, os.environ, typer.echo, file reads, Dagster env must not leak into application/; too much left behind misses the objective.
- h11/h22: a shared use case could make Server runs write Run Logs or stop their OTel log export; needs a test pinning each adapter's choice.
- The 3606-line test_run_command.py pins behaviour via interface entry points and monkeypatched build_* factories; migrating it can silently drop branch assertions (failure-path Run Logs, log-write failure ignored, telemetry silence, deploy-state-unreadable, warehouse-unreachable, first-step-failed).
- Ordering is fragile: Settings Marker check before / save after under the exclusive key; State Folder check before Sync; fingerprint forget per Step; Load Records before telemetry; per-Pipeline lock per segment in the cycle split.
- Branch runs and changed-only deploys have separate paths (_run_branch/_run_branch_locked, _deploy_run/_start_index); merging could change which Steps rerun.
- Lock policy differs by adapter (CLI 30 min, MCP try-once busy, Server Retry + resume_from); must be a parameter.
- Open e2e flake (killed CLI backfill on Postgres) can make the CI bar look red for unrelated reasons.
- The h26 CLI Run Liveness Lock must stay CLI-only and not move into the shared use case.
