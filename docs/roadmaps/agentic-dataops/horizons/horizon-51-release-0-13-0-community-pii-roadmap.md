# Horizon 51 — Ship Community pii protection as adops 0.13.0

## 🎯 What are we trying to achieve?

Publish adops 0.13.0 to PyPI so Community Source tables can use pii: drop, hash, keep and redact, merged in horizon 50 (PR #12, 7d24aae). The release follows the horizon 45, 47 and 49 shape without the test-fix phase: a version bump with public and upgrade wording, then a CI-gated tag and the PyPI publish.

## 🧠 Why does this change need to happen?

Horizon 50 merged `pii:` on Community Source tables (PR #12, 7d24aae), but PyPI still serves 0.12.0 and the site still says Community tables have no PII rules. A PyPI version can never be replaced, so the wording and the version must be right and CI green on the exact tagged commit.

Modelled on horizon 49 (release 0.12.0), without its test-fix phase.

## Order of work
```
Phase 1 — Change version and Community pii wording to 0.13.0
        ↓  (the version and wording must be committed before they are pushed and tagged)
Phase 2 — Test and publish adops 0.13.0 to PyPI
```

### Phase 1 — Change version and Community pii wording to 0.13.0

**Goal.** src/adops/__init__.py says 0.13.0, and the README, the two site texts, GLOSSARY, ADR-0022/0023/0024 and the upgrade playbook say Community Source tables take pii: from 0.13.0 exactly as the code and the horizon 50 decisions allow, with upgrade notes that give the upgrade order.

**Why.** A version on PyPI can never be replaced, so the version line and public wording must be right before publishing. Horizon 50 merged pii: on Community tables, but the status line says 0.12.x and site/llms-summary.md still says Community tables have no PII rules. This is one small slice across the version line and eight wording files, built on the 0.12.0 release pattern.

**Changes.**
- Set `__version__ = "0.13.0"` in src/adops/__init__.py, then run `uv sync --reinstall-package adops` so the installed metadata agrees. Edit no version tests; they read __version__.
- README.md: change the status line (:22) to 'Status: 0.13.x'; add '(from 0.13.0)' to the Community pii sentences (:388-403) and the Proof paragraph; add an 'Upgrading from 0.12.0: pii: on Community tables' section above the 0.11.0 one, keeping the 0.11.0 and 0.10.0 sections as history. It states the upgrade order: upgrade the Server first (rebuild per the playbook), then add pii: lines in a PR. A Community table loaded by 0.12.0 counts as untreated, so the first run with a pii: line drops it and its dlt state and reads the whole stream again, with no heavy: approval; a failed reload leaves the table missing until the next good run; hash on a loaded number column halts until adops accept-schema writes a record, then reloads it as text with no variant column. A Project with no pii: on Community tables gets no reload from the upgrade. State the limits: top-level columns as dlt writes them, nested fields not addressable, a hash of the float 10.0 differs from a hash of the SQL decimal 10.00.
- site/index.html: add a dated '2026-12-18 for 0.13' re-check line to the scorecard caption (:117-121) saying Data privacy and Connectors scores are kept (pii: now covers Community tables, still Full Refresh only); update the Connectors compare row (:158) to say Community tables take pii:; change no score unless a row really changes; leave competitor cells and price dates alone.
- site/llms-summary.md: replace '(no PII rules or Heavy Approvals on their tables)' at :55 with 'pii: works on their tables from 0.13.0; no Heavy Approvals, Incremental or cursor'; add the matching 0.13 re-check line near :43 and mirror the scores of index.html; do not create site/llms.txt (build_site.py generates it).
- GLOSSARY.md: add '(from 0.13.0)' to the pii sentence of the Community Source entry (:58); add no new term. ADR-0022, ADR-0023 and ADR-0024: add one line 'Community Source tables take pii: from 0.13.0' (ADR-0024 keeps 'Ships in 0.12.0'); leave other ADRs alone.
- docs/playbooks/upgrade-a-server.md: after the 0.11.0 to 0.12.0 bullet (:29-36) add a 0.12.0 to 0.13.0 bullet: nothing to fix first; pii: lines on Community tables are added after the rebuild, in a PR, and the first stage or prod run with a new pii: line drops and reloads that table. Keep the 0.11 and 0.12 notes.
- Claim no more than ships: no Incremental, cursor or heavy: on Community tables, no nested-field pii:, no catalog parity, no Docker or Java connectors.
- Run `uv run ruff check`, the unit gate with ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres, `uv run python scripts/identifier_guard.py` and `uv run python scripts/build_site.py` (0 broken links, softwareVersion 0.13.0). Make one local commit on main with explicit paths, never docs/roadmaps/.tmp. Do not push.

**Files.**
- `src/adops/__init__.py`
- `README.md`
- `site/index.html`
- `site/llms-summary.md`
- `GLOSSARY.md`
- `docs/adr/0022-pii-column-protection-before-load.md`
- `docs/adr/0023-redaction-rules-for-free-text-columns.md`
- `docs/adr/0024-community-sources-run-as-separate-connector-programs.md`
- `docs/playbooks/upgrade-a-server.md`

**How to verify.**
- 0.13.0 reads the same in the package, its metadata and the built site (min 8): src/adops/__init__.py contains exactly `__version__ = "0.13.0"`.
- No code or test changes ride along with the release commit (min 9): `git show --stat HEAD` lists no path under tests/, scripts/, .github/ or site/llms.txt.
- Public wording claims exactly what Community pii does in 0.13.0 (min 8): `grep -n "no PII rules" site/index.html site/llms-summary.md README.md` prints nothing.
- Upgraders learn the order: rebuild first, then add pii: (min 8): README.md has an 'Upgrading from 0.12.0' section placed above 'Upgrading from 0.11.0'; the 0.11.0 and 0.10.0 sections remain.
- The two site sources agree with each other and keep scores honest (min 8): The scorecard caption in site/index.html and the re-check history in site/llms-summary.md each gain one dated entry 'for 0.13'.

**Done when.** One local commit on main: version 0.13.0, Community pii wording and upgrade notes in nine files, all local gates green.

### Phase 2 — Test and publish adops 0.13.0 to PyPI

**Goal.** The local commit is pushed to main after the user says yes, all 8 ci.yml jobs and pages.yml pass on that exact Release Commit, and after a second yes tag v0.13.0 on it makes release.yml publish adops 0.13.0. A clean Python 3.13 install then reports 0.13.0 and validates a Project with a pinned Community Source that sets pii: without installing a connector.

**Why.** The publishing workflow runs no tests, so green CI on the tagged commit is the only proof before an upload that can never be replaced. The push also deploys the public site, so the user approves both the push and the tag. This is one small slice across git, CI and PyPI, built on the 0.12.0 publish pattern.

**Changes.**
- Read the latest ci.yml run on origin/main (7d24aae at planning time) first; if main has moved or a job is red, diagnose before pushing.
- Run the local gates again on the release commit, then ask the user for the go-ahead because the push makes the public site say 0.13.0. After a yes, `git push origin main`.
- Wait until all 8 ci.yml runs (unit, e2e DuckDB, e2e Postgres, connector-mysql MySQL 8.4, connector-mysql MariaDB 11.4, connector-mssql, connector-mongo, connector-community) and pages.yml are green on that exact commit; record run ids, e2e durations and the connector-community duration against its 15-minute timeout. One rerun of the same commit is allowed for an infrastructure timeout (for example PyPI unreachable); a real failure is diagnosed and fixed in a new commit, and no wall-clock assert or timeout is loosened. Never tag an older commit.
- Check `git show <sha>:src/adops/__init__.py` reads 0.13.0, then ask the user once more before pushing the tag, because release.yml has no approval step. After a yes, `git tag v0.13.0 <sha>` and `git push origin v0.13.0`, and watch release.yml through its version check and publish. On an upload outage, rerun only the failed job.
- In the scratchpad, outside the repo, make a Python 3.13 venv and run `uv pip install --no-cache adops==0.13.0`. Check `adops --version` prints 0.13.0, and that `adops validate` on a small Project with a Community Source pinned to source-faker 7.2.4 and a Sync table with a pii: line succeeds and creates no .adops/connectors/ install.
- Check with curl that the live home page shows softwareVersion 0.13.0 and the Community pii wording, and that llms.txt has it too. Record the tag commit and run ids in state.md and one decisions.md line as part of closing the horizon, committed with explicit paths, never docs/roadmaps/.tmp.

**Files.**
- `git main branch (push)`
- `git tag v0.13.0`
- `docs/roadmaps/agentic-dataops/state.md`
- `docs/roadmaps/agentic-dataops/decisions.md`
- `docs/roadmaps/agentic-dataops/horizons/ (the release horizon roadmap files)`

**How to verify.**
- v0.13.0 sits on the exact commit whose CI and Pages runs are all green (min 9): `git rev-list -n1 v0.13.0` equals the SHA pushed to origin/main.
- The push and the tag each happen only after the user's yes (min 9): The session transcript shows the agent asking before `git push origin main` and the push running only after the user's yes.
- A clean install from PyPI reports 0.13.0 and validates a Community Source table with pii: (min 8): The venv is created in the scratchpad, not inside the repo, with Python 3.13, and the install uses --no-cache.
- The live site and llms.txt show 0.13.0 and the Community pii wording (min 7): `curl -s https://basiliskin.github.io/agentic-data-ops/ | grep -o '"softwareVersion": *"[^"]*"'` prints 0.13.0.

**Done when.** adops 0.13.0 on PyPI, published from tag v0.13.0 on a main commit whose 8 ci.yml runs and pages.yml are all green, confirmed by a clean Python 3.13 install that validates a pinned Community Source with pii:.

## Out of Scope

- Any new feature or src change other than the one __version__ line
- A test-fix phase: no known flaky test needs fixing now
- Incremental, cursor or heavy: on Community tables (MAP #51)
- Nested-field pii: on Community tables and equal float/decimal hashes (recorded as known limits only)
- Loosening any wall-clock assert or CI timeout
- AWS Server trial or a real Community run on the clean install
- A PR or branch for the release
- Rewriting older ADRs or the 0.11/0.12 upgrade notes
- Test-fix phase for a flaky test — none is known now, so none is invented (user instruction)
- Any feature or src change for Community tables (Incremental, cursor, heavy:, nested-field pii:) — no new feature work in this release

## Success Criteria

- (1) One local commit on main sets __version__ = "0.13.0" and, in the same commit, README.md (Status 0.13.x, an 'Upgrading from 0.12.0' section with the upgrade order), site/index.html (dated 0.13 re-check line, Data privacy and Connectors wording), site/llms-summary.md (stale 'no PII rules or Heavy Approvals on their tables' line replaced), GLOSSARY.md, ADR-0022, ADR-0023, ADR-0024 and docs/playbooks/upgrade-a-server.md say exactly what code and the horizon 50 decisions allow: pii: drop/hash/keep/redact on Community tables on top-level columns, a pii change that needs a reload drops the table first and reads the whole stream with no heavy: approval, hash on a loaded number halts until an accepted-change record then reloads as text with no variant column, likely-PII and Sampled PII warnings on Community runs, and the known limit that a hash of the float 10.0 does not equal a hash of the SQL decimal 10.00. Incremental, cursor and heavy: stay refused on Community tables. build_site.py, Identifier Guard, ruff and the unit gate pass. (2) After the user's yes, push to main; all 8 ci.yml jobs and pages.yml are green on that exact Release Commit. (3) After a second yes, tag v0.13.0 on that commit; release.yml passes its version check and publishes. (4) A clean Python 3.13 venv: pip install adops==0.13.0, adops --version = 0.13.0, adops validate on a Project with a pinned Community Source that sets pii: succeeds and creates no .adops/connectors/ folder; the live site shows 0.13.0 and the Community pii wording.
- Change version and Community pii wording to 0.13.0: One local commit on main: version 0.13.0, Community pii wording and upgrade notes in nine files, all local gates green.
- Test and publish adops 0.13.0 to PyPI: adops 0.13.0 on PyPI, published from tag v0.13.0 on a main commit whose 8 ci.yml runs and pages.yml are all green, confirmed by a clean Python 3.13 install that validates a pinned Community Source with pii:.

## Candid Review

Verdict: **Go**. Biggest worry: release.yml publishes with no tests, and connector-community (15 min timeout) now runs the h50 pii tests plus a second check+discover after reload; locally -k community took 2:44 for 13 tests, but CI time was never measured with them. Answered at preview: connector-community took 2m50s on PR #12 with the horizon 50 tests, against its 15-minute limit. Size checks: none (nothing is stored or accumulated).

## Quality Gate

None ran: template path (`plan --like 49`), confirmed by the user on 2026-12-18. One mechanical fix: the ADR-0023 file name. REVIEW mode is available for an independent read before executing.

## Cost

Agent calls: 1 (template horizon).
