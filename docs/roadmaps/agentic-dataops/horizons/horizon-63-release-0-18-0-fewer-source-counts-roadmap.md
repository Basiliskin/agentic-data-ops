# Horizon 63: release adops 0.18.0

A horizon is one small, separately planned round of work.

## 🎯 What are we trying to achieve?

Publish adops 0.18.0 to PyPI, so that users get the change that stops adops counting whole Source tables before a Sync. The upgrade notes are corrected first, because a published version can never be replaced. It is done when CI is green on the exact tagged commit, a clean install reports 0.18.0 and the live site shows it.

## 🧠 Why does this change need to happen?

The code is on main (horizon 62, PR #20), but PyPI still has 0.17.0 and the docs speak of an unnamed later release. The notes are also too broad in a few places: they promise to detect hidden indexes on every Source, they do not say whose backfill newly stops, and their index example would block writes to a live table.

## At a glance

- Phases: 2
- Complexity: Low
- Main risk: a PyPI version can never be replaced, so a wrong note or version needs another release. All wording is finished before the tag.
- Quality target: every local gate, all 8 CI jobs and the site build green on the tagged commit
- Testing focus: README claims against the code, stale wording, exact-commit CI, a clean install, live pages
- The user is asked before the push and again before the tag

## Order of work

```
Phase 1 — Change version and upgrade notes to 0.18.0
        ↓  (Phase 2 publishes exactly the commit Phase 1 makes)
Phase 2 — Test and publish adops 0.18.0 to PyPI
```

```mermaid
graph TD
  P1["Change version and upgrade notes to 0.18.0 (bump-version-and-0-18-upgrade-notes)"]
  P2["Test and publish adops 0.18.0 to PyPI (publish-adops-0-18-0)"]
  P1 --> P2
```

### Phase 1 — Change version and upgrade notes to 0.18.0

Technical ID: `bump-version-and-0-18-upgrade-notes` · Release packaging and public wording · cross-cutting · small blast radius

**Goal:** src/adops/__init__.py says 0.18.0, current documents name 0.18.0 instead of 'the release after 0.17.0', and the README upgrade section makes only claims the code supports, all in one local commit on main that is not pushed. Result: One local, unpushed 7-file commit on main that sets version 0.18.0 and carries the final release notes, with all local gates and the stale-wording search clean..

**Why:** A version on PyPI can never be replaced, so the version line and the upgrade notes must be right before publishing. Today's notes say the release is not published yet and are too broad in a few places. This is one small slice (one line of code plus wording, no behaviour change), so its layer is cross-cutting.

**Changes**

- Line numbers below are from f8b8e25 and move as you edit; find each place by its text. Never do a blanket replacement of 0.17.0.
- Set `__version__ = "0.18.0"` in src/adops/__init__.py:1, then run `uv sync --locked --reinstall-package adops` and `uv run pytest tests/unit/test_package.py`. This is the only src change; edit no test, workflow, script, pyproject.toml or uv.lock.
- README.md:22: status becomes 0.18.x.
- README.md:515-516: delete the 'This is not published yet' paragraph. Keep the heading at :513 exactly, because docs/playbooks/upgrade-a-server.md:101 links to its anchor and no test checks that link.
- README.md:518: 'From that release adops reads less of your Source before each Sync' becomes 'From 0.18.0 adops reads less before each Sync of a SQL Source, and before each Incremental run of a MongoDB Source'. Keep 'Nothing reloads on upgrade.'
- README.md:525-526: the list becomes 'Most hash indexes, full-text indexes, hidden MongoDB indexes and most partial ones now count as no index'. Keep 'Up to 0.17.0 any index led by the cursor was trusted' and the quoted note exactly.
- README.md:532-535: say the backfill stop is new for a table whose only indexes led by the cursor are ones adops now counts as unusable, such as those above (ADR-0018, linked at the end of the section, has the full list). Do not write 'only one of the kinds above': invalid, text_pattern_ops, spatial and columnstore indexes newly count as none too (src/adops/infrastructure/source_statistics.py:137-156). A table with no index led by the cursor was already judged whole. Keep `heavy_limit`, the missing valid `heavy:` approval, the Heavy Read refusal, and 'every Environment except stage and prod, Branch Environments included'.
- README.md:539-541: use `CREATE INDEX CONCURRENTLY ON orders (updated_at)` with a short reason (writes to the table can go on while the index builds). Replace 'makes every Incremental run faster' with 'lets an Incremental run read just the changed rows'. Keep that it removes the note and that adops never changes the Source. Add one short sentence: run it outside a transaction, and if the build fails, drop the invalid index and try again.
- Keep the section's other claims: the one-row check, one count while a Full Refresh loads, MongoDB still counting documents that lack the cursor, the approval option, and the ADR-0018 link for cases adops can't detect.
- GLOSSARY.md:405 and :413 and docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md:15: replace only 'the release after 0.17.0' with '0.18.0'. Keep all other text of these long lines.
- docs/playbooks/upgrade-a-server.md:95: 'For 0.17.0 to the release after it, which is not published yet, there is' becomes 'For 0.17.0 to 0.18.0 there is'. Keep the rest of the bullet and its link.
- site/index.html: after the 0.17 re-check line (:128) and before '"Mature SaaS" means', add 'Re-checked on <today> for 0.18, scores kept: Reliability (a SQL Sync now asks for one row instead of counting the whole table before it starts, but there is still one VM and no failover).' Add the same reason to site/llms-summary.md after the 0.17 entry (:63-64), before ') against'. Change no score, competitor cell, older date or price date, and do not create site/llms.txt; the build makes it.
- Leave true or historical text: README :68, :524 'Up to 0.17.0', :550, :849; GLOSSARY :94, :377 and 'before, any index led by the cursor' in :405; ADR-0018 :5, 'up to 0.17.0' in :15, :23, :145; ADR-0004 :5; ADR-0019 :5; ADR-0021 :20; promotion.md :468, :634; upgrade-a-server.md :84, :101; site/index.html :66, :128; site/llms-summary.md :40, :63. Do not touch ADR-0017.
- From the repo root run this search, which also finds phrases split over lines. On f8b8e25 it lists 9 matches in 4 files (README.md, GLOSSARY.md, ADR-0018, upgrade-a-server.md); after the edits it must print 'clean' and exit 0: `python3 -c 'import re,sys,pathlib as p; fs=[p.Path("README.md"),p.Path("GLOSSARY.md"),*p.Path("docs/adr").glob("*.md"),*p.Path("docs/playbooks").glob("*.md"),p.Path("site/index.html"),p.Path("site/llms-summary.md")]; h=[f"{f}:{t.count(chr(10),0,m.start())+1}: {m.group()!r}" for f in fs for t in [f.read_text()] for m in re.finditer(r"release\s+after\s+(?:0\.17\.0|it\b)|not\s+published\s+yet|From\s+that\s+release|Status:\s+0\.17\.x",t)]; print("\n".join(h) or "clean"); sys.exit(bool(h))'`. Then read `git diff` once to confirm that the text listed as staying is unchanged.
- After the last edit, start the unit suite serially in the background (about 16 minutes, no sharding): `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit --cov --cov-report=term-missing` (100% coverage). Meanwhile run the quick gates together: `uv run ruff check`, `uv run python scripts/identifier_guard.py`, `uv run python scripts/build_site.py` (0 broken links, softwareVersion 0.18.0).
- When all gates pass, make one local commit on main, staging the 7 files by explicit path. Leave out docs/roadmaps (including the already modified discoveries.md and .tmp) and every .DS_Store. Bypass no hook. Do not push.

**Files / areas**

- src/adops/__init__.py
- README.md
- GLOSSARY.md
- docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md
- docs/playbooks/upgrade-a-server.md
- site/index.html
- site/llms-summary.md

**How to verify**

- The README says exactly which counts are gone and which stay: The opening sentence under 'Upgrading from 0.17.0' starts with 'From 0.18.0' and limits the change to a SQL Source before each Sync and a MongoDB Source before each Incremental run. It does not say 'your Source' for every kind of Source.
- The README says which indexes count, whose backfill newly stops, and what to do: The list says 'Most hash indexes, full-text indexes, hidden MongoDB indexes and most partial ones' now count as no index. 'Hidden' is tied to MongoDB only, and hash is not claimed for every case.
- Current text names 0.18.0, and true statements about 0.17.0 stay: The multi-line Python search given in this phase's changes, run from the repo root, prints 'clean' and exits 0.
- One local commit holds the version line and six wording files, nothing else: `git show --name-only --format= HEAD` lists exactly: src/adops/__init__.py, README.md, GLOSSARY.md, docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md, docs/playbooks/upgrade-a-server.md, site/index.html and site/llms-summary.md.
- Both site sources carry the same modest 0.18 re-check: site/index.html has one new line 'Re-checked on <date> for 0.18, scores kept: Reliability (...)' after the 0.17 line and before '"Mature SaaS" means'. The date is the day the phase ran.

**Done when:** One local, unpushed 7-file commit on main that sets version 0.18.0 and carries the final release notes, with all local gates and the stale-wording search clean., and every check under *How to verify* passes its bar.

**Depends on:** nothing — can start immediately

**Guards**

- g1: the local unit run with 100% coverage passes before the commit; only the version line changes in src.
- g3: the pre-commit Identifier Guard scans the staged documents; a rejected line is rephrased and the hook is never skipped.
- g4: the same guard runs over all tracked files before the commit.
- g5: only the version line changes in src; the connector jobs prove this commit in the publish phase, before the tag.
- g6: only the version line changes in src; both e2e jobs prove this commit in the publish phase, before the tag.
- g7: `uv run ruff check` passes before the commit.
- g8: `uv sync --locked` is used and uv.lock shows no diff.
- g10: `uv run python scripts/build_site.py` reports 0 broken links after the last edit; no linked heading is renamed.
- g11: __version__ is exactly 0.18.0, so the later tag v0.18.0 matches; no tag is made here.
- g12: adops is reinstalled after the bump, then tests/unit/test_package.py runs.

<details><summary>Reference: full grading rubric</summary>

**The README says exactly which counts are gone and which stay** (`readme-count-claims-match-the-code`, minimum 9)

Each sentence about reading less from the Source agrees with the code and is limited to the right Sources. 10 = SQL and MongoDB are each described correctly, with the remaining counts named, and nothing suggests that counting is gone; 8 = all true, but one remaining count is described less clearly than it could be; below 8 = a false or too broad sentence, or a remaining count left out.

Pass:

- The opening sentence under 'Upgrading from 0.17.0' starts with 'From 0.18.0' and limits the change to a SQL Source before each Sync and a MongoDB Source before each Incremental run. It does not say 'your Source' for every kind of Source.
- The section says a SQL Sync asks for one row to learn whether a table is empty, as `_source_has_rows` in src/adops/infrastructure/source_reads.py does with `limit(1)`.
- The section says a SQL Full Refresh still counts the table once while it loads, and why: a Check compares that number with the loaded rows.
- The section says a MongoDB Incremental run no longer counts every document but still counts the ones that lack the cursor. It claims no change for a MongoDB Full Refresh or a Community Source.
- 'Nothing reloads on upgrade.' is still in the section.

Fail examples:

- Only the version words change, so the opening still says adops reads less of 'your Source' before each Sync, which is false for a MongoDB Full Refresh and for Community Sources.
- While shortening the first bullet, the writer drops the sentence about the Full Refresh count, so a user who sees one COUNT query on a big table thinks the release does not work.
- MongoDB is described as 'no longer counted', although documents without the cursor still are.

**The README says which indexes count, whose backfill newly stops, and what to do** (`readme-index-and-backfill-claims-match-the-code`, minimum 9)

A user can tell from the README whether their backfill will newly stop and can follow the advice safely. 10 = the index list, the newly affected tables, the Environments and the Postgres advice are all correct, and the limits link is kept; 8 = all correct, but one sentence needs a second reading; below 8 = the hidden-index claim covers every Source, the newly affected tables are wrong or missing, or the advice blocks writes without saying so.

Pass:

- The list says 'Most hash indexes, full-text indexes, hidden MongoDB indexes and most partial ones' now count as no index. 'Hidden' is tied to MongoDB only, and hash is not claimed for every case.
- The note in the code block is unchanged and equals the text built by `cursor_index_note` in src/adops/domain/heavy_read.py: 'orders: cursor updated_at has no usable index on the Source; every Incremental run scans the whole table to find changed rows'.
- The backfill bullet says the stop is new for a table whose only indexes led by the cursor now count as unusable, and that a table with no index led by the cursor was already judged whole. It does not say that the kinds listed above are the only ones affected.
- The backfill bullet keeps all the conditions: the table is over `heavy_limit`, it has no valid `heavy:` approval, and `adops backfill` stops with a Heavy Read refusal in every Environment except stage and prod, Branch Environments included.
- The Postgres advice is `CREATE INDEX CONCURRENTLY ON orders (updated_at)`. It says writes can go on while the index builds, to run it outside a transaction, and to drop the invalid index and try again if the build fails.
- The advice says the index lets an Incremental run read just the changed rows, not that every run gets faster. It still says that adops never changes the Source.
- The section still offers the `heavy:` approval as the second way, says the note stays after an approval, and ends with the ADR-0018 link for the cases adops can't detect.

Fail examples:

- 'Hidden index' is left without a Source name, so a MySQL user with an invisible index expects a warning that adops can't give.
- The bullet says 'only one of the kinds above', which leaves out invalid, text_pattern_ops, spatial and columnstore indexes that newly count as none too.
- The SQL becomes CONCURRENTLY with no word about transactions or a failed build. The user is left with an invalid index, and adops still shows the note.

**Current text names 0.18.0, and true statements about 0.17.0 stay** (`version-wording-names-0-18-0`, minimum 9)

No current document points at an unnamed future release, and no true older statement was changed. 10 = the search prints 'clean', the diff touches only planned passages, and every changed sentence reads well; 8 = the same, with one clumsy but true sentence; below 8 = a stale phrase is left, a historical statement is rewritten, or the linked heading is changed.

Pass:

- The multi-line Python search given in this phase's changes, run from the repo root, prints 'clean' and exits 0.
- `grep -n 'Status: 0.18.x' README.md` finds the status line, and `grep -n 'still gives you 0.17.0' README.md` finds nothing.
- `grep -c '^### Upgrading from 0.17.0: fewer whole-table counts$' README.md` prints 1. docs/playbooks/upgrade-a-server.md still links to `#upgrading-from-0170-fewer-whole-table-counts`; no automatic check covers that link.
- `git show HEAD --word-diff -- GLOSSARY.md docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md` shows only 'the release after 0.17.0' becoming '0.18.0', twice in GLOSSARY.md and once in ADR-0018.
- In docs/playbooks/upgrade-a-server.md the bullet starts 'For 0.17.0 to 0.18.0 there is nothing to edit before this rebuild', and the rest of the bullet and the 'For 0.16.0 to 0.17.0' bullet are unchanged.
- README.md still says 'Up to 0.17.0 any index led by the cursor was trusted' and 'small tables have it from 0.17.0', and `git show HEAD -- README.md` changes no line under 'Upgrading from 0.16.0' or any older upgrade heading.

Fail examples:

- A blanket replacement turns 'Up to 0.17.0 any index led by the cursor was trusted' into 'Up to 0.18.0', which is false.
- The heading is changed to 'Upgrading to 0.18.0'. The playbook link breaks silently, while the site build still reports 0 broken links.
- A line-by-line grep is used to check the result, so a phrase split over two lines is missed.

**One local commit holds the version line and six wording files, nothing else** (`release-commit-is-seven-files`, minimum 9)

The commit that will be tagged holds only the planned files, and every place that reads the version agrees. 10 = exactly the 7 planned files, one changed src line, and the installed package and the built site both say 0.18.0; 8 = the same, with one extra wording file that the search showed was needed; below 8 = any other src, test, script, workflow or lock change, a stray file, a push or a tag.

Pass:

- `git show --name-only --format= HEAD` lists exactly: src/adops/__init__.py, README.md, GLOSSARY.md, docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md, docs/playbooks/upgrade-a-server.md, site/index.html and site/llms-summary.md.
- `git diff HEAD~1 HEAD -- src` shows one line replaced: `__version__ = "0.17.0"` became `__version__ = "0.18.0"`.
- `uv run python -c "import importlib.metadata as m; print(m.version('adops'))"` prints 0.18.0, and `git diff HEAD~1 -- uv.lock pyproject.toml` prints nothing.
- After `uv run python scripts/build_site.py`, run on the committed files, `grep softwareVersion _site/index.html` shows 0.18.0.
- `git log origin/main..main --oneline` shows only this commit, and `git tag -l v0.18.0` prints nothing.

Fail examples:

- `git commit -a` sweeps in tests/.DS_Store and docs/roadmaps/agentic-dataops/discoveries.md, which were already modified.
- The version is changed without reinstalling adops, so the installed metadata still says 0.17.0 and test_package.py fails.
- A stale sentence noticed in ADR-0017 is fixed in the same commit, although it is not part of this release.

**Both site sources carry the same modest 0.18 re-check** (`site-0-18-recheck-is-honest`, minimum 8)

The two site sources tell one story and claim no more than the release gives. 10 = both have a dated 0.18 entry after the 0.17 one with the same reason and limits, and no score, competitor or price text changed; 8 = the same facts, but one file states the reason less fully; below 8 = one file has no entry, an older entry was rewritten, a score changed, or the reason is too broad.

Pass:

- site/index.html has one new line 'Re-checked on <date> for 0.18, scores kept: Reliability (...)' after the 0.17 line and before '"Mature SaaS" means'. The date is the day the phase ran.
- site/llms-summary.md has one new 0.18 entry with the same date, after the 0.17 entry and before ') against'.
- Both entries say that a SQL Sync now asks for one row instead of counting the whole table before it starts, and that there is still one VM and no failover. Neither says that adops no longer counts tables.
- `git show HEAD -- site` changes no older dated entry, score, competitor cell or price date, and `git ls-files site | grep 'llms.txt'` finds nothing.

Fail examples:

- The entry says 'adops no longer counts Source tables', although a Full Refresh still counts once while it loads.
- Only site/index.html gets the entry, so the built llms.txt still ends at 0.17.
- The entry names every Source, although the one-row check is for SQL only.

Hint: The most likely failure is a README claim that is still too broad (hidden indexes on every Source, or a backfill stop for every table without an index); compare each sentence with source_statistics.py, mongo_source.py and ADR-0018, fix only that sentence, then rerun the search and the site build and amend the unpushed commit.

</details>

### Phase 2 — Test and publish adops 0.18.0 to PyPI

Technical ID: `publish-adops-0-18-0` · Release pipeline (CI, tag, PyPI, GitHub Pages) · cross-cutting · medium blast radius

**Goal:** After a user yes, the release commit is pushed and all 8 ci.yml jobs and pages.yml pass on that exact commit. After a second, separate yes, tag v0.18.0 on it makes release.yml publish adops 0.18.0, which a clean install and the live site confirm. Result: adops 0.18.0 on PyPI, published from tag v0.18.0 on the main commit whose 8 ci.yml jobs and pages.yml are all green..

**Why:** Pushing changes the public site, and pushing the tag at once uploads a package version that can never be replaced. Each step therefore needs its own yes from the user, and the tag needs green tests on the exact commit being released.

**Changes**

- Before the push, run `git fetch origin` and check: origin/main is still f8b8e25; `git log origin/main..main --oneline` shows only the release commit; `git diff --stat origin/main..main` shows only its 7 files; `git diff v0.17.0..main -- .github scripts` is empty. If not, diagnose first.
- Rerun the stale-wording search and the quick gates (ruff, Identifier Guard, site build). Repeat the 16-minute unit suite only if the commit changed since it passed.
- Ask the user for the first yes, saying that the push makes the public site name 0.18.0 while PyPI still has 0.17.0. After the yes, run `git push origin main` (no force, no --follow-tags).
- Wait in the background until all 8 ci.yml jobs (unit, e2e DuckDB, e2e Postgres, connector-mysql MySQL 8.4, connector-mysql MariaDB 11.4, connector-mssql, connector-mongo, connector-community) and pages.yml are green on that exact commit (`gh run list --commit <sha>`). Record the run ids and e2e durations (about 16 minutes each last time; the limit is 30).
- Allow one rerun on the same commit for an infrastructure timeout. Fix a real failure in a new commit and go back to the first ask. Loosen no timeout or assert, and never tag an older commit.
- Soon after CI turns green, check that `git show <sha>:src/adops/__init__.py` reads 0.18.0 and ask for the second, separate yes. Quote the green CI result, say that release.yml publishes at once and the version cannot be replaced, and say that the public site already names 0.18.0.
- After that yes, run `git tag v0.18.0 <sha>` and, as a separate command, `git push origin v0.18.0`; watch release.yml until it has published. On a PyPI upload outage rerun only the failed job.
- In a new scratchpad directory outside the repo, make a Python 3.13 venv and run `uv pip install --no-cache adops==0.18.0`, waiting and retrying if the PyPI index lags. `adops --version` must print 0.18.0.
- Create a small Project there: a Community Source pinned to source-faker 7.2.4 with table purchases, mode incremental, primary_key id and cursor updated_at (YAML examples: tests/unit/interface/test_validate_command.py and tests/connectors/test_community_sources.py). `adops validate` must exit 0. Record that this proves install and validate only; the unit, connector and e2e jobs prove the new behaviour.
- Check with curl under https://basiliskin.github.io/agentic-data-ops/ that the home page shows softwareVersion 0.18.0 and the 0.18 re-check line, that llms.txt has the 0.18 entry, and that the ADR-0018 page says 'from 0.18.0'.
- After publishing, correct the horizon 62 completed line in state.md (:135): replace 'PR #20 open' and 'not merged, no release' with PR #20 merged to main as f8b8e25, CI and pages green, released as 0.18.0 in horizon 63. Leave the planned line (:134) and older horizons' lines.
- Make one closing commit with explicit paths: that correction, this horizon's closure record (tag SHA and run ids), one decisions.md line, the discoveries.md clean-up after reading its diff, and this horizon's own files. Leave out docs/roadmaps/.tmp and every .DS_Store. Push it only after asking the user.

**Files / areas**

- docs/roadmaps/agentic-dataops/state.md (horizon 62 correction and closure record)
- docs/roadmaps/agentic-dataops/decisions.md (one closure line)
- docs/roadmaps/agentic-dataops/discoveries.md (planning run's clean-up)
- docs/roadmaps/agentic-dataops/next-horizon-brief.md (if the planning run changed it)
- docs/roadmaps/agentic-dataops/horizons/ (this horizon's own roadmap and ledger files)

**How to verify**

- v0.18.0 is on the exact commit where every job passed: `git rev-list -n1 v0.18.0` prints the SHA of the release commit, `git show v0.18.0:src/adops/__init__.py` prints `__version__ = "0.18.0"`, and `git ls-remote --tags origin v0.18.0` shows the same SHA.
- The push and the tag each waited for their own yes: The session shows two user answers given during this phase: one before `git push origin main`, and a later one before `git push origin v0.18.0`. The yes to the release plan is not counted as either.
- A new user can install 0.18.0 from PyPI and validate a Project: In a new venv outside the repo, `python --version` prints 3.13.x and `uv pip install --no-cache adops==0.18.0` succeeds.
- The public pages and the project history say 0.18.0 is released: `curl -sf https://basiliskin.github.io/agentic-data-ops/ | grep softwareVersion` shows 0.18.0, and the same page contains 'for 0.18, scores kept'.

**Done when:** adops 0.18.0 on PyPI, published from tag v0.18.0 on the main commit whose 8 ci.yml jobs and pages.yml are all green., and every check under *How to verify* passes its bar.

**Depends on:** Change version and upgrade notes to 0.18.0

**Guards**

- g1: the unit job with 100% coverage must be green on the release commit before the tag.
- g3: the pre-commit Identifier Guard scans the closing commit; it holds no bare 12-digit number, and the hook is never skipped.
- g4: the same guard must be green in the unit job and pages.yml on the release commit before the tag.
- g5: all 5 connector jobs must be green on the release commit before the tag.
- g6: both e2e jobs must be green on the release commit before the tag.
- g10: pages.yml must be green on the release commit; it deploys on the push, so the second yes is asked for soon after CI is green.
- g11: tag v0.18.0 equals v + __version__ and is pushed only after green CI and the second yes, because it publishes at once.
- g12: the unit job runs tests/unit/test_package.py on the release commit and must be green before the tag.

**Rollback:** Before the tag: after a user yes, revert the release commit with a new commit and push it, which restores the site. After publishing: 0.18.0 cannot be replaced; after a user yes, yank it on PyPI and publish a fixed 0.18.1.

<details><summary>Reference: full grading rubric</summary>

**v0.18.0 is on the exact commit where every job passed** (`tag-v0-18-0-on-fully-green-commit`, minimum 9)

The published package comes from a commit that CI proved, with no loosened check. 10 = all 8 ci.yml jobs and pages.yml are green on the tagged SHA and release.yml passed, at once or after the one allowed rerun for an infrastructure timeout or upload outage that is recorded with its cause; 9 = the same, but the record of a rerun leaves out its cause; below 9 = a red or missing job, green runs that belong to another SHA, an unrecorded rerun, or a changed timeout or test limit.

Pass:

- `git rev-list -n1 v0.18.0` prints the SHA of the release commit, `git show v0.18.0:src/adops/__init__.py` prints `__version__ = "0.18.0"`, and `git ls-remote --tags origin v0.18.0` shows the same SHA.
- `gh run list --commit <sha> --workflow ci.yml` shows success, and `gh run view <run id>` lists 8 green jobs: unit, two e2e jobs (DuckDB and Postgres), two connector-mysql jobs (mysql 8.4 and mariadb 11.4), connector-mssql, connector-mongo and connector-community.
- `gh run list --commit <sha> --workflow pages.yml` shows success.
- `gh run list --workflow release.yml` shows a success for v0.18.0, with the steps 'Tag matches package version' and 'Publish' both green.
- `git diff v0.17.0 v0.18.0 -- .github scripts pyproject.toml uv.lock` prints nothing.

Fail examples:

- CI fails and is fixed in a second commit, but the tag still goes on the first SHA noted earlier.
- The green runs of the merge commit f8b8e25 are quoted as proof, although the tag is on the release commit after it.
- The run is called green while an e2e job, which takes about 16 minutes, is still running.

**The push and the tag each waited for their own yes** (`two-separate-yeses`, minimum 9)

The two release steps that others can see each follow a separate answer from the user, in the right order. 10 = one yes before the push to main and another after green CI and before the tag push, with each question stating its effect; 8 = both given in the right order, but one question left out part of the effect or the CI result; below 8 = one yes used for both, the yes to the plan used as either, or a step done before its answer.

Pass:

- The session shows two user answers given during this phase: one before `git push origin main`, and a later one before `git push origin v0.18.0`. The yes to the release plan is not counted as either.
- The first question said that the public site will name 0.18.0 while PyPI still has 0.17.0.
- The second question quoted the green CI result and said that release.yml publishes at once and the version can't be replaced.
- The times in `gh run view` show that release.yml started after both ci.yml and pages.yml had completed on the tagged SHA.
- The branch and the tag were pushed with two separate commands, without --force or --follow-tags. A fix commit, if one was needed, had its own yes before its push.

Fail examples:

- The user's 'Looks right, continue' to the two-step plan is treated as the yes for the push.
- Both questions are asked together before the push, so the second yes is given before anyone knows the CI result.
- CI fails, and the fix is pushed under the first yes without asking again.

**A new user can install 0.18.0 from PyPI and validate a Project** (`clean-python-3-13-install`, minimum 8)

The package on PyPI works with nothing from the repo. 10 = a new Python 3.13 venv outside the repo installs from PyPI, reports 0.18.0 and validates the Incremental Community Project, and the result is reported with its limits; 8 = the same, but the limits of the proof were not stated; below 8 = installed from the repo or a local wheel, another Python version, or validate skipped.

Pass:

- In a new venv outside the repo, `python --version` prints 3.13.x and `uv pip install --no-cache adops==0.18.0` succeeds.
- That venv's own `adops --version`, run by its full path, prints 0.18.0.
- That venv's `adops validate` exits 0 in a small Project with a Community Source pinned to source-faker 7.2.4 and the table purchases set to mode incremental, primary_key id and cursor updated_at.
- The result is reported as proof of install and validate only. The one-row check and the index rule are proven by the unit, connector and e2e jobs.

Fail examples:

- The `adops` on PATH from the repo or from a uv tool install answers instead of the new venv's one.
- The first install fails because the PyPI index is late, and a local wheel is installed instead of waiting and trying again.
- The Project has a plain Full Refresh table, so the cursor and primary_key settings are never validated.

**The public pages and the project history say 0.18.0 is released** (`live-pages-show-0-18-0-notes`, minimum 8)

What a user reads online is what was released, and the project history no longer calls the work unmerged. 10 = the home page, llms.txt, the ADR-0018 page and the PyPI page all pass the checks below after publishing; 8 = all pass, but one was checked only before the package was published; below 8 = any page is old, was not checked, or was checked at a wrong address.

Pass:

- `curl -sf https://basiliskin.github.io/agentic-data-ops/ | grep softwareVersion` shows 0.18.0, and the same page contains 'for 0.18, scores kept'.
- `curl -sf https://basiliskin.github.io/agentic-data-ops/llms.txt` contains the 0.18 re-check entry.
- `curl -sf https://basiliskin.github.io/agentic-data-ops/docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.html` succeeds, and its output contains 'from 0.18.0' and not 'the release after 0.17.0'.
- `curl -sf https://pypi.org/pypi/adops/json` gives 0.18.0 as the latest version. Its description contains 'Status: 0.18.x' and 'hidden MongoDB indexes', and not 'This is not published yet'. Join the description's whitespace before searching, because a phrase can be split over two lines.
- `grep '| horizon 62 | completed' docs/roadmaps/agentic-dataops/state.md` shows PR #20 merged to main as f8b8e25 and released as 0.18.0, and contains neither 'PR #20 open' nor 'not merged'. The user was told this correction would be made.

Fail examples:

- The ADR page is fetched from a wrong address without -f, and the missing old phrase on the 404 page is taken as a pass.
- Only softwareVersion is checked, so nobody notices that llms.txt has no 0.18 entry.
- The PyPI description is not read, so a README mistake that can't be corrected in 0.18.0 is found later by a user.

Hint: The most likely failure is a red or slow CI job or a late PyPI index; rerun once on the same commit only for an infrastructure fault, fix a real failure in a new commit with a new yes before its push, and retry the install instead of using a local wheel.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| conflict: README 'hidden index' is only true for MongoDB | README.md:525 says, with no Source named, 'A hash, full-text or hidden index, and most partial ones, now count as no index'. Only mongo_source.py _serves_a_range reads a hidden flag. source_statistics.py has no such test, and ADR-0018's known limits say a MySQL invisible index still looks usable. 'Hash' is also not universal: a MySQL MEMORY hash index and a SQL Server hash primary key are recorded undetectable limits. Full-text is true (MySQL/MariaDB FULLTEXT prefix, MongoDB text key). | README.md | Must fix before the tag. Smallest correction: 'Most hash indexes, full-text indexes, hidden MongoDB indexes and most partial ones now count as no index'. The existing closing sentence already sends readers to ADR-0018 for undetectable cases. The playbook, GLOSSARY and ADR do not make the hidden claim for every Source. |
| conflict: README backfill bullet does not say which tables are newly affected | README.md:532-535 says 'Without a usable index ... adops backfill now stops'. A table with no cursor index at all already stopped in 0.17.0, because judge_heavy_read falls back to whole-table size when cursor_match_rows is None. New in this release: a table whose only cursor-led index is unusable (hash, most partial, hidden MongoDB and so on). upgrade-a-server.md:96-99 and ADR-0018:23 state this correctly. | README.md | Smallest correction: say it newly affects a table whose only index led by the cursor is one of those above, and that a table with no such index was already judged whole. The Environment wording needs no change. |
| conflict: README index advice omits the write lock and overstates speed | README.md:539-540 suggests `CREATE INDEX ON orders (updated_at)` on Postgres and says it 'makes every Incremental run faster'. The SQL is valid and gives a usable B-tree index, but a plain CREATE INDEX blocks writes to the live table while it builds. 'Every run faster' is not guaranteed: the database may still scan a small table or a wide range. This is general Postgres behaviour, not measured here. | README.md | Recommended, not a blocker: use `CREATE INDEX CONCURRENTLY ON orders (updated_at)` and 'lets an Incremental run read only the changed rows'. A failed concurrent build leaves an invalid index, which adops correctly counts as no index. |
| release-note claims that hold | Checked in code. SQL preflight asks for one row (source_reads.py _source_has_rows). A SQL Full Refresh runs one COUNT per load, just before the read (sql_table_load.py _load_staged, or _load_table for reloads), for row_count_matches; 0.17.0 also counted at preflight. MongoDB Incremental dropped count_documents({}) and still counts documents whose cursor is missing or null. The quoted note equals cursor_index_note output exactly (ran it). Backfill action: DEV, BRANCH and OTHER stop; STAGE and PROD warn. A missing or stale approval both stop. The note stays after approval. No reload: the diff changes no fingerprint or reload code. GLOSSARY:405 and :413, the playbook entry, and ADR-0018's index lists, partial-index exception and backfill paragraph match the code. | src/adops/infrastructure/source_statistics.py | Keep these claims; change only version wording. ADR limits about what databases or SQLAlchemy cannot show were checked against the code's tests, not rerun on real databases. |
| release-note scope: MongoDB, usable indexes and the second note | The MongoDB sentence is correctly limited to Incremental. A MongoDB Full Refresh is unchanged: it had no count query before or after; adops tallies documents as it reads them, and the 'counts the table once' sentence sits under a SQL heading. Two things are unsaid: with a usable index, adops still counts rows or documents matching the cursor filter; and a normal cursor run without one also gets 'orders: changed rows this run unknown; they are not counted without a usable index on the cursor'. README.md:518 'reads less of your Source before each Sync' is too broad: MongoDB Full Refresh and Community Sources are unchanged. | src/adops/infrastructure/mongo_feed.py | Optional: change :518 to 'From 0.18.0 adops reads less of a SQL Source, and of a MongoDB Source on Incremental runs, before a Sync', and mention the second note. No false MongoDB count claim to fix. |
| version wording to replace | Exact places: src/adops/__init__.py:1; README.md:22 (Status 0.17.x), :515-516 (unpublished paragraph, delete), :518 ('From that release'); GLOSSARY.md:405 and :413; docs/adr/0018-*.md:15; docs/playbooks/upgrade-a-server.md:95 ('to the release after it, which is not published yet'). No other current doc, site file or template has this wording for the new release. | README.md | Use 0.18.x in :22 and 0.18.0 elsewhere. Keep the heading 'Upgrading from 0.17.0: fewer whole-table counts' unchanged: upgrade-a-server.md:101 links to its anchor and no test checks that link. |
| other current docs with old behaviour | A whitespace-joined search of tracked Markdown, HTML, YAML, Python and text files (tests and roadmaps excluded) found no missed text saying adops counts SQL rows before a Sync or that any cursor-led index counts. README:840 and ADR-0017's Check facts were already updated in h62. No match in shipped skills under src/adops/templates. One older stale sentence: ADR-0017 says a warning when the cursor field has no index 'is deferred', although ADR-0018's Cursor Index Warning already exists. | docs/adr/0017-mongodb-verified-source-flattened-through-dlt.md | No required extra doc. Optional one-line fix in ADR-0017: say the warning now exists (ADR-0018). It predates h62, so leaving it out does not make the release notes false. |
| site re-check lines | site/index.html: one line per release inside the scorecard caption's <span class="as-of">. The 0.17 line is :128; add the new one after it, before '"Mature SaaS" means'. Format: 'Re-checked on YYYY-MM-DD for 0.18, scores kept: Reliability (<change>, but there is still one VM and no failover).' site/llms-summary.md:63-64: before ') against', append '; re-checked YYYY-MM-DD for 0.18, scores kept: reliability, as <change>; still one VM and no failover'. Reliability (3/5) is the best fit: h62 lowers load on the live Source. No category covers Source load. | site/index.html | Edit both files, keep scores and the 2026-12-04 base and price dates. I found no test or script that checks these lines or price dates; build_site.py only copies the summary into llms.txt. softwareVersion comes from the package version, so do not edit it by hand. |
| statements that stay | True 0.17.0 history: README.md:68, :513 heading, :524 ('Up to 0.17.0 any index'), :550, :849; GLOSSARY.md:94, :377, and 'before, any index led by the cursor' in :405; ADR-0018:5, :145, 'up to 0.17.0' in :15 and 'Up to 0.17.0 it ran' in :23; ADR-0004:5, ADR-0019:5, ADR-0021:20; promotion.md:468, :634; upgrade-a-server.md:84, the 'For 0.17.0 to' start of :95, and :101; site/index.html:66 and :128; site/llms-summary.md:40 and :63. uv.lock and pyproject.toml hits are third-party versions such as ruff. | docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md | Do not global-replace 0.17.0. Replace only 'the release after 0.17.0' phrases and the places in the wording finding. |
| horizon 62 line in state.md | docs/roadmaps/agentic-dataops/state.md:135 ends 'PR #20 open, all 8 CI jobs green on d93f9b7 first run (52338144342); not merged, no release'. PR #20 is merged as f8b8e25. Line :134 ('PR only, no release') is the historical planned entry. next-horizon-brief.md:5 still describes this release as future work. | docs/roadmaps/agentic-dataops/state.md | Change :135 to 'PR #20 merged as f8b8e25; released in horizon 63' or similar, naming the release only once done. Leave :134. Older 'not merged' lines (h27, h40-h44) are outside this task. |
| needs: green main at f8b8e25 | present: local HEAD and local origin/main are both f8b8e25. ci run 52446768014 succeeded with all 8 jobs green in about 18 minutes; pages run 52446768010 succeeded. .github, scripts, site, pyproject.toml and uv.lock are identical to v0.17.0. PyPI latest is 0.17.0; no 0.18 tag exists on origin. | .github/workflows/ci.yml | Start from f8b8e25. The release commit needs its own green ci and pages runs before the tag question. |
| needs: working release commands | present: h61 used `git push origin main` after yes 1; `gh run list --commit <sha>` until ci and pages were green; `git tag v0.17.0 <sha>` and, separately, `git push origin v0.17.0` after yes 2; then a clean Python 3.13 venv outside the repo with `uv pip install --no-cache adops==0.17.0`, `adops --version` and `adops validate`. Times: local unit suite 966 s, CI unit 22m09s, e2e 16m14s and 16m07s (30-minute limit), release under 1 minute. All first-run green. The h61 phase notes record no PyPI index lag; its plan only allowed for it. h39 needed attempt 2 after a PyPI upload outage. | docs/roadmaps/agentic-dataops/horizons/horizon-61-release-0-17-0-small-table-protection-roadmap.status.json | Reuse the sequence with v0.18.0, no --force and no --follow-tags. Retry the install on index lag; on an upload outage rerun only the failed job. |
| guard g11: tag publishes at once, site goes live earlier | release.yml checks only that the tag equals v + __version__, then builds and publishes; it does not check CI or wait for approval. pages.yml deploys on the main push, so in h61 the site said 0.17.0 for about 11h15m before PyPI had it, because the tag waited overnight for the second yes. | .github/workflows/release.yml | Keep two separate user questions. The first should say the public site will name 0.18.0 before PyPI has it; the second should quote green CI and say publishing is immediate and cannot be replaced. Ask for the second soon after CI is green. |
| guard g12: version test after the bump | tests/unit/test_package.py compares adops.__version__ with the installed distribution. adops is an editable install with a dynamic version, so its metadata can stay at 0.17.0 after the edit. uv.lock holds no adops version. | src/adops/__init__.py | After the bump, reinstall adops locally (for example `uv sync --locked --reinstall-package adops`), then run test_package.py before the full suite. uv.lock should show no diff. |
| needs: local test Postgres | present: container adops-test-pg is up and publishes port 55432. h61 discoveries say the unit suite takes about 16 minutes serially, sharding by file arguments broke conftest imports, and test_warehouse_lock, test_run_liveness and test_parallel_runs_postgres must each run alone. | docs/roadmaps/agentic-dataops/discoveries.md | Set ADOPS_TEST_POSTGRES_DSN and run the unit suite serially in the background. No container needs to be started or touched. |
| needs: clean commit scope | missing: the tree is not clean. Modified: docs/roadmaps/agentic-dataops/discoveries.md (marks h62 entries landed and shortens the flaky-test entry), tests/.DS_Store. Untracked: .DS_Store, docs/.DS_Store, docs/roadmaps/.tmp/. .DS_Store and .tmp are not ignored. The h61 release commit had 11 files, none under docs/roadmaps. | docs/roadmaps/agentic-dataops/discoveries.md | Stage files by name, never `git add -A`. Expected release commit: src/adops/__init__.py, README.md, GLOSSARY.md, ADR-0018, upgrade-a-server.md, site/index.html, site/llms-summary.md (ADR-0017 only if chosen). Put state.md and other roadmap files in a separate commit, and decide whether it goes in the same push, since the tag must be on a commit with its own green CI. |

## Repo guards this plan works under

| Id | Enforces | When | Source | Phases |
|---|---|---|---|---|
| g1 | 100% line+branch coverage of adops; Postgres tests need ADOPS_TEST_POSTGRES_DSN. | on pull request and push to main | .github/workflows/ci.yml (unit) + pyproject.toml [tool.coverage] | 1, 2 |
| g2 | Domain and application may not import frameworks, os, pathlib, etc. | unit job | tests/unit/application/test_application_purity.py, tests/unit/domain/test_domain_purity.py | — |
| g3 | Blocks a commit when staged *.md, docs *.json or site text files hold a public IP, EC2 hostname, AWS account id (any bare 12-digit number) or local .env value. | pre-commit | .githooks/pre-commit (core.hooksPath=.githooks) | 1, 2 |
| g4 | The same Identifier Guard over all tracked files in scope. | on pull request (ci.yml only) and push to main | .github/workflows/ci.yml (unit), .github/workflows/pages.yml | 1, 2 |
| g5 | The Connector Test Suite must pass on each real Source, 15 minutes per job. | on pull request and push to main | .github/workflows/ci.yml (connector-mysql x2, connector-mssql, connector-mongo, connector-community) | 1, 2 |
| g6 | Both Docker e2e matrix jobs must pass, 30 minutes each. | on pull request and push to main | .github/workflows/ci.yml (e2e) | 1, 2 |
| g7 | ruff rules E, F, W, I, B, UP; line length 100. | on lint | pyproject.toml [tool.ruff], .github/workflows/ci.yml (unit) | 1 |
| g8 | uv.lock must match pyproject.toml; the lock holds no adops version (editable, dynamic), so the bump should not change it. | on pull request and push to main | .github/workflows/ci.yml (every job), pages.yml | 1 |
| g9 | A fixed list of Project template files must be in the wheel. | on pull request and push to main | .github/workflows/ci.yml (unit) | — |
| g10 | The site build and link check must pass; ADRs, GLOSSARY and playbooks go live on push to main, before any tag. | on push to main | .github/workflows/pages.yml | 1, 2 |
| g11 | The tag must equal v + __version__ in src/adops/__init__.py; a pushed v* tag publishes to PyPI at once: the workflow does not check CI, and the GitHub environment pypi has no protection rules (checked 2026-12-30). | on tag v* | .github/workflows/release.yml | 1, 2 |
| g12 | adops.__version__ must equal the installed distribution's version, so reinstall adops locally after the bump. | unit job | tests/unit/test_package.py | 1, 2 |

## Out of Scope

- Any src change beyond the version line: h62 is merged and tested, and this release only ships it.
- Removing the exact count at a Full Refresh load, or MongoDB's count of documents that lack the cursor: both feed Checks and were kept by user decision.
- Turning a missing usable index into a stop: it stays a note in every Environment by user decision.
- Catalog queries for index states the libraries cannot show, or judging MongoDB index collation: these are recorded limits in ADR-0018.
- Accepting special but usable indexes, such as BRIN minmax_multi: a known limit that only gives an extra note.
- Changing the backfill rule or adding a switch to turn it off: the new stop is a user choice, so it is documented, not changed.
- Regenerating MAP.md: it is an old generated overview and not part of this release.
- Rewriting older upgrade notes, dated site history or past roadmap files: they are historical records. The one wrong horizon 62 line in state.md is the exception.
- Test, workflow or script changes, including wall-clock asserts and an approval step in release.yml: the release needs none.
- A release branch or PR, or an AWS Server trial: past releases went straight on main without either.
- Other open questions in blockers.md, such as the Free-Space multiplier and the Branch slice: they are unrelated to this release.
- Correct the ADR-0017 sentence that says a missing-index warning is deferred — fails 'needed now': it predates horizon 62 and does not make the 0.18.0 notes false; the planner chose to leave ADR-0017 alone.
- Mention in the README the second note, 'changed rows this run unknown' — fails 'needed now': the upgrade section is correct without it.
- Add a test for README wording and the README anchor linked from the playbook — fails 'needed now': this release keeps the heading and searches the wording by command.
- Add a CI check or approval step to release.yml — fails 'needed now': the second user yes after green CI covers this release, and the task asks for no workflow change.
- Detect index states the libraries do not show, such as a MySQL invisible index — fails 'needed now': these are recorded limits in ADR-0018, and this release only ships merged work.

## Success Criteria

- All of these hold: (1) src/adops/__init__.py says 0.18.0, and no other src, test, workflow, script, pyproject.toml or uv.lock change is made. (2) The README section 'Upgrading from 0.17.0: fewer whole-table counts' keeps its heading, drops the 'not published yet' paragraph and says 'From 0.18.0'. It still says that nothing reloads, that a Full Refresh counts the table once while it loads, that a missing usable index is only a note, and that a small backfill of a table over heavy_limit with no usable cursor index and no valid heavy: approval can newly stop everywhere except stage and prod. (3) The playbook bullet in docs/playbooks/upgrade-a-server.md starts 'For 0.17.0 to 0.18.0', and its link to the README heading still works. (4) GLOSSARY.md (lines 405 and 413) and ADR-0018 (line 15) say 'from 0.18.0'. (5) No current text in README, GLOSSARY, docs/adr, docs/playbooks or site says 'the release after 0.17.0', 'the release after it', 'From that release' or 'not published yet', including phrases split over two lines. (6) The README status line says 0.18.x, and site/index.html and site/llms-summary.md each have a dated 0.18 re-check line. (7) The horizon 62 completed line in state.md says PR #20 is merged to main as f8b8e25 with CI and pages green, and no longer says 'open' or 'not merged'. (8) The user said yes before the push and again before the tag. (9) All 8 ci.yml jobs and pages.yml are green on the exact tagged commit, release.yml publishes from tag v0.18.0, a clean Python 3.13 install from PyPI prints 0.18.0, and the live site shows 0.18.
- Change version and upgrade notes to 0.18.0: One local, unpushed 7-file commit on main that sets version 0.18.0 and carries the final release notes, with all local gates and the stale-wording search clean.
- Test and publish adops 0.18.0 to PyPI: adops 0.18.0 on PyPI, published from tag v0.18.0 on the main commit whose 8 ci.yml jobs and pages.yml are all green.

## Candid Review

Verdict: Go. Biggest worry: The planned README fix is itself too narrow: it says the backfill stop is new 'only' for index kinds listed above, but invalid, text_pattern_ops, SPATIAL and columnstore indexes also newly count as none (source_statistics.py:137-156). Fixed in phase 1 before the gate.

**Size checks**

- Package files uploaded to PyPI. This release adds one version line and wording, so the size should barely change; nothing in the product grows. 0.17.0 on PyPI: wheel 340,656 bytes + sdist 1,089,870 bytes = 1,430,526 bytes (PyPI JSON) x 1 new release = about 1.4 MB Limit: PyPI default limits, from general knowledge and not looked up here: 100 MB per file, 10 GB per project — ok
- CI job time on the release commit. This is a wait, not stored data, so the 2x storage rule does not apply; the release adds no test, so no growth is expected. Run 52446768014 on f8b8e25: slowest e2e 16m34s x 1 run = 55% of its limit; slowest connector job (mssql) 3m56s = 26% of its limit; unit 17m31s Limit: ci.yml timeout-minutes: 30 for e2e, 15 for connector jobs; no timeout-minutes is set for the unit job — ok

## Alignment Preview

The user accepted the first preview, with both suggestions of the review already folded in:

- The backfill sentence does not claim that the listed index kinds are the only ones affected.
- The Postgres index example says to run it outside a transaction and what to do if the build fails.

## Quality Gate

Lite path. One review pass: 0 blockers, 1 major (phase 2 allowed one rerun but its pass rule then failed the phase). It was fixed in place without a separate repair call, with two smaller gaps: the PyPI text search joins split lines, and the state.md correction promised to the user is now checked. That last one is a deliberate exception to the rule that grading skips project notes. The fixes were not reviewed again. Final verdict: passed.

## Cost

7 helper calls (memory, analysis, discovery, steps, candid review, rubrics, final review) against a budget of 7–9.

## Full analysis

Domain shape: technical — The task is about release machinery and documentation wording; it adds no new domain rule or behaviour.

| Term | Meaning |
|---|---|
| Release Commit | The one commit on main that says 0.18.0, passes all CI jobs and carries tag v0.18.0. |
| Upgrade note | The README section 'Upgrading from 0.17.0' and its short bullet in the upgrade-a-server playbook. |
| Pending-release wording | Text such as 'the release after 0.17.0' or 'not published yet' that must become 0.18.0 or go away. |
| One-row check | The read of a single row before a SQL Sync that tells whether the table is empty, in place of a whole-table count. |
| Usable cursor index | An index led by the cursor that can serve the filter 'cursor at or after the saved value'; any other index counts as no index. |
| Cursor Index Warning | The note an Incremental table gets when its cursor has no usable index on the Source; it never stops a run. |
| Heavy Read | A Sync table read bigger than heavy_limit; without a valid heavy: approval it stops the Step everywhere except stage and prod. |
| Backfill | A re-read from an earlier cursor value with adops backfill; without a usable cursor index it is judged by the size of the whole table. |

**Assumptions**

- confirmed: The version is 0.18.0, a minor bump, because a small backfill of a big unapproved table can newly stop.
- confirmed: The user is asked before the push and again before the tag. The yes to planning is not a yes to push or publish.
- Input is main at f8b8e25, level with origin/main. It holds h62 (PR #20), with ci 52446768014 and pages 52446768010 green.
- Since v0.17.0 only 7 src files and their tests changed. .github, scripts, site, pyproject.toml and uv.lock are unchanged.
- The version line in src/adops/__init__.py is the only version source. uv.lock holds no adops version, so it should not change.
- adops must be reinstalled locally after the bump, because tests/unit/test_package.py compares __version__ with the installed version.
- Only README.md (515-518), GLOSSARY.md (405, 413), ADR-0018 (15) and upgrade-a-server.md (95) hold pending-release wording. A search across line breaks confirmed this.
- 'Up to 0.17.0' statements stay, because they are still true. The h60 text that says 'from 0.17.0' also stays.
- ADR-0018 gets only the version wording swap. The decision and its reasoning stay.
- confirmed: The README ties 'hidden index' to MongoDB only, because a MySQL invisible index is not detected.
- A release also updates the README status line to 0.18.x and adds a dated 0.18 re-check line to site/index.html and site/llms-summary.md, as in the last two releases. The task does not name this. Scores stay unless the re-check finds a reason to change one.
- The release goes straight on main, with no release branch or PR.
- The proof bar is the same as for 0.17.0: local gates, 8 CI jobs plus pages on the tagged commit, publish, clean 3.13 install.
- confirmed: The README says the backfill stop is new only for tables whose cursor-led indexes now count as unusable, and limits 'reads less' to SQL Sources and MongoDB Incremental runs.
- confirmed: The Postgres example uses CREATE INDEX CONCURRENTLY and claims only that a run can read just the changed rows.
- confirmed: Roadmap memory, including the horizon 62 line in state.md, is corrected in the closing commit after publishing, not in the release commit.

**Risks**

- A PyPI version can never be replaced and a pushed tag is never moved. A wrong note or version needs 0.18.1, so finish all wording before the tag.
- Pushing a v* tag publishes at once. release.yml does not check CI and has no approval step, so tag only after green CI and the second yes.
- The tag must equal v plus __version__. A tag on the wrong commit makes the release fail or ships the wrong code.
- The push to main makes the site and README say 0.18.0 before PyPI has it. Keep the gap short. If CI fails or the user says no to the tag, the public docs are ahead of the package.
- The backfill stop is the one change that can break a user's routine. If the note is softened or shortened too much, users meet the stop without warning.
- The notes could promise too much. adops cannot detect some unusable indexes, such as a MySQL invisible or a disabled SQL Server index. Keep the link to the limits in ADR-0018.
- The notes could also say counting is gone. A Full Refresh still counts once at load, and a MongoDB Incremental run still counts documents that lack the cursor.
- Changing the README upgrade heading would break the link from upgrade-a-server.md:101. No test checks that link. Keep the heading.
- A one-line grep can miss phrases split over two lines. Search across line breaks.
- A slow or flaky CI job can delay the tag. Do not loosen a test or tag an older commit.
- The working tree has unrelated files (.DS_Store files and docs/roadmaps/.tmp). Stage explicit paths only.
- The Identifier Guard blocks a commit if a doc holds a bare 12-digit number or a public IP. Check the roadmap files too.
- memory.py compact can cut text from memory files. Check the git diff before the commit.
