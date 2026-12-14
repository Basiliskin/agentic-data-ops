# Horizon 49 — Ship Community Sources as adops 0.12.0

## 🎯 What are we trying to achieve?

Publish adops 0.12.0 to PyPI so the Docker-free Community Sources merged in horizon 48 can be installed. First, the flaky Heavy Read Slot unit test (and two sibling tests with the same race) become steady, so the release does not depend on luck in CI. The release is proven like 0.11.0: 20 local passes of the fixed tests, all 8 CI jobs and the site build green on the exact tagged commit, the PyPI publish, and a clean install that validates a pinned Community Source.

## 🧠 Why does this change need to happen?

Community Sources are on main but not on PyPI, and the public site still says adops has no SaaS API Sources. A unit test fails about 1 run in 4 because `psycopg` closes a connection without waiting for Postgres to drop its session lock; a release gated on green CI cannot sit on that.

**At a glance**

- Phases: 3
- Complexity: Low
- Main risk: public wording over-claims what Community Sources do (Incremental, Docker/Java connectors, PII rules, offline first run)
- Target: all 8 ci.yml runs + pages.yml green on the tagged commit; 20 local passes of the Postgres slot tests
- Testing focus: exact asserts unchanged, wording matches ADR-0024, tag only on a green commit after two user approvals

## Order of work
```
Phase 1 — Make the Heavy Read Slot waiter test steady
        ↓  (the release must not rest on a flaky unit gate)
Phase 2 — Change version and Community Source wording to 0.12.0
        ↓  (the version and wording must be committed before they are pushed and tagged)
Phase 3 — Test and publish adops 0.12.0 to PyPI
```
```mermaid
graph TD
  P0["Make the Heavy Read Slot waiter test steady (steady-heavy-read-slot-waiter-test)"]
  P1["Change version and Community Source wording to 0.12.0 (bump-version-and-0-12-community-wording)"]
  P2["Test and publish adops 0.12.0 to PyPI (publish-adops-0-12-0)"]
  P0 --> P1
  P1 --> P2
```

### Phase 1 — Make the Heavy Read Slot waiter test steady

Technical ID: `steady-heavy-read-slot-waiter-test` · Heavy Reads (Heavy Read Slot tests) · infrastructure · small

**Goal** — test_postgres_waiter_polls_inside_step_aside_and_takes_the_slot_once_freed (tests/unit/infrastructure/test_heavy_read_slot.py:318-333) passes every time. After the test closes the first holder, it waits in real time until Postgres has really dropped that holder's advisory lock, so the waiter's next try always gets the slot. The three exact asserts stay: clock.sleeps == [POLL, POLL], aside.sleeps_inside == [True, True], waits.count == 1.

**Why** — The Heavy Read Slot is a Postgres advisory lock (a named lock held by a database session) that lets only one big read run at a time. The test closes the holder's connection and expects the waiter to get the lock on its next try, but psycopg's close() does not wait for the server to drop the lock, so sometimes the waiter sleeps one extra time and the test fails. The product code is correct; only the test is racing, and it must be steady before a release depends on green CI.

**Changes**
- In tests/unit/infrastructure/test_heavy_read_slot.py add a small helper next to SLOT_LOCKS (:262-267), for example wait_until_slot_lock_is_gone(postgres_warehouse): poll postgres_warehouse.rows(SLOT_LOCKS) with real time.sleep(0.05) until it returns [], with a time.monotonic() deadline of about 10 s, and call pytest.fail with a clear message at the deadline. Copy the shape of terminate_lock_waiter in tests/unit/infrastructure/test_warehouse_lock.py:402-412. Real time.sleep is separate from FakeClock, so it adds nothing to clock.sleeps.
- In the waiter test (:318-333) replace the on_sleep lambda with a small function: when clock.now >= 2 * POLL, call first.close() and then the new helper, so the lock is gone before the slot tries pg_try_advisory_lock again.
- Also call the new helper right after the close in test_postgres_slot_is_freed_when_its_holders_session_ends (:311, after first_connection.close()) and right after the hold exits in test_postgres_slot_connects_only_when_held (before the rows(SLOT_LOCKS) == [] assert at :283) — user choice at the preview. Change no assert in any of the tests. Add no skip, xfail, retry, rerun marker or looser assert, and change nothing under src/. For test_postgres_second_holder_is_busy_until_the_first_exits (:287-297): add the same wait after the `with holding(slot)` block exits, or leave it and write its residual risk in the phase's ledger notes.
- With export ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres, run the Postgres slot tests of this file (pytest tests/unit/infrastructure/test_heavy_read_slot.py -k postgres) 20 times in a row in a shell loop that stops at the first failure, and record the 20 passes. Then run `uv run ruff check`, the full unit gate once (100% line and branch coverage) and `uv run python scripts/identifier_guard.py`.
- Make one local commit on main with the explicit test file path, never docs/roadmaps/.tmp. Do not push.

**Files / areas**
- tests/unit/infrastructure/test_heavy_read_slot.py

**How to verify**
- The waits poll Postgres for the lock to be gone, not a fixed sleep — tests/unit/infrastructure/test_heavy_read_slot.py has one helper (for example wait_until_slot_lock_is_gone) that loops on postgres_warehouse.rows(SLOT_LOCKS) until it returns [], sleeping with time.sleep between tries.
- Every assert stays exact; nothing is skipped, retried or loosened — The waiter test still ends with `assert clock.sleeps == [POLL, POLL]`, `assert aside.sleeps_inside == [True, True]` and `assert waits.count == 1`.
- Every check right after a close waits for the lock to drop first — In the waiter test the lambda `clock.on_sleep = lambda: clock.now >= 2 * POLL and first.close()` is replaced by a function that, once clock.now >= 2 * POLL, calls first.close() and then the wait helper.
- Repeated local runs prove the race is gone — With ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres, `for i in $(seq 20); do uv run pytest tests/unit/infrastructure/test_heavy_read_slot.py -k postgres -q || break; done` shows 20 passing runs and no failure.

