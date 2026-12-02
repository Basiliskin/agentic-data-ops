# Horizon 27 — SQL Source family and connector test harness

## 🎯 What are we trying to achieve?

adops can read tables from MySQL/MariaDB (`type: mysql`) and SQL Server (`type: mssql`) the same way it reads Postgres: the same built-in Checks, the same Breaking Change halt, the same clean errors and test-connection. Each new database is proven by one shared Connector Test Suite running against a real server in its own CI job (MySQL 8.4 + MariaDB 11.4, and SQL Server 2022), outside the 20-minute Docker e2e jobs.

## 🧠 Why does this change need to happen?

Today every Source must be Postgres: `adops.yaml` only accepts `type: postgres`, the Sync adapter picks one database driver for the whole run, and test-connection always dials with the Postgres driver. Users whose app database is MySQL or SQL Server cannot use adops at all. The vision asks that every Verified Source passes a real end-to-end proof, and the shared 20-minute e2e job has no room left (19 of 20 min), so new Sources need their own CI jobs.

## At a glance

- **Phases:** 5
- **Complexity:** Medium — two small domain phases, two driver slices, one CI phase with real databases
- **Main risk:** SQL Server/MySQL type strings or dlt dialect quirks that only show on a real server (false Breaking Changes, cursor types) — the Connector Jobs exist to catch them
- **Testing focus:** 100% unit coverage without MySQL/SQL Server in the unit job (unreachable hosts, SQLite, fakes); real-database proof in Connector Jobs; no secret in any output; Postgres behaviour byte-identical

## Order of work
```
Phase 1 — Add MySQL and SQL Server Source connection types
        ↓  (needs nothing)
Phase 2 — Strip MySQL type noise from Schema Snapshots
        ↓  (needs Add MySQL and SQL Server Source connection types)
Phase 3 — Connect Sync Steps to MySQL and SQL Server
        ↓  (needs Add MySQL and SQL Server Source connection types, Connect Sync Steps to MySQL and SQL Server)
Phase 4 — Add a Source probe for test-connection
        ↓  (needs Strip MySQL type noise from Schema Snapshots, Connect Sync Steps to MySQL and SQL Server, Add a Source probe for test-connection)
Phase 5 — Test new Sources in Connector CI Jobs
```

```mermaid
graph TD
  source_connection_types["Add MySQL and SQL Server Source connection types (source-connection-types)"]
  dialect_type_normalization["Strip MySQL type noise from Schema Snapshots (dialect-type-normalization)"]
  sync_mysql_mssql_sources["Connect Sync Steps to MySQL and SQL Server (sync-mysql-mssql-sources)"]
  source_connection_probe["Add a Source probe for test-connection (source-connection-probe)"]
  connector_test_suite_and_jobs["Test new Sources in Connector CI Jobs (connector-test-suite-and-jobs)"]
  source_connection_types --> sync_mysql_mssql_sources
  source_connection_types --> source_connection_probe
  sync_mysql_mssql_sources --> source_connection_probe
  dialect_type_normalization --> connector_test_suite_and_jobs
  sync_mysql_mssql_sources --> connector_test_suite_and_jobs
  source_connection_probe --> connector_test_suite_and_jobs
```

### Phase 1 — Add MySQL and SQL Server Source connection types

Technical ID: `source-connection-types` · Project Settings (Source connections) · domain · small

**Goal** — adops.yaml accepts `type: mysql` (MySQL and MariaDB) and `type: mssql` (SQL Server) under `environments.<env>.sources`, with the same fields and the same password rule as `type: postgres`. An unknown Source type gets one clear error that lists the allowed types.

**Why** — Today every Source must be Postgres because `Environment.sources` is typed as a map of Postgres connections only. All later work (Sync, test-connection, the Connector Test Suite) needs a Source connection that records its database type. This is a pure settings rule, so it lives in the domain layer and imports no driver.

**Changes**
- In environment.py, move the shared fields (host, port, database, user, password_env) and the `_reject_literal_password` validator into one private base model. Keep `PostgresConnection` (type Literal 'postgres') as a subclass, and add `MySqlConnection` (type Literal 'mysql') and `MsSqlConnection` (type Literal 'mssql') as sibling subclasses. Keep `extra='forbid'` and `frozen=True`.
- Add `SOURCE_TYPES = ('postgres', 'mysql', 'mssql')` and a `SourceConnection` discriminated union built like the existing `WarehouseConnection`: reuse `_connection_type`, use `custom_error_type='source_type'` and the message 'type must be one of: postgres, mysql, mssql'.
- Change `Environment.sources` to `dict[str, SourceConnection]`. Leave `targets` as `dict[str, PostgresConnection]` because Reverse Sync stays Postgres-only, and leave `WarehouseConnection` as postgres | duckdb.
- In loader.py, extend `_is_union_tag` so the pydantic union tag is also stripped for the path ('environments', <env>, 'sources', <name>, <tag>) when the tag is one of SOURCE_TYPES. Errors then read 'environments.dev.sources.shop: type must be one of: postgres, mysql, mssql' with no stray tag segment.
- Add domain unit tests: a mysql Source and an mssql Source load; a literal `password` is rejected for each new type; an unknown type such as 'oracle' gives the exact message above; a missing field on a mysql Source reports a clean YAML path; Postgres Sources, targets and the Warehouse still load exactly as before.

**Files / areas**
- `src/adops/domain/environment.py`
- `src/adops/domain/loader.py`
- `tests/unit/domain/test_environment.py`
- `tests/unit/domain/test_loader.py`

**How to verify**
- **mysql and mssql Sources load with the Postgres field set** — `uv run pytest tests/unit/domain/test_environment.py tests/unit/domain/test_loader.py` passes and includes a test that loads one mysql and one mssql Source from YAML text and asserts the instance class and `.type` of each.
- **Secret Reference rule holds for every Source type** — A parameterized domain test over ('postgres', 'mysql', 'mssql') loads a Source with `password: hunter2` and asserts the identical error text for all three.
- **Unknown Source type gives one clean allowed-types error** — A loader test with `type: oracle` asserts the full error string 'environments.dev.sources.shop: type must be one of: postgres, mysql, mssql' and that it is the only error reported for that Source (no per-branch noise from three union members).
- **Source connection types stay in a pure domain layer** — `uv run pytest tests/unit/domain/test_domain_purity.py` passes.

**Done when** — A `SourceConnection` union (postgres | mysql | mssql) in src/adops/domain/environment.py that `Environment.sources` uses, with domain tests proving the new types load and an unknown type is rejected with the allowed-types message. And every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**
- g2: every new branch (the new Literal types, the sources union-tag branch in _is_union_tag) gets a test in tests/unit/domain; no pragma added.
- g5: environment.py keeps importing only pydantic and adops.domain; test_domain_purity.py stays green.
- g1: ruff check runs clean on the touched files.

<details><summary>Reference — full rubric</summary>

**mysql and mssql Sources load with the Postgres field set** (`new-source-types-load`, min 8) — An adops.yaml whose environments.<env>.sources holds a `type: mysql` and a `type: mssql` Source with host, port, database, user and password_env loads into an Environment whose sources values are MySqlConnection and MsSqlConnection instances carrying `.type` 'mysql' / 'mssql', alongside an unchanged postgres Source.

Pass:
- `uv run pytest tests/unit/domain/test_environment.py tests/unit/domain/test_loader.py` passes and includes a test that loads one mysql and one mssql Source from YAML text and asserts the instance class and `.type` of each.
- `grep -n "SourceConnection" src/adops/domain/environment.py` shows `sources: dict[str, SourceConnection]` on Environment, while `targets` is still `dict[str, PostgresConnection]` and WarehouseConnection still lists only postgres and duckdb.
- A test asserts that an extra unknown key (for example `sslmode`) on a mysql Source is rejected, proving extra='forbid' carried over to the new subclasses.
- A loaded MySqlConnection is frozen: a test assigning `.host` raises a pydantic ValidationError.
- Score 10 only if a test also proves a `type: mysql` entry under `targets` or as the `warehouse` is rejected (scope stays Sources-only); 8 without that test.

Fails when:
- MySqlConnection is a copy-paste of PostgresConnection that forgot `model_config = ConfigDict(extra='forbid', frozen=True)` because the config was not moved to the shared base, so a typo key is silently accepted.
- Environment.targets was also widened to SourceConnection, so a `type: mssql` Reverse Sync target now validates even though Reverse Sync is Postgres-only.
- Only Python-constructed models are tested; no test goes through the YAML loader, so the union-tag path stripping is never exercised.

**Secret Reference rule holds for every Source type** (`literal-password-rejected-every-type`, min 9) — A literal `password:` key is rejected for mysql and mssql Sources with the same message the postgres Source gives, because the validator lives on the shared base, not per subclass.

