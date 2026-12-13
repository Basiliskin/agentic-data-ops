# Horizon 47 — Ship adops 0.11.0

## 🎯 What are we trying to achieve?

Publish adops **0.11.0** to PyPI. It brings three behaviours that are already merged: an unapproved or outdated read of a very big table is refused outside stage and prod, the stage or prod Server sends an alert before such a read, and `adops accept-schema` refuses before it deletes anything. One gap is closed first: an approval that still holds the sample reason adops prints no longer counts.

Done means 0.11.0 installs from PyPI, refuses a sample reason, and comes from a commit on which every CI job and the site build passed.

## 🧠 Why does this change need to happen?

PyPI still serves 0.10.0, so nobody can install this work. When adops refuses a big read, it prints the approval line to add, with sample text where the reason belongs. Today that line works when pasted unedited, so the refusal can be cleared without anybody saying why the read is fine. Also, the two Docker test jobs took almost 17 of their 20 allowed minutes, so a slow machine could fail the release by time alone.

## At a glance

- **Phases:** 3
- **Complexity:** Low — one small rule, one version line, wording, one CI number, then a tag after green CI
- **Main risk:** one leftover sample reason stops every Pipeline on an upgraded Server from loading. The README and the upgrade playbook give the safe order and the way out
- **Target:** all 7 ci.yml jobs and pages.yml green on the tagged commit; a clean Python 3.13 install of 0.11.0 refuses both sample reasons
- **Testing focus:** refusal in dev, stage and prod before any read; wording that claims no more than the code does; the tag only on the commit CI proved
- **You are asked twice in phase 3:** before the push to main (the public site then says 0.11.0) and before the tag (a PyPI release cannot be undone)

## Order of work

```
Phase 1 — Add refusal of placeholder Heavy Approval reasons
        ↓  (the wording describes the new rule and its message)
Phase 2 — Change version and public wording to 0.11.0
        ↓  (the published package must hold the right version and wording)
Phase 3 — Test and publish adops 0.11.0 to PyPI
```

```mermaid
graph TD
  P0["Add refusal of placeholder Heavy Approval reasons (refuse-placeholder-heavy-approval-reason)"]
  P1["Change version and public wording to 0.11.0 (bump-version-and-0-11-wording)"]
  P2["Test and publish adops 0.11.0 to PyPI (publish-adops-0-11-0)"]
  P0 --> P1
  P1 --> P2
```

### Phase 1 — Add refusal of placeholder Heavy Approval reasons

Technical ID: `refuse-placeholder-heavy-approval-reason` · Heavy Reads (the Heavy Approval rule) · domain · small

**Goal** — A table's `heavy:` line (the Heavy Approval, which says why a big table may be read whole) is invalid when its reason is still the sample text adops prints: exactly `<why it may be read whole>` or `...`, ignoring surrounding whitespace. `adops validate` and every run then fail with a clear message before any Source is read, in every Environment including stage and prod, until a person writes a real reason.

**Why** — When adops refuses a big read it prints the approval line to add, with sample text where the reason belongs. Today that line works when pasted unedited, so a person or the Assistant can clear the refusal without saying why the read is acceptable. This must be fixed before 0.11.0 makes the refusal public.

**Changes**

- In src/adops/domain/heavy_read.py define the two sample reasons once (`<why it may be read whole>` and `...`) and a fixed problem text next to REASON_REQUIRED, for example 'still the sample text adops shows: write the real reason this table may be read whole'.
- In HeavyApproval._parse (heavy_read.py:126-128) add a branch after the blank-reason check: when reason.strip() equals one of the two sample reasons, add a problem at ('reason',) with the new text. Keep collecting all problems. Do not judge reason quality and do not reject the typographic `…`, which adops never prints.
- Build the printed lines in heavy_policy.py (_approval_line, :115) and heavy_read.py (_outcome_note, :362) from the shared constants, so the shown and the refused text cannot drift apart. The printed text stays byte-for-byte the same, so leave the text-only tests alone, including tests/connectors/test_heavy_reads.py.
- In tests/unit/domain/test_heavy_read.py test that both sample reasons are refused, also with surrounding whitespace; that a real reason which only contains `...` is accepted; and that the fully unedited note (`reason: ..., approved_at_size: ...`) reports two problems.
- Change and rename test_the_shown_heavy_line_can_be_pasted_and_approves_the_same_read (tests/unit/domain/test_heavy_policy.py:159-169, 5 parameter sets): the unedited line is refused at heavy.reason, and the same line with only its reason replaced approves the same read.
- In tests/unit/interface/test_validate_command.py test that each sample reason exits 1 offline with 'pipelines/p.yaml: steps[0].tables[0].heavy.reason: <text>'. In tests/unit/interface/test_run_command.py test that `adops run` refuses the file before any Source read in dev, stage and prod (no 'pipelines/...' prefix is expected there).
- Correct the sentences the rule makes false or incomplete: docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md lines 9, 93 and 114 (keep 'adops does not judge whether a reason is good' as deferred) and the Heavy Approval entry at GLOSSARY.md:365. Say the rule starts in 0.11.0.
- Run `uv run ruff check`, the unit gate with ADOPS_TEST_POSTGRES_DSN set, and `uv run python scripts/identifier_guard.py`. Make one local commit on main with explicit paths, without docs/roadmaps/.tmp. Do not push.

**Files / areas**

- `src/adops/domain/heavy_read.py`
- `src/adops/domain/heavy_policy.py`
- `tests/unit/domain/test_heavy_read.py`
- `tests/unit/domain/test_heavy_policy.py`
- `tests/unit/interface/test_validate_command.py`
- `tests/unit/interface/test_run_command.py`
- `docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md`
- `GLOSSARY.md`

**How to verify**

- **The two sample reasons are refused, and nothing else new is** — tests/unit/domain/test_heavy_read.py asserts that each sample reason, plain and with surrounding spaces or a newline, gives exactly one problem at ('reason',) with the new text when the size is valid.
- **The text shown and the text refused come from one place** — `grep -rn 'why it may be read whole' src/adops` shows exactly one line, in src/adops/domain/heavy_read.py.
- **The printed line fails as pasted and works once its reason is written** — test_the_shown_heavy_line_can_be_pasted_and_approves_the_same_read no longer exists under that name in tests/unit/domain/test_heavy_policy.py.
- **`adops validate` and runs in dev, stage and prod refuse the file before reading** — tests/unit/interface/test_validate_command.py asserts exit code 1 and the line `pipelines/p.yaml: steps[0].tables[0].heavy.reason: <new text>` for each sample reason, with the test's no-network fixture active.
- **ADR-0018 and the Glossary describe the new rule** — `grep -n 'adops would accept as it stands' docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md` returns nothing. The paragraph on the Heavy Read Stop says the sample reason is refused until a real one is written.

**Done when** — One local commit on main in which HeavyApproval refuses both sample reasons and accepts the same line with a real reason, proven by domain, validate and run tests, with the unit gate green at 100% line and branch coverage. Every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g1: both outcomes of the new branch are tested; the full unit gate runs with ADOPS_TEST_POSTGRES_DSN set and stays at 100% line and branch coverage.
- g2: the rule uses only strings inside heavy_read.py; heavy_policy.py imports only from adops.domain, as it does today.
- g4: the pre-commit Identifier Guard scans the ADR and GLOSSARY edits; no --no-verify.
- g5: `uv run python scripts/identifier_guard.py` runs over all tracked files before the commit.
- g7: no e2e case or select changes; both e2e jobs run on the release commit in the last phase.
- g8: printed texts stay the same, so the connector tests need no edit; all four connector jobs run on the release commit in the last phase.
- g9: the ADR and GLOSSARY edits stay local until the release phase pushes them; `uv run python scripts/build_site.py` passes in the next phase before that.
- g11: `uv run ruff check` passes before the commit.
- g14: wording uses the GLOSSARY terms Heavy Approval, Heavy Read and Pipeline, and none of their _Avoid_ words.

<details><summary>Reference: full rubric</summary>

**`exactly-the-two-samples-refused`** (minimum 9) — HeavyApproval refuses a reason that, after trimming whitespace, is exactly `<why it may be read whole>` or `...`, and still accepts every other non-blank text. 10 = both samples, trimming, near-misses and combined problems are each asserted by a unit test. 8 = both samples and trimming are tested, with one near-miss untested. minScore 9.

Pass:

- tests/unit/domain/test_heavy_read.py asserts that each sample reason, plain and with surrounding spaces or a newline, gives exactly one problem at ('reason',) with the new text when the size is valid.
- A test accepts a real reason that only contains a sample, such as `finance copy ... see ticket 12`. The single character `…` is not refused by the code.
- A blank or non-text reason still gives only the existing REASON_REQUIRED problem, never two reason problems and never a crash on a number or null.
- The unedited 0.10.0 line `{reason: ..., approved_at_size: ...}` reports two problems at once, one for the reason and one for the size.
- The new problem text says the reason is still sample text and tells the reader to write the real one. It is not the same text as REASON_REQUIRED.

Failure examples:

- The code compares `reason in SAMPLES` without strip(), so a quoted `' ... '` still counts as an approval.
- The rule uses a substring or a `<...>` pattern, so a genuine reason that contains `...` or angle brackets becomes invalid and stops a Server.
- The new branch raises at once instead of adding to the problem list, so a person who pastes the whole unedited line learns about the bad size only on the second try.

**`one-definition-for-shown-and-refused`** (minimum 8) — The two sample texts are each written once in src/adops/domain/heavy_read.py, and both the refusal rule and the printed lines use them, so they cannot drift apart. The rule stays in the domain layer, and the printed output does not change. 10 = one definition each, no reverse import, and no text-only test edited. 8 = the same, with a name or placement a reviewer would change. minScore 8.

Pass:

- `grep -rn 'why it may be read whole' src/adops` shows exactly one line, in src/adops/domain/heavy_read.py.
- The unapproved Step note in heavy_read.py and the approval line in heavy_policy.py are built from those constants. heavy_read.py does not import heavy_policy.py.
- The check is in HeavyApproval in src/adops/domain/heavy_read.py. `git show --stat --format= HEAD` lists no file under src/adops/interface, src/adops/application or src/adops/infrastructure.
- The expected printed texts in tests/connectors/test_heavy_reads.py, tests/unit/application/ and tests/unit/interface/test_accept_schema_command.py have no diff in this commit and still pass.

Failure examples:

- The constants are added for the rule, but heavy_policy.py keeps its own literal. A later rewording of the refusal would then let its unedited line through again.
- Turning the note into an f-string changes the braces, so it prints `{{reason: ...` or loses a space, and the expected strings in the tests are edited to match.

**`shown-line-needs-only-a-real-reason`** (minimum 8) — The old test promised that the printed line can be pasted unedited. Its replacement proves both halves from the real refusal text: refused as printed, and approving the same read when only the reason changes. 10 = both halves run over all five size cases, for a missing and for a stale approval. 8 = both halves are proven, but one of the two approval states is dropped. minScore 8.

Pass:

- test_the_shown_heavy_line_can_be_pasted_and_approves_the_same_read no longer exists under that name in tests/unit/domain/test_heavy_policy.py.
- Its replacement takes the line out of refusal_text(...) and asserts a validation problem at heavy.reason for the unedited line.
- It then replaces only the reason in that same printed line and asserts HeavyOutcome.APPROVED for the same measured size.
- All 5 size parameter sets are kept, and each runs for an unapproved read and for a stale one.

Failure examples:

- The acceptance half builds a new approval by hand instead of editing the printed line, so nothing proves that the printed size can still be pasted.
- The refusal half uses `pytest.raises(ValidationError)` with no check of the location, so it would also pass if the printed size were what failed.

**`refused-by-validate-and-every-run`** (minimum 9) — A user meets the rule at the command line: validate names the file and the field, and a run fails before it touches a Source, in stage and prod as in dev. 10 = both commands tested with exact text, and the run proven read-free in all three Environments. 8 = the same with one sample reason used for the run tests. minScore 9.

Pass:

- tests/unit/interface/test_validate_command.py asserts exit code 1 and the line `pipelines/p.yaml: steps[0].tables[0].heavy.reason: <new text>` for each sample reason, with the test's no-network fixture active.
- tests/unit/interface/test_run_command.py runs `adops run` with dev, stage and prod and asserts in each case a non-zero exit, the `steps[0].tables[0].heavy.reason: ` text and no traceback.
- The same run test asserts that the fake Sync was never called, so no Source read started.
- The settings used for the stage and prod cases define those Environments, so a missing Environment cannot be the cause of the failure.

Failure examples:

- The run test covers only dev, on the belief that stage and prod share the path. Those two are where an unapproved read is allowed to go on, so they are the cases that need proof.
- The test asserts only `exit_code == 1`. It would also pass on an unknown Environment or a missing secret.

**`rule-docs-no-longer-contradict`** (minimum 8) — A reader of ADR-0018 or GLOSSARY.md learns that the sample text is refused from 0.11.0, and finds no sentence that says otherwise. 10 = every affected sentence is right and the limits of the rule are stated. 8 = right, with one place terser than it should be. minScore 8.

Pass:

- `grep -n 'adops would accept as it stands' docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md` returns nothing. The paragraph on the Heavy Read Stop says the sample reason is refused until a real one is written.
- ADR-0018 still says that adops does not judge whether a reason is good; only the two sample texts adops has shown are refused.
- The Heavy Approval entry in GLOSSARY.md says that the sample text makes the Pipeline invalid from 0.11.0, in every Environment.
- The edited sentences do not say that 0.10.0 refused the sample text.

Failure examples:

- Only the list entry 'Checking the reason' is edited, and the sentence that says adops would accept the placeholder stays 20 lines above it.
- The Glossary says 'adops checks the reason', which promises a judgement of quality that the code does not make.

Healer hint: Most likely miss: the sample text is still a second literal in heavy_policy.py, or the run tests cover only dev; import the constants from heavy_read.py and run the test over dev, stage and prod with the Sync fake asserted unused.

</details>

### Phase 2 — Change version and public wording to 0.11.0

Technical ID: `bump-version-and-0-11-wording` · Release packaging and public wording · cross-cutting · small

**Goal** — src/adops/__init__.py says 0.11.0 and every public text says the Heavy Read Stop (a big unapproved read is refused outside stage and prod), the Heavy Read Alert (the stage or prod Server warns before such a read) and the `accept-schema` refusal start in 0.11.0. The upgrade instructions tell users to replace placeholder reasons and deploy that while still on 0.10.0.

**Why** — A version on PyPI (the public Python package index) can never be replaced, so the version and wording must be right before publishing. The docs still say 'the next release after 0.10.0'. They also do not warn that one leftover placeholder reason stops the whole Server from loading after the upgrade. This is one small slice across the version line and eight wording files.

**Changes**

- Set `__version__ = "0.11.0"` in src/adops/__init__.py, then run `uv sync --reinstall-package adops` so the installed metadata agrees. Edit no version tests; they read __version__.
- Change every 'next release after 0.10.0' to 0.11.0: README.md:57-58, 397, 433, 479; site/index.html:59-60; site/llms-summary.md:21-22; ADR-0015:17; ADR-0018:5 and :91; GLOSSARY.md:98, 377 and 381; run-production-on-one-vm.md:100. Check with a search that ignores line breaks, because several are split over two lines.
- Set README.md:21 to 'Status: 0.11.x'. Reword or drop present-tense text about 0.10.0 (README.md:60 and 481, site/index.html:61, site/llms-summary.md:25-26, ADR-0018:5, run-production-on-one-vm.md:102). Keep true history: README.md:399, ADR-0018:17 and :91 'passed on 0.10.0 with a warning', GLOSSARY.md:373.
- After README.md:407 say that the unedited sample text is refused by `adops validate` and every run, stage and prod included. Leave the copied refusal text at README.md:403 as it is. In the Heavy Read Alert section of run-production-on-one-vm.md say the added line needs a real reason.
- In README 'Upgrade a Project', which people read before they merge the upgrade, add the upgrade order: search the Pipeline files for `reason: ...` in `heavy:` lines, write a real reason, deploy that to stage and prod while still on 0.10.0, and only then upgrade. Give the reason: a rebuilt Server first loads the old release folder, and one such line stops every Pipeline on that Server from loading. Say that only approvals whose size was filled in and whose reason was left as `...` are affected.
- docs/playbooks/upgrade-a-server.md is opened after the upgrade is merged, when a deploy from main is already refused, so fix-first comes too late there. In it, add a check before the rebuild that points to the README order, and the way out for someone already past it: put real reasons on main, rebuild the Server, then deploy that commit at once; nothing is scheduled on that Server until the deploy finishes. Check each step against src/adops/interface/release_command.py:84-89 and src/adops/templates/github/workflows/adops-stage.yml before writing it. The way out uses the commit that holds the real reasons, not the first stopped deploy, both for the rebuild and for the deploy, and it covers prod, where a deploy starts from a published GitHub release.
- Re-date the scorecard note for 0.11 in site/index.html:117-118 and site/llms-summary.md:32-35 together, with a one-line reason per re-checked row (Reliability: Heavy Read Stop and Alert, still one VM and no failover). Keep star counts equal in both files; do not move price dates or the Personal data row date.
- Claim no more than what ships: unapproved reads still go on in stage and prod, only Server runs send the alert, and unknown size, an unplanned big Incremental run and a missing cursor index stay notes.
- Run `uv run ruff check`, the unit gate with ADOPS_TEST_POSTGRES_DSN set, `uv run python scripts/identifier_guard.py` and `uv run python scripts/build_site.py` (no broken links, softwareVersion 0.11.0). Make one local commit on main with explicit paths. Do not push.

