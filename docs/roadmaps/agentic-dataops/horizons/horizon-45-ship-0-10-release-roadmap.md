# Horizon 45 — Fix the flaky rollback test and ship adops 0.10.0

## 🎯 What are we trying to achieve?

Publish everything built since 0.9.0 (h40–h44: per-column PII protection, Redaction Rules, the sampled PII warning, and heavy reads parts 1–2) to PyPI as adops **0.10.0**, with the README and the website describing heavy reads accurately. First, stop the one known flaky unit test from failing by chance. Done means the rollback test allows 60 s, 0.10.0 installs from PyPI with its new `regex` dependency, and the live site shows 0.10.0 and the heavy-read wording.

## 🧠 Why does this change need to happen?

Five rounds of work sit on main, but nobody can install them: PyPI still serves 0.9.0. One unit test (`test_a_busy_warehouse_is_refused_at_once`) times `adops server-rollback` refusing a busy Warehouse against a 5-second limit, and a slow CI runner took 6.6 s just starting up. The refusal itself never waits (it asks for the lock with a zero wait), so the limit is the problem, not the code. The site already describes the PII features but says nothing about heavy reads, and that wording must not claim more than ADR-0018 gives.

## At a glance

- **Phases:** 3
- **Complexity:** Low — one test literal, one version string, three wording files, then a CI-gated tag
- **Main risk:** another flaky job fails CI on the release commit. The plan allows one rerun on the same commit for an e2e timeout, then diagnosis, and never loosens another test
- **Target:** all 7 ci.yml jobs plus pages.yml green on the tagged commit; a clean Python 3.13 install of 0.10.0 reports 0.10.0 with regex ≥ 2024.11
- **Testing focus:** a one-line diff that keeps every refusal check; the version reaching every reader; wording that stays within ADR-0018 and the GLOSSARY; tag only on a fully green commit

## Order of work

```
Phase 1 — Loosen the rollback test time limit
        ↓  (the release commit needs a CI run that cannot flake on this test)
Phase 2 — Bump version to 0.10.0 and describe heavy reads
        ↓  (the tag must match the bumped version and sit on a green commit)
Phase 3 — Test and publish adops 0.10.0 to PyPI
```

```mermaid
graph TD
  P0["Loosen the rollback test time limit (loosen-rollback-busy-warehouse-time-limit)"]
  P1["Bump version to 0.10.0 and describe heavy reads (bump-version-and-heavy-read-wording)"]
  P2["Test and publish adops 0.10.0 to PyPI (push-tag-and-publish-0-10-0)"]
  P0 --> P1
  P1 --> P2
```

### Phase 1 — Loosen the rollback test time limit

Technical ID: `loosen-rollback-busy-warehouse-time-limit` · unit test suite (interface tests for adops server-rollback) · cross-cutting · small

**Goal** — The unit test tests/unit/interface/test_rollback_command.py::test_a_busy_warehouse_is_refused_at_once allows up to 60 s instead of 5 s for `adops server-rollback` to refuse a busy prod Warehouse. Everything else in the test stays the same: the held warehouse_lock(timeout=0), the unchanged state, the non-zero exit and the 'Another run is using the prod Warehouse' / 'Nothing was changed.' messages. The other Wall-clock Asserts are listed in blockers.md as later candidates. The change lands as one local commit on main together with the roadmap docs that are still uncommitted.

**Why** — This test fails now and then on slow CI runners because it measures real elapsed time with a 5 s limit. The refusal path already gives up at once: rollback_command.py:92 calls for_repair(wait=0). A 60 s limit is still far below the 30-minute DEFAULT_LOCK_TIMEOUT (warehouse_lock.py:21), so a slide back to a blocking wait would still fail the test. The flake has to be fixed first so the Release Commit can get a fully green CI run.

**Changes**

- In tests/unit/interface/test_rollback_command.py line 204, change `assert time.monotonic() - started < 5` to `assert time.monotonic() - started < 60`. Change nothing else in test_a_busy_warehouse_is_refused_at_once (lines 196-208). Add no skip, xfail or flaky marker. Do not edit rollback_command.py or warehouse_lock.py.
- Leave every other Wall-clock Assert as it is: test_pii_redact.py:102 and :159 (< 1 s), test_otel_export.py:379 (< 3), :428 (< 2) and :438, test_connection_probe.py:78 (< 5), and test_run_command.py:2940-2945. Append one dated 2026-12-11 open question line at the end of docs/roadmaps/agentic-dataops/blockers.md naming these asserts as candidates to loosen or rework later if they flake on CI.
- Run the gates: `uv run ruff check`; `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit --cov --cov-report=term-missing` (100% line and branch coverage); `uv run python scripts/identifier_guard.py`. Also run the single test 5 times in a row (`uv run pytest tests/unit/interface/test_rollback_command.py -k busy_warehouse` x5) and record each result.
- Commit straight to main with explicit paths only: the test file, blockers.md, MAP.md, discoveries.md, archive/discoveries-through-horizon-40.md, and the planning files decisions.md, state.md and the two horizon-45 roadmap files (.json, .md); the ledger (.status.json) may join them. Never stage docs/roadmaps/.tmp and never use `git add -A`. Do not push yet.

**Files / areas**

- `tests/unit/interface/test_rollback_command.py`
- `docs/roadmaps/agentic-dataops/blockers.md`
- `docs/roadmaps/agentic-dataops/MAP.md`
- `docs/roadmaps/agentic-dataops/discoveries.md`
- `docs/roadmaps/agentic-dataops/archive/discoveries-through-horizon-40.md`
- `docs/roadmaps/agentic-dataops/decisions.md`
- `docs/roadmaps/agentic-dataops/state.md`
- `docs/roadmaps/agentic-dataops/horizons/horizon-45-ship-0-10-release-roadmap.json`
- `docs/roadmaps/agentic-dataops/horizons/horizon-45-ship-0-10-release-roadmap.md`

**How to verify**

- **Only the time limit changes; the refusal checks stay** — `git diff HEAD~1 -- tests/unit/interface/test_rollback_command.py` shows exactly one removed line `assert time.monotonic() - started < 5` and one added line `assert time.monotonic() - started < 60`, and no other changed lines.
- **The new limit still catches a slide back to a blocking wait** — The new assert in test_a_busy_warehouse_is_refused_at_once uses the literal 60, not a constant pulled from production code.
- **The single test passes 5 times in a row on the committed code** — Five runs of `uv run pytest tests/unit/interface/test_rollback_command.py -k busy_warehouse` each end with a summary line reading '1 passed' (not '1 deselected' or '0 selected').
- **The commit holds exactly the intended files, never .tmp** — `git show --stat --format= HEAD` lists tests/unit/interface/test_rollback_command.py, docs/roadmaps/agentic-dataops/blockers.md, MAP.md, discoveries.md, archive/discoveries-through-horizon-40.md, decisions.md, state.md and the horizon-45 roadmap .json/.md (plus optionally its .status.json ledger), and nothing else.

