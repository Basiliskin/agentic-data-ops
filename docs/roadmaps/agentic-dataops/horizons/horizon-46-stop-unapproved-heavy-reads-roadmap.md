# Horizon 46 — Stop unapproved heavy reads

## Executive Summary

### 🎯 What are we trying to achieve?

A table read that is very large (a Heavy Read) needs a written approval in Git: a `heavy:` line on the table in its Pipeline file. Today a missing or outgrown approval only prints a warning. After this horizon it stops the run in dev, in a Branch (the temporary Environment for a pull request) and in every other Environment except stage and prod. In stage and prod the run goes on, and the Server sends a webhook alert before the read starts. The work ends with a tested pull request, with no PyPI release.

### 🧠 Why does this change need to happen?

A warning is easy to miss, so a costly read can reach production without anybody agreeing to it. Stopping it early, where nothing depends on the run, makes somebody decide first. Production must not fail at night just because a table grew, so there it alerts instead. One related gap is closed too: `adops accept-schema` can delete a large table so that the next run reads it again, and with the new stop that next run would be refused and the table would stay missing.

### At a glance

- Phases: 6
- Complexity: Medium
- Main risk: a reload is found late in a Step, after today's code has already dropped the table; the stop has to move ahead of the drop
- Quality target: unit tests at 100% line and branch coverage, with e2e and all connector jobs green in CI
- Testing focus: nothing changes when a read is refused; stage and prod keep working; the alert goes out before the read

## Implementation plan

### Order of work

```
Phase 1 — Write the rule for which Environments stop
        ↓  (Phase 2 makes runs use the rule written here)
Phase 2 — Stop unapproved heavy reads outside stage and prod
        ↓  (Phase 3 reuses the same stop and text, so the command and the next run agree)
Phase 3 — Stop accept-schema from dropping unapproved heavy tables
        ↓  (Phase 4 proves both refusals on real databases)
Phase 4 — Test the heavy read stop on real databases
        ↓  (Phase 5 needs phases 1 and 2 only, and adds the stage and prod side)
Phase 5 — Add a Server alert for unapproved heavy reads
        ↓  (Phase 6 describes what was built and proven)
Phase 6 — Document the heavy read stop and alert
```

```mermaid
graph TD
  P1["Write the rule for which Environments stop (decide-heavy-read-stop-per-environment)"]
  P2["Stop unapproved heavy reads outside stage and prod (stop-unapproved-heavy-reads-outside-stage-and-prod)"]
  P3["Stop accept-schema from dropping unapproved heavy tables (refuse-unapproved-heavy-reloads-in-accept-schema)"]
  P4["Test the heavy read stop on real databases (prove-heavy-read-stop-on-real-sources)"]
  P5["Add a Server alert for unapproved heavy reads (send-heavy-read-alert-before-the-read)"]
  P6["Document the heavy read stop and alert (document-heavy-read-stop-and-alert)"]
  P1 --> P2
  P1 --> P3
  P2 --> P3
  P2 --> P4
  P3 --> P4
  P1 --> P5
  P2 --> P5
  P3 --> P6
  P4 --> P6
  P5 --> P6
```

### Phase 1 — Write the rule for which Environments stop

Technical ID: `decide-heavy-read-stop-per-environment` · Sync · domain · blast radius: small

**Goal** — One pure domain module says, for every Heavy Verdict and Environment kind, whether a read stops, warns or passes, and builds the refusal text with the heavy: line to add. No run uses it yet. A tested domain module that gives stop, warn or nothing for every Heavy Verdict in every Environment kind, and a refusal text whose heavy: line the existing parser accepts.

**Why** — Today a table read that is very large and has no written approval only prints a warning, in every Environment. Runs, the accept-schema command and the alert all need the same answer to which Environments stop and what the user is told, so that rule is written and tested once, before anything uses it. It is separate from the next phase because the two together are too large to review at once. The old rule stays in use until then, so notes do not change in between.

**Changes**

- Create domain/heavy_policy.py with HeavyAction and a heavy_action that takes the verdict and the EnvironmentKind. It is a new module because heavy_read.py cannot import EnvironmentKind from pii.py: pii.py imports environment.py, which imports heavy_read.py
- Unapproved and stale give STOP in dev, branch and other, and WARN in stage and prod; size unknown and unplanned big Incremental give WARN everywhere; light and approved give nothing
- Add a small frozen value UnapprovedRead: a table name plus its HeavyVerdict
- Build the refusal text in the domain so other commands can reuse it: name every refused table with its measured size, the limit and the reason for a whole read (for example a pii reload or a backfill), say whether the approval is missing or stale, and show the heavy: line to add or renew once a person agrees
- Print approved_at_size in a form the existing heavy: parser accepts inside inline YAML, so without thousands commas, using rows when measured and otherwise bytes; test that the printed line parses
- Leave HeavyAction, HEAVY_POLICY and heavy_action in domain/heavy_read.py in use and unchanged; the next phase switches runs over and deletes them

**Files / areas**

- src/adops/domain/heavy_policy.py (new)
- tests/unit/domain/test_heavy_policy.py (new)

**How to verify**

- The rule covers every case: A table-driven unit test in tests/unit/domain/test_heavy_policy.py covers every Heavy Verdict outcome against all five Environment kinds (stage, prod, dev, branch, other): unapproved and stale stop in dev, branch and other and warn in stage and prod; size unknown and an unplanned big Incremental warn in all five; light and approved give nothing
- The error tells the user exactly what to add: Given two refused tables, a unit test finds both names in the one text, in the order given, each with its measured size, the limit, and whether the approval is missing or stale
- Pure rule, no behaviour change yet: src/adops/domain/heavy_policy.py imports only adops.domain and standard library modules, reads no file and logs nothing

**Done when** — A tested domain module that gives stop, warn or nothing for every Heavy Verdict in every Environment kind, and a refusal text whose heavy: line the existing parser accepts. Every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g1: every branch of the new module is covered by tests/unit/domain/test_heavy_policy.py; run the unit gate with ADOPS_TEST_POSTGRES_DSN set
- g2: heavy_policy.py imports only adops.domain modules and allowed stdlib modules
- g6: new and changed Python passes ruff with lines of at most 100 characters
- g12: names and messages use Heavy Read, Stale Approval and Heavy Verdict, never their listed avoided synonyms
- g8: nothing uses the new module yet, so demo runs do not change
- g9: nothing uses the new module yet, so connector runs do not change

<details><summary>Reference: full pass criteria</summary>

| Check | Rule | Pass criteria | Failure examples | Min score |
|---|---|---|---|---|
| stop-depends-on-environment-kind | The outcome depends only on the Heavy Verdict and the Environment kind, and every combination is decided on purpose. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 8 = acceptable. | A table-driven unit test in tests/unit/domain/test_heavy_policy.py covers every Heavy Verdict outcome against all five Environment kinds (stage, prod, dev, branch, other): unapproved and stale stop in dev, branch and other and warn in stage and prod; size unknown and an unplanned big Incremental warn in all five; light and approved give nothing<br>The function takes an EnvironmentKind, not an Environment name, so a Branch that uses stage's settings gives stop | The function takes the Environment name and compares it with 'stage', so a Branch built from stage's settings only warns<br>Size unknown also stops in dev because the code stops on every outcome the policy table lists, so a Source without readable statistics can no longer be used in dev<br>The test lists only the stopping cases, so a change that makes stage stop would still pass | 8 |
| refusal-text-can-be-acted-on | The text names every refused table it is given with the facts a person needs, and the heavy: line it shows can be pasted into the Pipeline and accepted. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 7 = acceptable. | Given two refused tables, a unit test finds both names in the one text, in the order given, each with its measured size, the limit, and whether the approval is missing or stale<br>A table read whole because of a backfill or a reload also shows that reason in the error<br>A unit test takes the printed heavy: line out of the message, loads it as YAML inside an inline table entry, and the parsed approval makes the same read approved; it covers a size in rows, a size known only in bytes, and a measured row count of 0 with many bytes<br>The text says the line is added once a person agrees to the read, and uses Heavy Read and Stale Approval with none of the synonyms GLOSSARY.md lists under _Avoid_ | The size is printed as 2,000,000 rows, and the comma splits the inline YAML mapping<br>A byte size is printed as a bare number, which the heavy: parser reads as a row count, so the pasted approval covers the wrong unit<br>A Source that reports 0 rows but many gigabytes produces approved_at_size: 0 rows, which the parser refuses<br>Only the first table of the list is named, so the user needs one failed run per table | 7 |
| pure-rule-not-yet-in-use | The module is plain domain code, and no run, note or command behaves differently after this phase. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 7 = acceptable. | src/adops/domain/heavy_policy.py imports only adops.domain and standard library modules, reads no file and logs nothing<br>`git diff --stat` for the phase shows no change under src/adops outside heavy_policy.py<br>All existing tests pass unedited, including those that expect a warning in dev<br>`uv run pytest tests/unit --cov --cov-report=term-missing` passes with ADOPS_TEST_POSTGRES_DSN set | heavy_read.py imports the new module to share HeavyAction, which brings back the import cycle the new module exists to avoid<br>The old rule is deleted early, so a dev run has neither a note nor a stop until the next phase | 7 |

Most likely failure: Most likely the printed heavy: line does not parse for bytes-only or zero-row sizes: feed the printed line back through the existing heavy: parser in a table-driven test.

</details>

### Phase 2 — Stop unapproved heavy reads outside stage and prod

Technical ID: `stop-unapproved-heavy-reads-outside-stage-and-prod` · Sync · cross-cutting · blast radius: medium

**Goal** — In every Environment except stage and prod, a Sync Step with a table whose Heavy Verdict is unapproved or stale fails before this Step drops, relaxes or loads anything. In stage and prod the same Step keeps running with its notes. A Sync Step that fails with HeavyReadStopError outside stage and prod when a table is unapproved or stale, before this Step drops, relaxes or loads anything, proven by unit tests.

**Why** — Today a Sync Step (the part of a Pipeline that copies Source tables into the Warehouse) that reads a very large table without a written approval only prints a warning, so nobody has to approve the cost. Failing it in dev, Branch and other non-production Environments forces the approval before the change reaches stage or prod. Switching to the new rule and adding the stop land together, so dev never has neither a note nor a stop.