**Files / areas**

- `src/adops/__init__.py`
- `README.md`
- `site/index.html`
- `site/llms-summary.md`
- `docs/adr/0015-breaking-changes-accepted-through-git.md`
- `docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md`
- `GLOSSARY.md`
- `docs/playbooks/run-production-on-one-vm.md`
- `docs/playbooks/upgrade-a-server.md`

**How to verify**

- **Everything says 0.11.0, and true history stays** — `sed -n 's/^__version__ = "\(.*\)"/\1/p' src/adops/__init__.py` prints 0.11.0, and after `uv sync --reinstall-package adops`, `uv run adops --version` prints 0.11.0.
- **The README tells people to fix reasons before they upgrade** — The README section 'Upgrade a Project to a new adops release' gives this order before its `pip install --upgrade adops` text: find `reason: ...` in `heavy:` lines, write a real reason, deploy that to stage and prod while still on 0.10.0, then upgrade.
- **The Server playbook's steps match what a deploy really does** — Before the rebuild command, the playbook tells the reader to look for sample reasons in the Pipelines the Server has now, and points to the README order.
- **The public wording claims no more than 0.11.0 does** — README.md, site/index.html and site/llms-summary.md each say that an unapproved or stale Heavy Read still goes on in stage and prod.
- **The scorecard is re-dated for 0.11 in both files, with no score moved** — Both files have a re-check note that names 0.11 and gives the same date and the same row, with the reason: Heavy Read Stop and Alert, still one VM and no failover.

**Done when** — One local commit on main that reads 0.11.0 in the version line and in all public wording, with no 'next release after 0.10.0' left in README.md, site/, docs/adr, docs/playbooks or GLOSSARY.md, and with the site build and unit gate green. Every check under *How to verify* passes its bar.

**Depends on** — Add refusal of placeholder Heavy Approval reasons

**Guards**

- g1: only the version line changes in src; the full unit gate runs with ADOPS_TEST_POSTGRES_DSN set and stays at 100%.
- g4: the pre-commit Identifier Guard scans the edited docs and site files; no --no-verify.
- g5: `uv run python scripts/identifier_guard.py` runs over all tracked files before the commit.
- g6: __version__ is set to 0.11.0, the value tag v0.11.0 must equal in the last phase.
- g7: no e2e case changes; both e2e jobs run on the release commit in the last phase.
- g8: no connector code or test changes; all four connector jobs run on the release commit in the last phase.
- g9: `uv run python scripts/build_site.py` passes locally with its link check; nothing is pushed here, so no public page names 0.11.0 early.
- g10: `uv sync --reinstall-package adops` runs after the bump, so tests/unit/test_package.py sees 0.11.0.
- g11: `uv run ruff check` passes before the commit.
- g14: only GLOSSARY terms are used (Heavy Read Stop, Heavy Read Alert, Heavy Approval, Stale Approval, Pin), and no _Avoid_ word is added.

<details><summary>Reference: full rubric</summary>

**`version-and-start-release-agree`** (minimum 9) — The version line, the built site and every public text agree that the Heavy Read Stop, the Heavy Read Alert and the `accept-schema` refusal start in 0.11.0, while statements about what 0.10.0 did stay true. 10 = the search below is empty and every remaining 0.10 mention was read and is history. 8 = the same, with one clumsy sentence left over from the rewrite. minScore 9.

Pass:

- `sed -n 's/^__version__ = "\(.*\)"/\1/p' src/adops/__init__.py` prints 0.11.0, and after `uv sync --reinstall-package adops`, `uv run adops --version` prints 0.11.0.
- `cat README.md GLOSSARY.md site/index.html site/llms-summary.md docs/adr/*.md docs/playbooks/*.md | tr -s '[:space:]' ' ' | grep -c 'next release after 0.10.0'` prints 0. The `tr` part matters, because several of these phrases are split over two lines.
- README.md says `Status: 0.11.x`, and `grep -rn 'In 0.10.0\|0.10.0 only\|0.10.0 itself' README.md site docs/playbooks docs/adr` shows no sentence that presents 0.10.0 as the current release.
- The history stays: `grep -n 'Up to 0.10.0' GLOSSARY.md` and `grep -n 'up to 0.10.0' docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md` still match.
- After `uv run python scripts/build_site.py`, `grep -c '"softwareVersion": "0.11.0"' _site/index.html` prints 1.

Failure examples:

- A line-by-line grep finds nothing, but README.md still says 'From the' / 'next release after 0.10.0' over two lines.
- A global replace of 0.10.0 by 0.11.0 turns 'Up to 0.10.0 every outcome was a note only' into a false statement about 0.11.0.

**`readme-upgrade-order-comes-first`** (minimum 9) — Somebody upgrading from 0.10.0 reads the safe order before merging the upgrade, learns who is affected, and understands why the order matters. 10 = they could follow it with no other page open. 8 = order and reason are right, with the way to search left a little vague. minScore 9.

Pass:

- The README section 'Upgrade a Project to a new adops release' gives this order before its `pip install --upgrade adops` text: find `reason: ...` in `heavy:` lines, write a real reason, deploy that to stage and prod while still on 0.10.0, then upgrade.
- It gives the reason: the rebuilt Server first loads the release folder it already has, and one such line stops every Pipeline on that Server from loading.
- It says who is affected: only approvals where the size was filled in and the reason was left as `...`. It does not say that 0.10.0 printed `<why it may be read whole>`.
- The section 'Approve a Heavy Read' says that the unedited sample text is refused by `adops validate` and by every run, including stage and prod. The copied refusal text above it is unchanged.

Failure examples:

- The README says 'run `adops validate` after upgrading'. That finds the problem, but the fix can then no longer be deployed before the Server is rebuilt.
- The note says only that 'the Pipeline' fails. The reader does not expect all other Pipelines on that Server to stop as well.
- The text relies on the upgrade pull request's check. In the same repository that check runs the stage Server's current image, so 0.10.0 passes the file.

**`playbook-way-out-works-on-a-real-server`** (minimum 8) — docs/playbooks/upgrade-a-server.md adds a check before the rebuild and a way out for someone who has already merged the upgrade. Every step must work against the real deploy code, for stage and for prod. 10 = a person could follow it at night for either Server without guessing which commit to use. 8 = stage is fully right and prod is covered in one correct sentence. minScore 8.

Pass:

- Before the rebuild command, the playbook tells the reader to look for sample reasons in the Pipelines the Server has now, and points to the README order.
- The way out says to put the real reasons on main first, and to use that newer commit, not the original upgrade commit, as `<commit>` in the rebuild.
- It says that the deploy of the fix commit is the one to run or re-run after the rebuild. Re-running the first stopped deploy would check out the old commit, and the new adops would refuse it at the validate step.
- It does not tell the reader to deploy the fix before the rebuild once the upgrade is merged, because `adops server-release` refuses a commit whose `Dockerfile` differs from the Server's.
- It covers prod, where a deploy starts from a published GitHub release and not from a merge to main.
- It warns that nothing is scheduled on that Server from the rebuild until the deploy finishes, and that running containers and the right `adops --version` do not prove that the Pipelines loaded.

Failure examples:

- The way out ends with the playbook's existing 'Re-run jobs' on the deploy that first stopped. That run still has the sample reason and fails at validate.
- It says 'push the fix and let the deploy run, then rebuild', but the deploy stops with 'This commit changes the Server config'.
- It is written only for merges to main, so a prod operator waits for a deploy that never starts.

**`claims-match-what-ships`** (minimum 8) — Each changed sentence about the Heavy Read Stop, the Heavy Read Alert or sample reasons is true of the code and uses the Glossary's terms. 10 = no reviewer finds a sentence stronger than the code. 8 = all true, with one condition left out of the shortest site text. minScore 8.

