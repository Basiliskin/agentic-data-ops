# Horizon 39 — Fix the flaky e2e test and ship adops 0.9.0

## 🎯 What are we trying to achieve?

Make the one flaky end-to-end test reliable, then publish everything built since 0.8.1 (h32–h38) to PyPI as adops **0.9.0**, with the README and the website saying what that release actually contains. Done means the test passes 5 times in a row locally and in CI, 0.9.0 installs from PyPI and pulls in pymongo, and the live site lists MongoDB and describes the volume check correctly.

## 🧠 Why does this change need to happen?

Seven rounds of work (run --all ordering, stale-load and folder fixes, the volume_anomaly Check, MongoDB Full Refresh and Incremental) sit on main but no user can install them: PyPI still serves 0.8.1. Before releasing, the one known flaky test must stop failing by chance, and today it can't even say why it fails because the helper that pauses the Dagster schedule throws away Dagster's error text. The site also still says adops has only 3 Source types and "no anomaly detection", which stops being true with this release.

## At a glance

- **Phases:** 3
- **Complexity:** Low — one test helper, one version string, four wording files, then a CI-gated tag
- **Main risk:** the flake is not just timing; a retry would hide it. The helper now prints Dagster's real error, so a remaining failure explains itself
- **Target:** Postgres killed-CLI-backfill case 5/5 locally; every CI job green on the tagged commit; e2e jobs under their 20-minute limit
- **Testing focus:** bounded retry with visible errors, the version reaching every reader, wording that claims no more than ADR-0017/ADR-0021, tag only on a fully green commit

## Order of work

```
Phase 1 — Change set_schedule to retry briefly and show errors
        ↓  (the release must carry a non-flaky e2e suite)
Phase 2 — Change version to 0.9.0 and update site wording
        ↓  (the tag must match the bumped version and sit on a green commit)
Phase 3 — Test and publish adops 0.9.0 to PyPI
```

```mermaid
graph TD
  P0["Change set_schedule to retry briefly and show errors (set-schedule-retry-and-show-output)"]
  P1["Change version to 0.9.0 and update site wording (bump-version-and-site-wording)"]
  P2["Test and publish adops 0.9.0 to PyPI (push-and-publish-v0-9-0)"]
  P0 --> P1
  P1 --> P2
```

### Phase 1 — Change set_schedule to retry briefly and show errors

Technical ID: `set-schedule-retry-and-show-output` · e2e test harness (tests/e2e/test_server.py) · infrastructure · small

**Goal** — The e2e helper set_schedule, which runs `dagster schedule start|stop` inside the Server container, retries for a few seconds when the command fails, and if it still fails the pytest failure message shows the command, its return code, stdout, stderr and the daemon log tail; with that, the killed-CLI-backfill e2e case on Postgres passes 5 times in a row locally.

**Why** — The Postgres killed-CLI-backfill end-to-end test sometimes fails on its first action, stopping the Dagster schedule right after the Server starts. The helper raises a bare CalledProcessError and hides Dagster's own error text, so nobody can tell why. Dagster schedule start/stop is safe to repeat, so a short retry fixes the likely timing problem, and the shown error text reveals the cause if timing is not it.

**Changes**

- In tests/e2e/test_server.py, rewrite set_schedule (about lines 726-731) as a deadline loop like wait_for_alert (about line 714): run the same `docker compose exec -T dagster_daemon dagster schedule <action> shop_sync_schedule -w /project/server/workspace.yaml` with check=False, capture_output=True; return on return code 0, otherwise sleep and retry until a fixed deadline.
- Add two module constants next to POLL_SECONDS, e.g. SCHEDULE_RETRY_SECONDS = 5 and SCHEDULE_RETRY_INTERVAL = 1; the whole retry window stays a few seconds so the 'Server on Postgres' e2e job (~17m18s) stays well below its 20-minute timeout.
- When the deadline passes, call pytest.fail with the full command, the last return code, stdout, stderr and server.daemon_log_tail().
- Leave all 5 call sites unchanged (about 495, 501, 742, 747, 866); do not touch the killed-CLI test's assertions or finally block; no skip, xfail or loosened assertion.
- Check free disk and start Docker first, then run `uv run pytest tests/e2e -m e2e -k "test_killed_cli_backfill_fails_alerts_once_and_frees_the_schedule and postgres"` 5 times in a row, recording each pass and elapsed time; if a run fails, read the shown error and diagnose — do not add more retries.
- Run `uv run ruff check`, the unit gate (`uv run pytest tests/unit --cov` with ADOPS_TEST_POSTGRES_DSN set) and `uv run python scripts/identifier_guard.py`.
- Mark the h29 e2e-flake blocker (blockers.md about line 91) resolved with the 5-run evidence; commit it with the code fix and the 4 pending roadmap docs (MAP.md, blockers.md, discoveries.md, state.md) straight on main; do not push yet.

**Files / areas**

- `tests/e2e/test_server.py`
- `docs/roadmaps/agentic-dataops/blockers.md`
- `docs/roadmaps/agentic-dataops/MAP.md`
- `docs/roadmaps/agentic-dataops/discoveries.md`
- `docs/roadmaps/agentic-dataops/state.md`

**How to verify**

- **Retry is short, fixed and keyed on the return code** — In tests/e2e/test_server.py, set_schedule calls subprocess.run with check=False (or no check argument) and capture_output=True; `grep -n "check=True" tests/e2e/test_server.py` shows no hit inside set_schedule.
- **The final failure shows Dagster's own error text** — The pytest.fail message in set_schedule includes the joined command, the last returncode, the last stdout, the last stderr and server.daemon_log_tail().
- **Callers and the killed-CLI test keep their assertions** — `git diff tests/e2e/test_server.py` touches only the set_schedule function and the new constants near POLL_SECONDS.
- **The Postgres killed-CLI case passes 5 times in a row locally** — `uv run pytest tests/e2e -m e2e -k "test_killed_cli_backfill_fails_alerts_once_and_frees_the_schedule and postgres"` was run 5 times in a row on the committed code and each summary line reads '1 passed'.

