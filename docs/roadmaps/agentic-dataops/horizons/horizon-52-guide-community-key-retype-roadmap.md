# Horizon 52 — Reload a Community table when its key type changes

## 🎯 What are we trying to achieve?

When a Community Source (a Source read by a pinned Airbyte connector) changes the type of a table's primary key, for example from a number to text, and someone accepts that change, adops now reloads the table: it deletes the table and its load state, then reads everything again. The key column then really has the new type, so values like `A-9` load. Today the run ends in a bare "load failed".

## 🧠 Why does this change need to happen?

Accepting a key type change today only changes a type hint. dlt (the loading library) never changes an existing column's type from a hint, so the column stays a number and the first value that is not a number fails the load (proved on 2026-12-19). The failed load also leaves a pending package that is retried and fails again. Two open blockers (h48, h50) and the Community Incremental work (MAP #53) wait on this.

**At a glance**

- Phases: 3
- Complexity: Low–Medium (copies the existing pii reload path; one gate pass, no heals needed)
- Main risk: the reload is drop-first, so if the read after the drop fails, the table is missing until the next good run (accepted by the user)
- Testing focus: only Community key retypes reload; one drop per table with a note per cause; pending package aborted; real connector loads `A-9`

## Order of work
```
Phase 1 — Reload Community tables after an accepted key retype
        ↓  (Phase 2 reuses the rule and reload cause from Phase 1)
Phase 2 — Make the accept command reload retyped key tables
        ↓  (Phase 3 proves Phases 1 and 2 on a real connector and documents them)
Phase 3 — Test the key retype reload on a real connector
```
```mermaid
graph TD
  P0["Reload Community tables after an accepted key retype (reload-community-table-on-accepted-key-retype)"]
  P1["Make the accept command reload retyped key tables (reload-on-accept-schema-for-community-key-retype)"]
  P2["Test the key retype reload on a real connector (prove-community-key-retype-reload-and-document)"]
  P0 --> P1
  P0 --> P2
  P1 --> P2
```

### Phase 1 — Reload Community tables after an accepted key retype

Technical ID: `reload-community-table-on-accepted-key-retype` · Schema Change Handling (Sync runs) · cross-cutting · medium

**Goal** — When a run applies an Accepted-Change Record (stage, prod or Branch) that accepts '<pk> retyped (<from> -> <to>)' on a Community Source table, the Sync Step reloads that table: it clears any pending load package, drops the table and its dlt state, then does the usual full read, so the primary-key column really gets the new type and a value such as 'A-9' loads instead of the run ending in 'load failed'.

Result: A run that applies an accepted Community primary-key retype reloads that table (drop table + dlt state, full read) with a cause-specific Step note, proved by unit tests in tests/unit/application/test_run_pipeline.py, with 100% branch coverage kept.

**Why** — Today an accepted primary-key retype on a Community table only changes the type hint, which never takes effect on an existing warehouse column, so values that cannot convert make the run fail. Reusing the drop-first reload that pii changes already use makes the accepted change take effect with no second reload mechanism. It is one small slice across layers (a pure rule, the run use case wiring and cause-neutral adapter texts), consumed only by the next phase's accept-schema path.

**Changes**
- Add, in a new src/adops/application/key_retype.py, a pure function tables_to_reload_for_key_retype(step, accepted) that returns, per Sync table, the matched RETYPED change (with its from and to types) for tables whose accepted changes include a RETYPED change on the table's primary key, matching change.column against the dlt-free snake_case(table.primary_key) from src/adops/domain/document_shape.py (so a camelCase key like customerId matches customer_id); no dlt import.
- Add ReadKind RELOAD_KEY_RETYPE in src/adops/domain/heavy_read.py and a fourth key_retype parameter to reload_causes in src/adops/application/heavy_reads.py; the union still drops a table only once when a key retype and a pii change hit the same table in one run; Community stays NOT_JUDGED (no heavy: approval, no heavy note).
- Give RELOAD_KEY_RETYPE its text in the ReadKind description map in src/adops/domain/heavy_read.py (~line 352).
- In RunStep._sync (run_pipeline.py), feed the new cause into reload_causes only when self.source is a ResolvedCommunitySource; SQL and Mongo key retypes and non-key Community retypes (which keep the <col>__v_<type> Variant Column) never reload.
- Pass the matched key-retype changes (from and to types) next to the cause map to _drop_for_reload and _volume_check, because reload_causes keeps only the first ReadKind per table (heavy_reads.py:77-95) and a ReadKind carries no types; the Step note reads '<table>: reloaded from the Source because its primary key was retyped (<from> -> <to>)'; when a table has both a key retype and a pii change, show both notes (one drop); keep the existing pii wording for pii causes.
- Make the infrastructure texts cause-neutral: ABORTED_FOR_RELOAD in pii_reset.py and the drop-failure text in DltSync.drop_tables_for_reload ('reloading it ... failed' without 'for a pii change'); keep the sanitized 'load failed' text unchanged for real load failures.
- Add unit tests: Community key retype reloads; non-key retype does not; key DROPPED does not; SQL/Mongo key retype does not; camelCase key; key retype + pii change on one table drops once and shows both notes; the pending package left by a failed key-retype run is aborted by the reload, not replayed; a failed full read after the drop shows as a failed Step; the snapshot saved after success records the new key type.