**Done when** — One local commit on main that changes only tests/unit/infrastructure/test_heavy_read_slot.py: a wait-until-the-lock-is-gone helper used by the waiter test and the two sibling Postgres slot tests that check right after a close, every assert unchanged, the Postgres slot tests passing 20 times in a row locally, and the full unit gate green at 100% line and branch coverage. Every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**
- g1: ruff and the full unit gate run with ADOPS_TEST_POSTGRES_DSN set before the commit; coverage source is only adops, so the test helper's branches do not affect the 100% gate.
- g8: the flaky test is fixed, not skipped or marked xfail; proof is 20 local passes now and CI green on the Release Commit in the last phase.
- g9: no pragma: no cover is added.
- g10: the test keeps using the postgres_warehouse fixture, which fails without the DSN instead of skipping.
- g12: the helper keeps lines under 100 characters and imports sorted (time is added only if not already imported).

<details><summary>Reference — rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| waits-on-server-state-not-time | Each added wait ends only when Postgres itself reports the Heavy Read Slot's advisory lock gone, uses real time only, and fails loudly at a deadline. 10 = one shared helper polls the existing SLOT_LOCKS query with real time.sleep and a time.monotonic deadline and calls pytest.fail with a message naming the lock; 8 = same, but the failure message is generic; below 7 = a fixed sleep or a loop that can spin forever. | tests/unit/infrastructure/test_heavy_read_slot.py has one helper (for example wait_until_slot_lock_is_gone) that loops on postgres_warehouse.rows(SLOT_LOCKS) until it returns [], sleeping with time.sleep between tries.<br>The helper's loop is bounded by a time.monotonic() deadline of about 10 seconds and ends in pytest.fail(...) with a message that says the advisory lock was still held, the same shape as terminate_lock_waiter in tests/unit/infrastructure/test_warehouse_lock.py.<br>The helper never calls FakeClock.sleep or clock.on_sleep, so `grep -n "time.sleep" tests/unit/infrastructure/test_heavy_read_slot.py` shows only the helper's real sleep.<br>No bare time.sleep(<n>) stands alone as the wait anywhere in the changed tests. | first.close() followed by time.sleep(0.5) with no check: still flaky on a slow CI runner.<br>A while-loop on rows(SLOT_LOCKS) with no deadline: a real leak hangs the unit job until its timeout instead of failing with a message.<br>The helper sleeps through FakeClock, so clock.sleeps gains entries and the [POLL, POLL] assert breaks or gets 'adjusted'. | 8 |
| asserts-and-markers-unchanged | The fix removes the race without weakening any test. 10 = `git diff` on the file shows no removed or edited assert line and no new marker; 8 = same with an incidental reformat of an assert that keeps its value; below 8 = any changed expected value, skip, xfail, rerun or flaky marker. | The waiter test still ends with `assert clock.sleeps == [POLL, POLL]`, `assert aside.sleeps_inside == [True, True]` and `assert waits.count == 1`.<br>`git diff HEAD~1 -- tests/unit/infrastructure/test_heavy_read_slot.py \| grep '^-.*assert'` prints nothing.<br>`grep -nE "skip\|xfail\|flaky\|rerun\|pragma: no cover" tests/unit/infrastructure/test_heavy_read_slot.py` finds no new line.<br>`git show --stat HEAD` lists only tests/unit/infrastructure/test_heavy_read_slot.py; nothing under src/ changes.<br>The tests still take the postgres_warehouse fixture, so they fail (not skip) when ADOPS_TEST_POSTGRES_DSN is unset. | clock.sleeps assert changed to `len(clock.sleeps) >= 2` to absorb the extra poll.<br>A @pytest.mark.flaky(reruns=3) decorator added to the waiter test.<br>heavy_read_slot.py polling changed 'to make the test easier'. | 9 |
| close-then-wait-at-every-racing-point | All three tests that check the slot right after a holder closes wait for the server first. 10 = the waiter test's on_sleep callback closes then waits, the session-ends test waits right after first_connection.close(), the connects-only-when-held test waits before its final rows(SLOT_LOCKS) == [] assert, and the second-holder test is either covered or left untouched with a stated reason; 8 = the three named tests covered; below 7 = only the waiter test covered. | In the waiter test the lambda `clock.on_sleep = lambda: clock.now >= 2 * POLL and first.close()` is replaced by a function that, once clock.now >= 2 * POLL, calls first.close() and then the wait helper.<br>In test_postgres_slot_is_freed_when_its_holders_session_ends the helper is called on the line after `first_connection.close()` and before the next slot.hold.<br>In test_postgres_slot_connects_only_when_held_and_holds_a_session_lock_on_its_key the helper runs after the `with slot.hold(...)` block exits and before `assert postgres_warehouse.rows(SLOT_LOCKS) == []`.<br>The on_sleep function closes the first holder only once (a second sleep does not call close() or the helper again on an already-closed holder in a way that raises).<br>test_postgres_second_holder_is_busy_until_the_first_exits either calls the helper after the first holder exits, or the phase's ledger notes name it as a residual risk. | Only the waiter test fixed; the session-ends test keeps racing the same psycopg close and fails on CI a week later.<br>The helper is called before first.close(), so it times out at the 10 s deadline every run.<br>on_sleep calls the helper on every sleep after 2 * POLL even after the lock is free, adding needless queries but also masking a second close error. | 8 |
| repeat-run-proof | The steadiness claim rests on a repeat run a reviewer can rerun. 10 = 20 consecutive passes of the Postgres slot tests with a loop that stops on first failure, then ruff, Identifier Guard and the full unit gate at 100% green; 8 = 20 passes plus the gates but the loop would not stop on failure; below 7 = fewer than 20 runs or only the single test. | With ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres, `for i in $(seq 20); do uv run pytest tests/unit/infrastructure/test_heavy_read_slot.py -k postgres -q \|\| break; done` shows 20 passing runs and no failure.<br>`uv run ruff check` passes.<br>The full unit gate (the ci.yml unit command with 100% line and branch coverage) passes once on the commit.<br>`uv run python scripts/identifier_guard.py` passes. | Only test_postgres_waiter_polls... was looped with -k waiter, so a race in the sibling tests was never exercised.<br>20 runs done with the DSN unset, so every Postgres test errored at fixture setup and the loop was misread.<br>The loop used `; ` instead of `\|\| break`, so a failure at run 7 scrolled past unseen. | 8 |