**Done when** — set_schedule in tests/e2e/test_server.py retries within a fixed window of a few seconds and fails with Dagster's stdout/stderr shown, and test_killed_cli_backfill_fails_alerts_once_and_frees_the_schedule[postgres] passes 5 times in a row locally. Every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g1: the blockers.md and roadmap .md edits hold no IPs, hostnames, AWS account ids or .env values; the pre-commit Identifier Guard runs as normal, no --no-verify.
- g2: the change is only in tests/e2e, outside the unit coverage gate; ruff, Identifier Guard and unit tests run before committing.
- g4: the retry window is a fixed few seconds so it cannot push either e2e matrix job toward timeout-minutes 20; timeout and matrix unchanged; the killed-CLI case keeps all its assertions.

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| bounded-retry-window | set_schedule in tests/e2e/test_server.py reruns the same `dagster schedule <action>` command until it returns 0 or a fixed deadline of a few seconds passes, using named module constants and without raising CalledProcessError. 10 = constants next to POLL_SECONDS, a monotonic deadline, a sleep between tries and no sleep after the last failed try; 8 = correct bounded loop with small style gaps; minScore 7. | In tests/e2e/test_server.py, set_schedule calls subprocess.run with check=False (or no check argument) and capture_output=True; `grep -n "check=True" tests/e2e/test_server.py` shows no hit inside set_schedule.<br>Two module-level constants (e.g. SCHEDULE_RETRY_SECONDS and SCHEDULE_RETRY_INTERVAL) sit next to `POLL_SECONDS = 5`, and their values give a total retry window of 10 seconds or less.<br>The loop stops on a time.monotonic() deadline, not an unbounded attempt count, and returns as soon as returncode == 0.<br>The command list (compose exec -T, SERVER_SERVICES[0], dagster schedule, action, SCHEDULE, -w /project/server/workspace.yaml) is built once and is the same on every try. | The loop reuses POLL_SECONDS (5 s) as the interval with a 60 s deadline, so the 5 call sites can add minutes to the Server-on-Postgres job.<br>check=True is kept and CalledProcessError is caught, but the except branch retries without a deadline when the error is permanent.<br>The loop sleeps once more after the deadline has passed, or compares against time.time(), which can jump. | 7 |
| failure-message-shows-dagster-output | When the deadline passes, set_schedule calls pytest.fail with a message that allows diagnosis without a rerun: the full command, the last return code, stdout, stderr and the dagster_daemon log tail. 10 = every item present and decoded as text; 8 = all present but bytes shown as b'...' or unlabelled; minScore 8. | The pytest.fail message in set_schedule includes the joined command, the last returncode, the last stdout, the last stderr and server.daemon_log_tail().<br>stdout and stderr are shown as text (text=True on subprocess.run, or .decode()), not as b'...' reprs.<br>The message names the action (start or stop) and how long it retried. | stderr is captured but only stdout goes into the message, so Dagster's traceback (on stderr) is still hidden.<br>The message shows the first try's output, not the last try's.<br>daemon_log_tail() is left out although wait_for_alert already includes it. | 8 |
| callers-and-killed-cli-case-unchanged | Only the body of set_schedule and the new constants change; the 5 call sites, the killed-CLI-backfill test's assertions and its finally block stay as they were, with no skip, xfail or looser check. 10 = `git diff` touches only set_schedule and the constants; 8 = a small behaviour-neutral tidy in the same file; minScore 9. | `git diff tests/e2e/test_server.py` touches only the set_schedule function and the new constants near POLL_SECONDS.<br>`grep -n "set_schedule(server" tests/e2e/test_server.py` still shows 5 call sites with the same (server, "stop"\|"start") arguments.<br>test_killed_cli_backfill_fails_alerts_once_and_frees_the_schedule has no new skip, xfail or flaky marker, and no assertion in it is removed or loosened. | A try/except is added around a set_schedule call so a failure is silently swallowed.<br>The killed-CLI case gets @pytest.mark.flaky(reruns=2), hiding the flake instead of fixing it.<br>An assertion on the alert count is loosened from == 1 to >= 1. | 9 |
| five-local-passes-evidence | 5 back-to-back runs of the Postgres killed-CLI-backfill case pass on the fixed code, each run's time recorded. 10 = 5/5 passes with raw pytest summary lines and durations, run after the final code edit; 8 = 5/5 passes, durations only roughly noted; minScore 8. | `uv run pytest tests/e2e -m e2e -k "test_killed_cli_backfill_fails_alerts_once_and_frees_the_schedule and postgres"` was run 5 times in a row on the committed code and each summary line reads '1 passed'.<br>Each run's duration is recorded and none is more than a few seconds longer than the case took before the change.<br>If any run failed, the recorded output shows the new set_schedule failure message and its diagnosis, not a re-run with more retries. | The 5 runs were done before a last edit to the constants, so the committed code was never run.<br>The -k expression matches 0 tests ('deselected') and is reported as a pass.<br>4 passes and 1 failure are reported as 'flake fixed' because the failure 'looked different'. | 8 |

healerHint: If a local run still fails, read the stderr set_schedule now shows and fix the real cause instead of lengthening the retry window, which must stay a few seconds to keep the 20-minute e2e budget.
</details>

### Phase 2 — Change version to 0.9.0 and update site wording

Technical ID: `bump-version-and-site-wording` · release packaging and public site · cross-cutting · small

**Goal** — The package version becomes 0.9.0, and README.md, site/index.html and site/llms-summary.md describe what 0.9.0 ships: MongoDB is a Source (Full Refresh and Incremental, flattened into tables) next to Postgres, MySQL/MariaDB and SQL Server, and volume_anomaly is a built-in skippable volume Check on Sync tables, stage/prod only; '3 Source types' and 'no anomaly detection' are gone.