**Files / areas**
- src/adops/application/key_retype.py (new: the pure rule)
- tests/unit/application/test_key_retype.py (new)
- src/adops/application/pii_cleanup.py (cause-aware RELOADED_NOTE)
- `src/adops/domain/heavy_read.py`
- `src/adops/application/heavy_reads.py`
- `src/adops/application/run_pipeline.py`
- `src/adops/infrastructure/pii_reset.py`
- `src/adops/infrastructure/dlt_sync.py`
- `tests/unit/application/test_run_pipeline.py`
- tests/unit/infrastructure/ (dlt_sync / pii_reset tests)
- src/adops/application/accept_schema.py (caller of reload_causes with three positional sets — pass an empty key-retype set (or a default) until phase 2 wires the real cause)
- tests/unit/application/test_heavy_reads.py (test of reload_causes — signature change and the new RELOAD_KEY_RETYPE cause need cases)
- src/adops/interface/accept_schema_command.py (user of RELOADED_NOTE.format(table=) — must follow if the note becomes cause-aware)

**How to verify**
- Only accepted Community primary-key retypes reload: tests/unit/application/test_key_retype.py has separate tests showing tables_to_reload_for_key_retype returns the table for '<pk> retyped (bigint -> text)' and returns nothing for a non-key column retype and for '<pk> dropped'
- One drop per table, a note per cause with the types: A test_run_pipeline.py test with a Community table carrying both an accepted key retype and a pii cleanup asserts drop_tables_for_reload received the table exactly once
- Pending package aborted, failures visible, new type saved: A unit test (dlt_sync / pii_reset tests) with a pipeline that has pending data shows the reload aborts the package and returns the abort note, and that note no longer contains 'for a pii change'
- Key-retype rule stays dlt-free; Source check uses the port type: grep -n 'import dlt\|from dlt' src/adops/application/key_retype.py returns nothing and tests/unit test_application_purity.py passes

**Done when** — A run that applies an accepted Community primary-key retype reloads that table (drop table + dlt state, full read) with a cause-specific Step note, proved by unit tests in tests/unit/application/test_run_pipeline.py, with 100% branch coverage kept., and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**
- g1: every new branch (Community vs SQL/Mongo, key vs non-key, retype vs drop, each note cause) gets a unit test in this phase; ruff and Identifier Guard run before commit
- g7: ruff E,F,W,I,B,UP at line length 100
- g8: the key-retype rule lives in application/domain with no dlt import; the Source-kind check uses isinstance(ResolvedCommunitySource) and the domain snake_case, never the dlt normalizer
- g9: no pragma: no cover
- g10: Postgres-backed unit fixtures still fail, never skip, without ADOPS_TEST_POSTGRES_DSN

<details><summary>Reference — full rubric</summary>

#### Only accepted Community primary-key retypes reload (`key-retype-reload-scope`, min 8)

The reload set gains a table only when an accepted RETYPED change names that table's primary key (snake_case-matched) on a Community Source; every other accepted change keeps today's path. 10 = every exclusion below has its own test and the rule is a pure function; 8 = all exclusions behave correctly with one combined test; below 7 = any wrong table reloads or a Community key retype does not.

Pass:
- tests/unit/application/test_key_retype.py has separate tests showing tables_to_reload_for_key_retype returns the table for '<pk> retyped (bigint -> text)' and returns nothing for a non-key column retype and for '<pk> dropped'
- A test with primary_key 'customerId' and an accepted change on column 'customer_id' puts the table in the result
- tests/unit/application/test_run_pipeline.py has a test where the same accepted key retype on a SQL Source and on a Mongo Source drops no table (the fake Sync records no drop_tables_for_reload call)
- A Community non-key retype run in test_run_pipeline.py makes no drop_tables_for_reload call
- A test applies the key retype from an Accepted-Change Record in stage and in a Branch, not only by an in-memory acceptance

Failure examples:
- The rule compares change.column to the raw primary_key 'customerId', so a camelCase key never reloads (plausible: the YAML name looks right in a test that only uses 'id')
- The Community check is skipped and SQL key retypes start dropping tables
- A key 'dropped' change is treated as a retype because only the column name is matched, not BreakingChangeKind.RETYPED

#### One drop per table, a note per cause with the types (`one-drop-cause-specific-notes`, min 8)

A table hit by both a key retype and a pii change is dropped once yet shows both cause notes; the key-retype note carries the matched from/to types even though reload_causes keeps only the first ReadKind per table (heavy_reads.py:77-95); the volume-anomaly skip text names the real cause. 10 = notes, volume text and single drop are each asserted; 8 = drop-once and both notes asserted, volume text correct but untested by exact string.

Pass:
- A test_run_pipeline.py test with a Community table carrying both an accepted key retype and a pii cleanup asserts drop_tables_for_reload received the table exactly once
- The same test's Step notes contain '<table>: reloaded from the Source because its primary key was retyped (bigint -> text)' and the existing pii note '<table>: reloaded from the Source because a pii change was accepted'
- A pii-only reload still shows exactly the old pii note text (unchanged wording)
- The volume-anomaly SKIPPED message for a key-retype-only reload no longer says 'a pii change reloads this table'
- test_heavy_reads.py has a reload_causes case with the new fourth argument that shows RELOAD_KEY_RETYPE and that a table in two sets appears once

Failure examples:
- The note text is derived from the ReadKind in the cause map, so a table with pii first and key retype second shows only the pii note (plausible: reload_causes breaks on the first match)
- The note says 'primary key was retyped' without the (from -> to) types because the types were never passed to _drop_for_reload
- The volume check still says 'a pii change reloads this table' for a key-retype reload

#### Pending package aborted, failures visible, new type saved (`drop-first-failure-and-snapshot`, min 8)

The reload goes through the existing drop-first path: a pending load package left by the earlier failed run is aborted (not replayed), a failed full read after the drop is a FAILED Step, the sanitized 'load failed' text for real load failures is unchanged, and the snapshot saved after success records the new key type. 10 = all four asserted by tests including the cause-neutral abort note; 8 = all four behave correctly with the snapshot type checked indirectly.

