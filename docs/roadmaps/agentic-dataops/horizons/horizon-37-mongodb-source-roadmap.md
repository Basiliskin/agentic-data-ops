# Horizon 37 — MongoDB Source (Full Refresh, proven on MongoDB 8)

## 🎯 What are we trying to achieve?

adops gets a new Source type, `type: mongodb`. A collection listed under a Pipeline's `tables:` is read by adops's own small pymongo reader and flattened: nested fields become `a__b` columns and lists become Child tables (separate tables keyed to their parent document). It is loaded by Full Refresh into the Postgres or DuckDB Warehouse. A shape change in the documents stops the Sync before anything is written, built-in Checks guard every table, and the whole path is proven against a real MongoDB 8 in its own CI job. Incremental Mongo Syncs come in the next horizon.

## 🧠 Why does this change need to happen?

The v1 vision promises Verified Sources beyond SQL, and ADR-0017 chose MongoDB. Today every Source is a SQL database described by host, port, user and password; Breaking Changes are found by reading a SQL column list before loading. A document database has no column list, so adops must decide the shape itself by flattening documents, judge it with document-specific rules, and keep values and credentials out of every message.

## At a glance

- Phases: 6 (Incremental + backfill held for horizon 38 — see `../next-horizon-brief.md`)
- Complexity: High — new Source kind across all layers, new domain rules, dlt nested-table wiring, connector suite refactor
- Main risk: dlt's own nested-table handling (`_dlt_parent_id`, `_dlt_list_idx`, variant columns like `price__v_text`, max_table_nesting) may not match ADR-0017 directly (Child keys by parent `_id` + position or a named key; replace all Child rows of a re-synced parent on Incremental merge), so custom key and replace logic may be needed, especially for Incremental where dlt merges only the parent
- Target: 100% unit line+branch coverage; `connector-mongo` CI job green against MongoDB 8; SQL connector jobs and e2e matrix unchanged
- Testing focus: connection string and field values never in messages; SQL path unchanged; halt before any Warehouse write; Child tables keyed and replaced

## Order of work
```
Phase 1 — Add the mongodb Source type to adops.yaml
        ↓  (Add pure rules for flattening Mongo documents needs: nothing)
Phase 2 — Add pure rules for flattening Mongo documents
        ↓  (Add Mongo table settings to Pipeline files needs: Add the mongodb Source type to adops.yaml, Add pure rules for flattening Mongo documents)
Phase 3 — Add Mongo table settings to Pipeline files
        ↓  (Add document shape checks to the Mongo run needs: Add Mongo table settings to Pipeline files)
Phase 4 — Add document shape checks to the Mongo run
        ↓  (Add the Mongo reader for Full Refresh Syncs needs: Add document shape checks to the Mongo run)
Phase 5 — Add the Mongo reader for Full Refresh Syncs
        ↓  (Test Mongo Sources against MongoDB 8 in CI needs: Add the Mongo reader for Full Refresh Syncs)
Phase 6 — Test Mongo Sources against MongoDB 8 in CI
```
```mermaid
graph TD
  mongodb_source_connection["Add the mongodb Source type to adops.yaml (mongodb-source-connection)"]
  document_shape_rules["Add pure rules for flattening Mongo documents (document-shape-rules)"]
  mongo_table_settings["Add Mongo table settings to Pipeline files (mongo-table-settings)"]
  document_run_step["Add document shape checks to the Mongo run (document-run-step)"]
  mongo_full_refresh_reader["Add the Mongo reader for Full Refresh Syncs (mongo-full-refresh-reader)"]
  connector_suite_mongodb["Test Mongo Sources against MongoDB 8 in CI (connector-suite-mongodb)"]
  mongodb_source_connection --> mongo_table_settings
  document_shape_rules --> mongo_table_settings
  mongo_table_settings --> document_run_step
  document_run_step --> mongo_full_refresh_reader
  mongo_full_refresh_reader --> connector_suite_mongodb
```

### Phase 1 — Add the mongodb Source type to adops.yaml

Technical ID: `mongodb-source-connection` · Source connections · cross-cutting · medium blast radius

**Goal** — A `type: mongodb` Source (one Secret Reference holding the whole connection string, plus `database:`) loads from adops.yaml and resolves to its own connection type everywhere a Source is resolved, without the connection string ever reaching a message; until the Full Refresh reader phase, test-connection reports it unreachable and a run refuses it with a fixed reason.

**Why** — Today every Source is a SQL database described by host, port, user and password, so a MongoDB connection string has nowhere to live and any code that resolves a Source would crash on it. This phase adds the Source kind to the config, the secret lookup and every Source caller, so all later phases can assume a Mongo Source exists. pymongo (the MongoDB driver package) is not needed yet: the connection test and the run refuse a Mongo Source safely until the reader phase adds the real driver.

**Changes**

- In environment.py add MongoDbConnection(type: Literal['mongodb'], connection_string_env: SecretReference, database: str) that does NOT inherit _SqlConnection; refuse a literal `connection_string` key the same way _reject_literal_password refuses a literal password; add a Tag('mongodb') branch to the SourceConnection union and 'mongodb' to SOURCE_TYPES so the existing 'type must be one of' error and the loader's tag stripping (loader.py:116-117) keep working
- In ports.py add ResolvedMongo(connection_string hidden from repr, database, kind='mongodb') and a ResolvedSource = ResolvedConnection | ResolvedMongo alias; widen the Source parameter of Sync.preflight/Sync.sync, ConnectionProbe.source and PlannedStep.source to ResolvedSource (stdlib only)
- In secrets.py make secret_references() read connection_string_env from a Mongo Source (password_env from SQL Sources and Targets, unchanged) and add resolve_source() returning ResolvedConnection | ResolvedMongo; keep resolve_connection() for Targets and the Warehouse; switch its three Source callers (run_pipeline._build_plan, accept_schema.find_schema_changes, connection_check._check_source) to resolve_source()
- In run_pipeline._redact also mask ResolvedMongo.connection_string (the URL_PATTERN pass stays as the second net)
- In connection_probe.DriverConnectionProbe.source return False for a ResolvedMongo before building any SQL engine, so test-connection reads 'Source <name> is unreachable' until the reader phase adds the real ping; cover it with a unit test
- In DltSync refuse a ResolvedMongo with a fixed-reason SyncFailedError (no driver text) until the Full Refresh reader phase replaces that branch; cover it with a unit test
- Unit tests: environment parsing and refusals, secret_references/resolve_source for both kinds, connection_check._check_source resolving the Mongo secret with a fake probe, DriverConnectionProbe returning False for a ResolvedMongo, the temporary DltSync refusal, and redaction with a sentinel credential inside the connection string

**Files / areas**

- src/adops/domain/environment.py
- src/adops/application/ports.py
- src/adops/application/secrets.py
- src/adops/application/connection_check.py
- src/adops/application/accept_schema.py
- src/adops/application/run_pipeline.py
- src/adops/infrastructure/connection_probe.py
- src/adops/infrastructure/dlt_sync.py
- tests/unit/ (domain/test_environment.py, application/, infrastructure/test_connection_probe.py, infrastructure/test_dlt_sync.py)
- src/adops/domain/environment.py (value hop that drops the Mongo connection string today; already in filesAffected)
- src/adops/application/secrets.py (value hop that drops the Mongo connection string today; already in filesAffected)
- src/adops/application/run_pipeline.py (value hop that drops the Mongo connection string today; already in filesAffected)
- src/adops/application/accept_schema.py (value hop that drops the Mongo connection string today; already in filesAffected)
- src/adops/application/connection_check.py (value hop that drops the Mongo connection string today; already in filesAffected)
- src/adops/infrastructure/connection_probe.py (value hop that drops the Mongo connection string today; already in filesAffected)
- src/adops/infrastructure/dlt_sync.py (value hop that drops the Mongo connection string today; already in filesAffected)

**How to verify**

- Connection string never reaches a message or repr — A unit test builds ResolvedMongo with a connection string containing a sentinel such as `S3NTINEL` and asserts `repr(resolved)` does not contain it
- adops.yaml accepts and refuses Mongo Sources correctly — A unit test loads a Source block `{type: mongodb, connection_string_env: SHOP_MONGO, database: shop}` and gets a MongoDbConnection that has no host/port/user/password_env attributes
- Every Secret Reference consumer sees the Mongo reference — A unit test calls `secret_references(warehouse, [mongo_source, mysql_source])` and gets both the Mongo connection_string_env and the MySQL password_env
- Probe and Sync refuse a Mongo Source safely, layers intact — A unit test calls `DriverConnectionProbe(tmp).source(ResolvedMongo(...))` and gets False, and asserts `source_engine` was never called (monkeypatched to raise)