**Changes**

- Switch application/heavy_reads.py to heavy_action in domain/heavy_policy.py and delete HeavyAction, HEAVY_POLICY and heavy_action from domain/heavy_read.py. Leave the separate cursor index warning a note everywhere
- Expose the Step's unapproved and stale reads on HeavyReads as UnapprovedRead values, in Step order and in every Environment
- Add HeavyReadStopError as a plain StepError that holds the refused tables, following NotEnoughDiskSpaceError, and leave it out of RETRYABLE_ERRORS
- Pass PlannedStep.environment_kind, not the Environment name, into the judging, so a Branch that uses stage's settings stops
- Raise the stop in PlannedStep.__call__ right after HeavyReads is built, before the Free-Space Check, the Heavy Read Slot and preflight, so the Source is never read
- Split _reload_for_pii into finding the reload causes and dropping the tables; in _sync run: accept Breaking Changes, find causes, re-judge the reloaded tables, raise the stop, relax dropped columns (SQL only), then drop
- Keep drop-first, the second Free-Space Check, the slot and the second preflight unchanged for reloads that go ahead
- Adapt every test that pins the old behaviour: run the slot, staging and disk cases in stage or give their tables an approval, change the event order to judge before drop, split the backfill case by Environment, and expect an unapproved Branch read to fail
- Add cases for dev, Branch, another Environment name and a backfill over the limit; several refused tables in one message; a valid approval passing; a late reload stop with no relax, drop or sync event and no saved snapshot; no retry; later Steps skipped

**Files / areas**

- src/adops/domain/heavy_read.py
- src/adops/application/heavy_reads.py
- src/adops/application/run_pipeline.py
- tests/unit/domain/test_heavy_read.py
- tests/unit/application/test_heavy_reads.py
- tests/unit/application/test_free_space_check.py
- tests/unit/application/test_run_pipeline.py
- tests/unit/application/test_run_lifecycle_branch.py
- tests/unit/infrastructure/test_mongo_batches.py (three cases run an unapproved heavy table in dev — run them in stage or approve the table)

**How to verify**

- Who stops and who keeps running: A unit test runs an unapproved heavy table on a Branch, which uses stage's settings, and the Step fails; another does the same in an Environment named qa or sandbox
- A refused Step leaves everything as it was: For a table refused at the start, the recorded event list in a unit test holds only the heavy_facts events: no preflight, no Heavy Read Slot entry, no free-disk question, no sync
- The failure is final and the run ends normally: A unit test runs the Step through run_step and gets status failed, retryable False and the full refusal text as the error
- Runs use the one rule and adapted tests still test: run_pipeline.py and heavy_reads.py use the rule and refusal text of src/adops/domain/heavy_policy.py and contain no second list of stopping outcomes or Environment names

**Done when** — A Sync Step that fails with HeavyReadStopError outside stage and prod when a table is unapproved or stale, before this Step drops, relaxes or loads anything, proven by unit tests. Every check under *How to verify* passes its bar.

**Depends on** — Write the rule for which Environments stop

**Guards**

- g1: every new branch is covered and all broken tests are adapted in this phase; run the unit gate with ADOPS_TEST_POSTGRES_DSN set
- g2: the edit to domain/heavy_read.py only deletes the old rule and adds no import
- g3: the application changes import only adops.domain, adops.application and allowed stdlib modules
- g6: new and changed Python passes ruff with lines of at most 100 characters
- g8: demo tables are light under the default limit, so the demo runs neither stop nor print heavy-read notes
- g9: existing connector cases that set a heavy limit run in stage, so they keep passing unchanged
- g12: names and messages use Heavy Read, Stale Approval and Heavy Verdict, never their listed avoided synonyms

<details><summary>Reference: full pass criteria</summary>

| Check | Rule | Pass criteria | Failure examples | Min score |
|---|---|---|---|---|
| stop-depends-on-environment-kind | Only an unapproved or stale read stops, in every Environment except stage and prod, and the choice is made from the Environment kind, never from the name of the settings used. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 8 = acceptable. | A unit test runs an unapproved heavy table on a Branch, which uses stage's settings, and the Step fails; another does the same in an Environment named qa or sandbox<br>A unit test shows the missing cursor index note still appears in dev without failing the Step<br>In stage and prod the same unapproved and stale tables give a passed Step with the same notes, Checks, row counts and Staging Copy then Swap events as before<br>No flag, setting or environment variable that turns the stop off exists in the diff | The check compares the Environment name with 'stage', so a Branch built from stage's settings is judged correctly only by luck of its name, or an Environment called staging is let through unnoticed by any test<br>Size unknown also stops in dev because the code stops on every outcome the policy table lists, so a Source without readable statistics can no longer be used in dev<br>The stop replaces the note lookup and the stage or prod Step silently loses its warning note | 8 |
| refused-step-changes-nothing | A refusal happens before the Step reads the Source when the size is known at the start, and before any column is relaxed or table dropped when a pii or redaction reload is found later. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 8 = acceptable. | For a table refused at the start, the recorded event list in a unit test holds only the heavy_facts events: no preflight, no Heavy Read Slot entry, no free-disk question, no sync<br>For a table that becomes heavy only as a reload in dev or a Branch, a unit test shows preflight happened but there is no relaxed column, no drop_tables_for_reload, no sync, no swap and no saved snapshot<br>That late case is tested for all three reload causes (accepted pii change, stricter pii setting, changed redaction), at least one of them together with an accepted dropped column on a SQL Source<br>When a reload goes ahead, the event order is judge again, then drop, then the second free-disk check, slot and second preflight, and a test pins judge before drop | The re-judge is moved ahead of the drop but dropped columns are still relaxed first, so a refused Step has already changed NOT NULL in the Warehouse<br>The late stop is tested only with a table that was already unapproved at the start, so the first stop fires and the reload path is never exercised<br>The stop is raised after the Heavy Read Slot is taken, so a doomed Step can wait up to two hours before failing | 8 |
| failure-behaves-like-a-refused-step | The stop is reported as an ordinary failed Step that nobody retries, and one refused table stops the whole Step. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 7 = acceptable. | A unit test runs the Step through run_step and gets status failed, retryable False and the full refusal text as the error<br>A unit test with one approved and one unapproved table in the same Step shows neither is loaded<br>A unit test over a whole Pipeline shows the Steps after the refused one as skipped<br>With a valid approval on every heavy table, the same dev and Branch Steps pass with no stop<br>With two refused tables in one Step, a unit test finds both in the one error, in Step order, with the reason for a backfill or reload; a light or approved table of the same Step is not named | The error is a subclass of the failed-Check error, so the Step is reported as a failed Check instead of a refused Step<br>The approved table of the Step is loaded and only the unapproved one is left out, so a partly fresh Step looks like a success<br>The message relies on Step notes for details, but notes are not kept on this kind of failure, so the user sees a bare sentence | 7 |
| rule-lives-in-domain-and-old-tests-keep-meaning | What stops and what the message says are pure domain code; the run code only measures and raises, and tests that broke were moved to a valid setup rather than weakened. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 7 = acceptable. | run_pipeline.py and heavy_reads.py use the rule and refusal text of src/adops/domain/heavy_policy.py and contain no second list of stopping outcomes or Environment names<br>HeavyAction, HEAVY_POLICY and heavy_action no longer exist in src/adops/domain/heavy_read.py, with no leftover re-export<br>The refused reads (table name plus verdict) can be read from the judged Step in every Environment, stage and prod included, and a unit test checks this in stage<br>Changed tests for the slot, the Staging Copy, the disk check and tests/unit/infrastructure/test_mongo_batches.py keep their original assertions and only change the Environment or add an approval<br>`uv run pytest tests/unit --cov --cov-report=term-missing` passes with ADOPS_TEST_POSTGRES_DSN set | The unapproved and stale outcomes are listed again in run_pipeline.py to decide which tables go in the error, so the two lists can drift apart<br>A slot or Swap test that now fails in dev is fixed by making its table light, so it no longer tests a heavy read<br>The list of unapproved reads is filled only when the Step stops, so stage and prod have nothing to alert about later | 7 |

Most likely failure: Most likely the late reload stop still runs after columns are relaxed or the table is dropped: find the reload causes first, re-judge and raise, and only then relax and drop.

</details>

### Phase 3 — Stop accept-schema from dropping unapproved heavy tables

Technical ID: `refuse-unapproved-heavy-reloads-in-accept-schema` · Schema acceptance · cross-cutting · blast radius: small

**Goal** — When adops accept-schema would reload a table that is unapproved or stale in dev or a Branch, it refuses before it relaxes a column, drops a table, saves a snapshot or writes a record file. An adops accept-schema command that refuses an unapproved or stale heavy reload in dev and Branches with nothing changed, proven by unit tests.

**Why** — The accept-schema command accepts an intended change to a table's shape. When a privacy (pii) setting changed, it also deletes the loaded table so the next run reads it again. With the new stop, that next run would be refused and the table would stay missing, so the command must apply the same size rule first. It is its own phase because the stop phase already touches nine files.

**Changes**

- In find_schema_changes, work out which table would be reloaded and why, using the existing tables_to_reload rules and reload_causes
- Only when there is a reload and the command runs for dev or --branch, measure the table with measure() from application/heavy_reads.py; the resolved Source and Warehouse, the Sync and settings.heavy_limit are all already at hand there
- Judge it with HeavyReads as a reload under the found Environment kind, and keep the tables the stop rule refuses on FoundSchemaChanges
- Add one check function that raises HeavyReadStopError with the shared refusal text plus a line saying nothing was accepted
- Call the check first in apply_schema_acceptance, which covers dev and --branch
- In accept_project_schema, also call it for dev before the record file is written, so a refusal leaves no record behind
- Do not measure, judge or refuse for any other --env: those only read the Environment and write the record, and measuring an Incremental table there would open that Warehouse without its lock; test that they measure nothing and still write the record
- Change nothing in mcp_server.py: the Assistant's tool calls accept_project_schema for dev only, and its error handling already passes StepError text through
- Let an unknown size go ahead, as it does in a run
- Test a dev and a Branch refusal with no relax, drop, snapshot save or record file; a stale approval; a valid approval; each reload cause; a MongoDB Child table, which names its main table; a change with no reload, which measures nothing; --env stage and another name, which still write a record; and the Assistant's reply text

