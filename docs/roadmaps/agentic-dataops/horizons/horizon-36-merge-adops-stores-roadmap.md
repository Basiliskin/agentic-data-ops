# Horizon 36 — Move the five adops-schema stores into one module

## Executive Summary

**🎯 What are we trying to achieve?** adops keeps its own bookkeeping (Step fingerprints, Deploy State, Load Records, freshness alerts, schema snapshots) in six tables in each Environment's `adops` schema. Today five separate store modules read and write those tables. This round moves them into one module, `src/adops/infrastructure/adops_store.py`: a shared core plus one small facade class per role, keeping today's class names. Tables, interfaces, test fakes and everything users see stay exactly as they are.

**🧠 Why does this change need to happen?** Each of the five modules repeats the same connection opening, table-exists check and error wrapping, and the Environment Warehouse builds each one separately. One class cannot serve all seven store interfaces because their method names clash (four different `load` methods), so the merge is one module with a shared core and five facades. The snapshot store follows different rules (warehouse passed per call, Branch schema, read-only mode, errors passed through) and is moved last, on its own.

**At a glance**
- Phases: 4
- Complexity: Medium (pure move, but ~120 store tests and ~20 importers change paths)
- Main risk: a facade quietly changes which schema, connection or error type it uses (for example Branch freshness moving to `br_<branch>__adops`, or snapshot errors being wrapped)
- Quality target: unit tests at 100% line+branch on DuckDB and Postgres, local Docker e2e `test_server and duckdb` after each phase, both CI e2e jobs green
- Testing focus: test-name parity per moved file, error contracts, schema per facade, read-only path, which tables each write creates, empty grep for old module paths

## Implementation plan
### Order of work
```
Phase 1 — Move project file reader into its own module
        ↓  (the fingerprint module can only be deleted once ProjectTree has moved out)
Phase 2 — Add adops store with fingerprint and Deploy State
        ↓  (reuses the shared core built in Phase 2)
Phase 3 — Move load history and freshness into adops store
        ↓  (last of the five; also carries the whole-task done checks)
Phase 4 — Move schema snapshot store into adops store
```
```mermaid
graph TD
  P0["Move project file reader into its own module (move-project-tree)"]
  P1["Add adops store with fingerprint and Deploy State (adops-store-core-fingerprints-deploy-state)"]
  P2["Move load history and freshness into adops store (adops-store-load-history-freshness)"]
  P3["Move schema snapshot store into adops store (adops-store-snapshots)"]
  P0 --> P1
  P1 --> P2
  P2 --> P3
```

### Phase 1 — Move project file reader into its own module
Technical ID: `move-project-tree` · project file reading · infrastructure · small

**Goal** — ProjectTree (the reader that loads a Pipeline's project files so Step fingerprints can be computed) moves out of src/adops/infrastructure/step_fingerprint_store.py into a new src/adops/infrastructure/project_tree.py, unchanged in behaviour, and every importer uses the new path.

**Why** — A later phase deletes step_fingerprint_store.py, so ProjectTree needs a home first. It reads files from disk, not the Warehouse's adops schema (the per-Environment schema holding adops' own bookkeeping tables), so it is a separate subsystem and gets its own small phase.

**Changes**
- Create src/adops/infrastructure/project_tree.py and move ProjectTree, read_project_tree, _is_generated, GENERATED_DIRS and GENERATED_SUFFIXES into it unchanged; step_fingerprint_store.py keeps only WarehouseFingerprintStore and its table code.
- Move the 5 ProjectTree tests (test_step_fingerprint_store.py ~370-427) unchanged into tests/unit/infrastructure/test_project_tree.py.
- Change imports in run_command.py:60, environment_warehouse.py:62, tests/unit/interface/test_run_command.py:67, tests/unit/interface/conftest.py:14, tests/e2e/test_server.py:48 and the python heredoc at scripts/soak/faults.sh:507 to adops.infrastructure.project_tree; no re-export at the old path.
- Test-name parity: `def test_` count across test_step_fingerprint_store.py + test_project_tree.py equals the pre-move count of test_step_fingerprint_store.py (28).
- Run `uv run pytest tests/unit --cov` with ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres, `uv run ruff check`, and local Docker e2e `uv run pytest tests/e2e -m e2e -k "test_server and duckdb"`.

**Files / areas**
- src/adops/infrastructure/project_tree.py (new)
- src/adops/infrastructure/step_fingerprint_store.py
- src/adops/interface/run_command.py
- src/adops/infrastructure/environment_warehouse.py
- tests/unit/infrastructure/test_project_tree.py (new)
- tests/unit/infrastructure/test_step_fingerprint_store.py
- tests/unit/interface/test_run_command.py
- tests/unit/interface/conftest.py
- tests/e2e/test_server.py
- scripts/soak/faults.sh

**How to verify**
- **ProjectTree moved with no behaviour change** — `git diff -M HEAD -- src/adops/infrastructure/` shows the bodies of ProjectTree, read_project_tree and _is_generated unchanged; only their file and import lines differ.
- **Every ProjectTree importer uses the new path, including the soak script** — `grep -rn 'step_fingerprint_store import.*\(ProjectTree\|read_project_tree\)' src tests scripts` prints nothing.
- **Test count and names preserved across the split** — `grep -c 'def test_' tests/unit/infrastructure/test_step_fingerprint_store.py tests/unit/infrastructure/test_project_tree.py` prints 23 and 5.

**Done when** — src/adops/infrastructure/project_tree.py holds ProjectTree with its 5 tests in tests/unit/infrastructure/test_project_tree.py, and no file in src, tests or scripts imports ProjectTree from step_fingerprint_store. Every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**
- g1: moved tests keep the new module at 100% line+branch; no pragmas
- g2: ruff import sorting re-checked in every touched file
- g7: tests/e2e/test_server.py import changed; local 'test_server and duckdb' e2e run
- g11: no new pytest markers

<details><summary>Reference — full rubric</summary>

#### ProjectTree moved with no behaviour change (`project-tree-moved-verbatim`, minScore 8)
ProjectTree, read_project_tree, _is_generated, GENERATED_DIRS and GENERATED_SUFFIXES live in src/adops/infrastructure/project_tree.py with the same bodies and values they had in step_fingerprint_store.py, and step_fingerprint_store.py keeps none of them. 10 = the moved code is a pure cut-and-paste (only imports differ) and project_tree.py imports nothing Warehouse-related; 8 = moved intact with harmless import or docstring reordering; below 7 = any value or rule changed.

Pass criteria:
- `git diff -M HEAD -- src/adops/infrastructure/` shows the bodies of ProjectTree, read_project_tree and _is_generated unchanged; only their file and import lines differ.
- src/adops/infrastructure/project_tree.py defines GENERATED_DIRS = frozenset({"target", "logs", "dbt_packages", ".adops"}) and GENERATED_SUFFIXES = (".pyc",) exactly.
- `grep -n 'ProjectTree\|read_project_tree\|GENERATED_\|_is_generated' src/adops/infrastructure/step_fingerprint_store.py` prints nothing (no re-export, no leftover helper).
- `grep -n 'dlt\|warehouse_schemas\|scratch_client\|WarehouseUnreachable' src/adops/infrastructure/project_tree.py` prints nothing: the file reader does not depend on Warehouse code.
- `uv run python -c "from adops.application.ports import ProjectFiles; from adops.infrastructure.project_tree import ProjectTree; from pathlib import Path; assert isinstance(ProjectTree(Path('.')), ProjectFiles)"` exits 0.
Failure examples:
- step_fingerprint_store.py keeps `from adops.infrastructure.project_tree import ProjectTree` as a convenience re-export, so old imports keep working and the later phase that deletes the file breaks importers it never saw.
- While moving, GENERATED_DIRS gains '__pycache__' or the suffix check is 'tidied' into Path.suffix, silently changing which files feed Step fingerprints and so forcing full redeploys.
- project_tree.py copies the whole import block from step_fingerprint_store.py, so it imports dlt and scratch_client it does not use (ruff F401 may be suppressed or missed for re-exported names).

#### Every ProjectTree importer uses the new path, including the soak script (`every-importer-switched`, minScore 8)
No file in src, tests or scripts imports ProjectTree or read_project_tree from step_fingerprint_store, including code ruff and pytest never load (the python heredoc in scripts/soak/faults.sh). 10 = grep empty and the faults.sh heredoc's import is proven to resolve; 8 = grep empty; below 7 = any old-path import remains.

Pass criteria:
- `grep -rn 'step_fingerprint_store import.*\(ProjectTree\|read_project_tree\)' src tests scripts` prints nothing.
- `grep -n 'from adops.infrastructure.project_tree import ProjectTree' scripts/soak/faults.sh src/adops/interface/run_command.py src/adops/infrastructure/environment_warehouse.py tests/unit/interface/conftest.py tests/unit/interface/test_run_command.py tests/e2e/test_server.py` lists all six files.
- `bash -n scripts/soak/faults.sh` exits 0 and the import line in its heredoc, run alone with `uv run python -c '<that line>'`, exits 0.
- environment_warehouse.py still imports WarehouseFingerprintStore from step_fingerprint_store in this phase (only ProjectTree moved).
Failure examples:
- All Python importers are switched and the unit suite is green, but scripts/soak/faults.sh line ~507 still says `from adops.infrastructure.step_fingerprint_store import ProjectTree`; nothing in CI runs it, so the next soak fault-injection run dies with ImportError.
- tests/e2e/test_server.py splits its import into two lines but keeps ProjectTree on the old one; the Docker e2e catches it only after a 15-minute run.

#### Test count and names preserved across the split (`project-tree-test-parity`, minScore 8)
The 28 tests that lived in tests/unit/infrastructure/test_step_fingerprint_store.py are now split 23 + 5 between that file and tests/unit/infrastructure/test_project_tree.py, with identical names and assertions. 10 = sorted `def test_` names before and after are identical and the moved tests' bodies are unchanged; 8 = counts and names match with small fixture-import edits; below 7 = a test lost, merged or renamed.

Pass criteria:
- `grep -c 'def test_' tests/unit/infrastructure/test_step_fingerprint_store.py tests/unit/infrastructure/test_project_tree.py` prints 23 and 5.
- The sorted list of `def test_` names across both files equals `git show HEAD:tests/unit/infrastructure/test_step_fingerprint_store.py | grep -o 'def test_[a-z0-9_]*' | sort`.
- tests/unit/infrastructure/test_project_tree.py imports ProjectTree and read_project_tree from adops.infrastructure.project_tree, not from step_fingerprint_store.
- `uv run pytest tests/unit/infrastructure/test_project_tree.py --cov=adops.infrastructure.project_tree --cov-branch --cov-report=term-missing` shows project_tree.py at 100% on its own tests.
Failure examples:
- The test checking that ProjectTree satisfies the ProjectFiles port is left behind in test_step_fingerprint_store.py, so counts read 24 + 4 and the new module's coverage depends on the old test file.
- Two of the read_project_tree tests are folded into one parametrized test while moving; the total `def test_` count drops to 27 and the parity check fails.

