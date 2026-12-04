# Horizon 30 — Assistant dev-safety and lock-safe reads

## 🎯 What are we trying to achieve?

Make the Assistant's dev and Branch work safe and dependable. Dev dbt code run by the Assistant must not be able to reach stage or prod data. A long dev run must not be silently cut off by the Assistant client's tool-call timeout. A quick read-only check on a DuckDB Warehouse that another run is using must say "warehouse busy, try again later" instead of "unreachable".

## 🧠 Why does this change need to happen?

- **Secrets and other databases.** dbt already ignores a `dbt/profiles.yml` in the Project, because adops always passes its own temporary profile; a test will prove it. The real gaps are elsewhere: a dev run loads the whole `.env` into the process, so dbt's `env_var()` can read stage and prod passwords, and on DuckDB, model SQL can `ATTACH` the stage or prod file.
- **Timeouts.** MCP `run` and `preview` wait for the whole run. Claude Desktop cancels a tool call after about 60 s, and newer Claude Code versions move it to the background after about 2 min, so a long run can end with no result.
- **Busy DuckDB file.** `test_connection` and non-dev `accept-schema` open the DuckDB file read-only without the adops lock. While a run holds the file, they report a misleading "Warehouse is unreachable".

## At a glance

- **Phases:** 7 (revision 1 added Phase 6 after the first headless trial; 6 originally, raised from the 3–5 target by user choice)
- **Revision 1 (2026-12-04):** the first headless trial showed Claude Code cannot wait between `run_status` calls (13 calls in ~30 s, all `running`, then the turn ended while the run still went on). New Phase 6 makes `run_status` wait up to ~25 s on the server and tells the Assistant not to end its turn while running; the trial is now Phase 7. Previous plan: `horizon-30-…-roadmap.rev0.json`.
- **Complexity:** Medium. Subprocess spawning plus liveness under a 100% coverage gate is the hardest part.
- **Main risk:** a detached Background Run dies or is orphaned, and `run_status` must report it as failed rather than "running" forever. A related risk is that External Access off blocks dbt features (seeds, `read_csv`) in Assistant DuckDB runs.
- **Testing focus:** secrets that never leak (into replies, status files, os.environ), real DuckDB lock collisions from a second process, in-process coverage of the child command, and one real headless Claude Code run longer than 2 minutes.

## Order of work
```
Phase 1 — Add own Environment secret filter to runs
        ↓  (the next phase reuses the assistant_run keyword this one adds)
Phase 2 — Add External Access block to Assistant dbt runs
        ↓  (independent; fits here, before the Background Run work)
Phase 3 — Add busy reply to read-only DuckDB checks
        ↓  (the child command needs the secret filter and the External Access block)
Phase 4 — Add the hidden Background Run child command
        ↓  (MCP spawns the child this phase builds)
Phase 5 — Change MCP run and preview to Background Runs
        ↓  (this phase changes the run_status tool and Skills Phase 5 added)
Phase 6 — Make run_status wait while a run is running
        ↓  (the trial repeats against the waiting run_status)
Phase 7 — Prove slow dev runs with headless Claude
```
```mermaid
graph TD
  own_environment_secret_filter["Add own Environment secret filter to runs (own-environment-secret-filter)"]
  assistant_external_access_off["Add External Access block to Assistant dbt runs (assistant-external-access-off)"]
  busy_reply_read_only_duckdb_checks["Add busy reply to read-only DuckDB checks (busy-reply-read-only-duckdb-checks)"]
  background_run_child_command["Add the hidden Background Run child command (background-run-child-command)"]
  mcp_background_runs_and_run_status["Change MCP run and preview to Background Runs (mcp-background-runs-and-run-status)"]
  run_status_waits_while_running["Make run_status wait while a run is running (run-status-waits-while-running)"]
  headless_slow_run_trial["Prove slow dev runs with headless Claude (headless-slow-run-trial)"]
  own_environment_secret_filter --> assistant_external_access_off
  own_environment_secret_filter --> background_run_child_command
  assistant_external_access_off --> background_run_child_command
  background_run_child_command --> mcp_background_runs_and_run_status
  mcp_background_runs_and_run_status --> run_status_waits_while_running
  run_status_waits_while_running --> headless_slow_run_trial
```

### Phase 1 — Add own Environment secret filter to runs

Technical ID: `own-environment-secret-filter` · Assistant dev-safety · cross-cutting · small blast radius

**Goal** — Make every Assistant run (MCP dev or Branch) see only its own Environment's secret values: a dev Assistant run cannot read a stage or prod Secret Reference value through dbt env_var() or os.environ, and a Branch Assistant run sees stage's values but not prod's. CLI and stage/prod Server runs are unchanged. MCP runs start using it when the Background Run child (added later in this horizon) calls run_project with assistant_run=True.

**Expected result** — An assistant_run keyword on run_project that applies own_environment_env from application/secrets.py, proven by unit tests showing a dev Assistant run cannot read stage/prod secret values from .env or the parent environment while CLI runs are unchanged

**Why** — Today project_env merges all of .env under os.environ, and _dagster_environ copies that whole merge into os.environ for the run. So dbt SQL in a dev run can read stage and prod passwords with env_var(). The filter applies only to Assistant runs, because the hazard is Assistant-written dbt SQL; CLI and Server runs keep today's environment. This is one small slice across layers: a pure filter rule in application plus the two places in run_command that apply it. The Background Run phase later reuses the same function for the child process's environment.

**Changes**
- Add a pure function to application/secrets.py, e.g. own_environment_env(settings, own_environment, env: Mapping[str, str]) -> dict[str, str]. It collects the variable names named by each Environment's Secret References (reuse secret_references(warehouse, sources, targets)) and returns env minus every name that some other Environment references and the own Environment does not. A Secret Reference is an adops.yaml pointer to an env-var/.env name that holds a secret. Non-secret variables (PATH, HOME, DAGSTER_HOME, dbt/dlt config) and names that are not per-Environment Secret References (alert_webhook_env, HEARTBEAT_URL, OTEL_*, DAGSTER_PG_PASSWORD) are kept unchanged. A name shared by two Environments stays, by rule.
- Decide the own Environment in run_command: stage when the run targets a Branch Environment (a Branch's schemas live in stage's Warehouse), otherwise the run's target Environment (dev for an Assistant run).
- Add a keyword-only assistant_run: bool = False to run_project (threaded through run_in_environment and _run_branch_locked; later phases reuse it). Only when assistant_run is true, apply the filter to the env Mapping passed to run_pipeline/_run_branch and to what _dagster_environ puts into os.environ, and make _scoped_environ also remove stripped names inherited from the parent os.environ for the run's duration, restoring them afterwards.
- Add unit tests that use an Environment fixture with distinct names (as mcp_harness.SETTINGS does: ADOPS_MCP_DEV_*/STAGE_*/PROD_*). Set distinct stage/prod values both in .env and in the parent os.environ. Assert that during a dev run neither os.environ nor the env Mapping holds them, that dev's own Secret References still resolve and the run passes, that a Branch run keeps the stage values and loses prod's, and that os.environ is restored after the run. Also assert a CLI run (assistant_run=False) sees exactly today's environment.
- Add one decisions.md line (h30) recording the rule (Assistant runs only) and its known limitation: a secret name shared by two Environments stays visible by design, and the demo's dev/stage/prod share one Postgres server and password (WAREHOUSE_PASSWORD, SHOP_PASSWORD), so the demo is not separated — user choice: document, not change the demo.
- Document in docs/playbooks/try-the-assistant.md (a short 'What the Assistant can reach' note) that dev Assistant runs see only their own Environment's secret names, that names shared across Environments stay visible, and that a real Project needs a separate database user and password per Environment for full separation.

**Files / areas**
- `src/adops/application/secrets.py`
- `src/adops/interface/run_command.py`
- `tests/unit/application/test_secrets.py`
- `tests/unit/interface/test_run_command.py`
- `docs/roadmaps/agentic-dataops/decisions.md`
- `docs/playbooks/try-the-assistant.md`

**How to verify**
- **Assistant runs cannot see another Environment's secret values** — `uv run pytest tests/unit/application/test_secrets.py tests/unit/interface/test_run_command.py -q` passes
- **The filter removes only names owned by other Environments** — Unit tests in tests/unit/application/test_secrets.py call own_environment_env directly with a plain dict and assert, separately: an own-only name is kept, an other-only name is dropped, a name shared by two Environments is kept, and PATH/HOME/OTEL_EXPORTER_OTLP_ENDPOINT/HEARTBEAT_URL are kept
- **Parent environment restored; CLI and Server runs see today's environment** — A test snapshots dict(os.environ) before an assistant_run=True run and asserts equality after it, both for a passing run and for a run whose step raises
- **Filter rule lives in application with no environment or framework access** — `grep -nE 'os\.environ|import os|^from (dagster|dlt|typer|duckdb)|^import (dagster|dlt|typer|duckdb)|datetime\.now|time\.time' src/adops/application/secrets.py` returns no new matches
- **Playbook explains what an Assistant run can reach** — `grep -n -i 'reach' docs/playbooks/try-the-assistant.md` finds the new section