Pass:
- A unit test (dlt_sync / pii_reset tests) with a pipeline that has pending data shows the reload aborts the package and returns the abort note, and that note no longer contains 'for a pii change'
- The drop-failure error from DltSync.drop_tables_for_reload no longer contains 'for a pii change'
- A test_run_pipeline.py test where the fake Sync fails sync() after a key-retype drop ends with the Step status FAILED and no snapshot saved
- A test asserts the snapshot store received the new key type (e.g. 'text') for the reloaded table after a green run
- grep shows the 'load failed' literal in src/adops/infrastructure/dlt_sync.py is unchanged

Failure examples:
- The abort note still says 'reloaded for a pii change' on a key-retype reload (plausible: only the dlt_sync text was reworded)
- The snapshot is saved before the reload read, so a failed read leaves the new type recorded and the next run sees no Breaking Change
- The 'load failed' text is reworded while touching the neighbouring drop-failure text

#### Key-retype rule stays dlt-free; Source check uses the port type (`rule-in-inner-layer`, min 8)

The new rule lives in src/adops/application/key_retype.py with no dlt or other framework import and uses snake_case from src/adops/domain/document_shape.py; the Community check in run_pipeline.py is isinstance(self.source, ResolvedCommunitySource); infrastructure only loses its pii-specific wording. 10 = no new framework import anywhere in domain/application and test_application_purity passes untouched; 8 = same, with a small helper duplicated rather than reused.

Pass:
- grep -n 'import dlt\|from dlt' src/adops/application/key_retype.py returns nothing and tests/unit test_application_purity.py passes
- src/adops/application/key_retype.py imports snake_case from adops.domain.document_shape (not NAMING.normalize_identifier)
- run_pipeline.py gates the new cause with isinstance(..., ResolvedCommunitySource), not a string compare on a Source type name
- No 'pragma: no cover' added in the changed files

Failure examples:
- key_retype.py imports dlt's naming convention to normalize the key (plausible: dlt_sync already uses it)
- The Community check is done in DltSync, so the application cannot unit test the exclusion of SQL/Mongo

Healer hint: If both-cause notes or from/to types are missing, pass the matched key-retype changes as a separate mapping into _drop_for_reload and _volume_check instead of reading them back from the first-cause ReadKind map.

</details>

### Phase 2 — Make the accept command reload retyped key tables

Technical ID: `reload-on-accept-schema-for-community-key-retype` · Schema Change Handling (accept-schema) · cross-cutting · small

**Goal** — In dev and Branch, running accept-schema (CLI or MCP) on a Community primary-key retype writes the Accepted-Change Record first, then drops the table and its dlt state like a pii reload, and both the CLI output and the MCP reply say the table was reloaded because its primary key was retyped; the record message says stage/prod reload the table when they apply it.

Result: accept-schema in dev/Branch reloads a Community table on an accepted primary-key retype and its CLI output and MCP reply name the reload, proved by unit tests in tests/unit/application/test_accept_schema.py and the interface tests, with 100% branch coverage kept.

**Why** — Developers accept Breaking Changes by hand with accept-schema, which already drops tables for pii reloads but does not know a table came from a Community Source. Without this the dev/Branch warehouse keeps the old key type after accepting, and the person or Assistant gets no hint that a reload happens. It is one small slice: the accept-schema use case flag plus its two entry points.

**Changes**
- Have find_schema_changes record whether the Step's Source is a Community Source on FoundSchemaChanges (a flag or the key-retype table set), and feed tables_to_reload_for_key_retype from phase 1 into FoundSchemaChanges.reload_causes as the RELOAD_KEY_RETYPE cause.
- Leave apply_schema_acceptance's order unchanged (refuse heavy reloads, relax dropped columns, sync.drop_tables_for_reload, snapshot save) and keep the h14 order where the CLI writes the record before anything is changed.
- In the CLI (_echo_accepted / _echo_record), print the cause-specific reload note per table and, for a key-retype record, a line that stage/prod reload the table when they apply the record.
- Add a reloaded-tables / notes field to the MCP AcceptedSchemaReply and fill it in accepted_schema_reply.
- Add unit tests: Community key retype reloads at accept time; SQL/Mongo key retype does not; CLI note wording for key-retype vs pii causes; MCP reply carries the reloaded tables and notes; reply with no reload has an empty field.

**Files / areas**
- `src/adops/application/accept_schema.py`
- `src/adops/interface/accept_schema_command.py`
- `src/adops/interface/mcp_server.py`
- `tests/unit/application/test_accept_schema.py`
- `tests/unit/interface/test_accept_schema_command.py`
- `tests/unit/interface/test_mcp_server.py`

**How to verify**
- accept-schema reloads only Community key retypes, in the existing order: tests/unit/application/test_accept_schema.py has a test where a Community key retype makes the fake Sync's drop_tables_for_reload receive the table
- CLI names the cause and what stage/prod will do: tests/unit/interface/test_accept_schema_command.py asserts the key-retype note text with the from/to types in the command output
- MCP reply carries reloaded tables and notes: src/adops/interface/mcp_server.py's class AcceptedSchemaReply declares the new field
- accept_schema.py stays framework-free: grep -n 'import dlt\|from dlt\|typer' src/adops/application/accept_schema.py returns nothing

**Done when** — accept-schema in dev/Branch reloads a Community table on an accepted primary-key retype and its CLI output and MCP reply name the reload, proved by unit tests in tests/unit/application/test_accept_schema.py and the interface tests, with 100% branch coverage kept., and every check under *How to verify* passes its bar.

