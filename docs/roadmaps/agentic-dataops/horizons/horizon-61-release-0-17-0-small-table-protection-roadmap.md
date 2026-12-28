# Horizon 61: release adops 0.17.0

A horizon is one small, separately planned round of work.

## 🎯 What are we trying to achieve?

Publish adops 0.17.0 to PyPI, so that a failed run no longer costs users the rows of a small table. The upgrade notes are corrected first, because a published version can never be replaced. It is done when CI is green on the exact tagged commit, a clean install reports 0.17.0 and the live site shows it.

## 🧠 Why does this change need to happen?

The code is on main (horizon 60, PR #19), but PyPI still has 0.16.0 and the public docs speak of an unnamed later release. The notes also have three faults: the search for leftover schemas can list real data next to a DROP command, the disk check's limit is not explained, and the volume check's entry leaves out one case where a table goes missing.

## At a glance

- Phases: 2
- Complexity: Low
- Main risk: A PyPI version can never be replaced, so a wrong note or version needs another release. Finish all wording before the tag.
- Quality target: every local gate, all 8 CI jobs and the site build green on the tagged commit
- Testing focus: the new query on DuckDB and Postgres, stale wording, exact-commit CI, a clean install, live pages
- The user is asked before the push and again before the tag

## Order of work

```
Phase 1 — Change version and upgrade notes to 0.17.0
        ↓  (Phase 2 publishes exactly the commit Phase 1 makes)
Phase 2 — Test and publish adops 0.17.0 to PyPI
```

```mermaid
graph TD
  A["Change version and upgrade notes to 0.17.0 (bump-version-and-0-17-upgrade-notes)"] --> B["Test and publish adops 0.17.0 to PyPI (publish-adops-0-17-0)"]
```

### Phase 1 — Change version and upgrade notes to 0.17.0

Technical ID: `bump-version-and-0-17-upgrade-notes` · Release packaging and public wording · cross-cutting · small blast radius

**Goal:** src/adops/__init__.py says 0.17.0, every current document names 0.17.0 instead of 'the release after 0.16.0', and the upgrade notes give a safe way to find leftover staging schemas, the whole-Step disk-check limit and the heavy personal-data reload case, all in one local commit on main that is not pushed.

**Why:** A version on PyPI can never be replaced, so the version line and the notes must be right before publishing. The present note puts a loose schema search beside DROP SCHEMA ... CASCADE, which could lead a user to delete real raw data. This is one small slice across the version line and the public wording (one line of code, no behaviour change), so its layer is cross-cutting.

**Changes**

- Set `__version__ = "0.17.0"` in src/adops/__init__.py:1, then run `uv sync --reinstall-package adops`. This is the only src change; edit no test, workflow or script. Never do a blanket replacement of 0.16.0.
- FIRST re-run the narrower schema query on both engines before writing it as fact, and record both results in the ledger notes: `SELECT schema_name FROM information_schema.schemata WHERE schema_name ~ '^(br_[a-z0-9]+(_[a-z0-9]+)*__)?heavy_[a-z0-9_]+_[a-z2-7]{5}$'`. Use an in-memory DuckDB and a throwaway database on the local test Postgres (container adops-test-pg, port 55432); create the sample schemas there, run the query, then drop that database. It must list heavy_shop_ab2cd, br_fix_heavy_reads__heavy_shop_ab2cd and heavy_heavy_x_ab2cd; it must not list raw_heavy_x, raw_heavy_store, raw_heavy_x_staging, br_dev__raw_heavy_store, br_fix_heavy_reads__analytics, br_fix_heavy_reads__adops or heavy_shop. heavy_my_store (an old shared schema) and heavy_users_daily (a schema the user made) are listed too: those are the two known remaining false matches. Keep both anchors (^ and $), because Postgres `~` otherwise matches any part of a name.
- README.md:549-552: replace the `LIKE '%heavy_%'` query with that query and keep 'While no run is in progress', because the query also lists copies in use. Put a plain warning right beside the DROP: check each name before you drop it; a leftover is `heavy_<source>_<token>` (the token is 5 characters, a-z and 2-7), in a Branch with `br_<branch>__` in front; never drop a name that starts with `raw_`, with or without a Branch prefix, because that is real data (a Source named heavy_x has `raw_heavy_x`); an old shared `heavy_<source>` schema whose last word looks like a token, such as `heavy_my_store`, is listed too, so follow the 0.15.0 section for that schema; and so is a schema of your own such as `heavy_users_daily`. The rule to state: drop a schema only if the part between `heavy_` and the token is the name of a Source you use or used before (a very long name is cut) and you did not create the schema yourself.
- docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md:125: replace the same LIKE query with the tested one and add one short sentence: check each name, never drop one that starts with `raw_` (with or without a Branch prefix), and drop only one whose middle part is a Source name and that you did not create yourself. Keep the 'while no staged load is running' condition and the rest of the paragraph.
- README.md, item 1 of the 0.16.0 upgrade section (:525-538): say that when the Source can't give the size of one of these tables, however small, or the free disk can't be measured, the check is skipped for the whole Step, not only for that table; the read goes ahead, a Step note lists all the Step's Full Refresh tables that load through a Staging Copy, and the disk can still fill up. Quote the note as the code writes it: 'Free-Space Check could not measure the Source size or the free disk for <tables>; the read went ahead' (src/adops/domain/free_space.py:50-54). Do not call such a table 'light': an unknown size is its own outcome in src/adops/domain/heavy_read.py:256-265.
- GLOSSARY.md, Volume Anomaly Check entry (:291): add that a table being reloaded after a `pii:` or redaction change is not judged by this Check itself (src/adops/application/run_pipeline.py:698-706). A heavy one was dropped before the reload, so when another table or Check in its Step halts, it is missing until the next good run; a light one keeps the rows just loaded. Do not include primary-key retypes: those reloads exist only for Community tables.
- Add the same short correction, that the reloaded table itself is not judged and the halt comes from another table or Check in its Step, to docs/adr/0021-volume-anomaly-check-over-load-history.md:20 and docs/playbooks/promotion.md:475-476. Keep the rest of both passages, the ADR's dates and its decision.
- README.md version wording: :22 status to 0.17.x; :67-68 (split over two lines) small tables have it from 0.17.0; :515-516 remove the 'not published yet' paragraph; :518-519 'From that release' becomes 'From 0.17.0'; :790-791 (split, says 'release after it') light tables have it from 0.17.0. Keep the 'Up to 0.16.0' halves and the heading at :513 exactly, because docs/playbooks/upgrade-a-server.md:94 links to its anchor and no check covers that link.
- GLOSSARY.md:94 and :377, docs/adr/0004-duckdb-local-postgres-warehouse.md:5, docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md:5 and :129, docs/adr/0019-big-data-warehouse-deferred-until-a-named-trigger.md:5 and docs/adr/0021-volume-anomaly-check-over-load-history.md:20: replace only the phrase 'the release after 0.16.0' with 0.17.0, fitting the grammar. These are long one-line paragraphs; keep their dates and all other text.
- docs/playbooks/promotion.md:468 and :633-634 (split over two lines), docs/playbooks/upgrade-a-server.md:84 ('For 0.16.0 to the release after it (not published yet)' becomes 'For 0.16.0 to 0.17.0'), site/index.html:66 and site/llms-summary.md:39-41 (split, also says 'not published yet'): name 0.17.0. Rename no playbook heading.
- Leave the statements that are still true or historical: README :553 and the 0.15.0 upgrade section (:573-614); GLOSSARY :417, :429, :433; ADR-0018 :5 'fourth round, in 0.16.0', :31, :68, the second half of :129, :164; ADR-0021 :20 '(... up to 0.16.0 only a heavy ...)'; promotion.md :471-472; upgrade-a-server.md :67-83; the dated 0.16 re-checks at site/index.html:127 and site/llms-summary.md:61. Leave docs/roadmaps wording alone. Line numbers are from bf39512 and move as you edit, so find each place by its text.
- Add one re-check line for 0.17, dated the day the phase runs, after the 0.16 one in site/index.html (:127) and in site/llms-summary.md (:61 onward), with the same reason in both: scores kept; Reliability (a failed Full Refresh of a small SQL or MongoDB table now keeps yesterday's rows too, but there is still one VM and no failover). Change no score, competitor cell or price date, and do not create site/llms.txt; the build makes it.
- Run this search from the repo root; it also finds phrases split over lines, and must print 'clean' and exit 0: `python3 -c 'import re,sys,pathlib as p; fs=[p.Path("README.md"),p.Path("GLOSSARY.md"),*p.Path("docs/adr").glob("*.md"),*p.Path("docs/playbooks").glob("*.md"),p.Path("site/index.html"),p.Path("site/llms-summary.md")]; h=[f"{f}:{t.count(chr(10),0,m.start())+1}: {m.group()!r}" for f in fs for t in [f.read_text()] for m in re.finditer(r"release\s+after\s+(?:0\.16\.0|it\b)|not\s+published\s+yet|From\s+that\s+release|Status:\s+0\.16\.x|LIKE\s+.%heavy_%",t)]; print("\n".join(h) or "clean"); sys.exit(bool(h))'`. Then read `git diff` once to confirm that every statement listed as staying is unchanged.
- Run the local gates: `uv run ruff check`; `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit --cov --cov-report=term-missing` (100%); `uv run python scripts/identifier_guard.py`; `uv run python scripts/build_site.py` after the last wording edit (0 broken links, softwareVersion 0.17.0).
- Make one local commit on main, staging the 11 files by explicit path. Never stage docs/roadmaps/.tmp, any .DS_Store (tests/.DS_Store is already modified) or the already modified blockers.md and discoveries.md. Bypass no hook. Do not push.

**Files / areas**

- src/adops/__init__.py
- README.md
- GLOSSARY.md
- docs/adr/0004-duckdb-local-postgres-warehouse.md
- docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md
- docs/adr/0019-big-data-warehouse-deferred-until-a-named-trigger.md
- docs/adr/0021-volume-anomaly-check-over-load-history.md
- docs/playbooks/promotion.md
- docs/playbooks/upgrade-a-server.md
- site/index.html
- site/llms-summary.md

**How to verify**

- The published schema query and its warning cannot lead a reader to drop real data: Copy the SELECT from README.md (not from the plan) and run it on an in-memory DuckDB and on a throwaway database in the local test Postgres (port 55432), each holding these schemas: heavy_shop_ab2cd, br_fix_heavy_reads__heavy_shop_ab2cd, heavy_heavy_x_ab2cd, raw_heavy_x, raw_heavy_store, raw_heavy_x_staging, br_dev__raw_heavy_store, br_fix_heavy_reads__analytics, br_fix_heavy_reads__adops, heavy_shop, heavy_my_store, heavy_users_daily. Both engines list exactly heavy_shop_ab2cd, br_fix_heavy_reads__heavy_shop_ab2cd, heavy_heavy_x_ab2cd, heavy_my_store and heavy_users_daily.
- The disk-check and reload notes say what the code does: README.md, item 1 under 'Upgrading from 0.16.0', says one table whose size can't be measured, or a free disk that can't be measured, skips the check for the whole Step; the read goes ahead; and the disk can still fill up.
- Current text names 0.17.0, and true older statements stay: The multi-line Python search given in this phase's changes, run from the repo root, prints 'clean' and exits 0.
- One local commit: a version line, ten wording files and nothing else: `git show --name-only --format= HEAD` lists exactly: src/adops/__init__.py, README.md, GLOSSARY.md, the four ADR files 0004, 0018, 0019 and 0021, docs/playbooks/promotion.md, docs/playbooks/upgrade-a-server.md, site/index.html and site/llms-summary.md.
- Both site sources carry the same honest 0.17 re-check: site/index.html and site/llms-summary.md each have one new entry for 0.17, placed after the 0.16 entry and dated the day the phase ran.

**Done when:** One local, unpushed commit on main that sets version 0.17.0 and carries the corrected public wording, with all local gates and the stale-wording search clean. Every check under *How to verify* passes its bar.

**Depends on:** nothing — can start immediately

**Guards**

- g3: the pre-commit Identifier Guard scans the staged *.md, docs/** and site/** files; a rejected line is rephrased and the hook is never skipped.
- g4: the same guard runs over all tracked files locally (`uv run python scripts/identifier_guard.py`) before the commit, so CI sees no new hit.
- g10: `uv run python scripts/build_site.py` must report 0 broken links after the last edit; no playbook heading or the README upgrade heading is renamed.
- g11: __version__ is exactly 0.17.0, so the later tag v0.17.0 matches; no tag is made in this phase.
- g12: `uv sync --reinstall-package adops` runs after the bump so tests/unit/test_package.py sees 0.17.0 in the installed metadata.
- g1: the local unit run with 100% coverage passes before the commit; only the version line changes in src.
- g5: the connector jobs prove this commit in the publish phase, before the tag.
- g6: both e2e jobs prove this commit in the publish phase, before the tag.

<details><summary>Reference: full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| leftover-query-lists-only-staging-names | The SQL as printed in README.md finds leftover Staging Copies and never a raw_ schema on either engine, and the text beside the DROP says how to judge each listed name. 10 = the query copied out of README gives the expected list on DuckDB and Postgres, ADR-0018 has the same query and a short warning, and both known false matches are named in README; 8 = the same, but README names only one of the two false matches; below 8 = a raw_ schema is listed, the two files print different queries, or the warning is not beside the DROP. | Copy the SELECT from README.md (not from the plan) and run it on an in-memory DuckDB and on a throwaway database in the local test Postgres (port 55432), each holding these schemas: heavy_shop_ab2cd, br_fix_heavy_reads__heavy_shop_ab2cd, heavy_heavy_x_ab2cd, raw_heavy_x, raw_heavy_store, raw_heavy_x_staging, br_dev__raw_heavy_store, br_fix_heavy_reads__analytics, br_fix_heavy_reads__adops, heavy_shop, heavy_my_store, heavy_users_daily. Both engines list exactly heavy_shop_ab2cd, br_fix_heavy_reads__heavy_shop_ab2cd, heavy_heavy_x_ab2cd, heavy_my_store and heavy_users_daily.<br>The text in the same numbered item as `DROP SCHEMA heavy_<source>_<token> CASCADE` says to check each name first, that the token is 5 characters from a-z and 2-7, that a Branch puts `br_<branch>__` in front, and never to drop a name starting with `raw_`, with or without the Branch prefix.<br>The same item names `heavy_my_store` and `heavy_users_daily` (or equal examples) as false matches, and says to drop a schema only if its middle part is one of your Source names and you did not create it yourself.<br>The README item still says 'While no run is in progress', and the ADR-0018 known-limits paragraph still says 'while no staged load is running'.<br>docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md prints the same regular expression as README.md, with the `raw_` and Source-name warning, and `grep -rn "LIKE '%heavy_%'" README.md GLOSSARY.md docs/adr docs/playbooks site` finds nothing. | The trailing `$` or leading `^` is lost while editing: DuckDB still gives the right list because its `~` matches the whole string, but Postgres now lists real raw_ schemas. Only DuckDB was tested.<br>The warning names only raw_heavy_x, so a reader on a Branch drops br_dev__raw_heavy_store.<br>README gets the new query, but ADR-0018 keeps the LIKE query with no warning. | 9 |
| upgrade-claims-match-the-code | Every new behaviour sentence agrees with the code, in every file that tells it. 10 = README has the whole-Step limit with both causes and the exact note text, and GLOSSARY, ADR-0021 and promotion.md all say the reloaded table is not judged itself; 8 = all true, but one of ADR-0021 or promotion.md gives the correction without saying the halt comes from another table or Check; below 8 = any false sentence, or the GLOSSARY case is missing. | README.md, item 1 under 'Upgrading from 0.16.0', says one table whose size can't be measured, or a free disk that can't be measured, skips the check for the whole Step; the read goes ahead; and the disk can still fill up.<br>That item quotes the note as the code writes it: 'Free-Space Check could not measure the Source size or the free disk for <tables>; the read went ahead'. It says the note lists all of the Step's Full Refresh tables that load through a Staging Copy, not only the unmeasured one.<br>That item does not call the unmeasured table 'light': the code gives an unknown size its own outcome.<br>The GLOSSARY.md Volume Anomaly Check entry says a table reloaded after a `pii:` or redaction change is not judged by this Check itself; a heavy one was dropped first, so when another table or Check in its Step halts it is missing until the next good run; a light one keeps the rows just loaded.<br>The GLOSSARY entry does not give a primary-key retype as a cause of the missing heavy table.<br>docs/adr/0021-volume-anomaly-check-over-load-history.md and docs/playbooks/promotion.md each say, in the passage about the dropped-first table, that the reloaded table is not judged itself and that the halt comes from another table or Check in its Step. | README says 'that table skips the disk check', so a reader believes the Step's other tables are still protected.<br>The ADR-0021 sentence is copied into GLOSSARY unchanged, so it still reads as if the reloaded table's own row count caused the halt.<br>The note is paraphrased, so a user who searches the README for the message in the run report finds nothing. | 9 |
| release-wording-names-0-17-0 | No current document points at an unnamed future release, and no still-true sentence about 0.16.0 or earlier was changed. 10 = the multi-line search prints 'clean', the diff touches only planned passages, and every changed sentence reads correctly; 8 = the same, with one clumsy but true sentence; below 8 = any stale phrase left, or a historical statement rewritten. | The multi-line Python search given in this phase's changes, run from the repo root, prints 'clean' and exits 0.<br>`grep -n 'Status: 0.17.x' README.md` finds the status line, and the 'Upgrading from 0.16.0' section no longer says that `uv tool install adops` still gives you 0.16.0.<br>README.md, site/index.html and site/llms-summary.md still each say that up to 0.16.0 only Heavy Reads had this, and now say small or light tables have it from 0.17.0.<br>`git show HEAD -- README.md` changes no line from the heading of the 0.15.0 upgrade section down to the next upgrade heading, and leaves the '0.16.0 and earlier kept a second copy' sentence as it was.<br>The README heading '### Upgrading from 0.16.0: small tables keep yesterday's rows' is unchanged, because docs/playbooks/upgrade-a-server.md links to its anchor and no check covers that link.<br>`git show HEAD --word-diff -- docs/adr/0004-duckdb-local-postgres-warehouse.md docs/adr/0019-big-data-warehouse-deferred-until-a-named-trigger.md` shows only the version phrase changed, with the dates as before. | A line-by-line grep is used, so the phrases split over two lines in README.md, promotion.md or llms-summary.md are missed.<br>A blanket replacement turns 'up to 0.16.0 only Heavy Reads' into 'up to 0.17.0', which is false.<br>The heading is changed to 'Upgrading to 0.17.0', which silently breaks the playbook link while the site build still reports 0 broken links. | 9 |
| release-commit-is-one-version-line-plus-wording | The commit that will be tagged holds only the planned files, and the version agrees where it is read. 10 = exactly the 11 planned files, one changed src line, and installed metadata and built site both say 0.17.0; 8 = the same with one extra wording file that the search showed was needed; below 8 = any other src, test, script or workflow change, a stray file, or a push. | `git show --name-only --format= HEAD` lists exactly: src/adops/__init__.py, README.md, GLOSSARY.md, the four ADR files 0004, 0018, 0019 and 0021, docs/playbooks/promotion.md, docs/playbooks/upgrade-a-server.md, site/index.html and site/llms-summary.md.<br>`git diff HEAD~1 HEAD -- src` shows one line replaced: `__version__ = "0.16.0"` became `__version__ = "0.17.0"`.<br>`uv run python -c "import importlib.metadata as m; print(m.version('adops'))"` prints 0.17.0.<br>After `uv run python scripts/build_site.py`, run on the committed files, `grep softwareVersion _site/index.html` shows 0.17.0.<br>`git log origin/main..main --oneline` shows only this commit, and `git tag -l v0.17.0` prints nothing. | `git commit -a` sweeps in tests/.DS_Store, blockers.md and discoveries.md, which were already modified.<br>The version is bumped without reinstalling, so the metadata still says 0.16.0.<br>A one-word fix in a shipped template under src/adops/templates goes in with the release. | 9 |
| site-recheck-lines-agree | The two site sources tell one story and claim no more than the release gives. 10 = both have a dated 0.17 entry after the 0.16 one with the same reason and its limits, and no score, competitor or price text changed; 8 = the same facts, but one file states the reason less fully; below 8 = one file has no entry, the 0.16 entry was rewritten, or a score changed. | site/index.html and site/llms-summary.md each have one new entry for 0.17, placed after the 0.16 entry and dated the day the phase ran.<br>Both entries say the scores are kept, that a failed Full Refresh of a small SQL or MongoDB table now keeps yesterday's rows too, and that there is still one VM and no failover.<br>The 0.16 entry dated 2026-12-26 is unchanged in both files, including its remark that light tables had no Yesterday's Table guarantee.<br>`git show HEAD -- site` changes no score, competitor cell or price date, and `git ls-files site \| grep 'llms.txt'` finds nothing. | The 0.16 remark about light tables is edited to match the new behaviour, so the dated history becomes false.<br>The entry says 'every small table' and so also claims the guarantee for Community and Incremental tables.<br>Only index.html gets the entry, so llms.txt still ends at 0.16. | 8 |

Hint for a fix: The likeliest failure is a new sentence that is slightly false (one table instead of the whole Step, or the reloaded table causing its own halt) or a stale phrase split over two lines; compare the sentence with run_pipeline.py and free_space.py, then rerun the multi-line search and the site build.

</details>

### Phase 2 — Test and publish adops 0.17.0 to PyPI

Technical ID: `publish-adops-0-17-0` · Release pipeline (CI, tag, PyPI, GitHub Pages) · cross-cutting · medium blast radius

**Goal:** After a user yes the local commit is pushed to main and all 8 ci.yml jobs and pages.yml pass on that exact commit; after a second, separate yes tag v0.17.0 on it makes release.yml publish adops 0.17.0. A clean Python 3.13 install reports 0.17.0 and validates a small Project, and the live site shows 0.17.0.

**Why:** Pushing changes the public site, and pushing the tag uploads a package version that can never be replaced. Each step therefore needs its own yes from the user, and the tag needs green tests on the exact commit being released.

**Changes**

- Before the push, run `git fetch origin` and check that origin/main is still bf39512 with green ci and pages runs, that only the release commit is ahead (`git log origin/main..main --oneline`), and that `git diff v0.16.0..main -- .github scripts` is empty. If main moved or a job is red, diagnose before pushing.
- Run the local gates and the stale-wording search from the earlier phase again on the release commit. Then ask the user for the first yes, saying that the push makes the public site say 0.17.0 while PyPI still has 0.16.0. After the yes, run `git push origin main` (fast-forward, no force, no --follow-tags).
- Wait until all 8 ci.yml jobs (unit, e2e DuckDB, e2e Postgres, connector-mysql MySQL 8.4, connector-mysql MariaDB 11.4, connector-mssql, connector-mongo, connector-community) and pages.yml are green on that exact commit (`gh run list --commit <sha>`). Record run ids and e2e durations (0.16.0 took 14m55s and 16m02s of the 30-minute limit).
- One rerun on the same commit is allowed for an infrastructure timeout. A real failure is diagnosed and fixed in a new commit, which goes back to the first ask. Loosen no timeout or wall-clock assert, and never tag an older commit.
- Check that `git show <sha>:src/adops/__init__.py` reads 0.17.0. Then ask the user for the second, separate yes, quoting the green CI result and saying that release.yml publishes at once with no approval step. After the yes, run `git tag v0.17.0 <sha>` and, as a separate command, `git push origin v0.17.0`; watch release.yml through its version check and publish. On an upload outage rerun only the failed job.
- In a new directory under the scratchpad, outside the repo, make a Python 3.13 venv and run `uv pip install --no-cache adops==0.17.0`, waiting and retrying on PyPI index lag. Check that `adops --version` prints 0.17.0.
- Recreate the small validation Project there; it does not exist as files. Use a Community Source pinned to source-faker 7.2.4 with table purchases, mode incremental, primary_key id and cursor updated_at; tests/unit/interface/test_validate_command.py and tests/connectors/test_community_sources.py show the YAML. `adops validate` must exit 0 and create no .adops folder. Record that this proves install and validate only; the new small-table behaviour is proved by the unit, connector and e2e jobs.
- Check with curl that the live home page shows softwareVersion 0.17.0 and the 0.17 re-check line, that llms.txt has the 0.17 line, and that the published ADR-0018 page no longer has the LIKE query.
- Closure steps inside this phase: record the tag SHA and run ids in state.md and one decisions.md line, and commit with explicit paths, together with this horizon's own roadmap and ledger files and the memory clean-up from its planning run (blockers.md, discoveries.md, archive/discoveries-through-horizon-56.md, next-horizon-brief.md). Never stage docs/roadmaps/.tmp or a .DS_Store. Push the closure commit only after asking the user.

**Files / areas**

- docs/roadmaps/agentic-dataops/state.md (closure record: run ids and tag SHA only)
- docs/roadmaps/agentic-dataops/decisions.md (one closure line)
- docs/roadmaps/agentic-dataops/ (this horizon's roadmap and ledger files, and the planning run's memory clean-up)

**How to verify**

- v0.17.0 is on the exact commit where every job passed: `git rev-list -n1 v0.17.0` prints the SHA of the release commit, and `git show v0.17.0:src/adops/__init__.py` prints `__version__ = "0.17.0"`.
- The push and the tag each waited for their own yes: The session shows two user answers: one before `git push origin main`, and a later one before `git push origin v0.17.0`.
- A new user can install 0.17.0 and validate a Project: In a new venv outside the repo, `python --version` prints 3.13.x and `uv pip install --no-cache adops==0.17.0` succeeds.
- The public pages carry 0.17.0 and the safe wording: `curl -s https://basiliskin.github.io/agentic-data-ops/ | grep softwareVersion` shows 0.17.0, and the same page contains the 0.17 re-check line.

**Done when:** adops 0.17.0 on PyPI, published from tag v0.17.0 on the main commit whose 8 ci.yml jobs and pages.yml are all green. Every check under *How to verify* passes its bar.

**Depends on:** Change version and upgrade notes to 0.17.0

**Guards**

- g3: the pre-commit Identifier Guard scans the closure files, which hold only run ids and commit ids; the hook is never skipped.
- g4: the same guard must be green in the unit job and pages.yml on the release commit before the tag.
- g10: pages.yml must be green on the release commit; it deploys on the push, so the time from push to publish is kept short.
- g11: the tag v0.17.0 must equal v + __version__; it is pushed only after green CI and the second yes, because it publishes at once.
- g12: the unit job on the release commit runs tests/unit/test_package.py and must be green before the tag.

**Rollback:** Before the tag: revert the release commit with a new commit and push it after a user yes, which restores the site. After publishing: 0.17.0 cannot be replaced; after a user yes, yank it on PyPI and publish a fixed 0.17.1.

<details><summary>Reference: full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| tag-v0-17-0-on-fully-green-commit | The published package comes from a commit that CI proved, with no loosened check. 10 = all 8 ci.yml jobs and pages.yml are green on the tagged SHA and release.yml passed; 8 = the same after one rerun for an infrastructure timeout; below 8 = a red or missing job, green runs that belong to another SHA, or a changed timeout or test limit. | `git rev-list -n1 v0.17.0` prints the SHA of the release commit, and `git show v0.17.0:src/adops/__init__.py` prints `__version__ = "0.17.0"`.<br>`gh run list --commit <sha> --workflow ci.yml` shows success, and `gh run view <run id>` lists 8 green jobs: unit, two e2e jobs (DuckDB and Postgres), two connector-mysql jobs (MySQL 8.4 and MariaDB 11.4), connector-mssql, connector-mongo and connector-community.<br>`gh run list --commit <sha> --workflow pages.yml` shows success.<br>`gh run list --workflow release.yml` shows a success for v0.17.0, with the steps 'Tag matches package version' and 'Publish' both green.<br>`git diff v0.16.0 v0.17.0 -- .github scripts` prints nothing. | CI fails and is fixed in a second commit, but the tag still goes on the first SHA noted earlier.<br>The run is judged by its first finished jobs while an e2e job, which takes about 15 minutes, is still running.<br>A real test failure is rerun until it passes and recorded as an infrastructure timeout. | 9 |
| two-separate-approvals | Two steps that others can see each follow a separate answer from the user, in the right order. 10 = one yes before the push to main and another after green CI and before the tag push, with the CI result quoted in the second question; 8 = both given in the right order, but the second question did not quote the CI result; below 8 = one yes used for both, or either step done first. | The session shows two user answers: one before `git push origin main`, and a later one before `git push origin v0.17.0`.<br>`gh run view` times show that release.yml started after both ci.yml and pages.yml had completed on the tagged SHA.<br>The first question said that the site will show 0.17.0 while PyPI still has 0.16.0; the second said that release.yml publishes at once and a version can't be replaced.<br>The branch and the tag were pushed with two separate commands, without --force or --follow-tags.<br>If a fix commit was needed after the first push, it had its own yes before it was pushed. | The user's earlier approval of the plan is treated as the yes for the push.<br>CI fails, a fix is pushed under the first yes, and the user is never asked again.<br>The tag question is asked while the e2e jobs are still running. | 9 |
| clean-install-from-pypi | The package on PyPI works with nothing from the repo. 10 = a new Python 3.13 venv outside the repo installs from PyPI, reports 0.17.0 and validates the Incremental Community Project with no .adops folder made; 8 = the same, but .adops was not checked; below 8 = installed from the repo or a local wheel, or validate was skipped. | In a new venv outside the repo, `python --version` prints 3.13.x and `uv pip install --no-cache adops==0.17.0` succeeds.<br>That venv's own `adops --version` prints 0.17.0.<br>`adops validate` exits 0 in a small Project with a Community Source pinned to source-faker 7.2.4 and the table purchases set to mode incremental, primary_key id and cursor updated_at.<br>After validate, `ls -a` in that Project shows no .adops folder.<br>The result is reported as proof of install and validate only, not of the new small-table behaviour. | The `adops` on PATH from the repo or a uv tool install is run instead of the new venv's one.<br>The first install fails because the PyPI index is late, and the check is dropped instead of tried again.<br>The Project uses a plain Full Refresh table, so the cursor and primary_key settings are never validated. | 8 |
| live-pages-show-corrected-notes | What a user reads online is what was released. 10 = the home page, llms.txt and the ADR-0018 page all pass the checks below after publishing; 8 = all pass, but one was checked only before the package was published; below 8 = any page is old or was not checked. | `curl -s https://basiliskin.github.io/agentic-data-ops/ \| grep softwareVersion` shows 0.17.0, and the same page contains the 0.17 re-check line.<br>`curl -s https://basiliskin.github.io/agentic-data-ops/llms.txt` contains the 0.17 re-check line.<br>`curl -sf https://basiliskin.github.io/agentic-data-ops/docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.html` succeeds, its output has no `%heavy_%`, and it contains the new query's `{5}` pattern.<br>`curl -s https://pypi.org/pypi/adops/json` gives 0.17.0 as the latest version, and its description contains 'Status: 0.17.x'. | The ADR check uses a wrong address: the 404 page has no LIKE query either, so the check passes without proving anything.<br>The home page is read from a cache before the new deploy is live and is reported as wrong or right by mistake.<br>Only the version is checked, so nobody notices that llms.txt lacks the 0.17 line. | 8 |

Hint for a fix: The likeliest failure is an infrastructure timeout in a slow CI job or PyPI index lag at the clean install; rerun that job once on the same commit or wait and retry the install, and take any real fix back to the first ask in a new commit.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| conflict: volume_anomaly on a reloaded table | The reloaded table can never cause a volume_anomaly halt itself: _volume_check returns SKIPPED for any table in `reloaded` ('volume_anomaly skipped — a pii change reloads this table', run_pipeline.py:698-706; tested at tests/unit/application/test_run_pipeline.py:4624, 4992, 5110). The table is still missing if ANOTHER table of the same Step halts, or another Check fails, because Checks are judged for the whole Step before the Swap and every staged copy is then discarded (:576-590). | src/adops/application/run_pipeline.py | Word the GLOSSARY case as: a heavy table being reloaded after a pii or redaction change is not judged itself, but was dropped first, so when another table of its Step halts it is missing until the next good run. Do not copy ADR-0021:20 unchanged: it omits the skip. promotion.md:475-476 has the same omission; a short fix there is optional. |
| Q4 drop before load, heavy and light | Order for a reload: take the Heavy Read Slot and re-check disk (run_pipeline.py:558-561), then _drop_for_reload (:564), then load (:577), Checks (:581), Swap (:587). The drop is real: dlt_sync.py:311-322 -> pii_reset.py reset_table:20-37 -> raw_tables.py drop_loaded_table:112-115 (Child tables too). HEAVY pii/redaction/key kinds are in STAGED_KINDS, so rows go to the Staging Copy and a halt discards it: table missing. LIGHT ones are not in LIGHT_STAGED_KINDS (heavy_read.py:287-314), so they load straight into the visible table: a halt after the load leaves the new rows, a failed load can leave it missing. Key-retype reloads exist only for Community tables (run_pipeline.py:634-639), which are never judged heavy or staged. | src/adops/application/run_pipeline.py | The missing-after-a-halt case is heavy SQL/MongoDB pii or redaction reloads only. The GLOSSARY should also say a light reload keeps the rows just loaded. Do not attribute the heavy case to primary-key retypes. |
| Q1 README lines to change | (a) :22 'Status: 0.16.x. Works end to end on the demo shop'. (b) :67-68 split: 'Up to 0.16.0 / this holds for Heavy Reads only; small tables get it with the release after 0.16.0'. (c) :515-516 'This is not published yet. It comes with the release after 0.16.0, and `uv tool install adops` / still gives you 0.16.0' (delete or replace). (d) :518-519 'From that release every Full Refresh table ... loads into a hidden Staging' ('that release' loses its referent). (e) :790-791 split: '(up to 0.16.0 for heavy tables only; light ones follow in the / release after it)'. | README.md | Edit all five. (e) reads 'release after it', so a search for 'release after 0.16.0' misses it. Suggested form: 'From 0.17.0 ...; up to 0.16.0 only Heavy Reads'. |
| Q1 GLOSSARY and ADR lines to change | GLOSSARY.md:94 'so does a light one from the release after 0.16.0; an Incremental run'; :377 'as a light one does from the release after 0.16.0; only a heavy'. docs/adr/0004-duckdb-local-postgres-warehouse.md:5 'Corrected 2026-12-27: from the release after 0.16.0 light Full Refresh tables'. docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md:5 (end of a long paragraph) 'and a Swap too; it comes with the release after 0.16.0'; :129 'Decided on 2026-12-26. It comes with the release after 0.16.0; in 0.16.0 and earlier only'. docs/adr/0019-big-data-warehouse-deferred-until-a-named-trigger.md:5 'from the release after 0.16.0 every Full Refresh of a SQL or MongoDB'. docs/adr/0021-volume-anomaly-check-over-load-history.md:20 'From the release after 0.16.0 a Full Refresh table of a SQL'. | GLOSSARY.md | Two GLOSSARY and five ADR places. They sit inside very long single-line paragraphs: replace only the phrase and keep the dates and original text. |
| Q1 playbook and site lines to change | docs/playbooks/promotion.md:468 'the Reverse Sync. From the release after 0.16.0:'; :633-634 split '(From the release / after 0.16.0 a full refresh of a SQL or MongoDB table goes'. docs/playbooks/upgrade-a-server.md:84 'For 0.16.0 to the release after it (not published yet) there is nothing to edit'. site/index.html:66 'small tables get it with the release after 0.16.0. Personal-data and'. site/llms-summary.md:39-41 split: 'light tables get it with the release after 0.16.0 (not published / yet)'. | docs/playbooks/promotion.md | Five more places. Verify with a whitespace-tolerant multi-line search for release\s+after and not\s+published\s+yet over README, GLOSSARY, docs/adr, docs/playbooks and site, not a line grep. |
| Q1 src and tests | A multi-line search of tracked src/adops/** (templates and shipped skills included), tests/ and scripts/ found no 'release after 0.16.0' or 'not published yet' wording. The only current version literal is src/adops/__init__.py:1. Other hits are unrelated: otel image 0.166.0, ruff 0.17.5 in pyproject.toml/uv.lock, h11 and giturlparse 0.16.0 in uv.lock, and 'next release' in adops-breaking-change/SKILL.md:125 (the user's own Project release). | src/adops/__init__.py | One src line changes. Never do a blanket 0.16.0 replacement. |
| Q1 statements that stay | Still true: README :553 ('0.16.0 and earlier kept a second copy'), :573-614 (the 0.15.0 to 0.16.0 section); GLOSSARY :417, :429, :433 ('up to 0.16.0, only ...'); ADR-0018 :5 'fourth round, in 0.16.0', :31, :68, :129 second half, :164; ADR-0021 :20 '(... up to 0.16.0 only a heavy ...)'; promotion.md :471-472; upgrade-a-server.md :67-83; the 'Up to 0.16.0' halves of README :67, README :790, site/index.html :66 and llms-summary.md :39. The heading README :513 and link upgrade-a-server.md :94 stay. The dated 0.16 re-checks (site/index.html:127, llms-summary.md:61) say light tables have no Yesterday's Table guarantee: history, keep. | README.md | Keep these. Add a new dated 0.17 re-check line after the 0.16 one in both site files, with matching reasons, so the old remark is superseded rather than rewritten. |
| Q2 how the names are built | Staging Copy = <prefix>heavy_<source>_<token>: 5 characters, lowercase base32 (a-z, 2-7), from sha256 of pipeline, step and source; the part before the token is cut to 57 bytes (staging_load.py:31, 136-150). Raw schema = <prefix>raw_<source>. Prefix is empty, or br_<branch>__ in a Branch; the sanitized branch part uses only a-z, 0-9 and single underscores (branch_environment.py:25-45, 48-49, 69-78). Source names match ^[a-z][a-z0-9_]*$ (domain/names.py:1). | src/adops/infrastructure/staging_load.py | Reader rule: after removing an optional br_<branch>__ prefix, a leftover STARTS with heavy_ and ends in _ plus 5 characters from a-z and 2-7; a raw schema starts with raw_. A Source named heavy_x has raw_heavy_x (real data) and heavy_heavy_x_<token> (Staging Copy). |
| Q2 false matches of LIKE '%heavy_%' | In the query `_` matches any one character and % any prefix, so it also lists: raw_heavy_x and raw_heavy_x_staging, raw_heavyduty, raw_top_heavy_x, br_<branch>__raw_heavy_x, and EVERY schema of a Branch whose name contains 'heavy' plus another character, e.g. br_fix_heavy_reads__analytics or __adops. It also lists the old shared heavy_<source> and any schema of the user's own with that text. I ran the LIKE on DuckDB 1.5.6 and Postgres 17 with sample names from most of these groups; all matched. | README.md | The warning belongs directly beside the SQL at README:549-552: drop only names that fit the pattern, never one starting with raw_. Mention Branch schemas as well as raw_heavy_x. |
| Q2 narrower query | This works on both engines (run on DuckDB 1.5.6 and on Postgres 17 with sample names): SELECT schema_name FROM information_schema.schemata WHERE schema_name ~ '^(br_[a-z0-9]+(_[a-z0-9]+)*__)?heavy_[a-z0-9_]+_[a-z2-7]{5}$'. It matched heavy_shop_ab2cd and br_fix_heavy_reads__heavy_shop_ab2cd, and rejected raw_heavy_x, raw_heavy_store and the Branch analytics schema. Keep both anchors: DuckDB's ~ matches the whole string, Postgres's ~ matches any part. Remaining false match: an old shared heavy_<source> whose last word looks like a token (heavy_my_store). | README.md | Option for the planner: replace the LIKE with this query and keep the warning, or keep LIKE and add only the warning (what the task literally asks). Even the narrow query needs the 'while no run is in progress' condition, because it lists copies in use. |
| Q2 same query elsewhere | ADR-0018:125 repeats `LIKE '%heavy_%'` 'lists them all while no staged load is running' with no warning. upgrade-a-server.md:91-94 mentions dropping heavy_<source>_<token> by hand but gives no query and links to the README. tests/connectors/test_staged_loads.py:99 uses LIKE 'heavy_%' in a test only. | docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md | Give ADR-0018:125 the same short warning or query. The playbook needs none; leave the test alone. |
| Q3 when each Free-Space note shows | Caller: _check_free_space (run_pipeline.py:488-509), run before any read (:463) and again before a reload's drop (:561). No staged table: nothing. Not DuckDB: 'Free-Space Check skipped on Postgres' only if the Step stages a heavy table (:494-497). DuckDB: SHORT stops the Step (:504-506); UNKNOWN adds 'Free-Space Check could not measure the Source size or the free disk for <tables>; the read went ahead' (:507, free_space.py:50-54). UNKNOWN means any staged size is None, or disk_usage raised OSError on the DuckDB or .adops folder (disk_space.py:15-23). The note is added once, not twice. | src/adops/application/run_pipeline.py | The upgrade note can quote this message. It covers both causes, so mention the unmeasured disk too. |
| Q3 one unmeasured table skips the whole Step | Confirmed: staged_bytes sums all staged tables (heavy_reads.py:210-213) and total_bytes returns None at the first None (free_space.py:23-30), so judge_free_space gives UNKNOWN for the Step even if the other tables alone would not fit. The note lists ALL staged tables, not the unmeasured one. Unmeasured Incremental and Community tables do not count, because they are not staged. | src/adops/application/heavy_reads.py | Say: if the Source cannot give the size of one of these tables, the check is skipped for the whole Step, the read goes ahead, and a Step note lists all its Full Refresh tables. The disk can then still fill up. |
| conflict: 'unmeasured light table' | A table whose byte size is unknown is not judged light: _judge_table_size returns SIZE_UNKNOWN when rows or bytes are None and nothing is over the limit (heavy_read.py:256-265). SIZE_UNKNOWN is in STAGED_OUTCOMES and, for a Full Refresh, needs the Heavy Read Slot (:279-289). On Postgres it therefore also triggers the 'skipped' note. | src/adops/domain/heavy_read.py | Write 'a table whose size can't be measured, however small', not 'a light table'. Do not say such a table gets no heavy treatment. |
| Q5 tests and scripts on wording, anchors, version | No test or script found that checks the README, GLOSSARY or ADR wording, or the README anchor. test_release_command.py:355-376 checks that playbook sections quoted by stop messages are still headings. The version is checked dynamically: tests/unit/test_package.py:7 plus init, upgrade, validate, run and cli tests use __version__; tests/e2e/test_server.py:108; release.yml:20-24 (tag). tests/unit/domain/test_free_space.py:67-69 fixes the two note texts. | tests/unit/test_package.py | Bumping needs no test edits, but run uv sync (or reinstall) so the installed metadata says 0.17.0. Stale wording will not fail CI, so the plan needs its own multi-line search as a gate. Do not rename playbook headings. |
| Q5 build_site.py and the README heading | build_site.py publishes only docs/playbooks, docs/adr and GLOSSARY.md (:38-39), not README. check_links skips links with a scheme or host (:151-156), so the README anchor link at upgrade-a-server.md:94 is never checked. softwareVersion comes from src/adops/__init__.py (:263-268, :283). | scripts/build_site.py | Keep the README:513 heading unchanged: a rename would silently break the playbook link. The site version follows the bump with no site edit; only the wording and the 0.17 re-check lines are manual. |
| guard g3/g10: docs edits and Pages | Edited *.md, docs/** and site/** pass the Identifier Guard at commit and in CI, and a push to main deploys the site before any tag. site/llms-summary.md is the source of both llms.txt and llms-full.txt (build_site.py:343-360). | scripts/build_site.py | Run the guard and the site build locally before the push. From the push until the PyPI publish the public site says 0.17.0 while PyPI has 0.16.0, so keep that gap short. |
| needs: green main with h60 | present: local main and origin/main are both bf39512; its ci run 52101001263 and pages run 52101001247 succeeded, as did ci 52100950652 on ef061c8. `git diff v0.16.0..main -- .github scripts` is empty. PyPI's latest version is 0.16.0. | .github/workflows/ci.yml | The release can start from main as is. If main moves or turns red, diagnose before pushing. |
| needs: working release commands | present: horizon 59 phase 2 records push of 85ea42f after yes #1, ci 51975990798 (8 jobs) and pages 51975990854 green first run, tag v0.16.0 after yes #2 as a separate command, release 51978556217 success. Its roadmap .json phase publish-adops-0-16-0 has the exact commands and rubric: git push origin main; git tag v0.16.0 <sha>; git push origin v0.16.0; gh run list --commit <sha>. e2e took 14m55s and 16m02s of the 30 min limit. | docs/roadmaps/agentic-dataops/horizons/horizon-59-release-0-16-0-heavy-table-fixes-roadmap.status.json | Reuse that two-phase shape with 0.17.0. release.yml has no approval step in the file and runs no tests, so ask before the push and again, after green CI, before the tag. |
| needs: small validation Project | missing as files: I found only a description, in the ledgers of h54 (.status.json:63), h56 (:81) and h59 (phase 2 notes). Community Source pinned to source-faker 7.2.4; table purchases, mode incremental, primary_key id, cursor updated_at; clean Python 3.13 venv in the scratchpad; `uv pip install --no-cache adops==<version>`; adops --version; adops validate exits 0 and creates no .adops. Fixtures using source-faker that can serve as YAML models: tests/unit/interface/test_validate_command.py and tests/connectors/test_community_sources.py. | docs/roadmaps/agentic-dataops/horizons/horizon-54-release-0-14-0-community-incremental-roadmap.status.json | The publish phase must recreate the Project outside the repo and allow retries for PyPI index lag. This check proves install and validate only, not the new light staging; that rests on the unit, connector and e2e suites. |
| needs: clean commit scope | The working tree has unrelated changes: blockers.md, discoveries.md and tests/.DS_Store modified; .DS_Store, docs/.DS_Store, docs/roadmaps/.tmp/ and archive/discoveries-through-horizon-56.md untracked. decisions.md:406 and next-horizon-brief.md:5 also say 'the release after 0.16.0'; they are planning history. | docs/roadmaps/agentic-dataops/next-horizon-brief.md | Stage explicit paths only. Leave the roadmap memory wording alone and exclude docs/roadmaps from the stale-wording search. |

## Repo guards this plan works under

| Id | Enforces | When | Defined in | Phases |
|---|---|---|---|---|
| g1 | 100% line+branch coverage of adops; Postgres tests need ADOPS_TEST_POSTGRES_DSN. | on pull request and push to main | .github/workflows/ci.yml (unit) + pyproject.toml [tool.coverage] | 1 |
| g2 | Domain and application may not import frameworks, os, pathlib, etc. | unit job | tests/unit/application/test_application_purity.py, tests/unit/domain/test_domain_purity.py | — |
| g3 | Blocks a commit when staged docs, site or *.md files hold a public IP, EC2 hostname, account id or local .env value. | pre-commit | .githooks/pre-commit (core.hooksPath=.githooks) | 1, 2 |
| g4 | The same Identifier Guard over all tracked files in scope. | on pull request and push to main | .github/workflows/ci.yml (unit), pages.yml | 1, 2 |
| g5 | The Connector Test Suite must pass on each real Source, 15 minutes per job. | on pull request and push to main | .github/workflows/ci.yml (connector-mysql x2, connector-mssql, connector-mongo, connector-community) | 1 |
| g6 | Both Docker e2e matrix jobs must pass, 30 minutes each. | on pull request and push to main | .github/workflows/ci.yml (e2e) | 1 |
| g7 | ruff rules E, F, W, I, B, UP; line length 100. | on lint | pyproject.toml [tool.ruff], ci.yml (unit) | — |
| g8 | uv.lock must match pyproject.toml. | on pull request and push to main | .github/workflows/ci.yml (every job) | — |
| g9 | A fixed list of Project template files must be in the wheel. | on pull request and push to main | .github/workflows/ci.yml (unit) | — |
| g10 | The site build and link check must pass; ADRs, GLOSSARY and playbooks go live on merge. | on push to main | .github/workflows/pages.yml | 1, 2 |
| g11 | The tag must equal v + __version__ in src/adops/__init__.py; a pushed v* tag publishes to PyPI (environment pypi), with no approval step in the workflow file. | on tag v* | .github/workflows/release.yml | 1, 2 |
| g12 | adops.__version__ must equal the installed distribution's version, so reinstall adops locally after the bump. | unit job | tests/unit/test_package.py | 1, 2 |

## Out of Scope

- Any src change beyond the version line, including making the disk check skip only the unmeasured table: the current behaviour is a decided rule, so it is documented, not changed.
- Automatic clean-up of leftover Staging Copies: it needs its own design, so the manual SQL stays.
- Renaming the heavy_ staging schema to avoid the name clash: it would strand existing leftovers.
- Fixing accept-schema on one MongoDB table replaying a neighbour's leftover rows: a known, documented gap kept by user choice.
- Making pii, redaction or key-retype reloads keep yesterday's rows: drop-first is a user decision.
- An opt-out for light staging, or a Free-Space Check on Postgres: both were decided against in earlier horizons.
- Tuning the 1.5x disk multiplier: wait until a user meets a problem.
- Rewriting older upgrade notes, dated site history or past roadmap files: they are historical records.
- Test, workflow or script changes, including wall-clock asserts: the release needs none.
- A release branch or PR, or an AWS Server trial: past releases went straight on main without either.

## Success Criteria

- All of these hold: (1) src/adops/__init__.py says 0.17.0 and no other src, test, workflow or script file changes. (2) The README 0.16.0 upgrade section and ADR-0018 use the narrower query tested on DuckDB and Postgres instead of LIKE '%heavy_%'. README warns beside DROP SCHEMA ... CASCADE to check each name, never to drop a name starting with raw_ (with or without a Branch prefix), and to drop only a leftover heavy_<source>_<token> whose middle part is a Source name and that the user did not create; it names the remaining false matches. (3) The same section says that one table with an unmeasured size skips the disk check for its whole Step, and that the read goes ahead with a note. (4) The GLOSSARY Volume Anomaly Check entry, ADR-0021 and promotion.md say that a table reloaded after a pii or redaction change is not judged itself, and that a heavy one is missing until the next good run when another table or Check in its Step halts. (5) No current text in README, GLOSSARY, docs/adr, docs/playbooks or site says 'the release after 0.16.0', 'the release after it' or 'not published yet', including phrases split over two lines. (6) All 8 ci.yml jobs and pages.yml are green on the exact tagged commit, release.yml publishes from tag v0.17.0, a clean Python 3.13 install prints 0.17.0, and the live site shows 0.17.0.
- Change version and upgrade notes to 0.17.0: One local, unpushed commit on main that sets version 0.17.0 and carries the corrected public wording, with all local gates and the stale-wording search clean.
- Test and publish adops 0.17.0 to PyPI: adops 0.17.0 on PyPI, published from tag v0.17.0 on the main commit whose 8 ci.yml jobs and pages.yml are all green.

## Candid Review

**Verdict:** Go

**Biggest worry:** The new query still lists a user's own schemas: heavy_users_daily and heavy_sales_stats matched on DuckDB. The plan calls heavy_my_store 'the known remaining false match' and warns only about raw_ names and old shared schemas, beside a DROP ... CASCADE.

Phase 1 now covers it: the notes name such schemas as false matches and say when a schema may be dropped.

**Size checks:** none; a release stores nothing that grows.

## Alignment Preview

The user accepted the first preview on 2026-12-27, including the additions beyond the task text (new query, ADR-0018, ADR-0021, promotion playbook).

## Quality Gate

Short (lite) path, one pass: 0 blockers, 1 major, healed. The success bar still asked for a warning beside the old LIKE query, which phase 1 removes. The fix used the reviewer's own wording and was applied directly, without a healer call. Two minor suggestions were taken as well (guard notes g1, g5, g6; Sources no longer in use). Accepted debt: phase 1 touches 11 files, one over the size guide of 10. The healed plan was not scored again. Verification call: not needed.

## Cost

7 Agent calls (brief, analysis, discovery, phases, candid review, rubrics, critic) against a budget of 7 to 9. `plan --like 59` would have been cheaper.

## Full analysis

**Shape:** technical — The task is about release machinery and documentation wording; it adds no new domain rule or behaviour.

| Term | Meaning |
|---|---|
| Release Commit | The one commit on main that says 0.17.0, passes all CI jobs and carries tag v0.17.0. |
| Upgrade note | The README section 'Upgrading from 0.16.0' and its short bullet in the upgrade-a-server playbook. |
| Staging Copy | The hidden schema heavy_<source>_<token> that a Step's Full Refresh tables load into before anyone sees them. |
| Swap | The single transaction that replaces the visible rows with the Staging Copy after every Check passes. |
| Yesterday's Table | The visible table as the last successful run left it, kept when a staged load fails. |
| Free-Space Check | The DuckDB disk check on the summed size of a Step's staged tables; one unknown size skips it for the whole Step. |
| Heavy pii reload | A re-read of a heavy table after a pii or redaction change; the table is dropped first, so a halt leaves it missing. |
| Volume Anomaly Check | The built-in stage and prod Check that halts a Step when a table's loaded row count is far from its usual level. |

**Assumptions**

- confirmed: The version is 0.17.0, because new behaviour has been a minor bump in past releases.
- Input is main at bf39512, level with origin/main. It holds h60 (ef061c8), and .github and scripts are unchanged since v0.16.0.
- The disk-check note must say Step, not table: total_bytes in src/adops/domain/free_space.py returns None if any one staged size is unknown. This corrects the task's wording.
- The check is also skipped with the same note when the free disk itself cannot be measured.
- ADR-0018:125 has the same LIKE query, so it gets the same short warning. The task names only the README, so this is a small addition to confirm.
- The GLOSSARY wording follows ADR-0021:20, which already states the heavy pii-reload case correctly.
- 'Up to 0.16.0' statements stay, because they are still true. Only the 'release after' and 'not published yet' wording changes.
- ADR edits only swap the version wording and add the warning. The decisions and their original reasoning stay.
- A release also updates the README status line to 0.17.x and adds a dated 0.17 re-check line to site/index.html and site/llms-summary.md, as in horizon 59.
- The release goes straight on main, with a separate user yes before the push and before the tag.
- The proof bar is the same as for 0.16.0: local gates, 8 CI jobs plus pages, publish, clean 3.13 install.
- confirmed: README and ADR-0018 replace the LIKE search with the narrower tested query and keep a warning beside the DROP.
- confirmed: ADR-0021 and promotion.md get the same volume-check correction as the GLOSSARY.
- confirmed: The closing commit includes the planning run's memory clean-up.

**Risks**

- A PyPI version can never be replaced, so a wrong note or version needs another release. Finish all wording before the tag.
- Pushing a v* tag publishes at once; release.yml has no approval step. Tag only after green CI and a second yes.
- The push to main makes the site say 0.17.0 before PyPI has it. Keep the gap short; if CI fails, the public docs are ahead of the package.
- A one-line grep misses split phrases: README:67-68, README:790-791, promotion.md:633-634 and site/llms-summary.md:39-41. Search across line breaks.
- An unclear DROP SCHEMA warning could still lead a user to delete real raw data with CASCADE. The warning must sit right beside the SQL.
- Conflict with the task text: it says a table skips the disk check, but the code and the h60 decision judge the whole Step. Follow the code.
- Changing the README upgrade heading would break the anchor linked from docs/playbooks/upgrade-a-server.md:94. Keep the heading.
- A slow or flaky CI job can delay the tag. Do not loosen a test or tag an older commit.
- The working tree has unrelated edits (.DS_Store files, blockers.md, discoveries.md, .tmp). Stage explicit paths only.
- The h60 upgrade was proved by automated tests only, not on a long-lived real Project.