Healer hint: If the waiter test still sees three sleeps, the helper runs before first.close() or not inside on_sleep at all; move the call to right after close() in the on_sleep function and keep all asserts as they are.
</details>

### Phase 2 — Change version and Community Source wording to 0.12.0

Technical ID: `bump-version-and-0-12-community-wording` · Release packaging and public wording · cross-cutting · small

**Goal** — src/adops/__init__.py says 0.12.0, and the public texts say Community Sources ship from 0.12.0 and describe them exactly as the code and ADR-0024 allow: `type: airbyte`, a Docker-free Airbyte registry connector or YAML manifest, an exact Connector Pin, Full Refresh only, no pii:, heavy: or Incremental, and each pin installed into its own virtual environment from PyPI on first run, never by validate or test-connection. Upgrade notes cover first-run PyPI access and the narrower Settings Marker.

**Why** — A version on PyPI can never be replaced, so the version line and public wording must be right before publishing. Community Sources (Sources read through a separately run, pinned Airbyte connector) were merged in horizon 48 but the site still says adops has no SaaS API Sources, and nothing tells upgraders that a first Community run needs PyPI access. This is one small slice across the version line and seven wording files.

**Changes**
- Set `__version__ = "0.12.0"` in src/adops/__init__.py, then run `uv sync --reinstall-package adops` so the installed metadata agrees. Edit no version tests; they read __version__.
- README.md: set line 21 to 'Status: 0.12.x'; mention Community Sources in the intro (line 11) beside the database Sources; add 'from 0.12.0' to the Community section (:325-365); add a short 'Upgrading from 0.11.0' note: the first run of each Connector Pin installs it from PyPI (the Server or runner needs PyPI access then, installs land under .adops/connectors/), and Community Source entries are left out of the Settings Marker (the adops.yaml digest whose change reruns every Pipeline), so editing them no longer forces a full rerun. State that upgrading a Project without Community Sources forces no extra full rerun (verified: settings_marker() hashes are identical under v0.11.0 and HEAD for the demo and plain template). Keep the 0.11.0 Heavy Read wording (:58-60, 439-451, 477-499) as history.
- site/index.html: rewrite the Connectors scorecard row (:131) and the compare-table Connectors row (:157) so they no longer say there are no SaaS API Sources and say Community Sources are Full Refresh only with an exact pin; change the Connectors score only if the row really changes; add a dated '<date> for 0.12' re-check line to the scorecard caption (:117-119). Leave Airbyte competitor rows and price dates alone.
- site/llms-summary.md: mirror the same change in the intro (:3-4), the re-check history (:31-36), the connectors score (:41) and 'Where adops is behind' (:44-46). Keep numbers equal in both site files. Do not create site/llms.txt; build_site.py generates it.
- GLOSSARY.md: add '(from 0.12.0)' to the Community Source (:57-59) and Connector Version Pin (:62) entries; add no new terms. ADR-0024: add a line 'Ships in 0.12.0'; leave older ADRs that mention PyAirbyte untouched.
- docs/playbooks/upgrade-a-server.md: add a 0.11.0 -> 0.12.0 note after the 0.10.0 -> 0.11.0 pre-check (:21-28): the Server container needs PyPI access on the first run of each Connector Pin, pins install under .adops/connectors/, and no full rerun is forced for Projects without Community Sources. Keep the 0.11 notes.
- Claim no more than ships: no catalog parity, no Incremental, no Docker or Java connectors, no PII rules or Heavy Approvals on Community tables, no offline first run.
- Run `uv run ruff check`, the unit gate with ADOPS_TEST_POSTGRES_DSN set, `uv run python scripts/identifier_guard.py` and `uv run python scripts/build_site.py` (link check passes, softwareVersion 0.12.0). Make one local commit on main with explicit paths, never docs/roadmaps/.tmp. Do not push.

**Files / areas**
- src/adops/__init__.py
- README.md
- site/index.html
- site/llms-summary.md
- GLOSSARY.md
- docs/adr/0024-community-sources-run-as-separate-connector-programs.md
- docs/playbooks/upgrade-a-server.md

**How to verify**
- 0.12.0 reads the same in the package, its metadata and the built site — src/adops/__init__.py contains exactly `__version__ = "0.12.0"`.
- Public wording claims exactly what Community Sources do in 0.12.0 — `grep -n "no SaaS API Sources" site/index.html site/llms-summary.md README.md` prints nothing.
- Upgraders learn about first-run PyPI access and the Settings Marker change — README.md has an 'Upgrading from 0.11.0' section naming PyPI access on first run, .adops/connectors/, and that editing Community Source entries no longer forces a full rerun.
- The two site sources agree with each other and keep scores honest — The scorecard caption in site/index.html and the re-check history in site/llms-summary.md each gain one dated entry 'for 0.12' (the execution date).

**Done when** — One local commit on main that reads 0.12.0 in the version line and describes Community Sources 'from 0.12.0' in README.md, site/index.html, site/llms-summary.md, GLOSSARY.md, ADR-0024 and the upgrade playbook, with the site build, Identifier Guard, ruff and unit gate green. Every check under *How to verify* passes its bar.

**Depends on** — Make the Heavy Read Slot waiter test steady

