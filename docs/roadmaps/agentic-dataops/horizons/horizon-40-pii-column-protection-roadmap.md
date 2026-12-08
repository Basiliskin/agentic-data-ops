# Horizon 40 — PII protection for Sync tables

## Executive Summary

**🎯 What are we trying to achieve?** A Pipeline author can mark any Sync table column `pii: drop`, `hash` or `keep`. `drop` never reaches any Warehouse. `hash` is stored as a salted HMAC-SHA256 hash everywhere. `keep` is raw only in stage and prod, and hashed in dev, every Branch and any other Environment. adops also warns about columns whose names look personal, both in `adops validate` and on every Sync run. The design is recorded as ADR-0022.

**🧠 Why does this change need to happen?** Today every Source column is copied raw into every Environment, including Branch and dev copies that developers and the Assistant work in. There is no way to keep personal data out, and nothing points out a column that obviously holds it.

**At a glance**
- Phases: 8 (revision 1 added the cleanup step, revision 2 the reload on a tightened text column; see "Revision 1" and "Revision 2" below)
- Complexity: High (touches domain rules, run planning, both load adapters, Branch reuse and Breaking Change detection)
- Main risk: Conflict with h6 Branch deferral (dbt sources read stage raw_<source> via var): an unchanged Sync Step is normally deferred to stage's unhashed raw tables. The confirmed answer forces a re-sync for keep tables. This must be implemented in the Branch dispatch/Changed Step logic, or Branch dbt silently reads raw PII. It is the highest-impact correctness risk.
- Target: 100% line+branch unit coverage; real MySQL, SQL Server and Mongo connector cases green on a draft PR; no release
- Testing focus: the Environment × setting matrix, the salt failing closed, no raw value in the Warehouse, the loaded-shape Breaking Change, exact pinned messages

## Revision 1 (replan, 2026-12-08)

**Why** — Phase 3 found that `pii:` added to an already-loaded column either fails the load (dlt never changes a loaded column's type, e.g. bigint → text) or leaves old rows raw. The user chose one cleanup step: once the pii change is accepted, drop the table and reload it from the Source. Revision 0 is kept at `horizon-40-pii-column-protection-roadmap.rev0.json`.

**What changed** — one phase added (below); Phase 7 now depends on it and tests/documents it; the out-of-scope item on scrubbing already-loaded raw values narrowed to tables with no accepted pii change, Warehouse backups/time travel and dlt load history; new risk: a reload loses rows only the Warehouse still holds.

### Phase 5 — Drop and reload tables after accepted pii change

Technical ID: `clean-up-columns-after-pii-change` · Schema change review (Breaking Change) · cross-cutting · medium

**Goal** — When a pii-driven Breaking Change is accepted (an accepted-change record applied in a stage, prod or Branch run, or adops accept-schema in dev or a Branch), the affected Sync table is dropped from the Warehouse (Child tables and staging copies included) together with its dlt stored schema and saved cursor, and reloaded from the start before rows load, so the dropped column is gone and every old value of a hashed column is hashed, for SQL and Mongo, Full Refresh and Incremental. The reset is idempotent until the record is applied, and the Volume Anomaly Check is skipped for a reloaded table. Result: An accepted pii-driven drop or retype (run record or dev/Branch accept-schema) drops and reloads exactly the affected tables with their dlt schema and cursor, Volume Anomaly skipped for them, unit-tested on DuckDB and Postgres for SQL and Mongo, Full Refresh and Incremental

**Why** — dlt never changes the type of a column it has already loaded, and a merge load never rewrites old rows. So adding pii: hash or drop to an already-loaded column either fails the load (bigint to text) or leaves old raw values. dlt has no column-level drop, so the reliable cure is to drop the whole table and let it reload. This one step builds the drop mechanism behind the Sync port (infrastructure) and the small pure rule that decides which tables to reload from the accepted changes (application), and calls it from the two places where a change is accepted. It is one step at the user's request, to keep the horizon at 7 steps.

**Where**
- src/adops/application/ports.py (one new Sync Protocol method next to make_columns_nullable)
- src/adops/infrastructure/pii_reset.py (new: dlt table drop + stored-schema and cursor reset + pending-package abort)
- src/adops/infrastructure/dlt_sync.py (thin: DltSync method delegating to pii_reset)
- src/adops/application/pii_cleanup.py (new: pure decision of which root tables to reload)
- src/adops/application/run_pipeline.py (thin: call after _accept_breaking in SQL and Mongo branches, re-preflight after a reset, Volume Anomaly skip)
- src/adops/application/accept_schema.py (apply_schema_acceptance calls the same decision and the Sync drop method)
- tests/unit/infrastructure/test_pii_reset.py (new)
- tests/unit/infrastructure/test_dlt_sync.py
- tests/unit/application/test_pii_cleanup.py (new)
- tests/unit/application/test_run_pipeline.py
- tests/unit/application/test_accept_schema.py
- tests/unit/application/fakes.py
- tests/unit/interface/test_mcp_server.py (no-op method on its fake Sync)

**Changes**
- Work in two commits graded together: (a) the Sync port signature, infrastructure/pii_reset.py (about 150 lines at most), the DltSync delegate, the fake Syncs and test_pii_reset.py; (b) application/pii_cleanup.py, the run_pipeline.py (about 30 lines at most) and accept_schema.py calls and their tests. The test_mcp_server.py fake edit is a one-line no-op.
- Add a Sync Protocol method, e.g. drop_tables_for_reload(step, tables, warehouse) -> None, in application/ports.py beside make_columns_nullable; add it to DltSync as a thin delegate for SQL and Mongo Sources and as a no-op/recorder to every fake Sync.
- In new infrastructure/pii_reset.py, use dlt's own drop path (refresh='drop_resources' scoped to the named resources, or dlt's drop helper) to drop each named table and its Child tables from the dataset and with_staging_dataset(), remove them from the stored schema, clear their incremental state, and persist it so sync_destination()/restore_from_destination does not bring the old schema or cursor back. Build any SQL with escape_column_name/make_qualified_table_name.
- Before dropping, abort any pending or normalized load package of the Step (the _finish_pending_load precedent), so a package holding raw values is never loaded after the reset.
- Add application/pii_cleanup.py with a pure tables_to_reload(step, accepted changes per table, Environment kind): a table is picked when an accepted change is '<col> dropped' for a DROP column or '<col> retyped (... -> text)' for a HASH column under table_treatments for that Environment kind; Mongo Child-table changes map to the root table; non-pii changes pick nothing.
- In PlannedStep.__call__, right after _accept_breaking in both the SQL branch (next to _relax_dropped) and the Mongo branch, call sync.drop_tables_for_reload for the chosen tables, then run sync.preflight again before sync.sync so the Mongo reader reads the whole collection; skip VOLUME_ANOMALY for a reloaded table with a pinned SKIPPED message ('<table>: volume_anomaly skipped — a pii change reloads this table').
- Name each table about to be reloaded in the run notes and in the accept-schema output ('<table>: reloaded from the Source because a pii change was accepted'), so the user sees that rows only the Warehouse still holds are lost.
- In accept_schema.apply_schema_acceptance (dev and Branch accept-schema), apply the same decision to the found changes under the Environment kind it reports under, and call sync.drop_tables_for_reload before the snapshot save.
- Make every call idempotent (already-absent table, no saved cursor, empty table list: no error, no change) and make no call when there is no accepted pii-driven change, so runs without pii changes behave exactly as today.
- Unit-test on real DuckDB and Postgres Warehouses: SQL bigint column loaded, reset, synced with hash -> text with every old row hashed; Incremental reload reads every row; Full Refresh; Mongo top-level and Child-table (orders__items.x); second reset is a no-op; pending package aborted. Keep test_a_mongo_field_hashed_after_it_loaded_as_bigint_gets_no_variant_column pinning 'load failed' without a reset and add a companion where the reset runs first.
- Unit-test the application side with the recording fake Sync: drop and hash accepted by record in stage (SQL and Mongo, Full Refresh and Incremental), a non-pii accepted drop (no reset), keep retyped in dev and Branch accept-schema (reset), a failed Check after a reset then a second run (reset again, record then applied), the Volume Anomaly skip message and the re-preflight call order.

**Verify** — After an accepted pii change, the reloaded table holds no raw or old-typed value (≥8), The pure rule reloads only the tables a pii change was accepted for (≥8), The reset runs where a change is accepted: in the run (SQL and Mongo) and in accept-schema (≥8), The reset is safe to repeat and invisible when no pii change was accepted (≥8), No load package holding raw values survives the reset (≥8), dlt and SQL stay in infrastructure; the decision is pure application code (≥8)

## Revision 2 (replan, 2026-12-08)

**Why** — Phase 5 left a gap: `pii: hash` (or `keep` outside stage/prod) added to a column already loaded as plain text (MySQL/Postgres TEXT, Mongo strings) does not change the column type, so no Breaking Change is found, nothing reloads, and old Incremental rows stay raw. varchar/nvarchar columns are not affected because they already show as retyped. The user chose: reload automatically when a column's treatment tightens (no record or accept-schema), never on loosening, and one extra step (8 steps, one exception to the 7-step limit). Revision 1 is kept at `horizon-40-pii-column-protection-roadmap.rev1.json`.

**What changed** — one phase added (Phase 7 below); the connector-proof step is now Phase 8, depends on it, adds MySQL TEXT, Branch keep and Mongo string tightening cases, and documents the automatic reload and the one-time reload after upgrade in ADR-0022; success criterion (8c) added; the out-of-scope scrubbing item narrowed again.

### Phase 7 — Reload tables when a column's pii treatment tightens

Technical ID: `reload-tables-when-pii-tightens` · Schema change review (Breaking Change) · cross-cutting · medium

**Goal** — Every schema snapshot save records the effective own pii treatments of that loaded table (SQL table, Mongo main and Child tables). When a column's current effective treatment is tighter than the recorded one (raw -> hash, raw/hash -> drop) and the loaded-shape compare finds no Breaking Change for that column, the run (and dev/Branch accept-schema) drops and reloads the table through the existing drop_tables_for_reload path, with no accepted-change record needed. Loosening never reloads. A table with no saved snapshot is never a tightening (nothing loaded yet); only a saved snapshot whose pii record is NULL, or a store with no pii_json column, counts as no treatment. Result: Unit tests (100% coverage, ruff clean) show that a run, or dev/Branch accept-schema, drops and reloads a table exactly once when a column already loaded as text gets pii: hash (or keep outside stage/prod). The new snapshot pii record is persisted on DuckDB and Postgres. Loosening and unchanged treatments make no reload call.

**Why** — Hash loads as text, so a type compare cannot see hash or keep-hashed added to a column already loaded as text (MySQL/Postgres TEXT, Mongo strings), and old Incremental rows stay raw. Recording the treatment in force at the last load and comparing it with the current one closes this privacy gap. The existing drop/retype Breaking Change path stays as it is.

**Where**
- src/adops/domain/pii.py (pure tightened_columns(recorded, current) rule over a NONE < HASH < DROP rank)
- src/adops/application/pii_cleanup.py (tables_to_reload_for_tightening: pick root tables whose own treatments tightened on a column with no Breaking Change; Child maps to root)
- src/adops/application/ports.py (SchemaSnapshotStore: save takes the own treatments; new load_treatments returns Mapping[str, PiiTreatment] | None)
- src/adops/infrastructure/adops_store.py (pii_json TEXT NULL on _adops_schema_snapshots through added_columns; JSON only here; read-only path guarded by table_columns)
- src/adops/infrastructure/environment_warehouse.py (_TryLockSnapshots pass-through)
- src/adops/application/run_pipeline.py (thin: merge tightened tables into _reload_for_pii; _save_shape passes treatments)
- src/adops/application/document_step.py (record own treatments per main/Child snapshot; shapes_after returns them)
- src/adops/application/accept_schema.py (FoundSchemaChanges carries the tightened tables; apply_schema_acceptance reloads them before saving the new treatments)
- tests/unit/domain/test_pii.py
- tests/unit/application/test_pii_cleanup.py
- tests/unit/application/test_run_pipeline.py
- tests/unit/application/test_document_step.py
- tests/unit/application/test_accept_schema.py
- tests/unit/application/fakes.py (FakeSnapshotStore keeps treatments)
- tests/unit/infrastructure/adops_store/test_adops_store_snapshots.py
- tests/unit/infrastructure/test_environment_warehouse.py
- tests/unit/interface/test_accept_schema_command.py (its own snapshot-store fakes gain load_treatments and the treatments keyword; Branch accept output case)
- tests/unit/infrastructure/test_dagster_orchestrator.py (its FakeSnapshotStore gains load_treatments and the treatments keyword)
- tests/unit/infrastructure/test_dlt_sync.py (real-Warehouse case: text column loaded raw, pii: hash added, next PlannedStep reloads, third run does not)
- tests/unit/infrastructure/test_dlt_sync_mongo_incremental.py (Mongo Incremental string field tightened to hash reloads and re-preflights from the start)