Pass:

- README.md, site/index.html and site/llms-summary.md each say that an unapproved or stale Heavy Read still goes on in stage and prod.
- No text says that a CLI run, a deploy or an Assistant run sends the Heavy Read Alert; only Server runs do.
- No text says that an unknown size, an Unplanned Big Incremental Run or a cursor without an index is stopped or alerted on; they stay Step notes.
- The sample-reason rule and the Heavy Read Stop are kept apart: a sample reason makes the file invalid in every Environment, while a missing or stale approval stops a read only outside stage and prod.
- The 'When a Heavy Read Alert comes' section of docs/playbooks/run-production-on-one-vm.md says that the added `heavy:` line needs a real reason.

Failure examples:

- A shortened site sentence says 'unapproved reads are refused from 0.11.0' and drops 'except stage and prod'.
- The production playbook says a sample reason 'sends an alert'. In fact the Server cannot load the file, so no run starts and no Heavy Read Alert is sent.

**`scorecard-redated-same-stars`** (minimum 8) — site/index.html and site/llms-summary.md carry the same 0.11 re-check note with a reason, and nothing that was not re-checked looks as if it was. 10 = the dates, rows and reasons match in both files and all other dates are untouched. 8 = they match, with the reason shorter in one file. minScore 8.

Pass:

- Both files have a re-check note that names 0.11 and gives the same date and the same row, with the reason: Heavy Read Stop and Alert, still one VM and no failover.
- Reliability is still 3 out of 5 for adops in both files. `git diff HEAD~1 -- site/index.html | grep '^[-+].*aria-label="[0-9] out of 5"'` prints nothing.
- The original 'as of 2026-12-04' scoring date, the price dates and the 2026-12-11 date of the Data privacy row stay as they were.

Failure examples:

- The 2026-12-11 note is overwritten with the new date, so Data privacy now looks re-checked for 0.11.
- The HTML caption is updated and llms-summary.md is not, so llms.txt still ends at 0.10.

Healer hint: Most likely miss: the playbook's way out re-runs the first stopped deploy or forgets prod; rewrite it around the commit that holds the real reasons (rebuild at it, then deploy it), and rerun the whitespace-squeezed search for 'next release after 0.10.0'.

</details>

### Phase 3 — Test and publish adops 0.11.0 to PyPI

Technical ID: `publish-adops-0-11-0` · Release pipeline (CI, tag, PyPI, GitHub Pages) · cross-cutting · medium

**Goal** — The two Docker end-to-end (e2e) CI jobs get 30 minutes instead of 20, the local commits are pushed to main, every ci.yml job and pages.yml pass on that exact commit, and, after the user says yes, tag v0.11.0 on it publishes adops 0.11.0. A clean Python 3.13 install then works and refuses a placeholder reason.

**Why** — The publishing workflow runs no tests, so green CI on the tagged commit is the only proof before an upload that can never be replaced. The two e2e jobs took almost 17 of their 20 minutes on the last pull request, so a slow machine could fail the release by time alone. The one-line limit change sits here because this release run is the first to rely on it; it is one small slice of the release pipeline.

**Changes**