**Files / areas**

- src/adops/application/accept_schema.py
- src/adops/interface/accept_schema_command.py
- tests/unit/application/test_accept_schema.py
- tests/unit/interface/test_accept_schema_command.py
- tests/unit/interface/test_mcp_server.py

**How to verify**

- Nothing is changed or written when refused: For dev, a unit test with a pending Breaking Change that also needs a record ends with the refusal and shows: no column relaxed, no table dropped, no snapshot or pii treatment saved, and no file in pipelines/accepted/
- It refuses exactly what the next run would refuse: Unit tests cover each reload cause (accepted pii change, stricter pii setting, changed redaction): unapproved refuses, stale refuses, a valid approval goes ahead and reloads
- The message names the table to approve: Accepting a MongoDB Child table such as orders__items is refused with the main table orders named as the one to approve, and a unit test checks this
- Other uses of the command cost nothing new: A unit test shows an accepted change with no reload asks for no Source size at all

**Done when** — An adops accept-schema command that refuses an unapproved or stale heavy reload in dev and Branches with nothing changed, proven by unit tests. Every check under *How to verify* passes its bar.

**Depends on** — Write the rule for which Environments stop, Stop unapproved heavy reads outside stage and prod

**Guards**

- g1: the refused, approved, no-reload and read-only Environment branches each have a unit test
- g3: accept_schema.py imports only adops.domain, adops.application and allowed stdlib modules
- g6: changed Python passes ruff
- g8: demo tables are light, so accept-schema in the demo behaves as before
- g9: existing connector cases that accept in dev set no heavy limit, so they keep passing unchanged
- g12: the message uses Heavy Read and Stale Approval, never their listed avoided synonyms

<details><summary>Reference: full pass criteria</summary>

| Check | Rule | Pass criteria | Failure examples | Min score |
|---|---|---|---|---|
| refusal-comes-before-every-change | A refused accept-schema leaves the Warehouse, the saved snapshot and the Project folder exactly as they were. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 8 = acceptable. | For dev, a unit test with a pending Breaking Change that also needs a record ends with the refusal and shows: no column relaxed, no table dropped, no snapshot or pii treatment saved, and no file in pipelines/accepted/<br>For --branch, a unit test shows the same with no record file, and the command gives back stage's Warehouse lock<br>Both commands exit with code 1 and print the refusal without a traceback or a secret<br>Calling the function that applies the acceptance directly also refuses, so a caller that skips the early check cannot drop the table | The check sits only where the changes are applied, so in dev the record file is already written when the command refuses<br>The no-record test uses a text column being hashed, which needs no record in any case, so it passes even when the check comes too late<br>Dropped columns are relaxed before the check runs | 8 |
| same-judgement-as-a-run | The command judges the reload by the same measuring, Project limit, approval and Environment rule as a run, with no second copy of the rule. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 8 = acceptable. | Unit tests cover each reload cause (accepted pii change, stricter pii setting, changed redaction): unapproved refuses, stale refuses, a valid approval goes ahead and reloads<br>A unit test sets heavy_limit in adops.yaml to a few rows and a small table is refused, proving the Project's own limit is used<br>A Branch is refused although it uses stage's settings<br>A size that cannot be measured goes ahead, and the table is reloaded as before<br>The stopping outcomes and the refusal text come from the domain code of the stop phase; accept_schema.py does not compare outcomes or Environment names for this itself | The table is judged as a normal Incremental run with a saved cursor instead of as a reload, so a huge table with few changed rows is let through and then dropped<br>The default limit is used because adops.yaml's heavy_limit is never passed on<br>An unreadable size is treated as a refusal, so a Source without statistics rights can no longer accept a pii change | 8 |
| child-tables-and-message | The refusal tells the user which Pipeline table needs the heavy: line and that nothing was accepted, also through the Assistant. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 7 = acceptable. | Accepting a MongoDB Child table such as orders__items is refused with the main table orders named as the one to approve, and a unit test checks this<br>The text holds the same table, size, limit, reason and heavy: line as a run's refusal, plus a line saying nothing was accepted<br>A test in tests/unit/interface/test_mcp_server.py calls the Assistant's accept_schema tool and gets that full text, not just an error type | The message names the Child table, which has no entry in the Pipeline where a heavy: line could be added<br>The line that nothing was accepted is added in the CLI command only, so the Assistant's reply does not have it<br>The text tells the user to rerun the Pipeline rather than to run accept-schema again after the approval | 7 |
| unaffected-paths-stay-untouched | The size is measured only when a dev or Branch acceptance would really reload a table; every other use behaves as before. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 7 = acceptable. | A unit test shows an accepted change with no reload asks for no Source size at all<br>Unit tests for --env stage and for another Environment name, both with an unapproved reload, show no size is asked for, the record is still written and the command succeeds<br>An approved or light reload in dev keeps today's output lines and order of drop before snapshot save<br>src/adops/interface/mcp_server.py is unchanged | The size is measured first and the reload checked after, so every accept-schema call adds a statistics query<br>An --env qa call is refused because its kind stops in a run, although this command only reads that Environment and writes the record<br>The stage case is tested only with an approved table, so it would not notice a refusal there | 7 |

Most likely failure: Most likely dev writes the accepted-change record before the refusal: call the check in accept_project_schema before the record is planned and written, and test it with a change that really needs a record.

</details>

### Phase 4 — Test the heavy read stop on real databases

Technical ID: `prove-heavy-read-stop-on-real-sources` · Sync · cross-cutting · blast radius: small

**Goal** — Show on real MySQL, MariaDB, SQL Server and MongoDB Sources that a refused run or a refused accept-schema keeps the old rows, and that the same read runs once it is approved. Passing stop and accept-schema refusal cases in tests/connectors/test_heavy_reads.py on every supported real Source.

**Why** — Unit tests use stand-ins for the databases, so they cannot prove that a refused reload really leaves the old table in place. The existing real-database tests for large reads only run in stage, where nothing is stopped.

**Changes**

- Let the test helper choose the Environment or Branch and expect a failed Step; keep all existing stage cases as they are
- Add a dev case: an unapproved heavy Full Refresh fails, the error names orders with its size and limit, nothing is loaded, and the Step passes after the heavy: approval is added
- Add a Branch case, since a Branch uses stage's settings but must still stop
- Add a dev case for a stale approval
- Add a dev reload case for MySQL, MariaDB and MongoDB: load an indexed Incremental table with an approval, remove the approval and set pii note to hash, then check the Step fails and the old rows and columns are unchanged. MariaDB runs through the mysql test kind in its own CI job
- Run the SQL Server reload case in a Branch, not dev: there the hash changes the column type and needs an accepted-change record, which dev ignores but a Branch applies. Load the Branch with an approval, remove it, add the record and the hash setting, and check the Branch's own schema is unchanged
- No test project setup change is needed for that: ProjectOnDisk.run already takes a Branch, stage is already in adops.yaml, and conftest.py already has BRANCH and BRANCH_RAW_SCHEMA. Another-named Environment would have needed a third entry in ProjectOnDisk.write
- Add one dev accept-schema case on every Source: load with an approval, write the Pipeline without it and with the hash setting, call the existing accept_in_dev helper, and check it raises HeavyReadStopError, keeps the rows and columns, and writes no record
- Reword the module docstring, which says every case is warn-only
- Locally run the MySQL, SQL Server and MongoDB cases; leave MariaDB to CI

**Files / areas**

- tests/connectors/test_heavy_reads.py

**How to verify**

- Old data is read back after a refusal: The dev reload cases (MySQL, MariaDB, MongoDB) first load the table, then refuse, then assert the same rows and the same columns, with the note column still holding its unhashed text
- The reload cases really reach the reload decision: The reload cases use an Incremental table with an indexed cursor and no new rows since the first load
- Every supported Source and the Branch case are covered: The dev Full Refresh case runs on mysql, mssql and mongodb: it fails, nothing is loaded, and the same Step passes after a heavy: approval is added
- accept-schema is refused for the right reason: The case loads with an approval in dev, writes the Pipeline without it and with note hashed, passes the same two-row heavy_limit to that write, and expects HeavyReadStopError from accept_in_dev

**Done when** — Passing stop and accept-schema refusal cases in tests/connectors/test_heavy_reads.py on every supported real Source. Every check under *How to verify* passes its bar.

**Depends on** — Stop unapproved heavy reads outside stage and prod, Stop accept-schema from dropping unapproved heavy tables

**Guards**

- g6: the changed test file passes ruff
- g9: the new cases use a limit of two rows and tiny tables, so each connector job stays within 15 minutes

<details><summary>Reference: full pass criteria</summary>