**Why** — A PyPI release is published from the version string in src/adops/__init__.py, and a version can never be uploaded twice. The public site and llms.txt summary still describe 0.8.x and say MongoDB and volume checks do not exist; wording must match the release without claiming more than ADR-0017 (MongoDB) and ADR-0021 (volume_anomaly) allow. This is one small slice across the package version and three wording files (well under 250 changed lines), so it stays one phase.

**Changes**

- Set `__version__ = "0.9.0"` in src/adops/__init__.py, then `uv sync` so the installed package reports 0.9.0.
- README.md: add MongoDB to the Sources list on about line 11; change '**Status: 0.8.x.**' (about line 21) to 0.9.x; leave the rest.
- site/index.html: add MongoDB (Full Refresh and Incremental, flattened into tables) to the Sources sentence (~59), the Connectors scorecard row (~117) and the feature-table row now saying '3 Source types' (~142); decide whether the Connectors score changes, with a one-line reason.
- site/index.html: in the Observability scorecard row (~119) and feature-table row (~143) replace 'no anomaly detection' with a description of volume_anomaly (built-in Check on every Sync table, skippable per table with a reason, stage/prod only, halts the run on a row-count spike or Full Refresh drop); avoid the term 'anomaly detection' (GLOSSARY.md avoid-list); no ML, Transform-table, dev/Branch, rollback or alerting claims; keep the 'lineage-wide incident view' gap.
- site/llms-summary.md: same Source and volume-check changes (~3-4, ~22-23), score line (~17-20) kept equal to the HTML scorecard.
- Re-date only changed scorecard rows/caption with a one-line reason; leave price dates and the cost example's '3 Source connections'.
- No MongoDB warehouse, reverse sync, Atlas or other NoSQL claims.
- Update the [project] description in pyproject.toml (line 4) and the json_ld() description in scripts/build_site.py (~line 277) to name MongoDB alongside Postgres, MySQL/MariaDB and SQL Server.
- Run `uv run python scripts/identifier_guard.py`, `uv run python scripts/build_site.py` (link check), `uv run ruff check` and the unit gate; confirm version-comparing tests (e.g. test_upgrade_command.py) pass on 0.9.0.
- Mark the seven h37 Incremental-Mongo questions (blockers.md ~96-102) resolved by h38; commit straight on main; do not push yet.

**Files / areas**

- `src/adops/__init__.py`
- `README.md`
- `site/index.html`
- `site/llms-summary.md`
- `docs/roadmaps/agentic-dataops/blockers.md`
- `pyproject.toml`
- `scripts/build_site.py`

**How to verify**

- **0.9.0 is the version everywhere it is read** — src/adops/__init__.py contains exactly `__version__ = "0.9.0"`, and `sed -n 's/^__version__ = "\(.*\)"/\1/p' src/adops/__init__.py` (the release.yml check) prints 0.9.0.
- **MongoDB is listed as a Source on every user-facing surface** — `grep -n "3 Source types" site/index.html site/llms-summary.md README.md` returns nothing.
- **Wording claims no more than ADR-0017 and ADR-0021 allow** — `grep -n "anomaly detection" site/index.html site/llms-summary.md README.md` returns nothing (GLOSSARY.md lists it under Avoid for volume_anomaly).
- **HTML scorecard and llms summary agree, with changed rows re-dated** — For Connectors and Observability, the adops aria-label star count in site/index.html equals the matching number in the site/llms-summary.md 'Scorecard' bullet (e.g. 'connectors 2/5').

**Done when** — A local commit on main where __version__ is 0.9.0 and README.md, site/index.html and site/llms-summary.md list MongoDB as a Source and describe volume_anomaly accurately, with scripts/build_site.py and the Identifier Guard passing. Every check under *How to verify* passes its bar.

**Depends on** — Change set_schedule to retry briefly and show errors

**Guards**