**Guards**
- g1: only the version line changes under src; ruff, Identifier Guard and the full unit gate with ADOPS_TEST_POSTGRES_DSN set pass before the commit.
- g2: the pre-commit Identifier Guard scans the edited README, GLOSSARY, ADR, playbook and site files; no --no-verify.
- g3: __version__ is set to 0.12.0, the value tag v0.12.0 must equal in the last phase.
- g7: nothing is pushed here, so the public site does not name 0.12.0 before the release phase; build_site.py passes locally first.
- g9: only the version line changes under src/adops/; no pragma is added.
- g13: `uv sync --reinstall-package adops` runs after the bump so tests/unit/test_package.py sees 0.12.0.
- g14: the wording quotes no banned commands and adds no Skill text.

<details><summary>Reference — rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| version-agrees-everywhere | One version string flows to every place that reports it. 10 = __version__ is 0.12.0, installed metadata agrees, the built site's softwareVersion is 0.12.0 and README says 0.12.x; 8 = all agree but the site build was not rerun after the last wording edit; below 7 = any place still says 0.11. | src/adops/__init__.py contains exactly `__version__ = "0.12.0"`.<br>After `uv sync --reinstall-package adops`, `uv run python -c "import importlib.metadata as m; print(m.version('adops'))"` prints 0.12.0 and tests/unit/test_package.py passes.<br>`uv run python scripts/build_site.py` ends with its '0 broken links' line, and the generated home page's JSON-LD has "softwareVersion": "0.12.0".<br>README.md's status line reads 'Status: 0.12.x.'<br>No test file is edited to hard-code 0.12.0. | __version__ bumped but `uv sync --reinstall-package adops` skipped, so test_version_matches_installed_distribution fails with 0.11.0 vs 0.12.0.<br>README status left at 0.11.x because the line is far from the Community section.<br>A new test asserting '0.12.0' literally, which the next release must edit. | 8 |
| claims-match-what-ships | Every new sentence about Community Sources is backed by ADR-0024 and the code. 10 = all edited files say type: airbyte, Docker-free registry connector or YAML manifest, exact pin, Full Refresh only, pii:/heavy: refused, installed from PyPI into its own virtual environment under .adops/connectors/ on first run (never by validate or test-connection), and none claims Incremental, Docker/Java connectors, catalog parity, PII rules or offline first run; 8 = all true but one file omits a limit; below 7 = any over-claim. | `grep -n "no SaaS API Sources" site/index.html site/llms-summary.md README.md` prints nothing.<br>Each of README.md, site/index.html and site/llms-summary.md that names Community Sources also says Full Refresh only and an exact pinned version.<br>`grep -niE "community.*incremental\|docker connector\|java connector\|offline" README.md site/index.html site/llms-summary.md` finds no claim that Community Sources support these.<br>The install location named in the wording is .adops/connectors/, matching CONNECTORS_FOLDER in src/adops/infrastructure/airbyte_connector.py.<br>GLOSSARY.md's Community Source and Connector Version Pin entries each carry '(from 0.12.0)' and no new glossary term is added; ADR-0024 has a 'Ships in 0.12.0' line. | The site Connectors row now says 'any Airbyte connector', implying Docker and Java connectors work.<br>README says Community Sources support pii: hashing, which ADR-0024 refuses on their tables.<br>The compare-table row is updated but the scorecard row at the top still says no SaaS API Sources. | 8 |
| upgrade-notes-are-actionable | A person upgrading a Server from 0.11.0 can act on the notes alone. 10 = README and docs/playbooks/upgrade-a-server.md both say the first run of each Connector Pin needs PyPI access from the Server or runner, installs land under .adops/connectors/, Community Source entries no longer enter the Settings Marker, and a Project without Community Sources gets no forced full rerun; 8 = all four facts in one file and the other links to it; below 7 = PyPI access missing. | README.md has an 'Upgrading from 0.11.0' section naming PyPI access on first run, .adops/connectors/, and that editing Community Source entries no longer forces a full rerun.<br>docs/playbooks/upgrade-a-server.md has a 0.11.0 to 0.12.0 note placed after the existing 0.10.0 to 0.11.0 pre-check, which stays.<br>Both notes say upgrading a Project with no Community Sources forces no extra full rerun.<br>The 0.11.0 Heavy Read wording and the 0.10.0 to 0.11.0 grep check remain in README.md and the playbook. | The note says 'needs internet' without saying it is only the first run of each pin, so operators open egress permanently.<br>The 0.11 Heavy Read pre-check is replaced instead of kept as history.<br>The note claims a full rerun happens on upgrade, contradicting the verified unchanged settings_marker() hash. | 8 |
| site-files-stay-in-step | site/index.html and site/llms-summary.md tell the same story with the same numbers. 10 = both carry a dated 0.12 re-check entry, identical Connectors scores in both, competitor rows and price dates untouched, and llms.txt only generated by build_site.py; 8 = same but the re-check entry states no reason for keeping or changing the score; below 7 = scores differ between files or site/llms.txt is committed by hand. | The scorecard caption in site/index.html and the re-check history in site/llms-summary.md each gain one dated entry 'for 0.12' (the execution date).<br>The Connectors score in the scorecard (aria-label 'N out of 5') equals the 'connectors N/5' figure in site/llms-summary.md.<br>`git diff HEAD~1 -- site/index.html` changes no Airbyte, Fivetran or other competitor cell and no price date.<br>`git show --stat HEAD` lists no site/llms.txt.<br>The commit passes the pre-commit Identifier Guard without --no-verify. | Connectors raised to 3 stars in index.html but llms-summary.md still says connectors 2/5.<br>The re-check line is added to llms-summary.md only.<br>The DIY Airbyte column is edited while rewording the adops Connectors cell. | 8 |

Healer hint: The likeliest miss is a stale 'no SaaS API Sources' or a 0.11 status in one of the three public files; grep all three for those strings and for the Connectors score before rebuilding the site.
</details>

### Phase 3 — Test and publish adops 0.12.0 to PyPI

Technical ID: `publish-adops-0-12-0` · Release pipeline (CI, tag, PyPI, GitHub Pages) · cross-cutting · medium