**Depends on** — Reload Community tables after an accepted key retype

**Guards**
- g1: unit tests cover the Community flag, both causes' wording and the new MCP field; branch coverage stays 100%
- g7: ruff clean
- g8: accept_schema.py imports no dlt or typer; the Community check uses the application port type
- g9: no pragma: no cover
- g10: Postgres-backed unit fixtures still fail, never skip, without ADOPS_TEST_POSTGRES_DSN

<details><summary>Reference — full rubric</summary>

#### accept-schema reloads only Community key retypes, in the existing order (`accept-reloads-community-key-only`, min 8)

FoundSchemaChanges.reload_causes includes a table for an accepted Community primary-key retype and not for SQL/Mongo key retypes or Community non-key retypes; apply_schema_acceptance keeps refuse-heavy, relax, drop, save order and the CLI still writes the record before any Warehouse change. 10 = order asserted by a call-sequence test; 8 = scope correct, order unchanged by inspection.

Pass:
- tests/unit/application/test_accept_schema.py has a test where a Community key retype makes the fake Sync's drop_tables_for_reload receive the table
- Tests with the same key retype on a SQL Source and a Mongo Source make no drop_tables_for_reload call
- A Community non-key retype makes no drop call
- A test (application or interface) shows the record file exists before the drop call is made (call order on the fakes)

Failure examples:
- The Community flag is read from the Pipeline YAML text rather than the resolved Step Source, so a Branch with a renamed Source misses it (plausible slip)
- The drop is moved before the record write to reuse a helper, breaking the h14 order

#### CLI names the cause and what stage/prod will do (`cli-says-why-and-what-stage-does`, min 8)

For a key-retype acceptance the CLI prints '<table>: reloaded from the Source because its primary key was retyped (<from> -> <to>)' and the record message adds that stage and prod reload the table when they apply the record; pii acceptances print exactly today's text. 10 = exact strings asserted for both causes and for a record-only (covered) case; 8 = both causes asserted.

Pass:
- tests/unit/interface/test_accept_schema_command.py asserts the key-retype note text with the from/to types in the command output
- The same file asserts a pii acceptance still prints '<table>: reloaded from the Source because a pii change was accepted'
- For a key-retype record the output contains a line saying stage and prod reload the table when they apply it, in addition to the existing 'Commit it so stage and prod accept the change on their next run.'
- A non-key retype acceptance prints no reload line

Failure examples:
- _echo_accepted still loops over reloaded_tables with RELOADED_NOTE, so a key retype prints the pii wording (plausible: the AcceptedSchema carries only table names)
- The stage/prod line is printed for every record, including pii-only or dropped-column ones

#### MCP reply carries reloaded tables and notes (`mcp-reply-carries-reloads`, min 8)

AcceptedSchemaReply gains a typed field listing reloaded tables/notes, filled by accepted_schema_reply with the same text the CLI prints, and empty (not missing) when nothing reloads. 10 = both cases asserted plus the TypedDict field declared; 8 = filled case asserted, empty case by inspection.

Pass:
- src/adops/interface/mcp_server.py's class AcceptedSchemaReply declares the new field
- tests/unit/interface/test_mcp_server.py asserts the reply for a Community key retype lists the table and the key-retype note
- The same file asserts a reply with no reload has the field present with an empty list

Failure examples:
- The field is added to the dict but not to the TypedDict, so type checks and the Assistant docs miss it
- The MCP note text differs from the CLI text (hand-built string in mcp_server.py)

#### accept_schema.py stays framework-free (`accept-use-case-stays-pure`, min 8)

The Community decision in accept_schema.py uses the application port type and the phase 1 rule; no dlt, typer or os.environ import enters the application layer. 10 = purity test passes and the rule is reused, not re-implemented; 8 = purity holds with a thin wrapper.

Pass:
- grep -n 'import dlt\|from dlt\|typer' src/adops/application/accept_schema.py returns nothing
- accept_schema.py calls tables_to_reload_for_key_retype from adops.application.key_retype rather than repeating the key match

Failure examples:
- accept_schema.py re-implements the snake_case key match inline, so the CLI and run paths can disagree on camelCase keys

Healer hint: If CLI/MCP wording is wrong, carry per-table notes (with from/to) on AcceptedSchema from apply_schema_acceptance and have both _echo_accepted and accepted_schema_reply print those, instead of formatting RELOADED_NOTE per table.

</details>

### Phase 3 — Test the key retype reload on a real connector

Technical ID: `prove-community-key-retype-reload-and-document` · Schema Change Handling (Community Sources) · cross-cutting · small

**Goal** — A real-connector test retypes the Community manifest's id key from integer to string with a value that cannot convert ('A-9'), applies the accepted change, and shows a green run with the key column now text and the 'A-9' row loaded; the docs say accepting a Community key retype reloads the table and state the known limits.

Result: A green real-connector test in tests/connectors/test_community_sources.py proving an accepted Community id retype from integer to string reloads the table and loads 'A-9', with ADR-0024, both SKILL.md templates and GLOSSARY updated in the same PR.

**Why** — Unit tests use fakes; only the real Airbyte manifest against the local HTTP server proves dlt really creates the key column with the new type after the drop, which is the failure proved on 2026-12-19. The docs must change in the same PR so users and the shipped Assistant Skills describe the new behaviour.

