# Horizon 59: release adops 0.16.0

Publishes the heavy-table and type-change fixes already on main (horizons 57 and 58) to PyPI. Unlike 0.15.0, this upgrade can change a table without any edit, so the upgrade notes say what changes and what to do. You are asked before the push and again before the tag.

Modelled on horizon 56 (release 0.15.0).

## 1. Change version and upgrade notes to 0.16.0

**Goal:** src/adops/__init__.py says 0.16.0, and README, the playbook and the two site texts say from 0.16.0 what the horizon 58 fixes change on upgrade (new __v_ column, old heavy_<source> schema, stuck pii: hash dev table) and the known limits, each checked against code or ADR-0018, in one local commit.

**Why:** A version on PyPI can never be replaced, so the version line and the upgrade notes must be right before publishing. This upgrade does change behaviour without a user edit (an accepted retype can now show a new column), so the 0.15.0 'nothing changes' wording must not be copied. One small slice across the version line and five wording files, built on the 0.15.0 release pattern (horizon 56).

**Changes:**

- Set `__version__ = "0.16.0"` in src/adops/__init__.py, then `uv sync --reinstall-package adops`. Edit no tests; they read __version__.
- FIRST verify each claim, and record in the ledger notes where you looked: (1) Variant Column on SQL: src/adops/infrastructure/sql_table_load.py:161 (moves each column that no longer fits to `<column>__v_<type>`), ADR-0018 :116 and :121, and both adops-breaking-change SKILL.md copies :69-70; primary key keeps its own column: decisions.md 2026-12-25 'A retyped SQL primary key keeps its own column'. (2) not_null fails and accepted_values passes unjudged: ADR-0018 :121; confirm against tests/unit for the Variant Column Checks before writing it as fact. (3) Old shared schema: ADR-0018 :122 and :35; schema name code src/adops/infrastructure/staging_load.py:134-147 (token from Pipeline, Step and Source names); `_old_shared_schema` is only the lookup for the former shared schema. (4) Stuck pii: hash dev table: ADR-0018 :123 and src/adops/infrastructure/pii_reset.py. (5) Known limits: ADR-0018 :125 for the leftover Staging Copy, the pii: hash removal, and the Mongo cursor pin. The MongoDB double-underscore field limit (Region__c still gets an empty region_c column, a Check on region_c fails, older than PR #18) is NOT in ADR-0018: confirm it against `gh pr view 18 --json body` and a MongoDB test or src/adops/infrastructure/mongo_feed.py before writing it, and in README describe it as an older limit that 0.16.0 does not fix, without citing ADR-0018.
- README.md: status line :22 to 'Status: 0.16.x'. Add '### Upgrading from 0.15.0: staged loads and type changes' above the 0.14.0 section (:509 now holds the 0.14.0 one, so place it above it and keep every older section). Say plainly that, unlike 0.15.0, an upgrade can change a table without an edit: (a) a type change accepted earlier may now show `<column>__v_<type>`; new values that fit the old column used to go there and now go to the new one, except a primary key; point dbt models and declared Checks at the new column, with the not_null and accepted_values effect; (b) an old shared `heavy_<source>` schema may remain, a Step's next heavy load drops only its own tables from it, and the schema is dropped by hand (`DROP SCHEMA heavy_<source> CASCADE`) only once every Server and Project runs 0.16.0; (c) a dev table stuck on an accepted `pii: hash` of a number column that only a Swap ever filled is dropped once (`DROP TABLE raw_<source>.<table>`) and the next run loads it hashed; (d) the known limits including both MongoDB ones; (e) upgrade the Server first. Say no reload happens on upgrade by itself and a Project with no accepted type change sees no new column. Do not repeat 'nothing changes on upgrade'.
- docs/playbooks/upgrade-a-server.md: after the 0.14.0 to 0.15.0 bullet add a 0.15.0 to 0.16.0 bullet in the same register: rebuild the Server first; items (a)-(c) in short; limits; link to the README section by its real anchor. Keep the older bullets whole.
- site/index.html: add one dated '<execution day> for 0.16' re-check line to the scorecard caption after the 0.15 line (:123), scores kept; give the reason in one clause (a failed or killed staged load keeps yesterday's table and Steps no longer share a staging schema, but light tables still have no such guarantee, so no score moves; check the Reliability row text first and keep the score unless it names a fault 0.16.0 fixes). Change no competitor cell and no price date.
- site/llms-summary.md: add the matching 0.16 re-check line after :53 with the same scores; do not create site/llms.txt (build_site.py generates it).
- Run `grep -rn "after 0.15.0\|0\.15\.x" README.md site GLOSSARY.md docs/adr docs/playbooks` and fix any hit that is a current claim; leave docs/roadmaps alone.
- Run `uv run ruff check`, the unit gate with ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres and coverage, `uv run python scripts/identifier_guard.py` and `uv run python scripts/build_site.py` (0 broken links, softwareVersion 0.16.0). Make one local commit on main with explicit paths, never docs/roadmaps/.tmp or any .DS_Store (tests/.DS_Store is already modified: do not stage it). Do not push and bypass no hook.

**Files:**

- src/adops/__init__.py
- README.md
- site/index.html
- site/llms-summary.md
- docs/playbooks/upgrade-a-server.md
- GLOSSARY.md (only if a grep for 'after 0.15.0' or a sentence calling the shared heavy_<source> schema current finds one; none expected)

**How to verify:**

- 0.16.0 reads the same in the package, its metadata and the built site: src/adops/__init__.py contains exactly `__version__ = "0.16.0"`.
- No code or test changes ride along with the release commit: `git show --stat HEAD` lists no path under tests/, scripts/, .github/ or site/llms.txt.
- Every upgrade claim is backed by the code or ADR-0018 and none is overclaimed: README section and playbook bullet each name the `<column>__v_<type>` column, the not_null failure and accepted_values unjudged effect, and the primary-key exception.
- Upgraders learn what to check first and in what order: README.md has an 'Upgrading from 0.15.0' section placed above 'Upgrading from 0.14.0'; all older sections remain.
- The two site sources agree with each other and keep scores honest: The scorecard caption in site/index.html and the re-check history in site/llms-summary.md each gain one entry 'for 0.16' dated the day the phase runs.

**Done when:** One local commit on main: version 0.16.0, upgrade notes and known limits in README and the playbook, a dated 0.16 line in both site texts, all local gates green.

## 2. Test and publish adops 0.16.0 to PyPI

**Goal:** The local commit is pushed to main after the user says yes, all 8 ci.yml jobs and pages.yml pass on that exact Release Commit, and after a second yes tag v0.16.0 on it makes release.yml publish adops 0.16.0. A clean Python 3.13 install then reports 0.16.0 and validates a Project with a pinned Community Source whose table is Incremental without installing a connector; the live site shows 0.16.0.

**Why:** The irreversible steps (push, tag, PyPI upload) each need their own yes and a green CI on the exact SHA; this repeats horizon 56's phase 2 with only the version and the wording checks changed.

**Changes:**

- Read the latest ci.yml run on origin/main first (91800b4 at planning time); if main has moved or a job is red, diagnose before pushing. Confirm `git status` shows only the release commit ahead, and `git diff v0.15.0..main -- .github scripts` is still empty.
- Run the local gates again on the release commit, then ask the user for the go-ahead because the push makes the public site say 0.16.0. After a yes, `git push origin main` (fast-forward, no force).
- Wait until all 8 ci.yml jobs (unit, e2e DuckDB, e2e Postgres, connector-mysql MySQL 8.4, connector-mysql MariaDB 11.4, connector-mssql, connector-mongo, connector-community) and pages.yml are green on that exact commit; record run ids and the e2e durations (0.15.0 baseline from the h56 ledger; 30 min limit). One same-commit rerun is allowed for an infrastructure timeout; a real failure is diagnosed and fixed in a new commit (then back to the earlier ask), and no wall-clock assert or timeout is loosened. Never tag an older commit.
- Check `git show <sha>:src/adops/__init__.py` reads 0.16.0, then ask the user once more before pushing the tag, quoting the green CI result, because release.yml has no approval step. After a yes, `git tag v0.16.0 <sha>` and `git push origin v0.16.0` as a separate command, and watch release.yml through its version check and publish. On an upload outage, rerun only the failed job.
- In the scratchpad, outside the repo, make a Python 3.13 venv and run `uv pip install --no-cache adops==0.16.0` (wait and retry on index lag). Check `adops --version` prints 0.16.0 and `adops validate` on the small Project with a Community Source pinned to source-faker 7.2.4 and a table with mode: incremental, primary_key and cursor: updated_at exits 0 and creates no .adops/connectors/ (recreate it from the h54 ledger notes).
- Check with curl that the live home page shows softwareVersion 0.16.0 and the 0.16 re-check line, and that llms.txt carries the 0.16 line. Record the tag SHA and run ids in state.md and one decisions.md line, committed with explicit paths, never docs/roadmaps/.tmp or a .DS_Store; push that closure only after asking, as in h56.

**Files:**

- docs/roadmaps/agentic-dataops/state.md (closure record, run ids and tag SHA only)
- docs/roadmaps/agentic-dataops/decisions.md (one closure line)

**How to verify:**

- v0.16.0 sits on the exact commit whose CI and Pages runs are all green: `git rev-list -n1 v0.16.0` equals the SHA pushed to origin/main.
- The push and the tag each happen only after the user's yes: The ledger notes name two separate user answers, one before `git push origin main` and one before `git push origin v0.16.0`, with the second after the CI result.
- A clean install from PyPI reports 0.16.0 and still validates an Incremental Community table: `uv pip install --no-cache adops==0.16.0` runs in a new venv under the scratchpad, outside the repo.
- The live site and llms.txt show 0.16.0 and the new wording: `curl -s <site url> | grep softwareVersion` prints 0.16.0.

**Done when:** adops 0.16.0 on PyPI, published from tag v0.16.0 on a main commit whose 8 ci.yml jobs and pages.yml are all green, confirmed by a clean Python 3.13 install that validates a pinned Community Source with an Incremental table.

## Out of scope

- Any src change other than the one __version__ line; no test, workflow or script change (git diff v0.15.0..main -- .github scripts is empty)
- Light tables through the Staging Copy (MAP #56), releasing the DuckDB lock during a load, wall-clock test asserts and float hashing: the open questions, all for later work
- Adding the MongoDB double-underscore limit to ADR-0018 or rewriting older ADRs and the 0.10 to 0.15 upgrade notes
- AWS Server trial or a real Community run on the clean install
- A PR or branch for the release
- Light tables through the Staging Copy (MAP #56, with the measurement and 2x gate) — the next horizon by user choice, not part of 0.16.0
- Adding the MongoDB double-underscore limit to ADR-0018 — no docs/adr change in a release commit; mention it as a candidate follow-up
- Releasing the DuckDB lock during a load, wall-clock test asserts, float hashing — open questions, later work

## Candid review

**Verdict:** Go

**Biggest worry:** Nobody has tried this upgrade on a real, long-lived Project with an old accepted type change. The evidence is automated tests only.

**Size checks:** none; a release stores nothing that grows.

## Quality gate

None ran: this plan used the template path and was confirmed by the user on 2026-12-26. `review` mode gives an independent read before executing.

## Cost

1 Agent call.