**Goal** — The two local commits are pushed to main after the user says yes, all 8 ci.yml runs and pages.yml pass on that exact Release Commit, and after a second yes tag v0.12.0 on it makes release.yml publish adops 0.12.0. A clean Python 3.13 install then reports 0.12.0 and validates a Project with a pinned Community Source without installing a connector.

**Why** — The publishing workflow runs no tests, so green CI on the tagged commit is the only proof before an upload that can never be replaced. The push also deploys the public site, so the user approves both the push and the tag. This proves the earlier test fix on CI as well.

**Changes**
- Read the latest ci.yml run on origin/main (9b4c94e at planning time) first; if main has moved or a job is red, diagnose before pushing.
- Run the local gates again on the second commit, then ask the user for the go-ahead, because the push makes the public site say 0.12.0. After a yes, `git push origin main`.
- Wait until all 8 ci.yml runs (unit, e2e DuckDB, e2e Postgres, connector-mysql MySQL 8.4, connector-mysql MariaDB 11.4, connector-mssql, connector-mongo, connector-community) and pages.yml are green on that exact commit; record run ids and e2e durations. One rerun of the same commit is allowed for an infrastructure timeout (for example PyPI unreachable in connector-community); a real failure is diagnosed and fixed in a new commit, and no wall-clock assert or timeout is loosened. Never tag an older commit.
- Check `git show <sha>:src/adops/__init__.py` reads 0.12.0, then ask the user once more before pushing the tag, because release.yml has no approval step. After a yes, `git tag v0.12.0 <sha>` and `git push origin v0.12.0`, and watch release.yml through its version check and publish. On an upload outage, rerun only the failed job.
- In the scratchpad, outside the repo, make a Python 3.13 venv and run `uv pip install --no-cache adops==0.12.0`. Check `adops --version` prints 0.12.0, and that `adops validate` on a small Project with a Community Source pinned to source-faker 7.2.4 succeeds and creates no .adops/connectors/ install.
- Check with curl that the live home page shows softwareVersion 0.12.0 and the Community wording, and that llms.txt has it too. Record the tag commit and run ids in state.md as part of closing the horizon, committed with explicit paths, never docs/roadmaps/.tmp.

**Files / areas**
- git main branch (push)
- git tag v0.12.0
- docs/roadmaps/agentic-dataops/state.md
- docs/roadmaps/agentic-dataops/horizons/ (horizon 49 roadmap files)

**How to verify**
- v0.12.0 sits on the exact commit whose CI and Pages runs are all green — `git rev-list -n1 v0.12.0` equals the SHA pushed to origin/main.
- The push and the tag each happen only after the user's yes — The session transcript shows the agent asking before `git push origin main` and the push command running only after the user's yes.
- A clean install from PyPI reports 0.12.0 and validates a pinned Community Source without installing it — The venv is created in the scratchpad, not inside the repo, with Python 3.13, and the install uses --no-cache.
- The live site and llms.txt show 0.12.0 and the Community wording — `curl -s https://basiliskin.github.io/agentic-data-ops/ | grep -o '"softwareVersion": *"[^"]*"'` prints 0.12.0.

**Done when** — adops 0.12.0 on PyPI, published from tag v0.12.0 on a main commit whose 8 ci.yml runs and pages.yml are all green, and confirmed by a clean Python 3.13 install that validates a pinned Community Source. Every check under *How to verify* passes its bar.

**Depends on** — Change version and Community Source wording to 0.12.0

**Guards**
- g1: the unit job must be green on the exact commit before it is tagged.
- g2: the pre-commit Identifier Guard scans the state.md record, which holds only run ids and commit ids; no --no-verify.
- g3: tag v0.12.0 equals v + __version__ on the tagged commit, checked with git show before tagging.
- g4: the user is asked before the push to main and again before the tag; release commits go straight on main.
- g5: both e2e jobs must be green within their 30 minutes on the exact commit; the limit is not changed.
- g6: all five connector runs, including connector-community and its < 11 s assert, must be green on the exact commit; at most one rerun for an infrastructure timeout.
- g7: pages.yml must be green on the same commit; the tag follows soon after, so the site names 0.12.0 only briefly before PyPI has it.
- g8: no flaky test is skipped or loosened; a red run is diagnosed, not retried until green.

**Rollback** — A published version cannot be replaced: if 0.12.0 is broken, yank it on PyPI and release 0.12.1 from a fixed, green commit. If release.yml fails before the upload, delete the remote tag and tag the fixed, green commit. If the user declines the tag after the push, the site names a version nobody can install, so agree with the user whether to revert the version and wording commit.

