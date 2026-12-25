# Horizon 57 — Split the dlt Sync load module into small pieces

## 🎯 What are we trying to achieve?

Break `src/adops/infrastructure/dlt_sync.py` (1,202 lines) into six small modules along the seams the code already has, so that `dlt_sync.py` keeps only the `DltSync` coordinator (about 500 lines). Nothing a user sees changes. The work ends as a pull request with all 8 CI jobs green, merged to main after asking the user, with no release.

## 🧠 Why does this change need to happen?

Every Source kind (SQL, MongoDB, Community/Airbyte) loads through this one file, and it has grown from 979 lines (h44) to 1,202. Each load-path change has had to be made inside it. The next one, Keep Yesterday's Table for light Full Refresh loads (MAP #56), should touch one small module plus one dispatch line instead. The helpers already form one-way layers (connections, then Source reads / measurement / dlt runs, then loaders), so they can move without import cycles.

## At a glance

- Phases: 5 (4 code moves, 1 CI-and-merge step)
- Complexity: Medium — pure moves, but about 30 files change imports and 8 tests patch names in `dlt_sync`
- Main risk: a test that patches a name in `dlt_sync` keeps passing but stops testing anything once the name moves (the `_counted` patch at `test_dlt_sync_pii_sample.py:205`)
- Target: behaviour unchanged — unit 100% branch coverage, ruff, local e2e `test_server and duckdb` per phase, all 8 CI jobs on the PR
- Testing focus: moved code byte-identical, imports point one way, monkeypatch targets still reached, test asserts unchanged

## Order of work
```
Phase 1 — Move connection helpers into their own module
        ↓  (needs: Move connection helpers into their own module)
Phase 2 — Move dlt runs and Pending Load recovery out
        ↓  (needs: Move connection helpers into their own module)
Phase 3 — Split Source reads and Warehouse measurement into modules
        ↓  (needs: Move dlt runs and Pending Load recovery out, Split Source reads and Warehouse measurement into modules)
Phase 4 — Move the SQL and document loaders out
        ↓  (needs: Move the SQL and document loaders out)
Phase 5 — Test the split on CI and merge it
```
```mermaid
graph TD
  P0["Move connection helpers into their own module (split-warehouse-connections)"]
  P1["Move dlt runs and Pending Load recovery out (split-pending-load)"]
  P2["Split Source reads and Warehouse measurement into modules (split-source-reads-and-measurement)"]
  P3["Move the SQL and document loaders out (split-sql-and-document-loaders)"]
  P4["Test the split on CI and merge it (open-and-merge-the-split-pr)"]
  P0 --> P1
  P0 --> P2
  P1 --> P3
  P2 --> P3
  P3 --> P4
```

### Phase 1 — Move connection helpers into their own module

Technical ID: `split-warehouse-connections` · dlt load module (Sync adapter) — connections seam · infrastructure · blast radius medium

**Goal** — Move the bottom layer of src/adops/infrastructure/dlt_sync.py (how adops opens a Source database engine, a Warehouse destination and a Warehouse SQL client, and where local state and DuckDB files live) into a new module src/adops/infrastructure/warehouse_connections.py, and point every importer of those names at the new module.

**Why** — dlt_sync.py is 1,202 lines and every Source kind (SQL, MongoDB, Community) loads through it, so any load-path change means reading all of it. Its connection helpers have no dependency on the rest of the file and are imported by 9 other modules, so they are the natural first cut: every later module can import them without importing dlt_sync. Behaviour does not change; only where the code lives.

**Changes**

- Create branch h57-split-dlt-sync-load-module from main (after the planning commit); never stage .DS_Store files.
- Move, unchanged and with the same names, into warehouse_connections.py: NAMING, SOURCE_CONNECT_TIMEOUT_SECONDS, DUCKDB_FILE_LOCKED, DEFAULT_LAYOUT, _silence_dlt_logger together with its module-level call (so importing any dlt path still silences the dlt logger), UnknownConnectionKindError, _postgres_engine/_mysql_engine/_mssql_engine/_sqlite_engine, local_state_dir, duckdb_file, _postgres_destination/_duckdb_destination, SOURCE_ENGINES, WAREHOUSE_DESTINATIONS, source_engine, warehouse_destination, warehouse_client, duckdb_file_locked.
- warehouse_connections.py imports nothing from dlt_sync. In dlt_sync.py add `from adops.infrastructure.warehouse_connections import ...` naming only the moved names dlt_sync.py itself still uses (by DltSync or by helpers not yet moved), so the monkeypatch of dlt_sync.source_engine in test_dlt_sync_community.py:287 keeps hitting the name DltSync looks up. No `__all__`, no `import x as x`, no re-export list.
- Change each of the 9 src importers to import the connection names (duckdb_file, duckdb_file_locked, local_state_dir, source_engine, warehouse_destination, warehouse_client, DEFAULT_LAYOUT, NAMING, UnknownConnectionKindError) from warehouse_connections; environment_warehouse.py keeps importing CursorRewind and DltSync from dlt_sync.
- Change every test import of those names, the SOURCE_ENGINES setitem at test_dlt_sync.py:1586 and the dlt_sync.local_state_dir attribute uses in test_dlt_sync_community.py to the warehouse_connections module. Leave every test assert unchanged.
- Run uv run ruff check, then uv run pytest tests/unit --cov --cov-report=term-missing with ADOPS_TEST_POSTGRES_DSN set (100% line+branch, no new pragma); measure free disk, then run the local Docker e2e `uv run pytest tests/e2e -m e2e -k 'test_server and duckdb'`; commit the phase on the branch.

**Files / areas**