**Done when** — An assistant_run keyword on run_project that applies own_environment_env from application/secrets.py, proven by unit tests showing a dev Assistant run cannot read stage/prod secret values from .env or the parent environment while CLI runs are unchanged, and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**
- g6: own_environment_env works over plain Mappings and settings objects; os.environ is read and changed only in interface/run_command.py; no framework import in application
- g2: every branch of the filter (own name kept, other-only name dropped, shared name kept, Branch -> stage) and the scoped restore are covered by unit tests; no pragma: no cover
- g1: ruff clean
- g8: the decisions.md line and playbook note names variables only, no values or hostnames
- g7: the playbook note states rules only, no trial evidence

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| cross-environment-secret-isolation | During an Assistant run, no stage or prod Secret Reference value can be reached through os.environ or the env Mapping passed to the run, whether it came from .env or from the parent process environment. A dev run keeps only dev's values. A Branch run keeps stage's values and loses prod's. Score 10 when every source (.env, parent os.environ) and both run kinds (dev, Branch) are proven by tests with distinct per-Environment names; 8 for a complete, competent implementation; below 7 if any path still leaks. | `uv run pytest tests/unit/application/test_secrets.py tests/unit/interface/test_run_command.py -q` passes<br>A test sets distinct stage and prod values both in the trial .env and in the parent os.environ (monkeypatch), starts a dev run with assistant_run=True, and asserts that neither value appears in os.environ or in the env Mapping that run_pipeline receives<br>A test runs a Branch run with assistant_run=True and asserts the stage value is present while the prod value is absent<br>A test asserts that dev's own Secret References still resolve and the dev run reports passed while the filter is active | The filter is applied to the env Mapping given to run_pipeline, but _dagster_environ still copies the unfiltered merge into os.environ, so dbt env_var('ADOPS_MCP_PROD_PASSWORD') still resolves<br>Values from .env are stripped, but the same name exported in the parent shell is inherited unchanged because _scoped_environ only adds names and never removes them<br>A Branch run is treated as dev, so it loses stage's warehouse password and fails to connect | 8 |
| shared-and-non-secret-names-kept | own_environment_env removes exactly the names that another Environment's Secret References name and the own Environment does not. A name shared by two Environments, non-secret variables (PATH, HOME, DAGSTER_HOME) and names that are not per-Environment Secret References (alert webhook env, HEARTBEAT_URL, OTEL_*, DAGSTER_PG_PASSWORD) pass through unchanged. 10 = each kept and dropped class has its own assertion; 8 = complete; below 7 = the filter over-strips or under-strips. | Unit tests in tests/unit/application/test_secrets.py call own_environment_env directly with a plain dict and assert, separately: an own-only name is kept, an other-only name is dropped, a name shared by two Environments is kept, and PATH/HOME/OTEL_EXPORTER_OTLP_ENDPOINT/HEARTBEAT_URL are kept<br>The function returns a new dict; a test asserts the input Mapping is unchanged after the call | The filter keeps only names starting with the own Environment's prefix, so PATH, HOME and DAGSTER_HOME vanish and dbt cannot start<br>A name used by both dev and stage is dropped, so the demo's dev run (shared WAREHOUSE_PASSWORD) can no longer connect<br>alert_webhook_env is gathered by secret_references and stripped, so freshness alerts stop working in Assistant runs | 8 |
| environ-restored-and-cli-unchanged | Names removed for an Assistant run come back in os.environ after the run ends, including when the run raises. With assistant_run=False (the default), the env Mapping and os.environ during the run are identical to what they were before this phase. 10 = restoration proven for success and failure paths and CLI equality asserted on the full Mapping; 8 = complete; below 7 if any stripped name is lost after the run or a CLI run changes. | A test snapshots dict(os.environ) before an assistant_run=True run and asserts equality after it, both for a passing run and for a run whose step raises<br>A test with assistant_run=False asserts the env Mapping given to run_pipeline still contains the stage and prod values (today's behaviour)<br>`grep -n 'assistant_run' src/adops/interface/run_command.py` shows the keyword is keyword-only with default False on run_project | Stripped names are deleted with os.environ.pop and never put back, so a later CLI command in the same process loses its prod password<br>Restoration happens only on the success path; a failed dbt step leaves os.environ missing stage values<br>assistant_run defaults to True or the filter is applied unconditionally, silently changing CLI and Server runs | 8 |
| filter-rule-layer-purity | own_environment_env in src/adops/application/secrets.py works only on its arguments (settings, Environment name, a Mapping). It never reads os.environ, the clock, or imports dagster, dlt, typer or duckdb; os.environ is read and changed only in src/adops/interface/run_command.py. 10 = pure function with typed Mapping input; 8 = complete; below 7 if application touches process state. | `grep -nE 'os\.environ\|import os\|^from (dagster\|dlt\|typer\|duckdb)\|^import (dagster\|dlt\|typer\|duckdb)\|datetime\.now\|time\.time' src/adops/application/secrets.py` returns no new matches<br>`grep -n 'own_environment_env' src/adops/interface/run_command.py` shows the function is called from interface with os.environ or the merged env passed in as an argument | own_environment_env defaults its env argument to os.environ, so application code reads process state<br>The filter is written inside run_command.py as a private helper, so the Background Run phase cannot reuse it from application | 8 |
| assistant-reach-note | docs/playbooks/try-the-assistant.md tells a user that dev Assistant runs see only their own Environment's secret names, that names shared across Environments stay visible, and that full separation needs a separate database user and password per Environment. 10 = all three facts plus a concrete example of the shared-name limitation; 8 = all three facts; below 7 if the shared-name limitation is missing. | `grep -n -i 'reach' docs/playbooks/try-the-assistant.md` finds the new section<br>The section states the shared-name limitation and the per-Environment database user/password advice in plain words<br>`uv run python scripts/identifier_guard.py` passes (no values, hostnames or IPs in the note) | The note says 'dev runs cannot see stage or prod secrets' with no mention that shared names stay visible, overstating the protection for the demo, which shares one Postgres password<br>The note quotes an example .env line with a real-looking password value | 7 |

Healer hint: If a stage/prod value still appears during a dev run, the leak is almost always the parent os.environ inherited through _scoped_environ/_dagster_environ; make the scoped context remove the stripped names on entry and restore them in a finally block.

</details>

### Phase 2 — Add External Access block to Assistant dbt runs

Technical ID: `assistant-external-access-off` · Assistant dev-safety · cross-cutting · small blast radius

**Goal** — dbt-duckdb runs started for the Assistant open DuckDB with External Access off, so model SQL cannot ATTACH another DuckDB file or read local files. A test also proves that a dbt/profiles.yml planted in the Project is never read.

**Expected result** — DuckDB profiles rendered with External Access off for Assistant runs, proven by real-dbt tests: ATTACH fails as a clean Step error, a planted profiles.yml is ignored, and CLI defaults are unchanged

**Why** — External Access is DuckDB's enable_external_access setting. With it on, Assistant-written SQL in dev could ATTACH a stage or prod .duckdb file. The previous phase adds an explicit assistant_run keyword; this phase carries it down to the dbt profile. CLI and Server runs stay unchanged. This is one small slice across layers: keyword threading in run_command and a profile setting in dbt_transform. The profiles.yml proof sits here because it is the same dbt-reach question, tested in the same module.

**Changes**
- Reuse the assistant_run keyword added to run_project by the own-Environment secret filter phase; thread it from run_in_environment and _run_branch_locked into build_transform, then into DbtTransform.__init__ and render_duckdb_profile. Do not infer it from lock_timeout == 0.
- When assistant_run is true and the Warehouse is DuckDB, have render_duckdb_profile add config_options: {enable_external_access: false}. config_options is passed to duckdb.connect at open, before any user SQL, and the setting cannot be turned back on while the database is open. Postgres profiles are unchanged.
- Add a real-file unit test proving duckdb.connect(<temp file>, config={'enable_external_access': False}) still opens and writes the main file.
- Add a real-dbtRunner DuckDB test with an Assistant run whose model does ATTACH of another .duckdb file. Assert it fails as TransformFailedError 'dbt failed (models: <name>)' (an already-sanitized Step error), and that the plain starter dbt project still builds under External Access off.
- Add a real-dbtRunner DuckDB test that plants dbt/profiles.yml and sets DBT_PROFILES_DIR, both pointing at a second .duckdb file. Assert models land only in the rendered profile's file (DbtTransform always passes --profiles-dir <temp> --profile adops --target warehouse).
- Add tests that the CLI default (assistant_run=False) renders no config_options, so CLI and Server behaviour is unchanged.
- Mark blockers.md h9 'Can dbt/ contain a profiles.yml…' resolved, pointing at the new test.

**Files / areas**
- `src/adops/infrastructure/dbt_transform.py`
- `src/adops/interface/run_command.py`
- `tests/unit/infrastructure/test_dbt_transform.py`
- `tests/unit/interface/test_run_command.py`
- `docs/roadmaps/agentic-dataops/blockers.md`

**How to verify**
- **ATTACH of another DuckDB file fails in an Assistant dbt run** — `uv run pytest tests/unit/infrastructure/test_dbt_transform.py -q` passes
- **Normal Assistant dbt work still builds with External Access off** — A test calls duckdb.connect(<temp file>, config={'enable_external_access': False}), creates and reads a table, and asserts the file persists the row after reopening
- **A planted dbt/profiles.yml or DBT_PROFILES_DIR is never used** — A real-dbtRunner test plants dbt/profiles.yml and monkeypatches DBT_PROFILES_DIR to a directory whose profile points at a second temp .duckdb file, runs a build, and asserts the model table exists in the rendered Warehouse file
- **Only Assistant DuckDB profiles change; CLI and Postgres stay as today** — Tests assert the rendered profile dict for (DuckDB, assistant_run=True) contains config_options {'enable_external_access': False}, for (DuckDB, False) has no config_options key, and for (Postgres, True) has no config_options key

**Done when** — DuckDB profiles rendered with External Access off for Assistant runs, proven by real-dbt tests: ATTACH fails as a clean Step error, a planted profiles.yml is ignored, and CLI defaults are unchanged, and every check under *How to verify* passes its bar.

**Depends on** — Add own Environment secret filter to runs

**Guards**
- g2: the new keyword branches (DuckDB + Assistant, DuckDB + CLI, Postgres + Assistant) are covered by unit tests; real-dbt tests run in-process; no pragma: no cover
- g4: e2e unchanged; CLI/Server defaults stay External Access on, so e2e timing is unaffected
- g1: ruff clean
- g8: blockers.md edit names files and tests only

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| attach-blocked-as-clean-step-error | A real dbt-duckdb Assistant run whose model does ATTACH of a second .duckdb file fails as TransformFailedError with the sanitized text 'dbt failed (models: <name>)', and the second file gains no tables. 10 = real dbtRunner test, sanitized message asserted, second file checked unchanged; 8 = real test with message asserted; below 7 if only the rendered YAML is checked. | `uv run pytest tests/unit/infrastructure/test_dbt_transform.py -q` passes<br>A test runs DbtTransform with assistant_run=True against a temp DuckDB Warehouse and a model containing ATTACH '<second temp file>'; it asserts TransformFailedError whose message equals 'dbt failed (models: <model name>)'<br>The same test asserts the error text contains no temp path of the second file and no raw DuckDB exception text | The setting is put under dbt-duckdb 'settings' (applied after connect via SET) instead of 'config_options', so ATTACH still succeeds in the first model<br>The test only asserts that the rendered profiles.yml contains enable_external_access: false, never running dbt, so a wrong key name passes<br>ATTACH fails but the raw DuckDB 'Permission Error ... /tmp/...stage.duckdb' text reaches the Step error | 8 |
| legit-dbt-still-works | Turning External Access off does not break ordinary Assistant work: duckdb.connect on a real temp file with enable_external_access False opens and writes, and the plain starter dbt project builds under an Assistant run. 10 = both proven with real files plus seeds if the starter has them; 8 = both proven; below 7 if no real build is run. | A test calls duckdb.connect(<temp file>, config={'enable_external_access': False}), creates and reads a table, and asserts the file persists the row after reopening<br>A real-dbtRunner test builds the plain starter dbt project (from src/adops/templates/plain) with assistant_run=True and asserts every model succeeds | The starter project uses a seed loaded via COPY/read_csv that External Access blocks, and the test only builds a hand-written single model so the break goes unseen<br>The main Warehouse file itself cannot be opened because external access off was applied before the path was set | 8 |
| planted-profiles-ignored | When the Project contains dbt/profiles.yml and DBT_PROFILES_DIR is set, both pointing at a second .duckdb file, DbtTransform still writes models only to the rendered profile's Warehouse file. 10 = both plants tested together and separately, second file asserted to not exist or be empty; 8 = combined plant tested with both files checked; below 7 if only argv is inspected. | A real-dbtRunner test plants dbt/profiles.yml and monkeypatches DBT_PROFILES_DIR to a directory whose profile points at a second temp .duckdb file, runs a build, and asserts the model table exists in the rendered Warehouse file<br>The same test asserts the second .duckdb file was not created, or has no model table | The test asserts that '--profiles-dir' appears in the dbt argv but never checks where the model landed<br>The planted profile uses a different profile name than 'adops', so it would be ignored anyway and the test proves nothing | 8 |
| flag-scoped-to-assistant-duckdb | render_duckdb_profile adds config_options only when assistant_run is true and the Warehouse is DuckDB. CLI/Server defaults (assistant_run=False) render byte-identical profiles to before this phase, and Postgres profiles are unchanged for both values. The flag is passed explicitly, never inferred. 10 = all three combinations asserted on the rendered profile; 8 = complete; below 7 if CLI renders change. | Tests assert the rendered profile dict for (DuckDB, assistant_run=True) contains config_options {'enable_external_access': False}, for (DuckDB, False) has no config_options key, and for (Postgres, True) has no config_options key<br>`grep -n 'lock_timeout' src/adops/infrastructure/dbt_transform.py` shows no use of lock_timeout to decide External Access<br>`uv run pytest tests/e2e -m e2e` is unaffected (verifier runs the e2e guard) | assistant_run is derived from lock_timeout == 0, so a CLI run with --lock-timeout 0 silently loses External Access<br>config_options: {enable_external_access: true} is always written for CLI runs, changing the profile text and any user who relies on its exact shape | 8 |

Healer hint: If ATTACH still succeeds, the option was most likely written under dbt-duckdb 'settings' instead of 'config_options' (or the flag never reached render_duckdb_profile); move it to config_options and add a real-dbtRunner assertion rather than a YAML one.

</details>

### Phase 3 — Add busy reply to read-only DuckDB checks

Technical ID: `busy-reply-read-only-duckdb-checks` · Warehouse Lock · cross-cutting · medium blast radius

**Goal** — MCP test_connection on a DuckDB Warehouse, and CLI accept-schema on a non-dev DuckDB Environment, try the Warehouse Lock once. While another holder has the file, they reply 'warehouse busy, try again later' instead of 'Warehouse is unreachable' or DuckDB's 'Could not set lock on file'.

**Expected result** — MCP test_connection and CLI non-dev accept-schema reply 'warehouse busy, try again later' while a DuckDB Warehouse file is held, proven by unit tests with a real held lock and a real held DuckDB file

**Why** — Today a busy DuckDB file shows as a misleading 'Warehouse is unreachable', because the read-only open fails on the file lock and the probe can only return True or False. The Warehouse Lock is the per-Warehouse flock on <duckdb file>.lock. Taking it once in the interface, and mapping DuckDB's own lock error to the same busy outcome, also catches outside holders such as the duckdb CLI or DBeaver. This is one small slice across layers that no other phase consumes.

**Changes**
- Add a WAREHOUSE_BUSY = 'warehouse busy, try again later' message next to WAREHOUSE_UNREACHABLE in application/connection_check.py, and a busy outcome the check returns when the probe signals busy (for example the probe raising WarehouseLocked, which connection_check maps to ok=false with WAREHOUSE_BUSY).
- In DriverConnectionProbe.duckdb, map DuckDB's 'Could not set lock on file' error to that busy signal instead of False. In the read-only path of schema_snapshot_store, map it to the same busy error instead of WarehouseUnreachable. Other errors keep today's mapping.
- In mcp_server.environment_connection_check, for a DuckDB Warehouse, wrap the probe in build_warehouse_lock(..., timeout=0) only when <file>.lock already exists, so the check never creates a .lock file. A missing .lock means no adops holder; outside holders are caught by the DuckDB error mapping. Hold the lock only around open and close. Map WarehouseLocked to the busy reply. Update the test_connection tool docstring (the text the Assistant sees) to say it tries the Warehouse Lock once.
- In accept_schema_command.accept_project_schema, wrap only the non-dev DuckDB branch in build_warehouse_lock(..., timeout=0), with the same 'existing .lock only' rule. Print 'warehouse busy, try again later' for WarehouseLocked or the busy error, not WarehouseLocked's 'gave up after 0 minutes'. Leave dev accept-schema lock-free (h10 still binds).
- Add tests: a held adops lock gives the busy reply from MCP test_connection and from CLI accept-schema --env stage; a DuckDB file held by another read-write connection gives the busy reply, and no reply contains 'Could not set lock on file'; a free file behaves as before; probing a file with no .lock creates no side file. Update existing tests that asserted 'unreachable' for a held file.
- Add a supersession line in decisions.md for h11 'test-connection … read-only DuckDB, no lock', with the new rule and the 'never create a .lock' detail.

**Files / areas**
- `src/adops/application/connection_check.py`
- `src/adops/infrastructure/connection_probe.py`
- `src/adops/infrastructure/schema_snapshot_store.py`
- `src/adops/interface/mcp_server.py`
- `src/adops/interface/accept_schema_command.py`
- `tests/unit/infrastructure/test_connection_probe.py`
- `tests/unit/interface/test_mcp_server.py`
- `tests/unit/interface/test_accept_schema_command.py`
- `docs/roadmaps/agentic-dataops/decisions.md`

**How to verify**
- **Busy reply for both adops and outside holders** — `uv run pytest tests/unit/interface/test_mcp_server.py tests/unit/interface/test_accept_schema_command.py tests/unit/infrastructure/test_connection_probe.py -q` passes
- **Read-only checks never create a .lock file** — A test lists the temp directory before and after MCP test_connection on a free DuckDB file with no .lock and asserts the listing is identical
- **Free files and non-lock errors keep today's behaviour** — A test asserts test_connection on a free DuckDB file returns ok true
- **Busy outcome defined in application, IO kept outside** — `grep -nE 'duckdb|fcntl|os\.environ|import os|typer|dagster|build_warehouse_lock' src/adops/application/connection_check.py` returns nothing

**Done when** — MCP test_connection and CLI non-dev accept-schema reply 'warehouse busy, try again later' while a DuckDB Warehouse file is held, proven by unit tests with a real held lock and a real held DuckDB file, and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**
- g6: connection_check stays pure (message constant and mapping only); lock and DuckDB calls stay in infrastructure/interface
- g2: busy, free, outside-holder and no-.lock branches are each covered with real temp DuckDB files; no pragma: no cover
- g4: e2e unchanged; the lock is held only for a single open/close
- g1: ruff clean
- g8: decisions.md line names no paths outside the repo, hosts or values

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| busy-reply-both-holder-kinds | MCP test_connection on a DuckDB Warehouse and CLI accept-schema --env stage on DuckDB reply exactly 'warehouse busy, try again later' when the adops Warehouse Lock is held and when another process holds the DuckDB file read-write. 10 = four combinations (two entry points x two holder kinds) tested with real held locks/files; 8 = complete; below 7 if any combination still says unreachable. | `uv run pytest tests/unit/interface/test_mcp_server.py tests/unit/interface/test_accept_schema_command.py tests/unit/infrastructure/test_connection_probe.py -q` passes<br>A test holds build_warehouse_lock on a temp DuckDB file and asserts the MCP test_connection reply contains 'warehouse busy, try again later' and ok is false<br>A test holds the DuckDB file open read-write in a separate process (subprocess or multiprocessing) and asserts the same busy reply from both MCP test_connection and accept-schema --env stage<br>Every busy-reply test asserts the output does not contain 'Could not set lock on file', 'unreachable' or 'gave up after 0 minutes' | The adops lock is wrapped correctly but DuckDB's own 'Could not set lock on file' still maps to False, so a DBeaver holder shows 'Warehouse is unreachable'<br>accept-schema prints WarehouseLocked's own text 'gave up after 0 minutes' instead of the busy reply<br>The outside-holder test opens the second connection in the same process, where DuckDB shares the instance, so no lock conflict ever occurs and the test passes vacuously | 8 |
| no-lock-file-created | Probing a DuckDB Warehouse whose <file>.lock does not exist leaves no new file beside it, and the lock, when taken, is held only around open and close. 10 = side-file absence asserted for both entry points plus lock released after the probe; 8 = both entry points; below 7 if a .lock appears. | A test lists the temp directory before and after MCP test_connection on a free DuckDB file with no .lock and asserts the listing is identical<br>The same assertion is made for accept-schema --env stage<br>A test takes build_warehouse_lock(..., timeout=0) immediately after a probe returns and asserts it succeeds (the probe released it) | build_warehouse_lock is always called, so every test_connection leaves an empty warehouse.duckdb.lock next to a user's file<br>The lock is held for the whole accept-schema command including snapshot writing, blocking a concurrent run longer than needed | 8 |
| free-and-other-errors-unchanged | A free DuckDB file still connects and accept-schema still writes its snapshot; a missing file or a corrupt file still reports unreachable; dev accept-schema takes no lock. Only the lock-collision error maps to busy. 10 = each case has a test; 8 = free and one other error tested; below 7 if a generic exception now maps to busy. | A test asserts test_connection on a free DuckDB file returns ok true<br>A test asserts a non-lock DuckDB error (e.g. a non-database file) still returns the existing WAREHOUSE_UNREACHABLE text, not busy<br>A test asserts accept-schema --env dev never calls build_warehouse_lock (monkeypatched seam not invoked) | Every duckdb.IOException is mapped to busy, so a missing Warehouse file tells the user to 'try again later' forever<br>The lock wrap is applied to the dev branch too, breaking the h10 lock-free dev accept-schema rule | 7 |
| busy-rule-layer-placement | application/connection_check.py holds only the WAREHOUSE_BUSY constant and the mapping from a busy signal to ok=false; it imports no duckdb, fcntl, os or framework. Lock and DuckDB calls sit in infrastructure and interface. 10 = clean split with a typed busy signal; 8 = complete; below 7 if application calls the lock or DuckDB. | `grep -nE 'duckdb\|fcntl\|os\.environ\|import os\|typer\|dagster\|build_warehouse_lock' src/adops/application/connection_check.py` returns nothing<br>`grep -n 'WAREHOUSE_BUSY' src/adops/application/connection_check.py` shows the constant equals 'warehouse busy, try again later'<br>The test_connection tool docstring in src/adops/interface/mcp_server.py states that it tries the Warehouse Lock once | connection_check catches duckdb.IOException directly and string-matches it, pulling the DuckDB driver into application<br>The busy string is duplicated as a literal in mcp_server.py and accept_schema_command.py instead of using the shared constant, and one copy drifts | 8 |

Healer hint: If the outside-holder test passes but users still see 'unreachable', the DuckDB 'Could not set lock on file' mapping was added to only one of the two read-only paths (connection_probe vs schema_snapshot_store); map it in both and hold the file from a separate process in the test.

</details>

### Phase 4 — Add the hidden Background Run child command

Technical ID: `background-run-child-command` · Background Run · cross-cutting · medium blast radius

**Goal** — A hidden `adops` CLI command runs one guarded Assistant run or Preview in its own process, holds a liveness lock for its lifetime, and writes the final secret-free reply to .adops/runs/<run_id>.json.

**Expected result** — A hidden `adops assistant-run` command that runs one Assistant run and leaves a secret-free status file at .adops/runs/<run_id>.json while holding a liveness flock, proven by in-process CLI tests

**Why** — MCP run and preview must stop blocking the tool call. They cannot use a thread, because run_project swaps os.environ, so the run has to live in a separate process. This phase builds that process's side: the run id rule, the status file, the liveness lock and the hidden command. MCP can then spawn it in the next phase. Coverage of code that only runs in a child is not measured, so the command is designed to be called in-process by tests. It is one small slice across layers (a run id rule in domain, the status/liveness file adapter in infrastructure, and the hidden command in interface), none of which another phase consumes except through the command.

**Changes**
- Add a strict run id rule to domain/run_log.py (RUN_ID pattern '^[0-9a-f]{32}$', uuid4 hex, and is_run_id). The id is minted at spawn time and is separate from the Run Log name, which is only known when the run ends. Path-like or unknown-shaped ids are refused.
- Add infrastructure/background_runs.py. It writes the status file .adops/runs/<run_id>.json atomically (temp file plus os.replace) and reads it back, refusing symlinked .adops parts the way _run_log_directory does. It provides a hold_alive(run_id) context manager that flocks .adops/runs/<run_id>.alive (LOCK_EX|LOCK_NB) for the child's lifetime, and an is_alive(run_id) probe that tries the same flock non-blocking. If the probe gets the lock, the child is dead. The flock pattern is copied from warehouse_lock._file_lock: a crashed holder's lock clears when its process exits.
- Add a hidden Typer command (hidden=True, kept out of user docs), e.g. `adops assistant-run --run-id <id> --pipeline <name> [--branch <name>] [--preview]`. It validates the run id, holds hold_alive, rebuilds RunArguments, and calls run_project(..., lock_timeout=0, assistant_run=True). The child takes the Warehouse and dbt Locks itself with a single try (h9/h24 still bind). It applies _refuse_written, builds the reply with the existing run_reply/preview_reply (already JSON-safe TypedDicts), and writes {run_id, state: succeeded|failed, kind: run|preview, environment, run_log, result} to the status file.
- After the final status is written, delete the run's .alive file, and keep only the newest 20 finished status files under .adops/runs/ (the same limit as KEPT_RUN_LOGS for Run Logs), ordered by modification time; never delete a status file whose state is running or whose .alive lock is held (user choice at the preview, so the folder does not grow without limit).
- Map errors in the child with the existing _sanitized_errors from mcp_server.py, so a busy lock or a failure stores the same text the synchronous tools gave ('The dev Warehouse is busy with another run; try again later.'). Run every stored reply through assert_no_secret.
- Let _run_and_log/_write_run_log return the written Run Log name (or None if it was pruned or never written) so the status file can record it. Keep today's swallow-all behaviour for write failures.
- Cover the command in-process with CliRunner and the existing build_* seams: success, Preview, failed step, busy WarehouseLocked, unexpected error reduced to its type name, and a bad run id. Add one real-process test of hold_alive/is_alive (a child process holds the lock, then exits), which adds no coverage need.

**Files / areas**
- `src/adops/domain/run_log.py`
- `src/adops/infrastructure/background_runs.py`
- `src/adops/interface/cli.py`
- `src/adops/interface/mcp_server.py`
- `tests/unit/domain/test_run_log.py`
- `tests/unit/infrastructure/test_background_runs.py`
- `tests/unit/interface/test_cli.py`
- `src/adops/interface/run_command.py`
- `tests/unit/interface/test_run_command.py`

**How to verify**
- **Strict run id rule refuses path-like ids** — `uv run pytest tests/unit/domain/test_run_log.py -q` passes, with tests asserting is_run_id is false for '../x', '/tmp/x', 'a'*31, 'A'*32, 'a'*33 and a uuid with dashes, and true for uuid.uuid4().hex
- **Status file is atomic and secret-free** — `uv run pytest tests/unit/infrastructure/test_background_runs.py tests/unit/interface/test_cli.py -q` passes
- **Liveness flock held for the child's life and cleared on exit** — A test starts a real child process that enters hold_alive(run_id), asserts is_alive(run_id) is true from the parent, lets or makes the child exit, and asserts is_alive(run_id) becomes false
- **Child runs with Assistant guards and the synchronous reply shape** — CliRunner tests cover success, Preview (sample rows present), a failed step, WarehouseLocked and an unexpected error, asserting result equals what run_reply/preview_reply/_sanitized_errors produce for the same inputs

**Done when** — A hidden `adops assistant-run` command that runs one Assistant run and leaves a secret-free status file at .adops/runs/<run_id>.json while holding a liveness flock, proven by in-process CLI tests, and every check under *How to verify* passes its bar.

**Depends on** — Add own Environment secret filter to runs, Add External Access block to Assistant dbt runs

**Guards**
- g6: the run id rule in domain/run_log.py is a pure regex with no clock or framework; file and flock IO stay in infrastructure/background_runs.py
- g2: the child entry is covered in-process via CliRunner; liveness and atomic writes are covered with real temp files; no pragma: no cover; _write_run_log's returned-name and write-failure (None) branches are tested in test_run_command.py
- g1: ruff clean
- g4: e2e unchanged; the hidden command is not used by the Server or by CLI `adops run`

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| run-id-rule-refuses-paths | is_run_id accepts only 32 lowercase hex characters, and the hidden command and status-file reader refuse anything else before touching the filesystem. 10 = rule tested with traversal, absolute, uppercase, short and long ids and no file created for any refusal; 8 = complete; below 7 if a path-like id reaches a file path. | `uv run pytest tests/unit/domain/test_run_log.py -q` passes, with tests asserting is_run_id is false for '../x', '/tmp/x', 'a'*31, 'A'*32, 'a'*33 and a uuid with dashes, and true for uuid.uuid4().hex<br>A CliRunner test invokes `adops assistant-run --run-id ../../etc --pipeline shop_sync` and asserts a non-zero exit, that no file is created anywhere under the temp Project, and that run_project is not called<br>`grep -nE 'datetime\|time\.\|import os\|typer\|dagster' src/adops/domain/run_log.py` shows no new clock or framework use for the rule | The id is validated with a pattern lacking ^ and $ anchors, so 'abc...123/../../x' passes<br>The command validates the id after creating the .alive lock file, so a bad id still writes a file outside .adops/runs/ | 9 |
| status-file-secret-free-and-atomic | The child writes .adops/runs/<run_id>.json via temp file plus os.replace, with {run_id, state, kind, environment, run_log, result}; every stored reply passes assert_no_secret; unexpected errors are reduced to their type name; symlinked .adops parts are refused. 10 = all properties tested including a failure whose exception carries a secret; 8 = complete; below 7 if a secret can reach the file. | `uv run pytest tests/unit/infrastructure/test_background_runs.py tests/unit/interface/test_cli.py -q` passes<br>A CliRunner test makes a step raise an exception whose message contains a Secret Reference value and asserts the status file text does not contain that value and stores only the exception type name<br>A test asserts assert_no_secret is applied to the stored reply (e.g. via the mcp harness helper on the file contents) for success, Preview and failure<br>A test replaces .adops with a symlink and asserts the write is refused<br>A test asserts no '*.tmp' or partial file remains in .adops/runs/ after a write | The status file stores str(exc) for unexpected errors, so a psycopg error with the DSN including the password lands on disk<br>The file is written with open(path,'w') directly, so a concurrent run_status reader can see truncated JSON<br>run_log is recorded as the Run Log path including the user's home directory | 9 |
| liveness-lock-lifecycle | hold_alive flocks .adops/runs/<run_id>.alive for the child's lifetime; is_alive reports true while held and false once the holder exits, including a crash; after the final status is written the .alive file is deleted. 10 = real second-process test including a killed holder; 8 = real-process hold-then-exit test; below 7 if only in-process mocks prove it. | A test starts a real child process that enters hold_alive(run_id), asserts is_alive(run_id) is true from the parent, lets or makes the child exit, and asserts is_alive(run_id) becomes false<br>A CliRunner test asserts .adops/runs/<run_id>.alive does not exist after a successful run and after a failed run<br>A test asserts is_alive does not leave the probe holding the lock (a second hold_alive succeeds right after the probe) | is_alive checks only that the .alive file exists, so a crashed child that never deleted it is reported alive forever<br>is_alive acquires the flock to probe and never releases it, so it then reports every later run as dead<br>Liveness is tested only within one process, where flock on the same file descriptor owner always succeeds | 8 |
| child-reuses-guards-and-replies | The hidden command calls run_project with lock_timeout=0 and assistant_run=True, applies _refuse_written, and stores the same run_reply/preview_reply content and sanitized error text ('The dev Warehouse is busy with another run; try again later.') the synchronous MCP tools returned. The command is hidden from help. 10 = every outcome asserted against the old synchronous reply; 8 = complete; below 7 if any outcome differs. | CliRunner tests cover success, Preview (sample rows present), a failed step, WarehouseLocked and an unexpected error, asserting result equals what run_reply/preview_reply/_sanitized_errors produce for the same inputs<br>A test captures the run_project call and asserts lock_timeout=0 and assistant_run=True<br>`uv run adops --help` output does not list assistant-run<br>A test writes 21 finished status files plus one running status file and asserts the 20 newest finished files and the running file remain<br>A test asserts _write_run_log returns the written Run Log name, and None when the write fails | The child calls run_project with the default lock_timeout, so a busy Warehouse makes the background run wait minutes instead of failing fast<br>The Preview sample is dropped from the stored result because it is serialized with json.dumps default=str and rows become strings<br>Pruning deletes the status file of a run that is still running because it sorts by name instead of mtime | 8 |

Healer hint: If liveness tests are flaky or always report dead, is_alive is probably acquiring the flock without releasing it (or probing in the same process); probe with LOCK_EX|LOCK_NB on a fresh fd, unlock immediately, and test with a real second process.

</details>

### Phase 5 — Change MCP run and preview to Background Runs

Technical ID: `mcp-background-runs-and-run-status` · Background Run · interface · medium blast radius

**Goal** — MCP run and preview run every existing guard in-process, then spawn the hidden child and return a run id within about 1 s. A new run_status tool reports running, succeeded or failed, with the same secret-free result the synchronous tools used to return. The adops-test-in-dev and adops-share Skills tell the Assistant to poll run_status, so a 'running' reply is never read as passed.

**Expected result** — MCP run/preview return a run id and a registered run_status tool reports running/succeeded/failed with the unchanged secret-free result, which the updated Skills poll — proven by rewritten test_mcp_server.py and test_assistant_skills.py tests

**Why** — Long dev and Branch runs now outlast the client's tool-call timeout and fail silently. Returning a run id at once and polling run_status removes the dependence on any client timeout. Refusals still reply at once because the guards stay in the MCP process. Only the run itself moves out. The Skills change ships in the same phase because the Assistant would otherwise read 'running' as 'passed' between the two.

**Changes**
- Split _guarded_run. In the MCP process, keep plain_pipeline_name plus guarded_run_arguments (dev/Branch allow-list, shared-database refusal), and take no lock. Then mint a run id (uuid4 hex), write an initial {state: running, started_at, environment, kind} status file, and launch the child.
- Add a build_run_launcher factory on mcp_server and add it to MCP_SEAMS. The default spawns [sys.executable, '-c', 'from adops.interface.cli import main; main()', 'assistant-run', ...] with subprocess.Popen(stdin=DEVNULL, stdout=DEVNULL, stderr=DEVNULL, start_new_session=True, cwd=project, env=own_environment_env(settings, own, os.environ)). own is stage for a Branch run and dev otherwise. stdin must never be the MCP protocol stream. Cover the default launcher with a test that captures the Popen kwargs.
- Change run and preview replies to {run_id, state: 'running'} plus a short note telling the Assistant to call run_status. Refusals (stage/prod, shared database, bad name) still return at once and start no process.
- Add a run_status(run_id) tool. It refuses ids that fail the domain run id rule and ids with no status file. It refuses records whose Environment is not dev or a Branch. It returns the stored result for succeeded/failed. While the state is running, it reports failed ('the run stopped without a result') when is_alive says the child is dead and a start grace period, measured through an injected clock seam, has passed. It reads only the status file and the Run Log name recorded there. Every reply passes assert_no_secret.
- Add 'run_status' to TOOLS in test_mcp_server.py. Rewrite the existing run/preview tests (about lines 275-534 and 760-880) as run then run_status, using a fake launcher that calls the child command in-process, so the final RunReply/PreviewRunReply content (Preview sample included) is asserted unchanged.
- Add the decisions.md supersession line for h9 'MCP tools are synchronous functions' (run/preview only; every other tool stays synchronous). Mark blockers.md h9 'tool-call timeout' resolved.
- Skills: In adops-test-in-dev step 2, change the instruction to: call mcp__adops__run or mcp__adops__preview once, keep the returned run id, then call mcp__adops__run_status with it until the state is succeeded or failed, then read the same result fields as before. Keep the 'call once, never re-run' rule.
- Skills: Replace the 'When a run takes a long time' section (which says to poll read_logs after a stalled call) with polling run_status. Explain that a 'warehouse busy, try again later' result means another run holds the Warehouse.
- Skills: Make the same change where adops-share names mcp__adops__run.
- Skills: Apply each edit byte-identically to the demo and plain templates.
- Skills: Add 'run_status' to REQUIRED_TOOLS for adops-test-in-dev and adops-share in test_assistant_skills.py. Do not add a second tool list; tool names still come from build_server (h15). Avoid stage/prod in command form.

**Files / areas**
- `src/adops/interface/mcp_server.py`
- `tests/unit/interface/test_mcp_server.py`
- `tests/unit/interface/mcp_harness.py`
- `docs/roadmaps/agentic-dataops/decisions.md`
- `docs/roadmaps/agentic-dataops/blockers.md`
- `src/adops/templates/demo/.claude/skills/adops-test-in-dev/SKILL.md`
- `src/adops/templates/plain/.claude/skills/adops-test-in-dev/SKILL.md`
- `src/adops/templates/demo/.claude/skills/adops-share/SKILL.md`
- `src/adops/templates/plain/.claude/skills/adops-share/SKILL.md`
- `tests/unit/interface/test_assistant_skills.py`

**How to verify**
- **run/preview return a run id at once; refusals start no process** — `uv run pytest tests/unit/interface/test_mcp_server.py -q` passes
- **Default launcher never shares MCP stdin and passes a filtered environment** — A test monkeypatches subprocess.Popen, invokes the default launcher for a dev run and for a Branch run, and asserts stdin, stdout and stderr are subprocess.DEVNULL, start_new_session is True and cwd is the Project directory
- **run_status reports running, succeeded, failed, and catches dead children** — Tests using a fake launcher that calls the child command in-process assert run then run_status returns RunReply/PreviewRunReply content identical to what the old synchronous tool returned (Preview sample rows included)
- **run_status refuses bad ids and non-dev records and never leaks secrets** — Tests call run_status with '../../adops.yaml', an absolute path, a 32-hex id with no file, and a status file whose environment is 'prod', and assert each is refused with no file outside .adops/runs/ opened
- **Shipped Skills tell the Assistant to poll run_status** — `uv run pytest tests/unit/interface/test_assistant_skills.py -q` passes with 'run_status' in REQUIRED_TOOLS for adops-test-in-dev and adops-share

**Done when** — MCP run/preview return a run id and a registered run_status tool reports running/succeeded/failed with the unchanged secret-free result, which the updated Skills poll — proven by rewritten test_mcp_server.py and test_assistant_skills.py tests, and every check under *How to verify* passes its bar.

**Depends on** — Add the hidden Background Run child command

**Guards**
- g2: launcher, liveness and clock are injected seams; the default Popen launcher is covered by capturing its kwargs; dead-child, grace-period, unknown-id, path-like-id and non-dev branches are each tested; no pragma: no cover
- g4: e2e unchanged; MCP is not exercised by the Docker e2e
- g1: ruff clean
- g8: decisions.md and blockers.md edits carry no hostnames, IPs or values
- g3: only existing SKILL.md files under src/adops/templates/ are edited, so they ship in the wheel as before

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| fast-return-and-refusals-spawn-nothing | MCP run and preview run every guard in the MCP process, then return {run_id, state: 'running'} without waiting for the run. Refusals (stage/prod, shared database, bad Pipeline name) reply at once and never call the launcher or write a status file. 10 = every refusal kind asserted with a launcher spy and an empty .adops/runs; 8 = complete; below 7 if any refusal reaches the launcher. | `uv run pytest tests/unit/interface/test_mcp_server.py -q` passes<br>Tests call run and preview with environment stage, environment prod, a shared-database Branch and an invalid Pipeline name, and assert for each that the launcher seam was called zero times and .adops/runs/ has no new file<br>A test asserts a valid run returns a 32-hex run_id with state 'running' and that the launcher was called exactly once, without run_project being called in the MCP process | The run id and 'running' status file are written before guarded_run_arguments runs, so a refused prod request leaves a stray running record<br>The MCP process still takes the Warehouse Lock before spawning and holds it, so the child always fails busy | 9 |
| launcher-safe-spawn | The default build_run_launcher spawns the hidden child with stdin, stdout and stderr set to DEVNULL, start_new_session=True, cwd set to the Project, and env=own_environment_env(...) with own = stage for a Branch and dev otherwise. The MCP protocol stream is never inherited. 10 = every kwarg asserted for dev and Branch; 8 = complete; below 7 if stdin or stdout is inherited. | A test monkeypatches subprocess.Popen, invokes the default launcher for a dev run and for a Branch run, and asserts stdin, stdout and stderr are subprocess.DEVNULL, start_new_session is True and cwd is the Project directory<br>The same test asserts the env passed lacks a stage and prod secret value for the dev run, and keeps stage but lacks prod for the Branch run<br>The captured argv starts with sys.executable and contains 'assistant-run' and '--run-id' | stdout is left inherited, so the child's dbt logging is written into the MCP JSON-RPC stream and corrupts the client session<br>env=os.environ is passed, so the child process re-exposes stage and prod passwords the earlier phase filtered out<br>stdin is not set, so the child inherits the MCP protocol stdin and can consume client messages | 9 |
| run-status-states-and-dead-child | run_status returns the stored result unchanged for succeeded/failed, 'running' while the child is alive, and failed with 'the run stopped without a result' when the state is running, is_alive is false and the injected clock shows the start grace period has passed. Inside the grace period it still reports running. 10 = all branches tested with injected clock and liveness; 8 = complete; below 7 if a dead child stays running forever. | Tests using a fake launcher that calls the child command in-process assert run then run_status returns RunReply/PreviewRunReply content identical to what the old synchronous tool returned (Preview sample rows included)<br>A test writes a running status file, sets the liveness seam to dead and the clock seam past the grace period, and asserts run_status reports failed with 'the run stopped without a result'<br>A test with liveness dead but the clock inside the grace period asserts state is still running<br>`grep -nE 'datetime\.now\|time\.time\(' src/adops/interface/mcp_server.py` shows the clock is read only through the injected seam used by run_status | run_status calls datetime.now() directly, so the grace-period branch can only be tested with sleeps and the dead-child test is skipped<br>A dead child is reported failed immediately with no grace period, so a run that has not yet taken its flock is wrongly marked failed<br>The stale record is reported failed but the status file is not consulted again, so a child that finishes during the grace period reports failed | 9 |
| run-status-refusals-and-secrets | run_status refuses ids that fail the domain run id rule (including path-like ids), ids with no status file, and records whose Environment is not dev or a Branch, reading only the status file and its recorded Run Log name. Every reply passes assert_no_secret. 10 = each refusal tested and assert_no_secret applied to every reply in the module; 8 = complete; below 7 if a path-like id is read. | Tests call run_status with '../../adops.yaml', an absolute path, a 32-hex id with no file, and a status file whose environment is 'prod', and assert each is refused with no file outside .adops/runs/ opened<br>Every run_status test passes its reply through assert_no_secret from tests/unit/interface/mcp_harness.py<br>'run_status' is present in TOOLS in tests/unit/interface/test_mcp_server.py and registered by build_server | run_status joins the id onto .adops/runs/ before validating, so '../logs/dev/x' reads a Run Log<br>A prod record planted in .adops/runs/ by a CLI user is returned to the Assistant | 9 |
| skills-poll-run-status | adops-test-in-dev and adops-share in both the demo and plain templates say to call run or preview once, keep the run id, poll mcp__adops__run_status until succeeded or failed, and treat 'warehouse busy, try again later' as another run holding the Warehouse; the old read_logs polling text is gone and demo/plain copies are byte-identical. 10 = all of that plus REQUIRED_TOOLS updated; 8 = complete; below 7 if a Skill still lets 'running' read as done. | `uv run pytest tests/unit/interface/test_assistant_skills.py -q` passes with 'run_status' in REQUIRED_TOOLS for adops-test-in-dev and adops-share<br>`diff src/adops/templates/demo/.claude/skills/adops-test-in-dev/SKILL.md src/adops/templates/plain/.claude/skills/adops-test-in-dev/SKILL.md` and the same diff for adops-share print nothing<br>`grep -n 'mcp__adops__run_status' src/adops/templates/*/.claude/skills/adops-*/SKILL.md` finds the polling instruction in all four files<br>`grep -n 'read_logs' src/adops/templates/demo/.claude/skills/adops-test-in-dev/SKILL.md` no longer shows the 'poll read_logs after a stalled call' advice | adops-test-in-dev is updated but adops-share still says 'call mcp__adops__run and report its result', so a share flow reports 'running' as a pass<br>The demo Skill is edited and the plain one is forgotten, so new plain Projects keep the old synchronous instructions<br>The Skill says 'call run_status until done' without saying done means succeeded or failed | 8 |

Healer hint: If rewritten run/preview tests fail, the fake launcher is probably spawning or skipping the child; make it call the hidden assistant-run command in-process via CliRunner with the same run id so run_status reads a real status file.

</details>

### Phase 6 — Make run_status wait while a run is running

Technical ID: `run-status-waits-while-running` · Background Run · interface · small blast radius · *added in revision 1*

**Goal** — While a Background Run is still running, one mcp__adops__run_status call waits up to about 25 seconds for it to finish before replying, and the Skills tell the Assistant to keep calling run_status and not end its turn while the state is running.

**Expected result** — mcp__adops__run_status holds up to ~25 s while a run is running and returns early on a result, and the Skills tell the Assistant to keep calling it without ending its turn — proven by new test_mcp_server.py and test_assistant_skills.py tests

**Why** — The first headless trial showed the Assistant has no way to wait between calls: it called run_status 13 times in about 30 seconds, then ended its turn while a 2.5-minute run was still going. If run_status itself waits on the server, each call covers about 25 seconds, so a few calls span a long run. The Skill text must also say plainly that 'running' means call again, not stop.

**Changes**
- Make the run_status tool async (FastMCP calls a sync tool directly on the event loop, mcp func_metadata.py:112-115, so a blocking wait would stall the whole server). While the stored state is running and the child is alive, re-read the status file about once a second, up to RUN_STATUS_WAIT (25 s), and return as soon as the state is succeeded or failed.
- Take the wait's sleep and its elapsed-time source through seams on mcp_server (added to MCP_SEAMS), the way build_run_clock is today, so unit tests never really sleep. Refusals (bad id, unknown id, non-dev/Branch record) still return at once, with no wait.
- Keep the dead-child rule: if is_alive is false and START_GRACE has passed, reply failed ('the run stopped without a result') at once instead of waiting.
- Change POLL_RUN_STATUS and the run_status docstring to say: each call waits up to about 25 seconds; while the state is running, call run_status again at once with the same run_id; do not end your turn or report a result until the state is succeeded or failed.
- Tests in test_mcp_server.py: a running run that finishes during the wait returns its result on that same call; a run still running at the end of the wait returns running after the full wait; a refused id and a finished run return with no wait; a dead child past the grace returns failed with no wait. The fake sleep records its calls.
- Skills: in adops-test-in-dev step 2 and 'When a run takes a long time', and where adops-share polls run_status, replace 'wait a short while' with: call run_status again right away (it waits on its own); while the state is running, do not end your turn or tell the person the result. Keep the 'call run once, never re-run' rule. Apply each edit byte-identically to the demo and plain templates.
- test_assistant_skills.py: add a check that both Skills that name run_status say not to end the turn while the state is running.

**Files** — `src/adops/interface/mcp_server.py`, `tests/unit/interface/test_mcp_server.py`, `src/adops/templates/demo/.claude/skills/adops-test-in-dev/SKILL.md`, `src/adops/templates/plain/.claude/skills/adops-test-in-dev/SKILL.md`, `src/adops/templates/demo/.claude/skills/adops-share/SKILL.md`, `src/adops/templates/plain/.claude/skills/adops-share/SKILL.md`, `tests/unit/interface/test_assistant_skills.py`

**Repo guards** — g2: coverage stays at 100% branch: the wait loop early-return, timeout and dead-child branches each have a test through the sleep/elapsed seams; no real sleep in tests; g3: only existing SKILL.md files are edited; no template file is added or removed, so the wheel-listing check is unaffected; g6: domain/ and application/ are untouched; the wait and its time seams live in interface/mcp_server.py; skill tests: Skill edits stay byte-identical across demo and plain templates (test_assistant_skills.py checks this)

**How to verify**
- In tests/unit/interface/test_mcp_server.py, a test has a fake status file switch from running to succeeded after N fake seconds. One run_status call returns state succeeded with that result, and the fake sleep was called N or N+1 times, not 25
- A test keeps the run running for the whole wait. One run_status call returns state running, and the summed fake elapsed time reaches RUN_STATUS_WAIT but does not go more than one poll interval past it
- A test whose fake clock jumps forward more than 1 s per sleep still returns at or just after RUN_STATUS_WAIT. This shows the limit comes from elapsed time, not from a loop count
- RUN_STATUS_WAIT is a named constant in src/adops/interface/mcp_server.py, at least 20 and at most 30 seconds
- uv run pytest tests/unit --cov --cov-report=term-missing shows 100% line and branch coverage for mcp_server.py
- Tests call run_status with a malformed id, an unknown 32-hex id, and a stage-Environment record. Each raises the same refusal text as today (ONLY_RUN_IDS, NO_SUCH_RUN, ONLY_DEV_OR_BRANCH_RUNS) and the fake sleep records zero calls
- A test with a record already in state succeeded or failed returns it with zero sleeps
- A test with a running record, a fake is_alive that returns False, and a fake clock more than START_GRACE (timedelta(seconds=60)) past started_at returns state failed with result error 'the run stopped without a result' and zero sleeps
- A test with a dead child still inside START_GRACE keeps waiting. A child that dies part-way through the wait turns into failed on the first read after the grace has passed, not at the end of the 25 s
- In src/adops/interface/mcp_server.py, the run_status tool is declared 'async def run_status' and awaits its sleep seam
- grep -n 'time.sleep' src/adops/interface/mcp_server.py finds nothing
- A test drives the server (for example through serve_streams or FastMCP call_tool) and shows a second tool call, such as validate, returning while a run_status call is still waiting on a fake sleep that is held open
- The sleep and elapsed-time seams are module-level names on mcp_server and are listed in MCP_SEAMS in tests/unit/interface/test_mcp_server.py, next to build_run_clock and build_run_liveness
- grep -rn 'short wait\|short while\|waiting a short' src/adops/templates/*/.claude/skills/adops-test-in-dev/SKILL.md src/adops/templates/*/.claude/skills/adops-share/SKILL.md finds nothing
- In both templates, adops-test-in-dev step 2, its 'When a run takes a long time' section, and the run_status part of adops-share each tell the Assistant to call run_status again at once and not to end its turn while the state is running
- POLL_RUN_STATUS and the run_status docstring in src/adops/interface/mcp_server.py both say each call waits up to about 25 seconds and that the Assistant must not end its turn while the state is running
- tests/unit/interface/test_assistant_skills.py has a new test that fails if any Skill that names mcp__adops__run_status does not say not to end the turn while the state is running
- Both Skills still say to call run (or preview) once and never start the same run again while one is running
- git diff --stat for the phase touches no file under src/adops/domain/, src/adops/application/ or src/adops/infrastructure/background_runs.py
- The run_status reply after a wait has exactly the keys run_id, state, kind, environment, run_log and result, and a finished run's result is passed on unchanged (a test asserts equality with the stored result)
- Templates edits stay byte-identical: test_demo_and_plain_ship_byte_identical_skills in tests/unit/interface/test_assistant_skills.py passes
- uv run ruff check passes

**If it fails** — The likeliest failure is a wait loop that counts passes or checks liveness only once before looping, so slow reads or a mid-wait child crash stretch the call to the full 25 s or beyond. Drive the loop from the elapsed-time seam and call _stopped on every pass.

### Phase 7 — Prove slow dev runs with headless Claude

Technical ID: `headless-slow-run-trial` · Background Run · cross-cutting · small blast radius · *depends on Phase 6 since revision 1; attempt 1 blocked, see the ledger*

**Goal** — One headless Claude Code session in a demo Project runs a dev Pipeline that takes longer than about 2 minutes through run, then run_status, to a final reported result, and the trial is recorded in the playbook.

**Expected result** — A new 'Recorded trials' row and recipe in docs/playbooks/try-the-assistant.md showing a headless session ran a slow dev Pipeline through run and run_status to a final result

**Why** — Unit tests prove the pieces. Only a real Claude Code client proves that the Assistant follows the new Skills across a run longer than the tool-call timeout. This was the original silent-failure case. The slow Pipeline is made by a temporary model in the trial Project only, so no adops code or template changes.

**Changes**
- Measure free disk before starting containers (the demo dev Warehouse is Postgres via compose). Create a trial demo Project with `adops init` from the working tree, and start its compose Postgres.
- Add a temporary dbt/models/slow.sql to the trial Project only, e.g. 'select 1 as id from (select pg_sleep(150)) s', so shop_sync's Transform takes longer than 2 minutes.
- Run `claude -p ... --mcp-config .mcp.json --strict-mcp-config --allowedTools 'mcp__adops__*' --output-format stream-json`, asking it to test shop_sync in dev. Keep the raw transcript in git-ignored soak-evidence/.
- Check the transcript by hand: one mcp__adops__run call returns a run id within seconds, later mcp__adops__run_status calls report running and then succeeded, and the Assistant reports the final result. Confirm .adops/runs/<run_id>.json and the Run Log hold the Transform step's result.
- Add the recipe and a row to the 'Recorded trials' table in try-the-assistant.md with hand-checked results only (no hostnames, IPs or .env values). Then delete the trial Project and its containers.

**Files / areas**
- `docs/playbooks/try-the-assistant.md`
- `soak-evidence/`

**How to verify**
- **A real headless session polled a slow run to its final result** — `ls soak-evidence/` shows the trial transcript and `git check-ignore soak-evidence/<file>` prints the path (it is ignored)
- **Status file and Run Log agree with what the Assistant reported** — Before teardown, `cat <trial>/.adops/runs/<run_id>.json` (run_id from the transcript) shows state succeeded, environment dev and a run_log name
- **Playbook recipe lets a reader repeat the trial** — `grep -n 'pg_sleep' docs/playbooks/try-the-assistant.md` finds the slow model recipe
- **Trial changes no repo code and leaves no containers** — `git status --porcelain src tests` prints nothing attributable to this phase

**Done when** — A new 'Recorded trials' row and recipe in docs/playbooks/try-the-assistant.md showing a headless session ran a slow dev Pipeline through run and run_status to a final result, and every check under *How to verify* passes its bar.

**Depends on** — Change MCP run and preview to Background Runs

**Guards**
- g7: the raw stream-json transcript stays in git-ignored soak-evidence/; only hand-checked results go into docs/playbooks
- g8: identifier_guard passes on try-the-assistant.md: no hostnames, IPs or .env values
- g4: no e2e change; the slow model lives only in the throwaway trial Project

**Rollback** — Delete the trial Project directory and `docker compose down -v` its containers; no repo code or template changed.

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| transcript-proves-poll-to-completion | A raw stream-json transcript in soak-evidence/ shows one mcp__adops__run call returning a run id within seconds, at least one run_status reply with state running, a later run_status reply with state succeeded, and the Assistant's final message reporting that result, for a dev run longer than about 2 minutes. 10 = timings extracted from the transcript and over 120 s between run and success; 8 = all four events present; below 7 if the run finished before the tool-call timeout would have mattered. | `ls soak-evidence/` shows the trial transcript and `git check-ignore soak-evidence/<file>` prints the path (it is ignored)<br>`jq` over soak-evidence/<file> counts tool_use blocks by name: exactly one named mcp__adops__run and at least two named mcp__adops__run_status<br>Inspecting the transcript with jq shows a run_status result with state running and a later one with state succeeded, and their timestamps are more than 120 s apart from the run call<br>The transcript's final assistant message reports the run's outcome (passed/succeeded) for shop_sync in dev | The slow model sleeps 30 s, so the run would have finished inside the client timeout anyway and the trial proves nothing new<br>The Assistant calls mcp__adops__run twice after seeing 'running', violating the 'call once' rule, and the run is counted as success<br>The session ended with the last run_status still 'running' and the Assistant reporting success | 8 |
| run-artifacts-match-transcript | In the trial Project, .adops/runs/<run_id>.json for the transcript's run id has state succeeded and names a Run Log, and that Run Log contains the Transform step's result. 10 = both checked and recorded before teardown with the run id matching; 8 = both checked; below 7 if the files were never inspected. | Before teardown, `cat <trial>/.adops/runs/<run_id>.json` (run_id from the transcript) shows state succeeded, environment dev and a run_log name<br>The named Run Log under <trial>/.adops/logs/dev/ contains the shop_sync Transform step with the slow model<br>No .alive file remains in <trial>/.adops/runs/ after the run | The status file checked belongs to an earlier test run, not the transcript's run id<br>The Run Log shows the Transform skipped because the slow model was placed outside the dbt models path, so the trial ran fast | 7 |
| playbook-recipe-reproducible | docs/playbooks/try-the-assistant.md contains a slow-run recipe (adops init, the temporary slow.sql model, the exact claude -p invocation with --mcp-config, --strict-mcp-config, --allowedTools 'mcp__adops__*' and --output-format stream-json, and teardown) plus a new 'Recorded trials' row with hand-checked results only. 10 = a reader can run it verbatim and the row states run duration and outcome; 8 = complete recipe and row; below 7 if the recipe cannot be repeated. | `grep -n 'pg_sleep' docs/playbooks/try-the-assistant.md` finds the slow model recipe<br>`grep -n -- '--strict-mcp-config' docs/playbooks/try-the-assistant.md` finds the invocation<br>The 'Recorded trials' table has a new row naming the date, the run duration and the final state<br>`uv run python scripts/identifier_guard.py` passes on the playbook (no hostnames, IPs or .env values) | The row pastes a chunk of raw stream-json including the trial Project's absolute home path<br>The recipe omits --strict-mcp-config, so a reader's other MCP servers interfere and the result is not reproducible | 7 |
| trial-leaves-no-residue | The trial changed no file under src/ or tests/, the slow model exists only in the throwaway Project, and its directory and compose containers and volumes are removed. 10 = all checked by command; 8 = complete; below 7 if containers or the slow model remain. | `git status --porcelain src tests` prints nothing attributable to this phase<br>`git ls-files \| grep slow.sql` prints nothing<br>`docker ps -a --format '{{.Names}}'` lists no container from the trial Project, and the trial directory no longer exists | slow.sql is added to src/adops/templates/demo/dbt/models to make the trial easy, shipping a 150 s model to every new Project<br>The trial Project is deleted but `docker compose down -v` was skipped, leaving its Postgres volume on a disk-constrained Mac | 8 |

Healer hint: If the transcript shows the Assistant stopping after the first 'running' reply, the Skill wording is too weak or the client lacked run_status permission; check --allowedTools 'mcp__adops__*' and that the installed trial Project copied the updated SKILL.md from the working tree, then rerun.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| MCP run/preview wiring today | present: run and preview (mcp_server.py:252-274) both call _guarded_run (491-503), which calls guarded_run_arguments (234-246: dev/Branch allow-list, then the shared-database refusal for dev only), then run_command.run_project(..., lock_timeout=ASSISTANT_LOCK_TIMEOUT=0, line 78), then _refuse_written. Replies are built by run_reply/preview_reply (612-647). Errors go through _sanitized_errors (506-523): WarehouseLocked becomes 'The {env} Warehouse is busy with another run; try again later.', WarehouseUnreachable becomes 'unreachable or locked by another process', and any unexpected error is reduced to its type name. | src/adops/interface/mcp_server.py | The seam is to split _guarded_run. The MCP process keeps plain_pipeline_name plus guarded_run_arguments, so refusals stay instant. The child runs run_project(lock_timeout=0) plus _refuse_written plus run_reply/preview_reply. Reuse _sanitized_errors' mapping so a busy lock or failure in the child produces the same text, stored in the status file. |
| Result serialization | present: RunResult/StepReport (application/ports.py:251-310) are frozen dataclasses with Mapping fields and object-typed sample keys, so they are not directly JSON. RunReply and PreviewRunReply (mcp_server.py:97-139) are TypedDicts of str/int/bool/list only, with sample keys already str()-ed and capped at 5. That makes them the ready JSON form. | src/adops/interface/mcp_server.py | The child should json.dump run_reply(result) or preview_reply(result) (or both) into the status file. run_status then returns that dict as is. No new serializer of RunResult is needed, and the reply shape stays the same as the synchronous tools. |
| Run Log name as run id | conflict: the Run Log name is not a usable up-front id. It is <UTC %Y%m%dT%H%M%SZ>-<pipeline>.log (domain/run_log.py:9-11), timestamped from build_clock().now() only when the run ends (run_command.py:558-560). On a name clash it is bumped by +1 s (run_log_store.py:29-38). Only the newest 20 are kept (KEPT_RUN_LOGS). _write_run_log throws away the returned Path and swallows every exception (run_command.py:500-501, 558-560). | src/adops/infrastructure/run_log_store.py | Mint a separate run id at spawn time (e.g. uuid4 hex, checked by a strict regex like PLAIN_NAME/RUN_LOG_NAME so path-like ids are refused). Have the status file record the Run Log name once it is written, which needs _run_and_log/_write_run_log to return or expose the written Path. Tolerate a Run Log that has been pruned or was never written. |
| needs: internal CLI entry for the Background Run child | missing: cli.py registers run/mcp etc. with Typer (cli.py:18-29). There is no hidden or internal command or flag, and no src/adops/__main__.py. The console script is adops = adops.interface.cli:main (pyproject.toml:53-54). The demo .mcp.json launches 'adops mcp' from PATH. | src/adops/interface/cli.py | Add a hidden Typer command or option (typer hidden=True) that runs one guarded Assistant run and writes the status file. Spawn it with sys.executable plus a -m entry (add __main__.py or use '-c from adops.interface.cli import main'), not with 'adops' from PATH, so the child uses the same interpreter and version as the server. |
| MCP stdio safety for spawned child | present: serve() wraps the server in stdout_to_stderr (mcp_server.py:677-694), which dup2s fd 1 to stderr. A child that inherits fds would write to stderr, not to the protocol. stdin, however, is the MCP protocol stream. | src/adops/interface/mcp_server.py | Popen the child with stdin=DEVNULL and stdout/stderr set to DEVNULL or a log file under .adops/. Use start_new_session=True so it is not killed with the server's process group. Otherwise the child could eat JSON-RPC input. |
| How .env / os.environ reach a run | present: project_env (run_command.py:909-912) merges .env under os.environ, and os.environ wins. _run_project wraps every run in _scoped_environ(_dagster_environ(project)) (515, 597-605, 922-930). When dagster.yaml exists (the demo ships one; plain does not), the whole merged .env plus os.environ is copied into os.environ for the run. The env Mapping is also passed into run_pipeline for Secret Reference resolution (application/run_pipeline.py:899-901). | src/adops/interface/run_command.py | Secret isolation must filter two things: the env Mapping handed to run_pipeline/_run_branch, and the child's process env built at Popen. _dagster_environ currently re-injects every .env value (stage/prod secrets included) into os.environ, so it must apply the same filter. Otherwise dbt env_var() reads them in the demo. |
| dbt runs in-process | present: DbtTransform invokes dbtRunner().invoke in the same process (dbt_transform.py:124-134), and Dagster uses job.execute_in_process (dagster_orchestrator.py:91). So dbt env_var() reads the run process's os.environ. The Postgres password reaches dbt only via a temporary ADOPS_DBT_WAREHOUSE_PASSWORD set inside _password_in_environ (187-199). | src/adops/infrastructure/dbt_transform.py | Starting the child with a filtered env, and keeping _dagster_environ from re-adding stripped names, is enough for dbt. No dbt-level env scrubbing is needed. ADOPS_DBT_WAREHOUSE_PASSWORD is the run's own Environment's value, so it is allowed. |
| needs: per-Environment secret-name listing | missing: secret_references(warehouse, sources, targets) (application/secrets.py:50-58) lists one Environment's references, but nothing computes 'names used only by other Environments'. project_secret_values (interface/project_secrets.py:9-23) unions all Environments plus alert_webhook_env plus HEARTBEAT_URL, for redaction only. A Branch run uses stage's settings and secrets (run_command.py:751-753; run_pipeline resolves stage's references). | src/adops/application/secrets.py | Add a pure function in application/secrets.py that takes settings, the own-Environment name (stage for a Branch) and an env Mapping, and returns the env minus names referenced only by other Environments. Guard g6 means os.environ is read only in interface/. Decide explicitly how alert_webhook_env, HEARTBEAT_URL, OTEL_* and DAGSTER_PG_PASSWORD are treated: they are not per-Environment Secret References. |
| conflict: demo shares secret names across Environments | The demo adops.yaml uses the same password_env names in dev, stage and prod (WAREHOUSE_PASSWORD, SHOP_PASSWORD). Its dev Warehouse is Postgres (DuckDB only in a comment). Under the confirmed 'a name used by this Environment stays' rule, stripping removes nothing in the demo, and DuckDB external-access-off does not apply to the default demo. | src/adops/templates/demo/adops.yaml | The secret-isolation test must use a fixture whose Environments have distinct names, as mcp_harness.SETTINGS already does (ADOPS_MCP_DEV_*/STAGE_*/PROD_*). Record the shared-name limitation in docs. To re-prove the demo under external access off, switch its dev to DuckDB in a test, or accept that the demo e2e does not exercise it. |
| dbt-duckdb settings support | present: dbt-duckdb 1.11.1, duckdb 1.5.6 and dbt-core 1.12.7 are pinned in uv.lock. Credentials accept 'settings' (applied per cursor as SET key='value', environments/__init__.py:223-227) and 'config_options' (passed to duckdb.connect(config=...), line 135/164). I checked in memory: SET enable_external_access=false is accepted and can be repeated, and re-enabling fails with 'Cannot enable external access while database is running'. With it off, ATTACH '<path>' and read_csv raise PermissionException 'file system operations are disabled by configuration'. | src/adops/infrastructure/dbt_transform.py | render_duckdb_profile (77-95) can add settings: {enable_external_access: false} or config_options for Assistant runs only. config_options applies at open, before any user SQL, which is the stronger choice. Whether duckdb.connect(file, config={enable_external_access: False}) still opens the main file should be pinned by a unit test with a real temp file. |
| External access off vs dbt features | present: the dbt-duckdb seed fast path uses COPY ... FROM '<seed file>' (include/duckdb/macros/seed.sql:10-17), and external materializations use read_csv. Both are blocked when external access is off. The demo and plain dbt projects have no seeds/, no read_csv/read_parquet, no extensions or attach; models read only {{ source() }}/{{ ref() }} (templates/demo/dbt/models/*.sql, plain/dbt/models/starter.sql). | src/adops/templates/demo/dbt/models | The demo and plain models will still build. Document that seeds (unless 'fast: false') and local-file reads fail in Assistant runs only. An ATTACH model fails as a failed model, giving TransformFailedError 'dbt failed (models: <name>)' (application/run_pipeline.py:155-157, 444-445), which is already a sanitized Step error. |
| needs: Assistant-run flag threading into DbtTransform | missing: build_transform (run_command.py:176-194) and DbtTransform.__init__ (dbt_transform.py:108-127) have no 'assistant' or external-access parameter. run_project and _run_branch_locked thread only lock_timeout. The only Assistant signal today is lock_timeout == 0 (_holding_lock, run_command.py:843). | src/adops/interface/run_command.py | Add an explicit keyword (e.g. assistant=True or external_access=False) from run_project, through run_in_environment and _run_branch_locked, into build_transform and DbtTransform/render_duckdb_profile. Do not overload lock_timeout==0. The CLI and Server defaults must stay unchanged. |
| needs: test that a planted dbt/profiles.yml is ignored | missing: DbtTransform always passes --profiles-dir <temp> --profile adops --target warehouse (dbt_transform.py:160-171), and test_dbt_transform.py:770-785 pins that argv. No test plants dbt/profiles.yml pointing at another database. Only test_init_command.py:319 and test_plain_starter.py:60 assert the templates ship none. Blocker h9 'Can dbt/ contain a profiles.yml…' is still open (blockers.md:55). | tests/unit/infrastructure/test_dbt_transform.py | Add a real-dbtRunner DuckDB test with dbt/profiles.yml (and DBT_PROFILES_DIR set) pointing at a second .duckdb file, and assert models land only in the rendered profile's file. Then mark blockers.md:55 resolved. |
| Warehouse lock API for try-once reads | present: warehouse_lock(warehouse, project_dir, environment, timeout, poll, sleep, monotonic, *, pipeline) (warehouse_lock.py:38-73). For DuckDB, _file_lock (234-251) opens <file>.lock with open('ab'), creating it and its folder, and flocks it LOCK_EX\|LOCK_NB. With timeout=0, _wait_until (111-123) tries once and raises WarehouseLocked(environment, 0). The settle step then calls _duckdb_file_free (264-272: read_only connect, matching 'Could not set lock on file') with grace min(0,10)=0. When an outside process holds the file, settle just returns and the block runs anyway. | src/adops/infrastructure/warehouse_lock.py | A read-only check can reuse warehouse_lock(..., timeout=0) and hold it only around open/close. With timeout 0, an outside holder (user duckdb CLI, DBeaver) is not caught by the lock, so the probe/store open must also map 'Could not set lock on file' to the busy reply. |
| WarehouseLocked text and the busy reply | present: WarehouseLocked (application/ports.py:60-69) says 'Another run is using the {env} Warehouse; gave up after {minutes} minutes.', which reads 'gave up after 0 minutes' at timeout 0. MCP replaces it with 'The {env} Warehouse is busy with another run; try again later.' (mcp_server.py:511-514). The CLI accept-schema prints str(error) (accept_schema_command.py:88-89). | src/adops/application/ports.py | The CLI accept-schema --env <non-dev> busy path needs its own 'warehouse busy, try again later' text, not WarehouseLocked's 'gave up after 0 minutes'. Either add a timeout-0 wording or catch the error in accept_schema_command. |
| conflict: what a DuckDB lock collision shows today | Today no raw 'Could not set lock on file' reaches the user on these paths. DriverConnectionProbe.duckdb (connection_probe.py:42-51) returns False, so MCP test_connection reports ok=false 'Warehouse is unreachable' (connection_check.py:20, 79-83). The read-only snapshot store raises WarehouseUnreachable (test_schema_snapshot_store.py:548-557), so CLI accept-schema prints 'Pipeline X, table Y: Warehouse is unreachable' (accept_schema_command.py:90-91). | src/adops/infrastructure/connection_probe.py | The real defect is a misleading 'unreachable', not a leaked DuckDB error. ConnectionProbe.duckdb returns bool, which cannot express 'busy'. The plan needs a third outcome (e.g. raise WarehouseLocked or return a tri-state) and a new 'busy' message variant next to WAREHOUSE_UNREACHABLE. |
| conflict: probe 'never creates' contract | DriverConnectionProbe's docstring says it 'never writes or creates'. test_connection_probe.py:129-133 asserts that no '<file>.lock' exists after probing a held file, and other tests check no_side_files. Taking warehouse_lock creates <file>.lock via _open_lock_file. | tests/unit/infrastructure/test_connection_probe.py | Either take the lock outside the probe (in interface/mcp_server environment_connection_check) and update these tests and the decision text, or have the lock opener skip creating the .lock file when it is missing (no file means no adops holder). Record this alongside the h11 supersession. |
| Read-only opens inventory | present: the only read_only DuckDB opens in src are connection_probe.py:48, warehouse_lock.py:268 (inside the lock itself) and schema_snapshot_store.py:167-172 (dlt DuckDbCredentials read_only=True, used when accept_project_schema passes read_only=environment != DEV at accept_schema_command.py:114-116). accept_project_schema takes no lock for any Environment. MCP accept_schema is dev-only (mcp_server.py:301-314), so non-dev accept-schema is reached only from the CLI. | src/adops/interface/accept_schema_command.py | Wrap the non-dev branch of accept_project_schema (DuckDB only) in build_warehouse_lock(..., timeout=0). Do not add a lock to dev (h10 'accept_schema dev only, no lock' still binds). The busy reply for accept-schema is a CLI message, not an MCP one. |
| Liveness of a Background Run | present: run_liveness.py uses a Postgres session advisory lock in the Dagster metadata DB, which is unsuitable for dev without Dagster Postgres. warehouse_lock's _file_lock uses flock, which 'belongs to the open file, so a crashed holder's lock clears when its process exits' (warehouse_lock.py:239). The only subprocess use in src is git_start.py:36-37 (subprocess.run). There is no pid-alive helper. | src/adops/infrastructure/warehouse_lock.py | For 'dead process with stale running status', the best fit is a per-run flock file under .adops/ held by the child for its lifetime: run_status tries LOCK_NB, and if it gets the lock the run is dead and is reported failed. This avoids pid reuse issues and reuses an existing, tested pattern. Put it behind an injectable seam. |
| needs: status file location under .adops/ | present: .adops/ is already outside the Assistant file allow-list (domain/assistant_access.py PROJECT_FILE_ROOTS=('pipelines','dbt'), OUTSIDE_PROJECT_FILES). Run Logs live at .adops/logs/<env>/ (run_log_store.py:9-10). read_logs rejects symlinked .adops parts (mcp_server.py:474-483). | src/adops/domain/assistant_access.py | Place status files at e.g. .adops/runs/<run_id>.json with an atomic write (tmp plus os.replace). Reuse the _run_log_directory symlink refusal pattern for run_status reads. run_status also needs the dev/Branch refusal (assistant_target) and an id regex. |
| MCP test structure and seams | present: test_mcp_server.py (2456 lines) drives tools via mcp_harness.call_tool, which uses create_connected_server_and_client_session in memory. The seams fixture (test_mcp_server.py:224-251) monkeypatches build_* factories on run_command, plus MCP_SEAMS={'build_connection_probe'} on mcp_server. TOOLS (71-83) is the exact tool set checked by test_the_server_lists_exactly_the_built_tools (632-633). assert_no_secret checks every reply. | tests/unit/interface/test_mcp_server.py | Add a build_run_launcher (and clock/liveness) factory on mcp_server, added to MCP_SEAMS, so run/preview tests assert the spawned argv/env without a real process. Add 'run_status' to TOOLS. Many existing run/preview tests (275-534, 760-880) expect synchronous RunReply/PreviewRunReply and must be rewritten to run plus run_status. |
| guard g2: coverage of spawned code | present: coverage is branch=true, source=['adops'], fail_under=100, with no 'parallel' or subprocess patching (pyproject.toml [tool.coverage.*]). Code that runs only inside a real child process is not measured. | pyproject.toml | Cover the child entry in-process (call the hidden command via CliRunner or call its function directly), and cover the MCP side with a fake launcher. At most a few real-process tests for liveness, which add no coverage. No pragma: no cover (g6). |
| guard g6: layer purity for new code | present: domain/application import no framework and do not read os.environ or the clock. Clock is a port (application/ports.py:230-233), SystemClock is in infrastructure/clock.py, and warehouse_lock injects sleep/monotonic. | src/adops/application/ports.py | Put the secret-filter function in application/secrets.py over Mappings, and the run-id regex in domain (e.g. domain/run_log.py or assistant_access). Process spawning, flock liveness and status-file IO go in infrastructure or interface, behind seams. |
| Skills naming run/preview | present: mcp__adops__run/preview appear in adops-test-in-dev/SKILL.md:33-34 (step 2), adops-test-in-dev 'When a run takes a long time' (68-73, which tells the Assistant to poll read_logs after a stalled call), and adops-share/SKILL.md:94-95. Demo and plain skills are byte-identical (diff -r clean). | src/adops/templates/demo/.claude/skills/adops-test-in-dev/SKILL.md | Edit both templates identically: start the run, keep the run id, poll mcp__adops__run_status until finished, then read the same fields. Replace the 'long time / read_logs' section. Keep the 'call once, never re-run' rule. |
| guard g7/skill tests: test_assistant_skills checks | present: test_assistant_skills.py checks byte-identical demo/plain skills (134), REQUIRED_TOOLS per skill (26-33: test-in-dev {run, read_logs, test_connection}, share {run}), and that every mcp__adops__ name is a registered tool read from build_server (114-124, 157-158). It also refuses stage/prod wording (167, 208-232). Decision h15: tool names come from build_server, never from a second list. | tests/unit/interface/test_assistant_skills.py | Add 'run_status' to REQUIRED_TOOLS for adops-test-in-dev and adops-share. Skill text must not mention stage/prod in a command form when describing run_status refusals. |
| guard g3: templates ship in wheel | present: the CI gate g3 requires src/adops/templates/** to ship in the built wheel, and the Skill edits are under templates. | src/adops/templates | Only edit existing SKILL.md files. A new template file needs no packaging change beyond what g3 already checks. |
| Docs describing MCP run as synchronous | present: decisions.md:70 (h9 'MCP tools are synchronous functions') and decisions.md:79 (h11 'test-connection … read-only DuckDB, no lock'). blockers.md:55 and 57 hold the two open h9 blockers (profiles.yml; tool-call timeout). The README and ADRs do not describe MCP run as synchronous. The test_connection tool docstring says 'nothing is read, written or locked' (mcp_server.py:384-389). | docs/roadmaps/agentic-dataops/decisions.md | Add supersession lines for decisions 70 and 79, resolve blockers 55 and 57, and update the test_connection docstring (the tool description the Assistant sees) to say it tries the lock once. |
| Headless trial playbook | present: docs/playbooks/try-the-assistant.md has 'Running it without a person' (119-131: claude -p ... --mcp-config .mcp.json --strict-mcp-config --allowedTools 'mcp__adops__*' ... --output-format stream-json) and a 'Recorded trials' table with the 2026-11-24 headless rows (139-140). There is no script under scripts/ for it. | docs/playbooks/try-the-assistant.md | Record the slow-Pipeline run plus run_status trial as a new row and recipe in this playbook. Keep the raw transcript in git-ignored soak-evidence/ (guard g7). Docs pass identifier_guard (g8): no hostnames, IPs or .env values. |
| Making a demo Pipeline slow without code changes | present: the demo dev Warehouse is Postgres and its Transform builds the whole dbt/ project (pipelines/shop_sync.yaml transform_shop). A model file such as dbt/models/slow.sql containing 'select 1 as id from (select pg_sleep(150)) s', added by hand or via edit_file, makes shop_sync longer than 2 minutes with no adops code change. On a DuckDB dev, a large range() cross join works instead. | src/adops/templates/demo/dbt/models | The trial needs no fixture code. Add the model in the trial Project only (not in the template) and delete it afterwards. The Run Log and status file must show the Transform step's final result. |
| needs: single-try dbt Lock inside the child | present: _holding_lock (run_command.py:826-847) takes the Warehouse lock with lock_timeout. When lock_timeout == 0 it runs _refuse_busy_dbt_lock (850-860, Postgres plus Transform only), and LockedTransform gets the same timeout (194). This is the h9 plus h24 single-try behaviour. | src/adops/interface/run_command.py | The child must call run_project(lock_timeout=0) itself (decision h9 still binds), so a race between the MCP pre-check and the spawn ends in a WarehouseLocked/busy status that run_status reports. The MCP process must not take the lock before spawning. |
| Branch Environment's own secrets | present: a Branch run resolves stage's Warehouse and, via run_pipeline with stage settings under the Branch name, stage's Sources and targets (run_command.py:742-823; run_pipeline.py:899-901). guarded_run_arguments returns RunArguments(DEV, branch) for a Branch (mcp_server.py:239-240). | src/adops/interface/run_command.py | The secret filter's 'own Environment' must be stage when branch is set and dev otherwise. Derive it from RunArguments in the MCP process and pass it to the child (env built before Popen), and also apply it inside the child to project_env, since the child re-reads .env. |

## Repo guards this plan works under

| Id | What it enforces | When it fires | Defined in | Phases touching it |
|---|---|---|---|---|
| g1 | ruff check must pass on the whole repo. | on push / pull request | .github/workflows/ci.yml | 1, 2, 3, 4, 5 |
| g2 | Unit tests pass with 100% line+branch coverage of src/adops (needs a Postgres service via ADOPS_TEST_POSTGRES_DSN). | on push / pull request | .github/workflows/ci.yml + pyproject.toml coverage config | 1, 2, 3, 4, 5 |
| g3 | Project templates must ship in the built wheel. | on push / pull request | .github/workflows/ci.yml | 5 |
| g4 | Docker demo e2e runs as a 2-job matrix (sync + Server on DuckDB; Server on Postgres), each capped at timeout-minutes 20. | on push / pull request | .github/workflows/ci.yml | 2, 3, 4, 5, 6 |
| g5 | Connector Test Suite jobs (MySQL 8.4, MariaDB 11.4, SQL Server 2022) must pass. | on push / pull request | .github/workflows/ci.yml | all (repo-wide) |
| g6 | No pragma: no cover except TYPE_CHECKING; domain/application import no framework (dagster, dlt, typer, os.environ); engines sit behind ports; domain never reads the clock. | on review | docs/roadmaps/agentic-dataops/decisions.md (h1) | 1, 3, 4 |
| g7 | Raw trial evidence stays in git-ignored soak-evidence/; only hand-checked results go into docs/playbooks, never hostnames, IPs or .env values. | on review | docs/roadmaps/agentic-dataops/decisions.md (h25) | 1, 6 |
| g8 | Refuses committed docs containing hostnames, IPs, account ids or .env values. | pre-commit and CI unit job | .githooks/pre-commit + .github/workflows/ci.yml | 1, 2, 3, 5, 6 |

## Out of Scope

- The h20 'validate refuses a stage/prod DuckDB path outside .adops/' check — excluded by the user.
- Text scanning or linting of dbt/ SQL for ATTACH, env_var or connection strings — the user chose runtime controls instead.
- Blocking cross-database reach on a Postgres Warehouse (dblink, postgres_fdw) — needs database-side privileges; the h9 shared-database refusal remains the Postgres guard.
- Background mode for other MCP tools (validate, test_connection, accept_schema, drop_branch, read_logs, file tools) — only run and preview are long-running.
- Cancelling a started background run from MCP (a cancel_run tool) — not asked for.
- Changing CLI `adops run` behaviour for users (30-minute lock wait, synchronous output, external access on) — the hazard is Assistant-written SQL in dev/Branch.
- Changing the stage/prod Server, Schedules, deploy, rollback or Run Liveness machinery — background MCP runs are dev/Branch only (ADR-0014).
- A new Docker e2e case for background runs or busy DuckDB checks — 20-minute e2e budget.
- Secret isolation for Sync (dlt) or Reverse Sync code beyond the shared process environment — only dbt SQL is user-editable code that could call env_var().
- MCP transports other than stdio or Assistants other than Claude Code — h9 decision.
- The open flaky e2e test test_killed_cli_backfill_fails_alerts_once_and_frees_the_schedule[postgres] and other open soak blockers — MAP #31.
- cancel_run MCP tool to stop a started Background Run - gate 1 (not asked for; listed out of scope)
- A src/adops/__main__.py entry for `python -m adops` to spawn the child - gate 4 (the '-c from adops.interface.cli import main' spawn does the same with no new module to cover)
- A ConnectionProbe port change to a tri-state enum - gate 3/4 (a busy signal mapped in connection_check covers the one new outcome without reshaping the port)
- New Docker e2e case for Background Runs or busy DuckDB checks - gate 1 (excluded by the user; 20-minute e2e budget)
- Re-proving the demo dev Pipeline on DuckDB with External Access off in e2e - gate 2 (the demo dev is Postgres; the plain starter dbt project is proven under External Access off in a real-dbt unit test instead)
- Per-Environment database users and passwords in the demo template - user choice at the preview: document the shared-password limit instead
- Separate Skills phase - merged into the MCP Background Runs phase at the preview (user choice) so Skills and run/preview change together

## Required Materials

| Name | Kind | Why needed | How to get it |
|---|---|---|---|
| Logged-in Claude Code CLI | tool | Prove slow dev runs with headless Claude: the trial runs `claude -p` against the demo Project's MCP server | The user's existing Claude Code login on this Mac |
| Running Docker with free disk | tool | Prove slow dev runs with headless Claude: the demo Project's compose Postgres hosts the dev Warehouse and Source | Local Docker/OrbStack; measure free disk before starting (user was burned by a full disk) |

## Success Criteria

- Done when all of these hold. (1) A unit test proves that a dbt/profiles.yml placed in the Project (pointing at another database) is never read by DbtTransform, because it always passes --profiles-dir <temp> and --profile adops. Open blocker h9 #1 is marked resolved. (2) For a dev or Branch run, the process environment the dbt Transform (and the run as a whole) sees holds no resolved Secret Reference value that belongs only to another Environment. A test sets distinct stage/prod secret values in .env and in the parent environment and asserts that env_var() / os.environ in a dev run cannot read them, while dev's own Secret References still resolve and the run passes. (3) dbt-duckdb runs started for the Assistant (MCP dev/Branch) open DuckDB with external access off. A test model that does ATTACH of another .duckdb file fails with a clean, sanitized Step error, and the plain starter dbt project still builds under it (the demo's dev Warehouse is Postgres and is unaffected). (4) MCP run and preview return a run id within about 1 s by spawning a separate adops child process (a hidden assistant-run command). The subprocess keeps every existing MCP guard: dev/Branch allow-list, shared-database refusal, plain Pipeline name, and a single try of the Warehouse and dbt Locks. Refusals still reply at once and start no process. (5) A new run_status MCP tool, given a run id, reports running / succeeded / failed. On finish it returns the same secret-free result content the synchronous run/preview replies used to return, Preview sample included. It reads only the Run Log plus a small status file under .adops/ (the newest 20 finished status files are kept, running ones never pruned). It refuses unknown or path-like run ids and stage/prod. Its replies pass assert_no_secret. A dead process with a stale running status is reported failed. (6) MCP test_connection on a DuckDB Warehouse, and accept-schema on any non-dev Environment, try the DuckDB Warehouse lock once; while another holder has the file they reply 'warehouse busy, try again later' and never show DuckDB's 'Could not set lock on file'. When the file is free they behave as before. (7) The Skills that name mcp__adops__run/preview are updated to start a run and then poll run_status; the skill tests pass. (8) decisions.md records the two confirmed supersessions (h9 synchronous MCP tools for run/preview; h11 test-connection no lock). (9) The repo gates pass: 100% line+branch coverage on src/adops, ruff, and the existing Docker e2e unchanged and inside 20 min. (10) One headless Claude Code session in the demo Project runs a deliberately slow dev Pipeline (longer than ~2 min) through run + run_status to a final reported result, recorded in the docs.
- Add own Environment secret filter to runs: An assistant_run keyword on run_project that applies own_environment_env from application/secrets.py, proven by unit tests showing a dev Assistant run cannot read stage/prod secret values from .env or the parent environment while CLI runs are unchanged
- Add External Access block to Assistant dbt runs: DuckDB profiles rendered with External Access off for Assistant runs, proven by real-dbt tests: ATTACH fails as a clean Step error, a planted profiles.yml is ignored, and CLI defaults are unchanged
- Add busy reply to read-only DuckDB checks: MCP test_connection and CLI non-dev accept-schema reply 'warehouse busy, try again later' while a DuckDB Warehouse file is held, proven by unit tests with a real held lock and a real held DuckDB file
- Add the hidden Background Run child command: A hidden `adops assistant-run` command that runs one Assistant run and leaves a secret-free status file at .adops/runs/<run_id>.json while holding a liveness flock, proven by in-process CLI tests
- Change MCP run and preview to Background Runs: MCP run/preview return a run id and a registered run_status tool reports running/succeeded/failed with the unchanged secret-free result, which the updated Skills poll — proven by rewritten test_mcp_server.py and test_assistant_skills.py tests
- Prove slow dev runs with headless Claude: A new 'Recorded trials' row and recipe in docs/playbooks/try-the-assistant.md showing a headless session ran a slow dev Pipeline through run and run_status to a final result

## Alignment Preview

- Concerns raised (5): the secret filter covered CLI and Server runs (fixed: Assistant runs only); the demo shares one Postgres password across Environments (user chose to document it, not change the demo); External Access off is proven on the plain starter, not the Postgres demo (accepted); Skills belonged with the MCP change (merged, so 6 phases); `.adops/runs/` would grow forever (fixed: newest 20 finished files kept).
- One preview round, no redirect. One follow-up question: a demo rename alone would not separate passwords, so the user chose "document the limit".

## Quality Gate

- Path: full. One critic pass: 0 blockers, 2 majors, 9 minors.
- Healed (by orchestrator patch, no healer call): **yagni-scope**, where pruning contradicted the deferred list; the stale out-of-scope line was removed (the user approved pruning) and a "never prune a running file" check was added. **grounded-in-discovery**, where `run_command.py` and its test were missing from phase 4's files.
- Minors fixed: phase 1 goal wording, phase 2 inputs name the keyword source, phase 4 small-slice rationale, phase 6 run-call count uses `jq`, Required Materials added, success-criteria wording.
- Accepted debt: phase 5 bundles run/run_status with the Skills (user choice), and phase 4's file count is 9.
- Verification call: not needed (no blockers). Verdict: **passed**.

## Cost

Agent calls: 6 (Stage 1, Discovery, Stage 3, preview concerns, Stage 4, critic) against a budget of 8–10. Stage 3.5 was skipped (nothing deferred for size), and the heal was a direct patch.

## Full analysis

**Domain shape:** business — The objective is about DataOps rules a data engineer recognizes: the Assistant may act only in dev/Branch Environments and must never reach stage/prod data or secrets, Runs are long-lived work the Assistant tracks, and a busy Warehouse refuses checks.

| Term | Meaning |
|---|---|
| Assistant | The user's Claude Code agent operating the Project only through the adops MCP server and Skills, and only in dev and Branch Environments. |
| Environment | A named target of a run (dev, stage, prod, or a Branch Environment) with its own Warehouse, Sources, targets and Secret References in adops.yaml. |
| Secret Reference | An adops.yaml pointer to an env-var/.env name whose value is a secret; a run exposes only its own Environment's values to dbt. |
| Background Run | A dev or Branch run or Preview that MCP run/preview start as a separate `adops run` subprocess, returning a run id at once. |
| Run Status | The state of a Background Run (running, succeeded, failed) and its final secret-free result, read by run_status from the Run Log and a status file under .adops/. |
| Run Log | The cleaned, secret-free log a CLI or MCP run writes to .adops/logs/<env>/<run>.log. |
| Warehouse Lock | The per-Warehouse lock (flock on <duckdb file>.lock, Postgres advisory keys); MCP tries it once and replies 'busy, try again later'; read-only DuckDB checks now take it too. |
| External Access | DuckDB's enable_external_access setting, turned off for Assistant dbt runs so model SQL cannot ATTACH another DuckDB file or database. |

**Assumptions**

- confirmed: dev-safety scope = (a) a test proves dbt/profiles.yml is ignored, closing open blocker h9 #1; (b) dev and Branch runs get only that Environment's own secret values in the process environment, so no other Environment's secret is reachable through dbt env_var(); (c) Assistant DuckDB dbt runs get DuckDB external access turned off, so ATTACH of another file or database fails. No text scanning of dbt/ files.
- confirmed: MCP run and preview start the run and return a run id at once; a new run_status MCP tool reports progress and the final result. Supersedes decisions.md h9 'MCP tools are synchronous functions (FastMCP runs them one at a time)' for run/preview only; every other MCP tool stays synchronous.
- confirmed: the started run lives in a separate process (MCP spawns an `adops run` subprocess), not a thread, because run_project swaps os.environ. Status comes from its Run Log plus a small status file under .adops/.
- confirmed: read-only DuckDB checks (MCP test-connection, accept-schema on non-dev Environments) try the Warehouse lock once and reply 'warehouse busy, try again later', never a raw DuckDB error. Supersedes h11 'test-connection ... read-only DuckDB, no lock'.
- confirmed: the h20 'validate refuses a stage/prod DuckDB path outside .adops/' check is out of scope.
- confirmed: proof is unit tests under the 100% line+branch coverage gate plus one headless Claude Code try of a slow dev Pipeline in the demo Project. No new Docker e2e case.
- A Branch Environment's own secrets are the stage Warehouse Secret Reference (and stage Sources/targets a Branch run legitimately uses), because Branch schemas live in stage's Warehouse; stripping removes prod's and other named Environments' values, not the stage values a Branch needs.
- Secret stripping applies to values whatever their source (.env and the inherited parent environment). Non-secret variables (PATH, HOME, DAGSTER_HOME, dbt/dlt config) are kept. 'Other Environment's secret' = a variable named by another Environment's Secret Reference and not named by this Environment's.
- The subprocess carries MCP-only behaviour (single-try locks, external access off, run id, status file) through an internal CLI flag or entry point kept out of user docs; the MCP server still runs the guards in-process before spawning, so refusals stay instant.
- DuckDB external access off applies only to Assistant (MCP dev/Branch) dbt runs; CLI and stage/prod Server runs keep today's behaviour.
- Postgres has no ATTACH equivalent in plain dbt SQL that this horizon must block; dblink/postgres_fdw are out of scope.
- The run id is a fresh unique token (e.g. the Run Log name); the status file is written atomically, holds no secret, and lives under .adops/, which edit/read/list_files already refuse.
- The design does not rely on any particular client timeout value.

**Risks**

- Turning DuckDB external access off also blocks read_csv/read_parquet of local files, extension install/load, and possibly dbt-duckdb features (seeds, external materializations, attach/plugins settings). The demo dev Pipeline must be re-proved under it; a user model that reads a local CSV will start failing in Assistant runs only.
- dbt-duckdb applies its own settings at connection open; the setting must be applied so dbt-duckdb's setup still works but user SQL cannot turn it back on (enable_external_access cannot be re-enabled once false).
- Stripping secrets can break dlt or dbt when two Environments share one variable name; rule: a name used by this Environment stays. A shared name therefore leaks by design — record as a known limitation.
- The parent environment of the MCP server may hold stage/prod secrets; the subprocess must start with a filtered env, not an inherited one.
- A detached subprocess can be orphaned or killed; run_status must report a dead process with a stale 'running' status as failed, not running forever (compare the h25/h26 killed-CLI-run-STARTED bug).
- Concurrent background runs: the subprocess must take the locks itself with a single try, not rely on the MCP pre-check, or a race opens between check and spawn; a busy result must surface through run_status.
- The status file and run_status replies are a new leak surface; they must keep today's redaction (assert_no_secret, Preview keys/column names only).
- Taking the DuckDB flock in read-only checks must hold it only for open/close so it does not lengthen writers' waits.
- A DuckDB file held by a process outside adops' .lock (user's duckdb CLI, DBeaver) still raises 'Could not set lock on file'; that DuckDB error should also map to the same busy reply.
- Changing run/preview to return a run id breaks existing Skill text; Skills must change in the same horizon or the Assistant will treat 'started' as 'passed'.
- The 100% coverage gate on spawning, liveness and polling needs injected seams (a launcher, a clock); real-process tests can be flaky.
- Conflicts with decisions h9 'MCP tools are synchronous' and h11 'test-connection no lock' are superseded by confirmed user choices; h9 'MCP runs try the Warehouse lock once', h10 'accept_schema dev only, no lock' and h24 'MCP checks the dbt Lock once' still bind inside the subprocess.
- The headless Claude Code proof depends on client behaviour and cost; the trial must check the transcript for a run then run_status sequence and a final result.
- Proof covers macOS only; Linux flock behaviour is assumed from existing Warehouse lock tests.