**Done when** — A `type: mongodb` Source loads from adops.yaml and resolves through every Source caller without ever showing its connection string, and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g1: every new branch (both Source kinds in secrets, connection_check with a fake probe, the probe's Mongo False branch, the temporary DltSync refusal, redaction) has a unit test through fakes, so coverage stays at 100% line and branch
- g2: run `uv run ruff check` before finishing
- g3: ports.py, secrets.py, connection_check.py, accept_schema.py and run_pipeline.py import only stdlib and adops; no module imports pymongo in this phase
- g4: environment.py uses only pydantic and stdlib
- g7: dlt_sync.py and connection_probe.py are touched, so the mysql/mariadb/mssql connector jobs must stay green as this phase's gate
- g12: no new pytest markers
- g13: no `pragma: no cover`; the connection string reaches code only through resolve_source, never run config

**Rollback** — Revert the commit: removes the mongodb union branch, ResolvedMongo/resolve_source and the temporary probe/DltSync refusals; no stored data is written by this phase.

<details><summary>Reference — full rubric</summary>

**connection-string-never-shown** (minScore 8) — A sentinel credential placed inside a Mongo Source's connection string never appears in any repr, error message, run report or test-connection result, on every path that resolves the Source. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- A unit test builds ResolvedMongo with a connection string containing a sentinel such as `S3NTINEL` and asserts `repr(resolved)` does not contain it
- run_pipeline's `_redact` masks ResolvedMongo.connection_string as well as ResolvedConnection.password: a unit test raises a plain Exception whose text contains the full sentinel connection string from inside a Mongo PlannedStep and asserts the resulting SyncFailedError text holds the mask and not the sentinel
- A second redaction test whose error text quotes only the userinfo fragment `user:S3NTINEL@mongo.example` (no `mongodb://` scheme, so URL_PATTERN cannot match) still comes out masked, proving _redact also masks the password parsed out of the connection string, not just the whole string
- `adops test-connection` (connection_check) with a Mongo Source returns the text `Source <name> is unreachable` and the result object holds no sentinel

Failure examples:
- _redact replaces only the whole connection string, so a pymongo error that quotes just `user:S3NTINEL@host` (no scheme) slips past both the exact-value replace and URL_PATTERN and shows the password
- ResolvedMongo is a plain dataclass with the default repr, so logging a PlannedStep prints the full mongodb:// string
- the redaction test uses a message that contains the whole `mongodb://...` URL, which URL_PATTERN masks anyway, so the missing exact-value mask goes unnoticed

**mongo-source-config-rules** (minScore 7) — A `type: mongodb` Source loads with `connection_string_env` and `database`, refuses a literal connection string, and leaves every SQL Source and the `type must be one of` error working. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- A unit test loads a Source block `{type: mongodb, connection_string_env: SHOP_MONGO, database: shop}` and gets a MongoDbConnection that has no host/port/user/password_env attributes
- A unit test with a literal `connection_string: mongodb://...` key gets a RuleViolation telling the user to use connection_string_env, and the error text does not echo the literal value
- A unit test with `type: oracle` gets an error whose text lists `mongodb` among the allowed types (`type must be one of: postgres, mysql, mssql, mongodb`)
- A Mongo Source missing `database:` or `connection_string_env:` is refused; an extra SQL key such as `host:` on a mongodb Source is refused rather than silently ignored

Failure examples:
- MongoDbConnection inherits _SqlConnection, so host/port/user become required and a valid Mongo block fails to load
- the literal `connection_string` refusal message includes the value it refused, putting the secret into validate output
- an unknown key like `host:` on a mongodb Source is accepted because the model does not forbid extra keys

**secret-reference-coverage** (minScore 8) — The Mongo Source's connection_string_env is a Secret Reference everywhere the SQL password_env is one, so missing-secret checks, the MCP environment view and the Assistant's own-Environment secret filter treat it the same way. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- A unit test calls `secret_references(warehouse, [mongo_source, mysql_source])` and gets both the Mongo connection_string_env and the MySQL password_env
- A unit test of `own_environment_env` with a prod Environment whose Mongo Source names `PROD_MONGO_URI` (not referenced by dev) asserts `PROD_MONGO_URI` is removed from the env returned for dev
- A unit test of `resolve_source` returns ResolvedMongo for a mongodb Source and ResolvedConnection for a SQL Source; `resolve_connection` is still what Targets and the Warehouse use
- connection_check `_check_source` for a Mongo Source with its variable unset reports the missing variable name, not a KeyError/AttributeError on `password_env`

Failure examples:
- secret_references still reads `connection.password_env` and raises AttributeError the first time a Mongo Source is in the Environment
- secret_references skips the Mongo Source instead of returning its reference, so own_environment_env leaves another Environment's Mongo connection string visible to an Assistant run
- connection_check._check_source builds `[connection.password_env]` for every Source and crashes on Mongo

**safe-refusal-until-reader** (minScore 7) — Until the reader phase, DriverConnectionProbe.source returns False for a ResolvedMongo without building a SQL engine, DltSync refuses it with a fixed-reason SyncFailedError, and the new types sit in the right layers (ResolvedMongo/ResolvedSource in application/ports.py with stdlib only; no pymongo anywhere). Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- A unit test calls `DriverConnectionProbe(tmp).source(ResolvedMongo(...))` and gets False, and asserts `source_engine` was never called (monkeypatched to raise)
- A unit test runs DltSync.preflight and DltSync.sync with a ResolvedMongo and gets SyncFailedError whose text is fixed (names Pipeline/Step/table, no driver text, no sentinel)
- `grep -rn 'pymongo\|bson' src/adops` returns nothing in this phase
- Sync.preflight, Sync.sync, ConnectionProbe.source and PlannedStep.source are annotated with ResolvedSource, and SQL connector paths (`uv run pytest tests/connectors -k mysql` / `-k mssql`) still pass

Failure examples:
- DriverConnectionProbe.source calls `source_engine(connection.kind, ...)` first and only then catches the KeyError, which works but builds nothing useful and hides a crash path
- the DltSync refusal is placed inside `_guarded` so the text becomes the generic failure reason instead of the fixed 'not yet supported' reason
- ResolvedSource is defined in infrastructure and imported by application, breaking the layer rule

Healer hint: Most likely miss: `_redact` and `secret_references` still only know `password`/`password_env`, so add the ResolvedMongo exact-value mask and the connection_string_env branch and test both with a sentinel that has no `scheme://` prefix.

</details>

### Phase 2 — Add pure rules for flattening Mongo documents

Technical ID: `document-shape-rules` · Document shape · domain · medium blast radius

**Goal** — Pure domain functions decide how a document becomes Warehouse rows and when a document Sync must halt: flattened column names, Child tables, Warehouse types, type pins, name collisions, document Breaking Changes, collection kinds and Child-table Checks, all over plain string type tags.

**Why** — MongoDB has no column list, so adops has to decide the table shape itself by flattening documents (nested fields become `a__b` columns, lists become separate Child tables) and then judge that shape against the last accepted one. Keeping these decisions as pure functions over plain type tags (not pymongo classes) lets them be tested completely without a database and keeps the domain layer free of third-party code.

**Changes**

- Create src/adops/domain/document_shape.py: a document outline type (field name -> type tag string, nested outline, or list of outlines), the type-tag vocabulary (objectid, string, int32, int64, double, decimal128, bool, date, null) and its Warehouse type map in the normalized Warehouse spellings (objectid -> text, string -> text, int32/int64 -> bigint, double -> double precision, decimal128 -> numeric, bool -> boolean, date -> timestamp, anything deeper than max_depth -> json); every mapped type must equal schema_snapshot.normalize_column_type of itself, and the module exposes this set of Warehouse types (text, bigint, double precision, numeric, boolean, timestamp, json) as the document type vocabulary that `columns:` pins are checked against
- In document_shape.py flatten an outline: nested fields to `a__b` columns, lists to Child tables named `<table>__<field>` down to max_depth (default 2), deeper lists kept as json; add the Child key columns as our own fixed-name columns (parent `_id` plus list position, or the key fields the Pipeline names); apply `rename:` first, then detect two field paths that end up as one column after the same snake_case naming dlt uses, and report them as a collision
- In document_shape.py add the pin-fit rule (a pinned Warehouse type accepts only a fixed set of tags, e.g. numeric accepts int32/int64/double/decimal128; anything else is a misfit), the document label rule (`_id <hex>` only when `_id` is an ObjectId, otherwise 'document #N in this run'), a helper that says whether a table name is a Child table of a given main table, and frozen dataclasses DocumentFacts (per main and Child table: column types, how many documents had each column, documents read, list items read per Child table, misfits, collisions, collection kind) and ChildLoadFacts (rows written, duplicate keys, null keys)
- Create src/adops/domain/document_rules.py: compare previous shapes (main and Child tables) with measured DocumentFacts given the load mode: a retyped column always counts and reads `<field> retyped (<old> -> <new>)`; a missing column counts as dropped only on Full Refresh; a column present in only some documents never counts; a whole Child table missing on Full Refresh counts as all its columns dropped; pin misfits and collisions count and name the document by its label only; no message carries a field value
- In document_rules.py add the collection-kind verdict (normal: allowed; view and time-series: Full Refresh only; capped: refused) and Check verdicts for Child tables (key unique, key not null, not empty, rows written equal list items read; never no_row_loss or row_count_matches)
- In checks.py add a CheckName member for the 'rows written equal list items read' Check WITHOUT adding it to CHECKS_BY_MODE, and an optional `document: DocumentFacts | None = None` field on SourceFacts, so SQL tables' checks and skip_checks validation are unchanged
- Leave find_breaking_changes and normalize_column_type untouched; add tests proving the SQL path is unchanged
- Unit tests reach 100% line and branch coverage of both new modules, including privacy tests that a sentinel value never appears in any message

**Files / areas**

- src/adops/domain/document_shape.py
- src/adops/domain/document_rules.py
- src/adops/domain/checks.py
- tests/unit/domain/test_document_shape.py
- tests/unit/domain/test_document_rules.py
- tests/unit/domain/test_checks.py
- tests/unit/domain/test_pipeline.py (the new CheckName member changes which branch of SyncTable._unknown_skipped_checks fires (pipeline.py:171); add a test that a SQL table skipping it is still refused)

**How to verify**

- Document type map survives normalize_column_type — A unit test iterates every value of the Warehouse type map (for the tags objectid, string, int32, int64, double, decimal128, bool, date, null and the deeper-than-max_depth json) and asserts `normalize_column_type(t) == t`
- Flattening, Child tables, depth and collisions are exact — Unit tests show `{customer: {address: {city}}}` -> column `customer__address__city`; a list `items` -> Child table `orders__items`; a list nested inside a list item at depth 3 -> one json column on the depth-2 table
- Document Breaking Change and kind verdicts follow ADR-0017 — Unit tests cover each listed case and assert the exact message, e.g. `qty retyped (bigint -> text)` matching schema_snapshot's existing wording
- Pure domain over string tags; SQL Checks unchanged — No function in the two new modules takes raw document values; the label rule takes a tag plus a hex string/index, never an ObjectId object, and `grep -n '__name__\|ObjectId(' src/adops/domain/document_*.py` finds no runtime type sniffing
- No document value in any rule message — A parametrized unit test feeds outlines/facts carrying a sentinel such as `S3NTINEL` as a string value (and as a misfitting pinned value) through every rule and asserts no returned message contains it

**Done when** — The pure document rules in src/adops/domain/document_shape.py and document_rules.py, fully unit-tested, and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g1: new modules and the checks.py additions are covered 100% line and branch by tests/unit/domain tests
- g2: ruff clean
- g4: both modules sit directly in src/adops/domain (the purity test scans only top-level *.py, so no subpackage that would escape it) and import only stdlib and adops; they take string type tags, never bson classes
- g12: no new pytest markers
- g13: no `pragma: no cover`

<details><summary>Reference — full rubric</summary>

**type-vocabulary-normalizes-stably** (minScore 8) — Every Warehouse type the document type map produces equals `normalize_column_type` of itself, so a stored snapshot and a freshly measured shape never differ by spelling alone. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- A unit test iterates every value of the Warehouse type map (for the tags objectid, string, int32, int64, double, decimal128, bool, date, null and the deeper-than-max_depth json) and asserts `normalize_column_type(t) == t`
- decimal128 maps to `numeric`, date to `timestamp`, double to `double precision` and bool to `boolean`, the spellings normalize_column_type keeps (its alias table rewrites `decimal` to `numeric` and `bool` to `boolean`)
- A unit test compares a shape measured twice from the same outline through document_rules and gets no Breaking Change

Failure examples:
- the map says `decimal128 -> decimal`; after the snapshot round-trip through normalize_column_type it reads `numeric`, so the second run reports `price retyped (numeric -> decimal)` on an unchanged collection
- a test only checks the map's keys, not that its values are already normalized

**flattening-and-collisions** (minScore 8) — Flattening yields `a__b` columns, `<table>__<field>` Child tables down to max_depth (default 2) with JSON beyond, our own fixed-name Child key columns, rename applied before naming, and a collision whenever two field paths reach the same snake_case column. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- Unit tests show `{customer: {address: {city}}}` -> column `customer__address__city`; a list `items` -> Child table `orders__items`; a list nested inside a list item at depth 3 -> one json column on the depth-2 table
- max_depth=0 keeps every list and nested object as json on the main table
- A test where `userName` and `user_name` both exist reports a collision naming both field paths and no value; the same input with `rename: {userName: user_name_camel}` reports none
- Child key columns are the parent `_id` plus list position by default and the named fields when child_keys are given; the Child-table helper says `orders__items` is a Child of `orders` and `orders_items` / `ordersx__items` are not

Failure examples:
- collision detection compares raw field paths, so `userName` vs `user_name` (both snake_case to `user_name`) is missed and dlt silently merges them
- rename is applied after collision detection, so a user cannot resolve a collision with rename
- the Child-table helper uses `startswith(table)` and calls `orders_archive__x` a Child of `orders`

**document-breaking-change-rules** (minScore 8) — On Full Refresh: a retyped column always counts with the text `<field> retyped (<old> -> <new>)`, a column missing from every document counts as dropped, a column present in only some documents never counts, a whole missing Child table counts as all its columns dropped, pin misfits and collisions count; collection kinds: normal allowed, view/time-series Full Refresh only, capped refused; Child-table Checks never include no_row_loss or row_count_matches. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- Unit tests cover each listed case and assert the exact message, e.g. `qty retyped (bigint -> text)` matching schema_snapshot's existing wording
- A field seen in 3 of 10 documents is NOT a Breaking Change; seen in 0 of 10 on Full Refresh IS one
- A pin misfit names the document only by label: `_id <hex>` for an ObjectId `_id`, `document #N in this run` otherwise
- The Child-table Check verdicts include key unique, key not null, not empty, rows written equal list items read, and a test asserts no_row_loss/row_count_matches are absent

Failure examples:
- a partially present field (some documents lack it) is reported as dropped, halting every Sync of a sparse collection
- the misfit message prints the offending value (`price 'abc' does not fit numeric`), leaking data
- a missing Child table yields no change because only main-table columns are compared

**domain-purity-and-sql-path-unchanged** (minScore 7) — document_shape.py and document_rules.py work only on string type tags and plain data (no BSON/driver values or duck-typing on them), and the checks.py additions leave every SQL table's Checks and skip_checks behaviour as before. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- No function in the two new modules takes raw document values; the label rule takes a tag plus a hex string/index, never an ObjectId object, and `grep -n '__name__\|ObjectId(' src/adops/domain/document_*.py` finds no runtime type sniffing
- The new CheckName member is not in CHECKS_BY_MODE: a test asserts `CHECKS_BY_MODE[mode]` for full_refresh and incremental is unchanged
- A test in tests/unit/domain/test_pipeline.py shows a SQL table with `skip_checks` naming the new Child-table Check is still refused (`does not apply to a full_refresh table`)
- SourceFacts constructed without `document` behaves as before and existing SourceFacts(...) call sites compile unchanged (field is keyword with default None, added last)

Failure examples:
- `document` is added to SourceFacts before `row_count`, so positional callers silently shift arguments
- the label helper does `str(value)` on a bson ObjectId passed in from infrastructure, so domain depends on bson behaviour without importing it
- the new CheckName is added to CHECKS_BY_MODE, so every SQL table gains a 'rows written equal list items read' Check that always fails

**no-value-in-messages** (minScore 8) — Every message the new modules can produce is free of field values; a privacy test proves it with a sentinel. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- A parametrized unit test feeds outlines/facts carrying a sentinel such as `S3NTINEL` as a string value (and as a misfitting pinned value) through every rule and asserts no returned message contains it
- Messages name tables, columns, types and document labels only

Failure examples:
- the privacy test covers retype and drop messages but not misfit or collision messages, where the value is most tempting to print

Healer hint: Most likely miss: the type map uses `decimal` (or another alias) that normalize_column_type rewrites, so add a test asserting `normalize_column_type(t) == t` for every mapped type and change the map to the normalized spelling.

</details>

### Phase 3 — Add Mongo table settings to Pipeline files

Technical ID: `mongo-table-settings` · Document shape · domain · small blast radius

**Goal** — A Pipeline Sync table can declare `columns:` type pins (including Child-table fields like `orders__items.qty`), `rename:`, `max_depth` and named Child keys; pin types accept the user-facing aliases (`decimal`, `timestamp`, `bool` ...) and are stored in their normalized Warehouse spelling, while an unknown type such as `varchar(20)` is refused; these settings are refused on SQL Sources, Mongo tables must use `_id` as their key, and `adops validate` accepts accepted-change records that name a Child table of a mongodb Sync table.

**Why** — The document rules need per-table settings that Pipeline files cannot express today, and those settings only make sense for a MongoDB Source, so the rule that ties them to the Source type lives in the cross-file check next to ensure_sources_defined that validate, accept-schema and run already call. Pins are normalized through schema_snapshot.normalize_column_type when they load, so a user writing `decimal` and a snapshot holding `numeric` never differ by spelling alone. This phase ships only the offline Pipeline-definition rules; the run-time shape comparison comes in the next phase. Its one interface touch is a thin change in validate_command.py so `adops validate` accepts accepted-change records naming a Child table (it reuses the Child-table helper from document_shape.py and adds no rules of its own).

**Changes**

- Add optional fields to SyncTable (extra='forbid' kept): `columns` (field or `<child table>.<field>` -> Warehouse type), `rename` (field -> column name), `max_depth` (int >= 0, default applied at read time is 2) and `child_keys` (Child table name -> list of key fields, e.g. `orders__items: [_id, sku]`); unset fields must not appear in model_dump, so existing Step Fingerprints do not change
- Normalize every `columns:` pin type through schema_snapshot.normalize_column_type when it loads (so `decimal` becomes `numeric`, `bool` becomes `boolean`, `timestamp without time zone` becomes `timestamp`) and refuse a pin whose normalized type is not in the document type vocabulary from document_shape.py (text, bigint, double precision, numeric, boolean, timestamp, json), e.g. `varchar(20)`
- Extend ensure_sources_defined (or a sibling it calls, so validate, accept-schema and run all get it without caller changes) with a cross-file rule: `columns`, `rename`, `max_depth` and `child_keys` are refused on tables of non-mongodb Sources; a mongodb table's primary_key must be exactly [_id]; Incremental still requires a cursor (no `_id` default)
- Check that dotted pins and `child_keys` names refer to a Child table of that table (using the Child-table helper from document_shape.py)
- In validate_command.py (around lines 137-145) accept accepted-change records whose table is a Child table (`<table>__<list>`) of a mongodb Sync table in that Step; records for SQL tables are matched exactly as before
- Unit tests: each new validator branch, alias normalization and refusal of unknown pin types, the SQL-only refusal through validate and run loading, dotted-pin checks, the validate Child-record branch, and a pinned literal canonical_step_json for a SQL SyncStep

**Files / areas**

- src/adops/domain/pipeline.py
- src/adops/domain/loader.py
- src/adops/interface/validate_command.py
- tests/unit/domain/ (test_pipeline.py, test_loader.py)
- tests/unit/interface/
- tests/unit/domain/test_branch_environment.py (pin canonical_step_json of a SQL SyncStep so the new SyncTable fields do not change existing Step Fingerprints)
- src/adops/interface/validate_command.py (value hop: _record_problems drops Child-table record names today; already in filesAffected)
- src/adops/domain/pipeline.py (value hop: SyncTable extra='forbid' refuses the new keys today; already in filesAffected)

**How to verify**

- Mongo table settings are validated offline — `adops validate` on a Pipeline whose mysql-Source table has `columns: {price: numeric}` fails naming the table path and saying the setting is only for mongodb Sources
- Existing SQL Steps keep their Step Fingerprint — A unit test (e.g. in tests/unit/domain/test_branch_environment.py) asserts `canonical_step_json` of a SQL SyncStep with none of the new keys equals a pinned literal JSON string with no `columns`/`rename`/`max_depth`/`child_keys` keys
- validate accepts Child-table records only for mongodb tables — `adops validate` accepts a record whose table is `orders__items` for a mongodb table `orders`

**Done when** — Pipeline files accept Mongo table settings with type pins normalized to the Warehouse spelling, refuse them for SQL Sources, and `adops validate` accepts accepted-change records naming a Child table of a mongodb Sync table, and every check under *How to verify* passes its bar.

**Depends on** — Add the mongodb Source type to adops.yaml, Add pure rules for flattening Mongo documents

**Guards**

- g1: each new validator branch, the pin normalization and refusal, the cross-file rule and the validate record branch are covered by unit tests
- g2: ruff clean
- g4: pipeline.py and loader.py import only pydantic, stdlib and adops (normalize_column_type and the Child-table helper are adops domain modules)
- g12: no new pytest markers
- g13: no `pragma: no cover`

**Rollback** — Revert the commit: removes the new SyncTable fields, the mongodb-only cross-file rule and the Child-table record acceptance in validate; no stored data is written by this phase.

<details><summary>Reference — full rubric</summary>

**mongo-table-settings-validation** (minScore 7) — `columns`, `rename`, `max_depth` and `child_keys` load on mongodb tables, are refused on SQL Source tables, a mongodb table's primary_key must be `_id`, dotted pins must name a Child table of that table, and pin types accept the user-facing aliases normalized through normalize_column_type while types outside the document type vocabulary are refused; validate, accept-schema and run all get these rules without caller changes. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- `adops validate` on a Pipeline whose mysql-Source table has `columns: {price: numeric}` fails naming the table path and saying the setting is only for mongodb Sources
- A mongodb table with `primary_key: id` is refused; with `_id` it loads
- `columns: {price: decimal}` on a mongodb table loads and the loaded SyncTable holds `price: numeric`; `timestamp` stays `timestamp` and `bool` becomes `boolean`
- A pin `orders__items.qty: bigint` on table `orders` loads; `customers__items.qty` on `orders`, or a pin type outside the vocabulary (e.g. `varchar(20)`), is refused
- `max_depth: -1` is refused; unknown keys on SyncTable are still refused (extra='forbid' kept)

Failure examples:
- the SQL-only refusal is put in validate_command only, so `adops run` still accepts `columns:` on a MySQL table
- the dotted-pin check splits on the first `.` but not on `__`, accepting `orders.items.qty` that can never match a column
- pins are stored as written, so a user's `decimal` pin is compared with a `numeric` snapshot and every run reports `price retyped (numeric -> decimal)`

**sql-step-fingerprint-unchanged** (minScore 8) — Adding the new SyncTable fields does not change `canonical_step_json` (Step Fingerprint) of any Step that does not use them, so upgrading adops does not make every deploy rerun every Sync Step. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- A unit test (e.g. in tests/unit/domain/test_branch_environment.py) asserts `canonical_step_json` of a SQL SyncStep with none of the new keys equals a pinned literal JSON string with no `columns`/`rename`/`max_depth`/`child_keys` keys
- Setting one of the new keys on a mongodb table DOES change the fingerprint (so editing a pin reruns that Step)

Failure examples:
- the fields are declared `columns: dict | None = None`, so model_dump emits `"columns": null` and every existing Step's fingerprint changes after upgrade, rerunning all Steps on the next deploy
- the fields are excluded from model_dump like stale_after, so editing a type pin never reruns the Step

**child-table-records-in-validate** (minScore 7) — `adops validate` accepts an accepted-change record whose table is a Child table (`<table>__<list>`) of a mongodb Sync table in that Step, keeps refusing unknown table names, and validate_command.py gains only this thin record branch. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- `adops validate` accepts a record whose table is `orders__items` for a mongodb table `orders`
- It still returns `table: no Sync Step of this Pipeline loads a table with this name` for `orders__nope` on a SQL table and for `customers__items` when the Step loads only `orders`
- The Child-table match uses the document_shape.py helper, so `orders_archive__x` is not treated as a Child of `orders`

Failure examples:
- validate_command matches with `record.table.startswith(table)`, accepting `orders_archive__x` records
- Child-table records are accepted for SQL tables too, so a typo on a MySQL table passes validate

Healer hint: Most likely miss: the new optional SyncTable fields appear as nulls in model_dump and change every SQL Step Fingerprint, so exclude unset/None values from the dump and pin canonical_step_json with a literal test.

</details>

### Phase 4 — Add document shape checks to the Mongo run

Technical ID: `document-run-step` · Sync run · application · medium blast radius

**Goal** — When a Step reads a Mongo Source, the run compares the measured document shape (main and Child tables) with stored snapshots using the document rules, halts before any Warehouse write on a Breaking Change, stores Child-table shapes as their own snapshot rows, honours accepted-change records naming Child tables, and evaluates the Child-table Checks.

**Why** — The run flow today compares SQL column lists with one snapshot per table and runs one fixed set of Checks per table; a Mongo Step needs the mode-aware document rules, separate snapshots for Child tables so messages read 'Breaking Change in orders__items: qty retyped (bigint -> text)', and its own Checks for Child tables. The run logic lives in a new application module so the 1,055-line run_pipeline.py gets only thin hooks and is tested with a fake Sync. The Pipeline settings it reads (normalized pins, max_depth, child_keys) already exist from the previous phase.

**Changes**

- Create src/adops/application/document_step.py: from SourceFacts.document, the stored snapshots for the main table and each Child table (SchemaSnapshotStore rows keyed by table_name such as `orders__items`), the table's mode and the accepted-change records, return the Breaking Changes per table via document_rules; after a successful load, save the new main and Child-table snapshots; evaluate the Child-table Checks
- Add `child_load_facts: Mapping[str, ChildLoadFacts]` (default empty) to SyncResult in ports.py so the Sync can report rows written per Child table
- Add a non-retryable CollectionKindRefusedError (a StepError with fixed text, e.g. 'Pipeline <p>, Step <s>, table <t>: capped collections cannot be synced' / '... view collections can only be synced by Full Refresh') for the reader to raise before reading
- In run_pipeline.py add thin hooks only: when PlannedStep.source is a ResolvedMongo, use document_step for the shape comparison instead of TableShape/find_breaking_changes and for Child-table Checks after the load; BreakingChangeError lists Child tables by their own names; _build_plan (around line 1031) keeps records whose table is a Child table of a step table; source_not_empty still becomes EmptySourceTableError and SourceUnreachableError keeps its existing text and retry
- In accept_schema.py let find_schema_changes and _only_step_with recognise Child-table names so `adops accept-schema` writes records like `orders__items: qty retyped (bigint -> text)`
- Unit tests with a fake Sync that returns DocumentFacts: halt before sync() on each Breaking Change kind, Full Refresh vs Incremental missing-field behaviour, Child snapshot saved and compared, a `numeric` pin compared with a `numeric` snapshot reporting no change, accepted Child record lets the run continue, Child Checks pass/fail, collection-kind error text, and no field value in any message; SQL Steps behave exactly as before

**Files / areas**

- src/adops/application/document_step.py
- src/adops/application/run_pipeline.py
- src/adops/application/ports.py
- src/adops/application/accept_schema.py
- tests/unit/application/ (test_document_step.py, test_run_pipeline.py, test_accept_schema.py)
- src/adops/application/run_pipeline.py (value hop: _build_plan filters records by exact table name today; already in filesAffected)
- src/adops/application/accept_schema.py (value hop: _only_step_with matches exact table names only; already in filesAffected)

**How to verify**

- Mongo Step halts before any write and keeps Child snapshots — A unit test with a stored `orders__items` snapshot `{qty: bigint}` and measured `{qty: text}` gets `Breaking Change in orders__items: qty retyped (bigint -> text)` and the fake Sync's `sync()` call count is 0
- Collection-kind error, Child Checks and retry semantics — A unit test asserts CollectionKindRefusedError text is `Pipeline <p>, Step <s>, table <t>: capped collections cannot be synced` and the RunResult/StepReport marks it not retryable (it is not added to RETRYABLE_ERRORS)
- Mongo run logic lives in document_step.py — `git diff main -- src/adops/application/run_pipeline.py | grep '^+' | wc -l` is small (well under 80 added lines) and the added lines build no Breaking Change messages and no kind verdicts

**Done when** — A run of a Mongo Step (driven by a fake Sync) halts on document Breaking Changes before writing, keeps Child-table snapshots, honours accepted Child-table records, and reports Child-table Check results, and every check under *How to verify* passes its bar.

**Depends on** — Add Mongo table settings to Pipeline files

**Guards**

- g1: every new branch in document_step.py, the run_pipeline hooks and the accept_schema Child-table matching is covered by unit tests (fake Sync for the run)
- g2: ruff clean
- g3: document_step.py, run_pipeline.py, ports.py and accept_schema.py import only stdlib and adops
- g12: no new pytest markers
- g13: no `pragma: no cover`; secrets still reach ops only through PlannedStep's resolved Source

**Rollback** — Child-table snapshot rows written by runs can be removed by table_name from the adops schema snapshot table; no store schema change is made.

<details><summary>Reference — full rubric</summary>

**halt-before-write-and-child-snapshots** (minScore 8) — With a fake Sync returning DocumentFacts, a Mongo Step compares main and Child-table shapes with stored snapshots via document_rules, raises BreakingChangeError naming each table by its own name before `sync()` is called, saves Child-table snapshots as their own rows after a successful load, and honours accepted-change records naming a Child table. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- A unit test with a stored `orders__items` snapshot `{qty: bigint}` and measured `{qty: text}` gets `Breaking Change in orders__items: qty retyped (bigint -> text)` and the fake Sync's `sync()` call count is 0
- A table pinned `price: decimal` (loaded as `numeric`) with a stored snapshot `price: numeric` and measured `numeric` reports no Breaking Change
- After a passing first run the fake snapshot store holds rows for both `orders` and `orders__items`
- An accepted-change record with table `orders__items` lets the run continue and its id is saved with the snapshot; `_build_plan` keeps that record for the Step owning `orders`
- SQL Steps run the existing TableShape/find_breaking_changes path: existing test_run_pipeline tests pass unmodified

Failure examples:
- _build_plan still filters records by `record.table in tables`, so an accepted `orders__items` record is dropped and the run halts again after accept-schema
- Child snapshots are saved before the load, so a failed load leaves a snapshot that hides the change on the next run

**refusal-errors-and-child-checks** (minScore 7) — CollectionKindRefusedError is a non-retryable StepError with fixed text; Child-table Checks are evaluated after load from SyncResult.child_load_facts; existing SourceUnreachableError and EmptySourceTableError texts and retry stay unchanged. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- A unit test asserts CollectionKindRefusedError text is `Pipeline <p>, Step <s>, table <t>: capped collections cannot be synced` and the RunResult/StepReport marks it not retryable (it is not added to RETRYABLE_ERRORS)
- A fake SyncResult with child_load_facts showing rows written 5 vs list items read 6 fails the `rows written equal list items read` Check naming `orders__items`; duplicate or null Child keys fail their Checks
- SyncResult gains `child_load_facts` with an empty default added after `notes`, so `SyncResult(rows, facts)` call sites (e.g. tests/unit/infrastructure/test_dagster_orchestrator.py) still work
- A Mongo Step whose source is unreachable still fails with `Source is unreachable` and is retried

Failure examples:
- CollectionKindRefusedError subclasses SourceUnreachableError for convenience and becomes retried every few minutes by the Server
- Child Checks are evaluated but their failures are not included in the Step's CheckFailedError, so a Child-table row loss passes silently

**thin-run-pipeline-hooks** (minScore 7) — Mongo-specific comparison, snapshot and Check logic lives in application/document_step.py; run_pipeline.py gets only dispatch hooks keyed on `isinstance(source, ResolvedMongo)`. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- `git diff main -- src/adops/application/run_pipeline.py | grep '^+' | wc -l` is small (well under 80 added lines) and the added lines build no Breaking Change messages and no kind verdicts
- document_step.py is covered 100% by tests/unit/application/test_document_step.py using a fake Sync and fake snapshot store, without touching run_pipeline internals

Failure examples:
- the Child-snapshot loop and accepted-record matching are written inline in PlannedStep.run, growing the 1,055-line module and duplicating document_rules logic

Healer hint: Most likely miss: _build_plan and accept_schema still match records by exact table name, so an accepted `orders__items` record is dropped and the run halts again after accept-schema; match Child-table names with the document_shape helper and test the accept-then-rerun path.

</details>

### Phase 5 — Add the Mongo reader for Full Refresh Syncs

Technical ID: `mongo-full-refresh-reader` · Mongo reading · infrastructure · medium blast radius

**Goal** — A Mongo collection listed under a Step's `tables:` with mode full_refresh is read once by our own pymongo reader, flattened, measured for the run's shape decision, and loaded through dlt into the Postgres or DuckDB Warehouse as a main table plus Child tables with our own Child key columns; the test-connection MCP tool reports whether the Mongo Source answers a ping, without the connection string ever reaching a message.

**Why** — dlt (the library adops uses to copy data into the Warehouse) ships no MongoDB reader, so adops feeds documents to dlt itself. The reader must measure the shape before anything is written and then load the very same documents, refuse unsafe collection kinds before reading, and map an unreachable server to the existing retried SourceUnreachableError. The pymongo calls sit behind a small seam so unit tests use in-memory BSON documents instead of a Mongo server, and the connection test's ping reuses the same seam, so this is where the pymongo package is first added.

**Changes**

- Add 'pymongo>=4,<5' to pyproject.toml dependencies (always installed, no optional extra), run `uv lock`, confirm `uv sync --locked`; leave the Server Dockerfile unchanged
- Create src/adops/infrastructure/mongo_source.py as the only pymongo module: a small document-reader seam (ping, collection kind from listCollections, document count, find with filter and sort, close) with a real MongoClient implementation (serverSelectionTimeoutMS=10000); map ServerSelectionTimeoutError, ConnectionFailure and AutoReconnect to SourceUnreachable(table) so the existing 'Pipeline <p>, Step <s>, table <t>: Source is unreachable' error and its retry apply; convert BSON values to document outlines with string type tags (ObjectId -> objectid plus its hex for labels, Decimal128 -> decimal128, datetime -> date, etc.)
- In connection_probe.DriverConnectionProbe.source replace the first phase's fixed False for a ResolvedMongo with a ping through mongo_source.py's client seam (injected client factory for tests), client closed in finally, every exception mapped to False, so test-connection reports whether the Mongo Source answers and never shows the connection string
- Create src/adops/infrastructure/mongo_feed.py: ask for the collection kind first and raise CollectionKindRefusedError per the domain verdict before reading any document; read every document once, flatten through document_shape (rename, pins, max_depth, Child keys), build DocumentFacts (row count, per-column presence, misfits, collisions) for preflight, and keep the documents for this run so sync() loads exactly what preflight measured
- In mongo_feed.py hand dlt a resource with write_disposition replace, max_table_nesting = max_depth, root_key propagation, our Child key columns injected into list items, and explicit column hints from the flattened types and pins so dlt neither coerces a pinned value nor silently creates a variant column before a change is accepted; after an accepted retype, the new type loads into dlt's variant column (e.g. `price__v_text`) and adops never rewrites the old column
- Report rows written per Child table (from dlt's row counts) and Child key duplicate/null counts measured in the Warehouse as SyncResult.child_load_facts
- In dlt_sync.py add only a thin delegation: when the Source is a ResolvedMongo, preflight/sync/make_columns_nullable go to mongo_feed; remove the temporary refusal from the first phase; an Incremental Mongo table is refused with a fixed-reason SyncFailedError (Incremental Mongo Syncs come in a later Planning Horizon); errors still pass through _guarded so no driver text or value escapes
- Amend ADR-0017: the Packaging paragraph says pymongo is an always-installed dependency (no `adops[mongo]` extra, Server image unchanged), and the Collection kinds paragraph says capped collections (and Incremental on views/time-series) are refused when the Sync starts, before any document is read, because `adops validate` stays offline
- Add `type: mongodb` with `connection_string_env` and `database` to the README Source list using a placeholder connection string
- Unit tests with a fake client and in-memory bson.ObjectId/Decimal128/datetime documents against DuckDB and (with ADOPS_TEST_POSTGRES_DSN) Postgres Warehouses: main and Child tables land with expected types, Child rows replaced on a second Full Refresh, pin misfit and collision halt before any write, kind refusals before any find(), unreachable mapping, accepted retype into a variant column, the ping branch (success, failure, close on error), the fixed-reason refusal of an Incremental Mongo table, and a sentinel credential and sentinel field value never in any message

**Files / areas**

- src/adops/infrastructure/mongo_source.py
- src/adops/infrastructure/mongo_feed.py
- src/adops/infrastructure/dlt_sync.py
- src/adops/infrastructure/connection_probe.py
- pyproject.toml
- uv.lock
- docs/adr/0017-mongodb-verified-source-flattened-through-dlt.md
- README.md
- tests/unit/infrastructure/test_mongo_source.py
- tests/unit/infrastructure/test_mongo_feed.py
- tests/unit/infrastructure/test_dlt_sync.py
- tests/unit/infrastructure/test_connection_probe.py
- src/adops/infrastructure/dlt_sync.py (value hop: preflight/sync do not carry DocumentFacts or child_load_facts today; already in filesAffected)

**How to verify**

- Preflight and sync use the same single read — A unit test with a fake client counts find() calls across preflight + sync for a Full Refresh table and asserts exactly 1
- Fixed refusals are not swallowed by _guarded — A unit test of DltSync with a fake capped collection gets CollectionKindRefusedError (not SyncFailedError) with text ending `capped collections cannot be synced`, even though DltSync._guarded only re-raises SourceUnreachable/WarehouseUnreachable/SyncFailedError today
- Main and Child tables land correctly in DuckDB and Postgres — Unit tests against DuckDB (and Postgres when ADOPS_TEST_POSTGRES_DSN is set) with in-memory bson.ObjectId/Decimal128/datetime documents assert column types: `_id` text, Decimal128 field numeric, datetime timestamp, int bigint, double double precision
- pymongo confined to mongo_source.py; ping is safe — `grep -rlnE '^(import|from) (pymongo|bson)' src/adops` lists only src/adops/infrastructure/mongo_source.py
- ADR-0017 and README describe what ships — README's Source list shows a `type: mongodb` block with `connection_string_env` and `database` and a placeholder like `mongodb://user:pass@mongo.example/`

**Done when** — `adops run` on a Mongo Full Refresh Step loads the collection as a main table plus Child tables and test-connection reports whether the Mongo Source answers a ping, proven by unit tests over a fake client and in-memory BSON documents, and every check under *How to verify* passes its bar.

**Depends on** — Add document shape checks to the Mongo run

**Guards**

- g1: all pymongo error branches, the ping branch and every BSON tag branch are covered through the fake client; no Mongo service is added to the unit job
- g2: ruff clean
- g3: application modules are not touched except through existing ports; pymongo appears only in mongo_source.py (connection_probe.py reaches it through the client seam) and dlt stays in infrastructure
- g4: domain receives only string type tags; bson classes never cross into domain
- g5: the ADR amendment and README example use a placeholder like mongodb://user:pass@mongo.example/ with no real host or IP; the pre-commit Identifier Guard runs on commit
- g6: same placeholder rule keeps the CI Identifier Guard green
- g7: dlt_sync.py and connection_probe.py are touched, so the mysql/mariadb/mssql connector jobs are this phase's gate and must stay green
- g10: pyproject.toml and uv.lock change together and `uv sync --locked` is run
- g12: no new pytest markers
- g13: no `pragma: no cover`; the connection string reaches the reader and the ping only through the resolved Source

<details><summary>Reference — full rubric</summary>

**read-once-measure-then-load** (minScore 8) — Each collection is read with exactly one find() per run; sync() loads exactly the documents preflight measured; kind checks happen before any find(). Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- A unit test with a fake client counts find() calls across preflight + sync for a Full Refresh table and asserts exactly 1
- A test inserts a new document into the fake collection between preflight and sync and asserts it is not loaded
- For a capped collection, and for an Incremental table, the fake's find() count is 0 and the error is raised before any Warehouse table exists

Failure examples:
- sync() re-reads the collection with a second find(), so a document with a new type inserted after preflight is loaded unchecked
- the kind check is done after reading documents to build DocumentFacts, so a huge capped collection is fully read before refusal

**refusal-texts-survive-guarded** (minScore 8) — CollectionKindRefusedError and SourceUnreachable from the Mongo reader reach the user with their own text and retry semantics; every other pymongo/dlt error is turned into a fixed-reason SyncFailedError with no driver text. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- A unit test of DltSync with a fake capped collection gets CollectionKindRefusedError (not SyncFailedError) with text ending `capped collections cannot be synced`, even though DltSync._guarded only re-raises SourceUnreachable/WarehouseUnreachable/SyncFailedError today
- Fake client raising ServerSelectionTimeoutError, ConnectionFailure and AutoReconnect each produce `Pipeline <p>, Step <s>, table <t>: Source is unreachable`
- A fake raising OperationFailure whose message holds a sentinel credential and a sentinel field value yields a SyncFailedError containing neither
- An Incremental Mongo table is refused with a fixed-reason SyncFailedError naming the table

Failure examples:
- mongo_feed raises CollectionKindRefusedError inside a call wrapped by `_guarded`, which turns it into the generic 'could not be read' SyncFailedError, losing the capped/view message
- AutoReconnect is not mapped and surfaces as a generic failure that is never retried

**warehouse-load-shape** (minScore 7) — Loading through dlt produces the flattened main table and Child tables with the declared types, our Child key columns, Child rows replaced on a second Full Refresh, and an accepted retype going into dlt's variant column without rewriting the old column. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- Unit tests against DuckDB (and Postgres when ADOPS_TEST_POSTGRES_DSN is set) with in-memory bson.ObjectId/Decimal128/datetime documents assert column types: `_id` text, Decimal128 field numeric, datetime timestamp, int bigint, double double precision
- A second Full Refresh after removing one list item leaves that item absent from `orders__items`
- A `price: decimal` pin (loaded as `numeric`) with value `"abc"` in one document halts before any Warehouse table is created or changed (table row counts unchanged)
- After an accepted `price` retype to text, the new value lands in `price__v_text` and the old `price` column's type is unchanged
- SyncResult.child_load_facts reports rows written per Child table and duplicate/null key counts measured in the Warehouse

Failure examples:
- no column hints are passed, so dlt coerces a `numeric` pin to double or creates `price__v_text` before the change was accepted
- Child tables use dlt's `_dlt_parent_id` only and our fixed-name Child key columns are missing, so `child_keys` has nothing to check

**pymongo-confined-and-ping** (minScore 7) — pymongo/bson are imported only in infrastructure/mongo_source.py; the test-connection ping uses the same client seam with serverSelectionTimeoutMS=10000, closes the client in finally, and maps every exception to False. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- `grep -rlnE '^(import|from) (pymongo|bson)' src/adops` lists only src/adops/infrastructure/mongo_source.py
- Unit tests of DriverConnectionProbe.source with an injected fake client factory cover ping success (True), ping raising (False) and client.close() called in both cases; existing DriverConnectionProbe(project) callers in mcp_server.py and dbt_transform.py are unchanged
- The MCP test-connection reply for an unreachable Mongo Source holds `Source <name> is unreachable` and no sentinel
- pyproject.toml lists `pymongo>=4,<5` in the main dependencies (no extra) and the Server Dockerfile is unchanged in `git diff main`

Failure examples:
- mongo_feed.py imports bson to check isinstance(ObjectId), spreading the driver beyond the seam
- the ping client is created outside the try, so a MongoClient constructor error (bad URI) escapes as an exception whose text includes the URI

**docs-match-behaviour** (minScore 7) — The ADR-0017 amendment and README Source list describe always-installed pymongo, refusal at Sync start (capped; Incremental Mongo deferred), and use only placeholder connection strings. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- README's Source list shows a `type: mongodb` block with `connection_string_env` and `database` and a placeholder like `mongodb://user:pass@mongo.example/`
- ADR-0017 Packaging says pymongo is always installed with no `adops[mongo]` extra, and Collection kinds says capped is refused when the Sync starts, before any document is read
- `uv run python scripts/identifier_guard.py` passes

Failure examples:
- README still says capped collections are refused by `adops validate`, contradicting the shipped behaviour
- README shows `connection_string:` instead of `connection_string_env:`, which the loader refuses

Healer hint: Most likely miss: CollectionKindRefusedError raised inside DltSync._guarded is converted into a generic SyncFailedError, so raise kind refusals before the guarded call or add the error to _guarded's re-raise list, and test the capped text end to end through DltSync.

</details>

### Phase 6 — Test Mongo Sources against MongoDB 8 in CI

Technical ID: `connector-suite-mongodb` · Connector Test Suite · cross-cutting · medium blast radius

**Goal** — The shared Connector Test Suite gains a `mongodb` dialect (ADOPS_TEST_MONGO_DSN, fails never skips) whose module owns its seeding operations, Mongo-only Full Refresh cases (no Incremental or cursor cases) run against a real MongoDB 8, and a new `connector-mongo` CI job runs them, while the mysql/mssql jobs behave identically.

**Why** — Unit tests use fake documents, so only a real MongoDB proves the reader, flattening and error handling work. The connector tests today speak SQL (SQL seeding strings, host/port settings), so each dialect module must own its own seeding and Source description before a document database can join without forking the suite.

**Changes**

- Move seeding into dialect operations: each dialect module exposes create/drop database, create tables, insert rows, delete one row, retype or unset a field, empty a table, its primary key name, expected column types, its adops.yaml Source block and an unreachable Source block; mysql.py and mssql.py implement them with today's exact SQL so their behaviour is unchanged
- Replace raw SQL in shared tests (test_sync.py:20 'DELETE FROM customers WHERE id = 3', drop/retype column cases, host/port breaking in the unreachable test) with dialect calls
- Add tests/connectors/dialects/mongodb.py seeding through pymongo and register 'mongodb' in DIALECTS, DSN_VARIABLES (ADOPS_TEST_MONGO_DSN) and LOCAL_HINTS; the fixture calls pytest.fail when the variable is unset
- Add tests/connectors/test_mongodb_documents.py for Full Refresh cases: nested fields as `a__b` columns, Child tables two levels deep with deeper lists as JSON, Child key columns, removed list item gone after resync, ObjectId/Decimal128/date landing as text/numeric/timestamp, a `decimal` pin (stored as `numeric`) and a pin misfit, a collision resolved by `rename:`, view and time-series allowed on Full Refresh, capped refused before reading, retype halting with `orders__items` named, test-connection and unreachable Source with a sentinel credential
- Add a `connector-mongo` job to ci.yml in the shape of connector-mysql: mongo:8 service with a mongosh ping health-cmd, timeout-minutes 15, `uv sync --locked`, `uv run pytest tests/connectors -k mongodb`, ADOPS_TEST_MONGO_DSN set to a mongodb:// URI for the service; leave the e2e matrix untouched
- Run the mysql, mssql and mongodb connector selections locally (check free disk before pulling containers) and confirm all three CI connector jobs are green

**Files / areas**

- tests/connectors/conftest.py
- tests/connectors/dialects/mysql.py
- tests/connectors/dialects/mssql.py
- tests/connectors/dialects/mongodb.py
- tests/connectors/test_sync.py
- tests/connectors/test_checks_and_breaking_changes.py
- tests/connectors/test_unreachable_and_test_connection.py
- tests/connectors/test_mongodb_documents.py
- .github/workflows/ci.yml

**How to verify**

- mysql and mssql connector runs are unchanged — `uv run pytest tests/connectors -k mysql --collect-only -q` and `-k mssql` list the same test ids on this branch as on main (diff the two outputs)
- mongodb dialect runs only Full Refresh cases and fails without its DSN — `ADOPS_TEST_MONGO_DSN= uv run pytest tests/connectors -k mongodb` fails (not skips) with a message naming ADOPS_TEST_MONGO_DSN and a docker run hint
- Real MongoDB 8 cases cover the reader's promises — Each listed case is its own test function in test_mongodb_documents.py and passes in `uv run pytest tests/connectors -k mongodb` against `mongo:8`
- connector-mongo CI job follows the connector job shape — `git diff main -- .github/workflows/ci.yml` shows only the added connector-mongo job (plus nothing in the e2e job)

**Done when** — A green `connector-mongo` CI job running the mongodb Connector Test Suite cases against MongoDB 8, with the mysql/mssql jobs unchanged and green, and every check under *How to verify* passes its bar.

**Depends on** — Add the Mongo reader for Full Refresh Syncs

**Guards**

- g2: ruff clean over tests/connectors
- g7: the new job follows the existing connector job shape (service container, 15-min timeout, -k mongodb, ADOPS_TEST_MONGO_DSN) and the mysql/mssql jobs stay green with identical behaviour
- g8: 'mongodb' is registered in DIALECTS/DSN_VARIABLES with a module under tests/connectors/dialects/, and the fixture fails, never skips, without its DSN
- g9: the e2e matrix in ci.yml is not edited
- g10: the new job runs `uv sync --locked`
- g12: tests are selected by parametrize id / file name containing 'mongodb'; no new markers are added

**Rollback** — Revert the commit to remove the connector-mongo job and the mongodb dialect; the SQL dialect refactor can be kept since it preserves mysql/mssql behaviour.

<details><summary>Reference — full rubric</summary>

**sql-dialects-unchanged** (minScore 8) — Moving seeding into dialect modules keeps the mysql/mssql test ids and behaviour identical; shared tests contain no raw SQL or host/port manipulation. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- `uv run pytest tests/connectors -k mysql --collect-only -q` and `-k mssql` list the same test ids on this branch as on main (diff the two outputs)
- `grep -nE 'DELETE FROM|ALTER TABLE|DROP |CREATE TABLE' tests/connectors/test_*.py` finds nothing; those statements live in dialects/mysql.py and dialects/mssql.py
- The connector-mysql (both matrix rows) and connector-mssql jobs are green on the PR

Failure examples:
- a mysql/mssql test id changes or disappears because a shared test was split per dialect
- the unreachable test still breaks host/port directly, so it cannot run for mongodb and is silently skipped there

**mongodb-dialect-selection** (minScore 8) — `mongodb` is registered in DIALECTS, DSN_VARIABLES (`ADOPS_TEST_MONGO_DSN`) and LOCAL_HINTS; the fixture calls pytest.fail (never skip) when unset; the shared suite's Incremental/cursor cases are not selected for mongodb. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- `ADOPS_TEST_MONGO_DSN= uv run pytest tests/connectors -k mongodb` fails (not skips) with a message naming ADOPS_TEST_MONGO_DSN and a docker run hint
- `uv run pytest tests/connectors -k mongodb --collect-only -q` lists no test whose id contains `incremental` or `cursor`
- `-k mysql` and `-k mssql` selections collect no mongodb test

Failure examples:
- adding mongodb to DIALECTS makes the parametrized `test_incremental_sync_loads_only_rows_added_since_the_last_run[mongodb]` run and fail with the Incremental refusal
- the mongodb fixture uses pytest.skip, so a CI job with a typo in the DSN variable passes green with zero tests

**mongodb-document-cases** (minScore 7) — tests/connectors/test_mongodb_documents.py proves against a real MongoDB 8 the Full Refresh behaviours: nested `a__b` columns, Child tables two levels deep with deeper lists as JSON, Child key columns, a removed list item gone after resync, ObjectId/Decimal128/date landing as text/numeric/timestamp, a `decimal` pin and a pin misfit, a collision resolved by `rename:`, view and time-series allowed, capped refused before reading, retype halting with `orders__items` named, test-connection and an unreachable Source with a sentinel credential. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- Each listed case is its own test function in test_mongodb_documents.py and passes in `uv run pytest tests/connectors -k mongodb` against `mongo:8`
- The capped test asserts the refusal text and that no Warehouse table for it exists
- The unreachable test asserts the error text and the test-connection reply contain neither the sentinel password nor the full connection string

Failure examples:
- view and time-series collections are created with plain insert_many so they are really normal collections and the kind branch is never exercised
- the retype test asserts only that the run failed, not that `orders__items` and `qty` are named

**ci-connector-mongo-job** (minScore 7) — ci.yml gains a `connector-mongo` job shaped like connector-mysql: mongo:8 service with a mongosh ping health-cmd, timeout-minutes 15, `uv sync --locked`, `uv run pytest tests/connectors -k mongodb`, ADOPS_TEST_MONGO_DSN set; the e2e matrix is untouched. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar.

Pass:
- `git diff main -- .github/workflows/ci.yml` shows only the added connector-mongo job (plus nothing in the e2e job)
- The job uses image `mongo:8`, `timeout-minutes: 15`, and runs `uv run pytest tests/connectors -k mongodb` with ADOPS_TEST_MONGO_DSN set to a `mongodb://` URI for the service
- `gh run view <run-id> --json jobs` for the PR shows connector-mongo with conclusion success and a non-zero number of passed tests in its log

Failure examples:
- the health-cmd uses the legacy `mongo` shell, which mongo:8 does not ship, so the service never turns healthy and the job times out
- the job runs `-k mongo`, which also matches unrelated ids

Healer hint: Most likely miss: adding mongodb to DIALECTS parametrizes the shared Incremental tests for mongodb too, so restrict those tests to SQL dialects (or give mongodb its own fixture) and confirm with `--collect-only -k mongodb`.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| domain Source union | SOURCE_TYPES = ("postgres","mysql","mssql") (environment.py:94) and SourceConnection is a pydantic discriminated union over PostgresConnection/MySqlConnection/MsSqlConnection (environment.py:96-105), all subclasses of _SqlConnection(host, port, database, user, password_env; literal 'password' refused) at environment.py:23-47. Environment.sources: dict[str, SourceConnection] (environment.py:112). The allowed-types error comes from the Discriminator custom_error_message, and domain/loader.py:116-117 strips the union tag using SOURCE_TYPES. | src/adops/domain/environment.py | Add a MongoDbConnection(type: Literal['mongodb'], connection_string_env: SecretReference, database: str) that does NOT inherit _SqlConnection, a Tag('mongodb') branch and 'mongodb' in SOURCE_TYPES. Loader tag-stripping and the 'type must be one of' error then work as they are. It should still refuse a literal connection string, the same way _reject_literal_password does. |
| Pipeline table model | SyncTable (pipeline.py:114-197) has name, mode, primary_key (required, min_length=1), cursor (required for incremental, pipeline.py:141-142), checks, skip_checks and stale_after. There are no columns:, rename: or max_depth fields, and extra='forbid'. SyncStep (pipeline.py:200-208) names its Source only by string, so the Pipeline model cannot know the Source type. applicable_checks() = CHECKS_BY_MODE[mode] (pipeline.py:183-184). required_columns() = (primary_key, cursor) (pipeline.py:189-192). | src/adops/domain/pipeline.py | columns: pins (including dotted child keys like orders__items.qty), rename: and max_depth have to be added to SyncTable. Rules that depend on the Source type (they are allowed only for mongodb; primary_key must be _id or be implied; views and time-series are Full Refresh only) cannot live in SyncTable validators. They belong in a cross-file check next to ensure_sources_defined (loader.py:27-34), which validate and run already call. Decide whether primary_key is fixed to '_id' or may be left out for Mongo. |
| ResolvedConnection / Sync port | ResolvedConnection is SQL-shaped: host, port, database, user, password and kind='postgres' (ports.py:20-37). Sync.preflight(step, source: ResolvedConnection) and sync(step, source, warehouse) take it (ports.py:93-113). ConnectionProbe.source(connection: ResolvedConnection) is at connection_check.py:46-56. PlannedStep.source is a ResolvedConnection (run_pipeline.py:323). _redact replaces only ResolvedConnection.password and then removes URLs with URL_PATTERN `[a-z][a-z0-9+.-]*://\S+` (run_pipeline.py:96, 610-614), which would also catch mongodb:// strings. | src/adops/application/ports.py | Add a ResolvedMongo(connection_string repr-masked, database, kind='mongodb') and widen the Source parameter of Sync, ConnectionProbe.source and PlannedStep.source to a ResolvedSource union. _redact must also mask the Mongo connection string. Application stays stdlib-only (guard g3). |
| secret resolution | secret_references() collects connection.password_env from every Source and Target (secrets.py:56-64). resolve_connection() builds ResolvedConnection from host, port, user and password_env (secrets.py:106-116). Its callers are run_pipeline._build_plan (run_pipeline.py:1020 for sources, 1043 for targets), accept_schema.find_schema_changes (accept_schema.py:83-88) and connection_check._check_source (connection_check.py:99-111). own_environment_env and _reference_names (secrets.py:67-95) depend on secret_references too. | src/adops/application/secrets.py | Give each Source variant a single 'secret reference' accessor, or have secret_references switch on the type. Split resolve_connection into resolve_source (which returns ResolvedConnection \| ResolvedMongo) and keep resolve_connection for Targets and the Warehouse. Update the three callers. Otherwise a Mongo Source crashes with AttributeError on .password_env/.host. |
| places that switch on Source kind | Kind dispatch: SOURCE_ENGINES and source_engine() (dlt_sync.py:154-170) return sqlalchemy Engines for postgres/mysql/mssql/sqlite. DltSync.preflight and sync call source_engine(self._source_kind or source.kind) (dlt_sync.py:220, 234). DriverConnectionProbe.source calls source_engine (connection_probe.py:41-50). tests/connectors/conftest.py:64 seeds through source_engine. DltSync is built without source_kind in environment_warehouse.py:93-99, so production uses source.kind. assistant_access.py:110-132 and warehouse_identity.py look only at the Warehouse and Targets, so a Mongo Source does not affect them. README.md:250-263 lists the Source types. | src/adops/infrastructure/dlt_sync.py | Mongo cannot be one more SOURCE_ENGINES entry because it has no sqlalchemy Engine. Branch at the DltSync level (SQL path vs document path), ideally by moving the Mongo reader and flattener into a new infrastructure module that DltSync delegates to, and add a Mongo branch in DriverConnectionProbe.source. Update the README Source list. |
| dlt_sync preflight / SourceFacts | _source_facts (dlt_sync.py:502-521) reads the column list and types with sa.inspect before anything is loaded, normalizes types with normalize_column_type, and counts rows with SELECT count(*). SourceFacts is (table_exists, columns, column_types, row_count) (checks.py:111-118). PlannedStep calls sync.preflight, then evaluates preflight checks, then builds TableShape(source_facts[t].column_types) and runs _accept_breaking BEFORE sync.sync (run_pipeline.py:337-350). preflight and sync are separate calls and each opens its own source connection. | src/adops/infrastructure/dlt_sync.py | For Mongo, preflight has to read and flatten every document in scope (for Incremental, only documents past the stored cursor, which means reading dlt state during preflight) to produce column_types. The same flattened rows (or an extract package) must then be reused by sync, or the collection is read twice and can change in between. Plan a per-run cache inside DltSync, or extract during preflight and normalize/load during sync. SourceFacts also needs per-Child-table shapes and possibly collection kind and cursor-missing counts. |
| dlt_sync _resource / Incremental cursor | _resource (dlt_sync.py:446-460) uses dlt.sources.sql_database.sql_table with dlt.sources.incremental(table.cursor), write_disposition merge or replace, and primary_key. _load_table (dlt_sync.py:301-327) calls _reach_source, counts rows on Full Refresh, finishes pending loads, rewinds, measures the Warehouse before and after, and runs the pipeline. The rows_loaded value is row_counts[normalized main table] only (dlt_sync.py:327). Backfill rewind (_rewind_cursor/_cursor_start, dlt_sync.py:413-443) uses sa.inspect to find the cursor's Python type. State lives in .adops/dlt/<env> (dlt_sync.py:118-120) with restore_from_destination=True (dlt_sync.py:297). | src/adops/infrastructure/dlt_sync.py | The Mongo path needs a @dlt.resource generator over pymongo with dlt.sources.incremental(cursor) (find {cursor: {$gt: last}} sorted by cursor), merge on _id, and max_table_nesting=max_depth. _cursor_start must stop relying on sa.inspect for Mongo, for example by inferring the type from the stored last_value. Child-table row counts are in row_counts under their own names and must be passed on for the 'rows written equal list items read' Check. _reach_source must have a pymongo equivalent that raises SourceUnreachable(table). |
| Breaking Change computation | find_breaking_changes(previous, current) (schema_snapshot.py:93-106) reports DROPPED for any column missing from current and RETYPED for any type that differs. It skips _dlt_ columns and has no load-mode or partial-presence input. normalize_column_type (schema_snapshot.py:41-60) is a SQL spelling normalizer for Postgres aliases and MySQL widths. Snapshots are stored per (pipeline, source, table_name) (adops_store.py:238-280). BreakingChangeError formats 'Breaking Change in <table>: <col> retyped (a -> b)' (run_pipeline.py:190-207). | src/adops/domain/schema_snapshot.py | Document rules (a missing field counts only on Full Refresh, a partial field never counts, a whole missing Child table on Full Refresh counts as all its columns dropped, a pin misfit counts, a column collision counts) need either a new pure domain function that takes the mode and per-field presence, or a mode parameter on find_breaking_changes. The SQL path must stay unchanged. Mongo types need a stable flattened-type vocabulary (text, bigint, double, decimal, timestamp, boolean, json) that passes through normalize_column_type unchanged. Child tables either get their own snapshot rows (table_name 'orders__items') or are folded into the parent's shape. That choice also decides how records naming 'orders__items' match. |
| dlt variant columns vs pre-load shape | ADR-0017:9 expects dlt to create price__v_text on a retype and the Sync to report it as 'price retyped'. The existing flow halts on the preflight shape, before dlt ever infers types, so a variant column is only created after the change has been accepted. _drop_not_null/make_columns_nullable (dlt_sync.py:634-656) is the only post-acceptance Warehouse change. | src/adops/application/run_pipeline.py | Our own flattener has to compute types (with pins applied) before dlt sees the rows. Pass dlt explicit column hints for pinned and known types so dlt does not silently create variants or coerce. After a retype has been accepted, decide whether dlt's variant column is what gets loaded, as the ADR says. |
| built-in Checks per table | CHECKS_BY_MODE (checks.py:51-68) gives each table SOURCE_TABLES_EXIST, SOURCE_NOT_EMPTY, PRIMARY_KEY_UNIQUE and PRIMARY_KEY_NOT_NULL, plus ROW_COUNT_MATCHES on Full Refresh or NO_ROW_LOSS and CURSOR_NOT_BACKWARDS on Incremental, plus VOLUME_ANOMALY. Preflight checks come from _PREFLIGHT_RULES (checks.py:247-265). Load checks come from evaluate_load_checks over LoadFacts (checks.py:163-171). _raise_if_only_empty_tables turns source_not_empty into EmptySourceTableError (run_pipeline.py:617-620). Checks run only for tables in step.tables (run_pipeline.py:340, 354-358). Child tables are not modelled anywhere. | src/adops/domain/checks.py | Child-table checks need a new pure entry point, for example evaluate_child_table_checks(child, ChildLoadFacts) with child unique key, not empty, and rows written equal list items read. Do not reuse CHECKS_BY_MODE, which would wrongly add no_row_loss and row_count_matches. The cursor-field-missing Check needs a new CheckName (for example cursor_field_present), only in a Mongo-specific applicable set so the SQL tables' skip_checks validation (pipeline.py:161-181) does not change, and a SourceFacts count fed by countDocuments({cursor: {$exists: false}}). |
| accepted-change records for Child tables | validate cross-checks that a record's table is in step.tables (validate_command.py:137-145), and _build_plan keeps only records whose table is in step.tables (run_pipeline.py:1031). | src/adops/interface/validate_command.py | Both places must also recognize Child table names (orders__items) for Mongo Sync tables. Otherwise ADR-0017:19 records ('orders__items: qty retyped …') are refused by validate and ignored at run time. |
| connection_probe test-connection | DriverConnectionProbe.source (connection_probe.py:41-50) opens and disposes a sqlalchemy engine from source_engine and returns False on any exception. connection_check._check_source (connection_check.py:99-111) resolves password_env and reports 'Source <name> is unreachable'. The MCP tool test_connection (mcp_server.py:480-494) goes through environment_connection_check. No list-tables or add-source MCP tools exist. | src/adops/infrastructure/connection_probe.py | Add a pymongo ping branch (MongoClient(conn_str, serverSelectionTimeoutMS≈10000).admin.command('ping'), closed in finally, all exceptions mapped to False) and make _check_source resolve the Mongo secret. No new MCP tool is needed. |
| conflict: adops validate is offline | validate's docstring says 'Check adops.yaml and Pipelines without connecting to anything' (validate_command.py:43). validate_project only parses files and checks names, dbt project files and records (validate_command.py:62-87). There is no --env option and no Source access anywhere in validate. | src/adops/interface/validate_command.py | ADR-0017:21 ('capped collections are refused by adops validate') cannot be met without validate gaining an online mode. Choose one: refuse capped collections at Sync start, during preflight before any read (a fallback the analysis already allows), or add an opt-in online validate. The plan must record this as a decision, not assume validate can reach a Source. |
| conflict: SourceUnreachableError wording | SourceUnreachableError reads 'Pipeline <p>, Step <s>, table <t>: Source is unreachable' (run_pipeline.py:143-146). Only the test-connection result reads 'Source <name> is unreachable', and the connector test asserts the former (tests/connectors/test_unreachable_and_test_connection.py:40). | src/adops/application/run_pipeline.py | Success criterion (9) should reuse the existing SourceUnreachableError text, which is already retried through RETRYABLE_ERRORS (run_pipeline.py:157), rather than introduce new wording. 'Source <name> is unreachable' applies only to test-connection. |
| Connector Test Suite shape | conftest.py (181 lines) is SQL-shaped throughout. DIALECTS and DSN_VARIABLES cover only mysql and mssql (conftest.py:28-29). _admin_connection parses the DSN into a ResolvedConnection with host, port and user (conftest.py:51-60). Seeding runs SQL through source_engine (conftest.py:63-70). SourceDatabase.execute takes SQL strings. ConnectorProject.settings_text writes host, port, user and password_env (conftest.py:117-136). The Warehouse is DuckDB only (conftest.py:110-111, 142-146). Dialect modules (mysql.py 41 lines, mssql.py 45 lines) return SQL strings from create_database, drop_database, create_tables, insert_orders, drop_column, retype_column and truncate, plus INTEGER_TYPE and RETYPED_TYPE. The test files use raw SQL in places (test_sync.py:20 'DELETE FROM customers WHERE id = 3'), primary_key 'id', and SQL-only ideas such as drop_column and retype_column (test_checks_and_breaking_changes.py:45-67) and changing host/port to break the connection (test_unreachable_and_test_connection.py:22-23, 50). | tests/connectors/conftest.py | A mongodb dialect needs (a) the dialect module to own seeding operations rather than return SQL strings: create/drop database, insert documents, delete one document, set a field to a new type, unset a field, empty a collection; (b) the dialect to own how a Source is described and broken (its settings block and an unreachable connection string); (c) primary_key '_id' and the expected column types to come from the dialect; (d) test_sync.py:20 to become a dialect call. Keep mysql/mssql behaviour identical. Mongo-only cases (Child tables, pins, collisions, views, time-series, capped) may go in a separate test file selected by -k mongodb. Note that the existing suite runs only on DuckDB, so the analysis risk about running each case against both Warehouse kinds 'as SQL dialects do' is wrong: the SQL dialects do not. |
| CI connector jobs | connector-mysql (ci.yml:101-138; matrix mysql:8.4 and mariadb:11.4; -k mysql; ADOPS_TEST_MYSQL_DSN) and connector-mssql (ci.yml:140-166; -k mssql). Both have timeout-minutes: 15, a service container with health-cmd, uv sync --locked, and no path filters (on: pull_request and push to main, ci.yml:3-6). The unit job has only a Postgres service (ci.yml:14-40). | .github/workflows/ci.yml | Add a connector-mongo job in the same shape: mongo:8 service with a health-cmd such as mongosh --eval 'db.adminCommand("ping")', timeout-minutes 15, run uv run pytest tests/connectors -k mongodb, env ADOPS_TEST_MONGO_DSN (mongodb://… URI). The -k mysql/mssql selections stay isolated as long as the new parametrize id is 'mongodb'. |
| dlt nested tables support | The installed dlt is 1.32.0 (uv.lock:899-900). It supports max_table_nesting on resource and source (dlt/extract/decorators.py:104,163,185). The relational normalizer produces Child tables named <parent>__<field> with _dlt_parent_id, _dlt_list_idx and _dlt_root_id (dlt/common/normalizers/json/relational.py:61-65, 199-200). SQL merge deletes and reinserts nested-table rows by the propagated root_key, removing all Child rows of re-merged parents (dlt/destinations/sql_jobs.py:748-811). dlt/sources contains no mongodb source (only filesystem, helpers, rest_api, sql_database), which matches ADR-0017:7. | uv.lock | Replace-on-resync for Child tables can rely on dlt's merge with root_key propagation (the resource needs root_key/merge hints). dlt's native Child key is a dlt row hash plus _dlt_list_idx, not parent _id plus position, so the ADR key ('parent _id + position, or a named key') needs our own columns (for example a parent _id column and list position) or an agreed reinterpretation. _dlt_ columns are already ignored by snapshots (schema_snapshot.py:97) and by preflight (dlt_sync.py:511). |
| needs: pymongo dependency | missing: pymongo is not in pyproject.toml dependencies (pyproject.toml dependencies list ends at the opentelemetry entries, with no optional-dependencies section) and is not in uv.lock at all, neither directly nor transitively. It is not installed in .venv either. | pyproject.toml | An early phase must add 'pymongo>=4,<5' (dnspython comes with it) to pyproject.toml and regenerate uv.lock together (guard g10), and amend ADR-0017:29 (the 'optional extra adops[mongo]' line) to say always-installed, per the h27 decision (decisions.md:204). |
| needs: unit-test path for the pymongo reader | missing: unit tests for dlt_sync use a sqlite Source (tests/unit/infrastructure/test_dlt_sync.py:3, 89-129; source_kind='sqlite') and Postgres or DuckDB Warehouses. No Mongo fake, mongomock or Mongo service exists in the unit job. | tests/unit/infrastructure/test_dlt_sync.py | 100% line and branch coverage (guard g1) needs the pymongo boundary to sit behind a small seam, such as a document-reader callable or protocol. Unit tests then feed in-memory BSON-typed documents (bson.ObjectId and Decimal128 come with pymongo) without a server. Keep the pymongo-only calls (connect, ping, collection kind, countDocuments) in one thin module covered by fakes. Do not add a Mongo service to the unit job. |
| needs: decision on how child-table shapes are stored | unknown: no existing concept. SchemaSnapshotStore keys one shape per (pipeline, source, table) (ports.py:160-182, adops_store.py:238-280), and PlannedStep builds shapes only for step.tables (run_pipeline.py:344-347). | src/adops/application/ports.py | Settle this in planning: either each Child table is a separate snapshot table_name (orders__items), which makes breaking messages read 'Breaking Change in orders__items: qty retyped' as ADR-0017:19 expects, or one parent shape uses dotted keys. The first fits the existing store and record format. |
| needs: domain flattening and type rules | missing: there is no flattening, pin, rename, collision or document Breaking Change code in src/adops/domain. Earlier discovery recorded 'No PyAirbyte or Mongo code in src/' (docs/roadmaps/agentic-dataops/discoveries.md:70). | src/adops/domain/schema_snapshot.py | Plan a pure domain module that covers: flattened column naming (a__b), the BSON-kind-to-Warehouse-type map (ObjectId→text, Decimal128→decimal, datetime→timestamp), pin-fit verdicts, name-collision detection (run on our own names before dlt's snake_case NamingConvention, dlt_sync.py:41), and the document Breaking Change rules. Infrastructure only measures facts (h1 rule). |
| needs: collection-kind facts | missing: SourceFacts has no collection kind (checks.py:111-118). No code reads Mongo listCollections options (type view/timeseries, options.capped). | src/adops/domain/checks.py | Add a collection-kind fact measured in preflight, plus a pure rule: a view or time-series collection with Incremental mode is refused, and a capped collection is refused. Given that validate is offline, this runs at Sync start before any read. |
| needs: Mongo backfill rewind | present but SQL-only: adops backfill builds a SyncRewind (backfill_command.py:56-57) and then CursorRewind (environment_warehouse.py:98). _cursor_start uses sa.inspect(engine).get_columns (dlt_sync.py:433-443). | src/adops/infrastructure/dlt_sync.py | Success criterion (2) requires backfill to rewind a Mongo cursor. The Mongo path needs its own cursor-type check (date vs datetime vs other), for example from the type of the saved last_value or by sampling one document. |
| folder sizes and file lengths | Python files per folder: src/adops/infrastructure 22 (including __init__), src/adops/domain 22, src/adops/application 12, tests/unit/infrastructure 22 test files (plus the adops_store/ subdir), tests/connectors 4 (plus dialects/ with 2). Line counts: dlt_sync.py 656, environment.py 146, pipeline.py 262, schema_snapshot.py 106, ports.py 440, connection_probe.py 71, checks.py 438, run_pipeline.py 1055, test_dlt_sync.py 1742. |  | dlt_sync.py is already 656 lines, so put the Mongo reader and flattener feed in new infrastructure modules (for example mongo_source.py) rather than growing dlt_sync.py. Put the document rules in a new domain module rather than extending pipeline.py or checks.py further. run_pipeline.py (1055 lines) should get only thin hooks. |
| guard g3/g4: purity | application must import only stdlib (no os/sys/io etc.) and its own package; domain may also import pydantic and yaml. bson/pymongo types are third-party. | tests/unit/domain/test_domain_purity.py | The domain flattening and type rules must work on plain Python type tags (strings), not bson.ObjectId or Decimal128 classes. Infrastructure converts BSON values into neutral kind tags before calling domain rules. |
| guard g1/g13: coverage, no pragma | fail_under=100 with branch coverage over the adops package (pyproject.toml:83-87). No pragma: no cover except TYPE_CHECKING. | pyproject.toml | Every pymongo error branch (unreachable, server selection timeout, auth failure) and every BSON type branch needs a unit test through fakes. Phases that add a reader must include those tests in the same phase. |
| guard g7/g8: connector suite contract | Each dialect's fixture calls pytest.fail when its DSN variable is unset (conftest.py:43-48), and connector CI jobs select tests with -k <dialect>. dlt_sync.py changes are exercised by the mysql/mariadb/mssql jobs (discoveries.md:53). | tests/connectors/conftest.py | Register 'mongodb' in DIALECTS, DSN_VARIABLES (ADOPS_TEST_MONGO_DSN) and LOCAL_HINTS, and keep its failure-not-skip behaviour. Any dlt_sync.py refactor must keep the SQL connector jobs green, so treat them as a gate for the phase that splits dlt_sync. |
| guard g5/g6: identifier guard on ADR amendment | Staged docs/** and *.md are scanned for IPs, hostnames, account ids and .env values. | .githooks/pre-commit | The ADR-0017 packaging amendment and any README Mongo example must use placeholder connection strings (no real hosts or IPs). The README Source list (README.md:250-263) should gain type: mongodb with connection_string_env. |
| guard g12: strict markers / testpaths | testpaths are tests/unit and tests/e2e only, --strict-markers is on, and tests/connectors runs only when named. | pyproject.toml | Mongo connector tests must not add new pytest markers. Select them by parametrize id (-k mongodb), as mysql and mssql are. |
| redaction of the connection string | present: URL_PATTERN masks any scheme:// token in StepError text (run_pipeline.py:96, 614). DltSync._guarded drops driver text entirely, raising a fixed-reason SyncFailedError (dlt_sync.py:267-281). The dlt logger is silenced (dlt_sync.py:52-64). | src/adops/infrastructure/dlt_sync.py | Mongo errors flowing through _guarded are already free of values. New messages (pin misfit, collision, cursor-missing count) must be built from fixed text plus field names plus ObjectId _id or 'document #N' only. Add tests with a sentinel credential in the URI, like the SENTINEL_PASSWORD pattern in tests/connectors/test_unreachable_and_test_connection.py:10-19. |
| Skill/template text | No template Skill names Source types (grep for mysql/mssql/mongo under src/adops/templates finds nothing). Skills only call mcp__adops__test_connection. | src/adops/templates/plain/.claude/skills/adops-setup/SKILL.md | No template changes are required for this horizon, which keeps guard g11 (wheel template listing) untouched. 'Same Assistant tools as Postgres' is met by test-connection reporting alone. |

## Repo guards this plan works under

| Id | Enforces | Fires | Defined in | Phases |
|---|---|---|---|---|
| g1 | Unit tests must reach 100% line and branch coverage of the adops package (fail_under=100, branch=true; only 'if TYPE_CHECKING:' excluded); Postgres module tests need ADOPS_TEST_POSTGRES_DSN. | on pull request and push to main | pyproject.toml [tool.coverage] + .github/workflows/ci.yml (unit job) | Add the mongodb Source type to adops.yaml; Add pure rules for flattening Mongo documents; Add Mongo table settings to Pipeline files; Add document shape checks to the Mongo run; Add the Mongo reader for Full Refresh Syncs |
| g2 | ruff check must pass with rules E,F,W,I,B,UP, line-length 100, target py312. | on pull request and push to main | .github/workflows/ci.yml (unit job) + pyproject.toml [tool.ruff] | Add the mongodb Source type to adops.yaml; Add pure rules for flattening Mongo documents; Add Mongo table settings to Pipeline files; Add document shape checks to the Mongo run; Add the Mongo reader for Full Refresh Syncs; Test Mongo Sources against MongoDB 8 in CI |
| g3 | src/adops/application/*.py may not import os, sys, io, pathlib, subprocess, socket, sqlite3 or any third-party package (AST scan). | on unit test run (CI unit job) | tests/unit/application/test_application_purity.py | Add the mongodb Source type to adops.yaml; Add document shape checks to the Mongo run; Add the Mongo reader for Full Refresh Syncs |
| g4 | src/adops/domain may import only stdlib (not os, sys, io, pathlib, random, time, subprocess, socket, sqlite3), pydantic, yaml and itself — so pymongo/dlt must stay in infrastructure. | on unit test run (CI unit job) | tests/unit/domain/test_domain_purity.py | Add the mongodb Source type to adops.yaml; Add pure rules for flattening Mongo documents; Add Mongo table settings to Pipeline files; Add the Mongo reader for Full Refresh Syncs |
| g5 | Staged docs/** (md+json) and *.md files may not contain IPs, EC2/compute hostnames, 12-digit account ids or values from local git-ignored .env files. | pre-commit | .githooks/pre-commit (core.hooksPath=.githooks) -> scripts/identifier_guard.py | Add the Mongo reader for Full Refresh Syncs |
| g6 | Same Identifier Guard over every tracked file in scope (no hostnames/IPs/account ids in committed docs). | on pull request and push to main | .github/workflows/ci.yml (unit job, Identifier Guard step) | Add the Mongo reader for Full Refresh Syncs |
| g7 | Each SQL Source dialect runs the shared Connector Test Suite against a real database service in its own job (15-min timeout), selected by -k <dialect> and a ADOPS_TEST_<DIALECT>_DSN env var; a new Mongo job would follow this shape. | on pull request and push to main | .github/workflows/ci.yml (connector-mysql, connector-mssql jobs) | Add the mongodb Source type to adops.yaml; Add the Mongo reader for Full Refresh Syncs; Test Mongo Sources against MongoDB 8 in CI |
| g8 | The dialect fixture pytest.fail()s (never skips) when its ADOPS_TEST_<DIALECT>_DSN is unset; dialects are registered in DIALECTS/DSN_VARIABLES with a module under tests/connectors/dialects/. | on connector test run | tests/connectors/conftest.py | Test Mongo Sources against MongoDB 8 in CI |
| g9 | Docker demo e2e runs as 2 matrix jobs ('sync and Server on DuckDB', 'Server on Postgres'), each timeout-minutes 20; h27 decided new Sources leave this matrix untouched. | on pull request and push to main | .github/workflows/ci.yml (e2e matrix) | Test Mongo Sources against MongoDB 8 in CI |
| g10 | uv sync --locked must succeed, so any new runtime dependency (e.g. pymongo) must be added to pyproject.toml and uv.lock together. | on pull request and push to main | .github/workflows/ci.yml (all jobs) | Add the Mongo reader for Full Refresh Syncs; Test Mongo Sources against MongoDB 8 in CI |
| g11 | The built wheel must contain every listed demo/plain/server/github template file. | on pull request and push to main | .github/workflows/ci.yml (unit job, wheel listing step) | — |
| g12 | --strict-markers: only the registered 'e2e' marker may be used; testpaths are tests/unit and tests/e2e (tests/connectors runs only when named). | on any pytest run | pyproject.toml [tool.pytest.ini_options] | Add the mongodb Source type to adops.yaml; Add pure rules for flattening Mongo documents; Add Mongo table settings to Pipeline files; Add document shape checks to the Mongo run; Add the Mongo reader for Full Refresh Syncs; Test Mongo Sources against MongoDB 8 in CI |
| g13 | No 'pragma: no cover' except TYPE_CHECKING; secrets reach Dagster ops only by closure, never run config. | on review/grade | docs/roadmaps/agentic-dataops/decisions.md (h1) | Add the mongodb Source type to adops.yaml; Add pure rules for flattening Mongo documents; Add Mongo table settings to Pipeline files; Add document shape checks to the Mongo run; Add the Mongo reader for Full Refresh Syncs |

## Out of Scope

- ADR-0018 Heavy reads (size-bound `heavy:` approval, validate failing unapproved heavy tables, batched hidden-copy writes, DuckDB staging file, free-space check, one heavy read per Server, `max_docs_per_second`, Branch 100,000-row slice). It applies to every Source and none of it exists yet, so it needs its own horizon
- The wide-field shape guard (more than 200 new columns per run / more than 1,000 columns on a first run) and the `wide:` approval with validate's 1,600-column cap: user deferred it to a later horizon
- Assistant discovery sampling (whole collection under 100,000 docs or a 500/500/1,000 spread sample, field frequency, shape-over-time, pin suggestions): user deferred it; the Sync itself is the real shape check
- Cursor-index warning in `adops validate --env` and in the Assistant: user deferred it; this horizon's cursor Check simply counts
- CDC through change streams (would need a replica set in CI; ADR-0017 defers it)
- Reverse Sync into MongoDB and Mongo as a Warehouse: ADR-0017 makes Mongo Source-only
- Any promise for MongoDB Atlas or versions older than 8: ADR-0017 verifies MongoDB 8 only
- Demo Project / `adops init --demo` changes and the Docker e2e matrix: the demo stays Postgres-only and h27 decided new Sources leave the e2e matrix untouched
- An `adops[mongo]` optional extra and any Server Dockerfile change: user chose an always-installed dependency per the h27 precedent
- AWS trial and a PyPI release: user's proof bar is the unit gate plus the connector CI job only
- Other NoSQL or REST/PyAirbyte Community Sources and Oracle: deferred by h27, and a separate MAP item
- New MCP tools such as list-tables or add-source: none exist today for any Source, and adding them is not part of the core Source
- Online `adops validate --env` collection-kind / capped check — fails YAGNI gate 1 (user constraint: validate stays offline; capped refusal runs at Sync start instead)
- A separate document Sync port beside the existing Sync port — fails gate 3 (speculative abstraction: the widened ResolvedSource on the one Sync port carries a document Source)
- Adding a MongoDB service to the unit test job — fails gate 4 (ceremony: the pymongo seam plus in-memory BSON documents already reach 100% coverage)
- Running the Connector Test Suite against a Postgres Warehouse as well as DuckDB — fails gate 1 (the SQL dialects run DuckDB only; nothing asked for it)
- Storing nested Child-table shapes inside the parent's snapshot row (dotted keys) — fails gate 3 (Child tables as their own snapshot rows fit the existing store and record format)
- add-source / list-tables MCP tools and Skill template text naming mongodb — fails gate 2 (no such tools exist for any Source; test-connection reporting alone is the agreed Assistant scope)
- A docs-only phase for README/playbook Mongo guidance — bookkeeping, not a phase; the README Source list is updated inside mongo-full-refresh-reader
- Generic Child-table support for SQL JSON columns — fails gate 1 (not asked; Child tables are a Mongo-only concept here)
- mongo-incremental-backfill: Incremental Mongo Syncs (find past stored cursor, merge on _id replacing Child rows), cursor-field Check (CheckName, skip allowance, countDocuments, verdict, run hook), backfill rewind from stored last value, Incremental connector cases — held for the next Planning Horizon to keep this one small and reviewable

## Success Criteria

- Done when ALL hold: (1) adops.yaml accepts a `type: mongodb` Source with exactly one Secret Reference holding the whole connection string plus `database:`, and loading refuses bad Source config with a clean, allowed-types error; (2) a Mongo collection syncs by Full Refresh only into the Postgres or DuckDB Warehouse, and an Incremental Mongo table is refused with a fixed reason (Incremental Mongo Syncs, the cursor field rule, `adops backfill` rewind and the cursor-field-missing Check are deferred to the next Planning Horizon); (3) nested fields land as `a__b` columns and lists as Child tables two levels deep by default (per-table `max_depth`; deeper lists stay JSON), Child rows are keyed by parent `_id` + list position or by a named key, and a parent's Child rows are replaced when the collection is synced again; (4) the shape is measured by reading and flattening the documents, then compared with the baseline, and the Sync halts before any Warehouse write on a Breaking Change: a new type always counts, a missing field counts on Full Refresh, and a field present in only some documents never counts; a retyped field is reported as `<field> retyped (<old> -> <new>)`, including Child-table fields named `orders__items: …`; (5) ObjectId loads as text, Decimal128 as numeric and dates as timestamp (the spellings schema_snapshot.normalize_column_type keeps); `columns:` pins (including `orders__items.qty`) accept the user-facing aliases (decimal, timestamp, bool …) normalized through normalize_column_type before comparison, an unknown type such as varchar(20) is refused, a value that does not fit its pin stops the Sync as a Breaking Change, and two field names that map to one column stop the Sync before writing unless `rename:` resolves them; (6) main tables get the built-in Full Refresh Checks, including source_not_empty -> EmptySourceTableError. Child tables get only unique key, not empty and 'rows written equal list items read', not 'no row loss' or 'row count matches the Source'. Schema snapshots and volume_anomaly apply as for any Sync table; (7) views and time-series collections are allowed with Full Refresh, and capped collections are refused at Sync start before any document is read; (8) no Check, Breaking Change or error message shows a field value, and a document is named by its `_id` only when that is an ObjectId, otherwise as 'document #N in this run'; (9) an unreachable Mongo raises the existing SourceUnreachableError ('Pipeline <p>, Step <s>, table <t>: Source is unreachable', retried), and the test-connection MCP tool reports 'Source <name> is unreachable' for the Mongo Source, never showing the connection string; (10) pymongo is an always-installed runtime dependency in pyproject.toml and uv.lock (`uv sync --locked` passes), the Server Dockerfile is unchanged, and ADR-0017's packaging paragraph is amended to say so; (11) unit tests keep 100% line and branch coverage with no new `pragma: no cover`, ruff passes, and the domain/application purity guards pass (no pymongo/dlt outside infrastructure); (12) the shared Connector Test Suite (tests/connectors) gains a mongodb dialect whose Full Refresh cases pass against MongoDB 8 in a new `connector-mongo` CI job (fails, never skips, without its DSN variable), while the mysql/mssql connector jobs and the Docker e2e matrix stay green and untouched.
- Add the mongodb Source type to adops.yaml: A `type: mongodb` Source loads from adops.yaml and resolves through every Source caller without ever showing its connection string
- Add pure rules for flattening Mongo documents: The pure document rules in src/adops/domain/document_shape.py and document_rules.py, fully unit-tested
- Add Mongo table settings to Pipeline files: Pipeline files accept Mongo table settings with type pins normalized to the Warehouse spelling, refuse them for SQL Sources, and `adops validate` accepts accepted-change records naming a Child table of a mongodb Sync table
- Add document shape checks to the Mongo run: A run of a Mongo Step (driven by a fake Sync) halts on document Breaking Changes before writing, keeps Child-table snapshots, honours accepted Child-table records, and reports Child-table Check results
- Add the Mongo reader for Full Refresh Syncs: `adops run` on a Mongo Full Refresh Step loads the collection as a main table plus Child tables and test-connection reports whether the Mongo Source answers a ping, proven by unit tests over a fake client and in-memory BSON documents
- Test Mongo Sources against MongoDB 8 in CI: A green `connector-mongo` CI job running the mongodb Connector Test Suite cases against MongoDB 8, with the mysql/mssql jobs unchanged and green

## Alignment Preview

First preview (5 phases, real-MongoDB CI test deferred by the size cut) raised 4 concerns:
- With Incremental Syncs and the MongoDB 8 connector CI job both deferred, this horizon cannot meet two of its own success items: (2), Incremental plus backfill, and (12), the connector job against MongoDB 8. Item (12) is half of the proof bar you confirmed, so as planned the Mongo code would be proven only against fake in-memory documents and never against a real MongoDB. *Fix:* Keep the connector-mongo CI job in this horizon and defer only Incremental. Free the slot by folding the small 'Mongo table settings' phase into the run-step phase, and narrow the success definition to Full Refresh plus the real-MongoDB proof.
- Phases 2 to 4 build the cursor-field Check, its skip setting and its run-time evaluation, but the Full Refresh reader phase refuses every Incremental Mongo table. The Check could never run in this horizon and would only be tested through fakes. *Fix:* Move the cursor-field Check (its CheckName, the skip_checks allowance, the verdict and the run hook) into the deferred Incremental phase, so it ships together with the reader that feeds it.
- Success item (7) says `adops validate` refuses capped collections, but validate never connects to anything. The plan quietly moves that refusal to the start of the Sync and rewrites ADR-0017 to match, without asking you first. *Fix:* Confirm that a refusal at Sync start, before any document is read, is acceptable, and reword success item (7) to say so. Otherwise add an opt-in online validate as its own decision.
- The final reader phase is much heavier than the others. In one phase it adds the pymongo dependency and lock-file change, two new modules, the connection-test ping, the dlt wiring (Child-table nesting, our own Child key columns, type hints and variant columns after an accepted retype), the ADR and README edits, and tests on both DuckDB and Postgres. It is also the first point where any of the dlt nesting assumptions meet real code. *Fix:* Move the pymongo dependency, the reader module with BSON-to-type-tag conversion and the connection-test ping into the first phase, which already touches connection_probe.py. That leaves the last phase to cover only measuring the documents and loading them through dlt.

User redirected once (1 of 2 rounds): keep the connector-mongo CI job, defer Incremental and the cursor-field Check, fold table settings into the run-step phase. Revised preview accepted.

## Quality Gate

- Path: full; one gate iteration; no verification call (both blockers' quotes resolved and were self-evident).
- blockers: 2 raised, 0 discarded on evidence, 0 downgraded, 2 confirmed.
- Healed: success-coverage (successCriteria[0] and successDefinition narrowed to Full Refresh; capped refusal at Sync start; existing SourceUnreachableError wording); phase-blast-radius + ddd-boundaries (user approved splitting the settings/run phase back into `mongo-table-settings` (domain) and `document-run-step` (application) — 6 phases); testable-rubrics (type vocabulary aligned to normalize_column_type spellings, `decimal` pins accepted as alias).
- Accepted debt (minor): resources-gathered — mongo:8 image and pymongo package are not listed as required materials (both public, acquired by CI service / `uv lock`); respects-repo-guards — phase 5 should unit-test the real MongoClient class by monkeypatching pymongo.MongoClient so g1 coverage holds without a Mongo service; phase 1 lists 16 files after Stage 4 added 7 caller files (annotated).
- Verdict: passed after heal (critic not re-run, by design).

## Cost

Agent calls: 11 against a stated budget of 9–11 (memory brief, Stage 1, Discovery, Stage 3, 1 patch, preview concerns, Stage 3 redirect re-run, Stage 3.5, Stage 4, critic, healer). The redirect re-run used the patch slot's headroom; no stage overran.

## Full analysis

- Objective: Add the core MongoDB Source (`type: mongodb`, Source-only, per ADR-0017) so that a collection listed under a Pipeline's `tables:` is read by our own pymongo reader, flattened through dlt into the Postgres or DuckDB Warehouse as a main table plus Child tables, guarded by the same Breaking Change rules and built-in Checks as every other Sync table, and proven by the shared Connector Test Suite against MongoDB 8 in its own CI job. This is this horizon's slice of the vision's Verified Sources criterion (10).
- Success definition: Done when ALL hold: (1) adops.yaml accepts a `type: mongodb` Source with exactly one Secret Reference holding the whole connection string plus `database:`, and loading refuses bad Source config with a clean, allowed-types error; (2) a Mongo collection syncs by Full Refresh only into the Postgres or DuckDB Warehouse, and an Incremental Mongo table is refused with a fixed reason (Incremental Mongo Syncs, the cursor field rule, `adops backfill` rewind and the cursor-field-missing Check are deferred to the next Planning Horizon); (3) nested fields land as `a__b` columns and lists as Child tables two levels deep by default (per-table `max_depth`; deeper lists stay JSON), Child rows are keyed by parent `_id` + list position or by a named key, and a parent's Child rows are replaced when the collection is synced again; (4) the shape is measured by reading and flattening the documents, then compared with the baseline, and the Sync halts before any Warehouse write on a Breaking Change: a new type always counts, a missing field counts on Full Refresh, and a field present in only some documents never counts; a retyped field is reported as `<field> retyped (<old> -> <new>)`, including Child-table fields named `orders__items: …`; (5) ObjectId loads as text, Decimal128 as numeric and dates as timestamp (the spellings schema_snapshot.normalize_column_type keeps); `columns:` pins (including `orders__items.qty`) accept the user-facing aliases (decimal, timestamp, bool …) normalized through normalize_column_type before comparison, an unknown type such as varchar(20) is refused, a value that does not fit its pin stops the Sync as a Breaking Change, and two field names that map to one column stop the Sync before writing unless `rename:` resolves them; (6) main tables get the built-in Full Refresh Checks, including source_not_empty -> EmptySourceTableError. Child tables get only unique key, not empty and 'rows written equal list items read', not 'no row loss' or 'row count matches the Source'. Schema snapshots and volume_anomaly apply as for any Sync table; (7) views and time-series collections are allowed with Full Refresh, and capped collections are refused at Sync start before any document is read; (8) no Check, Breaking Change or error message shows a field value, and a document is named by its `_id` only when that is an ObjectId, otherwise as 'document #N in this run'; (9) an unreachable Mongo raises the existing SourceUnreachableError ('Pipeline <p>, Step <s>, table <t>: Source is unreachable', retried), and the test-connection MCP tool reports 'Source <name> is unreachable' for the Mongo Source, never showing the connection string; (10) pymongo is an always-installed runtime dependency in pyproject.toml and uv.lock (`uv sync --locked` passes), the Server Dockerfile is unchanged, and ADR-0017's packaging paragraph is amended to say so; (11) unit tests keep 100% line and branch coverage with no new `pragma: no cover`, ruff passes, and the domain/application purity guards pass (no pymongo/dlt outside infrastructure); (12) the shared Connector Test Suite (tests/connectors) gains a mongodb dialect whose Full Refresh cases pass against MongoDB 8 in a new `connector-mongo` CI job (fails, never skips, without its DSN variable), while the mysql/mssql connector jobs and the Docker e2e matrix stay green and untouched.
- Domain shape: **business** — The work is about DataOps rules a data-engineering expert recognizes: which document changes are Breaking Changes, what Child tables are and how they are keyed and replaced, which built-in Checks guard which tables, which collection kinds may be synced and how, and what a message may reveal. The pymongo/dlt/CI parts are infrastructure under those rules.

| Term | Meaning |
|---|---|
| Mongo Source | A `type: mongodb` Source in adops.yaml: one Secret Reference holding the whole connection string plus a `database:`, whose collections are listed under a Pipeline's `tables:` like any table. |
| Child table | A table built from a list field (e.g. `orders__items`), keyed by parent `_id` plus list position or by a key the Pipeline names, whose rows for a parent are all replaced when that parent is synced again. |
| Document Breaking Change | A shape change that halts the Sync before writing: a field with a new type always counts, a missing field only on Full Refresh, a partial field never, and so does a value that does not fit its pinned type. |
| Connector Test Suite | The shared tests/connectors suite each Source dialect runs against a real database in its own CI job; here it gains a mongodb dialect run against MongoDB 8. |
| Source connections | How a Source is described in adops.yaml and resolved to a live connection with its secret. |
| Document shape | The flattened shape of a collection: nested fields become `a__b` columns, lists become Child tables down to max_depth (default 2), deeper stays JSON; type pins (`columns:`) fix a field's Warehouse type as a promise. |
| Sync run | The run flow that checks shape and Checks around a Sync Step's load. |
| Mongo reading | The pymongo reader and dlt feed that check the collection kind (normal; view/time-series Full Refresh only; capped refused) at Sync start, then read, measure and load a collection. |

**Assumptions**

- confirmed: this horizon (h37) delivers the CORE Mongo Source only: `type: mongodb` Source (one Secret Reference connection string + `database:`), Full Refresh and Incremental (Incremental must name its cursor field; no `_id` default), our own small pymongo reader handed to dlt, flattening (nested fields -> `a__b` columns, lists -> Child tables, 2 levels deep by default with per-table `max_depth`; deeper stays JSON), Child table keys (parent `_id` + position, or a named key) with replace-on-resync, Breaking Change rules for documents (new type always; missing field only on Full Refresh; partial never), shape measured by reading+flattening then halting before writing, type mapping (ObjectId->text, Decimal128->decimal, dates->timestamp), retyped columns reported, built-in Checks for main and Child tables per ADR-0017 including the cursor-field-missing Check, collection kinds (views/time-series Full Refresh only, capped refused by validate), privacy of messages (ObjectId `_id` or "document #N", never field values), SourceUnreachableError mapping, test-connection reporting the Mongo Source, and the shared Connector Test Suite plus its own CI job against MongoDB 8
- confirmed: OUT of this horizon (later horizons): the wide-field shape guard (200 new columns / 1,000 first-run columns and the `wide:` approval), Assistant discovery sampling (field frequency, shape-over-time), cursor-index warning in validate --env, and ALL of ADR-0018 Heavy reads (size-bound `heavy:` approval, batched hidden copy, DuckDB staging file, one heavy read per Server, Branch slice) — which applies to every Source and none of it exists yet. Also out: CDC, Reverse Sync to Mongo, Atlas promise, demo Project changes
- confirmed: pymongo is an ALWAYS-INSTALLED runtime dependency (no `adops[mongo]` extra), matching the horizon-27 decision; Server Dockerfile unchanged; ADR-0017's packaging paragraph gets amended to say so
- confirmed: proof bar is 100% unit line+branch coverage plus the shared Connector Test Suite (tests/connectors) run against MongoDB 8 in its own CI job; the Docker e2e matrix is untouched; no AWS trial, no release
- confirmed: type pinning (`columns: {price: decimal}`, Child fields `orders__items.qty`) and `rename:` ARE in scope; a value that does not fit its pin stops the Sync as a Breaking Change; two field names becoming the same column stop the Sync before writing
- Mongo is a dlt-synced Verified Source behind the existing single Sync port (ADR-0012, h1 decision); no new port is introduced unless the Sync port cannot carry a document Source, and pymongo/dlt code stays in src/adops/infrastructure (purity guards g3/g4)
- The flattening shape comparison, the document Breaking Change rules, the pin-fit and column-collision rules and the Check verdicts are pure domain rules over facts measured by the infrastructure reader (h1 'verdicts only from pure domain rules over SourceFacts/LoadFacts')
- The Mongo Source connection is not host/port/user/password: today's ResolvedConnection and the SQL-shaped source_engine() do not fit it, so the domain Source union gains a mongodb variant carrying a connection-string Secret Reference + database, and the application layer gets a matching resolved type; the exact shape is settled in planning against src/adops/domain/environment.py and application/ports.py
- Child tables land in the same raw_<source> schema (and br_<branch>__raw_<source> on Branches) as the main table, so dbt sources and Branch rules work unchanged; dlt's '__' naming must survive the existing normalization rule (normalization disabled only for non-default schemas)
- Each Mongo collection's main-table key is always `_id` (stored as text when it is an ObjectId); a business key gets a declared Check, not a key change
- The cursor-field-missing Check counts documents lacking the cursor field with a plain countDocuments query; whether an index exists is not checked or warned about in this horizon
- `adops validate` checks collection kinds (capped / view / time-series) by asking the Source when it has a connection, following how validate already reaches Sources; if validate is offline-only today, the capped refusal also runs at Sync start before any read
- Incremental reads documents whose cursor field is greater than the stored cursor, sorted by the cursor; deletes are not seen without CDC, as with Postgres (Full Refresh catches deletes)
- The Connector Test Suite currently seeds via SQL and sqlalchemy (conftest.py builds ResolvedConnection + source_engine); it will be widened just enough to take a document dialect (seeding via pymongo, a connection-string DSN in ADOPS_TEST_MONGO_DSN), keeping mysql/mssql behaviour identical
- CI runs MongoDB 8 as a standalone service container (no replica set is needed, since CDC is out), with a 15-min timeout like the other connector jobs
- There are no list-tables or add-source MCP tools in src/adops today, so 'same Assistant tools as Postgres' here means test-connection plus Skill text naming the mongodb Source type; nothing new is added to MCP beyond test-connection reporting
- The existing sanitized dlt failure message ('load failed'), retry policy (3x, 300 s for SourceUnreachableError) and Pending Load Package replay rule apply to Mongo loads unchanged

**Risks**

- The Connector Test Suite and source_engine() are SQL-shaped (SQL seeding strings, sqlalchemy engines, host/port/user/password ResolvedConnection); fitting a document dialect in without forking the suite or breaking the mysql/mssql jobs may need a larger conftest refactor than expected
- Measuring shape by reading and flattening every document before writing means the whole collection's flattened rows sit in memory or dlt's extract folder before the halt decision; with Heavy reads out of scope, a large collection can exhaust memory or disk. This is accepted for this horizon, but users must not be told that big collections are safe
- dlt's own nested-table handling (`_dlt_parent_id`, `_dlt_list_idx`, variant columns like `price__v_text`, max_table_nesting) may not match ADR-0017 directly (Child keys by parent `_id` + position or a named key; replace all Child rows of a re-synced parent on Incremental merge), so custom key and replace logic may be needed, especially for Incremental where dlt merges only the parent
- dlt's identifier normalization may collapse or rename `__` and snake-case field names (e.g. `userId` vs `user_id`) before our collision check sees them, so the collision rule must run on our own flattening, before dlt normalizes
- Type pins must be applied before dlt infers types, or a mixed int/decimal field will already have created a variant column; a pin that silently coerces instead of stopping on a misfit would break the 'a pin is a promise' rule
- The 'missing field counts only on Full Refresh' and 'Child table missing on Full Refresh means its columns were dropped' rules need the snapshot comparison to know the load mode; the existing snapshot/Breaking Change code may assume a column list read before loading (SQL information_schema)
- Privacy: error paths from pymongo/dlt (BSON errors, duplicate-key messages, connection URIs with credentials) can carry document values or the connection string. Every message must be built from fixed text plus ObjectId `_id` / document position, and tests must prove it
- 100% branch coverage of a pymongo reader and BSON type mapping needs fakes or a test Mongo in unit tests; the unit gate today has only a Postgres service, so either unit tests use fakes only or the unit job needs a Mongo service as well
- Adding pymongo as a runtime dependency changes uv.lock and the published wheel's dependency set; a resolution conflict with dlt/dagster pins would block `uv sync --locked` in every CI job
- DuckDB and Postgres may map Decimal128 or nested JSON (deeper than max_depth) differently, so the connector suite has to run each Mongo case against both Warehouse kinds, as the SQL dialects do, which can push the 15-min job budget
- ADR-0017 says `pymongo` ships as the extra `adops[mongo]`; the user's confirmed answer and the h27 decision make it always-installed. The ADR text must be amended in this horizon, or ADR and code will disagree