- g1: README.md, site/*.html and site/llms-summary.md are scanned on pre-commit; wording holds no machine identifiers or .env values; no --no-verify.
- g2: unit gate at 100% passes after `uv sync` on 0.9.0; tests compare against __version__.
- g6: __version__ becomes 0.9.0 here so the v0.9.0 tag in the next phase matches.
- g7: build_site.py with link check and Identifier Guard run locally, as pages.yml does on push.
- g8: no templates or Skill files touched; no banned command written.

**Rollback** — Before the push in the next phase, reset or amend the local commit; after a push but before tagging, push a follow-up commit reverting version and wording.

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| version-flows-to-every-consumer | src/adops/__init__.py says 0.9.0 and every reader agrees: installed package metadata (hatch dynamic version), the version-comparing unit tests, and softwareVersion in the built site's JSON-LD. 10 = all checked by command after `uv sync`; 8 = version set and unit gate green, built-site softwareVersion unchecked; minScore 9. | src/adops/__init__.py contains exactly `__version__ = "0.9.0"`, and `sed -n 's/^__version__ = "\(.*\)"/\1/p' src/adops/__init__.py` (the release.yml check) prints 0.9.0.<br>After `uv sync`, `uv run python -c "from importlib.metadata import version; print(version('adops'))"` prints 0.9.0, so tests/unit/test_package.py passes.<br>tests/unit/interface/test_upgrade_command.py passes unchanged on 0.9.0 (it builds its Pin text from __version__).<br>After `uv run python scripts/build_site.py`, the JSON-LD in _site/index.html has "softwareVersion": "0.9.0". | The version is bumped but `uv sync` is skipped, so test_package.py fails on the installed 0.8.1 metadata.<br>`uv sync --locked` is not re-run locally, and CI's locked sync fails on push.<br>A unit test with a hard-coded '0.8.1' string is edited to '0.9.0' instead of reading __version__. | 9 |
| mongodb-listed-as-source-consistently | Every user-facing list of Sources names MongoDB (Full Refresh and Incremental, flattened into tables) next to Postgres, MySQL/MariaDB and SQL Server, and '3 Source types' is gone. 10 = README, site/index.html (Sources sentence, Connectors scorecard row, feature table), site/llms-summary.md, the pyproject.toml description and the build_site.py JSON-LD description all agree; 8 = the three wording files agree but the PyPI/JSON-LD description still lists 3 Sources; minScore 8. | `grep -n "3 Source types" site/index.html site/llms-summary.md README.md` returns nothing.<br>MongoDB appears in README.md's intro Sources list (~line 11), and in site/index.html at the Sources bullet, the Connectors scorecard row and the Connectors feature-table row.<br>site/llms-summary.md's opening summary and 'Where adops is behind' bullet name MongoDB among the Sources.<br>The pyproject.toml `description` and the JSON-LD description in scripts/build_site.py json_ld() name MongoDB, or the commit says why they are left.<br>The cost example's '3 Source connections' line in site/index.html is unchanged. | The Sources bullet (~59) gets MongoDB but the scorecard reason text (~117) still reads 'Postgres, MySQL/MariaDB and SQL Server Sources'.<br>'3 Source types' is mechanically replaced with '4 Source types' and the cost example's '3 Source connections' changes with it.<br>PyPI's project description (pyproject.toml) still says 'sync Postgres, MySQL/MariaDB or SQL Server' for the first release shipping MongoDB. | 8 |
| no-overclaim-vs-adr-0017-0021 | volume_anomaly is described as a built-in Check on Sync tables, skippable per table with a reason, stage and prod only, halting the run on a row-count spike or a Full Refresh drop; MongoDB is a Source only. 10 = every changed sentence traceable to an ADR and the GLOSSARY avoid-list respected; 8 = accurate with one vague phrase; minScore 8. | `grep -n "anomaly detection" site/index.html site/llms-summary.md README.md` returns nothing (GLOSSARY.md lists it under Avoid for volume_anomaly).<br>Each new volume_anomaly sentence says stage/prod only or does not mention dev/Branch, and none claims Transform/dbt tables, ML, rollback of loaded rows or its own alert.<br>No changed sentence claims a MongoDB warehouse, reverse sync to MongoDB, Atlas-specific features or other NoSQL Sources.<br>The feature-table Observability cell in site/index.html still names the 'lineage-wide incident view' gap. | 'no anomaly detection' becomes 'anomaly detection on every table', using the avoided term and implying Transform tables.<br>The text says volume checks 'catch bad loads in every environment', though dev and Branch runs report no result.<br>Rewriting 'no anomaly detection or lineage-wide incident view' deletes the lineage gap too. | 8 |
| scorecard-html-and-llms-in-step | Any Connectors or Observability score change is the same in the site/index.html scorecard and the site/llms-summary.md score line; only changed rows are re-dated with a one-line reason; price dates stay. 10 = scores match, re-date and reason visible, build passes with link check; 8 = scores match but the reason for a kept or changed score is missing; minScore 8. | For Connectors and Observability, the adops aria-label star count in site/index.html equals the matching number in the site/llms-summary.md 'Scorecard' bullet (e.g. 'connectors 2/5').<br>Changed scorecard rows (or the caption) show a new as-of date with a one-line reason, and `grep -n "Prices as of 2026-12-04" site/llms-summary.md` still matches.<br>`uv run python scripts/build_site.py` exits 0 (link check included) and the built _site/llms.txt begins with the updated summary. | HTML Connectors stars go from 2 to 3 but llms-summary.md still says 'connectors 2/5'.<br>The whole scorecard caption is re-dated, making the price comparison look re-checked when it was not.<br>site/index.html is edited but _site is not rebuilt, so a broken link is only found by pages.yml after the push. | 8 |

healerHint: The usual miss is a second copy of the Source list (scorecard reason text, llms-summary 'behind' bullet, pyproject.toml description, build_site.py JSON-LD) still naming 3 Sources; run `grep -rn "MySQL/MariaDB" README.md site pyproject.toml scripts/build_site.py` and fix each hit in one pass.
</details>

### Phase 3 — Test and publish adops 0.9.0 to PyPI

Technical ID: `push-and-publish-v0-9-0` · release pipeline (CI, tag, PyPI, GitHub Pages) · cross-cutting · medium

**Goal** — Push the release commits to main, wait until every CI job (unit, both e2e matrix jobs, 3 connector jobs) and the pages deploy pass on that exact commit, push tag v0.9.0 to it, and confirm release.yml publishes adops 0.9.0, a clean `pip install adops==0.9.0` pulls pymongo, and the live site shows the new wording.

**Why** — Publishing to PyPI cannot be undone and release.yml runs no tests, so green CI on main at the tagged commit is the only test gate. This phase is also the second half of the flake proof: both e2e jobs must pass in CI, not just locally.

**Changes**

- `git push origin main`; watch the ci.yml run for the release commit (`gh run watch` / `gh run list`); every job must pass and both e2e jobs finish below 20 minutes (record durations).
- If an e2e job fails, read the error set_schedule now shows and fix the cause in a new commit on main; never tag a red or in-progress commit.
- Confirm pages.yml passed for the same push and the live site and llms.txt show MongoDB as a Source and the volume_anomaly wording.
- On the green commit whose __version__ is 0.9.0: `git tag v0.9.0 <sha>` and `git push origin v0.9.0` (not gh release); watch release.yml until 'Tag matches package version' and publish pass.
- In a clean scratchpad virtualenv, `pip install adops==0.9.0`, check the version via `adops --version` or importlib.metadata, and that `pip show pymongo` finds it.
- Record the CI run id, tag sha and PyPI result in state.md and the pypi-release memory note.

**Files / areas**

- `git main branch and tag v0.9.0`
- `GitHub Actions runs (ci.yml, pages.yml, release.yml)`
- `PyPI project adops`
- `docs/roadmaps/agentic-dataops/state.md`

**How to verify**

- **The tag sits on a commit whose CI run is fully green** — `git rev-list -n 1 v0.9.0` equals the headSha of a ci.yml run whose `gh run view <id> --json jobs` shows every job with conclusion 'success'.
- **release.yml checks the version and publishes** — `gh run list --workflow release.yml` shows a run for v0.9.0 with conclusion 'success', with 'Tag matches package version' green.
- **A clean install of 0.9.0 works and brings in pymongo** — The venv is made outside the repo and `pip install --no-cache-dir adops==0.9.0` succeeds.
- **The live site and llms.txt carry the 0.9.0 wording** — `curl -s https://basiliskin.github.io/agentic-data-ops/` contains 'MongoDB' and neither '3 Source types' nor 'no anomaly detection'.

**Done when** — adops 0.9.0 published on PyPI from tag v0.9.0, placed on a main commit with green CI, and installable with pymongo pulled in. Every check under *How to verify* passes its bar.

**Depends on** — Change version to 0.9.0 and update site wording

**Guards**

- g1: the state.md line records only a CI run id, a tag sha and a PyPI result, with no IPs, hostnames, account ids or .env values; committed without --no-verify.
- g2/g3/g4/g5: the tag is pushed only after unit (with the wheel-templates step), both e2e matrix jobs and the mysql/mssql/mongo connector jobs pass on the exact commit.
- g6: tag v0.9.0 equals v + __version__ so the release.yml version check passes; publishing via Trusted Publishing.
- g7: pages.yml must pass on the push; its Identifier Guard and link check already passed locally.
- g8: release done with git tag/git push, not gh release; no Skill text changes.
- g9: release commits go straight on main; the v* tag publishes to PyPI.

**Rollback** — A published PyPI version cannot be re-uploaded: if 0.9.0 is broken, yank it and release 0.9.1. A pushed tag whose publish failed before upload can be deleted and re-pushed on a fixed commit.

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| tag-only-on-green-exact-commit | v0.9.0 points at exactly the commit that passed every ci.yml job (unit with the wheel-templates step, both e2e matrix jobs, connector-mysql for mysql 8.4 and mariadb 11.4, connector-mssql, connector-mongo) and pages.yml. 10 = ci.yml and pages.yml run ids on that sha recorded and each e2e job's time shown under 20 minutes; 8 = green on the sha, durations not recorded; minScore 9. | `git rev-list -n 1 v0.9.0` equals the headSha of a ci.yml run whose `gh run view <id> --json jobs` shows every job with conclusion 'success'.<br>Both e2e jobs finished in under 20 minutes, read from job start/finish times in `gh run view <id> --json jobs`.<br>A pages.yml run on the same headSha has conclusion 'success'.<br>`git show v0.9.0:src/adops/__init__.py` contains `__version__ = "0.9.0"`. | The tag is pushed while connector-mongo is still in progress because unit and both e2e jobs were green.<br>A fix commit follows a red e2e run, but the tag goes on the earlier failed bump commit.<br>The tag is created with `gh release create`, breaking the release-by-git-tag rule (g8). | 9 |
| release-workflow-published | The release.yml run for tag v0.9.0 passes 'Tag matches package version' and publish, and PyPI then serves adops 0.9.0. 10 = run id recorded, both steps green, PyPI JSON lists 0.9.0 with a wheel and an sdist; 8 = run green and version visible on PyPI; minScore 9. | `gh run list --workflow release.yml` shows a run for v0.9.0 with conclusion 'success', with 'Tag matches package version' green.<br>`curl -s https://pypi.org/pypi/adops/0.9.0/json` returns info.version '0.9.0' with at least one bdist_wheel and one sdist in urls. | release.yml failed on the version check because the tag sits before the bump, and the run is reported as 'published'.<br>Publish is reported done from the Actions page alone, but PyPI shows only a wheel because the sdist upload failed. | 9 |
| clean-install-pulls-pymongo | In a fresh virtualenv in the scratchpad, `pip install adops==0.9.0` installs from PyPI, reports 0.9.0 and installs pymongo (`pymongo>=4,<5`). 10 = venv outside the repo, install from PyPI shown, version and pymongo both checked; 8 = installed and version checked, pymongo checked only by import; minScore 8. | The venv is made outside the repo and `pip install --no-cache-dir adops==0.9.0` succeeds.<br>`python -c "from importlib.metadata import version; print(version('adops'))"` (or `adops --version`) prints 0.9.0.<br>`pip show pymongo` shows a version ≥4 and <5. | The check runs inside the repo with `uv run`, reporting the editable checkout's 0.9.0 instead of the PyPI wheel.<br>pip picks a cached older wheel because the index has not updated, accepted without --no-cache-dir and an exact pin. | 8 |
| live-site-shows-new-wording | After pages.yml deploys, the public site and its llms.txt show MongoDB as a Source and the volume_anomaly wording, without '3 Source types' or 'no anomaly detection'. 10 = checked with fetch commands against live URLs after the deploy finished; 8 = checked in a browser, cache not ruled out; minScore 8. | `curl -s https://basiliskin.github.io/agentic-data-ops/` contains 'MongoDB' and neither '3 Source types' nor 'no anomaly detection'.<br>`curl -s https://basiliskin.github.io/agentic-data-ops/llms.txt` contains 'MongoDB', and the home page JSON-LD has '"softwareVersion": "0.9.0"'. | The site is checked before the pages.yml deploy finishes and the old page is called a cache issue.<br>The home page is checked but llms.txt is not, and it still has the old summary. | 8 |

healerHint: If an e2e job is red or slow, do not tag: read the set_schedule failure message in the job log, push a fix commit, wait for a fully green ci.yml run on the new head (all connector jobs included), and only then put v0.9.0 on that exact sha.
</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| set_schedule | set_schedule (tests/e2e/test_server.py:726-731) runs `docker compose exec -T dagster_daemon dagster schedule <action> shop_sync_schedule -w /project/server/workspace.yaml` with check=True, capture_output=True; CalledProcessError output is not shown in the pytest message. | tests/e2e/test_server.py | Fix only this function: deadline-bounded retry with fixed constants, then pytest.fail with command, return code, stdout, stderr (and server.daemon_log_tail()). Callers unchanged. |
| set_schedule callers | 5 call sites: killed-CLI-backfill stop :495, start :501; freshness test stop :742, start :747; volume-anomaly test stop :866. None in a finally block. | tests/e2e/test_server.py | All callers get the retry; Dagster schedule start/stop is idempotent so retrying is safe. |
| flake location | Failing call is :495 set_schedule(server, 'stop'), the test's first action right after the server fixture's `up -d --wait` (:151-173); likely daemon workspace not ready although compose reports healthy. | tests/e2e/test_server.py | Short retry fits; shown output confirms or rules out timing. |
| killed-CLI test finally | finally (:528-531) only runs docker rm -f on the backfill container and prints elapsed time; no set_schedule. | tests/e2e/test_server.py | No change there; test assertions stay as they are (h26). |
| existing polling helpers | Only deadline-loop pollers using time.monotonic + POLL_SECONDS (wait_for_scheduled_success :188, wait_for_run_status :469, wait_for_alert :714 which pytest.fails with the daemon log tail, etc.); no generic subprocess retry helper. | tests/e2e/test_server.py | Follow the wait_for_alert pattern inside set_schedule; no new shared module. |
| guard g4: e2e timeout margin | CI run 47693333978 on 160a614: 'Server on Postgres' ~17m18s, 'sync and Server on DuckDB' ~16m20s vs timeout-minutes 20 (.github/workflows/ci.yml:82). | .github/workflows/ci.yml | Retry window a few seconds total (≈5 tries 1 s apart); timeout must not be raised. |
| needs: main CI green at 160a614 | present: latest ci and pages runs on main (160a614) succeeded, all 7 jobs green. |  | Baseline green; release commit needs its own green CI before tagging. |
| version bump | Only literal version is src/adops/__init__.py:1 `__version__ = "0.8.1"` (pyproject dynamic via hatch, uv.lock has editable adops without version). README.md:21 '**Status: 0.8.x.**'. No 0.8 in site/, playbooks or templates; Pin derives from VERSION_MARKER (project_files.py:38). | src/adops/__init__.py | Bump touches __init__.py and README Status line only. |
| tests asserting version | Tests compare against __version__, not literals (test_package.py:7, test_cli.py, test_upgrade_command.py, test_init_command.py, test_validate_command.py, test_run_command.py, e2e test_server.py:105); test_rollback_command.py:171 uses fixed 0.7.0→0.8.0 independent of current version. | tests/unit/test_package.py | No test edits expected; run `uv sync` after bump so installed metadata matches; confirm test_upgrade_command.py:183 passes on 0.9.0. |
| release precedent | 0.8.1 released by commit 52f241f directly on main (README, pyproject, __init__.py, roadmap status files); tag v0.8.1 on f45af61 (a later test fix). Tags v0.1.0..v0.8.1 exist; no v0.9.0. |  | Bump+wording commits on main, wait for green CI, push tag v0.9.0 on the commit whose __version__ is 0.9.0 and CI is green. |
| guard g6: release.yml | release.yml on tag v*: checkout, setup-uv, 'Tag matches package version' step, uv build, uv publish --trusted-publishing always (environment pypi). Runs no tests. | .github/workflows/release.yml | Green CI on main is the only test gate; PyPI versions cannot be re-uploaded. |
| needs: pymongo in release deps | present: pyproject.toml:46 "pymongo>=4,<5" runtime dependency. | pyproject.toml | Confirm after publish that pip install adops==0.9.0 pulls pymongo. |
| conflict: stale site Sources wording | site/index.html:59 'Sources are Postgres, MySQL/MariaDB and SQL Server.'; Connectors scorecard row :117 same list; feature table :142 '3 Source types: Postgres, MySQL/MariaDB, SQL Server...'. | site/index.html | Add MongoDB (Full Refresh and Incremental) to all three; decide whether Connectors score 2/5 stays, one-line reason. |
| conflict: stale 'no anomaly detection' | Observability scorecard row site/index.html:119 '...; no anomaly detection'; feature table :143 'no anomaly detection or lineage-wide incident view'. | site/index.html | Describe volume_anomaly as a built-in skippable volume Check on Sync tables in stage/prod that halts the run on a row-count spike or Full Refresh drop; avoid the term 'anomaly detection' (GLOSSARY.md:272 lists it as avoid). Lineage-wide incident view gap stays. |
| scorecard dates | Scorecard caption site/index.html:105 'as of 2026-12-04'; llms-summary.md:14-15 'as of 2026-12-04'; price dates index.html:153, llms-summary.md:24 also 2026-12-04 (not changing). | site/index.html | Re-date only the changed rows/caption with a one-line reason; leave price dates. |
| conflict: stale llms-summary | site/llms-summary.md:3-4 Sources 'Postgres, MySQL/MariaDB or SQL Server'; :22-23 '3 Source types ... no anomaly detection'; score line :17-20 must match the HTML scorecard. | site/llms-summary.md | Update in step with index.html; build_site.py:343-359 prepends it to llms.txt and llms-full.txt. |
| llms-full sources | build_site.py builds llms-full from llms-summary.md + docs/playbooks + docs/adr + GLOSSARY.md; those already describe volume_anomaly correctly and have no '3 Source types'. | scripts/build_site.py | Only site/index.html, site/llms-summary.md, README.md need wording edits. |
| conflict: stale README intro | README.md:11 'from your app's database (Postgres, MySQL/MariaDB or SQL Server)'; :63-64, :250-251, :346 already include MongoDB; :32-34 volume_anomaly accurate; :21 Status 0.8.x. | README.md | Fix :11 (add MongoDB) and :21 (0.9.x) only. |
| site worked example | site/index.html:188 '3 Source connections, about 200,000 monthly active rows' is a cost-example assumption, not a Source-type claim. | site/index.html | Do not edit it. |
| ADR-0017 bounds (Mongo) | MongoDB is a Source only, read via dlt with own pymongo feed, flattened (nested fields to columns, lists to Child tables); Full Refresh and Incremental with required cursor field; CI tests MongoDB 8 only; demo stays Postgres; Atlas not promised. | docs/adr/0017-mongodb-verified-source-flattened-through-dlt.md | Wording: 'MongoDB Source (Full Refresh and Incremental), flattened into tables'; no Mongo warehouse/reverse sync/Atlas/other NoSQL claims. |
| ADR-0021 bounds (volume_anomaly) | Built-in Check on every Sync table, skippable per table with reason, stage/prod only; fails on spike (>=1,000 rows and >10x median of last 10 non-backfill loads, >=5 history) or Full Refresh drop below median/10 when median >=1,000; halt stops later Steps, no rollback; backfill skips it for the rewound table. | docs/adr/0021-volume-anomaly-check-over-load-history.md | No ML/anomaly-detection, Transform-table, dev/Branch, rollback or alerting claims. |
| guard g1/g2/g7: Identifier Guard on site/README | Identifier Guard scans site/*.html, site/llms-summary.md, README.md in pre-commit, CI unit job and pages.yml; no unit test asserts site wording. | tests/unit/test_identifier_guard.py | Gate wording with `uv run python scripts/identifier_guard.py` and `uv run python scripts/build_site.py` (link check). |
| guard g8: Skill text | Banned commands must not appear in Skill templates; this release touches no templates. |  | Keep release text out of src/adops/templates/**/.claude/skills; use git tag/push, not gh release. |
| needs: blockers to close | present: blockers.md:91 open h29 e2e-flake line; :96-102 seven h37 Incremental-Mongo questions answered by h38. MAP.md, blockers.md, discoveries.md, state.md have uncommitted changes. | docs/roadmaps/agentic-dataops/blockers.md | Mark :91 and :96-102 resolved; commit the 4 pending roadmap docs with this horizon's work. |