| Check | Rule | Pass criteria | Failure examples | Min score |
|---|---|---|---|---|
| old-rows-proven-unchanged | Each refused reload case compares the real Warehouse table's rows and columns from before and after, not just the error. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 8 = acceptable. | The dev reload cases (MySQL, MariaDB, MongoDB) first load the table, then refuse, then assert the same rows and the same columns, with the note column still holding its unhashed text<br>The SQL Server reload case does this in the Branch's own schema, not in stage's<br>Before the refused run each reload case asserts the table was loaded, so an empty comparison cannot pass<br>Each refused Step's error is checked for the table name, its measured size and the limit | Only a row count is compared; a table that was reloaded would have the same count<br>The SQL Server case queries raw_shop in the stage file, which the Branch never writes, so it stays unchanged whatever happens<br>The first load is itself refused because the approval was left out, so there is no old table to keep | 8 |
| cases-hit-the-late-reload-stop | The reload cases use a table that is light as an ordinary run and is refused only because the pii change forces a whole read. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 8 = acceptable. | The reload cases use an Incremental table with an indexed cursor and no new rows since the first load<br>The error in those cases contains the reload reason, for example that a pii setting got stricter or a pii change was accepted<br>The SQL Server case commits a record for the hash change and the error is the Heavy Read refusal, not a Breaking Change<br>The same Step is then run once more with the approval put back, passes, and the note column is hashed | A Full Refresh table is used, so the Step stops at its start and the order of judge and drop is never tested on a real database<br>The cursor has no index, so the run is judged differently and the reason text is not what the test claims to show<br>The SQL Server case runs in dev, where records are ignored, and passes because of the Breaking Change failure | 8 |
| stop-cases-cover-source-and-environment | The stop, the stale approval and the approved re-run are shown on every Source kind, and the existing stage cases still prove that stage only warns. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 7 = acceptable. | The dev Full Refresh case runs on mysql, mssql and mongodb: it fails, nothing is loaded, and the same Step passes after a heavy: approval is added<br>A Branch case fails on an unapproved table, and a dev case fails on an outgrown approval with the Stale Approval wording<br>All earlier stage cases in tests/connectors/test_heavy_reads.py are still there with their assertions unchanged<br>`uv run pytest tests/connectors/test_heavy_reads.py` passes with the MySQL, SQL Server and MongoDB addresses set, and the MariaDB job in CI is green | The shared run helper's expected status becomes optional and the old stage cases no longer assert that the Step passed<br>The nothing-loaded check opens a Warehouse file that the refused run never created and silently gets an empty list for the wrong file name<br>A case is limited to one Source kind for speed without saying why | 7 |
| accept-schema-refusal-on-real-sources | The accept-schema case shows a real table surviving a refused acceptance on every Source kind, with the low test limit in force. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 7 = acceptable. | The case loads with an approval in dev, writes the Pipeline without it and with note hashed, passes the same two-row heavy_limit to that write, and expects HeavyReadStopError from accept_in_dev<br>After the refusal the rows and columns of orders in dev are unchanged and the pipelines/accepted/ folder holds no record<br>The case runs on mysql, mssql and mongodb; on SQL Server the hash is a retype that would otherwise write a record, so the no-record check is meaningful there<br>The module docstring no longer says every case only warns | The Pipeline is written again without heavy_limit, so the default of a million rows applies, the three-row table is light and the table is dropped<br>The test catches any StepError, so a missing table or a Breaking Change would also pass<br>Only the missing record is checked, which is true on MySQL and MongoDB even without the new refusal | 7 |

Most likely failure: Most likely a reload case stops for the wrong reason: use an indexed Incremental table with no new rows, keep the two-row heavy_limit on every write, and assert the reload reason in the error.

</details>

### Phase 5 — Add a Server alert for unapproved heavy reads

Technical ID: `send-heavy-read-alert-before-the-read` · Alerts · cross-cutting · blast radius: medium

**Goal** — Every stage or prod Server run that judges a table unapproved or stale sends a webhook alert naming the Pipeline, Environment, Step and tables before the large read starts, without changing the run's result. A Heavy Read Alert that the Server sends before the read starts, once per affected Step and table in a run, proven by unit tests with a local webhook receiver.

**Why** — In stage and prod a large unapproved read keeps running, so a scheduled run never fails at night just because a table grew, but somebody must still hear about it. Sending the alert before the read means it still goes out when the read itself fills the disk or kills the process. The alert type, its webhook text and the wiring are one small slice across layers with no other user.

**Changes**

