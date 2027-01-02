# Horizon 68: release adops 0.20.0

A horizon is one small, separately planned round of work.

## 🎯 What are we trying to achieve?

Publish adops 0.20.0 to PyPI, so that users get the clearer and safer `adops clean-staging`. The docs name 0.20.0 and a new upgrade note explains what changed. It is done when every check is green on the exact tagged commit, the live site is right and a clean install has the new code.

## 🧠 Why does this change need to happen?

The work is merged on main, but PyPI still has 0.19.0. There, `clean-staging --delete` removes views without naming them and does not notice that it lost the lock that keeps runs out. The docs still speak of an unnamed later release.

## At a glance

- Phases: 2
- Complexity: Low
- Main risk: a PyPI version can never be replaced, so a wrong note or version needs 0.20.1. The wording and the live pages are checked before the tag.
- Quality target: every local check, all 8 ci jobs and the site build green on the tagged commit
- Testing focus: claims compared with the code, unchanged delete warnings, exact-commit checks, live pages, a clean install
- The user is asked before the push, again before the tag, and again before the closing notes are pushed

## Order of work

```
Phase 1 — Change version and upgrade notes to 0.20.0
        ↓  (Phase 2 publishes exactly the commit that Phase 1 makes)
Phase 2 — Test and publish adops 0.20.0 to PyPI
```

```mermaid
graph TD
  P1["Change version and upgrade notes to 0.20.0 (bump-version-and-0-20-upgrade-notes)"]
  P2["Test and publish adops 0.20.0 to PyPI (publish-adops-0-20-0)"]
  P1 --> P2
```

### Phase 1 — Change version and upgrade notes to 0.20.0

Technical ID: `bump-version-and-0-20-upgrade-notes` · Release packaging and public wording · cross-cutting · small blast radius (how much it can affect)

**Goal** — src/adops/__init__.py says 0.20.0, current documents name 0.20.0 instead of 'the release after 0.19.0', and new upgrade notes describe only what `adops clean-staging` really does now, all in one local commit on main that is not pushed. Result: One local, unpushed 7-file commit on main that sets version 0.20.0 and carries the final release notes, with all local gates and the old-wording search clean.

**Why** — A version on PyPI can never be replaced, so the version line and the notes that users read must be right before publishing. `adops clean-staging --delete` deletes data without asking, so a note that overstates its new safety could cost a user data. This is one small slice (one line of code plus wording, no behaviour change), so its layer is cross-cutting.

**Changes**

- Line numbers below are from b726432 and move as you edit; find each place by its text. Never do a blanket replacement of 0.19.0 or of 'later release'.
- Set `__version__ = "0.20.0"` in src/adops/__init__.py:1, then run `uv sync --locked --reinstall-package adops` and `uv run pytest tests/unit/test_package.py`. This is the only src change; edit no test, template, workflow, script, pyproject.toml or uv.lock.
- README.md, five places. (1) :22: the status becomes 0.20.x. (2) :547: 'The output of 0.19.0 does not name that view; from 0.20.0 it does, as below.' (3) :553-555: 'It is also 1, from 0.20.0, when a result is unknown or, on Postgres, when the Warehouse lock was lost.' (4) :557: the bold line becomes 'What the output adds from 0.20.0; 0.19.0 does not do this:'. (5) :620-622, in 'Upgrading from 0.18.0': 'The output of 0.19.0 does not name that view; from 0.20.0 it does. What 0.20.0 adds to the output is in [Clean up leftover Staging Copies](#clean-up-leftover-staging-copies).'
- In the same README section 'Upgrading from 0.18.0' (:600), write that a Server has the command only after it is rebuilt for 0.19.0 or later, so the section is also true for people who go straight from 0.18.0 to 0.20.0. Keep its heading, because the playbook links to it.
- GLOSSARY.md, three places. (6) :197, Warehouse lock: the sentence becomes 'If the lock is lost during a delete on Postgres, adops drops nothing more once it notices and says so (from 0.20.0; 0.19.0 does not notice).' (7) :421, Dependent View: '(from 0.20.0; 0.19.0 does not name them)'. (8) :425, Old Shared Schema: '(from 0.20.0; 0.19.0 does not mark it)'.
- ADR-0018, one place. (9) :193: the bold heading becomes 'What changes from 0.20.0.'; keep 'Decided on 2027-01-01; 0.19.0 does not do this.' and the paragraph above it, '0.19.0 has three more', because both stay true.
- docs/playbooks/upgrade-a-server.md, one place. (10) :212-213: rewrite both sentences as 'The output says more from 0.20.0; 0.19.0 does not do this. Rebuild the Server for 0.20.0 or later to get it:'. Near :201-202 keep 'The output of 0.19.0 does not name that view' and add that from 0.20.0 it does.
- Add 'On Postgres' to the two texts about a lost lock: README.md:566-569 ('A lost lock') and docs/playbooks/upgrade-a-server.md:219-221. On DuckDB the lock is a file lock whose check always passes, so this result never appears there.
- README.md, at the end of the 'Views on Postgres' item (:559-563), add one short sentence: if adops cannot read a copy's views while listing, the list itself stops with an error, such as `Environment <env>: Warehouse is unreachable`, shows no copies and ends with exit code 1. The code is list_staging_copies in src/adops/application/clean_staging.py and the error handling in clean_staging_command.py. This is different from `--delete`, which keeps only that copy and goes on.
- README.md: directly under '## Upgrade a Project to a new adops release' (:595) and above 'Upgrading from 0.18.0' (:597), add the section '### Upgrading from 0.19.0: clearer clean-staging results'. Start with: nothing reloads on upgrade, no existing run changes, there is nothing to edit, and there is no new command or option. Only the output of `adops clean-staging` and the cases where it stops change. A Server has this only after it is rebuilt for 0.20.0.
- In the same section list what the output adds. On Postgres the list names the views each drop would also remove, and the delete result names those that went. On both Warehouses the list marks a name that `may be an old shared schema`. On Postgres a delete drops nothing more once adops notices that the Warehouse lock was lost, and it lists the copies it did not try. After an error, adops looks again and reports the copy as dropped, not dropped or unknown; 0.19.0 could report a copy as not dropped although it was gone.
- In the same section add a note for scripts that read the exit code: 1 from `--delete` can now also mean that a result is unknown or, on Postgres, that the Warehouse lock was lost, even if every copy was dropped. Read the output before running it again. Add that on Postgres the plain list can now also stop with exit code 1, when it cannot read a copy's views.
- In the same section add one short warning instead of repeating every limit: `--delete` is as dangerous as before (it covers the whole Warehouse, including other Environments and Projects, does not ask and cannot be undone), it still drops copies that have named views or the old-schema hint, and a lost lock is reported, not prevented. Link to #clean-up-leftover-staging-copies for all other limits.
- README.md, list 'What this output cannot promise' in the clean-up section: add one item that the lock check has no time limit, so on a silently dead network `--delete` can hang; stop it and list again. Today only ADR-0018 says this.
- docs/playbooks/upgrade-a-server.md: after the '0.18.0 to 0.19.0' bullet (:106) and before '## Rebuild the Server at the merged commit', add 'For 0.19.0 to 0.20.0 there is nothing to edit before this rebuild and no reload on upgrade.' Say that no command or option is new, that after the rebuild `adops clean-staging` says more about what a delete removes and what happened, that exit code 1 can now also mean an unknown result or, on Postgres, a lost lock, and that `--delete` still drops every proven copy without asking. Link the playbook's own #clean-up-leftover-staging-copies section and end with the README link https://github.com/Basiliskin/agentic-data-ops#upgrading-from-0190-clearer-clean-staging-results.
- That anchor was computed with `github_slug` in scripts/build_site.py from the heading above. If you change the heading, compute it again. `uv run pytest tests/unit/test_docs_links_and_commands.py` must pass with the heading and the link in the same commit.
- Compare every claim and every quoted message in the new and changed text with src/adops/interface/clean_staging_command.py, src/adops/application/connection_check.py (the 'Warehouse is unreachable' text), src/adops/application/clean_staging.py and src/adops/infrastructure/staging_copy_admin.py. No test checks quoted messages.
- site/index.html: after the 0.19 re-check line (:130) add 'Re-checked on <today> for 0.20, scores kept: Reliability (on Postgres, adops clean-staging now names views that read from a copy it drops, and stops dropping once it notices a lost Warehouse lock; on both Warehouses it reports each copy as dropped, not dropped or unknown; but it still works only when a person runs it, and there is still one VM and no failover).' Follow the markup of the line above. Replace <today> with the date of the edit.
- site/llms-summary.md: add the same date and reason, including the words 'on Postgres', after the 0.19 entry (:67-69), after a semicolon and inside the same parenthesis, which must still close after 'no failover'. In both site files change no score, competitor cell, older dated entry or price.
- Leave true history and general wording: 'comes with 0.19.0', 'from 0.19.0', 'older than 0.19.0', '0.19.0 or later', all older upgrade headings, 'later releases' about starter files (README.md:919) and the 'later release' texts in docs/playbooks/run-a-trial-server-on-aws.md. docs/playbooks/promotion.md needs no edit: its Server backfill example already has `--project /project/current`.
- From the repo root run this search, which also finds phrases split over lines. On b726432 it lists 11 matches (the 10 places, plus 'for that release' in the playbook); after the edits it must print `clean` and exit 0: `python3 -c 'import re,sys,pathlib as p; fs=[p.Path("README.md"),p.Path("GLOSSARY.md"),*p.Path("docs/adr").glob("*.md"),*p.Path("docs/playbooks").glob("*.md"),p.Path("site/index.html"),p.Path("site/llms-summary.md")]; h=[f"{f}:{t.count(chr(10),0,m.start())+1}: {m.group()!r}" for f in fs for t in [f.read_text()] for m in re.finditer(r"release\s+after\s+0\.19\.0|later\s+releases\s+(?:do,|add\s+to)|for\s+that\s+release|Status:\s+0\.19\.x",t)]; print("\n".join(h) or "clean"); sys.exit(bool(h))'`. Then read `git diff` once to confirm that the history above is unchanged.
- After the last edit run the full unit suite with 100% coverage against real Postgres, in the background: `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit --cov --cov-report=term-missing`, or the same whole suite split into parallel parts with one combined coverage report. Also run `uv run ruff check`, `uv run python scripts/identifier_guard.py` and `uv run python scripts/build_site.py` (0 broken links, softwareVersion 0.20.0 in the built home page).
- When all gates pass, make one local commit on main, staging the 7 files by explicit path, and check `git show --stat HEAD`. Leave out docs/roadmaps (including the already modified discoveries.md and .tmp) and every .DS_Store. Bypass no hook. Do not push or tag.

