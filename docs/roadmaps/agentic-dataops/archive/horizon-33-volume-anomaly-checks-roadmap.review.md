# Review: horizon 33 — Volume-anomaly Checks over load history

Reviewed 2026-12-04 · roadmap `horizon-33-volume-anomaly-checks-roadmap.json` (revision as on disk) ·
6 phases · `domainShape: business` · no ledger (nothing executed yet) · project memory read.

## Verdict

**grounded-and-sound** — the plan is safe to execute as written. Every file, function and table it
builds on exists in the shape it describes. The findings below are small things worth fixing first,
and none of them blocks execution.

## Short answer

The plan is realistic. The reality check opened every load-bearing spot in the code and found **no
fictional assumptions**, one small drift (a wrong test-file name in a guard note), and two things
that can only be confirmed by running: the CI time budget, and Postgres locking when the read path
runs DDL. The rubric critic passed all 11 dimensions with no blocker and no major issue.

Two fixes would help before EXECUTE: choose one way to handle the first read after an upgrade
(phase 3), and take the stale "assumed 3 / floor of 1 row" lines out of `analysis.assumptions`.

## Reality check

This is a check of what the roadmap assumes about the repo against what is actually on disk.

| Assumption | What the roadmap expects | What the repo has | Verdict | Phases |
|---|---|---|---|---|
| `LoadRecord` takes a trailing defaulted `backfill` field | Plain dataclass with 7 positional call sites | `@dataclass(frozen=True)`, 10 fields, built in exactly 7 files; `dataclasses.replace` in `load_records` still works | grounded | 2, 3 |
| Step order and `result.rows_loaded[table]` | The Check can run after the sync and load Checks, before `_raise_if_failed` | Order confirmed (`run_pipeline.py:328-359`); `SyncResult.rows_loaded` is `Mapping[str,int]` and is filled for every table | grounded | 2 |
| `VolumeAnomalyError` can replace a plain `CheckFailedError` | The Step becomes CHECK_FAILED and is never retried | `_raise_if_failed` (581-585) always raises plain `CheckFailedError`, so the phase has to add a branch. `RETRYABLE_ERRORS` matches by exact type, so the subclass is never retried | grounded | 2 |
| Stage/prod-only gating through `saves_stage_fingerprint` | Only stage/prod runs get the reader | It already gates fingerprints and load history (`run_pipeline.py:707,710`); Branch `br_*` runs are excluded | grounded | 2 |
| `checks.py` layout and the risk of a `KeyError` | `VOLUME_ANOMALY` must be kept out of `evaluate_load_checks` | Confirmed (`checks.py:21-58, 153-157, 280-286`) | grounded | 1 |
| Idempotent `ADD COLUMN IF NOT EXISTS` | Supported on Postgres and on the pinned DuckDB | DuckDB 1.5.6 tested in memory: running it twice keeps the rows, and `IS NOT TRUE` matches NULL. `create_adops_tables` has no place for extra columns, so it needs a new parameter or a sibling helper | grounded | 3 |
| The store has 10 columns, and `_table_exists` can be reused | `is_backfill` becomes column 11, and missing table → `[]` | 10 columns confirmed. `_table_exists` is module-private (copies exist in 3 stores), so "reuse" means copy it or move it to a shared place | grounded | 3 |
| `run_in_environment` / `CursorRewind.table` / the Server path | The real history store and the rewound table name can be passed in | Confirmed. Small drift: `build_load_history_store` is annotated `-> LoadHistory`, the write-only port, so the annotation must widen (no type checker runs in CI) | grounded | 4 |
| The `test_server.py:632` fake has explicit keyword parameters | New keywords break it until it accepts them | Confirmed. Also, `InMemoryLoadHistory` (`test_run_command.py:261`) and `LoadHistory` (`test_backfill_command.py:330`) lack `recent_loaded_rows`. Both files are already in `filesAffected` | grounded | 4 |
| The e2e template, the `shop_sync` pipeline, and 20 customers rows | Seed 5 rows and insert 1,200+ customers | Confirmed. `wait_for_scheduled_success` fails on any FAILURE, so the case needs its own wait. Inserted customers need an `email` (`not_null` Check). The `demo` fixture reseeds the data before every test, so nothing leaks between tests | grounded | 6 |
| CI e2e `timeout-minutes: 20` (`ci.yml:82`) | The new case keeps the Postgres job under 20 minutes | The timeout is there; the last run took 16m03s. The real time is only known after a CI run | unverifiable | 6 |
| Doc targets exist and ADR-0021 is free | Additive doc edits | Confirmed; the highest ADR is 0020. README has no exact list of Check names, only a loose bullet at line 31 | grounded | 5 |
| Guard g7: the connector tests' exact Check lists | Dev runs emit no `volume_anomaly`, so they stay valid | Confirmed. They are dev-only lists, and `test_dagster_orchestrator.py` also runs dev | grounded | 2 |
| Guard g11 file | `test_domain_purity.py` guards the application layer | It scans **only** `adops.domain`. The application layer is guarded by `tests/unit/application/test_application_purity.py` | **drifted** | 2 |
| Repo guards g1–g12 | They exist as described | All confirmed; no phase plans a bypass | grounded | all |
| DDL on the read path under parallel Run Slots | `recent_loaded_rows` may run the migration before reading | `ALTER TABLE … ADD COLUMN IF NOT EXISTS` takes an ACCESS EXCLUSIVE lock on Postgres even when the column already exists. It may wait behind parallel slots. The read can't be proved safe without a concurrent test | unverifiable | 3 |