**Done when** — A local commit on main in which test_a_busy_warehouse_is_refused_at_once asserts `< 60` (a one-line diff in that test file), the other Wall-clock Asserts are recorded in blockers.md, and MAP.md, discoveries.md and the archive file are included while docs/roadmaps/.tmp is not. The unit gate is green at 100% coverage. Every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g1: the unit gate runs with ADOPS_TEST_POSTGRES_DSN set and stays at 100% branch coverage; a test literal change adds no uncovered lines.
- g2: `uv run ruff check` passes before the commit.
- g3: the pre-commit Identifier Guard scans blockers.md, MAP.md, discoveries.md and the archive file; the new blockers line holds no IPs, hostnames, account ids or .env values; no --no-verify.
- g4: `uv run python scripts/identifier_guard.py` runs over all tracked in-scope files before the commit.

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| one-literal-diff-refusal-asserts-kept | In tests/unit/interface/test_rollback_command.py, test_a_busy_warehouse_is_refused_at_once changes from `< 5` to `< 60` and nothing else. The held warehouse_lock(timeout=0), the unchanged-state check, the non-zero exit and both message checks stay as they are. 10 = `git diff` of the test file is exactly one changed line. 8 = a one-line diff plus a harmless blank-line or import-order change. minScore 9. | `git diff HEAD~1 -- tests/unit/interface/test_rollback_command.py` shows exactly one removed line `assert time.monotonic() - started < 5` and one added line `assert time.monotonic() - started < 60`, and no other changed lines.<br>The test still opens `warehouse_lock(warehouse(released), released / "current", "prod", timeout=0)`, and still asserts `state(released) == before`, `result.exit_code != 0`, 'Another run is using the prod Warehouse' in stderr, and that stderr ends with 'Nothing was changed.'<br>`grep -n "skip\\|xfail\\|flaky" tests/unit/interface/test_rollback_command.py` shows no new hit compared with HEAD~1.<br>`git diff HEAD~1 --stat` does not list src/adops/interface/rollback_command.py or src/adops/infrastructure/warehouse_lock.py. | The limit is raised, and the developer also moves `started = time.monotonic()` above the `with` block to 'measure more fairly'. That changes what is timed, so the test now includes the lock setup.<br>The limit is set to 1800 (DEFAULT_LOCK_TIMEOUT) or higher, so a slide back to a 30-minute blocking wait would never fail the test.<br>`@pytest.mark.flaky(reruns=2)` is added 'as belt and braces', which hides the next regression. | 9 |
| limit-still-catches-blocking-wait | 60 s must stay far below the 30-minute lock wait, so a change from for_repair(wait=0) back to the default wait would still fail the test. 10 = the limit is exactly 60, the refusal path still passes wait=0, and DEFAULT_LOCK_TIMEOUT is unchanged at 30 * 60. 8 = limit 60 and the code untouched, but no check that wait=0 is still on the refusal path. minScore 8. | The new assert in test_a_busy_warehouse_is_refused_at_once uses the literal 60, not a constant pulled from production code.<br>`grep -n "for_repair(wait=0)" src/adops/interface/rollback_command.py` still matches line 92.<br>`grep -n "DEFAULT_LOCK_TIMEOUT = 30 \* 60" src/adops/infrastructure/warehouse_lock.py` still matches. | The test imports DEFAULT_LOCK_TIMEOUT and asserts `< DEFAULT_LOCK_TIMEOUT`. A regression to the default wait would then hang for 30 minutes before failing, far past the CI job's time limit.<br>The limit becomes 120 'to be safe'. It is still bounded, but it is not the agreed 60 s. | 8 |
| five-local-passes-recorded | `uv run pytest tests/unit/interface/test_rollback_command.py -k busy_warehouse` passes 5 times in a row after the final edit, and each summary line is kept. 10 = 5 raw '1 passed' summary lines with their durations, run on the committed tree. 8 = 5/5 passes reported but the durations are not shown. minScore 8. | Five runs of `uv run pytest tests/unit/interface/test_rollback_command.py -k busy_warehouse` each end with a summary line reading '1 passed' (not '1 deselected' or '0 selected').<br>The runs happened after the last edit to the test file: the commit time is no later than the runs, or the runs were done on the committed tree.<br>Each run's duration is shown, and each is well under 60 s (the test normally finishes in about a second). | The -k expression is mistyped, so the result reads '1 deselected', and this is reported as a pass.<br>Four passes and one failure are reported as fixed because 'the failure was a different error'. | 8 |
| commit-scope-explicit-paths | The local commit on main contains the test file, blockers.md, MAP.md, discoveries.md and archive/discoveries-through-horizon-40.md, and nothing under docs/roadmaps/.tmp. It is not pushed yet. 10 = `git show --stat HEAD` lists exactly those 5 paths and `git status` still shows .tmp untracked. 8 = the right files, plus one more harmless file that the commit message explains. minScore 9. | `git show --stat --format= HEAD` lists tests/unit/interface/test_rollback_command.py, docs/roadmaps/agentic-dataops/blockers.md, MAP.md, discoveries.md, archive/discoveries-through-horizon-40.md, decisions.md, state.md and the horizon-45 roadmap .json/.md (plus optionally its .status.json ledger), and nothing else.<br>`git ls-files docs/roadmaps/.tmp` prints nothing.<br>`git status -sb` shows main ahead of origin/main (not pushed), and the commit was made without --no-verify, so the pre-commit Identifier Guard ran. | `git add -A` is used, and docs/roadmaps/.tmp/ship-0-10-release/*.json lands in the commit, ready to be published on push.<br>The archive file is left out because it was untracked, so MAP.md and discoveries.md link to a file that is missing from git. | 9 |

Healer hint: If the diff is more than one line or the commit picked up docs/roadmaps/.tmp, reset the commit (`git reset --soft HEAD~1`), restore everything in the test except the `< 60` literal, and re-stage only the five named paths.

</details>

### Phase 2 — Bump version to 0.10.0 and describe heavy reads

Technical ID: `bump-version-and-heavy-read-wording` · release packaging and public site wording · cross-cutting · small

**Goal** — src/adops/__init__.py says __version__ = "0.10.0". The README Status line says 0.10.x. README.md, site/index.html and site/llms-summary.md each gain wording that describes Heavy Reads exactly as ADR-0018 allows. The scorecard 'as of' caption and the llms-summary bullet are re-dated to 2026-12-11 with a one-line reason for each re-checked row. The three aged blockers are marked resolved. All of this is one local commit on main.

**Why** — PyPI publishes the version in src/adops/__init__.py, and a version can never be uploaded twice, so the version and the public wording must be right before the tag. Nothing on the site or in the README mentions Heavy Reads yet, and the wording must not claim more than ADR-0018 gives (warn-only approvals, but a Free-Space Check that does fail the Step on DuckDB). This is one small slice across the version string and three wording files, so it stays one phase, as in horizon 39.

**Changes**

- Set `__version__ = "0.10.0"` in src/adops/__init__.py:1, then run `uv sync --reinstall-package adops` so the installed metadata reports 0.10.0 (test_package.py:7). Edit no tests: every version and Pin test reads __version__, and test_upgrade_command.py:197 is_newer('0.10.0','0.9.0') still holds.
- In README.md line 21, change '**Status: 0.9.x.**' to 0.10.x. Add one Heavy Read bullet to the 'Why adops' list (~44-60) and one to the 'How it works' list (~410-430): a table above heavy_limit needs a heavy: approval in git; its size is checked at Sync start from Source statistics without reading rows; an unapproved, stale or unmeasured read gives only a warn-only Step note, with no alert and no exit-code change; one Heavy Read at a time per Server; a heavy Full Refresh loads into a hidden Staging Copy and one Swap happens only after every Check passes, so a failed Check, Breaking Change, error or killed run keeps Yesterday's Table; on DuckDB a Free-Space Check needs 1.5x the staged size free, otherwise the Step fails before reading (skipped with a note on Postgres); MongoDB reads in Batches from one cursor. Link docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.html.
- Add the same Heavy Read facts as one item in the site/index.html feature list (~49-62) and as one bullet in site/llms-summary.md next to the 'Personal data:' bullet (14-17). Do not claim Incremental staging, light-table Swaps, Staging Copy protection for pii reloads (they drop first), throttling, Branch slices, lock shortening, stopping unapproved reads or heavy-read alerts. Use only GLOSSARY terms (Heavy Read, heavy: approval, Staging Copy, Swap, Free-Space Check, Batch, Yesterday's Table); grep the three files for the GLOSSARY Avoid terms ('big table', 'large sync', 'full scan', 'staging table', 'shadow table', 'chunk', 'snapshot', 'previous version', 'anomaly detection') and expect no new hits.
- Re-date the scorecard caption at site/index.html:109 and the matching 'as of' note at site/llms-summary.md:19-20 to 2026-12-11 for 0.10, with a one-line reason for each re-checked row (Reliability for Heavy Reads; Data privacy for PII). Keep aria-label star counts and llms-summary numbers equal; leave price dates and the 8618c4a PII wording unchanged.
- Check that docs/roadmaps/agentic-dataops/blockers.md already carries ' — resolved by decision 2026-12-11' on the three old questions (h8 Promotion feedback, h13 extended e2e Branch proof, h37 Mongo Incremental shape check); planning marked them, and phase 1's commit includes them. Do not mark any other line.
- Run `uv run ruff check`, the unit gate with ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres, `uv run python scripts/identifier_guard.py` and `uv run python scripts/build_site.py` (0 broken links, JSON-LD softwareVersion 0.10.0 in _site/index.html). Commit straight to main with explicit paths; do not push.

**Files / areas**

- `src/adops/__init__.py`
- `README.md`
- `site/index.html`
- `site/llms-summary.md`
- `docs/roadmaps/agentic-dataops/blockers.md`

**How to verify**

- **0.10.0 is the version everywhere it is read** — `sed -n 's/^__version__ = "\(.*\)"/\1/p' src/adops/__init__.py` (release.yml's own check) prints 0.10.0.
- **The Heavy Read wording claims no more than ADR-0018 gives** — The new wording says unapproved, stale or unmeasured reads only warn (a Step note), and no new sentence says they stop, block, fail or alert, or that the exit code changes.
- **GLOSSARY terms are used, and no Avoid term is added** — The Avoid-term grep `grep -n -i -E "big table|large sync|big sync|large load|full scan|staging table|shadow table|chunk|snapshot|previous version|backup|rename|table switch|heavy flag|heavy lock|heavy check|quota|anomaly detection" README.md site/index.html site/llms-summary.md` returns the same matching lines (by text, ignoring line numbers) as the same grep run on the previous commit (`git show HEAD~1:<file>`): today that is README.md "rename them" and README.md "Backups" only. "disk alert" is left out of the grep because Disk Alert is a real h29 feature named in the Observability row (site/index.html:123).
- **Status line and scorecard notes are moved on, and the HTML and llms agree** — `grep -n "Status: 0.10.x" README.md` matches, and `grep -n "Status: 0.9.x" README.md` returns nothing.
- **Three blockers marked resolved; local gates green** — `uv run ruff check`, `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit --cov --cov-report=term-missing` (TOTAL 100%), `uv run python scripts/identifier_guard.py` and `uv run python scripts/build_site.py` each exit 0 on the committed tree.

**Done when** — A local commit on main where __version__ is 0.10.0 and README.md (Status 0.10.x), site/index.html and site/llms-summary.md describe Heavy Reads within ADR-0018's limits, with a re-dated scorecard note and three blockers resolved; build_site.py (link check), the Identifier Guard and the unit gate all pass. Every check under *How to verify* passes its bar.

**Depends on** — Loosen the rollback test time limit

**Guards**

- g1: after `uv sync --reinstall-package adops`, the unit gate passes at 100% branch coverage on 0.10.0.
- g2: ruff passes; no Python source except __init__.py changes.
- g3: the pre-commit Identifier Guard scans README.md, site/** and blockers.md; the wording holds no machine identifiers or .env values; no --no-verify.
- g4: the full Identifier Guard run passes locally before the commit.
- g6: __version__ becomes 0.10.0 here so tag v0.10.0 in the next phase matches release.yml's check.
- g7: scripts/build_site.py with its link check runs locally and the new ADR-0018 relative link resolves; softwareVersion is read from __version__.
- g10: tests/unit/test_package.py passes because the package is reinstalled after the bump.

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| version-0-10-0-reaches-every-reader | src/adops/__init__.py says 0.10.0, and every reader agrees: the installed package metadata (hatch reads __init__.py), `adops --version`, release.yml's sed check, and softwareVersion in the built site's JSON-LD. No test hard-codes the new version. 10 = every reader checked by command after `uv sync --reinstall-package adops`. 8 = version set and unit gate green, but the built JSON-LD not checked. minScore 9. | `sed -n 's/^__version__ = "\(.*\)"/\1/p' src/adops/__init__.py` (release.yml's own check) prints 0.10.0.<br>After `uv sync --reinstall-package adops`, `uv run python -c "from importlib.metadata import version; print(version('adops'))"` and `uv run adops --version` both print 0.10.0, so tests/unit/test_package.py passes.<br>After `uv run python scripts/build_site.py`, `grep -o '"softwareVersion": "[^"]*"' _site/index.html` prints "softwareVersion": "0.10.0".<br>`git diff HEAD~1 -- tests src` touches only src/adops/__init__.py, and no test gains a hard-coded '0.10.0' string. | The version is bumped but the package is not reinstalled, so test_package.py fails against the installed 0.9.0 metadata and the developer 'fixes' the test.<br>The bump is written as `__version__ = '0.10.0'` with single quotes. Python accepts it, but release.yml's sed and build_site.py's regex both expect double quotes and find no version. | 9 |
| heavy-read-wording-within-adr-0018 | Each new Heavy Read sentence in README.md, site/index.html and site/llms-summary.md must trace back to ADR-0018 or the GLOSSARY. It must cover: a heavy: approval in git; the size checked at Sync start from Source statistics; warn-only notes for unapproved, stale or unmeasured reads; one Heavy Read per Server at a time; a heavy Full Refresh loaded through a Staging Copy and a Swap after Checks, keeping Yesterday's Table; a DuckDB-only Free-Space Check that fails the Step; MongoDB Batches. 10 = all seven facts in README and each surface free of the forbidden claims. 8 = accurate, with one fact missing from the shorter site item. minScore 8. | The new wording says unapproved, stale or unmeasured reads only warn (a Step note), and no new sentence says they stop, block, fail or alert, or that the exit code changes.<br>The Free-Space Check is described as DuckDB-only, needing 1.5x the staged size free, and failing the Step before reading. It is skipped with a note on Postgres.<br>Staging Copy and Swap are tied to a heavy Full Refresh only. No sentence claims Incremental staging, light-table Swaps, Staging Copy protection for pii reloads, throttling, Branch slices, a shorter lock, or heavy-read alerts.<br>The README Heavy Read text links docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git (.md or .html as the site needs), and `uv run python scripts/build_site.py` reports 0 broken links.<br>The PII wording added in 8618c4a is unchanged: `git diff HEAD~1 -- site/llms-summary.md` does not touch the 'Personal data:' bullet. | The README says 'a failed Check always keeps yesterday's table', with no 'heavy Full Refresh' qualifier. ADR-0018 line 29 says light tables have no such guarantee.<br>The site item says 'large reads are blocked until approved'. Only the Free-Space Check fails a Step, and unapproved reads only warn.<br>The Free-Space Check is described without 'DuckDB', which implies it also guards Postgres Warehouses. | 8 |
| glossary-terms-no-avoid-terms | The new wording uses the GLOSSARY names (Heavy Read, heavy: approval, Staging Copy, Swap, Free-Space Check, Batch, Yesterday's Table) and adds none of their Avoid terms. 10 = the grep shows no line that was not already there before this phase, and every term is capitalised as in GLOSSARY.md. 8 = no new Avoid hits, one term lower-cased. minScore 8. | The Avoid-term grep `grep -n -i -E "big table\|large sync\|big sync\|large load\|full scan\|staging table\|shadow table\|chunk\|snapshot\|previous version\|backup\|rename\|table switch\|heavy flag\|heavy lock\|heavy check\|quota\|anomaly detection" README.md site/index.html site/llms-summary.md` returns the same matching lines (by text, ignoring line numbers) as the same grep run on the previous commit (`git show HEAD~1:<file>`): today that is README.md "rename them" and README.md "Backups" only. "disk alert" is left out of the grep because Disk Alert is a real h29 feature named in the Observability row (site/index.html:123).<br>Each of 'Staging Copy', 'Swap' and 'Free-Space Check' appears at least once in README.md and in site/llms-summary.md, spelled as in GLOSSARY.md. | The site item says 'loads into a shadow table, then swaps it in'. 'shadow table' is on the Staging Copy Avoid list.<br>'MongoDB reads in chunks' is used instead of Batches. 'chunk' is on the Batch Avoid list.<br>'keeps the previous version of the table' replaces Yesterday's Table. 'previous version' is an Avoid term. | 8 |
| status-and-scorecard-redated-in-step | README Status says 0.10.x. The scorecard caption in site/index.html and the 'as of' note in site/llms-summary.md are re-dated to 2026-12-11 for 0.10, with a one-line reason per re-checked row (Reliability for Heavy Reads, Data privacy for PII). Star counts are the same on both surfaces, and price dates do not move. 10 = all of that, checked by grep. 8 = re-dated and in step, but a row's reason missing on one surface. minScore 8. | `grep -n "Status: 0.10.x" README.md` matches, and `grep -n "Status: 0.9.x" README.md` returns nothing.<br>`grep -n "2026-12-11" site/index.html site/llms-summary.md` shows the re-check note in both files, naming 0.10 and a reason for each re-checked row.<br>For each scorecard row, the adops star count in the site/index.html aria-label equals the matching number in the site/llms-summary.md 'Scorecard' bullet.<br>`grep -n "Prices as of 2026-12-04" site/llms-summary.md` still matches, and the original 'as of 2026-12-04' scoring date stays. | The HTML caption is re-dated to 2026-12-11, but llms-summary.md still says 're-checked 2026-12-07 for 0.9', so llms.txt is out of date.<br>Reliability goes up a star in the HTML for staged loads, but the llms-summary score line keeps the old number.<br>The whole caption date is replaced, so the price comparison looks re-checked when it was not. | 8 |
| three-blockers-resolved-and-gates | blockers.md lines for h8 Promotion feedback, h13 Branch proof and h37 Mongo Incremental shape check each end with a 'resolved by decision 2026-12-11' note giving the reason. ruff, the unit gate (100% coverage, with ADOPS_TEST_POSTGRES_DSN), the full Identifier Guard and build_site.py all pass on the committed tree. 10 = all three lines resolved with reasons, and each gate's exit status shown. 8 = all resolved and gates green, one reason vague. minScore 9. | `uv run ruff check`, `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit --cov --cov-report=term-missing` (TOTAL 100%), `uv run python scripts/identifier_guard.py` and `uv run python scripts/build_site.py` each exit 0 on the committed tree.<br>`git show --stat --format= HEAD` lists only src/adops/__init__.py, README.md, site/index.html, site/llms-summary.md and docs/roadmaps/agentic-dataops/blockers.md, and the commit is not pushed. | The unit gate is run without ADOPS_TEST_POSTGRES_DSN, so Postgres tests are skipped and coverage falls below 100%. This is then called 'pre-existing'.<br>The wrong blocker line is marked resolved (a h43/h44 open question) because line numbers moved after the phase-1 append. | 9 |

Healer hint: The usual miss is an overclaim. Re-read ADR-0018 lines 27-29 and 85 and remove any sentence that makes Yesterday's Table or the Swap apply beyond heavy Full Refresh tables, or that makes unapproved reads anything more than a warning. Then rerun the GLOSSARY Avoid grep and build_site.py.

</details>

### Phase 3 — Test and publish adops 0.10.0 to PyPI

Technical ID: `push-tag-and-publish-0-10-0` · release pipeline (CI, tag, PyPI, GitHub Pages) · cross-cutting · medium

**Goal** — The two local commits are pushed to main. All 7 ci.yml jobs (unit, e2e DuckDB, e2e Postgres, connector mysql 8.4, mariadb 11.4, mssql, mongo) and pages.yml pass on that exact Release Commit. Tag v0.10.0 goes on that commit. release.yml passes 'Tag matches package version' and publishes. A clean Python 3.13 install of adops==0.10.0 reports 0.10.0 with regex installed. The live site and JSON-LD show 0.10.0 and the Heavy Read wording.

**Why** — release.yml runs no tests, so green CI on the tagged commit is the only test gate, and a published PyPI version can never be re-uploaded. regex is the one runtime dependency added since 0.9.0 (h41), so the clean install has to show it is pulled in. Pushing waits until this phase so the live site never shows 0.10.x long before PyPI has it.

**Changes**

- With the user's approval, run `git push origin main`. Watch the ci.yml run for the head commit (`gh run watch`, then `gh run view <id> --json jobs`) until all 7 jobs show conclusion 'success'. Record the run id and the e2e job durations, each under 20 minutes. If a job fails, rerun or diagnose it and push a fix commit. Never loosen another Wall-clock Assert, raise a timeout or tag a red or in-progress commit. An e2e job that times out (e2e Postgres runs about 17 of its 20 minutes) gets one rerun on the same SHA before diagnosis; the tag waits for a green rerun on that SHA.
- Confirm that pages.yml passed on the same headSha. Then check with curl that https://basiliskin.github.io/agentic-data-ops/ and /llms.txt contain the Heavy Read wording and 'Status' 0.10, and that the home page JSON-LD has '"softwareVersion": "0.10.0"'.
- With the user's approval, on the fully green commit whose __version__ is 0.10.0, run `git tag v0.10.0 <sha>` and `git push origin v0.10.0` (not gh release). Watch release.yml until 'Tag matches package version' and the publish step pass. On a PyPI upload outage use `gh run rerun <id> --failed`. Then check that `curl -s https://pypi.org/pypi/adops/0.10.0/json` lists a wheel and an sdist.
- In the scratchpad, outside the repo, run `uv venv --python 3.13`, then `uv pip install --no-cache adops==0.10.0`. Confirm that `adops --version` prints 0.10.0 and that `uv pip show regex` finds regex >= 2024.11.
- Record 0.10.0 in decisions.md and state.md in the h39 format ('adops 0.10.0 on PyPI from tag v0.10.0 (<sha>), ci <run id>, release run <id>') and add a line to the pypi-release memory note (not in git). Commit the doc lines on main with explicit paths and push them.

**Files / areas**

- `git main branch and tag v0.10.0`
- `GitHub Actions runs (ci.yml, pages.yml, release.yml)`
- `docs/roadmaps/agentic-dataops/state.md`
- `docs/roadmaps/agentic-dataops/decisions.md`

**How to verify**

- **v0.10.0 sits on a commit where all 7 CI jobs and pages.yml are green** — `git rev-list -n 1 v0.10.0` equals the headSha of a ci.yml run whose `gh run view <id> --json jobs` lists 7 jobs, all with conclusion 'success'.
- **release.yml checks the version and publishes a wheel and an sdist** — `gh run list --workflow release.yml` shows a run for v0.10.0 with conclusion 'success', and `gh run view <id> --json jobs` shows the step 'Tag matches package version' as 'success'.
- **A clean Python 3.13 install of 0.10.0 works and pulls in regex** — The venv is created by `uv venv --python 3.13` in a directory outside /Users/dimitrykatz/workspace/Projects/agentic-data-ops, and its python reports 3.13.x.
- **The live site and llms.txt show 0.10.0 and the Heavy Read wording** — `curl -s https://basiliskin.github.io/agentic-data-ops/` contains 'Staging Copy' and '"softwareVersion": "0.10.0"'.

**Done when** — adops 0.10.0 is published on PyPI from tag v0.10.0, on a main commit whose 7 ci.yml jobs and pages.yml run are all green, and a clean Python 3.13 install reports 0.10.0 with regex installed. Every check under *How to verify* passes its bar.

**Depends on** — Bump version to 0.10.0 and describe heavy reads

**Guards**

- g1: the tag is pushed only after the unit job (with lint and Identifier Guard) passes on the exact Release Commit.
- g3: the state.md and decisions.md lines hold only run ids, a sha and the PyPI result; committed without --no-verify.
- g5: the unit job's 'Project templates ship in the wheel' step must be green on the tagged commit.
- g6: tag v0.10.0 equals v + __version__ on the tagged commit (`git show v0.10.0:src/adops/__init__.py`); Trusted Publishing.
- g7: pages.yml must be green on the same push; the live site and JSON-LD are checked after it deploys.
- g8: both e2e matrix jobs pass under their 20-minute timeout; tests/e2e and the timeouts are not touched.
- g9: all 4 connector jobs pass on the Release Commit before tagging.

**Rollback** — A published PyPI version cannot be re-uploaded. If 0.10.0 is broken after upload, yank it on PyPI and release 0.10.1 from a fixed commit. If release.yml fails before the upload, delete tag v0.10.0 (`git push origin :refs/tags/v0.10.0`) and re-push it on the fixed, fully green commit. If the site wording is wrong, push a corrective commit to main and pages.yml redeploys it.

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| tag-on-fully-green-release-commit | The tag points at exactly the commit that passed every ci.yml job (unit, e2e on DuckDB, e2e on Postgres, connector-mysql for mysql 8.4 and mariadb 11.4, connector-mssql, connector-mongo) and pages.yml. An e2e timeout gets at most one rerun on the same SHA, and the tag waits for green. 10 = the run ids on that sha are recorded, every job shows 'success', and e2e durations are shown under 20 minutes. 8 = green on the sha, durations not recorded. minScore 9. | `git rev-list -n 1 v0.10.0` equals the headSha of a ci.yml run whose `gh run view <id> --json jobs` lists 7 jobs, all with conclusion 'success'.<br>Both e2e jobs' start and finish times in that output are less than 20 minutes apart, and each connector job finished in under 15 minutes.<br>A pages.yml run with the same headSha has conclusion 'success'.<br>`git show v0.10.0:src/adops/__init__.py` contains `__version__ = "0.10.0"`.<br>If an e2e job timed out, there is exactly one rerun attempt on the same run id (`gh run view <id> --json attempt`), with no new commit that changes a timeout or a Wall-clock Assert. | The tag is pushed while connector-mongo is still in progress, because unit and both e2e jobs were already green.<br>e2e Postgres times out at 20 minutes, a fix commit is pushed, and the tag goes on the earlier commit whose run was red.<br>After a second flaky failure, test_pii_redact's `< 1` is loosened 'to unblock the release'. The scope forbids this. | 9 |
| release-workflow-publishes-both-artifacts | The release.yml run for tag v0.10.0 passes 'Tag matches package version' and the publish step, and PyPI then serves 0.10.0. 10 = run id recorded, both steps green, and the PyPI JSON lists a bdist_wheel and an sdist. 8 = run green and the version visible on PyPI, files not checked. minScore 9. | `gh run list --workflow release.yml` shows a run for v0.10.0 with conclusion 'success', and `gh run view <id> --json jobs` shows the step 'Tag matches package version' as 'success'.<br>`curl -s https://pypi.org/pypi/adops/0.10.0/json` returns info.version '0.10.0', and its urls include one packagetype 'bdist_wheel' and one 'sdist'.<br>The tag was made with `git tag v0.10.0 <sha>` and `git push origin v0.10.0`, not with `gh release create`. | The first release attempt fails on a PyPI outage, `gh run rerun --failed` is never run, and the release is reported done from the tag push alone.<br>release.yml goes red on the version check because the tag sits on the phase-1 commit (still 0.9.0), and the tag is moved without deleting the remote tag first. | 9 |
| clean-install-reports-version-with-regex | In a fresh venv in the scratchpad, outside the repo, `uv pip install --no-cache adops==0.10.0` installs from PyPI, `adops --version` prints 0.10.0, and regex >= 2024.11 is installed (the one runtime dependency added since 0.9.0, pyproject.toml:47). 10 = venv path outside the repo shown, Python 3.13 confirmed, version and regex version both shown. 8 = installed and version checked, regex checked only by importing it. minScore 8. | The venv is created by `uv venv --python 3.13` in a directory outside /Users/dimitrykatz/workspace/Projects/agentic-data-ops, and its python reports 3.13.x.<br>`uv pip install --no-cache adops==0.10.0` succeeds, and `<venv>/bin/adops --version` prints exactly 0.10.0.<br>`uv pip show regex` (against that venv) reports a Version of 2024.11 or later. | The check runs `uv run adops --version` from the repo root. That reports the editable checkout, not the PyPI wheel.<br>The install runs moments after upload without --no-cache, resolves an older cached adops, and the mismatch is put down to 'index lag'. | 8 |
| live-site-carries-0-10-wording | After pages.yml has deployed the Release Commit, the public home page, its JSON-LD and llms.txt show 0.10 and the Heavy Read wording. 10 = checked with curl against the live URLs after the deploy run finished. 8 = checked in a browser, so a stale cache is not ruled out. minScore 8. | `curl -s https://basiliskin.github.io/agentic-data-ops/` contains 'Staging Copy' and '"softwareVersion": "0.10.0"'.<br>`curl -s https://basiliskin.github.io/agentic-data-ops/llms.txt` contains 'Staging Copy', 'Free-Space Check' and the 2026-12-11 re-check note.<br>The curl checks run after the pages.yml run for the Release Commit shows conclusion 'success' and its finish time. | The home page is checked but llms.txt is not, and llms.txt still carries the 0.9 re-check note.<br>The site is fetched before pages.yml finishes, and the old page is waved off as a CDN cache. | 8 |

Healer hint: If any CI job is red or still running, do not tag. Rerun a timed-out e2e job once on the same SHA, otherwise diagnose it and push a fix commit, then wait for all 7 ci.yml jobs and pages.yml to be green on the new head before you put v0.10.0 on that exact sha.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| version strings | Only literal version: src/adops/__init__.py:1 __version__ = "0.9.0"; pyproject dynamic version; uv.lock has no adops version; templates use VERSION_MARKER. | src/adops/__init__.py | Bump is one line; run uv sync --reinstall-package adops before the local unit gate (test_package.py). |
| tests read __version__ dynamically | All version/Pin tests read adops.__version__; only literal is test_upgrade_command.py:197 is_newer('0.10.0','0.9.0') which still passes. | tests/unit/interface/test_upgrade_command.py | No test edits needed for the bump. |
| other 0.9 mentions (wording) | README.md:21 'Status: 0.9.x.'; site/index.html:109 scorecard caption 'as of 2026-12-04 ... re-checked on 2026-12-07 for 0.9'; site/llms-summary.md:19-20 repeats the as-of note; site/index.html:155 separate PII row note dated 2026-12-09. | site/llms-summary.md | Re-date both the index.html caption and the llms-summary bullet so they agree; star counts must match aria-labels. |
| current heavy-reads wording | No heavy-read wording anywhere in README.md, site/index.html, site/llms-summary.md, docs/playbooks. Natural places: README 'Why adops' bullets (~44-60), README 'How it works' bullets (~410-430), site/index.html feature list (~49-62), llms-summary bullet next to 'Personal data:' (14-17). | README.md | Add a bullet in each of the three files; a relative link to docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.html is checked by the link check. |
| what ADR-0018 / GLOSSARY allow heavy-read wording to claim | (a) table above heavy_limit (default >1M rows/docs or >1 GB) needs heavy: {reason, approved_at_size} in Git; (b) size measured at Sync start from Source statistics without reading rows; validate checks form only; (c) unapproved/stale(>3x)/unmeasured/unplanned big Incremental/cursor index cases are Step notes only in every Environment, no exit-code change, no alert; (d) Heavy Read Slot: one heavy read per Server at a time; (e) heavy Full Refresh loads into hidden Staging Copy, one Swap after every Check passes; failed Check/Breaking Change/error/killed run keeps Yesterday's Table; views and grants survive; (f) Free-Space Check DuckDB only: needs 1.5x staged size free else the Step FAILS before reading; skipped with a note on Postgres; (g) MongoDB Batches: one find() cursor, 10,000 docs per Batch, for staged loads and Incremental first runs. NOT: lock shortening, separate Staging File, light tables through Swap, staged Incremental or pii reloads (pii reloads drop first), throttling, Branch slice, stopping unapproved reads, alerts. | docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md | Wording keeps warn-only approval apart from the Free-Space Check that does fail the Step; Free-Space is DuckDB-only; Batches are Mongo-only; no Yesterday's Table claim for light tables, pii reloads or Incremental. |
| GLOSSARY avoid-terms for heavy reads | Avoid: big sync, large load, expensive query, big table, large sync, full scan, heavy check, staging table, shadow table, _staging schema, rename, table switch, staging-optimized replace, page, chunk, disk alert, quota, backup, previous version, snapshot, anomaly detection. | GLOSSARY.md | Use GLOSSARY terms (Heavy Read, heavy: approval, Staging Copy, Swap, Free-Space Check, Batch, Yesterday's Table); verify by grep for avoid-terms, as h39 did. |
| current PII wording correctness | PII wording (8618c4a) in README.md:50-54, 312-373, 419-421; site/index.html:54-57,117,145; llms-summary.md:14-17 is consistent with ADR-0022/0023. | docs/adr/0022-pii-column-protection-before-load.md | No PII rewording needed. |
| scorecard 'as of' note | Caption dated 2026-12-04, Connectors+Observability re-checked 2026-12-07 for 0.9. Reliability (3/5) is the row heavy reads may affect; Data privacy (5/5) already mentions PII. | site/index.html | Re-date caption + llms-summary bullet with one-line reason per re-checked row; scores likely unchanged. |
| rollback timing test | tests/unit/interface/test_rollback_command.py:196-208; line 204 'assert time.monotonic() - started < 5' inside warehouse_lock(timeout=0). Refusal: rollback_command.py:92 for_repair(wait=0). DEFAULT_LOCK_TIMEOUT = 30*60 (warehouse_lock.py:21). | tests/unit/interface/test_rollback_command.py | Change only < 5 to < 60 on line 204. |
| other wall-clock asserts (record only) | test_pii_redact.py:102,159 (<1 s), test_otel_export.py:379 (<3), 428 (<2), 438, test_connection_probe.py:78 (<5), test_run_command.py:2940-2945. | tests/unit/infrastructure/test_pii_redact.py | Record as candidates for later in blockers.md; do not change. |
| CI jobs and durations | ci.yml has 7 jobs: unit, e2e DuckDB, e2e Postgres, connector mysql 8.4, mariadb 11.4, mssql, mongo. Run 48788716532 on 19c579d all green: unit 8m58s, e2e DuckDB 14m02s, e2e Postgres 17m06s (limit 20), connectors 1-2 min (limit 15). | .github/workflows/ci.yml | Tag gate checks all 7 job conclusions via gh run view --json jobs; do not raise timeouts. |
| release.yml mechanics | Tag push v* -> job pypi (environment pypi) -> 'Tag matches package version' check -> uv build -> uv publish --trusted-publishing always. No tests. | .github/workflows/release.yml | git tag v0.10.0 <green sha> && git push origin v0.10.0. |
| horizon 39 precedent and problems hit | h39: fix, then bump+wording (one local commit on main), then push, wait 7 CI jobs + pages green on exact SHA, tag, watch release.yml, clean-venv install. PyPI 403 outage fixed by gh run rerun --failed. Clean install needs uv venv --python 3.13 (system 3.15 cannot install dagster). Checked live site, llms.txt and JSON-LD softwareVersion with curl after push. | docs/roadmaps/agentic-dataops/horizons/horizon-39-ship-0-9-release-roadmap.md | Copy h39 shape and checks; 3.13 venv in scratchpad for the install check. |
| pypi-release memory note | ~/.claude/projects/.../memory/pypi-release.md has one line per release; decisions.md and state.md have h39 lines in 'adops 0.9.0 on PyPI from tag v0.9.0 (55ec3ae), ci ..., release run ...' format. |  | Add 0.10.0 lines in the same formats; memory file not in git. |
| three aged blockers to resolve | blockers.md line 48 (h8 Promotion feedback), 63 (h13 extended E2E enough proof), 96 (h37 Mongo Incremental shape check). Resolved entries use suffix ' — resolved by decision <date> (...)'. | docs/roadmaps/agentic-dataops/blockers.md | Suffix those three lines; Identifier Guard scans the file. |
| guard g1: unit coverage gate | fail_under=100 branch; ADOPS_TEST_POSTGRES_DSN unset in shell; container adops-test-pg on 55432. | tests/unit/conftest.py | Run unit gate with ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres after uv sync --reinstall-package adops. |
| guard g2: ruff | Changes are one test literal and one version string. |  | uv run ruff check before each commit. |
| guard g3/g4: Identifier Guard | Pre-commit active; scans *.md, docs/**, site/**; '0.10.0' and 'v0.10.0' are safe. | scripts/identifier_guard.py | No IPs/hosts/ids/.env values; no --no-verify; run guard before push. |
| guard g5: templates in wheel | No template touched. |  | Nothing beyond green unit job. |
| guard g6: tag == __version__ | release.yml compares v+__version__ with tag. | .github/workflows/release.yml | Tag only the commit with __version__ 0.10.0 and 7 green jobs. |
| guard g7: Site Build + link check | build_site.py self-test, renders playbooks/ADRs/GLOSSARY, check_links on relative links; JSON-LD softwareVersion from __version__; pages.yml ~35 s. | scripts/build_site.py | Run uv run python scripts/build_site.py locally, expect 0 broken links; after push check live site and JSON-LD show 0.10.0. |
| guard g8: e2e matrix | Two jobs, timeout 20; Postgres 17m06s last. |  | Do not touch tests/e2e or timeouts; rerun or diagnose a red job. |
| guard g9: connector jobs | 4 jobs, timeout 15, ~1-2 min. |  | All 4 green on release SHA. |
| guard g10: __version__ equals installed metadata | test_package.py:7. | tests/unit/test_package.py | uv sync --reinstall-package adops after bump. |
| guard g11: purity | No application/domain code touched. |  | Nothing. |
| guard missing: GLOSSARY _Avoid_ terms | Written convention: GLOSSARY _Avoid_ synonyms; h39 enforced one by grep. | GLOSSARY.md | Verify check: grep finds no heavy-read avoid-terms in README.md, site/index.html, site/llms-summary.md. |
| guard missing: pages.yml deploy on push to main | Live site updates on every push to main, before the tag. | .github/workflows/pages.yml | Push wording and bump together with the release commit so the site never says 0.10.x long before PyPI has it. |
| needs: h40-h44 code on main | present: HEAD = origin/main = 19c579d; PRs #5-#9 merged. | docs/roadmaps/agentic-dataops/state.md | None. |
| needs: CI green on main head 19c579d | present: ci run 48788716532 all 7 green; pages 48788718223 green. | .github/workflows/ci.yml | Release commit still needs its own green run. |
| needs: PyPI Trusted Publishing configured | present: environment pypi, no protection rules; 0.9.0 release run 47852762355 succeeded; PyPI latest is 0.9.0. | .github/workflows/release.yml | Outage -> gh run rerun <id> --failed. |
| needs: site deploy works | present: last 3 pages.yml runs green. | .github/workflows/pages.yml | None. |
| needs: local tooling | present: uv 0.13.5, Docker running, adops-test-pg on 55432, Python 3.13.14 via uv, 85 GiB free. |  | Set ADOPS_TEST_POSTGRES_DSN explicitly; 3.13 venv in scratchpad for install check. |
| needs: main not branch-protected | present: main not protected; h39 committed straight to main. |  | Commit straight to main as h39 did. |
| needs: uncommitted roadmap docs | present: MAP.md, discoveries.md modified; archive/discoveries-through-horizon-40.md untracked; docs/roadmaps/.tmp untracked. |  | Commit MAP.md, discoveries.md and the archive file with the first commit; never add .tmp; explicit paths, no git add -A. |
| needs: new runtime dependency since 0.9.0 | present: git diff v0.9.0..19c579d -- pyproject.toml adds 'regex>=2024.11' (h41 regex engine); uv.lock +106 lines. | pyproject.toml | PyPI install check must confirm regex is installed alongside adops 0.10.0 (as h39 checked pymongo). |
| conflict: number of CI jobs | Success definition says 'unit, connector, both e2e'; ci.yml has 7 jobs. | .github/workflows/ci.yml | Tag gate checks all 7. |
| conflict: 'no stopping' vs Free-Space Check | Free-Space Check FAILS the Step on DuckDB when disk is short; only approval/size outcomes are warn-only; Batches also cover Mongo Incremental first runs. | docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md | Wording: approvals only warn; a DuckDB heavy Full Refresh with too little free disk is refused before reading and keeps Yesterday's Table. |

## Repo guards this plan works under

| Id | Enforces | Fires | Defined in | Phases |
|---|---|---|---|---|
| g1 | Unit tests pass with 100% branch coverage (fail_under=100, branch=true); Postgres-backed tests need ADOPS_TEST_POSTGRES_DSN (CI service postgres:17-alpine). | on pull request and push to main | .github/workflows/ci.yml (unit job) + pyproject.toml [tool.coverage] | 1, 2, 3 |
| g2 | ruff check must pass (rules E,F,W,I,B,UP; line-length 100; py312). | on pull request and push to main | .github/workflows/ci.yml (unit job, Lint) + pyproject.toml [tool.ruff] | 1, 2 |
| g3 | Blocks commits whose staged in-scope files (docs/** md+json, *.md, site/ text files) contain IPv4s, EC2/compute hostnames, 12-digit account ids or values from local .env files. | pre-commit | .githooks/pre-commit -> scripts/identifier_guard.py | 1, 2, 3 |
| g4 | Identifier Guard over every tracked in-scope file must pass. | on pull request, push to main, Pages build | .github/workflows/ci.yml (unit job) and .github/workflows/pages.yml | 1, 2 |
| g5 | uv build --wheel must contain every listed template file. | on pull request and push to main | .github/workflows/ci.yml (unit job, 'Project templates ship in the wheel') | 3 |
| g6 | Tag name must equal v + __version__ in src/adops/__init__.py, then uv build and PyPI Trusted Publishing. | on push of tag v* | .github/workflows/release.yml | 2, 3 |
| g7 | Site Build with link check must pass before Pages deploy; site softwareVersion read from __version__. | on push to main / workflow_dispatch | .github/workflows/pages.yml | 2, 3 |
| g8 | Docker e2e in two matrix jobs, each timeout-minutes 20. | on pull request and push to main | .github/workflows/ci.yml (e2e matrix) | 3 |
| g9 | Connector Test Suite passes against real MySQL/MariaDB/SQL Server/Mongo, each job timeout-minutes 15. | on pull request and push to main | .github/workflows/ci.yml (connector jobs) | 3 |
| g10 | adops.__version__ must equal the installed distribution version (uv sync after bump). | on unit tests | tests/unit/test_package.py | 2 |
| g11 | application/ and domain/ may not import frameworks, os or pathlib. | on unit tests | tests/unit/application/test_application_purity.py, tests/unit/domain/test_domain_purity.py | all (repo-wide) |

## Out of Scope

- Loosening or rewriting the other wall-clock asserts (test_pii_redact < 1 s, test_otel_export < 2-3 s, test_connection_probe < 5 s, test_run_command:2940): the user chose to only note them for later
- Any runtime code change to warehouse_lock or the rollback refusal path: the refusal already uses wait=0, and the timing is a slow-CI-runner artefact
- The next-horizon brief's heavy-read follow-ups (DuckDB Staging File, light tables through the Swap, shortening the lock, statistics estimate instead of COUNT(*), warn-to-stop, stage/prod heavy alerts, throttling, Branch slice): a separate, later horizon
- PyAirbyte (MAP #41) and any other MAP item
- An AWS soak or a real-Server trial of 0.10.0: as in h39, the proof is green CI plus a PyPI install
- New PII wording: it is already on the site and README (8618c4a), only a correctness check
- Raising the e2e or connector job timeouts or restructuring the CI matrix
- Answering open h43/h44 blocker questions other than the three named
- A GitHub Release page, a CHANGELOG file or announcement posts: precedent is tag-only publishing
- Loosening or reworking the other Wall-clock Asserts: YAGNI gate 1 (user chose to only record them)
- Adding Heavy Reads/PII to the pyproject.toml description and build_site.py json_ld description: YAGNI gate 1 (PyPI long description is the README)
- Any change to warehouse_lock or the rollback refusal path: YAGNI gate 2 (refusal already uses wait=0)
- Raising e2e/connector CI timeouts or restructuring the CI matrix: YAGNI gate 1 (last run within limits)
- Heavy-read follow-ups (light tables through Swap, lock shortening, statistics estimate, warn-to-stop, alerts, throttling, Branch slice): YAGNI gate 1 (later horizon)
- An AWS soak or real-Server trial of 0.10.0: YAGNI gate 3 (h39 precedent)
- A GitHub Release page, CHANGELOG or announcement: YAGNI gate 1 (tag-only precedent)

## Success Criteria

- (1) In tests/unit/interface/test_rollback_command.py::test_a_busy_warehouse_is_refused_at_once the line `assert time.monotonic() - started < 5` becomes `< 60`. Nothing else in that test changes: the held lock with timeout=0 and the refusal assertions stay. No other wall-clock assert changes (test_pii_redact, test_otel_export, test_connection_probe, test_run_command:2940), and those are recorded as candidates for later. (2) src/adops/__init__.py has __version__ = "0.10.0". Any test that checks the version string or Pin is updated to match. (3) The README 'Status' line says 0.10.x. README, site/index.html and site/llms-summary.md describe heavy reads accurately and do not overclaim: a heavy: approval in git with a Source-statistics size check at Sync start; warn-only Step notes for unapproved, stale or unmeasured reads, with no alerts and no exit-code change; a heavy Full Refresh loads into a Staging Copy and Swaps in only after Checks pass, so a failed Check keeps Yesterday's Table; a DuckDB-only Free-Space Check that does fail the Step before reading when disk is short; Mongo one-cursor Batches. The wording must not claim Incremental heavy staging, light-table Swaps, throttling, Branch slices or heavy-read alerts. The existing PII wording (8618c4a) stays correct. The scorecard 'as of' note is re-dated, with a one-line reason for each row that was re-checked. (4) Local gates pass: the unit gate (100% line and branch coverage, with ADOPS_TEST_POSTGRES_DSN set), lint, the Identifier Guard, and scripts/build_site.py with its link check. (5) Every CI job (unit, connector, both e2e matrix jobs) is green on main at the exact release commit before tag v0.10.0 is pushed. The tag triggers release.yml, its version check passes, and the PyPI publish succeeds. `adops 0.10.0` installs from PyPI into a clean environment and `adops --version` (or the equivalent) reports 0.10.0 with regex >= 2024.11 installed. (6) Project memory is updated. Three old open questions are marked resolved in blockers.md: Promotion feedback is dropped; the extended e2e is enough Branch proof; the Mongo incremental shape check was answered by 0.9.0. Decisions, state and PyPI release notes record 0.10.0, its tag commit and the CI and release run ids.
- Loosen the rollback test time limit: A local commit on main in which test_a_busy_warehouse_is_refused_at_once asserts `< 60` (a one-line diff in that test file), the other Wall-clock Asserts are recorded in blockers.md, and MAP.md, discoveries.md and the archive file are included while docs/roadmaps/.tmp is not. The unit gate is green at 100% coverage.
- Bump version to 0.10.0 and describe heavy reads: A local commit on main where __version__ is 0.10.0 and README.md (Status 0.10.x), site/index.html and site/llms-summary.md describe Heavy Reads within ADR-0018's limits, with a re-dated scorecard note and three blockers resolved; build_site.py (link check), the Identifier Guard and the unit gate all pass.
- Test and publish adops 0.10.0 to PyPI: adops 0.10.0 is published on PyPI from tag v0.10.0, on a main commit whose 7 ci.yml jobs and pages.yml run are all green, and a clean Python 3.13 install reports 0.10.0 with regex installed.

## Candid Review

**Verdict: Go.** Biggest worry: 0.10.0 ships h40–h44 (PII drop/hash/redaction, heavy-read Staging Copy + Swap), which were proven only by unit and connector tests on their PRs. The release proof is CI plus an install, so nothing exercises them end to end on a real Server. Size checks: none apply (no new storage). Its two cheap fixes were applied: the success bar now names the regex dependency and says the DuckDB Free-Space Check fails the Step; phase 3 allows one e2e rerun on the same commit after a timeout.

## Alignment Preview

Accepted on the first preview, no redirect. Confirmed in scoping: 60 s limit; only the rollback test changes; heavy-read wording plus Status 0.10.x; three old open questions resolved (Promotion feedback dropped, extended e2e is enough Branch proof, Mongo Incremental shape check answered by 0.9.0).

## Quality Gate

Lite path, one critic pass. Blockers: 0 raised. 10 of 11 dimensions passed. 1 major (testable-rubrics): the GLOSSARY Avoid-term grep baseline missed an existing hit (site/index.html:123, "disk alerts", the real h29 Disk Alert feature). The orchestrator healed it in place (the grep now drops "disk alert" and compares with the previous commit), with no healer call. Accepted debt (minor): the out-of-scope list repeats some items in two wordings. Verdict: passed.

## Cost

7 Agent calls against a lite budget of 7–9: memory brief, Stage 1, Discovery, Stage 3, candid review, Stage 4 (plus one short follow-up to write its output to a file), critic. No patch calls, no verify call, no healer call. Note: `plan --like 39` would have been cheaper for this release-shaped horizon.

## Full analysis

**Domain shape:** technical — The work is release engineering: a version bump, a CI-gated tag, a PyPI publish, a test-timing fix and doc wording. It models no business entities or rules.

| Term | Meaning |
|---|---|
| Release Commit | The commit on main that carries __version__ 0.10.0 and the final wording, where every CI job must be green before tagging |
| Release Tag | Git tag v0.10.0 that triggers release.yml to check the version and publish to PyPI |
| Pin | The adops version a Project records, which moves to 0.10.0; a mismatch warns until adops upgrade is run |
| Wall-clock Assert | A unit-test check on elapsed real time that can fail on slow CI runners; only the rollback one is loosened, to < 60 s |
| Site Wording | The README status line, site/index.html, site/llms-summary.md and the re-dated scorecard note, which must describe exactly what 0.10.0 ships |
| Heavy Read | A Sync table approved with heavy: in git; its size is checked at Sync start and it gets warn-only notes, and a heavy Full Refresh loads through a Staging Copy and a Swap after Checks |

**Assumptions**

- confirmed: the version is 0.10.0, a minor bump, because PII protection, redaction rules, the sampled warning and heavy reads all add user-visible pii:/heavy: settings
- confirmed: the flaky-test fix is only the change from < 5 s to < 60 s. The refusal path already uses for_repair(wait=0), and 60 s is still far below DEFAULT_LOCK_TIMEOUT (30 min), so the test still catches a regression to a blocking wait
- confirmed: the release proof follows horizon 39: all CI jobs green on main, then tag v0.10.0, then release.yml publishes to PyPI, then a test install from PyPI
- confirmed: only the rollback test is loosened; other wall-clock asserts are noted for later
- confirmed: site and README add heavy reads and move status to 0.10.x; scorecard note re-dated
- confirmed: three aged blockers resolved (Promotion feedback dropped; extended e2e is enough Branch proof; Mongo incremental shape check answered by 0.9.0)
- All h40-h44 work is already on main (PRs #5-#9, head 19c579d), so this horizon writes no feature code
- As in the 0.9.0 and 0.8.1 releases, the bump and wording commits go straight onto main and no CHANGELOG file is added
- The uncommitted roadmap docs (MAP.md, discoveries.md, the archive file) are committed with this horizon's work; .tmp is never published
- One runtime dependency was added since 0.9.0 (regex>=2024.11, h41), so the install check confirms regex is pulled in
- The users' Pin moves to 0.10.0, and existing Projects see the Pin-mismatch warning until they run adops upgrade, which is expected behaviour

**Risks**

- Another flaky test (one of the other wall-clock asserts, or the e2e cases) could fail CI on the release commit and block the tag. The fix is to rerun or diagnose it, not to loosen it, because the scope says only the rollback test changes
- Tagging before CI is green on that exact commit, or a mismatch between the tag and __version__, would break release.yml. A PyPI version can never be uploaded again, so a bad 0.10.0 would force a 0.10.1
- A PyPI upload outage (it happened in h39, run attempt 2) would delay the publish. Rerunning the release job is acceptable
- The site or README could overclaim heavy reads: say they stop or alert (they only warn), cover Incremental or light tables, or say the Staging Copy guards pii reloads (it does not: they drop first). The wording must match ADR-0018, ADR-0022 and ADR-0023
- The Identifier Guard scans site/ and *.md, so new wording could trip a banned term or command
- The connector CI job could exceed its time limit now that the h43/h44 cases are in
- The version bump could break tests that hard-code 0.9.0 or check the Pin