<details><summary>Reference — rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | minScore |
|---|---|---|---|---|
| tag-only-on-green-release-commit | The tag is placed only after every gate passed on that same SHA. 10 = `gh run list` shows all 8 ci.yml jobs and pages.yml green on the tagged SHA, the tagged __version__ is 0.12.0, and release.yml's version check and publish passed; 8 = same with one documented infrastructure rerun; below 8 = any job on a different SHA, a red job, or a loosened timeout. | `git rev-list -n1 v0.12.0` equals the SHA pushed to origin/main.<br>`gh run list --commit <sha> --workflow ci.yml` shows success, and its jobs are unit, e2e (DuckDB), e2e (Postgres), connector-mysql (mysql 8.4), connector-mysql (mariadb 11.4), connector-mssql, connector-mongo and connector-community, all green.<br>`gh run list --commit <sha> --workflow pages.yml` shows success.<br>`git show <sha>:src/adops/__init__.py` prints `__version__ = "0.12.0"`.<br>`gh run list --workflow release.yml` shows a success for v0.12.0, past the 'Tag matches package version' step.<br>ci.yml still has `timeout-minutes: 30` on e2e; no timeout or wall-clock assert is changed. | Tag pushed on the wording commit while the closure commit that followed has its own CI still running, so the tagged SHA never got a full green run.<br>connector-community rerun three times until PyPI answered, counted as green.<br>e2e timeout raised to 40 minutes to get a slow run through. | 9 |
| user-approves-push-and-tag | Both irreversible public steps are gated on an explicit user reply. 10 = the session shows a question before `git push origin main` and a separate question before `git push origin v0.12.0`, each answered yes before the command ran; below 9 = one question for both, or a command ran first. | The session transcript shows the agent asking before `git push origin main` and the push command running only after the user's yes.<br>A second, separate question precedes `git push origin v0.12.0`, asked after CI is green.<br>No `--no-verify` or force push appears in the commands run. | One question 'push and tag?' asked before CI, then the tag pushed automatically when CI went green.<br>The tag pushed first and the user asked afterwards. | 9 |
| clean-install-validates-community-source | The published wheel works for a new user. 10 = in a fresh Python 3.13 venv outside the repo, `uv pip install --no-cache adops==0.12.0` works, `adops --version` prints 0.12.0, `adops validate` passes on a Project with a source-faker 7.2.4 Community Source, and no .adops/connectors/ folder exists afterwards; 8 = same but the absence of .adops/connectors/ was not checked; below 7 = install from the local tree or cache. | The venv is created in the scratchpad, not inside the repo, with Python 3.13, and the install uses --no-cache.<br>`adops --version` prints 0.12.0.<br>`adops validate` on a Project with `type: airbyte`, `connector: source-faker`, `version: 7.2.4` exits 0.<br>`ls <project>/.adops/connectors` afterwards reports no such directory. | The check reused the repo's .venv, so it tested the working tree, not the PyPI wheel.<br>validate run on a Project with no Community Source, so the new feature was never touched.<br>PyPI's CDN still served 0.11.0 and the check silently installed it because the version was not pinned. | 8 |
| live-site-matches-release | What the Pages deploy serves matches the release. 10 = curl of the live home page finds softwareVersion 0.12.0 and the Community Source wording, and curl of llms.txt finds the Community wording and no 'no SaaS API Sources'; 8 = home page checked, llms.txt only for the version; below 7 = checked from the local build. | `curl -s https://basiliskin.github.io/agentic-data-ops/ \| grep -o '"softwareVersion": *"[^"]*"'` prints 0.12.0.<br>`curl -s https://basiliskin.github.io/agentic-data-ops/llms.txt \| grep -c 'Community'` is at least 1 and `grep 'no SaaS API Sources'` on the same output prints nothing. | Checked site/index.html in the repo instead of the deployed page, missing a stale Pages cache or a failed deploy. | 7 |

Healer hint: If any job is red or ran on a different SHA, do not tag: diagnose, fix in a new commit, wait for a full green set on that new SHA, and only then ask the user before tagging it.
</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| flaky waiter test: root cause | test_heavy_read_slot.py:318-333: on_sleep closes the holder via first.close() (psycopg connection.close() sends Terminate without waiting); the server frees the session advisory lock asynchronously, so the next pg_try_advisory_lock on the waiter can still return false and FakeClock records a third POLL ([5,5,5]). | tests/unit/infrastructure/test_heavy_read_slot.py | Test-only fix; exact asserts stay. |
| test-only fix | (A, recommended) after first.close() in on_sleep, poll postgres_warehouse.rows(SLOT_LOCKS) (test file :262-267) in real time with a time.monotonic deadline ~10 s and time.sleep 0.05 until [], pytest.fail at the deadline; mirrors terminate_lock_waiter in tests/unit/infrastructure/test_warehouse_lock.py:402-412. Real time.sleep is separate from FakeClock. (B) pg_advisory_unlock on the holder connection before close (needs connections fixture :233-245). Coverage source is only 'adops' so test-helper branches do not affect the 100% gate. | tests/unit/infrastructure/test_heavy_read_slot.py | One test + a small helper in the same file. |
| residual: sibling tests share the race | test_postgres_slot_connects_only_when_held (:270-284), test_postgres_second_holder_is_busy_until_the_first_exits (:287-297), test_postgres_slot_is_freed_when_its_holders_session_ends (:300-315) assume the lock is gone right after close; none has been seen failing. | tests/unit/infrastructure/test_heavy_read_slot.py | User chose at the preview to cover the session-ends and connects-only-when-held tests too; the second-holder test gets the same wait or its residual risk is written in the ledger notes. |
| heavy_read_slot.py | PostgresHeavyReadSlot.hold opens a dedicated autocommit connection, _acquire tries pg_try_advisory_lock(HEAVY_SLOT_KEY) then polls with step_aside; release only via connection.close(). POLL_SECONDS 5.0. | src/adops/infrastructure/heavy_read_slot.py | Product behaviour is correct; no src change. |
| version source | Only literal: src/adops/__init__.py:1 __version__ = "0.11.0"; build_site.py reads it (JSON-LD), release.yml compares it with the tag, tests/unit/test_package.py checks installed metadata. | src/adops/__init__.py | One-line bump, then uv sync before the unit gate. |
| README.md | Line 21 'Status: 0.11.x.'; Community section at 325-365 already complete (h48) but no 'from 0.12.0'; intro line 11 lists only database Sources; no 'Upgrading from 0.11.0' notes (first-run PyPI access, Settings Marker narrowing). Heavy Read 0.11.0 wording at 58-60, 439-451, 477-499 stays as history. | README.md | Status 0.12.x, 'from 0.12.0', intro mention, upgrade note. |
| site/index.html | Scorecard caption :117-119 has re-checks up to '2026-12-13 for 0.11'; Connectors scorecard row :131 says 'no SaaS API Sources' (false from 0.12.0), 2/5; compare-table Connectors row :157 '4 database Sources'. Airbyte competitor rows untouched. | site/index.html | Rewrite :131 and :157 honestly; add dated 0.12 re-check line. |
| site/llms-summary.md | Intro :3-4 lists 4 database Sources; re-check history :31-36; 'connectors 2/5' :41; 'Where adops is behind' :44-46 says no SaaS API Sources. | site/llms-summary.md | Mirror index.html. |
| site llms.txt | Generated into _site/ by scripts/build_site.py:344-360 from llms-summary.md, playbooks, GLOSSARY, ADRs; no source file. | scripts/build_site.py | Do not list site/llms.txt. |
| GLOSSARY.md | Community Source entry :57-59, Connector Version Pin :62; no 'from 0.12.0'. Heavy Read terms carry 'from 0.11.0'. | GLOSSARY.md | Add '(from 0.12.0)'; no new terms. |
| ADR-0024 | No status/version line; content already matches the shipped behaviour incl. Settings Marker exclusion and first-run PyPI need. | docs/adr/0024-community-sources-run-as-separate-connector-programs.md | Add 'Ships in 0.12.0'; older ADRs untouched. |
| docs/playbooks/upgrade-a-server.md | Pre-check for 0.10.0->0.11.0 at :21-28; nothing about 0.12.0, Community first-run PyPI from the Server container, .adops/connectors. | docs/playbooks/upgrade-a-server.md | Add a 0.11.0->0.12.0 note; keep 0.11 notes. |
| needs: Settings Marker unchanged on upgrade for Projects without Community Sources | present (verified by orchestrator 2026-12-14): settings_marker() for the demo and plain template adops.yaml gives identical hashes for every Environment under v0.11.0 and HEAD; upgrading a Project without Community Sources does not force a full rerun. | src/adops/domain/deploy_rerun.py | Upgrade note may say no extra rerun for Projects without Community Sources. |
| needs: local Postgres | present: container adops-test-pg on localhost:55432; export ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres. | tests/unit/conftest.py | 20-run loop and unit gate can run locally. |
| ci.yml | 6 job keys expand to 8 runs: unit, e2e x2 (DuckDB, Postgres; 30 min), connector-mysql x2 (mysql 8.4, mariadb 11.4), connector-mssql, connector-mongo, connector-community (15 min, needs PyPI). pages.yml deploys site on push to main before any tag. release.yml on v* checks tag==v+__version__ then uv build/publish, no tests. | .github/workflows/ci.yml | List the 8 runs by name; no ci.yml change expected. |
| horizon 47 template | 3 phases: product fix -> bump-version-and-0-11-wording (cross-cutting small) -> publish-adops-0-11-0 (push after yes, all CI + pages on that SHA, tag after second yes, release.yml, clean 3.13 install, compensation: yank+patch if broken, delete remote tag if release.yml fails before upload, agree revert if tag declined). | docs/roadmaps/agentic-dataops/horizons/horizon-47-ship-0-11-release-roadmap.json | Same 3-phase shape. |