## Best-practice findings

The structural checks found no dependency, cycle or layer-direction problem. Layers go domain →
application → infrastructure → interface, and every dependency arrow points inward. Every phase name
is plain. No phase is only bookkeeping.

| Check / dimension | Severity | Field | What's wrong | Smallest fix |
|---|---|---|---|---|
| Oversize phase (structural) | major (not blocking) | `phases[4].expectedResult` | Names 5 doc files: ADR-0021, ADR-0013, GLOSSARY, README, promotion.md. All of them describe one rule, so this is one cohesive doc change, not bundled features | None needed. If you want the check to pass, merge the README and promotion edits into a single "user docs" item |
| Stale assumptions (envelope consistency) | minor | `analysis.assumptions`, `analysis.successDefinition` | Early lines still say "minimum (assumed 3)", "floor of 1 row", and "the LoadHistory port, extended with a read method". Later confirmed lines and every phase use 5, 1,000 rows and a new `LoadBaselineReader` port. `successDefinition` (1) also leaves out the 1,000-row floor | Mark the early lines as superseded, so that phases and `successCriteria[0]` are the single source |
| Choose one first-read approach (grounded-in-discovery, 8/10) | minor | `phases[2].changes[5]` | "runs the same ensure-columns migration before reading (or treats a missing is_backfill column as …)" leaves the choice open. The DDL option touches the Postgres lock and DuckDB single-writer risks | Choose "missing column → no backfill rows, no DDL on the read path". Also drop the duplicate LoadRecord.backfill plumbing bullet |
| Phase count | note | `phases` | 6 phases is at the ceiling of the 3–5 target, though under the hard limit of 7. The split is justified: one phase per layer, plus docs and e2e | None |
| Bounded context in ubiquitous language | minor | `phases[5].boundedContext` | "Server end-to-end proof" is neither a ubiquitous-language term nor a context; it describes a test | Relabel it "Built-in Checks" (or add the term) |
| ddd-boundaries (7/10) | minor | `phases[1].boundedContext` | The run-pipeline phase owns the `LoadBaselineReader` port and `LoadRecord.backfill`, while phase 3 labels the same concept "Load History" | One line in `phases[2].rationale`: the adapter implements a port owned by Built-in Checks |
| Plain path in filesAffected (respects-repo-guards) | minor | `phases[3].filesAffected[3]` | A long parenthetical is attached to the path `tests/unit/interface/test_server.py` | Keep the plain path and move the explanation to `changes` |
| Duplicate change line | cosmetic | `phases[3].changes[0]` / `[2]` | The step that passes `backfill_table` appears twice | Delete one |
| Deferred reasons | minor | `deferred[2]`, `[6]`, `[8]` | Three entries have no stated reason | Add "YAGNI" or "user scope" to each |
| Guard g11 test name (reality: drifted) | minor | `repoGuards` g11, `phases[1]` guardNotes | Names `test_domain_purity.py` for the application layer | Also name `tests/unit/application/test_application_purity.py` |

There are no failing critic dimensions. `domain-shape-fit` scored 9: the phase-1 rule is a genuine
business rule, so `business` is correct.

## What's fine

- The plan is unusually well grounded. Every discovery conflict shows up as a concrete change: the
  `KeyError` in `_LOAD_RULES`, the positional `LoadRecord`, the strict fake `run_pipeline`, the read
  before the migration on the first run after an upgrade, and the e2e time budget.
- The layering is clean: a pure domain rule, then an application port with a fake, then an
  infrastructure adapter, then interface wiring. Every user decision recorded in `decisions.md`
  appears in the phase contracts.

## Recommended next step

`/dima-plan-roadmap-ddd-v5-11 execute docs/roadmaps/agentic-dataops/horizons/horizon-33-volume-anomaly-checks-roadmap.json`

Optionally, fix the "first-read approach" and "stale assumptions" items first: either by hand, or
with `replan … amend`. The other items can be handled during EXECUTE. In phase 3, take the no-DDL
read path. In phase 2, run `test_application_purity.py` along with the domain purity test.
