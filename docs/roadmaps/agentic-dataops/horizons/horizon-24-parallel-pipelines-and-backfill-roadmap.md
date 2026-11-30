# Horizon 24 — Parallel Pipelines on Postgres Servers and `adops backfill`

## 🎯 What are we trying to achieve?

A Server on a Postgres Warehouse runs different Pipelines at the same time, while one Pipeline never runs twice at once and dbt builds never overlap. A Server on DuckDB keeps running one thing at a time. A new hand-typed `adops backfill <pipeline> <table> --from <date> --env <env>` reloads one Incremental table from a date, merged by primary key so no rows are duplicated, and then runs the rest of the Pipeline as normal. This finishes MAP #23; the multi-day soak test with injected faults is the next horizon.

## 🧠 Why does this change need to happen?

Today every run on a Warehouse takes one fixed lock, and the Server allows one run in total, so a slow Pipeline delays every other Pipeline's Schedule. And when rows in an Incremental table were loaded wrong, the only way to reload them is a manual reset of dlt state: there is no command that reloads a window of rows safely.

## At a glance

- **Phases:** 5
- **Complexity:** High — real lock concurrency on Postgres, Dagster queue limits, and rewriting dlt's saved cursor
- **Main risk:** Shared adops schema tables (_adops_load_history, fingerprints, deploy state, snapshots, freshness state) and dlt's _dlt_pipeline_state / _dlt_loads may not be safe for concurrent writers: DDL on first creation, read-modify-write upserts, or dlt staging-schema names shared across Pipelines could collide or deadlock when two Pipelines Sync at once.
- **Target:** 100% line and branch coverage; both CI e2e jobs stay under 20 minutes; no duplicate rows after a backfill
- **Testing focus:** real-Postgres concurrency tests on separate connections, no-starvation of Warehouse-wide operations, one e2e case proving overlap, empty-local-folder backfill

## Order of work
```
Phase 1 — Lock each run under its own Pipeline name
        ↓  (Make adops schema stores safe for concurrent runs depends on: nothing)
Phase 2 — Make adops schema stores safe for concurrent runs
        ↓  (Add the dbt Lock around Postgres Transforms depends on: lock-runs-by-pipeline-name)
Phase 3 — Add the dbt Lock around Postgres Transforms
        ↓  (Allow parallel Pipeline runs on Postgres Servers depends on: concurrent-safe-adops-stores, dbt-lock-around-transforms, lock-runs-by-pipeline-name)
Phase 4 — Allow parallel Pipeline runs on Postgres Servers
        ↓  (Add the adops backfill command depends on: lock-runs-by-pipeline-name)
Phase 5 — Add the adops backfill command
```
```mermaid
graph TD
  lock_runs_by_pipeline_name["Lock each run under its own Pipeline name (lock-runs-by-pipeline-name)"]
  concurrent_safe_adops_stores["Make adops schema stores safe for concurrent runs (concurrent-safe-adops-stores)"]
  dbt_lock_around_transforms["Add the dbt Lock around Postgres Transforms (dbt-lock-around-transforms)"]
  parallel_run_slots_on_postgres_servers["Allow parallel Pipeline runs on Postgres Servers (parallel-run-slots-on-postgres-servers)"]
  adops_backfill_command["Add the adops backfill command (adops-backfill-command)"]
  lock_runs_by_pipeline_name --> dbt_lock_around_transforms
  concurrent_safe_adops_stores --> parallel_run_slots_on_postgres_servers
  dbt_lock_around_transforms --> parallel_run_slots_on_postgres_servers
  lock_runs_by_pipeline_name --> parallel_run_slots_on_postgres_servers
  lock_runs_by_pipeline_name --> adops_backfill_command
```

### Phase 1 — Lock each run under its own Pipeline name

Technical ID: `lock-runs-by-pipeline-name` · Pipeline Lock · cross-cutting · medium

**Goal** — On a Postgres Warehouse, the Pipeline Lock lets two different Pipelines run at once but never the same Pipeline twice. Warehouse-wide operations still wait for every Pipeline run. DuckDB keeps its single Warehouse-wide file lock exactly as today. Every run of a Pipeline (CLI `adops run` and `run --all`, MCP, the Server, Branch runs, accept-schema --branch) holds the Pipeline Lock keyed by the Pipeline's YAML `name:`. Warehouse-wide operations (drop-branch, the Settings Marker save) hold it Warehouse-wide. Done means: Every Pipeline run on Postgres holds a shared Warehouse-wide key plus an exclusive Pipeline Lock keyed by its YAML `name:`, Warehouse-wide operations take the Warehouse-wide key exclusively without starving, and DuckDB keeps its single flock, proven by test_warehouse_lock.py and test_run_command.py at 100% coverage.

**Why** — Today warehouse_lock takes one fixed Postgres advisory lock (a database-level named mutex, ADVISORY_LOCK_KEY), so every run on a Warehouse blocks every other run. Parallel Pipelines need a lock per Pipeline, while drop-branch and the Settings Marker write still need to exclude all runs. Taking a SHARED hold on the existing Warehouse-wide key plus an EXCLUSIVE hold on a per-Pipeline key gives both, and keeps the existing key's meaning for every caller that passes no Pipeline. The validate rules that make the YAML name a safe identity ship with the phase that first lets Pipelines run in parallel on a Server. The lock function and its callers ship together because the new key has no use until callers pass a Pipeline name. It is one small slice across layers (infrastructure adapter plus its interface callers), with no piece used by another phase on its own.

