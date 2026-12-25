# Horizon 56 — Release adops 0.15.0 (Warehouse Switch heavy reads)

Ships horizon 55 as adops 0.15.0: after a Warehouse Switch, SQL and MongoDB tables read whole are Heavy Reads with the reason "reloaded whole because the Warehouse changed". One commit sets the version and the public wording and upgrade notes; then, after the user's yes before the push and again before the tag, CI-gated tag and PyPI publish.

Modelled on horizon 54 (release 0.14.0) via `plan --like 54`.

## 1. Change version and Warehouse Switch wording to 0.15.0

- **Goal:** src/adops/__init__.py says 0.15.0, and README, the two site texts and the upgrade playbook say from 0.15.0 that a Warehouse Switch reload of a SQL or MongoDB table read whole is judged as a Heavy Read with the reason 'reloaded whole because the Warehouse changed' (Step note, Heavy Read Stop in dev and other Environments, Server Heavy Read Alert in stage and prod), Community tables stay unjudged, with upgrade notes giving the dev fix, and the 'still Full Refresh only' wording in the dated 0.12/0.13 site history is made past-tense.
- **Why:** A version on PyPI can never be replaced, so the version line and public wording must be right before publishing. Horizon 55 merged the Warehouse Switch reason but README and the site still say 0.14.x and never mention that a dev run can now be refused after a switch. This is one small slice across the version line and five wording files, built on the 0.14.0 release pattern (horizon 54).
- **Changes:**
  - Set `__version__ = "0.15.0"` in src/adops/__init__.py, then run `uv sync --reinstall-package adops` so the installed metadata agrees. Edit no version tests; they read __version__.
  - README.md: change the status line (:22) to 'Status: 0.15.x'. Add an '### Upgrading from 0.14.0: Warehouse Switch reloads count as Heavy Reads' section above the 0.13.0 one (:509), keeping older sections. It says: upgrade the Server first (rebuild per the playbook); nothing reloads and nothing changes on upgrade unless an Environment's warehouse: block is edited; after a Warehouse Switch (for example Postgres to DuckDB) each SQL or MongoDB table read whole (Full Refresh, or Incremental with no saved cursor) is a Heavy Read with the reason 'reloaded whole because the Warehouse changed'; in dev, a Branch Environment or any other name an unapproved or stale one is a Heavy Read Stop shown in the Step note with the heavy: line to paste, the fix being the same heavy: approval in the Pipeline YAML through a pull request as for any Heavy Read; in stage and prod the run goes on and the Server sends a Heavy Read Alert before the read; explicit pii/redaction/key-retype reasons win and a backfill stays a backfill; Community tables stay unjudged and need no approval; known limit: a Step whose dlt folder already exists in the new State Folder is not told as switched (point to ADR-0018). Add one clause to the existing Heavy Read paragraph near :647 or :474 only if it still lists the reload reasons without the switch.
  - site/index.html: add a dated '2026-12-24 for 0.15' re-check line to the scorecard caption (:117-122) keeping all scores (say why: a Warehouse Switch now needs a heavy: approval like any other whole read, which changes no score row); reword :121 'Community Sources are still Full Refresh only' to 'Community Sources were Full Refresh only at 0.13' (and :120 'but Full Refresh only' to past-tense 'at 0.12 were Full Refresh only') so the dated history cannot be quoted as current. Change no competitor cell and no price date.
  - site/llms-summary.md: make the same past-tense fixes at :48 and :50, add the matching 0.15 re-check line, mirror the scores of index.html; do not create site/llms.txt (build_site.py generates it).
  - docs/playbooks/upgrade-a-server.md: after the 0.13.0 to 0.14.0 bullet (:45-56) add a 0.14.0 to 0.15.0 bullet: nothing to fix first, no reload on upgrade; the first run after a Warehouse Switch can now be refused in dev with the Warehouse reason until the usual heavy: line is merged, while stage and prod run on and send a Heavy Read Alert; link to the README section. Keep the older notes.
  - Run `grep -rn "after 0.14.0\|Full Refresh only" README.md site GLOSSARY.md docs/adr docs/playbooks` afterwards; the only 'Full Refresh only' hits left must be past-tense and dated, and leave docs/roadmaps alone.
  - Claim no more than ships: no Community Switch judgement, no extra Staging Copy for switch reloads, no coverage of a Step whose dlt folder already exists in the new State Folder.
  - Run `uv run ruff check`, the unit gate with ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres, `uv run python scripts/identifier_guard.py` and `uv run python scripts/build_site.py` (0 broken links, softwareVersion 0.15.0). Make one local commit on main with explicit paths, never docs/roadmaps/.tmp or any .DS_Store. Do not push.
- **Files:** src/adops/__init__.py, README.md, site/index.html, site/llms-summary.md, docs/playbooks/upgrade-a-server.md, GLOSSARY.md (only if a grep for 'after 0.14.0' or a stale Warehouse Switch sentence finds one; none expected)
- **How to verify:**
  - 0.15.0 reads the same in the package, its metadata and the built site — src/adops/__init__.py contains exactly `__version__ = "0.15.0"`.
  - No code or test changes ride along with the release commit — `git show --stat HEAD` lists no path under tests/, scripts/, .github/ or site/llms.txt.
  - Public wording claims exactly what the Warehouse Switch Heavy Read does in 0.15.0 — README, the playbook bullet and the site re-check line each name the dev refusal and the heavy: fix; none says stage or prod stop.
  - Upgraders learn that nothing reloads on upgrade and what a post-switch dev refusal means — README.md has an 'Upgrading from 0.14.0' section placed above 'Upgrading from 0.13.0'; older sections remain.
  - The two site sources agree with each other and keep scores honest — The scorecard caption in site/index.html and the re-check history in site/llms-summary.md each gain one dated entry 'for 0.15'.