**Changes**
- Land the phase as two commits graded together: (a) the store record (ports.py save with a defaulted treatments keyword + load_treatments, adops_store.py pii_json via added_columns, _TryLockSnapshots, every fake SnapshotStore incl. tests/unit/infrastructure/test_dagster_orchestrator.py and tests/unit/interface/test_accept_schema_command.py, store tests on DuckDB/Postgres); (b) the pure rule, pii_cleanup, the run_pipeline/document_step/accept_schema wiring and their tests.
- Add a pure rule in domain/pii.py, for example tightened_columns(recorded: Mapping[str, PiiTreatment] | None, current: Mapping[str, PiiTreatment]) -> frozenset[str]. Rank no treatment < HASH < DROP. A missing record, or a column missing from it, counts as no treatment. Return only columns whose current rank is higher, so loosening (hash -> raw, drop -> hash) returns nothing.
- Add tables_to_reload_for_tightening in application/pii_cleanup.py. Per loaded table it compares the recorded own treatments with the current effective own treatments for the Environment kind. It picks the root table when a tightened column has no DROPPED/RETYPED Breaking Change, because those changes keep the existing accept-by-hand path. Mongo Child tables map to the root table, which is picked once. A table with no saved snapshot is never a tightening; pass a missing-snapshot flag into the rule so a first load or a fresh Branch makes no drop call and no reload note.
- Extend SchemaSnapshotStore in ports.py. save takes the table's own treatments as a plain Mapping (no json in application or domain), and a new load_treatments returns the recorded Mapping or None. In WarehouseSnapshotStore, add a nullable pii_json TEXT column through create_adops_tables added_columns, write it on save, and read it on load (NULL or an absent column gives None, including on the read-only path). Add the pass-through in _TryLockSnapshots and FakeSnapshotStore.
- Write the current own treatments on every save path: the SQL _save_shape, the Mongo main and Child saves (shapes_after) and apply_schema_acceptance (dev accept-schema and accept_branch_schema). Otherwise every run would see a tightening and reload.
- In PlannedStep.__call__, add the tightened tables to the set _reload_for_pii already drops and reloads, for both the SQL and Mongo branches. Reuse the existing re-preflight, Volume Anomaly skip and run note. Make no call and no change when nothing tightened. Keep run_pipeline.py changes to about 20 lines of wiring.
- In accept_schema, FoundSchemaChanges carries the tightened tables, and apply_schema_acceptance drops and reloads them before it saves the snapshot with the new treatments. A loosened column only updates the record, so a later tightening is detected again.
- Unit-test every branch: raw -> hash on a text column in stage, keep in dev, Branch and a custom Environment on a text column, hash -> drop and raw -> drop staying on the Breaking Change path, loosening (no reload, record updated), a NULL record and a missing pii_json column (the first run after an upgrade reloads only tables whose current treatment tightens), a Mongo string and a Child-table field, the accept-schema reload-before-save order, and a second run making no reload call, and a table with no saved snapshot making no drop call and no reload note. Run the store tests on DuckDB and on Postgres (ADOPS_TEST_POSTGRES_DSN).

**Verify** — A tightened treatment on an already-loaded text column reloads the table once, with no record or accept-schema (≥8), Drops and retypes stay on the accept-by-hand Breaking Change path (≥8), The per-table pii record is stored beside the snapshot on DuckDB and Postgres, and old tables upgrade safely (≥8), dev and Branch accept-schema reload tightened tables before saving the new record (≥8), The tightening rule is pure and JSON stays in the store adapter (≥9)

**Depends on** — Report pii changes as Breaking Changes, Drop and reload tables after accepted pii change

## Implementation plan

### Order of work
```
Phase 1 — Add pii column setting and Environment treatment rules
        ↓  (needs the treatment rules)
Phase 2 — Plan PII per run and resync keep tables
        ↓  (needs the PII plan and salt delivered to the Sync)
Phase 3 — Drop and hash Sync columns before load
        ↓  (needs the loaded-shape rule and the per-run plan)
Phase 4 — Report pii changes as Breaking Changes
        ↓  (needs the accepted pii-driven changes)
Phase 5 — Drop and reload tables after accepted pii change   [added in revision 1]
        ↓  (needs only the pii: setting)
Phase 6 — Warn about column names that look personal
        ↓  (needs the Breaking Change compare and the reload path)
Phase 7 — Reload tables when a column's pii treatment tightens   [added in revision 2]
        ↓  (proves phases 1–7 on real databases)
Phase 8 — Test pii on real databases and write docs
```

```mermaid
graph TD
  pii_setting_and_treatment_rules["Add pii column setting and Environment treatment rules (pii-setting-and-treatment-rules)"]
  pii_plan_and_salt_resolution["Plan PII per run and resync keep tables (pii-plan-and-salt-resolution)"]
  apply_pii_before_load["Drop and hash Sync columns before load (apply-pii-before-load)"]
  pii_change_as_breaking_change["Report pii changes as Breaking Changes (pii-change-as-breaking-change)"]
  clean_up_columns_after_pii_change["Drop and reload tables after accepted pii change (clean-up-columns-after-pii-change)"]
  likely_pii_name_warnings["Warn about column names that look personal (likely-pii-name-warnings)"]
  reload_tables_when_pii_tightens["Reload tables when a column's pii treatment tightens (reload-tables-when-pii-tightens)"]
  pii_connector_proof_and_adr["Test pii on real databases and write docs (pii-connector-proof-and-adr)"]
  pii_setting_and_treatment_rules --> pii_plan_and_salt_resolution
  pii_plan_and_salt_resolution --> apply_pii_before_load
  pii_setting_and_treatment_rules --> pii_change_as_breaking_change
  pii_plan_and_salt_resolution --> pii_change_as_breaking_change
  pii_setting_and_treatment_rules --> likely_pii_name_warnings
  apply_pii_before_load --> pii_connector_proof_and_adr
  pii_plan_and_salt_resolution --> pii_connector_proof_and_adr
  pii_change_as_breaking_change --> pii_connector_proof_and_adr
  likely_pii_name_warnings --> pii_connector_proof_and_adr
  apply_pii_before_load --> clean_up_columns_after_pii_change
  pii_change_as_breaking_change --> clean_up_columns_after_pii_change
  clean_up_columns_after_pii_change --> pii_connector_proof_and_adr
  pii_change_as_breaking_change --> reload_tables_when_pii_tightens
  clean_up_columns_after_pii_change --> reload_tables_when_pii_tightens
  reload_tables_when_pii_tightens --> pii_connector_proof_and_adr
```

### Phase 1 — Add pii column setting and Environment treatment rules

Technical ID: `pii-setting-and-treatment-rules` · Pipeline definition (PII Setting) · domain · medium

**Goal** — A Sync table in Pipeline YAML accepts an optional pii: map {column: drop | hash | keep}, adops.yaml accepts an optional top-level pii_salt_env Secret Reference, and pure domain rules decide each column's PII Treatment for a given Environment, the loaded shape of a table after its treatments, and the first Sync Step a Branch must re-sync. Result: src/adops/domain/pii.py with the PII treatment rules, loaded_shape and first_keep_sync_index, wired into SyncTable.pii validation and an unchanged settings_marker for projects without pii_salt_env, fully unit-tested

**Why** — Every later phase needs one agreed answer to 'what happens to this column in this Environment'. That answer has to be a pure rule (no dlt, no hashing library, no environment variables) so it can be unit-tested for every combination and reused by the Sync adapters, the Branch planner and the Breaking Change check. Keys (primary key, Incremental cursor, Mongo _id) must be refused here, because hashing or dropping them would break merge loads and Incremental reads. The two derived rules later phases need (loaded_shape for the Breaking Change check, first_keep_sync_index for the Branch planner) are pure functions over the same treatments, so they land here with the domain work and phases 1 and 3 stay in their own layer.

**Changes**
- Create domain/pii.py with PiiSetting = Literal['drop','hash','keep'], a PiiTreatment enum (DROP, HASH, RAW) and an EnvironmentKind derived from (environment name, is_branch): only a non-Branch 'stage' or 'prod' keeps raw; dev, every Branch Environment and any other custom name (e.g. 'qa') hash keep columns (the safe default).
- Add treatment(setting, kind) -> PiiTreatment: drop is DROP everywhere, hash is HASH everywhere, keep is RAW in stage/prod and HASH elsewhere; add table_treatments(table, kind) returning only the non-RAW columns, and has_keep_column(table).
- Add SyncTable.pii: dict[str, PiiSetting] | None = Field(default=None, exclude_if=_unset) in pipeline.py so Pipelines without pii: keep their Step Fingerprint and setting or changing pii: changes it.
- Add a _pii_on_keys Problem helper (in domain/pii.py, called from SyncTable/SyncStep validation) that refuses pii: on primary_key and Incremental cursor columns with an exact pinned message.
- Extend SyncStep.source_type_problems so a Mongo Source refuses pii: on _id and on a column that is a type-pin or rename target, and accepts Child-table column keys written as orders__items.x.
- Add ProjectSettings.pii_salt_env: SecretReference | None at the top level of adops.yaml. In deploy_rerun.settings_marker add 'pii_salt_env' to the hashed payload only when it is set (do not add it to the shared include set, which would dump null for every existing project), so an adops.yaml without it keeps its old marker byte-for-byte, and adding or renaming the salt reference reruns a deploy.
- Add loaded_shape(shape, treatments) in domain/pii.py: returns the TableShape with DROP columns removed and HASH columns typed 'text' (the existing type spelling), for main and Child tables; used by the Breaking Change check in phase 3.
- Add first_keep_sync_index(steps) in domain/pii.py: the index of the first SyncStep with any table whose pii: has keep, or None; used by the Branch planner in phase 1.
- Add unit tests: all 3 settings x 4 Environment kinds (stage, prod, dev, Branch) plus a custom name; each refused key with its pinned message; fingerprint unchanged without pii: and changed with it; settings_marker equal to a pinned pre-change literal without pii_salt_env and changed when it is set or renamed; loaded_shape drop/hash/empty cases; first_keep_sync_index keep/none cases.

**Files / areas**
- src/adops/domain/pii.py (new)
- src/adops/domain/pipeline.py
- src/adops/domain/environment.py
- src/adops/domain/deploy_rerun.py
- tests/unit/domain/test_pii.py (new)
- tests/unit/domain/test_pipeline.py
- tests/unit/domain/test_branch_environment.py
- tests/unit/domain/test_deploy_rerun.py

**How to verify**
- Every pii setting gets the right treatment in every Environment kind: tests/unit/domain/test_pii.py has a parametrized test over all 3 settings (drop, hash, keep) x stage, prod, dev and a Branch Environment (12 cases), each asserting the exact PiiTreatment
- Pipelines and adops.yaml files without pii keep their fingerprints: SyncTable.pii is declared with exclude_if=_unset like columns/rename/max_depth, and a test asserts that model_dump() of a table without pii: has no 'pii' key
- pii is refused on keys and conflicting Mongo columns with pinned messages: tests/unit/domain/test_pii.py or test_pipeline.py has one test per refusal (primary_key, SQL Incremental cursor, Mongo Incremental cursor, Mongo _id, Mongo type-pin column, Mongo rename target). Each asserts the full message text and the location ('tables', i, 'pii', '<column>')
- loaded_shape and first_keep_sync_index are pinned pure rules: tests/unit/domain/test_pii.py asserts loaded_shape removes a DROP column, retypes a HASH int column to exactly 'text' (so TableShape normalization leaves it unchanged), and returns an equal shape for empty treatments
- The PII rules are pure domain code: grep -nE '^(import|from) (dlt|hashlib|hmac|os)' src/adops/domain/pii.py returns nothing, and pii.py imports only the standard library and adops.domain modules

**Done when** — src/adops/domain/pii.py with the PII treatment rules, loaded_shape and first_keep_sync_index, wired into SyncTable.pii validation and an unchanged settings_marker for projects without pii_salt_env, fully unit-tested, and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**
- g1: every new branch in pii.py, pipeline.py, environment.py and deploy_rerun.py gets a unit test in tests/unit/domain, keeping 100% line+branch coverage
- g2: ruff check clean, lines <= 100
- g6: e2e matrix runs on the PR; no e2e behaviour change expected
- g9: domain/pii.py imports no dlt, hashlib or os; no pragma: no cover

<details><summary>Reference — full rubric</summary>

- **treatment-matrix-by-environment-kind** (min 8): treatment(setting, kind) must give DROP for drop and HASH for hash in every Environment. For keep it must give RAW only in a non-Branch stage or prod, and HASH everywhere else (dev, every Branch Environment, any custom name). The Branch flag wins over the name. 10 = the full matrix and the edge names below are each pinned by a test; 8 = the 3x4 matrix is pinned but one edge name is missing; below 7 = a cell is wrong or untested.
  - pass: tests/unit/domain/test_pii.py has a parametrized test over all 3 settings (drop, hash, keep) x stage, prod, dev and a Branch Environment (12 cases), each asserting the exact PiiTreatment
  - pass: A test shows keep is HASH for a Branch whose settings come from stage (is_branch=True with the name 'stage' or a br_ name), so a Branch can never be classed as stage
  - pass: A test shows keep is HASH for a custom Environment name such as 'qa', and for names that only look like stage or prod (e.g. 'production', 'Stage', 'prod2')
  - pass: table_treatments(table, kind) returns only the DROP and HASH columns (no RAW entries), and has_keep_column(table) is False for a table with no pii: or with only drop/hash entries
  - pass: The Environment names that keep raw values come from the stage/prod pair the repo already uses for Fingerprint Environments (FINGERPRINT_ENVIRONMENTS in src/adops/domain/branch_environment.py), not from a second hand-typed list that can drift
  - fail: EnvironmentKind is derived from the name alone, so a Branch run that passes stage's settings name gets RAW for keep columns
  - fail: Names are compared case-insensitively or by prefix, so 'production' or 'prod_copy' keeps raw values
  - fail: table_treatments includes RAW entries, so a later phase hashes or drops nothing but still asks for the salt