Pass:
- A parameterized domain test over ('postgres', 'mysql', 'mssql') loads a Source with `password: hunter2` and asserts the identical error text for all three.
- The literal password value ('hunter2' or the test's sentinel) does not appear anywhere in the raised error string (asserted in the test).
- `grep -c "_reject_literal_password" src/adops/domain/environment.py` shows it defined once on the base model, not duplicated per subclass.

Fails when:
- The validator was left on PostgresConnection only, so `type: mysql` with `password: secret` loads and the secret ends up in a frozen model.
- The mssql error echoes the rejected input value in the pydantic message, leaking the literal password into CLI output.

**Unknown Source type gives one clean allowed-types error** (`unknown-type-clean-error`, min 8) — An unsupported Source type (for example 'oracle') or a Source missing `type` produces exactly one error line reading 'environments.<env>.sources.<name>: type must be one of: postgres, mysql, mssql', and errors inside a mysql Source report a YAML path with no pydantic union-tag segment.

Pass:
- A loader test with `type: oracle` asserts the full error string 'environments.dev.sources.shop: type must be one of: postgres, mysql, mssql' and that it is the only error reported for that Source (no per-branch noise from three union members).
- A loader test for a mysql Source missing `database` asserts the path 'environments.dev.sources.shop.database' with no 'mysql' segment inserted.
- `uv run adops validate` in a tmp project whose adops.yaml has a `type: oracle` Source exits non-zero and prints the allowed-types message (or an equivalent CLI test in tests/unit asserts it).
- Score 10 only if a test also proves a Source missing the `type` key gets the same allowed-types message rather than a pydantic 'unable to extract tag' error.

Fails when:
- _is_union_tag was not extended, so the error reads 'environments.dev.sources.shop.mysql.database: Field required' with a stray tag segment.
- SourceConnection was written as a plain `Union[...]` without a Discriminator, so `type: oracle` yields three 'Input should be postgres/mysql/mssql' errors instead of one.
- The tag-stripping rule strips any part equal to 'mysql', so a Source literally named 'mysql' loses its own name from the error path.

**Source connection types stay in a pure domain layer** (`domain-layer-purity`, min 9) — The new Source types are declared in src/adops/domain with no driver, sqlalchemy or framework import, and nothing in application/ or infrastructure/ is needed for them to load.

Pass:
- `uv run pytest tests/unit/domain/test_domain_purity.py` passes.
- `grep -nE "pymysql|pymssql|sqlalchemy|psycopg" src/adops/domain/environment.py src/adops/domain/loader.py` returns nothing.
- `git diff --stat` for this phase touches no file outside src/adops/domain/ and tests/unit/domain/.

Fails when:
- environment.py imports `sqlalchemy.engine.URL` to validate the host/port pair, breaking the domain purity test.
- SOURCE_TYPES is derived from infrastructure.dlt_sync.SOURCE_ENGINES keys, pulling an infrastructure import into domain.

Healer hint: If errors show a stray 'mysql'/'mssql' path segment or three union errors, extend loader._is_union_tag for ('environments', env, 'sources', name) and give SourceConnection the same Discriminator(_connection_type, custom_error_type='source_type') used by WarehouseConnection.

</details>

### Phase 2 — Strip MySQL type noise from Schema Snapshots

Technical ID: `dialect-type-normalization` · Schema Snapshots and Breaking Changes · domain · small

**Goal** — An unchanged MySQL/MariaDB or SQL Server table always produces the same Schema Snapshot column types, so Breaking Change detection never reports a false retype. A real retype (for example int to varchar) is still reported.

**Why** — A Schema Snapshot is the saved list of column names and types of a Sync table, compared on every run to find Breaking Changes (a dropped or retyped Source column). MySQL type strings can carry collation and character-set suffixes and integer display widths such as `int(11)`, which can differ between runs or server versions and would look like a retype. The fix is a pure string rule, so it belongs in the domain module that already normalizes Postgres types.

**Changes**
- In `normalize_column_type`, after lowercasing, remove any ` collate <name>` and ` character set <name>` (or `charset`) clause from the type string.
- Remove integer display widths for the MySQL integer family (`int(11)`, `integer(11)`, `bigint(20)`, `smallint(6)`, `mediumint(9)`) so they become `int`, `integer`, `bigint` and so on. Keep `tinyint(1)` unchanged, because MySQL uses it for booleans and changing it to or from `tinyint(4)` is a real retype.
- Do not change the existing Postgres alias table `_TYPE_ALIASES` and do not change the output for any type string Postgres produces. Snapshots stored before this change are re-normalized in `TableShape.__post_init__` and must compare equal.
- Add domain unit tests: MySQL strings with COLLATE/CHARACTER SET suffixes normalize to the bare type; `int(11)` and `int` compare equal; `tinyint(1)` stays distinct from `tinyint`; SQL Server strings such as `nvarchar(max)`, `datetime2`, `bit` and `money` pass through lowercased and stable; every existing Postgres expectation stays byte-identical; `find_breaking_changes` still flags int to varchar as a retype for a MySQL-style shape.

**Files / areas**
- `src/adops/domain/schema_snapshot.py`
- `tests/unit/domain/test_schema_snapshot.py`

**How to verify**
- **Collation, charset and display-width noise is removed** — A parameterized test in tests/unit/domain/test_schema_snapshot.py asserts `normalize_column_type('VARCHAR(255) COLLATE utf8mb4_unicode_ci') == normalize_column_type('varchar(255)')` and the same for 'VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci' and 'TEXT CHARSET latin1'.
- **Real retypes still count as Breaking Changes** — A test asserts `normalize_column_type('tinyint(1)') != normalize_column_type('tinyint(4)')` and `!= normalize_column_type('tinyint')`.
- **Postgres results byte-identical, SQL Server strings stable** — `git diff src/adops/domain/schema_snapshot.py` shows no change inside the `_TYPE_ALIASES` dict.
- **Normalization stays a pure domain string rule** — `uv run pytest tests/unit/domain/test_domain_purity.py` passes.

**Done when** — `normalize_column_type` in src/adops/domain/schema_snapshot.py strips MySQL collation, character-set and integer display-width noise while leaving every Postgres result unchanged, proven by domain unit tests. And every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**
- g2: each new normalization branch has a domain unit test; coverage stays 100% line+branch.
- g5: pure string rules only (re/str); no sqlalchemy or driver import in domain/.
- g1: ruff check clean.

**Rollback** — If the rule turns out to hide a real retype, revert the two new rules; stored snapshots are re-normalized on load, so no data migration is needed.

<details><summary>Reference — full rubric</summary>

**Collation, charset and display-width noise is removed** (`mysql-noise-stripped`, min 8) — normalize_column_type maps MySQL type strings that differ only by COLLATE / CHARACTER SET / CHARSET clauses or integer display widths to one spelling.

Pass:
- A parameterized test in tests/unit/domain/test_schema_snapshot.py asserts `normalize_column_type('VARCHAR(255) COLLATE utf8mb4_unicode_ci') == normalize_column_type('varchar(255)')` and the same for 'VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci' and 'TEXT CHARSET latin1'.
- Tests assert `normalize_column_type('int(11)') == normalize_column_type('int')`, and likewise for bigint(20), smallint(6), mediumint(9), integer(11).
- A test covers 'INT(10) UNSIGNED' vs 'int unsigned' compare equal while 'int unsigned' differs from 'int' (unsignedness is a real type difference).
- Score 10 only if a test also proves `TableShape({'a': 'int(11)'}) == TableShape({'a': 'int'})` (the rule applies through __post_init__ re-normalization), not just at the function level.

Fails when:
- The collate regex only matches lowercase after the parameter strip, so 'varchar(255) COLLATE utf8mb4_bin' keeps a trailing 'collate utf8mb4_bin' because stripping ran before lowercasing.
- Display width removal is applied to every `(n)` parameter, so `varchar(255)` and `varchar(100)` now compare equal and a real length change is missed.
- 'int(10) unsigned' becomes 'integer unsigned(10)' because the parameter is moved to the end of the string before the width rule runs.

**Real retypes still count as Breaking Changes** (`real-retypes-still-detected`, min 9) — Normalization never hides a real type change: tinyint(1) stays distinct from tinyint/tinyint(4), decimal precision changes still differ, and find_breaking_changes still flags int to varchar on a MySQL-style shape.

Pass:
- A test asserts `normalize_column_type('tinyint(1)') != normalize_column_type('tinyint(4)')` and `!= normalize_column_type('tinyint')`.
- A test asserts `normalize_column_type('decimal(10,2)') != normalize_column_type('decimal(12,2)')`.
- A test calls find_breaking_changes with a stored shape {'id': 'int(11)', 'name': 'varchar(50) collate utf8mb4_bin'} and a live shape {'id': 'varchar(20)', ...} and asserts exactly one retype for 'id' and none for 'name'.
- A test calls find_breaking_changes with identical MySQL shapes that differ only in noise and asserts an empty result.

Fails when:
- tinyint is added to the display-width family, so a boolean column changed to a small int (tinyint(1) -> tinyint(4)) is never reported.
- Only the 'no false retype' direction is tested; a regression that normalizes every integer type to 'integer' (losing bigint vs int) passes the suite.

**Postgres results byte-identical, SQL Server strings stable** (`postgres-and-mssql-output-unchanged`, min 9) — Every type string Postgres produces normalizes exactly as before this phase, _TYPE_ALIASES is untouched, and SQL Server reflection strings pass through lowercased and stable.

Pass:
- `git diff src/adops/domain/schema_snapshot.py` shows no change inside the `_TYPE_ALIASES` dict.
- All pre-existing test cases in tests/unit/domain/test_schema_snapshot.py are unchanged in their expected values (`git diff` on that file shows only added tests).
- A test asserts 'NVARCHAR(max)' -> 'nvarchar(max)', 'DATETIME2' -> 'datetime2', 'BIT' -> 'bit', 'MONEY' -> 'money', and 'NVARCHAR(50) COLLATE SQL_Latin1_General_CP1_CI_AS' equals 'nvarchar(50)'.
- Score 10 only if a test feeds a Postgres array type such as 'character varying(20)[]' and 'timestamp with time zone' and asserts the exact pre-change output.

Fails when:
- The new display-width rule strips '(n)' from Postgres 'integer(…)'-free types like 'bit(8)' or 'numeric(10)' because the regex is not restricted to the MySQL integer family, silently changing stored Postgres snapshot comparisons.
- 'nvarchar(max)' becomes 'nvarchar(max)' on one run but 'nvarchar' on another because 'max' is treated as a display width.

**Normalization stays a pure domain string rule** (`pure-domain-rule`, min 9) — The new rules live in src/adops/domain/schema_snapshot.py using only re/str, with no dialect object, sqlalchemy type, or driver import.

Pass:
- `uv run pytest tests/unit/domain/test_domain_purity.py` passes.
- `grep -nE "^import|^from" src/adops/domain/schema_snapshot.py` lists only stdlib modules and adops.domain.
- normalize_column_type keeps its signature `(raw: str) -> str` (no dialect parameter added that callers in infrastructure must pass).

Fails when:
- The fix is placed in infrastructure/dlt_sync._source_facts (stripping collation before building TableShape), so snapshots stored by a Postgres Warehouse path are never re-normalized on load.
- normalize_column_type grows a `dialect: sa.engine.Dialect` argument, importing sqlalchemy into domain.

Healer hint: If a Postgres expectation or a length change broke, restrict the display-width regex to the exact names int|integer|bigint|smallint|mediumint (never tinyint, never varchar/numeric) and run the collate/charset strip after lowercasing but before parameter extraction.

</details>

### Phase 3 — Connect Sync Steps to MySQL and SQL Server

Technical ID: `sync-mysql-mssql-sources` · Sync · cross-cutting · medium

**Goal** — A Sync Step whose Source is `type: mysql` or `type: mssql` reaches that database through its own Source Engine (PyMySQL or pymssql) and loads tables into the Warehouse by the existing dlt path, while Postgres Sources behave exactly as before.

**Why** — One small slice across layers: the drivers, the Source type carried on each resolved connection, and the two engine factories are all needed together for a Sync to reach a new Source, and none is large. Today DltSync picks one Source type per instance ('postgres') and the resolved connection does not say which database type it is, so a Pipeline with Sync Steps on different Source types cannot work.

**Changes**
- In pyproject.toml add `pymysql>=1.1,<2` and `pymssql>=2.3,<3` as plain runtime dependencies (no extras), update the description and keywords that say Sources are Postgres only, then run `uv lock` so `uv sync --locked` passes. Do not touch the Server Dockerfile template.
- Update README.md where it says data comes from a Postgres database and 'Sources are Postgres today' to name the three Source types, with a short adops.yaml example of a mysql and an mssql Source (host, port, database, user, password_env).
- In application/ports.py add a `kind: str = 'postgres'` field at the end of `ResolvedConnection` and include it in `__repr__`; the password stays masked.
- In application/secrets.py widen the type hints of `secret_references` and `resolve_connection` from `PostgresConnection` to the `SourceConnection` union (targets keep `PostgresConnection`) and set `kind=connection.type` in `resolve_connection`. Callers in run_pipeline.py, accept_schema.py, project_secrets.py and mcp_server.py need no change.
- In infrastructure/dlt_sync.py add `_mysql_engine` (`sa.URL.create('mysql+pymysql', ...)` with a connect timeout) and `_mssql_engine` (`sa.URL.create('mssql+pymssql', ...)` with a login timeout), and register both in `SOURCE_ENGINES` under 'mysql' and 'mssql'.
- Change the `DltSync` constructor argument `source_kind` to default to None; `preflight` and `sync` call `source_engine(self._source_kind or source.kind, source)`, so each Step uses its own Source type and the SQLite unit-test override keeps working. Do not add 'sqlite' to SOURCE_TYPES.
- Add unit tests: `resolve_connection` copies the type for postgres, mysql and mssql; each new engine factory builds an engine whose dialect name and driver are mysql/pymysql and mssql/pymssql (built against an unreachable host, as the existing Postgres engine test does); a preflight on a mysql and on an mssql Source pointed at a closed local port raises the sanitized SourceUnreachable with no password in the message; a DltSync without the override picks the engine from `source.kind`.

**Files / areas**
- `pyproject.toml`
- `uv.lock`
- `src/adops/application/ports.py`
- `src/adops/application/secrets.py`
- `src/adops/infrastructure/dlt_sync.py`
- `tests/unit/application/test_secrets.py`
- `tests/unit/infrastructure/test_dlt_sync.py`
- `README.md`

**How to verify**
- **pip-only drivers are plain runtime dependencies** — `python -c "import tomllib;d=tomllib.load(open('pyproject.toml','rb'));print([x for x in d['project']['dependencies'] if x.lower().startswith(('pymysql','pymssql'))])"` prints both pins (pymysql>=1.1,<2 and pymssql>=2.3,<3); `[project.optional-dependencies]` does not mention them.
- **Each Sync Step picks its own Source Engine from the Source type** — A test in tests/unit/application/test_secrets.py asserts `resolve_connection(...)` returns kind 'postgres', 'mysql', 'mssql' for each connection type.
- **Engine factories build mysql+pymysql and mssql+pymssql with timeouts** — Unit tests assert `engine.dialect.name == 'mysql'` and `engine.dialect.driver == 'pymysql'`, and `engine.dialect.name == 'mssql'` and `engine.dialect.driver == 'pymssql'`, built against an unreachable host.
- **Drivers and sqlalchemy stay in infrastructure** — `grep -rnE "pymysql|pymssql|sqlalchemy" src/adops/domain src/adops/application` returns nothing.

**Done when** — `DltSync` in src/adops/infrastructure/dlt_sync.py selects the mysql+pymysql or mssql+pymssql Source Engine per Sync Step from `ResolvedConnection.kind`, with pymysql and pymssql locked in uv.lock and unit tests covering every new branch. And every check under *How to verify* passes its bar.

**Depends on** — Add MySQL and SQL Server Source connection types

**Guards**
- g4: pyproject.toml and uv.lock change in the same commit so `uv sync --locked` passes; the existing e2e matrix jobs are not edited.
- g2: engine factories and per-step kind selection are covered with unreachable hosts and SQLite, so no MySQL or SQL Server service is needed in the unit job; no pragma.
- g5: application/ports.py and secrets.py only gain a str field and domain imports; sqlalchemy and the drivers stay in infrastructure/.
- g3: no template file is added or removed; the wheel check is unaffected.
- g1: ruff check clean.

**Rollback** — Revert the commit and re-run `uv lock` to drop pymysql and pymssql; no stored data or published contract changes.

<details><summary>Reference — full rubric</summary>

**pip-only drivers are plain runtime dependencies** (`drivers-locked-no-extras`, min 9) — pymysql and pymssql are listed in [project].dependencies (not in optional-dependencies or a dependency group), uv.lock contains both, and no Dockerfile template or ODBC/system package is added.

Pass:
- `python -c "import tomllib;d=tomllib.load(open('pyproject.toml','rb'));print([x for x in d['project']['dependencies'] if x.lower().startswith(('pymysql','pymssql'))])"` prints both pins (pymysql>=1.1,<2 and pymssql>=2.3,<3); `[project.optional-dependencies]` does not mention them.
- `grep -nE '^name = "(pymysql|pymssql)"' uv.lock` finds both packages.
- `git diff --stat` shows no change under src/adops/templates/ (Server Dockerfile template untouched) and no 'pyodbc' or 'unixodbc' anywhere in the diff.
- README.md shows an adops.yaml example with a `type: mysql` and a `type: mssql` Source using host, port, database, user, password_env, and no longer contains the phrase 'Sources are Postgres today'.

Fails when:
- The drivers were added under `[project.optional-dependencies] mysql = [...]`, so a plain `pip install adops` Server image cannot reach a MySQL Source.
- pyproject.toml was edited but `uv lock` was not rerun, so the CI e2e job fails at `uv sync --locked`.
- pymssql was pinned to a version with no cp312 macOS arm64 wheel, so `uv sync` tries to build from source and fails without FreeTDS.

**Each Sync Step picks its own Source Engine from the Source type** (`per-step-source-engine`, min 8) — resolve_connection copies the Source's `type` into ResolvedConnection.kind, and DltSync without an override selects SOURCE_ENGINES[source.kind] per call, so one Pipeline can Sync from postgres, mysql and mssql Sources.

Pass:
- A test in tests/unit/application/test_secrets.py asserts `resolve_connection(...)` returns kind 'postgres', 'mysql', 'mssql' for each connection type.
- A test in tests/unit/infrastructure/test_dlt_sync.py builds one DltSync() with no source_kind and calls preflight on a 'mysql'-kind and a 'mssql'-kind ResolvedConnection (closed port), asserting each reached its own engine (e.g. via monkeypatched SOURCE_ENGINES recording the kind).
- `grep -n "source_kind" src/adops/infrastructure/dlt_sync.py` shows the default is None and both preflight and sync use `self._source_kind or source.kind`.
- ResolvedConnection's `__repr__` includes kind and still masks the password: a test asserts the sentinel password is absent from `repr(conn)`.
- Score 10 only if a test runs a single DltSync instance over two Steps with different kinds in one run and shows both engines were used.

Fails when:
- run_pipeline still constructs `DltSync(source_kind='postgres')`, so the per-step kind is ignored in production and every mysql Source is dialed with psycopg; unit tests pass because they only construct DltSync() directly.
- kind is added as a required positional field in the middle of ResolvedConnection, breaking every existing constructor call in tests and the MCP server.
- 'sqlite' is added to SOURCE_TYPES to keep the SQLite unit tests working, so adops.yaml now accepts `type: sqlite`.

**Engine factories build mysql+pymysql and mssql+pymssql with timeouts** (`engine-factories-correct-dialect`, min 8) — SOURCE_ENGINES maps 'mysql' to a factory producing a mysql+pymysql engine and 'mssql' to an mssql+pymssql engine, each with a bounded connect/login timeout and the password passed via URL.create (not string-formatted).

Pass:
- Unit tests assert `engine.dialect.name == 'mysql'` and `engine.dialect.driver == 'pymysql'`, and `engine.dialect.name == 'mssql'` and `engine.dialect.driver == 'pymssql'`, built against an unreachable host.
- Unit tests assert the engine URL's `.port`, `.database`, `.username` come from the ResolvedConnection and that a password containing '@', ':' and '/' round-trips through `engine.url.password` unchanged.
- `grep -nE "connect_timeout|login_timeout" src/adops/infrastructure/dlt_sync.py` shows a timeout on both new factories.
- A preflight against 127.0.0.1 on a closed port for each new kind raises SourceUnreachable within the test (no hang) and the message contains no password sentinel and no driver text such as 'OperationalError' or 'Can't connect'.

Fails when:
- The mssql URL is built with an f-string 'mssql+pymssql://user:{password}@host', so a password with '@' breaks the host parse.
- pymssql's `pymssql.exceptions.OperationalError` is not a sqlalchemy OperationalError subclass in the mapping, so an unreachable mssql Source raises a raw driver error carrying the server name instead of SourceUnreachable.
- No login timeout is set, so the closed-port test for mssql waits for pymssql's default and makes the unit job slow.

**Drivers and sqlalchemy stay in infrastructure** (`drivers-stay-in-infrastructure`, min 9) — application/ports.py and application/secrets.py gain only a str field and domain-type imports; pymysql, pymssql and sqlalchemy are referenced only under src/adops/infrastructure/.

Pass:
- `grep -rnE "pymysql|pymssql|sqlalchemy" src/adops/domain src/adops/application` returns nothing.
- `grep -rln "pymysql\|pymssql" src/adops` lists only files under src/adops/infrastructure/ (and no driver module is imported at package import time outside it).
- `uv run pytest tests/unit/domain/test_domain_purity.py` passes and any application-layer import guard test in tests/unit passes.

Fails when:
- secrets.py imports `sqlalchemy.engine.URL` to build the connection string there.
- ports.py types `kind` as `Literal['postgres','mysql','mssql']` imported from infrastructure.dlt_sync, creating an application -> infrastructure dependency.

Healer hint: If production still dials MySQL with psycopg or the unit suite breaks on constructor calls, give ResolvedConnection `kind: str = 'postgres'` as its LAST field and make every DltSync construction site (run_pipeline, accept_schema, mcp_server wiring) rely on `source.kind` rather than a hard-coded source_kind.

</details>

### Phase 4 — Add a Source probe for test-connection

Technical ID: `source-connection-probe` · Connection checks · cross-cutting · small

**Goal** — `adops test-connection` and the assistant's test-connection tool report each Source as reachable or unreachable through that Source's own engine, so mysql and mssql Sources are checked correctly instead of being dialed with the Postgres driver.

**Why** — One small slice across layers: the connection-check use case and its probe adapter change together and nothing else in this horizon uses them. Today `check_connections` sends every Source to a Postgres-only probe that uses psycopg, so a MySQL or SQL Server Source would always look unreachable.

**Changes**
- In application/connection_check.py add `source(self, connection: ResolvedConnection) -> bool` to the `ConnectionProbe` protocol and route Sources through a `_check_source` helper that resolves the Secret Reference (missing secret still gives the existing message) and calls `probe.source`. Keep the Warehouse and Reverse Sync targets on `probe.postgres`.
- In infrastructure/connection_probe.py implement `DriverConnectionProbe.source` by opening and closing a connection from `source_engine(connection.kind, connection)` and disposing the engine; return False on any connection error and never return driver text.
- Add `source()` to the FakeProbe classes in tests/unit/application/test_connection_check.py and tests/unit/interface/test_mcp_server.py, and add tests that a mysql and an mssql Source are reported reachable/unreachable from the probe's answer and that a missing password variable is still reported without dialing.
- In tests/unit/infrastructure/test_connection_probe.py add tests that `source()` returns False for a postgres, a mysql and an mssql connection pointed at a closed local port.

**Files / areas**
- `src/adops/application/connection_check.py`
- `src/adops/infrastructure/connection_probe.py`
- `tests/unit/application/test_connection_check.py`
- `tests/unit/infrastructure/test_connection_probe.py`
- `tests/unit/interface/test_mcp_server.py`

**How to verify**
- **check_connections uses probe.source for every Source** — A test in tests/unit/application/test_connection_check.py uses a FakeProbe that records calls and asserts a mysql and an mssql Source each produced one `source()` call with the matching ResolvedConnection.kind and zero `postgres()` calls.
- **Missing password variable reported without dialing** — A test with a mysql Source whose password_env is unset asserts the result text equals the pre-existing missing-secret message and the FakeProbe recorded zero calls.
- **DriverConnectionProbe.source returns bool and never leaks driver text** — tests/unit/infrastructure/test_connection_probe.py has a test per kind (postgres, mysql, mssql) pointing at 127.0.0.1 on a closed port and asserting `probe.source(conn) is False` and the test completes in a few seconds.
- **Use case stays driver-free; engine call lives in infrastructure** — `grep -nE "sqlalchemy|pymysql|pymssql|psycopg|source_engine" src/adops/application/connection_check.py` returns nothing.

**Done when** — `DriverConnectionProbe.source` in src/adops/infrastructure/connection_probe.py, used by `check_connections` for every Source, with unit tests showing mysql and mssql Sources reported reachable or unreachable. And every check under *How to verify* passes its bar.

**Depends on** — Add MySQL and SQL Server Source connection types, Connect Sync Steps to MySQL and SQL Server

**Guards**
- g2: every new branch is covered by fake probes and closed-port connections; no pragma.
- g5: connection_check.py stays free of sqlalchemy and drivers; the engine call lives in infrastructure/connection_probe.py.
- g1: ruff check clean.

<details><summary>Reference — full rubric</summary>

**check_connections uses probe.source for every Source** (`sources-routed-through-source-probe`, min 8) — check_connections calls ConnectionProbe.source for each Source (postgres included) and keeps the Warehouse and Reverse Sync targets on probe.postgres / probe.duckdb.

Pass:
- A test in tests/unit/application/test_connection_check.py uses a FakeProbe that records calls and asserts a mysql and an mssql Source each produced one `source()` call with the matching ResolvedConnection.kind and zero `postgres()` calls.
- A test asserts a Postgres Warehouse and a Reverse Sync target still go through `postgres()`, and a DuckDB Warehouse through `duckdb()`.
- Tests assert the reported status flips between reachable and unreachable for a mysql and an mssql Source as the FakeProbe returns True/False.
- Score 10 only if a test covers a Pipeline with a postgres, a mysql and an mssql Source in one check and asserts three separate, correctly named results in order.

Fails when:
- Only non-postgres Sources go to probe.source while postgres Sources still use probe.postgres, so the two paths can diverge and the 'source' path is untested for Postgres.
- The FakeProbe in tests/unit/interface/test_mcp_server.py was not given `source()`, so the MCP test-connection tool raises AttributeError for any Source.

**Missing password variable reported without dialing** (`missing-secret-not-dialed`, min 9) — When a Source's password_env variable is unset, check_connections reports the existing missing-secret message for that Source and never calls probe.source.

Pass:
- A test with a mysql Source whose password_env is unset asserts the result text equals the pre-existing missing-secret message and the FakeProbe recorded zero calls.
- The same holds for an mssql Source (parameterized test or a second case).
- The test asserts no secret value of any other Source appears in the result (use assert_no_secret or an explicit sentinel check).

Fails when:
- _check_source resolves the Secret Reference after calling probe.source, so an unset variable leads to a probe call with an empty password and a misleading 'unreachable' result.
- A missing secret for one Source aborts the whole check, so other reachable Sources are not reported.

**DriverConnectionProbe.source returns bool and never leaks driver text** (`driver-probe-sanitized`, min 8) — DriverConnectionProbe.source opens and closes a connection from source_engine(connection.kind, connection), disposes the engine, and returns False on any connection error without propagating driver exception text.

Pass:
- tests/unit/infrastructure/test_connection_probe.py has a test per kind (postgres, mysql, mssql) pointing at 127.0.0.1 on a closed port and asserting `probe.source(conn) is False` and the test completes in a few seconds.
- A test asserts the engine is disposed even when connect fails (e.g. monkeypatched source_engine returning a stub whose `dispose` is recorded).
- A test with an unknown kind asserts the documented outcome (False, or UnknownConnectionKindError raised before dialing) rather than an unhandled KeyError.
- The probe method's return type is `bool`; `grep -n "def source" src/adops/infrastructure/connection_probe.py` shows `-> bool`.

Fails when:
- The probe catches only `sqlalchemy.exc.OperationalError`, so pymssql's `InterfaceError` for a refused login escapes and the CLI prints the raw driver message with the host and user.
- The engine is created but never disposed, so repeated test-connection calls in the long-running MCP server leak connection pools.
- The probe calls psycopg directly for kind 'postgres' and source_engine only for others, so the postgres-closed-port test exercises different code from the mysql one.

**Use case stays driver-free; engine call lives in infrastructure** (`probe-layer-boundary`, min 9) — application/connection_check.py declares the `source` method on the ConnectionProbe protocol and imports no sqlalchemy or driver; only infrastructure/connection_probe.py calls source_engine.

Pass:
- `grep -nE "sqlalchemy|pymysql|pymssql|psycopg|source_engine" src/adops/application/connection_check.py` returns nothing.
- `grep -n "source_engine" src/adops/infrastructure/connection_probe.py` shows the import from adops.infrastructure.dlt_sync (or a shared infrastructure module).
- `uv run pytest tests/unit/application/test_connection_check.py tests/unit/infrastructure/test_connection_probe.py tests/unit/interface/test_mcp_server.py` passes.

Fails when:
- connection_check.py imports SOURCE_ENGINES to decide whether a kind is supported, pulling infrastructure into the application layer.

Healer hint: If an mssql or mysql closed-port test raises instead of returning False, wrap the whole connect/close in `except Exception: return False` with `engine.dispose()` in a finally, and add `source()` to both FakeProbe classes so the MCP tests stop failing with AttributeError.

</details>

### Phase 5 — Test new Sources in Connector CI Jobs

Technical ID: `connector-test-suite-and-jobs` · Connector Test Suite · cross-cutting · medium

**Goal** — One shared Connector Test Suite, parameterized by Source type, proves against a real MySQL and a real SQL Server that Full Refresh, Incremental Sync, built-in Checks, Breaking Change halting, empty-table failure, unreachable-Source sanitizing and test-connection all behave as they do on Postgres. Two new CI jobs (Connector Jobs) run it, one per database, each well under 20 minutes.

**Why** — Unit tests use SQLite and unreachable hosts, so they cannot show that dlt, the Source Engines and the type normalization work on real MySQL and SQL Server. Separate Connector Jobs give that proof without touching the existing 20-minute Docker e2e jobs, and the suite is built to be reused by later Sources such as MongoDB. The decision record is written here because it must quote the measured job durations this phase produces.

**Changes**
- Create tests/connectors/conftest.py with a `source_kind` fixture parameterized with ids 'mysql' and 'mssql'. Each parameter reads its DSN from ADOPS_TEST_MYSQL_DSN or ADOPS_TEST_MSSQL_DSN and calls `pytest.fail` (never skip) with a local `docker run` hint when it is missing, copying the `_test_postgres_dsn` pattern in tests/unit/conftest.py. Each test gets a fresh database or tables in the default schema (the URL database on MySQL, dbo on SQL Server) and a DuckDB Warehouse in a tmp folder.
- Put per-database seeding SQL (create, insert, drop column, retype column, truncate) in one small module per database under tests/connectors/dialects/ (mysql.py, mssql.py) behind the same function names, instead of one large helpers file.
- Write the shared tests, driving `DltSync` and the `run_pipeline` use case in process as tests/unit/infrastructure/test_dlt_sync.py and tests/unit/application/test_run_pipeline.py do (no Dagster Server, no dbt): Full Refresh loads all rows; Incremental Sync on an integer id and on a datetime cursor loads only new rows on the second run; two preflights of an unchanged table give equal Schema Snapshot shapes; built-in Checks including source_not_empty give the Postgres verdicts; a dropped and a retyped column each halt the Step as a Breaking Change and later Steps do not run; an empty table raises EmptySourceTableError; an unreachable Source raises SourceUnreachableError with 'Source <name> is unreachable' and a sentinel password never appears (reuse assert_no_secret); `check_connections` with `DriverConnectionProbe` reports the Source reachable.
- If the suite exposes a dialect quirk (a type string the normalization misses, a cursor type dlt mishandles), fix it only when the fix is small and lands in a module that already exists, with a unit test there so 100% unit coverage holds; anything bigger is recorded as an open question for a follow-up horizon instead of growing this phase.
- In pyproject.toml set `testpaths = ['tests/unit', 'tests/e2e']` so a bare `pytest` does not collect the connector tests and fail for missing DSNs.
- In .github/workflows/ci.yml add a `connector-mysql` job as a 2-entry matrix (service image mysql:8.4 and mariadb:11.4, each with a `mysqladmin ping`/`healthcheck.sh` health check) so MariaDB is proven, not just claimed, and a `connector-mssql` job (service mcr.microsoft.com/mssql/server:2022-latest with ACCEPT_EULA=Y, an SA password from the job env, and a long-retry sqlcmd health check). Reuse the existing pinned action SHAs and uv version, `permissions: contents: read`, `uv sync --locked`, `timeout-minutes: 15`, and run `uv run pytest tests/connectors -k mysql` or `-k mssql` without `--cov`. Do not edit the unit job or the e2e matrix.
- Before pulling the SQL Server image locally, check free disk space; the SQL Server image may not run on an arm64 Mac, so CI is the required proof. The user has allowed this phase to push a feature branch and open a draft PR (nothing is merged): confirm all three connector runs (mysql, mariadb, mssql) are green and record each job's measured duration.
- Write docs/adr/0020-mysql-and-sql-server-sources-through-pip-only-drivers.md recording PyMySQL/pymssql as always-installed pip-only drivers (no ODBC, no Dockerfile change), Sources-only scope, and the Connector Job proof with the measured job durations, which settles the open question about the e2e time budget; add 'Connector Test Suite' and 'Connector Job' to GLOSSARY.md next to 'Verified Source'.

**Files / areas**
- `tests/connectors/conftest.py`
- `tests/connectors/dialects/`
- `tests/connectors/test_sync.py`
- `tests/connectors/test_checks_and_breaking_changes.py`
- `tests/connectors/test_unreachable_and_test_connection.py`
- `pyproject.toml`
- `.github/workflows/ci.yml`
- `docs/adr/0020-mysql-and-sql-server-sources-through-pip-only-drivers.md`
- `GLOSSARY.md`

**How to verify**
- **One shared suite proves every Source behavior on real databases** — `uv run pytest tests/connectors --collect-only -q` with both DSNs set lists every test id twice, once with '[mysql]' and once with '[mssql]', and no test file is per-database.
- **Missing DSN fails loudly; bare pytest does not collect connectors** — `env -u ADOPS_TEST_MYSQL_DSN uv run pytest tests/connectors -k mysql -x` exits non-zero with 'failed' (not 'skipped') and the output contains 'docker run'.
- **Three connector runs are green in CI well under 20 minutes** — `gh run list --branch <feature-branch> --workflow ci.yml --limit 1` and `gh run view <id> --json jobs --jq '.jobs[]|{name,conclusion,startedAt,completedAt}'` show connector-mysql (mysql 8.4), connector-mysql (mariadb 11.4) and connector-mssql all with conclusion 'success', each under 15 minutes wall time.
- **Existing CI jobs and Server image are unchanged** — `git diff main -- .github/workflows/ci.yml` shows only added lines (no '-' lines inside the existing unit or e2e job blocks); the e2e job still has `timeout-minutes: 20`.
- **Decision record quotes measured job durations** — `test -f docs/adr/0020-mysql-and-sql-server-sources-through-pip-only-drivers.md` succeeds.

**Done when** — Green CI jobs connector-mysql (MySQL 8.4 and MariaDB 11.4) and connector-mssql in .github/workflows/ci.yml, each running the shared tests/connectors suite against its own real database in under 20 minutes, with their measured durations recorded in docs/adr/0020-mysql-and-sql-server-sources-through-pip-only-drivers.md. And every check under *How to verify* passes its bar.

**Depends on** — Strip MySQL type noise from Schema Snapshots, Connect Sync Steps to MySQL and SQL Server, Add a Source probe for test-connection

**Guards**
- g4: the e2e matrix job and its 20-minute timeout are left untouched; new jobs use `uv sync --locked`; ci.yml edits only add the two jobs.
- g5: connector fixtures fail, never skip, when ADOPS_TEST_MYSQL_DSN or ADOPS_TEST_MSSQL_DSN is missing; the e2e skip pattern is not copied.
- g2: connector jobs run without --cov so fail_under=100 does not apply to a partial run; any fix made in src/adops for a dialect quirk gets a tests/unit test.
- g1: ruff check also covers tests/connectors and stays clean.
- g3: no template file changes.

<details><summary>Reference — full rubric</summary>

**One shared suite proves every Source behavior on real databases** (`shared-suite-covers-behaviors`, min 8) — tests/connectors contains one set of tests, parameterized by a source_kind fixture with ids 'mysql' and 'mssql', that drive DltSync and run_pipeline in process and cover Full Refresh, Incremental Sync on an integer id and on a datetime cursor, stable Schema Snapshots, built-in Checks including source_not_empty, dropped and retyped column Breaking Changes that stop later Steps, EmptySourceTableError, sanitized SourceUnreachableError, and check_connections reporting reachable.

Pass:
- `uv run pytest tests/connectors --collect-only -q` with both DSNs set lists every test id twice, once with '[mysql]' and once with '[mssql]', and no test file is per-database.
- Per-database differences live only in tests/connectors/dialects/mysql.py and mssql.py, which expose the same function names (`grep -n '^def ' tests/connectors/dialects/*.py` shows matching lists).
- The Incremental tests assert the second run's loaded row count equals only the rows inserted between runs, for both the integer and the datetime cursor.
- The Breaking Change tests assert the Step halts AND a later Step in the same Pipeline did not run (its status/Run Log entry is absent or skipped).
- The unreachable test asserts the exact message 'Source <name> is unreachable' and runs assert_no_secret (or an equivalent sentinel check) over the error and the captured logs.
- Score 10 only if the snapshot-stability test reflects the same table twice and asserts equal TableShape, and a retype test asserts the reported column and old/new normalized types.

Fails when:
- The Incremental test only asserts the second run 'succeeded', so a cursor dlt silently ignores on SQL Server (full reload each run) passes.
- The dropped-column test checks that a Breaking Change was recorded but not that the downstream Step was skipped.
- Tests create tables in a schema named after the Pipeline on MySQL, where schema == database, so the suite passes only because it leaks tables between parameter runs.

**Missing DSN fails loudly; bare pytest does not collect connectors** (`fixture-fails-never-skips`, min 9) — The source_kind fixture calls pytest.fail with a docker run hint when ADOPS_TEST_MYSQL_DSN or ADOPS_TEST_MSSQL_DSN is unset, and pyproject's testpaths keeps a bare `pytest` from collecting tests/connectors.

Pass:
- `env -u ADOPS_TEST_MYSQL_DSN uv run pytest tests/connectors -k mysql -x` exits non-zero with 'failed' (not 'skipped') and the output contains 'docker run'.
- `grep -rn "pytest.skip\|skipif\|importorskip" tests/connectors` returns nothing.
- `python -c "import tomllib;print(tomllib.load(open('pyproject.toml','rb'))['tool']['pytest']['ini_options']['testpaths'])"` prints ['tests/unit', 'tests/e2e'].
- `uv run pytest --collect-only -q | grep -c tests/connectors` prints 0.

Fails when:
- The e2e skip pattern was copied, so a CI job with a typo in the DSN env name goes green with every test skipped.
- The fixture fails only for the mysql parameter; a missing mssql DSN raises a KeyError deep in the sqlalchemy URL builder with no hint.

**Three connector runs are green in CI well under 20 minutes** (`connector-jobs-green-and-fast`, min 8) — ci.yml has a connector-mysql job matrixed over mysql:8.4 and mariadb:11.4 and a connector-mssql job on mcr.microsoft.com/mssql/server:2022-latest, each with a health-checked service, `uv sync --locked`, `timeout-minutes: 15`, no --cov, and all three runs succeed on the draft PR.

Pass:
- `gh run list --branch <feature-branch> --workflow ci.yml --limit 1` and `gh run view <id> --json jobs --jq '.jobs[]|{name,conclusion,startedAt,completedAt}'` show connector-mysql (mysql 8.4), connector-mysql (mariadb 11.4) and connector-mssql all with conclusion 'success', each under 15 minutes wall time.
- The same `gh run view` output shows the unit job and both existing e2e matrix jobs with conclusion 'success'.
- Each connector job's log shows a nonzero count of passed tests and 0 skipped (`gh run view --log --job <id> | grep -E 'passed|skipped'`).
- `grep -nE "mysql:8.4|mariadb:11.4|mssql/server:2022-latest" .github/workflows/ci.yml` finds all three images, each service block having a health check (mysqladmin ping / healthcheck.sh / sqlcmd).
- The connector job steps run `uv run pytest tests/connectors -k mysql` / `-k mssql` without `--cov` and use the same pinned action SHAs and uv version as the unit job (diff of `uses:` lines shows no new unpinned action).

Fails when:
- The MariaDB matrix entry reuses `mysqladmin ping` as its health check, which the mariadb:11.4 image does not ship, so the service never becomes healthy and the job times out.
- The mssql health check has a short retry budget, so the SQL Server container is still starting when tests run and the job flakes red on cold runners.
- `-k mysql` also selects nothing because test ids use 'MySQL', so the job passes with '0 selected' and proves nothing.

**Existing CI jobs and Server image are unchanged** (`existing-gates-untouched`, min 9) — The ci.yml diff only adds the two connector jobs; the unit job, the 2-entry e2e matrix and its 20-minute timeout, the Server Dockerfile template and the demo project are unchanged, and any dialect-quirk fix in src/adops has a matching tests/unit test.

Pass:
- `git diff main -- .github/workflows/ci.yml` shows only added lines (no '-' lines inside the existing unit or e2e job blocks); the e2e job still has `timeout-minutes: 20`.
- `git diff main --stat -- src/adops/templates` is empty.
- For every file under src/adops/ changed in this phase, `git diff main --stat -- tests/unit` shows a changed test file covering it.
- `gh pr view <pr> --json isDraft,state` returns isDraft true and state OPEN (nothing merged).

Fails when:
- A dialect quirk (MySQL reporting 'datetime(6)' for the cursor) is patched in dlt_sync.py with no unit test, so the unit job drops below 100% coverage.
- The connector jobs are added as extra entries in the existing e2e matrix, so they inherit the Docker e2e setup and its 20-minute budget instead of running separately.

**Decision record quotes measured job durations** (`measured-durations-recorded`, min 8) — docs/adr/0020-mysql-and-sql-server-sources-through-pip-only-drivers.md exists, records PyMySQL/pymssql as always-installed pip-only drivers with no Dockerfile change and Sources-only scope, and quotes per-job durations that match the green CI run.

Pass:
- `test -f docs/adr/0020-mysql-and-sql-server-sources-through-pip-only-drivers.md` succeeds.
- The ADR names a duration for each of the three connector runs (mysql 8.4, mariadb 11.4, mssql), and each figure is within one minute of the startedAt/completedAt difference shown by `gh run view <id> --json jobs` for the cited run id.
- The ADR cites the CI run id or URL so the numbers can be rechecked.
- `grep -n "Connector Test Suite\|Connector Job" GLOSSARY.md` finds both terms.

Fails when:
- The ADR states estimated durations ('about 5 minutes') written before the CI run, which do not match the actual job timings.
- The ADR quotes only the mysql job duration because the mssql job was still red when it was written.

Healer hint: If connector-mssql times out or flakes, give the service health check a long retry budget using the image's sqlcmd path (/opt/mssql-tools18/bin/sqlcmd -C) and give the MariaDB entry its own `healthcheck.sh --connect --innodb_initialized` check instead of mysqladmin ping.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| needs: Source connection model accepts mysql/mssql | missing — Environment.sources is typed dict[str, PostgresConnection] (environment.py:82). PostgresConnection (lines 23-48) is the only model with host/port/database/user/password_env and literal-password rejection. The only discriminated union is WarehouseConnection (lines 60-75) with custom_error_type='warehouse_type' and message 'type must be one of: ' + WAREHOUSE_TYPES. | src/adops/domain/environment.py | Add MySqlConnection and MsSqlConnection (or one shared SQL connection base with a Literal type) plus a SourceConnection union with SOURCE_TYPES and a 'source_type' custom error, built like WarehouseConnection. Keep targets as dict[str, PostgresConnection] (Reverse Sync stays Postgres-only). |
| needs: loader strips union tags for sources | missing — loader._is_union_tag (loader.py:108-115) strips the pydantic union tag only for ('environments', <env>, 'warehouse'); errors on a discriminated sources.<name> would show a stray tag segment in the YAML path. | src/adops/domain/loader.py | Extend _is_union_tag for before[2]=='sources' with SOURCE_TYPES; add tests like test_environment.py:106 for 'environments.dev.sources.shop: type must be one of: postgres, mysql, mssql'. |
| conflict: one source kind per DltSync instance | DltSync takes a single source_kind: str = 'postgres' in its constructor (dlt_sync.py:163,172) used for every step (176,190). run_command.build_sync (run_command.py:127-143) never passes it. A Pipeline can have several Sync Steps reading different Sources (run_pipeline.py:895-906 resolves each step's Source). ResolvedConnection (application/ports.py:19-33) has no kind field. | src/adops/infrastructure/dlt_sync.py | The Source kind must travel with each step's connection: add kind (default 'postgres') to ResolvedConnection, set by secrets.resolve_connection from connection.type; preflight/sync call source_engine(source.kind or the ctor override). Keep the ctor override for the SQLite test stand-in. |
| needs: engine factories for mysql/mssql | missing — SOURCE_ENGINES (dlt_sync.py:112-115) has only 'postgres' (_postgres_engine, postgresql+psycopg, lines 62-72) and 'sqlite' (test stand-in). source_engine (123-126) raises UnknownConnectionKindError otherwise. SQLAlchemy 2.1.9 ships mysql/pymysql and mssql/pymssql dialects. | src/adops/infrastructure/dlt_sync.py | Add _mysql_engine (mysql+pymysql) and _mssql_engine (mssql+pymssql) via sa.URL.create. Unit-cover them like _postgres_engine (engine against an unreachable host, assert dialect; test_dlt_sync.py:570,935). Driver must be installed because create_engine imports the DBAPI. |
| needs: pymysql and pymssql in pyproject/uv.lock | missing — no MySQL/SQL Server driver in pyproject or uv.lock. Present: dlt 1.32.0, sqlalchemy 2.1.9, psycopg 3.3.9; requires-python >=3.12. Verified on PyPI by the orchestrator: pymssql 2.4.6 ships cp312 wheels for manylinux x86_64/aarch64, musllinux, macOS arm64/x86_64 and Windows; PyMySQL 1.2.4 is a pure-Python wheel. | pyproject.toml | Add pymysql and pymssql as plain dependencies with bounds and run uv lock in the same phase (g4 uv sync --locked). Update pyproject description/keywords that say Postgres only. |
| needs: dlt sql_database supports mysql/mssql | present — dlt 1.32.0 sql_database; helpers.py:825-849 already registers an MSSQL column_reflect listener (MONEY->Numeric). sql_table is called with no schema (dlt_sync.py:334-348), so dlt reflects the default schema: the URL database on MySQL, dbo on SQL Server. | .venv/lib/python3.12/site-packages/dlt/sources/sql_database/helpers.py | No new Sync engine or port. Connector fixtures create tables in the default schema; non-default schemas are out of scope. |
| needs: table naming / schema qualification | present — SyncTable.name (pipeline.py:117) is a bare lowercase identifier ('^[a-z][a-z0-9_]*$', names.py:1); no 'public.' prefix anywhere in the Source path. | src/adops/domain/pipeline.py | No schema mapping needed; connector suite creates lowercase tables. |
| Source-side SQL in SourceFacts measurement | _source_row_count (dlt_sync.py:396-399) uses sa.select(count).select_from(sa.table(name)); _source_facts (374-393) uses sa.inspect has_table/get_columns; _cursor_start (321-331) uses get_columns python_type; _reach_source (351-358) only connects. No Postgres-only SQL on the Source side. Postgres-specific SQL (430-528) is Warehouse-side only. | src/adops/infrastructure/dlt_sync.py | SourceFacts and preflight should work unchanged; the connector suite proves it. Verify _cursor_start python_type on MSSQL DATETIME2 and MySQL DATETIME. |
| Schema Snapshot type names are dialect strings | _source_facts produces types via normalize_column_type(column['type'].compile(dialect=engine.dialect)) (dlt_sync.py:388-390). normalize_column_type (schema_snapshot.py:38-51) lowercases, keeps parameters, maps Postgres aliases only (_TYPE_ALIASES lines 11-33). MySQL compiles VARCHAR with COLLATE/CHARACTER SET suffixes, TINYINT(1), DATETIME(fsp), INTEGER(11) display widths on older servers; SQL Server gives NVARCHAR(max), DATETIME2, BIT, MONEY. | src/adops/domain/schema_snapshot.py | Plan a pure-domain normalization step (strip COLLATE/CHARACTER SET, decide display widths) with domain unit tests plus a connector assertion that two preflights give equal shapes. Do not change existing Postgres aliases (would alter stored snapshots; TableShape re-normalizes stored types in __post_init__). |
| Breaking Change comparison | find_breaking_changes (schema_snapshot.py:84-97) compares normalized strings, flags dropped and retyped columns, ignores _dlt_ columns. Snapshots keyed per (warehouse, pipeline, source, table). | src/adops/domain/schema_snapshot.py | Detection works for any dialect once strings are stable; any new rule must leave existing Postgres outputs byte-identical. |
| Unreachable-Source mapping and sanitization | Driver-independent: _reach_source catches any Exception -> SourceUnreachable (dlt_sync.py:351-358); DltSync._guarded (221-235) replaces other exceptions with fixed 'preflight failed\|load failed'; run_pipeline.py:414-415 maps to SourceUnreachableError; MCP _sanitized_errors (mcp_server.py:510-525). | src/adops/infrastructure/dlt_sync.py | No exception lists to extend. Connector suite reuses assert_no_secret / assert_project_holds_no_secret (test_dlt_sync.py:611-624) with a sentinel password. |
| needs: test-connection for mysql/mssql | missing — ConnectionProbe protocol (connection_check.py:40-45) has only postgres() and duckdb(). DriverConnectionProbe.postgres (connection_probe.py:17-29) uses psycopg.connect. check_connections sends every Source to _check_postgres (connection_check.py:56-64,87-99). dbt_transform.py:130 uses probe.postgres for the Warehouse. MCP test-connection reaches this via environment_connection_check (mcp_server.py:401-425). | src/adops/application/connection_check.py | Add a Source probe method taking the kind (e.g. probe.source(connection)) implemented in infrastructure with source_engine(kind, conn).connect() and a connect timeout; keep Warehouse/Target on postgres(). Extend FakeProbe in tests/unit/application/test_connection_check.py; cover with an unreachable host as test_connection_probe.py does. |
| needs: secrets resolution for new connection types | present but Postgres-typed — secret_references(...sources: Sequence[PostgresConnection]...) and resolve_connection(connection: PostgresConnection) (application/secrets.py:50-78). Callers: run_pipeline.py:895-906, accept_schema.py:84-89, interface/project_secrets.py:12-17, mcp_server.py:579-590. | src/adops/application/secrets.py | Widen hints to the SourceConnection union; resolve_connection copies connection.type into ResolvedConnection.kind. Secret redaction then covers new Sources automatically. |
| domain/assistant_access.py shared-database identity | refuse_shared_dev_connection builds keys only from warehouse and targets (assistant_access.py:111-113); _connection_key (125-133) hard-codes ('postgres', host, port, database). Sources are not part of it. | src/adops/domain/assistant_access.py | No change needed for Sources beyond a type-hint import if PostgresConnection is refactored. |
| validate / ensure_sources_defined | adops validate checks only that each Sync Step's source name exists (validate_command.py:176-186 -> loader.ensure_sources_defined). Source type is validated by pydantic loading adops.yaml. | src/adops/interface/validate_command.py | Once the union and loader tag handling exist, validate accepts mysql/mssql and reports unknown types; no validate-specific code. |
| Existing unit tests use SQLite as the Source stand-in | shop fixture in tests/unit/infrastructure/test_dlt_sync.py (100-130) uses a SQLite Source with source_kind='sqlite' and DuckDB warehouse. Postgres Source code is covered only by engine construction/dialect compile against unreachable_postgres() and unreachable-source tests. tests/unit/conftest.py postgres fixture calls pytest.fail when ADOPS_TEST_POSTGRES_DSN is missing (95-133). | tests/unit/infrastructure/test_dlt_sync.py | g2 100% can be met without MySQL/SQL Server services via unreachable hosts, SQLite, fakes and pure domain tests. Connector fixtures copy the pytest.fail-on-missing-DSN pattern (g5). |
| guard g2: unit coverage 100% line+branch | [tool.coverage] branch=true, source=['adops'], fail_under=100, excludes only TYPE_CHECKING. Unit job runs pytest tests/unit --cov. | pyproject.toml | Every new src/adops branch needs a tests/unit test. Connector jobs must not run with --cov (or pass --no-cov), since a partial run would fail fail_under=100. |
| guard g4 / needs: pytest config for tests/connectors | present with gaps — testpaths=['tests'], addopts='--strict-markers', only marker 'e2e'. CI passes explicit paths, so tests/connectors/ is not collected by the unit job, but a bare pytest run would collect it and its fail-not-skip fixtures would fail without DSNs. | pyproject.toml | Register a 'connector' marker if used; narrow testpaths or document that connector tests run only via pytest tests/connectors. Each connector job runs pytest tests/connectors with ADOPS_TEST_MYSQL_DSN / ADOPS_TEST_MSSQL_DSN. |
| guard g4: CI structure for new jobs | ci.yml: unit job (postgres:17-alpine service, uv sync --locked, ruff, unit+cov, wheel template grep) and e2e matrix (2 entries, timeout-minutes 20). Actions pinned by SHA (checkout v7.0.1, setup-uv v10.3.3, uv 0.11.32); permissions contents: read. | .github/workflows/ci.yml | Add separate jobs connector-mysql and connector-mssql copying the services + health-check pattern (mysql:8 or mariadb:11 with mysqladmin ping; mcr.microsoft.com/mssql/server:2022-latest with ACCEPT_EULA=Y, MSSQL_SA_PASSWORD, long health retries), same pinned SHAs, uv sync --locked, timeout well under 20. Do not modify the e2e matrix. |
| guard g5: domain/application purity | tests/unit/domain/test_domain_purity.py lets domain/ import only stdlib subset, pydantic, yaml, adops.domain; decisions keep dlt/sqlalchemy out of application/. | tests/unit/domain/test_domain_purity.py | Dialect type normalization must be pure string rules in domain/schema_snapshot.py; driver/dialect code stays in infrastructure (dlt_sync.py, connection_probe.py). |
| guard g3: wheel template listing | Unit job greps the wheel for a fixed list of template files. Server Dockerfile template is python:3.12-slim + pip install adops. | src/adops/templates/server/Dockerfile | With manylinux wheels the slim image needs no change. Commented examples in existing plain/adops.yaml need no new listing; a new template file would. |
| missing guard: e2e fixture skips locally | tests/e2e/conftest.py:24-27 skips when Docker is missing outside CI — a CI-only exception to g5 not recorded in the guards file. | tests/e2e/conftest.py | Connector fixtures must not copy the skip pattern; follow tests/unit/conftest.py _test_postgres_dsn (pytest.fail with a local docker run hint). |
| Docs naming Source types | README.md line 11 says data comes from your app's Postgres database and line 61 says 'Sources are Postgres today'. Template adops.yaml files show only type: postgres. No adops.yaml reference doc under docs/. GLOSSARY.md defines Verified Source (line 41). | README.md | Update README lines 11/61 with mysql/mssql keys, optionally commented examples in plain/adops.yaml, pyproject description; record pymysql/pymssql + connector harness in an ADR or ADR-0012 addendum. |
| conflict: SQLite kind lives in production SOURCE_ENGINES | 'sqlite' is registered in SOURCE_ENGINES (dlt_sync.py:114) only for tests; pydantic Literal blocks it in adops.yaml. | src/adops/infrastructure/dlt_sync.py | Keep the DltSync source_kind override so SQLite unit tests keep working; do not add sqlite to SOURCE_TYPES. |
| needs: e2e-budget blocker record | present — MAP.md #24 and blockers list the h1/h2 'how long and stable is the Docker E2E job' question as settled by #24; decisions record the 2-job e2e matrix at 19 of 20 min. | docs/roadmaps/agentic-dataops/MAP.md | The final phase records measured connector-job durations from a CI run to resolve the h1/h2 blocker. |

## Repo guards this plan works under

| What it enforces | When | Defined in | Phases touching it |
|---|---|---|---|
| uv run ruff check must pass (rules E,F,W,I,B,UP, line length 100). | on pull request and push to main | `.github/workflows/ci.yml (job unit)` | 1, 2, 3, 4, 5 |
| tests/unit must pass with 100% line+branch coverage of the adops package (fail_under = 100), with a Postgres service at ADOPS_TEST_POSTGRES_DSN; only 'if TYPE_CHECKING:' is excluded. | on pull request and push to main | `.github/workflows/ci.yml (job unit) + pyproject.toml [tool.coverage]` | 1, 2, 3, 4, 5 |
| The built wheel must contain every listed demo and plain template file. | on pull request and push to main | `.github/workflows/ci.yml (job unit, step 'Project templates ship in the wheel')` | 3, 5 |
| Docker e2e jobs (tests/e2e -m e2e) must pass within timeout-minutes 20 each; uv sync --locked means uv.lock must match pyproject.toml. | on pull request and push to main | `.github/workflows/ci.yml (job e2e, 2-entry matrix)` | 3, 5 |
| domain/ and application/ import no framework (dlt, sqlalchemy, dagster, typer, os.environ); no 'pragma: no cover' except TYPE_CHECKING; Check verdicts come only from pure domain rules; real-database test fixtures fail, never skip, when their DSN is missing. | on review / planning | `docs/roadmaps/agentic-dataops/decisions.md (horizon 1, horizon 5)` | 1, 2, 3, 4, 5 |

## Out of Scope

- Oracle Source — the user excluded it from this horizon.
- MySQL/SQL Server as a Reverse Sync target — the user confirmed Reverse Sync stays Postgres-only; a later horizon.
- MySQL/SQL Server as a Warehouse — the vision fixes Warehouses to Postgres and DuckDB; big-data Warehouses deferred in ADR-0019.
- Running the new Sources through Dagster Server, dbt Transforms or the full demo Docker e2e — the user limited proof to the connector harness so the 20-minute e2e jobs are not touched.
- Adding MySQL or SQL Server to the demo project, its docker-compose.yml or the init templates — the demo shop stays Postgres.
- Optional install extras or Dockerfile changes for drivers — the user chose always-installed runtime dependencies.
- MongoDB, REST API Sources, CDC Sync and PyAirbyte Community Sources — MAP #29 and later; they reuse this harness afterwards.
- Heavy-read (ADR-0018) tuning for the new Sources — the harness proves correctness, not big-table performance.
- pyodbc / Microsoft ODBC driver, Windows or Azure AD auth for SQL Server — the user chose pymssql with SQL logins only.
- TLS/SSL connection options or connection-string Sources — the same field set as Postgres keeps scope bounded.
- Running the connector suite on an AWS or real-runner trial or a soak — CI service containers are the agreed proof.
- Commented mysql/mssql examples in src/adops/templates/plain/adops.yaml — gate 2 (needed now): README carries the example and no phase depends on the template; also keeps g3 risk at zero.
- Separate application-only phase for ResolvedConnection.kind — gate 4 (ceremony): a one-field change consumed only together with the engine factories, folded into the Sync slice.
- Shared-database identity for Sources in domain/assistant_access.py — gate 1 (asked for): discovery shows Sources are not part of the dev-vs-stage/prod key, so nothing changes.
- validate-specific code for Source types — gate 4 (ceremony): pydantic loading via the new union already makes `adops validate` accept mysql/mssql and reject unknown types.
- Non-default schema support (MySQL databases other than the URL one, SQL Server schemas other than dbo) — gate 1/2: out of scope; Sync Tables are bare lowercase names and the suite uses default schemas.
- Separate 'Document MySQL and SQL Server Sources' phase — folded by the phase cap (6 > 5 target): README update moved into the Sync phase, ADR-0020 + glossary into the Connector Jobs phase, which owns the measured durations.

## Success Criteria

- Done when ALL of these hold: (1) In adops.yaml, `sources:` accepts `type: mysql` and `type: mssql` connections (host/port/database/user/password_env, literal passwords rejected) next to `type: postgres`. `adops validate` accepts them, and an unknown type gets a clear error listing the allowed types. (2) pymssql and a pure-pip MySQL driver are plain runtime dependencies in pyproject.toml, and uv.lock is regenerated so `uv sync --locked` passes. No optional extras are added, no system package or ODBC driver is needed, and the generated Server Dockerfile is unchanged. (3) A Pipeline whose Sync Step reads a MySQL/MariaDB table or a SQL Server table loads it into the Warehouse by both Full Refresh and Incremental Sync. A second Incremental run loads only the new rows. (4) For both databases, the built-in Checks (including source_not_empty) give the same verdicts as on Postgres. A dropped column and a retyped column each halt the Step as a Breaking Change, and later Steps do not run. An empty Source table fails with EmptySourceTableError. An unreachable Source raises SourceUnreachableError with the fixed sanitized message 'Source <name> is unreachable', and no secret value appears in any output. (5) test-connection reports mysql and mssql Sources as reachable or unreachable. (6) One shared Connector Test Suite, parameterized by Source type, runs in two new CI jobs: mysql (or mariadb) and mssql. Each job has its own service container, passes green, and stays well under 20 minutes. The fixture fails, never skips, when its DSN is missing. No Dagster Server, dbt or demo e2e runs in these jobs. (7) Existing gates stay green: ruff, unit tests at 100% line+branch coverage with only TYPE_CHECKING excluded, the wheel-template check, and both existing e2e matrix jobs unchanged. The domain and application layers still import no driver or framework. (8) The h1/h2 e2e-budget blocker is resolved with measured job durations. The README/docs name the new Source types and their connection keys.
- Add MySQL and SQL Server Source connection types: A `SourceConnection` union (postgres | mysql | mssql) in src/adops/domain/environment.py that `Environment.sources` uses, with domain tests proving the new types load and an unknown type is rejected with the allowed-types message.
- Strip MySQL type noise from Schema Snapshots: `normalize_column_type` in src/adops/domain/schema_snapshot.py strips MySQL collation, character-set and integer display-width noise while leaving every Postgres result unchanged, proven by domain unit tests.
- Connect Sync Steps to MySQL and SQL Server: `DltSync` in src/adops/infrastructure/dlt_sync.py selects the mysql+pymysql or mssql+pymssql Source Engine per Sync Step from `ResolvedConnection.kind`, with pymysql and pymssql locked in uv.lock and unit tests covering every new branch.
- Add a Source probe for test-connection: `DriverConnectionProbe.source` in src/adops/infrastructure/connection_probe.py, used by `check_connections` for every Source, with unit tests showing mysql and mssql Sources reported reachable or unreachable.
- Test new Sources in Connector CI Jobs: Green CI jobs connector-mysql (MySQL 8.4 and MariaDB 11.4) and connector-mssql in .github/workflows/ci.yml, each running the shared tests/connectors suite against its own real database in under 20 minutes, with their measured durations recorded in docs/adr/0020-mysql-and-sql-server-sources-through-pip-only-drivers.md.

## Alignment Preview

Shown once; the user accepted it with no redirect. Concerns raised and resolved by user answers: phase 5 needs a branch push (user allowed branch + draft PR); phase 5 is the heaviest (dialect-quirk fixes limited to small unit-tested fixes in existing modules); MariaDB support would be claimed untested (user chose to test MariaDB 11.4 too). Stage 3 proposed 6 phases; the Documentation phase was folded into phases 3 and 5 to hit the 5-phase target.

## Quality Gate

Full path, one critic pass. 11 dimensions scored, all passing: 0 blockers, 0 majors, 10 minor notes kept as accepted debt (not healed): phase 5 is wide (suite + jobs + ADR + glossary); phase 4 depends on Source connection types redundantly; Source probe rubric leaves the unknown-kind outcome open (False vs UnknownConnectionKindError) — pick one when executing; phase 3's driver dimension also checks the README; no phase explicitly marks the h1/h2 e2e-budget blocker resolved — do it at horizon closure with a pointer to ADR-0020 and the CI run id. No verification or heal call was needed. Verdict: passed.

## Cost

6 Agent calls against a stated budget of 8–10 (Stage 1, Discovery, Stage 3, preview concerns, Stage 4, critic). Stage 2 and Stage 3.5 skipped (Discovery ran; nothing was deferred by size); no verify, patch or heal call.

## Full analysis

**Domain shape:** business — The objective extends DataOps rules a data-engineering expert recognizes to new Source kinds: built-in Checks, Breaking Change halting downstream Steps, Full Refresh and Incremental Sync, and sanitized unreachable-Source errors; the CI harness is only the proof mechanism.

**Objective:** Add MySQL/MariaDB (`type: mysql`) and SQL Server (`type: mssql`, via pymssql) as Sources that Sync through the same dlt path as Postgres, with the same built-in Checks, Schema Snapshot and Breaking Change detection, test-connection and sanitized errors. Prove each one in its own CI job by running one shared Connector Test Suite against a real database service container. This is horizon 27's slice of vision success criterion 10 ('every Verified Source passes the E2E suite') and settles the h1/h2 question about the 20-minute e2e budget.

**Success definition:** Done when ALL of these hold: (1) In adops.yaml, `sources:` accepts `type: mysql` and `type: mssql` connections (host/port/database/user/password_env, literal passwords rejected) next to `type: postgres`. `adops validate` accepts them, and an unknown type gets a clear error listing the allowed types. (2) pymssql and a pure-pip MySQL driver are plain runtime dependencies in pyproject.toml, and uv.lock is regenerated so `uv sync --locked` passes. No optional extras are added, no system package or ODBC driver is needed, and the generated Server Dockerfile is unchanged. (3) A Pipeline whose Sync Step reads a MySQL/MariaDB table or a SQL Server table loads it into the Warehouse by both Full Refresh and Incremental Sync. A second Incremental run loads only the new rows. (4) For both databases, the built-in Checks (including source_not_empty) give the same verdicts as on Postgres. A dropped column and a retyped column each halt the Step as a Breaking Change, and later Steps do not run. An empty Source table fails with EmptySourceTableError. An unreachable Source raises SourceUnreachableError with the fixed sanitized message 'Source <name> is unreachable', and no secret value appears in any output. (5) test-connection reports mysql and mssql Sources as reachable or unreachable. (6) One shared Connector Test Suite, parameterized by Source type, runs in two new CI jobs: mysql (or mariadb) and mssql. Each job has its own service container, passes green, and stays well under 20 minutes. The fixture fails, never skips, when its DSN is missing. No Dagster Server, dbt or demo e2e runs in these jobs. (7) Existing gates stay green: ruff, unit tests at 100% line+branch coverage with only TYPE_CHECKING excluded, the wheel-template check, and both existing e2e matrix jobs unchanged. The domain and application layers still import no driver or framework. (8) The h1/h2 e2e-budget blocker is resolved with measured job durations. The README/docs name the new Source types and their connection keys.

| Term | Meaning |
|---|---|
| Source | A database adops reads tables from in a Sync Step, now of type postgres, mysql (MySQL/MariaDB) or mssql (SQL Server), declared in adops.yaml with a Secret Reference password. |
| Sync | The Step that copies Source tables into the Warehouse's raw_<source> schema through dlt, as a Full Refresh or an Incremental Sync driven by an Incremental Cursor. |
| Check | A built-in or user verdict over measured SourceFacts/LoadFacts, decided only by pure domain rules; a failed Check stops later Steps. |
| Breaking Change | A dropped or retyped Source column, found by comparing the Source schema with the Environment's Schema Snapshot; it halts the Step and downstream Steps until accepted. |
| Schema Snapshot | The saved column names and types of a Sync table in adops._adops_schema_snapshots, compared on each run to detect Breaking Changes. |
| Source Engine | The per-type driver factory (SQLAlchemy engine) that the Sync adapter and test-connection use to reach a Source: psycopg, PyMySQL or pymssql. |
| Connector Test Suite | One shared, Source-type-parameterized test suite covering Full Refresh, Incremental Sync, built-in Checks, Breaking Change, empty table and unreachable Source, run against each real database. |
| Connector Job | A separate CI job that starts one database as a service container and runs the Connector Test Suite against it, outside the 20-minute Docker e2e jobs. |

**Assumptions**
- confirmed: SQL Server driver is pymssql (pip-only wheel, no ODBC driver, no system packages)
- confirmed: Oracle is not in this horizon
- confirmed: drivers are always-installed runtime dependencies; no extras; Server Dockerfile unchanged
- confirmed: Sources only; Reverse Sync stays Postgres-only
- confirmed: proof is one shared Connector Test Suite run against each real database in its own CI job; no Dagster Server, dbt or demo e2e in those jobs
- Both new Sources use the existing dlt + SQLAlchemy Source path (SOURCE_ENGINES in infrastructure/dlt_sync.py). Each one is an engine factory: mysql+pymysql and mssql+pymssql. No new Sync port or second Sync engine is needed.
- Source connections move from `dict[str, PostgresConnection]` to a discriminated union (postgres | mysql | mssql) with the same fields and Secret Reference rule. The Warehouse union stays postgres | duckdb.
- Schema Snapshots and Breaking Change detection compare reflected column names and types; type names are normalized per dialect so an unchanged MySQL/SQL Server table never shows up as a false retype. Any new normalization lives in pure domain rules (ADR-0013).
- The Incremental Cursor column types used in the suite (integer id or datetime/timestamp) work through dlt's sql_database incremental on both dialects.
- The connector jobs run on GitHub-hosted ubuntu runners with service containers; mcr.microsoft.com/mssql/server runs there and is healthy within a few minutes.
- Unit coverage of the new code comes from unit tests using fakes and SQLite where possible; real-database runs happen only in the new connector jobs, so the 100% unit coverage gate does not depend on MySQL or SQL Server in the unit job.
- The new connector jobs run on every PR and push to main, like the existing jobs.
- confirmed: the 5-phase cut (Documentation folded into phases 3 and 5)
- confirmed: the MySQL connector job also runs against MariaDB 11.4
- confirmed: phase 5 may push a feature branch and open a draft PR; nothing is merged
- confirmed: PyMySQL driver; connector jobs on every PR, 15-min timeout, no coverage; bare pytest collects only tests/unit and tests/e2e

**Risks**
- Unit coverage at 100% with driver-specific branches: if MySQL/SQL Server code paths can only be exercised against real databases, the unit job would need those services too, or the code has to be shaped so it is covered by fakes. 'pragma: no cover' is forbidden (g2/g5).
- Type normalization drift: SQLAlchemy reflection on MySQL (TINYINT(1)/BOOLEAN, DATETIME precision, VARCHAR collations) and SQL Server (NVARCHAR(max), DATETIME2, BIT) can produce false Breaking Changes or miss a real retype, and can make snapshots taken before this horizon disagree with new ones.
- pymssql wheels must exist for Python 3.12 on every platform the Server image and users need (including arm64 Macs); its past maintenance gaps are a longevity risk.
- The SQL Server container is heavy (~1.5 GB image, 2 GB RAM minimum, slow start) and may not run on an arm64 Mac (OrbStack); check free disk before pulling images.
- Always-installed drivers grow the wheel and Server image and change uv.lock; a version conflict with dlt/dagster/dbt pins would block `uv sync --locked` (g4).
- dlt sql_database quirks per dialect (SQL Server case sensitivity and dbo schema, MySQL database-vs-schema scoping, identity columns) can break Full Refresh or Incremental Sync in ways the Postgres path never showed.
- Sanitized unreachable errors: pymysql/pymssql exception text can include host, user or server messages; the SourceUnreachableError mapping and secret scan must cover the new driver exception classes.
- Shared-connection and Assistant-access rules (domain/assistant_access.py builds a postgres identity tuple; connection_check.py calls probe.postgres only) assume Postgres Sources; if not extended, a mysql/mssql Source could skip the dev-vs-stage/prod data guard or crash test-connection.
- Unknown Source kinds already raise UnknownConnectionKindError at run time; validation must reject unsupported types earlier.
- Two more jobs with database service containers add CI minutes per PR, and a flaky SQL Server start could make main red.