**Changes**
- Add an optional keyword argument `pipeline: str | None = None` to warehouse_lock. None keeps today's behavior: an exclusive pg_try_advisory_lock on ADVISORY_LOCK_KEY (the Warehouse-wide key).
- Add a public function pipeline_lock_key(name) -> (int, int). It returns a fixed namespace int32 constant plus a stable int32 from the first 4 bytes of sha256(name), so the key is the same in every process. It uses Postgres's two-int advisory form (pg_try_advisory_lock(int4, int4)), which lives in a key space separate from the one-bigint ADVISORY_LOCK_KEY.
- When `pipeline` is given on Postgres, take pg_try_advisory_lock_shared(ADVISORY_LOCK_KEY) and then pg_try_advisory_lock(*pipeline_lock_key(pipeline)) on the same session connection, inside the existing wait loop and with the same timeout. If the Pipeline key is busy, release the shared hold before sleeping, so a waiting Warehouse-wide operation is not starved. On exit, release the Pipeline key and then the shared key.
- On DuckDB, ignore `pipeline` and keep the existing <file>.lock flock unchanged.
- Raise the existing WarehouseLocked with the same sanitized message when the wait ends.
- Add real-Postgres unit tests at ADOPS_TEST_POSTGRES_DSN: two different Pipelines hold their locks at once; the same Pipeline is refused while held; a Warehouse-wide (pipeline=None) lock waits while any Pipeline run holds its lock and blocks new Pipeline locks while held; pipeline_lock_key is stable (a pinned expected value) and fits int32; DuckDB ignores the pipeline argument. Keep test_lock_key_fits_a_postgres_bigint.
- Make Warehouse-wide operations (pipeline=None: drop-branch, save_settings_marker) wait with a BLOCKING pg_advisory_lock on ADVISORY_LOCK_KEY under a session lock_timeout equal to the wait limit, instead of a try-loop, so Postgres's lock queue makes new pg_try_advisory_lock_shared requests from Pipeline runs fail while it waits and it cannot starve; map a lock_timeout expiry to WarehouseLocked. Add a real-Postgres test where two Pipelines keep taking turns and drop-branch's Warehouse-wide lock still succeeds.
- Let build_warehouse_lock (run_command.py:219-225) accept and forward `pipeline` to warehouse_lock, keeping its *args forwarding so the e2e probe in test_demo_sync.py still works.
- In _holding_lock (lines 746-762), pass load_pipeline(pipeline_text).name. This covers run_in_environment, _run_branch (stage's lock for that Pipeline), `run --all` (one lock per Pipeline, as today), MCP and the Server run op.
- In accept_project_schema (accept_schema_command.py:157), pass the accepted Pipeline's name, so it takes the same stage key as that Pipeline's stage and Branch runs.
- Leave drop_project_branch and save_settings_marker passing no Pipeline, so they take the Warehouse-wide key exclusively and wait for every Pipeline run. Add a one-line comment at each saying why.
- Update the fake build_warehouse_lock in tests/unit/interface/conftest.py to record the pipeline argument, and assert each caller passes the right one.
- Add a Postgres clarification to ADR-0016: the lock is per Pipeline plus a shared Warehouse-wide key, and drop-branch takes the Warehouse-wide key. Rewrite the lock section of docs/playbooks/promotion.md (around lines 383-396) to say the same in plain words, including the dbt Lock.

**Files / areas**
- `src/adops/infrastructure/warehouse_lock.py`
- `tests/unit/infrastructure/test_warehouse_lock.py`
- `src/adops/interface/run_command.py`
- `src/adops/interface/accept_schema_command.py`
- `tests/unit/interface/conftest.py`
- `tests/unit/interface/test_run_command.py`
- `docs/adr/0016-promotion-runs-on-a-self-hosted-runner-per-server.md`
- `docs/playbooks/promotion.md`

**How to verify**
- Per-Pipeline exclusivity under real concurrency: Run `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit/infrastructure/test_warehouse_lock.py -v`. Tests named for 'two different Pipelines at once', 'same Pipeline refused', 'stable key' and 'DuckDB ignores pipeline' all pass, and none of them is skipped.
- Warehouse-wide operations wait without starving: With ADOPS_TEST_POSTGRES_DSN set, `uv run pytest tests/unit/infrastructure/test_warehouse_lock.py -k 'starv or turn or warehouse_wide' -v` passes. The test has two threads re-taking Pipeline locks in a loop while a pipeline=None lock is requested, and that lock is acquired within its wait limit.
- Each caller passes the correct Pipeline identity: Run `grep -rn 'build_warehouse_lock\|warehouse_lock(' src/adops/interface`. Every call site either passes pipeline=<loaded Pipeline>.name or is drop_project_branch / save_settings_marker, which pass nothing and carry a one-line comment explaining why.
- Layer boundaries inside the slice: `grep -rn 'pg_advisory\|pg_try_advisory' src/adops` matches only files in src/adops/infrastructure/.

**Done when** — Every Pipeline run on Postgres holds a shared Warehouse-wide key plus an exclusive Pipeline Lock keyed by its YAML `name:`, Warehouse-wide operations take the Warehouse-wide key exclusively without starving, and DuckDB keeps its single flock, proven by test_warehouse_lock.py and test_run_command.py at 100% coverage., and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

<details><summary>Reference — full rubric</summary>

**Per-Pipeline exclusivity under real concurrency** (`pipeline-lock-exclusivity-real-postgres`, minScore 8) — On a real Postgres, two different Pipelines can hold their Pipeline Locks at the same time, the same Pipeline is refused while it is held, and pipeline_lock_key is stable across processes and uses the two-int key space. DuckDB ignores the pipeline argument and keeps its single <file>.lock flock. 10 = all of that is proven with real Postgres sessions on separate connections, including a pinned expected key value checked from a separate Python process, and a pg_locks check of lock modes (shared on the Warehouse-wide key, exclusive on the Pipeline key); 8 = the concurrency tests pass on real Postgres but lock modes are not checked through pg_locks; minScore is the acceptable bar.

Pass criteria:
- Run `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit/infrastructure/test_warehouse_lock.py -v`. Tests named for 'two different Pipelines at once', 'same Pipeline refused', 'stable key' and 'DuckDB ignores pipeline' all pass, and none of them is skipped.
- Read the tests: the two holders use two separate psycopg connections (not one shared connection, where advisory locks are re-entrant), and the 'same Pipeline refused' case raises WarehouseLocked when the timeout is small.
- Check the key from a new interpreter: `uv run python -c "from adops.infrastructure.warehouse_lock import pipeline_lock_key as k; print(k('shop_sync'))"` prints the same pair as the pinned value in the test, and both ints are within -2**31..2**31-1.
- While a Pipeline lock is held in a test or REPL, `SELECT locktype, classid, objid, objsubid, mode FROM pg_locks WHERE locktype='advisory'` shows one ShareLock row for ADVISORY_LOCK_KEY (objsubid=1) and one ExclusiveLock row for the Pipeline key (objsubid=2).
- test_lock_key_fits_a_postgres_bigint still exists and passes, and a DuckDB test shows that passing pipeline='x' still creates and flocks <file>.lock.

Failure examples:
- The tests share one connection for both holders, so 'same Pipeline refused' passes only by accident (or fails because advisory locks are re-entrant per session).
- pipeline_lock_key uses Python hash(), which is salted per process, so two run processes compute different keys for the same Pipeline and both run at once.
- The Pipeline key is folded into a single bigint that can collide with ADVISORY_LOCK_KEY, instead of using the separate two-int form.
- On exit the shared Warehouse-wide hold is released before the Pipeline key, or is never released, so a later drop-branch waits for ever.

**Warehouse-wide operations wait without starving** (`warehouse-wide-no-starvation`, minScore 8) — A Warehouse-wide (pipeline=None) lock waits for every running Pipeline, blocks new Pipeline locks while it is held, and still succeeds while two Pipelines keep taking turns, because it queues on a blocking pg_advisory_lock under a session lock_timeout. The lock_timeout expiring maps to WarehouseLocked. 10 = a turn-taking real-Postgres test proves no starvation, the lock_timeout is restored afterwards, and a waiting Pipeline drops its shared hold while it sleeps; 8 = no-starvation and timeout mapping are proven but the lock_timeout restore is not tested; minScore is the acceptable bar.

Pass criteria:
- With ADOPS_TEST_POSTGRES_DSN set, `uv run pytest tests/unit/infrastructure/test_warehouse_lock.py -k 'starv or turn or warehouse_wide' -v` passes. The test has two threads re-taking Pipeline locks in a loop while a pipeline=None lock is requested, and that lock is acquired within its wait limit.
- A test holds one Pipeline lock and shows that pipeline=None with a short timeout raises WarehouseLocked (from lock_timeout, SQLSTATE 55P03), not a raw psycopg error and not WarehouseUnreachable.
- A test holds pipeline=None and shows that a new Pipeline lock with a short timeout raises WarehouseLocked.
- Read warehouse_lock.py: after the blocking lock is taken, lock_timeout is reset (for example with RESET lock_timeout or SET LOCAL inside a transaction), so later statements on that connection are not limited by it.
- Read the wait loop: when the Pipeline key is busy, the shared Warehouse-wide hold is released before the sleep.

Failure examples:
- drop-branch still uses the try-loop, so with two Pipelines alternating it never wins and fails after 30 minutes.
- SET lock_timeout is left on the session connection after the lock is taken, so a long query run later on that connection fails with a lock-timeout error.
- A busy Pipeline key keeps the shared hold while it sleeps, so a queued drop-branch blocks every other Pipeline's new shared request and all of them stall.

**Each caller passes the correct Pipeline identity** (`callers-pass-the-right-key`, minScore 8) — Every run path (run, run --all, MCP run, the Server run op, Branch runs, accept-schema --branch) passes the Pipeline's YAML `name:` to the lock, and drop-branch and save_settings_marker pass none. 10 = the fake lock records the argument for every caller and run --all asserts one distinct name per Pipeline; 8 = all callers are asserted except one minor path that a reading of the code shows is correct; minScore is the acceptable bar.

Pass criteria:
- Run `grep -rn 'build_warehouse_lock\|warehouse_lock(' src/adops/interface`. Every call site either passes pipeline=<loaded Pipeline>.name or is drop_project_branch / save_settings_marker, which pass nothing and carry a one-line comment explaining why.
- Run `uv run pytest tests/unit/interface/test_run_command.py -k lock -v`. For a two-Pipeline Project, `run --all` records two lock calls with the two YAML names, and a Branch run records stage's lock with the Pipeline's name.
- An accept-schema test asserts that the lock received the accepted Pipeline's name.
- In a test fixture, the Pipeline file name differs from its YAML `name:` (for example pipelines/a.yml with name: shop_sync), and the recorded key is the YAML name.
- build_warehouse_lock still forwards *args, so `grep -n build_warehouse_lock tests/e2e/test_demo_sync.py` call sites still match its signature.

Failure examples:
- The lock is keyed by the file stem, so renaming a file silently changes the lock identity.
- accept-schema --branch still passes no Pipeline, so it takes the Warehouse-wide key and waits behind every running Pipeline.
- run --all takes the lock once with the first Pipeline's name for the whole loop.

**Layer boundaries inside the slice** (`slice-layer-boundaries`, minScore 8) — Advisory-lock SQL and psycopg stay in infrastructure/warehouse_lock.py, the interface only passes a Pipeline name, and no domain or application module gains a framework or os.environ import. 10 = all greps are clean and the purity test passes; 8 = clean with one harmless TYPE_CHECKING-only import; minScore is the acceptable bar.

Pass criteria:
- `grep -rn 'pg_advisory\|pg_try_advisory' src/adops` matches only files in src/adops/infrastructure/.
- `grep -n 'from adops.interface' src/adops/infrastructure/warehouse_lock.py` prints nothing.
- `grep -rnE 'import (psycopg|dlt|dagster|typer)|os\.environ' src/adops/domain src/adops/application` prints nothing new compared with `git diff main --stat`.
- `uv run pytest tests/unit/application/test_application_purity.py` passes.

Failure examples:
- validate_command.py or run_command.py builds the advisory key itself with hashlib and runs SQL directly.
- A new helper in application imports psycopg to check the Warehouse kind.

Healer hint: The most likely failure is the Warehouse-wide wait: a try-loop that starves, or a lock_timeout left set on the session. Switch pipeline=None to a blocking pg_advisory_lock under SET LOCAL lock_timeout inside a transaction, or RESET it right after the lock is taken, and map SQLSTATE 55P03 to WarehouseLocked.

</details>

### Phase 2 — Make adops schema stores safe for concurrent runs

Technical ID: `concurrent-safe-adops-stores` · Parallel Pipelines · infrastructure · medium

**Goal** — Two Pipeline runs that write Step Fingerprints, Load Records, deploy state, schema snapshots or freshness state at the same moment, even on a fresh Warehouse, never fail because both tried to create the adops schema or its tables at once. Done means: All five adops stores create their schema and tables through one concurrency-safe helper, proven by a real-Postgres test where two concurrent creators both succeed.

**Why** — Each store creates the adops schema and its table on first write, using CREATE SCHEMA/TABLE IF NOT EXISTS. On Postgres, two sessions doing this at the same instant can fail with a unique_violation on the system catalog, and the store then reports it as WarehouseUnreachable. Each store also attaches a dlt pipeline with a fixed name under the same local .adops/dlt/<env>/ folder, which two run processes would share. Per-Pipeline rows are already disjoint, so only creation and the shared working folder need fixing.

**Changes**
- Add one small shared helper in infrastructure (for example in warehouse_schemas.py or a new adops_schema helper) that runs a store's create-schema and create-table DDL inside a transaction holding pg_advisory_xact_lock on a fixed DDL key, in a namespace separate from the Pipeline Lock and dbt Lock keys. The lock is released when the transaction commits. DuckDB runs the DDL as today, because it has a single writer.
- Call the helper from all five stores in place of their own has_dataset/create_dataset plus CREATE TABLE IF NOT EXISTS code.
- Write a real-Postgres unit test that starts two threads or processes, each creating a store's tables against a freshly dropped adops schema, and asserts both succeed and the table exists once.
- Write a unit test where two processes attach the same store's fixed-name dlt pipeline under one pipelines_dir at once. If dlt writes state or schema files there on attach and the test fails, give these stores a per-process pipelines_dir (a temporary folder) instead, because they keep no local state they need between runs.
- Keep every store's public methods and error mapping unchanged.

**Files / areas**
- `src/adops/infrastructure/warehouse_schemas.py`
- `src/adops/infrastructure/step_fingerprint_store.py`
- `src/adops/infrastructure/load_history_store.py`
- `src/adops/infrastructure/deploy_state_store.py`
- `src/adops/infrastructure/schema_snapshot_store.py`
- `src/adops/infrastructure/freshness_state_store.py`
- `tests/unit/infrastructure/test_load_history_store.py`
- `tests/unit/infrastructure/test_warehouse_schemas.py`

**How to verify**
- Concurrent first-time creation succeeds: Run `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit/infrastructure -k 'concurren or race' -v`. It passes and is not skipped.
- All five stores use the single helper: `grep -nE 'create_dataset|has_dataset' src/adops/infrastructure/*_store.py` prints nothing, and every CREATE SCHEMA/TABLE string in a *_store.py file appears only as an argument to the shared helper (no store executes DDL itself).
- Store dlt pipelines don't collide on the local folder: `uv run pytest tests/unit/infrastructure -k 'pipelines_dir or attach' -v` passes. The test uses multiprocessing (not threads) and the same pipelines_dir for both processes.
- Public methods and error mapping unchanged: `git diff main -- src/adops/infrastructure/*_store.py | grep -E '^[-+]\s+def [a-z]'` shows no change to any public method signature.
- Change stays inside infrastructure: `git diff main --stat -- src/adops` lists only files under src/adops/infrastructure/.

**Done when** — All five adops stores create their schema and tables through one concurrency-safe helper, proven by a real-Postgres test where two concurrent creators both succeed., and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

<details><summary>Reference — full rubric</summary>

**Concurrent first-time creation succeeds** (`ddl-race-proven-concurrent`, minScore 8) — Two creators that start at the same instant against a freshly dropped adops schema both succeed, and each table exists exactly once. 10 = the real-Postgres test starts the creators together with a barrier, runs at least 5 rounds, covers more than one store, and fails if the helper's lock is removed; 8 = a barrier-synchronized test on one store passes reliably; minScore is the acceptable bar.

Pass criteria:
- Run `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit/infrastructure -k 'concurren or race' -v`. It passes and is not skipped.
- Read the test: it drops the adops schema first, then starts two threads or processes behind a threading.Barrier or multiprocessing.Barrier, and both creators finish without an exception.
- After the test, `SELECT count(*) FROM information_schema.tables WHERE table_schema='adops' AND table_name=<store table>` returns 1.
- Comment out the advisory lock call in the helper and re-run the test in a loop (for example `for i in $(seq 10); do uv run pytest <test> -q || break; done`). It fails at least once, which shows the test really races.

Failure examples:
- The two creators run one after the other, with no barrier, so the race never happens and the test passes with or without the fix.
- The helper uses session-level pg_advisory_lock instead of pg_advisory_xact_lock and never unlocks it, so the second store's DDL on a pooled connection deadlocks.
- The DDL lock key shares the Pipeline Lock's two-int namespace, so a Pipeline whose hash collides blocks store creation.

**All five stores use the single helper** (`one-helper-all-five-stores`, minScore 8) — step_fingerprint, load_history, deploy_state, schema_snapshot and freshness_state stores all create their schema and tables only through the one shared helper, and DuckDB keeps running its DDL as today. 10 = no store keeps its own create code, and each store has a test showing it calls the helper on both Warehouse kinds; 8 = all five use the helper and the DuckDB path is tested once; minScore is the acceptable bar.

Pass criteria:
- `grep -nE 'create_dataset|has_dataset' src/adops/infrastructure/*_store.py` prints nothing, and every CREATE SCHEMA/TABLE string in a *_store.py file appears only as an argument to the shared helper (no store executes DDL itself).
- `grep -ln '<helper name>' src/adops/infrastructure/*_store.py | wc -l` prints 5.
- `uv run pytest tests/unit/infrastructure -k 'store' -q` passes on DuckDB (with no DSN set) and on Postgres (with the DSN set).

Failure examples:
- freshness_state_store.py was missed and still has its own CREATE TABLE IF NOT EXISTS, so the race remains for freshness writes.
- The helper takes pg_advisory_xact_lock even on DuckDB and crashes there.

**Store dlt pipelines don't collide on the local folder** (`dlt-working-folder-safe`, minScore 7) — Two processes attaching the same store's fixed-name dlt pipeline under one pipelines_dir at once both succeed. Either that is proven directly, or the stores use a per-process temporary pipelines_dir that is cleaned up. DltSync's own local state folder is not changed. 10 = a two-process test passes, any temporary folder is removed, and DltSync's folder is untouched; 8 = the two-process test passes; minScore is the acceptable bar.

Pass criteria:
- `uv run pytest tests/unit/infrastructure -k 'pipelines_dir or attach' -v` passes. The test uses multiprocessing (not threads) and the same pipelines_dir for both processes.
- If temporary folders are used: after the test suite, `ls ${TMPDIR:-/tmp} | grep -c adops` shows no growing pile of folders left behind (TemporaryDirectory or cleanup in a finally block).
- `git diff main -- src/adops/infrastructure/dlt_sync.py` does not change local_state_dir, because Sync state must persist.

Failure examples:
- The test uses two threads in one process, so it cannot catch file-level collisions between processes.
- Each store's temporary folder is created with mkdtemp and never deleted, so every run leaks a folder.
- DltSync was also switched to a temporary folder, so Incremental Cursors stop surviving between local runs.

**Public methods and error mapping unchanged** (`store-contract-unchanged`, minScore 8) — Every store keeps its public method signatures, and an unreachable Warehouse is still reported as WarehouseUnreachable, while a catalog unique_violation during creation no longer surfaces. 10 = signatures are unchanged in the diff, the unreachable-DSN tests still pass, and a test shows the helper does not swallow non-race errors; 8 = signatures and the existing tests are unchanged; minScore is the acceptable bar.

Pass criteria:
- `git diff main -- src/adops/infrastructure/*_store.py | grep -E '^[-+]\s+def [a-z]'` shows no change to any public method signature.
- Existing store tests that point at an unreachable DSN still pass and assert WarehouseUnreachable: `uv run pytest tests/unit/infrastructure -k unreachable -q`.
- Read the helper: it does not catch broad Exception or psycopg.Error and then continue.

Failure examples:
- The helper catches psycopg.errors.UniqueViolation and every other psycopg.Error and carries on, so a refused connection later shows up as a confusing missing-table error.
- A store method gained a required parameter, which breaks its callers in application.

**Change stays inside infrastructure** (`infrastructure-only-layer`, minScore 8) — The helper and all store edits live in src/adops/infrastructure, they import nothing from interface, and application ports stay unchanged. 10 = the greps are clean and the ports file has no diff; 8 = the same with a trivial docstring-only touch elsewhere; minScore is the acceptable bar.

Pass criteria:
- `git diff main --stat -- src/adops` lists only files under src/adops/infrastructure/.
- `grep -rn 'from adops.interface' src/adops/infrastructure/` prints nothing.
- `git diff main -- src/adops/application/ports.py` is empty.

Failure examples:
- The DDL lock is taken from interface/run_command.py before the stores are called, instead of inside the stores.

Healer hint: The most likely failure is a race test that never really races, because there is no barrier or it uses threads on one connection. Start two processes behind a multiprocessing.Barrier against a freshly dropped adops schema, and confirm the test fails with the lock removed.

</details>

### Phase 3 — Add the dbt Lock around Postgres Transforms

Technical ID: `dbt-lock-around-transforms` · dbt Lock · cross-cutting · medium

**Goal** — On a Postgres Warehouse, every dbt Transform Step holds one Warehouse-wide dbt Lock for the length of dbt build, so Transforms from Parallel Pipelines never overlap. A dbt Lock still busy after the wait ends the run with a plain 'busy' Step error that is not retried. Done means: On Postgres, every dbt Transform Step runs inside LockedTransform's Warehouse-wide dbt Lock, and a busy dbt Lock ends the Step with a non-retryable TransformBusyError, proven by unit tests at 100% coverage.

**Why** — A Transform builds the whole dbt project with no model selection, so two Transforms at once would rebuild the same models over each other. This is one small slice across layers (an infrastructure Transform wrapper, one new application Step error, and the interface wiring in build_transform), roughly 200 lines in 8 files, and no other phase uses its pieces. The wrapper keeps the Transform port unchanged and keeps dbt and psycopg out of the application layer.

**Changes**
- Add dbt_lock(warehouse, timeout) in warehouse_lock.py. It takes an exclusive two-int advisory lock on a fixed dbt namespace key, separate from the Pipeline Lock keys, on Postgres only, with the same wait loop. It raises WarehouseLocked when the wait ends.
- Add a LockedTransform class in dbt_transform.py that wraps any Transform and runs the wrapped run() inside dbt_lock. It satisfies the existing Transform Protocol in ports.py unchanged.
- In run_command.build_transform (line 164) and the Branch per-Step build_transform (line 722), wrap DbtTransform in LockedTransform when the Warehouse is Postgres. Pass the same lock timeout the run uses for its Pipeline Lock: 30 minutes for the CLI and the Server, 0 for MCP, so MCP keeps its fail-fast 'busy' reply. Do not wrap on DuckDB, where the flock already serializes everything.
- In run_pipeline.py, add TransformBusyError(StepError) with a plain message such as 'another Transform is building the dbt project on this Warehouse; try again when it finishes'. In PlannedTransformStep._run, catch WarehouseLocked before the generic CRASHED branch and raise TransformBusyError. Do NOT add it to RETRYABLE_ERRORS.
- Lock order is always Pipeline Lock, then dbt Lock, because the dbt Lock is only taken inside a Transform Step of a run that already holds its Pipeline Lock. State this in the LockedTransform docstring.
- Add unit tests: a real-Postgres test that two dbt_lock holders cannot overlap; LockedTransform releases on success and on error; the WarehouseLocked to TransformBusyError mapping and that it is not retryable; build_transform wraps only on Postgres.
- For MCP runs (lock timeout 0), check the dbt Lock with one try before the run starts on a Postgres Warehouse whose Pipeline has a Transform Step, so MCP still answers 'busy' up front instead of loading data and failing at the Transform; the run itself still takes the dbt Lock in the Transform Step.

**Files / areas**
- `src/adops/infrastructure/warehouse_lock.py`
- `src/adops/infrastructure/dbt_transform.py`
- `src/adops/application/run_pipeline.py`
- `src/adops/interface/run_command.py`
- `tests/unit/infrastructure/test_dbt_transform.py`
- `tests/unit/application/test_run_pipeline.py`
- `tests/unit/interface/test_run_command.py`
- `src/adops/interface/mcp_server.py`

**How to verify**
- dbt Lock excludes overlapping Transforms on real Postgres: Run `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit/infrastructure/test_warehouse_lock.py -k dbt -v`. It passes and is not skipped.
- LockedTransform always releases: `uv run pytest tests/unit/infrastructure/test_dbt_transform.py -k Locked -v` passes, with cases where the wrapped Transform returns, raises a StepError, and raises RuntimeError.
- Busy dbt Lock maps to a non-retryable TransformBusyError: `uv run pytest tests/unit/application/test_run_pipeline.py -k busy -v` passes.
- Wrapped only on Postgres, on every build path, with the run's timeout: `uv run pytest tests/unit/interface/test_run_command.py -k 'transform or dbt' -v` passes, with a DuckDB case returning a bare DbtTransform and a Postgres case returning LockedTransform.
- Application gains only a port-level error: `git diff main -- src/adops/application` shows only TransformBusyError, the except clause and its import from application.ports.

**Done when** — On Postgres, every dbt Transform Step runs inside LockedTransform's Warehouse-wide dbt Lock, and a busy dbt Lock ends the Step with a non-retryable TransformBusyError, proven by unit tests at 100% coverage., and every check under *How to verify* passes its bar.

**Depends on** — Lock each run under its own Pipeline name

**Guards**
- g4: the only application change is TransformBusyError and catching the WarehouseLocked port error already defined in application/ports.py; no dlt, dbt, dagster or psycopg import enters application, and tests/unit/application/test_application_purity.py stays green
- g5: the MCP pre-check changes only how the existing run tool waits; no MCP tool is added or renamed and tests/unit/interface/test_mcp_server.py TOOLS stays unchanged

<details><summary>Reference — full rubric</summary>

**dbt Lock excludes overlapping Transforms on real Postgres** (`dbt-lock-mutual-exclusion`, minScore 8) — dbt_lock takes an exclusive advisory lock on a dbt namespace key that is distinct from every Pipeline Lock key and the DDL key, so two holders on separate connections never overlap, and the second one raises WarehouseLocked when its wait ends. 10 = the real-Postgres test shows no overlap using recorded enter/exit timestamps, and a test asserts the dbt key differs from pipeline_lock_key for sample names and from the DDL key; 8 = the overlap refusal is proven on real Postgres; minScore is the acceptable bar.

Pass criteria:
- Run `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit/infrastructure/test_warehouse_lock.py -k dbt -v`. It passes and is not skipped.
- The test holds dbt_lock on one connection and shows that a second dbt_lock with timeout=0 raises WarehouseLocked, then that it succeeds once the first is released.
- A test or assertion shows the dbt key namespace differs from pipeline_lock_key's namespace constant and from the DDL key.
- With the DSN unset, dbt_lock on a DuckDB Warehouse does nothing and yields at once.

Failure examples:
- The dbt Lock reuses ADVISORY_LOCK_KEY, so a Transform blocks behind the shared holds of every running Pipeline and deadlocks with its own run.
- dbt_lock opens its connection from a pool and returns it while the lock is still held, so the lock leaks to an unrelated session.

**LockedTransform always releases** (`locked-transform-releases`, minScore 8) — LockedTransform runs the wrapped run() inside dbt_lock and releases the lock on success, on a raised StepError and on an unexpected exception, while satisfying the unchanged Transform Protocol. 10 = release is proven on all three paths by re-acquiring from another connection, and the Protocol check is static (pyright or an isinstance check against the runtime_checkable Protocol); 8 = success and error release are proven; minScore is the acceptable bar.

Pass criteria:
- `uv run pytest tests/unit/infrastructure/test_dbt_transform.py -k Locked -v` passes, with cases where the wrapped Transform returns, raises a StepError, and raises RuntimeError.
- After each case, the test acquires the dbt Lock again with timeout=0 and succeeds.
- `git diff main -- src/adops/application/ports.py` is empty, so the Transform Protocol is unchanged.
- The LockedTransform docstring is in place, and `grep -n 'Pipeline Lock' src/adops/infrastructure/dbt_transform.py` shows the lock order there.

Failure examples:
- The lock is released only after a successful run(), so one failed dbt build blocks every later Transform on the Warehouse until the process exits.
- LockedTransform adds a new method that run_pipeline must call, which changes the port.

**Busy dbt Lock maps to a non-retryable TransformBusyError** (`busy-is-a-plain-non-retried-step-error`, minScore 8) — A WarehouseLocked raised inside PlannedTransformStep._run becomes a TransformBusyError with a plain message, it is caught before the generic CRASHED branch, it is not in RETRYABLE_ERRORS, and other errors are not turned into 'busy'. 10 = tests prove the mapping, that it is attempted exactly once even when retries are configured, the exact message, and that an unrelated exception is still CRASHED; 8 = the mapping and non-retry are tested; minScore is the acceptable bar.

Pass criteria:
- `uv run pytest tests/unit/application/test_run_pipeline.py -k busy -v` passes.
- A test gives a Transform that raises WarehouseLocked, sets retries > 0, and asserts that the Transform was called once and that the Step outcome carries TransformBusyError with the message 'another Transform is building the dbt project on this Warehouse; try again when it finishes' (or the chosen fixed text).
- `grep -n 'RETRYABLE_ERRORS' src/adops/application/run_pipeline.py` shows a tuple that does not include TransformBusyError or WarehouseLocked.
- A test where the Transform raises RuntimeError still ends CRASHED, not busy.

Failure examples:
- The except clause catches Exception and calls everything 'busy', which hides real dbt crashes.
- TransformBusyError subclasses a retryable error, so a busy Step retries three times and holds the Pipeline Lock for 90 minutes.

**Wrapped only on Postgres, on every build path, with the run's timeout** (`wiring-postgres-only-with-run-timeouts`, minScore 8) — Both build_transform sites (the main one and the Branch per-Step one) wrap DbtTransform in LockedTransform only on Postgres. They pass 30 minutes for the CLI and the Server and 0 for MCP. MCP does a one-try dbt Lock pre-check before loading data, only for Postgres Pipelines that have a Transform Step, and releases it again. 10 = all of this is asserted, including that the pre-check is released before the run's own Transform takes the lock; 8 = both sites, the timeouts and the Postgres-only wrapping are asserted; minScore is the acceptable bar.

Pass criteria:
- `uv run pytest tests/unit/interface/test_run_command.py -k 'transform or dbt' -v` passes, with a DuckDB case returning a bare DbtTransform and a Postgres case returning LockedTransform.
- `grep -n 'LockedTransform' src/adops/interface/run_command.py` shows the wrap at both the main build_transform and the Branch per-Step build_transform.
- A test asserts the timeout is 1800 seconds for CLI and Server runs and 0 for MCP runs.
- An MCP test with a held dbt Lock returns the 'busy' reply before any Sync Step runs (the Sync fake records no calls). A test with a free dbt Lock shows that the run's Transform then takes the lock without finding it busy, so the pre-check did not keep it.
- An MCP test for a Pipeline with no Transform Step does no dbt Lock pre-check.
- `uv run pytest tests/unit/interface/test_mcp_server.py` passes with TOOLS unchanged (g5).

Failure examples:
- The Branch per-Step build_transform is not wrapped, so Branch runs rebuild dbt models alongside a stage Transform.
- The MCP pre-check takes the dbt Lock on its own connection and keeps it, so the same run's Transform finds the Warehouse 'busy' because of itself.
- MCP is given the 30-minute timeout, so the Assistant hangs instead of answering 'busy'.

**Application gains only a port-level error** (`application-stays-pure`, minScore 9) — The only application change is TransformBusyError plus catching the WarehouseLocked already defined in application/ports.py. No dbt, psycopg, dlt or dagster import and no infrastructure import enters application. 10 = the greps are clean, the purity test passes, and the diff touches only those lines; 8 = clean, with a small unrelated tidy-up; minScore is the acceptable bar.

Pass criteria:
- `git diff main -- src/adops/application` shows only TransformBusyError, the except clause and its import from application.ports.
- `grep -rnE 'import (dbt|psycopg|dlt|dagster)|from adops\.infrastructure' src/adops/application` prints nothing.
- `uv run pytest tests/unit/application/test_application_purity.py` passes.

Failure examples:
- run_pipeline.py imports WarehouseLocked from adops.infrastructure.warehouse_lock instead of the port, which breaks the layer rule.

Healer hint: The most likely failure is the MCP pre-check or the Branch build path: the pre-check keeps the dbt Lock so the run's own Transform finds it busy, or the Branch site is left unwrapped. Release the pre-check lock in a finally block before the run starts, and grep both build_transform sites for LockedTransform.

</details>

### Phase 4 — Allow parallel Pipeline runs on Postgres Servers

Technical ID: `parallel-run-slots-on-postgres-servers` · Server · cross-cutting · medium

**Goal** — A Server on a Postgres Warehouse starts runs of different Pipelines at the same time, with one Run Slot per Pipeline. A Server on DuckDB still runs one run at a time. A Postgres Server e2e case shows two Pipelines' runs overlapping and the same Pipeline never running twice at once. `adops validate` refuses a Project where two Pipeline files share a `name:` or two Pipelines sync the same source table. Done means: A new Postgres-only case in tests/e2e/test_server.py passes in the existing 'Server on Postgres' CI job, showing a shop_sync run and a stats_sync run in progress at the same time and no Pipeline ever running twice at once.

**Why** — The shipped server/dagster.yaml allows one run in total (max_concurrent_runs: 1), and jobs carry no tag the run queue can limit by. Discovery found that Dagster 1.13.30's queued run coordinator supports per-tag limits, including one run per unique tag value. One static dagster.yaml with a per-Pipeline tag limit and a 'serial' tag that only DuckDB jobs carry covers both Warehouse kinds without rendering config per kind. It is one small slice across layers (the Server template and Dagster job tags in infrastructure, the validate refusals and the Server comment in interface). max_concurrent_runs 4 is a deliberately small ceiling: the per-Pipeline tag limit is what really bounds runs, and 4 keeps a small Server's memory bounded until the soak test measures it.

**Changes**
- In validate_project, add two cross-Pipeline problems with sanitized messages: two Pipeline files with the same `name:` (naming both files), and two Pipelines that sync the same source+table (naming both Pipelines and the table). Today it silently keys a dict by name (validate_command.py:69). These refusals make the YAML name a safe Pipeline Lock identity before parallel Run Slots are switched on: two Pipelines with the same name would share Fingerprint and Load Record rows without sharing a lock, and two Pipelines syncing one source table would race on raw_<source>.<table> and its dlt staging copy.
- In src/adops/templates/server/dagster.yaml, set max_concurrent_runs: 4 and add tag_concurrency_limits: [{key: adops/pipeline, value: {applyLimitPerUniqueValue: true}, limit: 1}, {key: adops/serial, limit: 1}]. Rewrite its comment: one run per Pipeline on Postgres, one run in total on DuckDB.
- In build_server_definitions (dagster_server.py), give every @job tags={'adops/pipeline': <Pipeline name>}, plus 'adops/serial': 'true' when the served Environment's Warehouse is DuckDB. These are job-level tags, so the coordinator sees them at queue time. Rewrite the module docstring (lines 3-4), which says a run 'holds the Server's single run slot'.
- Update the comment at server.py:137-138: on Postgres a waiting run holds only its own Pipeline's Run Slot.
- Unit tests in test_dagster_server.py: jobs carry the adops/pipeline tag; only DuckDB jobs carry adops/serial; the shipped dagster.yaml parses and has the two limits.
- In tests/e2e/test_server.py, move held_postgres_lock and stage_lock_is_free to pipeline_lock_key('shop_sync'). Add ONE Postgres-only case: write a second Pipeline file (for example stats_sync, a full_refresh Sync of shop.customer_stats only, which shop_sync does not sync) on an every-minute Schedule; hold stats_sync's Pipeline Lock from the test so its run stays in progress; assert a shop_sync run starts and succeeds while it is in progress; release; then assert from Dagster run records that no two runs of the same Pipeline overlapped. Start the case after shop_sync has loaded raw_shop once.
- Add a Postgres clarification to ADR-0014 ('one run at a time per Server' becomes one run per Pipeline on Postgres, one in total on DuckDB). Add to promotion.md how an existing Project's Server picks this up: copy the new server/dagster.yaml, because `adops init` only copies it once.

**Files / areas**
- `src/adops/templates/server/dagster.yaml`
- `src/adops/infrastructure/dagster_server.py`
- `src/adops/interface/server.py`
- `tests/unit/infrastructure/test_dagster_server.py`
- `tests/e2e/test_server.py`
- `docs/adr/0014-schedules-run-on-a-pull-based-server.md`
- `docs/playbooks/promotion.md`
- `src/adops/interface/validate_command.py`
- `tests/unit/interface/test_validate_command.py`

**How to verify**
- Shipped dagster.yaml is accepted by Dagster: `uv run pytest tests/unit/infrastructure/test_dagster_server.py -k 'yaml or limit' -v` passes.
- Jobs carry the right queue-time tags: `uv run pytest tests/unit/infrastructure/test_dagster_server.py -k tag -v` passes.
- Postgres e2e shows real overlap and no same-Pipeline overlap: Run `uv run pytest tests/e2e -m e2e -k 'test_server and postgres' --durations=10`. It passes, and the new case's duration is 360 seconds or less.
- Dagster stays in infrastructure, interface only wires: `grep -rn 'dagster' src/adops/domain src/adops/application` prints nothing.
- validate refuses duplicate names and shared source tables: Run `uv run pytest tests/unit/interface/test_validate_command.py -v`. There are tests for a duplicate `name:` (the message contains both file names) and for a shared source+table (the message contains both Pipeline names and the table).

**Done when** — A new Postgres-only case in tests/e2e/test_server.py passes in the existing 'Server on Postgres' CI job, showing a shop_sync run and a stats_sync run in progress at the same time and no Pipeline ever running twice at once., and every check under *How to verify* passes its bar.

**Depends on** — Make adops schema stores safe for concurrent runs, Add the dbt Lock around Postgres Transforms, Lock each run under its own Pipeline name

**Guards**
- g2: no new template file is added; src/adops/templates/server/dagster.yaml is already in the CI wheel list and stays there
- g3: the new case is added to tests/e2e/test_server.py inside the existing 'Server on Postgres' matrix job (selected by -k 'test_server and postgres'); it must add no more than about 6 minutes so the job stays under timeout-minutes 20; no new CI job
- g5: no MCP tool changes; tests/unit/interface/test_mcp_server.py stays unchanged

**Rollback** — Revert src/adops/templates/server/dagster.yaml to max_concurrent_runs: 1 without tag limits. Servers already copied with the new file can be put back by copying the old one, and the job tags have no effect without the limits. The per-Pipeline Pipeline Lock still prevents double runs either way.

<details><summary>Reference — full rubric</summary>

**Shipped dagster.yaml is accepted by Dagster** (`dagster-accepts-shipped-config`, minScore 8) — src/adops/templates/server/dagster.yaml sets max_concurrent_runs: 4 and the two tag_concurrency_limits, under the queued run coordinator's config, in a form that Dagster 1.13.30's own config schema accepts, not just one that YAML parses. 10 = a unit test validates the file through Dagster's instance config schema and asserts both limits, including applyLimitPerUniqueValue; 8 = a unit test parses the file and asserts both limits at the right nesting; minScore is the acceptable bar.

Pass criteria:
- `uv run pytest tests/unit/infrastructure/test_dagster_server.py -k 'yaml or limit' -v` passes.
- Validate the file with Dagster itself: load a DagsterInstance from a temporary DAGSTER_HOME holding this dagster.yaml (for example `DAGSTER_HOME=$(mktemp -d) && cp src/adops/templates/server/dagster.yaml $DAGSTER_HOME/ && uv run python -c 'from dagster import DagsterInstance; i=DagsterInstance.get(); print(i.run_coordinator)'`), and it loads without a config error.
- The file has run_coordinator.config.max_concurrent_runs == 4 and tag_concurrency_limits containing {key: adops/pipeline, value: {applyLimitPerUniqueValue: true}, limit: 1} and {key: adops/serial, limit: 1}.
- `uv build --wheel && unzip -l dist/*.whl | grep -F adops/templates/server/dagster.yaml` finds the file (g2).

Failure examples:
- tag_concurrency_limits is placed at the top level instead of under run_coordinator.config, so Dagster ignores it and the 4 runs have no per-Pipeline cap.
- applyLimitPerUniqueValue is misspelled (for example apply_limit_per_unique_value), so the limit applies to all Pipelines together and the Server becomes serial again.

**Jobs carry the right queue-time tags** (`job-tags-identify-slot`, minScore 8) — Every @job from build_server_definitions has job-level tags {'adops/pipeline': <YAML name:>}, and only DuckDB-served jobs also carry 'adops/serial': 'true'. 10 = tests cover a two-Pipeline Project on both Warehouse kinds and assert the tags on the job definition and on a run created from a schedule tick; 8 = the job-definition tags are asserted for both kinds; minScore is the acceptable bar.

Pass criteria:
- `uv run pytest tests/unit/infrastructure/test_dagster_server.py -k tag -v` passes.
- For a Postgres Environment, each job's .tags equals {'adops/pipeline': name} with no adops/serial key. For DuckDB, each job also has adops/serial == 'true'.
- The tag value is the Pipeline's YAML name (a fixture whose file name differs from its name: proves this).
- `grep -n 'single run slot' src/adops/infrastructure/dagster_server.py` prints nothing, because the old module docstring is rewritten.

Failure examples:
- The tags are set on the op or the ScheduleDefinition instead of the job, so runs from manual launches have no tag and are never limited.
- adops/serial is added on every Warehouse kind, so Postgres Servers stay fully serial.

**Postgres e2e shows real overlap and no same-Pipeline overlap** (`e2e-proves-overlap-and-no-double-run`, minScore 8) — The new Postgres-only case in tests/e2e/test_server.py shows from Dagster run records that a shop_sync run started and succeeded while a stats_sync run was in progress, and that no two runs of the same Pipeline had intersecting time windows, all inside the existing job's time budget. 10 = the overlap is proven by intersecting start/end timestamps from run records, the no-double-run check covers every run in the case, and the case adds 6 minutes or less; 8 = both properties are asserted and the job stays under 20 minutes; minScore is the acceptable bar.

Pass criteria:
- Run `uv run pytest tests/e2e -m e2e -k 'test_server and postgres' --durations=10`. It passes, and the new case's duration is 360 seconds or less.
- Read the case: stats_sync syncs only shop.customer_stats in full_refresh mode, and `adops validate` passes on the two-Pipeline Project (no shared table).
- It asserts that shop_sync's run start_time is after stats_sync's start and before stats_sync's end, using run records rather than wall-clock sleeps alone.
- It loops over the run records grouped by the adops/pipeline tag and asserts that no two runs of the same Pipeline have intersecting [start, end] windows.
- held_postgres_lock and stage_lock_is_free use pipeline_lock_key('shop_sync'): `grep -n pipeline_lock_key tests/e2e/test_server.py`.
- `uv run pytest tests/e2e -m e2e -k 'test_demo_sync or (test_server and duckdb)'` still passes, so the DuckDB Server stays serial.

Failure examples:
- The case only asserts that shop_sync eventually succeeded, which would also pass on a fully serial Server once stats_sync finished.
- stats_sync also syncs shop.orders, so validate refuses the Project or the two Pipelines race on raw_shop.
- The case waits for several every-minute ticks in a row and pushes the Postgres job over its 20-minute timeout.

**Dagster stays in infrastructure, interface only wires** (`server-layer-boundaries`, minScore 8) — Dagster imports and tag logic stay in infrastructure/dagster_server.py and the template. interface/server.py changes only its wiring and comment. Domain and application gain no dagster import. 10 = all greps are clean and the server.py diff is the comment plus nothing more than passing the Warehouse kind; 8 = clean, with a small extra interface change; minScore is the acceptable bar.

Pass criteria:
- `grep -rn 'dagster' src/adops/domain src/adops/application` prints nothing.
- `grep -n 'from adops.interface' src/adops/infrastructure/dagster_server.py` prints nothing.
- `git diff main -- src/adops/interface/server.py` shows only the Run Slot comment at lines 137-138 and, at most, passing the served Warehouse kind into build_server_definitions.
- `uv run pytest tests/unit/interface/test_mcp_server.py` passes with TOOLS unchanged (g5).

Failure examples:
- interface/server.py builds the Dagster tags itself, so tag logic is split across layers and the unit tests in test_dagster_server.py miss it.

**validate refuses duplicate names and shared source tables** (`validate-refuses-ambiguous-lock-identity`, minScore 8) — `adops validate` reports a problem when two Pipeline files share a `name:` (naming both files) and when two Pipelines sync the same source+table (naming both Pipelines and the table), with sanitized messages, and does not flag the same table name under different Sources. 10 = both refusals, the different-Source negative case and a three-file case are tested, and the CLI exit code is non-zero; 8 = both refusals and the negative case are tested; minScore is the acceptable bar.

Pass criteria:
- Run `uv run pytest tests/unit/interface/test_validate_command.py -v`. There are tests for a duplicate `name:` (the message contains both file names) and for a shared source+table (the message contains both Pipeline names and the table).
- A test with shop.orders in one Pipeline and crm.orders in another produces no problem.
- Messages contain no absolute paths, DSNs or secrets: the tests assert the exact text or that tmp_path does not appear in it.
- In a scratch Project, copy a Pipeline file under a new file name and run `uv run adops validate`. It exits non-zero and prints both file names.

Failure examples:
- A duplicate name still silently overwrites the dict entry at validate_command.py:69, so only the last file is checked.
- The shared-table check compares only table names, so shop.orders and crm.orders are wrongly refused.
- The message prints the absolute path of each Pipeline file.

Healer hint: The most likely failure is a config that YAML parses but Dagster ignores: tag_concurrency_limits at the wrong nesting level, or a misspelled applyLimitPerUniqueValue. Validate the file against Dagster's instance config schema in a unit test, and assert the overlap in e2e from run-record timestamps rather than from eventual success.

</details>

### Phase 5 — Add the adops backfill command

Technical ID: `adops-backfill-command` · Backfill · cross-cutting · medium

**Goal** — A user can type `adops backfill <pipeline> <table> --from <date> --env <env>`. It runs the whole Pipeline from Step 1 under that Pipeline's Pipeline Lock (30-minute wait), with only the named table's Incremental Cursor rewound, and then the Later Steps run under the usual rules. Bad input is refused with a clear, sanitized message, and the command is never exposed as an MCP tool. DltSync can be built with a Cursor Rewind for one Incremental table. For that one run, the table reloads Source rows with cursor >= the given start and merges them by primary key. Every other table syncs from its saved Incremental Cursor, and afterwards the rewound table's Incremental Cursor ends at the newest cursor value, not at the start. Done means: `adops backfill <pipeline> <table> --from <date> --env <env>` works end to end, proven by the new e2e case in tests/e2e/test_demo_sync.py (no duplicate rows, updated values, Incremental Cursor ends at the newest value) plus unit tests at 100% coverage.

**Why** — Backfill is the operator's way to reload a window of changed Source rows without a Full Refresh. Running it through the same run path as `adops run` means it automatically gets the Pipeline Lock, Run Log, Load Records, OpenTelemetry (OTel) export, Reverse Sync Preview-versus-write rules, the Breaking Change halt and Step Fingerprint saving. The --from parsing and the refusals stay in this command module, because a separate domain type for one CLI argument would be ceremony. dlt ignores a new initial_value once state exists, and its end_value mode skips saving state. So a backfill has to rewrite that one resource's saved state for the run. Discovery found that dlt 1.32.0 exposes the state through Pipeline.managed_state(extract_state=True). How the rewind interacts with dlt's state restore from the Warehouse is genuinely uncertain, so it gets its own tests inside this phase, including one from an empty local folder. The rewind and the command ship together because the rewind has no other user. It is one small slice across layers (infrastructure adapter plus its interface callers), with no piece used by another phase on its own.

**Changes**
- Add a small frozen dataclass CursorRewind(table: str, start: datetime) in dlt_sync.py and an optional DltSync constructor argument `rewind: CursorRewind | None = None`. The Sync Protocol in ports.py does not change.
- In sync(), when rewind names a table in this Step: first bring state up to date from the Warehouse (restore_from_destination is on). Then, inside pipeline.managed_state(extract_state=True), set that resource's incremental state for its cursor column to last_value = start_value = rewind.start and clear unique_hashes, before pipeline.run. dlt's max() then leaves state at the newest loaded cursor.
- Leave every other resource's state untouched, and keep write_disposition='merge' with primary_key, as today.
- If dlt cannot compare the start with the cursor column (the column is not a date or timestamp), raise SyncFailedError with a fixed, sanitized message: '<table>: its cursor column is not a date or timestamp, so it cannot be backfilled from a date'.
- Unit tests on a DuckDB Warehouse and on Postgres at ADOPS_TEST_POSTGRES_DSN, using the Source fixture the existing test_dlt_sync.py tests use: rows changed inside the window are updated and no duplicates appear; another table in the same Step does not reload old rows; the state after the run equals the newest cursor; a following normal Sync reads only new rows; a non-date cursor gives the fixed error.
- Add a rewind test that starts from an EMPTY local .adops/dlt/<env> folder against a Warehouse that already holds saved dlt state (as a fresh Server or CI runner does): the rows in the window are still reloaded and the Incremental Cursor ends at the newest value, so dlt's restore from the Warehouse never overwrites the rewind.
- Create src/adops/interface/backfill_command.py with backfill(pipeline, table, --from, --env='dev'). Resolve the Environment with pick_environment, exactly as `run` does, so any Environment `run` accepts is allowed and an unknown one is refused.
- Parse --from as YYYY-MM-DD (midnight) or an ISO timestamp. A value with no timezone is read in the Project's settings timezone. Refuse an unparseable value with a message that shows both accepted forms.
- Refuse with sanitized messages: an unknown Pipeline; a table that no Sync Step of the Pipeline syncs; a table whose mode is full_refresh rather than incremental.
- Thread an optional rewind through run_project, then run_in_environment, then build_sync (run_command.py:125-133), so build_sync passes CursorRewind to DltSync. Run from Step 1 (no resume_from) with every Later Step and no changed-only filter.
- Register the command in cli.py with app.command()(backfill).
- Unit tests in test_backfill_command.py for each refusal, timezone handling, and that run_project receives the rewind and the 30-minute lock timeout.
- Add ONE e2e case to tests/e2e/test_demo_sync.py: sync stage, update some demo orders rows (moving their cursor into the window), run `adops backfill shop_sync orders --from <date> --env stage`, then assert raw orders has no duplicate primary keys and shows the updated values, a Load Record was written, and a following `adops run` reloads nothing old.
- Add a short 'Backfill one table' section to docs/playbooks/promotion.md: what it does, an example, that it waits for a running Pipeline instead of needing a Server pause, and that in stage and prod it really runs Reverse Sync.

**Files / areas**
- `src/adops/infrastructure/dlt_sync.py`
- `tests/unit/infrastructure/test_dlt_sync.py`
- `src/adops/interface/backfill_command.py`
- `src/adops/interface/cli.py`
- `src/adops/interface/run_command.py`
- `tests/unit/interface/test_backfill_command.py`
- `tests/e2e/test_demo_sync.py`
- `docs/playbooks/promotion.md`

**How to verify**
- Rewound table reloads the window with no duplicates and the cursor ends at newest: Run `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit/infrastructure/test_dlt_sync.py -k rewind -v`. The DuckDB and Postgres variants both pass and are not skipped.
- Only the named table rewinds, even from an empty local folder: `uv run pytest tests/unit/infrastructure/test_dlt_sync.py -k 'rewind and (other or sibling)' -v` passes: a second Incremental table in the same Step loads only rows newer than its saved cursor.
- Command refuses bad input clearly and reads dates in the Project timezone: Run `uv run pytest tests/unit/interface/test_backfill_command.py -v`. It covers each refusal and asserts exit_code != 0 and the message text.
- Backfill goes through run_project with lock, Later Steps and records: A unit test in test_backfill_command.py asserts that run_project received rewind=CursorRewind(table, start), a lock timeout of 1800 seconds, resume_from=None and no changed-only filter.
- CLI-only command with dlt kept in infrastructure: `grep -n backfill src/adops/interface/mcp_server.py` prints nothing, and `git diff main -- tests/unit/interface/test_mcp_server.py` is empty (g5).

**Done when** — `adops backfill <pipeline> <table> --from <date> --env <env>` works end to end, proven by the new e2e case in tests/e2e/test_demo_sync.py (no duplicate rows, updated values, Incremental Cursor ends at the newest value) plus unit tests at 100% coverage., and every check under *How to verify* passes its bar.

**Depends on** — Lock each run under its own Pipeline name

**Guards**
- g3: the case goes in tests/e2e/test_demo_sync.py, which runs in the existing 'sync and Server on DuckDB' matrix job; it reuses the already-synced demo stage and must keep the job under timeout-minutes 20; no new CI job
- g5: backfill is registered only in cli.py, not in mcp_server.py; tests/unit/interface/test_mcp_server.py (its pinned TOOLS set at line 70 and the assertion at line 624) stays unchanged and proves backfill is not an Assistant tool

<details><summary>Reference — full rubric</summary>

**Rewound table reloads the window with no duplicates and the cursor ends at newest** (`rewind-reloads-window-by-merge`, minScore 8) — With a CursorRewind, the named Incremental table reloads Source rows with cursor >= start, merges them by primary key (updated values, no duplicates), and afterwards its saved cursor equals the newest loaded cursor value, so the next normal Sync reads only new rows. This holds on DuckDB and on Postgres. 10 = all of that on both Warehouse kinds, including a row exactly at the start boundary (proving unique_hashes was cleared), with the saved cursor read back from dlt state; 8 = all of that on both kinds without the boundary-row case; minScore is the acceptable bar.

Pass criteria:
- Run `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit/infrastructure/test_dlt_sync.py -k rewind -v`. The DuckDB and Postgres variants both pass and are not skipped.
- After a rewound run: `SELECT <pk>, count(*) FROM raw_<source>.<table> GROUP BY 1 HAVING count(*) > 1` returns no rows, and rows changed inside the window show their new values.
- The test reads the resource's incremental state and asserts last_value == max(cursor) of the loaded rows, not rewind.start.
- A following Sync with no rewind loads 0 old rows: its load count equals only the rows added after the backfill.
- A row whose cursor equals the start exactly, and that was already loaded before, is reloaded.

Failure examples:
- The state is set to start but end_value mode is used, so dlt skips saving state and the next normal run reloads the whole window again.
- unique_hashes is not cleared, so rows that sit exactly at the old last_value are silently skipped.
- write_disposition is switched to append for the backfill, which creates duplicate primary keys.

**Only the named table rewinds, even from an empty local folder** (`rewind-isolated-and-survives-restore`, minScore 8) — Other tables in the same Step keep syncing from their saved cursors. When the local .adops/dlt/<env> folder is empty and the Warehouse already holds dlt state, dlt's restore from the Warehouse runs first and never overwrites the rewind. A non-date cursor column gives the fixed sanitized SyncFailedError. 10 = all three are tested, and the empty-folder test runs on Postgres; 8 = all three are tested on DuckDB; minScore is the acceptable bar.

Pass criteria:
- `uv run pytest tests/unit/infrastructure/test_dlt_sync.py -k 'rewind and (other or sibling)' -v` passes: a second Incremental table in the same Step loads only rows newer than its saved cursor.
- `uv run pytest tests/unit/infrastructure/test_dlt_sync.py -k 'rewind and (empty or restore)' -v` passes: the test deletes the local pipelines folder after a first sync, then runs the rewind and asserts the window rows were reloaded and the cursor ends at the newest value.
- A test on an integer cursor column asserts SyncFailedError with the exact message '<table>: its cursor column is not a date or timestamp, so it cannot be backfilled from a date', and that the message has no DSN or file path in it.
- `git diff main -- src/adops/application/ports.py` is empty, so the Sync Protocol is unchanged.

Failure examples:
- The state is rewritten before restore_from_destination runs, so on a fresh Server or CI runner the Warehouse state overwrites the rewind and nothing is reloaded.
- The rewind resets the whole source's state, so every table in the Step reloads from start.
- A non-date cursor raises dlt's raw TypeError traceback instead of the fixed message.

**Command refuses bad input clearly and reads dates in the Project timezone** (`cli-input-refusals-and-timezone`, minScore 8) — `adops backfill` refuses, with sanitized messages and a non-zero exit, an unknown Pipeline, a table that no Sync Step syncs, a full_refresh table, an unparseable --from (the message shows both accepted forms) and an unknown --env. A --from with no timezone is read in the Project's settings timezone. 10 = every refusal and timezone handling (date-only, naive timestamp, offset timestamp) is tested through the Typer CliRunner with exact messages and exit codes; 8 = every refusal and the naive-timezone case are tested; minScore is the acceptable bar.

Pass criteria:
- Run `uv run pytest tests/unit/interface/test_backfill_command.py -v`. It covers each refusal and asserts exit_code != 0 and the message text.
- A test with settings timezone Asia/Jerusalem and --from 2026-03-01 asserts the rewind start is 2026-03-01T00:00 Asia/Jerusalem (22:00Z the day before), not midnight UTC.
- --from 2026-02-30 and --from yesterday produce a one-line message that names both YYYY-MM-DD and ISO timestamp, and no traceback.
- In the demo Project, `uv run adops backfill shop_sync no_such_table --from 2026-01-01 --env dev` prints a one-line refusal and `echo $?` prints a non-zero value.

Failure examples:
- A naive --from is treated as UTC, so a backfill in an Israel-time Project misses the first 2-3 hours of the window.
- An invalid date like 2026-02-30 escapes as a ValueError traceback.
- A full_refresh table is accepted and silently does a normal full reload.

**Backfill goes through run_project with lock, Later Steps and records** (`runs-through-the-normal-run-path`, minScore 8) — The command threads the rewind through run_project, run_in_environment and build_sync, using the 30-minute Pipeline Lock wait, starting at Step 1 with no resume_from and no changed-only filter. Later Steps, Load Records and the Run Log all happen as for `adops run`. The e2e case proves it end to end. 10 = unit tests assert every argument, and the e2e case proves no duplicates, updated values, a written Load Record and a clean following run, within the job budget; 8 = the e2e case passes with those assertions; minScore is the acceptable bar.

Pass criteria:
- A unit test in test_backfill_command.py asserts that run_project received rewind=CursorRewind(table, start), a lock timeout of 1800 seconds, resume_from=None and no changed-only filter.
- `grep -n 'DltSync(' src/adops/interface/backfill_command.py` prints nothing: the command never builds a Sync directly.
- Run `uv run pytest tests/e2e -m e2e -k test_demo_sync --durations=10`. The backfill case passes and asserts no duplicate primary keys in raw orders, the updated values, a new Load Record row for orders, and that a following `adops run` loads no old orders rows.
- The 'sync and Server on DuckDB' matrix selection `uv run pytest tests/e2e -m e2e -k 'test_demo_sync or (test_server and duckdb)'` finishes well under 20 minutes (g3).
- A unit test runs a stage backfill on a Pipeline with a Reverse Sync Step and asserts that the Reverse Sync writer was called (not the Preview) and that Load Records were written, exactly as for `adops run --env stage`.

Failure examples:
- backfill calls DltSync directly, so it skips the Pipeline Lock and the Run Log, and the Transform and Reverse Sync Steps never run.
- It reuses changed-only deploy logic, so Later Steps are skipped because their Fingerprints did not change.
- The e2e case updates rows without moving their cursor into the window, so it passes without proving anything was reloaded.

**CLI-only command with dlt kept in infrastructure** (`cli-only-and-layered`, minScore 9) — backfill is registered only in cli.py and never in mcp_server.py. CursorRewind and every dlt state call live in infrastructure/dlt_sync.py. The interface command imports no dlt, and application ports are unchanged. 10 = all greps are clean and test_mcp_server.py is byte-for-byte unchanged; 8 = clean, with test_mcp_server.py unchanged; minScore is the acceptable bar.

Pass criteria:
- `grep -n backfill src/adops/interface/mcp_server.py` prints nothing, and `git diff main -- tests/unit/interface/test_mcp_server.py` is empty (g5).
- `grep -n 'backfill' src/adops/interface/cli.py` shows app.command()(backfill).
- `grep -nE '^import dlt|^from dlt' src/adops/interface/backfill_command.py src/adops/interface/run_command.py` prints nothing.
- `grep -rn 'managed_state\|unique_hashes' src/adops` matches only src/adops/infrastructure/dlt_sync.py.
- `grep -rnE 'import (dlt|typer|psycopg)|os\.environ' src/adops/domain src/adops/application` prints nothing new.

Failure examples:
- backfill_command.py edits dlt state itself through dlt.pipeline(...).state, so dlt leaks into the interface layer.
- A 'backfill' tool is added to the MCP server for convenience, which breaks the pinned TOOLS set.

Healer hint: The most likely failure is dlt's restore from the Warehouse overwriting the rewritten state when the local folder is empty, so nothing reloads on a fresh runner. Call pipeline.sync_destination() (or otherwise force the restore) before entering managed_state(extract_state=True) to set last_value and start_value and clear unique_hashes, then prove it with the empty-folder test.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| needs: warehouse_lock entry point | present: warehouse_lock(warehouse, project_dir, environment, timeout,...) at src/adops/infrastructure/warehouse_lock.py:33. It has no pipeline argument. Postgres uses one fixed ADVISORY_LOCK_KEY (line 26) for pg_try_advisory_lock and unlock (lines 90, 116). DuckDB uses flock on <file>.lock (lines 59-60). The only factory is run_command.build_warehouse_lock (run_command.py:219-225). | src/adops/infrastructure/warehouse_lock.py | Add an optional `pipeline: str \| None` to warehouse_lock and build_warehouse_lock. On Postgres, derive a bigint key from a stable hash of the name, in its own key space. Ignore it on DuckDB. Keep None meaning Warehouse-wide, so callers that touch every Pipeline keep a single global key. |
| lock callers: per-Pipeline runs | run_in_environment calls _holding_lock(project, environment, ...) (run_command.py:630). _run_branch calls _holding_lock(project, STAGE, ...) (697). _holding_lock enters build_warehouse_lock (746-762). The Server (server.py:140) and MCP (_guarded_run, mcp_server.py:491-500, timeout 0) both reach these through run_in_environment / run_project. pipeline_text is already passed to _holding_lock. | src/adops/interface/run_command.py | Pass load_pipeline(pipeline_text).name (or the file stem) from _holding_lock into build_warehouse_lock. That one change covers the CLI, `run --all` (a loop over _run_one, line 317), MCP fail-fast and the Server's run_pipeline op. |
| lock callers: Warehouse-wide | Three callers lock without a Pipeline. save_settings_marker (run_command.py:355-363) writes the Warehouse-wide Settings Marker (pipeline '') after `run --all --changed`. drop_project_branch (drop_branch_command.py:56) drops every br_<name>__ schema of a Branch, for all Pipelines, plus the Branch's local dlt state. The Server freshness tick (server.py:212) is DuckDB only. | src/adops/interface/drop_branch_command.py | drop-branch must block Branch runs of every Pipeline. Take every Pipeline lock found in pipelines/*.yaml, in sorted order, or one Warehouse-wide key that per-Pipeline runs also check. Decide which key save_settings_marker takes. The freshness lock is DuckDB only and does not change. |
| lock callers: accept-schema --branch | accept_project_schema (accept_schema_command.py:139-166) takes build_warehouse_lock(warehouse, project, STAGE, ...) at line 157 for a single Pipeline and table. | src/adops/interface/accept_schema_command.py | Move it to stage's per-Pipeline key for `pipeline`, the same key as stage and Branch runs of that Pipeline. |
| conflict: Pipeline identity for the lock key | The Dagster job name, the dlt pipeline name and the Run Log all use the file stem (server.py:111, dlt_sync.py:222). Fingerprints, Load Records and snapshots use the YAML `name:` (run_pipeline.py:631). Nothing checks that name equals stem. validate_project keys a dict by loaded.name (validate_command.py:69), so two files with the same `name:` silently shadow each other. | src/adops/interface/validate_command.py | Pick one identity for the lock key, preferably the YAML name, which the stores already key on. Either add a validate rule that `name:` is unique across files (and ideally equals the stem), or derive the key from the stem everywhere. Otherwise two 'different' Pipelines could share store rows without sharing a lock. |
| needs: Transform port seam for the dbt lock | present: the Transform Protocol (ports.py:117-120) is called by PlannedTransformStep._run (run_pipeline.py:441-449). DbtTransform.run runs dbt build in-process (dbt_transform.py:130-142). build_transform (run_command.py:164) and the Branch per-Step build_transform (722) build it in the interface layer. | src/adops/application/run_pipeline.py | Take the dbt lock in a Transform decorator in infrastructure or interface, for example a LockedTransform wrapping DbtTransform with a lock context, built by build_transform for Postgres only. The application layer stays framework-free (guard g4) and the Transform Protocol needs no change. |
| conflict: a busy dbt lock is reported as a Transform crash | PlannedTransformStep._run catches every non-WarehouseUnreachable Exception as CRASHED (run_pipeline.py:446-448), so a WarehouseLocked raised by a dbt lock becomes TransformFailedError. run_step (574-595) catches only StepError, so a WarehouseLocked raised elsewhere would escape the orchestrator. | src/adops/application/run_pipeline.py | Add explicit handling. Map WarehouseLocked from Transform.run to a new StepError (for example TransformBusyError) with a clear 'busy' message, and decide whether it is in RETRYABLE_ERRORS. This keeps the MCP 'busy' reply and the Server retry correct mid-run. |
| dbt lock semantics | DbtTransform builds the whole dbt project with no --select (dbt_transform.py:148-162). Branch Transforms build into br_<name>__analytics in stage's Warehouse (run_command.py:721-724). Postgres advisory locks are per database (discoveries h16), so stage and prod stay independent. | src/adops/infrastructure/dbt_transform.py | Use one fixed dbt key per Warehouse database. It also serializes Branch Transforms against stage's. Lock order is Pipeline lock then dbt lock. DuckDB needs no dbt lock because its flock already serializes everything. |
| adops schema tables: keying | All tables live in the 'adops' dataset. _adops_step_fingerprints has PK (pipeline, step) (step_fingerprint_store.py:95-97). _adops_load_history has no PK and is insert-only by run_id and pipeline (load_history_store.py:88-96). _adops_freshness_state has PK (pipeline, table_name). _adops_deploy_state has PK (kind, pipeline, value). Its marker row uses pipeline '' and is written by DELETE+INSERT (deploy_state_store.py:103-110). | src/adops/infrastructure/step_fingerprint_store.py | Per-Pipeline rows are disjoint under per-Pipeline locks. The only cross-Pipeline read-modify-write is the Settings Marker, which save_settings_marker runs once after all Pipelines. Give it a Warehouse-wide guard or accept it, and record the decision. |
| adops schema tables: concurrent creation race | Each store creates its schema and tables on write: has_dataset()/create_dataset(), then CREATE TABLE IF NOT EXISTS (step_fingerprint_store.py:91-98, load_history_store.py:86-96, deploy_state_store.py:115-120, schema_snapshot_store.py:150-163). In Postgres, two sessions running CREATE SCHEMA/TABLE IF NOT EXISTS at once can fail with a unique_violation on the pg_namespace or pg_type catalog. Every store then wraps the error as WarehouseUnreachable. | src/adops/infrastructure/load_history_store.py | Make creation concurrency-safe, for example by retrying once on a unique_violation or doing DDL under a short Warehouse-wide advisory xact lock. Add a unit test against the real Postgres in ADOPS_TEST_POSTGRES_DSN with two threads or processes creating at once. Otherwise the first parallel runs on a fresh Warehouse can spuriously fail. |
| schema snapshots and applied records | save() runs DELETE+INSERT per (pipeline, source, table_name) in one transaction, and the snapshots table has no PK (schema_snapshot_store.py:88-125). applied_records has record_id as PK. applied_record_ids() reads the ids of all Pipelines, Warehouse-wide (80-86). | src/adops/infrastructure/schema_snapshot_store.py | This is safe across different Pipelines under per-Pipeline locks. The same Pipeline is still serialized. No change is needed beyond the creation race above. |
| local dlt state dirs shared across processes | Every store opens a dlt pipeline with a fixed name ('adops_step_fingerprints', 'adops_load_history', 'adops_deploy_state', 'adops_freshness_state', 'adops_schema_snapshots') under the same .adops/dlt/<env>/ (local_state_dir, dlt_sync.py:78-80). Two concurrent run processes would open the same dlt working directory at the same time. | src/adops/infrastructure/dlt_sync.py | Unknown whether dlt.pipeline() writes state or schema files there on every attach. Verify with a concurrency unit test. If it does, use a per-process pipelines_dir for these stores, or a plain sql client. |
| dlt: pipeline and dataset per Sync Step | The dlt pipeline_name is f'adops_{pipeline}_{step.name}', with pipelines_dir .adops/dlt/<env>, dataset_name layout.raw(step.source) = raw_<source>, and restore_from_destination=True (dlt_sync.py:220-235). Merge loads use a raw_<source>_staging companion (branch_environment.py:16). | src/adops/infrastructure/dlt_sync.py | Two adops Pipelines syncing the same Source share raw_<source>, its _staging schema and the _dlt_loads, _dlt_version and _dlt_pipeline_state tables. Their dlt pipeline names and state rows differ. If they sync the same table, the two writes overlap in the same table and its staging copy. |
| needs: validate refuses two Pipelines syncing the same Source table | missing: validate_project checks each Pipeline alone, plus record cross-checks (validate_command.py:59-121). No rule spans Pipelines for an identical (source, table). | src/adops/interface/validate_command.py | Add a validate problem when two Pipeline files sync the same source+table, since parallel runs would then race on raw_<source>.<table>. Alternatively serialize such Pipelines, or document the rule. Also add a unit test for concurrent first-time creation of dlt's _dlt_* tables in a shared raw_<source>. |
| needs: merge by primary key for Incremental tables | present: _resource uses sql_table(..., incremental=dlt.sources.incremental(table.cursor), write_disposition='merge', primary_key=table.primary_key) for INCREMENTAL. Full refresh uses 'replace' (dlt_sync.py:274-288). The built-in checks already guard 'no row loss' and 'cursor max not backwards' (domain/checks.py:262-275). | src/adops/infrastructure/dlt_sync.py | A backfill reload merges without duplicates and passes the existing Incremental checks. Only the cursor start must be overridden for the one table. |
| needs: dlt 1.32.0 one-run cursor override | present: dlt 1.32.0 is installed. incremental(initial_value=X) is ignored once state exists, because get_state returns the stored state. With end_value set, the run is stateless and state is not saved (dlt/extract/incremental/__init__.py:528-541). State lives at resource_state(resource)['incremental'][cursor] (560-565). Pipeline.managed_state(extract_state=True) (pipeline.py:2016) and dlt.extract.state.reset_resource_state are available. | .venv/lib/python3.12/site-packages/dlt/extract/incremental/__init__.py | Recommended: before pipeline.run, set that resource's incremental last_value and start_value to the --from value and clear unique_hashes inside managed_state(extract_state=True). Then dlt's max() leaves state at the newest cursor value. Range mode (end_value) would leave state at the old last_value. Test restore_from_destination interplay. |
| needs: Sync port carries a one-table rewind | missing: Sync.sync(step, source, warehouse) has no per-table option (ports.py:85-100). DltSync is built only by build_sync(project, pipeline, environment, kind, layout) (run_command.py:125-133). | src/adops/interface/run_command.py | Add a constructor option such as DltSync(..., rewind={table: start}) set through build_sync, so the application layer and the Sync Protocol stay unchanged. Other tables in the same Sync Step run incrementally from their saved cursors, so no other cursor moves back. |
| PyAirbyte not present | No 'airbyte' reference exists in src/ or pyproject.toml. Every Sync table is dlt sql_table, either full_refresh or incremental. ADR-0012 names PyAirbyte for community sources, but it is not built. | docs/adr/0012-dlt-for-verified-sources-pyairbyte-for-community.md | Backfill only has to support dlt Incremental tables. Refuse full_refresh tables with a clear error. |
| needs: resume-from mechanism for backfill's 'Sync Step then later Steps' | present: run_in_environment(..., resume_from=...) passes it to run_pipeline (run_command.py:567-628, run_pipeline.py:616-649). _resume_index (841-843) starts at that Step. Earlier Steps are reported PASSED_EARLIER ('passed in an earlier try') and write no Load Record. resume_from is refused together with deploy or branch (629-630). | src/adops/application/run_pipeline.py | Backfill can reuse resume_from=<Sync Step holding the table>, combined with a rewind-configured build_sync. If that Step is not Step 1, earlier Steps show 'passed in an earlier try'. Use a distinct status or wording, or require that every Step from the first one runs. Fingerprints are saved after Checks as usual (665-666). |
| CLI layout for a new backfill command | Commands are registered with app.command()(fn) in src/adops/interface/cli.py:16-23. `run` resolves --env (default dev), validates names (run_command.py:259-320) and calls run_project. run_project wraps OTel export, the Run Log (_run_and_log, _write_run_log) and the 30-min DEFAULT_LOCK_TIMEOUT (415-440). Environments are any name in adops.yaml, checked by pick_environment. | src/adops/interface/cli.py | Create interface/backfill_command.py. It parses --from in the settings timezone and checks the Pipeline, table and Incremental mode, then calls run_project or run_in_environment with a new rewind option. It reuses its Run Log, Load Records and OTel handling, and is registered in cli.py. 'Allowed in dev, stage, prod' needs an explicit check, because run accepts any adops.yaml Environment. |
| guard missing: MCP tool set is pinned by a test | tests/unit/interface/test_mcp_server.py:70 defines TOOLS = {run, preview, validate, drop_branch, accept_schema, project_view, ...}. Line 624 asserts that set(list_tools) == TOOLS. This guard is not in stage0-guards.json. | tests/unit/interface/test_mcp_server.py | Do not add a backfill MCP tool. The existing test proves that backfill is not exposed to the Assistant, so leave the test unchanged. |
| needs: Dagster per-unique-value tag limits | present: dagster 1.13.30 is installed. QueuedRunCoordinator accepts tag_concurrency_limits (queued_run_coordinator.py:27,97). Instance config allows value: {applyLimitPerUniqueValue: true} (dagster/_core/instance/config.py:489-508). | .venv/lib/python3.12/site-packages/dagster/_core/instance/config.py | The Postgres template can set max_concurrent_runs > 1 plus tag_concurrency_limits [{key: adops/pipeline, value: {applyLimitPerUniqueValue: true}, limit: 1}]. |
| needs: a per-Pipeline run tag known at queue time | missing: @job(name=name, executor_def=in_process_executor) sets no tags (dagster_server.py:159). RELEASE_TAG is added inside the op through add_run_tags (146), after the coordinator has already dequeued the run. Scheduled runs carry only Dagster system tags (dagster/schedule_name). The schedule already skips a tick while the same job is IN_PROGRESS (171-178). | src/adops/infrastructure/dagster_server.py | Add job-level tags={'adops/pipeline': name} so the coordinator can limit runs per Pipeline. Rewrite the module docstring (lines 3-4), which says 'holds the Server's single run slot'. |
| needs: dagster.yaml rendered per Warehouse kind | missing: adops init copies src/adops/templates/server/dagster.yaml byte for byte (init_command.py:14, 61-67). It is static: max_concurrent_runs: 1 with the comment 'One run at a time on this Server'. The Server learns its Warehouse kind only at runtime, from ADOPS_ENVIRONMENT plus adops.yaml (server.py:69-81). DAGSTER_HOME=/project/server in docker-compose. | src/adops/templates/server/dagster.yaml | init cannot know the kind, because each Environment may differ and the user can switch to DuckDB later. Options: a static config with max_concurrent_runs N plus the per-Pipeline tag limit, and on DuckDB the Pipeline lock key is ignored so the flock serializes; or rendering at server start. Any new template file must be added to the CI wheel list (guard g2). |
| conflict: DuckDB with max_concurrent_runs > 1 | On DuckDB, a run waiting on the flock occupies a Dagster run slot (server.py:137-138, comment) and waits up to 30 minutes. The freshness tick tries the lock once and skips (server.py:210-214). A shared static dagster.yaml with N slots would let N DuckDB runs start and block each other on the flock. | src/adops/interface/server.py | To keep 'DuckDB fully serial with no behavior change', the run-slot limit must depend on the kind. Either render or select dagster.yaml per kind, or add a global tag limit (e.g. adops/warehouse_kind=duckdb limit 1) by tagging jobs with the kind in build_server_definitions. |
| process-global state in a Server worker | DefaultRunLauncher sends each run to the code server over gRPC, which starts it in a spawn subprocess (dagster/_grpc/server.py:429, 1382). The resume dict is created per build_server_definitions call (dagster_server.py:76) and retries stay in the same in-process op. DbtTransform swaps os.environ for the password (dbt_transform.py:171-179). CLI _scoped_environ swaps os.environ (run_command.py:825). OTel providers are per-run instances, not global (otel_export.py:58-63). | src/adops/infrastructure/dagster_server.py | Concurrent Server runs do not share process state, so no thread-safety work is needed. Do not run two Pipelines in one process, for example through a multiprocess executor or threads. |
| e2e: Server test structure | tests/e2e/test_server.py (765 lines) has the demo fixture parametrized over postgres and duckdb (conftest.py:38). It uses EVERY_MINUTE schedules on PIPELINE='shop_sync'. It holds the lock with pg_advisory_lock(ADVISORY_LOCK_KEY) (lines 38, 243-246, 276) or a flock container. CI runs it as 2 matrix jobs, 20-min timeouts each. Postgres took ~12m30s (guard g3). | tests/e2e/test_server.py | Once the key is per Pipeline, held_postgres_lock and stage_lock_is_free must import the new key function. Otherwise the crash and deploy-while-held cases stop holding the run. The new parallel case must fit in roughly 7 minutes of headroom. |
| needs: a second Pipeline for a parallel e2e | missing: the demo has only pipelines/shop_sync.yaml (customers full_refresh, orders incremental, transform_shop, reverse_sync). The Source shop has only customers, orders and customer_stats (seed/01_shop.sql). | src/adops/templates/demo/pipelines/shop_sync.yaml | The e2e must write a second Pipeline file itself, for example one Sync of a table other Pipelines do not sync, or one Sync per Pipeline after splitting shop_sync. It should also slow it or hold its lock to prove overlap. Avoid two Pipelines syncing the same table. |
| existing lock tests | Unit: tests/unit/infrastructure/test_warehouse_lock.py has DuckDB and Postgres tests and test_lock_key_fits_a_postgres_bigint (line 366), which uses module.ADVISORY_LOCK_KEY. A fake build_warehouse_lock lives in tests/unit/interface/conftest.py:15-47. e2e test_demo_sync.py:568-620 monkeypatches build_warehouse_lock(*args) and proves two stage runs of the same Pipeline do not overlap. | tests/unit/infrastructure/test_warehouse_lock.py | Extend these with tests that two Pipelines hold the lock at once, that the same Pipeline is blocked, and that the dbt key is exclusive. Keep build_warehouse_lock forwarding *args so the e2e probe still works. Update the fake in conftest.py to record the pipeline argument. |
| guard g1: 100% coverage | fail_under=100 with branch coverage. Lock tests use the real Postgres at ADOPS_TEST_POSTGRES_DSN in CI. | .github/workflows/ci.yml | Every new branch needs a unit test, with no pragma (g4): the key derivation, the DuckDB-ignores-pipeline path, the dbt-lock decorator, the busy mapping, backfill refusals and the state rewind. Test the dlt rewind against DuckDB or Postgres in unit tests. |
| guard g4: framework-free domain and application | This is a written rule only, with no import-linter or test enforcing it. ports.py already holds WarehouseLocked and WarehouseUnreachable. dlt, dagster and psycopg are imported only in infrastructure. | src/adops/application/ports.py | Put the backfill date parsing and validation (Incremental only, table exists) in the domain or application with no dlt import. Keep the dlt state rewind in DltSync and the dbt lock in the infrastructure decorator. The only application change is mapping WarehouseLocked inside PlannedTransformStep. |
| guard g2: templates in the wheel | The CI unit job checks that every listed template file is in the built wheel. | .github/workflows/ci.yml | Adding a second dagster template, such as dagster.duckdb.yaml or dagster.postgres.yaml, means adding it to the CI list and to SERVER_CONFIG_FILES. |
| docs to update: one lock and one run slot | These docs state the one-lock / one-run rule: ADR-0016 lines 7 and 18; ADR-0014 line 9 ('One run at a time per Server'); promotion.md lines 383-396; the server/dagster.yaml comment; server.py:137-138; dagster_server.py:3-4; decisions.md lines 47, 55, 60 and 172 ('holds the single run slot' stands). run-stage-and-prod-on-a-mac.md lines 15-17 and 201-203 are DuckDB notes that stay true. | docs/playbooks/promotion.md | Add ADR clarifications to 0014 and 0016 for Postgres. Rewrite the promotion.md lock section. Add a decisions.md lines superseding h8's lock scope and h7/h23's single run slot on Postgres. Add a backfill section to a playbook or README. |

## Repo guards this plan works under

| Id | What it enforces | When | Defined in | Phases |
|---|---|---|---|---|
| g1 | ruff check passes and tests/unit reach 100% line and branch coverage of the adops package (fail_under = 100), with a Postgres service at ADOPS_TEST_POSTGRES_DSN | on pull request and push to main | .github/workflows/ci.yml (job unit) + pyproject.toml [tool.coverage] | all (repo-wide) |
| g2 | every listed demo/plain/server/github template file is present in the built wheel; a new template file must be added to this list | on pull request and push to main | .github/workflows/ci.yml (job unit, step 'Project templates ship in the wheel') | Allow parallel Pipeline runs on Postgres Servers |
| g3 | Docker e2e runs as two matrix jobs ('sync and Server on DuckDB': -k 'test_demo_sync or (test_server and duckdb)'; 'Server on Postgres': -k 'test_server and postgres'), each with timeout-minutes 20; the Postgres job took ~12m30s on the last run | on pull request and push to main | .github/workflows/ci.yml (job e2e, 2-job matrix) | Allow parallel Pipeline runs on Postgres Servers, Add the adops backfill command |
| g4 | domain and application layers import no framework (dlt, dagster, typer, os.environ) and engines sit behind ports; no 'pragma: no cover' except TYPE_CHECKING | on every change | docs/roadmaps/agentic-dataops/decisions.md (horizon 1 lines) | Add the dbt Lock around Postgres Transforms |
| g5 | the MCP server exposes exactly the pinned TOOLS set; adding or renaming an MCP tool fails the unit job | on pull request and push to main | tests/unit/interface/test_mcp_server.py (TOOLS at line 70, assertion at line 624), run by the CI unit job | Add the dbt Lock around Postgres Transforms, Allow parallel Pipeline runs on Postgres Servers, Add the adops backfill command |

## Out of Scope
- The multi-day soak test with injected faults (Source drop mid-Sync, disk full, reboot, killed load with a pending package): the user moved it explicitly to the next horizon.
- Parallel runs on DuckDB Servers: the user confirmed DuckDB stays fully serial (single writer file).
- Parallel dbt builds or per-Pipeline dbt model selection: Transforms build the whole dbt project and the user chose one shared dbt lock.
- Backfill as an MCP tool or Assistant Skill: the user confirmed it is hand-typed CLI only.
- Window reload without cursor rewind, dbt date-range reruns, Full Refresh backfill, or backfill of Full Refresh tables: the user chose cursor rewind for Incremental tables only.
- Pausing Schedules or the Server around a backfill: the user said no pause is required, since the per-Pipeline lock coordinates it.
- Answering the h17 overlap questions and deploy-while-running on DuckDB: those are soak-test findings for the next horizon.
- Resume-from-Failed-Step e2e test and a 300 s retry-delay env knob: tied to the soak-test findings in the next horizon.
- Crash-surviving resume tag, automated backups or a backup command: deferred until the soak results show they are needed.
- Concurrency limits beyond one run per Pipeline (worker pools, priorities, per-Source limits): not asked for, and YAGNI before the soak test.
- Mongo Source, SQL Sources, Heavy reads and MAP #28 single-VM playbook updates: separate MAP items.
- Guarding dlt's own first-time creation of _dlt_loads/_dlt_version/_dlt_pipeline_state when two brand-new Pipelines load into the same fresh raw_<source> at the same instant — gate 2 (needed now): it only bites on the very first parallel load into a new dataset, the e2e starts after raw_shop exists, and next horizon's soak test is the place to measure it
- Rendering dagster.yaml per Warehouse kind at Server start, or a second per-kind template — gate 3 (speculative): one static file with the adops/serial tag on DuckDB jobs already gives both kinds the right Run Slots
- A validate rule that a Pipeline's `name:` must equal its file stem — gate 1 (asked for): a unique `name:` is enough for a safe Pipeline Lock identity
- A domain type for the backfill request (date window plus table) — gate 4 (ceremony): it is one CLI argument parsed in one place
- Retrying a busy dbt Lock inside the run — gate 1 (asked for): the decision is wait, then fail without retry, as with the h8 Warehouse lock
- Rewinding several tables in one backfill, or a window end date — gate 1 (asked for): the command is one table from one date
- A dev/stage/prod-only allow-list for backfill separate from `run`'s Environment check — gate 1 (asked for): the confirmed default is any Environment `adops run` accepts
- Soak test with injected faults, parallel DuckDB runs, backfill as an MCP tool, Full Refresh backfill, and the h17 overlap answers — already out of scope for this horizon by decision
- decisions.md supersession lines (h8 lock scope and h7/h23 single run slot on Postgres) are written by this PLAN run from the user's Step 0 answers, not by a phase

## Success Criteria
- All of these hold: (1) On a Postgres Warehouse the Warehouse lock is keyed per Pipeline (an advisory key derived from the Pipeline name, not the fixed ADVISORY_LOCK_KEY), and every dbt Transform Step also takes one shared Warehouse-wide dbt lock. Unit tests show that two different Pipelines hold their locks at once, the same Pipeline cannot be locked twice, and two Transforms never overlap. (2) On a DuckDB Warehouse one Warehouse-wide flock still serializes every run, with no change in behavior. (3) The Server template lets more than one run start on Postgres (max_concurrent_runs > 1, or a QueuedRunCoordinator tag_concurrency_limits rule of 1 per Pipeline tag) and keeps DuckDB at one run at a time. A Postgres Server e2e case shows two Pipelines' scheduled runs overlapping in time and the same Pipeline never running twice at once. Load Records, Step Fingerprints, freshness state and snapshots stay correct when two Pipelines write to the shared adops schema concurrently. (4) `adops backfill <pipeline> <table> --from <date> --env <env>` runs in dev, stage and prod and is not exposed as an MCP tool. It refuses, with a clear sanitized error, an unknown Pipeline or table, a table that is not Incremental, a bad date and an Environment the CLI does not allow. It takes the same per-Pipeline lock a scheduled run takes, with the CLI's 30-minute wait. It reloads Source rows with cursor >= the date and merges them by primary key, so a test shows no duplicate rows and updated values for rows changed in the window. Then it runs the Pipeline's later Steps (Transform, Reverse Sync) under the usual rules: Reverse Sync writes only in stage/prod and gives a Preview elsewhere, a Breaking Change halts, and Load Records and OTel are produced in stage/prod. Afterwards the Incremental cursor ends at the newest cursor value, not at the backfill date. (5) This holds on both a Postgres and a DuckDB Warehouse. (6) 100% line and branch coverage holds, the Secret Scan tests pass, both CI e2e matrix jobs stay within 20 minutes, and the docs, playbooks and decisions.md lines record the two superseded decisions (h8 lock scope on Postgres, h7 'single run slot' on Postgres).
- Lock each run under its own Pipeline name: Every Pipeline run on Postgres holds a shared Warehouse-wide key plus an exclusive Pipeline Lock keyed by its YAML `name:` (unique and owning its source tables alone, enforced by `adops validate`), Warehouse-wide operations take the Warehouse-wide key exclusively without starving, and DuckDB keeps its single flock, proven by test_warehouse_lock.py, test_run_command.py and test_validate_command.py at 100% coverage.
- Make adops schema stores safe for concurrent runs: All five adops stores create their schema and tables through one concurrency-safe helper, proven by a real-Postgres test where two concurrent creators both succeed.
- Add the dbt Lock around Postgres Transforms: On Postgres, every dbt Transform Step runs inside LockedTransform's Warehouse-wide dbt Lock, and a busy dbt Lock ends the Step with a non-retryable TransformBusyError, proven by unit tests at 100% coverage.
- Allow parallel Pipeline runs on Postgres Servers: A new Postgres-only case in tests/e2e/test_server.py passes in the existing 'Server on Postgres' CI job, showing a shop_sync run and a stats_sync run in progress at the same time and no Pipeline ever running twice at once.
- Add the adops backfill command: `adops backfill <pipeline> <table> --from <date> --env <env>` works end to end, proven by the new e2e case in tests/e2e/test_demo_sync.py (no duplicate rows, updated values, Incremental Cursor ends at the newest value) plus unit tests at 100% coverage.

## Alignment Preview

Stage 3 returned 7 phases; the size cap would have kept the 5 parallel-Pipeline phases and deferred backfill. The preview review raised 5 concerns (backfill dropped against the user's scope; two artificial splits; drop-branch starvation; MCP failing mid-run on a busy dbt Lock; dlt restore overwriting a rewind from an empty local folder). The user chose 5 merged phases with all five fixes; no redirect round.

## Quality Gate

Full path, one gate iteration. Critic: 1 major (phase-blast-radius — the first phase also carried the validate refusals), 0 blockers, 10 dimensions passing with minor notes. Healed by the orchestrator directly (no healer call): validate refusals moved to the Server phase; backfill rationale contradiction removed; Server phase relabelled cross-cutting with a reason for max_concurrent_runs 4; shared DDL helper and its test added to the stores phase; a self-contradicting grep criterion and a private-API Dagster check replaced; a stage backfill Reverse Sync/Load Record assertion added. No verification call. Accepted debt: the Server phase's dependency on the stores and dbt Lock phases is a safety ordering its e2e does not exercise; the Server e2e case is budgeted at ≤6 minutes against ~7.5 minutes of headroom.

## Cost

Budget 8–10 Agent calls (full path with Discovery). Made 8: Stage 1, Discovery, Stage 3, Stage 3.4 concerns, Stage 3.5 brief, Stage 4, critic, and none for verify or heal. No patch calls; the merge and gate fixes were applied mechanically.

## Full analysis

**Domain shape:** business — The objective is about DataOps rules a data-engineering expert recognizes: which Pipelines may run together on a Warehouse, an Incremental cursor rewind merged by primary key, and where a backfill may run (CLI only, stage/prod allowed, Reverse Sync writes only in stage/prod). It sits on the existing Pipeline/Environment/Server seams, even though lock and Dagster config work is infra-flavored.

| Term | Meaning |
|---|---|
| Pipeline Lock | The per-Pipeline Warehouse lock (a Postgres advisory key per Pipeline; on DuckDB the single Warehouse-wide flock) that every Warehouse-touching run of that Pipeline, a backfill included, must hold, so one Pipeline never runs twice at once. |
| dbt Lock | One shared Warehouse-wide lock that every dbt Transform Step holds while it builds the whole dbt project, so Transforms never overlap even when Pipelines run in parallel. |
| Parallel Pipelines | Two or more different Pipelines running at the same time on one Postgres Warehouse, allowed by the Server's run concurrency limit and their separate Pipeline Locks. |
| Run Slot | One concurrent run allowed by the Server's Dagster run coordinator. There is one slot per Pipeline on Postgres and one slot in total on DuckDB. |
| Backfill | A hand-typed `adops backfill <pipeline> <table> --from <date> --env <env>` run that rewinds one Incremental table's cursor, reloads rows by merge, then runs the Pipeline's later Steps. |
| Incremental Cursor | The saved high-water value of an Incremental table's cursor column (dlt state, restorable from _dlt_pipeline_state) that decides which Source rows the next Sync reads. |
| Cursor Rewind | Running a Sync once from a given date instead of the saved Incremental Cursor, merging the reloaded rows by primary key so no duplicates appear. |
| Later Steps | The Steps after the backfilled Sync (Transform, Reverse Sync), run as normal under the usual Environment rules. |

**Assumptions**
- confirmed: Postgres concurrency model is one lock per Pipeline plus one shared Warehouse-wide dbt lock that every dbt Transform Step takes, so dbt builds still run one at a time, because a Transform builds the whole dbt project with no model selection.
- confirmed: DuckDB Servers stay fully serial, with one Warehouse-wide lock and one run at a time.
- confirmed: Dagster's max_concurrent_runs (today 1 in src/adops/templates/server/dagster.yaml) must allow more than one run on Postgres, while one Pipeline still never runs twice at once.
- confirmed: backfill rewinds one Incremental table's cursor to a date, reloads rows with cursor >= that date merged by primary key with no duplicates, then runs the Pipeline's later Steps (Transform, Reverse Sync) as normal.
- confirmed: backfill is hand-typed CLI only (no MCP or Assistant tool), allowed in dev, stage and prod, takes the same per-Pipeline lock as a scheduled run, and needs no Server pause.
- confirmed: the multi-day soak test with injected faults is the next horizon, not this one.
- confirmed: the user's answers supersede h8 'a Warehouse lock per Pipeline run' (implemented as one fixed advisory key per Warehouse) for Postgres, and the 'holds the single run slot' half of the h7/h23 retry line for Postgres.
- On Postgres the per-Pipeline lock stays a session-level advisory lock (pg_try_advisory_lock), keyed by a stable hash of the Pipeline name in a key space separate from the dbt lock key. Advisory locks are per database, so stage and prod stay independent (h16 discovery).
- The dbt lock is taken inside the Transform Step for the length of the dbt build only, after the Pipeline lock and always in that order (Pipeline lock, then dbt lock), so lock ordering cannot deadlock. It uses the same fixed 30-minute CLI wait and the MCP fail-fast 'busy' reply (h8/h9).
- MCP dev/Branch runs and `adops run --all` keep their current lock rules but use the new per-Pipeline key. --all still takes the lock once per Pipeline, as in h8.
- Branch Environment operations that take 'stage's lock' (drop-branch, accept-schema --branch) move to stage's per-Pipeline lock where they touch one Pipeline. Where they touch the whole Warehouse, they take every Pipeline lock or a Warehouse-wide guard. The planner decides which after Discovery.
- A Server Retry on Postgres waits inside its own run and holds only its own Pipeline's run slot. Other Pipelines keep running. The h23 resume-from-Failed-Step behavior is otherwise unchanged.
- Backfill applies only to Incremental dlt Sync tables, where the code already uses write_disposition='merge' with primary_key. It is built by overriding the dlt incremental start value for one run, not by dropping state or doing a full refresh.
- Backfill counts as a normal run: it writes a Run Log, and in stage/prod it writes Load Records (which also refreshes freshness) and OTel telemetry. It saves Step Fingerprints after Checks pass, like a hand-typed `adops run`. It runs every later Step and is not a changed-only run.
- Backfill rewinds only the named table. Other Sync tables in the same Sync Step run incrementally from their saved cursors or are not reloaded. The planner chooses the simplest option after Discovery, and no other table's cursor moves backwards.
- The `--from` date is read as a date or timestamp in the Project timezone and compared against the table's cursor column. A cursor column that is not date-like is refused with a clear error.

**Risks**
- Shared adops schema tables (_adops_load_history, fingerprints, deploy state, snapshots, freshness state) and dlt's _dlt_pipeline_state / _dlt_loads may not be safe for concurrent writers: DDL on first creation, read-modify-write upserts, or dlt staging-schema names shared across Pipelines could collide or deadlock when two Pipelines Sync at once.
- Two Pipelines that Sync the same Source into the same raw_<source> schema or dataset could share dlt staging tables or dataset state, so per-Pipeline locks would not be enough. This needs Discovery and may require refusing that overlap or locking per raw dataset.
- A Transform running while another Pipeline's Sync loads raw tables could read half-loaded data or hit lock waits. The shared dbt lock serializes Transforms only, not Sync-vs-Transform on shared raw tables.
- Dagster QueuedRunCoordinator tag_concurrency_limits (Dagster 1.13.30) might not express 'one run per Pipeline' cleanly. A wrong setup could let the same Pipeline run twice or starve runs. The Pipeline lock is the safety net, but a second run would then wait 30 minutes or fail.
- The same dagster.yaml template serves Postgres and DuckDB Servers, so the template or the Server build must pick limits by Warehouse kind. A mistake could make DuckDB Servers run in parallel and break its single-writer rule.
- Deadlock or starvation from lock ordering: a Pipeline lock holder waiting on the dbt lock while another path takes them in the reverse order. Long dbt builds also stretch other Pipelines' Transforms toward the 30-minute wait timeout.
- h18/h19 changed-only deploys and fingerprint forgetting assume serialized runs. A deploy's `run --all --changed` now interleaves with other Pipelines' scheduled runs, and the open h17 overlap question (fingerprints out of step with data) gets worse with parallelism.
- The freshness sensor, OTel export and the h23 in-process resume dict may assume one run at a time in a worker (for example, os.environ swapping in run_project, or global state). Concurrent runs in separate subprocesses should be safe, but anything shared in process is a risk.
- Backfill cursor override may fight dlt state restore: dlt keeps the max cursor in _dlt_pipeline_state and can restore it from the Warehouse. If the override is persisted badly, the cursor can stay rewound and cause repeated reloads, or move past newer data and skip rows.
- Backfill on PyAirbyte Community Source tables, or on Incremental tables without a usable primary key, may not support a cursor override. These must be refused clearly, not silently reloaded with duplicates.
- Backfill in prod runs a real Reverse Sync write. A large window could cause heavy Source reads or Reverse Sync writes, and Heavy reads (ADR-0018) are not addressed here.
- The CI e2e budget is about 8 of 20 minutes left per job. A parallel-runs Server case plus a backfill case may not fit the 'Server on Postgres' job without a new job.
- Conflict with recorded decisions: h8 'Warehouse lock per Pipeline run' (one fixed key) and the h7/h23 'holds the single run slot' line are superseded for Postgres by the user. decisions.md and ADRs (lock or ADR-0014 wording) must record this explicitly, or later phases will follow stale lines.
- Conflict check: h9/h10 say MCP runs fail fast on a held lock and the Assistant acts only in dev/Branch. Backfill in stage/prod is fine only because it stays CLI-only, so no MCP tool may wrap it.