## Repo guards this plan works under

| Id | Enforces | When | Defined in | Phases |
|---|---|---|---|---|
| g1 | Identifier Guard on staged content: blocks machine identifiers (IPv4, EC2/private DNS hostnames, 12-digit AWS account ids) and values copied from git-ignored .env files in *.md, docs/**/*.json and site/ text files | pre-commit | `.githooks/pre-commit (core.hooksPath=.githooks)` | 1, 2, 3 |
| g2 | uv sync --locked, ruff check, Identifier Guard over all tracked files, unit tests with branch coverage fail_under=100 against a Postgres service | on pull request and push to main | `.github/workflows/ci.yml (job unit)` | 1, 2, 3 |
| g3 | uv build --wheel must contain every listed demo/plain/server/github template file | on pull request and push to main | `.github/workflows/ci.yml (job unit, step 'Project templates ship in the wheel')` | 3 |
| g4 | Docker e2e in two matrix jobs, timeout-minutes 20 each: 'sync and Server on DuckDB' and 'Server on Postgres' (the flaky killed-CLI-backfill [postgres] case runs in the latter) | on pull request and push to main | `.github/workflows/ci.yml (job e2e, matrix)` | 1, 3 |
| g5 | Connector Test Suite passes against MySQL/MariaDB, SQL Server 2022 and MongoDB 8, timeout 15 min each | on pull request and push to main | `.github/workflows/ci.yml (jobs connector-mysql, connector-mssql, connector-mongo)` | 3 |
| g6 | publish fails unless tag equals v + __version__ from src/adops/__init__.py; builds with uv build and publishes via PyPI Trusted Publishing | push of tag v* | `.github/workflows/release.yml` | 2, 3 |
| g7 | site deploy runs Identifier Guard and scripts/build_site.py (with link check) before publishing _site to GitHub Pages | push to main, workflow_dispatch | `.github/workflows/pages.yml` | 2, 3 |
| g8 | Skills never quote banned commands (git add -A, --env stage/prod, gh release), even inside a warning | on unit tests (Skill text checks in tests/) | `docs/roadmaps/agentic-dataops/decisions.md (horizon 15)` | 2, 3 |
| g9 | a v* tag publishes to PyPI; release commits go straight on main | on release | `user memory (pypi-release.md) + decisions.md horizon 31` | 3 |

