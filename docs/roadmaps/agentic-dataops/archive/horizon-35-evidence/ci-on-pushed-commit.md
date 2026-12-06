# Horizon 35 — CI on the pushed commit

Commit `4ff6032a27e93d662b5ba3576d51d824ff48933e` (Horizon 35 — Run lifecycle as one application
use case), pushed to main on 2026-12-05.

CI run `47563033621` (workflow `ci`), first attempt, conclusion success, headSha equal to the
commit above. No rerun was needed.

| Job | Selects | Conclusion |
|---|---|---|
| unit (incl. Lint, Identifier Guard, "Project templates ship in the wheel") | — | success |
| e2e (sync and Server on DuckDB) | `test_demo_sync or (test_server and duckdb)` | success |
| e2e (Server on Postgres) | `test_server and postgres` | success |
| connector-mysql (mysql 8.4) | — | success |
| connector-mysql (mariadb 11.4) | — | success |
| connector-mssql | — | success |

The `pages` run `47563033638` on the same commit also succeeded.

Check: `gh run view 47563033621 --json headSha,jobs`.
