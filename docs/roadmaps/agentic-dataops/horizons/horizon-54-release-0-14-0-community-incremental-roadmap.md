# Horizon 54 — Ship adops 0.14.0 (Community Incremental + key-retype reload)

Publishes everything merged since 0.13.0: horizon 52 (an accepted Community primary-key retype reloads the table), PR #14 (Skill wording on the two no-reload cases) and horizon 53 (Community Incremental Syncs from the connector's own Connector Bookmark, single date/datetime backfill). The version and public wording change first in one local commit; the push and the tag each wait for the user's yes, and the tag goes only on a commit whose CI is all green.

Modelled on horizon 51 (release 0.13.0), planned with `plan --like 51`.

## 1. Change version and Community wording to 0.14.0

**Goal:** src/adops/__init__.py says 0.14.0, and README, the two site texts, GLOSSARY, ADR-0024, ADR-0018 and the upgrade playbook say from 0.14.0 that Community tables can be Incremental (connector's own Connector Bookmark, replace then merge, single date/datetime backfill only) and that an accepted primary-key retype reloads the table, exactly as the code and the horizon 52/53 decisions allow, with upgrade notes that give the upgrade order.

**Why:** A version on PyPI can never be replaced, so the version line and public wording must be right before publishing. Horizons 52 and 53 merged Community Incremental and the key-retype reload, but README:362 and the site still say Community tables are Full Refresh only, and the docs say 'after 0.13.0'. This is one small slice across the version line and eight wording files, built on the 0.13.0 release pattern.

**Changes:**
- Set `__version__ = "0.14.0"` in src/adops/__init__.py, then run `uv sync --reinstall-package adops` so the installed metadata agrees. Edit no version tests; they read __version__.
- README.md: change the status line (:22) to 'Status: 0.14.x'; rewrite :362 so Community tables refuse heavy:, the MongoDB settings and skipping cursor_field_present but accept `mode: incremental` with `cursor:` from 0.14.0 (and still refuse a cursor on Full Refresh); add one short paragraph on Community Incremental (connector's own bookmark, first run replaces, then merge by primary key, backfill --from only for a one-value date or datetime bookmark, other shapes refused before reading, never judged as Heavy Reads) and one on the accepted-primary-key-retype reload, tagged '(from 0.14.0)'; add an 'Upgrading from 0.13.0' section above the 0.12.0 one, keeping the older sections. It states: upgrade the Server first (rebuild per the playbook), then add mode: incremental and cursor: in a PR; nothing reloads on upgrade; the first Incremental run of a table loaded Full Refresh replaces it then merges; a reload (pii/redaction change, accepted key retype, Warehouse switch) clears the bookmark and the next run reads the whole stream with no heavy: approval, and a failed reload leaves the table missing until the next good run; a key retype is applied via adops accept-schema in dev and via the accepted-change record in stage, prod and Branch; two retype cases get no reload (take their exact wording from the adops-breaking-change Skill and ADR-0024).
- site/index.html: add a dated '2026-12-21 for 0.14' re-check line to the scorecard caption (:117-121) keeping the scores unless a row really changes, with the reason; change the Connectors row (:159) from 'Full Refresh only' to say Community tables are Full Refresh or Incremental (from 0.14.0) and take pii:; change no competitor cell and no price date.
- site/llms-summary.md: fix the 'still Full Refresh only' lines near :47 and :57 the same way, add the matching 0.14 re-check line and mirror the scores of index.html; do not create site/llms.txt (build_site.py generates it).
- GLOSSARY.md: change 'after 0.13.0' to 'from 0.14.0' in the Community Source entry (:58) and the Connector Bookmark entry (:70); add no new term. ADR-0024: change 'after 0.13.0' on :3 to 'from 0.14.0' (keep 'Ships in 0.12.0' and 'take pii: from 0.13.0'). ADR-0018 :17: change 'after 0.13.0' to 'from 0.14.0'. Run `grep -rn "after 0.13.0" GLOSSARY.md docs README.md site` afterwards and leave docs/roadmaps alone.
- docs/playbooks/upgrade-a-server.md: after the 0.12.0 to 0.13.0 bullet add a 0.13.0 to 0.14.0 bullet: nothing to fix first; mode: incremental and cursor: lines on Community tables and any key-retype record are added after the rebuild, in a PR; the first run after a retype drops and reloads that table. Keep the older notes.
- Claim no more than ships: no heavy: on Community tables, no nested-field pii:, no catalog parity, no Docker or Java connectors, no backfill of a number, multi-value, GLOBAL or LEGACY bookmark.
- Run `uv run ruff check`, the unit gate with ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres, `uv run python scripts/identifier_guard.py` and `uv run python scripts/build_site.py` (0 broken links, softwareVersion 0.14.0). Make one local commit on main with explicit paths, never docs/roadmaps/.tmp. Do not push.

**Files:** `src/adops/__init__.py`, `README.md`, `site/index.html`, `site/llms-summary.md`, `GLOSSARY.md`, `docs/adr/0024-community-sources-run-as-separate-connector-programs.md`, `docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md`, `docs/playbooks/upgrade-a-server.md`

**How to verify:**
- 0.14.0 reads the same in the package, its metadata and the built site (min 8): src/adops/__init__.py contains exactly `__version__ = "0.14.0"`.
- No code or test changes ride along with the release commit (min 9): `git show --stat HEAD` lists no path under tests/, scripts/, .github/ or site/llms.txt.
- Public wording claims exactly what Community Incremental and the retype reload do in 0.14.0 (min 8): `grep -rn "after 0.13.0" GLOSSARY.md README.md docs site` prints nothing outside docs/roadmaps.
- Upgraders learn the order: rebuild first, then add mode: incremental or retype records (min 8): README.md has an 'Upgrading from 0.13.0' section placed above 'Upgrading from 0.12.0'; the older sections remain.
- The two site sources agree with each other and keep scores honest (min 8): The scorecard caption in site/index.html and the re-check history in site/llms-summary.md each gain one dated entry 'for 0.14'.

**Done when:** One local commit on main: version 0.14.0, Community Incremental and key-retype wording and upgrade notes in eight files, all local gates green.

## 2. Test and publish adops 0.14.0 to PyPI

**Goal:** The local commit is pushed to main after the user says yes, all 8 ci.yml jobs and pages.yml pass on that exact Release Commit, and after a second yes tag v0.14.0 on it makes release.yml publish adops 0.14.0. A clean Python 3.13 install then reports 0.14.0 and validates a Project with a pinned Community Source whose table is Incremental without installing a connector.

**Why:** The publishing workflow runs no tests, so green CI on the tagged commit is the only proof before an upload that can never be replaced. The push also deploys the public site, so the user approves both the push and the tag. This is one small slice across git, CI and PyPI, built on the 0.13.0 publish pattern.

**Changes:**
- Read the latest ci.yml run on origin/main (the h53 merge 8ff5a97 at planning time) first; if main has moved or a job is red, diagnose before pushing.
- Run the local gates again on the release commit, then ask the user for the go-ahead because the push makes the public site say 0.14.0. After a yes, `git push origin main`.
- Wait until all 8 ci.yml runs (unit, e2e DuckDB, e2e Postgres, connector-mysql MySQL 8.4, connector-mysql MariaDB 11.4, connector-mssql, connector-mongo, connector-community) and pages.yml are green on that exact commit; record run ids, e2e durations (0.13.0: 17m02s, 17m01s of 30) and the connector-community duration (0.13.0: 2m41s of 15). One rerun of the same commit is allowed for an infrastructure timeout (for example PyPI unreachable); a real failure is diagnosed and fixed in a new commit, and no wall-clock assert or timeout is loosened. Never tag an older commit.
- Check `git show <sha>:src/adops/__init__.py` reads 0.14.0, then ask the user once more before pushing the tag, because release.yml has no approval step. After a yes, `git tag v0.14.0 <sha>` and `git push origin v0.14.0`, and watch release.yml through its version check and publish. On an upload outage, rerun only the failed job.
- In the scratchpad, outside the repo, make a Python 3.13 venv and run `uv pip install --no-cache adops==0.14.0`. Check `adops --version` prints 0.14.0, and that `adops validate` on a small Project with a Community Source pinned to source-faker 7.2.4 and a table with mode: incremental and cursor: succeeds and creates no .adops/connectors/ install; also check 0.13.0 refuses the same Project.
- Check with curl that the live home page shows softwareVersion 0.14.0 and the Community Incremental wording, and that llms.txt has it too and no longer says Community tables are Full Refresh only. Record the tag commit and run ids in state.md and one decisions.md line as part of closing the horizon, committed with explicit paths, never docs/roadmaps/.tmp.

**Files:** `git main branch (push)`, `git tag v0.14.0`, `docs/roadmaps/agentic-dataops/state.md`, `docs/roadmaps/agentic-dataops/decisions.md`, `docs/roadmaps/agentic-dataops/horizons/ (the release horizon roadmap files)`

**How to verify:**
- v0.14.0 sits on the exact commit whose CI and Pages runs are all green (min 9): `git rev-list -n1 v0.14.0` equals the SHA pushed to origin/main.
- The push and the tag each happen only after the user's yes (min 9): The ledger notes name two separate user answers, one before `git push origin main` and one before `git push origin v0.14.0`, with the second after the CI result.
- A clean install from PyPI reports 0.14.0 and validates an Incremental Community table (min 8): `uv pip install --no-cache adops==0.14.0` runs in a new venv under the scratchpad, outside the repo.
- The live site and llms.txt show 0.14.0 and the Community Incremental wording (min 8): `curl -s <site url> | grep softwareVersion` prints 0.14.0.

**Done when:** adops 0.14.0 on PyPI, published from tag v0.14.0 on a main commit whose 8 ci.yml runs and pages.yml are all green, confirmed by a clean Python 3.13 install that validates a pinned Community Source with an Incremental table.

## Out of scope

- Any new feature or src change other than the one __version__ line
- A test-fix phase: no known flaky test needs fixing now
- heavy: on Community tables, nested-field pii:, equal float/decimal hashes (recorded as known limits only)
- Loosening any wall-clock assert or CI timeout
- AWS Server trial or a real Community run on the clean install
- A PR or branch for the release
- Rewriting older ADRs or the 0.11/0.12/0.13 upgrade notes
- Test-fix phase for a flaky test — none is known now, so none is invented
- Any feature or src change for Community tables (heavy:, nested-field pii:, backfill of a non-date bookmark) — no new feature work in this release
- Older open questions h37-h50 (heavy reads, Mongo batching, wall-clock asserts, float hashing) — not in scope for a release round

## Candid review

Verdict: **Go**. Biggest worry: h51 graded claims-match 8 and needed a follow-up commit because README/playbook said any new pii: line reloads while keep does not (ledger 7c2e0c1); the h53 reload and backfill rules could be over-generalised the same way.

Size checks: none (nothing stored or accumulated).

## Quality gate

None ran: template path (`plan --like 51`), confirmed by the user on 2026-12-21. REVIEW mode is available for an independent read before executing.

## Cost

1 Agent call (template-horizon).
