# Horizon 32 — Fix the run-correctness gaps the soak left behind

## Executive Summary

### 🎯 What are we trying to achieve?

`adops run --all` should pass on the first try on a fresh Warehouse, even when one Pipeline's dbt build reads another Pipeline's raw tables. A half-finished dlt load left behind by a killed run, or by an old adops version, must never break the first Sync after an upgrade, a Warehouse switch or a release switch. The three questions left open by horizon 24 about parallel runs on Postgres each get a test-backed answer.

### 🧠 Why does this change need to happen?

In the 24-hour soak, `run --all` ran Pipelines in file-name order. events_sync's dbt build ran before shop_sync had loaded the tables it reads, so the first run on an empty Warehouse failed, and the soak setup needed a hand-picked load order. Separately, adops replays any unfinished dlt load package into whatever Warehouse is current. After an upgrade plus a Warehouse switch, an old unstamped dlt folder kept the old Warehouse's read position and replayed a package into a Warehouse that lacked its tables, which breaks the first Sync. Three parallel-run cases (two first loads at once, a Sync loading while another Pipeline's dbt reads, a long dbt build making others give up) were never tried.

### At a glance

- **Phases:** 6 (one over the 5-phase soft target, by user choice)
- **Complexity:** High — the run loop gains a two-part run for Pipelines that share a dbt project, and dlt state handling changes
- **Main risk:** shared dbt projects form cycles; splitting each Pipeline into loads and builds touches the deploy plan and fingerprint rules
- **Testing focus:** exact run order on an empty Warehouse, row counts after a dropped load, forced-overlap subprocess tests on Postgres, 100% branch coverage

## Implementation plan

### Order of work
```
Phase 1 — Add Pipeline Dependency order for Run all
        ↓  (the Segment split point comes from the domain rule's first-Transform lookup)
Phase 2 — Add a Step window to Pipeline runs
        ↓  (the CLI wires the order and the Segment together)
Phase 3 — Change Run all to Pipeline Dependency order
        ↓  (independent: dlt replay rule)
Phase 4 — Drop Pending Load Packages whose tables are missing
        ↓  (uses synced_tables from Phase 1)
Phase 5 — Move aside unstamped dlt folders missing their tables
        ↓  (independent: tests on the finished locks and loads)
Phase 6 — Test three parallel run questions on Postgres
```
```mermaid
graph TD
  add_pipeline_dependency_order["Add Pipeline Dependency order for Run all (add-pipeline-dependency-order)"]
  add_step_window_to_pipeline_runs["Add a Step window to Pipeline runs (add-step-window-to-pipeline-runs)"]
  order_run_all_by_pipeline_dependency["Change Run all to Pipeline Dependency order (order-run-all-by-pipeline-dependency)"]
  drop_stale_pending_load_packages["Drop Pending Load Packages whose tables are missing (drop-stale-pending-load-packages)"]
  treat_unstamped_folder_as_warehouse_switch["Move aside unstamped dlt folders missing their tables (treat-unstamped-folder-as-warehouse-switch)"]
  test_h24_concurrency_questions_on_postgres["Test three parallel run questions on Postgres (test-h24-concurrency-questions-on-postgres)"]
  add_pipeline_dependency_order --> add_step_window_to_pipeline_runs
  add_pipeline_dependency_order --> order_run_all_by_pipeline_dependency
  add_step_window_to_pipeline_runs --> order_run_all_by_pipeline_dependency
  add_pipeline_dependency_order --> treat_unstamped_folder_as_warehouse_switch
```

### Phase 1 — Add Pipeline Dependency order for Run all

Technical ID: `add-pipeline-dependency-order` · Pipeline run planning · domain · medium

**Goal** — Add a pure domain module that works out each Pipeline Dependency from the dbt sources a Transform reads and the source+table each Sync loads. It returns the order `adops run --all` should use: dependent Pipelines run after the Pipelines they depend on, name order breaks ties, and Pipelines in a cycle form one 'loads first' group.

**Why** — Today `adops run --all` runs Pipelines in file-name order. In the soak, events_sync's Transform ran before shop_sync had loaded the raw_shop tables it reads, so the first run on an empty Warehouse failed. The ordering rule is pure business logic, so it goes in the domain as plain data in and an order out, with no dbt, dlt or typer imports. Both the CLI phase and the unstamped-folder phase build on it.

**Changes**

- Create src/adops/domain/pipeline_dependency.py. It imports only the stdlib, yaml and other adops.domain modules, never dlt, dbt, typer or os (the repo's purity rule for domain code).
- Move the body of validate_command._synced_tables(pipeline) into it as a public `synced_tables(pipeline) -> set[tuple[str, str]]`. This returns the (adops Source, table) pairs a Pipeline's Sync Steps load, normalised the same way validate does today. Change validate_command._synced_tables and _check_shared_tables to call the domain function. Do NOT import validate_command from run_command, because validate_command already imports run_command and that would be a circular import.
- Add `dbt_source_reads(files: Mapping[str, bytes]) -> set[tuple[str, str]]`. It takes the bytes of a dbt project folder, as ProjectFiles.read_tree returns them. It yaml.safe_loads every .yml/.yaml file not under target/, dbt_packages/ or logs/, and maps each `sources:` entry to an adops Source by its `schema:` string. The schema string can name the var raw_schema_var(<Source>), i.e. `adops_raw_schema_<Source>` (reuse domain/branch_environment.raw_schema_var and the same regex idea as uses_raw_schema_var). It can be a literal `raw_<Source>`. With no `schema:` key, dbt's default applies: the dbt source name itself is the schema. The table is the dbt table's `identifier:` when set, otherwise its `name:`, lower-cased. Sources whose schema matches none of these are ignored.
- Add `first_transform_index(pipeline) -> int | None`: the index of the Pipeline's first TransformStep, or None when the Pipeline has none.
- Add a frozen dataclass `RunGroup(stems: tuple[str, ...], loads_first: bool)` and `run_all_order(pipelines: Mapping[str, Pipeline], reads: Mapping[str, set[tuple[str, str]]]) -> tuple[RunGroup, ...]`. Here `pipelines` maps file stem to Pipeline, and `reads` maps dbt project dir to that project's source reads. Pipeline X depends on Pipeline Y (Y != X) when a dbt project used by one of X's Transform Steps reads a pair that Y's synced_tables contains. Unowned pairs and self-reads are ignored. Group the Pipelines into strongly connected components (cycles; Tarjan or Kosaraju over sorted stems). Order the components topologically, always picking the smallest stem among the ready ones so the result is the same every time. A single-Pipeline component gets loads_first=False; a multi-Pipeline component gets loads_first=True, with its stems in name order. Work in stems throughout and map YAML names back to stems, because run --all opens pipelines/<stem>.yaml.
- Write tests/unit/domain/test_pipeline_dependency.py with 100% line and branch coverage. Cover: a Jinja var schema, a literal raw_<Source> schema, no schema key, an identifier override, an unowned source, non-yaml files and target/ paths ignored, malformed or empty yaml with no sources key, a self-read, a plain chain (name order beaten by dependency), independent Pipelines kept in name order, the soak cycle (events_sync and shop_sync sharing project dbt, where raw_shop.events maps to (shop, events)) giving one loads_first group, the plain starter (Transform only) after app_db_sync, and a Pipeline with no Transform.
- Keep the existing validate_command tests green (duplicate-table refusal still works through the moved function).

**Files / areas**

- `src/adops/domain/pipeline_dependency.py`
- `src/adops/interface/validate_command.py`
- `tests/unit/domain/test_pipeline_dependency.py`

**How to verify**

- **dbt_source_reads maps every shipped sources.yml shape to (Source, table)** — tests/unit/domain/test_pipeline_dependency.py has separate test cases for: schema written as "{{ var('adops_raw_schema_shop') }}", schema 'raw_shop', no schema key (dbt source name used as schema), and a table with identifier: different from name:
- **run_all_order puts dependencies first, ties by name, cycles as one loads_first group** — A test with Pipelines a_report (Transform reads z_load's table) and z_load asserts the result is exactly (RunGroup(('z_load',), False), RunGroup(('a_report',), False))
- **pipeline_dependency.py is pure domain code** — tests/unit/domain/test_domain_purity.py (test_domain_imports_only_stdlib_pydantic_yaml_and_itself) passes with the new module present

**Done when** — src/adops/domain/pipeline_dependency.py, whose run_all_order returns the soak's events_sync+shop_sync as one loads_first group and dependency-before-dependent order elsewhere, proven by tests/unit/domain/test_pipeline_dependency.py at 100% branch coverage, and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g1: every branch of the new module is covered by tests/unit/domain/test_pipeline_dependency.py, and validate_command keeps full coverage through its existing tests
- g10: the domain module imports no dlt, dbt, dagster, typer or os, takes bytes and Pipelines as plain data, and tests/unit/domain/test_domain_purity.py stays green
- g11: no pragma: no cover
- g2: ruff check clean

<details><summary>Reference — full rubric</summary>

#### dbt-source-mapping-covers-real-shapes (minScore 7) — dbt_source_reads maps every shipped sources.yml shape to (Source, table)

dbt_source_reads must turn each dbt `sources:` entry into the adops (Source, table) pair the matching Sync loads, for the Jinja var schema (adops_raw_schema_<Source>), a literal raw_<Source> schema and a missing schema key, using `identifier:` over `name:`. 10 = every shape plus the shipped templates proven by tests; 8 = all listed shapes tested; below 7 = any shipped shape maps wrong or not at all.

Pass criteria:
- tests/unit/domain/test_pipeline_dependency.py has separate test cases for: schema written as "{{ var('adops_raw_schema_shop') }}", schema 'raw_shop', no schema key (dbt source name used as schema), and a table with identifier: different from name:
- A test feeds the bytes of src/adops/templates/demo/dbt/models/sources.yml (read from disk) to dbt_source_reads and asserts the exact expected set of (Source, table) pairs
- A test proves files under target/, dbt_packages/ and logs/, non-.yml files, empty yaml and yaml with no sources: key contribute nothing and raise nothing
- The var name is built with branch_environment.raw_schema_var, not a second hard-coded 'adops_raw_schema_' string (grep src/adops/domain/pipeline_dependency.py for 'adops_raw_schema_' returns nothing)

Failure examples:
- Matching the var schema only when written with single quotes, so "{{ var(\"adops_raw_schema_shop\") }}" or a var with a default argument is silently ignored and the dependency is lost
- Using the table `name:` even when `identifier:` is set, so a renamed raw table never links to the Sync that loads it
- Not lower-casing the table so 'Events' in sources.yml fails to match the Sync's 'events'

#### order-is-deterministic-and-cycle-aware (minScore 8) — run_all_order puts dependencies first, ties by name, cycles as one loads_first group

run_all_order must return dependency-before-dependent order, smallest stem first among ready Pipelines, and each multi-Pipeline cycle as one RunGroup(loads_first=True) with stems in name order. 10 = the soak cycle, a chain against name order, a three-member cycle and a cycle with a downstream dependent are all asserted with exact tuples; 8 = the cases listed in the phase are asserted exactly.

Pass criteria:
- A test with Pipelines a_report (Transform reads z_load's table) and z_load asserts the result is exactly (RunGroup(('z_load',), False), RunGroup(('a_report',), False))
- A test with events_sync and shop_sync sharing project dbt (each Transform reads the other's synced table) asserts exactly one RunGroup(('events_sync', 'shop_sync'), True)
- A test with three independent Pipelines asserts they come back in name order, each with loads_first=False
- A test where a Pipeline's YAML name differs from its file stem asserts the RunGroup holds the stem
- A self-read (a Pipeline's Transform reads its own Sync's table) and an unowned source produce no dependency and no loads_first group

Failure examples:
- Iterating a set or dict of stems without sorting, so tied Pipelines come out in a different order between Python runs
- Treating a self-read as a one-member cycle and marking a single Pipeline loads_first=True
- Emitting the downstream dependent of a cycle before the cycle group because the topological sort ran on Pipelines, not on the strongly connected components

#### domain-module-stays-pure (minScore 8) — pipeline_dependency.py is pure domain code

The new module sits in the domain layer: plain data in (Pipelines and bytes), RunGroups out, no framework, filesystem or environment access. 10 = only stdlib, yaml and adops.domain imports and no I/O at all; 8 = same with one harmless stdlib helper; below 8 = any read of disk, os, dlt, dbt, dagster or typer.

Pass criteria:
- tests/unit/domain/test_domain_purity.py (test_domain_imports_only_stdlib_pydantic_yaml_and_itself) passes with the new module present
- src/adops/domain/pipeline_dependency.py contains no 'import os', 'open(', 'Path(' read, 'dlt', 'dbt', 'typer' or 'adops.interface'/'adops.infrastructure' import
- validate_command._check_shared_tables calls the domain synced_tables, and the existing duplicate-table refusal test in tests/unit/interface/test_validate_command.py still passes unchanged
- src/adops/interface/run_command.py does not import validate_command

Failure examples:
- dbt_source_reads taking a project Path and reading files itself, pulling filesystem I/O into the domain
- Leaving a private copy of _synced_tables in validate_command.py next to the new domain function, so the two normalisations can drift

Healer hint: If the soak-cycle test fails it is almost always the no-schema-key or Jinja var case in dbt_source_reads not matching the soak's sources.yml; print dbt_source_reads for scripts/soak/project/dbt and fix the mapping before touching the graph code.

</details>

### Phase 2 — Add a Step window to Pipeline runs

Technical ID: `add-step-window-to-pipeline-runs` · Pipeline run planning · application · medium

**Goal** — Let one Pipeline run execute a Segment of its Steps: the whole Pipeline (today's behaviour), 'loads' (every Step before its first Transform Step) or 'builds' (the first Transform Step and every Step after it). This must also work with a Deploy Plan (`--changed`) and with Branch runs, so a loads-first group can run every member's Syncs before any member's Transform.

**Why** — Under 'loads first, then builds', each Pipeline in a cycle runs twice, once for the Steps before its first Transform and once for the rest. Today run_pipeline can only start at a resume index, it refuses resume combined with a deploy or Branch run, and it has no stop index. This use-case change belongs in the application layer and is consumed by the run --all phase.

**Changes**

- Add one optional keyword parameter `segment: Segment = Segment.WHOLE` to run_pipeline and to the plan builder _build_plan, where Segment is a small enum (WHOLE, LOADS, BUILDS) in the application layer. The split point is first_transform_index(pipeline) from domain/pipeline_dependency.py (phase add-pipeline-dependency-order); a Pipeline with no Transform Step is entirely 'loads'. It is separate from `resume_from`, so the existing 'resume_from cannot combine with deploy/Branch' ValueError stays unchanged.
- With Segment.LOADS, plan only the Steps before the split point (after the usual first index). Report later Steps as not run in this segment using the existing not-run/skipped StepReport status; do not invent a new status if one exists. An empty LOADS segment returns a passing result without starting the orchestrator.
- With Segment.BUILDS, the effective first Step is max(split point, deploy.start_index or Branch first_changed or 0). Steps before it are reported PASSED_EARLIER as resume does today. When a Deploy Plan says UNCHANGED (start index None), the segment runs nothing, as today. A Pipeline with no Transform Step has an empty BUILDS segment and returns a passing result.
- Keep the horizon-19 fingerprint rule: FingerprintSavingStep still forgets itself and every later Step of the WHOLE Pipeline. A LOADS segment therefore forgets the Transform's fingerprint too, so the BUILDS segment's recomputed Deploy Plan reruns it.
- Call _saving_seen_records (mark Accepted Change Records seen) only for WHOLE or BUILDS runs that passed, never after a LOADS segment.
- Add tests in tests/unit/application/test_run_pipeline.py using the existing fakes: LOADS runs only the Syncs and forgets later fingerprints; BUILDS starts at the Transform with earlier Steps PASSED_EARLIER; BUILDS under a DeployRun whose start index is later than the split starts at that later index; an UNCHANGED deploy runs nothing; Branch first_changed combined with BUILDS; a Pipeline with no Transform (LOADS whole, BUILDS empty); seen records saved only after BUILDS; WHOLE unchanged.

**Files / areas**

- `src/adops/application/run_pipeline.py`
- `tests/unit/application/test_run_pipeline.py`

**How to verify**

- **LOADS and BUILDS split exactly at the first Transform Step** — A test in tests/unit/application/test_run_pipeline.py runs a Sync, Sync, Transform, Check Pipeline with segment=LOADS and asserts the fake orchestrator ran only the two Syncs and the later Steps have status 'skipped' (StepStatus.SKIPPED)
- **BUILDS respects Deploy Plan and Branch start without loosening resume rules** — A DeployRun test whose start index is after the first Transform, with segment=BUILDS, asserts the run starts at the deploy's index, not at the Transform
- **Fingerprints are forgotten by LOADS and Accepted Change Records are marked seen only after BUILDS/WHOLE** — A test runs segment=LOADS under a DeployRun with stored fingerprints and asserts the fake store no longer holds the Transform Step's fingerprint afterwards
- **Segment lives in the application layer with no framework leak** — git diff of this phase touches no file outside src/adops/application/run_pipeline.py and tests/unit/application/test_run_pipeline.py (plus first_transform_index already from the domain)

**Done when** — run_pipeline accepting segment=WHOLE|LOADS|BUILDS split at the first Transform Step, proven by new tests in tests/unit/application/test_run_pipeline.py covering both segments with Deploy Plan and Branch combinations at 100% branch coverage, and every check under *How to verify* passes its bar.

**Depends on** — Add Pipeline Dependency order for Run all

**Guards**

- g1: every new branch is covered in tests/unit/application/test_run_pipeline.py
- g10: application code still imports no framework; the window is plain ints
- g11: no pragma: no cover
- g2: ruff check clean

<details><summary>Reference — full rubric</summary>

#### segment-split-is-exact (minScore 7) — LOADS and BUILDS split exactly at the first Transform Step

segment=LOADS runs only Steps before the first TransformStep, segment=BUILDS runs from it on, and WHOLE is byte-for-byte today's behaviour. 10 = every boundary (Transform first, no Transform, Transform last, Sync after a Transform) asserted by Step name and status; 8 = the cases the phase lists asserted; below 7 = any Step runs in both segments or in neither.

Pass criteria:
- A test in tests/unit/application/test_run_pipeline.py runs a Sync, Sync, Transform, Check Pipeline with segment=LOADS and asserts the fake orchestrator ran only the two Syncs and the later Steps have status 'skipped' (StepStatus.SKIPPED)
- The same Pipeline with segment=BUILDS asserts the two Syncs report 'passed_earlier' and the Transform and later Steps ran
- A Pipeline whose first Step is a Transform: LOADS returns a passing result without starting the orchestrator; a Pipeline with no Transform: BUILDS returns a passing result without starting the orchestrator
- A Step placed after the Transform (e.g. a reverse Sync) runs in BUILDS, not in LOADS
- No new StepStatus member is added in src/adops/application/ports.py

Failure examples:
- Splitting at the first non-Sync Step instead of the first TransformStep, so a Check before the Transform runs in the wrong segment
- An empty LOADS segment still calling the orchestrator with zero tasks and writing an empty Run Log
- Reporting LOADS's later Steps as PASSED_EARLIER, which tells the user Steps passed that never ran

#### segment-composes-with-deploy-and-branch (minScore 8) — BUILDS respects Deploy Plan and Branch start without loosening resume rules

BUILDS starts at max(split point, deploy start index or Branch first changed), an UNCHANGED Deploy Plan runs nothing, and the existing resume_from refusal for deploy/Branch runs is unchanged. 10 = all four combinations plus the unchanged refusal asserted; 8 = deploy-later-than-split, UNCHANGED and Branch combinations asserted.

Pass criteria:
- A DeployRun test whose start index is after the first Transform, with segment=BUILDS, asserts the run starts at the deploy's index, not at the Transform
- A DeployRun test whose Deploy Plan is UNCHANGED, with segment=BUILDS, asserts no Step ran and the result succeeded
- A Branch run with first_changed before the Transform and segment=BUILDS asserts it starts at the Transform
- Calling run_pipeline with resume_from and a deploy still raises ValueError('only a run that is neither a Branch run nor a deploy run can resume')

Failure examples:
- Using min() instead of max() so a BUILDS deploy reruns an unchanged Transform
- Routing segment through the resume_from code path, which then trips the resume-cannot-combine ValueError on every deploy run --all

#### fingerprints-and-seen-records-follow-segments (minScore 8) — Fingerprints are forgotten by LOADS and Accepted Change Records are marked seen only after BUILDS/WHOLE

A LOADS segment must forget the fingerprint of its own Steps and every later Step (Transform included), and _saving_seen_records must run only for passed WHOLE or BUILDS runs. 10 = both directions asserted against the fake fingerprint store and record store, including a failed BUILDS; 8 = LOADS-forgets and LOADS-does-not-save asserted.

Pass criteria:
- A test runs segment=LOADS under a DeployRun with stored fingerprints and asserts the fake store no longer holds the Transform Step's fingerprint afterwards
- A test runs segment=LOADS with Accepted Change Records and asserts the fake store's seen records are unchanged; the same with segment=BUILDS that passes asserts they are saved
- A BUILDS run that fails does not save seen records

Failure examples:
- Forgetting fingerprints only for Steps inside the LOADS window, so the following BUILDS deploy sees the Transform as UNCHANGED and skips it after new raw data loaded
- Saving seen records after the LOADS segment, so a later BUILDS failure leaves records marked seen that were never applied by a Transform

#### application-layer-boundary (minScore 8) — Segment lives in the application layer with no framework leak

Segment is a plain enum in src/adops/application and run_pipeline gains only a defaulted keyword, so every existing caller is untouched. 10 = no caller outside run_pipeline.py/test changes and no framework import; 8 = same with a trivial import line elsewhere.

Pass criteria:
- git diff of this phase touches no file outside src/adops/application/run_pipeline.py and tests/unit/application/test_run_pipeline.py (plus first_transform_index already from the domain)
- src/adops/application/run_pipeline.py imports no typer, dlt, dagster or os for this change
- Existing tests in tests/unit/interface/test_server.py and tests/unit/interface/test_backfill_command.py pass unchanged (segment defaults to WHOLE)

Failure examples:
- Making segment a required parameter, forcing edits in server.py, dagster_server.py and backfill_command.py
- Re-implementing the first-Transform lookup in run_pipeline.py instead of calling domain first_transform_index

Healer hint: The most likely failure is the fingerprint rule: a LOADS segment that forgets only its own Steps makes the BUILDS deploy skip the Transform; make FingerprintSavingStep forget from the Step to the end of the WHOLE Pipeline, regardless of segment.

</details>

### Phase 3 — Change Run all to Pipeline Dependency order

Technical ID: `order-run-all-by-pipeline-dependency` · Pipeline run planning · interface · medium

**Goal** — Make `adops run --all` (hand runs, Branch runs and `--changed` deploys) run Pipelines in the order run_all_order returns. For a loads_first group, it runs every member's Steps before its first Transform, then every member's remaining Steps. Each part is a separate run under that Pipeline's own Warehouse lock, and the run still stops at the first failure.

**Why** — This is the entry point that fixes the soak's first-run failure. A fresh Warehouse passes `run --all` without a hand-picked load order, and scripts/soak/setup.sh can drop its workaround. The user-visible text that still says 'name order' changes in the same phase, because this phase changes that behaviour.

**Changes**

- In run_command.run() for --all, build {stem: Pipeline} from pipeline_files(root), which stays sorted; change only its docstring so it no longer claims the Server uses the same order. Read each distinct Transform project's tree once through build_project_files(...).read_tree(project). Pass dbt_source_reads per project to run_all_order.
- For a group with loads_first=False, call run_one(stem) as today. For a loads_first group, first call run_one for each member in name order with segment=LOADS (members with no Transform run whole here). Then call run_one with segment=BUILDS for each member that has a Transform. Stop at the first failure as today. Save the settings marker once, only after every group passed, as today.
- Thread segment through run_one -> run_project -> run_in_environment / _run_branch_locked into run_pipeline. The Deploy Plan for `--changed` is recomputed inside the lock for each segment, as today; the BUILDS segment starts at max(split point, plan start). Each segment is its own run_project call, so it takes its own lock via _holding_lock and writes its own Run Log; two Run Logs per cycle member is accepted (user answer 2).
- Change the --all help text (run_command.py:326) from 'Run every Pipeline in name order' to 'Run every Pipeline after the Pipelines whose tables its Transform reads (name order breaks ties)'.
- Rewrite test_run_all_runs_every_pipeline_in_name_order (tests/unit/interface/test_run_command.py:1428) as a dependency-order test with a name-order tie. Keep test_run_all_takes_one_lock_per_pipeline_under_its_own_name green, extended so a loads_first member takes its own lock twice. Add a soak-shaped test: two Pipelines sharing one dbt project, events_sync's dbt reads shop_sync's tables, on an empty DuckDB Warehouse; `run --all` passes the first time and runs both Syncs before either Transform. Add a `--changed` test where an UNCHANGED upstream is skipped and the dependent still runs, and a failure-stops-the-run test in the loads segment.
- Simplify load_both_once in scripts/soak/setup.sh:179-190 to one `adops run --all --env stage` and delete the comment explaining the manual events_sync/shop_sync/events_sync order.
- In GLOSSARY.md, rewrite the 'Run all' entry to say dependency order with name order as the tie-break, and add a 'Pipeline Dependency' entry (Pipeline X waits for Pipeline Y when a dbt project used by X's Transform reads a source+table that Y's Sync loads; Pipelines in a cycle load first, then build). Note in it that Branch `run --all` of two Pipelines sharing one Source is not made correct by this.
- Inside the phase, record in docs/roadmaps/agentic-dataops/decisions.md that horizon-8 'name order' is superseded by dependency order. Leave the per-Pipeline Warehouse lock decision as it is.
- Pass `segment (WHOLE|LOADS|BUILDS)` through `src/adops/interface/run_command.py`, which drops it today.

**Files / areas**

- `src/adops/interface/run_command.py`
- `tests/unit/interface/test_run_command.py`
- `scripts/soak/setup.sh`
- `GLOSSARY.md`
- `docs/roadmaps/agentic-dataops/decisions.md` (supersede h8 name order)

**How to verify**

- **A fresh Warehouse passes run --all for the soak shape on the first try** — A test in tests/unit/interface/test_run_command.py builds events_sync and shop_sync sharing one dbt project on a new DuckDB Warehouse, runs the CLI `run --all`, and asserts exit code 0
- **Per-Pipeline lock, stop-at-first-failure and --changed survive the new loop** — test_run_all_takes_one_lock_per_pipeline_under_its_own_name passes, extended so a loads_first member's lock name appears exactly twice and a singleton's exactly once
- **run_command only wires: ordering logic stays in the domain** — grep of src/adops/interface/run_command.py finds no yaml.safe_load of dbt files and no topological-sort code; it calls run_all_order
- **GLOSSARY tells users the new order and its limit** — GLOSSARY.md's **Run all** entry no longer contains 'in name order' as the order rule and names dependency order with name order breaking ties

**Done when** — `adops run --all` running Pipelines in Pipeline Dependency order with loads-first cycle groups, proven by the soak-shaped first-run test in tests/unit/interface/test_run_command.py passing on an empty Warehouse, and every check under *How to verify* passes its bar.

**Depends on** — Add Pipeline Dependency order for Run all, Add a Step window to Pipeline runs

**Guards**

- g1: new run() branches (singleton vs loads_first group, member without Transform, failure in loads segment, --changed) are covered in tests/unit/interface/test_run_command.py
- g3/g4: GLOSSARY.md and decisions.md edits contain no hostnames, IPs, account ids or .env values; run the Identifier Guard before committing
- g13: 'Pipeline Dependency' is defined in GLOSSARY.md before being bolded anywhere, and 'Run all' no longer says name order
- g6: tests/e2e is not changed; test_server.py:878 `run --all --env stage` (a single demo Pipeline) still passes in its matrix job
- g2: ruff check clean
- g11: no pragma: no cover in any changed src/adops file

<details><summary>Reference — full rubric</summary>

#### soak-first-run-passes (minScore 8) — A fresh Warehouse passes run --all for the soak shape on the first try

Derived from user answers 1 and 2: on an empty Warehouse, `adops run --all` with two Pipelines sharing one dbt project must run both Syncs before either Transform and pass the first time, with no hand-picked order. 10 = asserted on DuckDB with Step order and table row counts checked; 8 = asserted with Step order and success; below 8 = only a mocked run_project order is checked.

Pass criteria:
- A test in tests/unit/interface/test_run_command.py builds events_sync and shop_sync sharing one dbt project on a new DuckDB Warehouse, runs the CLI `run --all`, and asserts exit code 0
- The same test asserts, from the recorded Step order or Run Logs, that both Syncs finished before either Transform started
- The test asserts the dbt models built by the Transform exist in the Warehouse afterwards
- scripts/soak/setup.sh load_both_once runs a single `run --all --env stage` and no longer contains 'first events_sync Transform failed as expected'

Failure examples:
- Testing only with a fake run_project that records names, so the real segment threading into run_pipeline is never exercised and the BUILDS segment re-runs the Syncs
- Passing loads_first groups through as whole runs in name order, which reproduces the soak failure because events_sync's Transform still runs before shop_sync loads

#### locks-failures-and-changed-preserved (minScore 8) — Per-Pipeline lock, stop-at-first-failure and --changed survive the new loop

Each segment is its own run_project call under that Pipeline's own lock; the run stops at the first failure, including one in a LOADS segment; under --changed an UNCHANGED upstream is skipped while its dependent still runs; the settings marker is saved only when every group passed. 10 = all four asserted plus a cycle member's lock taken exactly twice; 8 = all four asserted.

Pass criteria:
- test_run_all_takes_one_lock_per_pipeline_under_its_own_name passes, extended so a loads_first member's lock name appears exactly twice and a singleton's exactly once
- A test makes shop_sync's LOADS segment fail and asserts exit code 1, no BUILDS segment ran for any member, and the settings marker file was not written
- A `--changed --env stage` test with an UNCHANGED upstream asserts the upstream reports 'unchanged' and the dependent Pipeline still runs
- `adops run my_pipeline` (single Pipeline, no --all) still makes exactly one WHOLE run_project call

Failure examples:
- Holding one lock across both segments of a cycle member, which blocks the other member's LOADS segment and deadlocks if a parallel run holds the other lock
- Continuing to the BUILDS segments after a LOADS failure because the loop checks failure only between groups
- Saving the settings marker after the LOADS segments, so a failed BUILDS leaves the deploy marked done

#### interface-only-wiring (minScore 7) — run_command only wires: ordering logic stays in the domain

run_command reads files and calls dbt_source_reads/run_all_order; it does not re-derive dependencies. Each distinct dbt project tree is read once. 10 = no parsing of sources.yml or graph logic in run_command.py and a test proves one read per shared project; 8 = no parsing/graph logic in run_command.py.

Pass criteria:
- grep of src/adops/interface/run_command.py finds no yaml.safe_load of dbt files and no topological-sort code; it calls run_all_order
- A test with two Pipelines sharing one dbt project asserts read_tree was called once for that project
- The --all help text no longer says 'Run every Pipeline in name order; stop at the first failure.' and says name order only breaks ties
- The pipeline_files docstring no longer claims the Server uses the same order

Failure examples:
- Reading the dbt tree once per Transform Step instead of once per project, doubling I/O for the shared-project case
- Updating the help text but leaving the pipeline_files docstring saying run --all uses name order

#### glossary-describes-new-order (minScore 7) — GLOSSARY tells users the new order and its limit

GLOSSARY.md (read by users) must describe Run all as dependency order with name-order tie-break and define Pipeline Dependency, including the loads-first rule for cycles and the Branch shared-Source limit. 10 = both entries exact and the Identifier Guard passes; 8 = both entries present and accurate.

Pass criteria:
- GLOSSARY.md's **Run all** entry no longer contains 'in name order' as the order rule and names dependency order with name order breaking ties
- GLOSSARY.md has a **Pipeline Dependency** entry that says a cycle loads first, then builds, and that Branch `run --all` of two Pipelines sharing one Source is not made correct
- uv run python scripts/identifier_guard.py passes

Failure examples:
- Adding Pipeline Dependency but leaving the Run all entry's 'in name order' sentence, so the glossary contradicts itself

Healer hint: If the soak-shaped test fails, check that segment really reaches run_pipeline through run_one -> run_project -> run_in_environment/_run_branch_locked; a dropped keyword silently runs WHOLE and the Transform fires before the other Sync.

</details>

### Phase 4 — Drop Pending Load Packages whose tables are missing

Technical ID: `drop-stale-pending-load-packages` · Sync loading · cross-cutting · medium

**Goal** — Before a Sync replays a Pending Load Package left in the dlt State Folder, check that the current Warehouse has every non-_dlt_ table in it. If it does, replay the package as today. If not, abort the package with dlt's public abort_packages(), which rewinds the Incremental cursor to before the package, and print one line. The next Sync then re-reads those rows from the Source.

**Why** — This is one small slice across layers: a pure replay rule and the DltSync adapter change in infrastructure, plus a notes field on the application SyncResult so the CLI can print the line through the Step notes it already prints. Today _finish_pending_load always replays. After a release switch, or after an upgrade plus a Warehouse Switch, that replay hits a Warehouse without those tables and breaks the first Sync. Nothing else in this horizon uses the pieces.

**Changes**

- In dlt_sync.py add a small pure predicate `should_replay(package_tables: set[str], existing: set[str]) -> bool`. It ignores names starting with `_dlt_`, so a fresh Warehouse with no _dlt_ tables still replays a package whose data tables exist.
- Change _finish_pending_load(pipeline) (dlt_sync.py:326-332). When pipeline.has_pending_data, collect the table names of every pending package through the public API only: list_extracted_load_packages / list_normalized_load_packages, then get_load_package_info(load_id).jobs[*].job_file_info.table_name and schema_update. Query information_schema.tables for them in the pipeline's dataset via the existing warehouse_client query used by _measure_warehouse, mapping connection errors to WarehouseUnreachable as there. Replay (normalize + load) when should_replay; otherwise call pipeline.abort_packages() and return a note such as 'Dropped an unfinished load for <table>: its tables are not in this Warehouse; the rows will be read again'. Do not use the deprecated drop_pending_packages or read package folders directly.
- Add `notes: tuple[str, ...] = ()` to SyncResult in application/ports.py. DltSync.sync collects the drop notes into it, and run_pipeline (around :343) adds them to the StepOutcome notes, which run_command already prints as Step note lines (run_command.py:1063).
- Extend tests/unit/infrastructure/test_dlt_sync.py, reusing leave_an_unfinished_load, with row counts asserted, not just a passing Sync. Cases: (a) release switch, package pending, tables exist -> replayed, no note; (b) package pending, tables missing in a new DuckDB Warehouse -> aborted, one note, and the next Sync loads every Source row (no Incremental rows lost); (c) the same on the postgres_warehouse fixture; (d) a package whose only missing table is _dlt_* -> replayed; (e) Warehouse unreachable during the check -> WarehouseUnreachable. Add a run_pipeline test that a SyncResult note reaches the StepReport.
- Add a 'Pending Load Package' entry to GLOSSARY.md and amend the 'dlt State Folder' entry to mention the drop line. In docs/playbooks/promotion.md, replace answer 3's 'After a release switch it was not tried with a package pending' and the matching 'not tried' clause at :499 with the tested behaviour.
- Pass `Pending Load Package drop note` through `src/adops/infrastructure/dlt_sync.py`, which drops it today.
- Pass `Pending Load Package drop note` through `src/adops/application/ports.py`, which drops it today.
- Pass `Pending Load Package drop note` through `src/adops/application/run_pipeline.py`, which drops it today.

**Files / areas**

- `src/adops/infrastructure/dlt_sync.py`
- `src/adops/application/ports.py`
- `src/adops/application/run_pipeline.py`
- `tests/unit/infrastructure/test_dlt_sync.py`
- `GLOSSARY.md`
- `tests/unit/application/test_run_pipeline.py` (the phase adds a run_pipeline test that a SyncResult note reaches the StepReport)
- `docs/playbooks/promotion.md` (changes rewrite answer 3's 'not tried with a package pending' clause)

**How to verify**

- **A Pending Load Package is replayed only when its tables exist, else aborted with no lost rows** — tests/unit/infrastructure/test_dlt_sync.py case (a): tables exist, package pending -> rows in the Warehouse equal the Source rows and no note is returned
- **The drop note travels SyncResult -> StepOutcome -> StepReport -> printed line** — SyncResult in src/adops/application/ports.py has notes: tuple[str, ...] = () so existing SyncResult(...) constructions (tests/unit/application/fakes.py) still work
- **Rule in infrastructure, plain field in application, public dlt API only** — should_replay has direct tests: all tables present -> True; one data table missing -> False; only _dlt_ tables missing -> True; empty package table set -> True

**Done when** — DltSync replaying a Pending Load Package only when the current Warehouse holds its tables and otherwise aborting it with one printed note, proven by the row-counting tests (a)-(e) in tests/unit/infrastructure/test_dlt_sync.py, and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g7: dlt_sync.py changes trigger the MySQL, MariaDB and MSSQL connector jobs; the change is source-agnostic (it touches only the destination side), so those suites must stay green
- g1: should_replay, the replay/abort branches and the unreachable mapping are all covered; Postgres variants use postgres_warehouse
- g12: Postgres-backed cases use the existing postgres_warehouse fixture, which fails rather than skips without ADOPS_TEST_POSTGRES_DSN
- g10: ports.py only gains a plain tuple field; no framework import enters application
- g8: no dlt version change; only public dlt 1.32 methods are used
- g3/g4/g13: GLOSSARY.md and promotion.md edits pass the Identifier Guard, and 'Pending Load Package' is defined before use
- g11: no pragma: no cover in any changed src/adops file

**Rollback** — An aborted package is deleted by dlt, but its rows are re-read by the next Sync because abort_packages rewinds the local cursor; reverting the phase restores the always-replay behaviour with no data migration.

<details><summary>Reference — full rubric</summary>

#### replay-or-abort-matches-warehouse (minScore 8) — A Pending Load Package is replayed only when its tables exist, else aborted with no lost rows

Derived from user answer 3: replay when the current Warehouse has every non-_dlt_ table of the package, otherwise abort via pipeline.abort_packages() and let the next Sync re-read the rows. 10 = cases (a)-(e) assert exact row counts on DuckDB and Postgres including the rows that were in the aborted package; 8 = cases (a)-(e) pass with row counts asserted; below 8 = any case checks only that the Sync passed.

Pass criteria:
- tests/unit/infrastructure/test_dlt_sync.py case (a): tables exist, package pending -> rows in the Warehouse equal the Source rows and no note is returned
- Case (b): new DuckDB Warehouse without the tables -> the Sync passes, exactly one note is returned, and after the next Sync SELECT count(*) of each table equals the Source's full row count
- Case (c) repeats (b) on the postgres_warehouse fixture
- Case (d): only a _dlt_* table is missing -> package replayed
- Case (e): the Warehouse is unreachable during the table check -> WarehouseUnreachable is raised
- grep of src/adops/infrastructure/dlt_sync.py finds no drop_pending_packages and no direct reads of the load/ package folders for this check

Failure examples:
- Aborting the package but not checking that the next Sync re-reads its rows, so an Incremental table silently loses the rows between the old and new cursor
- Checking table existence in the default schema instead of the pipeline's dataset, so a Postgres Warehouse that has the tables in raw_<source> still aborts
- Collecting table names only from normalized packages, so a package killed after extract is replayed into a Warehouse without its tables

#### drop-note-reaches-the-user (minScore 8) — The drop note travels SyncResult -> StepOutcome -> StepReport -> printed line

The one-line drop note must reach the CLI output as a Step note line, alongside any accepted-change notes already produced. 10 = a run_pipeline test and a CLI-output test both assert the text; 8 = the run_pipeline test asserts the note in StepReport.notes.

Pass criteria:
- SyncResult in src/adops/application/ports.py has notes: tuple[str, ...] = () so existing SyncResult(...) constructions (tests/unit/application/fakes.py) still work
- A test in tests/unit/application/test_run_pipeline.py with a fake Sync returning notes asserts the StepReport for that Sync Step contains the note
- The same test (or another) with an Accepted Change Record applied asserts both the 'Applied accepted-change record' note and the drop note are present
- The note text names the table and says the rows will be read again

Failure examples:
- Building StepOutcome(..., notes=applied) unchanged so the SyncResult notes are dropped at run_pipeline and never printed
- Replacing the applied-record notes with the drop notes instead of concatenating them

#### layering-and-public-dlt-api (minScore 7) — Rule in infrastructure, plain field in application, public dlt API only

should_replay is a pure function in dlt_sync.py; application code gains only a plain tuple field; only public dlt 1.32 methods are used. 10 = should_replay unit-tested directly with _dlt_ and empty-set cases and no dlt import outside infrastructure; 8 = no framework import added to application.

Pass criteria:
- should_replay has direct tests: all tables present -> True; one data table missing -> False; only _dlt_ tables missing -> True; empty package table set -> True
- src/adops/application/ports.py and run_pipeline.py import nothing from dlt
- uv sync --locked succeeds with no dlt version change in pyproject.toml

Failure examples:
- Putting the information_schema query in run_pipeline.py, leaking Warehouse SQL into the application layer
- should_replay returning False for an empty table set, aborting a package that only carried schema updates

Healer hint: If case (b) loses rows, the abort happened after the cursor was already committed; make sure abort_packages() is called before pipeline.run and assert full Source counts after the second Sync.

</details>

### Phase 5 — Move aside unstamped dlt folders missing their tables

Technical ID: `treat-unstamped-folder-as-warehouse-switch` · Sync loading · cross-cutting · medium

**Goal** — When a dlt State Folder has no Warehouse identity stamp (made before horizon 26) and NONE of the Pipeline's raw tables exist in the current Warehouse, treat it as a Warehouse Switch: move the folder aside, as h26 does for a stamped switch, so the Sync does a full load. When any of its tables are there, adopt and stamp the folder as today.

**Why** — This is one small slice across layers: a table probe and a stricter adoption rule in infrastructure, plus the check_state_folder call site in the CLI. After `adops upgrade` plus an in-place DuckDB Warehouse change in the soak, the unstamped folder was adopted. Its old Incremental cursor then made the new Warehouse receive only newer rows, or the first Sync failed. Dropping the pending package alone cannot fix the cursor. User answer 4 amends h26's 'an unstamped folder is adopted'.

**Changes**

- Give ensure_warehouse_identity(state_dir, identity, now, *, tables_absent: Callable[[], bool] = lambda: False) a probe. It calls the probe only when the recorded identity is None (unstamped). When the probe returns True, it moves the folder aside with the existing _move_aside and returns the moved path; otherwise it adopts and stamps the folder as today. Update its docstring.
- Add `none_exist(warehouse: ResolvedWarehouse, tables: set[tuple[str, str]]) -> bool` on WarehouseSchemas (warehouse_schemas.py). It uses the existing scratch_client and an information_schema.tables query on SchemaLayout.raw(source) plus the dlt-normalised table name, and is True only when every pair is absent (an empty set gives False).
- Change run_command.check_state_folder to take the Pipeline and pass a probe built from synced_tables(pipeline) (domain/pipeline_dependency.py) and WarehouseSchemas.none_exist. A Pipeline with no Sync gives an empty set and therefore adopts. The existing 'Warehouse changed for <env>: old dlt state kept at ...; starting fresh' line is reused. For the Branch call (_run_branch, :856) and the stage call in warehouse_schemas._pipeline, pass no probe, which keeps today's adoption, because adops creates Branch folders stamped since h26.
- Tests in test_dlt_state_folder.py: unstamped plus no tables -> moved aside; unstamped plus all tables present -> adopted and stamped; unstamped plus some tables present (a table newly added to a Sync) -> adopted and stamped, so append-only tables are not reloaded; stamped folders never call the probe. Tests for none_exist on DuckDB and on postgres_warehouse.
- Add a test in tests/unit/interface/test_run_command.py that reproduces the soak's DuckDB in-place switch. Load shop_sync into DuckDB file A, delete the identity stamp to mimic a pre-h26 folder, leave an unfinished load, point the Environment at DuckDB file B, and run. The first Sync passes and the row counts equal the Source's full row counts.
- Inside the phase, amend the horizon-26 'an unstamped folder is adopted' line in docs/roadmaps/agentic-dataops/decisions.md, close the h26 upgrade + Warehouse switch blocker (blockers.md:90), and amend the GLOSSARY 'Warehouse Switch' entry and the promotion.md big-bug brief (:600-609).
- Pass `tables_absent probe` through `src/adops/interface/run_command.py`, which drops it today.
- Pass `tables_absent probe` through `src/adops/infrastructure/dlt_state_folder.py`, which drops it today.
- Pass `tables_absent probe` through `src/adops/infrastructure/warehouse_schemas.py`, which drops it today.
- Add a test with two Pipelines sharing one unstamped Environment dlt State Folder where only the running Pipeline's tables are absent: assert the folder is moved aside and the OTHER Pipeline's next Sync restores its cursor from the Warehouse (restore_from_destination) with no duplicate or missing rows.

**Files / areas**

- `src/adops/infrastructure/dlt_state_folder.py`
- `src/adops/infrastructure/warehouse_schemas.py`
- `src/adops/interface/run_command.py`
- `tests/unit/infrastructure/test_dlt_state_folder.py`
- `tests/unit/interface/test_run_command.py`
- `tests/unit/infrastructure/test_warehouse_schemas.py` (tests for the new WarehouseSchemas.none_exist on DuckDB and postgres_warehouse belong in WarehouseSchemas' own test file)
- `GLOSSARY.md` (changes amend the 'Warehouse Switch' entry)
- `docs/playbooks/promotion.md` (changes amend the big-bug brief)
- `src/adops/domain/pipeline_dependency.py` (imported for synced_tables to build the probe (read-only use; listed so the import is expected))
- `docs/roadmaps/agentic-dataops/decisions.md` (amend h26 unstamped adoption)
- `docs/roadmaps/agentic-dataops/blockers.md` (close the h26 upgrade + switch blocker)

**How to verify**

- **Unstamped folder moved aside only when none of its tables exist** — tests/unit/infrastructure/test_dlt_state_folder.py: unstamped + probe True -> the returned path contains '.moved-' and the new folder holds only the identity stamp
- **WarehouseSchemas.none_exist looks in raw_<Source> with dlt-normalised names on both Warehouse kinds** — tests/unit/infrastructure/test_warehouse_schemas.py has none_exist tests on DuckDB and on postgres_warehouse: all absent -> True; one present -> False; empty set -> False
- **The DuckDB in-place switch reproduction loads every Source row** — A test in tests/unit/interface/test_run_command.py loads shop_sync into DuckDB file A, deletes adops-warehouse-identity.json, leaves an unfinished load, points the Environment at DuckDB file B, runs, and asserts exit code 0
- **Branch and warehouse_schemas callers keep plain adoption** — src/adops/infrastructure/warehouse_schemas.py still calls ensure_warehouse_identity(state_dir, self._warehouse_identity) with no probe

**Done when** — An unstamped dlt State Folder whose Pipeline has none of its raw tables in the current Warehouse moved aside and fully reloaded (adopted when any table exists), proven by the DuckDB in-place-switch reproduction test in tests/unit/interface/test_run_command.py asserting full row counts, and every check under *How to verify* passes its bar.

**Depends on** — Add Pipeline Dependency order for Run all

**Guards**

- g1: the probe branches, none_exist on both Warehouse kinds and the new check_state_folder path are covered
- g12: Postgres cases use postgres_warehouse and fail without ADOPS_TEST_POSTGRES_DSN
- g6: the soak reproduction stays in the unit tier (h26 precedent), so neither 20-minute e2e job grows; test_a_warehouse_switch_moves_dlt_state_aside_and_loads_duckdb_in_full must still pass
- g3/g4/g13: decisions.md, blockers.md, GLOSSARY.md and promotion.md edits pass the Identifier Guard and use defined terms
- g11: no pragma: no cover in any changed src/adops file

**Rollback** — The moved-aside `<env>.moved-<ts>` folder is kept untouched, so an operator can rename it back to restore the old state; reverting the phase restores plain adoption.

<details><summary>Reference — full rubric</summary>

#### probe-decides-only-for-unstamped (minScore 8) — Unstamped folder moved aside only when none of its tables exist

Derived from user answer 4: an unstamped dlt State Folder is moved aside when the probe says every synced table is absent, and adopted and stamped when any exists; a stamped folder never calls the probe. 10 = all four branches tested plus the moved folder's contents asserted intact; 8 = all four branches tested.

Pass criteria:
- tests/unit/infrastructure/test_dlt_state_folder.py: unstamped + probe True -> the returned path contains '.moved-' and the new folder holds only the identity stamp
- Unstamped + probe False (all tables present) and unstamped + some tables present -> folder adopted, stamped, nothing moved
- A stamped folder (same or different identity) with a probe that raises asserts the probe is never called
- The moved-aside folder still contains the original dlt state files byte-for-byte

Failure examples:
- Calling the probe before taking the folder lock, so two concurrent runs both move the folder aside
- Treating the corrupt-stamp case (recorded identity '') as unstamped and probing it, changing h26 behaviour for a corrupt stamp
- Moving aside when SOME tables are missing, which reloads every append-only table after a user just added a new table to a Sync

#### none-exist-checks-the-right-schema (minScore 8) — WarehouseSchemas.none_exist looks in raw_<Source> with dlt-normalised names on both Warehouse kinds

none_exist is True only when every (Source, table) pair is absent in SchemaLayout.raw(source) with the dlt-normalised table name, and False for an empty set. 10 = DuckDB and postgres_warehouse tests cover all-absent, one-present, a mixed-case table name and the empty set; 8 = both Warehouse kinds with all-absent/one-present/empty.

Pass criteria:
- tests/unit/infrastructure/test_warehouse_schemas.py has none_exist tests on DuckDB and on postgres_warehouse: all absent -> True; one present -> False; empty set -> False
- A test with a table declared with upper-case letters in the Sync asserts none_exist finds the dlt-normalised (snake_case) table
- A Pipeline with no Sync Step adopts its unstamped folder (empty set -> False)

Failure examples:
- Querying the stage Warehouse's schema name without the Environment's schema prefix, so every table looks absent and a healthy upgraded Project reloads in full
- Comparing raw table names without dlt normalisation, so 'OrderItems' is never found and the folder is moved aside

#### soak-switch-reproduced-with-full-rows (minScore 8) — The DuckDB in-place switch reproduction loads every Source row

A unit-tier reproduction of the soak's upgrade + DuckDB in-place switch must pass its first Sync and leave full row counts. 10 = row counts equal the Source per table and the 'Warehouse changed for' line is asserted; 8 = first Sync passes with full row counts.

Pass criteria:
- A test in tests/unit/interface/test_run_command.py loads shop_sync into DuckDB file A, deletes adops-warehouse-identity.json, leaves an unfinished load, points the Environment at DuckDB file B, runs, and asserts exit code 0
- The test asserts SELECT count(*) per table in file B equals the Source's row count
- The test asserts the output contains 'Warehouse changed for' and the kept '.moved-' path
- tests/e2e/test_demo_sync.py::test_a_warehouse_switch_moves_dlt_state_aside_and_loads_duckdb_in_full is unchanged

Failure examples:
- Asserting only that the run passed: with the old cursor adopted, the Sync passes but loads only rows newer than the cursor
- Building the probe before the Environment's Warehouse is resolved, so it checks file A instead of file B

#### branch-and-stage-paths-unchanged (minScore 7) — Branch and warehouse_schemas callers keep plain adoption

Only check_state_folder's Environment path passes a probe; the Branch call and WarehouseSchemas._pipeline keep the default probe (adopt). 10 = a test proves a Branch run with an unstamped folder adopts; 8 = code shows no probe passed at those call sites and existing Branch tests pass.

Pass criteria:
- src/adops/infrastructure/warehouse_schemas.py still calls ensure_warehouse_identity(state_dir, self._warehouse_identity) with no probe
- The Branch call site of check_state_folder passes no probe, and existing Branch-run tests in tests/unit/interface/test_run_command.py pass unchanged
- ensure_warehouse_identity's docstring no longer says 'An unstamped folder is adopted as it is.' without the table condition

Failure examples:
- Passing the probe from the Branch path, so a Branch whose raw schemas are not created yet moves its own fresh folder aside on every first run

Healer hint: If the reproduction still loads too few rows, the probe is checking the wrong Warehouse or schema prefix; log the schema/table pairs none_exist queries and compare with SchemaLayout.raw for the run's Environment.

</details>

### Phase 6 — Test three parallel run questions on Postgres

Technical ID: `test-h24-concurrency-questions-on-postgres` · Parallel Pipeline runs · infrastructure · medium

**Goal** — Settle the three open horizon-24 questions with local Postgres unit-tier tests: two brand-new Pipelines' first loads into one fresh raw schema at the same moment; one Pipeline's Sync loading raw tables while another Pipeline's dbt Transform reads them; a long dbt build holding the dbt Lock while another Transform waits with a shortened wait. Fix only what fails, and write the answers into docs/playbooks/promotion.md.

**Why** — Parallel Pipeline runs on Postgres shipped in horizon 24. The soak left these three cases 'not tried', and blockers :76 and :83 stay open until they have evidence. The test fixtures, subprocess lock holders and a configurable dbt Lock timeout already exist, so this is test work in the infrastructure tier, plus a fix only where a test fails.

**Changes**

- Create tests/unit/infrastructure/test_parallel_runs_postgres.py on the existing postgres_warehouse fixture. Run each competitor in a subprocess, never a thread: dlt pipeline context and dbtRunner are process-global, and dbt_transform clears os.environ. Use multiprocessing Events/Barriers so the overlap is forced, not timing-dependent.
- Test 1: two new Pipelines, each with its own dlt State Folder, first-load different tables into the same fresh raw_<source> schema after a barrier. Assert both Syncs pass and both tables and the _dlt_* tables exist exactly once, which answers the _dlt_* first-creation race (blockers.md:76).
- Test 2: load the raw tables once first (so a real old version exists). Then, in a child process, run the Sync with dlt's load step patched to wait on a multiprocessing Event just before the load job commits (patch the child's dlt load client / job completion entry point, named in the test), while another child runs the other Pipeline's real dbt Transform over those raw tables. Release the Event after dbt starts. Assert dbt reads either the old or the new complete table, never a half-loaded or empty one, and that both runs pass. This answers blockers.md:83.
- Test 3: a holder subprocess takes dbt_lock (warehouse_lock.py:75-108) and keeps it. A LockedTransform with timeout of a few seconds raises TransformBusyError, and it passes when the holder releases within the wait. Keep the production 30-minute default and the 'no retry' rule.
- If a test fails, fix the smallest piece in the adapter it names (dlt_sync.py or dbt_transform.py) with a test for the fix. If a fix would be more than a medium change, stop and replan instead of widening this phase.
- Rewrite promotion.md answers 1, 7 and 8 (:512-516, :546-549, :550-555) and the remaining 'not tried' clauses at :499 with the test results. Add GLOSSARY entries for 'dbt Lock' and 'Pipeline Lock', and update 'Warehouse lock' (:163-165) to mention the Pipeline Lock. Close blockers :76 and :83, and note that :82 is now answered by test 3.

**Files / areas**

- `tests/unit/infrastructure/test_parallel_runs_postgres.py`
- `docs/playbooks/promotion.md`
- `GLOSSARY.md`
- `docs/roadmaps/agentic-dataops/blockers.md` (close the two h24 blockers with test results)

**How to verify**

- **Each test forces the overlap with multiprocessing barriers in subprocesses** — tests/unit/infrastructure/test_parallel_runs_postgres.py uses multiprocessing (Process/Barrier/Event), not threading, for the competitors
- **Assertions state the answer each blocker asked for** — Test 1 queries information_schema and asserts each data table and _dlt_loads/_dlt_version/_dlt_pipeline_state exists exactly once in the raw schema, and both Syncs passed
- **Only failing cases get fixes, and promotion.md states the tested answers** — git diff shows src/adops changes only in dlt_sync.py or dbt_transform.py, each with a test that fails without it, or no src change at all

**Done when** — tests/unit/infrastructure/test_parallel_runs_postgres.py with three passing subprocess-based Postgres tests, one per horizon-24 question, and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g12: all three tests use postgres_warehouse and fail, never skip, without ADOPS_TEST_POSTGRES_DSN (local postgresql://postgres:adops@localhost:55432/postgres)
- g9: no new pytest marker; the tests are plain unit-tier tests
- g1: any fix in src/adops keeps 100% line and branch coverage
- g7: if a fix touches dlt_sync.py, the connector suites must stay green
- g3/g4/g13: promotion.md, GLOSSARY.md and blockers.md edits pass the Identifier Guard; 'dbt Lock' and 'Pipeline Lock' get GLOSSARY entries as g13 requires
- g11: no pragma: no cover in any changed src/adops file

<details><summary>Reference — full rubric</summary>

#### overlap-is-forced-not-timed (minScore 8) — Each test forces the overlap with multiprocessing barriers in subprocesses

Derived from user answer 5: each of the three questions is a local Postgres unit-tier test whose competitors run in separate processes and overlap through Barriers/Events, not sleeps. 10 = no time.sleep used to create overlap and each test asserts the overlap actually happened (both sides were inside the critical section); 8 = Barriers/Events used and tests pass five runs in a row.

Pass criteria:
- tests/unit/infrastructure/test_parallel_runs_postgres.py uses multiprocessing (Process/Barrier/Event), not threading, for the competitors
- grep of the file for 'time.sleep' finds none used to create the overlap
- Running `for i in 1 2 3 4 5; do uv run pytest tests/unit/infrastructure/test_parallel_runs_postgres.py || break; done` with ADOPS_TEST_POSTGRES_DSN set passes all 5 times
- Without ADOPS_TEST_POSTGRES_DSN the file fails, not skips (uses the postgres_warehouse fixture)
- No new pytest marker appears in the file

Failure examples:
- Running both Syncs in threads: dlt's process-global pipeline context makes the second Sync reuse the first one's state, so the test passes without testing anything
- Starting two processes and hoping they overlap, so the test passes on a fast laptop with no real concurrency

#### assertions-answer-the-questions (minScore 8) — Assertions state the answer each blocker asked for

Test 1 asserts both tables and the _dlt_* tables exist exactly once after a simultaneous first load; Test 2 asserts dbt saw a complete old or new table, never partial or empty; Test 3 asserts TransformBusyError on a short wait and success when the holder releases. 10 = each assertion names exact counts; 8 = each question has a direct assertion, not just 'both passed'.

Pass criteria:
- Test 1 queries information_schema and asserts each data table and _dlt_loads/_dlt_version/_dlt_pipeline_state exists exactly once in the raw schema, and both Syncs passed
- Test 2 asserts the dbt model's row count equals either the old load's count or the new load's count
- Test 3 asserts a LockedTransform with a timeout of a few seconds produces TransformBusyError while a holder subprocess has dbt_lock, and passes when the holder releases within the wait
- src/adops/infrastructure/warehouse_lock.py still has DEFAULT_LOCK_TIMEOUT = 30 * 60

Failure examples:
- Test 2 asserting only that dbt ran, which passes even if dbt read an empty table mid-load
- Test 3 lowering DEFAULT_LOCK_TIMEOUT in production code to make the test fast instead of passing timeout= to LockedTransform

#### fixes-are-minimal-and-documented (minScore 7) — Only failing cases get fixes, and promotion.md states the tested answers

Any source change is confined to the adapter a failing test names (dlt_sync.py or dbt_transform.py) with its own regression test; docs/playbooks/promotion.md and GLOSSARY.md (user-facing) state the tested answers. 10 = no unrelated src change and every 'not tried' clause for these questions replaced; 8 = promotion.md answers 1, 7 and 8 rewritten with results.

Pass criteria:
- git diff shows src/adops changes only in dlt_sync.py or dbt_transform.py, each with a test that fails without it, or no src change at all
- docs/playbooks/promotion.md no longer contains 'The truly simultaneous first load was not tried' and states what the tests showed
- GLOSSARY.md has **dbt Lock** and **Pipeline Lock** entries; the dbt Lock entry says a 30-minute wait then TransformBusyError, not retried
- uv run python scripts/identifier_guard.py passes

Failure examples:
- Adding a retry loop around the dbt Lock to make Test 3 pass, which breaks the documented no-retry rule
- Writing promotion.md answers from the plan's expectation before the tests have run

Healer hint: If Test 2 is flaky the patch point inside the child's dlt load step is wrong; patch the job-completion call named in the test so the Event wait sits right before the commit, and assert the overlap flag instead of relying on timing.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| needs: dbt sources readable from YAML | present. Every shipped dbt project declares its sources in a plain models/sources.yml. The schema is a Jinja string: src/adops/templates/demo/dbt/models/sources.yml:4-8 has source `raw_shop`, schema "{{ var('adops_raw_schema_shop', 'raw_shop') }}", tables customers and orders. scripts/soak/project/dbt/models/sources.yml:4-9 is the same plus `events`. src/adops/templates/plain/dbt/models/sources.yml.example:12-16 has source app_db and var adops_raw_schema_app_db. The plain starter ships no sources.yml (starter.sql reads no source). tests/e2e/demo_project.py copies the demo template. Models use {{ source('raw_shop','orders') }} (demo/dbt/models/orders.sql:2, soak events.sql:2). | src/adops/templates/demo/dbt/models/sources.yml | A yaml.safe_load of sources: works without running dbt. The dbt source NAME (raw_shop) is not the adops Source name (shop), so the plan cannot map on source name. It must map the dbt source to the adops Source by reading the schema string: the var name adops_raw_schema_<Source> (regex, like uses_raw_schema_var), or a literal raw_<Source>, or, with no schema key, dbt's default schema = the source name. The table is the dbt table `identifier:` if set, else its `name:`. Sources whose schema matches none of these are ignored. Add a test that the soak's raw_shop.events maps to (shop, events). |
| needs: raw schema naming contract | present. SchemaLayout.raw(source) = f"{prefix}raw_{source}" (src/adops/domain/branch_environment.py:68-69). raw_schema_var(source) = f"adops_raw_schema_{source}" (:142-143). uses_raw_schema_var runs a regex over .yml/.yaml bytes (:146-151). DbtTransform._build_args passes --vars {adops_raw_schema_<source>: schema} only when raw_schemas is non-empty (src/adops/infrastructure/dbt_transform.py:164-178). Only Branch runs set raw_schemas (run_command.py:903), so stage/prod/dev dbt falls back to the default 'raw_<source>' inside the var() call. dlt loads into dataset_name=layout.raw(step.source) (dlt_sync.py:281), and table names go through NAMING.normalize_table_identifier (dlt_sync.py:316, :477). | src/adops/domain/branch_environment.py | The pure domain mapper can reuse raw_schema_var to recognise the var. The owner key should be (adops Source, normalized table name), the same tuple validate_command._synced_tables builds. Matching should apply dlt's table-name normalization, or at least lower-case. |
| needs: project files port for reading the dbt tree | present. The ProjectFiles port has read_tree(relative_dir) -> Mapping[path, bytes] (src/adops/application/ports.py:227-230). Its implementation is ProjectTree, built by run_command.build_project_files (run_command.py:250-251). Application code already reads dbt files through it (run_pipeline._ensure_sources_parameterized :810-819, _step_files :804-807). | src/adops/application/ports.py | The plan can put a pure 'dbt sources -> (source, table) reads' parser in domain or application that takes Mapping[str, bytes], and keep YAML parsing on bytes there (yaml is not a framework under g10; loader.py already parses YAML in domain). Exclude target/, dbt_packages/ and logs/ paths, or only read files under model-paths. read_tree returns the whole folder. |
| needs: source+table owner map reusable from run_command | present but in the wrong place. validate_command._synced_tables(pipeline) -> set[(source, table)] is at src/adops/interface/validate_command.py:102-108, and _check_shared_tables at :89-99 guarantees one owner per pair. validate_command imports run_command (validate_command.py:21: ACCEPTED_RECORDS_DIR, accepted_record_files), so run_command importing validate_command would be a circular import. | src/adops/interface/validate_command.py | Move _synced_tables, or an owner-map function built on it, down into the domain (e.g. a synced_tables(pipeline) helper in domain/pipeline.py or a new domain/pipeline_dependency.py). Both validate_command and run_command then import it. Do not import validate_command from run_command. |
| needs: domain home for Pipeline ordering | present. The domain has pure modules (pipeline.py, transform.py, branch_environment.py, deploy_rerun.py), and none of them orders Pipelines today. TransformStep has only type, name and project (domain/transform.py:13), with no declared inputs. The Pipeline model enforces no Step-type order: it validates only unique Step names and stale limits (domain/pipeline.py:231-262). Steps run in YAML order. | src/adops/domain/pipeline.py | Add a pure function, e.g. domain/pipeline_dependency.py, that takes {file stem -> Pipeline} plus {dbt project dir -> reads} and returns an ordered plan, with name order as the tie-break. Under g1 and g10 it needs 100% branch coverage with plain data and no dbt, dlt or typer imports. |
| conflict: file stem vs Pipeline name | run --all iterates over file stems (run_command.py:370 `names = [path.stem for path in pipeline_files(root)]`), and run_one/read_project_files open pipelines/<stem>.yaml (:1003-1005). The owner map and the Pipeline Lock use the YAML `name:`. validate refuses duplicate YAML names but does not require name == stem (validate_command.py:72-76). | src/adops/interface/run_command.py | The ordering function must keep the stem -> Pipeline mapping and return stems to run_one. A dependency computed on YAML names must be translated back to stems. |
| conflict: shared dbt project makes the soak case a cycle, so a Pipeline-level topological order alone cannot fix it | The soak's events_sync and shop_sync both use `project: dbt` (scripts/soak/project/pipelines/*.yaml), and DbtTransform builds the whole project with no --select (dbt_transform.py:164-178). events_sync's Transform needs raw_shop.customers/orders (shop_sync), and shop_sync's Transform needs raw_shop.events (events_sync). scripts/soak/setup.sh:179-190 confirms it: 'Both Transform Steps build every model of the shared dbt project, so neither passes until both Syncs have loaded once' (events_sync, then shop_sync, then events_sync again). The demo has only shop_sync. The plain starter (transform only) plus example_sync.yaml.example (sync+transform on the same dbt) form a cycle only in the sense that starter has no Sync; starter depends on app_db_sync, and nothing depends on starter. | scripts/soak/setup.sh | Order by strongly connected components. A singleton SCC runs whole, in topological order. A multi-Pipeline SCC needs syncs-first: every member's Sync Steps run before any member's Transform. Otherwise the first-run failure stays. Planning must confirm this (analysis assumption 3). |
| needs: way to run part of a Pipeline (Sync segment, then the rest) | missing. run_pipeline supports a start index only: resume_from -> _resume_index (run_pipeline.py:640-648, :852-854) or deploy.start_index. It raises ValueError when resume_from is combined with a deploy or Branch run (:640-641). It has no end or stop index. _build_plan runs pipeline.steps[first:] (:895). InOrderOrchestrator and DagsterOrchestrator execute the whole RunPlan as one Dagster run with one run_id (dagster_orchestrator.py:83-101). Each run_project call writes one Run Log (run_command.py:560-564) and one OTel trace, and takes the lock in _holding_lock (:929-950). check_state_folder runs inside the lock (:725). | src/adops/application/run_pipeline.py | Syncs-first for a cycle needs a new 'stop before index k' (or step window) through run_pipeline, run_in_environment, _run_branch_locked and run_project. Each segment is then a separate locked run: two Dagster runs, two Run Logs, two Load Record batches per Pipeline. The second segment needs a start index that coexists with a DeployRun (deploy.start_index) and with Branch first_changed. This is the biggest piece. Simpler correct alternative: split each cyclic member at its first TransformStep index. Phase 1 runs steps[:k] under the member's own lock (reporting the rest as not-yet-run). Phase 2 runs steps[k:] with the earlier ones reported PASSED_EARLIER. Store-layer behaviour stays the same. |
| conflict: step ordering inside a Pipeline is user-defined | No rule makes it Sync -> Transform -> Reverse Sync. Steps run in YAML order and every later Step is skipped after the first failure (InOrderOrchestrator, run_pipeline.py:572-582). Checks are not separate Steps: table Checks run inside the Sync Step (PlannedStep), and dbt tests run inside the Transform. Every shipped and soak Pipeline is Sync*, then Transform, then optional Reverse Sync. | src/adops/application/run_pipeline.py | Define the split point as 'the index of the first TransformStep'. A Sync after a Transform runs in phase 2, which is safe. Document that a Pipeline with no Transform runs whole in phase 1. A Reverse Sync always stays after its Pipeline's Transform. |
| needs: --changed Deploy Plan and fingerprint forgetting (h19) compatible with a split | present, with a constraint. The deploy plan is built inside the lock per Pipeline (run_command.py:729-745, _deploy_run :796-820, _start_index :823-826). FingerprintSavingStep forgets itself and every later Step just before it runs, using the names list of the WHOLE pipeline (run_pipeline.py:233-252, _saving_fingerprints :822-837). _saving_seen_records runs only when deploy is set and the result succeeded (:681-682). After all Pipelines pass, the settings marker is saved once (run_command.py:381-382). | src/adops/application/run_pipeline.py | With a split, phase 1 (Syncs) forgets the Transform fingerprints as well, because 'every later Step' is forgotten. That is correct under h19. Phase 2 must not recompute the Deploy Plan from fingerprints that phase 1 just changed: compute the plan once in phase 1 and carry the start index, or let phase 2 use max(deploy start, k). Mark the accepted records seen only after phase 2 passes. An UNCHANGED upstream (start_index None) counts as satisfied, as the analysis says. |
| needs: per-Pipeline Warehouse lock semantics kept | present. _holding_lock takes build_warehouse_lock(..., pipeline.name) per run_project call (run_command.py:929-950). On Postgres that is a shared Warehouse-wide key plus an exclusive Pipeline Lock. When lock_timeout == 0 (MCP) it also pre-checks the dbt Lock (_refuse_busy_dbt_lock :953-963). Existing tests pin the behaviour: test_run_all_takes_one_lock_per_pipeline_under_its_own_name (tests/unit/interface/test_run_command.py:1616) and test_run_all_runs_every_pipeline_in_name_order (:1428). | src/adops/interface/run_command.py | Running cycle segments as separate run_project calls keeps the 'lock per Pipeline run' rule. Another run may slip in between segments, which h8 already accepts. test_run_all_runs_every_pipeline_in_name_order must be rewritten for dependency order, with name order as the tie-break. |
| conflict: Branch run --all and the shared-Source raw var | read_layout points a Source's raw schema at the Branch schema once a rebuilt Sync Step of that Source ran earlier in the SAME Pipeline (branch_environment.py:88-107). The dbt var is per Source (adops_raw_schema_shop), not per table. In the soak shape, events_sync's Branch Sync loads only `events` into br_x__raw_shop. Its Transform then gets adops_raw_schema_shop=br_x__raw_shop and reads customers/orders from a schema that lacks them. Nothing considers other Pipelines' Branch Syncs. | src/adops/domain/branch_environment.py | 'Branch runs use the same order' does not by itself make a Branch run --all of two Pipelines that share one Source correct. The plan should either scope this out explicitly or add a test that shows the current behaviour. Do not claim Branch correctness for shared-Source cycles. |
| needs: Server and other pipeline_files callers unaffected | present. server._pipelines() builds {stem: Pipeline} from pipeline_files (src/adops/interface/server.py:179-183) for Dagster jobs and schedules only. Order has no meaning there: each Pipeline is its own job, and the per-run _runner is at :186. mcp_server.load_pipelines re-sorts by pipeline.name (mcp_server.py:803-815). The pipeline_files docstring says 'the order `adops run --all` and the Server both use' (run_command.py:429-431). The test test_pipeline_files_are_the_yaml_files_in_name_order is at test_run_command.py:1550. | src/adops/interface/run_command.py | Keep pipeline_files sorted and change only its docstring. The new ordering is applied in run() on top of it. No Server conflict. |
| needs: pending package detection and replay point | present. _load_table calls _finish_pending_load(pipeline) once per table, before the rewind and pipeline.run (src/adops/infrastructure/dlt_sync.py:289-316). _finish_pending_load does `if pipeline.has_pending_data: pipeline.normalize(); pipeline.load()` (:326-332). The comment says it is finished, not dropped, because 'the incremental cursor in the local state has already moved past its rows'. There is one dlt pipeline per Step: adops_<pipeline>_<step> in .adops/dlt/<env>, with restore_from_destination=True (:271-286). Each pipeline.run is per table, so a package holds one data table plus dlt's _dlt_pipeline_state. | src/adops/infrastructure/dlt_sync.py | Put the 'replay only if every table exists' check inside _finish_pending_load, in infrastructure. Leave out dlt system tables (_dlt_*) from the existence check, or a fresh Warehouse always drops. Make the decision rule a small pure predicate so it can be covered. |
| needs: dlt public API for package tables and drop | present in the locked dlt 1.32.0 (uv.lock:899-900; pyproject 'dlt[postgres,duckdb]>=1.32,<2'). Pipeline exposes list_extracted_load_packages() and list_normalized_load_packages() (pipeline.py:1150-1162) and get_load_package_info(load_id) -> LoadPackageInfo, which falls back to extracted packages (:1171-1182). LoadPackageInfo has schema_update (TSchemaTables) and jobs: Dict[state, List[LoadJobInfo]], and each LoadJobInfo.job_file_info has table_name (dlt/common/storages/load_package.py:252-307). Pipeline.abort_packages(load_id=None, dry_run=False) is public since 1.30 and replaces the deprecated drop_pending_packages (:1254-1340). It 'restores local pipeline state and schemas to the point at which the aborted package started'. For a normalized package being loaded it sets an abort flag and calls self.load(). Otherwise it deletes the packages and restores state directly (dlt/pipeline/abort.py:35-80). | .venv/lib/python3.12/site-packages/dlt/pipeline/pipeline.py | Use abort_packages(), not the deprecated drop_pending_packages or private file layout, so the Incremental cursor rewinds to before the package. Risk: the normalized-package path runs self.load() against the CURRENT destination and records the abort. That may touch or create _dlt_loads in the new Warehouse. A test must show that this works on a fresh Warehouse and that the next Sync re-reads the rows (count the rows). Use get_load_package_info(...).jobs table names. Avoid reading package folders directly. |
| needs: table-existence check in the current Warehouse | present in infrastructure only. dlt_sync._measure_warehouse already queries information_schema.tables WHERE table_schema=client.dataset_name AND table_name=normalized name, through warehouse_client(pipeline) (dlt_sync.py:474-487, warehouse_client :395+). The query works on Postgres and DuckDB. The Sync port (application/ports.py:91-110) has no existence method. | src/adops/infrastructure/dlt_sync.py | Reuse warehouse_client plus the information_schema query inside DltSync. No new application port is needed, because the decision is internal to the Sync adapter. Map connection failures to WarehouseUnreachable the same way. |
| needs: unstamped-adoption path | present. ensure_warehouse_identity: recorded None means an unstamped folder; it is not moved, only stamped and adopted (src/adops/infrastructure/dlt_state_folder.py:20-36, docstring line 26). The caller is run_command.check_state_folder (run_command.py:776-785), called inside the lock from run_in_environment (:725) and _run_branch (:856, Branch folder stamped with stage's Warehouse). It is also called from warehouse_schemas.WarehouseSchemas._pipeline (warehouse_schemas.py:100-102) for stage. .adops is shared across releases by symlink (release_folders.py:18, :71-72), so pending packages survive a release switch. | src/adops/infrastructure/dlt_state_folder.py | Fixing the pending-package replay covers both the release switch and the unstamped-plus-switch case without touching the move-aside (h26). Record the decisions.md amendment of h26 'an unstamped folder is adopted'. |
| conflict: unstamped adoption also keeps the old Warehouse's Incremental cursor | With an unstamped folder adopted under a new Warehouse, the local dlt state still holds the old Warehouse's cursor. restore_from_destination only restores when the destination has state, and a fresh Warehouse has none. Dropping the pending package (abort_packages restores state to before the package) still leaves the cursor at the old Warehouse's last loaded value, so the new Warehouse would get only newer rows. The existing switch test passes only because the folder is stamped and moved aside (test_dlt_sync.py:257-276 expects orders=5). | tests/unit/infrastructure/test_dlt_sync.py | The 'unstamped folder + switch' test must assert row counts, not only a passing Sync. If rows are missing, the plan needs a decision: e.g. treat unstamped plus a pending package whose tables are missing as a switch. Flag this as a design question in planning. |
| needs: existing pending-load tests | present. tests/unit/infrastructure/test_dlt_sync.py has leave_an_unfinished_load (extract+normalize, :233-242), replay on the next Sync (:245-260), the stamped Warehouse Switch with a package pending (ensure_warehouse_identity, then a new DuckDB file, which passes via move-aside, :257-276), and full refresh after a kill (:279-290). The shop fixture uses a sqlite Source and a DuckDB Warehouse, and Postgres-warehouse variants exist (:1165-1260, postgres_warehouse fixture). Missing: an unstamped folder plus a switch, a release switch with a package pending where the tables exist (replay), the same where the tables are missing (drop plus one printed line plus no Incremental rows lost), and an e2e or unit reproduction of the soak's DuckDB in-place switch through run_command. | tests/unit/infrastructure/test_dlt_sync.py | Extend this file with the three cases, reusing leave_an_unfinished_load. 'One line is printed' needs a channel from DltSync to the CLI. Today only check_state_folder echoes (run_command.py:780-785). The plan must route a note through SyncResult or StepReport notes, or a callback. |
| needs: Postgres test infrastructure for h24 questions | present. tests/unit/conftest.py:102-188 provides the fixtures postgres_warehouse (fresh database per test, dropped WITH FORCE) and postgres_target. They call pytest.fail rather than skip without ADOPS_TEST_POSTGRES_DSN (_test_postgres_dsn :136-140). Real dlt loads into Postgres already run in the unit tier (test_dlt_sync.py:1165-1260). Real dbt runs in-process in the unit tier (test_dbt_transform.py dbtRunner().invoke :178/:195; Postgres builds :1026-1047). test_warehouse_lock.py uses threads (:394) and subprocess holders (:167-182) with short timeouts (POLL). | tests/unit/conftest.py | All three concurrency tests fit the unit tier. Run concurrent dlt first-loads and the dbt-vs-Sync test in subprocesses, not threads: dlt's pipeline context and dbtRunner are process-global, and dbt_transform even clears os.environ (:220-228). Use barriers or events to force overlap so the tests do not flake. |
| needs: test-configurable dbt Lock wait | present. dbt_lock(warehouse, timeout, poll, sleep, monotonic, *, environment) (warehouse_lock.py:75-108). LockedTransform(transform, environment, timeout=DEFAULT_LOCK_TIMEOUT) (dbt_transform.py:181-198). build_transform(..., lock_timeout=) and run_project(lock_timeout=) pass it through (run_command.py:184-203, :486-497). Tests already use timeout=0 (test_dbt_transform.py:1097-1107) and pin the 30-minute default (:1118-1122, test_warehouse_lock.py:78). TransformBusyError is at run_pipeline.py:161-166/:456. | src/adops/infrastructure/warehouse_lock.py | A long-build test can hold dbt_lock in one process and call LockedTransform or run_project with lock_timeout of a few seconds. No production change is needed to shorten the wait. |
| guard g1: 100% branch coverage | New domain ordering, the dbt-sources parser, package-table checks and the run() split all land in src/adops and count toward fail_under=100 with branch=true. | pyproject.toml | Every phase needs unit tests for each branch: Jinja var, literal raw_, no schema key, identifier override, unowned source, self-dependency, SCC, ties, a skipped UNCHANGED upstream, and a package with or without tables. The Postgres-backed tests must run in CI with the DSN. |
| guard g10: no frameworks in domain/application | The ordering and source-mapping logic is planned for domain. dlt_sync and dbt_transform are infrastructure. | src/adops/domain | The domain ordering and mapper take Pipelines plus Mapping[str, bytes] or parsed data. They must not import dlt, dbt, typer or os. Reading the tree goes through the ProjectFiles port. |
| guard g12: Postgres tests fail, never skip | The concurrency tests use postgres_warehouse, which calls pytest.fail without the DSN. | tests/unit/conftest.py | Use the existing fixtures. Do not add skipif markers. Only the 'e2e' marker exists (g9), so do not add a new marker. |
| guard g7: connector suite touches dlt_sync.py | Changes to src/adops/infrastructure/dlt_sync.py trigger the MySQL, MariaDB and MSSQL connector CI jobs. | src/adops/infrastructure/dlt_sync.py | Keep the _finish_pending_load change source-agnostic, and expect those CI jobs to run on this change. |
| guard g6: e2e matrix | tests/e2e/test_demo_sync.py has test_a_warehouse_switch_moves_dlt_state_aside_and_loads_duckdb_in_full (:673-690) in the 'sync and Server on DuckDB' job. tests/e2e/test_server.py:878 runs `run --all --env stage`. | tests/e2e/test_demo_sync.py | Any e2e reproduction of the DuckDB in-place switch must fit the 20-minute job. Otherwise reproduce it in the unit tier, following the h26 precedent. |
| guard g13: GLOSSARY terms | GLOSSARY.md:25-27 'Run all' says 'in name order'. 'Warehouse lock' (:163-165) still describes one lock per Warehouse per Pipeline, with no mention of the h24 Pipeline Lock. Pending Load Package, Pipeline Dependency, dbt Lock and Pipeline Lock have no entries. promotion.md:393 already uses the bolded term **dbt Lock**. | GLOSSARY.md | Rewrite 'Run all', add 'Pending Load Package', 'Pipeline Dependency', 'dbt Lock' (and ideally 'Pipeline Lock'), and amend 'Warehouse Switch' (:203-204) and 'dlt State Folder' (:195-197) for the drop line. g3/g4 Identifier Guard applies to the edited docs. |
| guard missing: g13 names dbt Lock and Pipeline Lock as defined, but they are not | stage0-guards g13 cites 'Pipeline Lock, dbt Lock' as defined GLOSSARY terms. Neither has an entry today (grep finds no 'dbt Lock' or 'Pipeline Lock' heading in GLOSSARY.md). | GLOSSARY.md | The docs phase must add both entries to satisfy g13. |
| needs: doc text to change | present, and these spots must change. In docs/playbooks/promotion.md: :499 ends 'Not tried: ... a truly simultaneous first load of two new Pipelines, a pending dlt package across a release switch, a dbt build near the 30-minute dbt Lock wait'. Answer 1 at :512-516 says 'The truly simultaneous first load was not tried'. Answer 3 at :522-527 says 'After a release switch it was not tried with a package pending'. Answer 7 at :546-549 says the 'dbt builds here take seconds, so this says nothing about builds near 30 minutes'. Answer 8 at :550-555 covers Sync during Transform. The big-bug brief at :600-609 covers the Warehouse switch. :412 says run --all takes the lock once per Pipeline (still true). The --all help text at run_command.py:326 says 'Run every Pipeline in name order'. The setup.sh workaround is at scripts/soak/setup.sh:179-190 (load_both_once, called at :211). | docs/playbooks/promotion.md | Replace the 'not tried' clauses and answers 1, 3, 7 and 8 with the new test results. Update the --all help text and the README if it mentions order (README.md:112/:240 only show the command). Simplify load_both_once to one `adops run --all --env stage`. |
| needs: decisions and blockers records | present. decisions.md:56 (h8 name order), :60 (lock per Pipeline), :201 (h26 'unstamped folder is adopted'). Open blockers in blockers.md: :76 (h24 _dlt_* first-creation race), :83 (h24 Sync during Transform), :90 (h26 upgrade + Warehouse switch with an unstamped folder). :82 (dbt Lock 30-minute question) is already marked 'resolved (MAP 2026-12-03 review)', though promotion.md :546-549 says the soak proved nothing about near-30-minute builds. | docs/roadmaps/agentic-dataops/blockers.md | The records phase supersedes decisions.md:56, amends :201, and closes blockers :76, :83 and :90. Note in the close-out that :82 is re-answered by the new test. |
| needs: dbt and dlt versions | present. uv.lock pins dlt 1.32.0, dbt-core 1.12.7, dbt-postgres 1.11.0, dbt-duckdb 1.11.1 and dagster 1.13.30. pyproject allows dlt '>=1.32,<2'. | uv.lock | abort_packages and get_load_package_info exist in the locked dlt. Do not change the lock (g8). Because the pyproject range lets dlt float, the plan should use only these public methods. |

## Repo guards this plan works under

| Id | Enforces | When | Defined in | Phases |
|---|---|---|---|---|
| g1 | Unit tests must pass with 100% line+branch coverage of package adops (fail_under=100, branch=true, only 'if TYPE_CHECKING:' excluded); runs with a postgres:17 service via ADOPS_TEST_POSTGRES_DSN. | on pull request / push to main | .github/workflows/ci.yml (unit job) + pyproject.toml [tool.coverage] | 1, 2, 3, 4, 5, 6 |
| g2 | ruff check must pass (rules E,F,W,I,B,UP; line-length 100; py312). | on pull request / push to main | .github/workflows/ci.yml (unit job, Lint step) + pyproject.toml [tool.ruff] | 1, 2, 3 |
| g3 | Staged docs/** (md+json), *.md and site/ text files must not contain hostnames, IPs, account ids or local .env values. | pre-commit | .githooks/pre-commit (core.hooksPath=.githooks) -> scripts/identifier_guard.py | 3, 4, 5, 6 |
| g4 | Same Identifier Guard over the whole tree in CI. | on pull request / push to main | .github/workflows/ci.yml (unit job, Identifier Guard step) | 3, 4, 5, 6 |
| g5 | Every listed demo/plain/server/github template file must be inside the built wheel; a new template file must be added to the list. | on pull request / push to main | .github/workflows/ci.yml (unit job, 'Project templates ship in the wheel') | all (repo-wide) |
| g6 | Docker e2e must pass in two matrix jobs ('sync and Server on DuckDB': test_demo_sync or (test_server and duckdb); 'Server on Postgres': test_server and postgres), each with timeout-minutes 20. | on pull request / push to main | .github/workflows/ci.yml (e2e matrix) | 3, 5 |
| g7 | Connector Test Suite passes on MySQL 8.4, MariaDB 11.4 and SQL Server 2022 (15-minute timeout each). | on pull request / push to main | .github/workflows/ci.yml (connector-mysql, connector-mssql) | 4, 6 |
| g8 | uv sync --locked must succeed, so pyproject.toml and uv.lock must agree. | on pull request / push to main | .github/workflows/ci.yml (Install from lockfile) | 4 |
| g9 | --strict-markers: only the declared 'e2e' marker may be used. | on test run | pyproject.toml [tool.pytest.ini_options] | 6 |
| g10 | Domain and application layers import no framework (dlt, dagster, typer, os.environ) and never read the clock; engines sit behind ports. No import-linter enforces it. | on review | docs/roadmaps/agentic-dataops/decisions.md (horizon 1) | 1, 2, 4 |
| g11 | No 'pragma: no cover' except TYPE_CHECKING. | on review | docs/roadmaps/agentic-dataops/decisions.md (horizon 1) | 1, 2, 3, 4, 5, 6 |
| g12 | Postgres-backed unit tests fail, never skip, without ADOPS_TEST_POSTGRES_DSN (local: postgresql://postgres:adops@localhost:55432/postgres). | on test run | docs/roadmaps/agentic-dataops/decisions.md (horizon 5) | 4, 5, 6 |
| g13 | New bolded domain terms (e.g. Warehouse Switch, dlt State Folder, Pipeline Lock, dbt Lock) are defined in GLOSSARY.md and its _Avoid_ words are not used. | on review | GLOSSARY.md (repo root) | 3, 4, 5, 6 |

## Out of Scope

- Dependency ordering for Server Schedules or Dagster jobs: the user chose that a scheduled Transform that fires early fails once and passes next time (answer 4).
- A new YAML key for declaring Pipeline dependencies: the user chose automatic derivation from dbt sources (answer 1).
- Partial dbt builds (`--select` per Pipeline) to break shared-project coupling: that changes the dbt Transform model and the horizon-24 dbt Lock semantics, which is a separate design.
- Changing the 30-minute dbt Lock or Warehouse lock wait, or adding TransformBusyError retries: the task is only to answer the question with a test and fix what fails.
- A new AWS soak or Trial Machine: proof is local Postgres tests and unit/e2e tests, following the horizon-26 precedent.
- DuckDB concurrency answers: the open horizon-24 questions concern parallel Postgres runs, and DuckDB serializes every run with one flock.
- Other soak leftovers: Dagster metadata/run-log growth, 48 h growth, and DuckDB Server backup under load are separate deferred items.
- The flaky Postgres e2e backfill-kill blocker and the Warehouse-switch timestamp assertion blocker: unrelated test flakes with their own blockers.
- Automatically deleting moved-aside `<env>.moved-<ts>` folders, or changing the h26 Warehouse Switch move-aside: decided in horizon 26 and still binding except for the unstamped-adoption clause.
- Changing `adops upgrade` to touch .adops state: upgrade owns templates only (horizon 28). The fix sits at pending-package replay instead.
- Releasing a new PyPI version: a release is not asked for in the task and follows its own release-commit routine.
- Dependency ordering for Server Schedules and Dagster jobs: fails gate 1 (asked for), because user answer 6 limits ordering to `adops run --all`
- Correct Branch `run --all` for two Pipelines that share one Source (per-table Branch raw vars): fails gate 1; it is documented as out of scope in the GLOSSARY Pipeline Dependency entry, not fixed
- Per-Pipeline dbt `--select` builds to break shared-project cycles: fails gates 1 and 3; it changes the Transform model and dbt Lock semantics and is not asked for
- A new YAML key to declare Pipeline Dependencies: fails gate 1; user answer 1 chose automatic derivation from dbt sources
- A new application port for 'does this table exist': fails gate 4 (ceremony); the check is internal to the Sync adapter and WarehouseSchemas
- A warning for dbt sources whose schema matches no adops naming pattern: fails gate 3 (speculative); unmatched sources are ignored by design
- An e2e reproduction of the DuckDB in-place Warehouse switch: fails gate 2; the unit-tier reproduction proves it without growing the 20-minute e2e job
- A new AWS soak or Trial Machine run: fails gate 1; user answer 7 sets proof as unit and existing e2e tests (h26 precedent)
- Changing the 30-minute dbt Lock wait or adding TransformBusyError retries: fails gate 1; the task is to answer the question with a test and fix only what fails
- A PyPI release: fails gate 1; it was not asked for in this horizon
- A separate records phase for decisions.md, blockers.md, GLOSSARY.md, promotion.md and setup.sh: bookkeeping is never a phase, so each record is folded into the phase that changes that behaviour

## Success Criteria

- (1) `adops run --all` (hand runs, and deploys with `--changed`) runs every Pipeline after the Pipelines that sync the raw tables its Transform's dbt project reads. The order comes from the dbt project's sources plus the source+table owner map that `adops validate` already builds. There is no new YAML key. A failure still stops the run, and the Warehouse lock is still taken per Pipeline. Pipelines with no dependency between them keep name order, so the order is the same every time. A unit test shows the soak case: two Pipelines, with events_sync's Transform reading shop_sync's tables, on an empty Warehouse. That `run --all` passes the first time with no manual load order, and scripts/soak/setup.sh no longer needs its shop_sync-first workaround. (2) A Pending Load Package in the dlt State Folder is replayed only when the current Warehouse has every table in that package. Otherwise it is dropped, one line is printed, and the next Sync re-reads those rows from the Source with no Incremental rows lost. Unit tests cover three cases, each ending in a passing first Sync: an unstamped dlt State Folder under a new Warehouse with none of its tables (moved aside and fully reloaded), a release switch with a package pending where the tables exist (replayed), and the same where the tables are missing (dropped). The DuckDB in-place switch from the soak is reproduced and passes. (3) Each of the three horizon-24 questions has its own local test on Postgres: two brand-new Pipelines' first loads into one fresh raw schema at the same time; one Pipeline's Sync loading raw tables while another Pipeline's dbt Transform reads them; a long dbt build holding the dbt Lock while another Transform waits, with the wait shortened by test settings. Anything that fails is fixed and its test passes. The answers are written into docs/playbooks/promotion.md, replacing the 'not tried' lines. (4) Records are updated: decisions.md supersedes horizon-8 'name order' and amends horizon-26 'an unstamped folder is adopted'; the horizon-26 and horizon-24 blockers are closed; the GLOSSARY 'Run all' entry no longer says name order, and new terms (Pending Load Package, Pipeline Dependency, dbt Lock) are defined. (5) Every repo gate is green: unit tests at 100% line and branch coverage with ADOPS_TEST_POSTGRES_DSN set, ruff, the Identifier Guard, and both CI e2e matrix jobs.
- Add Pipeline Dependency order for Run all: src/adops/domain/pipeline_dependency.py, whose run_all_order returns the soak's events_sync+shop_sync as one loads_first group and dependency-before-dependent order elsewhere, proven by tests/unit/domain/test_pipeline_dependency.py at 100% branch coverage
- Add a Step window to Pipeline runs: run_pipeline accepting segment=WHOLE|LOADS|BUILDS split at the first Transform Step, proven by new tests in tests/unit/application/test_run_pipeline.py covering both segments with Deploy Plan and Branch combinations at 100% branch coverage
- Change Run all to Pipeline Dependency order: `adops run --all` running Pipelines in Pipeline Dependency order with loads-first cycle groups, proven by the soak-shaped first-run test in tests/unit/interface/test_run_command.py passing on an empty Warehouse
- Drop Pending Load Packages whose tables are missing: DltSync replaying a Pending Load Package only when the current Warehouse holds its tables and otherwise aborting it with one printed note, proven by the row-counting tests (a)-(e) in tests/unit/infrastructure/test_dlt_sync.py
- Move aside unstamped dlt folders missing their tables: An unstamped dlt State Folder whose Pipeline has none of its raw tables in the current Warehouse moved aside and fully reloaded (adopted when any table exists), proven by the DuckDB in-place-switch reproduction test in tests/unit/interface/test_run_command.py asserting full row counts
- Test three parallel run questions on Postgres: tests/unit/infrastructure/test_parallel_runs_postgres.py with three passing subprocess-based Postgres tests, one per horizon-24 question

## Alignment Preview

Accepted on the first preview (no redirect). Three concerns were raised and applied by user choice: move an unstamped folder aside only when none of its Pipeline's tables exist; name the pause point and pre-load the table in the mid-load test; replace separate start/stop indexes with one Segment setting (whole, loads, builds). The user kept 6 phases over the 5-phase soft target.

## Quality Gate

Full path, one iteration. Critic: pass, 0 blockers, 0 majors, 11 minors (all dimensions scored 8–9). Verification call: not needed. Healer: not needed. Four minor consistency slips were fixed directly: a stray change bullet in Phase 3, the probe name in Phase 5's guard notes, missing memory-file paths in filesAffected, and success-criterion wording for the unstamped folder. A shared-folder test was added to Phase 5. Accepted debt: none beyond the 6-phase size.

## Cost

Agent calls: 7 (memory brief, analysis, discovery, decomposition, preview concerns, rubrics, critic). That is within the 9–11 budget. No patch calls, no healer call.

## Full analysis

**Domain shape:** business — The objective is about the product's own domain rules: which Pipeline's Transform needs which Sync's tables, when a pending load may be replayed into a Warehouse, and how Pipeline runs share Warehouse locks. A data engineer would recognize these, and they are already named in the repo's GLOSSARY.

| Term | Meaning |
|---|---|
| Run all | `adops run --all`: running every Pipeline of the Project in dependency order (no longer name order), stopping at the first failure; used by hand runs, Branch runs and stage/prod deploys. |
| Pipeline Dependency | The link that makes Pipeline X wait for Pipeline Y: a dbt project used by X's Transform reads a source+table that Y's Sync loads (new term to add to GLOSSARY). |
| Sync | A Step that copies data from a Source into raw tables of the Warehouse via dlt. |
| Transform | A Step that runs dbt over the raw tables to build models; today it builds the whole dbt project. |
| Pending Load Package | A dlt load package left unfinished in the dlt State Folder by an interrupted Sync; it is replayed only if the current Warehouse still has its tables, otherwise dropped and re-read from the Source (new term to add to GLOSSARY). |
| dlt State Folder | The local folder `.adops/dlt/<env>`, shared across release folders, where dlt keeps an Environment's state, cursors and Pending Load Packages. |
| Warehouse Switch | A change to an Environment's `warehouse:` block that changes its Warehouse Identity, after which old dlt state must not be loaded into the new Warehouse. |
| dbt Lock | The single Warehouse-wide Postgres lock every dbt Transform holds while dbt runs; failing to get it within 30 minutes raises TransformBusyError, which is not retried (to be added to GLOSSARY). |

**Assumptions**

- confirmed: run --all order is worked out from dbt sources mapped to the owning Sync; no YAML key; name order breaks ties (supersedes h8 name order)
- confirmed: Pipelines in a dependency cycle (e.g. sharing one dbt project) run loads first, then builds; two run records and lock holds per member are accepted
- confirmed: a Pending Load Package is replayed only when the current Warehouse has its non-_dlt_ tables; otherwise aborted via dlt abort_packages() with one printed line
- confirmed: an unstamped dlt State Folder is treated as a Warehouse Switch only when NONE of its Pipeline's raw tables exist in the current Warehouse (amends h26)
- confirmed: each h24 concurrency question gets a local Postgres unit-tier test; fix only what fails; answers go in docs/playbooks/promotion.md
- confirmed: only adops run --all is ordered; Server schedules unchanged
- confirmed: horizon keeps 6 phases, over the 5-phase soft target, by user choice
- confirmed: records (decisions, blockers, GLOSSARY, playbook, soak setup) are updated inside the phase that changes the behaviour; proof is unit + existing e2e, no AWS; no PyPI release
- A Pipeline Dependency is derived like this: Pipeline X depends on Pipeline Y (Y is not X) when the dbt project used by one of X's Transform Steps reads a source+table that one of Y's Sync Steps loads. It is read from the dbt project's sources (sources.yml / source() refs) and matched to the owner map in validate_command._synced_tables. dbt sources that no Pipeline syncs are ignored.
- The dependency logic is pure domain code: it takes data in and returns an order, imports no dbt, dlt or typer, and reaches 100% branch coverage with fakes. Reading the dbt project's sources happens in infrastructure or interface code.
- Pipelines that share one dbt project depend on each other (DbtTransform builds the whole project with no --select). This is the common case: plain starter plus example_sync, and the soak's events_sync plus shop_sync. When dependencies form a cycle like this, adops runs every Sync Step of the cycle's Pipelines before any of their Transform Steps. Each Step still runs under its own Pipeline's Warehouse lock, so the first run on an empty Warehouse passes. adops does not refuse the Project or fall back to name order. This assumption must be confirmed in planning, because it goes beyond a pure Pipeline-level order.
- With `--changed`, a skipped UNCHANGED upstream Pipeline counts as satisfied, because its tables are already loaded. Order applies only among the Steps that run. The horizon-19 rule still holds: a Step and every later Step forget their fingerprints, using the new order.
- Branch runs use the same order as stage and prod `run --all`. Server schedules and server._pipelines() keep name order (user answer 4). Only the pipeline_files docstring or callers that claim 'the Server uses the same order' change.
- Dropping a package must not move the Incremental cursor past rows that were never loaded. The cursor is restored from the Warehouse's committed dlt state, or the package's state change is discarded with it, so the next Sync re-reads the rows.
- The concurrency tests are local tests on Postgres using ADOPS_TEST_POSTGRES_DSN (unit tier, or a marked local test that fails rather than skips without the DSN). There is no new AWS soak, following the horizon-26 precedent for proof.
- The near-30-minute dbt build question is answered with a shortened, test-configurable dbt Lock wait, not a real 30-minute build. The production 30-minute wait and the 'no retry' rule for TransformBusyError stay as they are, unless the test shows a defect.

**Risks**

- Shared dbt projects make Pipeline-level dependencies cyclic. If cycles are handled by name order instead of syncs first, the soak's first-run failure stays and the main bug is not fixed.
- Running Sync Steps across Pipelines before Transforms may conflict with the horizon-18 Deploy Plan and fingerprint-forgetting code, which assumes one Pipeline's Steps run in sequence. It may also conflict with the per-Pipeline Warehouse lock being released between Pipelines.
- Parsing dbt sources from YAML only (without running dbt) can miss sources defined with Jinja or vars, such as the raw schema vars in _build_args. That would leave a dependency out without any warning.
- Dropping a Pending Load Package after dlt has already moved the local Incremental cursor forward could silently lose rows. This needs a test that counts rows after the drop.
- dlt internals (load package layout, _dlt_version, pending-package APIs) may change between dlt versions. A table-existence check that relies on private dlt structures could break on upgrade.
- The three concurrency tests may be flaky (timing-dependent races). A flaky test would add to the existing e2e flake blockers instead of settling the questions.
- A concurrency test may expose a real defect, for example dlt's first creation of _dlt_* tables racing, or dbt reading a half-swapped table as empty, which the soak hinted at. Fixing that could take more than the horizon has room for.
- 100% branch coverage on new infrastructure code (dbt source reading, package table checks) needs fakes and Postgres-backed tests. Missing either fails CI gate g1.
