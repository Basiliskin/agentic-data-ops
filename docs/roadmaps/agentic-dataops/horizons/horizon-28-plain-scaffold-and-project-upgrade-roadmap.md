# Horizon 28 — Plain Project scaffold and Project Upgrade

## 🎯 What are we trying to achieve?

A plain `adops init` (without `--demo`) gives a Project that works on day one. It includes a small dbt project, a Starter Pipeline that runs green on an empty Warehouse, a dev Postgres Warehouse in docker compose, a ready-to-rename Sync example, and the opt-in Grafana profile. A new `adops upgrade` command brings an existing Project up to the installed release: the Skills, the workflows, the Server config, the Server services in docker-compose and the `adops==` Pin. Before it replaces a file you changed, it saves a `.before-upgrade` backup, so nothing needs hand edits.

## 🧠 Why does this change need to happen?

Today a plain Project has no dbt project and an empty `pipelines/`, so `adops run --all` fails at once and new users have to copy the demo by hand. When a new adops release ships, existing Projects have no upgrade path. Fixes such as stale-run recovery reach them only through hand edits or a re-run of `adops init`. The deploy stop message then sends users to hand-edit instructions. Two open blockers are also closed here: h1 (how dbt models read raw Sync tables) and h3 (a failing dbt source test is reported under the Source name instead of the table name).

## At a glance

- **Phases:** 6 (the user chose one above the 3–5 target)
- **Complexity:** Medium. Mostly templates and one new CLI command. The riskiest part is the text-block edit of docker-compose.yml.
- **Main risk:** Rewriting docker-compose.yml while keeping user services and comments byte-for-byte. Users may have hand-edited services, reordered keys or used anchors, so the tests run on real older compose files taken from git history.
- **Testing focus:** real dbt runs on empty DuckDB and Postgres; upgrade right after init (and a second upgrade) changes nothing; backups hold the exact old bytes; user files are never touched; refusals write nothing; the Pin warning is exactly one stderr line; the playbook anchors match.

## Order of work
```
Phase 1 — Add Starter Pipeline and dbt project
        ↓  (needs Add Starter Pipeline and dbt project)
Phase 2 — Add Sync example and fix source-test names
        ↓  (needs Add Starter Pipeline and dbt project)
Phase 3 — Add grafana profile to Plain Project
        ↓  (needs nothing; independent)
Phase 4 — Point deploy stop message at upgrade playbook
        ↓  (needs Point deploy stop message at upgrade playbook)
Phase 5 — Add adops upgrade command and Pin warning
        ↓  (needs Add adops upgrade command and Pin warning)
Phase 6 — Replace compose Server services during Project Upgrade
```

```mermaid
graph TD
  plain_starter_pipeline_and_dbt_project["Add Starter Pipeline and dbt project (plain-starter-pipeline-and-dbt-project)"]
  plain_sync_example_and_raw_schema_var["Add Sync example and fix source-test names (plain-sync-example-and-raw-schema-var)"]
  plain_grafana_profile["Add grafana profile to Plain Project (plain-grafana-profile)"]
  server_release_upgrade_a_server_playbook["Point deploy stop message at upgrade playbook (server-release-upgrade-a-server-playbook)"]
  project_upgrade_owned_files_and_pin["Add adops upgrade command and Pin warning (project-upgrade-owned-files-and-pin)"]
  project_upgrade_compose_server_services["Replace compose Server services during Project Upgrade (project-upgrade-compose-server-services)"]
  plain_starter_pipeline_and_dbt_project --> plain_sync_example_and_raw_schema_var
  plain_starter_pipeline_and_dbt_project --> plain_grafana_profile
  server_release_upgrade_a_server_playbook --> project_upgrade_owned_files_and_pin
  project_upgrade_owned_files_and_pin --> project_upgrade_compose_server_services
```

### Phase 1 — Add Starter Pipeline and dbt project

Technical ID: `plain-starter-pipeline-and-dbt-project` · Plain Project scaffold (templates/plain + init) · interface · medium

**Goal** — Plain `adops init` (no --demo) writes a Plain Project that holds a starter dbt project, a transform-only Starter Pipeline and a default-profile Postgres `warehouse` compose service on the same `postgres:17-alpine` image as dagster_meta; `adops validate` passes in that Project, and `adops run` of the Starter Pipeline in dev succeeds on an empty Warehouse (Postgres and DuckDB) with no Source set up. tests/unit/interface/test_plain_starter.py passes: a Plain Project from `adops init` validates, and its Starter Pipeline runs green with real dbt on an empty DuckDB and an empty Postgres Warehouse.

**Why** — Today plain `adops init` creates an empty pipelines/ and no dbt project, so `adops run --all` fails with 'No Pipelines in pipelines/' and a plain Project's first Branch run and deploy fail. A Starter Pipeline whose dbt model only selects constants needs no Source table, so a new user gets a green run straight after `docker compose up --wait`. The slice is 13 files but one deliverable: 4 are new template files plus init_command.py and its two tests; the rest are touch-ups the guards force for the new files and service (ci.yml wheel list g3, gitignore and .env.example g8, the adops-setup Skill pair g7, whose step 6 would otherwise tell users the dev Warehouse is not started) and one bookkeeping line.