- src/adops/infrastructure/warehouse_connections.py (new)
- src/adops/infrastructure/dlt_sync.py (lines 70-222 minus the Pending Load constants, plus warehouse_client and duckdb_file_locked at lines 1019-1046)
- the 9 src importers: src/adops/interface/mcp_server.py:76, src/adops/infrastructure/environment_warehouse.py:66, adops_store.py:27, postgres_reverse_sync.py:23-27, dbt_transform.py:27, warehouse_lock.py:19, disk_space.py:8, connection_probe.py:24, warehouse_schemas.py:17-23
- tests that import or touch the moved names: tests/unit/infrastructure/test_dlt_sync.py (import block lines 66-78, SOURCE_ENGINES setitem at 1586), test_dlt_sync_community.py (dlt_sync.local_state_dir at 3 sites), test_staging_load.py:16, test_warehouse_schemas.py:37, test_postgres_reverse_sync.py:23, test_connection_probe.py:29, test_dbt_transform.py:52, test_source_statistics.py:10, adops_store/test_adops_store_load_history.py:25, adops_store/test_adops_store_snapshots.py:26, tests/unit/interface/test_server.py:67, tests/unit/interface/test_run_command.py:69, tests/connectors/dialects/sql.py:9, tests/e2e/test_server.py:46
- tests/unit/infrastructure/test_pii_reset.py (line 22 imports source_engine from dlt_sync; the plan's test list misses it, and the phase promises no test imports moved names from dlt_sync)
- src/adops/infrastructure/dbt_transform.py (one of the 9 src importers (line 27 imports UnknownConnectionKindError, duckdb_file from dlt_sync); retarget to warehouse_connections)

**How to verify**

- warehouse_connections.py owns the connection layer and does not depend on dlt_sync: `grep -nE '^(def|class) (_silence_dlt_logger|UnknownConnectionKindError|_postgres_engine|_mysql_engine|_mssql_engine|_sqlite_engine|local_state_dir|duckdb_file|_postgres_destination|_duckdb_destination|source_engine|warehouse_destination|warehouse_client|duckdb_file_locked)\b' src/adops/infrastructure/dlt_sync.py` prints nothing, and the same grep on src/adops/infrastructure/warehouse_connections.py prints all 14
- No src or test module imports a connection name from dlt_sync: `grep -rnE 'dlt_sync import' src tests` shows, besides DltSync/CursorRewind and not-yet-moved private names, none of: duckdb_file, duckdb_file_locked, local_state_dir, source_engine, warehouse_destination, warehouse_client, DEFAULT_LAYOUT, NAMING, UnknownConnectionKindError, SOURCE_ENGINES, _silence_dlt_logger (check multi-line import blocks in test_dlt_sync.py and postgres_reverse_sync.py/warehouse_schemas.py too)
- Tests that patch connection names still change what DltSync calls: dlt_sync.py has `from adops.infrastructure.warehouse_connections import (... source_engine ...)` and DltSync still calls `source_engine(self._source_kind or source.kind, source)` as a bare name, not `warehouse_connections.source_engine(...)`
- Moved code and test assertions are unchanged: UnknownConnectionKindError still builds `unknown {role} kind {kind!r} (known: ...)` exactly as dlt_sync.py did

**Done when** — src/adops/infrastructure/warehouse_connections.py holds all Source-engine, Warehouse-destination, Warehouse-client and local-path helpers; dlt_sync.py no longer defines them and no src or test module imports them from dlt_sync; unit 100%, ruff clean and local e2e `test_server and duckdb` green. Every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g1: names move unchanged with no wrapper functions, so every line stays covered by today's tests; unit run with --cov must show 100% before commit, no pragma
- g2: importers are retargeted instead of re-exported, so no import in dlt_sync.py is unused (F401) and import order is ruff-sorted (I)
- g6: local e2e `test_server and duckdb` run before commit; DuckDB file paths and dlt pipeline names are computed by the same moved code
- g9: nothing moves into domain/ or application/; the new module lives under infrastructure/
- g7: tests/connectors/dialects/sql.py only changes its source_engine import to warehouse_connections; connector suites run locally where their DSNs are set and all run in CI on the PR

**Rollback** — Branch-only change: revert the phase commit on the branch.

<details><summary>Reference: rubric and healer hint</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| connections-module-stands-alone | Every connection name listed in the phase lives only in warehouse_connections.py, that module imports nothing from dlt_sync, and importing it still silences the dlt logger. Scale: 10 = no reviewer could ask for more; 8 = a competent, complete move; minScore is the acceptable bar. | `grep -nE '^(def\|class) (_silence_dlt_logger\|UnknownConnectionKindError\|_postgres_engine\|_mysql_engine\|_mssql_engine\|_sqlite_engine\|local_state_dir\|duckdb_file\|_postgres_destination\|_duckdb_destination\|source_engine\|warehouse_destination\|warehouse_client\|duckdb_file_locked)\b' src/adops/infrastructure/dlt_sync.py` prints nothing, and the same grep on src/adops/infrastructure/warehouse_connections.py prints all 14<br>`grep -nE '^(NAMING\|SOURCE_CONNECT_TIMEOUT_SECONDS\|DUCKDB_FILE_LOCKED\|DEFAULT_LAYOUT\|SOURCE_ENGINES\|WAREHOUSE_DESTINATIONS)\b' src/adops/infrastructure/warehouse_connections.py` prints all 6 constants, and the same grep on src/adops/infrastructure/dlt_sync.py prints nothing<br>`grep -n dlt_sync src/adops/infrastructure/warehouse_connections.py` prints nothing<br>`uv run python -c "import sys, logging, adops.infrastructure.warehouse_connections; assert 'adops.infrastructure.dlt_sync' not in sys.modules; assert logging.getLogger('dlt').propagate is False"` exits 0<br>10 only if warehouse_connections.py contains nothing beyond the moved names and their imports (no new helper, no wrapper, no __all__) | _silence_dlt_logger is moved but its module-level call is left behind in dlt_sync.py, so a process that imports only warehouse_connections (e.g. connection_probe) prints dlt tracebacks again<br>warehouse_client is moved but duckdb_file_locked stays in dlt_sync.py, so warehouse_connections.py imports it back from dlt_sync and creates a cycle<br>warehouse_connections.py keeps a `from adops.infrastructure.dlt_sync import ...` for a type hint, so importing it still loads all of dlt_sync | 7 |
| importers-retargeted-everywhere | Every importer of the moved names, in src and tests, imports them from warehouse_connections; dlt_sync.py imports only the moved names it still calls, so it is not a hidden re-export. Scale: 10 = no reviewer could ask for more; 8 = a competent, complete move; minScore is the acceptable bar. | `grep -rnE 'dlt_sync import' src tests` shows, besides DltSync/CursorRewind and not-yet-moved private names, none of: duckdb_file, duckdb_file_locked, local_state_dir, source_engine, warehouse_destination, warehouse_client, DEFAULT_LAYOUT, NAMING, UnknownConnectionKindError, SOURCE_ENGINES, _silence_dlt_logger (check multi-line import blocks in test_dlt_sync.py and postgres_reverse_sync.py/warehouse_schemas.py too)<br>tests/unit/infrastructure/test_pii_reset.py line 22 imports source_engine from warehouse_connections (this file is not in the plan's list)<br>`grep -rnE 'dlt_sync\.(local_state_dir\|SOURCE_ENGINES)' tests` prints nothing<br>src/adops/infrastructure/environment_warehouse.py still imports CursorRewind and DltSync from dlt_sync and duckdb_file/local_state_dir from warehouse_connections<br>`uv run ruff check` passes with no `# noqa` added to dlt_sync.py imports | test_pii_reset.py keeps `from adops.infrastructure.dlt_sync import ... source_engine` because it still works (dlt_sync imports the name), leaving an importer the plan promised to remove<br>dlt_sync.py imports SOURCE_ENGINES or duckdb_file 'for compatibility' with a noqa, which is a re-export the phase forbids | 8 |
| monkeypatch-targets-still-bite | DltSync looks up source_engine and local_state_dir as bare names in dlt_sync.py, so dlt_sync must import them by name; the existing patch of dlt_sync.source_engine and the SOURCE_ENGINES setitem must still reach the code under test. Scale: 10 = no reviewer could ask for more; 8 = a competent, complete move; minScore is the acceptable bar. | dlt_sync.py has `from adops.infrastructure.warehouse_connections import (... source_engine ...)` and DltSync still calls `source_engine(self._source_kind or source.kind, source)` as a bare name, not `warehouse_connections.source_engine(...)`<br>tests/unit/infrastructure/test_dlt_sync_community.py line 287 is unchanged (`monkeypatch.setattr(dlt_sync, "source_engine", no_engine)`) and that test passes<br>test_dlt_sync.py's SOURCE_ENGINES setitem now targets warehouse_connections.SOURCE_ENGINES and `uv run pytest tests/unit/infrastructure/test_dlt_sync.py -k engine` passes<br>`grep -n 'warehouse_connections\.' src/adops/infrastructure/dlt_sync.py` prints nothing (DltSync never calls a connection helper module-qualified) | DltSync is rewritten to call warehouse_connections.source_engine(...), so the test_dlt_sync_community.py:287 patch on dlt_sync becomes a no-op and the test only passes by luck<br>the SOURCE_ENGINES setitem is retargeted to a copied dict inside dlt_sync, so the recording engine is never used | 8 |
| moved-code-byte-identical | The bodies of the moved names are identical to main, error text is unchanged, and the only test-file edits are import lines and module targets; behaviour is proven by the unit gate and the local DuckDB e2e. Scale: 10 = no reviewer could ask for more; 8 = a competent, complete move; minScore is the acceptable bar. | UnknownConnectionKindError still builds `unknown {role} kind {kind!r} (known: ...)` exactly as dlt_sync.py did<br>`git diff main -- tests \| grep -E '^[-+]\s*(assert\|def test_\|@pytest)'` prints nothing (no assert, test name or fixture line changed); every other changed test line sits inside an import block or is a `<module>.` reference retarget<br>`uv run pytest tests/e2e -m e2e -k 'test_server and duckdb'` passes on the phase commit (run after measuring free disk with `df -h`)<br>10 only if a side-by-side diff of each moved function between `git show main:src/adops/infrastructure/dlt_sync.py` and warehouse_connections.py shows zero changed lines inside function bodies | a moved helper is 'tidied' on the way (e.g. source_engine uses .get() instead of the `kind not in SOURCE_ENGINES` check) and an error message for an unknown kind subtly changes<br>a test assert is loosened to pass after the move | 8 |

Healer hint: If a patched test goes silent or ruff flags F401, check that dlt_sync.py imports exactly the moved names DltSync calls by bare name (source_engine, local_state_dir, warehouse_destination, ...) and nothing else, and retarget test_pii_reset.py:22 which the plan missed.

</details>

### Phase 2 — Move dlt runs and Pending Load recovery out

Technical ID: `split-pending-load` · dlt load module (Sync adapter) — Pending Load seam · infrastructure · blast radius medium

**Goal** — Move the code that runs one dlt load (with its schema-race retry), settles a Pending Load left by an earlier killed run, saves and reads the pii marker file, and saves a rewound cursor into dlt state, into a new module src/adops/infrastructure/pending_load.py.

**Why** — A Pending Load is a dlt load package a killed run left behind; adops replays or aborts it at the next Step start, and records which pii treatment it was written with in a marker file. This recovery code is the riskiest part of the load path, and all five loaders call it, so it gets its own module and its own phase where the kill-style e2e and its tests prove nothing changed.

**Changes**

- Move, unchanged and with the same names, into pending_load.py: DLT_TABLE_PREFIX, PII_MARKER_FILE, NO_PII, SCHEMA_RACE_ATTEMPTS, is_schema_race (module-level, same as today), _run, _load_after_schema_race, _remove_loaded_packages, should_replay, _finish_pending_load, _marker_file, _save_marker, _saved_marker, _pending_tables, _existing_tables, _save_cursor, and the _TablePii dataclass with NO_TABLE_PII (the pii treatments, salt and marker one table's load uses; its default is built from NO_PII).
- pending_load.py may import from warehouse_connections and the already-split leaves (pii_rows, mongo_cursor, ...), never from dlt_sync. In dlt_sync.py import by name only what dlt_sync.py still uses (DltSync._preflight_collection calls _finish_pending_load directly; DltSync.sync builds _TablePii; the not-yet-moved loaders call _run, _save_marker and the rest).
- Change the test imports of SCHEMA_RACE_ATTEMPTS, _run and should_replay, and the dlt_sync.<name> attribute uses of NO_TABLE_PII, _TablePii, _save_marker, PII_MARKER_FILE and NO_PII in test_dlt_sync.py and test_dlt_sync_community.py, to the pending_load module. Leave every test assert unchanged.
- Keep the pii marker file name, its format, the dlt package-drop order and every error type and message byte-for-byte the same.
- Run ruff, unit with --cov at 100%, and the local Docker e2e `test_server and duckdb` (measure free disk first); where the local MySQL/MSSQL/Mongo DSNs are set, also run the matching connector suites; commit the phase on the branch.

**Files / areas**

- src/adops/infrastructure/pending_load.py (new)
- src/adops/infrastructure/dlt_sync.py (DLT_TABLE_PREFIX, PII_MARKER_FILE, NO_PII, SCHEMA_RACE_ATTEMPTS, is_schema_race at lines 73-80; _TablePii and NO_TABLE_PII at 644-651; _run through _save_cursor at 827-946)
- tests/unit/infrastructure/test_dlt_sync.py (imports SCHEMA_RACE_ATTEMPTS, _run, should_replay at lines 66-78; dlt_sync.NO_TABLE_PII/_TablePii/_save_marker/PII_MARKER_FILE/NO_PII around lines 2361-2457)
- tests/unit/infrastructure/test_dlt_sync_community.py (dlt_sync._save_marker at 2 sites)

**How to verify**

- pending_load.py depends only downward: `grep -nE '^(def|class) (_run|_load_after_schema_race|_remove_loaded_packages|should_replay|_finish_pending_load|_marker_file|_save_marker|_saved_marker|_pending_tables|_existing_tables|_save_cursor|_TablePii)\b' src/adops/infrastructure/dlt_sync.py` prints nothing; the same grep on pending_load.py prints all 12
- Pending Load recovery writes the same files and says the same things: PII_MARKER_FILE is still "adops_pii_marker", SCHEMA_RACE_ATTEMPTS is still 5 and DLT_TABLE_PREFIX is still "_dlt_"
- Tests reach the moved names in pending_load: `grep -rnE 'dlt_sync\.(NO_TABLE_PII|_TablePii|_save_marker|PII_MARKER_FILE|NO_PII)' tests` prints nothing
- Each Source kind's load path is run against real stores before commit: `uv run pytest tests/e2e -m e2e -k 'test_server and duckdb'` passes on the phase commit (free disk measured with `df -h` first), including test_killed_cli_backfill_fails_alerts_once_and_frees_the_schedule

**Done when** — src/adops/infrastructure/pending_load.py holds the dlt run, schema-race retry, Pending Load replay/abort, pii marker and cursor-save code plus _TablePii; dlt_sync.py no longer defines them; unit 100%, ruff clean and local e2e `test_server and duckdb` green. Every check under *How to verify* passes its bar.

**Depends on** — Move connection helpers into their own module

**Guards**

- g1: code moves unchanged, no wrapper functions; unit --cov at 100% before commit, no pragma
- g2: dlt_sync.py imports only names it uses, so no F401; imports ruff-sorted
- g6: local e2e `test_server and duckdb` run before commit; Pending Load and marker paths are the same files under the same dlt pipelines_dir
- g7: connector suites run locally where their DSNs are available; all of them run in CI on the PR in the last phase

**Rollback** — Branch-only change: revert the phase commit on the branch.

<details><summary>Reference: rubric and healer hint</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| pending-load-module-has-no-upward-import | pending_load.py holds the dlt run, schema-race retry, Pending Load replay/abort, pii marker, cursor-save code and _TablePii/NO_TABLE_PII, and imports from warehouse_connections and leaf modules only, never dlt_sync. Scale: 10 = no reviewer could ask for more; 8 = a competent, complete move; minScore is the acceptable bar. | `grep -nE '^(def\|class) (_run\|_load_after_schema_race\|_remove_loaded_packages\|should_replay\|_finish_pending_load\|_marker_file\|_save_marker\|_saved_marker\|_pending_tables\|_existing_tables\|_save_cursor\|_TablePii)\b' src/adops/infrastructure/dlt_sync.py` prints nothing; the same grep on pending_load.py prints all 12<br>DLT_TABLE_PREFIX, PII_MARKER_FILE, NO_PII, SCHEMA_RACE_ATTEMPTS, is_schema_race and NO_TABLE_PII are assigned in pending_load.py and not in dlt_sync.py<br>`uv run python -c "import sys, adops.infrastructure.pending_load; assert 'adops.infrastructure.dlt_sync' not in sys.modules"` exits 0<br>_existing_tables uses warehouse_client imported from warehouse_connections | _TablePii is moved but NO_TABLE_PII is left in dlt_sync.py, so pending_load.py or a later loader must import it back from dlt_sync<br>is_schema_race = retry_schema_update() is duplicated in both modules instead of moved | 7 |
| recovery-files-and-messages-unchanged | The pii marker file name and format, the replay/abort decision, the dlt package handling order and both 'Dropped an unfinished load' notes are byte-for-byte as on main. Scale: 10 = no reviewer could ask for more; 8 = a competent, complete move; minScore is the acceptable bar. | PII_MARKER_FILE is still "adops_pii_marker", SCHEMA_RACE_ATTEMPTS is still 5 and DLT_TABLE_PREFIX is still "_dlt_"<br>_finish_pending_load still returns the two notes beginning "Dropped an unfinished load: it was read under different pii: settings" and "Dropped an unfinished load for "<br>`uv run pytest tests/unit/infrastructure/test_dlt_sync.py -k 'pending or killed or marker or replay'` passes with ADOPS_TEST_POSTGRES_DSN set (so the Postgres variant at test_dlt_sync.py:1878 runs, not skips)<br>10 only if a diff of each moved function body against `git show main:src/adops/infrastructure/dlt_sync.py` shows zero changed lines | _marker_file is changed to build its path from pipelines_dir instead of pipeline.working_dir, so an old run's marker is not found and every pending load is aborted as 'different pii: settings'<br>the Postgres pending-load test silently skips because ADOPS_TEST_POSTGRES_DSN was unset, so the 100% coverage claim was measured on a different run | 8 |
| pending-load-tests-retargeted | Test imports and attribute uses of the moved names point at pending_load; assertions are unchanged; any name DltSync still uses is imported into dlt_sync by name only. Scale: 10 = no reviewer could ask for more; 8 = a competent, complete move; minScore is the acceptable bar. | `grep -rnE 'dlt_sync\.(NO_TABLE_PII\|_TablePii\|_save_marker\|PII_MARKER_FILE\|NO_PII)' tests` prints nothing<br>test_dlt_sync.py imports SCHEMA_RACE_ATTEMPTS, _run and should_replay from pending_load<br>both _save_marker call sites in test_dlt_sync_community.py use pending_load._save_marker<br>`git diff HEAD~1 -- tests \| grep -E '^[-+]\s*(assert\|def test_\|@pytest)'` prints nothing; every other changed test line sits inside an import block or is a `<module>.` reference retarget<br>`uv run ruff check` passes | a test still writes the marker via dlt_sync._save_marker because dlt_sync happens to import _save_marker for a not-yet-moved loader; it passes now and breaks in the loader phase<br>_finish_pending_load is imported into dlt_sync.py but no longer used there after a later edit, and a `# noqa: F401` is added | 8 |
| load-paths-proven-locally | Every Source kind calls _run and _finish_pending_load, so the phase commit must carry a green local DuckDB e2e and the connector suites for whichever DSNs are set locally. Scale: 10 = no reviewer could ask for more; 8 = a competent, complete move; minScore is the acceptable bar. | `uv run pytest tests/e2e -m e2e -k 'test_server and duckdb'` passes on the phase commit (free disk measured with `df -h` first), including test_killed_cli_backfill_fails_alerts_once_and_frees_the_schedule<br>for each of ADOPS_TEST_MYSQL_DSN / ADOPS_TEST_MSSQL_DSN that is set, `uv run pytest tests/connectors -k mysql` / `-k mssql` passes; a suite not run locally is named as left to CI<br>9-10 only if `uv run pytest tests/connectors -k mongodb` was also run locally against a real MongoDB | only the unit suite is run because coverage is 100%, so a lookup that only the Docker Server path exercises (pipelines_dir under the Server's project) is never tried | 7 |

Healer hint: If pending-load tests fail after the move, diff _finish_pending_load/_marker_file against main first — a changed path or a NO_TABLE_PII left behind in dlt_sync is the usual cause.

</details>

### Phase 3 — Split Source reads and Warehouse measurement into modules

Technical ID: `split-source-reads-and-measurement` · dlt load module (Sync adapter) — fact-reading seams · infrastructure · blast radius small

**Goal** — Move the SQL Source-side reads (reach the Source table, count its rows, find a backfill cursor start, build SourceFacts for preflight) into a new src/adops/infrastructure/source_reads.py, and the Warehouse-side measurement (row counts, duplicate and null keys, cursor max and declared Check figures before and after a load, the LoadFacts built from them, dlt's loaded column types, and dropping NOT NULL) into a new src/adops/infrastructure/warehouse_measurement.py.

**Why** — Both are leaf helpers that read facts and change nothing in the load itself: one asks the Source, the other asks the Warehouse. They depend only on the connections module, and the loaders moved in the next phase depend on them, so they must move first. They are separate modules because one reads the Source and the other the Warehouse; source_statistics.py already exists for table-size statistics, so the Source module gets a different name.

**Changes**

- Move _cursor_start, _reach_source, _source_facts and _source_row_count unchanged into source_reads.py.
- Move _loaded_types, _load_facts, _Measurement, _MEASURED_CHECKS, UnsupportedFreshnessColumnError, _measure_warehouse, _column, _declared_expression, _declared_facts, _as_datetime, _drop_not_null and _drop_not_null_in_dataset unchanged into warehouse_measurement.py, including the `type _MeasuredCheck = ...` alias (dlt_sync.py:1088).
- Both modules import only from warehouse_connections, application/domain types and already-split leaves, never from dlt_sync or from each other.
- In dlt_sync.py import by name what it still uses: _source_facts (DltSync.preflight), _drop_not_null (DltSync.make_columns_nullable), UnsupportedFreshnessColumnError (DltSync._guarded), plus what the not-yet-moved loaders call. This keeps the string monkeypatches 'adops.infrastructure.dlt_sync._source_facts' (test_dlt_sync.py:1263) and 'adops.infrastructure.dlt_sync._drop_not_null' (test_dlt_sync.py:1655) hitting the names DltSync looks up, unchanged; confirm both tests still fail if their patch is removed.
- Keep the measurement SQL, the order of the before/after measurements and the UnsupportedFreshnessColumnError message the same; no test file changes are expected.
- Run ruff, unit with --cov at 100%, and the local Docker e2e `test_server and duckdb` (measure free disk first); commit the phase on the branch.

**Files / areas**

- src/adops/infrastructure/source_reads.py (new: _cursor_start 948-960, _reach_source 1009-1018, _source_facts 1048-1069, _source_row_count 1070-1075)
- src/adops/infrastructure/warehouse_measurement.py (new: _loaded_types and _load_facts 795-826, _Measurement through _drop_not_null_in_dataset 1076-1202)
- src/adops/infrastructure/dlt_sync.py

**How to verify**

- source_reads.py and warehouse_measurement.py are separate leaves: `grep -nE '^(def|class) ' src/adops/infrastructure/source_reads.py` lists exactly _cursor_start, _reach_source, _source_facts, _source_row_count
- The two string monkeypatches still reach DltSync's lookups: dlt_sync.py still passes `_source_facts` to self._guarded in preflight and `_drop_not_null` in make_columns_nullable, and imports both from the new modules by name
- Measurement SQL, order and errors are unchanged: UnsupportedFreshnessColumnError still sets reason to `freshness column {column} holds {kind} values, not timestamps`

**Done when** — dlt_sync.py no longer defines any Source-read or Warehouse-measurement helper: they live in source_reads.py and warehouse_measurement.py, each well under 350 lines; unit 100%, ruff clean and local e2e `test_server and duckdb` green. Every check under *How to verify* passes its bar.

**Depends on** — Move connection helpers into their own module

**Guards**

- g1: code moves unchanged; unit --cov at 100% before commit, no pragma
- g2: dlt_sync.py imports only names it uses; no F401
- g6: local e2e `test_server and duckdb` run before commit

**Rollback** — Branch-only change: revert the phase commit on the branch.

<details><summary>Reference: rubric and healer hint</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| two-independent-leaf-modules | Source-side reads live in source_reads.py and Warehouse-side measurement in warehouse_measurement.py; neither imports dlt_sync or the other, and source_statistics.py is left alone. Scale: 10 = no reviewer could ask for more; 8 = a competent, complete move; minScore is the acceptable bar. | `grep -nE '^(def\|class) ' src/adops/infrastructure/source_reads.py` lists exactly _cursor_start, _reach_source, _source_facts, _source_row_count<br>warehouse_measurement.py defines _loaded_types, _load_facts, _Measurement, UnsupportedFreshnessColumnError, _measure_warehouse, _column, _declared_expression, _declared_facts, _as_datetime, _drop_not_null, _drop_not_null_in_dataset and assigns _MEASURED_CHECKS; dlt_sync.py defines none of them<br>`grep -nE 'dlt_sync\|source_reads\|warehouse_measurement' src/adops/infrastructure/source_reads.py src/adops/infrastructure/warehouse_measurement.py` shows no import of dlt_sync and no import between the two<br>`wc -l` of each new module is under 350<br>`git diff main -- src/adops/infrastructure/source_statistics.py` is empty | _source_facts is put in warehouse_measurement.py because it builds a facts object, so the Source module now imports the Warehouse module<br>the type alias `_MeasuredCheck` is left in dlt_sync.py and warehouse_measurement.py imports it back | 7 |
| string-patches-still-hit-dltsync | DltSync.preflight passes _source_facts and DltSync.make_columns_nullable passes _drop_not_null as bare names looked up in dlt_sync, so dlt_sync must import both by name; the string patches in test_dlt_sync.py stay unchanged and stay meaningful. Scale: 10 = no reviewer could ask for more; 8 = a competent, complete move; minScore is the acceptable bar. | dlt_sync.py still passes `_source_facts` to self._guarded in preflight and `_drop_not_null` in make_columns_nullable, and imports both from the new modules by name<br>test_dlt_sync.py still patches "adops.infrastructure.dlt_sync._source_facts" and "adops.infrastructure.dlt_sync._drop_not_null", unchanged<br>deleting each patch line in turn makes its test fail (`uv run pytest tests/unit/infrastructure/test_dlt_sync.py -k <test name>`), and restoring it makes it pass<br>`git diff HEAD~1 -- tests` is empty for this phase | DltSync is changed to call warehouse_measurement._drop_not_null(...) qualified, so the string patch on dlt_sync._drop_not_null replaces a name nobody calls and the 'leak' test passes without testing anything | 8 |
| measurement-sql-and-errors-unchanged | Measured figures, the before/after order around a load and the UnsupportedFreshnessColumnError reason are byte-for-byte as on main. Scale: 10 = no reviewer could ask for more; 8 = a competent, complete move; minScore is the acceptable bar. | UnsupportedFreshnessColumnError still sets reason to `freshness column {column} holds {kind} values, not timestamps`<br>_cursor_start still raises SyncFailedError ending "so it cannot be backfilled from a date"<br>`uv run pytest tests/e2e -m e2e -k 'test_server and duckdb'` passes on the phase commit (free disk measured first)<br>10 only if a diff of every moved function body against `git show main:src/adops/infrastructure/dlt_sync.py` shows zero changed lines | the duplicate-key or null-key SQL is reformatted onto one f-string and a quoting of the column name changes, which only shows on a column needing quotes (a Postgres e2e or connector case) | 8 |

Healer hint: If a 'leak' test passes even with its patch removed, DltSync is calling the moved function module-qualified — import _source_facts/_drop_not_null into dlt_sync.py by name and call them bare.

</details>

### Phase 4 — Move the SQL and document loaders out

Technical ID: `split-sql-and-document-loaders` · dlt load module (Sync adapter) — loader seams · infrastructure · blast radius medium

**Goal** — Move the SQL row source and the three SQL-path loaders (_load_table, _load_staged, _load_stream) into src/adops/infrastructure/sql_table_load.py and the two MongoDB document loaders into src/adops/infrastructure/document_load.py, leaving dlt_sync.py as the thin DltSync coordinator behind the Sync port, with the test imports and the _counted monkeypatch retargeted, all local gates green and the work committed on the branch.

**Why** — The loaders are the top layer: they call the connection, Pending Load, Source-read and measurement modules moved earlier. Once they move, the next load-path change (keeping yesterday's table for light Full Refresh loads) touches sql_table_load.py plus one dispatch line in DltSync.sync instead of a 1,202-line file. Doing the move and its local proof (unit 100%, ruff, local e2e) as one committed step keeps the code change separate from the CI run and the merge decision.

**Changes**

- Move CursorRewind (the loaders' rewind parameter type), sample_counter, _resource, _AfterIncremental, _counted, _disposition, _load_table, _load_stream and _load_staged unchanged into sql_table_load.py. Do not merge the repeated load sequence the loaders share.
- Move document_samples, _unmarked_document_column, _load_documents and _load_staged_documents unchanged into document_load.py.
- Both modules import from warehouse_connections, pending_load, source_reads, warehouse_measurement and already-split leaves, never from dlt_sync or from each other.
- In dlt_sync.py import by name what DltSync uses (CursorRewind, sample_counter, document_samples, the five loaders); src and test importers of CursorRewind and DltSync from dlt_sync stay as they are. Remove imports dlt_sync.py no longer needs.
- Change the test imports of _resource (test_dlt_sync.py, test_run_command.py, test_pii_reset.py), sample_counter (test_community_feed.py) and document_samples (test_mongo_feed_pii_sample.py) to the new modules, and change the monkeypatch at test_dlt_sync_pii_sample.py:205 from setattr(dlt_sync, '_counted', ...) to setattr(sql_table_load, '_counted', ...), because _resource now looks _counted up there; confirm that test fails if the patch is removed. Leave every test assert unchanged. In test_dlt_sync_pii_sample.py swap `from adops.infrastructure import dlt_sync` (line 14) for the sql_table_load module import, since dlt_sync is no longer used there (ruff F401).
- Check sizes: dlt_sync.py about 500 lines or less with the DltSync class body unchanged, each new module at most about 350 lines; record the dlt_sync.py line counts before (1,202) and after for the PR body; grep that no module under src/adops imports adops.infrastructure.dlt_sync except environment_warehouse.py (CursorRewind, DltSync).
- Run ruff, unit with --cov at 100%, and the local Docker e2e `test_server and duckdb` (measure free disk first); commit on the branch. Do not push, open a PR or merge in this phase.

**Files / areas**

- src/adops/infrastructure/sql_table_load.py (new: CursorRewind 223-229, sample_counter 654, _load_table/_load_stream/_load_staged 670-732, _resource/_AfterIncremental/_counted/_disposition 961-1008)
- src/adops/infrastructure/document_load.py (new: document_samples, _unmarked_document_column 658-669, _load_documents/_load_staged_documents 733-794)
- src/adops/infrastructure/dlt_sync.py (ends as DltSync, _rule_timed_out, MissingCommunityFeedError and imports)
- tests: test_dlt_sync.py:71 (_resource), tests/unit/interface/test_run_command.py:69 (_resource), test_pii_reset.py:22 (_resource), test_dlt_sync_pii_sample.py:205 (_counted monkeypatch), test_community_feed.py:29 (sample_counter), test_mongo_feed_pii_sample.py:14 (document_samples)

**How to verify**

- dlt_sync.py is only the DltSync coordinator: `grep -nE '^(def|class) ' src/adops/infrastructure/dlt_sync.py` lists only MissingCommunityFeedError, DltSync and _rule_timed_out
- Loaders depend downward; only environment_warehouse imports dlt_sync: `grep -rn 'adops.infrastructure.dlt_sync\|from adops.infrastructure import.*dlt_sync' src/adops | grep -v '^src/adops/infrastructure/dlt_sync.py'` prints only environment_warehouse.py, importing CursorRewind and DltSync
- Every test monkeypatch still reaches the name the code looks up: tests/unit/infrastructure/test_dlt_sync_pii_sample.py line 205 reads `monkeypatch.setattr(sql_table_load, "_counted", lambda _sample, row: row)`
- Loaders behave as before on real stores: `uv run pytest tests/e2e -m e2e -k 'test_server and duckdb'` passes on the phase commit (free disk measured first)

**Done when** — A commit on the refactor branch in which src/adops/infrastructure/dlt_sync.py holds only the thin DltSync coordinator (about 500 lines, down from 1,202) and the SQL and document loaders live in sql_table_load.py and document_load.py; test imports and the _counted monkeypatch point at the new modules (the monkeypatched test fails without the patch); ruff clean, unit --cov at 100%, local e2e `test_server and duckdb` green; dlt_sync.py before/after line counts noted. Every check under *How to verify* passes its bar.

**Depends on** — Move dlt runs and Pending Load recovery out, Split Source reads and Warehouse measurement into modules

**Guards**

- g1: code moves unchanged; unit --cov at 100% locally, no pragma
- g2: unused imports removed from dlt_sync.py; ruff clean locally
- g5: no change to pyproject.toml, uv.lock or templates, so uv sync --locked and the wheel check are unaffected
- g6: local e2e `test_server and duckdb` green before commit (free disk measured first)
- g7: this phase edits no tests/connectors file (conftest.py's dlt_sync.MongoFeed patch still hits DltSync.__init__'s lookup)

**Rollback** — Revert the phase commit on the branch (or reset the branch to the previous phase's commit); nothing is pushed or merged yet, and no release, data or state format changed.

<details><summary>Reference: rubric and healer hint</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| dlt-sync-is-thin-coordinator | dlt_sync.py ends holding DltSync, _rule_timed_out, MissingCommunityFeedError and imports, with the DltSync class body unchanged from main. Scale: 10 = no reviewer could ask for more; 8 = a competent, complete move; minScore is the acceptable bar. | `grep -nE '^(def\|class) ' src/adops/infrastructure/dlt_sync.py` lists only MissingCommunityFeedError, DltSync and _rule_timed_out<br>`wc -l src/adops/infrastructure/dlt_sync.py` is about 500 (at most 520, with the before/after counts recorded), and sql_table_load.py and document_load.py are each 350 or less<br>`diff <(git show main:src/adops/infrastructure/dlt_sync.py \| sed -n '/^class DltSync/,/^def _rule_timed_out/p') <(sed -n '/^class DltSync/,/^def _rule_timed_out/p' src/adops/infrastructure/dlt_sync.py)` prints nothing<br>10 only if no import in dlt_sync.py is unused and no loader-only import (sql_table, MapItem, partial if unused) remains | CursorRewind is moved to sql_table_load.py but DltSync's body is edited to say `sql_table_load.CursorRewind`, so the class body diff is not empty<br>the shared load sequence of the three SQL loaders is merged into one helper 'while we are here', changing call order | 8 |
| import-direction-holds | sql_table_load.py and document_load.py import from warehouse_connections, pending_load, source_reads, warehouse_measurement and leaves, never from dlt_sync or each other; in src only environment_warehouse.py imports dlt_sync. Scale: 10 = no reviewer could ask for more; 8 = a competent, complete move; minScore is the acceptable bar. | `grep -rn 'adops.infrastructure.dlt_sync\\|from adops.infrastructure import.*dlt_sync' src/adops \| grep -v '^src/adops/infrastructure/dlt_sync.py'` prints only environment_warehouse.py, importing CursorRewind and DltSync<br>`grep -nE 'dlt_sync\|document_load' src/adops/infrastructure/sql_table_load.py` and `grep -nE 'dlt_sync\|sql_table_load' src/adops/infrastructure/document_load.py` print nothing<br>`uv run python -c "import sys, adops.infrastructure.sql_table_load, adops.infrastructure.document_load; assert 'adops.infrastructure.dlt_sync' not in sys.modules"` exits 0<br>tests/connectors/conftest.py, tests/connectors/test_mongodb_documents.py and other CursorRewind importers still import it from dlt_sync and are unchanged | document_load.py imports sample_counter from sql_table_load because document_samples uses the same counter, creating a sibling dependency instead of moving the shared piece to a leaf<br>CursorRewind is moved but dlt_sync.py stops importing it, breaking environment_warehouse.py and tests/connectors/conftest.py | 8 |
| counted-patch-retargeted-and-other-patches-intact | _resource resolves _counted through its own module's globals, so the patch in test_dlt_sync_pii_sample.py must move to sql_table_load; the patches that target DltSync's own lookups (reset_table, MongoFeed, measure_table, source_engine) stay on dlt_sync and keep working. Scale: 10 = no reviewer could ask for more; 8 = a competent, complete move; minScore is the acceptable bar. | tests/unit/infrastructure/test_dlt_sync_pii_sample.py line 205 reads `monkeypatch.setattr(sql_table_load, "_counted", lambda _sample, row: row)`<br>deleting that line makes `uv run pytest tests/unit/infrastructure/test_dlt_sync_pii_sample.py` fail; restoring it makes it pass<br>dlt_sync.py does not import _counted (so no stale target exists for the old patch)<br>test_pii_reset.py's `monkeypatch.setattr(dlt_sync, "reset_table", fail)` and tests/connectors/conftest.py's `monkeypatch.setattr(dlt_sync, "MongoFeed", ...)` are unchanged and DltSync still calls reset_table and MongoFeed() as bare names<br>_resource is imported from sql_table_load in test_dlt_sync.py, test_run_command.py and test_pii_reset.py; sample_counter in test_community_feed.py; document_samples in test_mongo_feed_pii_sample.py | _counted is imported into dlt_sync.py so the old `setattr(dlt_sync, "_counted", ...)` keeps passing; the patch then replaces a name _resource never reads, and the 'unsampled' sync still samples, which the test may not notice<br>the patch is retargeted but nobody checks it fails without it | 8 |
| loader-behaviour-proven-locally | Moved loader bodies are unchanged and the phase commit carries green local gates on the DuckDB e2e; no push, PR or merge happens in this phase. Scale: 10 = no reviewer could ask for more; 8 = a competent, complete move; minScore is the acceptable bar. | `uv run pytest tests/e2e -m e2e -k 'test_server and duckdb'` passes on the phase commit (free disk measured first)<br>`git diff HEAD~1 -- tests \| grep -E '^[-+]\s*(assert\|def test_\|@pytest)'` prints nothing; every other changed test line sits inside an import block or is a `<module>.` reference retarget<br>`git log origin/main..HEAD` shows the branch commits and `git ls-remote origin h57-split-dlt-sync-load-module` prints nothing (not pushed yet)<br>10 only if each moved loader body diffs to zero changed lines against main and the connector suites for locally set DSNs (mysql/mssql/mongodb) were also run | _load_staged_documents is moved but its staging client call still goes through a name imported from dlt_sync in a local import inside the function, which ruff and the import check miss | 7 |

Healer hint: If test_dlt_sync_pii_sample fails or passes vacuously, the _counted patch still targets dlt_sync — point it at sql_table_load and make sure dlt_sync.py no longer imports _counted.

</details>

### Phase 5 — Test the split on CI and merge it

Technical ID: `open-and-merge-the-split-pr` · dlt load module (Sync adapter) — loader seams · infrastructure · blast radius small

**Goal** — Push the refactor branch, open a PR to main with the dlt_sync.py line counts (before/after) in its body, get all 8 CI jobs green, ask the user before merging, and merge to main with no version bump, tag or release.

**Why** — The PR and CI run is where the real-database connector suites prove that SQL, MongoDB and Community loads still behave the same after the split. Users see no change, so the refactor ends as a tested, merged PR without a release, like horizons 34-36.

**Changes**

- Push the branch and open a PR to main whose body records the dlt_sync.py line counts before (1,202) and after the split, and the new modules sql_table_load.py and document_load.py.
- Wait until all 8 CI jobs are green: unit, e2e x2, connector-mysql [mysql 8.4, mariadb 11.4], connector-mssql, connector-mongo, connector-community. If a job fails, fix it on the branch and rerun; do not merge on red.
- Ask the user before merging; on yes, merge the PR to main. No version bump, tag or release.

**Files / areas**

- no source files; the pushed branch and the PR to main (PR body records dlt_sync.py line counts before/after)

**How to verify**

- All 8 CI jobs are green on the exact commit that is merged: `gh pr checks <PR>` lists unit, both e2e jobs (sync and Server on DuckDB; Server on Postgres), connector-mysql (mysql 8.4), connector-mysql (mariadb 11.4), connector-mssql, connector-mongo and connector-community, all pass
- The PR body states the split with correct numbers: `gh pr view <PR> --json body` contains "1,202" (or 1202) and an after count equal to `git show <merge>:src/adops/infrastructure/dlt_sync.py | wc -l`
- The merge changes no version, tag or published artifact: `git diff <merge>^1 <merge> -- src/adops/__init__.py pyproject.toml uv.lock site` is empty, so __version__ stays "0.15.0"
- The merge can be undone in one step: `git cat-file -p <merge>` shows two parent lines

**Done when** — A merged PR on main, its body recording dlt_sync.py going from 1,202 lines to about 500, with all 8 CI jobs green and no version bump, tag or release. Every check under *How to verify* passes its bar.

**Depends on** — Move the SQL and document loaders out

**Guards**

- g1: unit --cov at 100% in the CI unit job, no pragma
- g2: ruff clean in CI
- g4: the PR adds no .md/docs json/site text with hosts, IPs or account ids; Identifier Guard passes in CI
- g6: both CI e2e matrix jobs green on the PR
- g7: all 5 connector suites green on the PR
- g8: no v* tag is pushed, so the PyPI release workflow does not run

**Rollback** — Before the merge: close the PR (and revert the phase commit on the branch if needed). After the merge: revert the merge commit on main (git revert -m 1), which restores the single dlt_sync.py; no release, data or state format changed.

<details><summary>Reference: rubric and healer hint</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| ci-green-on-the-merged-head | The PR's last head commit, the one merged, has all 8 CI jobs green; a fix pushed after a red run must itself go green before the merge. Scale: 10 = no reviewer could ask for more; 8 = a competent, complete move; minScore is the acceptable bar. | `gh pr checks <PR>` lists unit, both e2e jobs (sync and Server on DuckDB; Server on Postgres), connector-mysql (mysql 8.4), connector-mysql (mariadb 11.4), connector-mssql, connector-mongo and connector-community, all pass<br>`gh pr view <PR> --json headRefOid,mergeCommit` shows a headRefOid whose checks are those green runs, and that headRefOid is the second parent of the merge commit (`git rev-parse <merge>^2`)<br>9-10 only if no job needed a rerun; a rerun of a flaky job is named in the PR with the failing test's name | a small fix is pushed after one connector job failed, and the PR is merged while the new run is still in progress<br>the connector-community job is skipped or cancelled and counted as passing | 8 |
| pr-body-line-counts-match-main | The PR body records dlt_sync.py going from 1,202 lines to its real after count and names the new modules; the after count matches the merged tree. Scale: 10 = no reviewer could ask for more; 8 = a competent, complete move; minScore is the acceptable bar. | `gh pr view <PR> --json body` contains "1,202" (or 1202) and an after count equal to `git show <merge>:src/adops/infrastructure/dlt_sync.py \| wc -l`<br>the body names warehouse_connections.py, pending_load.py, source_reads.py, warehouse_measurement.py, sql_table_load.py and document_load.py<br>the body ends with the Claude Code attribution line | the after count is copied from phase 4 and a CI fix later added lines to dlt_sync.py, so the body is stale | 7 |
| no-release-side-effects | The refactor ships no release: the package version, tags and release workflow are untouched. Scale: 10 = no reviewer could ask for more; 8 = a competent, complete move; minScore is the acceptable bar. | `git diff <merge>^1 <merge> -- src/adops/__init__.py pyproject.toml uv.lock site` is empty, so __version__ stays "0.15.0"<br>`git tag --points-at <merge>` prints nothing and `gh run list --workflow release.yml --limit 1` shows no run newer than the v0.15.0 one<br>the user's yes to merge was asked before `gh pr merge` ran (the merge time is after the question in the session) | the version is bumped to 0.15.1 'to mark the refactor', which then needs a tag to stay consistent with PyPI | 8 |
| merge-is-revertable | The PR is merged as a merge commit (not squash or rebase) so `git revert -m 1` restores the single dlt_sync.py cleanly. Scale: 10 = no reviewer could ask for more; 8 = a competent, complete move; minScore is the acceptable bar. | `git cat-file -p <merge>` shows two parent lines<br>on a scratch branch, `git revert -m 1 --no-edit <merge>` applies with no conflict and `wc -l src/adops/infrastructure/dlt_sync.py` then prints 1202; delete the scratch branch afterwards<br>`git ls-remote origin h57-split-dlt-sync-load-module` either prints nothing (branch deleted after merge) or the merged head | the PR is squash-merged, so reverting needs a hand-made diff and the per-phase commits are lost | 7 |

Healer hint: If a CI job is red, fix it on the branch and wait for a full green run on the new head before asking to merge — never merge on a run of an older head.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| call graph: DltSync coordinator (lines 231-629) | DltSync methods resolve these module-level names in dlt_sync's namespace: local_state_dir (__init__), MongoFeed (__init__ default), DEFAULT_LAYOUT, source_engine (_measure/preflight/sync), measure_table (_measure), switched_away (_switched), saved_cursor (_saved_cursor), duckdb_file (_warehouse_exists), _source_facts (preflight), _TablePii + sample_counter + _load_staged/_load_table (sync), staging_load + warehouse_destination + warehouse_client (_open_staging/_copy/_warehouse_pipeline), _drop_not_null (make_columns_nullable), reset_table (drop_tables_for_reload), rewind_start/_finish_pending_load/cursor_bound/CursorBound/cursor_path/SyncFailedError (_preflight_collection), document_samples/_load_documents/_load_staged_documents (_sync_documents), _load_stream (_sync_community), plan_marker (_marker), MissingCommunityFeedError (_feed), UnsupportedFreshnessColumnError/ConnectorInstallFailed/_rule_timed_out (_guarded). _preflight_collection calls _finish_pending_load directly, so the coordinator depends on the pending-load seam as well as the loaders. | src/adops/infrastructure/dlt_sync.py | Keep DltSync, _guarded, _rule_timed_out, _where, _warehouse_pipeline in dlt_sync.py and import every moved helper into dlt_sync by name (from x import y) so patches targeting dlt_sync.<name> for names DltSync resolves keep working. |
| call graph: helper layering (bottom-up) | L0 (no internal deps): NAMING, DEFAULT_LAYOUT, engines/destinations + SOURCE_ENGINES/WAREHOUSE_DESTINATIONS, source_engine, warehouse_destination, local_state_dir, duckdb_file, duckdb_file_locked, warehouse_client, UnknownConnectionKindError, _silence_dlt_logger. L1 source side: _reach_source, _source_row_count, _source_facts, _cursor_start. L1 warehouse measurement: _Measurement, _MEASURED_CHECKS, UnsupportedFreshnessColumnError, _measure_warehouse, _column, _declared_expression, _declared_facts, _as_datetime, _load_facts, _loaded_types, _drop_not_null, _drop_not_null_in_dataset. L1 dlt run/pending load: is_schema_race, SCHEMA_RACE_ATTEMPTS, _run, _load_after_schema_race, _remove_loaded_packages, DLT_TABLE_PREFIX, should_replay, PII_MARKER_FILE, NO_PII, _marker_file/_save_marker/_saved_marker, _pending_tables, _existing_tables, _finish_pending_load, _save_cursor (used by _load_table and _load_documents). L2 SQL row source: _TablePii, NO_TABLE_PII (needs NO_PII), sample_counter, _resource, _AfterIncremental, _counted, _disposition. L3 loaders: _load_table, _load_staged, _load_stream; _load_documents, _load_staged_documents (+ document_samples, _unmarked_document_column). All arrows point down; no back-references to DltSync. | src/adops/infrastructure/dlt_sync.py | Cut modules so imports go one way: warehouse_connections (L0) <- source reads, measurement, pending_load/run <- table/document loaders <- dlt_sync. _reach_source/_source_row_count/_source_facts are source-side, not measurement; _save_cursor belongs with dlt state/pending load since documents use it too. |
| call graph: duplicated load sequence relevant to MAP #56 | All five loaders repeat: _finish_pending_load -> _measure_warehouse(before) -> _save_marker -> _run -> _remove_loaded_packages -> _measure_warehouse(after, checks) -> _load_facts; staged variants skip marker/pending-load for SQL. MAP #56 would touch DltSync.sync's staged_here dispatch (lines 370-375) and _load_staged/_load_table. | src/adops/infrastructure/dlt_sync.py | Keep the SQL loaders (_load_table, _load_staged, _load_stream) together in one module. Merging the skeleton is a redesign: out of scope. MAP #56 will still edit one line in DltSync.sync. |
| seam isolation: already-split modules do not import dlt_sync | staging_load, community_feed, mongo_feed, mongo_batches, mongo_cursor, mongo_source, pii_rows, pii_sample, pii_redact, source_statistics, dlt_state_folder, pii_reset, airbyte_connector import nothing from dlt_sync. staging_load gets its warehouse connection as an injected connect partial (DltSync._copy line 418). |  | No cycle today. New seam modules may import these leaves and must never import dlt_sync. |
| src importers of dlt_sync (9 modules, exact names) | interface/mcp_server.py:76 duckdb_file; environment_warehouse.py:66 CursorRewind, DltSync, duckdb_file, local_state_dir; adops_store.py:27 DEFAULT_LAYOUT, duckdb_file, warehouse_destination; postgres_reverse_sync.py:23-27 local_state_dir, warehouse_client, warehouse_destination; dbt_transform.py:27 UnknownConnectionKindError, duckdb_file; warehouse_lock.py:19 duckdb_file, duckdb_file_locked; disk_space.py:8 duckdb_file, local_state_dir; connection_probe.py:24 duckdb_file, duckdb_file_locked, source_engine; warehouse_schemas.py:17-23 DEFAULT_LAYOUT, NAMING, local_state_dir, warehouse_client, warehouse_destination. |  | Except CursorRewind/DltSync every name is in the warehouse_connections seam. Re-export keeps importers unchanged; retargeting is optional and, if taken, done in one step; re-exports need __all__ or `import x as x` for ruff F401. |
| conflict: public-name list in analysis is incomplete | Analysis omits NAMING (warehouse_schemas.py:19) and SOURCE_ENGINES (test_dlt_sync.py:1586 monkeypatch.setitem). Tests import private names from dlt_sync: SCHEMA_RACE_ATTEMPTS, _resource, _run, _silence_dlt_logger (test_dlt_sync.py:66-77), _resource (test_run_command.py:69, test_pii_reset.py:22), and attribute access NO_TABLE_PII, _TablePii, _save_marker, PII_MARKER_FILE, NO_PII (test_dlt_sync.py:2361-2365, 2399, 2449, 2457), _save_marker, local_state_dir (test_dlt_sync_community.py:464, 656, 684, 727, 864). | src/adops/infrastructure/warehouse_schemas.py | Add NAMING to the kept names or retarget warehouse_schemas.py; retarget private-name test imports to the new modules; SOURCE_ENGINES setitem keeps working through the shared dict. |
| test monkeypatch sites targeting dlt_sync (file:line) | (1) test_dlt_sync.py:1125 setattr(dlt_sync,'measure_table') resolved in DltSync._measure. (2) test_dlt_sync.py:1263 '...dlt_sync._source_facts' resolved in DltSync.preflight. (3) test_dlt_sync.py:1586 setitem(dlt_sync.SOURCE_ENGINES) shared dict. (4) test_dlt_sync.py:1655 '...dlt_sync._drop_not_null' resolved in make_columns_nullable. (5) test_dlt_sync_community.py:287 setattr(dlt_sync,'source_engine') resolved in DltSync. (6) test_dlt_sync_pii_sample.py:205 setattr(dlt_sync,'_counted') resolved inside _resource (line 975). (7) test_pii_reset.py:294 setattr(dlt_sync,'reset_table') resolved in drop_tables_for_reload. (8) tests/connectors/conftest.py:306 setattr(dlt_sync,'MongoFeed', partial(batch_size=2)) resolved in DltSync.__init__. |  | Sites 1,2,4,5,7,8 keep working if DltSync stays in dlt_sync.py and imports names by name; site 3 via shared dict. Site 6 is the real drift risk: once _resource moves, patching dlt_sync._counted is a silent no-op and the test still passes; the phase moving _resource/_counted must retarget it. |
| unit test files for dlt_sync (line counts) | test_dlt_sync.py 2,721; test_dlt_sync_community.py 979; test_dlt_sync_mongo_incremental.py 694; test_dlt_sync_pii_sample.py 231; others importing dlt_sync names: test_pii_reset.py, test_mongo_feed_pii_sample.py, test_staging_load.py, test_environment_warehouse.py, test_dbt_transform.py, test_connection_probe.py, test_source_statistics.py, test_community_feed.py (sample_counter), test_warehouse_schemas.py, test_postgres_reverse_sync.py (also imports SENTINEL_PASSWORD, assert_no_secret, unreachable_postgres from test_dlt_sync), test_parallel_runs_postgres.py, test_mongo_batches.py, adops_store tests, interface/test_run_command.py, interface/test_server.py; tests/connectors/conftest.py, test_mongodb_documents.py, dialects/sql.py; tests/e2e/test_server.py (DEFAULT_LAYOUT). |  | Re-exports keep most of these untouched. Splitting test_dlt_sync.py is optional; if done keep the helpers importable for test_postgres_reverse_sync.py:11. |
| import-time side effects | dlt_sync runs _silence_dlt_logger() at import (line 95) and builds is_schema_race = retry_schema_update() and NO_PII = plan_marker({}) at module level. Tests call _silence_dlt_logger directly (test_dlt_sync.py:1671) and use SCHEMA_RACE_ATTEMPTS (2164-2219). The 9 importers get the silencing as a side effect. | src/adops/infrastructure/dlt_sync.py | If _silence_dlt_logger moves, its module-level call goes in warehouse_connections so every dlt path still runs it; the run/retry module owning _run carries is_schema_race and SCHEMA_RACE_ATTEMPTS. |
| needs: DltSync stays sole Sync adapter, ports unchanged | present: application/ports.py defines the Sync port; dlt_sync imports Resolved*, SyncResult, errors from it and SyncFailedError from application/run_pipeline.py:36; no other Sync implementation in infrastructure/. | src/adops/application/ports.py | None; application/domain gain no imports. |
| needs: already-split collaborators exist | present: staging_load.py (241), community_feed.py (348), mongo_feed.py (477), mongo_batches.py (68), mongo_cursor.py (54), mongo_source.py (271), pii_rows.py (65), pii_sample.py (74), pii_reset.py (33), source_statistics.py (154), dlt_state_folder.py (111). |  | source_statistics.py exists: name a _source_facts/_reach_source module differently, e.g. source_reads.py. |
| needs: clean starting tree | present with caveats: HEAD 52402d8; uncommitted memory-file edits in blockers.md/discoveries.md (PLAN compaction + h37 resolutions), tests/.DS_Store and untracked .DS_Store files, docs/roadmaps/.tmp/. |  | Phase 1 starts on a branch after the planning commit; never stage .DS_Store. |
| needs: local e2e and connector suites runnable | unknown: g6/g7 need Docker (e2e), MySQL/MariaDB, MSSQL, Mongo, Community connectors. tests/connectors/conftest.py:306 depends on dlt_sync.MongoFeed being patchable. | tests/connectors/conftest.py | Keep the MongoFeed default in DltSync.__init__ resolved from dlt_sync, or retarget conftest.py:306. |
| guard g1: 100% line+branch coverage, no pragma | Moving code keeps branches; plain import re-exports are covered; wrapper shims would be new lines needing tests. |  | Plain from-imports only, no wrapper functions; run unit --cov after each phase; no pragma (g9). |
| guard g2: ruff F401 on re-exports | ruff E,F,W,I,B,UP on; names imported only to re-export (NAMING, duckdb_file_locked, warehouse_client, SOURCE_ENGINES, ...) are flagged unused. |  | Declare __all__ in dlt_sync.py, use `import name as name`, or retarget the importers — decide in the plan. |
| guard g9: layer rule | domain/application import ban only affects domain/ and application/; new modules are all under infrastructure/. |  | No conflict if nothing moves into application/. |
| guard g3/g4: identifier guard on docs | Roadmap and horizon .md files under docs/ are scanned at commit. |  | Cite paths and lines freely; never paste DSNs or hostnames. |

## Repo guards this plan works under

| Guard | Enforces | Fires | Defined in | Phases |
|---|---|---|---|---|
| g1 | uv run pytest tests/unit --cov must reach 100% line+branch coverage of package adops (fail_under=100, branch=true; only 'if TYPE_CHECKING:' excluded); needs ADOPS_TEST_POSTGRES_DSN Postgres service | on pull request / push to main | .github/workflows/ci.yml (job unit) + pyproject.toml [tool.coverage] | 1, 2, 3, 4, 5 |
| g2 | ruff check must pass (rules E,F,W,I,B,UP; line-length 100, py312) | on pull request / push to main | .github/workflows/ci.yml (job unit) | 1, 2, 3, 4, 5 |
| g3 | blocks commits whose staged .md, docs/*.json or site text files contain IPv4s, AWS account ids, EC2/compute hostnames or values from git-ignored .env files | pre-commit | .githooks/pre-commit (core.hooksPath=.githooks) -> scripts/identifier_guard.py | all (repo-wide) |
| g4 | Identifier Guard over all tracked in-scope files | on pull request / push to main | .github/workflows/ci.yml (job unit) | 5 |
| g5 | uv sync --locked must succeed (uv.lock in sync) and the built wheel must contain the listed project templates | on pull request / push to main | .github/workflows/ci.yml (job unit) | 4 |
| g6 | Docker e2e 'sync and Server on DuckDB' and 'Server on Postgres' must pass within timeout-minutes 30 each | on pull request / push to main | .github/workflows/ci.yml (job e2e, 2-entry matrix) | 1, 2, 3, 4, 5 |
| g7 | Connector Test Suite against real MySQL/MariaDB, SQL Server 2022, MongoDB 8 and real Community connectors (PyPI) must pass, each within timeout-minutes 15 | on pull request / push to main | .github/workflows/ci.yml (jobs connector-mysql [mysql 8.4, mariadb 11.4], connector-mssql, connector-mongo, connector-community) | 1, 2, 4, 5 |
| g8 | publishes adops to PyPI on any v* tag with no tests or approval step (irrelevant unless releasing) | push of tag v* | .github/workflows/release.yml | 5 |
| g9 | no 'pragma: no cover' except TYPE_CHECKING; domain/application import no framework (dlt, dagster, typer, os.environ) | on review | docs/roadmaps/agentic-dataops/decisions.md (h1) | 1 |

## Out of Scope

- {"item": "MAP #56 Keep Yesterday's Table for light Full Refresh loads", "reason": "This split only prepares for it. Routing light tables through Staging Copy + Swap is a behaviour change, and its pii half is blocked by the h44/h50 drop-first decisions."}
- {"item": "Any behaviour, output or error-message change, including bug fixes found along the way", "reason": "The bar is 'behaviour unchanged'. A real bug found during the split goes into discoveries/blockers for a later horizon."}
- {"item": "Changes to the Sync port, application/ports.py, fakes.py or any domain rule", "reason": "DltSync stays the one adapter behind an unchanged port (h1). Fakes stay unchanged (h36 precedent)."}
- {"item": "Splitting or reworking staging_load.py, community_feed.py, mongo_feed.py, mongo_batches.py, airbyte_connector.py, run_pipeline.py (1,514 lines) or other large files", "reason": "They are already separate modules or outside the dlt load path the task names."}
- {"item": "Version bump, tag, PyPI release, site/llms.txt wording", "reason": "The user chose 'Tested PR, merged, no release'. Users see no change."}
- {"item": "AWS or real-Server trial", "reason": "The h35/h36 pure-refactor bar is unit 100% + local e2e + CI. No AWS trial is needed."}
- {"item": "Answering open h43/h44 heavy-read blockers (preflight COUNT(*), DuckDB flock release, Free-Space multiplier, pii reloads via Swap)", "reason": "They are design questions for later load-path horizons, not part of moving code."}
- {"item": "Resolving the three h37 Mongo blockers", "reason": "The user decided to mark them resolved by h38 decisions. That is bookkeeping outside this horizon's phases."}
- {"item": "Rewriting or deduplicating the unit tests beyond import paths and monkeypatch targets", "reason": "Test assertions are the proof that behaviour did not change. Splitting test files is optional and limited to moving tests unchanged."}
- {"item": "ADR, GLOSSARY or user docs changes", "reason": "There are no new domain concepts and no user-visible change. At most, CLAUDE.md or code maps note the new module names."}
- Merge the load sequence the five loaders repeat (settle Pending Load, measure, save marker, run, drop packages, measure, LoadFacts) into one skeleton — A redesign, not a move; fails 'behaviour unchanged' risk budget and the binding no-merge constraint. Revisit in MAP #56 if it needs it.
- MAP #56 Keep Yesterday's Table for light Full Refresh loads — This horizon only prepares the code; the feature is a behaviour change for a later horizon.
- Split tests/unit/infrastructure/test_dlt_sync.py (2,721 lines) along the new modules — Optional per the analysis; not needed for done and risks churning test code whose asserts are the proof of no change.
- Retarget importers of CursorRewind and DltSync away from dlt_sync — DltSync itself uses CursorRewind, so importing it from dlt_sync is a genuine use, not a shim; moving these imports adds churn with no benefit.
- Open heavy-read and load-path blockers (SQL preflight COUNT(*), DuckDB flock release, Free-Space multiplier, pii reloads via Swap) — Design questions for later load-path horizons; any fix would change behaviour.
- Version bump, tag, PyPI release or site wording — User chose 'Tested PR, merged, no release'; users see no change.

## Success Criteria

- dlt_sync.py keeps only the DltSync class (thin coordinator: preflight, sync dispatch, swap/discard, heavy_facts, make_columns_nullable, drop_tables_for_reload, _guarded) with by-name imports of what DltSync uses; no re-export list. Target: about 500 lines (DltSync alone is about 400).
- Final seams: warehouse_connections.py (engines, destinations, Warehouse client, local paths, dlt log silencing), pending_load.py (dlt run, schema-race retry, Pending Load replay, pii marker, _save_cursor, _TablePii/NO_TABLE_PII), source_reads.py, warehouse_measurement.py, sql_table_load.py (+CursorRewind, sample_counter) and document_load.py; dlt_sync.py keeps DltSync.
- Behaviour unchanged. Run Log output, Step notes, LoadFacts and SourceFacts, Check verdicts, Step Fingerprints, dlt pipeline and dataset names, Staging Copy names, the Swap SQL and its order, the pii marker file name and format, and error types and messages are all the same. No test asserts on behaviour need to change. The only test edits allowed are import paths and monkeypatch targets.
- DltSync and CursorRewind stay importable from adops.infrastructure.dlt_sync; every other moved name is imported from its new module, and all src and test importers are retargeted in the phase that moves it (user-approved plan constraint: no re-export shim).
- The Sync port (application/ports.py), tests/unit/fakes.py (RecordingSync and the others) and every Protocol are unchanged. domain/ and application/ get no new imports.
- g1: uv run pytest tests/unit --cov reaches 100% line+branch coverage with no new 'pragma: no cover'. g2: uv run ruff check passes.
- After each phase, the local Docker e2e 'test_server and duckdb' passes (h34-h36 refactor bar). The local connector suites for the touched Source kinds pass where they can run.
- The work ends on a branch with a PR to main. All 8 CI jobs are green: unit, e2e x2, connector-mysql [mysql 8.4 + mariadb 11.4], connector-mssql, connector-mongo, connector-community. The PR is merged to main. There is no version bump, tag or PyPI release.
- Move connection helpers into their own module: src/adops/infrastructure/warehouse_connections.py holds all Source-engine, Warehouse-destination, Warehouse-client and local-path helpers; dlt_sync.py no longer defines them and no src or test module imports them from dlt_sync; unit 100%, ruff clean and local e2e `test_server and duckdb` green.
- Move dlt runs and Pending Load recovery out: src/adops/infrastructure/pending_load.py holds the dlt run, schema-race retry, Pending Load replay/abort, pii marker and cursor-save code plus _TablePii; dlt_sync.py no longer defines them; unit 100%, ruff clean and local e2e `test_server and duckdb` green.
- Split Source reads and Warehouse measurement into modules: dlt_sync.py no longer defines any Source-read or Warehouse-measurement helper: they live in source_reads.py and warehouse_measurement.py, each well under 350 lines; unit 100%, ruff clean and local e2e `test_server and duckdb` green.
- Move the SQL and document loaders out: A commit on the refactor branch in which src/adops/infrastructure/dlt_sync.py holds only the thin DltSync coordinator (about 500 lines, down from 1,202) and the SQL and document loaders live in sql_table_load.py and document_load.py; test imports and the _counted monkeypatch point at the new modules (the monkeypatched test fails without the patch); ruff clean, unit --cov at 100%, local e2e `test_server and duckdb` green; dlt_sync.py before/after line counts noted.
- Test the split on CI and merge it: A merged PR on main, its body recording dlt_sync.py going from 1,202 lines to about 500, with all 8 CI jobs green and no version bump, tag or release.

## Candid Review

Go. Biggest worry: names like `duckdb_file_locked`, `NAMING` and `warehouse_client` stop importing from `dlt_sync` once the importers are pointed at `warehouse_connections`; no templates or docs import them, so the risk is low. No size check applies (nothing accumulates: a code move with no new store, log or cache). The two acceptance conflicts it raised (importer rule, line target) were fixed in the analysis.

## Alignment Preview

Accepted on the first preview, no redirect. The user confirmed the 7 assumptions (names kept, no re-export shim, DltSync and CursorRewind stay in dlt_sync, `_TablePii` in pending_load, asserts never change, test-file split later, planning commit before branching).

## Quality Gate

Full path, one iteration. Critic: 0 blockers, 1 major (`testable-rubrics`: the test-diff grep check failed on multi-line import edits; the hard 500-line cap could fail a correct move). The major was healed by applying the critic's own fix proposal verbatim (assert/test-name/fixture grep; "about 500, at most 520") without a separate healer call. Four minor items fixed mechanically: blast radius `low` → `small`, `_MeasuredCheck` added to phase 3's move list, the unused `dlt_sync` import in `test_dlt_sync_pii_sample.py` named in phase 4, success-criteria seam list updated. Accepted debt (minor): `_TablePii`/`_save_cursor` sit in `pending_load` for one-way imports rather than cohesion; the user's merge approval is a phase input, not a required material; connector suites run locally only where DSNs are set, otherwise in CI on the PR. No verification call was needed. Verdict: passed.

## Cost

Agent calls: 10 against a full-path budget of 9–11 plus up to 2 patch calls — memory brief, Stage 1, Discovery, Stage 3, 1 patch call (split the last phase), candid review, Stage 3.5, Stage 4, critic; no verify or healer call.

## Full analysis

**Domain shape:** technical — The objective is restructuring one infrastructure adapter module with behaviour held constant. It changes no business rule, entity or workflow.

**Ubiquitous language**

- DltSync (the thin coordinator, the one Sync-port adapter)
- Seam module (a new infrastructure module that owns one slice: connections, pending load, measurement, SQL table load, document load)
- Pending Load (leftover dlt load package replayed or aborted at Step start, with its pii marker)
- Staging Copy / Swap (h44 heavy Full Refresh path, already in staging_load.py)
- Warehouse measurement (LoadFacts / declared facts measured after load, verdicts stay in domain rules)
- Re-export (a public name still importable from adops.infrastructure.dlt_sync)
- Monkeypatch target (the module where a patched name is actually looked up)
- Behaviour unchanged (no test assertion, Run Log text, pipeline name or error changes)

**Assumptions**

- This counts as a pure refactor under the h35/h36 precedent: unit at 100%, local e2e after each phase, both CI e2e jobs green, no AWS trial, no release. The user confirmed this ('Tested PR, merged, no release').
- DltSync stays the single adapter behind the Sync port (h1 decision). The split makes module-level helpers and collaborators that DltSync calls. It does not add new ports or new Sync implementations.
- The h36 precedent applies: keep today's class and function names and move them without renaming. Private helpers (_resource, _drop_not_null, _source_facts, _counted, _TablePii, ...) may move with their underscore names. Tests then import them from their new module.
- Tests that monkeypatch dlt_sync.<name> are retargeted to the module that now looks the name up. The 6+ sites are: measure_table, _source_facts, _drop_not_null, _counted, source_engine, MongoFeed (connectors/conftest.py), reset_table (test_pii_reset.py). Retargeting a monkeypatch is a mechanical test edit, not a behaviour change. Changing what a test asserts is out of bounds.
- staging_load.py (h44), community_feed.py, mongo_feed.py, mongo_batches.py, pii_rows.py, pii_sample.py and source_statistics.py are already split out. They stay as they are, apart from import lines.
- About 4 phases plus a PR/closure step fits the user's 'about 3-4 steps' answer. One seam per phase, or two small seams together. Each phase leaves main-branch behaviour intact and passes all gates on its own.
- The test files can be split along the same seams where that is cheap (test_dlt_sync.py is 2,721 lines). This is optional and not required for done.
- Before this horizon starts, the uncommitted changes in blockers.md and discoveries.md (the three h37 Mongo blockers marked resolved by h38) are bookkeeping by the coordinator.

**Risks**

- Monkeypatch drift. A test that patches dlt_sync.X keeps passing vacuously, or starts failing, once X is looked up from another module. The test then stops covering what it claims to. Mitigation: for each moved name, grep the setattr sites (string paths 'adops.infrastructure.dlt_sync.<name>' and attribute form dlt_sync.<name>). Patch the lookup module, and confirm that the patched path is actually hit, for example by a test that fails if the patch is removed.
- Import cycles. New modules need SyncFailedError and ports from application, and DltSync must import them. A helper that imports back from dlt_sync for duckdb_file or source_engine creates a cycle. Mitigation: dependencies point one way only, from the dlt_sync coordinator to the seam modules to warehouse_connections.
- Coverage holes. Moving code can expose branches that are covered today only through DltSync paths that tests patch differently. Moving code can also leave dead re-export shims that coverage counts. 100% must hold without pragma (g1/g9).
- Hidden behaviour change through closures and partials. _guarded wraps errors into SyncFailedError with the secret masking. Per h43, statistics errors must NOT go through _guarded. Per h48, CommunityFeed.preflight raises SourceUnreachable. Moving _guarded or the statistics call could change which errors are wrapped. _guarded stays on DltSync and the call sites keep their order.
- dlt pipeline identity. Pipeline names, pipelines_dir, restore_from_destination=True and dataset names must be computed exactly as today, or dlt state, Connector Bookmarks, saved Mongo cursors and Pending Load replays are lost on upgrade. These names are not asserted in the unit tests everywhere, so local e2e and connector suites are the real guard.
- Pending-load and pii-marker recovery is subtle (h32 stale-load drop, should_replay, marker plan) and is covered by kill-style e2e. Moving it carries the most risk. Move it as one unit, with its tests, in its own phase.
- Merge conflicts or rework if another load-path change lands at the same time. None is planned: MAP #56 comes after this horizon.
- Scope creep into a redesign: new ports, renamed concepts, or 'while we are here' fixes such as the SQL preflight COUNT(*) blocker or Mongo in-memory preflight. These would break 'behaviour unchanged' and must be deferred.
- Low value. Two of the three features the split was meant for have already shipped without it, and MAP #56 is still speculative. The user chose the full split anyway, so this is accepted and not a reason to reopen the choice.