**Changes**
- Add an ids-as-text switch to ShopApi in tests/connectors/community/http_server.py that serves an 'A-9' id, and generalize retype_amount_in_manifest into a helper that retypes any column in the local manifest.
- Add a connector test: stage run, retype id to string, see the halt 'id retyped (bigint -> text)', write and apply the Accepted-Change Record, then a green run where the id column is VARCHAR/text and the 'A-9' row is present, and the next run reports no Breaking Change.
- Update ADR-0024, both adops-breaking-change SKILL.md templates and GLOSSARY (Reload, Variant Column, Primary-Key Retype) to say an accepted Community key retype reloads the table (drop-first, table missing until the next good run if the reload fails) while non-key retypes keep the Variant Column.
- State the known limits in the docs, not fixed: a Project that already accepted a Community key retype before this fix gets no automatic reload; a Branch whose only change is a record file reruns no Step (same as pii records).
- Record the h48 and h50 retype blockers resolved, then open the PR (no release).

**Files / areas**
- `tests/connectors/test_community_sources.py`
- `tests/connectors/community/http_server.py`
- `docs/adr/0024-community-sources-run-as-separate-connector-programs.md`
- `src/adops/templates/demo/.claude/skills/adops-breaking-change/SKILL.md`
- `src/adops/templates/plain/.claude/skills/adops-breaking-change/SKILL.md`
- `GLOSSARY.md`

**How to verify**
- Real connector shows the halt, then a green reload with 'A-9': uv run pytest tests/connectors -k community passes and includes the new test
- Fixture reuse, existing tests unchanged, job within budget: tests/connectors/community/http_server.py has the ids-as-text switch defaulting off
- ADR, both Skills and GLOSSARY say key retype reloads, with limits: grep -n -i 'primary key' docs/adr/0024-community-sources-run-as-separate-connector-programs.md shows the reload rule and the failure consequence

**Done when** — A green real-connector test in tests/connectors/test_community_sources.py proving an accepted Community id retype from integer to string reloads the table and loads 'A-9', with ADR-0024, both SKILL.md templates and GLOSSARY updated in the same PR., and every check under *How to verify* passes its bar.

**Depends on** — Reload Community tables after an accepted key retype, Make the accept command reload retyped key tables

**Guards**
- g2: docs and SKILL.md text use no machine identifiers or .env values; Identifier Guard runs in the pre-commit hook
- g3: the new test uses the existing local manifest and HTTP server, no new dependency, and adds 2-3 stage runs to a job that takes ~3.5 min of its 15 min limit
- g6: both SKILL.md files stay in src/adops/templates/{demo,plain} so the wheel check still finds all six adops-* SKILL.md files
- g10: connector fixtures fail, never skip, without their DSN/setup

<details><summary>Reference — full rubric</summary>

#### Real connector shows the halt, then a green reload with 'A-9' (`real-connector-a9-proof`, min 8)

A test in tests/connectors/test_community_sources.py drives the real manifest against the local HTTP server: first green stage run, id retyped to string with an 'A-9' value halts with the exact Breaking Change text, an Accepted-Change Record is applied, the next run is green with a text id column holding 'A-9', and a further run reports no Breaking Change. 10 = also asserts the key-retype note and no id__v_ column; 8 = halt, green run, column type and 'A-9' row asserted.

Pass:
- uv run pytest tests/connectors -k community passes and includes the new test
- The test asserts the halted Step error contains 'Breaking Change in customers: id retyped (bigint -> text)' (same shape as the existing amount halt)
- After the record, the test asserts column_type('raw_shop','customers','id', STAGE) is VARCHAR/text and a query returns a row with id 'A-9'
- The test asserts no column starting with 'id__v_' exists
- A third run succeeds and its Step notes contain no reload note

Failure examples:
- The test only asserts accepted.succeeded, which would also pass if dlt wrote a variant column (plausible shortcut)
- The 'A-9' value is served before the first run, so the first run fails instead of the retype path being exercised

#### Fixture reuse, existing tests unchanged, job within budget (`fixture-reuse-and-budget`, min 8)

ShopApi gets an ids-as-text switch and the manifest retype helper is generalized so the existing amount test calls the new helper; no new dependency and only 2-3 extra stage runs. 10 = old amount retype test unchanged in assertions and passes via the shared helper; 8 = helper generalized with a thin compatibility wrapper.

Pass:
- tests/connectors/community/http_server.py has the ids-as-text switch defaulting off
- test_community_manifest_type_change_halts_until_an_accepted_change_record still asserts the amount__v_text variant column and passes
- git diff pyproject.toml uv.lock shows no new dependency
- The new test issues at most 4 run(...) calls

Failure examples:
- The new switch defaults on, silently changing ids for every other community test (plausible: class attribute default)
- A second near-copy of retype_amount_in_manifest is added instead of generalizing it

#### ADR, both Skills and GLOSSARY say key retype reloads, with limits (`docs-match-behaviour`, min 8)

ADR-0024, both adops-breaking-change SKILL.md templates and GLOSSARY state that an accepted Community primary-key retype reloads the table drop-first (table missing until the next good run if the reload fails), that non-key retypes keep the <col>__v_<type> Variant Column, and the two known limits. 10 = both SKILL.md files carry identical wording and GLOSSARY defines Primary-Key Retype and Variant Column; 8 = all statements present with minor wording differences between templates.

Pass:
- grep -n -i 'primary key' docs/adr/0024-community-sources-run-as-separate-connector-programs.md shows the reload rule and the failure consequence
- diff of the key-retype paragraph between src/adops/templates/demo and src/adops/templates/plain adops-breaking-change/SKILL.md shows no difference
- GLOSSARY.md has entries for Primary-Key Retype and Variant Column (neither exists today)
- The docs state that a Project which accepted a Community key retype before this fix gets no automatic reload, and that a Branch whose only change is a record file reruns no Step
- No doc says SQL or Mongo key retypes reload