- **fingerprint-and-settings-marker-stability** (min 8): Adding the pii field and pii_salt_env must not change the Step Fingerprint of any Pipeline without pii:, or the settings_marker of any adops.yaml without pii_salt_env. Setting or changing either must change it. Otherwise every existing deploy reruns after the upgrade. 10 = both stability and change are pinned against a literal pre-change value; 8 = pinned only by comparing two runs of the new code; below 7 = an existing project's marker changes.
  - pass: SyncTable.pii is declared with exclude_if=_unset like columns/rename/max_depth, and a test asserts that model_dump() of a table without pii: has no 'pii' key
  - pass: A test asserts that the Step Fingerprint of a Step without pii: equals a hard-coded hex value computed before the change (or equals the fingerprint of the same YAML parsed by the pre-change model). It also asserts that adding pii: {email: hash} changes it, and that changing hash to drop changes it again
  - pass: A test asserts that settings_marker for an adops.yaml without pii_salt_env equals the value from before this phase. deploy_rerun.settings_marker must not simply add 'pii_salt_env' to the include set, because pydantic would dump it as null and change every existing project's marker
  - pass: A test asserts that settings_marker changes when pii_salt_env is added and when its variable name is renamed, and does not change when only the variable's value changes
  - fail: 'pii_salt_env' is added to include={"timezone", "alert_webhook_env"} as-is. Every existing adops.yaml now dumps "pii_salt_env": null, its marker changes, and every stage/prod deploy reruns every Step after the upgrade
  - fail: pii is declared with Field(default=None) but without exclude_if, so every SyncTable dump gains "pii": null and every Step Fingerprint changes
  - fail: The stability test only compares two dumps made by the new code, so it passes even though both changed
- **key-and-conflict-refusals** (min 8): Validation must refuse pii: on the primary key (merge key), the Incremental cursor and Mongo _id, and on a Mongo column that is a type-pin or rename target. Each refusal needs an exact pinned message at a path naming the column. Child-table keys like orders__items.x must be accepted on Mongo. 10 = every refusal, plus an unknown setting value, is pinned and the problem path is asserted; 8 = all refusals pinned but paths not asserted; below 7 = one key slips through.
  - pass: tests/unit/domain/test_pii.py or test_pipeline.py has one test per refusal (primary_key, SQL Incremental cursor, Mongo Incremental cursor, Mongo _id, Mongo type-pin column, Mongo rename target). Each asserts the full message text and the location ('tables', i, 'pii', '<column>')
  - pass: pii: {email: mask} (a value outside drop|hash|keep) is refused by validation
  - pass: A Mongo SyncStep with pii: {'orders__items.x': hash} passes validation through load_pipeline and the loader's source_type_problems check
  - pass: keep on the primary key is refused too (a keep column is hashed in dev and Branch, which would break merge there)
  - pass: The refusals are reachable through adops validate: running validate_project on a project with pii on the primary key reports the pinned message as a problem
  - fail: Only hash and drop are refused on keys. keep on the primary key passes, and dev merges on hashed ids
  - fail: The cursor check only looks at SQL tables, so a Mongo Incremental table can hash its cursor field
  - fail: The rename-target check compares against the source field name rather than the renamed column, so pii on the renamed column passes
- **derived-rules-for-later-phases** (min 8): loaded_shape(shape, treatments) must remove DROP columns and type HASH columns 'text', leave a shape unchanged for empty treatments, and work for Child-table treatment keys. first_keep_sync_index(steps) must return the index of the first SyncStep with a keep column and None when no table has keep (drop/hash only counts as no keep). 10 = every case below pinned; 8 = main cases pinned but the Child-table or None case missing; below 7 = either rule is untested or counts hash-only tables as keep.
  - pass: tests/unit/domain/test_pii.py asserts loaded_shape removes a DROP column, retypes a HASH int column to exactly 'text' (so TableShape normalization leaves it unchanged), and returns an equal shape for empty treatments
  - pass: A test applies treatments keyed orders__items.x to the Child table's shape and asserts column x is retyped or removed
  - pass: first_keep_sync_index returns None for a Pipeline with only drop/hash columns and for one with no pii:, and returns the right index when Transform Steps precede the keep Sync Step
  - fail: first_keep_sync_index counts hash-only tables too, so every Branch with any pii: re-syncs everything
  - fail: loaded_shape types hashed columns 'varchar', so the snapshot comparison reports a retype on every run
- **domain-layer-purity** (min 8): domain/pii.py and the edits to pipeline.py, environment.py and deploy_rerun.py must stay pure domain code: pii.py has no dlt, hashlib, hmac or os imports and reads no environment variables. pii_salt_env uses the existing SecretReference type, so a literal secret value cannot be written in adops.yaml. 10 = purity holds and a test proves a literal salt is refused; 8 = purity holds but there is no literal-value test; below 7 = pii.py imports from an outer layer.
  - pass: grep -nE '^(import|from) (dlt|hashlib|hmac|os)' src/adops/domain/pii.py returns nothing, and pii.py imports only the standard library and adops.domain modules
  - pass: grep -n 'pragma: no cover' src/adops/domain/pii.py returns nothing
  - pass: ProjectSettings.pii_salt_env is typed SecretReference | None, and a test shows that adops.yaml with pii_salt_env: 'not a var name!' is refused by load_project_settings the same way alert_webhook_env is
  - fail: pii.py imports os to read the salt variable while deciding the treatment
  - fail: pii_salt_env is typed str, so a user can paste the salt itself into adops.yaml and commit it

Healer hint: The likeliest failure is the settings_marker change: adding 'pii_salt_env' to the include set dumps null for every existing project, so leave it out when unset (or add it only when set) and pin the old marker value in a test.
</details>

### Phase 2 — Plan PII per run and resync keep tables

Technical ID: `pii-plan-and-salt-resolution` · Pipeline run (PII Plan and Branch Re-sync) · cross-cutting · medium

**Goal** — Before a run builds its Sync, run_lifecycle builds a per-table PII Plan (which columns to drop and which to hash in this Environment) and resolves the PII Salt Secret only when some running table needs hashing, stopping with a clear message before opened.sync(...) if the salt is missing, and hands the plan to the Environment Warehouse port's sync(...). The salt is redacted and shown only as set/unset. A Branch run also always re-syncs every Sync Step with a keep column (and every later Step) instead of deferring to stage's unhashed raw tables. Result: application/pii_plan.py producing a PiiPlan with the resolved salt, built in run_lifecycle before every opened.sync(...) and passed through the EnvironmentWarehouse port, the salt redacted, and plan_branch_run never deferring a Sync Step with a keep column, unit-tested

**Why** — The Sync adapters must not decide policy themselves; the application layer knows the Environment and whether this is a Branch run, so it computes the plan once. run_lifecycle builds the Sync with opened.sync(pipeline) (run_on_branch) and opened.sync(pipeline, rewind) (run_in_environment) before run_pipeline runs, so the plan must be built there and passed through the EnvironmentWarehouse port; CLI run, run --all and Server runs (run_and_record) and backfill (rewind) all go through those two calls. A missing salt must fail closed: never fall back to raw or unsalted values. A Branch normally skips unchanged Steps and lets its dbt models read stage's raw tables, but in stage keep columns are raw, which would expose PII in the Branch; Branch runs rerun a whole prefix of Steps from one starting index, so the safe rule is to start no later than the first Sync Step that has a keep column. This phase is cross-cutting on purpose: the salt must be redacted (interface/project_secrets.py) and shown only as set/unset in the MCP project view (interface/mcp_server.py) in the same change that starts resolving it, and the infrastructure RunHandle.sync must accept the new port keyword so the run path keeps working; both are thin edits, and forwarding the plan into DltSync is phase 2.

**Changes**
- Create application/pii_plan.py with a frozen PiiPlan value: per table a mapping column -> DROP|HASH, plus the resolved salt (field(repr=False), or None when nothing hashes); build_pii_plan(...) builds it from the Pipeline's Sync tables with domain table_treatments and the EnvironmentKind (environment name + Branch flag).
- In build_pii_plan resolve pii_salt_env with resolve_secret_references only when the plan has any HASH column; an unset or empty variable raises a pinned error in the existing MissingSecretError style, and pii: set with no pii_salt_env in adops.yaml raises a pinned message telling the user to add it.
- Add an optional keyword pii: PiiPlan | None = None to RunWarehouse.sync in application/environment_warehouse.py (ReadWarehouse.sync is unchanged: reading Source facts needs no plan). Infrastructure RunHandle.sync accepts the keyword so the call works; phase 2 forwards it into DltSync.
- In run_lifecycle.run_in_environment and run_on_branch, build the PiiPlan inside run(opened) before opened.sync(...) and pass it as pii=; the plan travels in process only, never in Dagster run_config.
- Update the fake EnvironmentWarehouse in tests/unit/application/fakes.py to accept pii and record it (a separate list, so existing sync_calls tuples and their asserts stay unchanged), and the fake in tests/unit/interface/test_run_command.py to accept it.
- Add settings.pii_salt_env to project_secret_values so its value is redacted, and add a pii_salt status (secret_reference_status) to the MCP project view next to alert_webhook.
- In plan_branch_run set first = min(first_changed, first_keep_sync_index) (the phase 0 domain rule) when both exist, computed before _ensure_sources_parameterized, so the whole Sync Step and every later Step rerun; non-keep tables in earlier Steps keep today's deferral.
- Unit-test: no pii -> empty plan and no salt lookup; hash or keep-in-dev -> salt resolved; missing salt -> pinned error and no opened.sync call; keep in stage -> no salt needed; the plan reaches the port on the run, backfill (rewind) and Branch paths; redaction list and MCP view include the salt; Branch keep ordering cases.