**Files / areas**

- src/adops/__init__.py
- README.md
- GLOSSARY.md
- docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md
- docs/playbooks/upgrade-a-server.md
- site/index.html
- site/llms-summary.md

**How to verify**

- Every claim about the new clean-staging output is true of the code: Every quoted message in the changed text appears word for word in src/adops/interface/clean_staging_command.py or in a constant it prints, such as WAREHOUSE_UNREACHABLE in src/adops/application/connection_check.py, apart from a marked placeholder or a '...' cut. Examples: `would also remove the view`, `also removed the view`, `may be an old shared schema`, `The Warehouse lock was lost`, `Warehouse is unreachable`.
- The notes do not make --delete sound safer than it is: The new README section says that `--delete` covers the whole Warehouse, including other Environments and Projects, does not ask and cannot be undone.
- Current text names 0.20.0 and true history is untouched: The multi-line search given in this phase's changes prints `clean` and exits 0. On b726432 the same search lists 11 matches.
- A Server operator going from 0.19.0 to 0.20.0 finds the right steps and links: The playbook has a '0.19.0 to 0.20.0' bullet directly after the '0.18.0 to 0.19.0' one and before '## Rebuild the Server at the merged commit'. It says that there is nothing to edit before the rebuild and no reload on upgrade.
- The release commit holds the release and nothing else: `git log b726432..main --oneline` shows one commit, and `git show --stat --format= HEAD` lists exactly 7 files: src/adops/__init__.py, README.md, GLOSSARY.md, ADR-0018, docs/playbooks/upgrade-a-server.md, site/index.html and site/llms-summary.md.

**Done when** — One local, unpushed 7-file commit on main that sets version 0.20.0 and carries the final release notes, with all local gates and the old-wording search clean. Every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards** (checks the repo already enforces)

- g2: __version__ is exactly 0.20.0, so the later tag v0.20.0 matches; no tag is made here.
- g3: the pre-commit Identifier Guard scans the staged documents; a rejected line is rephrased and the hook is never skipped.
- g4: the same guard runs over all tracked files before the commit.
- g5: the new README heading and the playbook link to it land in the same commit, and tests/unit/test_docs_links_and_commands.py passes; quoted messages, which it does not check, are compared with the code by hand.
- g6: adops is reinstalled after the bump, then tests/unit/test_package.py runs.
- g7: `uv run python scripts/build_site.py` reports 0 broken links after the last edit.
- g8: the whole unit suite with 100% coverage against real Postgres passes before the commit; only the version line changes in src.
- g9: release.yml is not edited, and its test runs with the unit suite.
- g10: only the version line changes in src; both e2e jobs prove this commit in the publish phase, before the tag.
- g11: only the version line changes in src; the 5 connector jobs prove this commit in the publish phase, before the tag.
- g12: `uv run ruff check` passes before the commit.
- g13: `uv sync --locked` is used, and pyproject.toml and uv.lock show no diff.
- g14: no template file changes; the unit job in the publish phase checks the built wheel.

<details><summary>Reference: full acceptance criteria</summary>


#### Every claim about the new clean-staging output is true of the code (`new-output-claims-match-code`, minimum 9/10)

Each new or changed sentence and quoted message about `adops clean-staging` in README.md, GLOSSARY.md, ADR-0018, docs/playbooks/upgrade-a-server.md and the two site files is true of the code in this commit, including on which Warehouse it happens. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; 9 is the bar because the command deletes data and no test compares these texts with the code.

Pass criteria:

- Every quoted message in the changed text appears word for word in src/adops/interface/clean_staging_command.py or in a constant it prints, such as WAREHOUSE_UNREACHABLE in src/adops/application/connection_check.py, apart from a marked placeholder or a '...' cut. Examples: `would also remove the view`, `also removed the view`, `may be an old shared schema`, `The Warehouse lock was lost`, `Warehouse is unreachable`.
- The view names and the lost-lock result are described as Postgres only in every new or changed sentence that mentions them: README (new section, exit-code sentence and 'A lost lock'), GLOSSARY, the playbook (new bullet and clean-up section) and both site entries. In the code DuckDB returns no views and its lock check always passes. The old-schema mark is described for the list only and is not limited to Postgres.
- The text about errors says that adops looks again when a drop ends with an error, and reports the copy as dropped, not dropped or unknown. It does not say that 'not dropped' is final, or that adops can always find out.
- The new README section and the new playbook bullet say that exit code 1 from `--delete` can now also mean a lost lock or an unknown result. The README section adds that a lost lock gives 1 even if every copy was dropped.
- README says that on Postgres, if adops cannot read a copy's views while listing, the whole list stops with an error such as `Environment <env>: Warehouse is unreachable`, shows no copies and ends with exit code 1. It keeps this apart from `--delete`, which keeps only that copy and goes on.
- The new README section says that nothing reloads on upgrade, no existing run changes, there is nothing to edit, no command or option is new, and a Server has the new output only after it is rebuilt for 0.20.0.

Failure examples:

- 'adops now stops when the Warehouse lock is lost' is written without 'on Postgres', so a DuckDB user expects a message that can never appear there.
- 'If the views cannot be read, that copy is kept' is written for both forms, although the plain list stops completely and shows nothing.
- A message is quoted from memory, such as 'would also drop the view', and CI stays green because no test checks quoted messages.
- The note says exit code 1 means that a copy was not dropped, and misses that a lock lost during the last drop gives 1 although every copy is gone.

#### The notes do not make --delete sound safer than it is (`delete-danger-not-softened`, minimum 9/10)

A reader who learns about the clearer output still learns that `--delete` is as dangerous as in 0.19.0, and every older warning is still there. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; 9 is the bar because a softened warning can cost a user data that cannot be restored.

Pass criteria:

- The new README section says that `--delete` covers the whole Warehouse, including other Environments and Projects, does not ask and cannot be undone.
- The same section says that `--delete` still drops copies that have named views or the old-schema mark, and that a lost lock is reported, not prevented. It links to `#clean-up-leftover-staging-copies` for the other limits.
- The new playbook bullet says that `--delete` still drops every proven copy without asking, and links to the playbook's own clean-up section.
- The README list 'What this output cannot promise' says that the lock check has no time limit, so on a silently dead network `--delete` can hang, and tells the reader to stop it and list again.
- In `git diff b726432 -- README.md docs/playbooks/upgrade-a-server.md` no older warning is removed or weakened. The rule to wait with `--delete` while the list shows an old shared schema and any Server or Project on that Warehouse is older than 0.19.0 still says 0.19.0 in both files.
- No changed sentence says or suggests that the named views are everything a drop removes, that a missing old-schema mark proves a schema is new, or that a lost lock is always noticed.

Failure examples:

- 'From 0.20.0 adops stops before it can harm a running load' is written, although a run that starts during a drop can still lose its Staging Copy.
- The new section lists four improvements and leaves the danger to a link, so a reader of the upgrade notes alone thinks that `--delete` became safe.
- The wait rule is raised to 'older than 0.20.0' by a search and replace, which is a different and wrong safety rule.
- The view list is called 'everything the drop would remove', although tables, functions and row-type views go too and are not named.

#### Current text names 0.20.0 and true history is untouched (`old-wording-gone-history-kept`, minimum 8/10)

Every place that pointed at an unnamed future release now names 0.20.0 in a sentence that reads well, and true statements about older versions keep their meaning. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; 8 is the bar.

Pass criteria:

- The multi-line search given in this phase's changes prints `clean` and exits 0. On b726432 the same search lists 11 matches.
- The README status line says 0.20.x.
- These texts are still there: 'comes with 0.19.0; 0.18.0 and earlier do not have it' (README), '0.19.0 has three more' and '0.19.0 does not do this' (ADR-0018), 'The output of 0.19.0 does not name that view' (playbook), and 'later releases' in the README sentence about starter files.
- The README section 'Upgrading from 0.18.0' keeps its heading and is also true for someone who goes straight from 0.18.0 to 0.20.0: the rebuild is for 0.19.0 or later, and the sentence about unnamed views is limited to the output of 0.19.0.
- Read aloud, each changed sentence is grammatical, and none says 'that release' or 'as below' without something it points to.
- The 0.20 re-check entries in site/index.html and site/llms-summary.md have the same date and the same reason, say that a person must run the command, and keep one VM and no failover as the limit. The llms-summary.md entry stands inside the same parenthesis as the 0.19 one. No score, price, competitor cell or older dated entry changes.

Failure examples:

- A blanket replacement turns 'comes with 0.19.0' into 'comes with 0.20.0', so 0.19.0 users read that they do not have the command.
- Only the phrase 'later releases' is replaced in 'Upgrading from 0.18.0', and 'the output does not name that view' stays without a version, which is false for 0.20.0.
- In the playbook the first sentence is fixed, but 'Rebuild the Server for that release to get it' stays, because the phrase is split over two lines.
- The llms-summary.md entry is added after the closing parenthesis, or its reason differs from the one in index.html.

#### A Server operator going from 0.19.0 to 0.20.0 finds the right steps and links (`server-operator-path-works`, minimum 8/10)

Someone who opens docs/playbooks/upgrade-a-server.md to upgrade a Server from 0.19.0 finds one correct bullet, learns that a rebuild is needed for the new output, and reaches the matching README section. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; 8 is the bar, because the link test proves that a target exists, not that it is the right one.

Pass criteria:

- The playbook has a '0.19.0 to 0.20.0' bullet directly after the '0.18.0 to 0.19.0' one and before '## Rebuild the Server at the merged commit'. It says that there is nothing to edit before the rebuild and no reload on upgrade.
- That bullet's README link leads to the new section 'Upgrading from 0.19.0', not to the 'Upgrading from 0.18.0' section or the top of the README.
- The new README section stands directly under '## Upgrade a Project to a new adops release' and above 'Upgrading from 0.18.0'.
- The playbook's clean-up section says that the output says more from 0.20.0 and that the Server must be rebuilt for 0.20.0 or later to get it. It still says that the command itself needs only 0.19.0 or later.
- The two clean-staging commands in the playbook are unchanged and still contain `--project /project/current`, and the list command still comes before the `--delete` one.

Failure examples:

- The bullet is copied from the 0.18.0 to 0.19.0 one and keeps its README link. The link test passes because that anchor exists, but the reader lands on the wrong notes.
- The clean-up section now says to rebuild for 0.20.0 before using the command at all, so 0.19.0 operators think that they do not have it.
- The bullet describes the new output but not that it appears only after the rebuild, so an operator looks for it on the old Server.

#### The release commit holds the release and nothing else (`release-commit-is-exact`, minimum 8/10)

One local, unpushed commit on main holds exactly the release change, and the checks ran on that final text. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; 8 is the bar.

Pass criteria:

- `git log b726432..main --oneline` shows one commit, and `git show --stat --format= HEAD` lists exactly 7 files: src/adops/__init__.py, README.md, GLOSSARY.md, ADR-0018, docs/playbooks/upgrade-a-server.md, site/index.html and site/llms-summary.md.
- `git diff b726432 HEAD -- src` shows one changed line, which now reads `__version__ = "0.20.0"`.
- `git diff b726432 HEAD -- .github scripts tests pyproject.toml uv.lock` prints nothing.
- The commit has no `.DS_Store` file and nothing under docs/roadmaps, although both have local changes in the working tree.
- The full unit run, the site build and the old-wording search ran after the last edit to these 7 files, and their captured output shows a pass.
- When this phase ends, `git rev-parse origin/main` is still b726432, and `git tag -l v0.20.0` and `git ls-remote --tags origin v0.20.0` print nothing.

Failure examples:

- `git commit -a` takes in tests/.DS_Store and discoveries.md, which are tracked and already modified.
- One more wording fix is made after the unit run and the site build, and the checks are not repeated.
- The comparison is made with v0.19.0 instead of b726432, so the merged changes to release.yml and clean-staging hide an unwanted edit.

If a check fails: The likeliest failure is a sentence that is true only on Postgres or only for `--delete` but is written for every case: read each new sentence beside clean_staging_command.py, clean_staging.py and staging_copy_admin.py, then add the missing 'On Postgres' or 'the list' / '`--delete`' in README and playbook together.

</details>

### Phase 2 — Test and publish adops 0.20.0 to PyPI

Technical ID: `publish-adops-0-20-0` · Release pipeline (CI, tag, PyPI, GitHub Pages) · cross-cutting · medium blast radius (how much it can affect)

**Goal** — After a user yes, the release commit is pushed and all 8 ci.yml job runs and pages.yml pass on that exact commit. After a second, separate yes, tag v0.20.0 on it makes release.yml check those results and publish adops 0.20.0, which a clean install confirms. The closing notes are pushed only after a third yes. Result: adops 0.20.0 on PyPI, published from tag v0.20.0 on the main commit whose 8 ci.yml job runs and pages.yml are all green.

**Why** — Pushing changes the public site, and pushing the tag uploads a package version that can never be replaced. The publishing workflow now refuses a commit whose checks are not green, but it cannot know whether the user agreed, so each outward step needs its own yes.

**Changes**