## Repo guards this plan works under

| Id | Enforces | When | Source | Phases |
|---|---|---|---|---|
| g1 | uv sync --locked, ruff, Identifier Guard, unit tests with 100% branch coverage on Postgres 17 | on pull request / push to main | .github/workflows/ci.yml (unit) | 1, 2, 3 |
| g2 | Identifier Guard on staged docs/**, *.md, site/** | pre-commit | .githooks/pre-commit | 2, 3 |
| g3 | tag == v+__version__; publishes to PyPI at once, no tests | on tag v* | .github/workflows/release.yml | 2, 3 |
| g4 | ask before push to main and again before the tag; release commits straight on main | before git push to main / before git tag | decisions.md h47 | 3 |
| g5 | Docker demo e2e within 30 min each | on pull request / push to main | ci.yml e2e x2 | 3 |
| g6 | real-service connector suites incl. connector-community (< 11 s unreachable assert) | on pull request / push to main | ci.yml connector jobs x5 | 3 |
| g7 | site deploys on every push to main, before any tag | push to main | pages.yml | 2, 3 |
| g8 | no skip/xfail of a flaky test; prove by repeated local passes then CI green before the tag | when fixing a flaky test | decisions.md h39/h45 | 1, 3 |
| g9 | no pragma: no cover except TYPE_CHECKING | always | decisions.md h1 | 1, 2 |
| g10 | Postgres/connector fixtures fail, never skip, without DSN | on test run | decisions.md h5 | 1 |
| g11 | domain/application import no framework | on unit test run | test_application_purity.py | all (repo-wide) |
| g12 | E,F,W,I,B,UP, line 100 | on lint (CI unit job) | pyproject ruff | 1 |
| g13 | __version__ == installed metadata | on unit test run | tests/unit/test_package.py | 2 |
| g14 | Skills never quote banned commands | on Skill edits | decisions.md h15 | 2 |

## Out of Scope
- Loosening the seven h45 wall-clock asserts — out of scope by user choice or release-only horizon
- Changing the community elapsed < 11 assert or job timeout — out of scope by user choice or release-only horizon
- Production change to PostgresHeavyReadSlot — out of scope by user choice or release-only horizon
- New Community Source features (Incremental, pii/heavy, Docker/Java, offline cache, PK retype guidance) — out of scope by user choice or release-only horizon
- Rewriting older ADRs that mention PyAirbyte — out of scope by user choice or release-only horizon
- AWS Server trial or Community run on the clean install — out of scope by user choice or release-only horizon
- A PR or branch for the release — out of scope by user choice or release-only horizon
- Refreshing the stale next-horizon-brief.md — out of scope by user choice or release-only horizon
- Competitor price refreshes beyond the dated re-check line — out of scope by user choice or release-only horizon

## Success Criteria
- (1) One local commit on main changes only tests/unit/infrastructure/test_heavy_read_slot.py: one shared wait-until-the-lock-is-gone helper is used by the waiter test (test_postgres_waiter_polls_inside_step_aside_and_takes_the_slot_once_freed, :318-333) and the two sibling Postgres slot tests that check right after a close (user choice at the preview), so no result depends on when Postgres drops the advisory lock after psycopg closes. Every assert is unchanged (the waiter test still asserts clock.sleeps == [POLL, POLL], aside.sleeps_inside == [True, True], waits.count == 1); no skip/xfail/retry/looser assertion; no src/ change. The Postgres slot tests (-k postgres) pass 20 times in a row locally with ADOPS_TEST_POSTGRES_DSN set; full unit gate stays 100% line+branch. (2) One local commit on main sets __version__ = "0.12.0" and in the same commit README.md (Status 0.12.x), site/index.html (Connectors row, re-dated scorecard line), site/llms-summary.md, GLOSSARY.md, ADR-0024 and docs/playbooks/upgrade-a-server.md describe Community Sources exactly as code and ADR-0024 allow (type: airbyte, Docker-free registry connector or YAML manifest, exact pin, Full Refresh only, no pii:/heavy:/Incremental, per-pin venv installed from PyPI on first run never by validate/test-connection, 'from 0.12.0'); upgrade notes cover Settings Marker narrowing and first-run PyPI access. build_site.py, Identifier Guard, ruff, unit gate pass. (3) After the user's yes, push to main; all 8 ci.yml jobs and pages.yml green on that exact Release Commit. (4) After a second yes, tag v0.12.0 on that commit; release.yml passes its version check and publishes. (5) Clean Python 3.13 venv: pip install adops==0.12.0, adops --version = 0.12.0, adops validate on a Project with a pinned Community Source succeeds without installing a connector; live site shows 0.12.0 Community wording.
- Make the Heavy Read Slot waiter test steady: One local commit on main that changes only tests/unit/infrastructure/test_heavy_read_slot.py: a wait-until-the-lock-is-gone helper used by the waiter test and the two sibling Postgres slot tests that check right after a close, every assert unchanged, the Postgres slot tests passing 20 times in a row locally, and the full unit gate green at 100% line and branch coverage.
- Change version and Community Source wording to 0.12.0: One local commit on main that reads 0.12.0 in the version line and describes Community Sources 'from 0.12.0' in README.md, site/index.html, site/llms-summary.md, GLOSSARY.md, ADR-0024 and the upgrade playbook, with the site build, Identifier Guard, ruff and unit gate green.
- Test and publish adops 0.12.0 to PyPI: adops 0.12.0 on PyPI, published from tag v0.12.0 on a main commit whose 8 ci.yml runs and pages.yml are all green, and confirmed by a clean Python 3.13 install that validates a pinned Community Source.

## Candid Review

Verdict: **Go**. No size checks apply (nothing accumulates). Biggest worry: sibling Postgres slot tests shared the close-then-check race and could redden CI on the Release Commit — resolved at the preview by the user's choice to cover them in phase 1.

## Alignment Preview

Accepted on the first preview. One scope change: the user chose to extend phase 1 to the two sibling tests (candid review's cheapest fix). No redirect rounds.

## Quality Gate

Lite path, one critic pass. 1 major (success-coverage: success definition and assumptions still said only the waiter test changed) — healed in place by the orchestrator (wording only, no scope change). 0 blockers raised, none discarded. Minor notes applied: discovery implication updated, second-holder test handling made explicit with a rubric bullet, phase 2 input names the test-fix commit, deferred entries carry a reason. Verification call: not needed. Verdict: passed after heal.

## Cost

Agent calls: 7 of the 7–9 lite budget (memory brief, Stage 1, Discovery, Stage 3, candid review, Stage 4, critic). No healer call — the one major was a wording fix applied directly.

## Full analysis

Domain shape: **technical** — Release machinery: a test-timing fix, version bump with public wording, CI gating, tag and PyPI publish; no new domain rule.

| Term | Meaning |
|---|---|
| Release Commit | The exact main commit with 0.12.0, all 8 ci.yml jobs and pages.yml green, tagged v0.12.0. |
| Community Source | A type: airbyte Source read through a Docker-free exact-pinned Airbyte connector run as a separate program; new in 0.12.0. |
| Connector Pin | The exact version a Community Source must name; each pin installs under .adops/connectors/ on first run. |
| Heavy Read Slot | The one-heavy-read-at-a-time lock (Postgres advisory lock) whose waiter test is fixed here. |
| Wall-clock Assert | A test assertion on real elapsed time; the h45 seven and the community < 11 s one stay unchanged. |
| Settings Marker | The adops.yaml digest whose change reruns every Pipeline on deploy; since h48 it leaves out Community Source entries. |

**Assumptions**
- confirmed: the Heavy Read Slot waiter test and the two sibling Postgres slot tests that check right after a close get the wait helper (user choice at the preview); h45 wall-clock asserts and the community < 11 s assert stay
- 20-in-a-row runs the Postgres slot tests of that file (-k postgres) via a shell loop that stops at the first failure, then the full unit gate once
- confirmed: proof bar = 0.11.0's (20 local passes, all 8 ci.yml jobs + pages green on the tagged SHA, publish, clean 3.13 install with Community validate)
- origin/main at 9b4c94e, clean; PyPI serves 0.11.0
- The flake is test timing, not a product bug; fix in the test (wait bounded real time until the holder's advisory lock leaves pg_locks, or close the holder earlier); exact [POLL, POLL] kept
- ci.yml has 8 jobs now (connector-community added in h48)
- Community validate in the clean install needs no network (connectors install on first run only); a source-faker 7.2.4 pin project suffices
- One rerun of the same commit allowed for an infrastructure timeout; real failures are diagnosed, no other test loosened
- Release commits straight on main with explicit paths; ask before push and before tag
- Scorecard rows re-checked for 0.12 with a dated line; scores change only if Community Sources really change a row (Connectors)

**Risks**
- Public wording overclaims Community Sources (catalog parity, Incremental, Docker/Java, PII/heavy on Community tables, offline first run)
- The flaky-test fix could mask a real defect (loosened assert, sleep retry, src change)
- Another wall-clock assert flakes on the Release Commit; rerun same commit then diagnose, never loosen in this horizon
- connector-community CI depends on PyPI reachability
- Upgrade surprise: first Community run needs PyPI; Settings Marker narrowing changes reruns; both must be in the upgrade playbook
- Tag lands on an unproven commit or version mismatch; PyPI versions cannot be republished
- Stale history: decisions.md horizon 1 PyAirbyte line and ADRs 0004/0012 superseded by h48 + ADR-0024; wording follows ADR-0024
