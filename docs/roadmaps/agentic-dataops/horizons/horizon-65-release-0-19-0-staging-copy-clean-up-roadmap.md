# Horizon 65: release adops 0.19.0

A horizon is one small, separately planned round of work.

## 🎯 What are we trying to achieve?

Publish adops 0.19.0 to PyPI, so that users get `adops clean-staging`, the command that lists leftover Staging Copies and drops the proven ones on request. The docs name 0.19.0, a new upgrade note explains the command and its dangers, and one Server command in the docs is corrected. It is done when CI is green on the exact tagged commit, a clean install reports 0.19.0 and the live site shows it.

## 🧠 Why does this change need to happen?

The command is on main (horizon 64, PR #21), but PyPI still has 0.18.0 and the docs speak of an unnamed later release. The command deletes data without asking, so people need a complete warning before they get it. The by-hand `adops drop-branch` Server command in the promotion playbook can read an old `adops.yaml`.

## At a glance

- Phases: 2
- Complexity: Low
- Main risk: a PyPI version can never be replaced, so a wrong note or version needs 0.19.1. The wording and the live pages are checked before the tag.
- Quality target: every local gate, all 8 CI jobs and the site build green on the tagged commit
- Testing focus: complete delete warnings, claims against the code, exact-commit CI, live pages, a clean install
- The user is asked before the push, again before the tag, and before the closing notes are pushed

## Order of work

```
Phase 1 — Change version and upgrade notes to 0.19.0
        ↓  (Phase 2 publishes exactly the commit Phase 1 makes)
Phase 2 — Test and publish adops 0.19.0 to PyPI
```

```mermaid
graph TD
  P1["Change version and upgrade notes to 0.19.0 (bump-version-and-0-19-upgrade-notes)"]
  P2["Test and publish adops 0.19.0 to PyPI (publish-adops-0-19-0)"]
  P1 --> P2
```

### Phase 1 — Change version and upgrade notes to 0.19.0

Technical ID: `bump-version-and-0-19-upgrade-notes` · Release packaging and public wording · cross-cutting · small blast radius

**Goal** — src/adops/__init__.py says 0.19.0, current documents name 0.19.0 instead of 'the release after 0.18.0', new upgrade notes describe only what `adops clean-staging` really does, and the by-hand drop-branch command reads the deployed Project, all in one local commit on main that is not pushed.

**Why** — A version on PyPI can never be replaced, so the version line and the notes that users read must be right before publishing. `adops clean-staging` deletes data without asking, so an inaccurate upgrade note could cost a user data. This is one small slice (one line of code plus wording, no behaviour change), so its layer is cross-cutting.

**Changes**

- Line numbers below are from defa54c and move as you edit; find each place by its text. Never do a blanket replacement of 0.18.0.
- Set `__version__ = "0.19.0"` in src/adops/__init__.py:1, then run `uv sync --locked --reinstall-package adops` and `uv run pytest tests/unit/test_package.py`. This is the only src change; edit no test, template, workflow, script, pyproject.toml or uv.lock (its 0.18.0 belongs to docstring-parser).
- README.md:22: the status becomes 0.19.x.
- Swap 'the release after 0.18.0' for '0.19.0' in the 12 places where the sentence still reads well: README.md 513 and 638; GLOSSARY.md 197, 417 and 421; ADR-0018 138, 141, 184 and 199; docs/playbooks/promotion.md 381 and 391; docs/playbooks/upgrade-a-server.md 94.
- Reword the other 4 places. README.md:685-686: 'Once every Server and Project that uses the Warehouse runs 0.19.0 or later'. README.md:697: '`adops clean-staging --delete` (from 0.19.0) does'. upgrade-a-server.md:76-77: 'Once every Server and Project runs 0.19.0 or later, the first release with `adops clean-staging`'. upgrade-a-server.md:181-182: 'comes with 0.19.0, so rebuild the Server for 0.19.0 or later first'. Rewrap only the paragraphs you change.
- README.md: under '## Upgrade a Project to a new adops release' (:556) and above 'Upgrading from 0.17.0' (:558), add the section '### Upgrading from 0.18.0: clean up leftover Staging Copies'. Say that 0.19.0 adds one command, `adops clean-staging`; that nothing reloads on upgrade, no existing run changes and there is nothing to edit; and that a Server has the command only after it is rebuilt for 0.19.0.
- In the same section say who may need the command: a Step that was renamed, removed or left without a Full Refresh table can leave its last Staging Copy (a hidden `heavy_...` schema) behind, and an old shared `heavy_<source>` schema may remain from before 0.16.0. Say that it replaces the manual schema query and DROP of the older notes, without printing a manual DROP for these copies. Drop an old shared schema only once every Server and Project that uses the Warehouse runs 0.19.0 or later, as the 0.15.0 notes say; `--delete` cannot leave a schema out, so while the list shows an old shared `heavy_<source>` schema, wait with `--delete` until then.
- In the same section state the limits: list first; without `--env` it looks at dev; it looks through the whole Warehouse, including other Environments and Projects; `--delete` drops only copies adops can prove it made, does not ask, cannot be undone, takes everything in the copy including tables people added, can wait up to 5 minutes for running Pipelines while holding back new runs, and on Postgres also removes views that read from a dropped copy without naming them. It does not clean `raw_<source>_staging`. Link to #clean-up-leftover-staging-copies for the rest instead of repeating it.
- Do not write that it finds only your own Project's leftovers, that an empty list proves the Warehouse is clean, or that no rebuild is needed. Compare each claim with src/adops/interface/clean_staging_command.py and src/adops/application/clean_staging.py.
- docs/playbooks/upgrade-a-server.md: after the '0.17.0 to 0.18.0' bullet (:100-106) add 'For 0.18.0 to 0.19.0 there is nothing to edit before this rebuild and no reload on upgrade.' Add that after the rebuild `adops clean-staging` lists leftover Staging Copies and `--delete` drops the proven ones without asking, link the playbook's own #clean-up-leftover-staging-copies section, and end with the README link https://github.com/Basiliskin/agentic-data-ops#upgrading-from-0180-clean-up-leftover-staging-copies.
- docs/playbooks/upgrade-a-server.md, section 'Clean up leftover Staging Copies' (:179-200): beside the `--delete` command add that it covers the whole Warehouse, including copies of other Environments and Projects, takes everything in a copy, including tables people added, and must wait while the list shows an old shared `heavy_<source>` schema and any Server or Project on that Warehouse is older than 0.19.0.
- Compare that link's anchor with the new README heading using `github_slug` in scripts/build_site.py, because no automatic check covers links to github.com.
- docs/playbooks/promotion.md:525: the by-hand command ends `dagster_daemon adops drop-branch <branch> --project /project/current`, because the Server reads the deployed Project there and no longer the root adops.yaml. Change no other command and no generated workflow.
- site/index.html: after the 0.18 re-check line (:129) add 'Re-checked on <today> for 0.19, scores kept: Reliability (`adops clean-staging` now lists and drops staging copies left by renamed or removed Steps, but only when a person runs it, and there is still one VM and no failover).' Follow the markup of the line above. Add the same date and reason to site/llms-summary.md after the 0.18 entry (:65-66), inside the same parenthesis. Change no score, competitor cell, older date or price.
- Leave true history: 'Up to 0.18.0' (ADR-0018:184), '0.18.0 and earlier do not have it' or 'this command' (README 513, 640-641, 687-688), 'from 0.18.0' (README 560, GLOSSARY 405 and 413, ADR-0018:15), all older upgrade headings, and the manual TRUNCATE step for `raw_<source>_staging`.
- Run a search from the repo root that also finds phrases split over lines. On defa54c it lists 16 'release after' matches plus the status line; after the edits it must print 'clean' and exit 0: `python3 -c 'import re,sys,pathlib as p; fs=[p.Path("README.md"),p.Path("GLOSSARY.md"),*p.Path("docs/adr").glob("*.md"),*p.Path("docs/playbooks").glob("*.md"),p.Path("site/index.html"),p.Path("site/llms-summary.md")]; h=[f"{f}:{t.count(chr(10),0,m.start())+1}: {m.group()!r}" for f in fs for t in [f.read_text()] for m in re.finditer(r"release\s+after\s+0\.18\.0|Status:\s+0\.18\.x",t)]; print("\n".join(h) or "clean"); sys.exit(bool(h))'`. Then read `git diff` once to confirm that the history above is unchanged.
- After the last edit run the full unit suite with 100% coverage in the background: `ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres uv run pytest tests/unit --cov --cov-report=term-missing`, or the same whole suite split into parallel parts with one combined coverage report. Meanwhile run `uv run ruff check`, `uv run python scripts/identifier_guard.py` and `uv run python scripts/build_site.py` (0 broken links, softwareVersion 0.19.0 in the built home page).
- When all gates pass, make one local commit on main, staging the 8 files by explicit path. Leave out docs/roadmaps (including the already modified discoveries.md and .tmp) and every .DS_Store. Bypass no hook. Do not push or tag.

**Files / areas**

- src/adops/__init__.py
- README.md
- GLOSSARY.md
- docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md
- docs/playbooks/promotion.md
- docs/playbooks/upgrade-a-server.md
- site/index.html
- site/llms-summary.md

**How to verify**

- A reader learns what --delete can destroy before running it: The new README section tells the reader to run `adops clean-staging` without `--delete` first, and says that without `--env` the command looks at dev.
- An old shared heavy schema is dropped only after every Server and Project is upgraded: The new README section and the playbook section 'Clean up leftover Staging Copies' say to wait with `--delete` altogether while the list shows an old shared `heavy_<source>` schema and any Server or Project on that Warehouse is older than 0.19.0.
- The notes promise nothing the command does not do: The section says that nothing reloads on upgrade, no existing run changes and there is nothing to edit, and that a Server has the command only after it is rebuilt for 0.19.0.
- Current text names 0.19.0 and true history is untouched: The multi-line search given in this phase's changes prints `clean` and exits 0. On defa54c it finds 16 'release after 0.18.0' matches and the status line.
- Commands and links for a Server operator work as written: The by-hand command in docs/playbooks/promotion.md is `docker compose --profile server run --rm --no-deps dagster_daemon adops drop-branch <branch> --project /project/current`, the same form as the clean-staging commands in docs/playbooks/upgrade-a-server.md.
- The release commit holds the release and nothing else: `git log origin/main..main --oneline` shows one commit, and `git show --stat --format= HEAD` lists exactly 8 files: src/adops/__init__.py, README.md, GLOSSARY.md, ADR-0018, docs/playbooks/promotion.md, docs/playbooks/upgrade-a-server.md, site/index.html and site/llms-summary.md.

**Done when** — One local, unpushed 8-file commit on main that sets version 0.19.0 and carries the final release notes, with all local gates and the stale-wording search clean. Every check under *How to verify* passes its bar.

**Depends on** — nothing, can start immediately

**Guards**

- g1: the local unit run with 100% coverage passes before the commit; only the version line changes in src.
- g2: the pre-commit Identifier Guard scans the staged documents; a rejected line is rephrased and the hook is never skipped.
- g3: the same guard runs over all tracked files before the commit.
- g4: __version__ is exactly 0.19.0, so the later tag v0.19.0 matches; no tag is made here.
- g5: only the version line changes in src; both e2e jobs prove this commit in the publish phase, before the tag.
- g6: only the version line changes in src; the 5 connector jobs prove this commit in the publish phase, before the tag.
- g7: `uv run python scripts/build_site.py` reports 0 broken links after the last edit; the new README anchor, which it does not check, is compared by hand.
- g8: `uv run ruff check` passes before the commit.
- g9: `uv sync --locked` is used, and pyproject.toml and uv.lock show no diff.
- g10: adops is reinstalled after the bump, then tests/unit/test_package.py runs.

<details><summary>Reference: full rubric</summary>

**A reader learns what --delete can destroy before running it** (`delete-warning-is-complete`, bar 9/10) — The README section 'Upgrading from 0.18.0' and the 0.18.0 to 0.19.0 path through docs/playbooks/upgrade-a-server.md tell a reader to list first and state every way `adops clean-staging --delete` can remove something they wanted to keep. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; 9 is the bar because the command deletes data without asking.

Passes when:

- The new README section tells the reader to run `adops clean-staging` without `--delete` first, and says that without `--env` the command looks at dev.
- The section says that both forms look through the whole Warehouse, including schemas of other Environments and Projects that share it.
- The section says that `--delete` drops every copy adops can prove it made, does not ask, cannot be undone, and takes everything in the copy, including tables people added to it.
- The section says that `--delete` cannot leave one proven copy out (the command has only the options `--env`, `--delete` and `--project`).
- The section says that on Postgres a view elsewhere that reads from a dropped copy is removed too and that the output does not name it. It does not claim this for DuckDB.
- The section says that `--delete` can wait up to 5 minutes for running Pipelines and holds back new runs meanwhile.
- In docs/playbooks/upgrade-a-server.md, section 'Clean up leftover Staging Copies', the text next to the `--delete` command says that it covers copies of other Environments and Projects and takes tables people added.

Fails when, for example:

- The section says `--delete` 'drops only copies adops can prove it made' and stops there, so a reader takes 'proven' to mean 'safe' and loses a table a colleague put in a proven copy.
- The README has every warning, but the playbook, where the Server operator copies the command from, still omits other Projects.
- The view warning is written without 'on Postgres', or omits that the removed view is not named in the output.

**An old shared heavy schema is dropped only after every Server and Project is upgraded** (`old-shared-schema-order`, bar 9/10) — Every place that tells a reader to drop an old shared `heavy_<source>` schema puts the condition first: every Server and Project that uses the Warehouse runs 0.19.0 or later. The new section draws the consequence for the all-or-nothing `--delete`. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; 9 is the bar because the wrong order can drop a schema an older adops is loading into.

Passes when:

- The new README section and the playbook section 'Clean up leftover Staging Copies' say to wait with `--delete` altogether while the list shows an old shared `heavy_<source>` schema and any Server or Project on that Warehouse is older than 0.19.0.
- The section says why waiting is needed: `--delete` cannot leave that schema out, and an older adops version may still be loading there.
- The reworded sentences in README 'Upgrading from 0.15.0' and in the 0.15.0 to 0.16.0 bullet of docs/playbooks/upgrade-a-server.md still make 'every Server and Project' the condition, with '0.19.0 or later' as the version.
- A reader can tell the old shared name `heavy_<source>` from a Step's own `heavy_<source>_<token>` name in the new section.
- The new section and the new playbook bullet print no manual `DROP SCHEMA` for these copies.

Fails when, for example:

- The section says 'upgrade your Server, then run --delete', which is right for one Server but wrong when a second Project on the same Warehouse still runs 0.15.0.
- The wait rule covers only the old schema ('do not drop it yet'), so the reader runs `--delete` for the other copies and drops the old schema with them.
- The rewording says '0.19.0' but drops 'or later', or says 'the Server' instead of every Server and Project.

**The notes promise nothing the command does not do** (`claims-match-shipped-command`, bar 8/10) — Every statement about `adops clean-staging` and about the upgrade itself in the new README section and playbook bullet is true of the code in this commit. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; 8 is the bar.

Passes when:

- The section says that nothing reloads on upgrade, no existing run changes and there is nothing to edit, and that a Server has the command only after it is rebuilt for 0.19.0.
- The section names the two sources of leftovers: a Step that was renamed, removed or left without a Full Refresh table, and an old shared schema from before 0.16.0.
- No sentence says that an empty list proves the Warehouse is clean. The command itself limits that answer to the schemas the database user can see.
- No sentence says that the command finds only your own Project's copies, asks for confirmation, or cleans `raw_<source>_staging`. The section says that it does not clean `raw_<source>_staging`.
- For the output groups and other details the section links to `#clean-up-leftover-staging-copies` instead of repeating them.

Fails when, for example:

- 'After the upgrade, run it once to make sure nothing is left' is written, although schemas the database user cannot see are not listed.
- The section says 'nothing to do on upgrade' and forgets that the command is missing on a Server until it is rebuilt.
- 'Up to 5 minutes' is written as the time the whole command takes, although it is the wait for running Pipelines.

**Current text names 0.19.0 and true history is untouched** (`version-wording-keeps-history`, bar 8/10) — Every 'release after 0.18.0' is replaced by a sentence that reads correctly with 0.19.0, and statements about older versions are the same as before. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; 8 is the bar.

Passes when:

- The multi-line search given in this phase's changes prints `clean` and exits 0. On defa54c it finds 16 'release after 0.18.0' matches and the status line.
- `git diff defa54c -- README.md GLOSSARY.md docs/adr` leaves these texts in place: '0.18.0 and earlier do not have it' (README), 'From 0.18.0 adops reads less' (README), 'Up to 0.18.0' (ADR-0018), and 'from 0.18.0' in the GLOSSARY entries about cursor indexes.
- Read aloud, each of the 16 changed sentences is grammatical and says that the command exists from 0.19.0 on. None says 'has 0.19.0, which is the first with' or 'for that release' without naming the release.
- `git diff defa54c -- uv.lock pyproject.toml` prints nothing: the 0.18.0 in uv.lock belongs to another package.
- In site/index.html and site/llms-summary.md the 0.19 re-check entries have the same date and the same reason, say that a person must run the command, and keep one VM and no failover as the limit. No score, price or older dated entry changes.

Fails when, for example:

- A search and replace turns 'Up to 0.18.0 a person had to find that schema with a query' into 'Up to 0.19.0', which is false.
- A match split over two lines, such as 'from the release after 0.18.0, `adops' / 'clean-staging --delete`' in docs/playbooks/promotion.md, is replaced but leaves a badly wrapped or doubled phrase.
- The llms-summary.md entry is added after the closing parenthesis, or its reason differs from the one in index.html.

**Commands and links for a Server operator work as written** (`server-commands-and-links-work`, bar 8/10) — The by-hand commands read the deployed Project, and the links added for the upgrade reach the right section. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; 8 is the bar, because no automatic check covers these.

Passes when:

- The by-hand command in docs/playbooks/promotion.md is `docker compose --profile server run --rm --no-deps dagster_daemon adops drop-branch <branch> --project /project/current`, the same form as the clean-staging commands in docs/playbooks/upgrade-a-server.md.
- `git diff defa54c -- src/adops/templates` prints nothing: the generated pull-request workflow mounts its own checkout at `/project` and needs no `--project`.
- docs/playbooks/upgrade-a-server.md has a '0.18.0 to 0.19.0' bullet directly after the '0.17.0 to 0.18.0' one. It says there is nothing to edit before the rebuild and no reload, that the command lists and `--delete` drops the proven copies without asking, and it links to the playbook's own clean-up section.
- Running `github_slug` from scripts/build_site.py on the new README heading text gives exactly the part after `#` in that bullet's README link.
- The new README section stands directly under '## Upgrade a Project to a new adops release', above 'Upgrading from 0.17.0'.

Fails when, for example:

- The heading is reworded late, for example by adding backticks or a comma, and the playbook link keeps the old anchor. The site build still passes because it does not check github.com links.
- `--project /project/current` is also added to the generated workflow, where that folder does not exist.
- The option is put before `adops`, or `<branch>` is lost, so the pasted command fails.

**The release commit holds the release and nothing else** (`release-commit-is-clean`, bar 8/10) — One local commit on main contains exactly the release change, so what is tested later is what was reviewed here. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; 8 is the bar.

Passes when:

- `git log origin/main..main --oneline` shows one commit, and `git show --stat --format= HEAD` lists exactly 8 files: src/adops/__init__.py, README.md, GLOSSARY.md, ADR-0018, docs/playbooks/promotion.md, docs/playbooks/upgrade-a-server.md, site/index.html and site/llms-summary.md.
- `git show HEAD -- src` shows one changed line, `__version__ = "0.19.0"`.
- The commit has no `.DS_Store` file and nothing under docs/roadmaps, although both have local changes in the working tree.
- The full unit run, the site build and the stale-wording search were run after the last edit to these files, and their output shows a pass.
- `git tag -l v0.19.0` and `git ls-remote --tags origin v0.19.0` print nothing.

Fails when, for example:

- `git commit -a` sweeps in tests/.DS_Store, which is tracked and already modified.
- One more wording fix is made after the unit run and site build, and the gates are not repeated.
- A test or template is edited 'while there', so the release is no longer wording plus one version line.

Hint for a failing check: The likeliest failure is a warning that is true but incomplete (other Projects, tables people added, or waiting with --delete altogether while an old shared schema is listed): compare the README section and the playbook text line by line with the two safety dimensions and add the missing sentence in both places.

</details>

### Phase 2 — Test and publish adops 0.19.0 to PyPI

Technical ID: `publish-adops-0-19-0` · Release pipeline (CI, tag, PyPI, GitHub Pages) · cross-cutting · medium blast radius

**Goal** — After a user yes, the release commit is pushed and all 8 ci.yml job runs and pages.yml pass on that exact commit. After a second, separate yes, tag v0.19.0 on it makes release.yml publish adops 0.19.0, which a clean install and the live site confirm.

**Why** — Pushing changes the public site, and pushing the tag at once uploads a package version that can never be replaced. Each step therefore needs its own yes from the user, and the tag needs green tests on the exact commit being released, because the publishing workflow does not check them itself.

**Changes**

- Before the push, run `git fetch origin` and check: origin/main is still defa54c; `git log origin/main..main --oneline` shows only the release commit; `git diff --stat origin/main..main` shows only its 8 files; `git diff v0.18.0..main -- .github scripts pyproject.toml uv.lock src/adops/templates` is empty; tag v0.19.0 is still free locally and on origin. If not, diagnose first.
- Rerun the stale-wording search and the quick gates (ruff, Identifier Guard, site build). Repeat the full unit suite only if the commit changed since it passed.
- Stop and ask the user for the first yes, saying that the push makes the public site name 0.19.0 while PyPI still has 0.18.0. Approval given during planning does not count. After the yes, run `git push origin main` (no force, no --follow-tags).
- Wait in the background until all 8 ci.yml job runs (unit, e2e DuckDB, e2e Postgres, MySQL 8.4, MariaDB 11.4, SQL Server, MongoDB, Community) and pages.yml are green on that exact commit (`gh run list --commit <sha>`). Record the run ids.
- Read any failure before a rerun. Allow one rerun on the same commit for an infrastructure timeout and record its cause. Fix a real failure in a new commit and go back to the first ask; the new commit then needs all checks itself. Loosen no timeout or assert, and never tag an older commit.
- Before the second ask, while a wrong claim can still be fixed in 0.19.0: check with curl under https://basiliskin.github.io/agentic-data-ops/ that the home page shows softwareVersion 0.19.0 and the 0.19 re-check line, that llms.txt has the 0.19 entry, that the promotion page's drop-branch command has `--project /project/current`, and that the upgrade page has the 0.18.0 to 0.19.0 bullet. Check on GitHub that the bullet's README link reaches the new section. If something is wrong, fix it in a new commit and go back to the first ask.
- Soon after CI and the site build turn green, check that `git show <sha>:src/adops/__init__.py` reads 0.19.0, then stop and ask for the second, separate yes. Quote the green results, say that the tag publishes at once and the version cannot be replaced, and say that the public site already names 0.19.0.
- After that yes, run `git tag v0.19.0 <sha>` on exactly the commit that CI and the site build passed on and, as a separate command, `git push origin v0.19.0`; watch release.yml until it has published. On a PyPI upload outage rerun only the failed job. Never move the tag.
- In a new scratch directory outside the repo, make a Python 3.13 virtual environment and run `uv pip install --no-cache adops==0.19.0`, waiting and retrying if the PyPI index lags. `adops --version` must print 0.19.0 and `adops clean-staging --help` must exit 0 and show `--delete`. Run no `--delete` on a real Warehouse.
- After publishing, correct the horizon 64 completed line in state.md (:139): replace 'not released' with PR #21 merged to main as defa54c, released as 0.19.0 in this horizon. Leave the planned line (:138) and older horizons' lines.
- Make one closing commit with explicit paths: that correction, this horizon's closure record (tag SHA and run ids), one decisions.md line, the discoveries.md clean-up after reading its diff (its drop-branch mark is true once the release commit is in), and this horizon's own files. Leave out docs/roadmaps/.tmp and every .DS_Store. Push it only after asking the user.

**Files / areas**

- docs/roadmaps/agentic-dataops/state.md (horizon 64 release correction and closure record)
- docs/roadmaps/agentic-dataops/decisions.md (one closure line)
- docs/roadmaps/agentic-dataops/discoveries.md (existing clean-up marks)
- docs/roadmaps/agentic-dataops/next-horizon-brief.md (if the planning run changed it)
- docs/roadmaps/agentic-dataops/horizons/ (this horizon's own roadmap and ledger files)

**How to verify**

- The user approves the push and the tag separately, each at the time: The first question is asked before `git push origin main` and says that the push makes the public site name 0.19.0 while PyPI still has 0.18.0. The user's yes comes before the push.
- CI and the site build are green on the exact commit that is tagged: `gh run list --commit $(git rev-parse 'v0.19.0^{commit}')` shows a successful ci run and a successful pages run started by a push to main.
- The public pages are right while a mistake can still be fixed in 0.19.0: Before the second question, `curl` of https://basiliskin.github.io/agentic-data-ops/ shows `softwareVersion` 0.19.0 and the 'for 0.19' re-check line.
- A stranger can install 0.19.0 from PyPI and use the new command: `gh run list --workflow release.yml` shows a successful run for v0.19.0, and https://pypi.org/project/adops/0.19.0/ exists.
- The tag never moves and nothing unrelated is published: `git rev-parse v0.19.0` and `git ls-remote --tags origin v0.19.0` show the same object, and `gh run list --workflow release.yml --json headBranch,headSha` shows v0.19.0 with only that commit.

**Done when** — adops 0.19.0 on PyPI, published from tag v0.19.0 on the main commit whose 8 ci.yml job runs and pages.yml are all green. Every check under *How to verify* passes its bar.

**Depends on** — Change version and upgrade notes to 0.19.0

**Guards**

- g1: the unit job with 100% coverage must be green on the release commit before the tag.
- g2: the pre-commit Identifier Guard scans the closing commit; a rejected line is rephrased and the hook is never skipped.
- g3: the same guard must be green in the unit job and pages.yml on the release commit before the tag; the closing commit holds no bare 12-digit number.
- g4: tag v0.19.0 equals v + __version__ and is pushed only after green CI, a green site build and the second yes, because it publishes at once.
- g5: both e2e jobs must be green on the release commit before the tag.
- g6: all 5 connector jobs must be green on the release commit before the tag.
- g7: pages.yml must be green on the release commit; it deploys on the push, so the second yes is asked for soon after CI is green.
- g10: the unit job runs tests/unit/test_package.py on the release commit and must be green before the tag.

**Rollback** — Before the tag: after a user yes, revert the release commit with a new commit and push it, which restores the site. After publishing: 0.19.0 cannot be replaced and its tag never moves; after a user yes, fix the fault in a new commit and publish 0.19.1, and yank 0.19.0 on PyPI if it is harmful.

<details><summary>Reference: full rubric</summary>

**The user approves the push and the tag separately, each at the time** (`two-separate-approvals`, bar 9/10) — Two outward steps, the push to main and the tag push, each wait for their own yes from the user, given in this phase after being asked. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; 9 is the bar because the second step cannot be undone.

Passes when:

- The first question is asked before `git push origin main` and says that the push makes the public site name 0.19.0 while PyPI still has 0.18.0. The user's yes comes before the push.
- The second question is asked only after CI, the site build and the live-page checks have passed. It quotes those results and says that the tag publishes at once and that the version can never be replaced. The user's yes comes before the tag is pushed.
- No approval from planning, from the plan review, from another agent, or from the first question is used as the second yes.
- If a fix commit was needed after the first push, the first question was asked again for that commit and the second question names the new commit.
- `git push origin main` and `git push origin v0.19.0` were run as two separate commands, with no `--follow-tags` and no `--force`.
- The closing commit is pushed only after the user agreed to that push.

Fails when, for example:

- The user answers 'yes, release it' to the first question and the executor treats it as approval for both steps.
- A fix commit is pushed under the first yes because it is 'only a typo'.
- The second question is asked while the last e2e job is still running, so the user approves results that do not exist yet.

**CI and the site build are green on the exact commit that is tagged** (`green-on-the-tagged-commit`, bar 9/10) — The commit under v0.19.0 is the one that passed every job, proven by its full SHA. release.yml checks only that the tag matches the version, so nothing else stops a wrong tag. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; 9 is the bar.

Passes when:

- `gh run list --commit $(git rev-parse 'v0.19.0^{commit}')` shows a successful ci run and a successful pages run started by a push to main.
- `gh run view <ci run id> --json headSha,jobs` shows that SHA and 8 successful job runs: unit, e2e on DuckDB, e2e on Postgres, MySQL 8.4, MariaDB 11.4, SQL Server, MongoDB and Community.
- Both runs finished before the release run for v0.19.0 was created (compare `updatedAt` with `createdAt` in `gh run list --json`).
- `git show 'v0.19.0^{commit}:src/adops/__init__.py'` prints `__version__ = "0.19.0"`, and `git merge-base --is-ancestor v0.19.0 origin/main` exits 0.
- If a job was rerun, the failure was read first, it was an infrastructure fault, it was rerun once on the same commit, and the cause is stated with the run id. No timeout or assertion was loosened.

Fails when, for example:

- CI was green on the release commit, a wording fix was pushed on top, and the tag went on the new commit after only pages.yml had finished.
- The executor checks the newest run on main instead of the run for the tagged SHA.
- A red e2e job is rerun until it passes and is called flaky without anyone reading its log.

**The public pages are right while a mistake can still be fixed in 0.19.0** (`live-pages-checked-before-tag`, bar 8/10) — The deployed pages, not only the local build, are read before the second question is asked. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; 8 is the bar.

Passes when:

- Before the second question, `curl` of https://basiliskin.github.io/agentic-data-ops/ shows `softwareVersion` 0.19.0 and the 'for 0.19' re-check line.
- Before the second question, `curl` of llms.txt on that site shows the 0.19 re-check entry.
- Before the second question, the live promotion page shows the drop-branch command with `--project /project/current`, and the live upgrade page shows the 0.18.0 to 0.19.0 bullet.
- The README link in that bullet was opened on GitHub and lands on the 'Upgrading from 0.18.0' heading, not only on the top of the README.
- A wrong page led to a new commit and a return to the first question, not to a tag with a note to fix it later.

Fails when, for example:

- pages.yml is green, so the pages are not opened, and an old cached copy or a badly rendered bullet goes unnoticed.
- The checks are run after publishing, when a wrong warning about `--delete` needs a 0.19.1.
- The README link returns HTTP 200 and is counted as working, although GitHub returns 200 for an anchor that does not exist.

**A stranger can install 0.19.0 from PyPI and use the new command** (`published-package-works`, bar 8/10) — The package that PyPI serves, not the local checkout or a cached wheel, is 0.19.0 and has `adops clean-staging`. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; 8 is the bar.

Passes when:

- `gh run list --workflow release.yml` shows a successful run for v0.19.0, and https://pypi.org/project/adops/0.19.0/ exists.
- In a new directory outside the repository, with a new Python 3.13 environment, `uv pip install --no-cache adops==0.19.0` succeeds.
- That environment's own `adops --version` (called by its full path or after activation) prints 0.19.0.
- That environment's `adops clean-staging --help` exits 0 and shows `--delete` with the words 'without asking'.
- No `adops clean-staging --delete` was run against a real Warehouse as part of this check.

Fails when, for example:

- The check runs `adops --version` from the repository directory or the shell's PATH and tests the local 0.19.0, not the published one.
- The environment uses the repository's default Python 3.12 instead of 3.13.
- The first install fails because the PyPI index is behind, and the executor calls the release broken or installs without the version pin and gets 0.18.0.

**The tag never moves and nothing unrelated is published** (`release-is-final-and-traceable`, bar 8/10) — The irreversible part of the release happened once, and later commits do not disturb it. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; 8 is the bar.

Passes when:

- `git rev-parse v0.19.0` and `git ls-remote --tags origin v0.19.0` show the same object, and `gh run list --workflow release.yml --json headBranch,headSha` shows v0.19.0 with only that commit.
- `git diff --stat v0.18.0..v0.19.0 -- .github scripts pyproject.toml uv.lock src/adops/templates` prints nothing, unless a fix the user approved in this phase explains the difference.
- `git diff --name-only v0.19.0..main` lists no file under src, site or tests, no `.DS_Store` and nothing under docs/roadmaps/.tmp.
- If the upload to PyPI failed, only the failed job was rerun. If a fault was found after publishing, v0.19.0 stayed where it is and the user was offered 0.19.1.

Fails when, for example:

- The tag is deleted and pushed again on a later commit after an upload error, so the tag and the package on PyPI can differ.
- The closing commit is made with `git add docs` and publishes the planning scratch folder and docs/.DS_Store in the public repository.

Hint for a failing check: The likeliest failure is a check tied to the wrong commit or the wrong moment: resolve the full SHA first, confirm the ci run, the pages run and the live pages for that SHA, and only then ask for the second yes; if the tag is already out, never move it and offer 0.19.1.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| 0.18.0 release commit | f2704a8 changed 7 files (29 insertions, 21 deletions): the version line in src/adops/__init__.py; README.md (status line 0.17.x to 0.18.x, and the upgrade section, whose 'This is not published yet' text became final); GLOSSARY.md (2 'release after 0.17.0' to 'from 0.18.0'); ADR-0018 (1); docs/playbooks/upgrade-a-server.md (1 bullet); site/index.html (1 re-check line); site/llms-summary.md (1 clause). It did not touch uv.lock, pyproject.toml, templates or workflows. | src/adops/__init__.py | Use the same 7 files plus docs/playbooks/promotion.md. One difference: for 0.18.0 the README section and playbook bullet already existed as drafts. For 0.19.0 neither exists, so both must be written from scratch. |
| version-bearing places | No place was missed at 0.18.0 or since. A search outside docs/roadmaps finds the current version only in src/adops/__init__.py:1 and README.md:22 ('Status: 0.18.x'). README install lines (:102, :106) name no version. The template Dockerfile and adops-pull-request.yml use the {{ADOPS_VERSION}} marker, filled from __version__. scripts/build_site.py:263-283 reads softwareVersion from __version__, and llms.txt and llms-full.txt are built from source pages. Other 0.16.0, 0.17.0 and 0.18.0 mentions are true history. The fixed pins in tests (0.0.1, 0.6.0, 0.7.0) are deliberate. | README.md | Change only the version line and README:22 as current-version text. Edit no template, workflow, lock file or test. |
| behaviour since v0.18.0: source code | The src diff v0.18.0..HEAD is 6 files: 4 new clean-staging files, plus warehouse_schemas.py and cli.py. warehouse_schemas.py only renames _list_schemas to list_schemas and _drop_schema to drop_schema; the SQL and callers' behaviour are the same. cli.py only imports and registers clean_staging. No existing command's help text changed; `adops --help` just gains one command. src/adops/templates, pyproject.toml, uv.lock, .github and scripts have no diff. | src/adops/infrastructure/warehouse_schemas.py | The note can truthfully say the new command is the only change: no reload, no changed run, nothing to edit, no new dependency. After `adops upgrade` from an unmodified 0.18.0 Project, the only generated content that differs is the version (Dockerfile Pin and pull-request workflow default). |
| behaviour since v0.18.0: documentation | Outside src and tests, the changed files are GLOSSARY.md, README.md, ADR-0017, ADR-0018, promotion.md and upgrade-a-server.md. The visible change of advice is that the manual schema query and `DROP SCHEMA heavy_...` steps in the 0.15.0 and 0.16.0 upgrade notes were replaced by `adops clean-staging`. | README.md | The note may say the command replaces the manual query and DROP of older notes. Do not bring the manual DROP back. Keep the separate manual TRUNCATE step for raw_<source>_staging (README:642-645), which clean-staging does not cover. |
| wording: total and split lines | A whitespace-tolerant search of tracked files outside docs/roadmaps finds exactly 16 'release after 0.18.0', each on one line; none is split and none is in src, tests or site. README 513, 638, 686, 697; GLOSSARY 197, 417, 421; ADR-0018 138, 141, 184, 199; promotion.md 381, 391; upgrade-a-server.md 76, 94, 181. The command name itself is split at promotion.md:381-382 (`adops` / `clean-staging --delete`). | — | A line-based edit reaches all 16, but keep the whitespace-tolerant search as the final check, because rewrapping could create a split. |
| wording: places that need a rewrite | Four places read badly after a plain swap to '0.19.0'. (1) README.md:685-686 'Once every Server and Project that uses the Warehouse has the release after 0.18.0'. (2) README.md:697 '(in the release after 0.18.0) does'. (3) upgrade-a-server.md:76-77 'has the release after 0.18.0, which is the first with `adops clean-staging`'. (4) upgrade-a-server.md:181-182 'comes with the release after 0.18.0, so rebuild the Server for that release first'. | docs/playbooks/upgrade-a-server.md | Suggested: (1) 'runs 0.19.0 or later'; (2) '(from 0.19.0) does'; (3) 'runs 0.19.0 or later, the first release with `adops clean-staging`'; (4) 'comes with 0.19.0, so rebuild the Server for 0.19.0 or later first'. |
| wording: plain replacements | The other 12 work with a plain swap. 'from the release after 0.18.0' becomes 'from 0.19.0' at GLOSSARY 197, 417, 421; ADR-0018 138, 141, 199; promotion.md 381, 391; upgrade-a-server.md 94; and README 638 (capital 'From'). 'comes with the release after 0.18.0' becomes 'comes with 0.19.0' at README 513 and ADR-0018 184. | — | Leave these true statements alone: 'Up to 0.18.0' (ADR-0018:184), '0.18.0 and earlier do not have it' (README 513, 640-641, 687-688), and 'from 0.18.0' (README 560, GLOSSARY 405 and 413, ADR-0018:15). Rewrap paragraphs whose lines become short. |
| upgrade note: scope and proof | Checked in code. `--env` defaults to dev. The command looks through the whole Warehouse of that Environment, including schemas of other Environments and Projects sharing it, and stage includes Branch Environments. It lists by default and deletes only with `--delete`, with no question and no force option. It drops a schema only when the name is heavy_... (optionally with a br_<branch>__ prefix) and _dlt_version has at least one name, every one starting adops_ and ending _heavy; this is checked again just before the drop. Anything else named heavy_... is reported as Not proven and never deleted, including when the database user may not read the marker. | src/adops/interface/clean_staging_command.py | The note must say: lists by default, whole Warehouse including other Projects, `--delete` does not ask, only proven copies are dropped. It must not say 'only your Project's leftovers' or that an empty list proves the Warehouse is clean. |
| upgrade note: risks and waiting | The drop is DROP SCHEMA ... CASCADE: it cannot be undone, takes any table a person put in the copy and, on Postgres, removes views elsewhere that read from it without naming them. `--delete` waits up to 5 minutes for the Warehouse-wide lock and holds back new runs. On Postgres it takes that lock only if the first look finds a proven copy; on DuckDB it always takes it. On Postgres each schema lock wait is limited to 10 seconds, then that copy is skipped and named. `--delete` exits 1 if a schema was in use or a drop failed. A plain list may show a copy that a running load is using; on DuckDB during a run it stops with 'warehouse busy, try again later'. | src/adops/application/clean_staging.py | Keep the note short: name 'cannot be undone', the unnamed-view risk and the 5-minute wait, then link to README 'Clean up leftover Staging Copies' (:511-554), which already states all of this correctly. Advise listing first. |
| upgrade note: does a Server need a rebuild | Nothing forces an existing Server to change: 0.18.0 keeps working and the release changes no run. To have the command in the Server container, the image must be rebuilt, because the adops version comes only from the Dockerfile Pin. Once a Project merges the `adops upgrade` pull request, the changed Dockerfile makes the next deploy stop with 'This commit changes the Server config' until the Server is rebuilt (upgrade-a-server.md:3-13, promotion.md:340-353). | docs/playbooks/upgrade-a-server.md | Say: nothing to edit before the rebuild and no reload on upgrade; rebuild the Server as for any upgrade; `adops clean-staging` works there only after that rebuild. Do not say 'no rebuild needed' without the condition. |
| upgrade note: existing wording and anchors | README sections are '### Upgrading from X: short summary' under '## Upgrade a Project to a new adops release' (:556), newest first; the 0.17.0 one is :558-596 and opens 'From 0.18.0 adops reads less ... Nothing reloads on upgrade.' Playbook bullets run oldest to newest and end 'The details are in the README's [Upgrading from X](https://github.com/Basiliskin/agentic-data-ops#<anchor>)'. The last one (:100-106) starts 'For 0.17.0 to 0.18.0 there is nothing to edit before this rebuild and no reload on upgrade.' and links #upgrading-from-0170-fewer-whole-table-counts. Anchors are lower-case, drop dots, colons and apostrophes, and turn spaces into hyphens. | README.md | Insert the README section between :556 and :558 and the playbook bullet after :106. Example: heading 'Upgrading from 0.18.0: clean up leftover Staging Copies' gives #upgrading-from-0180-clean-up-leftover-staging-copies. The bullet can also link the playbook's own #clean-up-leftover-staging-copies section (:179). |
| guard g7: README anchors are not checked | The site link check skips external github.com links, so a wrong README anchor in the playbook passes CI and the local site build. | scripts/build_site.py | Compare the new heading's slug with the playbook link by hand or with github_slug in scripts/build_site.py, and open the link on GitHub after the push. |
| drop-branch with --project /project/current | It works by code reading; I did not run it in a Server container. drop_branch has a `--project` option (default '.') and resolves the path, so `current` becomes releases/<commit>. It reads adops.yaml there. .env and .adops in each release folder are links to the shared ones (release_folders.py:18, :72), so secrets and the Branch's dlt state are still found. The container's working folder is /project, so today's command at promotion.md:525 reads the root adops.yaml, which promotion.md:323-324 says is no longer read by the Server. | src/adops/interface/drop_branch_command.py | Change the line to `... dagster_daemon adops drop-branch <branch> --project /project/current`. This matches the clean-staging commands (upgrade-a-server.md:187, :195) and the run command (promotion.md:41). A Server without a `current` link must first do the move to release folders. |
| other by-hand Server commands | No other documented `docker compose ... dagster_daemon adops ...` command has the omission. promotion.md:41 and upgrade-a-server.md:187, :195 already pass --project /project/current; run-production-on-one-vm.md:157 (server-rollback) correctly uses --server-dir /project; upgrade-a-server.md:137 only prints the version. README has no such command. Two looser mentions are not Server commands to paste: `adops backfill ... --env stage` (promotion.md:442) and the shorthand `docker compose run --rm adops run ...` (run-stage-and-prod-on-a-mac.md:244). | docs/playbooks/promotion.md | Fix only promotion.md:525. If someone runs the backfill example inside a Server folder it would also read the root adops.yaml; record that as a possible later docs change, not part of this release. |
| generated workflows | The pull-request workflow's drop-branch step mounts the checkout at /project, so its command without --project is correct. The stage and prod workflows run with --project /project/current; their `validate` steps check the new checkout. | src/adops/templates/github/workflows/adops-pull-request.yml | Do not change templates. That would alter what `adops upgrade` writes and break the 'no code change' limit. |
| site text affected by 0.19.0 | No claim on the site becomes false. site/ does not mention clean-staging or leftover copies. The hidden Staging Copy feature text (index.html:64-68, llms-summary.md:38-42), the scorecard and the vendor table stay true. The Reliability reason 'one VM, no failover' still holds. | site/index.html | Only add the dated re-check: a new line after index.html:129 and a matching clause after the 0.18 one in llms-summary.md (:65-66), inside the same parenthesis. Suggested content: scores kept, Reliability; `adops clean-staging` lists and drops staging copies left by renamed or removed Steps, but only when a person runs it; still one VM and no failover. Use the real date of the release commit in both. |
| conflict: discoveries.md marks the drop-branch fix as landed | The uncommitted change to discoveries.md marks all 8 horizon 64 lines [landed], including the drop-branch command, but promotion.md:525 still lacks the option. Also uncommitted: tests/.DS_Store (tracked, modified), .DS_Store, docs/.DS_Store and docs/roadmaps/.tmp/. | docs/roadmaps/agentic-dataops/discoveries.md | Stage release files by name. Commit discoveries.md only with the closing record, once the fix is really in. |
| guard g4: a matching tag publishes at once | release.yml runs on any pushed v* tag, checks only that it equals v + __version__, then builds and publishes. GitHub shows no protection rules on the pypi environment. The 0.18.0 publish run took 18 seconds. | .github/workflows/release.yml | Before the tag, confirm by hand that ci and pages are green on the exact commit, and get the user's second yes. After the tag there is practically no time to cancel. |
| needs: release and pages workflows working | present. The last two release runs (v0.17.0 and v0.18.0) succeeded, and the pages run on HEAD succeeded. pages.yml deploys on every push to main. | .github/workflows/pages.yml | No workflow change is needed. The push makes the public site say 0.19.0 before PyPI has it, so ask for the tag approval soon after CI is green. |
| needs: CI green on HEAD | present. On defa54c all 8 ci job runs succeeded (unit, 2 e2e, mysql, mariadb, mssql, mongo, community), and so did pages. | .github/workflows/ci.yml | The starting point is good, but the release commit is a new commit and needs its own 8 green job runs and a green pages run. |
| needs: main level with origin and horizon 64 merged | present. Local HEAD, origin/main and the remote's main are all defa54c, the merge of PR #21; no pull request is open. | — | The release commit can go straight on main. Check again just before the push. |
| needs: tag v0.19.0 not taken | present (the name is free). No v0.19* tag exists locally or on origin; v0.18.0 is a lightweight tag on f2704a8 in both places. | — | Create v0.19.0 on the green release commit, lightweight like v0.18.0. |
| needs: 0.19.0 not on PyPI | present (the version is free). PyPI returns 404 for adops 0.19.0, and its latest version is 0.18.0. | — | The version can be published once. A later fault needs 0.19.1. |
| needs: live site on the previous version | present. The live home page shows softwareVersion 0.18.0. | scripts/build_site.py | After the push, check that it shows 0.19.0, the new re-check line and the corrected promotion and upgrade pages. |
| needs: local checks and pre-commit hook | present. core.hooksPath is .githooks. The local environment reports adops 0.18.0 and offers `adops clean-staging --help`. I ran scripts/identifier_guard.py and it printed nothing; I did not capture its exit code. I did not run the unit tests, ruff or the site build. | tests/unit/test_package.py | After the bump run `uv sync --locked --reinstall-package adops`, then tests/unit/test_package.py, ruff, the Identifier Guard and scripts/build_site.py before asking for the push. |
| needs: user's approvals | unknown. The recorded release practice asks the user before the push to main and again before the tag. Nothing in the repo shows either approval for 0.19.0. | — | The plan must stop and ask at both points. |

## Repo guards this plan works under

| Id | Enforces | When | Defined in | Phases |
|---|---|---|---|---|
| g1 | The unit job passes with 100% line and branch coverage of adops (fail_under in pyproject.toml), against real Postgres. | on pull request and push to main | .github/workflows/ci.yml | 1, 2 |
| g2 | Staged docs or site text with public IPs, EC2/AWS hostnames, bare 12-digit numbers or local .env values. | pre-commit (core.hooksPath is .githooks) | .githooks/pre-commit | 1, 2 |
| g3 | The same identifiers (without the .env check) in any tracked file in scope. | ci.yml unit job and pages.yml build | scripts/identifier_guard.py | 1, 2 |
| g4 | Publishing when the tag is not v + __version__. It does NOT check CI, and the pypi environment has no protection rules, so a matching tag publishes at once. | push of a tag v* | .github/workflows/release.yml | 1, 2 |
| g5 | Two Docker e2e jobs pass: 'sync and Server on DuckDB' and 'Server on Postgres', 30 minutes each at most. | on pull request and push to main | .github/workflows/ci.yml | 1, 2 |
| g6 | Five connector jobs pass, 15 minutes each at most: MySQL 8.4, MariaDB 11.4, SQL Server, MongoDB, Community. | on pull request and push to main | .github/workflows/ci.yml | 1, 2 |
| g7 | The site builds with no broken internal link, then deploys to the public site at once. External github.com links, such as playbook links to README anchors, are not checked. | push to main | .github/workflows/pages.yml | 1, 2 |
| g8 | Ruff E, F, W, I, B, UP findings; Python lines over 100 characters. | ci.yml unit job | pyproject.toml | 1 |
| g9 | uv.lock matches pyproject.toml. | every CI job | .github/workflows/ci.yml | 1 |
| g10 | __version__ equals the installed distribution's version, so adops must be reinstalled locally after the bump. | unit tests | tests/unit/test_package.py | 1, 2 |
| g11 | The built wheel holds the listed Project template files. | ci.yml unit job | .github/workflows/ci.yml | — |

## Out of Scope

- Any behaviour change under src/adops — the user agreed to none; only the version line changes.
- New clean-staging features (automatic clean-up, an MCP tool, a force or `--branch` option, sizes or dates in the list) — deferred by horizon 64.
- Clean-up of raw_<source>_staging copies, local dlt folders of removed Steps, or a Warehouse left after a Warehouse Switch — deferred by horizon 64.
- Changing the generated pull-request workflow's drop-branch call — it mounts its own checkout at /project, so it is already correct.
- Rescoring or redesigning the site comparison — this release adds only the dated re-check entry.
- Rebuilding any real Server or running `adops clean-staging --delete` on a real Warehouse — that is each operator's own step after the release.
- Changing 0.18.0 or moving its tag — released versions are final.
- The Branch slice for heavy Sync Steps (MAP row 66) and the older open blockers — unrelated to this release.
- Make release.yml refuse to publish without green CI, and add automated tests for README links and wording: fails gate 2 (needed now); the release checks both by hand, and this is a separate candidate (MAP row 65).
- Fix the known clean-staging limits (no permission hint for an unreadable marker, dependent views not named, a killed lock session not noticed, 'Not dropped' printed after a committed drop): fails gate 1 (asked for); these are code changes, and this release changes no behaviour.
- Check the `adops backfill ... --env stage` example at docs/playbooks/promotion.md:442, which would read the root adops.yaml if run inside a Server folder: fails gate 1 (asked for); it is not written as a Server command, so it is a possible later documentation change.

## Success Criteria

- All of these hold. (1) `src/adops/__init__.py` line 1 is `__version__ = "0.19.0"`, the README status line says 0.19.x, and `tests/unit/test_package.py` passes after a local reinstall of adops. (2) A whitespace-tolerant search outside docs/roadmaps finds zero 'release after 0.18.0' (16 today: README 4, GLOSSARY 3, ADR-0018 4, promotion.md 2, upgrade-a-server.md 3), and true history such as 'from 0.18.0' and 'Up to 0.18.0' is unchanged. (3) README has an 'Upgrading from 0.18.0' section above 'Upgrading from 0.17.0', upgrade-a-server.md has a '0.18.0 to 0.19.0' bullet after the '0.17.0 to 0.18.0' one with a link whose anchor matches the new README heading, and every claim in both matches the shipped command. (4) site/index.html and site/llms-summary.md each have a dated re-check entry for 0.19 that agree with each other. (5) The by-hand drop-branch command in docs/playbooks/promotion.md includes `--project /project/current`. (6) The release commit changes no file under src/ except the version line; ruff, the Identifier Guard and the local site build pass. (7) After the user's yes, main is pushed, and all 8 ci.yml job runs (unit, 2 e2e, 5 connector) and pages.yml are green on that exact commit. (8) After a second yes, tag v0.19.0 is on that same commit and release.yml publishes successfully. (9) A clean Python 3.13 install of adops==0.19.0 from PyPI reports 0.19.0 and offers `adops clean-staging --help`, and the live website shows softwareVersion 0.19.0, the new re-check entry and the corrected playbook pages.
- Change version and upgrade notes to 0.19.0: One local, unpushed 8-file commit on main that sets version 0.19.0 and carries the final release notes, with all local gates and the stale-wording search clean.
- Test and publish adops 0.19.0 to PyPI: adops 0.19.0 on PyPI, published from tag v0.19.0 on the main commit whose 8 ci.yml job runs and pages.yml are all green.

## Candid Review

- Verdict: Go
- Biggest worry: The planned note's limits name lost Postgres views but not that a table a person put in a proven copy is deleted too (README.md:541-543 says so). A reader who stops at the note could lose that table; drop_schema uses CASCADE.
- Size checks: none apply, nothing accumulates
- Changed after the review: the README note and the playbook warn about tables people added and other Projects; the note says when to wait with `--delete`; the live pages are checked before the tag

## Alignment Preview

- The reviewer raised three concerns, listed above. All three were fixed in the plan before the user saw it.
- The user accepted the first preview; no redirect.

## Quality Gate

Lite path, one review pass: passed with 0 blockers and 0 majors. Three minor points were fixed: the wait rule also stands in the playbook, a third source of leftovers is named, and two duplicated out-of-scope entries are gone. One minor point stays open on purpose: no pass criterion covers the wording of the closing record, because rubrics here do not grade project notes. The optional verification call was not needed.

## Cost

7 helper calls, against a budget of 7–9: memory brief, analysis, discovery, phases, candid review, rubrics, critic.

## Full analysis

Domain shape: technical — The objective is about release machinery (version, documentation, CI, tag, PyPI and the site), and no domain rule or workflow changes.

| Term | Meaning |
|---|---|
| Release commit | The one commit on main that sets version 0.19.0 and the final documentation, and that CI, the site build and the tag must all point to. |
| Release tag | The git tag v0.19.0, whose push makes release.yml publish to PyPI at once and which never moves afterwards. |
| Proof bar | The checks a release must pass: all 8 ci.yml job runs and pages.yml green on the exact tagged commit, a successful publish, and a clean Python 3.13 install. |
| Upgrade note | The README section 'Upgrading from 0.18.0' and its matching bullet in docs/playbooks/upgrade-a-server.md, which tell users what changes for them in 0.19.0. |
| Scorecard re-check | The dated entry in site/index.html and site/llms-summary.md saying the adops scores were reviewed for this release. |
| Staging Copy | The hidden `heavy_<source>_<token>` schema that a Full Refresh table loads into before anyone can see it; one left behind is what `adops clean-staging` lists. |
| Clean install | Installing adops==0.19.0 from PyPI into a new Python 3.13 environment, to prove that the published package works. |
| Release packaging and public wording | The part of the release that sets the version and the text users read, before anything is public. |

**Assumptions**

- Input: main at defa54c, level with origin/main, already holds all horizon 64 code; the release adds only the version line and documentation.
- 0.19.0 is a minor bump because it adds a command; nothing reloads and nothing needs editing on upgrade. No existing command or run is meant to behave differently.
- The release follows the 0.18.0 shape (release commit f2704a8, 7 files) plus docs/playbooks/promotion.md, committed straight on main with no pull request.
- The version has one source, `src/adops/__init__.py`; the build, release.yml and the site's softwareVersion read it. The 0.18.0 in uv.lock belongs to docstring-parser and stays.
- The README status line (0.18.x at line 22) is one of the places the version must change, although the task does not name it.
- Wording such as '0.18.0 and earlier do not have it' stays, because it remains true once 0.19.0 is named.
- The scorecard scores stay as they are; the 0.19 line records a re-check, as each recent release did.
- The upgrade notes describe only what the command does: it lists by default and deletes only with `--delete`, covers the whole Warehouse including other Environments and Projects, asks no yes/no question, has no force option, drops only proven copies, and cannot be undone.
- PyPI trusted publishing and the GitHub Pages deploy still work as they did for 0.18.0.
- The upgrade note says to rebuild the Server for 0.19.0 before using the command there.
- confirmed: 0.19.0 is a minor release, straight on main, with the drop-branch docs fix included
- confirmed: scorecard scores stay, only a dated re-check line is added
- confirmed: a fault found after publishing is fixed with 0.19.1
- confirmed: ask before the push, before the tag and before pushing the closing notes

**Risks**

- Publishing cannot be undone: a PyPI version cannot be replaced and tags never move, so a fault found after the tag needs 0.19.1.
- release.yml checks only that the tag matches `__version__`; it does not check CI, and the pypi environment has no protection rule. A tag pushed early or on the wrong commit publishes at once, so CI and the site build must be confirmed by hand on the exact commit.
- The push to main deploys the public site at once, so the site names 0.19.0 before PyPI has it (about 11 hours for 0.17.0). Ask for the tag approval soon after CI is green.
- No approval in this planning run counts as the two required ones: execution must stop and ask the user before the push and again before the tag.
- A blind search-and-replace can damage true history ('from 0.18.0', 'Up to 0.18.0') or leave awkward sentences, such as upgrade-a-server.md:76 'the release after 0.18.0, which is the first with `adops clean-staging`'. Each of the 16 places needs reading in context.
- No test checks README wording or README anchors, and the site link check skips github.com links, so a wrong anchor from the playbook to the new README section would pass CI; check it by hand.
- An upgrade note that overstates safety could cause data loss: `--delete` works across the whole Warehouse without a confirmation, and on Postgres the CASCADE also removes views elsewhere that read a dropped copy, without naming them. The manual DROP that horizon 64 replaced must not come back as advice for these copies.
- A flaky e2e or wall-clock test can turn CI red on the release commit. Read the failure before a rerun; a real fix makes a new commit that needs all checks again.
- Unrelated local changes (discoveries.md, .DS_Store files, docs/roadmaps/.tmp/) could be swept into the release commit; stage files by name. The uncommitted discoveries.md also marks the drop-branch docs fix [landed] before it is done.
- The Identifier Guard blocks documentation holding IP addresses, AWS hostnames or 12-digit numbers, and the version test fails locally until adops is reinstalled after the bump.
- A clean install right after publishing can fail or fetch an older version while the PyPI index or a local cache catches up; pin adops==0.19.0, bypass the cache and retry before calling it a fault.
- Apparent conflict with the horizon 64 decision 'no version bump, tag or release': that line limited horizon 64, which is merged; this separate horizon is the release, so nothing is reopened.