Healer hint: If the parity or grep check fails, the usual cause is the faults.sh heredoc or the ProjectFiles-port test left in the old file; move or re-point that one line rather than adding a re-export.
</details>

### Phase 2 — Add adops store with fingerprint and Deploy State
Technical ID: `adops-store-core-fingerprints-deploy-state` · adops-schema stores · infrastructure · medium

**Goal** — Create src/adops/infrastructure/adops_store.py with a shared core (open-per-call scratch client, schema choice, one _table_exists(client, table), one helper that turns any error into a bare WarehouseUnreachable, per-table SQL helpers) and its first two facades (small classes each serving one Store Protocol): WarehouseFingerprintStore (StepFingerprintStore over _adops_step_fingerprints) and WarehouseDeployStateStore (DeployStateStore over _adops_deploy_state). Delete step_fingerprint_store.py and deploy_state_store.py and switch every importer.

**Why** — Five store modules repeat the same connection, table-exists and error-wrapping code. One class cannot serve all seven Store Protocols because method names collide (load, save, forget, clear), so one module with a shared core and one facade per Protocol removes the repetition and keeps every Protocol intact. Fingerprints and Deploy State go first: same shape, server-rollback clears both, and one existing test checks clearing one leaves the other alone.

**Changes**
- Write the shared core in adops_store.py: a new warehouse_schemas.scratch_client per public call (never cached), DEFAULT_LAYOUT.adops, each facade's existing scratch pipeline name, one _table_exists(client, table), one _in_warehouse helper catching every Exception and raising bare WarehouseUnreachable(); each write lazily creates only its own table via create_adops_tables.
- Add WarehouseFingerprintStore (same class name and ctor as today), ctor (project, warehouse_kind, warehouse, *, environment), methods load/save/forget/clear; keep saved_order=max+1 upsert and {} for a missing table; export FINGERPRINT_TABLE and FINGERPRINT_COLUMNS.
- Add WarehouseDeployStateStore, same ctor, methods load/save_seen_records/save_marker/clear; save_marker keeps DELETE+INSERT in its own begin_transaction; no transaction spans two tables.
- Change environment_warehouse.py for_run/for_repair to build the new facades; keep _StageFingerprints (no-op writes on a Branch, reads stage's adops), deploy_state None for a Branch, stage lock environment for fingerprints; re-type wrappers to the facade classes.
- Create test package tests/unit/infrastructure/adops_store/ with shared DuckDbWarehouse/Warehouses/assert_holds_no_driver_text/failing_statement helpers in its conftest.py; move every fingerprint and Deploy State test (incl. the cross-store clear test and the string patches of '_save'/'_save_marker', now pointing at adops_store) into one file per facade on real DuckDB and Postgres.
- Point test_environment_warehouse.py built() constructor checks, test_warehouse_schemas.py STORE_WRITES, test_rollback_command.py stores() fixture and tests/e2e/test_server.py FINGERPRINT_TABLE at adops_store; no shims.
- Test-name parity: `def test_` count across the two new files equals the count in the two deleted files (23 + 22).
- Run `uv run pytest tests/unit --cov` (100%, DSN set), `uv run ruff check`, local Docker e2e `uv run pytest tests/e2e -m e2e -k "test_server and duckdb"`.

**Files / areas**
- src/adops/infrastructure/adops_store.py (new)
- src/adops/infrastructure/step_fingerprint_store.py (deleted)
- src/adops/infrastructure/deploy_state_store.py (deleted)
- src/adops/infrastructure/environment_warehouse.py
- tests/unit/infrastructure/adops_store/ (new: conftest.py, test_adops_store_fingerprints.py, test_adops_store_deploy_state.py)
- tests/unit/infrastructure/test_step_fingerprint_store.py + test_deploy_state_store.py (deleted)
- tests/unit/infrastructure/test_environment_warehouse.py, test_warehouse_schemas.py, tests/unit/interface/test_rollback_command.py, tests/e2e/test_server.py
- tests/unit/infrastructure/test_deploy_state_store.py (deleted by this phase; its 22 tests (and its import of WarehouseFingerprintStore from step_fingerprint_store) move to tests/unit/infrastructure/adops_store/test_adops_store_deploy_state.py)
- tests/unit/infrastructure/test_warehouse_schemas.py (imports deploy_state_store and step_fingerprint_store modules and WarehouseFingerprintStore/WarehouseDeployStateStore (lines 23-44) and uses them in STORE_WRITES (lines 397-399); must point at adops_store)
- tests/unit/interface/test_rollback_command.py (imports WarehouseDeployStateStore (line 18) and WarehouseFingerprintStore (line 21) from the deleted modules for its stores() fixture)

**How to verify**
- **Bare WarehouseUnreachable from every fingerprint and Deploy State call** — src/adops/infrastructure/adops_store.py has exactly one function or method that contains `except Exception` for these two facades, and it ends in a bare `raise WarehouseUnreachable()` outside the except block (no `from exc`, no `from None`).
- **One fresh connection per call, in the Environment's own adops schema** — `grep -n 'scratch_client(' src/adops/infrastructure/adops_store.py` shows the call only inside the shared core, passed the facade's pipeline name, `DEFAULT_LAYOUT.adops` and `environment=`.
- **Each write creates only its own table and keeps its transaction** — tests/unit/infrastructure/test_warehouse_schemas.py STORE_WRITES points at adops_store for 'step_fingerprint' and 'deploy_state' and still lists only [FINGERPRINT_TABLE] and [DEPLOY_STATE_TABLE] respectively; its parametrized test passes.
- **Shared core really shared; two old modules deleted with no shim** — `grep -c 'def _table_exists' src/adops/infrastructure/adops_store.py` prints 1, and that function takes the table name as a parameter.
- **45 tests moved, one file per facade, both engines** — `grep -c 'def test_' tests/unit/infrastructure/adops_store/test_adops_store_fingerprints.py tests/unit/infrastructure/adops_store/test_adops_store_deploy_state.py` prints 23 and 22.

**Done when** — src/adops/infrastructure/adops_store.py (shared core + WarehouseFingerprintStore + WarehouseDeployStateStore) replaces step_fingerprint_store.py and deploy_state_store.py, with its tests in tests/unit/infrastructure/adops_store/ at the same test count as the deleted files and 100% line+branch. Every check under *How to verify* passes its bar.

**Depends on** — Move project file reader into its own module

**Guards**
- g1: every branch of the core and two facades covered on DuckDB and Postgres; Postgres fixture still fails without the DSN; no pragmas
- g2: ruff clean
- g3: src/adops/application/ untouched; no combined Protocol added
- g7: tests/e2e/test_server.py FINGERPRINT_TABLE import changed; local 'test_server and duckdb' e2e run
- g11: no new markers

<details><summary>Reference — full rubric</summary>

#### Bare WarehouseUnreachable from every fingerprint and Deploy State call (`unreachable-contract-kept`, minScore 8)
Every public method of WarehouseFingerprintStore (load, save, forget, clear) and WarehouseDeployStateStore (load, save_seen_records, save_marker, clear) turns any failure into WarehouseUnreachable() raised outside the except block, carrying no driver text, __cause__ or __context__. 10 = one core helper does this for all eight methods and a test drives each method through it on DuckDB and Postgres; 8 = contract kept and tested per facade; below 7 = any method lets a driver error or chained context through.

Pass criteria:
- src/adops/infrastructure/adops_store.py has exactly one function or method that contains `except Exception` for these two facades, and it ends in a bare `raise WarehouseUnreachable()` outside the except block (no `from exc`, no `from None`).
- `grep -c 'except Exception' src/adops/infrastructure/adops_store.py` is 1 after this phase (the core helper only).
- In tests/unit/infrastructure/adops_store/, a test with an unreachable Postgres or a failing statement calls each of the eight public methods and asserts `error.__cause__ is None and error.__context__ is None` and that the password, host, port and '.duckdb' path are absent from str() and repr().
- `monkeypatch.setattr('adops.infrastructure.adops_store.<helper>', failing_statement)` in the moved tests targets helpers that exist in adops_store (monkeypatch raises if they do not); the Deploy State test that patches the save_marker helper still raises WarehouseUnreachable with no driver text.
Failure examples:
- The core helper is written as `except Exception as exc: raise WarehouseUnreachable() from None` inside the except block: str() is clean, but __context__ still holds the psycopg error with the DSN, and assert_holds_no_driver_text fails on Postgres only.
- The helper catches only `DatabaseException`, so a dlt ConfigurationError for a bad DuckDB path escapes clear() with the file path in its message.
- Per-table helpers are renamed (_save -> _save_fingerprint) but the moved test still patches 'adops.infrastructure.adops_store._save', which is later added by phase 2 for freshness, so the patch silently hits the wrong function.

#### One fresh connection per call, in the Environment's own adops schema (`connection-and-schema-choice`, minScore 8)
Each public call opens a new warehouse_schemas.scratch_client with the facade's existing scratch pipeline name ('adops_step_fingerprints' or 'adops_deploy_state'), DEFAULT_LAYOUT.adops as the schema and the facade's environment, and closes it before returning; no client or destination is kept on self. 10 = a test records scratch_client calls and pins name, schema and environment per facade, and a second call opens a second client; 8 = behaviour kept but only covered indirectly; below 7 = a cached client or a layout-dependent schema.

Pass criteria:
- `grep -n 'scratch_client(' src/adops/infrastructure/adops_store.py` shows the call only inside the shared core, passed the facade's pipeline name, `DEFAULT_LAYOUT.adops` and `environment=`.
- `grep -n '"adops_step_fingerprints"\|"adops_deploy_state"' src/adops/infrastructure/adops_store.py` finds both names.
- No facade __init__ calls scratch_client or warehouse_destination (checked by reading both constructors: they only store project, warehouse_kind, warehouse and environment).
- src/adops/infrastructure/environment_warehouse.py still builds WarehouseFingerprintStore with `environment=self._lock_environment` (stage for a Branch), wraps it in _StageFingerprints on a Branch, and returns None from _deploy_state on a Branch; tests/unit/infrastructure/test_environment_warehouse.py test_a_branch_run_hands_out_no_deploy_state_or_load_records passes unchanged.
Failure examples:
- The core opens the client once in __init__ 'to save connects'; a long Server process then holds a DuckDB file handle between runs and the next run's writer lock waits forever.
- The core takes `layout` as a parameter so snapshots can share it later, and environment_warehouse passes the Branch layout to fingerprints, so a Branch run reads br_<branch>__adops instead of stage's adops and redeploys every Step.

#### Each write creates only its own table and keeps its transaction (`writes-and-transactions`, minScore 8)
save on fingerprints creates only _adops_step_fingerprints (upsert with saved_order = max+1); Deploy State writes create only _adops_deploy_state; save_marker does DELETE+INSERT in one begin_transaction and save_seen_records keeps its transaction; reads, forget and clear on a missing table return empty results without creating anything. 10 = all of this pinned by tests on DuckDB and Postgres, including the cross-store clear test; 8 = kept, covered on one engine for some branches; below 7 = a write creates another store's table or a transaction is split or widened across tables.

Pass criteria:
- tests/unit/infrastructure/test_warehouse_schemas.py STORE_WRITES points at adops_store for 'step_fingerprint' and 'deploy_state' and still lists only [FINGERPRINT_TABLE] and [DEPLOY_STATE_TABLE] respectively; its parametrized test passes.
- adops_store.py calls create_adops_tables with a one-table mapping for each write (`{FINGERPRINT_TABLE: FINGERPRINT_COLUMNS}` or `{DEPLOY_STATE_TABLE: DEPLOY_STATE_COLUMNS}`), never a mapping of several tables.
- The fingerprint upsert SQL still contains `coalesce(max(saved_order), 0) + 1` and `ON CONFLICT (pipeline, step) DO UPDATE`.
- The save_marker helper wraps its DELETE and INSERT in a single `with client.begin_transaction():` and no begin_transaction block touches both _adops_step_fingerprints and _adops_deploy_state.
- The cross-store test (clearing Deploy State leaves fingerprints, and vice versa) exists in the new package and passes on DuckDB and Postgres.
Failure examples:
- The shared core 'creates the adops schema once' by calling create_adops_tables with all six tables on first write; existing 0.8.x Warehouses gain empty freshness and snapshot tables on a fingerprint save, and test_warehouse_schemas STORE_WRITES fails.
- save_marker's DELETE moves into the core's open step and the INSERT runs after, outside the transaction, so a failed INSERT loses the marker (the 'earlier marker survives' test catches it only on Postgres).
- load() on a fresh Warehouse goes through the write path and creates _adops_deploy_state, breaking the 'reads create nothing' expectation of read-only callers.

#### Shared core really shared; two old modules deleted with no shim (`core-shared-and-old-modules-gone`, minScore 8)
adops_store.py holds one _table_exists(client, table) and one error helper used by both facades; step_fingerprint_store.py and deploy_state_store.py are deleted and nothing imports them. 10 = facades are thin (each method one line into the core) and grep is empty; 8 = shared core with minor duplication in facade bodies; below 7 = a second _table_exists or try/except copy, or an old module path still importable.

Pass criteria:
- `grep -c 'def _table_exists' src/adops/infrastructure/adops_store.py` prints 1, and that function takes the table name as a parameter.
- `test ! -e src/adops/infrastructure/step_fingerprint_store.py && test ! -e src/adops/infrastructure/deploy_state_store.py` succeeds.
- `grep -rn 'step_fingerprint_store\|deploy_state_store' src tests scripts` prints nothing (tests renamed to the adops_store package).
- `uv run python -c 'import adops.infrastructure.step_fingerprint_store'` fails with ModuleNotFoundError.
- `git diff HEAD --stat -- src/adops/application tests/unit/application` is empty.
Failure examples:
- The fingerprint facade's _table_exists filters information_schema by schema while the deploy-state copy does not; both are kept 'to be safe', so the merge removes no duplication and the next phase copies a third variant.
- step_fingerprint_store.py is left as `from adops.infrastructure.adops_store import *` 'for compatibility'; grep over src stays non-empty and phase 3's final grep fails.

#### 45 tests moved, one file per facade, both engines (`fingerprint-deploy-test-parity`, minScore 8)
The 23 fingerprint and 22 Deploy State tests live in tests/unit/infrastructure/adops_store/test_adops_store_fingerprints.py and test_adops_store_deploy_state.py with the same names, still parametrized over real DuckDB and real Postgres via the package conftest.py. 10 = sorted names identical to the deleted files and the Postgres fixture still fails loudly without ADOPS_TEST_POSTGRES_DSN; 8 = counts and names match; below 7 = a test lost or a Postgres case dropped.

Pass criteria:
- `grep -c 'def test_' tests/unit/infrastructure/adops_store/test_adops_store_fingerprints.py tests/unit/infrastructure/adops_store/test_adops_store_deploy_state.py` prints 23 and 22.
- Sorted `def test_` names across the two new files equal those from `git show HEAD:tests/unit/infrastructure/test_step_fingerprint_store.py` (minus the 5 already in test_project_tree.py) plus `git show HEAD:tests/unit/infrastructure/test_deploy_state_store.py`.
- tests/unit/infrastructure/adops_store/conftest.py defines DuckDbWarehouse, Warehouses, assert_holds_no_driver_text and failing_statement once; neither new test file redefines them.
- `env -u ADOPS_TEST_POSTGRES_DSN uv run pytest tests/unit/infrastructure/adops_store -q` reports failures or errors for the Postgres cases (not skips).
Failure examples:
- The package conftest's warehouses fixture is parametrized only with 'duckdb' while the Postgres parametrization is lost in the move; counts match and coverage stays 100% because the DuckDB path covers every line, but Postgres behaviour is no longer tested.
- A tests/unit/infrastructure/adops_store/__init__.py is added, which changes conftest import resolution so `from conftest import PostgresWarehouse` picks the wrong conftest.

Healer hint: The likeliest failure is the shared core growing too eager (creating all tables, caching a client, or wrapping with `from None`); keep the core to open-per-call + one-table create + bare raise outside the except block, and let test_warehouse_schemas STORE_WRITES and assert_holds_no_driver_text tell you.
</details>

### Phase 3 — Move load history and freshness into adops store
Technical ID: `adops-store-load-history-freshness` · adops-schema stores · infrastructure · medium

**Goal** — Add two facades to adops_store.py: WarehouseLoadHistoryStore (LoadHistory + LoadBaselineReader over _adops_load_history) and WarehouseFreshnessStore (AlertedStateStore + LastLoadedReader over _adops_freshness_state plus reads of _adops_load_history), both on the shared core; delete load_history_store.py and freshness_state_store.py and switch every importer.

**Why** — These two belong together: the freshness store reads the load-history table and imports its table name, and freshness tests seed data through the load-history store. They share phase 1's connection and error rules, so they reuse the core unchanged.

**Changes**
- Add WarehouseLoadHistoryStore, ctor (project, warehouse_kind, warehouse, *, environment), methods record/recent_loaded_rows; record keeps one transaction and the ADDED_COLUMNS={'is_backfill':'BOOLEAN'} create path; recent_loaded_rows keeps table_columns() tolerance of missing table/column and filters by own environment; errors become bare WarehouseUnreachable; export LOAD_HISTORY_TABLE.
- Add WarehouseFreshnessStore, same ctor, methods last_loaded/load/save/forget; UTC-normalised datetimes; one connection per call; uses the core's single _table_exists.
- In environment_warehouse.py keep load_history and load_baseline as the same WarehouseLoadHistoryStore only for stage/prod, else None; keep a module-level freshness construction seam with call shape (project, kind, warehouse, *, environment) so FakeFreshnessStore.build in frozen tests/unit/application/fakes.py still fits; keep _TryLockFreshness re-typed to the facade.
- Keep the class name WarehouseFreshnessStore at module level in environment_warehouse so tests/unit/interface/test_server.py:893 still patches the same attribute; point test_run_command.py:65, tests/e2e/test_server.py:45 and scripts/soak/check_invariants.py:50 at adops_store.LOAD_HISTORY_TABLE; update test_environment_warehouse.py built() checks and test_warehouse_schemas.py STORE_WRITES (each write still creates only its own table); no shims.
- Move the 17 load-history tests (incl. multi-process attach and added-column races) and 13 freshness tests into one file per facade under tests/unit/infrastructure/adops_store/ using the shared conftest; `def test_` count equals 30.
- Run `uv run pytest tests/unit --cov` (100%, DSN set), `uv run ruff check`, local Docker e2e `uv run pytest tests/e2e -m e2e -k "test_server and duckdb"`.

**Files / areas**
- src/adops/infrastructure/adops_store.py
- src/adops/infrastructure/load_history_store.py + freshness_state_store.py (deleted)
- src/adops/infrastructure/environment_warehouse.py
- tests/unit/infrastructure/adops_store/ (new test_adops_store_load_history.py, test_adops_store_freshness.py)
- tests/unit/infrastructure/test_load_history_store.py + test_freshness_state_store.py (deleted)
- tests/unit/infrastructure/test_environment_warehouse.py, test_warehouse_schemas.py, tests/unit/interface/test_run_command.py, tests/unit/interface/test_server.py
- tests/e2e/test_server.py, scripts/soak/check_invariants.py
- src/adops/infrastructure/freshness_state_store.py (deleted by this phase; its WarehouseFreshnessStore moves into adops_store.py)
- tests/unit/infrastructure/test_freshness_state_store.py (deleted by this phase; its 13 tests move to tests/unit/infrastructure/adops_store/test_adops_store_freshness.py)
- tests/unit/infrastructure/test_warehouse_schemas.py (imports freshness_state_store and load_history_store modules and their classes/table constants (lines 24-36) and lists them in STORE_WRITES (lines 398, 405))
- tests/unit/interface/test_server.py (patches environment_warehouse.WarehouseFreshnessStore by name (line 893); must still pass unchanged, so it is part of this phase's verification)

**How to verify**
- **Load history keeps its upgrade path, transaction and filters** — adops_store.py defines `ADDED_COLUMNS = {"is_backfill": "BOOLEAN"}` (or the same mapping under the load-history section) and the record path passes it to create_adops_tables.
- **Freshness store reads load history without writing and keeps UTC** — In adops_store.py, the freshness last_loaded helper checks the load-history table with the core's _table_exists before selecting and contains no create_adops_tables call.
- **Environment Warehouse seam still fits the frozen fakes** — `git diff HEAD -- tests/unit/application/fakes.py src/adops/application` prints nothing.
- **Every LOAD_HISTORY_TABLE consumer moved, including the soak checker** — `grep -rn 'load_history_store\|freshness_state_store' src tests scripts` prints nothing.
- **30 tests moved onto the shared conftest** — `grep -c 'def test_' tests/unit/infrastructure/adops_store/test_adops_store_load_history.py tests/unit/infrastructure/adops_store/test_adops_store_freshness.py` prints 17 and 13.

**Done when** — adops_store.py serves LoadHistory, LoadBaselineReader, AlertedStateStore and LastLoadedReader through WarehouseLoadHistoryStore and WarehouseFreshnessStore; load_history_store.py and freshness_state_store.py are gone and their 30 tests pass at the same count under tests/unit/infrastructure/adops_store/. Every check under *How to verify* passes its bar.

**Depends on** — Add adops store with fingerprint and Deploy State

**Guards**
- g1: added-column, missing-column, missing-table and wrap-error branches covered on DuckDB and Postgres; 100% line+branch
- g2: ruff clean
- g3: application/ untouched; fakes.py unchanged
- g7: tests/e2e/test_server.py LOAD_HISTORY_TABLE import changed; local 'test_server and duckdb' e2e run
- g11: no new markers

<details><summary>Reference — full rubric</summary>

#### Load history keeps its upgrade path, transaction and filters (`load-history-upgrade-and-filters`, minScore 8)
WarehouseLoadHistoryStore.record writes all records in one transaction and on an older table adds the is_backfill column through ADDED_COLUMNS; recent_loaded_rows returns [] on a missing table without creating it, skips the backfill filter when is_backfill is absent, filters by its own environment and outcome LOADED, and orders newest first. 10 = every one of these branches is tested on DuckDB and Postgres, including the multi-process attach and added-column race tests; 8 = all kept, a branch covered on one engine only; below 7 = any branch changed.

Pass criteria:
- adops_store.py defines `ADDED_COLUMNS = {"is_backfill": "BOOLEAN"}` (or the same mapping under the load-history section) and the record path passes it to create_adops_tables.
- The recent_loaded_rows helper uses table_columns(client, LOAD_HISTORY_TABLE), returns [] when it is empty, and appends ` AND is_backfill IS NOT TRUE` only when 'is_backfill' is in the columns.
- recent_loaded_rows never calls create_adops_tables: after `WarehouseLoadHistoryStore(...).recent_loaded_rows(...)` on a fresh DuckDB file, the file has no table named _adops_load_history.
- The record helper's inserts sit inside one `with client.begin_transaction():` block.
- The recent_loaded_rows SQL still filters `WHERE environment = %s AND pipeline = %s AND step = %s AND table_name = %s` with the facade's own environment as the first parameter.
- `grep -c 'except Exception' src/adops/infrastructure/adops_store.py` still prints the same count as after phase 1: load history and freshness route errors through the shared wrapper instead of adding their own inline except blocks.
Failure examples:
- recent_loaded_rows is routed through the shared core's _table_exists instead of table_columns, so on a 0.8.x Warehouse whose table lacks is_backfill the SQL references a missing column and the read raises WarehouseUnreachable, halting stage/prod volume checks.
- Records are inserted one per core call so each gets its own connection and transaction; a mid-batch failure leaves a partial run in _adops_load_history.

#### Freshness store reads load history without writing and keeps UTC (`freshness-reads-and-time`, minScore 8)
WarehouseFreshnessStore.last_loaded reads _adops_load_history (by the module's single LOAD_HISTORY_TABLE constant) and creates neither table; load and forget on a missing _adops_freshness_state return empty or do nothing; save creates only _adops_freshness_state; every datetime returned is UTC-aware; each method uses one connection. 10 = all pinned on both engines by the moved tests; 8 = kept with indirect coverage; below 7 = a read creates a table or returns naive/local time.

Pass criteria:
- In adops_store.py, the freshness last_loaded helper checks the load-history table with the core's _table_exists before selecting and contains no create_adops_tables call.
- Each returned datetime goes through a helper equivalent to `moment.astimezone(UTC)`, and the moved freshness tests that compare results with T0 = datetime(..., tzinfo=UTC) pass on DuckDB and Postgres.
- tests/unit/infrastructure/test_warehouse_schemas.py STORE_WRITES lists 'load_history' -> [LOAD_HISTORY_TABLE] and 'freshness_state' -> [FRESHNESS_STATE_TABLE], both pointing at adops_store, and passes.
- The freshness forget helper still returns before any SQL when the table list is empty or _adops_freshness_state is missing.
Failure examples:
- last_loaded is written with the core's write-capable open, which creates _adops_load_history on a Warehouse that has never loaded; the Server's freshness sensor then writes into prod during a read-only check.
- The _utc helper is dropped because 'the column is TIMESTAMP WITH TIME ZONE', but DuckDB returns local-offset datetimes, so alert comparisons in the Server's freshness check are off by the host's UTC offset.

#### Environment Warehouse seam still fits the frozen fakes (`server-seam-and-fakes-unchanged`, minScore 8)
src/adops/infrastructure/environment_warehouse.py keeps a module-level name WarehouseFreshnessStore called as (project, kind, warehouse, *, environment=...), so FakeFreshnessStore.build and the test_server.py patch work unchanged; load_history and load_baseline are the same WarehouseLoadHistoryStore object for stage/prod and None otherwise; tests/unit/application/fakes.py is untouched. 10 = these hold and a test asserts load_history is load_baseline; 8 = they hold; below 7 = the fake or the patch target had to change.

Pass criteria:
- `git diff HEAD -- tests/unit/application/fakes.py src/adops/application` prints nothing.
- tests/unit/interface/test_server.py still contains `monkeypatch.setattr(environment_warehouse, "WarehouseFreshnessStore", fake.build)` unchanged and its freshness tests pass.
- `grep -n 'WarehouseFreshnessStore(' src/adops/infrastructure/environment_warehouse.py` shows a call with the warehouse kind, warehouse and `environment=` keyword (no extra positional args such as a shared core object).
- environment_warehouse.py's _load_records still returns `None, None` when `self._name not in FINGERPRINT_ENVIRONMENTS` and otherwise one WarehouseLoadHistoryStore for both slots; test_load_records_are_kept_for_stage_and_prod_only passes.
Failure examples:
- environment_warehouse builds one shared core and passes it into WarehouseFreshnessStore(core, environment=...), so FakeFreshnessStore.build gets the wrong arguments and every test_server freshness test raises TypeError.
- environment_warehouse switches to `from adops.infrastructure import adops_store` and calls adops_store.WarehouseFreshnessStore, so test_server's patch of environment_warehouse.WarehouseFreshnessStore no longer takes effect and the tests hit a real Warehouse.

#### Every LOAD_HISTORY_TABLE consumer moved, including the soak checker (`load-history-constant-consumers`, minScore 8)
load_history_store.py and freshness_state_store.py are deleted, LOAD_HISTORY_TABLE is defined once in adops_store.py, and every consumer (tests/e2e/test_server.py, tests/unit/interface/test_run_command.py, scripts/soak/check_invariants.py) imports it from there. 10 = grep empty and the soak checker's import is proven to resolve; 8 = grep empty; below 7 = any consumer left on an old path.

Pass criteria:
- `grep -rn 'load_history_store\|freshness_state_store' src tests scripts` prints nothing.
- `grep -c '^LOAD_HISTORY_TABLE = "_adops_load_history"' src/adops/infrastructure/adops_store.py` prints 1 and `grep -rn '_adops_load_history' src` finds no second definition.
- `uv run python -c "import ast,sys; t=ast.parse(open('scripts/soak/check_invariants.py').read()); print([a.name for n in ast.walk(t) if isinstance(n, ast.ImportFrom) and n.module=='adops.infrastructure.adops_store' for a in n.names])"` lists LOAD_HISTORY_TABLE.
- `test ! -e src/adops/infrastructure/load_history_store.py && test ! -e src/adops/infrastructure/freshness_state_store.py` succeeds.
Failure examples:
- scripts/soak/check_invariants.py is not run by any unit test or CI job, so it is missed; the next soak's invariant check crashes with ModuleNotFoundError on adops.infrastructure.load_history_store.
- The freshness section keeps its own `LOAD_HISTORY_TABLE = '_adops_load_history'` copy instead of reusing the load-history constant, reintroducing the duplication the merge was meant to remove.

#### 30 tests moved onto the shared conftest (`load-history-freshness-test-parity`, minScore 8)
The 17 load-history and 13 freshness tests live in tests/unit/infrastructure/adops_store/test_adops_store_load_history.py and test_adops_store_freshness.py with identical names, use the package conftest helpers, and still run the multi-process attach and added-column race tests against real DuckDB and Postgres. 10 = names identical and no helper redefined; 8 = counts match with a local helper kept for a DuckDB-only case; below 7 = a test lost or a race test turned single-process.

Pass criteria:
- `grep -c 'def test_' tests/unit/infrastructure/adops_store/test_adops_store_load_history.py tests/unit/infrastructure/adops_store/test_adops_store_freshness.py` prints 17 and 13.
- Sorted `def test_` names in the two files equal those from `git show HEAD:tests/unit/infrastructure/test_load_history_store.py` and `git show HEAD:tests/unit/infrastructure/test_freshness_state_store.py`.
- `grep -n 'class DuckDbWarehouse\|def assert_holds_no_driver_text' tests/unit/infrastructure/adops_store/test_*.py` prints nothing (only the conftest defines them).
- The multi-process tests still start subprocesses (grep shows subprocess or multiprocessing use in test_adops_store_load_history.py).
Failure examples:
- Freshness tests seeded data through `from adops.infrastructure.load_history_store import WarehouseLoadHistoryStore`; they are re-pointed but the added-column race test is rewritten to run in-process 'to make it faster', so the real attach race is no longer exercised although counts match.

Healer hint: Most likely failure is the Server seam: keep environment_warehouse calling a module-level WarehouseFreshnessStore(project, kind, warehouse, environment=...) and route recent_loaded_rows through table_columns, not _table_exists.
</details>

### Phase 4 — Move schema snapshot store into adops store
Technical ID: `adops-store-snapshots` · adops-schema stores · infrastructure · medium

**Goal** — Add WarehouseSnapshotStore (SchemaSnapshotStore over _adops_schema_snapshots and _adops_applied_records) and ReadOnlySnapshotStoreError to adops_store.py, delete schema_snapshot_store.py (the last of the five old modules), switch every importer, and prove the whole move with the empty grep and green CI.

**Why** — The snapshot store works differently from the other four: it takes the warehouse on every call, uses the Branch layout (br_<branch>__adops), has a read-only mode set only by the Environment Warehouse read opening (which never creates a DuckDB lock file), and lets errors through instead of turning them into WarehouseUnreachable. It goes last and alone so those rules are checked in isolation, and as the final phase it carries the whole task's done checks.

**Changes**
- Add WarehouseSnapshotStore, ctor (project, warehouse_kind, *, environment, layout=DEFAULT_LAYOUT, read_only=False), every method takes a ResolvedWarehouse; uses layout.adops with branch_schemas=True; does NOT use the core's wrap-to-WarehouseUnreachable helper, so WarehouseBusy, WarehouseUnreachable and raw DatabaseException pass through. Move ReadOnlySnapshotStoreError (same message) into adops_store.
- Keep read-only rules: save raises ReadOnlySnapshotStoreError; reads never create tables; a missing DuckDB file reads None without being created; DuckDB opened with DuckDbCredentials(path, read_only=True); writable reads/saves create only _adops_schema_snapshots and _adops_applied_records; save keeps snapshot DELETE+INSERT and applied-record INSERTs in one begin_transaction.
- Import json and warehouse_destination at module level in adops_store so moved tests can patch 'adops.infrastructure.adops_store.json.dumps' and '...adops_store.warehouse_destination' by string path.
- In environment_warehouse.py build WarehouseSnapshotStore for for_run (read_only=False, Branch layout) and for_read (writable for dev, else _TryLockSnapshots around read_only=True); re-type the wrapper; change imports in tests/connectors/conftest.py:22, test_accept_schema_command.py:22, test_dbt_transform.py:795, test_dlt_sync.py:814, test_environment_warehouse.py:30, the built() checks and test_warehouse_schemas.py STORE_WRITES; no shims.
- Move all 40 snapshot tests (incl. DuckDB-only fixtures, temp_root tempfile patch, read-only connect recording) into test_adops_store_snapshots.py with `def test_` count 40; add one Branch test per facade in test_environment_warehouse.py pinning the schema it hits (snapshots on br_<branch>__adops; fingerprints and freshness on adops).
- Confirm `grep -rn 'step_fingerprint_store\|load_history_store\|deploy_state_store\|schema_snapshot_store\|freshness_state_store' src tests scripts` prints nothing; run `uv run pytest tests/unit --cov` (100%, DSN set), `uv run ruff check`, `uv run pytest --collect-only tests/connectors`, local Docker e2e `uv run pytest tests/e2e -m e2e -k "test_server and duckdb"`; push (after user confirmation) and wait for both CI e2e matrix jobs and the connector jobs to pass.
- Inside this phase: add the decision line 'the five adops-schema store modules are one module, adops_store.py, with one facade per Store Protocol; tables and decisions h2/h13/h18/h21 unchanged' and update the ledger; no machine identifiers in docs.

**Files / areas**
- src/adops/infrastructure/adops_store.py
- src/adops/infrastructure/schema_snapshot_store.py (deleted)
- src/adops/infrastructure/environment_warehouse.py
- tests/unit/infrastructure/adops_store/ (new test_adops_store_snapshots.py)
- tests/unit/infrastructure/test_schema_snapshot_store.py (deleted)
- tests/connectors/conftest.py, tests/unit/interface/test_accept_schema_command.py
- tests/unit/infrastructure/test_dbt_transform.py, test_dlt_sync.py, test_environment_warehouse.py, test_warehouse_schemas.py
- tests/unit/infrastructure/test_environment_warehouse.py (imports ReadOnlySnapshotStoreError from schema_snapshot_store (line 30) and gains the new per-facade Branch tests)
- tests/unit/infrastructure/test_dlt_sync.py (imports WarehouseSnapshotStore from schema_snapshot_store (line 57))
- tests/unit/infrastructure/test_warehouse_schemas.py (imports schema_snapshot_store module and constants (lines 26, 37) and lists it in STORE_WRITES (line 402))
- tests/unit/interface/test_accept_schema_command.py (imports WarehouseSnapshotStore from schema_snapshot_store (line 22))

**How to verify**
- **Snapshot errors are not wrapped** — The WarehouseSnapshotStore class body in src/adops/infrastructure/adops_store.py contains no call to the core error helper and no `except` clause.
- **Read-only snapshot store never writes or creates files** — In adops_store.py, WarehouseSnapshotStore.save checks read_only and raises ReadOnlySnapshotStoreError() as its first statement; the error class's message is exactly 'this schema snapshot store is read-only and cannot save'.
- **Snapshots use the Branch layout and save atomically; other stores stay on adops** — adops_store.py's snapshot section builds its scratch client with `self._layout.adops` and the pipeline name 'adops_schema_snapshots', and computes `branch_schemas = self._layout != DEFAULT_LAYOUT`.
- **Only adops_store.py remains; every importer and string patch moved** — `grep -rn 'step_fingerprint_store\|load_history_store\|deploy_state_store\|schema_snapshot_store\|freshness_state_store' src tests scripts` prints nothing.
- **Snapshot tests moved and whole-move test count preserved** — `grep -c 'def test_' tests/unit/infrastructure/adops_store/test_adops_store_snapshots.py` prints 40.

**Done when** — src/adops/infrastructure/adops_store.py is the only adops-schema store module (now also holding WarehouseSnapshotStore and ReadOnlySnapshotStoreError): the grep for the five old module names over src, tests and scripts prints nothing, and both CI e2e matrix jobs are green on the pushed commit. Every check under *How to verify* passes its bar.

**Depends on** — Move load history and freshness into adops store

**Guards**
- g1: read_only, missing-DuckDB-file, Branch layout and propagated-error branches covered; 100% line+branch; Postgres fixture still fails without DSN
- g2: ruff clean
- g3: application/ untouched
- g5: the decision line and ledger contain no IPs, hostnames, account ids or .env values; Identifier Guard runs in pre-commit
- g6: Identifier Guard runs in CI
- g7: both CI e2e jobs green; if only the known unrelated flake test_killed_cli_backfill_fails_alerts_once_and_frees_the_schedule[postgres] fails, rerun the job rather than change tests
- g9: tests/connectors/conftest.py switched; collect-only run locally and connector-mysql/connector-mssql CI jobs green
- g11: no new markers

**Rollback** — The push to main is the only external effect. If CI shows a regression that cannot be fixed forward, git revert the phase's commit(s); tables, columns and data are untouched, so no data needs undoing.

<details><summary>Reference — full rubric</summary>

#### Snapshot errors are not wrapped (`snapshot-errors-pass-through`, minScore 8)
WarehouseSnapshotStore does not use the core's wrap-to-WarehouseUnreachable helper: WarehouseBusy reaches callers as WarehouseBusy, WarehouseUnreachable as itself, and raw driver errors (e.g. duckdb exceptions) unchanged. 10 = a test asserts `type(error) is WarehouseBusy` through the read opening and another asserts a raw DuckDB error type escapes; 8 = pass-through kept and tested for Busy; below 7 = any snapshot error turned into bare WarehouseUnreachable.

Pass criteria:
- The WarehouseSnapshotStore class body in src/adops/infrastructure/adops_store.py contains no call to the core error helper and no `except` clause.
- The moved test in tests/unit/infrastructure/adops_store/test_adops_store_snapshots.py that expects `pytest.raises(WarehouseBusy)` still passes, and the one asserting a non-Busy failure is `not isinstance(raised.value, WarehouseBusy)` still passes.
- src/adops/interface/accept_schema_command.py still has its `except WarehouseBusy:` branch reachable: tests/unit/interface/test_accept_schema_command.py busy-Warehouse test passes unchanged.
Failure examples:
- For consistency the snapshot facade is routed through the core helper; WarehouseBusy is a subclass of WarehouseUnreachable so `pytest.raises(WarehouseUnreachable)` tests still pass, but accept-schema and MCP checks now say 'unreachable' instead of 'busy, try again' while a run holds the file.
- Only the read paths skip the wrapper; save is wrapped, so a dlt schema error during a Sync's snapshot save loses its message and the run log shows only 'Warehouse unreachable'.

#### Read-only snapshot store never writes or creates files (`read-only-opening-kept`, minScore 8)
Built read_only=True, save raises ReadOnlySnapshotStoreError('this schema snapshot store is read-only and cannot save') before opening anything; load and applied_record_ids never create a schema or table; a missing DuckDB file returns None and is not created; an existing DuckDB file is opened with DuckDbCredentials(path, read_only=True); environment_warehouse's read opening builds it through _TryLockSnapshots. 10 = all pinned by tests that check the file system after each call; 8 = all kept with the file checks on one path; below 7 = any read-only call writes.

Pass criteria:
- In adops_store.py, WarehouseSnapshotStore.save checks read_only and raises ReadOnlySnapshotStoreError() as its first statement; the error class's message is exactly 'this schema snapshot store is read-only and cannot save'.
- A moved test calls load on a read-only store over a non-existent DuckDB path and asserts the result is None and the .duckdb file still does not exist afterwards.
- A moved test records the DuckDB connect call and asserts read_only=True was passed.
- src/adops/infrastructure/environment_warehouse.py still contains `_TryLockSnapshots(self._snapshot_store(read_only=True), self._try_lock)` and _TryLockSnapshots.store is typed WarehouseSnapshotStore imported from adops_store.
- tests/unit/infrastructure/test_environment_warehouse.py imports ReadOnlySnapshotStoreError from adops.infrastructure.adops_store and its read-opening tests pass.
Failure examples:
- The snapshot facade reuses the core's open, which calls warehouse_destination without the read_only DuckDB credentials; reads during a running Sync then take a write lock and the read opening reports Busy for the wrong reason or blocks the run.
- The missing-file check is dropped because 'the core handles missing tables', so `adops accept-schema --check` on a never-run dev Environment creates an empty .duckdb file.

#### Snapshots use the Branch layout and save atomically; other stores stay on adops (`branch-layout-and-atomic-save`, minScore 8)
WarehouseSnapshotStore writes to layout.adops (br_<branch>__adops on a Branch) with branch_schemas set when the layout is not DEFAULT_LAYOUT, saves the snapshot DELETE+INSERT and all applied-record INSERTs in one begin_transaction, and its writable opens create exactly _adops_schema_snapshots and _adops_applied_records; new Branch tests pin which schema each facade hits. 10 = one Branch test per facade (snapshots on br_<branch>__adops; fingerprints and freshness on adops) passes on a real Warehouse; 8 = snapshot Branch test plus one other; below 7 = snapshots land in stage's adops on a Branch.

Pass criteria:
- adops_store.py's snapshot section builds its scratch client with `self._layout.adops` and the pipeline name 'adops_schema_snapshots', and computes `branch_schemas = self._layout != DEFAULT_LAYOUT`.
- save's DELETE, INSERT and applied-record INSERT loop sit inside one `with ... client.begin_transaction():` block (read the save method: no execute_sql on these two tables runs outside it).
- tests/unit/infrastructure/test_warehouse_schemas.py STORE_WRITES maps the snapshot write to exactly [SNAPSHOT_TABLE, APPLIED_RECORDS_TABLE] from adops_store and passes.
- tests/unit/infrastructure/test_environment_warehouse.py has new tests that open a Branch and assert: snapshot rows appear in schema br_<branch>__adops; fingerprint reads and freshness reads hit adops (stage's schema), not br_<branch>__adops.
Failure examples:
- The snapshot facade is folded onto the core's DEFAULT_LAYOUT.adops so all facades 'share one schema rule'; Branch runs then write schema snapshots into stage's adops, and stage's next run sees the Branch's column changes as already accepted.
- Applied-record inserts are moved into a separate core call after the snapshot save; a crash between them leaves an accepted schema with no applied record, and the next run re-applies the Schema Change Record.

#### Only adops_store.py remains; every importer and string patch moved (`no-old-store-module-survives`, minScore 8)
All five old modules are gone and nothing in src, tests or scripts names them; all five facade classes, ReadOnlySnapshotStoreError and the table constants import from adops.infrastructure.adops_store; string patch targets used by moved tests resolve to real attributes; the connector suite still collects. 10 = all checks pass and json and warehouse_destination are module-level names in adops_store; 8 = all pass; below 7 = any old path survives or the connector conftest fails to import.

Pass criteria:
- `grep -rn 'step_fingerprint_store\|load_history_store\|deploy_state_store\|schema_snapshot_store\|freshness_state_store' src tests scripts` prints nothing.
- `ls src/adops/infrastructure/*_store.py` lists only run_log_store.py (the file-based Run Log store, not an adops-schema store).
- `uv run python -c "from adops.infrastructure.adops_store import WarehouseFingerprintStore, WarehouseDeployStateStore, WarehouseLoadHistoryStore, WarehouseFreshnessStore, WarehouseSnapshotStore, ReadOnlySnapshotStoreError, FINGERPRINT_TABLE, LOAD_HISTORY_TABLE"` exits 0.
- `uv run python -c "import adops.infrastructure.adops_store as m; m.json.dumps; m.warehouse_destination"` exits 0, so the moved tests' patches of 'adops.infrastructure.adops_store.json.dumps' and '...adops_store.warehouse_destination' hit the names the snapshot code calls.
- `uv run pytest --collect-only -q tests/connectors` exits 0 with tests/connectors/conftest.py importing WarehouseSnapshotStore from adops_store.
Failure examples:
- adops_store.py does `from json import dumps` in the snapshot section; the moved test patching 'adops.infrastructure.adops_store.json.dumps' fails with AttributeError, and the 'fix' is to rewrite the test to patch something else, quietly changing what it proves.
- tests/connectors/conftest.py is missed because connector tests need MySQL/MSSQL DSNs and are skipped locally; the connector-mysql and connector-mssql CI jobs fail at collection.

#### Snapshot tests moved and whole-move test count preserved (`horizon-test-parity`, minScore 8)
The 40 snapshot tests live in tests/unit/infrastructure/adops_store/test_adops_store_snapshots.py with identical names (DuckDB-only fixtures, temp_root tempfile patch and read-only connect recording kept), and across the whole move the 120 tests of the five deleted files equal tests/unit/infrastructure/test_project_tree.py plus the adops_store package. 10 = sorted name lists identical horizon-wide and the new Branch tests are additional; 8 = counts match; below 7 = any test lost.

Pass criteria:
- `grep -c 'def test_' tests/unit/infrastructure/adops_store/test_adops_store_snapshots.py` prints 40.
- `cat tests/unit/infrastructure/test_project_tree.py tests/unit/infrastructure/adops_store/test_*.py | grep -c 'def test_'` prints 120.
- The sorted `def test_` names from those files equal the sorted names from `git show <commit before phase 1 of this horizon>:` of test_step_fingerprint_store.py, test_deploy_state_store.py, test_load_history_store.py, test_freshness_state_store.py and test_schema_snapshot_store.py.
- The new per-facade Branch tests are in tests/unit/infrastructure/test_environment_warehouse.py (not counted in the 120), and its `def test_` count grew by at least 3.
Failure examples:
- The DuckDB-only snapshot tests rely on a module-level fixture that the shared conftest overrides with the DuckDB+Postgres parametrized one; they now run twice and the Postgres copy is deleted to make them pass, dropping the count to 38 plus renamed duplicates.

Healer hint: The likeliest failure is treating the snapshot facade like the other four (core error wrapper, DEFAULT_LAYOUT, writable open); keep it on its own open path with layout.adops, read_only credentials and no except clause, and check WarehouseBusy by exact type.
</details>

## Discovery Findings
| Area | Finding | File | Implication |
|---|---|---|---|
| conflict: one class satisfying all seven Protocols (RESOLVED by user: shared core + per-Protocol facades in one module) | Method names collide: load x4 (SchemaSnapshotStore.load(warehouse,pipeline,source,table), StepFingerprintStore.load(pipeline), AlertedStateStore.load(pipeline), DeployStateStore.load()), save x3, forget x2 (fingerprints steps vs freshness tables), clear x2 (fingerprints vs deploy state). All seven are @runtime_checkable. | src/adops/application/ports.py | One module with a shared core (connection, schema, table-exists, error wrapping, per-table SQL helpers) and small facade classes per Protocol: fingerprints, deploy_state, load_history (also load_baseline), snapshots, freshness (AlertedStateStore + LastLoadedReader). ports.py unchanged. |
| store: WarehouseFingerprintStore | 151 lines. ctor (project, warehouse_kind, warehouse, *, environment). Every call opens a fresh scratch_client('adops_step_fingerprints', warehouse_destination(...), DEFAULT_LAYOUT.adops, environment=...). Methods load/save/forget/clear; upsert with saved_order=max+1; _in_warehouse catches every Exception and raises bare WarehouseUnreachable(). Lazy create via create_adops_tables; reads return {} when table missing. Always DEFAULT_LAYOUT.adops (stage's adops for a Branch). | src/adops/infrastructure/step_fingerprint_store.py | Keep wrap-to-bare-WarehouseUnreachable, saved_order, lazy create, DEFAULT_LAYOUT pin. |
| store: WarehouseDeployStateStore | 128 lines. Same ctor shape; DEFAULT_LAYOUT.adops. load()->DeployState, save_seen_records, save_marker (DELETE+INSERT in begin_transaction), clear(). Same error wrapping. | src/adops/infrastructure/deploy_state_store.py | Keep per-method transactions; no store-wide transaction across tables. |
| store: WarehouseLoadHistoryStore | 130 lines. Same ctor shape; DEFAULT_LAYOUT.adops. record(records) one transaction, create_adops_tables with ADDED_COLUMNS={'is_backfill':'BOOLEAN'}; recent_loaded_rows uses table_columns() to tolerate missing table/column, filters by own environment. Inline try/except -> bare WarehouseUnreachable. Exports LOAD_HISTORY_TABLE (imported by freshness_state_store, tests/e2e/test_server.py:45, tests/unit/interface/test_run_command.py:65, scripts/soak/check_invariants.py:50). | src/adops/infrastructure/load_history_store.py | Keep added-column path and missing-column read; LOAD_HISTORY_TABLE exported from the new module. |
| store: WarehouseSnapshotStore (odd one out) | 194 lines. ctor (project, warehouse_kind, *, environment, layout=DEFAULT_LAYOUT, read_only=False) — NO warehouse at construction; every method takes ResolvedWarehouse. Uses self._layout.adops (Branch br_<x>__adops) with branch_schemas=True. read_only: save raises ReadOnlySnapshotStoreError (RuntimeError, message 'this schema snapshot store is read-only and cannot save'); reads never create tables; missing DuckDB file reads None without creating it; DuckDB opened via DuckDbCredentials(path, read_only=True). Writable: create_adops_tables([_adops_schema_snapshots,_adops_applied_records]) before read/save; save DELETE+INSERT + applied-record INSERTs in one begin_transaction (h13). Does NOT wrap errors: WarehouseBusy/WarehouseUnreachable and raw DatabaseException propagate (tests assert these). | src/adops/infrastructure/schema_snapshot_store.py | Snapshot facade keeps per-call warehouse, Branch layout, read_only path, and propagate-errors contract; the shared wrap-to-WarehouseUnreachable must NOT apply to it. ReadOnlySnapshotStoreError moves with it (test_environment_warehouse imports it). Tests patch module-level json.dumps and warehouse_destination by string path, so the new module must import those at module level. |
| store: WarehouseFreshnessStore | 146 lines. Same ctor shape as fingerprints; DEFAULT_LAYOUT.adops. last_loaded(pipeline,tables) reads _adops_load_history; load/save(upsert)/forget on _adops_freshness_state; UTC-normalised datetimes; _table_exists(client, table) helper. One connection per call, no lock. | src/adops/infrastructure/freshness_state_store.py | Share one _table_exists(client, table); keep one connection per call. |
| connection lifetime | No store keeps a connection open; every public call opens a fresh dlt scratch pipeline via warehouse_schemas.scratch_client and closes it. Scratch pipeline names differ per store but nothing pins them. | src/adops/infrastructure/warehouse_schemas.py | Keep open-per-call; never cache a client across calls (lock hold times / WAREHOUSE_BUSY unchanged). |
| shared helpers + test_warehouse_schemas pins | warehouse_schemas.py (198 lines) helpers create_adops_tables (Postgres DDL under pg_advisory_xact_lock), scratch_client, table_columns; also WarehouseSchemaAdmin, LocalBranchState (out of scope). test_warehouse_schemas.py::test_each_store_creates_its_tables_through_the_shared_helper patches create_adops_tables on each store MODULE (STORE_WRITES maps store -> (write fn, module, tables)); concurrent-first-creation race test runs store writes in spawned processes. | tests/unit/infrastructure/test_warehouse_schemas.py | Repoint STORE_WRITES at the new module; each write must still create only its own tables (snapshots: snapshots+applied_records; others: their one table) — do not create all six on every write. |
| needs: a home for ProjectTree (MISSING -> fold in) | step_fingerprint_store.py also holds ProjectTree (implements ProjectFiles port), read_project_tree, _is_generated, GENERATED_DIRS/SUFFIXES. Importers: src/adops/interface/run_command.py:60, src/adops/infrastructure/environment_warehouse.py:62, tests/unit/interface/test_run_command.py:67, tests/unit/interface/conftest.py:14, tests/e2e/test_server.py:48, scripts/soak/faults.sh:507 (python heredoc). 5 ProjectTree tests at test_step_fingerprint_store.py:370-427. | src/adops/infrastructure/step_fingerprint_store.py | Move to new src/adops/infrastructure/project_tree.py with tests/unit/infrastructure/test_project_tree.py (5 tests) and rewire all 6 importers before step_fingerprint_store.py is deleted. |
| importers (rewire in the phase that deletes each module; no shims) | step_fingerprint_store: environment_warehouse.py:62, test_rollback_command.py:21 (ctor :94), test_deploy_state_store.py:15 (cross-store clear test :275-292), test_step_fingerprint_store.py (+ string patch '...step_fingerprint_store._save' :328), test_warehouse_schemas.py:27,42, tests/e2e/test_server.py:48 (FINGERPRINT_TABLE). deploy_state_store: environment_warehouse.py:55, test_rollback_command.py:18 (stores() fixture :91-95), test_deploy_state_store.py (+ patch '..._save_marker' :358), test_warehouse_schemas.py. load_history_store: environment_warehouse.py:59, freshness_state_store.py:12, test_run_command.py:65, test_load_history_store.py, test_freshness_state_store.py:21 (seeding), test_warehouse_schemas.py, tests/e2e/test_server.py:45, scripts/soak/check_invariants.py:50. schema_snapshot_store: environment_warehouse.py:61, tests/connectors/conftest.py:22 (:145-146 ctor without warehouse), tests/unit/interface/test_accept_schema_command.py:22 (helper with read_only=True :145, :506), test_dbt_transform.py:795, test_dlt_sync.py:814, test_environment_warehouse.py:30 (ReadOnlySnapshotStoreError :436), test_schema_snapshot_store.py (+ patches json.dumps :223,:430, warehouse_destination :273), test_warehouse_schemas.py. freshness_state_store: environment_warehouse.py:58, test_freshness_state_store.py, test_warehouse_schemas.py; tests/unit/interface/test_server.py:893 monkeypatches environment_warehouse.WarehouseFreshnessStore by attribute name. test_dagster_orchestrator.py imports no store. |  | Every importer listed is rewired in the phase that deletes its module; done check: grep -rn 'step_fingerprint_store\\|load_history_store\\|deploy_state_store\\|schema_snapshot_store\\|freshness_state_store' src tests scripts prints nothing. |
| conflict: fakes.py FakeFreshnessStore mirrors WarehouseFreshnessStore ctor | tests/unit/application/fakes.py:639-656 FakeFreshnessStore.build(project, kind, warehouse, *, environment) returns itself; test_server.py:893 swaps it in for environment_warehouse.WarehouseFreshnessStore; for_read wraps the built object in _TryLockFreshness as alerted_state and last_loaded. | tests/unit/application/fakes.py | fakes.py is frozen: environment_warehouse must keep a freshness construction seam with call shape (project, kind, warehouse, *, environment) returning an object with AlertedStateStore + LastLoadedReader methods; only the attribute name patched in test_server.py may change. The stale docstring in fakes.py is accepted drift. |
| environment_warehouse.py wiring (509 lines) | for_run: fingerprints = WarehouseFingerprintStore(..., environment=self._lock_environment) wrapped in _StageFingerprints (no-op writes) for a Branch; deploy_state None for a Branch else WarehouseDeployStateStore(environment=self._name); snapshots = WarehouseSnapshotStore(project, kind, environment=self._name, layout=self._layout, read_only=False); load_history and load_baseline = same WarehouseLoadHistoryStore only for FINGERPRINT_ENVIRONMENTS {stage, prod}, else None. for_read: snapshots writable for dev else _TryLockSnapshots(read_only=True store); freshness = one WarehouseFreshnessStore(environment=self._name) wrapped in _TryLockFreshness as alerted_state and last_loaded; mkdirs DuckDB parent (no lock file). for_repair: fingerprints + deploy_state. Wrappers type `store` with concrete classes. Branch: freshness + fingerprints on DEFAULT_LAYOUT.adops, snapshots on Branch layout. | src/adops/infrastructure/environment_warehouse.py | The merged store's builder takes environment name, lock environment (fingerprints use stage for a Branch), layout (snapshots only), read_only (read opening only). Keep None for Branch deploy_state and non-stage/prod load records. Keep wrappers, re-typed to facades. Add Branch tests pinning which schema each facade hits. |
| test_environment_warehouse.py pins | 41 tests, 782 lines; built(monkeypatch, name) helper (:533-541) patches classes by name and asserts constructor calls, e.g. :575 WarehouseSnapshotStore((tmp_path,'duckdb'),{environment:'prod',layout:default,read_only:False}), :592 WarehouseFingerprintStore((tmp_path,'duckdb',run.warehouse),{environment:'prod'}); :436 expects ReadOnlySnapshotStoreError. | tests/unit/infrastructure/test_environment_warehouse.py | Rewrite these pins to the new builder/facade names in the phase that switches wiring. |
| per-store module tests | test_step_fingerprint_store.py 427 lines/28 tests (5 ProjectTree); test_deploy_state_store.py 392/22; test_load_history_store.py 475/17 (multi-process attach + migration races); test_schema_snapshot_store.py 588/40 (DuckDB-only fixtures, temp_root patches tempfile.tempdir, read-only connect recording); test_freshness_state_store.py 251/13. ~120 tests, 2,133 lines, most param duckdb+postgres. Each copies DuckDbWarehouse/Warehouses/assert_holds_no_driver_text/failing_statement. postgres_warehouse fixture in tests/unit/conftest.py pytest.fail()s without ADOPS_TEST_POSTGRES_DSN; duckdb_held_by_another_process also there. | tests/unit/conftest.py | Do not fold into one 2,000-line file: keep one test file per facade against the single module (e.g. tests/unit/infrastructure/adops_store/test_*.py or test_adops_store_<facade>.py), hoist shared helpers into a conftest. Prove no case was dropped by test-name parity (count def test_ before/after). |
| error types | Only ReadOnlySnapshotStoreError(RuntimeError) defined in a store module; WarehouseUnreachable/WarehouseBusy from ports / dlt_sync.warehouse_client. |  | Move ReadOnlySnapshotStoreError unchanged into the new module. |
| docs/history | No ADR, GLOSSARY, playbook or site page names store classes or modules. h34/h35 roadmaps excluded candidate 4 ('stores stay separate per h18/h21'). |  | No public doc edits. Record a decision that the five store modules are now one module with facades; table decisions h2/h13/h18/h21 unchanged. |
| needs: Protocols, Environment Warehouse port, shared helpers, Postgres fixture, e2e table names, fakes | present: ports.py:159-233 + :398-410; application/environment_warehouse.py accessors fingerprints, deploy_state, snapshots, load_history, load_baseline, alerted_state, last_loaded; warehouse_schemas.py:30-80; tests/unit/conftest.py postgres_warehouse; tests/e2e/test_server.py :639, :771 use constants; fakes.py unchanged. |  | No prerequisite missing except ProjectTree home. |
| guard g1 | 100% line+branch; interface/server tests use fakes so store coverage comes only from store module tests. |  | Every branch of the new module (read_only, missing DuckDB file, missing table, added column, Branch vs default layout, each error wrapper) covered on DuckDB and Postgres; uv run pytest tests/unit --cov after each phase. |
| guard g2 | ruff incl. import sorting. |  | uv run ruff check after each phase. |
| guard g3 | application/ untouched. |  | Facades and core stay in infrastructure; no combined Protocol added to application. |
| guard g7 | tests/e2e/test_server.py imports from load_history_store and step_fingerprint_store. |  | Update e2e imports in the phase that deletes each module; run 'test_server and duckdb' locally after middle phases. |
| guard g9 | tests/connectors/conftest.py builds WarehouseSnapshotStore directly. |  | Rewire with the snapshot move; at least pytest --collect-only tests/connectors locally. |
| guard missing: scripts/soak not checked by any gate | scripts/soak/faults.sh:507 (ProjectTree in a heredoc) and scripts/soak/check_invariants.py:50 (LOAD_HISTORY_TABLE) import old modules; nothing runs them in CI. | scripts/soak/faults.sh | Rewire them explicitly and make the empty-grep over src tests scripts a phase done check. |

## Repo guards this plan works under
| Id | Enforces | When | Where | Phases |
|---|---|---|---|---|
| g1 | Unit tests pass with 100% line+branch coverage of the adops package (fail_under=100, branch=true; only 'if TYPE_CHECKING:' excluded); Postgres tests need ADOPS_TEST_POSTGRES_DSN (local postgresql://postgres:adops@localhost:55432/postgres) and fail without it. | on pull request and push to main | .github/workflows/ci.yml (job unit) + pyproject.toml [tool.coverage] | 1, 2, 3, 4 |
| g2 | ruff check E,F,W,I,B,UP with line length 100. | on lint / CI unit job | pyproject.toml [tool.ruff] + .github/workflows/ci.yml Lint step | 1, 2, 3, 4 |
| g3 | src/adops/application/*.py (top-level glob) may import only adops.domain, adops.application and stdlib except os, sys, io, pathlib, subprocess, socket, sqlite3; no third-party. | on unit tests | tests/unit/application/test_application_purity.py | 2, 3, 4 |
| g4 | src/adops/domain/ may import only adops.domain and stdlib except os, sys, io, pathlib, random, time, subprocess, socket, sqlite3. | on unit tests | tests/unit/domain/test_domain_purity.py | repo-wide |
| g5 | Blocks commits whose staged docs contain machine identifiers (IPs, EC2 hostnames, account ids) or local .env values. | pre-commit | .githooks/pre-commit -> scripts/identifier_guard.py (core.hooksPath=.githooks) | 4 |
| g6 | Identifier Guard scans tracked files and fails on any hit. | on pull request and push to main | .github/workflows/ci.yml (Identifier Guard step) | 4 |
| g7 | Docker e2e 2-job matrix ('test_demo_sync or (test_server and duckdb)'; 'test_server and postgres'), 20 min each; tests/e2e/test_server.py and test_demo_sync.py query adops-schema tables by name. | on pull request and push to main | .github/workflows/ci.yml (job e2e) | 1, 2, 3, 4 |
| g8 | Built wheel contains every listed template file. | on pull request and push to main | .github/workflows/ci.yml ('Project templates ship in the wheel') | repo-wide |
| g9 | Connector Test Suite passes on MySQL 8.4, MariaDB 11.4, SQL Server 2022. | on pull request and push to main | .github/workflows/ci.yml (connector-mysql, connector-mssql) | 4 |
| g10 | Site builds and deploys on every push to main (publishes playbooks, GLOSSARY.md, ADRs). | on push to main | .github/workflows/pages.yml | repo-wide |
| g11 | --strict-markers: only the 'e2e' marker is allowed. | on pytest | pyproject.toml [tool.pytest.ini_options] | 1, 2, 3, 4 |

## Out of Scope
- Merging tables into one physical table or changing any table's name/columns/grain: user answer 1 + h18/h2/h13/h21.
- Any data migration or upgrade step: no schema change.
- Changing store Protocols in application/ports.py, the Environment Warehouse port, or tests/unit/application/fakes.py: user answer 2.
- Moving run_log_store.py into the merged store: not an adops-schema table.
- Moving WarehouseSchemaAdmin or LocalBranchState: schema-level admin, h34 kept these seams.
- Any user-visible change to CLI/MCP/Server output, lock waits or timeouts.
- AWS trial, soak, PyPI release, site wording.
- Fixing the killed-CLI-backfill Postgres e2e flake: unrelated open blocker.
- Performance work such as pooling or cross-table batching.
- New Warehouse kinds, big-data Warehouse, Mongo Source.
- Compatibility shims or re-exports at old store module paths (h35 no-shims).
- One class implementing all seven Store Protocols: rejected because method names collide (load x4, save x3, forget x2, clear x2); facades are the binding design.
- A combined Store Protocol or new Environment Warehouse accessor in src/adops/application/: fails YAGNI gate 3 and touches g3-guarded files; Protocols stay unchanged.
- Sharing one client or transaction across tables, or connection pooling: changes lock hold times and failure isolation; no performance work.
- Fixing the stale FakeFreshnessStore docstring in tests/unit/application/fakes.py: fakes.py frozen by user decision; accepted drift.
- Moving run_log_store.py, WarehouseSchemaAdmin or LocalBranchState into adops_store: not adops-schema table stores; out of scope.
- Fixing the e2e flake test_killed_cli_backfill_fails_alerts_once_and_frees_the_schedule[postgres]: unrelated open blocker from h29.
- AWS trial, soak run, PyPI release or site/ADR/GLOSSARY edits: no user-visible change; no public doc names the store modules.

## Success Criteria
- (1) One infrastructure module, src/adops/infrastructure/adops_store.py, with a shared core and one facade per role (WarehouseFingerprintStore, WarehouseDeployStateStore, WarehouseLoadHistoryStore, WarehouseFreshnessStore, WarehouseSnapshotStore — today's class names) that together satisfy SchemaSnapshotStore, StepFingerprintStore, LastLoadedReader, AlertedStateStore, DeployStateStore, LoadHistory and LoadBaselineReader over the six existing tables (_adops_step_fingerprints, _adops_deploy_state, _adops_load_history, _adops_schema_snapshots, _adops_applied_records, _adops_freshness_state), each keeping its name, columns, grain and schema (adops / br_<branch>__adops), with no change to src/adops/application/ports.py or tests/unit/application/fakes.py. (2) The five old store modules are deleted with no shims; ProjectTree lives in src/adops/infrastructure/project_tree.py; environment_warehouse.py and every importer (src, tests incl. tests/connectors/conftest.py, test_dbt_transform, test_dlt_sync, test_environment_warehouse, test_warehouse_schemas, test_rollback_command, test_accept_schema_command, test_run_command, test_server, tests/e2e/test_server.py, scripts/soak) use adops_store; `grep -rn 'step_fingerprint_store\|load_history_store\|deploy_state_store\|schema_snapshot_store\|freshness_state_store' src tests scripts` prints nothing. (3) Behaviour unchanged: atomic snapshot+applied-records save (h13); read_only only from the read opening, writes raising ReadOnlySnapshotStoreError (h34); Load Records only for stage/prod, failed write adds a type-only problem line (h21); failed Load Baseline read passes with a type-only message (h33); Branch runs read but never write stage fingerprints; fingerprints forgotten before a Step runs (h19); server-rollback clears fingerprints and Deploy State (h29); every call opens and closes its own connection, no cached client, no transaction spanning two tables. (4) The ~120 per-store module tests move into one test package tests/unit/infrastructure/adops_store/ (shared conftest, one file per facade) plus 5 ProjectTree tests in test_project_tree.py, same test count, on real DuckDB and real Postgres; the Postgres fixture fails, never skips, without ADOPS_TEST_POSTGRES_DSN. (5) uv run pytest tests/unit --cov at 100% line+branch with no new pragmas; ruff and purity guards clean; local Docker e2e 'test_server and duckdb' after each phase; both CI e2e matrix jobs green; CLI/MCP/Server output unchanged.
- Move project file reader into its own module: src/adops/infrastructure/project_tree.py holds ProjectTree with its 5 tests in tests/unit/infrastructure/test_project_tree.py, and no file in src, tests or scripts imports ProjectTree from step_fingerprint_store.
- Add adops store with fingerprint and Deploy State: src/adops/infrastructure/adops_store.py (shared core + WarehouseFingerprintStore + WarehouseDeployStateStore) replaces step_fingerprint_store.py and deploy_state_store.py, with its tests in tests/unit/infrastructure/adops_store/ at the same test count as the deleted files and 100% line+branch.
- Move load history and freshness into adops store: adops_store.py serves LoadHistory, LoadBaselineReader, AlertedStateStore and LastLoadedReader through WarehouseLoadHistoryStore and WarehouseFreshnessStore; load_history_store.py and freshness_state_store.py are gone and their 30 tests pass at the same count under tests/unit/infrastructure/adops_store/.
- Move schema snapshot store into adops store: src/adops/infrastructure/adops_store.py is the only adops-schema store module (now also holding WarehouseSnapshotStore and ReadOnlySnapshotStoreError): the grep for the five old module names over src, tests and scripts prints nothing, and both CI e2e matrix jobs are green on the pushed commit.

## Alignment Preview
Two concerns were raised: (1) new facade names like `DeployStateStore` would clash with the interface names, so the facades keep today's class names (applied); (2) this is the third internal refactor in a row with a modest gain. The user had already chosen this design and accepted the first preview with no redirect.

## Quality Gate
Path: started Lite and moved to Full when Stage 3 needed 4 phases. Critic: 11 dimensions, 10 passed. 0 blockers raised. 1 major (`success-coverage`): the success definition still described the rejected one-class design and a single test file, named test_dagster_orchestrator (which imports no store), and had an unchecked "lock timings" clause. Healed directly by rewriting the success definition (a wording-only fix, no healer call). One minor (`testable-rubrics`) also applied: phase 3 checks that the `except Exception` count does not grow. Accepted debt: 1 minor (`phase-blast-radius`: the last phase also carries the push, the CI wait and closure). No verification call. Verdict: passed.

## Cost
Agent calls: 7 (memory brief, Stage 1, Discovery, Stage 3, preview concerns, Stage 4, critic) against a budget of 9–11 on the Full path (6–8 Lite). No stage overran.

## Full analysis
Domain shape: **technical** — Behaviour-preserving consolidation of persistence adapters with no new business rule; Protocols and tables stay fixed.

| Term | Meaning |
|---|---|
| adops schema | The per-Environment schema (adops, or br_<branch>__adops for a Branch) holding adops' own bookkeeping tables. |
| Adops Store | The single merged infrastructure class that reads and writes all six adops-schema tables and satisfies the seven Store Protocols. |
| Store Protocol | One of the unchanged small application ports that callers depend on. |
| Environment Warehouse | The h34 port and real module that opens an Environment's Warehouse for run, read or repair, takes locks and hands out stores. |
| read opening | The Environment Warehouse opening that tries the lock once, raises WarehouseBusy, never creates a DuckDB lock file, and sets read_only. |
| module test | A unit test of a real infrastructure module against real DuckDB and real Postgres. |

**Assumptions**
- confirmed: one store module over existing tables; tables keep name/columns/grain; no migration; h2/h13/h18/h21 decisions binding
- confirmed: application store Protocols and shared fakes unchanged
- confirmed: done bar = unit 100% + local Docker e2e 'test_server and duckdb' after middle phases + both CI e2e jobs green; no AWS trial, no release
- 'One store' means one class implementing all seven Protocols; the Environment Warehouse may hand the same object out under each Protocol-typed accessor, so its port stays unchanged.
- Lazy create-if-missing behaviour of create_adops_tables is kept; 0.8.x Warehouses keep working with no upgrade step.
- Shared helpers in warehouse_schemas.py (create_adops_tables, scratch_client, table_columns) stay; WarehouseSchemaAdmin and LocalBranchState stay where they are.
- WarehouseSnapshotStore takes a ResolvedWarehouse per call while the other four bind a connection at construction; the merged store absorbs this inside infrastructure + the Environment Warehouse without changing the SchemaSnapshotStore Protocol.
- run_log_store.py (files under .adops/logs) is not an adops-schema store and is not one of the five.
- Strangler Fig: move stores into the new module in slices, rewire call sites, delete old modules, run e2e after middle phases (h34/h35 precedent).
- ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres and Docker are available locally.
- confirmed: design = one module, shared core + one facade per role (method names collide across Protocols)
- confirmed: facades keep today's class names (WarehouseFingerprintStore, WarehouseDeployStateStore, WarehouseLoadHistoryStore, WarehouseFreshnessStore, WarehouseSnapshotStore) to avoid clashing with the Protocol names
- confirmed: one test file per facade in a test package with a shared conftest; test-name count checked every phase
- confirmed: facades keep one connection per call
- confirmed: pushing to main in the last phase waits for the user's OK at that point

**Risks**
- Any drift toward a shared table would break h18 (Deploy State own table) and h2/h13/h21 table decisions.
- Different connection lifetimes (snapshot store per-call with read_only and scratch-client paths vs others bound at construction): a careless merge could open a different DuckDB file/lock, create a lock file on the read path (breaking h34) or change WAREHOUSE_BUSY behaviour.
- God-class: ~20 methods across six tables; keep private per-table helpers so the module stays readable.
- Folding five test modules into one can drop behavioural assertions that coverage does not catch (table-missing paths, Postgres-only paths, read_only error).
- Tests patching old module paths (tests/unit/interface, tests/connectors) break; the h35 no-shims rule forbids aliasing them.
- Open e2e flake test_killed_cli_backfill_fails_alerts_once_and_frees_the_schedule[postgres] may redden a CI e2e job for unrelated reasons.
- Sharing one client/transaction across tables could change lock hold times or failure isolation (e.g. a failed load-history write affecting a fingerprint save).
- Vision drift: third internal refactor in a row; none advances an unmet v1 success criterion.