**Files / areas**
- src/adops/application/pii_plan.py (new)
- src/adops/application/run_lifecycle.py (build the PiiPlan before both opened.sync calls)
- src/adops/application/environment_warehouse.py (optional pii keyword on the port's sync)
- src/adops/application/run_pipeline.py (plan_branch_run start index)
- src/adops/infrastructure/environment_warehouse.py (RunHandle.sync accepts the pii keyword; forwarding is phase 2)
- src/adops/interface/project_secrets.py
- src/adops/interface/mcp_server.py
- tests/unit/application/test_pii_plan.py (new)
- tests/unit/application/test_run_lifecycle_environment.py
- tests/unit/application/test_run_lifecycle_branch.py
- tests/unit/application/test_run_pipeline.py
- tests/unit/application/fakes.py (fake EnvironmentWarehouse accepts and records pii)
- tests/unit/interface/test_run_command.py (its fake EnvironmentWarehouse accepts pii)
- tests/unit/interface/test_mcp_server.py
- tests/unit/interface/test_project_secrets.py

**How to verify**
- A missing salt stops the run before any Sync work: A unit test with pii: {email: hash} and the salt variable unset asserts that the error is a MissingSecretError (or subclass) whose text starts 'these environment variables are not set or are empty: ' and names the variable, and that the fake EnvironmentWarehouse recorded no sync call and the recording Sync fake saw no preflight or sync call
- A Branch run never defers a keep table to stage's raw schema: Unit tests: no keep -> BranchRun.first_changed equals today's first_changed_step value; keep in Step 0 with a change in Step 2 -> first_changed == 0; change in Step 0 with keep in Step 2 -> first_changed == 0
- The PII Plan is built before the Sync and reaches the port on every run path: grep -n 'opened.sync(' src/adops/application/run_lifecycle.py shows every call passing pii=
- The salt travels by closure only and never shows up in output: A test asserts that the salt value does not appear in repr(pii_plan) or str(pii_plan) (the salt field uses field(repr=False), or the plan holds it in a non-printing wrapper)
- The PII Plan is application code with no framework or hashing: grep -nE '^(import|from) (dlt|dagster|sqlalchemy|hashlib|hmac)' src/adops/application/pii_plan.py returns nothing

**Done when** — application/pii_plan.py producing a PiiPlan with the resolved salt, built in run_lifecycle before every opened.sync(...) and passed through the EnvironmentWarehouse port, the salt redacted, and plan_branch_run never deferring a Sync Step with a keep column, unit-tested, and every check under *How to verify* passes its bar.

**Depends on** — Add pii column setting and Environment treatment rules

**Guards**
- g1: new module, the run_lifecycle/port/run_pipeline edits and the thin interface edits get unit tests to keep 100% coverage
- g2: ruff clean
- g6: e2e matrix runs on the PR; no e2e behaviour change expected
- g7: the infrastructure edit is a signature-only RunHandle.sync keyword; the connector suite must stay green
- g9: application/pii_plan.py imports no framework and no hashlib; no pragma: no cover

<details><summary>Reference — full rubric</summary>

- **salt-fails-closed-before-any-row** (min 8): When any running table has a HASH column in this Environment (hash anywhere, or keep outside stage/prod), an unset or empty pii_salt_env variable must stop the run in run_lifecycle before opened.sync(...) is called, so no Sync is built and no row is written. The error uses the existing missing-Secret error shape. When nothing hashes, the salt must not be looked up at all. 10 = all four cases pinned, with recording fakes that prove zero sync calls; 8 = cases pinned but zero calls not asserted; below 7 = the run starts and fails mid-load, or a missing salt falls back to unsalted or raw values.
  - pass: A unit test with pii: {email: hash} and the salt variable unset asserts that the error is a MissingSecretError (or subclass) whose text starts 'these environment variables are not set or are empty: ' and names the variable, and that the fake EnvironmentWarehouse recorded no sync call and the recording Sync fake saw no preflight or sync call
  - pass: The same test with the variable set to an empty string also stops
  - pass: keep in a dev run with no salt stops; keep in a stage run with no salt runs normally; a Pipeline without pii: runs with no salt variable and no pii_salt_env in adops.yaml
  - pass: pii: set but pii_salt_env missing from adops.yaml gives a pinned message telling the user to add pii_salt_env (not a KeyError or AttributeError)
  - pass: The error is one of run_command.RUN_ERRORS, so adops run prints it without a traceback
  - fail: The salt is only checked when the Sync reaches the first HASH table, after earlier tables have already loaded
  - fail: A run with pii: but no pii_salt_env setting crashes with AttributeError: 'NoneType' object has no attribute 'name'
  - fail: A missing salt falls back to an empty-string key, so hashes are computed but are trivially reversible by dictionary attack
- **branch-resyncs-keep-tables** (min 8): plan_branch_run must start at the earlier of the first changed Step and the first Sync Step with a keep column, so that Step and every later Step rerun into the Branch's own raw schemas. With no keep column, today's deferral is unchanged. 10 = all ordering cases pinned and the Branch Sources-parameterized check runs from the new start; 8 = ordering pinned but the parameterized check not tested from the new start; below 7 = a keep table can still be deferred.
  - pass: Unit tests: no keep -> BranchRun.first_changed equals today's first_changed_step value; keep in Step 0 with a change in Step 2 -> first_changed == 0; change in Step 0 with keep in Step 2 -> first_changed == 0
  - pass: _ensure_sources_parameterized runs over pipeline.steps[first:] with the new first, so a Transform after a keep Sync that does not use the raw-schema var raises BranchSourcesNotParameterizedError
  - pass: A test shows that the Transform read layout built from the returned first_changed (the value run_lifecycle passes to opened.transform) points dbt at the br_<branch>__raw_<source> schema for the keep table's Source
  - pass: plan_branch_run calls the phase 0 domain first_keep_sync_index rather than its own keep scan
  - fail: first is set to min(first_changed, keep_index), but _ensure_sources_parameterized was already called with the old first, so an unparameterized dbt model silently reads stage raw
  - fail: first_keep_sync_index counts hash-only tables too, so every Branch with any pii: re-syncs everything
  - fail: The keep rule is added in the Branch dispatcher but not in plan_branch_run, so run_lifecycle still passes the old first_changed to transform()
- **plan-built-before-sync-on-every-path** (min 8): run_lifecycle must build the PiiPlan before each opened.sync(...) call and pass it as pii=, so CLI run, run --all and Server runs (run_and_record -> run_in_environment), backfill (rewind) and Branch runs all hand the plan to the EnvironmentWarehouse port. In run_on_branch the plan must treat keep as HASH. 10 = run, backfill, Branch and run_and_record each proven with the fakes; 8 = run, backfill and Branch proven, run_and_record only by code path; below 7 = one opened.sync call gets no plan.
  - pass: grep -n 'opened.sync(' src/adops/application/run_lifecycle.py shows every call passing pii=
  - pass: tests/unit/application/test_run_lifecycle_environment.py: a dev run with pii: {email: hash} records a plan at the fake port whose treatments for the table are {email: HASH}; a rewind (backfill) run records the same plan
  - pass: tests/unit/application/test_run_lifecycle_branch.py: a Branch run with pii: {email: keep} records keep as HASH, even though the settings Environment is stage
  - pass: A run_and_record test (the Server and run --all path) records the plan at the fake port
  - pass: No PiiPlan is built in run_pipeline._build_plan or carried on PlannedStep
  - fail: run_pipeline builds the PiiPlan inside _build_plan, but run_lifecycle already built the Sync without it, so nothing is hashed, and all unit tests pass because they use fakes
  - fail: The plan is passed only in run_in_environment, so Branch runs load keep columns raw into br_<branch>__raw_<source>
  - fail: run_on_branch classifies the Environment from the settings name 'stage', so keep stays raw in the Branch
- **salt-stays-secret-in-transit** (min 8): The resolved salt must reach the Sync only through the in-process PiiPlan passed to the EnvironmentWarehouse port: never through Dagster run_config, logs, repr, or the value in the MCP project view. It must be redacted like other Secrets, and the MCP project view must show only whether it is set. 10 = repr, run_config and redaction each proven by a test; 8 = redaction and view proven but repr not; below 7 = the salt value can appear in any printed text.
  - pass: A test asserts that the salt value does not appear in repr(pii_plan) or str(pii_plan) (the salt field uses field(repr=False), or the plan holds it in a non-printing wrapper)
  - pass: grep -rn 'run_config' src/adops shows no pii or salt key added
  - pass: project_secret_values returns the salt value when pii_salt_env is set, so error text containing it is redacted; a test pins this
  - pass: The MCP project view has a pii_salt entry built with secret_reference_status, next to alert_webhook, showing set / not set and never the value; tests/unit/interface/test_mcp_server.py pins both states
  - pass: The port's new pii keyword defaults to None, so existing opened.sync(pipeline) calls, ReadWarehouse.sync and the fakes in tests/unit/application/fakes.py and tests/unit/interface/test_run_command.py keep working, and existing sync_calls asserts pass unchanged
  - fail: PiiPlan is a frozen dataclass with a plain salt: str field, so a StepError traceback or a debug print of the plan shows the salt
  - fail: The salt is redacted in CLI output, but the MCP project view reports pii_salt with its value
  - fail: The port's sync gains a required pii argument, so ReadWarehouse callers and existing fakes stop building
- **application-layer-purity** (min 8): application/pii_plan.py must import no framework (dlt, dagster, sqlalchemy) and no hashlib/hmac, and must take treatments from the domain rules instead of deciding them again. 10 = imports clean and no treatment logic duplicated; 8 = imports clean with one small duplicated check; below 7 = a framework or hash import.
  - pass: grep -nE '^(import|from) (dlt|dagster|sqlalchemy|hashlib|hmac)' src/adops/application/pii_plan.py returns nothing
  - pass: pii_plan.py calls the domain table_treatments and EnvironmentKind and has no 'stage'/'prod' string literals of its own
  - pass: grep -n 'pragma: no cover' src/adops/application/pii_plan.py returns nothing
  - fail: pii_plan.py has its own if environment in ('stage', 'prod') check that ignores the Branch flag
  - fail: pii_plan.py pre-computes a hash function with hmac, so the application layer now depends on hashing

Healer hint: If the Branch tests fail, check that plan_branch_run computes the new first before calling _ensure_sources_parameterized and returns it as BranchRun.first_changed, because run_lifecycle feeds that same value to transform() and reverse_sync(). If the plan does not reach the port, build it in run_lifecycle's run(opened) closure before opened.sync, not in run_pipeline.
</details>

### Phase 3 — Drop and hash Sync columns before load

Technical ID: `apply-pii-before-load` · Sync (load adapters) · infrastructure · medium

**Goal** — SQL Sources (mysql, mssql, postgres via dlt sql_table) and Mongo Sources (including Child tables) drop or HMAC-SHA256-hash columns according to the PiiPlan before rows reach the Warehouse, hashed columns land as text, and a pending dlt load package extracted under a different PII Plan is dropped instead of replayed. Result: infrastructure/pii_rows.py applied in both the SQL and Mongo Sync paths, so no raw value of a drop/hash column reaches the Warehouse, unit-tested

**Why** — This is where raw values would actually leak: every Sync path (full refresh, Incremental merge, backfill rewind, Mongo nested Child tables) must go through one transform. dlt (the load library) can resume an earlier half-finished load from saved 'load packages'; a package extracted before pii: was set could hold raw values, so it must never be replayed.

**Changes**
- Create infrastructure/pii_rows.py: hash_value(salt, value) = HMAC-SHA256 lowercase hex of the value's text form, NULL stays NULL; apply_row(row, columns) drops DROP columns and hashes HASH columns; text_hints(columns) gives dlt column hints typing HASH columns as text.
- Give DltSync an optional pii plan constructor argument (default None: behaviour unchanged), and in dlt_sync._resource add .add_map(apply_row) and the text column hints for the table, so full refresh, Incremental merge and backfill (all via _load_table) share it.
- In mongo_feed apply the same transform inside _row where place.table and the column name are known (Child-table columns keyed as orders__items.x), and make _hints report text for HASH columns so no __v_text variant column is created.
- Save a PII Plan marker (hash of the table's treatments, never the salt) with each extracted load; in _finish_pending_load drop, not replay, a pending package whose marker differs from the current plan.
- In infrastructure/environment_warehouse, make RunHandle.sync forward the pii keyword (added to the port in phase 1) to _StepPieces.sync, which passes it into the DltSync constructor for normal and rewind calls; the ports.Sync signature and its test fakes stay unchanged.
- Unit-test every new branch: drop, hash, NULL, non-text values, Child-table column, hints, marker match/mismatch/missing on a pending package, and plan forwarding in _StepPieces.sync.

**Files / areas**
- src/adops/infrastructure/pii_rows.py (new)
- src/adops/infrastructure/dlt_sync.py (thin edit in _resource and _finish_pending_load; DltSync takes the plan in its constructor)
- src/adops/infrastructure/mongo_feed.py (thin edit in _row and _hints)
- src/adops/infrastructure/environment_warehouse.py (RunHandle and _StepPieces.sync forward the plan to DltSync)
- tests/unit/infrastructure/test_pii_rows.py (new)
- tests/unit/infrastructure/test_dlt_sync.py
- tests/unit/infrastructure/test_mongo_feed.py
- tests/unit/infrastructure/test_environment_warehouse.py (plan forwarded on normal and rewind calls)

**How to verify**
- Dropped and hashed values never land raw, on every load path: A unit test loads a SQL table with pii: {email: drop} into DuckDB and asserts that 'email' is not in information_schema.columns for raw_<source>.<table>, not just that its values are NULL
- Hashed columns are text and do not spawn variant columns: A DuckDB unit test hashes an INTEGER Source column and asserts that the Warehouse column's data type is text (VARCHAR in DuckDB)
- A pending load from a different PII Plan is dropped, not replayed: A unit test leaves a pending package under an empty plan, adds pii: {email: hash}, runs again, and asserts that the raw values never reach the Warehouse and that a note says the unfinished load was dropped
- The adapter forwards the PII Plan into DltSync, with hashing kept in one module: grep -rnE '^(import|from) (hashlib|hmac)' src/adops/infrastructure lists pii_rows.py and no other new file

**Done when** — infrastructure/pii_rows.py applied in both the SQL and Mongo Sync paths, so no raw value of a drop/hash column reaches the Warehouse, unit-tested, and every check under *How to verify* passes its bar.

**Depends on** — Plan PII per run and resync keep tables

**Guards**
- g1: unit tests for pii_rows.py and every new branch in dlt_sync.py and mongo_feed.py keep 100% coverage
- g2: ruff clean
- g6: e2e matrix runs on the PR; no e2e behaviour change expected
- g7: infrastructure changes run under the connector suite; existing connector cases must stay green
- g9: hashlib/hmac live only in infrastructure/pii_rows.py

**Rollback** — Revert the add_map/hints edits; tables loaded with hashed text columns would then need a dev accept-schema or an accepted-change record to return to raw types.

<details><summary>Reference — full rubric</summary>

- **no-raw-value-in-warehouse** (min 8): For SQL full refresh, SQL Incremental merge, backfill, Mongo main tables and Mongo Child tables: a DROP column must not exist in the loaded Warehouse table, and a HASH column must hold only the HMAC-SHA256 hex of the value, with NULL staying NULL. 10 = every path proven on a real DuckDB load in unit tests; 8 = SQL paths and Mongo main tables proven, Child tables proven only at row level; below 7 = any path loads a raw value or creates the dropped column.
  - pass: A unit test loads a SQL table with pii: {email: drop} into DuckDB and asserts that 'email' is not in information_schema.columns for raw_<source>.<table>, not just that its values are NULL
  - pass: A unit test loads pii: {email: hash} and asserts that every non-NULL value matches ^[0-9a-f]{64}$ and equals hmac.new(salt, value_text, hashlib.sha256).hexdigest() computed in the test, and that a NULL source value is NULL in the Warehouse
  - pass: The same hash assertions pass for an Incremental merge run that loads a second batch, and for a backfill (CursorRewind) run
  - pass: A Mongo unit test hashes a top-level field and a Child-table column keyed orders__items.x, drops another field, and asserts the loaded main and Child tables
  - pass: A hash of the same value with the same salt is equal across two DltSync instances built for different Environments (dev and a Branch), so joins still match
  - fail: add_map removes the column from each row, but sql_table's reflected column hints still declare it, so dlt creates the column and it shows up all NULL
  - fail: The Mongo transform runs in _document_row for the main table only, so a Child-table column orders__items.x is loaded raw
  - fail: A Mongo field marked hash holds a nested object, so _row recurses into address__street columns before the hash is applied and the parts load raw
  - fail: Integers are hashed from str(value) in SQL but from the BSON repr in Mongo, so the same id hashes differently per Source
- **hashed-columns-load-as-text** (min 8): A hashed column must load as text from the first run, including a column whose Source type is int or date. On Mongo, a column that was loaded as bigint before pii: hash must not get a <column>__v_text variant column. 10 = SQL and Mongo type cases and the variant case all proven; 8 = SQL and Mongo text proven, variant case missing; below 7 = a hashed int column loads into a bigint column or fails.
  - pass: A DuckDB unit test hashes an INTEGER Source column and asserts that the Warehouse column's data type is text (VARCHAR in DuckDB)
  - pass: A Mongo test loads a collection once with an int field, reloads it with pii: {field: hash}, and asserts that no column named field__v_text exists. mongo_feed's variant rule compares loaded types with the measured type, so the measured type of a HASH column must be text
  - pass: A hashed Mongo field whose values mix int and string loads without a mixed-type problem being raised
  - fail: Text hints are added in _hints, but resource() still computes variants from the original column_types, so price__v_text appears next to price
  - fail: The text hint is only added for the full-refresh resource, so the Incremental merge path loads the hash into a bigint column and fails
- **pending-package-plan-marker** (min 8): A load package left by a killed run must carry a PII Plan marker. _finish_pending_load must drop (abort) a package whose marker differs from the current plan and replay one whose marker matches. The marker must never contain or reveal the salt. 10 = match, mismatch, missing-marker and salt-not-in-marker each pinned; 8 = match and mismatch pinned; below 7 = a package extracted with raw values can be replayed after pii: was added.
  - pass: A unit test leaves a pending package under an empty plan, adds pii: {email: hash}, runs again, and asserts that the raw values never reach the Warehouse and that a note says the unfinished load was dropped
  - pass: A pending package with a matching marker is replayed exactly as today (the existing should_replay path)
  - pass: A pending package with no marker (left by the previous adops version) is treated as made under an empty plan: replayed when the current plan is empty, dropped otherwise
  - pass: A test asserts that the salt value does not appear in the marker string or anywhere under the pipeline's state folder (grep -r <salt> .adops/state returns nothing)
  - fail: The marker is the hash of the salt plus the treatments, so rotating the salt silently drops every pending load and the marker leaks a salt fingerprint
  - fail: A package without a marker is always replayed, so a run killed just before the upgrade loads raw email after pii: was added
- **plan-reaches-dltsync** (min 8): RunHandle.sync and _StepPieces.sync must pass the pii keyword they receive from the port (phase 1) into DltSync's constructor, for normal and rewind calls. The ports.Sync method signature must stay unchanged, and hashlib/hmac must live only in infrastructure/pii_rows.py. DltSync built without a plan must behave exactly as before. 10 = forwarding proven for normal and rewind calls and the no-plan case unchanged; 8 = forwarding proven for one call kind; below 7 = one call path builds DltSync without the plan.
  - pass: grep -rnE '^(import|from) (hashlib|hmac)' src/adops/infrastructure lists pii_rows.py and no other new file
  - pass: A test in tests/unit/infrastructure/test_environment_warehouse.py asserts that _StepPieces.sync builds DltSync with the plan for both a normal call and a rewind call
  - pass: DltSync built without a plan behaves exactly as before: existing tests asserting result.notes == () still pass unchanged
  - pass: The ports.Sync method signature is unchanged (git diff shows no edit to its sync/preflight signatures)
  - fail: RunHandle.sync still ignores the pii keyword it accepted in phase 1, so nothing is hashed in real runs while every unit test passes on fakes
  - fail: Only the normal call forwards the plan, so backfill (rewind) loads raw values
  - fail: The hash helper is copied into mongo_feed.py, so SQL and Mongo can drift

Healer hint: If drop tests fail with an all-NULL column, stop dlt from creating it from reflected hints (use sql_table's excluded columns or remove the hint) instead of only removing the key in add_map. If nothing is hashed in real runs, check that RunHandle.sync and _StepPieces.sync forward the pii keyword into DltSync for both normal and rewind calls.
</details>

### Phase 4 — Report pii changes as Breaking Changes

Technical ID: `pii-change-as-breaking-change` · Schema change review (Breaking Change) · application · medium

**Goal** — Adding or changing pii: so a column is dropped or retyped to text is detected as an ordinary dropped/retyped Breaking Change on the table's loaded shape, for SQL and Mongo, and handled by the existing accepted-change record (stage/prod/Branch) and accept-schema (dev and Branch) flow. Result: pii-driven drops and retypes reported as Breaking Changes on the loaded shape for SQL and Mongo, unit-tested

**Why** — Today Breaking Changes compare the Source's shape with the last saved snapshot, and a pii change leaves the Source unchanged, so dropping or hashing a column would silently break downstream models. Deriving the 'loaded shape' (the Source shape after drop/hash) makes it go through the same review flow as any other schema change. Because keep is raw in stage and hashed in dev/Branch, the change shows up only in Environments where the loaded shape really changes; snapshots are already stored per Environment.

**Changes**
- Apply the phase 0 domain loaded_shape (with table_treatments for the run's Environment kind) to the SQL TableShape before both find_breaking_changes and the snapshot save in run_pipeline.
- Apply the same treatment inside DocumentTable/DocumentTables verdict, shapes_after and shape_after in application/document_step.py for Mongo tables and Child tables.
- Make application/accept_schema.find_schema_changes and _document_table_changes build the loaded shape for the Environment they report under (the br_ Environment in a Branch), instead of the raw TableShape(facts.column_types).
- Unit-test: adding drop -> '<col> dropped'; adding hash on an int column -> retyped to text; keep in stage -> no change, keep in dev -> retyped; an accepted-change record with those strings lets the run continue; dev accept-schema works unchanged; Branch accept-schema also accepts a pii-driven change.

**Files / areas**
- src/adops/application/run_pipeline.py (thin edit where TableShape is built and saved)
- src/adops/application/document_step.py (DocumentTable/DocumentTables verdict, shapes_after, shape_after)
- src/adops/application/accept_schema.py (find_schema_changes and _document_table_changes)
- tests/unit/application/test_run_pipeline.py
- tests/unit/application/test_document_step.py
- tests/unit/application/test_accept_schema.py

**How to verify**
- SQL pii changes show as ordinary dropped/retyped changes on the loaded shape: tests/unit/application/test_run_pipeline.py: adding pii: {email: drop} to a table with a saved snapshot fails the Step with the exact text 'email dropped'
- Mongo main and Child tables judge pii changes on the loaded shape: A unit test adds pii: {'orders__items.sku': hash} on a Mongo table with saved snapshots and asserts that the Child table reports 'sku retyped (<old> -> text)'
- accept-schema and accepted-change records accept pii changes: An accepted-change record with changes ['email dropped'] (the wording accepted_change_record parses) lets the stage run continue, and the note 'Applied accepted-change record <id> in stage' appears
- The domain loaded_shape is called everywhere, not re-implemented: grep -rn 'loaded_shape' src/adops shows the definition in domain/pii.py and calls from application/run_pipeline.py, application/document_step.py and application/accept_schema.py

**Done when** — pii-driven drops and retypes reported as Breaking Changes on the loaded shape for SQL and Mongo, unit-tested, and every check under *How to verify* passes its bar.

**Depends on** — Add pii column setting and Environment treatment rules, Plan PII per run and resync keep tables

**Guards**
- g1: the run_pipeline, document_step and accept_schema branches unit-tested to 100%
- g2: ruff clean
- g6: e2e matrix runs on the PR; no e2e behaviour change expected
- g9: the application edits import no framework; loaded_shape stays in domain/pii.py (phase 0)

<details><summary>Reference — full rubric</summary>

- **sql-loaded-shape-changes** (min 8): For SQL tables, the shape compared and saved must be the loaded shape: a DROP column is absent and a HASH column is typed text. Adding drop then reports '<col> dropped', adding hash reports '<col> retyped (<old> -> text)', and the next run reports nothing. 10 = report, save and quiet next run all pinned for each case; 8 = reports pinned but quiet second run not tested; below 7 = the saved snapshot is the raw Source shape.
  - pass: tests/unit/application/test_run_pipeline.py: adding pii: {email: drop} to a table with a saved snapshot fails the Step with the exact text 'email dropped'
  - pass: Adding pii: {amount: hash} on an int column reports exactly 'amount retyped (int -> text)', in the snapshot's normalized type spelling
  - pass: keep in a stage run reports no change; keep in a dev run reports the retype to text
  - pass: After the change is accepted, a second run with the same pii: reports no Breaking Change, which proves the saved snapshot is the loaded shape and not the raw Source shape
  - fail: loaded_shape is applied before find_breaking_changes, but _save_shape still stores TableShape(source_facts...column_types), so every run reports 'amount retyped (text -> int)' or the same change again
  - fail: The stage run applies the dev treatment because the Environment kind is taken from the settings name in a Branch run
- **mongo-loaded-shape-changes** (min 8): The Mongo document judge must see the loaded shape for main and Child tables (DocumentTable.verdict and shape_after in application/document_step.py). It reports drop and retype-to-text the same way as SQL, without reporting a mixed-type problem for a hashed field. 10 = main, Child, mixed-type and quiet-second-run cases pinned; 8 = main and Child pinned; below 7 = Child-table pii changes are not reported.
  - pass: A unit test adds pii: {'orders__items.sku': hash} on a Mongo table with saved snapshots and asserts that the Child table reports 'sku retyped (<old> -> text)'
  - pass: Adding drop on a top-level field reports '<field> dropped' for the main table
  - pass: A hashed field whose source values mix int and string produces no mixed-type problem in the verdict
  - pass: After accepting, a second run reports nothing, because shape_after saves text for the hashed column
  - fail: The treatment is added to domain/document_shape.py only, but DocumentTables lives in application/document_step.py and still judges raw facts
  - fail: Child-table keys are matched as 'sku' instead of 'orders__items.sku', so the Child change is missed
- **accept-flow-uses-same-shape** (min 8): An accepted-change record naming the pii-driven changes must let a stage/prod/Branch run continue. adops accept-schema (dev and Branch) must compute the same loaded shape the run does, for the Environment it reports under. 10 = record, dev accept-schema and Branch accept-schema each proven end to end in unit tests; 8 = record and dev proven; below 7 = accept-schema records the raw shape, so the run stays blocked.
  - pass: An accepted-change record with changes ['email dropped'] (the wording accepted_change_record parses) lets the stage run continue, and the note 'Applied accepted-change record <id> in stage' appears
  - pass: application/accept_schema.find_schema_changes builds the loaded shape instead of TableShape(facts.column_types). A dev test shows that accept-schema followed by a run with keep passes with no Breaking Change
  - pass: A Branch accept-schema test (accept_table_schema called with settings 'stage' and the br_ Environment name) treats keep as HASH, because the Environment kind comes from the Environment it reports under, not the settings name
  - fail: accept-schema still uses the raw Source shape, so it finds no change in dev and writes nothing, and the next dev run still fails on 'email retyped (varchar(100) -> text)'
  - fail: Branch accept-schema classifies the Environment from settings_environment_name 'stage' and accepts the raw shape
- **loaded-shape-called-not-copied** (min 8): run_pipeline, document_step and accept_schema must call the phase 0 domain loaded_shape instead of re-implementing the drop and retype. 10 = one function, three callers, no copies; 8 = one small inline copy; below 7 = the treatment logic is duplicated in application or infrastructure code.
  - pass: grep -rn 'loaded_shape' src/adops shows the definition in domain/pii.py and calls from application/run_pipeline.py, application/document_step.py and application/accept_schema.py
  - pass: No application file in this phase pops DROP columns or sets 'text' types itself
  - pass: src/adops/domain/pii.py is not edited in this phase
  - fail: run_pipeline pops dropped columns inline while document_step uses loaded_shape, and the two disagree on Child-table names

Healer hint: If accept-schema or Mongo tests still see raw shapes, apply loaded_shape in application/accept_schema.find_schema_changes and in DocumentTable.verdict/shape_after in application/document_step.py, not only in run_pipeline.
</details>

### Phase 6 — Warn about column names that look personal

Technical ID: `likely-pii-name-warnings` · PII name flagging · cross-cutting · small

**Goal** — adops validate (still offline) prints 'Warning:' lines to stderr for likely-PII names written in the YAML without pii:, and every Sync run prints one warning note listing unmarked Source columns whose names look like PII; neither changes the exit code nor is a failing Check. Result: likely-PII warnings printed by adops validate and by every Sync run, with exit codes unchanged, unit-tested

**Why** — Users forget to mark columns, so adops should point at names like email or phone that look personal. validate cannot reach the Source, so it can only see names written in the YAML; the Sync run sees the real column names. This is one small slice across layers (a pure name rule, a run note and a validate report field, under 250 lines) that no other phase consumes.

**Changes**
- Add likely_pii_name(name) in domain/pii.py: case-insensitive match on name tokens such as email, phone, ssn, address, birth, first_name, last_name, ip, passport; and unmarked_likely_pii(table, column_names).
- In PlannedStep, after preflight, append one pinned note to StepOutcome notes listing unmarked likely-PII columns from SourceFacts.columns (and Mongo Child-table presence keys as orders__items.x); names only, never values.
- Add Report.warnings to validate_command, gathered from primary_key, cursor, columns, rename, child_keys and Check columns lacking pii:, printed to stderr with a 'Warning:' prefix and never affecting the exit code.
- Add a warnings list to the MCP validate tool's ValidateReply in interface/mcp_server.py, filled from Report.warnings; 'valid' still depends on problems only.
- Pin the exact warning texts in unit tests; existing messages stay unchanged.

**Files / areas**
- src/adops/domain/pii.py (likely_pii_name rule)
- src/adops/application/run_pipeline.py (thin edit appending a note in PlannedStep)
- src/adops/interface/validate_command.py
- src/adops/interface/mcp_server.py (warnings key on the validate tool's ValidateReply)
- tests/unit/domain/test_pii.py
- tests/unit/application/test_run_pipeline.py
- tests/unit/interface/test_validate_command.py
- tests/unit/interface/test_mcp_server.py (validate reply shape with warnings)

**How to verify**
- The likely-PII rule matches name tokens, not substrings: A parametrized test asserts True for: email, user_email, EmailAddress, PHONE, phone_number, ssn, home_address, birth_date, first_name, last_name, ip, client_ip, passport_no, orders__items.email
- adops validate prints warnings to stderr and keeps its exit code: A CliRunner test on a project with a not_null(email) Check and no pii: shows exit code 0, stdout ending 'ok', and the exact pinned 'Warning: ...' line on stderr
- Each Sync run prints one note of unmarked likely-PII Source columns, names only: tests/unit/application/test_run_pipeline.py: a fake Source with columns {id, email, amount} and no pii: gives a StepReport whose notes contain exactly one pinned line naming email, and the Step status is passed
- The name rule is domain code and the outer layers only print: grep -rn "'passport'\|\"passport\"" src/adops finds the token only in src/adops/domain/pii.py

**Done when** — likely-PII warnings printed by adops validate and by every Sync run, with exit codes unchanged, unit-tested, and every check under *How to verify* passes its bar.

**Depends on** — Add pii column setting and Environment treatment rules

**Guards**
- g1: every new branch unit-tested to 100%
- g2: ruff clean
- g6: e2e matrix runs on the PR; no e2e behaviour change expected
- g9: likely_pii_name stays pure domain; the application edit imports no framework

<details><summary>Reference — full rubric</summary>

- **name-rule-token-matching** (min 8): likely_pii_name must match whole name tokens (split on underscores, dots and camelCase, case-insensitive) such as email, phone, ssn, address, birth, first_name, last_name, ip and passport. It must not match those letters inside other words. 10 = positive and negative lists both pinned, including camelCase and Child-table names; 8 = positives and a few negatives pinned; below 7 = substring matching.
  - pass: A parametrized test asserts True for: email, user_email, EmailAddress, PHONE, phone_number, ssn, home_address, birth_date, first_name, last_name, ip, client_ip, passport_no, orders__items.email
  - pass: A parametrized test asserts False for: zip, ship_date, tip, description, recipient_id, membership, shipped, id, updated_at
  - pass: unmarked_likely_pii(table, names) leaves out any column with a pii: entry, whatever its setting (drop, hash or keep)
  - fail: 'ip' is matched as a substring, so ship_date, zip and description are all flagged
  - fail: camelCase names such as EmailAddress are not split, so Mongo fields are never flagged
- **validate-warns-without-failing** (min 8): adops validate must stay offline. It prints one 'Warning:' line to stderr for each likely-PII name written in the YAML without pii: (primary_key, cursor, columns, rename, child_keys, Check columns) and never changes the exit code. The Assistant's validate tool must return the same warnings. 10 = CLI and MCP both pinned with exact texts and exit codes; 8 = CLI pinned, MCP not; below 7 = a warning changes the exit code or goes to stdout.
  - pass: A CliRunner test on a project with a not_null(email) Check and no pii: shows exit code 0, stdout ending 'ok', and the exact pinned 'Warning: ...' line on stderr
  - pass: A project with both a problem and a warning still exits 1, with the problem text unchanged
  - pass: Marking email with pii: keep removes the warning
  - pass: The MCP validate tool reply includes a warnings list with the same texts, and 'valid' stays true when there are only warnings
  - pass: Warnings are printed in a stable order (by Pipeline, Step, table, column), so the pinned test is not flaky
  - fail: Warnings are appended to report.problems, so validate exits 1 on the demo template's not_null(email) Check and fork CI fails
  - fail: Report gains warnings but the MCP ValidateReply is not updated, so the Assistant never sees them
  - fail: The primary_key 'id', or a Check on 'customer_email' through a rename, is not scanned
- **sync-run-note-names-only** (min 7): After preflight, each Sync Step must add one pinned note listing the unmarked likely-PII column names from the real Source columns (Mongo Child-table columns as orders__items.x). It lists names only, never values. It must not become a Check or change the run status. 10 = SQL, Mongo Child, no-note and failing-Step cases pinned; 8 = SQL and Mongo pinned, note lost when the Step fails; below 7 = the note includes values or is a failing Check.
  - pass: tests/unit/application/test_run_pipeline.py: a fake Source with columns {id, email, amount} and no pii: gives a StepReport whose notes contain exactly one pinned line naming email, and the Step status is passed
  - pass: A Mongo case with a Child-table field email reports it as orders__items.email
  - pass: A table whose likely-PII columns are all marked adds no note at all (no empty 'unmarked: ' line)
  - pass: adops run output shows the note indented under the Step line (run_command prints step.notes), and the Step's checks list has no new entry
  - pass: 10 vs 9: the warning is still visible when the same Step later fails a Check
  - fail: The note is added only to the StepOutcome of a passed Step, so a run whose Step fails a Check never shows the warning
  - fail: One note per table, so a 20-table Step prints 20 warnings
  - fail: The note includes a sample value to help the user
- **name-rule-in-domain** (min 8): likely_pii_name and unmarked_likely_pii must be pure functions in domain/pii.py. run_pipeline and validate_command call them and only format and print. 10 = no token list outside the domain; 8 = a test-only duplicate; below 7 = interface code has its own token list.
  - pass: grep -rn "'passport'\|\"passport\"" src/adops finds the token only in src/adops/domain/pii.py
  - pass: src/adops/application/run_pipeline.py imports the likely-PII helpers from adops.domain.pii and adds no framework import
  - fail: validate_command.py has its own regex for PII names that differs from the Sync-time rule, so validate and run disagree

Healer hint: If validate starts failing on the demo or in fork CI, the warnings went into report.problems: keep a separate warnings list printed to stderr after the problems, and leave typer.Exit(1) tied to problems only.
</details>

### Phase 8 — Test pii on real databases and write docs

> Revision 2: now depends on Phase 7, adds a MySQL TEXT tightening case, a Branch keep tightening case and a Mongo string tightening case (no record or accept-schema; every old row equals the HMAC), and ADR-0022 documents the automatic reload, that loosening never reloads, and the one-time reload after upgrade. The roadmap JSON holds the current contract and rubric.

> Revision 1: now depends on phase 5, adds an already-loaded accepted-reload case (bigint → hash, and drop on an Incremental table) and documents the reload in ADR-0022 (GLOSSARY gains PII Reload). The roadmap JSON holds the current contract and rubric.

Technical ID: `pii-connector-proof-and-adr` · Sync (proof and documentation) · cross-cutting · medium

**Goal** — Real-database connector cases prove drop, hash and keep-hashed-in-Branch on MySQL, SQL Server and Mongo (including a Child-table column) on a draft PR with CI green, and ADR-0022, GLOSSARY and README describe the feature. Result: tests/connectors/test_pii.py and the Mongo Child-table case green in CI on a draft PR

**Why** — Unit tests use fakes; only real databases show that dlt and the Mongo reader really never write raw values and that hashed columns land as text. The design choices (Environment matrix with custom names hashing keep, salt handling, Branch re-sync, Breaking Change per Environment, refused keys) need to be written down for users and future maintainers.

**Changes**
- Add tests/connectors/test_pii.py parametrized over the mysql and mssql dialects: drop column absent, hash column is 64-char hex text equal to HMAC(salt, value), NULL stays NULL, keep raw in a stage run and hashed in a Branch/dev run, missing salt stops before any row.
- Add a Mongo case with a Child-table column (orders__items.x) hashed and a top-level column dropped.
- Write ADR-0022 (Environment matrix incl. custom names, HMAC-SHA256 with one salt Secret by closure, Branch re-sync rule, loaded-shape Breaking Change per Environment, refused keys, pending-package drop, out-of-scope list), add GLOSSARY terms (PII Setting, PII Salt, Hashed Column, Dropped Column, Hashing Environment, Likely-PII Name, Branch Re-sync) and a README section.
- Use placeholder salts and hosts only; run the Identifier Guard; open a draft PR and get CI (unit, lint, e2e, connector) green.

**Files / areas**
- tests/connectors/test_pii.py (new)
- tests/connectors/test_mongodb_documents.py
- tests/connectors/conftest.py
- docs/adr/0022-pii-column-protection-before-load.md (new)
- GLOSSARY.md
- README.md

**How to verify**
- Real MySQL, SQL Server and Mongo loads prove drop, hash and keep-in-Branch: With ADOPS_TEST_MYSQL_DSN and ADOPS_TEST_MSSQL_DSN set, uv run pytest tests/connectors/test_pii.py passes for both the mysql and mssql parameters
- Connector cases drive the real run path, not the helper: grep -n 'pii_rows' tests/connectors/test_pii.py returns nothing
- Draft PR CI is green and nothing is released: gh pr view <n> --json isDraft shows isDraft true, and gh pr checks <n> lists every job (unit, lint, Identifier Guard, wheel, e2e matrix, connector jobs) as pass
- ADR-0022, GLOSSARY and README describe what the code does: docs/adr/0022-pii-column-protection-before-load.md exists, states that keep is hashed in any Environment other than stage and prod (custom names too), and states that turning pii: on does not remove raw values already loaded

**Done when** — tests/connectors/test_pii.py and the Mongo Child-table case green in CI on a draft PR, and every check under *How to verify* passes its bar.

**Depends on** — Drop and hash Sync columns before load, Plan PII per run and resync keep tables, Report pii changes as Breaking Changes, Warn about column names that look personal

**Guards**
- g3: run identifier_guard --staged before committing the ADR/GLOSSARY/README; examples use placeholder salts and hosts
- g4: Identifier Guard CI job stays green
- g6: e2e matrix must stay green on the draft PR
- g7: new connector cases run against real MySQL, MariaDB, SQL Server and MongoDB in CI
- g10: no v* tag is pushed; no release

<details><summary>Reference — full rubric</summary>

- **real-database-proof** (min 8): tests/connectors/test_pii.py and the Mongo case must assert real Warehouse contents after real Source loads: the dropped column is absent, hashed values equal the HMAC-SHA256 computed in the test, NULL is kept, keep is raw in stage and hashed in a Branch run, and a missing salt leaves no rows. 10 = all cases on both SQL dialects plus the Mongo Child table, with a real Branch run; 8 = keep proven in dev instead of a real Branch; below 7 = only row counts or 'no error' asserted.
  - pass: With ADOPS_TEST_MYSQL_DSN and ADOPS_TEST_MSSQL_DSN set, uv run pytest tests/connectors/test_pii.py passes for both the mysql and mssql parameters
  - pass: For drop, the tests assert that 'email' is absent from the loaded table's columns. For hash, they assert that each value equals hmac.new(salt, value_text, sha256).hexdigest() computed in the test
  - pass: A row with a NULL amount stays NULL after hashing
  - pass: keep is asserted raw in a stage run and hashed in a Branch run whose raw schema is br_<branch>__raw_<source>, not only in dev
  - pass: A run with pii: hash and no salt variable fails, and the target table does not exist or has 0 rows
  - pass: uv run pytest tests/connectors/test_mongodb_documents.py passes, with a case that hashes a Child-table column orders__items.x and drops a top-level field
  - fail: The hash case only checks that values are 64 characters long, so a hash computed without the salt passes
  - fail: keep-in-Branch is tested with environment='dev', so a regression in the Branch re-sync rule is not caught
  - fail: MSSQL is skipped because NVARCHAR values come back as a different Python type and the parameter was marked xfail
- **tests-use-the-public-run-path** (min 8): The connector cases must go through the same run path users hit (ConnectorProject.run / run_pipeline with a DltSync), not call pii_rows functions directly, so they prove the wiring across layers. 10 = every case runs a Pipeline YAML with pii:; 8 = one case calls a lower-level helper; below 7 = the hash is checked only by calling hash_value.
  - pass: grep -n 'pii_rows' tests/connectors/test_pii.py returns nothing
  - pass: Each case builds its Step from a dict with a pii: entry and runs it through the conftest project fixture
  - fail: test_pii.py imports hash_value and apply_row and checks them against a live connection, which proves nothing about the Sync wiring
- **draft-pr-ci-green-no-release** (min 9): A draft PR must have every CI job green, connector jobs included, and no v* tag may be pushed. 10 = all checks green on the first run, or on a rerun whose reason is explained; 8 = green after a flaky rerun; below 7 = a job is red or skipped.
  - pass: gh pr view <n> --json isDraft shows isDraft true, and gh pr checks <n> lists every job (unit, lint, Identifier Guard, wheel, e2e matrix, connector jobs) as pass
  - pass: git ls-remote --tags origin 'v*' shows no new tag compared with before the phase
  - fail: The connector job passes because test_pii.py is skipped when a DSN variable is missing in CI
- **docs-match-shipped-behaviour** (min 8): ADR-0022, GLOSSARY and README must describe the shipped behaviour exactly: the Environment matrix including custom names, HMAC-SHA256 with one salt Secret, the Branch re-sync rule, Breaking Change handling, refused keys, the pending-package drop, and the out-of-scope list (including that raw PII already loaded is not scrubbed). Their examples must work. 10 = every claim checks against the code and the README example validates; 8 = one minor wording gap; below 7 = the docs describe behaviour the code does not have.
  - pass: docs/adr/0022-pii-column-protection-before-load.md exists, states that keep is hashed in any Environment other than stage and prod (custom names too), and states that turning pii: on does not remove raw values already loaded
  - pass: GLOSSARY.md has entries for PII Setting, PII Salt, Hashed Column, Dropped Column, Hashing Environment, Likely-PII Name and Branch Re-sync
  - pass: The README's pii: YAML example, pasted into a scaffolded project, passes adops validate (no pii on primary_key or cursor)
  - pass: uv run python scripts/build_site.py exits 0 (the ADR and GLOSSARY are published and their links checked)
  - pass: uv run python scripts/identifier_guard.py exits 0, and the docs use placeholder salts and hosts only
  - fail: The README example puts pii: {id: hash} on the primary key, which validate refuses
  - fail: The ADR says only dev and Branch hash keep, but the code also hashes keep in a custom 'qa' Environment
  - fail: The ADR links to a GLOSSARY anchor that does not exist, and the Site Build link check fails

Healer hint: If the connector job is green but proves little, check that the tests compute the HMAC themselves and do a real Branch run. If the Site Build fails, fix the ADR/GLOSSARY internal links, not build_site.py.
</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| needs: SyncTable per-column settings pattern | present. columns/rename/max_depth/child_keys use Field(default=None, exclude_if=_unset) (pipeline.py:126-150); stale_after uses exclude=True so it stays out of the fingerprint (:139-141). Validation gathers (path, message) Problems and raises RuleViolation from the _consistent_with_mode model_validator (:178-189). | src/adops/domain/pipeline.py | Add pii: dict[str, Literal['drop','hash','keep']] | None with exclude_if=_unset. Add a _pii_on_keys problem helper that refuses primary_key and cursor, and pins/Child-table paths in the PIN_TABLE_SEPARATOR style. pipeline.py is 368 lines, so a separate domain/pii.py module is better. |
| conflict: merge key | There is no separate merge key. Incremental SQL merges on table.primary_key (dlt_sync.py:559-566), and Mongo merges on _id (mongo_feed.py:208-218). MONGODB_PRIMARY_KEY='_id' is enforced in source_type_problems (pipeline.py:282-308). | src/adops/infrastructure/dlt_sync.py | 'Refuse on merge key' becomes refusing primary_key and cursor. The Mongo _id rule and the rename/pin conflicts belong in SyncStep.source_type_problems, because only there is the Source type known. |
| needs: Step Fingerprint covers pii | present. step_fingerprint hashes canonical_step_json(step) = model_dump(mode='json') (branch_environment.py:110-125) plus dbt files for Transforms only (run_pipeline.py:960-972). An unset exclude_if field leaves the fingerprint unchanged, and a set one changes it. | src/adops/domain/branch_environment.py | No fingerprint code change is needed. Add a test that a Pipeline without pii: keeps its fingerprint and that setting pii: changes it. |
| needs: Branch force re-sync hook | present. Deferral is prefix-based: first_changed_step returns one index (branch_environment.py:128-139). plan_branch_run computes BranchRun(first) (run_pipeline.py:948-957). run_pipeline defers steps[:first] (:791-807). read_layout switches a Source's raw schema to the Branch's once a SyncStep of it runs (branch_environment.py:88-107). | src/adops/application/run_pipeline.py | Hook a pure domain rule into plan_branch_run: first = min(first_changed, index of the first SyncStep with a keep column). It feeds opened.transform and reverse_sync (run_lifecycle.py:313-324), so dbt reads br_ raw schemas automatically. |
| conflict: per-table Branch re-sync | Branch granularity is a whole Step and a prefix. Every Step from first_changed onward reruns. There is no per-table defer: PlannedStep syncs all step.tables, and read_layout maps raw per Source, not per table. | src/adops/domain/branch_environment.py | 'Re-sync just the keep tables' is not possible without a new per-table mechanism. Plan that the whole Sync Step (and every later Step) reruns. Pulling first_changed earlier may also rerun unchanged non-keep Steps. Also, _ensure_sources_parameterized (run_pipeline.py:975-985) then applies to more Transforms. |
| conflict: Environment kinds | Environment names are arbitrary identifiers; only dev is required (environment.py:19,147-155). A Branch is detected by the BranchRun/SchemaLayout prefix br_ (branch_environment.py:13,65), and stage/prod via FINGERPRINT_ENVIRONMENTS (:12). The task's four-kind matrix leaves custom names such as 'qa' unspecified. | src/adops/domain/environment.py | The domain rule needs an EnvironmentKind derived from (name, is_branch). Decide whether non-stage/prod names hash keep (the safe default) and pin that in ADR-0022. |
| needs: Environment kind reaches Sync adapter | partial. The Sync port sync(step, source, warehouse) has no environment parameter (ports.py:134-163). DltSync gets environment name and layout via the constructor from _StepPieces.sync, which also knows branch: bool (infrastructure/environment_warehouse.py:83-99). Opener (application/environment_warehouse.py:25-30) is who opened, not the kind. | src/adops/application/ports.py | Better: the application computes a per-table treatment in PlannedStep or _build_plan and passes it to the adapter. Changing the Sync signature touches about 13 test fakes (tests/unit/application/fakes.py, connectors conftest, etc.); a constructor or step-carried plan avoids that. |
| needs: SQL row hook before load | missing. _resource builds sql_table(credentials, table, incremental/merge or replace, primary_key) with no add_map, table_adapter_callback or columns hint (dlt_sync.py:559-573). _load_table calls _run(pipeline, _resource(...)) (:375-390). Incremental/backfill rewinds go through the same _load_table. | src/adops/infrastructure/dlt_sync.py | Add .add_map (drop/hash) plus a table_adapter_callback or columns hint that types hashed columns as text, in _resource. That one point covers full-refresh, incremental merge and backfill. dlt_sync.py is 769 lines, so put the pii transform in a small new infra module. |
| needs: Mongo row hook incl. Child tables | present-point. FedTable.resource builds rows via _document_row/_row, which walk nested values and rename to Child-table columns (mongo_feed.py:179-205,268-300). Type hints come from _hints over facts.column_types (:260-266), and nested_hints cover Child tables. | src/adops/infrastructure/mongo_feed.py | Apply drop/hash inside _row where the table (place.table) and the column are known, and make _hints say text for hashed columns. Because the shape is recorded before load, the variant-column logic (__v_text) must see the hashed type, or a retype spawns variants. |
| needs: Server/Dagster and backfill paths | present. Every path goes through run_pipeline, then _build_plan, PlannedStep and Sync. The Dagster orchestrator passes Sync and the resolved connections only by closure (dagster_orchestrator.py:45-60). The server uses run_and_record (interface/server.py:27). Backfill uses SyncRewind into DltSync (backfill_command.py, environment_warehouse.py:92-99). | src/adops/infrastructure/dagster_orchestrator.py | Build the PiiPlan and resolve the salt in run_lifecycle before opened.sync(pipeline) (run_lifecycle.py:319) and opened.sync(pipeline, rewind) (:388), and pass it through the EnvironmentWarehouse port into DltSync's constructor, never in run_config. Those two calls cover CLI, run --all, Server (run_and_record) and backfill; _build_plan runs too late because the Sync is already built. |
| needs: Secret Reference declaration for salt | present-precedent. A project-wide ProjectSettings.alert_webhook_env: SecretReference | None (environment.py:157) is shared across Environments. It survives own_environment_env filtering because it is not an Environment reference (secrets.py:75-92), and it is redacted via project_secret_values (interface/project_secrets.py:9-23). | src/adops/domain/environment.py | Add pii_salt_env: SecretReference | None at the top level. Add it to project_secret_values, the mcp_server environment view (mcp_server.py:828) and the docs. The env value is resolved with resolve_secret_references (secrets.py:32-40), and a missing salt raises before any Step runs. |
| conflict: settings_marker | settings_marker hashes shared settings include={'timezone','alert_webhook_env'} (deploy_rerun.py:50-63). A new top-level pii_salt_env is not in that include list. | src/adops/domain/deploy_rerun.py | Adding or renaming the salt reference changes the hashed output, so it should rerun a deploy. Add pii_salt_env to the marker payload only when it is set (not to the shared include set, which would dump null and change every existing project's marker), and pin an old marker value in a test. |
| needs: salt resolved only when needed | present-point. _build_plan resolves secrets only for the running Steps' warehouse, sources and targets (run_pipeline.py:1075-1082). MissingSecretError lists the missing names (secrets.py:22-40). | src/adops/application/run_pipeline.py | Resolve the salt reference conditionally, when any running table has hash, or has keep in a hashing Environment, in the PiiPlan built by run_lifecycle before opened.sync(...) (_build_plan runs after the Sync is built). The run then fails before any row is written, with the existing missing-secret message style or a pinned pii-specific one. |
| needs: validate warnings channel | missing. The validate Report has only problems, skipped and schedules (validate_command.py:30-35). The only warning is warn_about_pin, printed to stderr as 'Warning: ...' (project_pin.py:34-37). There is no warnings list, and exit 1 happens only on problems (validate_command.py:50-60). | src/adops/interface/validate_command.py | Add Report.warnings, printed to stderr with a 'Warning:' prefix, that never affects the exit code. Gather names from primary_key, cursor, columns/rename/child_keys and Check columns through a pure domain likely_pii(name) rule. |
| needs: Sync run warning line | present-channel. SyncResult.notes (ports.py:125-131) and PlannedStep append notes into StepOutcome(notes=(*applied,*result.notes)) (run_pipeline.py:403-408). These print as Step lines. | src/adops/application/run_pipeline.py | Compute the unmarked likely-PII column warning in PlannedStep from source_facts (application, pure domain rule). Append it to notes so no adapter changes and the exit code stays the same. |
| needs: Source column names at Sync time | present. PlannedStep.__call__ gets sync.preflight, so source_facts: Mapping[table, SourceFacts] has columns and column_types (checks.py:115-123). SQL fills these from the inspector (dlt_sync.py:615-634). Mongo fills presence plus held fields, and document facts carry Child-table columns (mongo_feed.py:84-131). | src/adops/domain/checks.py | The run-time warning can use SourceFacts.columns and, for Mongo, DocumentFacts.tables[child].presence. Child-table column naming must match the pii: key format (orders__items.x). |
| conflict: Breaking Change detection for pii | SQL detection compares the Source shape (TableShape(source_facts.column_types)) with the snapshot (run_pipeline.py:372-378,458-471). find_breaking_changes reports dropped and retyped (schema_snapshot.py:74-106). A pii drop or int-to-text hash leaves the Source unchanged, so nothing is detected today. | src/adops/domain/schema_snapshot.py | Derive a 'loaded shape' by applying the pii treatment (drop removes the column, hash sets the type to text) to the Source shape before comparing and saving. For Mongo, apply it inside DocumentTables.shapes_after/verdict. Then the existing record and accept-schema flow covers it. |
| conflict: Branch vs Environment-dependent shape | Snapshots are stored per Warehouse/pipeline/source/table (ports.py:201-213). keep is raw in stage and text-hashed in Branch/dev, so the same table's loaded shape differs by Environment. The Branch's snapshot lives in its own br_ adops schema. | src/adops/application/ports.py | Moving a column to keep is a retype in dev but no change in stage. Accepted-change records are matched per pipeline+table without an Environment, so ADR-0022 must pin which Environments a pii change needs a record in. |
| needs: accepted-change record shape | present. AcceptedChangeRecord(id, pipeline, table, changes: tuple[BreakingChange]). The YAML has pipeline, table and changes strings like '<col> dropped' or a retyped form (accepted_change_record.py:17-60). dev skips records and uses accept-schema (run_pipeline.py:810-812). | src/adops/domain/accepted_change_record.py | No new record shape is needed if the pii effects become ordinary dropped or retyped BreakingChanges on the loaded shape. |
| needs: hash keeps raw out of Warehouse on retry | unknown. _finish_pending_load replays pending dlt packages extracted earlier (dlt_sync.py:485-506). A package extracted before pii: was added could hold raw values. | src/adops/infrastructure/dlt_sync.py | Add a connector or unit case. When pii changes, pending packages for that table must be dropped rather than replayed, or the Breaking Change gate must stop the run before the replay. |
| guard g9: domain/application purity | domain and application import no framework (no dlt, sqlalchemy or hashlib-free rule?). branch_environment.py already imports hashlib (:1), so hashlib in domain is not banned by g9. The task's own success definition excludes hashlib and os.environ from the pii domain rules. | src/adops/domain/branch_environment.py | Keep the treatment and likely-PII rules pure in domain/pii.py. Put the HMAC in infrastructure (or behind a port). No 'pragma: no cover' is allowed. |
| guard g1/g7: coverage and connector suite | 100% line+branch coverage of src/adops. Connector tests are tests/connectors/{test_sync.py 64, test_checks_and_breaking_changes.py 86, test_mongodb_documents.py 374} with dialects/{mysql,mssql,mongodb,sql}.py and a conftest of 163 lines. Unit tests sit in tests/unit/{domain,application,infrastructure,interface}, with fakes in tests/unit/application/fakes.py. | tests/connectors/conftest.py | Add a tests/connectors/test_pii.py parametrized over the dialects, plus a Mongo Child-table case in test_mongodb_documents.py or a new file. Every new branch in dlt_sync and mongo_feed needs a unit test. |
| guard g3/g4: Identifier Guard on docs | ADR-0022, GLOSSARY.md (has a Step Fingerprint entry at :148) and README/docs Markdown are scanned for IPs, AWS hostnames and .env values. The latest ADR is docs/adr/0021-volume-anomaly-check-over-load-history.md. | GLOSSARY.md | Write ADR-0022 as docs/adr/0022-<slug>.md. Use placeholder salts and hosts in examples, and run identifier_guard before committing. |
| file sizes | pipeline.py 368, branch_environment.py 151, run_pipeline.py 1130, run_lifecycle.py 502, ports.py 485, dlt_sync.py 769, mongo_feed.py 349, infrastructure/environment_warehouse.py 518, validate_command.py 246, secrets.py 131, environment.py ~180, schema_snapshot.py 106, accepted_change_record.py 122, checks.py 453, document_shape.py 374, dagster_orchestrator.py 153. | src/adops/application/run_pipeline.py | run_pipeline.py and dlt_sync.py are already large. Put new logic in new modules (domain/pii.py, infrastructure/pii_rows.py) and keep the edits to those files thin. |

## Repo guards this plan works under

| Id | Enforces | When | Where | Phases |
|---|---|---|---|---|
| g1 | 100% line+branch coverage of src/adops; Postgres unit tests need ADOPS_TEST_POSTGRES_DSN | on PR/push | pyproject.toml + ci.yml unit job | 1, 2, 3, 4, 5 |
| g2 | ruff check E,F,W,I,B,UP, line-length 100 | on PR/push | ci.yml lint + pyproject [tool.ruff] | 1, 2, 3, 4, 5 |
| g3 | Blocks public IPs, AWS hostnames/account ids, local .env values in Markdown, docs json, site | pre-commit | .githooks/pre-commit -> scripts/identifier_guard.py | 6 |
| g4 | Identifier Guard over tracked files | on PR/push | ci.yml Identifier Guard | 6 |
| g5 | Wheel must contain fixed template files; renaming/removing one fails CI | on PR/push | ci.yml wheel template check | repo-wide |
| g6 | Demo e2e on DuckDB and Postgres Server, 20 min each | on PR/push | ci.yml e2e 2-job matrix | 1, 2, 3, 4, 5, 6 |
| g7 | Connector suite against real MySQL, MariaDB, SQL Server, MongoDB | on PR/push | ci.yml connector jobs | 2, 3, 6 |
| g8 | uv sync --locked: new deps need pyproject + uv.lock together | on PR/push | ci.yml | repo-wide |
| g9 | domain/ and application/ import no framework; no pragma no cover except TYPE_CHECKING | always | decisions.md horizon 1 | 1, 2, 3, 4, 5 |
| g10 | v* tag publishes to PyPI | tag v* | .github/workflows/release.yml | 6 |

## Out of Scope

- PyAirbyte Sources: no PyAirbyte adapter exists in src/adops yet (MAP #41); it gets PII support when it is built.
- REST API / CDC Sources (MAP #43/#44): not built yet.
- Value-based PII detection (scanning data contents with regexes or ML): only name-based flagging was asked for, and reading values conflicts with the no-values-in-output rule.
- Masking or hashing inside dbt models, Transform outputs or Reverse Sync payloads: protection happens before load, so downstream works on protected raw data.
- PII on primary keys, merge keys, Incremental cursors and Mongo _id: refused, because hashing them breaks merge, dedup and Incremental reads.
- Salt rotation / re-hash tooling: a rotation procedure and re-hash backfill is a separate operational feature.
- Retroactively scrubbing raw PII already loaded in existing raw_<source> tables and dlt state: needs a one-off migration and user decision. This horizon prevents new loads only.
- Column-level Warehouse access control (grants, row-level security, encryption at rest): this is Warehouse administration, not Sync behaviour.
- Making the PII-name warning a failing or skippable Check: the user confirmed it is a warning only.
- A release to PyPI and an AWS trial: the user put both outside the done bar.
- Compliance reporting / audit logs of PII access (GDPR/HIPAA documents): not requested.
- Format-preserving encryption or reversible tokenization: the user chose a one-way salted hash.
- Per-table Branch re-sync (re-sync only keep tables, defer the rest of the Step) - fails gate 2 (needed now) and gate 3: Branch granularity is a whole Step prefix and a per-table mechanism is new machinery; the whole-Step rule is safe
- Changing the Sync port signature to take an Environment/PII argument - fails gate 4 (ceremony): the PiiPlan reaches DltSync through its constructor, avoiding edits to ~13 test fakes
- PyAirbyte Sources - fails gate 1/2: no PyAirbyte adapter exists (MAP #41); it gets pii support when built
- pii on primary keys, Incremental cursors and Mongo _id - fails gate 1: refused by design, hashing keys breaks merge and Incremental reads
- Salt rotation and re-hash backfill tooling - fails gate 2: separate operational feature
- Scrubbing raw PII already loaded in existing raw_<source> tables and dlt state - fails gate 2: needs a one-off migration and user decision
- Value-based PII detection - fails gate 1: only name-based flagging was asked for and reading values conflicts with the no-values-in-output rule
- Making the likely-PII warning a failing or skippable Check - fails gate 1: user confirmed warning only
- Release to PyPI and AWS trial - fails gate 1: outside the done bar

## Success Criteria

- (1) SyncTable accepts an optional pii: map {column: drop|hash|keep}. It is left out of model_dump while unset (the existing exclude_if=_unset pattern), so Pipelines without pii: keep their Step Fingerprint. Setting or changing pii: changes the fingerprint. (2) Pure domain rules (no dlt, hashlib or os.environ) decide each column's treatment from (pii setting, Environment kind): drop never loads anywhere; hash is salted-hashed in every Environment; keep is raw in stage/prod and hashed in dev and every Branch. Unit tests cover all 3x4 combinations. (3) pii: is refused at validation, with an exact pinned message, on the primary key, a merge key, the Incremental cursor and Mongo _id. It is also refused on a column that conflicts with a Mongo type pin or rename target. Child-table columns (orders__items.x) are accepted on Mongo. (4) The hash uses one new Secret (a Secret Reference, the same value in every Environment, so the same input gives the same hash across Environments and joins match). It reaches Dagster ops only by closure, never run config. A missing salt when any hash or hashed-keep column applies stops the Sync before any row is written, with a clear message. (5) dlt_sync applies drop/hash to SQL Sources (mysql/mssql/postgres via sql_table) and mongo_feed to Mongo rows, including Child tables, before rows reach the Warehouse. Hashed columns land as text. A raw value never reaches the Warehouse in an Environment where it must be hashed. (6) A Branch run always re-syncs every Sync table that has a keep column into br_<branch>__raw_<source> and never defers it to stage's raw_<source>. Branch dbt therefore never reads raw keep values. Tables with no keep column keep today's deferral. (7) adops validate stays offline and prints a warning, not an error, for likely-PII names written in the YAML (primary_key, cursor, columns/rename/child_keys entries, Check columns) that lack pii:. Every Sync run prints one warning line listing unmarked Source columns whose names look like PII (email, phone, ...). Neither is a failing Check and neither changes the exit code. The likely-PII verdict is a pure domain rule over names. (8) Adding or changing pii: so that a column is dropped or retyped is detected as a Breaking Change and needs an accepted-change record (stage/prod/Branch) or accept-schema (dev/Branch), as decided in h13. (9) ADR-0022, GLOSSARY terms and README/docs describe pii:, the salt Secret, the Environment matrix and the Branch re-sync rule. (10) Gates: 100% line+branch unit coverage of src/adops, ruff clean, Identifier Guard clean, real-database connector cases for MySQL, SQL Server and Mongo (including a Child-table column) proving drop, hash and keep-in-Branch on a draft PR with CI green. No release, no AWS trial.
- Add pii column setting and Environment treatment rules: src/adops/domain/pii.py with the PII treatment rules, loaded_shape and first_keep_sync_index, wired into SyncTable.pii validation and an unchanged settings_marker for projects without pii_salt_env, fully unit-tested
- Plan PII per run and resync keep tables: application/pii_plan.py producing a PiiPlan with the resolved salt, built in run_lifecycle before every opened.sync(...) and passed through the EnvironmentWarehouse port, the salt redacted, and plan_branch_run never deferring a Sync Step with a keep column, unit-tested
- Drop and hash Sync columns before load: infrastructure/pii_rows.py applied in both the SQL and Mongo Sync paths, so no raw value of a drop/hash column reaches the Warehouse, unit-tested
- Report pii changes as Breaking Changes: pii-driven drops and retypes reported as Breaking Changes on the loaded shape for SQL and Mongo, unit-tested
- Warn about column names that look personal: likely-PII warnings printed by adops validate and by every Sync run, with exit codes unchanged, unit-tested
- Test pii on real databases and write docs: tests/connectors/test_pii.py and the Mongo Child-table case green in CI on a draft PR

## Alignment Preview

Concerns raised:
- The plan has 7 phases, which is the hard ceiling and above the 3-5 target, and the Branch re-sync phase is a small change to the same run-planning code that the PII plan phase already edits. — fix: Fold the 'Make Branch runs resync tables with keep columns' rule into the 'Add PII plan and salt resolution to runs' phase. That gives 6 phases and keeps the real-database proof phase the user asked for.
- Phase 1 hashes keep columns in any custom Environment name such as 'qa', not just in dev and Branch. The user confirmed only stage/prod raw and dev/Branch hashed, so this is a new policy the user has not agreed to. — fix: Ask the user to confirm 'any other Environment hashes keep' as the safe default, or limit the rule to the four kinds they confirmed and treat other names as an error.
- Success item 8 says a pii-driven Breaking Change can be accepted with accept-schema in dev or a Branch, but the Breaking Change phase mentions accept-schema for dev only. — fix: Make the Breaking Change phase's goal and tests also cover accept-schema in a Branch, or correct the success definition if Branch should only use accepted-change records.
- Treating keep as hashed in dev means every developer who adds a keep column gets a retyped-to-text Breaking Change they must accept, even though nothing changed in stage or prod. This follows a planner assumption the user has not confirmed. — fix: Confirm with the user that keep in dev and Branch should go through the Breaking Change review, or show it only as a note in those Environments.

The user accepted the preview with one change: the Branch re-sync step was folded into the run-planning phase (7 → 6 phases). Also confirmed: keep in dev means accepting the change to text once by hand, and any Environment other than stage/prod hashes keep.

## Quality Gate

Path: full. One gate iteration. Critic: 0 blockers; 3 major issues (phase-blast-radius, ddd-boundaries, grounded-in-discovery), all healed: the PiiPlan wiring moved into phase 2, loaded_shape and first_keep_sync_index moved into the phase 1 domain work, pii_salt_env enters the settings marker only when set, truncated file notes were cleaned, and g6/g2 guard notes were added. No verification call was needed. Accepted debt: phase 2 lists 15 files, over the 10-file size bar for one small slice, because the wiring moved into it. 9 minor issues were passing or advisory. Verdict: passed after heal.

## Cost

Agent calls: 8 (memory brief, analysis, discovery, decomposition, preview concerns, rubrics, critic, healer). Budget was 9–11; Stage 3.5 was skipped because nothing was cut for size. 0 patch calls.

## Full analysis

Domain shape: business — The objective is about domain rules a data owner would recognize: which Sync table columns are PII, how each Environment kind treats them, when a Branch must re-sync, and when a change is a Breaking Change. These are Pipeline/Environment policies, not build or infra machinery.

**Ubiquitous language**
- PII Setting (pii: drop | hash | keep on a Sync table column)
- PII Salt (the Secret keying the hash, same in every Environment)
- Hashed Column
- Dropped Column
- Hashing Environment (dev and every Branch Environment, where keep is hashed)
- Likely-PII Name (warning-only name rule in validate and Sync runs)
- Branch Re-sync (a keep table is never deferred to stage raw)
- Breaking Change

**Assumptions**
- confirmed: pii: per column takes three values: drop (the column is never loaded anywhere), hash (a salted hash in every Environment), keep (raw in stage and prod; hashed in dev and every Branch Environment). 'Always hashed in Branch' means keep columns are hashed in Branch and dev.
- confirmed: the hash uses a secret salt (a new Secret), the same value in every Environment so joins still match; it reaches Dagster ops only by closure.
- confirmed: likely-PII name flagging means adops validate (still offline) warns about likely-PII names written in the YAML that lack pii:, and every Sync run prints a warning line for unmarked Source columns whose names look like PII (e.g. email, phone). It is a warning, not a failing Check.
- confirmed: a Branch always re-syncs any Sync table that has a keep column (never defers it to stage's unhashed raw tables), so Branch dbt never sees raw keep values.
- confirmed: done bar is 100% unit coverage plus real-database connector cases (MySQL/SQL Server/Mongo) on a draft PR; no release, no AWS trial.
- confirmed at preview: adding or changing pii: so that a column is dropped or retyped stays a Breaking Change needing an accepted-change record (the h13 decision stands).
- confirmed at preview: pii: is refused on the primary key, merge key, Incremental cursor columns and Mongo _id.
- confirmed at preview: pii: works on SQL Sources (mysql/mssql/postgres via dlt sql_table) and Mongo, including Child-table columns like orders__items.x.
- confirmed at preview: PyAirbyte Sources are covered through the same Sync port if cheap, otherwise out of scope. Grounding: src/adops has no PyAirbyte adapter today (PyAirbyte is MAP candidate #41), so in this horizon it is out of scope.
- confirmed at preview: the design is recorded as ADR-0022.
- Hash algorithm: HMAC-SHA256 keyed by the salt, written as lowercase hex text. NULL stays NULL (it is not hashed), so not_null Checks and joins on NULL behave as before.
- dev counts as a hashing Environment for keep, the same as Branch, because dev is a person's local copy. The Environment kind is bound once when the Environment Warehouse is opened (h34 Opener pattern), not inferred per row.
- pii: applies only to columns, in Sync tables only. dbt models and Reverse Syncs work on the already-protected raw data.
- Built-in Checks on a hashed column (e.g. unique, not_null) still run on the hashed values. A Check that relies on a dropped column is a validation error.
- The Sync-time PII-name warning names columns only, never values, keeping the h5 rule that no value reaches output.
- confirmed: any Environment other than stage/prod (dev, Branch, custom e.g. qa) hashes keep columns
- confirmed: keep hashed in dev surfaces as a retype-to-text Breaking Change the developer accepts once with accept-schema (no auto-accept)
- confirmed: the Branch re-sync rule is folded into the run-planning phase (6 phases)

**Risks**
- Conflict with h6 Branch deferral (dbt sources read stage raw_<source> via var): an unchanged Sync Step is normally deferred to stage's unhashed raw tables. The confirmed answer forces a re-sync for keep tables. This must be implemented in the Branch dispatch/Changed Step logic, or Branch dbt silently reads raw PII. It is the highest-impact correctness risk.
- Conflict with h37 (adops validate stays offline): validate can only see names written in the YAML, never real Source columns. Real Source names are flagged only at Sync time. Users may expect validate to catch every likely-PII column.
- Conflict with the h13 Breaking Change decision: turning on pii: drop/hash on an existing table drops or retypes a column and needs an accepted-change record. This adds friction, but the decision stands and is not reopened.
- Conflict with h38 merge on _id / cursor: hashing or dropping keys would break merge and Incremental reads, so these are refused. A user who wants a key protected has no path in this horizon.
- Salt rotation changes every hash and breaks joins with history. A missing salt must fail closed (stop before writing) and never fall back to raw or unsalted values.
- Applying the transform in dlt: sql_table and mongo_feed apply it in different places. A gap in one path (e.g. Child tables, Incremental merge, backfill, run --all, Server/Dagster path) could leak raw values. All Sync entry points must go through one transform.
- dlt_sync.py (~769 lines) and test_dlt_sync.py (~2067 lines) are already large. Adding PII wiring there increases coupling, so the transform may need its own small module.
- Unit tests pin exact user-facing messages, so new warnings and errors must be pinned too, and existing messages must not change.
- Hashed columns change type (e.g. int/date to text). This can break downstream dbt models and Reverse Syncs in Environments where keep becomes hash, so dev/Branch dbt may behave differently from stage/prod.
- A likely-PII name heuristic gives false positives and negatives. Because it only warns, a miss does not block, so it can give false confidence.
- The Step Fingerprint must change when pii: changes but stay the same for Pipelines without pii:, or every existing deploy reruns.
