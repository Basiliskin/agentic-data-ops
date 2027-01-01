# Horizon 66: guards for releases and README links

A horizon is one small, separately planned round of work.

## 🎯 What are we trying to achieve?

A version tag can no longer publish untested code to PyPI, and a dead link or a wrong `adops` command in the docs fails the tests. It is done when the publishing workflow refuses unless the tests (`ci`) and the website build (`pages`) are both green on the exact tagged commit, the docs tests catch every kind of planted mistake, and one pull request is green.

## 🧠 Why does this change need to happen?

Any `v*` tag publishes at once and nothing looks at the test results. Version 0.3.1 was published although its tests failed, and a published version can never be replaced. Nothing checks the README, so a renamed heading or a mistyped command would reach users unnoticed.

## At a glance

- Phases: 2
- Complexity: Low
- Main risk: a fault in the guard lets an untested commit through, or blocks every real release. It is run on real data and once on GitHub before the merge.
- Quality target: all 8 ci job runs green on one pull request, no change under src/adops
- Testing focus: every way a check can be not green, an empty commit value, planted bad links and commands
- The user is asked before anything is pushed and again before the merge; no tag, no release

## Order of work

```
Phase 1 — Block publishing until all checks are green
        ↓  (Phase 2 tries the guard on GitHub and opens one pull request for both)
Phase 2 — Test README links and documented adops commands
```

```mermaid
graph TD
  P1["Block publishing until all checks are green (release-guard-blocks-untested-publish)"]
  P2["Test README links and documented adops commands (docs-link-and-command-tests)"]
  P1 --> P2
```

### Phase 1 — Block publishing until all checks are green

Technical ID: `release-guard-blocks-untested-publish` · Release workflow · cross-cutting · small blast radius (how much it can affect)

**Goal** — Make the release workflow refuse to publish to PyPI unless the newest `ci` run and the newest `pages` run for the exact tagged commit, both started by a push to main, completed successfully. Result: A `.github/workflows/release.yml` whose PyPI job cannot start until its `guard` job has found both `ci` and `pages` green on the tagged commit, proven by a small offline test file and two real read-only runs of the step (one pass, one refusal).

**Why** — Today any version tag publishes to PyPI (the public Python package index) at once, even while the 26-minute test run is still going or has failed. This has happened: v0.3.1 was published although its test run failed. A published version can never be replaced, so an untested commit must be stopped before the publish step.

**Changes**