## Out of Scope

- Changing adops runtime/Server code for schedule start/stop: fix is scoped to the e2e helper.
- Raising the 20-min e2e timeout or restructuring the CI matrix (h4/h21).
- Hunting other flaky e2e cases: no evidence of others.
- AWS soak or real-Server trial of 0.9.0: proof is 5 local runs + green CI.
- Heavy reads (MAP #40) and PyAirbyte (MAP #41): later horizons.
- Adding a CHANGELOG file or a site redesign: only stale wording is fixed.
- Upgrading any user's deployed Server.
- Back-porting fixes to 0.8.x.

## Success Criteria

- (1) set_schedule in tests/e2e/test_server.py stops raising a bare CalledProcessError that hides Dagster's output: on failure of `dagster schedule start|stop` it retries within a short fixed window of a few seconds, and if it still fails the pytest failure message contains the command's stderr and stdout. All callers use it unchanged. (2) test_killed_cli_backfill_fails_alerts_once_and_frees_the_schedule[postgres] passes 5 times in a row locally, and no e2e job comes near its 20-min timeout-minutes. (3) Unit gate (100% line+branch coverage), lint, Identifier Guard and site build (scripts/build_site.py with link check) green. (4) src/adops/__init__.py __version__ = "0.9.0"; README 'Status' line says 0.9.x; site/index.html and site/llms-summary.md list MongoDB as a Source (Full Refresh and Incremental) next to Postgres/MySQL/SQL Server, drop 'no anomaly detection' and '3 Source types', and describe volume_anomaly accurately (built-in skippable Check on Sync tables, stage/prod only); changed scorecard rows re-dated with a one-line reason. (5) Both CI e2e matrix jobs and unit/connector jobs green on main at the release commit before tag v0.9.0 is pushed; release.yml version check passes; adops 0.9.0 installable from PyPI with pymongo pulled in. (6) The h29 e2e-flake blocker and the seven h37 Incremental-Mongo questions answered by h38 are marked resolved.
- Change set_schedule to retry briefly and show errors: set_schedule in tests/e2e/test_server.py retries within a fixed window of a few seconds and fails with Dagster's stdout/stderr shown, and test_killed_cli_backfill_fails_alerts_once_and_frees_the_schedule[postgres] passes 5 times in a row locally.
- Change version to 0.9.0 and update site wording: A local commit on main where __version__ is 0.9.0 and README.md, site/index.html and site/llms-summary.md list MongoDB as a Source and describe volume_anomaly accurately, with scripts/build_site.py and the Identifier Guard passing.
- Test and publish adops 0.9.0 to PyPI: adops 0.9.0 published on PyPI from tag v0.9.0, placed on a main commit with green CI, and installable with pymongo pulled in.

## Quality Gate

- Path: lite (technical, ≤3 phases). One review pass.
- Issues: 0 blockers, 0 major, 11 minor → gate passed. Nothing healed by a helper.
- Fixed by the planner (its own fold-in text): two unclear "pass wording through" change bullets in phase 2 were rewritten into one concrete bullet; file entries made plain paths; duplicate out-of-scope lines removed.
- Accepted debt (minor): phase 2's *Done when* names only README/index.html/llms-summary.md, though its changes and checks also cover the pyproject.toml and build_site.py descriptions. Phase 1 marks the flake blocker resolved on local evidence; the CI half of the proof lands in phase 3. Record it as "fixed, local 5/5" in phase 1 and add the CI run id in phase 3. The g7 note in phase 2 doesn't mention the build_site.py edit explicitly; the local site build covers it.
- Citations: 29/29 confirmed (one line number corrected 22→25 mechanically).
- Verification call: not needed.

## Cost

7 helper calls (memory brief, analyze, discovery, decompose, review checks, review pass + none for heal) against a lite budget of 6–8.

## Full analysis

- **Domain shape:** technical — test-harness reliability, CI and a package release; no domain rules are modelled.

| Term | Meaning |
|---|---|
| set_schedule | The e2e helper in tests/e2e/test_server.py that runs `dagster schedule start|stop` inside the Server container. |
| killed-CLI-backfill e2e case | test_killed_cli_backfill_fails_alerts_once_and_frees_the_schedule[postgres], run in the Server-on-Postgres CI e2e job. |
| e2e matrix job | One of the two parallel CI e2e jobs, each capped at timeout-minutes 20. |
| Release | Bump __version__ to 0.9.0 on main, then push tag v0.9.0, which triggers release.yml. |
| Pin | Installed adops version written into generated Dockerfiles and the workflow default. |
| Site wording | User-facing claims in README.md, site/index.html and site/llms-summary.md that must match 0.9.0. |
| volume_anomaly Check | Built-in skippable Check on Sync tables, stage/prod only. |
| MongoDB Source | Source type added in h37 (Full Refresh) and h38 (Incremental with Cursor and Backfill), first released in 0.9.0. |

**Assumptions**

- confirmed: version 0.9.0
- confirmed: set_schedule shows Dagster error output and retries briefly
- confirmed: proof = 5 local runs of the Postgres case + both CI e2e jobs green on main before tagging
- The flake is a timing problem (dagster schedule stop ~2 s after Server start); shown stderr/stdout will reveal it if wrong.
- The retry lives only in tests/e2e/, not in adops package code; coverage gate unaffected.
- Retry bounds are fixed constants of a few seconds total (e.g. up to ~5 attempts ~1 s apart).
- Release follows the 0.8.1 precedent: bump + wording commits straight on main, tag v0.9.0 triggers release.yml; no CHANGELOG file is added.
- Tests that assert the version string/Pin may need updating with the bump; users realign with adops upgrade.
- Uncommitted roadmap docs (MAP.md, blockers.md, discoveries.md, state.md) are committed alongside the horizon's work.

**Risks**

- Real cause may not be timing; a retry could hide it. Showing output lessens this; if 5 local runs still fail, diagnose rather than add retries.
- Long retries could push the Server-on-Postgres e2e job toward 20 min (h4/h21 forbid raising it).
- 5 local passes is a small sample for a once-seen flake.
- The Postgres killed-CLI-backfill case must stay with its assertions (h26); skip/xfail/loosening is forbidden.
- Tagging before CI is green on the exact release commit, or tag/__version__ mismatch, breaks release; PyPI versions cannot be re-uploaded.
- Site/README wording can overclaim (volume_anomaly in dev/Branch or on Transform tables; Mongo features it lacks); must match ADR-0017/ADR-0021 and h33; scorecard stays sourced and dated (h31).
- Identifier Guard scans site/ and *.md; Skill text must not quote banned commands such as gh release.
- Version bump changes the Pin; existing users see a Pin-mismatch warning until adops upgrade.