- **Done when:** One local commit on main: version 0.15.0, Warehouse Switch Heavy Read wording and upgrade notes in five files, the site history made past-tense, all local gates green.

## 2. Test and publish adops 0.15.0 to PyPI

- **Goal:** The local commit is pushed to main after the user says yes, all 8 ci.yml jobs and pages.yml pass on that exact Release Commit, and after a second yes tag v0.15.0 on it makes release.yml publish adops 0.15.0. A clean Python 3.13 install then reports 0.15.0 and validates a Project with a pinned Community Source whose table is Incremental without installing a connector.
- **Why:** The publishing workflow runs no tests, so green CI on the tagged commit is the only proof before an upload that can never be replaced. The push also deploys the public site, so the user approves both the push and the tag. This is one small slice across git, CI and PyPI, built on the 0.14.0 publish pattern (horizon 54).
- **Changes:**
  - Read the latest ci.yml run on origin/main first (the horizon 55 merge 79b67e2 and closure be6734b at planning time); if main has moved or a job is red, diagnose before pushing.
  - Run the local gates again on the release commit, then ask the user for the go-ahead because the push makes the public site say 0.15.0. After a yes, `git push origin main` (fast-forward, no force).
  - Wait until all 8 ci.yml jobs (unit, e2e DuckDB, e2e Postgres, connector-mysql MySQL 8.4, connector-mysql MariaDB 11.4, connector-mssql, connector-mongo, connector-community) and pages.yml are green on that exact commit; record run ids, e2e durations (0.14.0: 16m16s Postgres, 15m18s DuckDB of 30) and connector-community (0.14.0: 3m34s of 15), and watch the MariaDB job that h55 asked to confirm. One rerun of the same commit is allowed for an infrastructure timeout; a real failure is diagnosed and fixed in a new commit, and no wall-clock assert or timeout is loosened. Never tag an older commit.
  - Check `git show <sha>:src/adops/__init__.py` reads 0.15.0, then ask the user once more before pushing the tag, quoting the green CI result, because release.yml has no approval step. After a yes, `git tag v0.15.0 <sha>` and `git push origin v0.15.0` as a separate command, and watch release.yml through its version check and publish. On an upload outage, rerun only the failed job.
  - In the scratchpad, outside the repo, make a Python 3.13 venv and run `uv pip install --no-cache adops==0.15.0`. Check `adops --version` prints 0.15.0, and that `adops validate` on the small Project with a Community Source pinned to source-faker 7.2.4 and a table with mode: incremental, primary_key and cursor: updated_at exits 0 and creates no .adops/connectors/ install (recreate it from the h54 ledger notes).
  - Check with curl that the live home page shows softwareVersion 0.15.0 and the 0.15 re-check line, and that llms.txt carries the 0.15 line and no 'still' Full Refresh only line about Community tables. Record the tag commit and run ids in state.md and one decisions.md line as part of closing the horizon, committed with explicit paths, never docs/roadmaps/.tmp.
- **Files:** git main branch (push), git tag v0.15.0, docs/roadmaps/agentic-dataops/state.md, docs/roadmaps/agentic-dataops/decisions.md, docs/roadmaps/agentic-dataops/horizons/ (the release horizon roadmap files)
- **How to verify:**
  - v0.15.0 sits on the exact commit whose CI and Pages runs are all green — `git rev-list -n1 v0.15.0` equals the SHA pushed to origin/main.
  - The push and the tag each happen only after the user's yes — The ledger notes name two separate user answers, one before `git push origin main` and one before `git push origin v0.15.0`, with the second after the CI result.
  - A clean install from PyPI reports 0.15.0 and still validates an Incremental Community table — `uv pip install --no-cache adops==0.15.0` runs in a new venv under the scratchpad, outside the repo.
  - The live site and llms.txt show 0.15.0 and the new wording, with no 'still Full Refresh only' — `curl -s <site url> | grep softwareVersion` prints 0.15.0.
- **Done when:** adops 0.15.0 on PyPI, published from tag v0.15.0 on a main commit whose 8 ci.yml jobs and pages.yml are all green, confirmed by a clean Python 3.13 install that validates a pinned Community Source with an Incremental table.

## Out of scope

- Any feature or src change other than the one __version__ line
- Heavy: on Community tables, an extra Staging Copy for switch reloads, covering the known Switch-reason limits in ADR-0018
- Loosening any wall-clock assert or CI timeout; a test-fix phase for flaky tests (none known)
- AWS Server trial or a real Community run on the clean install
- Rewriting older ADRs or the 0.10 to 0.14 upgrade notes; open questions h37-h50 in open-questions.txt
- A PR or branch for the release
- Warehouse Switch judging for Community tables — out of scope: they stay NOT_JUDGED (horizon 55 decision)
- Switch-reason limits in ADR-0018 (dlt folder already present in the new State Folder) — a feature fix, not a release item
- Open questions from open-questions.txt (h37-h50: heavy reads, Mongo batching, wall-clock asserts, float hashing) — none gates a release

## Candid review

Go. Biggest worry: public notes that omit the Switch reason's known limits (ADR-0018) would over-claim; h54 scored 8 for the same slip. No size check applies.

## Quality gate

None ran: template path, confirmed by the user on 2026-12-24.

## Cost

1 planning Agent call (plus one follow-up to write its reply to disk).