- Work on a new branch from main, for example `h66-release-and-readme-guards`. Push nothing in this phase; the next phase continues on the branch and opens the pull request.
- Add a job `guard` to `.github/workflows/release.yml` on `ubuntu-latest`. Its only permission is `actions: read` (the right to read workflow runs). It has no checkout, no environment and one shell step. Set `GH_TOKEN: ${{ github.token }}`, `GH_REPO: ${{ github.repository }}` and `TAGGED_SHA: ${{ github.sha }}` in the step's `env`. The script reads the commit only from `TAGGED_SHA`, because GitHub does not let a workflow override its own `GITHUB_*` variables and the later trial needs a fixed commit with the same script text.
- In that step, loop over `ci.yml` and `pages.yml` and call `gh run list --workflow <file> --commit "$TAGGED_SHA" --branch main --event push --limit 1 --json headSha,status,conclusion,url` (`gh` is GitHub's command-line tool, already installed on the runner). The filters leave out pull request, manual and tag runs. `--limit 1` returns the newest matching run, so that run alone decides when there are several, and there are no result pages that could hide one. A re-run counts with its latest result.
- Pass a workflow only when the `gh` call succeeded and its result is exactly `completed` and `success`, and its `headSha` equals a non-empty `TAGGED_SHA`. This last check matters: with an empty commit value `gh` drops that filter and returns the newest green run on main, so the guard would pass wrongly. Refuse on everything else: an empty `TAGGED_SHA`, a run for another commit, no run, empty output, still running, failed, cancelled or a `gh` error. Actions runs the step with `bash -e`, which stops at the first failing command, so catch a `gh` failure inside an `if` and go on to the second workflow. Do not wait, poll or retry.
- Print one line for each workflow with what was found and the run's URL when there is one. If either is not green, exit 1 after both lines with the recovery text: nothing was published; wait for the running check, or re-run the failed or cancelled one on this commit; then re-run this release workflow; do not move the tag. Add that a manually started `pages` run does not count, and for a missing run say: 'No run found for this commit. If it was pushed to main just now, wait until ci and pages appear and are green, then re-run this release workflow. If it was never the newest commit of a push to main, no run will appear and re-running will not help.'
- Add `needs: guard` to the `pypi` job, so a refusal skips both build and publish. Leave the rest of that job as it is, including its check that the tag equals the package version. Use no `if:` condition and no `continue-on-error` in the workflow.
- Add a short comment at the top of `release.yml` for whoever releases: push to main, wait until `ci` and `pages` are green, then tag. Say what a refusal means and how to recover, and warn that re-running `pages` on an older commit puts that older site live until `pages` runs again for the newest commit.
- Create one small test file, `tests/unit/test_release_guard.py` (about 60 to 80 lines). Read the step's script from `release.yml` with `yaml.safe_load` and run it with `bash -e` and a fake `gh` placed first on `PATH`. Cover these groups: both green; each workflow not green in every way listed above, with both still reported; and the `gh` arguments. Also check the workflow's structure: `TAGGED_SHA` is set to `${{ github.sha }}`, the guard's permissions, `needs: guard`, the kept tag check, and no `if` or `continue-on-error`.
- Run the exact script text from `release.yml` for real, read-only, with `bash -e` and `GH_REPO=Basiliskin/agentic-data-ops`: `TAGGED_SHA=c532af8ea33e79bd1a8d6669eb6db4fd021cec1d` must exit 0, and a SHA of forty zeros must exit 1 and report both workflows. Keep both outputs for the pull request text. Never push a `v*` tag to try the guard.
- Run the new test file without `--cov`, because a partial run fails the 100% coverage gate, and run `uv run ruff check`.

**Files / areas**

- .github/workflows/release.yml
- tests/unit/test_release_guard.py

**How to verify**

- Only a green main run of the tagged commit lets publishing continue: `uv run pytest tests/unit/test_release_guard.py` (without `--cov`) passes, and `-v` shows a case where both workflows are green and the step exits 0.
- A refusal is immediate, reports both workflows and says how to recover: The guard step has no `sleep`, `gh run watch`, polling or retry loop; its only loop goes over the two workflow files.
- No path in release.yml reaches the publish step without the guard: `yaml.safe_load` of .github/workflows/release.yml shows `needs: guard` on the `pypi` job, and a test checks it.
- The tests run the real step text and fail when a check is removed: tests/unit/test_release_guard.py reads the script from .github/workflows/release.yml with `yaml.safe_load` and runs it with `bash -e`; it holds no second copy of the script.
- The step gives the right answer on real GitHub data, with nothing pushed: The step text taken from release.yml, run with `bash -e`, `GH_REPO=Basiliskin/agentic-data-ops` and `TAGGED_SHA=c532af8ea33e79bd1a8d6669eb6db4fd021cec1d`, exits 0 and reports both ci.yml and pages.yml as green.

**Done when** — A `.github/workflows/release.yml` whose PyPI job cannot start until its `guard` job has found both `ci` and `pages` green on the tagged commit, proven by a small offline test file and two real read-only runs of the step (one pass, one refusal). Every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards** (checks the repo already enforces)

- g1: the new test file sits in tests/unit, so the existing unit job collects it with no ci.yml change; src/adops is untouched, so the 100% coverage gate is unaffected.
- g2: the test file follows the ruff rules (line length 100, py312) and `uv run ruff check` is run in the phase.
- g6: the tag-equals-version check stays unchanged in the pypi job and a test checks that it is still there; src/adops/__init__.py is not changed.
- g12: nothing is pushed and no tag is created in this phase.

**Rollback** — Revert the change to .github/workflows/release.yml and delete tests/unit/test_release_guard.py; nothing outside the repo changes.

<details><summary>Reference: full acceptance criteria</summary>


#### Only a green main run of the tagged commit lets publishing continue (`passes-only-green-run-of-tagged-commit`, minimum 9/10)

The guard step exits 0 only when the newest push-to-main run of both ci.yml and pages.yml for exactly TAGGED_SHA is completed and successful; everything else exits 1. 10: every state below is refused by an explicit condition and has its own named test case. 9: all are refused and tested, with small gaps only in naming or clarity. Below 9: any state can pass wrongly, because a wrong pass publishes an untested version that PyPI never lets anyone replace.

Pass criteria:

- `uv run pytest tests/unit/test_release_guard.py` (without `--cov`) passes, and `-v` shows a case where both workflows are green and the step exits 0.
- For each of ci.yml and pages.yml in turn, with the other one green, a test expects exit 1 when the run is: missing (`[]`), still running (status `in_progress` with an empty conclusion), failed, cancelled, or for another `headSha`; and when `gh` prints nothing or exits non-zero.
- A test sets TAGGED_SHA to an empty string while the fake `gh` returns a completed, successful run with a real-looking `headSha`, and expects exit 1. This is the wrong pass that was reproduced with the real `gh`, which ignores an empty `--commit` value. A second case isolates the non-empty check: TAGGED_SHA is empty and the fake `gh` returns a completed, successful run whose `headSha` is also empty; it expects exit 1 and is the case that must fail when the non-empty check is removed.
- Running the step text by hand with `bash -e`, `GH_REPO=Basiliskin/agentic-data-ops` and `TAGGED_SHA=""` exits 1, and so does running it with TAGGED_SHA not set at all.
- The step calls `gh run list` with `--workflow`, `--commit "$TAGGED_SHA"`, `--branch main`, `--event push` and `--limit 1`, and a test checks these arguments for both workflows. Without the event filter, a manually started `pages` run could count.

Failure examples:

- The step trusts the `--commit` filter and only checks status and conclusion. A typo in the `env` line leaves TAGGED_SHA empty, `gh` returns the newest green run on main, and the guard passes for a commit nobody tested.
- The step compares `headSha` with TAGGED_SHA but does not check that TAGGED_SHA is non-empty, so an empty result and an empty commit value compare as equal.
- The step refuses only on `failure`, so a cancelled run passes.

#### A refusal is immediate, reports both workflows and says how to recover (`refuses-at-once-with-usable-message`, minimum 8/10)

From the user's confirmed answers: if the checks are still running when the tag arrives, refuse at once, publish nothing, and print a message that says to re-run publishing once they are green; do not wait. Both workflows are required. 10: a person who sees only the log knows which workflow is not green, why, where its run is and what to do next. 8: both are reported and the recovery text is complete, but a wording could be clearer. Below 8: one workflow can go unreported, or the step waits.

Pass criteria:

- The guard step has no `sleep`, `gh run watch`, polling or retry loop; its only loop goes over the two workflow files.
- A test makes the fake `gh` exit non-zero for ci.yml, the first workflow, while pages.yml is green. Run with `bash -e`, the output still has one line for each workflow, the ci.yml line says the query failed, and the exit code is 1.
- A test with both workflows not green finds both file names in the output. When a run exists, its line includes the run's URL.
- The refusal text says all of this: nothing was published; wait for the running check or re-run the failed or cancelled one on this commit; then re-run this release workflow; do not move the tag.
- The refusal text also says that a manually started `pages` run does not count, and for a missing run it gives both cases: a commit pushed just now (wait for green, then re-run) and a commit that was never the newest of a push to main (re-running will not help).
- The comment at the top of release.yml gives the order (push to main, wait for green `ci` and `pages`, then tag), explains a refusal, and warns that re-running `pages` on an older commit puts that older site live until `pages` runs again for the newest commit.

Failure examples:

- The step writes `run=$(gh run list ...)` outside an `if`. With `bash -e` a failed query for ci.yml ends the step at once, so pages.yml is never reported and no recovery text is printed.
- The step exits inside the loop at the first workflow that is not green. The user fixes ci, re-runs the release and only then learns that pages also failed.

#### No path in release.yml reaches the publish step without the guard (`publish-cannot-start-without-guard`, minimum 9/10)

The workflow's structure makes the guard impossible to skip, gives it only the right to read workflow runs, and keeps the existing protections. 10: each property below is held by a test that reads the parsed YAML. 9: the workflow is right in every point and at most one low-risk property is only visible by reading. Below 9: any way for build or publish to run after a refusal, or a wrong commit value.

Pass criteria:

- `yaml.safe_load` of .github/workflows/release.yml shows `needs: guard` on the `pypi` job, and a test checks it.
- No job or step in release.yml has an `if` or a `continue-on-error` key, and a test checks every job and every step, not only the guard.
- The guard step's `env` sets TAGGED_SHA to exactly `${{ github.sha }}`, GH_TOKEN to `${{ github.token }}` and GH_REPO to `${{ github.repository }}`. A test checks the exact TAGGED_SHA value.
- The guard job's permissions are exactly `actions: read`. It has no checkout, no `environment` and no `id-token` permission.
- The `pypi` job still has its `environment: pypi`, its `id-token: write` permission and the step that compares the tag with the package version, and a test checks that this comparison is still there. `git diff main -- .github/workflows/release.yml` shows no change in that job except `needs`.
- The workflow still starts only on a push of a `v*` tag.

Failure examples:

- The guard is added as a job but `needs: guard` is forgotten or put on the wrong job, so both jobs start together and the package is published while the guard is refusing.
- The test supplies TAGGED_SHA itself and never reads the value in release.yml, so a typo such as `${{ github.ref_sha }}`, which GitHub turns into an empty value, passes every test.

#### The tests run the real step text and fail when a check is removed (`guard-tests-run-the-shipped-script`, minimum 8/10)

The test file proves the script that ships in release.yml, not a copy, and notices when one of its checks is weakened. 10: every single-condition edit listed below makes a test fail with a clear name. 8: all listed edits are caught, with some repetition or unclear names. Below 8: an edit that lets an untested commit through leaves the tests green.

Pass criteria:

- tests/unit/test_release_guard.py reads the script from .github/workflows/release.yml with `yaml.safe_load` and runs it with `bash -e`; it holds no second copy of the script.
- The fake `gh` is an executable placed first on PATH and the tests make no network call: they pass with no `gh` login.
- In a scratch copy of the repo, make each of these edits to release.yml on its own: remove the non-empty TAGGED_SHA check, remove the `headSha` comparison, accept any conclusion, remove `pages.yml` from the loop, remove `--event push`, remove `needs: guard`. Each one makes at least one test in the file fail.
- If the step uses `gh`'s own `--jq` option, the fake `gh` applies the same filter or the tests check it in another way, so a wrong field name in the filter cannot stay hidden.

Failure examples:

- The fake `gh` always prints an already filtered word such as `success`. The tests are green although the real filter reads a field that does not exist.
- The empty-commit test uses a fake `gh` that returns no run, so it passes because of the missing run and would stay green if the empty check were deleted.

#### The step gives the right answer on real GitHub data, with nothing pushed (`real-read-only-runs-without-a-tag`, minimum 8/10)

The exact step text was run against the real run records and the trial had no outside effect. 10: both outputs are complete and can be repeated by anyone with a logged-in `gh`. 8: both results are right and repeatable, with small gaps in the kept output. Below 8: only the fake was used, or something was pushed.

Pass criteria:

- The step text taken from release.yml, run with `bash -e`, `GH_REPO=Basiliskin/agentic-data-ops` and `TAGGED_SHA=c532af8ea33e79bd1a8d6669eb6db4fd021cec1d`, exits 0 and reports both ci.yml and pages.yml as green.
- The same text with a TAGGED_SHA of forty zeros exits 1, reports that no run was found for both workflows and prints the recovery text.
- The raw output of both runs is kept for the pull request text.
- `git ls-remote --heads origin h66-release-and-readme-guards` (or the branch name that was used) prints nothing at the end of this phase, and `git ls-remote --tags origin` shows no tag newer than `v0.19.0`.

Failure examples:

- The developer runs an earlier draft pasted into a terminal, then edits the step in release.yml. The shipped text was never run against real data.
- The step is run in an interactive shell without `-e`, so a command that stops the step on the GitHub runner looks fine locally.

If a check fails: Most likely failure: an empty TAGGED_SHA or a failing `gh` call for ci.yml is not handled; refuse an empty value before any query, put each `gh` call inside an `if`, and add a test for each that fails when that line is removed.

</details>

### Phase 2 — Test README links and documented adops commands

Technical ID: `docs-link-and-command-tests` · Documentation tests · cross-cutting · small blast radius (how much it can affect)

**Goal** — Make the unit tests fail, naming the file and the link or command, when a link inside this repo is broken or when README.md or a playbook shows an `adops` command or option the command-line tool does not have. Then try the release guard once on GitHub and open one pull request for both phases. Result: The test file `tests/unit/test_docs_links_and_commands.py`, which passes on today's docs and fails with the file and the link or command named for every row in its two tables of deliberate mistakes, delivered in one open pull request for both phases whose text links the passed trial of the guard on GitHub and whose 8 ci job runs are green, with the temporary trial branch deleted.

**Why** — Nothing checks the README today, so a renamed heading or a mistyped command reaches users unnoticed. The website build checks only links between its own pages, not links that go to github.com. All links and commands are correct today, so the tests start green and guard against future mistakes.

**Changes**

- Create `tests/unit/test_docs_links_and_commands.py` on the same branch, about 170 lines and fully offline. Write the checks as small functions that take text and return a list of problems. Load `scripts/build_site.py` by path, as `tests/unit/test_identifier_guard.py` does for its script, and reuse its heading-to-anchor rule, link collector and repo address constants. Do not edit it and do not call its `build()`, which rewrites `_site/`.
- Check links in README.md, every `docs/playbooks/*.md` and `site/llms-summary.md` with the `markdown-it` parser, and this repo's github.com links in `site/index.html` and `site/templates/doc.html` with the existing HTML link collector. Report a missing file or folder, a missing workflow file behind an `actions/workflows/` link, and a missing heading anchor in the target Markdown file. A repo URL with only `#x` means a heading in README.md. Report a repo URL form the check does not know instead of skipping it. `site/llms-summary.md` has only a bare repo URL today, so it is covered for future links. Skip links to other sites and raw HTML inside Markdown, which these files do not use.
- Check every `adops` command in README.md and the playbooks, both in inline code and in `sh` or `bash` code blocks. Cover commands with something before them (`docker compose run --rm adops run ...`, `cd x && adops ...`), lines continued with a backslash, trailing comments and placeholders such as `<branch>`. Lines that only install adops are not commands to check, and `adops` with nothing after it is a name, not a command. A line with the word `adops` that cannot be split into words is a problem, not a skip.
- Take the valid commands and options from the real tool with `typer.main.get_command(cli.app)`, not from a hand-written list. Allow `--help` and the program's own options such as `--version`. Also allow inline code that is exactly a generated workflow's display name, such as `adops stage`, read from the `name:` lines in `src/adops/templates/github/workflows/`. Match the whole text only, so `adops prod --x` is still reported.
- Run both checks on the real files and expect no problems. Also check that links and commands were actually found, so a broken collector cannot pass silently. If a real fault has appeared in the docs since planning, fix the docs and do not loosen the check.
- Add one parametrized table of bad links and one of bad commands. Each row must produce a message that names the file and the link or command. The link table covers broken README anchors (from README, a playbook and the site), a broken playbook anchor, missing repo files and an unknown repo URL form. The command table covers unknown commands and unknown options, inline and in code blocks. Add a few valid examples that must pass.
- Run `uv run ruff check`, `uv run python scripts/identifier_guard.py` and `uv run pytest tests/unit --cov --cov-report=term-missing`. Confirm that `src/adops`, `.github/workflows/ci.yml`, `.github/workflows/pages.yml` and `scripts/build_site.py` are unchanged, then commit both phases on the branch without unrelated files such as `.DS_Store`.
- Closing step 1: ask the user once, before anything is pushed, and name both pushes: the work branch with its pull request, and a separate temporary branch for trying the guard on GitHub, which is deleted afterwards. Push only after a yes, the temporary branch first: a guard fix found by the trial then does not restart the 26-minute test run.
- Closing step 2: try the guard on GitHub. From the work branch, create a temporary branch, for example `h66-guard-trial`, whose one extra commit adds `.github/workflows/release-guard-trial.yml`, triggered only by a push to that branch. One job has the same permissions and exactly the same step text as `guard`, with `TAGGED_SHA` fixed to c532af8ea33e79bd1a8d6669eb6db4fd021cec1d, and must pass. A second job runs the same step with a SHA of forty zeros and `continue-on-error: true`, used only in this trial, and then a last step that fails unless the guard step's `outcome` was `failure`; read its log to confirm the refusal names both workflows and is not a permission error. The trial has no publish job, no environment and no `id-token` permission. If it fails, fix the guard on the work branch and repeat the trial before the pull request is opened. Put the result and the run's link in the pull request text, then delete the temporary branch. Its workflow file never enters the pull request, and no `v*` tag is pushed.
- Closing step 3: push the work branch and open the pull request. In its text, also say what the guard refuses, how to recover, and that it does not protect a tag put on an older commit without it. Wait until all 8 `ci` job runs are green, then ask the user again before any merge. Make no version bump and no tag.

**Files / areas**

- tests/unit/test_docs_links_and_commands.py
- (temporary, never merged) .github/workflows/release-guard-trial.yml on the trial branch only

**How to verify**

- Every kind of broken repo link fails a test that names the file and the link: `uv run pytest tests/unit/test_docs_links_and_commands.py` (without `--cov`) passes, and its table of bad links has a row for each of these: a broken `#anchor` inside README.md; a broken `https://github.com/Basiliskin/agentic-data-ops#...` anchor from a playbook and one from site/index.html; a broken playbook anchor linked from README.md; a missing repo file through a relative link and one through a `blob/main/` link; a missing workflow file behind an `actions/workflows/` link; and a repo URL form the check does not know.
- An adops command or option the tool does not have fails a test, and valid forms pass: The bad-command table has rows for an unknown command and for an unknown option, each both in inline code and in a `sh` or `bash` code block, and every row asserts that the message contains the file name and the command.
- The tests are green because the docs are right, not because nothing was checked: The test file asserts that links were found in both the Markdown and the HTML sources, and that adops commands were found both in inline code and in code blocks.
- The shipped guard was proven on a GitHub runner and the trial left nothing behind: The pull request text links the trial run. `gh run view <run id> --json headBranch,event,conclusion,jobs` shows the temporary branch, event `push`, conclusion `success` and two jobs that both succeeded.
- One green pull request, pushed and merged only after the user's yes, with no release: The session that carried out the phase shows one question to the user that names both pushes (the temporary trial branch, and the work branch with its pull request), answered yes before the first `git push`.

**Done when** — The test file `tests/unit/test_docs_links_and_commands.py`, which passes on today's docs and fails with the file and the link or command named for every row in its two tables of deliberate mistakes, delivered in one open pull request for both phases whose text links the passed trial of the guard on GitHub and whose 8 ci job runs are green, with the temporary trial branch deleted. Every check under *How to verify* passes its bar.

**Depends on** — Block publishing until all checks are green

**Guards** (checks the repo already enforces)

- g1: the new file sits in tests/unit and is collected by the existing unit job; src/adops is untouched, and the full unit run with coverage is run before the push.
- g2: the new test file follows the ruff rules and `uv run ruff check` is run in the phase.
- g3: no docs change is planned; if a docs fix is needed, it contains no public IP, AWS hostname or account id, and the Identifier Guard is run before the push.
- g4: the pre-commit hook stays on for every commit, including the one on the temporary branch, and is never skipped with --no-verify.
- g5: scripts/build_site.py is only imported and never edited; if a playbook or site fix is needed, `uv run python scripts/build_site.py` is run first, because a merge to main publishes the site at once. The temporary branch does not trigger pages.yml.
- g9: the pull request is not offered for merge until all 8 ci job runs are green.
- g12: the user is asked before anything is pushed and again before the merge to main; no tag is created.

**Rollback** — Before a merge: close the pull request and delete the work branch and the temporary branch. After a merge: revert the docs test file, which has no effect outside the repo.

<details><summary>Reference: full acceptance criteria</summary>


#### Every kind of broken repo link fails a test that names the file and the link (`broken-repo-links-are-reported`, minimum 8/10)

From the task: tests must catch README's own in-page anchors, links from playbooks and the site to README anchors on github.com, README links to playbook anchors, and links to repo files that do not exist. 10: every kind and every source file is covered, and an unknown repo URL form is reported. 8: all kinds are caught with clear messages, with a small gap in an unusual form the docs do not use. Below 8: one of the four kinds named in the task gets through.

Pass criteria:

- `uv run pytest tests/unit/test_docs_links_and_commands.py` (without `--cov`) passes, and its table of bad links has a row for each of these: a broken `#anchor` inside README.md; a broken `https://github.com/Basiliskin/agentic-data-ops#...` anchor from a playbook and one from site/index.html; a broken playbook anchor linked from README.md; a missing repo file through a relative link and one through a `blob/main/` link; a missing workflow file behind an `actions/workflows/` link; and a repo URL form the check does not know.
- Every row asserts that the message contains both the file name and the link.
- In a scratch copy of the repo, renaming the README heading `### Approve a Heavy Read` makes the real-files test fail and name README.md, docs/playbooks/run-production-on-one-vm.md and site/index.html.
- The real-files check covers README.md, every file matching docs/playbooks/*.md, site/llms-summary.md, site/index.html and site/templates/doc.html. The playbooks come from a folder listing, so a new playbook is checked without editing the test.
- Anchors come from the heading rule in scripts/build_site.py, loaded by path and not copied. The test never calls `build()`, which deletes and rewrites `_site/`.

Failure examples:

- Links of the form `https://github.com/Basiliskin/agentic-data-ops#x` are treated as links to another site because they start with https, so a renamed README heading breaks ten playbook links without a failure.
- For a `blob/main/<file>#<anchor>` link the check confirms that the file exists but ignores the anchor, so README's link into upgrade-a-server.md can break unnoticed.

#### An adops command or option the tool does not have fails a test, and valid forms pass (`unknown-adops-commands-are-reported`, minimum 8/10)

From the task: tests must catch an `adops` command or option in README.md or docs/playbooks that does not exist in the CLI. 10: every form the docs use is checked against the real command definition and no exception is wider than needed. 8: unknown commands and options are caught in all forms the docs use, with a small gap in a form they do not use. Below 8: a form the docs use is skipped, or a hand-written command list is used.

Pass criteria:

- The bad-command table has rows for an unknown command and for an unknown option, each both in inline code and in a `sh` or `bash` code block, and every row asserts that the message contains the file name and the command.
- The table also has bad commands in these forms: after `docker compose run --rm adops`, after `cd x && `, on a line continued with a backslash, and before a trailing `# comment`.
- A bad option on a real command (for example `adops run --no-such-option`) is reported, and so is an option that exists only on a different command.
- `adops prod --x` is reported, while the inline code `adops stage`, `adops prod` and `adops pull request` passes because it is exactly a `name:` value read from src/adops/templates/github/workflows/.
- A line with the word `adops` that cannot be split into words, such as one with an unclosed quote, is reported and not skipped.
- Valid examples pass: `adops` alone, `adops --version`, `adops run --help`, a command with a placeholder such as `<branch>`, and the install lines `uv tool install adops` and `pip install --upgrade adops`.
- The commands and options come from `typer.main.get_command` on the app in src/adops/interface/cli.py; the test file holds no list of adops commands apart from its example rows.

Failure examples:

- The check looks only at lines that begin with `adops`, so every `docker compose ... adops run ...` command in the playbooks is skipped.
- Workflow names are allowed by their first words, so any mistyped command that begins with `adops stage` or `adops prod` passes.
- All options of all commands are put in one set, so an option documented on the wrong command passes.

#### The tests are green because the docs are right, not because nothing was checked (`checks-cannot-pass-by-finding-nothing`, minimum 8/10)

The checks prove that they looked at real links and commands, stay offline, can be repeated, and change nothing they were not meant to change. 10: an empty result in any one source group or code form fails a test. 8: an empty result for links or for commands as a whole fails, and no product or workflow file changed. Below 8: a broken collector stays green, or a shared file was edited to make the tests pass.

Pass criteria:

- The test file asserts that links were found in both the Markdown and the HTML sources, and that adops commands were found both in inline code and in code blocks.
- In a scratch copy of the test file, making the link collector or the command collector return an empty list makes a test fail.
- Running the new test file twice in a row passes both times with the network off, and `git status --short --ignored` prints the same before and after, with no file under the git-ignored `_site/` created or modified.
- `git diff main...HEAD --name-only` lists no file under src/adops and not .github/workflows/ci.yml, .github/workflows/pages.yml or scripts/build_site.py. It also lists no `.DS_Store` file; tests/.DS_Store is tracked in this repo, so a careless `git add` would include it.
- If a real fault was found in the docs, the diff shows the docs corrected. No row, file or link is skipped by name to make the real-files test pass.

Failure examples:

- The test asserts only that the total number of links is above zero. A broken HTML collector then goes unnoticed because README.md alone supplies enough links.
- `git commit -a` adds the modified tests/.DS_Store to the pull request.

#### The shipped guard was proven on a GitHub runner and the trial left nothing behind (`guard-trial-passed-on-github`, minimum 9/10)

The same guard text and permissions as in release.yml were run on GitHub, once to a pass and once to a true refusal, without any way to publish. 10: anyone can repeat each comparison from the run link. 9: the trial is valid and cleaned up, with only small gaps in how it is described. Below 9: the tested text differs from the shipped text, the refusal has another cause, or the trial could publish.

Pass criteria:

- The pull request text links the trial run. `gh run view <run id> --json headBranch,event,conclusion,jobs` shows the temporary branch, event `push`, conclusion `success` and two jobs that both succeeded.
- The log of the passing job reports ci.yml and pages.yml green for c532af8ea33e79bd1a8d6669eb6db4fd021cec1d. This shows that `actions: read` is enough.
- The log of the refusing job names both ci.yml and pages.yml as having no run for the SHA of forty zeros, prints the recovery text and contains no permission or query error. Its last step checks that the guard step's `outcome` was `failure`.
- The guard step text and permissions in the trial's workflow file, read at the run's `headSha`, are the same as those in release.yml at the head of the pull request. If the guard changed after the trial, the trial was repeated.
- The trial's workflow file has no publish step, no `environment` and no `id-token` permission, and starts only on a push to the temporary branch.
- `git ls-remote --heads origin h66-guard-trial` (or the name that was used) prints nothing, and `gh pr view <number> --json files` does not list release-guard-trial.yml.

Failure examples:

- The refusing job ends as expected, but its log shows `HTTP 403`: the guard refused because it could not read any runs, and it would block every real release too.
- The trial finds a fault, the guard is corrected on the work branch, and the pull request links the earlier trial, so the shipped text was never tried.

#### One green pull request, pushed and merged only after the user's yes, with no release (`asked-before-push-and-merge-no-release`, minimum 9/10)

From the user's confirmed answers: ask before the push and again before the merge; make no version bump, tag or release. 10: both questions name exactly what will happen and the pull request tells a releaser everything about the guard. 9: both approvals were asked for and respected and nothing was released, with small gaps in the pull request text. Below 9: a push or merge without its own yes, or any `v*` tag, because a tag publishes a version that cannot be replaced.

Pass criteria:

- The session that carried out the phase shows one question to the user that names both pushes (the temporary trial branch, and the work branch with its pull request), answered yes before the first `git push`.
- The session shows a second question before any merge. `gh pr view <number> --json state` says OPEN unless the user said yes to that second question; the first yes does not count for the merge.
- `gh pr checks <number>` shows all 8 ci job runs passed on the latest commit: unit, 2 e2e, 2 connector-mysql, connector-mssql, connector-mongo and connector-community. The merge question comes after this.
- There is one pull request and it contains both .github/workflows/release.yml with its test file and tests/unit/test_docs_links_and_commands.py.
- The pull request text says what the guard refuses, how to recover, and that a tag on an older commit without the guard is not protected. It includes the two read-only outputs from the previous phase.
- `git ls-remote --tags origin` shows no tag newer than `v0.19.0`, `git diff main...HEAD -- src/adops/__init__.py` is empty, and `gh run list --workflow release.yml --limit 1` shows no run started during this work.

Failure examples:

- The question mentions only the pull request. The temporary branch is then pushed without the user knowing about it.
- The user's yes to the push is taken as a yes to the whole plan, and the pull request is merged as soon as the checks are green. That merge puts the site live at once.
- The merge question is asked while the 26-minute unit job is still running.

If a check fails: Most likely failure: a link or command form is skipped silently (a github.com repo URL with only an anchor, or `docker compose ... adops`); add that form as a bad row in the table first, then extend the collector until the row is reported.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| needs: documented adops commands are valid today | present: parsing README.md and the 7 playbooks with markdown-it found 153 `adops <something>` occurrences: 128 in inline code, 25 in sh fences. All commands and all options exist in the CLI. The only 8 non-matches are GitHub workflow names, not commands. No occurrence names an old or removed command. | README.md | No docs fix is needed for commands and the test starts green. Assert a non-zero count (README alone has 39 inline and 9 fenced) so a broken extractor cannot pass silently. |
| command checker: workflow names look like commands | promotion.md has 8 inline spans that are workflow display names: `adops stage` (4), `adops pull request` (3), `adops prod` (1), in blocks starting at lines 279, 286, 288, 290, 516 and 551. They match `name:` values in the generated workflows; a fourth name, `adops prod rollback`, also exists there. | docs/playbooks/promotion.md | Exempt exact whole-span matches only, ideally read from the `name:` of src/adops/templates/github/workflows/*.yml instead of a hand-kept list. Do not exempt by prefix, or `adops prod --x` would pass. |
| command checker: forms to handle | Seen in the docs: 7 fenced lines with a prefix (docker compose ... run/exec ... dagster_daemon adops ..., some after `sudo -u <runner-user>`; `mkdir x && cd x && adops init ... && cd shop`); inline `docker compose run --rm adops run ...`; trailing `# comment`; placeholders <branch>, <pipeline>, <env>; a literal `...`; `uv tool install adops`, `pip install --upgrade adops` and bare `adops`. No `uv run adops` exists, and no adops command itself uses a backslash continuation (one fence has continuations, for a `claude -p` command). | docs/playbooks/upgrade-a-server.md | shlex.split(line, comments=True) after joining continuations parsed every adops line without error. Match the exact token `adops`, stop at && \|\| \| ; >, and treat placeholders as ordinary words. Cover continuations and `uv run adops` with synthetic cases. |
| command checker: wrapped inline code and false tokens | Some inline commands wrap across source lines (README.md:822, promotion.md:380 and 649: `adops` ends the line and the subcommand is on the next). Many other tokens contain adops: .adops/, adops.yaml, adops-stage, adops==<version>, ADOPS_PACKAGE, adops._adops_*, `user: adops` in YAML. | README.md | Use markdown-it code_inline and fence tokens, not a line-based regex; the parser joins wrapped spans and gives block line numbers for messages. Limit fences to sh. That skips one YAML comment naming `adops validate` (fence at README line 442). Options quoted alone, such as `--changed`, have no command and cannot be checked. |
| needs: walkable CLI definition | present: `app = typer.Typer(...)` with 13 flat commands (assistant-run is hidden), no sub-apps. typer.main.get_command(cli.app).commands gives them; each param has opts and secondary_opts. Root options are --version, --install-completion and --show-completion. `--help` is NOT in params. No existing test uses get_command; they use CliRunner. | src/adops/interface/cli.py | Import adops.interface.cli in the test, read options from params and allow --help explicitly. Handle root options such as `adops --version`. No src/adops change is needed. |
| needs: repo links and anchors resolve today | present: every link to a repo file from README.md, the playbooks and the site's github.com links resolves, and so does every Markdown anchor, including README's link to upgrade-a-server.md#if-the-upgrade-is-merged-and-the-servers-version-breaks-the-new-rules. Generated in-site .html links were not checked (build_site.py does that). | README.md | The link test starts green with no docs fix. |
| link forms | README: 16 in-page anchors, 24 github.com/.../blob/main/ links (1 with an anchor), 2 relative links with anchors, 1 raw.githubusercontent.com image, 2 actions/workflows/ci.yml URLs (link and badge). Playbooks: relative .md links with and without anchors, in-page anchors, and 10 https://github.com/Basiliskin/agentic-data-ops#anchor links. site/index.html: 1 such README anchor plus 3 bare repo links. site/templates/doc.html and site/llms-summary.md: bare repo link only, no anchors. | site/index.html | Map blob/main/, raw main/ and relative paths to repo files, and repo-root#x to README.md. Handle actions/workflows/<file> explicitly or ignore it visibly. An unknown repo URL form should fail rather than be skipped. HTML needs an HTML parser; site/index.html also has {{...}} template links. |
| needs: github_slug matches GitHub | present: compared with the HTML GitHub itself renders at commit 273c131, github_slug gives the same ordered anchor list for README (32 headings) and all 7 playbooks (87 headings). No duplicate headings exist. Unusual characters are em dashes (giving `--`), apostrophes, dots and colons, and all match. | scripts/build_site.py | Reuse github_slug. Duplicate numbering (-1, -2) is in Renderer.render, not in github_slug, so reuse the ids Renderer.render emits or repeat that rule, with a synthetic duplicate case. |
| needs: build_site.py importable in the unit job | present: it has a main() guard and only defines constants, functions and classes at import; no files are written. Its one third-party import, markdown-it-py, is in the uv.lock dev group, which `uv sync --locked` installs in the unit job. Importing it worked locally. | scripts/build_site.py | Load it by path and register it in sys.modules before exec_module, as test_identifier_guard.py does (needed for @dataclass with postponed annotations). Do not call build(): it deletes and rewrites _site/. No build_site.py edit is required, which avoids Pages deploy risk. |
| reusable link helpers | LinkCollector (HTMLParser gathering ids and href/src) and the constants GITHUB_BLOB, GITHUB_RAW and ROOT are reusable. check_links works only on built HTML and skips absolute URLs. | scripts/build_site.py | Write the source-level checker as test code or a small helper that reuses these; seeded faults can then be passed as strings or tmp_path files. |
| test pattern and location | tests/unit/test_identifier_guard.py loads the script with spec_from_file_location using REPO_ROOT = parents[2], then tests its functions directly with parametrize. | tests/unit/test_identifier_guard.py | Put new files beside it in tests/unit/, for example test_release_guard.py and test_docs_links_and_commands.py. The unit job collects them with no ci.yml change, so action pins (g7) stay untouched. |
| pytest and coverage config | addopts is --strict-markers and the only marker is e2e. Coverage source is the adops package only, with fail_under 100, so scripts/ is not measured. | pyproject.toml | Use no new marker. Run new test files alone without --cov, because a partial run with --cov fails the 100% gate. Guard branches are not enforced by coverage, so list the required cases in the acceptance criteria. |
| ci duration | On c532af8 the unit job took 26m28s, of which the pytest step was 25m55s; it sets the whole ci time. The e2e jobs took about 14 and 17 minutes, connector jobs 2 to 4 minutes, and the whole pages run 33 seconds. | .github/workflows/ci.yml | A tag pushed soon after main will normally be refused because of ci, not pages. New tests are offline parsing, so they should add little. |
| needs: run data for the guard | present: REST actions/runs for c532af8ea33e79bd1a8d6669eb6db4fd021cec1d returned {name:ci, path:.github/workflows/ci.yml, event:push, head_branch:main, head_sha:<same>, status:completed, conclusion:success, run_attempt:1, id:53089649168} and the same shape for pages (.github/workflows/pages.yml, id 53089649204). It also returned the release run itself: path .github/workflows/release.yml, event push, head_branch v0.19.0. | — | Use these as the test sample. Match path, event=push, head_branch=main and head_sha; event=push alone is not enough, since tag runs are also push events. |
| running and missing run shapes | Real in-progress sample, ci on 273c1319bcbe05f643273aac7dc7d73aa228eff3: REST gives status in_progress, conclusion null; `gh run list --json` gives conclusion "" (empty string). An unknown SHA returns [] with exit 0. REST with a shortened SHA returns total_count 0. | — | Treat an empty list as a refusal and never rely on gh's exit code. Use the full GITHUB_SHA. Pass only when status is completed and conclusion is success, which handles both null and "". |
| workflow by name or file | `gh run list --workflow` gave the same run for ci, CI, ci.yml and .github/workflows/ci.yml, and likewise for pages. An unknown workflow exits 1 (REST by file name: 404). JSON names differ: gh uses headBranch, headSha, attempt, databaseId; REST uses head_branch, head_sha, run_attempt, id, path. | — | Prefer the file name, since display names can change or repeat. REST /actions/workflows/ci.yml/runs?head_sha=&event=push&branch=main works and returns path. Choose one source so fixtures use the right field names. |
| needs: permission to read runs | missing as an explicit grant: the pypi job grants only id-token: write, so its token has no actions scope. The repo is public and its default workflow token permission is read. Whether the current token could still read public runs was not tested. | .github/workflows/release.yml | Put the guard in its own job with actions: read (plus contents: read for checkout), and make pypi use `needs:` on it. This keeps id-token: write and the pypi environment away from the guard. Pass the token by env (GH_TOKEN for gh). A parsed-YAML test should check needs, permissions and that no `if: always()` or continue-on-error bypasses it. |
| script conventions | identifier_guard.py and check_live_site.py use only the standard library (check_live_site.py uses urllib.request); build_site.py adds only markdown-it-py. No script or workflow in this repo calls gh or the GitHub API; gh appears only in generated Skill texts. | scripts/check_live_site.py | A standard-library scripts/release_guard.py fits, run with plain python3 and no uv sync. Separate the decision (run records in, refusals out) from the fetch so every case is tested offline; any fetch or JSON error must refuse. |
| recovery after a refusal | v0.19.0 is a lightweight tag and its release run's head_sha equals the commit. pages.yml uses concurrency group pages with cancel-in-progress false, where a newer queued run can replace a pending one, leaving it cancelled. The last 60 pages runs were all successful push runs, attempt 1. | .github/workflows/pages.yml | The message should say: re-run the failed or cancelled ci/pages run (a re-run keeps event=push and raises run_attempt), then re-run this release workflow; never move the tag. A manual pages dispatch will not count. Re-running pages for an older commit redeploys that older site, so mention it where the recovery is documented. |
| needs: YAML parser in tests | present: PyYAML 6.0.3 is a runtime dependency. safe_load turns the key `on:` into boolean True; release.yml loads with keys name, True, permissions, jobs. test_init_command.py:913 already uses parsed[True]. | tests/unit/interface/test_init_command.py | Read release.yml with yaml.safe_load and use parsed[True] for triggers, following that precedent. No new dependency. |

## Repo guards this plan works under

| Id | Enforces | When | Defined in | Phases |
|---|---|---|---|---|
| g1 | Unit tests pass with 100% line and branch coverage of the adops package (fail_under 100 in pyproject.toml); scripts/ is not measured. | on pull request and push to main | .github/workflows/ci.yml | 1, 2 |
| g2 | Ruff passes: line length 100, rules E, F, W, I, B, UP, target py312. | on pull request and push to main | .github/workflows/ci.yml | 1, 2 |
| g3 | Fails when tracked docs or site text contain a public IP, EC2 or AWS hostname, or AWS account id. | ci.yml and pages.yml | scripts/identifier_guard.py | 2 |
| g4 | Runs the Identifier Guard on staged files and also blocks values from git-ignored .env files. | pre-commit (core.hooksPath is .githooks in this clone) | .githooks/pre-commit | 2 |
| g5 | The site deploys only if build_site.py finds no broken relative link, missing in-site anchor or unexpected page; a push to main publishes the site, playbooks, ADRs and GLOSSARY at once. | on push to main and manual run | .github/workflows/pages.yml | 2 |
| g6 | Refuses to build and publish when the tag is not v plus __version__; nothing else is checked before PyPI. | on push of a v* tag | .github/workflows/release.yml | 1 |
| g7 | Actions in the generated Project workflows use exactly the pinned SHAs and version comments found in ci.yml, so a pin change in ci.yml must be made in the templates too; release.yml and pages.yml are not covered. | unit tests | tests/unit/interface/test_init_command.py | — |
| g8 | The built wheel contains every listed Project template file. | on pull request and push to main | .github/workflows/ci.yml | — |
| g9 | The 2 Docker e2e jobs and 5 connector job runs pass; with the unit job that is 8 job runs, about 26 minutes in all. | on pull request and push to main | .github/workflows/ci.yml | 2 |
| g10 | Domain and application code may not import frameworks (known from the test names and the h1 decision; files not opened). | unit tests | tests/unit/domain/test_domain_purity.py and tests/unit/application/test_application_purity.py | — |
| g11 | __version__ equals the installed adops distribution's version. | unit tests | tests/unit/test_package.py | — |
| g12 | Ask the user before the push to main and again before the tag. GitHub enforces nothing here: main has no branch protection, there are no rulesets, and the pypi environment has no protection rules. | every release | docs/roadmaps/agentic-dataops/decisions.md (horizons 47 and 65) | 1, 2 |

## Out of Scope

- Checking other commands in the docs, such as SQL, grep, git or docker: only `adops` commands were asked for.
- Checking external URLs over the network: it would make the tests slow and flaky, and the task covers only links within this repo.
- A version bump, tag or PyPI release: this horizon ends as one pull request.
- Trying the guard with a real version tag: a version on PyPI cannot be replaced.
- Changes under src/adops: the guards are repo tooling and tests only.
- Replacing the user's yes before each push to main and each tag: that rule stays.
- The manual clean-up query and the ADR-0017 fix: both are already done.
- Release workflows generated for user Projects: the task concerns only this repo's release.yml.
- The `--env stage` example in promotion.md that reads the wrong adops.yaml inside a Server folder: its command exists, so this is a separate docs fix.
- A separate scripts/release_guard.py with its own HTTP, paging and token handling — fails the 'simplest thing that works' gate: one `gh run list` step does the same job, and the user chose the shorter version.
- Waiting for running checks before publishing — fails the 'needed now' gate: the user chose to refuse at once.
- Keeping the trial workflow in the repo — fails the 'needed now' gate: it is needed once, before the merge, to prove that the token permission works on GitHub.
- Checking links written as raw HTML inside Markdown — fails the 'needed now' gate: README, the playbooks and the site summary have none today.
- Checking quoted adops messages in the docs — fails the 'needed now' gate: the user limited the checks to links and commands.
- Checking options quoted alone, such as `--changed`, and argument values — fails the 'needed now' gate: an option on its own names no command to check it against.
- Checking links that start in docs/adr or GLOSSARY.md — fails the 'needed now' gate: the task covers links from README, the playbooks and the site, and the site build already checks links between its own pages.
- Moving the docs checks into a shared script or package — fails the 'second user' gate: only the unit tests use them.
- A separate release guide — fails the 'simplest thing that works' gate: the refusal message and the comment at the top of release.yml hold the recovery steps.
- Branch protection, tag rules or reviewers on the pypi environment — fails the 'needed now' gate: these are GitHub settings nobody asked to change.

## Success Criteria

- 1) In release.yml the Release Guard runs before build and publish. It passes only when both `ci` and `pages` have a successful run for the exact tagged SHA, from a push to main. If a run is missing, still running, failed or cancelled, or if GitHub cannot be queried, it exits non-zero at once, publishes nothing, names the workflow at fault and says to re-run publishing once both are green. Each case is proven by tests without pushing a version tag, and a test that parses release.yml proves publishing cannot happen without the guard. 2) Unit tests pass on today's docs and fail, naming the file and the link, for each of four seeded faults: a broken README in-page anchor, a broken README anchor linked from a playbook or the site, a broken playbook anchor linked from README, and a link to a missing repo file. 3) Unit tests pass on today's docs and fail, naming the file and the command, for a seeded unknown `adops` command and a seeded unknown option. 4) All ci jobs are green on one pull request, with no change under src/adops.
- Block publishing until all checks are green: A `.github/workflows/release.yml` whose PyPI job cannot start until its `guard` job has found both `ci` and `pages` green on the tagged commit, proven by a small offline test file and two real read-only runs of the step (one pass, one refusal).
- Test README links and documented adops commands: The test file `tests/unit/test_docs_links_and_commands.py`, which passes on today's docs and fails with the file and the link or command named for every row in its two tables of deliberate mistakes, delivered in one open pull request for both phases whose text links the passed trial of the guard on GitHub and whose 8 ci job runs are green, with the temporary trial branch deleted.

## Candid Review

First review: Rethink. A separate script with its own HTTP code and up to 300 lines of tests was too much for what one `gh run list` step does. The user chose the shorter version.

Second review: Go. Biggest worry: An empty TAGGED_SHA makes the guard pass wrongly: gh drops an empty --commit filter and returns the newest green main run (reproduced). A typo in the env line would do this, and no planned test or trial would notice. Fixed in the plan: the guard compares the commit of the run and refuses an empty value, and both are tested. No size check applied, because nothing accumulates.

## Alignment Preview

One redirect (the shorter guard). The second review also asked for the trial before the pull request and for the trial in the expected result of phase 2; both are in the plan. The user then accepted it.

## Quality Gate

Lite path. Blockers: 0 raised. Major: 2 raised, 2 fixed by the orchestrator with the exact proposed wording, so no healer call was needed: the empty-commit test did not isolate the check it was meant to prove, and the text for a missing run gave wrong advice for a tag pushed seconds after the commit. Minor wording points were fixed too. Accepted debt: 0. No extra verification call. Verdict: passed.

## Cost

9 helper calls: memory, analysis, discovery, steps (2), candid review (2), acceptance criteria, quality review. The budget was 7 to 9; the redirect used the extra two.

## Full analysis

Domain shape: technical — The objective is about the repo's own release workflow and documentation tests, not about a business rule or anything in the adops product.

| Term | Meaning |
|---|---|
| Release Guard | The check in release.yml that decides whether a tagged commit may be published to PyPI. |
| Tagged Commit | The exact commit SHA that a `v*` tag points to and that the required workflows must have passed on. |
| Required Workflow | One of the two workflows, `ci` and `pages`, that must be green before publishing. |
| Green | A completed, successful run of a Required Workflow for the Tagged Commit, started by a push to main. |
| Refusal | The Release Guard stopping at once with a non-zero exit, nothing published, and a message that says what is not green and to re-run publishing later. |
| README Anchor | A heading link target in README.md, used by README itself, the playbooks and the site. |
| Repo Link | A relative or github.com link that points to a file or heading in this repo and can be checked offline. |
| Documented Command | An `adops` command with its options, as written in README.md or docs/playbooks, that must exist in the CLI. |

**Assumptions**

- confirmed: If the checks are still running when the tag arrives, refuse at once, publish nothing, and print a message that says to re-run publishing once they are green. Do not wait.
- confirmed: Require both workflows, the tests (`ci`) and the website build (`pages`), not only the tests.
- confirmed: README checks cover links and adops commands. Quoted adops messages are not checked.
- Only push runs on main for the exact tagged SHA count. A pull_request run or a manual `pages` run does not.
- No run for the SHA (for example an earlier commit of a multi-commit push) is a refusal, and so is a failed GitHub query: the guard fails closed.
- If a failed run is re-run and turns green, its latest result counts.
- Re-running the refused release workflow for the same tag is the recovery path, so the tag never moves.
- The guard needs an explicit `actions: read` permission, because the job-level permissions in release.yml currently grant only `id-token: write`.
- The existing check that the tag equals v plus __version__ stays.
- The link and command tests run in the unit test job of ci.yml, so they also run on pull requests. They check repo files offline and make no network calls.
- Anchors are computed with the github_slug rule in scripts/build_site.py, and commands are checked against the real CLI definition, not a hand-kept list.
- The brief found that the README in-page anchors and the playbook and site links to README anchors resolve today. The README link to an upgrade-a-server.md anchor, the repo file links and the adops commands are not yet verified; any real fault found is fixed in the docs in this horizon.
- The horizon ends as one tested pull request, merged only after asking the user.
- confirmed: The guard is one shell step inside release.yml that uses GitHub's `gh` tool, not a separate script.
- confirmed: Only runs started by a push to main count, the newest one decides, and a failed GitHub query refuses.
- confirmed: After a refusal, fix or wait and re-run the release workflow; the tag stays.
- confirmed: The guard is tried once on GitHub from a temporary branch that cannot publish and is deleted afterwards.
- confirmed: The user is asked before anything is pushed and again before the merge; no change under src/adops and no version bump.

**Risks**

- The guard could accept the wrong run, such as a pull_request run, another SHA or a manual run, and let an untested commit reach PyPI, where a version cannot be replaced.
- The guard could be too strict or lack permission to read runs, and block every real release. Its first real use is the next release, because it must not be tried with a real version tag.
- A tag runs the release.yml stored in the tagged commit, so a tag on a commit older than the guard is still unprotected.
- A `pages` run can be missing or cancelled for a good commit, for example after a second push. The refusal message must make the recovery clear.
- The command check could give false failures on placeholders, shell syntax, line continuations or global options, or could silently skip commands it cannot parse. It needs seeded faults and proof that it found a non-zero number of commands.
- Upgrade notes may name an old or removed command on purpose. Such a case needs a narrow, visible exception rather than a looser check.
- The github_slug rule may differ from GitHub for unusual or duplicate headings, so a link could pass the test and still be broken.
- A change to scripts/build_site.py affects the live site deploy, and now also whether a release may publish.
- Merging to main publishes the site at once, so any playbook or site fix goes live on merge.