Failure examples:
- Only the demo SKILL.md is updated, so plain scaffolds ship the old guidance (plausible: two copies)
- The ADR says every Community retype reloads, contradicting the Variant Column behaviour for non-key columns

Healer hint: If the real run still ends in 'load failed', check that the pending package from the halted/failed run is aborted and the dlt state dropped before the read; if docs fail, update both SKILL.md templates in the same edit.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| needs: one reload set per Sync Step | present. RunStep._sync (run_pipeline.py:516-593): Community shapes via loaded_shape (531-537), _sql_changes (538), records via _accept_breaking (539), reloaded = self._reloads_for_pii(accepted, snapshots) (547), then heavy.rejudge_reloads (549), _refuse_unapproved (551), _relax_dropped (556), _drop_for_reload (557, 646-653), fresh preflight, sync (571), _save_shapes after success (585). | src/adops/application/run_pipeline.py | Add a fourth cause next to the three pii causes passed to reload_causes (run_pipeline.py:639-644): tables whose accepted changes include RETYPED on the normalized primary key, only when self.source is ResolvedCommunitySource. reload_causes' union drops a table once. |
| needs: reload_causes / ReadKind carry a new cause | present but pii-only. reload_causes(step, cleanup, tightening, redaction) heavy_reads.py:77-95 maps to RELOAD_PII_CLEANUP / RELOAD_PII_TIGHTENING / RELOAD_REDACTION_CHANGE (domain/heavy_read.py:174-182). Community is NOT_JUDGED whatever the kind (heavy_read.py:228-229). | src/adops/application/heavy_reads.py | Add ReadKind RELOAD_KEY_RETYPE and a fourth reload_causes parameter; callers run_pipeline.py:639 and accept_schema.py:101; keep 100% branch coverage. |
| needs: pii cleanup precedent | present. tables_to_reload (pii_cleanup.py:23-33), _has_pii_change (132-148), _caused_by (161-167) match only DROP->DROPPED and HASH->RETYPED-to-text; nothing about primary keys or Source kind. | src/adops/application/pii_cleanup.py | Write the key-retype cause as its own pure function (e.g. tables_to_reload_for_key_retype(step, accepted)), not inside _caused_by; no dlt import (g8). |
| needs: normalized PK name without dlt | present. SyncTable.primary_key is the raw YAML string (domain/pipeline.py:140); Community columns are dlt-normalized (community_feed.py:73-88,108); a dlt-free snake_case exists in domain/document_shape.py:106. | src/adops/domain/document_shape.py | Match change.column == snake_case(table.primary_key) and kind RETYPED; test a camelCase key (customerId). |
| needs: drop-first reset clears a pending package | present. pii_reset.reset_table (17-32) aborts pending packages (ABORTED_FOR_RELOAD), then pipeline_drop(resources=[table]); DltSync.drop_tables_for_reload (dlt_sync.py:413-424) runs it under _guarded with failure text 'reloading it for a pii change failed'. Without a reload, a package left by a failed 'A-9' run is replayed by _finish_pending_load (841-866) and fails again. | src/adops/infrastructure/pii_reset.py | No new infrastructure for the drop; add a unit test that the failed key-retype package is aborted by the reload, not replayed; make the drop failure / abort texts cause-neutral. |
| conflict: reload notes say 'pii change' | RELOADED_NOTE (pii_cleanup.py:20) used by run_pipeline.py:653 and CLI accept_schema_command.py:20,200-201; volume-Check skip text 'a pii change reloads this table' (run_pipeline.py:673-679); ABORTED_FOR_RELOAD (pii_reset.py:11-14); drop failure text (dlt_sync.py:420). | src/adops/application/pii_cleanup.py | Pick each note by the table's cause, e.g. '{table}: reloaded from the Source because its primary key was retyped (<from> -> <to>)'; pass the cause map to _drop_for_reload and _volume_check; infrastructure texts become cause-neutral. |
| needs: dev/Branch accept-schema drops at accept time | present. FoundSchemaChanges.reload_causes (accept_schema.py:99-106) uses reload_causes; apply_schema_acceptance (244-276): refuse_heavy_reloads, relax_dropped_columns, sync.drop_tables_for_reload (262), snapshot save. find_schema_changes knows the source type (163) but FoundSchemaChanges does not keep whether it is Community. | src/adops/application/accept_schema.py | Add a Community flag (or key_retype_tables) to FoundSchemaChanges set in find_schema_changes, feed the key-retype cause; SQL/Mongo key retypes do not reload. h14 order unchanged (CLI writes the record before apply). |
| needs: Community load gives the key the new type once dropped | present. CountedRead.resource (community_feed.py:112-141) gets loaded_types from _loaded_types (dlt_sync.py:678); _variants never varies the key (184); after reset_table drops table+schema, dlt creates the key with the hinted type; write_disposition replace. | src/adops/infrastructure/community_feed.py | No community_feed change; test_a_retyped_primary_key_keeps_its_column_and_new_type_hint (test_community_feed.py:252) stays valid. |
| needs: snapshot stores the new PK type after reload | present. Community snapshot shape comes from source_facts (run_pipeline.py:531-537), saved after success (768-787, 585). Same today without reload, which hides the bug: snapshot says text while the column stays BIGINT. | src/adops/application/run_pipeline.py | No snapshot change. Known limit: a Project that already accepted a Community key retype before the fix has a snapshot with the new type, so no reload fires; remedy is a manual reload — state in docs. |
| needs: a stage deploy with only a new record runs the Step | present for stage/prod: plan_deploy (domain/deploy_rerun.py:78-96) returns full() when unseen_record_ids non-empty. Branch: Step Fingerprints exclude records (branch_environment.py:122-144), so a Branch whose only change is a record reruns no Step — same as pii records today. | src/adops/domain/deploy_rerun.py | Stage/prod need no work; Branch is an existing limit, documented, not widened here. |
| needs: accept-schema CLI/MCP mention reloads | partly present. CLI _echo_accepted (accept_schema_command.py:189-203) prints RELOADED_NOTE per reloaded table; _echo_record (205+) says nothing about a reload. MCP AcceptedSchemaReply (mcp_server.py:212-221) / accepted_schema_reply (878-890) have no reloaded_tables or notes field. | src/adops/interface/mcp_server.py | CLI: cause-aware note. MCP: add a reloaded-tables/notes field to the reply and its tests; optionally the record message says stage/prod reload the table when applying it. |
| needs: connector fixture can retype 'id' with a non-convertible value | present with small additions. manifest.yaml:47-48 id integer, primary_key [id] 12-13; retype_amount_in_manifest (test_community_sources.py:182-187); ShopApi (community/http_server.py:33-45) has amount_as_text and duplicate_id but no string-id switch; pattern test at 293-324; reload precedent test at 492+. | tests/connectors/test_community_sources.py | Add an ids-as-text switch to ShopApi ('A-9'), generalize the retype helper to any column; test: stage run, retype id to string, halt 'id retyped (bigint -> text)', record, green run with id VARCHAR and the 'A-9' row. |
| guard g3: connector-community CI | CI run 50448246163 connector-community took ~3m23s vs timeout-minutes 15 (ci.yml:193-204). | .github/workflows/ci.yml | One more manifest test (2-3 stage runs) fits; no new dependency. |
| guard g8: purity | application/domain cannot import dlt (test_application_purity.py); the dlt normalizer (community_feed.py:41) is infrastructure-only. | src/adops/application/pii_cleanup.py | Use domain snake_case; Source-kind check via isinstance(ResolvedCommunitySource) (application/ports.py:81). |
| guard g1: 100% branch coverage | Every new branch needs a unit test: Community vs SQL/Mongo, key vs non-key, retype vs drop, cause wording, MCP field, accept-schema flag. Tests exist in test_run_pipeline.py (community_source 1307, planned_community_step 1317), test_pii_cleanup.py, test_accept_schema.py. | tests/unit/application/test_run_pipeline.py | Unit tests in the same phase as each slice; no pragma: no cover (g9). |
| needs: docs describing Community retype handling | present. ADR-0024 lines 34, 42; adops-breaking-change SKILL.md in src/adops/templates/{demo,plain}/.claude/skills/ (line 28; both ship in the wheel, g6); GLOSSARY.md:102. | docs/adr/0024-community-sources-run-as-separate-connector-programs.md | Docs slice updates ADR-0024, both SKILL.md templates and GLOSSARY Reload / Variant Column; no machine identifiers (g2). |
| conflict: SQL and Mongo key retypes (report only) | Mongo _variants (mongo_feed.py:256-263) varies any retyped loaded column incl. _id; SQL _resource (dlt_sync.py:937-955) relies on dlt schema evolution, likely a dlt variant. No explicit PK rule in either. | src/adops/infrastructure/mongo_feed.py | Out of scope; gate the new cause on Community only; optional follow-up blocker. |