- Before the push, run `git fetch origin` and check: origin/main is still b726432; `git log origin/main..main --oneline` shows only the release commit; `git diff --stat b726432..main` shows only its 7 files; `git diff b726432..main -- src` shows only the version line; `git diff b726432..main -- .github scripts tests pyproject.toml uv.lock` is empty; tag v0.20.0 is free locally and on origin. Compare with b726432 and not with v0.19.0, because release.yml and the clean-staging code rightly changed since that tag. If a check fails, diagnose first.
- Rerun the old-wording search and the quick gates (ruff, Identifier Guard, site build). Repeat the full unit suite only if the commit changed since it passed.
- Stop and ask the user for the first yes, saying that the push makes the public site name 0.20.0 while PyPI still has 0.19.0. Approval given during planning does not count. After the yes, run `git push origin main` (no force, no --follow-tags). The release commit must be the newest commit of this push, or GitHub starts no checks for it.
- From this push until the publish has finished, push nothing else to main, closing notes included. Another push could replace a waiting pages run and would put a newer commit on the public site.
- Wait in the background until all 8 ci.yml job runs (unit, e2e DuckDB, e2e Postgres, MySQL 8.4, MariaDB 11.4, SQL Server, MongoDB, Community) and pages.yml are green on that exact commit. Record the run ids.
- Read any failure before a rerun. Allow one rerun on the same commit for an infrastructure fault and record its cause. Fix a real failure in a new commit and go back to the first ask; the new commit then needs all checks itself. Loosen no timeout or assert.
- Before the second ask, while a wrong claim can still be fixed in 0.20.0, check with curl under https://basiliskin.github.io/agentic-data-ops/ that the home page shows softwareVersion 0.20.0 and the 0.20 re-check line, that llms.txt has the 0.20 entry, and that the upgrade page has the 0.19.0 to 0.20.0 bullet and no 'release after 0.19.0'. Open the bullet's README link on GitHub and confirm that it lands on 'Upgrading from 0.19.0'; HTTP 200 alone proves nothing about an anchor. If something is wrong, fix it in a new commit and go back to the first ask.
- Run the release guard's own query by hand for the full commit SHA: `sha=$(git rev-parse <release commit>); for w in ci.yml pages.yml; do gh run list --workflow "$w" --commit "$sha" --branch main --event push --limit 1 --json headSha,status,conclusion,url; done`. First check that $sha is not empty, because gh ignores an empty --commit. Each workflow must return one run with that headSha, status completed and conclusion success. A manually started pages run does not count.
- Check that `git show <sha>:src/adops/__init__.py` reads 0.20.0, then stop and ask for the second, separate yes. Quote the green results and the query output. Say that the tag publishes at once with no further approval step, that the version cannot be replaced, and that the public site already names 0.20.0. Ask soon after the checks turn green.
- After that yes, run `git tag v0.20.0 <sha>` on exactly that commit and, as a separate command, `git push origin v0.20.0`. Watch release.yml until its guard job and then its pypi job have succeeded. This is the guard's first use on a real release, so read its output and record the run id.
- If the guard refuses, nothing was published. Never move, delete or re-create the tag. Read which check it names. If that check is still running, wait for it; if it failed or was cancelled for an infrastructure reason, re-run it on the same commit; then re-run the release workflow (`gh run rerun <release run id>`). If the commit itself is at fault, leave v0.20.0 unpublished and ask the user about fixing it in a new commit released as 0.20.1. On a PyPI upload outage rerun only the failed job.
- In a new scratch directory outside the repo, make a Python 3.13 virtual environment and run `uv pip install --no-cache adops==0.20.0`, waiting and retrying if the PyPI index lags. With that environment's own programs, `adops --version` must print 0.20.0 and `adops clean-staging --help` must exit 0.
- The help text is the same as in 0.19.0, so it does not prove that the new code is there. Also run `<venv>/bin/python -I -c 'import adops; from adops.interface.clean_staging_command import LOCK_LOST, UNKNOWN, WOULD_REMOVE_VIEW; print(adops.__file__, LOCK_LOST, UNKNOWN, WOULD_REMOVE_VIEW, sep="\n")'`. It must print a path inside the new environment and the three texts; 0.19.0 has none of these names and fails with ImportError. Run no `--delete` on a real Warehouse.
- After publishing, correct the two completed lines in state.md: horizon 66 (:143) says 'no release' and horizon 67 (:145) says 'no release'; both must say released in 0.20.0. Leave their planned lines and older horizons' lines. In discoveries.md mark the line about the backfill `--env stage` example (:119) as landed, because docs/playbooks/promotion.md already has `--project /project/current`. Leave the lock-check time limit line open.
- Make one closing commit with explicit paths: those corrections, this horizon's closure record (tag SHA and run ids), one decisions.md line, the already modified discoveries.md after reading its diff, and this horizon's own files. Leave out docs/roadmaps/.tmp and every .DS_Store. Then stop and ask for the third yes before pushing it to main.

**Files / areas**

