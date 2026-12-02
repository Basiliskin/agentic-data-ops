# MySQL, MariaDB and SQL Server Sources use pip-only drivers and are proven in their own Connector Jobs

Two Source types join Postgres: `mysql` covers MySQL and MariaDB through PyMySQL, and `mssql` covers SQL Server through pymssql. Both drivers are plain runtime dependencies with no extras. They install from wheels with pip, so a user needs no ODBC driver or system package, and the Server Dockerfile (python:3.12-slim + `pip install adops`) is unchanged. The new types are Sources only: Warehouses stay Postgres or DuckDB (ADR-0004), and Reverse Sync targets stay Postgres (ADR-0003). They are dlt Verified Sources under ADR-0012 and get the same built-in Checks (ADR-0013) and Breaking Change detection (ADR-0015) as Postgres.

**Proof.** A Postgres Source is proven by the Docker e2e jobs, which already use 19 of their 20 minutes, so the new types do not go there. Instead one shared Connector Test Suite (`tests/connectors`) runs against a real database for each Source type, in process, with no Dagster, dbt or Docker. It covers Full Refresh, Incremental Sync on an integer and a datetime cursor, stable Schema Snapshots, built-in Checks, dropped and retyped columns, an empty table, an unreachable Source, and test-connection. Each Source type runs it in its own Connector Job. If a database DSN is missing, its tests fail; they never skip. The first green run on CI ([run 46919088994](https://github.com/Basiliskin/agentic-data-ops/actions/runs/46919088994), 11 tests per job) measured these durations:

| Connector Job | Database service | Duration |
|---|---|---|
| connector-mysql (mysql 8.4) | mysql:8.4 | 44 s |
| connector-mysql (mariadb 11.4) | mariadb:11.4 | 49 s |
| connector-mssql | mcr.microsoft.com/mssql/server:2022-latest | 52 s |

Each figure is the whole job, service start included. So each new Source type adds about one minute of CI time in parallel and nothing to the e2e budget. That settles the open question of how a new Source fits the e2e time budget: it doesn't need to, because it gets its own Connector Job. Later Sources (MongoDB, ADR-0017; Oracle) reuse the suite by adding a dialect module and a job.

**Considered Options:** mysqlclient or pyodbc (both need system libraries or an ODBC driver, so a pip install alone would not work and the Server image would have to change); optional extras such as `adops[mysql]` (a user who adds a Source would also have to reinstall the tool, for drivers that are small); adding the new databases to the Docker e2e matrix (it would go over the 20-minute budget, and it repeats Dagster and dbt coverage that does not depend on the Source type).