## Repo guards this plan works under

| Guard | Enforces | Phases |
|---|---|---|
| g1 | ruff check, Identifier Guard, pytest tests/unit with branch coverage fail_under = 100 (ADOPS_TEST_POSTGRES_DSN set) | 1, 2 |
| g2 | no machine identifiers or .env values in staged .md, docs/*.json, site text | 3 |
| g3 | real Community connector tests (source-faker 7.2.4, airbyte-cdk manifest vs local HTTP server) pass within timeout-minutes 15 | 3 |
| g4 | MySQL/MariaDB, SQL Server, MongoDB connector tests pass within 15 min each | — |
| g5 | Docker e2e tests pass within timeout-minutes 30 | — |
| g6 | wheel contains every template file incl. six adops-* SKILL.md | 3 |
| g7 | ruff E,F,W,I,B,UP, line-length 100 | 1, 2 |
| g8 | domain/application import no framework (dlt, dagster, typer, os.environ); test_application_purity.py | 1, 2 |
| g9 | no pragma: no cover except TYPE_CHECKING | 1, 2 |
| g10 | Postgres/connector fixtures fail, never skip, without DSN | 1, 2, 3 |

## Out of Scope
- Refusing or only re-wording the error: user chose a reload (2026-12-19).
- Non-key Community retypes: keep the variant column (h48).
- Primary-key retypes on SQL or Mongo Sources: blockers and the proved failure are Community only.
- Community Incremental / merge-by-key loads: still refused; this only clears the blocker gating MAP #53.
- heavy: approval or heavy notes for Community reloads (h50: NOT_JUDGED).
- Changing the sanitized 'load failed' text or dlt logger silencing (h3).
- Changing CommunityFeed.preflight / DltSync._guarded error mapping (h48).
- A release / PyPI publish: its own short horizon.
- Automatic reload for Projects that accepted a Community key retype before this fix: YAGNI, documented known limit with a manual reload remedy
- Branch reruns when only a record file changed (Step Fingerprints exclude records): existing limit shared with pii records, documented not widened

## Success Criteria
- (1) An application-layer unit test shows an accepted Breaking Change '<pk> retyped (<from> -> <to>)' on a Community table puts that table in the reload set, whether accepted by hand in dev/Branch or applied from a record in stage/prod/Branch; non-key retypes still go to the <col>__v_<type> variant column and never reload. (2) The reload uses the existing drop-first path (pii_reset: pending package cleanup + drop of table and dlt state), then the same full read; no heavy: approval, no heavy note. (3) After the reload the key column has the new type, a value that could not convert before (e.g. 'A-9' after a BIGINT key) loads, and the snapshot records the new type so the next run sees no Breaking Change. (4) A real-connector test in tests/connectors/test_community_sources.py retypes the key in the local manifest from integer to string with a non-convertible value, applies the accepted change, and shows a green run with the new key type (before the fix this failed with 'load failed', proved 2026-12-19). (5) accept-schema CLI and MCP replies, ADR-0024, the adops-breaking-change SKILL.md template and GLOSSARY say accepting a Community key retype reloads the table. (6) Repo gates pass incl. 100% branch coverage; connector-community CI green; the h48 and h50 retype blockers recorded resolved.
- Reload Community tables after an accepted key retype: A run that applies an accepted Community primary-key retype reloads that table (drop table + dlt state, full read) with a cause-specific Step note, proved by unit tests in tests/unit/application/test_run_pipeline.py, with 100% branch coverage kept.
- Make the accept command reload retyped key tables: accept-schema in dev/Branch reloads a Community table on an accepted primary-key retype and its CLI output and MCP reply name the reload, proved by unit tests in tests/unit/application/test_accept_schema.py and the interface tests, with 100% branch coverage kept.
- Test the key retype reload on a real connector: A green real-connector test in tests/connectors/test_community_sources.py proving an accepted Community id retype from integer to string reloads the table and loads 'A-9', with ADR-0024, both SKILL.md templates and GLOSSARY updated in the same PR.

## Candid Review

Verdict: **Go**. Biggest worry: `reload_causes` keeps only the first cause per table and a cause carries no from/to types, so the key-retype note needs the matched change passed separately, and a table with both a pii change and a key retype must show both notes. Folded into Phase 1 before the preview. Size checks: none apply (no new volume path; Community tables are already Full Refresh, so the reload costs only the drop).

## Alignment Preview

Two concerns raised and fixed before the preview: the note-types gap above, and Phase 1 naming one home for the rule (`src/adops/application/key_retype.py`). The user accepted the first preview.

## Quality Gate

Lite path, one pass. Critic: pass, 0 blockers, 0 majors, 11 minor. Three minors were fixed by hand: generated filler bullets removed, duplicate out-of-scope entries merged, and a change added giving `RELOAD_KEY_RETYPE` its text in the ReadKind description map. Accepted debt: Phase 1 lists 13 files (5 are tests or forced callers); updating the MAP #52 wording is left to closure. No verification call was needed. Citations: all 12 confirmed. Candidates: 3 added, 3 ruled out.

## Cost

Agent calls: 7 (memory brief, analysis, discovery, decomposition, candid review, rubrics, critic), against a budget of 7–9.

## Full analysis

Domain shape: **business**: About DataOps rules: what accepting a Breaking Change on a Source's primary key means, how accepted-change records apply per Environment, and when a table is reloaded.

| Term | Meaning |
|---|---|
| Community Source | Source read by an exact-pinned Airbyte connector; tables are always Full Refresh. |
| Primary-Key Retype | Breaking Change '<pk> retyped (<from> -> <to>)' on a table's key; key keeps its column; once accepted the table reloads. |
| Breaking Change | Dropped or retyped column vs the saved snapshot (loaded shape after pii); halts the Step until accepted. |
| Accepted-Change Record | Committed file of accepted changes for one table; written in dev/Branch, applied unattended in stage/prod/Branch. |
| accept-schema | dev/Branch command (CLI and MCP) that accepts a Breaking Change by hand. |
| Reload | Drop-first rebuild: clear pending package, drop table + dlt state, then full read. |
| Variant Column | <col>__v_<type> column for accepted non-key Community retypes; never for the key. |
| Loaded Shape | Warehouse column types after this Environment's pii treatment; basis for Breaking Change decisions. |

Assumptions:
- Every accepted Community primary-key retype reloads, whether or not the old values would convert: the dlt type hint never takes effect on an existing column (experiment 2026-12-19).
- Reload = the same drop-first mechanism pii reloads use (infrastructure/pii_reset.py, driven from run_pipeline's reload set like _reloads_for_pii/_drop_for_reload); no second reload mechanism.
- The h48 decision 'a retyped primary key keeps its column (new type hint, no variant)' stands; the reload makes the hint take effect.
- Community tables have a single primary_key string; composite keys are not a case.
- The sanitized h3 'load failed' message stays unchanged for real load failures.
- In dev, accept-schema still plans and writes the record before changing anything (h14); the drop happens where the pii precedent does it; refuse before delete/record.
- confirmed: a failed reload leaves the table missing until the next good run (user choice 2026-12-19, same as h50 pii reloads).
- confirmed: stage/prod/Branch reload unattended when the record is applied, no heavy: approval (user choice 2026-12-19).

Risks:
- MAP #52 said 'refuses or explains'; the user chose a reload. MAP wording should be updated at closure.
- PK detection must use the normalized key name (NAMING.normalize_identifier) and loaded_shape after pii treatment (h50), not raw YAML/stream names.
- A key retype and a pii change on the same table in one run must drop the table once (union of reload sets).
- Unattended drop-first in stage/prod: a failed full read after the drop must show as a clear failed Step.
- A pending dlt load package from the earlier failed run must be cleared before the drop, or the reload replays it; needs a test for the retype case.
- The reload must not be skipped by Step Fingerprint / changed-only deploy logic in stage.
- connector-community job must stay within its 15 min limit and use the existing local manifest/HTTP server, no new dependency.