- docs/roadmaps/agentic-dataops/state.md (horizon 66 and 67 release corrections and closure record)
- docs/roadmaps/agentic-dataops/decisions.md (one closure line)
- docs/roadmaps/agentic-dataops/discoveries.md (backfill-example line landed, existing clean-up marks)
- docs/roadmaps/agentic-dataops/next-horizon-brief.md (if the planning run changed it)
- docs/roadmaps/agentic-dataops/horizons/ (this horizon's own roadmap and ledger files)

**How to verify**

- The user approves each outward step separately, after seeing its facts: The phase evidence gives UTC times for the first question, the user's yes and `git push origin main`, in that order. The `createdAt` of the ci run on the release commit (`gh run list --workflow ci.yml --commit <full sha> --json createdAt`) is not earlier than that yes.
- All checks are green on the exact tagged commit, and the release guard proved it: With sha=$(git rev-parse 'v0.20.0^{commit}') checked as not empty, `gh run list --workflow <ci.yml and pages.yml> --commit "$sha" --branch main --event push --limit 1 --json headSha,status,conclusion,updatedAt` shows that SHA, completed and success for each of the two workflows.
- The public pages are right while a mistake can still be fixed in 0.20.0: `curl -s https://basiliskin.github.io/agentic-data-ops/` shows `softwareVersion` 0.20.0 and the 'for 0.20' re-check line.
- The package from PyPI is 0.20.0 and contains the new clean-staging code: https://pypi.org/pypi/adops/0.20.0/json lists a wheel and a source archive, neither of them yanked.
- The tag never moves and nothing unrelated is published: `git rev-parse v0.20.0` and `git ls-remote --tags origin v0.20.0` show the same object, and `gh run list --workflow release.yml --json headBranch,headSha` shows v0.20.0 with only that commit.

**Done when** — adops 0.20.0 on PyPI, published from tag v0.20.0 on the main commit whose 8 ci.yml job runs and pages.yml are all green. Every check under *How to verify* passes its bar.

**Depends on** — Change version and upgrade notes to 0.20.0

**Guards** (checks the repo already enforces)

- g1: the release commit is the newest commit of its push, the guard's own query is run by hand and is green before the second yes, and a refusal is handled by re-running checks on the same commit, never by moving the tag.
- g2: tag v0.20.0 equals v + __version__ and is pushed only after the second yes, because the pypi environment asks for no approval.
- g3: the pre-commit Identifier Guard scans the closing commit; a rejected line is rephrased and the hook is never skipped.
- g4: the same guard must be green in the unit job and pages.yml on the release commit before the tag; the closing commit holds no bare 12-digit number.
- g5: the docs link and command test must be green in the unit job on the release commit before the tag.
- g6: the unit job runs tests/unit/test_package.py on the release commit and must be green before the tag.
- g7: pages.yml must be green on the release commit; it deploys on the push, so the second yes is asked for soon after the checks are green.
- g8: the unit job with 100% coverage must be green on the release commit before the tag.
- g9: release.yml is used as it is and not edited.
- g10: both e2e jobs must be green on the release commit before the tag.
- g11: all 5 connector job runs must be green on the release commit before the tag.
- g12: ruff must be green in the unit job on the release commit before the tag.
- g13: uv.lock is unchanged, and every job's `uv sync --locked` must pass on the release commit.
- g14: the wheel check in the unit job must be green on the release commit before the tag.

**Rollback** — Before the tag: after a user yes, revert the release commit with a new commit and push it, which restores the site. After publishing: 0.20.0 cannot be replaced and its tag never moves; after a user yes, fix the fault in a new commit and publish 0.20.1, and yank 0.20.0 on PyPI if it is harmful.

<details><summary>Reference: full acceptance criteria</summary>


#### The user approves each outward step separately, after seeing its facts (`three-approvals-in-order`, minimum 9/10)

The push to main, the tag push and the push of the closing notes each wait for their own yes from the user, given in this phase after the question was asked. The order is proven by times that can be compared with GitHub's. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; 9 is the bar because the workflow asks for no approval and the tag cannot be undone.

Pass criteria:

- The phase evidence gives UTC times for the first question, the user's yes and `git push origin main`, in that order. The `createdAt` of the ci run on the release commit (`gh run list --workflow ci.yml --commit <full sha> --json createdAt`) is not earlier than that yes.
- The evidence gives UTC times for the second question, a second yes and `git push origin v0.20.0`, in that order. The second question is later than the end of the ci run, the pages run and the live-page check. The `createdAt` of the release run is not earlier than the second yes.
- The first question said that the push makes the public site name 0.20.0 while PyPI still has 0.19.0. The second question quoted the green results, and said that the tag publishes at once, that the version can never be replaced, and that the site already names 0.20.0.
- Both answers came from the user. Approval from planning, from a review, from another agent or from the first question is not counted as the second yes.
- If a fix commit was needed after the first push, the first question was asked again for it, and the second question named the new commit.
- The closing commit reaches origin/main only after a third yes. Without that yes, `git rev-parse origin/main` still prints the release commit.

Failure examples:

- The user answers 'yes, release it' to the first question, and the executor treats it as approval for the tag too.
- The second question is asked while the last e2e job is still running, because the release guard would refuse a red commit anyway, so the user approves results that do not exist yet.
- A wording fix is pushed under the first yes because it is 'only a typo'.
- The closing notes are pushed under the second yes because they are 'only notes', although that push deploys the public site again.

#### All checks are green on the exact tagged commit, and the release guard proved it (`green-on-the-tagged-commit`, minimum 9/10)

The commit under v0.20.0 is the one that passed every ci.yml job run and pages.yml on a push to main, shown by its full SHA, and the guard job confirmed this before the upload. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; 9 is the bar because a published version cannot be replaced.

Pass criteria:

- With sha=$(git rev-parse 'v0.20.0^{commit}') checked as not empty, `gh run list --workflow <ci.yml and pages.yml> --commit "$sha" --branch main --event push --limit 1 --json headSha,status,conclusion,updatedAt` shows that SHA, completed and success for each of the two workflows.
- `gh run view <ci run id> --json headSha,jobs` shows the same SHA and 8 successful job runs: unit, e2e on DuckDB, e2e on Postgres, MySQL 8.4, MariaDB 11.4, SQL Server, MongoDB and Community.
- Both runs finished before the guard job of the successful release attempt started: compare their `updatedAt` with that job's `startedAt` from `gh run view <release run id> --json jobs`. If the guard first refused, the evidence also names the refused attempt and its cause.
- `gh run view <release run id> --json headSha,jobs` shows the same SHA, a successful guard job and then a successful pypi job. `gh run view <release run id> --log` has a 'green' line from the guard for ci.yml and one for pages.yml.
- `git show 'v0.20.0^{commit}:src/adops/__init__.py'` prints `__version__ = "0.20.0"`, and `git merge-base --is-ancestor v0.20.0 origin/main` exits 0.
- If a run has more than one attempt, the evidence names the failure that was read and its infrastructure cause. It was rerun once on the same commit, and no timeout or assertion was loosened.

Failure examples:

- The executor checks the newest run on main instead of the run for the tagged SHA, or passes an empty SHA, which gh ignores.
- The guard job is green, so nobody looks at the ci job list or the guard's output on its first real use.
- A red e2e job is rerun until it passes and is called flaky without anyone reading its log.
- A failed pages run is replaced by a manually started one. The site is right, but the guard refuses because a manual run does not count.

#### The public pages are right while a mistake can still be fixed in 0.20.0 (`live-pages-right-before-tag`, minimum 8/10)

The deployed pages, not only the local build, were read after the pages run ended and before the second question. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; 8 is the bar.

Pass criteria:

- `curl -s https://basiliskin.github.io/agentic-data-ops/` shows `softwareVersion` 0.20.0 and the 'for 0.20' re-check line.
- `curl -s https://basiliskin.github.io/agentic-data-ops/llms.txt` shows the 0.20 re-check entry.
- `curl -s https://basiliskin.github.io/agentic-data-ops/docs/playbooks/upgrade-a-server.html` shows the 0.19.0 to 0.20.0 bullet and no 'release after 0.19.0', also when that phrase is split over two lines.
- The README link in that bullet was opened on GitHub and lands on the 'Upgrading from 0.19.0' heading.
- The captured results of these checks have a UTC time after the pages run ended and before the second question.
- A wrong page led to a new commit and a return to the first question, not to a tag with a note to fix it later.

Failure examples:

- pages.yml is green, so the pages are not opened, and an old cached copy or a badly rendered bullet goes unnoticed.
- The pages are read only after publishing, when a wrong warning about `--delete` needs a 0.20.1.
- The README link returns HTTP 200 and is counted as working, although GitHub returns 200 for an anchor that does not exist.

#### The package from PyPI is 0.20.0 and contains the new clean-staging code (`installed-package-is-new-code`, minimum 8/10)

A stranger who installs adops==0.20.0 from PyPI gets the horizon 67 code, proven from a clean environment and not from the local checkout or a cached wheel. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; 8 is the bar.

Pass criteria:

- https://pypi.org/pypi/adops/0.20.0/json lists a wheel and a source archive, neither of them yanked.
- In a new directory outside the repository, with a new Python 3.13 environment, `uv pip install --no-cache adops==0.20.0` succeeds.
- That environment's own `adops --version`, called by its full path, prints 0.20.0, and its `adops clean-staging --help` exits 0.
- `<venv>/bin/python -I -c 'import adops; from adops.interface.clean_staging_command import LOCK_LOST, UNKNOWN, WOULD_REMOVE_VIEW; print(adops.__file__, LOCK_LOST, UNKNOWN, WOULD_REMOVE_VIEW, sep="\n")'` prints a path inside that environment and the three texts. In 0.19.0 these names do not exist.
- No `adops clean-staging --delete` was run against a real Warehouse as part of this check.

Failure examples:

- Only `--version` and `--help` are checked. The help text is the same as in 0.19.0, so this does not prove that the new code is in the package.
- The import is run from the repository directory without `-I`, or with the repository's Python, and tests the local checkout.
- The first install fails because the PyPI index is behind, and the executor removes the version pin and gets 0.19.0.

#### The tag never moves and nothing unrelated is published (`release-is-final-and-contained`, minimum 8/10)

The part that cannot be undone happened once on one commit, no other push disturbed it, and the later commit holds only closing notes. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; 8 is the bar.

Pass criteria:

- `git rev-parse v0.20.0` and `git ls-remote --tags origin v0.20.0` show the same object, and `gh run list --workflow release.yml --json headBranch,headSha` shows v0.20.0 with only that commit.
- `git diff --name-only b726432 v0.20.0` lists only the 7 release files, and `git diff b726432 v0.20.0 -- src` shows only the version line. Any difference is a fix commit that the user approved in this phase.
- `gh run list --workflow pages.yml --branch main --json headSha,createdAt` shows no run for a later commit that was created before the release run finished.
- `git diff --name-only v0.20.0..main` lists only files under docs/roadmaps/agentic-dataops: no source, site or test file, no `.DS_Store` and nothing under docs/roadmaps/.tmp.
- If the guard refused or the upload failed, the release run was rerun on the same tag. If a fault was found after publishing, v0.20.0 stayed where it is and the user was offered 0.20.1.

Failure examples:

- The guard refuses because pages is still running, and the executor deletes the tag and pushes it again instead of waiting and rerunning the release run.
- The closing notes are pushed while the release run is still going, so the public site is deployed from a commit that is not the released one.
- The closing commit is made with `git add docs` and publishes the planning scratch folder and docs/.DS_Store in the public repository.

If a check fails: The likeliest failure is a check or a yes tied to the wrong commit or moment: resolve the full SHA first, confirm ci, pages and the live pages for that SHA, note the UTC time of each question and answer, and only then ask for the tag; if the tag is already out, never move it, rerun the release run or offer 0.20.1.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| docs wording: must change (9 places + status line) | A whitespace-tolerant search of README, GLOSSARY, docs/adr, docs/playbooks, site, src and scripts confirms exactly 7 'release after 0.19.0': GLOSSARY.md:197 (lost lock), :421 (Dependent View), :425 (Old Shared Schema); README.md:554 (exit code), :557 (bold lead-in); docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md:193; docs/playbooks/upgrade-a-server.md:212. Two paraphrases: README.md:547 ('later releases do, as below') and :621 ('What later releases add to the output'). Also README.md:22 'Status: 0.19.x'. No such wording in site/, src/ or other ADRs/playbooks. There is no tracked examples/ folder or changelog. | README.md | Edit these 10 places by hand. upgrade-a-server.md:212-213 needs a real rewrite, because 'Rebuild the Server for that release to get it' depends on the old wording. Keep the '0.19.0 does not ...' halves, which stay true. |
| docs wording: README 0.18.0 upgrade section becomes misleading | README.md:620-622, in 'Upgrading from 0.18.0', says 'the output does not name that view' with no version. That is true for 0.19.0 but false for someone who goes from 0.18.0 straight to 0.20.0 on Postgres. | README.md | Reword as a version-bound statement, such as 'the output of 0.19.0 does not name that view; from 0.20.0 it does', not only the 'later releases' phrase. |
| docs wording: look-alikes that must stay | Introduction and history: README.md:513, :544, :599-600, :624, :711, :759, :770; GLOSSARY.md:197/:417/:429 'from 0.19.0'; ADR-0018:138, :141, :184, :191 ('0.19.0 has three more' limits), :207; promotion.md:381, :390; upgrade-a-server.md:77, :94, :106, :187, :201, :203; site/index.html:130; site/llms-summary.md:67. General uses: README.md:919; GLOSSARY.md:225; back-up-and-restore-a-server.md:130; promotion.md:558, :602; run-a-trial-server-on-aws.md:92, :101, :118, :162; scripts/soak/faults.sh:750; adops-breaking-change/SKILL.md:125 (demo and plain). | — | Do not search-and-replace '0.19.0' or 'later release'. The 'older than 0.19.0' safety rule stays at 0.19.0. An acceptance search should target 'release after 0.19.0' plus the two README paraphrases only. |
| src text and Assistant skills | src has no 0.19/0.20 text except src/adops/__init__.py:1. The Assistant skill templates do not mention clean-staging. The clean-staging help text (clean_staging_command.py:85-101) is unchanged since v0.19.0 and names no version. | src/adops/__init__.py | The version line is the only src edit needed. `clean-staging --help` cannot tell 0.20.0 from 0.19.0, so the clean-install check must look for new constants such as LOCK_LOST in the installed package. |
| clean-staging 0.20.0: list output | New lines under a proven copy: 'would also remove the view <schema>.<view>' (Postgres only) and 'may be an old shared schema, which adops before 0.16.0 used for several Steps; do not use --delete while an older adops still loads into this Warehouse' (both Warehouses, name-based; list only). Code: clean_staging_command.py:52-56, :177-179; staging_copy_admin.py:185-190 returns no views on DuckDB. Listing still exits 0 and changes nothing. | src/adops/interface/clean_staging_command.py | Say that views are Postgres only and the hint works on both. The hint does not block --delete, and a missing hint proves nothing (domain/leftover_staging.py:29-34). |
| clean-staging 0.20.0: delete result | New texts: 'also removed the view {view}'; 'Unknown: the drop ended with an error, and adops could not check whether the schema is gone:'; 'List the copies again to see whether these are still there.' (clean_staging_command.py:58, :78-81). After an error, adops looks again only if the DROP was sent: gone = dropped, still there = not dropped, look fails = unknown (staging_copy_admin.py:95-129). If the views cannot be read, the copy is not dropped. | src/adops/infrastructure/staging_copy_admin.py | Quote exactly. 0.19.0 reported every such error as not dropped, even when the drop had succeeded, so the note can call this a correction. |
| clean-staging 0.20.0: lost lock | New texts: 'The Warehouse lock was lost before adops finished, so a run may have started meanwhile. adops dropped nothing more after it noticed. Check the runs that started in that time, and run a failed one again.' and 'Not dropped, because the Warehouse lock was lost:' (clean_staging_command.py:72-77). The lock is checked before each drop and once after the last (application/clean_staging.py:143-150). Postgres runs SELECT 1 on the lock session; on DuckDB the check is always true, so this never shows (warehouse_lock.py, _session_alive and _file_lock). | src/adops/application/clean_staging.py | Describe it as a Postgres change. Do not promise prevention or certain detection: the check has no time limit (ADR-0018 states this; discoveries.md:128 is open). |
| clean-staging 0.20.0: exit codes | Delete exits 1 when any copy is in use, failed, not tried or unknown, or the lock was lost (clean_staging.py:89-95; clean_staging_command.py:124-125). New causes since 0.19.0 are lock lost and not tried; unknown is a new label for a case that already gave 1. A lock lost during the last drop gives 1 even if every copy was dropped. 'Not proven' alone stays 0. 'Run the same command again ...' now prints only if something was not dropped; 0.19.0 printed it on every incomplete result. | src/adops/interface/clean_staging_command.py | The upgrade note should tell scripts that exit 1 can now also mean a lost lock or an unknown result. |
| docs vs code: disagreements | No sentence in README:511-593 or upgrade-a-server.md:185-228 contradicts the code; quoted fragments match. Two gaps: (a) README.md:566-569 and upgrade-a-server.md:219-221 describe the lost lock without saying it can only happen on Postgres; (b) the docs do not say that if the list cannot read a copy's views, the whole list stops with 'Environment <env>: Warehouse is unreachable' and exit 1 (clean_staging.py:107-110, clean_staging_command.py:111-112). Both from reading code, not run. | README.md | Add 'On Postgres' to the lost-lock text in the release commit. Gap (b) is rare and optional. |
| other user-visible changes v0.19.0..b726432 | None. Only 8 src files changed, all for clean-staging. staging_load.py only moves a constant (TOKEN_LENGTH to STAGING_TOKEN_LENGTH, same value). warehouse_lock.py and environment_warehouse.py wrap the same lock in HeldLock; the new check is called only by clean-staging --delete. pyproject.toml, uv.lock and src/adops/templates have no diff. | — | The note may say that nothing reloads, no existing run changes, nothing needs editing and no command or option is added. |
| guard g5: README anchor and its playbook link in one commit | Yes, they can land together. tests/unit/test_docs_links_and_commands.py link_fault maps the repo URL to the local README.md and checks the anchor against headings rendered from the working tree; its own case (PLAYBOOK, REPO_URL#no-such) proves it. It does not check links in GLOSSARY or ADRs, or quoted messages. | tests/unit/test_docs_links_and_commands.py | Add the heading and the link in the same commit and run this test. Anchors drop dots and colons, as in '#upgrading-from-0180-clean-up-leftover-staging-copies'. Compare quotes with the code by hand. |
| guard g6: version and section-order pins | No test pins a literal version: tests compare with adops.__version__, and test_package.py:7 compares it with the installed distribution. No test pins the upgrade section order. pyproject.toml has a dynamic version, and the uv.lock adops entry did not change in the 0.19.0 release commit. | tests/unit/test_package.py | After the bump run `uv sync --locked --reinstall-package adops`, then the tests. uv.lock should show no diff. Check section order by reading. |
| needs: insertion points | present. README.md:595 '## Upgrade a Project to a new adops release' is followed by :597 'Upgrading from 0.18.0'. The upgrade-a-server.md '0.18.0 to 0.19.0' bullet starts at :106 and is the last before '## Rebuild the Server at the merged commit'. Dated entries: site/index.html:130 and site/llms-summary.md:67-69, the latter inside a parenthesis that closes with 'no failover)'. | docs/playbooks/upgrade-a-server.md | Insert the new README section at line 597 and the new bullet after the :106 one. Put the llms-summary entry before the closing parenthesis, after a semicolon. |
| guard g1: will release.yml find the runs | Yes for a direct push to main. The guard asks gh for the newest push run on main for the tagged SHA, for ci.yml and pages.yml, and needs completed/success. I ran the same query for b726432: both are found and green (ci 53217812656, pages 53217812335). The guard's first use on a real v* tag will be v0.20.0; release.yml last ran for v0.19.0, before the guard existed. | .github/workflows/release.yml | No workflow change needed. Push the release commit as the newest commit of its push, and run this query yourself before asking for the tag. |
| ci.yml and pages.yml triggers | ci.yml: every pull_request, and push to main; no path filter, no concurrency block. pages.yml: push to main, plus workflow_dispatch; no path filter; concurrency group 'pages' with cancel-in-progress: false. A running pages run is not cancelled, but GitHub cancels one still waiting in the group when a newer one queues. | .github/workflows/pages.yml | Every push to main starts both, docs-only included. Push nothing else to main until pages is green on the release commit and the release is published. A manually started pages run does not count for the guard. |
| needs: direct push to main allowed | present. The GitHub API reports main as not protected and the repo has no rulesets. Local main and origin/main are both b726432. The 0.19.0 release commit c532af8 was also pushed straight to main. | — | No pull request is required. Nothing on GitHub stops a wrong push, so the user's yes is the only gate. |
| needs: PyPI and Pages path works | present for 0.19.0. The horizon 65 status file (:156, :224-233) records ci 53089649168 (8 jobs) and pages 53089649204 green on c532af8, release run 53136067091 green, and a clean Python 3.13.2 install that worked first try. Checked live now: PyPI's latest is 0.19.0, 0.20.0 is not taken, and the site shows softwareVersion 0.19.0. | docs/roadmaps/agentic-dataops/horizons/horizon-65-release-0-19-0-staging-copy-clean-up-roadmap.status.json | Reuse that sequence. The pypi job itself is proven; only the guard job before it is new. |
| precedent: shape of the 0.19.0 release commit | c532af8 changed 8 files: GLOSSARY.md, README.md, ADR-0018, promotion.md, upgrade-a-server.md, site/index.html, site/llms-summary.md and src/adops/__init__.py. In horizon 65 the site named 0.19.0 about 7.5 hours before PyPI had it, while the second yes was awaited (status file :246). | — | Expect the same files without promotion.md (7 files). Tell the user in the push question that the site will name 0.20.0 before PyPI has it. |
| conflict: open note about the backfill example | discoveries.md:119 still lists the promotion.md backfill example as open, but docs/playbooks/promotion.md:443 already has '--project /project/current'. | docs/roadmaps/agentic-dataops/discoveries.md | promotion.md needs no edit. Mark the note landed in the closing notes, not in the release commit. |
| working tree state | Uncommitted now: modified docs/roadmaps/agentic-dataops/discoveries.md and tests/.DS_Store; untracked .DS_Store, docs/.DS_Store and docs/roadmaps/.tmp/. | — | Stage the release files by name and check `git show --stat` before asking for the push. |

## Repo guards this plan works under

| Id | Enforces | When | Defined in | Phases |
|---|---|---|---|---|
| g1 | Publishing unless the newest ci.yml run AND the newest pages.yml run from a push to main are completed/success on the exact tagged commit; a missing, running, failed, cancelled or manually started run refuses at once (no waiting). Recovery: get the check green on that commit, re-run the release workflow, never move the tag. The release commit must be the newest commit of its push, or no run exists for it. | push of a tag v* (job guard, before job pypi) | .github/workflows/release.yml | 2 |
| g2 | Publishing when the tag is not v + __version__. The GitHub environment pypi has no protection rules (checked 2027-01-02), so a matching tag on a green commit publishes at once with no human approval. | push of a tag v* (job pypi, needs guard) | .github/workflows/release.yml | 1, 2 |
| g3 | Staged docs or site text with public IPs, EC2/AWS hostnames, bare 12-digit numbers or local .env values. | pre-commit (core.hooksPath is .githooks) | .githooks/pre-commit | 1, 2 |
| g4 | The same identifiers (without the .env check) in any tracked file in scope. | ci.yml unit job and pages.yml build | scripts/identifier_guard.py | 1, 2 |
| g5 | Every link to this repo in README, playbooks, site/llms-summary.md, site/index.html and site/templates/doc.html resolves, README heading anchors included (also github.com links from playbooks); every adops command and option in README and playbooks exists. Not checked: quoted adops messages, links inside GLOSSARY.md or ADRs, the live site. | unit tests | tests/unit/test_docs_links_and_commands.py | 1, 2 |
| g6 | __version__ equals the installed distribution's version, so adops must be reinstalled locally after the bump. | unit tests | tests/unit/test_package.py | 1, 2 |
| g7 | The site builds with no broken internal link, then deploys to the public site at once; softwareVersion comes from __version__. | push to main | .github/workflows/pages.yml | 1, 2 |
| g8 | The unit job passes with 100% line and branch coverage of adops (fail_under in pyproject.toml) against real Postgres. | on pull request and push to main | .github/workflows/ci.yml | 1, 2 |
| g9 | release.yml keeps its tag-only trigger, its guard job and steps, needs: guard, permissions and version check. | unit tests | tests/unit/test_release_guard.py | 1, 2 |
| g10 | Two Docker e2e jobs pass, 30 minutes each at most: 'sync and Server on DuckDB' and 'Server on Postgres'. | on pull request and push to main | .github/workflows/ci.yml | 1, 2 |
| g11 | Five connector job runs pass, 15 minutes each at most: MySQL 8.4, MariaDB 11.4, SQL Server, MongoDB, Community. | on pull request and push to main | .github/workflows/ci.yml | 1, 2 |
| g12 | Ruff E, F, W, I, B, UP findings; Python lines over 100 characters. | ci.yml unit job | pyproject.toml | 1, 2 |
| g13 | uv.lock matches pyproject.toml. | every ci.yml job and pages.yml | .github/workflows/ci.yml | 1, 2 |
| g14 | The built wheel holds the listed Project template files. | ci.yml unit job | .github/workflows/ci.yml | 1, 2 |

## Out of Scope

- Any behaviour change under src/adops — the release publishes what is already merged; only the version line changes.
- A time limit or keepalives for the clean-staging lock check — a code change deferred by horizon 67; the limit is already documented.
- Naming more than views (functions, foreign keys, added tables, row-type views) — deferred by horizon 67 and documented as a limit.
- Naming views or checking the lock in drop-branch, server-rollback or ordinary runs — deferred by horizon 67.
- Changing release.yml, its guard or the pypi environment's protection rules — horizon 66 finished the guard, and this release only uses it.
- Extending the docs tests to quoted messages, quoted remote commands or `psql -U adops` — the user chose links and commands only.
- Cleaning raw_<source>_staging copies or local .adops/dlt folders — deferred by earlier horizons.
- Rescoring or redesigning the site comparison, or editing older re-check entries — only a dated 0.20 entry is added.
- Rebuilding a real Server or running `adops clean-staging --delete` on a real Warehouse — each operator does that after the release.
- Changing 0.19.0 or moving its tag — released versions are final.
- The Branch slice for heavy Sync Steps (MAP row 69) and the older open blockers — unrelated to this release.
- Add a time limit or keepalives to the clean-staging lock check: fails gate 1 (asked for); it is a code change, this release changes no behaviour, and the upgrade notes state the limit.
- Name more than views in the clean-staging output (functions, foreign keys, added tables, views that use only a row type): fails gate 1 (asked for); deferred by horizon 67 and documented as a limit.
- Name views or check the lock in drop-branch, server-rollback or ordinary runs: fails gate 1 (asked for); deferred by horizon 67.
- Change release.yml, its guard or the protection rules of the pypi environment: fails gate 2 (needed now); the guard is finished and this release is its first real use.
- Extend the docs tests to quoted adops messages and quoted remote commands: fails gate 2 (needed now); this release compares the quoted messages with the code by hand.
- Clean raw_<source>_staging copies or local .adops/dlt folders of removed Steps: fails gate 1 (asked for); deferred by earlier horizons.
- Rescore or redesign the site comparison: fails gate 1 (asked for); this release adds only the dated 0.20 re-check entry.
- Rebuild a real Server or run `adops clean-staging --delete` on a real Warehouse: fails gate 1 (asked for); each operator does that after the release.
- The Branch slice for heavy Sync Steps (MAP row 69) and the older open blockers: fails gate 1 (asked for); unrelated to this release.

## Success Criteria

- All of these hold. (1) `src/adops/__init__.py` line 1 is `__version__ = "0.20.0"`, the README status line (:22) says 0.20.x, and `tests/unit/test_package.py` passes after a local reinstall of adops. (2) A whitespace-tolerant search outside docs/roadmaps finds zero 'release after 0.19.0' (7 today: GLOSSARY 3, README 2, ADR-0018 1, upgrade-a-server.md 1), and README :547 and :621 name 0.20.0 instead of 'later releases'. True history such as 'from 0.19.0', 'The output of 0.19.0 does not name that view' and 'older than 0.19.0' keeps its meaning. (3) README has an 'Upgrading from 0.19.0' section above 'Upgrading from 0.18.0', and upgrade-a-server.md has a '0.19.0 to 0.20.0' bullet after the '0.18.0 to 0.19.0' one that links to the new heading. Every claim and quoted message in both matches `src/adops/interface/clean_staging_command.py` and the code behind it. (4) site/index.html and site/llms-summary.md each have a dated 0.20 re-check entry; the two agree and scores are kept. (5) The release commit changes nothing under src/ except the version line and nothing under .github/ compared with b726432. Ruff, the Identifier Guard, the docs link/command test, the unit tests and the local site build pass. (6) After the user's yes, main is pushed with the release commit as its newest commit, and all 8 ci.yml job runs (unit, 2 e2e, 5 connector) and pages.yml are green on that exact commit. (7) Before the tag, the live pages and README links are checked and show softwareVersion 0.20.0, the new re-check entry and the updated playbook. (8) After a second yes, tag v0.20.0 is on that same commit, and both the guard and pypi jobs of release.yml succeed. (9) A clean Python 3.13 install of adops==0.20.0 from PyPI reports 0.20.0, runs `adops clean-staging --help`, and contains the horizon 67 output texts. (10) Closing notes are pushed only after a third yes.
- Change version and upgrade notes to 0.20.0: One local, unpushed 7-file commit on main that sets version 0.20.0 and carries the final release notes, with all local gates and the old-wording search clean.
- Test and publish adops 0.20.0 to PyPI: adops 0.20.0 on PyPI, published from tag v0.20.0 on the main commit whose 8 ci.yml job runs and pages.yml are all green.

## Candid Review

Verdict: Go. Biggest worry: The lock and --delete limits get restated by hand in a new README section and playbook bullet, though README:511-593 already has them. No test compares such claims with the code, and a wrong one is permanent on PyPI's page for 0.20.0. Answered in the plan: the new section is shorter and links to the existing limits, and every claim is compared with the code.

Size checks: none needed, because nothing accumulates.

## Alignment Preview

No redirect. Two points from the review were fixed before the user saw the plan: a shorter upgrade section, and exit code 1 of the plain list. The user accepted the plan.

## Quality Gate

Lite path. Blockers: none. Major: 2 raised and fixed. Several planned sentences did not say that the lost-lock result exists only on Postgres, and two pass criteria could not be met as written. The orchestrator applied the exact proposed wording, so no healer call was needed. All 32 code references were confirmed by a script. The plan was not checked a second time. Accepted debt: none. Verdict: passed.

## Cost

7 helper calls: memory, analysis, discovery, steps, candid review, acceptance criteria, quality review. The budget was 7 to 9.

## Full analysis

Domain shape: technical — The objective is about release machinery (version, documentation, CI, tag, PyPI and the site), and no domain rule or workflow changes.

| Term | Meaning |
|---|---|
| Release commit | The one commit on main that sets version 0.20.0 and the final documentation, and that ci, pages and the tag must all point to. |
| Release tag | The git tag v0.20.0, whose push starts release.yml and which never moves afterwards. |
| Release guard | The guard job in release.yml that refuses to publish unless the newest ci and pages push runs on main are green on the exact tagged commit. |
| Proof bar | The checks a release must pass: all 8 ci.yml job runs and pages.yml green on the tagged commit, live pages checked before the tag, a successful publish, and a clean Python 3.13 install. |
| Upgrade note | The README section 'Upgrading from 0.19.0' and its matching bullet in docs/playbooks/upgrade-a-server.md, which tell users what changes for them in 0.20.0. |
| Scorecard re-check | The dated entry in site/index.html and site/llms-summary.md saying the adops scores were reviewed for this release. |
| Staging Copy | The hidden `heavy_<source>_<token>` schema that a Full Refresh table loads into before its rows become visible; one left behind is what `adops clean-staging` lists and drops. |
| Clean install | Installing adops==0.20.0 from PyPI into a new Python 3.13 environment, to prove that the published package works. |
| Release packaging and public wording | The version line and the texts that users read, prepared before anything is published. |
| Release pipeline (CI, tag, PyPI, GitHub Pages) | The steps from the push to main to the package on PyPI. |

**Assumptions**

- confirmed: Input: main at b726432, level with origin/main, already holds all horizon 66 and 67 code, tests and docs; this release adds only the version line and documentation.
- confirmed: 0.20.0 is a minor bump: `adops clean-staging` says more and can stop or exit 1 in new cases, but no command or option is added. Nothing reloads and nothing needs editing on upgrade.
- confirmed: The release repeats the 0.19.0 shape: one commit straight on main, no pull request. It touches README, GLOSSARY, ADR-0018, upgrade-a-server.md, site/index.html, site/llms-summary.md and the version file.
- confirmed: docs/playbooks/promotion.md needs no edit: its Server backfill example already has `--project /project/current`, although one discoveries.md line still calls it open.
- confirmed: The version has one source, `src/adops/__init__.py`; the build, release.yml and the site's softwareVersion all read it.
- confirmed: The README status line (0.19.x at :22) must change too, although the task does not name it.
- confirmed: General uses of 'later release(s)' stay: README :919 (starter files) and three places in docs/playbooks/run-a-trial-server-on-aws.md do not mean 0.20.0.
- confirmed: The safety rule 'any Server or Project on that Warehouse is older than 0.19.0' stays at 0.19.0, because horizon 67 did not change it.
- confirmed: The upgrade notes cover what a user sees: views named on Postgres, the old-schema hint, the stop on a lost lock, and dropped / not dropped / unknown with exit code 1. They also say to rebuild the Server for 0.20.0. The publish guard and docs tests are maintainer-only and need no upgrade step.
- confirmed: Scorecard scores stay as they are; the 0.20 entry only records a re-check, and older dated entries are not edited.
- confirmed: The docs link/command test now checks README anchors, including github.com links from playbooks, and that adops commands and options exist. Quoted adops messages are still compared with the code by hand.
- confirmed: The release guard needs no change. Horizon 66 proved it in a trial run, and v0.20.0 is its first real use.
- confirmed: PyPI trusted publishing and the GitHub Pages deploy still work as they did for 0.19.0.

**Risks**

- Publishing cannot be undone: a PyPI version cannot be replaced and tags never move, so a fault found after the tag needs 0.20.1.
- The pypi environment has no protection rule, so a matching tag on a green commit publishes at once. The guard proves that checks are green, not that the user agreed, so the yes before the tag is the last human stop.
- This is the guard's first real use. It refuses at once, without waiting, if ci or pages is missing, running, failed, cancelled or only started by hand. Recovery is to get the check green on that commit and re-run the release workflow, never to move the tag.
- The guard needs a push run on main for the tagged commit, so the release commit must be the newest commit of its push. Pushing a later commit with it would leave no run to find.
- Re-running pages on an older commit puts that older site live until pages runs again for the newest commit, so push no closing notes before the release is published.
- The push to main deploys the public site at once, so the site names 0.20.0 before PyPI has it. Ask for the tag approval soon after the checks are green and the live pages are checked.
- Planning approval counts for none of the three required ones: execution must stop and ask before the push to main, before the tag and before the closing notes are pushed.
- A blind search-and-replace can damage true history or break sentences, such as upgrade-a-server.md :212-213 ('Rebuild the Server for that release to get it') and ADR-0018 :193 ('0.19.0 does not do this'). Read each of the 9 places in context.
- No test compares quoted adops messages or wording with the code, so a wrong quote or claim in the notes passes CI.
- Notes that overstate safety could cause data loss. `--delete` still covers the whole Warehouse without asking, and still drops copies that have views or the old-schema hint. Not every removed object is named, and a lock lost during a drop is reported, not prevented.
- The notes must not promise that a lost lock is always noticed: the lock check has no time limit, so on a silently dead network `--delete` can hang (open discovery, read from code, not run).
- Horizon 65's check 'no .github change since the last tag' would fail now, because release.yml changed in horizon 66. Compare .github and src with b726432 instead.
- A flaky e2e or wall-clock test can turn ci red, which now also blocks publishing. Read the failure before a re-run; a real fix makes a new commit that needs all checks again.
- Unrelated local changes (discoveries.md, .DS_Store files, docs/roadmaps/.tmp/) could be swept into the release commit, so stage files by name.
- The Identifier Guard blocks docs holding public IP addresses, AWS hostnames or 12-digit numbers. The version test fails locally until adops is reinstalled after the bump.
- A clean install right after publishing can fail or fetch an older version while the PyPI index or a cache catches up. Pin adops==0.20.0, bypass the cache and retry before calling it a fault.
- Apparent conflict with the horizon 67 decision 'no version bump, tag or release': that limited horizon 67 only, which is merged, so nothing is reopened.