- Add an optional callback to RunContext, None by default, that gets the Pipeline, Environment, Step and the list of UnapprovedRead values
- Pass it through run_in_environment, run_pipeline and _build_plan to PlannedStep. Do not pass it for a Branch run, which always stops instead
- Call it in PlannedStep right after the first stop decision, before the Free-Space Check, the Heavy Read Slot and preflight, when any table is unapproved or stale
- Call it again after a reload is re-judged and before the drop, only with tables that were not already unapproved or stale
- Add a HeavyReadAlert dataclass to the Alert union with pipeline, environment, step and tables, where tables is one text holding each table's name, measured size, limit and whether its approval is missing or stale; leave out the heavy: reason, which is free text a user wrote
- Add a notify function that uses the existing _notify, and the matching case in payload(); the payload type stays as it is because tables is text
- In server.py give _runner the alert webhook setting and set the callback on its RunContext with dataclasses.replace; leave run_context in run_command.py unchanged, so CLI, deploy and Assistant runs have no callback and stay silent
- Remember sent Step and table pairs per Pipeline in the _runner closure, keyed by the name _runner is called with (the Pipeline's file name) for both remembering and clearing, and clear only that Pipeline's entry when resume_from is None. A retry always names a Step, even after a failure in the first Step, so None does mean a fresh run. Parallel Pipelines use separate keys, and dagster.yaml allows one run per Pipeline at a time
- Remember a pair only once its alert was sent, so a retry tries again after a failed send
- Read the webhook URL inside the run worker; with no URL do nothing. Catch every error while reading the setting or sending and print one line with only the error type. A slow webhook can delay the Step by about its 10-second timeout, and the run still goes on
- Leave ports.py, StepError, FingerprintSavingStep, run_step and dagster_server.py unchanged
- Test that the alert comes before preflight and sync; a Step that then fails still alerted; a table heavy only as a reload alerts once, before the drop; light, approved and size-unknown tables do not alert; two heavy Steps send two alerts; a retry after a first-Step failure does not repeat; a second fresh run alerts again; two Pipelines do not clear each other; a failed send is tried again on retry; no webhook, a failing webhook and an unreadable setting leave the result unchanged; and a run without the callback sends nothing; and a Pipeline whose file name differs from its name: value

**Files / areas**

- src/adops/application/alerts.py
- src/adops/application/run_lifecycle.py
- src/adops/application/run_pipeline.py
- src/adops/infrastructure/webhook_alerts.py
- src/adops/interface/server.py
- tests/unit/application/test_alerts.py
- tests/unit/application/test_heavy_reads.py
- tests/unit/infrastructure/test_webhook_alerts.py
- tests/unit/interface/test_server.py
- tests/unit/application/test_run_lifecycle_branch.py (a Branch run gets no alert callback)

**How to verify**

- The alert is sent before the large read starts: A unit test records one shared event list and shows the alert before the free-disk check, the Heavy Read Slot, preflight and sync
- Once per run, again on the next run: Two fresh runs of the same Pipeline send two alerts
- A broken webhook cannot hurt a run or leak: Tests with no webhook setting, an empty webhook variable, a receiver answering 500 and a setting that cannot be read all give the same run result as a run without alerts
- CLI, deploy, Assistant and Branch runs stay silent: The run settings object has the callback empty by default, and src/adops/interface/run_command.py is unchanged
- One message says what to approve and where: The exact JSON body is asserted in tests/unit/infrastructure/test_webhook_alerts.py: text, pipeline, environment, step and tables

**Done when** — A Heavy Read Alert that the Server sends before the read starts, once per affected Step and table in a run, proven by unit tests with a local webhook receiver. Every check under *How to verify* passes its bar.

**Depends on** — Write the rule for which Environments stop, Stop unapproved heavy reads outside stage and prod

**Guards**

- g1: the callback, no-callback, fresh-run, retry, no-webhook and send-error branches each have a unit test
- g3: alerts.py, run_lifecycle.py and run_pipeline.py import only adops.domain, adops.application and allowed stdlib modules
- g6: changed Python passes ruff
- g8: run both Docker e2e halves locally, since the Server's run path changes; demo runs must still print no heavy-read notes
- g9: the connector tests set no callback, so the connector jobs keep passing unchanged
- g12: names and alert text use Heavy Read and Stale Approval, never their listed avoided synonyms

<details><summary>Reference: full pass criteria</summary>

| Check | Rule | Pass criteria | Failure examples | Min score |
|---|---|---|---|---|
| alert-leaves-before-the-read | Every affected stage or prod Server run has sent its alert before the Source is read or a table is dropped, so it survives a crash in the read. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 8 = acceptable. | A unit test records one shared event list and shows the alert before the free-disk check, the Heavy Read Slot, preflight and sync<br>For a table that is heavy only as a pii or redaction reload, the alert comes after the second judgement and before drop_tables_for_reload, and is sent once<br>A test where the read, the disk check or a Check then fails still finds the alert in the local webhook receiver<br>Unapproved and stale tables alert; light, approved, size unknown and unplanned big Incremental tables do not | The alert is sent from the finished run result, so a run killed during the read never alerts<br>The alert is sent after the Heavy Read Slot is taken and can be two hours late when another heavy read holds it<br>A table already reported at the start is reported a second time when its reload is judged | 8 |
| repeat-and-retry-rules | Each affected Step and table alerts once in a Server run, its retries stay silent once the alert was sent, and the next run alerts again. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 8 = acceptable. | Two fresh runs of the same Pipeline send two alerts<br>A run whose first Step fails with an unreachable Source and is retried sends one alert in total<br>When the first send fails, the retry sends it; a test makes the local receiver answer 500 and then 200<br>Two heavy Steps in one run send two alerts, and starting Pipeline B does not make Pipeline A's retry alert again<br>One of these tests uses a Pipeline whose file name differs from its name: value | Sent tables are remembered under the Pipeline's name: value but cleared under its file name, so the second scheduled run never alerts<br>A table is remembered before the send is known to have worked, so a webhook failure loses the alert for the whole run<br>The memory is created inside the function that runs once per try, so every retry alerts again | 8 |
| alert-never-changes-the-run | No problem with the alert changes the Step's result, and no secret or user-written text gets out through it. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 8 = acceptable. | Tests with no webhook setting, an empty webhook variable, a receiver answering 500 and a setting that cannot be read all give the same run result as a run without alerts<br>Each failure prints one line holding only the error type; the test checks that neither the webhook address nor its token is in the output<br>The webhook URL is read when the alert is sent, inside the run, and is in no Dagster config or tag<br>The alert does not contain the heavy: reason text; a test gives a stale approval a recognisable reason and checks it is absent from the request body | Sending is protected but reading .env is outside the protected part, so a bad file fails the Step<br>The whole Pipeline table entry is put in the alert, including the reason a user wrote<br>The printed line includes the exception text, which holds the webhook URL | 8 |
| only-server-runs-alert | Only the Server switches the alert on; the run code knows a plain optional callback and nothing about webhooks. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 7 = acceptable. | The run settings object has the callback empty by default, and src/adops/interface/run_command.py is unchanged<br>A unit test runs an unapproved heavy table in stage without the callback: the note is there and nothing is sent<br>A Branch run gets no callback even when the caller's settings object has one, and a test checks it<br>alerts.py, run_lifecycle.py and run_pipeline.py hold no webhook URL, HTTP or Dagster name in the new code; the webhook wording is only in webhook_alerts.py | The callback is set in the shared function that builds run settings, so adops run --env prod and deploys also alert<br>The Branch path passes the callback along, so a refused Branch run also sends a message<br>run_pipeline.py builds the alert text itself, mixing message wording into the run code | 7 |
| alert-is-useful-to-its-reader | Somebody who reads only the webhook message knows which table in which Pipeline needs an approval and why. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 7 = acceptable. | The exact JSON body is asserted in tests/unit/infrastructure/test_webhook_alerts.py: text, pipeline, environment, step and tables<br>The text names the Pipeline, Environment, Step and every affected table with its measured size, the limit, and whether its approval is missing or stale<br>Two affected tables in one Step arrive in one message, in Step order<br>A size known only in rows or only in bytes is readable in the message and never appears as None<br>The text says the run goes on, so it is not mistaken for a failed run | tables is sent as a list, which breaks the flat text and number shape the other alerts have<br>The message says only that a Heavy Read happened, so the reader must open the logs to find the table<br>Missing and stale approvals get the same wording, so the reader looks for a missing line that is there | 7 |

Most likely failure: Most likely the memory of sent alerts uses the wrong key or is rebuilt on each try: keep it outside the per-try function, key it by the name that function is called with, and add a pair only after a successful send.

</details>

### Phase 6 — Document the heavy read stop and alert

Technical ID: `document-heavy-read-stop-and-alert` · Documentation · cross-cutting · blast radius: small

**Goal** — Every document that says heavy reads only warn now says where they stop, where they alert, how to approve one and from which version this applies. One consistent description of the heavy read stop and alert across the published docs, with no remaining claim that unapproved or stale reads only warn.

**Why** — The README, website, glossary and design record all say an unapproved large read never fails a run, which is no longer true. Users upgrading from 0.10.0 need to know why a dev run or an accept-schema command that used to pass is now refused, and how to approve the read.

**Changes**

- Add a third-round section to ADR-0018: what stops, where, when in the Step and why it is not retried; what still only warns; and the Server alert on every run
- Correct ADR-0018's claims that everything only warns and that the flip changes only the policy table, and remove Stopping and An alert from its deferred list
- State the exact promise: an unapproved Full Refresh, first run or backfill stops before the Source is read; a pii or redaction reload found later stops before this Step drops or loads anything, though MongoDB may first finish an earlier interrupted load
- Say in ADR-0018 and in the accept-schema clarification of ADR-0015 that accept-schema applies the same size rule in dev and Branches and refuses with nothing changed and no record written, while other --env values only read and still write the record
- Document that the alert goes out before the read starts, repeats on every Server run until the table is approved, is not repeated by a retry once sent, and is never sent by CLI, deploy or Assistant runs
- Add Heavy Read Stop and Heavy Read Alert to GLOSSARY.md, and correct the Heavy read, Stale Approval, Heavy Verdict, Free-Space Check and accept-schema entries
- Update the heavy-read passages in README.md, site/index.html and site/llms-summary.md
- Add the new alert to the webhook and alert passages of the production playbook
- Say that the stop, the accept-schema refusal and the alert start in the next release after 0.10.0, because the site goes live on merge before that release exists

**Files / areas**

- docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md
- docs/adr/0015-breaking-changes-accepted-through-git.md
- GLOSSARY.md
- README.md
- site/index.html
- site/llms-summary.md
- docs/playbooks/run-production-on-one-vm.md

**How to verify**

- No page still says heavy reads only warn: `grep -rniE "only (add|get|warn)|only warns|still only warn|no alert|never fails" README.md site/index.html site/llms-summary.md GLOSSARY.md docs/adr/0018-*.md` shows no remaining claim that unapproved or stale reads only warn in this release
- What the docs promise is what the code does: The docs say the stop applies everywhere except stage and prod, names a Branch and any other Environment name, and that size unknown, unplanned big Incremental and missing cursor index stay notes
- A user hit by the new refusal finds the fix and the version: README.md, site/index.html, site/llms-summary.md and ADR-0018 each say that the stop and the alert start in the next release after 0.10.0; none states a version or date that is not published
- Operators learn about the new message: docs/playbooks/run-production-on-one-vm.md names the Heavy Read Alert in its list of what the alert webhook is for, and says what to do when one arrives

**Done when** — One consistent description of the heavy read stop and alert across the published docs, with no remaining claim that unapproved or stale reads only warn. Every check under *How to verify* passes its bar.

**Depends on** — Stop accept-schema from dropping unapproved heavy tables, Test the heavy read stop on real databases, Add a Server alert for unapproved heavy reads

**Guards**

- g4: the edited text holds no machine identifiers or .env values; the pre-commit scan stays on
- g5: run the full identifier scan before pushing
- g10: run scripts/build_site.py so the link check passes, and name the version because a merge publishes these pages at once
- g12: the new glossary terms get their own avoided synonyms, and all text uses the listed terms

<details><summary>Reference: full pass criteria</summary>

| Check | Rule | Pass criteria | Failure examples | Min score |
|---|---|---|---|---|
| no-warn-only-claim-left | Every published sentence about unapproved or stale reads matches the new behaviour, including the side remarks in other entries. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 8 = acceptable. | `grep -rniE "only (add\|get\|warn)\|only warns\|still only warn\|no alert\|never fails" README.md site/index.html site/llms-summary.md GLOSSARY.md docs/adr/0018-*.md` shows no remaining claim that unapproved or stale reads only warn in this release<br>Both README.md passages (the feature list and the later feature summary) are updated<br>In GLOSSARY.md both Heavy read entries, Stale Approval, Heavy Verdict with its avoided-synonym remark, and Free-Space Check are corrected<br>ADR-0018 no longer lists Stopping and An alert as deferred, and its opening, first-round and Free-Space Check paragraphs are marked as first-round history or corrected | The Heavy Verdict entry is updated but its _Avoid_ line still says a verdict never fails<br>The README feature list is changed and the second passage about 380 lines further down is missed<br>ADR-0018 gets a new section while its Free-Space Check paragraph still says unapproved reads only warn | 8 |
| claims-match-the-shipped-code | Each statement about when something stops, alerts or stays a note is true of the merged code, including its limits. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 8 = acceptable. | The docs say the stop applies everywhere except stage and prod, names a Branch and any other Environment name, and that size unknown, unplanned big Incremental and missing cursor index stay notes<br>ADR-0018 separates the two stop moments: before the Source is read for a Full Refresh, first run or backfill, and before this Step drops or loads anything for a pii or redaction reload, with the MongoDB note about finishing an earlier interrupted load<br>The docs say the alert goes out before the read, on every Server run until approved, not again on a retry once sent, and never from CLI, deploy or Assistant runs<br>The heavy: example shown in the docs is accepted by `adops validate` when pasted into a Pipeline table<br>The docs say there is no switch to turn the stop off | The text promises that the Source is never read before a stop, which is not true for a reload found later<br>The docs say the alert is sent once per table, so readers think a second message is a fault<br>Branches are described as behaving like stage because they use its settings | 8 |
| upgrade-reader-knows-what-to-do | Someone whose dev run or accept-schema worked on 0.10.0 can learn from the docs why it is refused and how to approve the read. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 7 = acceptable. | README.md, site/index.html, site/llms-summary.md and ADR-0018 each say that the stop and the alert start in the next release after 0.10.0; none states a version or date that is not published<br>README.md shows how to approve: which file, an example heavy: line with a reason and a size, and that a person agrees before it is committed<br>ADR-0015's clarification and the accept-schema glossary entry say dev and Branches refuse with nothing changed and no record written, and that other --env values still only read and write the record<br>src/adops/__init__.py still says 0.10.0 | The pages describe the stop as current, and people who install 0.10.0 from PyPI see only a warning<br>The text says to add an approval but not that it goes on the table's entry in the Pipeline file<br>The refusal is written as applying to every accept-schema call, so readers stop using --env stage to make a record | 7 |
| alert-documented-where-operators-look | A person running the production Server learns from the playbook and glossary what the new alert means, how often it comes and how to end it. Scale: 10 = no reviewer could ask for more, 8 = complete and competent, 7 = acceptable. | docs/playbooks/run-production-on-one-vm.md names the Heavy Read Alert in its list of what the alert webhook is for, and says what to do when one arrives<br>The playbook says the alert does not mean the run failed and repeats on every run until the table is approved, so a frequent Schedule can send many<br>GLOSSARY.md has Heavy Read Stop and Heavy Read Alert, each with its own _Avoid_ line, and the other edited files use those two names<br>`uv run python scripts/build_site.py` passes its link check and `uv run python scripts/identifier_guard.py` passes | The alert is described only in the ADR, so an operator who gets it at night finds nothing in the playbook<br>The playbook does not mention repeats, and the operator treats each message as a new problem<br>The new terms are in the glossary but README.md and the site call them heavy block or heavy warning | 7 |

Most likely failure: Most likely a stale warn-only sentence survives in a side remark such as the Heavy Verdict _Avoid_ line, the second README passage or ADR-0018's Free-Space paragraph: grep for the old wording and fix each hit.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| Step order (Q1) | PlannedStep.__call__ (437-459) measures and judges all tables (438-443), checks free space (445), takes the slot (448), then runs preflight (449-451) and _sync (455). Nothing before preflight reads Source rows. | src/adops/application/run_pipeline.py:437 | Put the first stop right after HeavyReads is built, before _check_free_space. A refused Step then never reads the Source, asks for disk or waits up to 2 h for the slot. |
| conflict: reload stop comes after the drop (Q1) | _sync runs _accept_breaking (512/519), _relax_dropped (513, SQL only), _reload_for_pii (521, which drops tables at 613-615), then heavy.rejudge_reloads (522), free space, slot, second preflight and sync.sync (537). | src/adops/application/run_pipeline.py:511 | Smallest change: split _reload_for_pii into 'find causes' (594-609) and 'drop' (612-616). Then run accept, causes, rejudge, refuse, _relax_dropped, drop; the causes need only `accepted` and `snapshots`, not the relaxing. |
| Reload causes before preflight (Q1) | Causes can be known before the drop but not all before preflight. Cleanup needs accepted Breaking Changes, tightening subtracts changed columns, and the snapshot list comes from preflight shapes (SQL) or document.previous (Mongo). | src/adops/application/run_pipeline.py:590 | Promise 'before any drop or load' for reload-only verdicts, not 'before any read'. A Full Refresh table over the limit is already refused at Step start; the late stop matters for Incremental cursor runs and small-window backfills. |
| conflict: Mongo preflight can write to the Warehouse | For Mongo Incremental tables, preflight calls _finish_pending_load before reading the cursor, so an unfinished earlier load may be replayed or aborted there. | src/adops/infrastructure/dlt_sync.py:451 | On a late reload stop, 'Warehouse untouched' holds only when no load was pending. Word the criterion as 'nothing dropped, relaxed or newly loaded by this Step'. |
| conflict: accept-schema drops before the stop can act | apply_schema_acceptance drops pii-changed or redaction-changed tables itself (203-209) with no heavy judging, in dev and Branch. The next run then sees a Full Refresh or Incremental first run. | src/adops/application/accept_schema.py:187 | With the stop on, accept-schema on an unapproved heavy table leaves it missing and the next run is refused. Decide whether to judge there too, or record and document it as a known gap. |
| Errors to Step results (Q2) | run_step keeps notes, checks and rows only for CheckFailedError (954-962). Any other StepError becomes FAILED with str(error) only, retryable by exact type in RETRYABLE_ERRORS (SourceUnreachableError, WarehouseUnreachableError; line 246). | src/adops/application/run_pipeline.py:951 | A new StepError subclass is non-retryable by default. Its message must name every refused table, size, limit and the heavy: line, because notes are lost; later Steps are skipped and the CLI exits 1 (run_command.py:310). |
| Closest precedent: NotEnoughDiskSpaceError (Q2) | It is a plain StepError holding `tables` and a domain-built message (226-232), raised before any read. Tests pin that only heavy_facts ran and that the report is FAILED and not retryable. | src/adops/application/run_pipeline.py:226 | Copy this shape: message built in the domain module, thin error class, and tests like test_free_space_check.py:72-110. After a reload today it is raised after the drop (test_free_space_check.py:215-229). |
| Policy seam | HEAVY_POLICY/heavy_action take only a verdict, not an Environment (310-324), and _verdict_notes emits text only for WARN (heavy_reads.py:101). Nothing raises on STOP. | src/adops/domain/heavy_read.py:310 | Make the rule take the EnvironmentKind, and raise in the application layer; flipping the table alone would silence the note. ADR-0018 line 17 says the flip 'changes only that table', which is not true and needs amending. |
| Environment kind (Q6) | environment_kind(name, is_branch) returns BRANCH first, then STAGE/PROD, DEV or OTHER (110-118). PlannedStep exposes it as a property (run_pipeline.py:434). | src/adops/domain/pii.py:110 | Use this property so a Branch on stage's settings and names like qa both stop. Check that domain/heavy_read.py can import pii.py without an import cycle, or pass a boolean or action in. |
| One judging path (Q6) | CLI runs, Server runs, Branch runs (run_lifecycle.py:339, is_branch set from `branch`), backfill (rewind.table, 437) and MCP runs all reach run_pipeline, _build_plan and PlannedStep. MCP uses run_command.run_project (mcp_server.py:742). | src/adops/application/run_pipeline.py:1377 | One stop in PlannedStep covers every entry point. heavy_backfill_table is set in every Environment (424-425), so a dev backfill over the limit stops too. |
| Server op flow (Q3) | The op calls run(), returns on success with only Step statuses as metadata (371-373), raises RetryRequested for a retryable failure (374-376), else calls on_failure and raises Failure (377-378). A passing or to-be-retried try has no hook. | src/adops/infrastructure/dagster_server.py:366 | Add an optional keyword callback to build_server_definitions and call it right after run() returns, before the success/retry/failure branches. Alerting only at the end would miss earlier tries. |
| Retry and double alerts (Q3) | A retry resumes at the Failed Step, and earlier Steps come back as PASSED_EARLIER with no notes or data (run_pipeline.py:1288). A heavy Step that itself failed retryably is measured and read again. | src/adops/infrastructure/dagster_server.py:368 | Alert on each try and remember the alerted Steps per Dagster run_id, like `resume_points`. This avoids both the loss and the double. That memory is worker-process only, as resume_points already is. |
| Heavy verdict lost on failure (Q3) | A Step that fails with a non-Check StepError (Source lost mid-load, Breaking Change, slot timeout) carries no notes or verdict into its StepReport. FingerprintSavingStep (360-377) can also raise after the Step passed, discarding its outcome. | src/adops/application/run_pipeline.py:963 | The verdict must travel on StepError (or a per-Step sink outside the wrappers) as well as on StepOutcome, or stage/prod alerts are lost on those failures. Add a test for the fingerprint-store case. |
| What reaches the Server | The Server's runner returns RunResult from run_and_record; StepReports pass through `replace` and tuple rebuilds intact. Errors outside a Step become a synthetic first-Step failure (server.py:203-209), and the Server writes no Run Log. | src/adops/interface/server.py:189 | A new StepReport field reaches the op unchanged. The alert (plus telemetry result lines) is the only place a Server user sees the verdict, so it should name tables and sizes. |
| Structured carrier (Q4) | StepReport and StepOutcome are frozen dataclasses with defaulted fields, and all src and test builders use keywords or leading positionals. Only three src places turn an outcome into a report, all in run_step. | src/adops/application/ports.py:432 | Adding a last field with default () breaks no builder, including about 100 test constructions. Use a small typed value (table, outcome, size, limit), not note strings. |
| Serializers of StepReport (Q4) | Output is field by field: CLI, Run Log and telemetry lines via result_output (run_command.py:559), MCP via _step_reply (mcp_server.py:901), Load Records via load_records (run_pipeline.py:1129), Dagster check metadata. No asdict is used on reports. | src/adops/interface/run_command.py:559 | The new field stays internal unless added on purpose, so no reply or log format changes. The MCP preview reply omits notes but includes errors, so the stop message still reaches the Assistant. |
| Alert union (Q5) | Alert is a closed union of six dataclasses (67-74). The only exhaustive match is payload() with assert_never, which returns {text, **asdict(alert)} (webhook_alerts.py:46-79) typed dict[str, str \| int \| None]. | src/adops/application/alerts.py:67 | Add one dataclass, one notify function and one match case; no other consumer matches on type. A tuple of tables needs the payload type widened, or the tables joined into a string. |
| Alert sanitizing (Q5) | Alerts hold only names, fixed text and already-redacted Step errors. _notify swallows every send error and returns only its type name; the webhook URL is read per failure in the worker (server.py:218-226). | src/adops/application/alerts.py:144 | Build the alert from names and measured numbers only, and reuse _notify and _alert_sender (server.py:164). The `reason` text in heavy: is free-form user text, so leave it out. |
| CLI runs never alert | Alerts are wired only in interface/server.py, plus recover_command for stale runs. CLI and deploy runs use DagsterOrchestrator and never touch build_server_definitions' op. | src/adops/interface/server.py:212 | Wiring the alert in server.py and the Server op keeps CLI and deploy runs silent with no extra check. Do not put sending in run_and_record, which all entry points share. |
| Unit tests that will fail: heavy reads and free space (Q7) | test_heavy_reads.py runs unapproved BIG tables in dev (run() at 100, planned() default dev), as do most test_free_space_check.py cases; both files share that default. test_the_heavy_policy_still_only_warns (179) and test_heavy_read.py:477-501 pin the warn-only policy. | tests/unit/application/test_heavy_reads.py:100 | Plan this rework inside the stop phase: move slot, staging and disk cases to stage or give the tables an approval, then add dev/Branch/other stop cases. Each phase must keep 100% coverage. |
| Unit tests that will fail: reload, backfill, Branch (Q7) | test_run_pipeline.py:5050-5092 pins drop before judge; 5151 expects a dev backfill to pass; 5095 and 5111 use mongo_step's default Environment. test_run_lifecycle_branch.py:567 expects an unapproved Branch read to succeed. | tests/unit/application/test_run_pipeline.py:5050 | Update the order assertions to judge-then-drop, and split the backfill test by Environment. Check mongo_step's default Environment before editing. |
| Connector tests (Q7) | Only test_heavy_reads.py:57 and test_staged_loads.py:65 set a heavy_limit, and both always run in stage, so they keep passing. ProjectOnDisk.run already accepts environment and branch, and writes dev and stage. | tests/connectors/test_heavy_reads.py:56 | Add dev and Branch stop cases there, including a pii reload that keeps the old rows. Its docstring 'Every case is warn-only' must change. |
| Demo, scaffold and e2e (Q7) | No template, scaffold or Skill mentions heavy reads or sets heavy_limit. The e2e asserts that demo runs print no heavy-read notes (test_demo_sync.py:125-140). | tests/e2e/test_demo_sync.py:125 | Demo tables are light under the default limit, so the e2e should stay green unchanged. Optionally add one line on the stop to the adops-test-in-dev Skill, in both the plain and demo copies. |
| Docs that say warn-only (Q8) | ADR-0018 lines 5, 17, 96 and 97; GLOSSARY.md 369 (Stale Approval), 373 ('every outcome ... is a Step note only') and 374 ('never fails'); README.md 57-59 and 433-435; site/index.html 59-60; site/llms-summary.md 19. | docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md:17 | Change all of these in one docs phase and add the new terms. ADR-0017 line 27 only points to ADR-0018 and needs no change. |
| guard g10: docs go live on merge | A push to main publishes the site, ADRs and GLOSSARY, while PyPI still serves the warn-only 0.10.0. | .github/workflows/pages.yml | Word the change as starting in the next release after 0.10.0. The webhook lists in docs/playbooks/run-production-on-one-vm.md:17 and the playbook alert sections should also name the new alert. |
| guard g1: unit coverage gate | The gate needs ADOPS_TEST_POSTGRES_DSN, which is not set in this shell. Container adops-test-pg is up, with Postgres on host port 55432. | tests/unit/conftest.py | Run unit gates with ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres, the value recorded in the horizon 45 roadmap (line 235). |
| needs: local connector tests | present: horizon 44 logs a local MySQL and SQL Server pass of both heavy-read files (status.json:520-523). h37-mysql (53306) and h37-mssql (51433) are up now; no mongo:8 test container is running, but the mongo:8 and mariadb:11.4 images exist. | docs/roadmaps/agentic-dataops/horizons/horizon-44-heavy-reads-staging-roadmap.status.json:520 | Set the ADOPS_TEST_*_DSN values from tests/connectors/conftest.py:41-55, and start mongo:8 on 57017 or use -k 'mysql or mssql'. A missing DSN fails the test rather than skipping it; leave MariaDB to CI. |
| needs: local e2e | present: horizon 43 logs both e2e halves passing locally with exit 0 (DuckDB sync and Server, then Server on Postgres). Docker is running now. | docs/roadmaps/agentic-dataops/horizons/horizon-43-heavy-reads-approval-roadmap.status.json:380 | The e2e can be a local gate for the Server alert phase, using the same two commands. CI still gives the final proof. |
| needs: Server alert test harness | present: test_server.py has a local webhook receiver and job-run helpers (452-545), and test_dagster_server.py has a fake Server that replays results across retries (159-193). | tests/unit/interface/test_server.py:501 | Prove once-per-run alerting across pass, retry and final failure with these, with no Docker. The capture() stub at line 111 accepts extra keywords, so a new optional callback will not break it. |

## Repo guards this plan works under

| Guard | Enforces | When | Defined in | Phases and how they comply |
|---|---|---|---|---|
| g1 | Unit tests must pass with 100% line and branch coverage of adops; only TYPE_CHECKING blocks are excluded, and Postgres tests need ADOPS_TEST_POSTGRES_DSN. | on pull request and push to main | .github/workflows/ci.yml (unit) + pyproject.toml [tool.coverage] | Phase 1: every branch of the new module is covered by tests/unit/domain/test_heavy_policy.py; run the unit gate with ADOPS_TEST_POSTGRES_DSN set<br>Phase 2: every new branch is covered and all broken tests are adapted in this phase; run the unit gate with ADOPS_TEST_POSTGRES_DSN set<br>Phase 3: the refused, approved, no-reload and read-only Environment branches each have a unit test<br>Phase 5: the callback, no-callback, fresh-run, retry, no-webhook and send-error branches each have a unit test |
| g2 | Domain modules import only adops.domain, pydantic, yaml and stdlib minus os, sys, io, pathlib, random, time, subprocess, socket, sqlite3; the file also detects clock reads (now/utcnow/today). | unit tests | tests/unit/domain/test_domain_purity.py | Phase 1: heavy_policy.py imports only adops.domain modules and allowed stdlib modules<br>Phase 2: the edit to domain/heavy_read.py only deletes the old rule and adds no import |
| g3 | Application modules import only adops.domain, adops.application and stdlib minus os, sys, io, pathlib, subprocess, socket, sqlite3. | unit tests | tests/unit/application/test_application_purity.py | Phase 2: the application changes import only adops.domain, adops.application and allowed stdlib modules<br>Phase 3: accept_schema.py imports only adops.domain, adops.application and allowed stdlib modules<br>Phase 5: alerts.py, run_lifecycle.py and run_pipeline.py import only adops.domain, adops.application and allowed stdlib modules |
| g4 | Staged *.md, site text files and docs/**/*.json must hold no machine identifiers (IPv4s, EC2 or private hostnames, 12-digit account ids) or local .env values. | pre-commit | .githooks/pre-commit (core.hooksPath=.githooks) + scripts/identifier_guard.py | Phase 6: the edited text holds no machine identifiers or .env values; the pre-commit scan stays on |
| g5 | The same identifier scan over every tracked file in scope; pages.yml runs it too. | on pull request and push to main | .github/workflows/ci.yml (unit: Identifier Guard) | Phase 6: run the full identifier scan before pushing |
| g6 | Ruff rules E,F,W,I,B,UP must pass with line length 100, target py312. | on pull request and push to main | pyproject.toml [tool.ruff] | Phase 1: new and changed Python passes ruff with lines of at most 100 characters<br>Phase 2: new and changed Python passes ruff with lines of at most 100 characters<br>Phase 3: changed Python passes ruff<br>Phase 4: the changed test file passes ruff<br>Phase 5: changed Python passes ruff |
| g7 | The listed demo, plain, server and workflow templates and Skills must be in the built wheel. | on pull request and push to main | .github/workflows/ci.yml (unit: templates in wheel) | none |
| g8 | Two Docker e2e jobs (sync + Server on DuckDB; Server on Postgres) must pass within 20 minutes each; test_demo_sync.py also asserts runs print no heavy-read notes. | on pull request and push to main | .github/workflows/ci.yml (e2e) | Phase 1: nothing uses the new module yet, so demo runs do not change<br>Phase 2: demo tables are light under the default limit, so the demo runs neither stop nor print heavy-read notes<br>Phase 3: demo tables are light, so accept-schema in the demo behaves as before<br>Phase 5: run both Docker e2e halves locally, since the Server's run path changes; demo runs must still print no heavy-read notes |
| g9 | The Connector Test Suite must pass on MySQL 8.4, MariaDB 11.4, SQL Server 2022 and MongoDB 8 within 15 minutes per job. | on pull request and push to main | .github/workflows/ci.yml (connector-mysql, connector-mssql, connector-mongo) | Phase 1: nothing uses the new module yet, so connector runs do not change<br>Phase 2: existing connector cases that set a heavy limit run in stage, so they keep passing unchanged<br>Phase 3: existing connector cases that accept in dev set no heavy limit, so they keep passing unchanged<br>Phase 4: the new cases use a limit of two rows and tiny tables, so each connector job stays within 15 minutes<br>Phase 5: the connector tests set no callback, so the connector jobs keep passing unchanged |
| g10 | The Site Build with link check must pass before deploy; a push to main publishes site, ADR, GLOSSARY and playbook changes live. | push to main | .github/workflows/pages.yml | Phase 6: run scripts/build_site.py so the link check passes, and name the version because a merge publishes these pages at once |
| g11 | The tag must equal v + __version__, otherwise nothing is published to PyPI. | push of a v* tag | .github/workflows/release.yml | none |
| g12 | Terms carry _Avoid_ synonyms (e.g. 'expired approval' for Stale Approval, 'heavy check' for Heavy Verdict, 'heavy lock' for Heavy Read Slot). | when writing names or docs | GLOSSARY.md | Phase 1: names and messages use Heavy Read, Stale Approval and Heavy Verdict, never their listed avoided synonyms<br>Phase 2: names and messages use Heavy Read, Stale Approval and Heavy Verdict, never their listed avoided synonyms<br>Phase 3: the message uses Heavy Read and Stale Approval, never their listed avoided synonyms<br>Phase 5: names and alert text use Heavy Read and Stale Approval, never their listed avoided synonyms<br>Phase 6: the new glossary terms get their own avoided synonyms, and all text uses the listed terms |

## Out of Scope

- PyPI release and version bump: the user set the done bar at a tested pull request.
- Stopping or alerting on unknown size, Unplanned Big Incremental Runs or missing cursor indexes: ADR-0018 plans stops only for unapproved and stale, and blocking these would fail normal runs.
- Stopping unapproved reads in stage or prod: a scheduled prod run must not fail at night because a table grew.
- Once-only alerts, Recovery Notices or Alerted State for heavy reads: the user chose an alert on every such Server run.
- Webhook alerts from CLI runs, deploys included: the user chose Server runs only; the CLI output already shows the note.
- Checking heavy approvals in adops validate: validate stays offline and checks only the form of the heavy: line.
- Moving pii reloads to the Staging Copy and Swap: h44 decided they keep drop-first; only the stop moves ahead of the drop.
- The 100,000-row Branch slice and throttling: separate, larger ADR-0018 items that the next-horizon brief says not to bundle with this flip.
- DuckDB Staging File, shorter Warehouse lock, light tables through the Swap, and replacing the preflight COUNT(*): deferred load-path work that neither the stop nor the alert needs.
- Changing the Heavy Limit defaults, the 3x stale factor or how size is measured, including the open question about MongoDB hashed or text cursor indexes: the verdict rules stay as they are.
- A per-run flag or setting to bypass the stop: ADR-0018 makes the approval a line in Git, not a terminal choice.
- A real-Server trial on AWS: not part of the agreed done bar.
- Typed heavy-read fields on Step results, and a callback in the Server's Dagster op: no consumer any more; the alert is sent from the Step before the read starts.
- Running the Free-Space Check and taking the Heavy Read Slot before a reload's drop: not needed for this task; both still run after the drop for reloads that go ahead, as horizon 44 decided.
- Sending the alert in the background: no proven need; a slow webhook delays the Step by about its 10-second timeout at most and never changes the result.
- Remembering sent alerts outside the run worker: not needed; retries run in the same worker process, and a new process is a new run, which should alert again.
- A Heavy Read Alert for a run that fails before its Step is judged, such as at the Warehouse lock: no size was measured, and the existing failure alert covers that run.
- Refusing accept-schema for other --env values: they only read the Environment and write the record, so there is no table to protect; the next run there applies the stop or the alert.
- A line about the stop in the adops-test-in-dev and adops-breaking-change Skills: no proven need; the refusal text already reaches the Assistant and says a person must agree before the heavy: line is added.

## Success Criteria

- Done means a pull request with green CI (unit tests at 100% line and branch coverage, e2e, and the MySQL/MariaDB, SQL Server and MongoDB connector jobs) in which all of these hold. (1) In dev, a Branch Environment and any other-named Environment (qa, sandbox), a Sync Step with at least one table judged unapproved or stale fails: for verdicts known at Step start, this is before the Free-Space Check, the Heavy Read Slot and the preflight, so no Source row is read. For a verdict that only appears when a pii or redaction reload is re-judged, it is before the old table is dropped and before anything is loaded. Yesterday's Table is unchanged. (2) The failure names every refused table, its measured size and the limit, and gives the heavy: line to add or renew. It is not retried, later Steps are skipped, and the exit code is that of any failed run. (3) With a valid approval, the same Step runs with no stop. (4) In stage and prod the same verdicts keep the Step running with its notes and unchanged result, including loading through the Staging Copy and Swap. (5) Every stage or prod Server run with an unapproved or stale verdict sends a webhook alert naming Pipeline, Environment, Step and tables. A missing webhook or a failed send never changes the run result. CLI runs, deploys included, send none. (6) Size unknown, Unplanned Big Incremental Run and Cursor Index Warning stay notes in every Environment. (7) ADR-0018, GLOSSARY.md, README.md and the site text describe the new behaviour.
- Write the rule for which Environments stop: A tested domain module that gives stop, warn or nothing for every Heavy Verdict in every Environment kind, and a refusal text whose heavy: line the existing parser accepts.
- Stop unapproved heavy reads outside stage and prod: A Sync Step that fails with HeavyReadStopError outside stage and prod when a table is unapproved or stale, before this Step drops, relaxes or loads anything, proven by unit tests.
- Stop accept-schema from dropping unapproved heavy tables: An adops accept-schema command that refuses an unapproved or stale heavy reload in dev and Branches with nothing changed, proven by unit tests.
- Test the heavy read stop on real databases: Passing stop and accept-schema refusal cases in tests/connectors/test_heavy_reads.py on every supported real Source.
- Add a Server alert for unapproved heavy reads: A Heavy Read Alert that the Server sends before the read starts, once per affected Step and table in a run, proven by unit tests with a local webhook receiver.
- Document the heavy read stop and alert: One consistent description of the heavy read stop and alert across the published docs, with no remaining claim that unapproved or stale reads only warn.

## Candid Review

Final verdict: **Go**, given on the five-phase version. The later split of the first phase changes the review size, not what gets built.

First review: **Rethink**. The alert would have been lost if the large read killed the worker. The user chose to send it before the read, which also needed less code.

Biggest worry: `accept-schema --env stage` could have measured a table by opening stage's Warehouse without its lock. Fixed in phase 3: only dev and Branches measure.

- Size check — Remembered Step and table pairs in the Server's _runner closure, in the run worker's memory: about 200 bytes per pair (estimate) x 100 heavy tables in one Pipeline (estimate, no real Project size was available) = about 20 KB, freed when the run's process ends; limit the worker's memory, hundreds of MB (estimate); OK
- Size check — Text of one webhook alert, which joins a Step's unapproved or stale tables; sent, not stored: about 150 characters per table (estimate, from heavy_note text) x 100 heavy tables in one Step (estimate) = about 15,000 characters; limit about 40,000 characters for a Slack message text (from general knowledge, not checked in the repo); OK

## Alignment Preview

The user redirected the plan once (alert before the read, and accept-schema refuses before deleting), then accepted the second preview with its seven assumptions.

## Quality Gate

Full path, one pass: 0 blockers, 1 major, 4 minor. Verdict: passed after fixes. The check was not run again on the fixed plan, and the verification call was not needed.

- Major, fixed: the first phase touched 11 files against a limit of 10. It was split into phases 1 and 2 with the user's approval.
- Minor, fixed: duplicate out-of-scope entries merged; the Branch test file added to the alert phase; success criterion 5 now says stage or prod; the documentation phase lists the connector proof as an input.
- The fixes were made directly by the planner, without the usual separate fixing helper, because each one was exact.
- Citations of existing code: 28 of 28 confirmed. Files using the changed names: 59 checked, 1 added.
- Accepted debt: none.

## Cost

9 helper calls, against about 10–11 expected: memory and guards, analysis, discovery, phases (twice), candid review (twice), pass criteria, quality check.

## Full analysis

Shape: business — The task changes an approval rule (which Heavy Verdict stops a Step, warns or alerts in which Environment) that adops users recognise and write in Git, and the webhook and Server wiring only serve that rule.

| Term | Meaning |
|---|---|
| Heavy Read | A Sync table read above the Heavy Limit (by default more than 1 million rows or 1 GB), measured from the Source's own statistics before any row is read. |
| Heavy Approval | The table's heavy: {reason, approved_at_size} line in its Pipeline, committed through Git, which lets a Heavy Read run without a stop or an alert. |
| Stale Approval | A Heavy Approval whose table has grown past 3x its approved_at_size; it is treated like a missing approval until renewed. |
| Heavy Verdict | The decision about one table's read (light, approved, unapproved, stale, size unknown or Unplanned Big Incremental Run), of which only unapproved and stale now stop or alert. |
| Heavy Read Stop | Proposed new term: the failure of a Sync Step outside stage and prod because a table's Heavy Verdict is unapproved or stale, raised before anything is dropped or loaded and never retried. |
| Heavy Read Alert | Proposed new term: the webhook message the stage or prod Server sends on every run that reads a table with an unapproved or stale Heavy Verdict, while the run itself continues. |
| Environment | Where a run happens: stage and prod keep running on an unapproved or stale verdict, while dev, every Branch Environment and any other name stop. |
| Step note | A line of text on a Step's result shown in the run output, Run Log and Assistant replies; it stays the only signal for the remaining warning verdicts and for stage/prod CLI runs. |
| Sync | The part of a Pipeline that copies Source tables into the Warehouse. |
| Schema acceptance | The adops accept-schema command, by which a person accepts an intended change to a table's shape. |
| Alerts | The webhook messages the Server sends; Heavy Read Alert becomes one of them. |
| Documentation | The published ADRs, glossary, README, site and playbooks. |

### Assumptions

- confirmed: this horizon does both the stop and the stage/prod webhook alert.
- confirmed: Environments with any other name (qa, sandbox) stop too; only stage and prod keep running.
- confirmed: the done bar is a tested pull request, with no PyPI release in this horizon.
- confirmed: the alert goes out on every such Server run, with no once-only state.
- confirmed: only Server runs alert. CLI runs, deploys included, show the note in their own output and send no webhook.
- confirmed: only unapproved and stale outcomes stop or alert; unknown size, unplanned big Incremental and missing cursor index stay notes.
- confirmed: a stop decided for a pii reload happens before the old table is dropped.
- confirmed: a stopped Step is never retried, and later Steps are skipped as for any failed Step.
- confirmed: the stop message tells the user which heavy: line to add.
- Input: the h43/h44 code released in 0.10.0 is the base. judge_heavy_read already gives the verdicts, HEAVY_POLICY/heavy_action already has WARN and STOP but takes no Environment, and domain/pii.py environment_kind already separates stage, prod, dev, branch and other, with a Branch never counted as stage.
- Whether a verdict stops, warns or alerts stays one pure domain rule over the verdict and the Environment kind; adapters only measure and send.
- All refused tables of a Step are reported in one failure, so the user can fix them in one edit. An approved table in the same Step is not loaded either, because the Step is the unit that fails.
- The stop covers every read that needs approval under ADR-0018: Full Refresh, Incremental first run, automatic pii and redaction reloads, and a backfill whose window is over the limit. It covers adops run, adops backfill and the Assistant's MCP runs alike.
- The alert reuses the existing alert webhook setting and AlertSender; no new setting or channel is added.
- The heavy: line stays out of the Step Fingerprint and heavy_limit stays out of the Settings Marker, so adding an approval after a stop does not itself make a deploy rerun Steps.
- There is no switch to turn the stop off. The ways past it are a Heavy Approval, or a person raising heavy_limit in adops.yaml (the Assistant cannot edit that file).
- confirmed: the alert is sent as soon as a table is judged, before the read starts; a slow webhook may delay the Step by about 10 seconds.
- confirmed: adops accept-schema refuses before it relaxes, drops, saves or records anything when the reload is unapproved or stale in dev or a Branch.
- confirmed: a retry of the same run does not repeat an alert that was already sent.
- confirmed: the existing backfill rule applies, so a backfill over the limit stops too outside stage and prod.
- confirmed: one refused table fails the whole Step, and there is no switch to bypass the stop.

### Risks

- Decision conflict, expected: h43 decided that heavy-read verdicts only warn and leave runs and exit codes unchanged. ADR-0018 limits that to the first round and plans this flip, so the change must be recorded as superseding it for unapproved and stale only.
- Decision conflict: h44 keeps drop-first for pii reloads. run_pipeline.py calls _reload_for_pii (which drops tables) before heavy.rejudge_reloads, so a stop on the re-judged verdict today would come after the table is gone. The re-judge and stop must move ahead of the drop, without changing drop-first for reads that go ahead.
- 'Before reading any row' cannot fully hold for an Incremental table's pii or redaction reload. Its first verdict is judged as a cursor run, and the reload is only discovered after preflight, which counts SQL rows or reads MongoDB documents. The promise there is 'before the drop and before any load', unless the cause can be found earlier.
- _relax_dropped also runs before the reload is judged, so a late stop could leave the Warehouse partly changed for an accepted Breaking Change. The order must be checked so a refused Step changes nothing.
- Setting the policy to STOP alone would only silence the note: _verdict_notes emits text only for WARN, and nothing raises. A silent pass in dev would be worse than today's warning.
- run_step keeps notes only for CheckFailedError and drops them on any other StepError. The stop message must therefore carry everything the user needs, and a stage/prod Step that has a heavy verdict but then fails for another reason could lose its heavy-read alert.
- The Server calls back only after a failed run that will not be retried; a passing run has no hook, and alerts.py has only failure, stale-run, freshness and disk alerts. A retry also restarts from the Failed Step, so a heavy Step that passed in an earlier try is missing from the final result. Alerting only at the end could miss it, and alerting on each try could send it twice.
- Reading the alert out of plain note strings would be fragile. The run result needs a structured carrier for heavy-read verdicts, which touches ports shared by the CLI, MCP and Server.
- Alerts may hold only names, fixed text and sanitized text. The new alert must not leak connection details or webhook URLs.
- By user choice there is no once-only state, so a frequently scheduled unapproved table sends an alert on every run until it is approved. This can be noisy and should be documented.
- Existing dev and Branch users will see runs that passed on 0.10.0 fail after upgrading. A Branch also re-syncs every Sync Step with a keep column, so pull requests on such Pipelines can fail until the approval is added. Because a Branch runs with stage's settings, checking the name 'stage' instead of the Environment kind would wrongly let it through.
- Existing heavy-read and staged-load connector tests run unapproved reads in stage, so they keep passing without proving the stop. New cases on a non-stage Environment are needed, within the 15-minute connector job limit. The demo e2e must still print no heavy-read notes.
- A merge to main publishes the ADR, GLOSSARY and site live through pages.yml, while PyPI still serves the warn-only 0.10.0. The wording must say which version the stop starts in.
- The project vision does not name Heavy Reads (drift noted in the memory digest). This horizon continues ADR-0018 rather than the vision's unbuilt item, PyAirbyte Community Sources.