**Changes**
- Add src/adops/templates/plain/dbt/dbt_project.yml with `profile: adops`, modelled on the demo's; do NOT ship a profiles.yml (DbtTransform in src/adops/infrastructure/dbt_transform.py renders its own into a temp dir, and open blocker h9 forbids a dbt/profiles.yml that could redirect dev).
- Add dbt/models/starter.sql as a constants-only model (e.g. `select 1 as id, 'hello from adops' as message`) so it needs no Source table and runs on an empty Postgres or DuckDB Warehouse.
- Add pipelines/starter.yaml: one Pipeline with exactly one uniquely named `type: transform` step pointing at the dbt project, no Sync step and no `stale_after`; follow the step shape of src/adops/templates/demo/pipelines/shop_sync.yaml. adops.yaml keeps `sources: {}`.
- Add a `warehouse` service to plain docker-compose.yml in the default profile (no `profiles:` key), written out in full rather than copied from the demo (the demo block uses `healthcheck: *pg_ready`, an anchor defined only in the demo's shop service, and mounts the demo-only ./warehouse_init): image `postgres:17-alpine` (the same image as plain dagster_meta, which test_compose_without_a_profile_starts_only_pinned_ready_checked_postgres asserts for every default service), `restart: unless-stopped`, `logging: *logging`, POSTGRES_DB `warehouse`, POSTGRES_USER `warehouse`, POSTGRES_PASSWORD `${WAREHOUSE_PASSWORD:?set WAREHOUSE_PASSWORD in .env}`, ports `"127.0.0.1:${WAREHOUSE_PORT:?set WAREHOUSE_PORT in .env}:5432"`, volume `warehouse_data:/var/lib/postgresql/data` (declared under the top-level `volumes:`), no warehouse_init mount, and an inline healthcheck written like dagster_meta's (`pg_isready -h 127.0.0.1 -U $${POSTGRES_USER} -d $${POSTGRES_DB}`, interval 2s, timeout 5s, retries 30). This matches plain adops.yaml dev (localhost:5432, database and user `warehouse`, password_env WAREHOUSE_PASSWORD).
- Add `WAREHOUSE_PORT=5432` to plain .env.example (WAREHOUSE_PASSWORD is already there) with a one-line comment that it must match the dev port in adops.yaml, so the published host port matches plain adops.yaml dev and every compose variable stays in .env.example.
- Rewrite the step 6 paragraph of adops-setup SKILL.md (lines 83-86: 'In a new Project that was not made from the demo, the dev Warehouse ... is not one of the databases `docker compose` starts') to say `docker compose up --wait` also starts the dev Warehouse that adops.yaml names (localhost:5432), and that only a dev Warehouse the person points elsewhere must be provided by them; make the byte-identical edit in the demo copy (g7).
- Add dbt/target/ and dbt/logs/ to the plain gitignore template so start_repository's `git add --all` never commits dbt build output.
- Remove the `(path / "pipelines").mkdir()` line from init() in src/adops/interface/init_command.py (the template now carries pipelines/); do not add a root dagster.yaml to plain.
- Add every new plain template file to the plain loop of the 'Project templates ship in the wheel' step in .github/workflows/ci.yml.
- Update test_init_command.py on purpose: exact plain listing, gitignore == ['.env', '.adops/', 'dbt/target/', 'dbt/logs/'], and in test_compose_without_a_profile_starts_only_pinned_ready_checked_postgres the plain default services become {dagster_meta, warehouse} (its postgres:17-alpine, pg_isready, restart and rotated-logging checks then cover the warehouse too); keep no-*.py, no-root-dagster.yaml and every-compose-variable-in-.env.example tests green.
- Add tests/unit/interface/test_plain_starter.py: init into tmp, validate_project, then a real dbt run of the Starter Pipeline in dev against DuckDB and against Postgres (ADOPS_TEST_POSTGRES_DSN, fresh database or schema); assert both succeed and run --all no longer fails on 'No Pipelines'.
- Bookkeeping: in docs/roadmaps/agentic-dataops/discoveries.md mark both open first-PR discoveries (red first Branch run; first push starts adops-stage) resolved by h19, which already fixed them in code.

**Files / areas**
- `src/adops/templates/plain/dbt/dbt_project.yml`
- `src/adops/templates/plain/dbt/models/starter.sql`
- `src/adops/templates/plain/pipelines/starter.yaml`
- `src/adops/templates/plain/docker-compose.yml`
- `src/adops/templates/plain/gitignore`
- `src/adops/templates/plain/.env.example`
- `src/adops/templates/plain/.claude/skills/adops-setup/SKILL.md`
- `src/adops/templates/demo/.claude/skills/adops-setup/SKILL.md`
- `src/adops/interface/init_command.py`
- `.github/workflows/ci.yml`
- `tests/unit/interface/test_init_command.py`
- `tests/unit/interface/test_plain_starter.py`
- `docs/roadmaps/agentic-dataops/discoveries.md`

**How to verify**
- **Starter Pipeline runs green on empty DuckDB and Postgres** — `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit/interface/test_plain_starter.py -v` passes, and the output shows separate DuckDB and Postgres cases that both run (none skipped).
- **`docker compose up --wait` provides the dev Warehouse** — `uv run pytest tests/unit/interface/test_init_command.py -v` passes, and test_compose_without_a_profile_starts_only_pinned_ready_checked_postgres asserts that the plain default (no profile) compose services are exactly {dagster_meta, warehouse}, each with image `postgres:17-alpine`, a pg_isready healthcheck, `restart: unless-stopped` and rotated logging.
- **Init output stays clean and committable** — test_init_command.py asserts the exact plain template listing, which includes dbt/dbt_project.yml, dbt/models/starter.sql and pipelines/starter.yaml.
- **Starter Pipeline is transform-only and valid** — `cat src/adops/templates/plain/pipelines/starter.yaml` shows one Pipeline with exactly one step, whose `type` is `transform`. It has no `sync` step and no `stale_after` key.

**Done when** — tests/unit/interface/test_plain_starter.py passes: a Plain Project from `adops init` validates, and its Starter Pipeline runs green with real dbt on an empty DuckDB and an empty Postgres Warehouse. Every check under *How to verify* meets its bar.

**Depends on** — nothing; can start immediately

**Guards**
- g3: every new plain template file is added to the hard-coded plain list in ci.yml's wheel check.
- g8: test_init_command.py assertions (listing, gitignore, plain default compose services {dagster_meta, warehouse}) are updated on purpose; the default-service image stays `postgres:17-alpine`; WAREHOUSE_PORT is added to plain .env.example so the every-compose-variable test stays green; no-.py and no-root-dagster.yaml rules stay green.
- g7: adops-setup SKILL.md is edited byte-identically in plain and demo; the new text quotes no banned commands and names only real MCP tools.
- g2: the init_command.py change stays at 100% line and branch coverage through existing init tests.
- g4: no new e2e job; the proof is unit tests with real dbt.
- g10: no dbt import outside dbt_transform.py and nothing added to domain/ or application/.

<details><summary>Reference: full rubric</summary>

**Starter Pipeline runs green on empty DuckDB and Postgres** (`starter-runs-green-on-empty-warehouses`, min 8) — A Project made by plain `adops init` passes validation, and its Starter Pipeline runs with real dbt in dev on an empty DuckDB Warehouse and on an empty Postgres Warehouse, with no Source, no seed and no manual setup. 10 = both backends proven by tests that use real dbt and fresh databases or schemas, plus `run --all` proven to find the Pipeline; 8 = both backends proven with real dbt; minScore is the acceptable bar.

Pass criteria:
- `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit/interface/test_plain_starter.py -v` passes, and the output shows separate DuckDB and Postgres cases that both run (none skipped).
- Read the test: it calls `init` into a tmp_path with no `--demo`, calls `validate_project` and asserts no problems, then runs the Starter Pipeline through the real DbtTransform. It does not mock dbt or call DbtTransform with a stub runner.
- The Postgres case uses a fresh database or a uniquely named schema, so a table left by an earlier run cannot make it pass.
- A test asserts that `run --all` (or the same Pipeline loader it uses) in the fresh Project finds at least one Pipeline and does not fail with 'No Pipelines in pipelines/'.
- `cat src/adops/templates/plain/dbt/models/starter.sql` shows a model that uses no `source()` or `ref()` to raw data, and `ls src/adops/templates/plain/dbt` shows no profiles.yml.

Failure examples:
- The test passes on DuckDB only and skips Postgres when the DSN is missing, so the Postgres path is never run in the gate.
- The starter model selects from `raw_<x>.table`, which works on the developer's local Warehouse because of leftover data but fails on an empty one.
- A dbt/profiles.yml is shipped 'to make dbt happy', which breaks the h9 rule and could send dev runs to the wrong Warehouse.
- The test asserts the Pipeline YAML loads but never runs dbt, so a broken dbt_project.yml (wrong profile name or model path) is not caught.

**`docker compose up --wait` provides the dev Warehouse** (`zero-setup-compose-warehouse`, min 8) — The plain docker-compose.yml default profile starts a Postgres `warehouse` service on the same `postgres:17-alpine` image as dagster_meta, defined in full in the plain file (inline healthcheck, its own warehouse_data volume, no demo-only anchor or mount), matching plain adops.yaml dev (localhost:5432, database `warehouse`); every variable it reads is in .env.example, and the adops-setup Skill no longer says the dev Warehouse is not started. 10 = the image, healthcheck, port, credentials and volume are all checked by tests and the Skill pair is byte-identical; 8 = the service matches adops.yaml dev, is healthchecked and uses the dagster_meta image; minScore is the acceptable bar.

Pass criteria:
- `uv run pytest tests/unit/interface/test_init_command.py -v` passes, and test_compose_without_a_profile_starts_only_pinned_ready_checked_postgres asserts that the plain default (no profile) compose services are exactly {dagster_meta, warehouse}, each with image `postgres:17-alpine`, a pg_isready healthcheck, `restart: unless-stopped` and rotated logging.
- `grep -n 'pg_ready\|warehouse_init' src/adops/templates/plain/docker-compose.yml` prints nothing (no demo-only anchor or mount), and `python -c "import yaml;d=yaml.safe_load(open('src/adops/templates/plain/docker-compose.yml'));print('warehouse_data' in d['volumes'])"` prints True.
- The warehouse port mapping is `127.0.0.1:${WAREHOUSE_PORT...}:5432` with `WAREHOUSE_PORT=5432` in src/adops/templates/plain/.env.example, and POSTGRES_DB and POSTGRES_USER are `warehouse`, matching the dev host, port, database and user in src/adops/templates/plain/adops.yaml.
- The existing test that checks every compose variable is in .env.example still passes and now covers WAREHOUSE_PORT and WAREHOUSE_PASSWORD.
- `grep -n 'is not one of the databases' src/adops/templates/plain/.claude/skills/adops-setup/SKILL.md` prints nothing, `cmp src/adops/templates/plain/.claude/skills/adops-setup/SKILL.md src/adops/templates/demo/.claude/skills/adops-setup/SKILL.md` prints nothing, and `uv run pytest tests/unit -k 'assistant_skills or skill_git_steps'` passes.

Failure examples:
- The warehouse block is copied from the demo with `healthcheck: *pg_ready`, so `docker compose` fails on an undefined alias because plain has no shop service defining that anchor.
- The demo's `./warehouse_init` mount is kept, so the container starts with a missing bind-mount folder or Docker creates an empty root-owned directory in the user's Project.
- The service is put under a profile, so a plain `docker compose up --wait` does not start it and the first `adops run` fails to connect.
- The adops-setup Skill still tells the person to provide the dev Warehouse themselves, so the assistant sends a new user off to install Postgres that compose already runs.

**Init output stays clean and committable** (`init-output-hygiene`, min 7) — The plain template gives exactly the intended file listing: pipelines/ comes from the template, dbt build output is git-ignored, there is no root dagster.yaml and no *.py, and the init_command.py change removes the mkdir without leaving a dead branch. 10 = the exact listing and gitignore are asserted, and a test shows the first commit after a dbt run holds no dbt/target files; 8 = listing and gitignore are asserted exactly; minScore is the acceptable bar.

Pass criteria:
- test_init_command.py asserts the exact plain template listing, which includes dbt/dbt_project.yml, dbt/models/starter.sql and pipelines/starter.yaml.
- test_init_command.py asserts that the plain gitignore lines equal ['.env', '.adops/', 'dbt/target/', 'dbt/logs/'].
- `grep -n 'pipelines").mkdir' src/adops/interface/init_command.py` returns nothing.
- The existing tests 'no *.py in a Project' and 'no root dagster.yaml' still pass unchanged.
- `uv run pytest tests/unit/interface/test_init_command.py` and the plain loop of the 'Project templates ship in the wheel' CI step both list every new plain template file.

Failure examples:
- The mkdir is kept 'to be safe', so init fails with FileExistsError, or the developer changes it to exist_ok=True and leaves a redundant line.
- dbt/target/ is ignored but dbt/logs/ is not, so after the first local run, start_repository's `git add --all` commits dbt.log.
- pipelines/starter.yaml is added to the template but not to ci.yml's wheel list, so a wheel install has no Starter Pipeline.

**Starter Pipeline is transform-only and valid** (`starter-pipeline-shape`, min 7) — pipelines/starter.yaml defines exactly one uniquely named `type: transform` step that points at the shipped dbt project, with no Sync step and no `stale_after`, and adops.yaml keeps `sources: {}`. 10 = a test parses the file and asserts this shape, and the step name cannot clash with a Sync added later from the example; 8 = the shape is correct and validated; minScore is the acceptable bar.

Pass criteria:
- `cat src/adops/templates/plain/pipelines/starter.yaml` shows one Pipeline with exactly one step, whose `type` is `transform`. It has no `sync` step and no `stale_after` key.
- `grep -n 'sources' src/adops/templates/plain/adops.yaml` still shows `sources: {}`.
- `validate_project` on a fresh Plain Project returns no problems. This is asserted in test_plain_starter.py or test_init_command.py.

Failure examples:
- A `stale_after` is copied from the demo, so a freshness alert fires on the new user's first Server for a Pipeline with no Source.
- The step name is a generic `transform`, which collides with the step name used in the Sync example and makes validate fail once a user enables both.

Healer hint: If test_plain_starter.py fails on Postgres, the plain adops.yaml dev target and the test's DSN or schema usually disagree, or the starter model touches a raw table; point the test at a fresh schema through the same Warehouse config DbtTransform renders, and keep starter.sql constants-only.

</details>

### Phase 2 — Add Sync example and fix source-test names

Technical ID: `plain-sync-example-and-raw-schema-var` · Plain Project scaffold (dbt sources guidance) · cross-cutting · small

**Goal** — The Plain Project carries a commented Sync example Pipeline and a sources.yml example that reads raw tables through the Raw Schema Var; the adops-build Skill and README teach the pattern; DbtTransform reports a failing dbt source test under its table name, not the Source name — closing blockers h1 and h3. A real-dbt unit test shows a failing source test reported under its table name, and a fresh Plain Project contains the Sync and sources.yml examples that validate and run --all ignore.

**Why** — One small slice across layers (~200 lines, 10 files): 'reading a Sync's raw tables from dbt, with source tests named right'. The DbtTransform fix belongs in this slice rather than a phase of its own: sources.yml.example ships a source test, and without the fix exactly that test is reported under the Source name, so the example, the Skill text and the fix are proven together and close blockers h1 and h3 in one place. The Raw Schema Var is the dbt variable `adops_raw_schema_<source>` (default `raw_<source>`) that Branch runs use to point models at a Branch's own raw schema; a model that hard-codes the schema breaks Branch rebuilds. Only adops-build changes among the Skills: the adops-setup dev-Warehouse paragraph is rewritten in plain-starter-pipeline-and-dbt-project, and the 'a Project not made from the demo' lines in adops-share, adops-promote (no stage Environment) and adops-breaking-change (no pipelines/accepted/) stay true for a Plain Project, so they are not edited.

**Changes**
- Add pipelines/example_sync.yaml.example: a fully commented Sync Pipeline (Sync step + dbt step); the `.example` suffix keeps it out of the pipelines/*.yaml glob used by validate, run --all, the Server and MCP (the loader rejects an all-comment .yaml).
- Add dbt/models/sources.yml.example showing `schema: "{{ var('adops_raw_schema_<source>', 'raw_<source>') }}"` (as in the demo's sources.yml) plus one source test; dbt reads only .yml/.yaml, so it does not affect the starter run.
- Add tests to test_init_command.py: plain listing includes both .example files, and validate_project plus `run --all` in a fresh Plain Project ignore them.
- Rewrite the adops-build SKILL.md paragraph at lines 27-29 ('dbt models exist only when the Project has a `dbt/` folder. A new Project that was not made from the demo has none ...') to explain the Starter Pipeline, how to turn the two .example files into a real Sync, and why sources.yml must use the Raw Schema Var (otherwise a Branch rebuild refuses with BranchSourcesNotParameterizedError); make the identical edit in the demo copy. Keep the step-1 check 'If none does, this Project has no dbt models' (still a valid check). Do not edit adops-share, adops-promote or adops-breaking-change: their 'Project not made from the demo' lines are about the stage Environment and pipelines/accepted/, which a Plain Project still lacks.
- Rewrite README.md lines ~237-241 (plain init gives empty pipelines/ and no dbt project) to describe the Plain Project's starter files.
- In dbt_transform.py change _tested_model so an owner starting with `source.` returns split('.')[3] (the table), not [2] (the Source name); model owners keep current behaviour.
- Add a real-dbt DuckDB unit test in test_dbt_transform.py (existing write_dbt_project/duck fixtures): a failing source test (e.g. not_null on a raw table) is reported, and grouped by evaluate_dbt_tests, under the table name.
- Add both .example files to the plain list in ci.yml's wheel check.
- Bookkeeping: mark blockers h1 (dbt raw-table references) and h3 (source-test naming) resolved in docs/roadmaps/agentic-dataops/blockers.md.

**Files / areas**
- `src/adops/templates/plain/pipelines/example_sync.yaml.example`
- `src/adops/templates/plain/dbt/models/sources.yml.example`
- `src/adops/templates/plain/.claude/skills/adops-build/SKILL.md`
- `src/adops/templates/demo/.claude/skills/adops-build/SKILL.md`
- `README.md`
- `src/adops/infrastructure/dbt_transform.py`
- `tests/unit/infrastructure/test_dbt_transform.py`
- `tests/unit/interface/test_init_command.py`
- `.github/workflows/ci.yml`
- `docs/roadmaps/agentic-dataops/blockers.md`

**How to verify**
- **Failing source test named by table** — `uv run pytest tests/unit/infrastructure/test_dbt_transform.py -v` passes, and it includes a new test that builds a DuckDB dbt project with a source and a failing source test (for example not_null on a raw table column) and runs real dbt.
- **Example files are ignored until renamed** — test_init_command.py asserts that the plain listing includes `pipelines/example_sync.yaml.example` and `dbt/models/sources.yml.example`.
- **Raw Schema Var pattern is shown and explained** — `grep -n adops_raw_schema_ src/adops/templates/plain/dbt/models/sources.yml.example` shows the var with the default `raw_<source>`, spelled the same as the output of raw_schema_var() in the src/adops code.

**Done when** — A real-dbt unit test shows a failing source test reported under its table name, and a fresh Plain Project contains the Sync and sources.yml examples that validate and run --all ignore. Every check under *How to verify* meets its bar.

**Depends on** — Add Starter Pipeline and dbt project

**Guards**
- g7: the edited adops-build Skill is byte-identical in plain and demo; the new text quotes no banned commands and names only real MCP tools (test_assistant_skills.py, test_skill_git_steps.py); no other Skill is edited in this phase.
- g10: the source-test naming fix stays inside infrastructure/dbt_transform.py, the only module allowed to import dbt.
- g3: both .example files are added to ci.yml's plain wheel list.
- g8: template listing assertions in test_init_command.py are updated on purpose.
- g2: the new `source.` branch in _tested_model is covered by the real-dbt test.

<details><summary>Reference: full rubric</summary>

**Failing source test named by table** (`source-test-reported-under-table`, min 8) — DbtTransform reports a failing dbt source test under the raw table's name (split('.')[3] of a `source.` owner), evaluate_dbt_tests groups it under that table, and model-owned tests behave as before. 10 = a real-dbt test covers both a failing source test and an unchanged model test in the same run, with two tables under one Source so a wrong index shows up; 8 = the real-dbt source-test case passes and model behaviour is unchanged; minScore is the acceptable bar.

Pass criteria:
- `uv run pytest tests/unit/infrastructure/test_dbt_transform.py -v` passes, and it includes a new test that builds a DuckDB dbt project with a source and a failing source test (for example not_null on a raw table column) and runs real dbt.
- That test asserts that the reported test result and the evaluate_dbt_tests group key equal the table name (for example `orders`), not the Source name (for example `shop`).
- The Source in the test has at least two tables, or the Source name differs from the table name, so returning index [2] would make the test fail.
- The existing model-test cases in test_dbt_transform.py pass unchanged.
- `grep -rn 'import dbt\|from dbt' src/adops | grep -v dbt_transform.py` returns nothing.

Failure examples:
- The fix is tested only by passing a hand-built unique_id string to _tested_model, so a real dbt manifest's owner format (for example a different owner attribute) is never exercised.
- The test Source and its table share a name (`orders.orders`), so index [2] and [3] give the same answer and the bug would come back unnoticed.
- The change applies split('.')[3] to every owner, which breaks model tests whose unique_id has a different number of parts.

**Example files are ignored until renamed** (`examples-inert-until-enabled`, min 8) — pipelines/example_sync.yaml.example and dbt/models/sources.yml.example ship in a Plain Project, and validate, run --all, the Server and dbt all ignore them, so the Starter Pipeline still runs green. 10 = tests prove both are ignored, and that renaming the examples (with the placeholders filled in) gives a Pipeline that validates; 8 = tests prove both are present and ignored; minScore is the acceptable bar.

Pass criteria:
- test_init_command.py asserts that the plain listing includes `pipelines/example_sync.yaml.example` and `dbt/models/sources.yml.example`.
- A test in a fresh Plain Project runs `validate_project` and the `run --all` Pipeline discovery, and asserts that neither reports or loads the example file.
- The starter run in test_plain_starter.py still passes with sources.yml.example present, which shows dbt does not read it.
- Both .example paths are in the plain loop of ci.yml's 'Project templates ship in the wheel' step.

Failure examples:
- The example is named example_sync.yaml with every line commented out, so the loader rejects the empty document and validate fails in every new Project.
- sources.yml.example is saved as sources.example.yml, which dbt does parse, so the starter run fails on a source table that does not exist.
- The example content uses Sync step fields that the current Pipeline schema rejects, so a user who renames it gets a validate error the Skill does not explain.

**Raw Schema Var pattern is shown and explained** (`raw-schema-var-taught-correctly`, min 7) — sources.yml.example uses `schema: "{{ var('adops_raw_schema_<source>', 'raw_<source>') }}"` with the same var name raw_schema_var() produces, and the adops-build Skill (byte-identical in plain and demo) and README explain the Starter Pipeline, how to enable the examples, and why a hard-coded schema breaks Branch rebuilds. 10 = the var name in the example is checked against raw_schema_var() by a test, and the docs name BranchSourcesNotParameterizedError; 8 = the pattern is correct and documented in all three places; minScore is the acceptable bar.

Pass criteria:
- `grep -n adops_raw_schema_ src/adops/templates/plain/dbt/models/sources.yml.example` shows the var with the default `raw_<source>`, spelled the same as the output of raw_schema_var() in the src/adops code.
- `cmp src/adops/templates/plain/.claude/skills/adops-build/SKILL.md src/adops/templates/demo/.claude/skills/adops-build/SKILL.md` prints nothing.
- `grep -n 'was not made from\|the demo has none' src/adops/templates/plain/.claude/skills/adops-build/SKILL.md` prints nothing (the step-1 line 'this Project has no dbt models' is a valid check and may stay), and `grep -n 'no dbt project' README.md` prints nothing.
- The adops-build Skill names BranchSourcesNotParameterizedError, or plainly says a Branch rebuild refuses when the schema is hard-coded.
- `uv run pytest tests/unit -k 'assistant_skills or skill_git_steps'` passes (no banned commands, only real MCP tool names).

Failure examples:
- The example uses `var('raw_schema_<source>')`, a name that looks right but is not the one Branch runs set, so Branch runs read prod raw tables without any error.
- The Skill is updated in plain only, and the byte-identity test fails, or the demo copy drifts.
- The README still says plain init gives an empty pipelines/ in a second paragraph that the edit missed.

Healer hint: If the source-test case still reports the Source name, check the owner string from the real run_results or manifest (print it in the test) rather than assuming the `source.<pkg>.<src>.<table>` layout, and make the fixture's Source name differ from its table name.

</details>

### Phase 3 — Add grafana profile to Plain Project

Technical ID: `plain-grafana-profile` · Plain Project scaffold (observability profile) · infrastructure · small

**Goal** — A Plain Project gets the demo's opt-in `grafana` compose profile: otel_collector and lgtm services, the lgtm_data volume, the otel collector and dashboard files, and their .env.example variables; `docker compose up` without the profile still starts only dagster_meta and warehouse. test_init_command.py proves a Plain Project's compose file has the `grafana` profile with otel_collector and lgtm, and the 3 otel files are present and unchanged from the demo.

**Why** — OTel export and the Grafana dashboard ship only in the demo template, so a real user's Plain Project cannot turn on run dashboards without copying files by hand. The files already exist in the demo and only need to ship in plain too.

**Changes**
- Copy the 3 demo otel files unchanged into templates/plain/otel/ at the same relative paths.
- Add the otel_collector and lgtm services under `profiles: [grafana]` and the lgtm_data volume to plain docker-compose.yml, copied from the demo compose.
- Add ADOPS_OTLP_PORT, ADOPS_GRAFANA_PORT and the commented OTEL_EXPORTER_OTLP_ENDPOINT line to plain .env.example, as in the demo.
- Add the 3 otel paths to the plain loop in ci.yml's wheel check and extend test_ci_checks_the_wheel_ships_every_otel_grafana_profile_file to cover the plain loop.
- Update test_init_command.py: plain profile services == {otel_collector, lgtm}, default services stay {dagster_meta, warehouse}, otel files copied unchanged, every compose variable in .env.example.

**Files / areas**
- `src/adops/templates/plain/otel/collector.yaml`
- `src/adops/templates/plain/otel/grafana/provisioning/dashboards.yaml`
- `src/adops/templates/plain/otel/grafana/dashboards/adops-runs.json`
- `src/adops/templates/plain/docker-compose.yml`
- `src/adops/templates/plain/.env.example`
- `.github/workflows/ci.yml`
- `tests/unit/interface/test_init_command.py`

**How to verify**
- **Plain otel files match the demo byte for byte** — `diff -r src/adops/templates/demo/otel src/adops/templates/plain/otel` prints nothing.
- **grafana profile is opt-in and complete** — test_init_command.py asserts that the plain services under the `grafana` profile are exactly {otel_collector, lgtm}.
- **Profile variables are in .env.example** — `grep -nE 'ADOPS_OTLP_PORT|ADOPS_GRAFANA_PORT|OTEL_EXPORTER_OTLP_ENDPOINT' src/adops/templates/plain/.env.example` shows all three, and the OTEL line is commented out.

**Done when** — test_init_command.py proves a Plain Project's compose file has the `grafana` profile with otel_collector and lgtm, and the 3 otel files are present and unchanged from the demo. Every check under *How to verify* meets its bar.

**Depends on** — Add Starter Pipeline and dbt project

**Guards**
- g3: the 3 new plain otel files are added to ci.yml's plain wheel list and the wheel-list test is extended to the plain loop.
- g8: plain optional-services assertion changes from set() to {otel_collector, lgtm}; the .env.example variable test stays green.
- g4: no e2e change.
- g2: template-only change; no new Python branches.
- g10: no Python import changes.

<details><summary>Reference: full rubric</summary>

**Plain otel files match the demo byte for byte** (`otel-files-identical-to-demo`, min 8) — The 3 otel files (collector.yaml, grafana provisioning dashboards.yaml, dashboards/adops-runs.json) exist in templates/plain/otel at the same relative paths as in the demo, are byte-identical, and ship in the wheel. 10 = a test asserts byte equality between the plain and demo copies, so later drift fails CI, and the wheel-list test covers the plain loop; 8 = the files are present, identical and wheel-listed; minScore is the acceptable bar.

Pass criteria:
- `diff -r src/adops/templates/demo/otel src/adops/templates/plain/otel` prints nothing.
- test_init_command.py (or a sibling test) asserts that each of the 3 plain otel files in an initialised Plain Project is byte-equal to the demo template's copy.
- `uv run pytest -k test_ci_checks_the_wheel_ships_every_otel_grafana_profile_file` passes and the test now checks the plain loop of ci.yml as well as the demo loop.
- The plain loop of ci.yml's 'Project templates ship in the wheel' step lists all 3 otel paths.

Failure examples:
- The files are copied, but the dashboard JSON is re-saved by an editor that reformats it, so it differs from the demo and the two copies drift.
- The provisioning file is placed at otel/dashboards.yaml instead of otel/grafana/provisioning/dashboards.yaml, so the lgtm volume mount finds nothing and Grafana shows no dashboard.
- The wheel-list test is left checking only the demo loop, so dropping a plain otel path from ci.yml goes unnoticed.

**grafana profile is opt-in and complete** (`grafana-profile-opt-in-only`, min 8) — Plain docker-compose.yml has otel_collector and lgtm under `profiles: [grafana]` and declares the lgtm_data volume; without the profile, only dagster_meta and warehouse start. 10 = tests assert both service sets exactly, that the volume is declared, and that every mount source in the profile services exists in the Project; 8 = both service sets are asserted exactly; minScore is the acceptable bar.

Pass criteria:
- test_init_command.py asserts that the plain services under the `grafana` profile are exactly {otel_collector, lgtm}.
- test_init_command.py asserts that the plain default-profile services are still exactly {dagster_meta, warehouse}.
- `python -c "import yaml;d=yaml.safe_load(open('src/adops/templates/plain/docker-compose.yml'));print('lgtm_data' in d['volumes'])"` prints True.
- Every bind-mount source path used by otel_collector and lgtm (for example ./otel/collector.yaml) exists in a freshly initialised Plain Project. A test checks this, or `ls` in an init'd tmp dir shows it.

Failure examples:
- lgtm is copied without its `profiles:` key, so every plain `docker compose up` starts Grafana and breaks the 'default starts only dagster_meta and warehouse' rule.
- The services are copied but the top-level lgtm_data volume is not, so `docker compose --profile grafana up` fails with 'undefined volume'.
- The plain compose copies the demo's mount paths, which point at a demo-only directory.

**Profile variables are in .env.example** (`otel-env-vars-documented`, min 7) — Plain .env.example contains ADOPS_OTLP_PORT, ADOPS_GRAFANA_PORT and the commented OTEL_EXPORTER_OTLP_ENDPOINT line, with the same defaults as the demo, and the compose-variable test passes. 10 = the values and comment text match the demo exactly and the endpoint port matches ADOPS_OTLP_PORT's default; 8 = all variables are present and the test passes; minScore is the acceptable bar.

Pass criteria:
- `grep -nE 'ADOPS_OTLP_PORT|ADOPS_GRAFANA_PORT|OTEL_EXPORTER_OTLP_ENDPOINT' src/adops/templates/plain/.env.example` shows all three, and the OTEL line is commented out.
- The default ports there equal the demo .env.example's (`diff <(grep -E 'OTLP|GRAFANA' src/adops/templates/demo/.env.example) <(grep -E 'OTLP|GRAFANA' src/adops/templates/plain/.env.example)` prints nothing).
- The existing test that every compose variable is in .env.example passes for plain.

Failure examples:
- OTEL_EXPORTER_OTLP_ENDPOINT is added uncommented, so every plain run tries to export to a collector that is not running and logs errors.
- The endpoint uses port 4317 (gRPC) while the collector mapping and the demo use the HTTP port, so turning it on drops every span.

Healer hint: If the default-services assertion fails, a copied service lost its `profiles: [grafana]` key or the YAML anchor it used; copy the demo blocks whole, including profile keys and the lgtm_data volume, then rerun test_init_command.py.

</details>

### Phase 4 — Point deploy stop message at upgrade playbook

Technical ID: `server-release-upgrade-a-server-playbook` · Server release (deploy) · interface · small

**Goal** — `adops server-release` also stops when the Dockerfile differs (catching a Pin-only change), and its stop message names a new docs/playbooks/upgrade-a-server.md (rebuild with `docker compose up -d --build`, restart, re-run the deploy), still ending with 'Nothing was changed.' test_release_command.py passes with a Dockerfile-only change refused and a stop message naming docs/playbooks/upgrade-a-server.md, whose section names are real ## headings in that file.

**Why** — After a merged `adops upgrade`, the deploy stops only for docker-compose.yml or server/*.yaml changes, so a Pin-only change slips through and the Server keeps the old image. The stop stays by design (Servers are never rebuilt automatically); only its scope grows to the Dockerfile and its message points at one short playbook. It runs before the upgrade phase, which depends on it, so the docs/playbooks/upgrade-a-server.md path that `adops upgrade` prints already exists. Widening the stop to the Dockerfile amends decision h17, recorded as a decisions.md line.

**Changes**
- In release_command.py extend _changed_server_config to also compare the Dockerfile byte for byte; point the stop message at docs/playbooks/upgrade-a-server.md and its section heading, keeping the 'Nothing was changed.' ending.
- Write docs/playbooks/upgrade-a-server.md: when to use it (deploy stopped after an `adops upgrade` PR merged), then steps: check out the merged commit on the Server, `docker compose up -d --build`, wait for healthy, re-run the deploy; a note for Servers still on the pre-release-folder layout (link to promotion.md); ## headings matching the section names in the message.
- In promotion.md change 'When a deploy changes the Server config' and the other hand-edit sections to point at `adops upgrade` plus the new playbook instead of hand edits.
- Extend test_stop_message_anchors_are_headings_in_the_promotion_playbook (or a sibling) to check the new playbook file and heading; add a test that a Dockerfile-only (Pin-only) change is refused unchanged via assert_refused_unchanged.
- Bookkeeping: add a decisions.md line amending h17: 'server-release also compares the Dockerfile' (a Pin-only change now stops the deploy too; the stop itself and its 'Nothing was changed.' ending stand).

**Files / areas**
- `src/adops/interface/release_command.py`
- `docs/playbooks/upgrade-a-server.md`
- `docs/playbooks/promotion.md`
- `tests/unit/interface/test_release_command.py`
- `docs/roadmaps/agentic-dataops/decisions.md`

**How to verify**
- **A Dockerfile-only change stops the deploy** — `uv run pytest tests/unit/interface/test_release_command.py -v` passes, and it includes a test where only the Dockerfile's `ARG ADOPS_PACKAGE=adops==` line differs between the running release and the new one. That test asserts refusal through assert_refused_unchanged.
- **Stop message names real playbook sections** — test_release_command.py's anchor test (test_stop_message_anchors_are_headings_in_the_promotion_playbook, or a sibling) reads docs/playbooks/upgrade-a-server.md and asserts that every section name in the stop message is a `## ` heading there.
- **Playbook gives runnable rebuild steps** — `grep -n 'docker compose up -d --build' docs/playbooks/upgrade-a-server.md` finds the rebuild step, and the file has a step for waiting until healthy (for example `docker compose ps`, or `up --wait`) and a step to re-run the deploy.

**Done when** — test_release_command.py passes with a Dockerfile-only change refused and a stop message naming docs/playbooks/upgrade-a-server.md, whose section names are real ## headings in that file. Every check under *How to verify* meets its bar.

**Depends on** — nothing; can start immediately

**Guards**
- g9: the message's section names are ## headings in the new playbook, the anchor test covers that file, and the message still ends with 'Nothing was changed.'
- g2: the Dockerfile comparison branch is covered by the new refusal test.
- g4: no e2e change; tests/e2e/conftest.py's server_demo copies the Dockerfile (SERVER_FOLDER_FILES, shutil.copy2) to both the Server folder root and releases/<commit>, the checkout test_server.py deploys from is a copy of that release, and the wheel goes in only through `--build-arg ADOPS_PACKAGE`, so the Dockerfiles compare equal and the CI server e2e still deploys.
- g10: change stays in interface/.

<details><summary>Reference: full rubric</summary>

**A Dockerfile-only change stops the deploy** (`pin-only-change-stops-deploy`, min 8) — `adops server-release` compares the Dockerfile byte for byte along with docker-compose.yml and server/*.yaml, so a release where only the Pin line changed is refused with everything left unchanged, and an unchanged Dockerfile still deploys. 10 = tests cover a Pin-only change refused (via assert_refused_unchanged) and an identical Dockerfile allowed through, and a missing Dockerfile on one side is handled without a crash; 8 = the refused and allowed cases are both tested; minScore is the acceptable bar.

Pass criteria:
- `uv run pytest tests/unit/interface/test_release_command.py -v` passes, and it includes a test where only the Dockerfile's `ARG ADOPS_PACKAGE=adops==` line differs between the running release and the new one. That test asserts refusal through assert_refused_unchanged.
- An existing or new test shows that a release with a byte-identical Dockerfile and only pipelines or dbt changes is not refused.
- `grep -n Dockerfile src/adops/interface/release_command.py` shows the Dockerfile in the set of compared files, next to docker-compose.yml and server/*.yaml.
- `grep -n SERVER_FOLDER_FILES tests/e2e/conftest.py` shows the Dockerfile copied byte for byte into both the Server folder root and the release folder the e2e checkout is copied from, `grep -n ADOPS_PACKAGE tests/e2e/test_server.py` shows the wheel is passed only as a `--build-arg` (the Dockerfile is never edited), and the CI e2e matrix job that runs test_server.py's server-release deploy stays green within its 20-minute budget.
- `grep -n 'also compares the Dockerfile' docs/roadmaps/agentic-dataops/decisions.md` finds the line amending h17.

Failure examples:
- The Dockerfile is compared after stripping whitespace or comments, which works for the Pin case but also lets a real Dockerfile change through, or the stop fires on newline-only edits in a way that does not match the docker-compose comparison.
- The Dockerfile comparison is added but the refusal path writes the new release folder before stopping, so assert_refused_unchanged fails or 'Nothing was changed.' is false.
- A Project whose earlier release has no Dockerfile crashes with FileNotFoundError instead of being treated as changed.

**Stop message names real playbook sections** (`stop-message-points-at-real-playbook`, min 8) — The stop message names docs/playbooks/upgrade-a-server.md and section names that are real `##` headings in that file, and still ends with 'Nothing was changed.'; the anchor test covers the new file. 10 = the test pulls section names from the actual message text and checks them against the file, and fails if either side is renamed; 8 = the anchor test is extended to the new file and passes; minScore is the acceptable bar.

Pass criteria:
- test_release_command.py's anchor test (test_stop_message_anchors_are_headings_in_the_promotion_playbook, or a sibling) reads docs/playbooks/upgrade-a-server.md and asserts that every section name in the stop message is a `## ` heading there.
- A test asserts that the stop message for a Dockerfile-only change ends with 'Nothing was changed.'.
- `grep -n '^## ' docs/playbooks/upgrade-a-server.md` lists the headings that the message quotes.

Failure examples:
- The message names 'Rebuild the Server', but the heading is '## Rebuild the Server image', and the test checks only that the file exists.
- The message is changed to name the new playbook, but the old promotion.md anchor test is left as the only check, so the new headings are never checked.

**Playbook gives runnable rebuild steps** (`playbook-steps-are-runnable`, min 7) — docs/playbooks/upgrade-a-server.md says when to use it (a deploy stopped after an `adops upgrade` PR merged), then gives ordered steps a Server operator can run: check out the merged commit on the Server, `docker compose up -d --build`, wait until healthy, re-run the deploy; it covers pre-release-folder Servers with a link to promotion.md, and promotion.md's hand-edit sections now point at `adops upgrade` plus this playbook. 10 = each step has a copy-pasteable command plus a way to check that it worked (for example `docker compose ps` showing healthy), and nothing tells the user to hand-edit adops-owned files; 8 = all steps and links are present and accurate; minScore is the acceptable bar.

Pass criteria:
- `grep -n 'docker compose up -d --build' docs/playbooks/upgrade-a-server.md` finds the rebuild step, and the file has a step for waiting until healthy (for example `docker compose ps`, or `up --wait`) and a step to re-run the deploy.
- The playbook links to docs/playbooks/promotion.md for Servers still on the pre-release-folder layout, and that link target exists.
- `grep -n 'adops upgrade' docs/playbooks/promotion.md` finds the replacement text in 'When a deploy changes the Server config' and in the other former hand-edit sections, and those sections no longer tell the user to hand-edit the Skills, workflows, server/*.yaml or the Pin.
- Every relative link in upgrade-a-server.md resolves to an existing file in the repo.

Failure examples:
- The playbook says 'restart the Server' with no command, so an operator restarts the containers without `--build`, the old image keeps running and the deploy stops again.
- The rebuild step runs on the operator's laptop checkout rather than on the Server at the merged commit, so the image is built from the wrong files.
- promotion.md keeps a section telling users to copy server/dagster.yaml by hand, which contradicts the new playbook.

Healer hint: If the anchor test fails, the stop message's section names and the playbook's `##` headings have drifted; copy the exact heading text into the message as constants (or derive the message from them), keep 'Nothing was changed.' as the last sentence, and rerun test_release_command.py.

</details>

### Phase 5 — Add adops upgrade command and Pin warning

Technical ID: `project-upgrade-owned-files-and-pin` · Project Upgrade · interface · medium

**Goal** — A new `adops upgrade` command, run inside a Project, replaces each adops-owned file (6 Skills, .github/workflows/adops-*.yml, server/dagster.yaml, server/workspace.yaml, .mcp.json, the Dockerfile `ARG ADOPS_PACKAGE` Pin line) with the installed release's version, writing an Upgrade Backup (`<file>.before-upgrade`) for each file whose content differed, listing the backups; a second run changes nothing; a Dockerfile whose Pin cannot be read is backed up and given the installed Pin. `adops validate` and `adops run` print exactly one warning line when the Project's Pin differs from the installed adops (or cannot be read) and nothing when they match; the warning is never a validate problem. test_upgrade_command.py passes: in an older Project `adops upgrade` replaces every adops-owned file and the Pin, writes `.before-upgrade` backups for changed files, lists them, backs up and re-pins a Dockerfile whose Pin cannot be read, and a second run is a byte-for-byte no-op. test_validate_command.py and test_run_command.py pass with the Pin warning: `adops validate` / `adops run` print exactly one stderr Pin warning line on a mismatch or an unreadable Pin and none on a match, with exit codes unchanged.

**Why** — Today an existing Project gets a new release's Skills, workflows, Server config and Pin only by re-running init or editing by hand, which cut it off from fixes such as stale-run recovery. Rendering files through the same code init uses keeps `adops upgrade` right after init a byte-for-byte no-op. `adops upgrade` and the Pin warning ship together on purpose: both read the Pin through the one project_pin.read_pin, and the warning's only advice is to run `adops upgrade`, so it must not ship before the command it names. The warning adds ~20 lines in two typer wrappers plus their two test files; the expectedResult and rubric name both test sets.

**Changes**
- Move rendering out of init_command.py's _write_server_files/_write_workflow_files into new interface/project_files.py: a function returning the adops-owned files as {relative path: bytes} with '{{ADOPS_VERSION}}' replaced by adops.__version__ exactly as today; init writes those bytes so its output stays byte-identical.
- Add interface/project_pin.py: read_pin(project) parses `^ARG ADOPS_PACKAGE=adops==(\S+)$` from the Dockerfile and returns the version or None; plus a small dot-separated integer version compare, no new dependency.
- Add interface/upgrade_command.py with `upgrade(project: Path = '.')`: refuse with a clear message, writing nothing, when there is no adops.yaml or the Project's Pin is newer than the installed adops; for each owned file whose bytes differ, write `<file>.before-upgrade` then the new bytes; create a missing owned file with no backup; in the Dockerfile replace only the ARG ADOPS_PACKAGE line; never touch pipelines/, dbt/, adops.yaml, .env, .env.example, .adops/, .gitignore, or Skills/workflows outside the owned names.
- Unreadable Pin: when the Dockerfile's ARG ADOPS_PACKAGE line is present but not `adops==<version>` (for example a hand-set wheel path) or the line is missing, do not refuse: write Dockerfile.before-upgrade with the old bytes as an Upgrade Backup, write the installed Pin (replacing the ARG ADOPS_PACKAGE line, or inserting it where the Dockerfile template has it), keep every other line, and print one line saying the previous Pin could not be read.
- Print one line per Upgrade Backup; then a line saying new starter files (starter Pipeline, dbt project, warehouse service, grafana profile) come only with `adops init` and can be copied from a fresh `adops init` by hand; then a closing line: commit, open a PR, and after merge follow docs/playbooks/upgrade-a-server.md (written by server-release-upgrade-a-server-playbook, which this phase depends on). Print 'Already up to date.' when nothing changed.
- Register the command in cli.py with `app.command()(upgrade)`.
- In the typer `validate` and `run` wrappers only, call project_pin.read_pin(project) and compare with adops.__version__: on a difference print one stderr line ('Warning: this Project pins adops==X but adops Y is installed; run `adops upgrade` to update the Project.'), a different single line when the Dockerfile has no readable Pin, nothing on a match. Do not change validate_project(), run_project() or the Server/MCP paths (the Server treats every validate problem as fatal).
- Test the warning in tests/unit/interface/test_validate_command.py and tests/unit/interface/test_run_command.py: matching Pin (no line), differing Pin (exactly one line), unreadable/missing Pin (exactly one line), exit codes unchanged, and validate_project() returns no problem for a mismatched Pin.
- Write test_upgrade_command.py covering every branch: no adops.yaml, unreadable Pin (wheel-path line and missing line: proceeds, Dockerfile backed up, installed Pin written, one 'could not be read' line), older installed version refused, identical file (no backup), changed file (backup + overwrite), missing file created, user-owned files untouched, second run no-op; use a Project made by init then 'aged' by editing the Pin and a Skill.
- Document `adops upgrade` in README.md, including that an unreadable or missing Pin is backed up and replaced with the installed Pin.
- Bookkeeping: add a decisions.md line superseding h12 ('existing Projects get stale-run recovery only by re-running adops init or hand-editing'): existing Projects now use `adops upgrade`.

**Files / areas**
- `src/adops/interface/project_files.py`
- `src/adops/interface/init_command.py`
- `src/adops/interface/project_pin.py`
- `src/adops/interface/upgrade_command.py`
- `src/adops/interface/cli.py`
- `tests/unit/interface/test_upgrade_command.py`
- `README.md`
- `docs/roadmaps/agentic-dataops/decisions.md`
- `src/adops/interface/validate_command.py`
- `src/adops/interface/run_command.py`
- `tests/unit/interface/test_validate_command.py`
- `tests/unit/interface/test_run_command.py`

**How to verify**
- **Upgrade right after init, and a second upgrade, change nothing** — `uv run pytest tests/unit/interface/test_upgrade_command.py -v` passes. It includes a test that runs `init` and then `upgrade`, and asserts that no `*.before-upgrade` file exists, every file's bytes are unchanged, and the output contains 'Already up to date.'.
- **Changed files backed up, user files untouched** — test_upgrade_command.py ages a Project by editing one Skill and the Pin, runs upgrade, and asserts that `<skill>.before-upgrade` equals the edited bytes exactly and the Skill now equals the installed template.
- **Refusals leave the Project untouched; an unreadable Pin is re-pinned** — A test runs upgrade in a directory with no adops.yaml and asserts a non-zero exit code, a message naming adops.yaml, and no new files in the directory.
- **Pin warning is one stderr line in the CLI only** — test_validate_command.py and test_run_command.py each have tests for a matching Pin (stderr has no 'Warning'), a differing Pin (exactly one line containing `adops upgrade`) and a missing or unreadable Pin (exactly one different line), using typer's CliRunner with stderr kept separate.

**Done when** — test_upgrade_command.py passes: in an older Project `adops upgrade` replaces every adops-owned file and the Pin, writes `.before-upgrade` backups for changed files, lists them, backs up and re-pins a Dockerfile whose Pin cannot be read, and a second run is a byte-for-byte no-op. test_validate_command.py and test_run_command.py pass with the Pin warning: `adops validate` / `adops run` print exactly one stderr Pin warning line on a mismatch or an unreadable Pin and none on a match, with exit codes unchanged. Every check under *How to verify* meets its bar.

**Depends on** — Point deploy stop message at upgrade playbook

**Guards**
- g2: every branch of upgrade_command.py (including the unreadable-Pin backup-and-re-pin branch), project_pin.py and the two warning branches in validate/run wrappers has a unit test (100% line+branch), no pragma: no cover.
- g10: all file I/O stays in interface/; nothing added to domain/ or application/, no framework import there.
- g8: init output stays byte-identical after the refactor, so test_init_command.py stays green unchanged.
- g1: ruff clean, line length 100.

**Rollback** — Every overwritten file whose content differed keeps its old copy as `<file>.before-upgrade`; rename the backups back (or `git checkout` the files) to undo; the command changes nothing outside the Project folder.

<details><summary>Reference: full rubric</summary>

**Upgrade right after init, and a second upgrade, change nothing** (`upgrade-idempotent-after-init`, min 8) — Owned files are rendered by the same project_files function init uses, so `adops upgrade` on a fresh Project, or a second `adops upgrade`, writes no file, makes no backup and prints 'Already up to date.'. 10 = tests compare a full-tree byte and mtime snapshot before and after, for both plain and demo Projects; 8 = a test asserts byte-identical trees, no *.before-upgrade files and the message on a second run; minScore is the acceptable bar.

Pass criteria:
- `uv run pytest tests/unit/interface/test_upgrade_command.py -v` passes. It includes a test that runs `init` and then `upgrade`, and asserts that no `*.before-upgrade` file exists, every file's bytes are unchanged, and the output contains 'Already up to date.'.
- A test runs `upgrade` twice on an 'aged' Project and asserts that the second run changes no file's bytes and creates no new backup.
- `grep -n 'def ' src/adops/interface/project_files.py` shows the rendering function, and `grep -n project_files src/adops/interface/init_command.py src/adops/interface/upgrade_command.py` shows both modules call it.
- test_init_command.py passes unchanged after the refactor, which shows init output is byte-identical.

Failure examples:
- upgrade renders workflows with its own copy of the template code, which writes a trailing newline differently from init, so every first upgrade backs up and rewrites every workflow.
- A second run writes a fresh backup of the file it just upgraded, because it compares against the backup instead of the target bytes.
- The Dockerfile rewrite normalises line endings or drops the final newline, so it is never 'identical' and gets backed up on every run.

**Changed files backed up, user files untouched** (`backups-and-user-files-safe`, min 8) — For each owned file whose bytes differ, upgrade writes `<file>.before-upgrade` holding the exact old bytes before it overwrites the file, creates missing owned files without a backup, rewrites only the `ARG ADOPS_PACKAGE` line of the Dockerfile, and never touches pipelines/, dbt/, adops.yaml, .env, .env.example, .adops/, .gitignore or non-owned Skills and workflows. 10 = tests check backup bytes, a user-added Skill and workflow, and other Dockerfile lines, and list each backup path in the output; 8 = backups and untouched user files are tested; minScore is the acceptable bar.

Pass criteria:
- test_upgrade_command.py ages a Project by editing one Skill and the Pin, runs upgrade, and asserts that `<skill>.before-upgrade` equals the edited bytes exactly and the Skill now equals the installed template.
- A test adds a user Skill (for example .claude/skills/my-skill/SKILL.md) and a workflow .github/workflows/mine.yml, changes pipelines/, dbt/ and adops.yaml, runs upgrade, and asserts that all of them are byte-unchanged and none has a backup.
- A test adds a custom line to the Dockerfile (for example `RUN echo hi`), runs upgrade, and asserts that only the `ARG ADOPS_PACKAGE=adops==` line changed.
- A test deletes one owned file (for example .mcp.json), runs upgrade, and asserts that the file is recreated and `.mcp.json.before-upgrade` does not exist.
- The upgrade output prints one line per backup, naming its path, followed by the 'new starter files come only with adops init' line and the line pointing at docs/playbooks/upgrade-a-server.md.

Failure examples:
- The owned workflows are found with the glob `.github/workflows/*.yml`, so a user's own workflow is overwritten or deleted.
- The backup is written after the overwrite (or with the new bytes), so the .before-upgrade file cannot restore anything.
- The workflow ADOPS_PACKAGE default is updated through the rendered workflow, but a user's extra Dockerfile lines are lost because the whole Dockerfile template is written.

**Refusals leave the Project untouched; an unreadable Pin is re-pinned** (`refusals-write-nothing`, min 8) — upgrade refuses with a clear message, a non-zero exit code and no file written when there is no adops.yaml or when the Project's Pin is newer than the installed adops; version comparison uses integer parts, not string order. An unreadable Pin (ARG ADOPS_PACKAGE present but not `adops==<version>`, or missing) is not a refusal: upgrade backs up the Dockerfile, writes the installed Pin and prints one line saying the previous Pin could not be read. 10 = tests snapshot the tree on every refusal, include a case where string comparison gives the wrong answer (for example 0.10.0 vs 0.9.0), and cover both unreadable-Pin shapes; 8 = both refusals are tested as writing nothing and the unreadable-Pin path is tested; minScore is the acceptable bar.

Pass criteria:
- A test runs upgrade in a directory with no adops.yaml and asserts a non-zero exit code, a message naming adops.yaml, and no new files in the directory.
- A test sets the Dockerfile Pin above adops.__version__ (for example the major version + 1) and asserts refusal, with every file byte-unchanged and no `*.before-upgrade` files.
- A test of the project_pin compare function asserts that 0.10.0 is newer than 0.9.0.
- A test with an unreadable Pin (ARG ADOPS_PACKAGE set to a wheel path) and one with the ARG ADOPS_PACKAGE line missing each assert exit code 0, `Dockerfile.before-upgrade` holding the old bytes, the Dockerfile now holding `ARG ADOPS_PACKAGE=adops==<installed version>` (replacing the line, or inserted where the template has it) with every other line unchanged, and exactly one output line saying the previous Pin could not be read; README.md states this behaviour.

Failure examples:
- The version compare uses string comparison, so a Project pinned to 0.10.0 is treated as older than an installed 0.9.0 and is downgraded.
- The no-adops.yaml check runs after the first owned file is written, so running in the wrong directory leaves a stray .mcp.json behind.
- The refusal prints a message but returns exit code 0, so scripts and CI treat it as success.
- An unreadable Pin makes upgrade stop, so a Project whose Dockerfile was pointed at a local wheel can never be upgraded without hand edits.

**Pin warning is one stderr line in the CLI only** (`pin-warning-one-line-cli-only`, min 8) — The typer `validate` and `run` commands print exactly one stderr warning line when the Pin differs from the installed adops, a different single line when the Pin cannot be read, and nothing on a match, with exit codes unchanged; validate_project(), run_project(), the Server and MCP never treat the Pin as a problem. 10 = tests cover all three cases for both commands, check stderr vs stdout, and show validate_project returns [] on a mismatch; 8 = all three cases are tested for both commands; minScore is the acceptable bar.

Pass criteria:
- test_validate_command.py and test_run_command.py each have tests for a matching Pin (stderr has no 'Warning'), a differing Pin (exactly one line containing `adops upgrade`) and a missing or unreadable Pin (exactly one different line), using typer's CliRunner with stderr kept separate.
- In each case the exit code equals the code from the same command without the Pin change.
- A test calls validate_project() on a Project with a mismatched Pin and asserts it returns no problems.
- `grep -n read_pin src/adops` shows calls only in project_pin.py, upgrade_command.py and the typer wrapper functions, not in validate_project, run_project, the server or the mcp modules.

Failure examples:
- The warning is added as a validate problem, so the Server (which treats every problem as fatal) stops scheduling every Project whose Pin lags.
- run prints the warning once per Pipeline under `--all`, so the 'exactly one line' rule fails.
- The warning goes to stdout and breaks a caller that parses `adops validate` output, or a test checks only that the text appears, not that it appears exactly once.

Healer hint: If the init-then-upgrade no-op test fails, init and upgrade render owned files through different code paths or encodings; make init write exactly the bytes project_files returns, and compare bytes, not text, in upgrade.

</details>

### Phase 6 — Replace compose Server services during Project Upgrade

Technical ID: `project-upgrade-compose-server-services` · Project Upgrade (docker-compose) · interface · medium

**Goal** — `adops upgrade` also updates docker-compose.yml, replacing only the top-level `x-logging` block and the dagster_meta, dagster_daemon and dagster_webserver service blocks with the installed release's text from the template that made the Project (demo or plain); every other line and comment stays byte-for-byte, the old file gets an Upgrade Backup, and a file whose blocks cannot be found cleanly is refused unchanged. test_compose_blocks.py passes against real older compose files: only x-logging and the 3 adops Server services change (taken from the Project's own template), every other line stays byte-identical, a backup is written, fresh plain and demo Projects are no-ops, and unclean files are refused unchanged.

**Why** — The Server services carry fixes (restart policy, log limits, the server-recover command) older Projects lack, but users keep their own services and comments in docker-compose.yml, so it cannot just be overwritten. Text-block replacement around known keys keeps their lines exactly and needs no new YAML library.

**Changes**
- Add interface/compose_blocks.py: a function taking (current compose text, template compose text) and returning the new text or a refusal reason; a block runs from its key line (`x-logging:` at column 0, `  dagster_meta:` etc. at service indent) to the next line at the same or lower indent; comment lines in between stay with the next block.
- Take replacement blocks from the installed template that made the Project: the demo compose template when the Project has seed/01_shop.sql (an `adops init --demo` Project), otherwise the plain one; when x-logging is missing (pre-h26 file) insert the template's block right before `services:`.
- Refuse (return reason, write nothing) when a service key is missing or duplicated, when the result does not parse with yaml.safe_load, or when an anchor still used elsewhere (e.g. the demo's `*pg_ready`, `<<: *server`) is no longer defined after replacement.
- Wire it into upgrade_command.py: when the text differs write docker-compose.yml.before-upgrade then the new text and list it with the other backups; on refusal print the reason and continue with other files.
- When the current dagster_daemon block holds `ADOPS_PROJECT: /project` (pre-release-folder layout), print one line saying the Server must move to releases/ + current per docs/playbooks/promotion.md before the new services work.
- Add real older compose files as fixtures (plain and demo from git history before h26 and before h17, plus a user-edited file with an extra service and comments); test untouched lines byte-identical, the four blocks equal the template's, second run no-op, each refusal leaves the file and writes no backup. Also test that `adops upgrade` right after a fresh `adops init` and a fresh `adops init --demo` changes nothing and writes no backup.

**Files / areas**
- `src/adops/interface/compose_blocks.py`
- `src/adops/interface/upgrade_command.py`
- `tests/unit/interface/test_compose_blocks.py`
- `tests/unit/interface/fixtures/compose/`

**How to verify**
- **Only x-logging and 3 Server services change** — `ls tests/unit/interface/fixtures/compose/` shows plain and demo compose files from before h26 and before h17 (taken from git history, not written by hand) and a user-edited file with an extra service and comments.
- **Unclean compose files are refused unchanged** — test_compose_blocks.py has one test per refusal reason: missing service key, duplicated service key, result not parseable, and an anchor used but no longer defined. Each asserts a non-empty reason string.
- **Blocks come from the Project's own template** — A test runs `init` then `upgrade`, and another runs `init --demo` then `upgrade`. Each asserts that docker-compose.yml is byte-unchanged and there is no docker-compose.yml.before-upgrade.

**Done when** — test_compose_blocks.py passes against real older compose files: only x-logging and the 3 adops Server services change (taken from the Project's own template), every other line stays byte-identical, a backup is written, fresh plain and demo Projects are no-ops, and unclean files are refused unchanged. Every check under *How to verify* meets its bar.

**Depends on** — Add adops upgrade command and Pin warning

**Guards**
- g2: every refusal and insertion branch in compose_blocks.py has a test (100% line+branch).
- g10: the parser lives in interface/ and uses only pyyaml (already a dependency); no ruamel.yaml.
- g1: ruff clean.

**Rollback** — The previous docker-compose.yml is kept as docker-compose.yml.before-upgrade; renaming it back restores it exactly. Refused files are never written.

<details><summary>Reference: full rubric</summary>

**Only x-logging and 3 Server services change** (`only-four-blocks-change`, min 8) — On real older compose files, compose_blocks replaces only the top-level x-logging block and the dagster_meta, dagster_daemon and dagster_webserver service blocks with the matching template's text; every other line (user services, comments, volumes, the warehouse) stays byte-for-byte, and a missing x-logging is inserted just before `services:`. 10 = fixtures from git history (pre-h17 and pre-h26 for plain and demo) plus a user-edited file are compared line by line outside the blocks, and a comment directly above a replaced block is checked; 8 = the real-history fixtures pass a byte check outside the blocks; minScore is the acceptable bar.

Pass criteria:
- `ls tests/unit/interface/fixtures/compose/` shows plain and demo compose files from before h26 and before h17 (taken from git history, not written by hand) and a user-edited file with an extra service and comments.
- `uv run pytest tests/unit/interface/test_compose_blocks.py -v` passes. For each fixture it asserts that the text outside the four blocks is byte-identical before and after, and each replaced block equals the template's block text.
- The user-edited fixture's extra service and its comments are present unchanged after upgrade, including a comment line that sits directly above `dagster_meta:`.
- A pre-h26 fixture (no x-logging) gets the template's x-logging block inserted directly before the `services:` line.
- A test runs upgrade twice on the same fixture and asserts that the second run returns the text unchanged.

Failure examples:
- The block end is detected as 'the next blank line', so a service whose definition has a blank line inside it is cut short and its tail is duplicated.
- The fixtures are hand-written to match the parser, so the real pre-h17 layout (different indentation or anchors) is never tested and fails on users' machines.
- A comment above the next block is swallowed into the replaced block and lost.

**Unclean compose files are refused unchanged** (`unclean-files-refused-untouched`, min 8) — When a service key is missing or duplicated, when the result fails yaml.safe_load, or when an anchor still in use (such as `*pg_ready` or `<<: *server`) is no longer defined after replacement, upgrade prints the reason, writes neither docker-compose.yml nor a backup, and continues with the other owned files. 10 = each refusal reason has its own test with byte and absence checks, and one test shows other owned files are still upgraded in the same run; 8 = every refusal branch is tested as writing nothing; minScore is the acceptable bar.

Pass criteria:
- test_compose_blocks.py has one test per refusal reason: missing service key, duplicated service key, result not parseable, and an anchor used but no longer defined. Each asserts a non-empty reason string.
- An upgrade-level test with a refused compose file asserts that docker-compose.yml is byte-unchanged, `docker-compose.yml.before-upgrade` does not exist, the reason is printed, and an aged Skill in the same Project was still upgraded.
- The anchor test uses a user service that references an anchor defined inside a replaced block (for example `<<: *server`) when the template no longer defines that anchor.

Failure examples:
- Anchor checks are skipped because yaml.safe_load parses the file, but a user service's `<<: *server` now merges a different definition and quietly changes that service.
- On refusal the backup is written before the check, leaving a stray .before-upgrade file that suggests a change happened.
- A refusal raises an exception that stops the whole upgrade, so the Skills and workflows are not upgraded either.

**Blocks come from the Project's own template** (`template-matches-project-origin`, min 7) — Replacement blocks come from the demo compose template when the Project has seed/01_shop.sql and from the plain template otherwise, so a fresh `adops init` and a fresh `adops init --demo` both upgrade as a no-op; a dagster_daemon with `ADOPS_PROJECT: /project` triggers exactly one line pointing at docs/playbooks/promotion.md. 10 = both fresh-init no-op tests pass, and a demo fixture is shown to get demo-only anchors; 8 = both no-op tests and the layout line are tested; minScore is the acceptable bar.

Pass criteria:
- A test runs `init` then `upgrade`, and another runs `init --demo` then `upgrade`. Each asserts that docker-compose.yml is byte-unchanged and there is no docker-compose.yml.before-upgrade.
- A demo pre-h26 fixture upgraded through the upgrade command ends with Server blocks equal to the demo template's blocks, not the plain one's.
- A fixture whose dagster_daemon block has `ADOPS_PROJECT: /project` makes upgrade print exactly one line that names docs/playbooks/promotion.md. A fixture without it prints no such line.

Failure examples:
- The plain template is always used, so a demo Project's Server services lose the `*pg_ready` anchor the demo's other services depend on, or the demo Project is refused every time.
- Origin is detected from the Project folder's name or adops.yaml content that users often change, rather than from seed/01_shop.sql.
- The pre-release-folder warning matches `/project` anywhere in the file, so it also fires for a user service that mounts /project.

Healer hint: If a real fixture produces a mangled block, the block-end rule is wrong for that file's indentation or comments; end a block at the next non-comment line whose indent is at or below the key's indent, keep comment runs with the following block, and retest against the git-history fixtures.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| needs: init generates files | present. init() copies templates/plain (adops.yaml, docker-compose.yml, .env.example, gitignore, .mcp.json, 6 Skills), mkdirs an empty pipelines/, then _write_server_files (Dockerfile, server/workspace.yaml, server/dagster.yaml) and _write_workflow_files (3 adops-*.yml). | `src/adops/interface/init_command.py` | Plain scaffold adds files under templates/plain and drops the pipelines mkdir; upgrade reuses refactored render-to-bytes helpers instead of copying logic. |
| needs: version substitution | present. '{{ADOPS_VERSION}}' is replaced with adops.__version__ only in Dockerfile `ARG ADOPS_PACKAGE=adops=={{ADOPS_VERSION}}` and in workflows; only adops-pull-request.yml holds it (`ADOPS_PACKAGE: ${{ vars.ADOPS_PACKAGE \|\| 'adops=={{ADOPS_VERSION}}' }}`). server/*.yaml copied byte-for-byte. | `src/adops/templates/server/Dockerfile` | Read the pin with regex `^ARG ADOPS_PACKAGE=adops==(\S+)$`; anything else = unreadable-pin warning. Upgrade renders with the same replacement so a second run is a byte no-op. |
| needs: plain vs demo compose | present. Both have h26 bits (x-logging, restart unless-stopped, server-recover command); webserver uses `<<: *server`. Demo has shop/warehouse services, otel_collector+lgtm under profiles [grafana], and demo dagster_meta uses `healthcheck: *pg_ready` anchored in the shop service. | `src/adops/templates/demo/docker-compose.yml` | Compose rewrite must handle cross-service anchors, the `<<: *server` merge and pre-h26 files lacking x-logging; test with real older compose files. |
| needs: plain grafana profile files | present in demo only: otel/collector.yaml, otel/grafana/provisioning/dashboards.yaml, otel/grafana/dashboards/adops-runs.json; demo .env.example has ADOPS_OTLP_PORT, ADOPS_GRAFANA_PORT, commented OTEL_EXPORTER_OTLP_ENDPOINT; plain lacks them and lgtm_data volume. | `src/adops/templates/demo/.env.example` | Copy 3 otel files to plain, add otel_collector+lgtm services and lgtm_data volume to plain compose, add vars to plain .env.example (test_every_variable_..._in_env_example), add paths to CI wheel list (g3). |
| needs: no root dagster.yaml in plain | present as intentional absence; test_plain_project_has_no_root_dagster_file_so_host_runs_stay_ephemeral. | `tests/unit/interface/test_init_command.py` | Plain scaffold must not add root dagster.yaml; upgrade does not own it. |
| needs: transform-only Pipeline validates and runs | present. Pipeline needs >=1 uniquely named step; validate requires <project>/dbt_project.yml; ensure_sources_defined only checks SyncSteps; test_a_duckdb_transform_only_run_needs_no_secret_at_all exists. | `src/adops/interface/validate_command.py` | Starter needs only dbt/dbt_project.yml plus a constants-only model; adops.yaml keeps sources: {}. |
| needs: dbt profiles.yml generated by adops | present. DbtTransform renders profiles.yml (profile adops, target warehouse) into a temp dir; demo dbt_project.yml has `profile: adops`; test asserts no dbt/profiles.yml ships. | `src/adops/infrastructure/dbt_transform.py` | Starter dbt project ships no profiles.yml; add dbt/target/ and dbt/logs/ to plain gitignore. |
| conflict: plain dev Warehouse has no compose service | Plain adops.yaml dev points at Postgres localhost:5432 but plain compose starts only dagster_meta; test asserts plain default services == {dagster_meta}. | `src/adops/templates/plain/docker-compose.yml` | Starter-runs-green needs a Warehouse; either add a warehouse service (and update the test) or rely on a user-provided one. |
| conflict: commented Sync example cannot be pipelines/*.yaml | validate, run --all, Server and MCP glob pipelines/*.yaml; loader rejects an all-comment file ('<root>: must be a mapping of settings'). | `src/adops/domain/loader.py` | Ship the Sync example under a name the glob skips (e.g. pipelines/example_sync.yaml.example) or as comments in the starter file; test that validate, run --all and Server ignore it. |
| needs: plain Project has a runnable Pipeline for workflows | present as a gap: `adops run --all` fails with 'No Pipelines in pipelines/' on empty pipelines/, so a plain Project's first Branch run/deploy fails today. | `src/adops/interface/run_command.py` | The starter Pipeline fixes this as a side effect. |
| needs: raw schema var | present. raw_schema_var(source)='adops_raw_schema_<source>'; DbtTransform passes --vars only on Branch runs; demo sources.yml uses `schema: "{{ var('adops_raw_schema_shop', 'raw_shop') }}"`; Branch rebuild of a Sync refuses with BranchSourcesNotParameterizedError when no yml uses the var. | `src/adops/templates/demo/dbt/models/sources.yml` | Starter shows this pattern (commented example is safest); adops-build SKILL.md describes it (closes h1). |
| needs: h3 bug location | present, unfixed. _tested_model returns owner.split('.')[2]; dbt 1.12 never sets attached_node for source tests, so owner is 'source.<pkg>.<source>.<table>' and [2] is the source name. Fields: unique_id, name, attached_node, depends_on.nodes, test_metadata.kwargs. | `src/adops/infrastructure/dbt_transform.py` | Take split[3] for 'source.' owners; prove with a real-dbt DuckDB unit test using write_dbt_project/duck fixtures; evaluate_dbt_tests groups by (table,name) so check naming changes too. |
| needs: server-release stop message | present. _refusal: 'This commit changes the Server config: <files>. Update it by hand: see "When a deploy changes the Server config" in docs/playbooks/promotion.md. Nothing was changed.' _changed_server_config compares docker-compose.yml and server/*.yaml byte for byte; Dockerfile not compared. | `src/adops/interface/release_command.py` | Only the message changes to name the new playbook; comparison logic stays (h17). |
| conflict: Dockerfile pin bump not caught by server-release | A merged upgrade changing only the Dockerfile pin deploys without a stop and the Server keeps the old image; current playbook runs `up -d` without --build. | `src/adops/interface/release_command.py` | Playbook must say rebuild (`up -d --build`) whenever the pin changed; decide whether release also compares the Dockerfile. |
| needs: YAML library | missing. Only pyyaml>=6,<7; no ruamel in pyproject/uv.lock; domain purity allows only pydantic and yaml. | `pyproject.toml` | Comment-keeping compose rewrite = add ruamel.yaml (infra/interface only) or text-block replacement around top-level service keys. |
| guard g3: wheel file list | CI hard-codes plain files; test_ci_checks_the_wheel_ships_every_otel_grafana_profile_file parses the demo loop. | `.github/workflows/ci.yml` | Add every new plain template file (dbt files, starter Pipeline, Sync example, otel files) to the plain loop. |
| guard g7: Skill identity and text checks | test_assistant_skills.py: byte-identical Skills, banned commands, MCP tool names; test_skill_git_steps.py replays git steps. | `tests/unit/interface/test_assistant_skills.py` | Edit adops-build identically in both templates; no banned commands; only real MCP tool names. |
| conflict: Skills and README assume plain has no dbt | adops-build SKILL.md lines 27-29 say a non-demo Project has no dbt/; README.md:237-241 says plain init gives empty pipelines/ and no dbt project; adops-setup/share/promote mention 'a Project not made from the demo'. | `src/adops/templates/plain/.claude/skills/adops-build/SKILL.md` | Rewrite those Skill lines (both templates) and README section in the scaffold phase. |
| guard g8 (new): init template content tests | test_init_command.py (1360 lines) asserts exact plain listing, gitignore == ['.env','.adops/'], plain compose optional services == set(), Dockerfile/workflow version, no *.py, env vars in .env.example, otel files copied unchanged. | `tests/unit/interface/test_init_command.py` | Scaffold phase updates these tests deliberately and keeps the no-.py rule. |
| guard g9 (new): playbook anchor test | test_stop_message_anchors_are_headings_in_the_promotion_playbook asserts section names are ## headings in promotion.md; assert_refused_unchanged checks PLAYBOOK, section and 'Nothing was changed.'. | `tests/unit/interface/test_release_command.py` | Extend the anchor test to the new playbook file and heading; keep 'Nothing was changed.'. |
| guard g10 (new): only dbt_transform imports dbt | test_only_the_dbt_adapter_imports_dbt; domain/application purity tests enforce g6. | `tests/unit/infrastructure/test_dbt_transform.py` | Keep h3 fix in dbt_transform.py; upgrade file I/O in interface/infrastructure. |
| guard g2: coverage | fail_under=100 branch; only TYPE_CHECKING excluded. | `pyproject.toml` | Every upgrade branch needs a unit test (no adops.yaml, unreadable pin, older installed version, identical/different file, compose variants, second-run no-op). |
| guard g4: e2e budget | CI e2e selects demo sync / server jobs, 20 min each; only e2e init is `init --demo` (tests/e2e/demo_project.py:29); no plain e2e. | `tests/e2e/demo_project.py` | Prove plain starter with unit tests using real dbt on DuckDB and Postgres (ADOPS_TEST_POSTGRES_DSN); no new e2e. |
| needs: CLI registration pattern | present. cli.py imports each command from interface/<name>_command.py and registers `app.command()(fn)`; `--version` prints adops.__version__. | `src/adops/interface/cli.py` | Add interface/upgrade_command.py and register `app.command()(upgrade)`; compare versions to refuse downgrade. |
| needs: pin warning placement | present. validate_project() is shared with the Server (problems fatal) and MCP; run_project shared with MCP. | `src/adops/interface/validate_command.py` | Print the pin warning in the typer validate/run wrappers, not as a problem, or the Server refuses to load. |
| needs: first-PR discovery 'red first Branch run' | present, resolved in code by h19: no stage fingerprints -> every Step rebuilt; StageNotRunError removed. discoveries.md still [open]. | `src/adops/application/run_pipeline.py` | No code change; mark the discovery resolved by h19. |
| needs: first-PR discovery 'first push starts adops-stage' | present, resolved: adops-stage.yml skips first push (github.event.before zeros), tested; promotion.md Step 7 explains it. discoveries.md still [open]. | `src/adops/templates/github/workflows/adops-stage.yml` | Mark resolved by h19; no real-runner retrial. |
| needs: upgrade-a-Server playbook location | present: docs/playbooks has 5 playbooks; promotion.md has hand-upgrade sections ('When a deploy changes the Server config', 'Turn on one Run Slot per Pipeline on an existing Server', 'After a reboot') but nothing on bumping the pin or rebuilding. | `docs/playbooks/promotion.md` | Add docs/playbooks/upgrade-a-server.md; point hand-edit sections at `adops upgrade`; supersede decision h12. |
| conflict: old-layout compose and ADOPS_PROJECT | Templates set ADOPS_PROJECT: /project/current; pre-h17 Projects have /project. | `src/adops/templates/plain/docker-compose.yml` | Replacing dagster_daemon in a pre-h17 Project breaks an old-layout Server until moved; upgrade printout/playbook must say so. |
| needs: git start commits new scaffold | present. start_repository runs git add --all and commits. | `src/adops/infrastructure/git_start.py` | Gitignore dbt/target and dbt/logs in plain. |

## Repo guards this plan works under

| Guard | Enforces | Fires | Defined in | Phases touching it |
|---|---|---|---|---|
| g1 | uv run ruff check (E,F,W,I,B,UP; line-length 100) must pass | on pull request and push | `.github/workflows/ci.yml` | P5, P6 |
| g2 | uv run pytest tests/unit --cov with fail_under=100 line+branch coverage on package adops; needs ADOPS_TEST_POSTGRES_DSN | on pull request and push | `.github/workflows/ci.yml + pyproject.toml [tool.coverage]` | P1, P2, P3, P4, P5, P6 |
| g3 | uv build --wheel and a hard-coded list of template files must all be in the wheel; a new template file must be added to that list | on pull request and push | `.github/workflows/ci.yml 'Project templates ship in the wheel'` | P1, P2, P3 |
| g4 | Docker demo e2e in 2 matrix jobs, each timeout-minutes 20 | on pull request and push | `.github/workflows/ci.yml e2e matrix` | P1, P3, P4 |
| g5 | Connector Test Suite against MySQL 8.4, MariaDB 11.4, SQL Server 2022 | on pull request and push | `.github/workflows/ci.yml connector jobs` | — |
| g6 | domain and application import no framework (dlt, dagster, typer, os.environ); no pragma: no cover except TYPE_CHECKING | planning and review | `docs/roadmaps/agentic-dataops/decisions.md h1` | — |
| g7 | Skills byte-identical in plain and demo; Skills never quote banned commands (git add -A, --env stage/prod, gh release); MCP tool names checked against build_server | planning and review | `decisions.md h15` | P1, P2 |
| g8 | unit tests assert the exact plain/demo template listing, plain gitignore entries, plain compose optional services, pinned version, no *.py in a Project, and every compose variable present in .env.example | on pull request and push | `tests/unit/interface/test_init_command.py` | P1, P2, P3, P5 |
| g9 | the server-release stop message's playbook section names must be ## headings in the named playbook, and the message must end with 'Nothing was changed.' | on pull request and push | `tests/unit/interface/test_release_command.py` | P4 |
| g10 | only infrastructure/dbt_transform.py may import dbt; domain/ imports only pydantic and yaml as third-party; application/ stays framework-free | on pull request and push | `tests/unit/infrastructure/test_dbt_transform.py + tests/unit/domain/test_domain_purity.py` | P1, P2, P3, P4, P5, P6 |

## Out of Scope

- Automatic Server rebuild, restart or code-location reload on upgrade — user chose PR -> merge plus a manual playbook
- Changing server-release so it accepts differing docker-compose.yml or server/*.yaml — decision h17 stands; only its stop message changes
- Three-way merge of user edits inside adops-owned files — user chose overwrite plus a `.before-upgrade` backup
- Migrating user-owned content (pipelines/, dbt/ models, adops.yaml, .env) — upgrade owns only adops-generated files
- Downgrading a Project to an older adops release — the task asks for picking up a new release
- Auto-generating sources.yml from a Sync's loaded tables — the starter only shows the pattern
- A real Source in the plain starter — that is `adops init --demo`
- Upgrading Server layouts older than releases/ + current — covered by manual steps in promotion.md
- Assistants other than Claude Code — decisions h9/h15
- Publishing a new PyPI release — a separate release step after the horizon
- Mongo Sources, big-data Warehouse or other MAP candidates — separate MAP rows
- Open soak and parallel-run blockers (h23/h24/h26) — owned by later horizons
- dbt profiles.yml-under-dbt/ guard (open blocker h9) — MAP #26
- Real-runner retrial of the first-PR discoveries — YAGNI gate 1: both already fixed in code by h19; reduced to marking them resolved inside plain-starter-pipeline-and-dbt-project.
- Adding ruamel.yaml for a comment-keeping YAML round-trip of docker-compose.yml — YAGNI gate 2: user chose text-block replacement with refusal on unclean files.
- A new plain-Project e2e CI job — YAGNI gate 2: unit tests with real dbt on DuckDB and Postgres prove the Starter Pipeline; the e2e matrix is at its 20-minute budget.
- Three-way merge of user edits inside adops-owned files — YAGNI gate 1: user chose overwrite plus `.before-upgrade` backups.
- Automatic Server rebuild or restart on upgrade — YAGNI gate 1: user chose PR -> merge plus the manual Upgrade-a-Server playbook.
- Upgrade/downgrade between arbitrary releases (`--to <version>`) — YAGNI gate 1: task asks only for the installed newer release; downgrades are refused.
- Auto-generating sources.yml from a Sync's loaded tables — YAGNI gate 1: the starter only shows the Raw Schema Var pattern.
- Guard against a dbt/profiles.yml redirecting dev (open blocker h9) — MAP #26; the starter dbt project ships no profiles.yml.

## Required Materials

None. Every input is in the repo; the Postgres unit cases use the existing `ADOPS_TEST_POSTGRES_DSN`.

## Success Criteria

- All of these hold. (1) In an empty folder, plain `adops init` writes pipelines/ with one transform-only starter Pipeline and one commented-out Sync example Pipeline, plus a dbt/ project (dbt_project.yml, a starter model, and a sources.yml example that reads raw tables through var('adops_raw_schema_<source>', 'raw_<source>')). `adops validate` then passes, and `adops run` of the starter Pipeline in dev succeeds on an empty Warehouse, Postgres and DuckDB alike, with no Source set up. (2) The plain Project also gets the opt-in `grafana` compose profile and the otel collector and dashboard files the demo has; `docker compose up` without the profile starts dagster_meta and the dev warehouse and nothing from the grafana profile. (3) `adops upgrade` in a Project made by an older release replaces the 6 Skills, .github/workflows/adops-*.yml, server/dagster.yaml, server/workspace.yaml, .mcp.json and the Dockerfile ARG pin with the installed release's versions. It writes the installed version into the Dockerfile ARG ADOPS_PACKAGE and the workflow ADOPS_PACKAGE default. Before replacing a file whose content differs, it saves the old copy beside it as `<file>.before-upgrade`, and it prints a list of every backed-up file. A second run right after changes nothing and backs up nothing. (4) For docker-compose.yml, `adops upgrade` replaces only dagster_meta, dagster_daemon, dagster_webserver and the x-logging block. Every other service and every comment stays byte-for-byte the same, and the old file is backed up. (5) `adops validate` and `adops run` print exactly one warning line when the Project's pin differs from the installed adops version, and nothing when they match. (6) When a deploy stops because docker-compose.yml, server/*.yaml or the Dockerfile (for example a Pin-only change) differ, its message names a new short 'upgrade a Server' playbook (rebuild the image, restart, re-run the deploy), and that playbook exists in the docs. (7) DbtTransform reports a failing dbt source test under its table name, not the source name, proven by a unit test with real dbt. Blockers h1 (dbt raw-table references) and h3 (source-test naming) are marked resolved, and adops-build SKILL.md explains how models read a Sync's raw tables. Skills stay byte-identical across the plain and demo templates. (8) The 'outside a horizon' first-PR discoveries are rechecked: if they still happen, a red first Branch run prints a plain explanation in the check output, and the early adops-stage run on first push is covered by a clear output or playbook line. (9) The repo gates stay green: 100% line+branch coverage on adops package code, no pragma: no cover, Secret Scan, CI e2e within its 20-min budget, and Skill text checks.
- Add Starter Pipeline and dbt project: tests/unit/interface/test_plain_starter.py passes: a Plain Project from `adops init` validates, and its Starter Pipeline runs green with real dbt on an empty DuckDB and an empty Postgres Warehouse.
- Add Sync example and fix source-test names: A real-dbt unit test shows a failing source test reported under its table name, and a fresh Plain Project contains the Sync and sources.yml examples that validate and run --all ignore.
- Add grafana profile to Plain Project: test_init_command.py proves a Plain Project's compose file has the `grafana` profile with otel_collector and lgtm, and the 3 otel files are present and unchanged from the demo.
- Point deploy stop message at upgrade playbook: test_release_command.py passes with a Dockerfile-only change refused and a stop message naming docs/playbooks/upgrade-a-server.md, whose section names are real ## headings in that file; the CI server e2e still deploys, and decisions.md records that server-release also compares the Dockerfile.
- Add adops upgrade command and Pin warning: test_upgrade_command.py passes: in an older Project `adops upgrade` replaces every adops-owned file and the Pin, writes `.before-upgrade` backups for changed files, lists them, backs up and re-pins a Dockerfile whose Pin cannot be read, and a second run is a byte-for-byte no-op; test_validate_command.py and test_run_command.py prove `adops validate` / `adops run` print exactly one Pin warning line on a mismatch or unreadable Pin and none on a match.
- Replace compose Server services during Project Upgrade: test_compose_blocks.py passes against real older compose files: only x-logging and the 3 adops Server services change (taken from the Project's own template), every other line stays byte-identical, a backup is written, fresh plain and demo Projects are no-ops, and unclean files are refused unchanged.

## Alignment Preview

The preview raised 5 concerns. The first size cut dropped two items the user had confirmed. The user redirected once ("6 phases, fix concerns") and kept all 6 phases, and all 5 concerns were resolved. The phase edits were applied directly, without re-running the phase breakdown.

## Quality Gate

Full path, one critic pass. Result: 0 blockers, 4 failing dimensions (3 major, 1 minor) plus 1 passing dimension with fixable minors. Nothing was discarded on evidence, and no verification call was needed. All were healed in one patch:
- **Grounding:** the plain `warehouse` service is now spelled out in full (inline healthcheck, no demo-only mount, exact image tag). Phase 1 now edits plain `.env.example` and the adops-setup Skill, so the Skill no longer says plain compose has no Warehouse.
- **Success coverage:** criterion (2) now names dagster_meta plus the dev warehouse, and criterion (6) now includes the Dockerfile (Pin) stop.
- **Dependencies:** the deploy-stop and playbook phase now comes before `adops upgrade`, so the playbook path that upgrade prints already exists.
- **Blast radius:** phase 2 lists every file it edits, and phase 5 names both the upgrade tests and the Pin-warning tests. There was no split; the plan stays at 6 phases.
- **Rubrics:** the image tag must be exact; the phase 2 grep is narrowed; the unreadable-Pin behaviour is decided (planner decision: back up the Dockerfile, write the installed Pin, print one line).
- **Layer label:** phase 6 is now `interface`, because the compose parser lives in `interface/`.

Accepted debt: none. Verdict: passed after heal.

## Cost

7 Agent calls (Stage 1, Discovery, Stage 3, preview concerns, Stage 4 rubrics, critic, healer), inside the 8–10 budget. Stage 3 was not re-run on the redirect.

## Full analysis

**Domain shape:** technical — The objective is about the machinery: project scaffolding templates, a file-upgrade command, version pins, compose and workflow files, and a dbt test-reporting fix. It holds no business rules a domain expert would model.

| Term | Meaning |
|---|---|
| Plain Project | A Project written by `adops init` without --demo; after this horizon it holds a starter dbt project, a transform-only starter Pipeline and a commented Sync example. |
| Starter Pipeline | The transform-only Pipeline in a Plain Project whose dbt model runs green on an empty Warehouse with no Source. |
| Project Upgrade | Running `adops upgrade` to replace a Project's adops-owned files with the installed release's versions, backing up changed ones. |
| adops-owned file | A generated file Project Upgrade may overwrite: the 6 Skills, .github/workflows/adops-*.yml, server/dagster.yaml, server/workspace.yaml, the Dockerfile pin, .mcp.json, and the adops Server services and x-logging block in docker-compose.yml. |
| Upgrade Backup | The `<file>.before-upgrade` copy saved beside an adops-owned file whose content differed, listed in the upgrade's printout. |
| Pin | The `adops==<version>` in the Dockerfile ARG ADOPS_PACKAGE and the workflow ADOPS_PACKAGE default; a mismatch with installed adops gives one warning line in validate and run. |
| Upgrade-a-Server playbook | The short doc named by server-release's stop message: rebuild the Server image, restart, re-run the deploy. |
| Raw Schema Var | The dbt var adops_raw_schema_<source> (default raw_<source>) that sources.yml uses to read a Sync's raw tables. |

**Assumptions**
- confirmed: plain `adops init` writes one transform-only starter Pipeline and a starter dbt project whose model runs green on an empty Warehouse (validate and run work with no Source), plus a commented-out Sync example Pipeline for the user or adops-build to fill in
- confirmed: `adops upgrade` overwrites adops-owned files (6 Skills, .github/workflows/adops-*.yml, server/dagster.yaml, server/workspace.yaml, Dockerfile pin, .mcp.json) with the installed release's versions; a file whose content differs is first saved beside it as `<file>.before-upgrade`; a list of every backed-up file is printed
- confirmed: Servers pick up an upgrade only through the normal PR -> merge, with no automatic rebuild or restart; the existing server-release stop message (h17) names a new short 'upgrade a Server' playbook: rebuild image, restart, re-run the deploy
- confirmed: for docker-compose.yml, upgrade replaces only adops's Server services (dagster_meta, dagster_daemon, dagster_webserver) and the x-logging block, keeps every other service and comment as written, and backs up the old file
- confirmed: upgrade writes the installed adops version into the Dockerfile ARG and the workflow ADOPS_PACKAGE default; `adops validate` and `adops run` print one warning line when the Project's pin differs from the installed version
- confirmed: also in scope (a) the starter dbt project shows how models read a Sync's raw tables (sources.yml + adops_raw_schema_<source> var) and the adops-build Skill explains it, which closes blocker h1
- confirmed: also in scope (b) fix DbtTransform so a failing dbt source test is reported under its table, not the source name, which closes blocker h3
- confirmed: also in scope (c) plain Projects get the opt-in `grafana` compose profile plus the otel collector and dashboard files the demo has (h22)
- confirmed: also in scope (d) the open 'outside a horizon' first-PR discoveries (red first Branch run, first push starts adops-stage) become clear output or playbook lines if they still happen
- confirmed: decision h12 ('existing Projects get stale-run recovery only by re-running adops init or hand-editing') is superseded by `adops upgrade`; decision h17 (server-release stops when docker-compose.yml or server/*.yaml differ) stands and is amended: server-release also compares the Dockerfile, so a Pin-only change stops the deploy too, and the stop message names the Upgrade-a-Server playbook
- The plain template today has adops.yaml, docker-compose.yml, .env.example, gitignore, .mcp.json and .claude only (no pipelines/ or dbt/). The demo template is the reference for dbt layout and otel files, and src/adops/templates/{server,github} are the single source of the files upgrade owns
- A Project's pin is read from the generated Dockerfile ARG ADOPS_PACKAGE (and the workflow default). A Project without a readable pin gets a warning in validate and run, not a crash; `adops upgrade` backs up its Dockerfile and writes the installed Pin
- Upgrade never touches user-owned files: pipelines/, dbt/, adops.yaml, .env, .env.example, .adops/, gitignore, or any Skill or workflow outside the adops-owned names (ADR-0008)
- The starter Pipeline's dbt model needs no Source table (for example, a select of constants), so it runs on an empty Postgres or DuckDB Warehouse
- Upgrade only works from a folder with adops.yaml, and refuses with a clear error when there is no Project there
- A comment-keeping rewrite of docker-compose.yml can be done with a YAML round-trip library or by replacing text blocks around known service keys; which one is an implementation choice

**Risks**
- Rewriting docker-compose.yml while keeping comments and other services exactly as written is fragile: users may have hand-edited the adops services, reordered keys or used anchors; tests need real older compose files
- Decision h12 is superseded by user choice and needs a superseding decision line; h17's stop stays, so upgrade must not make server-release accept differing compose or server/*.yaml files
- Overwriting .mcp.json and Skills can wipe a user's own additions; the `.before-upgrade` backup does not merge, and users with no Git knowledge may not notice backups
- Decision h15 requires Skills byte-identical across templates and Skill text checks forbid banned commands; new adops-build text must pass those checks
- Pin skew: `adops upgrade` run by an installed version older than the Project's pin would downgrade files; upgrade should refuse or warn
- The starter Pipeline must pass every validate rule (h24 unique name/source+table; h21 stale_after needs a Schedule); a commented-out Sync example must not be parsed as a Pipeline
- Adding a dbt project and grafana profile to plain init can slow plain-init tests; CI e2e already split to fit 20 min
- The h3 fix depends on dbt run_results/manifest fields that can differ across dbt-core 1.12.7, dbt-postgres 1.11.0, dbt-duckdb 1.11.1
- Discovery (d) may no longer reproduce after h18/h19; proving it either way may need a real-runner repo, which collides with the check-disk-before-VMs rule
- Open blocker h9 (dbt/ may hold a profiles.yml redirecting dev): the starter dbt project must not ship a profiles.yml
- Upgrade touching server/dagster.yaml must keep run_monitoring and the Postgres-storage layout, else a restarted Server loses stale-run recovery