- Start from a green base: all 7 ci.yml jobs passed on main at 8b379f2 (run 48998059316, read at planning time). If main has moved since, read its latest run first and fix a red job before pushing.
- In .github/workflows/ci.yml:82 change the e2e `timeout-minutes` from 20 to 30. Keep the two matrix jobs and their selects, and leave the connector jobs at 15. Update the 'up to 20 minutes' sentence at docs/playbooks/promotion.md:653 to match.
- In the same commit, record in decisions.md that the 30-minute limit supersedes the horizon 4 and 21 decisions to keep 20, correct the horizon 46 line at state.md:98 (merged to main as 8b379f2, PR #10), and include the pending discoveries.md edits and the horizon 47 roadmap files. Stage explicit paths only, never docs/roadmaps/.tmp.
- Run the local gates again on this commit, then ask the user for the release go-ahead, because the push makes the public site and docs say 0.11.0. After a yes, `git push origin main`. Wait until all 7 ci.yml jobs (unit, 2 e2e, MySQL, MariaDB, SQL Server, MongoDB) and pages.yml are green on that exact commit, and record the run ids and e2e durations. Fix a red job and run CI again; never skip it, and never tag an older commit.
- Ask the user once more, briefly, before pushing the tag, because release.yml has no approval step and a PyPI release cannot be undone. After a yes, run `git tag v0.11.0 <sha>` and `git push origin v0.11.0`, then watch release.yml until it publishes. On an upload outage, rerun only the failed job.
- In the scratchpad, outside the repo, make a Python 3.13 venv and run `uv pip install --no-cache adops==0.11.0`. Check that `adops --version` prints 0.11.0, and that `adops validate` on a small Project refuses each of the two sample reasons and accepts a real one.
- Check with curl that the live home page shows softwareVersion 0.11.0 and that the home page and llms.txt have the 0.11.0 wording. Then record the tag commit and run ids in state.md and push that record.

**Files / areas**

- `.github/workflows/ci.yml`
- `docs/playbooks/promotion.md`
- `docs/roadmaps/agentic-dataops/decisions.md`
- `docs/roadmaps/agentic-dataops/state.md`
- `docs/roadmaps/agentic-dataops/discoveries.md`
- `docs/roadmaps/agentic-dataops/horizons/ (horizon 47 roadmap files)`
- `git tag v0.11.0`

**How to verify**

- **The tagged ci.yml gives e2e 30 minutes and proves no less than before** — `git diff v0.10.0 v0.11.0 -- .github/workflows/ci.yml` shows one changed line: the e2e job's `timeout-minutes: 20` became `timeout-minutes: 30`.
- **v0.11.0 points at the commit that passed all 7 CI jobs and pages.yml** — `gh run list --workflow ci.yml --commit $(git rev-list -n 1 v0.11.0)` lists a successful push run, and `gh run view <id> --json headSha,jobs` shows the same commit and 7 jobs, all with conclusion success.
- **release.yml published a wheel and an sdist of 0.11.0** — `gh run list --workflow release.yml --branch v0.11.0` shows a run with conclusion success, and `gh run view <id> --json jobs` shows the steps 'Tag matches package version' and 'Publish' as success.
- **The package from PyPI refuses sample reasons and accepts a real one** — In a new Python 3.13 venv outside the repo, `uv pip install --no-cache adops==0.11.0` succeeds and that venv's `adops --version` prints 0.11.0.
- **The public site, llms.txt and upgrade playbook show the 0.11.0 text** — `curl -s https://basiliskin.github.io/agentic-data-ops/ | grep -c '"softwareVersion": "0.11.0"'` prints 1.

**Done when** — adops 0.11.0 on PyPI, published from tag v0.11.0 on a main commit whose 7 ci.yml jobs and pages.yml are all green, and confirmed by a clean Python 3.13 install. Every check under *How to verify* passes its bar.

**Depends on** — Change version and public wording to 0.11.0

**Guards**

- g1: the unit job must be green on the exact commit before it is tagged.
- g4: the pre-commit Identifier Guard scans the playbook and roadmap files; they hold only run ids and commit ids; no --no-verify.
- g5: the unit and pages.yml Identifier Guard steps must be green on the tagged commit.
- g6: tag v0.11.0 equals v + __version__ on the tagged commit; check with `git show <sha>:src/adops/__init__.py` before tagging.
- g7: the user asked for the time limit to go from 20 to 30 minutes; no e2e case, select or pass condition is removed, and both jobs must be green before tagging.
- g8: all four connector jobs keep their 15-minute limit and must be green on the exact commit before tagging.
- g9: pages.yml must be green on the same commit; the tag follows soon after green CI, so the site names 0.11.0 only briefly before PyPI has it.
- g13: only the e2e timeout line changes in ci.yml; template loops and action pins stay, and the unit gate that reads the file runs before the push.
- g14: the promotion.md edit changes only the number of minutes and adds no _Avoid_ word.

**Rollback** — A published version cannot be replaced: if 0.11.0 is broken, yank it on PyPI and release 0.11.1 from a fixed, green commit. If release.yml fails before the upload, delete the remote tag and tag the fixed, green commit. If the user declines the tag, the pushed wording names a version nobody can install, so agree with the user whether to revert the version and wording commit.

<details><summary>Reference: full rubric</summary>

**`only-the-e2e-limit-moved`** (minimum 9) — The release commit relaxes one number and no test. 10 = the diff is that one line, plus the sentence in promotion.md. 8 = the same, with a harmless extra comment. If a red job had to be fixed, the fix removes the cause and does not weaken a check. minScore 9.

Pass:

- `git diff v0.10.0 v0.11.0 -- .github/workflows/ci.yml` shows one changed line: the e2e job's `timeout-minutes: 20` became `timeout-minutes: 30`.
- `git show v0.11.0:.github/workflows/ci.yml | grep -c 'timeout-minutes: 15'` prints 3, and the two e2e selects are still `test_demo_sync or (test_server and duckdb)` and `test_server and postgres`.
- `git show v0.11.0:docs/playbooks/promotion.md | grep -n 'e2e jobs run up to'` says 30 minutes.
- `git diff --stat 8b379f2 v0.11.0 -- tests/e2e tests/connectors` prints nothing. If a red job needed a fix there, the diff shows no new skip, removed case or looser time limit.
- `git ls-tree -r --name-only v0.11.0 -- docs/roadmaps/.tmp` prints nothing.

Failure examples:

- The connector limits are raised as well 'for consistency', which nobody asked for.
- A flaky e2e case goes red on the release commit and is fixed with a `-k` exclusion or a skip, so the job is green and proves less.

**`tag-is-the-green-commit`** (minimum 9) — Because the publishing workflow runs no tests, the tagged commit itself must be the one that CI proved, and the tag must come after the proof. 10 = all of the checks below pass, including the order of the times. 8 = they pass after a rerun of a red job on the same commit. minScore 9.

Pass:

- `gh run list --workflow ci.yml --commit $(git rev-list -n 1 v0.11.0)` lists a successful push run, and `gh run view <id> --json headSha,jobs` shows the same commit and 7 jobs, all with conclusion success.
- `gh run list --workflow pages.yml --commit $(git rev-list -n 1 v0.11.0)` lists a successful run.
- In the same jobs output, each e2e job ran for less than 30 minutes and each connector job for less than 15.
- `git merge-base --is-ancestor v0.11.0 origin/main` exits 0, and `git show v0.11.0:src/adops/__init__.py` says `__version__ = "0.11.0"`.
- The release.yml run for v0.11.0 was created after the ci.yml and pages.yml runs finished (`gh run view <id> --json createdAt,updatedAt`).

Failure examples:

- CI is green, a small docs commit is then pushed, and the tag goes on that newer commit before its own CI has finished.
- The tag is pushed while an e2e job is still running, because the other six jobs are green. The job later fails, and the version is already on PyPI.

**`pypi-serves-both-files-from-the-tag`** (minimum 8) — PyPI serves 0.11.0, uploaded by the repository's own workflow for this tag, and its project page has the new wording. 10 = run, files and page are all checked. 8 = the run and both files are checked, the page text is not. minScore 8.

Pass:

- `gh run list --workflow release.yml --branch v0.11.0` shows a run with conclusion success, and `gh run view <id> --json jobs` shows the steps 'Tag matches package version' and 'Publish' as success.
- `curl -s https://pypi.org/pypi/adops/0.11.0/json` gives info.version 0.11.0 and two files, one bdist_wheel and one sdist, with `yanked` false.
- In the same JSON, info.description contains 'Status: 0.11.x' and, with whitespace squeezed, no 'next release after 0.10.0'.

Failure examples:

- The upload stops after the wheel, the run is red, and the phase is called done because `pip install` already works. The sdist is missing.
- After a failed run the version is built and uploaded from a laptop, so the files on PyPI do not come from the tagged commit.

**`clean-install-enforces-the-reason-rule`** (minimum 9) — The published wheel, not the checkout, shows the one behaviour this release adds. 10 = the version and all three validate results are shown from a new Python 3.13 environment. 8 = the same with only the exit codes shown for one case. minScore 9.

Pass:

- In a new Python 3.13 venv outside the repo, `uv pip install --no-cache adops==0.11.0` succeeds and that venv's `adops --version` prints 0.11.0.
- That venv's python prints an `adops.__file__` inside its own site-packages, not inside the repository.
- That venv's `adops validate` on a small Project whose only fault is `heavy: {reason: ..., approved_at_size: 2M rows}` exits 1 and names `heavy.reason`. With `<why it may be read whole>` as the reason it does the same.
- The same file with only the reason changed to real text exits 0 and prints `ok`.

Failure examples:

- The check is run as `uv run adops validate` from the repo, so it tests the local checkout and would pass even if the wheel were wrong.
- Only the refusals are checked. A fault elsewhere in the sample Project makes validate exit 1, and it is read as the new rule working.

**`live-pages-name-0-11-0`** (minimum 8) — Users who read the site after the release find the version they can install and the upgrade warning. 10 = all four live pages are checked by command after the Pages deploy finished. 8 = the home page and llms.txt are checked, the docs pages are not. minScore 8.

Pass:

- `curl -s https://basiliskin.github.io/agentic-data-ops/ | grep -c '"softwareVersion": "0.11.0"'` prints 1.
- The live home page and https://basiliskin.github.io/agentic-data-ops/llms.txt both contain 'Heavy Read Stop' and the 0.11 re-check note. With whitespace squeezed, neither contains 'next release after 0.10.0'.
- The live docs/playbooks/upgrade-a-server.html has the check for sample reasons, and the live docs/glossary.html says 0.11.0 in the Heavy Read Stop entry.

Failure examples:

- Only the version in the page's metadata is checked. It comes from the version line, so it is right even when the visible text is old.
- A cached copy from before the Pages deploy is read and accepted as proof.

Healer hint: Most likely miss: the tag is not on the commit whose CI and Pages runs are green, or the install check ran the checkout; compare `git rev-list -n 1 v0.11.0` with each run's headSha before tagging, and run the check from a new venv outside the repo.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| Q1 Server: one invalid Pipeline file | Everything fails, not only that Pipeline. load_definitions runs validate_project over all files and raises ServerConfigError on any problem (server.py:91-94), before _pipelines (server.py:122, :178-182) parses them again with no per-file handling. No jobs, Schedules, freshness, dead-run, disk or heartbeat sensors are defined. Pinned by tests/unit/interface/test_server.py:156-168. Read from code; not tried on a live Server. | src/adops/interface/server.py | Upgrade wording must say one placeholder reason stops the whole Server from loading. The user approved 'the Pipeline file is invalid'; tell them the reach is every Pipeline on the Server. Do not add per-file tolerance in this release. |
| Q1 adops run (one Pipeline) | Only the named file is parsed, so other Pipelines still run. holding_lock calls load_pipeline before taking the lock (run_lifecycle.py:469); the Branch path does so at :333. No Source is read. The CLI prints error.problems without a file prefix (run_command.py:99-103): 'steps[0].tables[0].heavy.reason: ...'. backfill (backfill_command.py:53) and accept-schema (accept_schema_command.py:162) also parse only their own Pipeline. | src/adops/application/run_lifecycle.py | Refusal before any Source read comes free from HeavyApproval. One run-level test is enough; expect no 'pipelines/x.yaml:' prefix there. |
| Q1 adops run --all and deploys | Everything fails before any Pipeline runs: run_all loads every file first (run_all.py:32, :42-48) and prefixes 'pipelines/<stem>.yaml: '. Stage and prod deploys run 'adops validate' on the checkout first (adops-stage.yml:35, adops-prod.yml:38), then server-release, reload, and run --all --changed (:62 / :65). A failed validate changes no Server file. | src/adops/application/run_all.py | Once the Server runs 0.11.0, a deploy with a placeholder stops safely at validate and the old release keeps running. No code change needed. |
| Q1 MCP server | Tolerant. load_pipelines catches errors per file and returns the rest plus problem lines (mcp_server.py:813-825), used by project_view (:431) and test_connection (:635). The validate tool uses validate_project (:385). edit_file validates nothing (:461). | src/adops/interface/mcp_server.py | No MCP code change. The Assistant can still write a placeholder, but validate and run now refuse it. |
| Q1 upgrade hazard: rebuild reads the OLD release folder | Yes, an older deployed release is parsed by the new version. The adops version changes only when the Server image is rebuilt by hand (upgrade-a-server.md:8-14). The PR Branch run and the deploy validate use the Server's existing image (adops-pull-request.yml:51, adops-stage.yml:35), so 0.10.0 passes the placeholder. server-release then stops on the Dockerfile change (release_command.py:84), the operator rebuilds, and the 0.11.0 Server loads 'current', still the old release. A placeholder there makes the whole Server definition fail until a fixed commit is deployed. Only the Fork PR job installs the new Pin (adops-pull-request.yml:24-29). | docs/playbooks/upgrade-a-server.md | Fixing the reason in the same PR as 'adops upgrade' is too late: 'current' is still the old release at rebuild. Docs must say: replace placeholder reasons and deploy that to stage and prod while still on 0.10.0, then upgrade. Add this to README 'Upgrade a Project' (:431) and upgrade-a-server.md 'Before you start'. |
| Q1 rollback and server-release | Neither command parses Pipeline files. server-rollback loads only adops.yaml (rollback_command.py:72-79) and does not validate the previous release. It refuses when Dockerfile, docker-compose.yml or server/*.yaml differ (:65-71), so rolling back across the 0.10.0 to 0.11.0 Pin change is refused with nothing changed. Gap: if the Dockerfile did not change (for example a local wheel passed as the ADOPS_PACKAGE build arg), rollback can switch to a release with a placeholder, and the reload step then fails (adops-prod-rollback.yml:29). | src/adops/interface/rollback_command.py | No rollback code change. The normal Pin path is protected; the build-arg case is an edge case to mention at most. |
| Q2 where the reason is parsed | HeavyApproval._parse (heavy_read.py:118-141) checks the reason at :126-128: not text or blank gives (("reason",), REASON_REQUIRED), with REASON_REQUIRED at :19 = 'required: say why this table may be read whole'. All problems are collected and raised as RuleViolation. validate prints 'pipelines/p.yaml: steps[0].tables[0].heavy.reason: <text>' (test_validate_command.py:959-974). | src/adops/domain/heavy_read.py | Add a second constant and an elif beside :127, comparing reason.strip() with the two placeholders. Keep the message fixed text. Both branches need tests (guard g1). |
| Q2 checked: both placeholders are accepted today | Ran load_pipeline on 0.10.0 code: '<why it may be read whole>' and '...' each load when approved_at_size is real. The 0.10.0 note pasted fully unedited ('reason: ..., approved_at_size: ...') is already refused, but only for approved_at_size. | src/adops/domain/heavy_read.py | The fully unedited note will now report two problems, reason and approved_at_size. Test that case too. |
| Q2 where src prints the placeholders | Only two places: heavy_policy.py:115 (_approval_line, '<why it may be read whole>') and heavy_read.py:362 (_outcome_note, 'reason: ..., approved_at_size: ...'). No template, Skill or playbook holds either one; templates do not mention heavy at all. | src/adops/domain/heavy_policy.py | Define both placeholders once in heavy_read.py and build both messages from them. If the printed text stays the same, the text-only tests need no edit. |
| Q2 test that BREAKS | Only one: test_the_shown_heavy_line_can_be_pasted_and_approves_the_same_read (test_heavy_policy.py:159-169, 5 parameter sets) parses the unedited line through pasted_approval (:57-63) and asserts APPROVED. | tests/unit/domain/test_heavy_policy.py | Change it: the unedited line is refused at heavy.reason, and the same line with a real reason approves the read. Rename the test. |
| Q2 tests that only compare printed text (do not break) | '<why it may be read whole>': test_heavy_policy.py:115,118; application/test_heavy_reads.py:887; application/test_accept_schema.py:973; interface/test_mcp_server.py:1662; interface/test_accept_schema_command.py:846; connectors/test_heavy_reads.py:51,55 (compared at :244,259,283,326). 'reason: ...': test_heavy_read.py:481,543; application/test_heavy_reads.py:72,343; test_run_pipeline.py:5180; connectors/test_heavy_reads.py:26. Approvals the tests really use have real or sentinel reasons, such as 'small lookup table' (connectors :22), 'r' (test_heavy_read.py:108) and SENTINEL (test_server.py:1565). | tests/connectors/test_heavy_reads.py | Leave them alone if the printed text stays the same. Changing the printed text would touch 6 more test files, including the connector tests. |
| Q2 docs that hold a placeholder | README.md:403 copies the refusal text with '<why it may be read whole>'; :407 says to put the real reason in place of the '<...>' text. GLOSSARY.md:365 and ADR-0018:3 write 'reason: …' with the typographic ellipsis, as notation. | README.md | README:403 stays. After :407 add that the unedited text is refused by validate and every run, stage and prod included. '…' is never printed by adops, so it stays outside the rejected set unless the user asks. |
| conflict: Q3 sentences made FALSE by the placeholder rule | ADR-0018:93: 'Its reason is a placeholder that adops would accept as it stands, so the person who agrees to the read must replace it with the real one.' ADR-0018:114, under Deferred: 'Checking the reason. adops checks that heavy: has a reason, not what it says.' | docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md | Rewrite both. :93 was missing from the code map. :114 can stay as deferred if it says only the two printed placeholders are refused and quality is not judged. |
| Q3 sentences made INCOMPLETE by the placeholder rule | ADR-0018:9 'checks only that a heavy: line has the right form (a reason, and a size ...)'. GLOSSARY.md:365 'adops validate checks only its form'. README.md:397-399 and :433-434 name only dev and Branch runs as able to fail after the upgrade, but a placeholder reason also fails stage and prod. upgrade-a-server.md 'Before you start' has no validate step. run-production-on-one-vm.md (section from :98, 'If it may, add or renew the heavy: line') does not say the reason must be real. | GLOSSARY.md | Add a short clause to each. The README upgrade section is the most important, because it is the only upgrade notice users get. |
| Q3 'next release after 0.10.0' wording | README.md:57-58,397,433,479; site/index.html:59-60; site/llms-summary.md:21-22; ADR-0015:17; ADR-0018:5 and :91; GLOSSARY.md:377 and :381; run-production-on-one-vm.md:100. Some are split over two lines ('From the' / 'next release after 0.10.0', 'after' / '0.10.0'). | README.md | Change each to 0.11.0. Check with a search that ignores line breaks, since site/index.html:59-60 is missed by a one-line grep. |
| Q3 '0.10.0 only warns' and status wording | Present-tense text about 0.10.0: README.md:21 'Status: 0.10.x', :60 'In 0.10.0 both only get a warning Step note', :481 '(0.10.0 only adds a Step note)'; site/index.html:61; site/llms-summary.md:25-26; ADR-0018:5 'This is being built in rounds ... Both are in 0.10.0 ... 0.10.0 itself only warns'; run-production-on-one-vm.md:102. True history: ADR-0018:17 'up to 0.10.0', ADR-0018:91 'passed on 0.10.0 with a warning', GLOSSARY.md:373 'Up to 0.10.0 every outcome was a note only', README.md:399. | README.md | Set Status to 0.11.x. Reword the first group as 'up to 0.10.0' or drop it; keep the history group. |
| Q3 scorecard dates | site/index.html:117-118 and site/llms-summary.md:32-35 say re-checked 2026-12-07 for 0.9 and 2026-12-11 for 0.10. Horizon 45 re-dated them for its release. Price dates (2026-12-04) and the Personal data row date (2026-12-09) are separate. | site/index.html | Still true as dated. If re-dated for 0.11, change both files together, give a reason per re-checked row, and leave price dates alone. Decide this in the plan; the task does not ask for it. |
| Q4 e2e timeout | The only line is ci.yml:82 'timeout-minutes: 20', shared by both matrix jobs (:79-99). ci.yml has no comment about 20 minutes. Connector jobs have 15 at :104, :142 and :170. No test or script reads timeout-minutes. | .github/workflows/ci.yml | A one-line change to 30 covers both jobs. Leave the 15s. |
| Q4 docs that state the 20-minute limit | promotion.md:653 'The CI e2e jobs run up to 20 minutes, and a 300 s wait would take a large share of that'. ADR-0020:5 'the Docker e2e jobs, which already use 19 of their 20 minutes'. decisions.md:26 (h4), :162 (h21) and :258 (h33: 'if the job passes 20 min, raise its timeout'). The archive and horizon files are history. | docs/playbooks/promotion.md | Both promotion.md:653 and ADR-0020:5 are dated reasoning; at most change promotion.md to 30 or past tense. Add a decisions.md line that supersedes :26 and :162. |
| needs: working release.yml and PyPI trusted publishing | present. It publishes with --trusted-publishing always in environment 'pypi' (release.yml:12-28). The last 12 release runs all ended in success, v0.3.1 to v0.10.0; the latest is 48812218149 on 2026-12-11. The GitHub 'pypi' environment exists with no protection rules, so a pushed tag publishes with no approval step. | .github/workflows/release.yml | No setup work. The executor's question before pushing the tag is the only human gate. On an upload outage, rerun the failed job as horizon 39 did. |
| needs: one version location | present. src/adops/__init__.py:1 is '0.10.0'; pyproject is dynamic through hatch (:3, :71). tests/unit/test_package.py:7 compares it with the installed metadata. Other tests read __version__; the literals at test_upgrade_command.py:197 are comparison cases. | src/adops/__init__.py | Bump one line, then run 'uv sync --reinstall-package adops' before the unit gate. |
| needs: tag rules and 0.11.0 free | present. Any v* tag triggers the release, and it must equal v + __version__ (release.yml:21-24). PyPI's latest is 0.10.0 and 0.11.0 is not there. The newest local tag is v0.10.0. main has no branch protection and the repo has no rulesets. | .github/workflows/release.yml | Direct pushes to main work. release.yml runs no tests and nothing enforces green CI, so the plan must check all 7 ci.yml jobs and pages.yml on the exact SHA before tagging. |
| needs: green CI on main after PR #10 | present. Run 48998059316 on 8b379f2 completed with success; Pages run 48998059231 passed. |  | No fix needed first. The release commit still needs its own green run. |
| needs: clean Python 3.13 install check | present. python3.13 and uv are on this machine; the package needs Python >=3.12. Horizon 45's recipe is a fresh venv outside the repo with 'uv pip install --no-cache adops==<version>'. | docs/roadmaps/agentic-dataops/horizons/horizon-45-ship-0-10-release-roadmap.md | Reuse the recipe and add an 'adops validate' run that refuses each placeholder. |
| needs: roadmap records ready | missing. state.md:98 still says horizon 46 is 'uncommitted, pull request not opened yet', although PR #10 is merged as 8b379f2. discoveries.md has uncommitted edits, and docs/roadmaps/.tmp/ is untracked and not ignored. | docs/roadmaps/agentic-dataops/state.md | Correct state.md:98, commit discoveries.md, and stage by explicit path so .tmp is never committed. |
| guard g9: docs go live before PyPI | A push to main deploys the site, which includes the ADRs, GLOSSARY and playbooks, while PyPI still serves 0.10.0. build_site.py:283 takes softwareVersion from __version__. | .github/workflows/pages.yml | Push the bump and the 0.11.0 wording together, and tag soon after CI is green, so the gap is about one CI run. |
| guard g1/g4: unit gate and Identifier Guard | The unit gate needs ADOPS_TEST_POSTGRES_DSN and 100% line and branch coverage. The pre-commit hook scans staged docs (.githooks/pre-commit). | .githooks/pre-commit | Run the full unit gate with the DSN before pushing, and never commit with --no-verify. |

## Repo guards this plan works under

| Guard | Enforces | When | Defined in | Phases |
|---|---|---|---|---|
| g1 | Unit tests pass with 100% line and branch coverage; Postgres tests fail without ADOPS_TEST_POSTGRES_DSN. | on pull request and push to main | .github/workflows/ci.yml (unit) + pyproject.toml [tool.coverage] | 1, 2, 3 |
| g2 | Domain modules import only adops.domain, pydantic, yaml and stdlib without os/io/pathlib/clock modules. | unit tests | tests/unit/domain/test_domain_purity.py | 1 |
| g3 | Application modules import only adops.domain, adops.application and stdlib without os/io/pathlib. | unit tests | tests/unit/application/test_application_purity.py | not touched |
| g4 | Staged *.md, site text files and docs/**/*.json hold no public IPs, EC2/private hostnames, 12-digit account ids or local .env values. | pre-commit | .githooks/pre-commit (core.hooksPath=.githooks) + scripts/identifier_guard.py | 1, 2, 3 |
| g5 | Same identifier scan over every tracked file in scope. | on pull request and push to main | .github/workflows/ci.yml (unit: Identifier Guard) + pages.yml | 1, 2, 3 |
| g6 | The tag must equal v + __version__ before uv build and PyPI Trusted Publishing; it runs no tests. | push of a v* tag | .github/workflows/release.yml | 2, 3 |
| g7 | Two Docker e2e jobs, each timeout-minutes 20, selected by pytest -k. | on pull request and push to main | .github/workflows/ci.yml (e2e matrix) | 1, 2, 3 |
| g8 | Connector Test Suite passes on MySQL 8.4, MariaDB 11.4, SQL Server 2022 and MongoDB 8, 15 minutes per job. | on pull request and push to main | .github/workflows/ci.yml (connector-mysql x2, connector-mssql, connector-mongo) | 1, 2, 3 |
| g9 | Site Build with link check passes before deploy; the push publishes site, ADR, GLOSSARY and playbook wording live. | push to main | .github/workflows/pages.yml | 1, 2, 3 |
| g10 | adops.__version__ equals the installed distribution version, so run uv sync after the bump. | unit tests | tests/unit/test_package.py | 2 |
| g11 | Ruff E,F,W,I,B,UP pass with line length 100, target py312. | on pull request and push to main | pyproject.toml [tool.ruff] | 1, 2 |
| g12 | Every listed template and Skill file is in the built wheel. | on pull request and push to main | .github/workflows/ci.yml (unit: Project templates ship in the wheel) | not touched |
| g13 | Reads ci.yml: its template file loops must list the OTel files, and generated workflows may use only action pins found there. | unit tests | tests/unit/interface/test_init_command.py:629,1084 | 3 |
| g14 | Terms carry _Avoid_ synonyms that code and docs must not use. | when writing names or docs | GLOSSARY.md | 1, 2, 3 |

How each phase complies is listed under its **Guards**.

## Out of Scope

- Judging whether a reason is good (length, wording, other filler such as TODO): only the two placeholders adops has printed are rejected, because adops checks form and a person judges the reason in the pull request.
- Stopping unapproved Heavy Reads in stage or prod: the user chose in horizon 46 that the run goes on with an alert. Only an invalid Pipeline file fails there.
- A bypass flag, or a warn-only period for placeholder reasons: the user chose that the file is invalid at once, and horizon 46 decided against any bypass switch.
- Rewriting or repairing existing placeholder approvals in users' Projects: a person must write the real reason, so an automatic fix would defeat the rule.
- A third e2e job, splitting or speeding up the e2e cases, or changing connector job timeouts: the user chose only a higher limit for the two e2e jobs.
- Loosening other wall-clock asserts in the unit tests: the horizon 45 decision leaves them as they are, and they are an open question, not part of this release.
- Stops or alerts for unknown size, unplanned big Incremental runs or a missing cursor index: confirmed in horizon 46 as notes only.
- Alerts from CLI or deploy runs, once-only alerts or Recovery Notices for Heavy Reads: deferred by horizon 46, and a release is not the place for new alert behaviour.
- Other heavy-read work (pii reloads through the Staging Copy, Branch slice, throttling, shorter Warehouse lock, Heavy Limit defaults): separate later horizons.
- A line about the stop in the adops-test-in-dev and adops-breaking-change Skills: deferred by horizon 46 and not asked for here.
- A trial on a real AWS Server: the proof bar is CI, the PyPI publish and a clean install, as in horizon 45.
- Judging reason quality beyond the two printed placeholders (too short, TODO, the typographic `…`): fails gate 1, asked for; a person judges the reason in the pull request.
- Letting the Server load the valid Pipelines when one file is invalid: fails gate 1, asked for; the planner constraints keep today's behaviour.
- A third e2e job or faster e2e cases: fails gate 1, asked for; the user chose only the higher limit.
- A trial of the upgrade on a real AWS Server: fails gate 2, needed now; the agreed proof is CI, the PyPI publish and a clean install.

## Success Criteria

- All of the following hold. (1) A Pipeline whose heavy: reason is exactly `<why it may be read whole>` or `...` (ignoring surrounding whitespace) is an invalid Pipeline file: `adops validate` exits non-zero and every run fails before any Source read, in every Environment including stage and prod, with a message that names the table's heavy: reason and says to write a real one. The same line with a real reason is accepted, and the refusal text and Step note still show a line that only needs its reason (and, for the note, its size) filled in. Unit tests prove refusal and acceptance with 100% line and branch coverage. (2) Both e2e matrix jobs in .github/workflows/ci.yml have timeout-minutes 30; there are still two jobs with the same -k selects. (3) src/adops/__init__.py says 0.11.0, README says Status 0.11.x, and no 'next release after 0.10.0' wording is left in README.md, site/, docs/adr/0015, docs/adr/0018, GLOSSARY.md or docs/playbooks/run-production-on-one-vm.md; those texts claim only what horizon 46 and this horizon ship, and statements about 0.10.0 as history stay. (4) state.md no longer says horizon 46 is uncommitted with no pull request. (5) All 7 ci.yml jobs and pages.yml are green on the exact commit that tag v0.11.0 points to, release.yml publishes adops 0.11.0, and a clean Python 3.13 install from PyPI outside the repo reports 0.11.0 and refuses a placeholder reason in `adops validate`.
- Add refusal of placeholder Heavy Approval reasons: One local commit on main in which HeavyApproval refuses both sample reasons and accepts the same line with a real reason, proven by domain, validate and run tests, with the unit gate green at 100% line and branch coverage.
- Change version and public wording to 0.11.0: One local commit on main that reads 0.11.0 in the version line and in all public wording, with no 'next release after 0.10.0' left in README.md, site/, docs/adr, docs/playbooks or GLOSSARY.md, and with the site build and unit gate green.
- Test and publish adops 0.11.0 to PyPI: adops 0.11.0 on PyPI, published from tag v0.11.0 on a main commit whose 7 ci.yml jobs and pages.yml are all green, and confirmed by a clean Python 3.13 install.

## Candid Review

- **Verdict:** Go
- **Biggest worry:** Phase 2 puts 'fix it while still on 0.10.0' in upgrade-a-server.md, which opens once the upgrade is merged and the deploy has stopped (lines 3-6). server-release then refuses every deploy from main, so that step comes too late there. Handled: the README gives the fix-first order, the playbook gives the way out.
- **Size checks:** none; nothing in this horizon accumulates.

## Alignment Preview

Accepted on the first preview. The reviewer's other points:

- The public pages name 0.11.0 before the tag: the user is now asked before the push as well.
- The refusal says to add the line as shown, which is then refused until its reason is real: accepted by the user; the second error says what to write.

## Quality Gate

Lite path, one pass. No blocker and no major issue was raised, so nothing was healed. Verdict: pass. Accepted minor points:

- No phase 3 check covers the state.md correction, the decisions.md line or the two go-aheads; they are steps in the phase's changes.
- The local Postgres behind ADOPS_TEST_POSTGRES_DSN is named in the phases, not listed as a material.
- Phase text uses both 'sample reason' and 'placeholder reason' for the same thing.

## Cost

7 Agent calls of a 7 to 9 budget: memory, analysis, discovery, phases, candid review, rubrics, critic. No healer and no retry.

## Full analysis

**Domain shape:** business — The release exists to deliver the Heavy Approval and Heavy Read Stop rules that Pipeline owners work with, and its one behaviour change is a domain rule on what counts as an approval; the CI limit and publishing steps are supporting infrastructure.

| Term | Meaning |
|---|---|
| Heavy Read | A Sync table read bigger than the Heavy Limit, which needs a valid Heavy Approval. |
| Heavy Approval | A table's `heavy:` line in its Pipeline, with a reason and approved_at_size, saying why the table may be read whole; from 0.11.0 it is invalid if its reason is a Placeholder Reason. |
| Placeholder Reason | The unedited sample text adops shows in place of a reason, `<why it may be read whole>` or `...`, which this horizon makes invalid (a new term, not yet in GLOSSARY.md). |
| Heavy Read Stop | The refusal that fails a Sync Step with an unapproved or stale Heavy Read in every Environment except stage and prod, and shows the heavy: line to add. |
| Heavy Read Alert | The webhook message the stage or prod Server sends before an unapproved or stale Heavy Read starts, while the run goes on. |
| Pipeline | The version-controlled YAML definition of a chain of Steps; a Placeholder Reason in it makes the whole file invalid for validate and for runs. |
| Release Commit | The exact commit on main that says version 0.11.0, has every ci.yml job and pages.yml green, and is the one tagged v0.11.0 (a planning term for this horizon). |
| Release pipeline | The CI jobs, tag, PyPI upload and GitHub Pages deploy that turn a main commit into a public adops version, with its packaging and public wording. |

**Assumptions**

- confirmed: the e2e jobs' timeout-minutes goes from 20 to 30, with no third job; this supersedes the horizon 4 and horizon 21 decisions to keep 20 minutes (user, 2026-12-12).
- confirmed: an approval whose reason is the placeholder makes the Pipeline file invalid, so `adops validate` and every run fail with a clear message, in stage and prod too, until a real reason is written (user, 2026-12-12).
- confirmed (user, 2026-12-12): both placeholders ever shown are rejected, `<why it may be read whole>` from the refusal text and `...` from the 0.10.0 Step note, and reason quality is not judged beyond that.
- confirmed (user, 2026-12-12): the release proof bar is horizon 45's, meaning all 7 ci.yml jobs and pages.yml green on the exact tagged commit, release.yml publishes, then a clean Python 3.13 install.
- confirmed (user, 2026-12-12): release commits go straight to main as in horizons 39 and 45; pushing, tagging and publishing are part of the plan, but the executor asks the user before pushing the tag because a PyPI release cannot be undone.
- Unconfirmed: the placeholder is matched after trimming whitespace. The glossary's typographic `…` was never printed by adops in a message, so it is not in the rejected set unless the user asks for it.
- The rule belongs in HeavyApproval (src/adops/domain/heavy_read.py), next to the existing blank-reason rule. heavy_policy.py already depends on heavy_read, so the placeholder text shown in the refusal and the text that is rejected can share one definition there.
- This is a check of the heavy: line's form, so it agrees with the horizon 43 decision that `adops validate` stays offline and checks only the form. heavy: also stays out of the Step Fingerprint, so replacing a placeholder reason reruns no Step.
- Horizon 46 is merged to main as 8b379f2 (PR #10, all checks green on the pull request), and 0.11.0 releases it plus this horizon's placeholder rule. Its main-branch CI run 48998059316 passed.
- 0.11.0 is a minor bump, as 0.9.0 and 0.10.0 were; no new dependency is expected. src/adops/__init__.py is the only place that holds the version, and release.yml requires the tag to equal it.
- The uncommitted edits in discoveries.md (horizon 46 lines marked landed) are this project's own bookkeeping and go into a commit here; docs/roadmaps/.tmp is never committed.
- confirmed (user, 2026-12-12): one placeholder reason stops every Pipeline on that Server; no per-file tolerance.
- confirmed (user, 2026-12-12): the refusal text stays as it is, so pasting its line unedited gives a second error that says to write a real reason.
- confirmed (user, 2026-12-12): the website scorecard is re-dated with equal star counts; the user is asked before the push to main and again before the tag.

**Risks**

- Upgrade hazard in stage and prod: a Project on 0.10.0 may already hold a placeholder reason, which 0.10.0 accepts. The user chose that such a file becomes invalid. src/adops/interface/server.py `_pipelines` parses every Pipeline file in one pass with no per-file handling, so one such file may stop the whole Server definition from loading, not only its own Pipeline. Discovery must confirm the effect, and the release wording must tell users to run `adops validate` before upgrading.
- Existing tests rely on the old behaviour: tests/unit/domain/test_heavy_policy.py has a test that the shown line can be pasted unedited and approves the read. It must change to refuse the unedited line and approve the edited one. Exact copies of the placeholder text also sit in application, interface and connector tests, and connector failures show only where MySQL, SQL Server or MongoDB are available, which is mostly CI.
- Docs would contradict the code: ADR-0018 line 114 says adops checks that heavy: has a reason, not what it says, and GLOSSARY Heavy Approval and the README paragraph after the refusal example describe the reason. A search for 'next release after 0.10.0' alone misses these.
- Over-claiming or rewriting history in public wording: unapproved reads still go on in stage and prod, only Server runs send the Heavy Read Alert, and unknown size, unplanned big Incremental and missing cursor index stay notes. Statements such as 'up to 0.10.0 every outcome was a note only' are history and must not be changed to 0.11.0.
- A PyPI version can never be replaced. Tagging a commit other than the one whose CI and pages runs are green, or tagging with wrong wording or version, needs a new patch release to fix. release.yml runs no tests itself.
- The site, ADRs, GLOSSARY and playbooks go live on push to main, before PyPI has 0.11.0. If CI fails or the user declines the tag, public pages describe a version nobody can install until this is resolved.
- CI may still go red on the release commit from a wall-clock assert or a slow runner. The e2e jobs were at 16m46 and 16m48 of 20 minutes; 30 minutes gives room but does not make them faster, so growth can hide until the next limit.
- The Identifier Guard, the unit gate (Postgres DSN needed) and the site link check block the commit or CI; edits to the many docs and roadmap files can trip them late.
- Binding decisions from horizons 4 and 21 say the e2e limit is not raised. The Step 0 answer supersedes them, and decisions.md must record that, or a later horizon will read them as still in force.
