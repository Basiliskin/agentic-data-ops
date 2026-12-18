# Horizon 50 — Personal-data protection for Community tables

## 🎯 What are we trying to achieve?

Community Sources (Sources read by a version-pinned Airbyte connector that adops runs in isolation) get the same personal-data protection SQL and Mongo Sources already have. A Pipeline can mark a Community column `pii: drop`, `hash`, `keep` or `redact`, and adops applies it to every row before anything is written to the Warehouse. Changing a column's pii setting reloads the table, and Community runs warn about columns that look like personal data but have no pii setting. The work ends with a draft PR, not a release.

## 🧠 Why does this change need to happen?

Horizon 48 added Community Sources but left this out: `adops validate` refuses `pii:` on Community tables, and the Community load path (`DltSync._sync_community`) writes every value as it arrives. So the one Source kind that reaches arbitrary SaaS APIs is the one with no protection before load. Almost everything else needed — the PII Plan, salted hashing, Redaction Rules, reload on pii change, the Step Fingerprint, the Branch re-sync of keep columns — already works for any Source kind; only the Community row stream and one validate rule ignore it.

**At a glance**

- Phases: 4
- Complexity: Medium — mostly wiring existing pieces into one load path, plus one subtle type rule
- Main risk: a hashed number column, or a `keep` column hashed to text outside stage/prod, gets sent to a variant column on the next run unless the variant check uses the treated type
- Testing focus: no raw value reaches the Warehouse; the variant check uses the treated type; reloads are drop-first and need no approval; warnings never fail a run; the connector job stays inside 15 minutes

## Order of work

```
Phase 1 — Apply pii treatments to Community rows before load
        ↓  (validate may only accept pii: once the load path enforces it)
Phase 2 — Allow pii: on Community tables in validate
        ↓  (the warnings plug into the record loop phase 1 settles)
Phase 3 — Warn about unmarked personal data in Community runs
        ↓  (the real-connector proof needs every piece in place)
Phase 4 — Test Community pii on real connectors and docs
```

```mermaid
graph TD
  P0["Apply pii treatments to Community rows before load (treat-community-rows-before-load)"]
  P1["Allow pii: on Community tables in validate (accept-pii-on-community-tables)"]
  P2["Warn about unmarked personal data in Community runs (warn-unmarked-pii-in-community-runs)"]
  P3["Test Community pii on real connectors and docs (prove-community-pii-on-real-connectors)"]
  P0 --> P1
  P0 --> P2
  P1 --> P3
  P2 --> P3
```

### Phase 1 — Apply pii treatments to Community rows before load

Technical ID: `treat-community-rows-before-load` · Community Sync load · infrastructure · medium blast radius

**Goal** — Every record a Community connector yields has its pii: treatment (drop, salted hash, redact, keep-or-hash by Environment) applied in the adops process before dlt writes any row, the loaded column types follow the treated values, and the Variant Column decision compares against the type after pii so a hashed number column never lands in <col>__v_<type>. Done looks like: Unit tests on DuckDB and Postgres show a Community Sync loads dropped, hashed, redacted and Environment-correct keep columns with no raw value written, no all-NULL dropped column, no variant column for a hash-driven type change, and the Step's pii marker on the pending package.

**Why** — Community Source tables (tables read by an isolated Airbyte connector program) load raw values today because their load path ignores the per-run PII Plan that SQL and Mongo tables already use. Treatment has to happen before the write, and the check that sends a changed Source type into a side 'variant' column must know that hash turns a number into text, otherwise the second run after a hash would split the column. Users cannot reach this code yet (validate still refuses pii: on Community tables), so it can land safely before the switch is turned on.

**Changes**

- In DltSync._sync_community build the same per-table _TablePii (treatments, salt, marker) the SQL path builds and pass it to CommunityFeed/CountedRead; keep DltSync to pass-through only (dlt_sync.py is ~1167 lines) and put per-record work in community_feed.py, reusing pii_rows.apply_row / text_hints / dropped
- Match pii: keys against the dlt-normalized column name of each raw Airbyte property (e.g. firstName matches a first_name entry) and treat the raw key before any rename; pin this naming rule with a camelCase unit test
- Remove drop columns from both the record and the column hints built from the catalog (a hint alone creates an all-NULL column), and override hash column hints to text with text_hints
- Change _variants to compare the loaded type with the catalog type after pii (text for hash, absent for drop), the same rule loaded_shape uses; apply pii keyed by the original name before the variant rename; unit-test that a hashed number column makes no variant on a later run while an accepted Source retype of an unmarked column still makes one
- Pass self._marker(step) into _load_stream instead of the constant NO_PII so a pending package extracted under another pii plan is aborted, not replayed; test with a pending NO_PII package before a pii-bearing run
- Unit-test that a Redaction Rule time-out inside a Community load fails the Sync naming the rule, never the value, and that keep hashes outside stage/prod; pin that an Airbyte int hashes like the SQL str(int) value
- The variant-column check compares the loaded type against the type after THIS Environment's resolved treatments (loaded_shape, pii.py:187-199), not the YAML pii: value, so a keep number column hashed to text in dev never goes to a variant column (unit test with a keep number column in dev). Fix the record-loop order in CountedRead._read: sample (an empty hook phase 2 fills), then treat by normalized name, then the variant rename.
- Pass per-table pii treatments + salt (PII Plan) through src/adops/infrastructure/dlt_sync.py, which drops it today.
- Pass per-table pii treatments + salt (PII Plan) through src/adops/infrastructure/community_feed.py, which drops it today.
- Pass Step pii marker through src/adops/infrastructure/dlt_sync.py, which drops it today.

**Files / areas**

- `src/adops/infrastructure/community_feed.py`
- `src/adops/infrastructure/dlt_sync.py`
- `tests/unit/infrastructure/test_community_feed.py`
- `tests/unit/infrastructure/test_dlt_sync_community.py`
- `tests/unit/infrastructure/community_fakes.py`

**How to verify**

- **No raw value of a treated column is loaded** — A unit test in tests/unit/infrastructure/test_dlt_sync_community.py loads a fake stream with drop, hash, redact and keep columns into DuckDB and asserts the dropped column is not in the loaded table's column list (information_schema / dlt schema), not merely NULL
- **Variant Column decision compares against the type after this Environment's pii** — A unit test runs two Community syncs of a number column marked hash: and asserts the second run creates no column ending in __v_bigint / __v_double
- **Pending dlt package is judged by the Step's pii marker** — grep shows no NO_PII argument left in _load_stream in src/adops/infrastructure/dlt_sync.py
- **Redaction time-out fails the Sync naming the rule, never the value** — A unit test feeds a Community record whose value makes a rule exceed its time limit and asserts the Sync fails with text naming the rule
- **Per-record pii work lives in community_feed, DltSync stays pass-through** — src/adops/infrastructure/dlt_sync.py grows by no more than ~25 lines in _sync_community/_load_stream (git diff --stat)

**Done when** — Unit tests on DuckDB and Postgres show a Community Sync loads dropped, hashed, redacted and Environment-correct keep columns with no raw value written, no all-NULL dropped column, no variant column for a hash-driven type change, and the Step's pii marker on the pending package., and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g1: adds unit tests in test_community_feed.py and test_dlt_sync_community.py (DuckDB + Postgres via ADOPS_TEST_POSTGRES_DSN) so src/adops stays at 100% line+branch coverage
- g2: ruff check passes on edited modules
- g11: new tests use no pytest marker other than the registered e2e marker

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| no-raw-value-reaches-warehouse | After a Community Sync, every column with pii: drop is absent from the loaded table (no all-NULL column), every hash column holds only salted HMAC hex text, every redact column holds the redacted text, and a keep column is raw only in stage/prod. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar. | A unit test in tests/unit/infrastructure/test_dlt_sync_community.py loads a fake stream with drop, hash, redact and keep columns into DuckDB and asserts the dropped column is not in the loaded table's column list (information_schema / dlt schema), not merely NULL<br>The same test asserts the hashed column's loaded type is text and its values equal pii_rows hashing of the raw value with the run's salt; an Airbyte integer value hashes to the same text as the SQL path's str(int) value<br>A test runs the keep column in a dev Environment and asserts the loaded value is hashed, and in stage/prod asserts it is raw<br>The same load case also passes against Postgres when ADOPS_TEST_POSTGRES_DSN is set<br>To score 10: a camelCase raw property (firstName) is treated by a first_name pii: entry, pinned by a test | The record value is removed but the catalog column hint is kept, so the warehouse gets an all-NULL first_name column<br>pii: keys are matched against raw Airbyte property names, so firstName escapes a first_name: hash entry and loads raw<br>keep is treated as always-raw because the test only runs in stage | 8 |
| variant-decision-uses-treated-type | _variants in community_feed.py decides a <col>__v_<type> rename by comparing the loaded type with the catalog type after the Environment's resolved treatments (text for hash and dev keep, absent for drop); treatment is applied by the original name before the rename. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar. | A unit test runs two Community syncs of a number column marked hash: and asserts the second run creates no column ending in __v_bigint / __v_double<br>A unit test runs a keep number column twice in dev and asserts no variant column appears<br>The existing accepted-retype test (an unmarked number column changed to string makes amount__v_text) still passes unchanged<br>To score 10: a test shows a hash column whose catalog type also changed still lands hashed in the base column, never in a variant column with raw values | _variants compares against YAML pii: value, so a keep column in dev (hashed to text) is sent to a variant column on the next run<br>Treatment runs after the variant rename and keys miss the renamed name, so variant rows load unhashed | 8 |
| pending-package-uses-step-marker | _load_stream receives the Step's pii marker (from DltSync._marker) instead of the constant NO_PII in both _finish_pending_load and _save_marker, so a package extracted under another pii plan is aborted and not replayed. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar. | grep shows no NO_PII argument left in _load_stream in src/adops/infrastructure/dlt_sync.py<br>A unit test leaves a pending package extracted with NO_PII, then runs a Community sync with a hash: column and asserts the package is aborted (the aborted note is returned) and no raw value from it lands<br>A test asserts a pending package with the SAME marker is still replayed (not needlessly dropped) | The marker is passed to _save_marker but _finish_pending_load still gets NO_PII, so an old raw package is replayed<br>Only the abort path is tested; the same-marker replay case silently breaks | 8 |
| rule-timeout-and-errors-hide-values | A Redaction Rule time-out raised while dlt extracts Community records surfaces as a Sync failure whose message names the rule and table and contains no row value. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar. | A unit test feeds a Community record whose value makes a rule exceed its time limit and asserts the Sync fails with text naming the rule<br>The same test asserts the raw value string does not appear in the error message, notes, or Run Log output captured by the test<br>To score 10: the test also asserts no rows of that table were committed to the warehouse | The RuleTimedOut is wrapped by dlt's extract error and reported as a generic 'load failed' with dlt's message quoting the record<br>The error is caught and the row is loaded unredacted | 8 |
| feed-owns-record-work | Record-level sample/treat/rename logic sits in community_feed.py (CountedRead) reusing pii_rows helpers; DltSync._sync_community only builds the per-table _TablePii and passes it through, and no domain module gains an import of dlt or infrastructure. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar. | src/adops/infrastructure/dlt_sync.py grows by no more than ~25 lines in _sync_community/_load_stream (git diff --stat)<br>CountedRead._read applies treatment through pii_rows.apply_row / text_hints rather than a re-implemented hashing or redaction function (grep for hmac / re.compile in community_feed.py finds none)<br>grep -rn 'import dlt\\|adops.infrastructure' src/adops/domain finds no new hits<br>CountedRead._read order is: sample hook, then treat by normalized name, then variant rename, visible in one loop | A second copy of the hash function is written in community_feed.py, drifting from the SQL salt handling<br>Per-record treatment loop is added inside dlt_sync.py, making the 1167-line file bigger | 8 |

Healer hint: If the hashed-number test makes a variant column on the second run, pass the Environment-resolved treatments into _variants and compare with loaded_shape's types, applying pii by the original name before renaming.

</details>

### Phase 2 — Allow pii: on Community tables in validate

Technical ID: `accept-pii-on-community-tables` · Pipeline validation and pii rules · cross-cutting · small blast radius

**Goal** — adops validate accepts all four pii: forms on Community tables (unknown rule names and pii: on the primary key still refused, dotted child.column keys newly refused), and unit tests prove the existing run machinery then reloads, fingerprints, re-syncs Branches and skips heavy approval for those tables. Done looks like: adops validate accepts pii: on Community tables (refusing primary-key and dotted keys), with unit tests proving reload-on-pii-change, the hash-on-number Breaking Change, no heavy approval, fingerprint and Branch keep re-sync for Community Steps.

**Why** — This is the switch that lets users protect personal data in Community tables; it is one small slice across layers: a one-rule domain change plus tests that pin how existing application code (reload on pii change, Step Fingerprint, Branch re-sync, accept-schema, heavy-read judging) already treats Community tables. No new application code is expected, but each user-chosen behaviour (reload instead of a variant column, drop-first, no heavy: approval) needs a test so it cannot silently regress.

**Changes**

- In _community_table_problems remove only the 'pii: is not supported on Community Source tables yet' refusal; keep Incremental, cursor, heavy: and Mongo document-setting refusals
- Refuse dotted (child.column) pii: keys on Community tables, since the early `continue` skips the SQL dotted-key refusal; update the refusal assertion at test_pipeline.py:887-888 and add a dotted-key test
- Test that a pii: change on a Community table reloads it drop-first with RELOADED_NOTE (tightening and redaction change reload with no record; loosening never reloads; a NULL pii_json snapshot followed by a new pii: entry counts as tightening)
- Test that hash: on a loaded number column of a Community table halts as a Breaking Change until a record is accepted (run and accept-schema), then reloads instead of making a variant column
- Test that a Community pii reload stays NOT_JUDGED (not refused, not unapproved, no Heavy Read Slot, no Staging Copy, no heavy note added), that a pii: edit changes only that Step's fingerprint, and that a Branch run re-syncs a Community Step with a keep column
- Add a validate test pinning the likely-PII name warning on a Community Source (already produced by _likely_pii_warnings)

**Files / areas**

- `src/adops/domain/pipeline.py`
- `tests/unit/domain/test_pipeline.py`
- `tests/unit/application/test_run_pipeline.py`
- `tests/unit/application/test_accept_schema.py`
- `tests/unit/domain/test_heavy_read.py`
- `tests/unit/interface/test_validate_command.py`

**How to verify**

- **validate accepts pii: on Community tables but still refuses PK and dotted keys** — grep for 'pii: is not supported on Community Source tables yet' in src/adops finds no hit
- **A pii change reloads a Community table drop-first** — tests/unit/application/test_run_pipeline.py has a Community-Step test where adding hash: to a text column calls drop_tables_for_reload before the sync and the Step notes contain '<table>: reloaded from the Source because a pii change was accepted'
- **A Community pii reload needs no heavy: approval** — tests/unit/domain/test_heavy_read.py has a test where HeavyFacts(not_judged=True) with a pii reload cause yields HeavyOutcome.NOT_JUDGED
- **pii edits change only that Step's fingerprint and Branches re-sync keep tables** — A unit test computes fingerprints for two Steps, edits pii: on the Community one, and asserts only its fingerprint changed
- **The rule change stays in the domain layer** — git diff --stat shows src/adops changes only in src/adops/domain/pipeline.py

**Done when** — adops validate accepts pii: on Community tables (refusing primary-key and dotted keys), with unit tests proving reload-on-pii-change, the hash-on-number Breaking Change, no heavy approval, fingerprint and Branch keep re-sync for Community Steps., and every check under *How to verify* passes its bar.

**Depends on** — Apply pii treatments to Community rows before load

**Guards**

- g1: rule change in domain/pipeline.py covered by test_pipeline.py; regression tests keep 100% line+branch coverage
- g2: ruff check passes
- g11: new tests use no pytest marker other than the registered e2e marker

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| validate-rules-exact | _community_table_problems no longer refuses pii:, still refuses mode incremental, cursor, heavy:, Mongo document settings and skipping cursor_field_present; pii on the primary key and dotted child.column keys are refused on Community tables. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar. | grep for 'pii: is not supported on Community Source tables yet' in src/adops finds no hit<br>tests/unit/domain/test_pipeline.py has a test where a Community table with each of drop, hash, keep and {redact: [email]} validates with no problem<br>A test where a Community table has pii key 'child.column' gets a problem at path ('tables', index, 'pii', 'child.column') or equivalent and the run is refused<br>A test where pii: is set on the Community table's primary key is still refused<br>To score 10: a test with an unknown rule name in redact: on a Community table is refused with the existing unknown-rule message | The whole pii branch is deleted and the dotted-key refusal is never added because the early `continue` skips the SQL check<br>The test at test_pipeline.py:887-888 is just deleted rather than replaced by a positive test | 8 |
| reload-not-variant | Application tests show a Community Step whose pii tightens or whose redaction changes reloads drop-first with RELOADED_NOTE and no record; loosening never reloads; hash: on a loaded number column halts as a Breaking Change until a record is accepted, then reloads. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar. | tests/unit/application/test_run_pipeline.py has a Community-Step test where adding hash: to a text column calls drop_tables_for_reload before the sync and the Step notes contain '<table>: reloaded from the Source because a pii change was accepted'<br>A test where a column goes hash -> keep (loosening) asserts drop_tables_for_reload is not called<br>A test with a NULL pii_json snapshot followed by a new pii: entry asserts it reloads (tightening)<br>Tests in test_run_pipeline.py and test_accept_schema.py show hash: on a bigint Community column halts with a Breaking Change, and after an accepted record reloads<br>To score 10: a test asserts the drop happens before the read (call order on the fake Sync) | Tests only use a SQL Source fake, so nothing proves the Community Step takes the same path<br>The NULL pii_json case of old Community snapshots is not covered and silently loads hashed values beside old raw ones | 8 |
| no-heavy-approval | judge_heavy_read for a Community table with a RELOAD_PII_* cause returns NOT_JUDGED: not refused, not unapproved, no Heavy Read Slot, no Staging Copy, no heavy note. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar. | tests/unit/domain/test_heavy_read.py has a test where HeavyFacts(not_judged=True) with a pii reload cause yields HeavyOutcome.NOT_JUDGED<br>An application test asserts the Community pii reload produces no heavy-read note, no slot acquisition and no staged load in the fake Sync<br>accept-schema on such a table is not refused as an unapproved heavy reload (test_accept_schema.py) | Test only checks the outcome enum, while accept-schema's _refused_reloads still refuses the Community reload<br>A size-unknown heavy note is added to the run output | 8 |
| fingerprint-and-branch | A pii: edit on a Community table changes that Step's Step Fingerprint and no other Step's; a Branch run re-syncs a Community Step that has a keep column. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar. | A unit test computes fingerprints for two Steps, edits pii: on the Community one, and asserts only its fingerprint changed<br>A unit test runs a Branch with a Community Step containing a keep column and asserts that Step is re-synced rather than copied | The fingerprint test edits a SQL Step so it says nothing about Community<br>The Branch test uses a hash column, which never triggers re-sync, so keep is not tested | 8 |
| domain-layer-only | The only production edit is in src/adops/domain/pipeline.py; it imports nothing from application, infrastructure or interface, and validate's likely-PII warning is pinned by a test, not new code. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar. | git diff --stat shows src/adops changes only in src/adops/domain/pipeline.py<br>grep 'from adops.(application\|infrastructure\|interface)' in src/adops/domain/pipeline.py finds no new hit<br>tests/unit/interface/test_validate_command.py has a test where a Community table with an unmarked 'email' column produces the likely-PII warning | New Community-specific branching is added to run_pipeline.py to force a reload, duplicating pii_cleanup logic | 8 |

Healer hint: If the dotted-key test fails, add the PIN_TABLE_SEPARATOR pii-key refusal inside _community_table_problems, since the Community branch `continue`s before the SQL refusal runs.

</details>

### Phase 3 — Warn about unmarked personal data in Community runs

Technical ID: `warn-unmarked-pii-in-community-runs` · Community Sync load · infrastructure · small blast radius

**Goal** — Each Community Sync run reports the likely-PII name note for unmarked columns and a counts-only Sampled PII Warning from the first 1,000 rows of unmarked str columns, sampled from the records already flowing to dlt, never failing the run and never reading the Source again. Done looks like: Unit tests show a Community Sync run carries the likely-PII run note and a counts-only Sampled PII Warning for unmarked str columns, with no extra Source read and an unchanged run outcome.

**Why** — SQL and Mongo runs warn when a column looks like personal data but has no pii: entry, either by its name or by matching built-in patterns (like e-mail addresses) in a sample of its values; Community runs are silent today because their stream facts say pii is unsupported and their load collects no sample. Without these notes a user adding a Community Source gets no hint that raw personal data is landing.

**Changes**

- Set pii_supported=True in CommunityFeed.stream_facts (NOT_IN_CATALOG may stay False) and update the assertions at test_community_feed.py:69, 92, 108
- Create one PiiSampleCounter per Community table with the existing sample_counter factory and feed each record, keyed by normalized column names, before pii treatment inside CountedRead._read (same order as the SQL _resource)
- Return the counters' results as SyncResult.sampled_pii from _sync_community so the existing application note builder reports them
- Unit-test that the primary key and covered columns are never sampled, only the first 1,000 rows count, and a run with matches still succeeds
- Pass sampled_pii through src/adops/infrastructure/community_feed.py, which drops it today.
- Pass sampled_pii through src/adops/infrastructure/dlt_sync.py, which drops it today.
- Pass pii_supported through src/adops/infrastructure/community_feed.py, which drops it today.

**Files / areas**

- `src/adops/infrastructure/community_feed.py`
- `src/adops/infrastructure/dlt_sync.py`
- `tests/unit/infrastructure/test_community_feed.py`
- `tests/unit/infrastructure/test_dlt_sync_community.py`

**How to verify**

- **Community runs carry the likely-PII name note** — test_community_feed.py asserts stream_facts(...).pii_supported is True (replacing the three False asserts)
- **Sampled PII Warning counts only the first 1,000 rows of unmarked columns** — A unit test streams 1,200 records with an email value in an unmarked column and asserts the reported count is at most 1,000
- **Warning never fails the run and never reads the Source again** — A unit test with matches asserts the run status is success and rows_loaded equals the record count
- **Sampling wiring stays in infrastructure and reuses application notes** — git diff --stat shows no edits to src/adops/application or src/adops/domain

**Done when** — Unit tests show a Community Sync run carries the likely-PII run note and a counts-only Sampled PII Warning for unmarked str columns, with no extra Source read and an unchanged run outcome., and every check under *How to verify* passes its bar.

**Depends on** — Apply pii treatments to Community rows before load

**Guards**

- g1: unit tests in test_community_feed.py and test_dlt_sync_community.py keep 100% line+branch coverage
- g2: ruff check passes
- g11: new tests use no pytest marker other than the registered e2e marker

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| run-note-present | CommunityFeed.stream_facts returns pii_supported=True so a Community Sync run with an unmarked email-like column gets the 'Columns that look like personal data have no pii: setting' note; NOT_IN_CATALOG may stay False. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar. | test_community_feed.py asserts stream_facts(...).pii_supported is True (replacing the three False asserts)<br>An application or DltSync-level test with a Community Step whose stream has 'email' and no pii: shows a Step note starting 'Columns that look like personal data have no pii: setting'<br>A column covered by pii: is not named in that note | NOT_IN_CATALOG is also flipped to True, so a missing stream produces a likely-PII note on columns that do not exist | 8 |
| sample-counts-only-first-1000 | A PiiSampleCounter per Community table, built by sample_counter, sees each record before treatment, keyed by dlt-normalized column names; only the first 1,000 rows count; primary key and pii-covered columns are never sampled; results return as SyncResult.sampled_pii. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar. | A unit test streams 1,200 records with an email value in an unmarked column and asserts the reported count is at most 1,000<br>A test with emails in the primary key and in a hash: column asserts neither appears in sampled_pii<br>A test asserts the counter keys use normalized names (a camelCase emailAddress property reports as email_address)<br>_sync_community returns SyncResult with sampled_pii populated (asserted on the returned object)<br>To score 10: a test asserts samples see the raw value even for redacted-elsewhere columns only when unmarked, i.e. the sample hook runs before treatment | The counter is fed after treatment, so hashed values never match and the counts are always zero, but the test only checks the unmarked case<br>The counter keys raw Airbyte names, so notes name firstName while validate names first_name | 8 |
| never-fails-never-rereads | A Community run with sample matches succeeds with the same outcome and row counts; the connector read subprocess is invoked once per table. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar. | A unit test with matches asserts the run status is success and rows_loaded equals the record count<br>The fake ConnectorProgram's read() call count is exactly 1 per table in the test<br>A test with a counter that hits a rule time-out still loads all rows | Sampling is implemented as a second read() call over the stream, doubling connector runtime | 8 |
| infra-boundary | Only community_feed.py and dlt_sync.py change in src; the note text comes from the existing sampled_pii_notes in run_pipeline.py, not a new formatter. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar. | git diff --stat shows no edits to src/adops/application or src/adops/domain<br>grep shows no new note-format string for sampled PII in src/adops/infrastructure | A Community-specific note string is formatted in dlt_sync.py, drifting from the SQL wording | 8 |

Healer hint: If counts are zero, the sample hook is running after pii treatment; move it to the start of CountedRead._read, keyed by normalized names.

</details>

### Phase 4 — Test Community pii on real connectors and docs

Technical ID: `prove-community-pii-on-real-connectors` · Community Sync load · cross-cutting · medium blast radius

**Goal** — The connector-community CI job proves drop/hash/redact, a hash-on-number reload with an accepted record, and the Sampled PII Warning against real source-faker 7.2.4 and the airbyte-cdk manifest connector within 15 minutes, and the ADRs, README and decisions say Community tables follow the same pii rules. Done looks like: The connector-community job passes with new community pii tests (treatment, hash-on-number reload, sampled warning) inside 15 minutes, and the ADRs and README describe pii on Community tables.

**Why** — Unit tests use fake connectors; only a real Airbyte connector run shows that JSON records, catalog types and the extra check+discover after a reload behave as planned. The docs still say pii: is refused on Community tables, which would mislead users once it works. The doc edits (ADR-0022/0023/0024, README, GLOSSARY, including the known float-hash limit: an Airbyte 10.0 hashes differently from a SQL 10.00) are a small trailing edit that records what the connector tests prove; they are not a second deliverable.

**Changes**

- Add connector tests whose names contain 'community': drop/hash/redact on the local shop API customers stream, hash: on customers.amount (a number) halting until an accepted record and then reloading drop-first with no variant column, and the Sampled PII Warning on faker users.email
- Keep FAKER_COUNT small and reuse the session-scoped connector installs so the job stays inside timeout-minutes 15, counting the second check+discover after a reload
- Edit ADR-0024:32, ADR-0022:49, ADR-0023 and README.md:362-364 to say Community tables take pii: like SQL tables (top-level columns only, normalized names, pii reloads drop-first with no heavy: approval, hash-driven type changes reload instead of a variant column); add a GLOSSARY note if needed
- Add a decisions line superseding the pii: and likely-PII parts of the horizon-48 refusal, and run uv run python scripts/identifier_guard.py on the edited docs
- Document the float-hash limit (Airbyte 10.0 vs SQL Decimal 10.00 hash differently) in ADR-0022 next to the Community note.

**Files / areas**

- `tests/connectors/test_community_sources.py`
- `tests/connectors/community/manifest.yaml`
- `docs/adr/0024-community-sources-run-as-separate-connector-programs.md`
- `docs/adr/0022-pii-column-protection-before-load.md`
- `docs/adr/0023-pii-redaction-rules.md`
- `README.md`
- `GLOSSARY.md`

**How to verify**

- **Real connectors load drop/hash/redact correctly** — uv run pytest tests/connectors -k community passes locally with the new tests selected (pytest -k community --collect-only lists them)
- **Hash on a number column halts, then reloads with no variant column** — A connector test adds hash: to customers.amount, runs, and asserts the run halts with a 'Breaking Change in customers: amount retyped (bigint -> text)' message
- **Sampled PII Warning appears on faker users.email** — A connector test asserts the run report notes include a sampled warning naming users.email with a count <= FAKER_COUNT (25) and no sample value text
- **The connector-community job stays inside 15 minutes** — FAKER_COUNT stays 25 or less in tests/connectors/test_community_sources.py
- **User docs describe pii on Community tables** — grep -n 'pii:' README.md docs/adr/0024-*.md docs/adr/0022-*.md finds no sentence saying pii: is refused on Community Source tables

**Done when** — The connector-community job passes with new community pii tests (treatment, hash-on-number reload, sampled warning) inside 15 minutes, and the ADRs and README describe pii on Community tables., and every check under *How to verify* passes its bar.

**Depends on** — Allow pii: on Community tables in validate, Warn about unmarked personal data in Community runs

**Guards**

- g6: new connector tests are named with 'community', run under pytest tests/connectors -k community, small faker counts keep the job inside 15 minutes
- g3: edited ADR/README/GLOSSARY pass uv run python scripts/identifier_guard.py (no hostnames, IPs or account ids)
- g7: new tests do not match -k mysql/mssql/mongodb, so other connector jobs are unaffected
- g11: no new pytest markers
- g4: the pre-commit Identifier Guard (inactive in this clone) is satisfied by running scripts/identifier_guard.py before commit
- g8/g9: new connector tests are named with community, so the -k mssql and -k mongodb jobs do not select them

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| real-connector-treatment | New tests named with 'community' in tests/connectors/test_community_sources.py run real connectors and assert loaded columns are dropped, hashed and redacted. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar. | uv run pytest tests/connectors -k community passes locally with the new tests selected (pytest -k community --collect-only lists them)<br>A test on the local shop API customers stream asserts the dropped column is absent from the warehouse table, the hashed column is text with no raw value, and the redacted column matches the redaction placeholder<br>uv run pytest tests/connectors -k 'mysql or mssql or mongodb' --collect-only does not select any new test | The test asserts only row counts, so a raw value landing in a hash column passes | 8 |
| hash-on-number-reload | On the real manifest connector, hash: on customers.amount (BIGINT today) halts the Step with a Breaking Change until an accepted record, then reloads drop-first with no amount__v_* column. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar. | A connector test adds hash: to customers.amount, runs, and asserts the run halts with a 'Breaking Change in customers: amount retyped (bigint -> text)' message<br>After community_project.record(...) the next run reloads, the reloaded note is in output, column_type of amount is text-like, and no column named amount__v_ exists<br>To score 10: a third run makes no further reload and still has no variant column | The test stops after the accepted run and never runs again, missing the second-run variant bug | 8 |
| sampled-warning-real | A real source-faker run with no pii: on users.email reports a counts-only Sampled PII Warning and the likely-PII note, and the run succeeds. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar. | A connector test asserts the run report notes include a sampled warning naming users.email with a count <= FAKER_COUNT (25) and no sample value text<br>The run status is success | The assertion matches on the email value itself, so a note leaking the value would pass | 8 |
| time-budget | The new tests reuse session-scoped installs and small FAKER_COUNT so the whole -k community suite fits within ci.yml timeout-minutes 15, counting the extra check+discover after a reload. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar. | FAKER_COUNT stays 25 or less in tests/connectors/test_community_sources.py<br>New tests use the session-scoped community install fixture rather than installing connectors again<br>`uv run pytest tests/connectors -k community --durations=0` local run finishes in under 10 minutes total | Each new test builds a fresh project with its own connector install, adding minutes per test | 8 |
| docs-match-behaviour | ADR-0024, ADR-0022, ADR-0023, README and GLOSSARY no longer say pii: is refused on Community tables and state the rules: top-level columns only, normalized names, drop-first reload with no heavy: approval, hash-driven type changes reload instead of a variant column. Scale: 10 = no reviewer could ask for more; 8 = competent, complete; minScore is the acceptable bar. | grep -n 'pii:' README.md docs/adr/0024-*.md docs/adr/0022-*.md finds no sentence saying pii: is refused on Community Source tables<br>ADR-0024 states Community tables get the likely-PII and Sampled PII Warnings<br>uv run python scripts/identifier_guard.py passes | ADR-0024's refusal list still lists pii: in the 'What validate refuses' paragraph while README is fixed | 8 |

Healer hint: If the job exceeds 15 minutes, reuse the session connector installs and fold the reload and sampled-warning checks into existing faker/shop project runs.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| Community refusal in validate | SyncStep.source_type_problems sends Community tables to _community_table_problems (pipeline.py:318-322), which refuses pii: with 'pii: is not supported on Community Source tables yet' (pipeline.py:347-348), plus Incremental, cursor, heavy:, Mongo document settings and skipping cursor_field_present (pipeline.py:341-356). The branch then does `continue` (pipeline.py:322), so the SQL refusal of dotted (child.column) pii: keys on non-Mongo tables (pipeline.py:326-330) never runs for Community tables. pii_on_keys runs for every table (pipeline.py:200; pii.py:234-241). Tests assert the refusal text: tests/unit/domain/test_pipeline.py:887-888. | src/adops/domain/pipeline.py | Remove only the pii: refusal; keep Incremental/cursor/heavy: refusals. Add the dotted-pii-key refusal for Community tables (_outside_child_tables pipeline.py:243-253 would let 'users__x.col' through). Update test_pipeline.py:887-888 and add a dotted-key test. |
| Community load path (DltSync._sync_community) | _sync_community (dlt_sync.py:521-537) never uses self._pii; docstring says tables 'carry no pii:'. It calls _load_stream (dlt_sync.py:664-675), which writes the pii marker as constant NO_PII (667, 670) instead of self._marker(step) (554-555), and returns SyncResult without sampled_pii (537). SQL path (dlt_sync.py:333-365): per table _TablePii(treatments, salt, marker) + PiiSampleCounter, result carries sampled_pii; SQL _resource (924-945) samples each row first, then apply_row, text_hints for hash columns, dropped columns left out of the select. | src/adops/infrastructure/dlt_sync.py | Wire _TablePii and the marker into _sync_community/_load_stream; per-table sample counters; return sampled_pii. dlt_sync.py is 1167 lines: put per-record work (sample, treat, rename) in community_feed.py (CountedRead) or pii_rows.py; DltSync only passes treatments, salt, counter through. |
| CountedRead / CommunityFeed row stream | CountedRead.resource (community_feed.py:97-115) builds dlt column hints from the catalog for every property (column_hints 75-78), including columns pii would drop; write_disposition=replace, max_table_nesting=0. _read (117-120) yields records with raw Airbyte property names, renamed only for a variant. Variants keyed by raw name (123-131); stream_facts and snapshots use dlt-normalized names (66-69). | src/adops/infrastructure/community_feed.py | Before load: (a) remove drop columns from record AND hints (a hint for a dropped column still creates an all-NULL column; SQL avoids it with excluded_columns dlt_sync.py:931-936); (b) override hash column hints with text_hints (pii_rows.py:41-46); (c) match pii: keys to normalized names (validate, snapshots, likely-PII use them). apply_row (pii_rows.py:26-34) matches keys exactly, so camelCase firstName escapes a first_name entry unless normalized first. Decide and test the naming rule. |
| conflict: variant-column decision ignores pii | _variants (community_feed.py:123-131) compares dlt loaded type with column_type(catalog) and sends any non-PK mismatch to <col>__v_<type>; knows nothing about pii. After a pii reload loads hashed integer users.age as text, the next run sees catalog bigint vs loaded text and would write age__v_bigint; rows could load unhashed if hashing runs after the rename. Accepted Source retypes rely on this rename (decisions h48; tests test_dlt_sync_community.py:309-334, test_community_sources.py:279-306). | src/adops/infrastructure/community_feed.py | Compare loaded types against the type after pii (text for hash, drop removed), same rule as loaded_shape (pii.py:187-199). Apply pii keyed by original name before the variant rename. Unit tests: hashed number column causes no variant on later runs; accepted Source retype on an unmarked column still makes a variant. |
| How a pii-caused type change is told apart today | For non-Mongo Sources, Community included, run_pipeline._sync builds snapshot shape with loaded_shape(TableShape, whole_column_treatments) (run_pipeline.py:529-537), so hash is a RETYPED-to-text change. pii_cleanup._caused_by (pii_cleanup.py:160-166) marks accepted DROPPED on a drop column or RETYPED-to-text on a hash column as pii-caused; tables_to_reload returns RELOAD_PII_CLEANUP. On SQL a hash on a bigint column needs an accepted-change record first (tests/connectors/test_pii.py:132-150). Tightening with no type change reloads without a record (pii_cleanup.py:35-55). Changed redaction always reloads (58-77). | src/adops/application/pii_cleanup.py | No new domain logic. As on SQL, hash: on a loaded number column of a Community table halts as a Breaking Change until a record is accepted, then reloads instead of a variant column. |
| Reload-on-pii-change path | PlannedStep._sync calls _reloads_for_pii (run_pipeline.py:547, 625-644) -> snapshot_store.load_treatments -> reload_causes (heavy_reads.py:77-95). _drop_for_reload (646-654) -> Sync.drop_tables_for_reload; DltSync implements it for any Source kind via pii_reset.reset_table (dlt_sync.py:413-424; pii_reset.py:16-32): aborts pending packages, drops table + dlt schema/state (drop-first). After a reload preflight runs again (run_pipeline.py:558-564); for Community a second connector check+discover, no extra stream read. | src/adops/application/run_pipeline.py | No new application code for Community reloads. Unit + connector tests that a Community pii change reloads drop-first and adds RELOADED_NOTE. Count the extra check+discover subprocess in the connector-community time budget. |
| needs: pii_json saved with the schema snapshot for every Source kind | present. adops_store pii_json column (adops_store.py:89), save (312-336), load (274-290). run_pipeline._save_shape always passes snapshot_treatments (run_pipeline.py:779-787), Community too; snapshot_treatments works for any SyncStep (pii_cleanup.py:80-93). | src/adops/infrastructure/adops_store.py | Nothing to build. Old Community snapshots have empty/NULL pii_json = no treatment, so the first run after adding pii: is tightening and reloads. Test it. |
| Heavy stop rule on a Community pii reload | DltSync.heavy_facts returns HeavyFacts(not_judged=True) for Community before measuring (dlt_sync.py:268-269). judge_heavy_read returns NOT_JUDGED first whatever the ReadKind, reloads included (heavy_read.py:222-238). NOT_JUDGED is in QUIET_OUTCOMES (heavy_policy.py:28, 31-38), not UNAPPROVED_OUTCOMES, so rejudge_reloads (heavy_reads.py:141-144) cannot refuse a Community reload; no slot (heavy_read.py:277), no Staging Copy (283-285). accept-schema _refused_reloads reuses HeavyReads (accept_schema.py:203-214). | src/adops/domain/heavy_read.py | No code change for 'no approval needed'. Add a regression test: Community table with a RELOAD_PII_* cause stays NOT_JUDGED (not refused, not unapproved, not staged). |
| conflict: 'the existing size-unknown note stays' | Community tables get no size-unknown heavy note: NOT_JUDGED is quiet (heavy_policy.py:28, 34-35); heavy_note writes SIZE_UNKNOWN text only for that outcome (heavy_read.py:386-396). No other Community size note exists. | src/adops/domain/heavy_policy.py | Success criterion: no heavy note is added for a Community pii reload; RELOADED_NOTE says it reloaded. |
| Likely-PII warning: run note | Each Sync run builds LIKELY_PII_NOTE from unmarked_source_pii(self.step.tables, source_facts) (run_pipeline.py:470-471), which skips facts with pii_supported False (pii.py:356-369). CommunityFeed sets pii_supported=False in stream_facts and NOT_IN_CATALOG (community_feed.py:44, 71). Tests assert False at tests/unit/infrastructure/test_community_feed.py:69, 92, 108. | src/adops/infrastructure/community_feed.py | Set pii_supported=True in stream_facts (NOT_IN_CATALOG may stay False) and update the three assertions. Faker users has email and address (likely-PII tokens, pii.py:43-60), so the connector test gets a note unless they have pii: entries. |
| conflict: likely-PII warning in validate already covers Community tables | validate_command._likely_pii_warnings (validate_command.py:293-300, called :113) checks every SyncStep table's YAML-written names (written_column_names pii.py:330-341) regardless of Source kind. ADR-0024:32 and decisions h48 line say Community tables get no likely-PII warning. | src/adops/interface/validate_command.py | No code change for the validate warning; fix ADR-0024 text and add a validate unit test pinning it on a Community Source. |
| Sampled PII Warning | PiiSampleCounter (pii_sample.py:12-61) never raises; samples str values of the first PII_SAMPLE_ROWS=1000 rows (pii.py:33) with BUILTIN_RULES; is_unmarked_column (pii.py:311-315) skips PK, cursor, _id, covered columns. sample_counter(table) (dlt_sync.py:624-625) is the SQL factory. sampled_pii_notes builds the note in application (run_pipeline.py:950-962) from SyncResult.sampled_pii (ports.py:204). | src/adops/infrastructure/pii_sample.py | Reuse sample_counter per Community table; feed each record before treatment (SQL order dlt_sync.py:937-942) with normalized keys. Sample inside CountedRead._read, no extra Source read. No application change. |
| needs: PII Plan built for Community Steps | present. build_pii_plan (pii_plan.py:54-89) covers every SyncStep; stops on missing salt before any row is read; called from run_lifecycle.py:346, :418. EnvironmentWarehouse.sync passes the plan to DltSync with CommunityFeed (environment_warehouse.py:95-107). | src/adops/application/pii_plan.py | Nothing to build; only _sync_community has to use the treatments and salt. |
| needs: row treatment and Redaction Rule timeout handling | present. apply_row, treat_value, dropped, text_hints, plan_marker in pii_rows.py:17-65; hash_value/redact in pii_redact.py:35-80 (non-str hashed via _text: dict/list sorted compact JSON, others str(); redact leaves non-str unchanged). RuleTimedOut inside dlt extraction is detected by _rule_timed_out and named (dlt_sync.py:573-575, 600-610). | src/adops/infrastructure/pii_rows.py | Reuse as is. Airbyte ints hash like SQL str(int); a float 10.0 hashes as '10.0', may not join with SQL Decimal('10.00'). Pin the int case; record the float limit. |
| needs: Step Fingerprint covers pii rules for Community Steps | present. current_fingerprints (run_pipeline.py:1265-1291) hashes canonical_step_json (includes pii:), used_rules(step, rules), and for Community the source JSON + manifest bytes. | src/adops/application/run_pipeline.py | No code change; one unit test that a pii: edit on a Community table changes only that Step's fingerprint. |
| needs: Branch re-syncs Steps with a keep column | present. first_keep_sync_index (pii.py:162-167) and _branch_start (run_pipeline.py:1249-1259) apply to any Sync Step. | src/adops/domain/pii.py | Nothing to build; a Branch test with a Community keep column is enough. |
| accept-schema path for Community pii changes | accept_schema computes Community changes via loaded_shape + find_breaking_changes (accept_schema.py:169-174), tightened/redaction-changed tables and refused reloads (175-199); relaxes_dropped True for every non-Mongo Source (193). | src/adops/application/accept_schema.py | Should already work through DltSync.drop_tables_for_reload; add a unit test, no application change. |
| needs: pending-load PII marker for Community loads | present but unused for Community: plan_marker (pii_rows.py:49-59), _save_marker/_saved_marker (dlt_sync.py:863-874), DltSync._marker (554-555); _load_stream hardcodes NO_PII (667, 670). | src/adops/infrastructure/dlt_sync.py | Pass the Step marker into _load_stream so a killed run's package extracted under an older pii plan is aborted, not replayed. Test with a pending package written under NO_PII before a pii-bearing run. |
| Connector test harness (connector-community) | tests/connectors/test_community_sources.py pins FAKER_VERSION 7.2.4, CDK 7.51.0; local HTTP shop API customers rows {id, name, amount(int), address} (tests/connectors/community/http_server.py:20-24; manifest tests/connectors/community/manifest.yaml). Faker users: id int, name str, age int, email str, telephone str, address object. CI job connector-community timeout-minutes 15 (.github/workflows/ci.yml:193-204). `elapsed < 11` only in the test-connection test (test_community_sources.py:313-326). | tests/connectors/test_community_sources.py | Prove drop/hash/redact on shop customers (fast, local) or faker users email/name; number-to-text hash reload on customers.amount with an accepted record (as SQL test_pii.py:132-150); sampled warning on faker users.email. |
| guard g1: 100% line+branch coverage | Unit tests for Community sync run on DuckDB and Postgres (tests/unit/infrastructure/test_dlt_sync_community.py:129-134, postgres_warehouse) with fakes in tests/unit/infrastructure/community_fakes.py. | tests/unit/infrastructure/test_dlt_sync_community.py | Each phase touching src/adops adds unit tests (test_dlt_sync_community.py, test_community_feed.py, test_pipeline.py, run_pipeline tests) to keep 100%. Local runs need ADOPS_TEST_POSTGRES_DSN. |
| guard g6: connector-community job within 15 minutes | New Community pii proofs run under `pytest tests/connectors -k community` within timeout-minutes 15 (ci.yml:193-204). A pii reload adds a second check+discover subprocess. | .github/workflows/ci.yml | Name new connector tests with 'community'; small faker counts (FAKER_COUNT=25); reuse session-scoped installs. |
| guard g3: identifier guard on docs | ADR, README, GLOSSARY *.md edits are checked by scripts/identifier_guard.py. |  | Doc phase runs `uv run python scripts/identifier_guard.py`; no hostnames, IPs, account ids. |
| Docs that state the refusal | docs/adr/0024-community-sources-run-as-separate-connector-programs.md:32 (pii: refused, no likely-PII or Sampled warning), docs/adr/0022-pii-column-protection-before-load.md:49, README.md:362-364, decisions h48 line. ADR-0023 no Community mention. GLOSSARY.md:57 defines Community Source, no pii. | docs/adr/0024-community-sources-run-as-separate-connector-programs.md | Doc phase edits ADR-0024:32, ADR-0022:49, README.md:362; optional GLOSSARY note. Site texts out of scope (release material). |
| decisions that still constrain this horizon | h43: auto reloads need heavy: approval (Community exempt in practice via NOT_JUDGED). h44: pii reloads stay drop-first. h48: accepted retypes go to the variant column; PK keeps its column. | docs/roadmaps/agentic-dataops/decisions.md | New decision lines at plan output: Community pii reloads need no approval (not judged); pii-caused type changes reload, never a variant column; drop-first for Community (user choice). |

## Repo guards this plan works under

| Id | What it enforces | When | Defined in | Phases |
|---|---|---|---|---|
| g1 | Unit tests pass with 100% line+branch coverage of the adops package (only 'if TYPE_CHECKING:' excluded); needs ADOPS_TEST_POSTGRES_DSN (Postgres service) | on pull request / push to main | `.github/workflows/ci.yml (unit) + pyproject.toml [tool.coverage]` | Apply pii treatments to Community rows before load, Allow pii: on Community tables in validate, Warn about unmarked personal data in Community runs, Test Community pii on real connectors and docs |
| g2 | ruff check with rules E,F,W,I,B,UP, line-length 100, py312 target | on pull request / push to main | `.github/workflows/ci.yml (unit) + pyproject.toml [tool.ruff]` | Apply pii treatments to Community rows before load, Allow pii: on Community tables in validate, Warn about unmarked personal data in Community runs |
| g3 | Fails on IPv4 addresses, EC2/private DNS hostnames, compute hostnames and 12-digit AWS account ids in tracked *.md, docs/**/*.json and site/ text files | on pull request / push to main | `.github/workflows/ci.yml (unit) + scripts/identifier_guard.py` | Test Community pii on real connectors and docs |
| g4 | Identifier Guard on staged content, also blocking values copied from git-ignored .env files | pre-commit | `.githooks/pre-commit (core.hooksPath is NOT set in this clone, so it is inactive locally)` | Test Community pii on real connectors and docs |
| g5 | uv sync --locked must succeed (uv.lock matches pyproject) and the built wheel must contain every listed demo/plain/server/github template file | on pull request / push to main | `.github/workflows/ci.yml (unit)` | all (repo-wide) |
| g6 | Connector Test Suite on real Community connectors (installs from PyPI) passes within timeout-minutes 15 | on pull request / push to main | `.github/workflows/ci.yml (connector-community)` | Test Community pii on real connectors and docs |
| g7 | Connector suite -k mysql passes on MySQL 8.4 and MariaDB 11.4 within 15 min | on pull request / push to main | `.github/workflows/ci.yml (connector-mysql matrix)` | Test Community pii on real connectors and docs |
| g8 | Connector suite -k mssql passes on SQL Server 2022 within 15 min | on pull request / push to main | `.github/workflows/ci.yml (connector-mssql)` | Test Community pii on real connectors and docs |
| g9 | Connector suite -k mongodb passes on MongoDB 8 within 15 min | on pull request / push to main | `.github/workflows/ci.yml (connector-mongo)` | Test Community pii on real connectors and docs |
| g10 | Docker demo e2e passes in two jobs ('sync and Server on DuckDB', 'Server on Postgres'), each timeout-minutes 30 | on pull request / push to main | `.github/workflows/ci.yml (e2e matrix)` | all (repo-wide) |
| g11 | pytest --strict-markers: only the registered 'e2e' marker may be used | on test run | `pyproject.toml [tool.pytest.ini_options]` | Apply pii treatments to Community rows before load, Allow pii: on Community tables in validate, Warn about unmarked personal data in Community runs, Test Community pii on real connectors and docs |

## Out of Scope

- Incremental Sync, cursors and adops backfill for Community tables — still refused; separate MAP item (#51).
- heavy: approval, size checks, Heavy Read Slot and Staging Copy/Swap for Community tables — Community sizes cannot be measured; heavy: stays refused (user answer 2).
- A Staging Copy/Swap (or any keep-yesterday's-table) path for pii reloads — user kept drop-first for Community, same as SQL/Mongo (user answer 3); the h44 blocker stays open for all Source kinds.
- pii: on nested fields inside Airbyte object/array columns — only top-level loaded columns are addressable, matching the SQL column model.
- A not-PII acknowledgment setting to silence the Sampled PII Warning — horizon 42 decided none; unchanged.
- Fixing the Community primary-key retype that cannot convert ('load failed') — separate open horizon-48 blocker, unrelated to pii.
- A new adops release (version bump, PyPI publish) — releases are their own short horizons; this one ends with a PR.
- Changing pii behaviour for SQL or Mongo Sources — they already meet the bar; only shared code paths may be touched without behaviour change.
- Rewriting older ADRs that still mention PyAirbyte or the stale next-horizon-brief.md — deferred in h49, not part of pii work.
- Staging Copy/Swap (keep yesterday's table) for Community pii reloads — gate 1: user chose drop-first like SQL/Mongo; the horizon-44 blocker stays open for all Source kinds
- heavy: approval, size checks or a size-unknown note for Community pii reloads — gate 1: user chose no approval; Community tables are never size-judged
- pii: on nested fields inside Airbyte object/array columns — gate 1: only top-level columns are addressable, matching the SQL model
- Making float hashes join with SQL Decimal hashes (10.0 vs 10.00) — gate 2: record as a known limit in the docs; no phase depends on it
- Incremental Sync, cursors and backfill for Community tables — gate 1: separate MAP item (#51)
- Release (version bump, PyPI publish, site wording) — gate 2: releases are their own short horizons; this one ends with a PR
- A not-PII acknowledgment setting to silence the Sampled PII Warning — gate 1: horizon 42 decided none

## Success Criteria

- Done when ALL hold: (1) adops validate accepts pii: (all four forms, unknown rule names still refused) on Community tables and still refuses it on the declared primary_key; Incremental, cursor and heavy: stay refused on Community tables. (2) A Community Sync run drops, salted-HMAC-hashes, redacts and keeps (raw only in stage/prod, hashed in dev/Branch/other Environments) column values before dlt writes any row, using the same PII Plan and row treatment as SQL/Mongo; a missing salt stops the run before any row is written; a Redaction Rule timeout fails the Sync naming the rule, never the value. (3) The pii setting for a Community table is saved with its schema snapshot (pii_json) and enters the Step Fingerprint (including used rule definitions), so a pii: edit reruns only that Sync Step. (4) A pii change that tightens a treatment, changes any redaction, or changes the column's loaded type (e.g. hash on a number) drops the Community table plus its dlt state and reloads the whole table (drop-first) — it never lands in a <col>__v_<type> variant column; loosening (non-redaction) never reloads; the variant column stays only for accepted Source retypes. (5) A Community pii reload needs no heavy: approval and is never stopped as an unapproved/stale Heavy Read; no heavy: approval is needed, the reload is never stopped, and no heavy note is added. (6) A Branch run re-syncs every Community Sync Step that has a keep column. (7) adops validate and each Community Sync run warn (never fail, exit code unchanged) on likely-PII column names without pii: entries; the run reports a counts-only Sampled PII Warning from the first 1,000 rows per table using only Built-in Rules on unmarked str columns, never the primary key, and never an extra Source read. (8) The unit suite keeps 100% line+branch coverage, ruff passes, and the connector-community CI job proves drop/hash/redact, a pii-change reload and the sampled warning against real source-faker 7.2.4 and the airbyte-cdk manifest server within its 15-minute limit. (9) ADR-0022/0023/0024 (and GLOSSARY where needed) state that Community tables follow the same pii rules, and a decisions line supersedes the pii:/likely-PII parts of the horizon-48 refusal.
- Apply pii treatments to Community rows before load: Unit tests on DuckDB and Postgres show a Community Sync loads dropped, hashed, redacted and Environment-correct keep columns with no raw value written, no all-NULL dropped column, no variant column for a hash-driven type change, and the Step's pii marker on the pending package.
- Allow pii: on Community tables in validate: adops validate accepts pii: on Community tables (refusing primary-key and dotted keys), with unit tests proving reload-on-pii-change, the hash-on-number Breaking Change, no heavy approval, fingerprint and Branch keep re-sync for Community Steps.
- Warn about unmarked personal data in Community runs: Unit tests show a Community Sync run carries the likely-PII run note and a counts-only Sampled PII Warning for unmarked str columns, with no extra Source read and an unchanged run outcome.
- Test Community pii on real connectors and docs: The connector-community job passes with new community pii tests (treatment, hash-on-number reload, sampled warning) inside 15 minutes, and the ADRs and README describe pii on Community tables.

## Candid Review

- Verdict: **Go**
- Biggest worry: None — folded into phase 1 (variant check uses this Environment's resolved treatments; unit test with a keep number column in dev).

## Alignment Preview

Accepted on the first preview. Two candid concerns were folded into phase 1: the variant check follows the Environment's resolved pii treatment, and the record-loop order (sample hook, treat by normalized name, variant rename) is fixed there for phase 3 to plug into.

## Quality Gate

- Path: full, with Discovery.
- Critic: 11 dimensions scored; 0 blockers; 2 majors (phase-blast-radius 6, success-coverage 5).
- Healed by the orchestrator from the critic's own fix proposals, no healer call: success item 5 no longer claims a size-unknown note (none exists — Community tables are not judged); phase 4's rationale states the doc edits are a small trailing edit and adds the float-hash limit.
- Accepted debt (minor): near-duplicate `deferred` entries (from outOfScope and deferredFromPhases); phase 3's score-10 wording.
- Verification call: not needed. Verdict: passed after heal.

## Cost

Agent calls: 9 against a 9–11 budget (memory brief, Stage 1, Discovery, Stage 3, candid review, Stage 3.5, Stage 4, critic; plus the MAP run's 1 before PLAN). No healer call. No stage overran.

## Full analysis

**Domain shape:** business — The objective extends a data-protection rule set a data engineer recognizes (which personal-data columns are dropped, hashed, redacted or kept per Environment, when a table must be reloaded, when to warn) to a new Source kind, across the Pipeline validation, Sync run and Community connector seams.

| Term | Meaning |
|---|---|
| Community Source | A Source read by an exact-pinned Airbyte connector that adops installs in isolation and runs over the Airbyte protocol; its tables are Full Refresh only. |
| pii treatment | The per-column pii: setting — drop, hash (salted HMAC-SHA256), keep (raw only in stage/prod, hashed elsewhere) or {redact: [rules]} — applied to row values before load. |
| PII Plan | The per-run resolution of every Sync table's effective treatments, salt and used Redaction Rules for the current Environment. |
| pii reload | Dropping a loaded table and its dlt state and reading it again from the Source because a column's pii treatment tightened, its redaction changed, or its loaded type changed; drop-first, no heavy: approval on Community tables. |
| Variant Column | The <col>__v_<type> column an accepted Community Source retype loads into; never used for a pii-driven type change. |
| Likely-PII Warning | A warn-only note in adops validate and in each Sync run naming columns whose names look like personal data but have no pii: entry. |
| Sampled PII Warning | A counts-only Step note from matching Built-in Rules against the first 1,000 rows of unmarked str columns that already flow through the Sync; never a Check. |
| Redaction Rule | A named regex rule (built-in or from pii_rules) that rewrites matches inside a value under a per-value time limit. |
| Community Sync load | bounded context of phase treat-community-rows-before-load |
| Pipeline validation and pii rules | bounded context of phase accept-pii-on-community-tables |
| Community Sync load | bounded context of phase warn-unmarked-pii-in-community-runs |
| Community Sync load | bounded context of phase prove-community-pii-on-real-connectors |

**Assumptions**

- confirmed: The domain rules (domain/pii.py treatments, ColumnTreatment, unmarked_likely_pii, Unmarked Column rule) and the application PII Plan/pii_cleanup are Source-kind neutral and can be reused for Community tables; the work is mostly wiring DltSync._sync_community, CommunityFeed and the validate rule, not new domain concepts.
- confirmed: Community tables declare primary_key in YAML (SyncTable.primary_key is required), so the existing 'pii: refused on the primary key' rule works offline in validate; Community tables have no cursor and no Mongo _id to protect.
- confirmed: pii: column keys name the loaded (normalized) column names of the Community stream, matched the same way as SQL columns; nested Airbyte object fields are not addressable by pii: (whole top-level columns only).
- confirmed: Row treatment can be applied as a map over the record stream CommunityFeed already yields to dlt (the CountedRead), before _load_stream, and the variant-column rename for accepted Source retypes runs on the treated values without double-renaming a pii-driven type change.
- confirmed: The pending-load PII marker (plan_marker) that SQL/Mongo use to refuse replaying a package written under another pii plan can be reused for Community loads.
- confirmed: Community tables are always Full Refresh, so a pii reload is simply drop table + dlt schema/state then the normal full read; no cursor reset or Staging Copy/Swap is involved.
- confirmed: The horizon-48 decision line is superseded only for its pii: and likely-PII parts (user answer); Incremental, cursor and heavy: refusals and 'never judged as heavy reads' stand.
- confirmed: The connector-community proof can use source-faker 7.2.4 stream columns (e.g. email, name, age as a number) to show drop/hash/redact, a number-to-text hash reload and the sampled warning without a new external dependency.
- confirmed: Community pii change that changes a loaded type reloads the table; variant column only for accepted Source retypes
- confirmed: no heavy: approval for Community pii reloads (NOT_JUDGED); no heavy note added
- confirmed: Community pii reloads are drop-first like SQL/Mongo

**Risks**

- Decision conflict (horizon 48): 'An accepted Community retype renames both the dlt hint and the record key to the variant column' — if the type change caused by hash: on a number column is treated as a Source retype, old raw values would stay in the original column beside a text variant; the user ruled that pii-driven type changes reload the table, so the shape check must tell a pii-driven type change apart from a Source retype using the saved pii_json.
- Decision conflict (horizon 43): 'Auto reloads that are big reads ... need the same heavy: approval' — kept for SQL/Mongo; by user answer a Community pii reload needs no approval because Community tables are never size-judged; the horizon-46 stop rule must not fire on Community reloads, which needs a test.
- Open blocker (horizon 44): drop-first pii reloads leave the table missing if the reload fails; the user chose to accept this for Community tables too, so a connector failure mid-reload leaves the table absent until the next good run — downstream Transform Steps will fail in that window.
- Airbyte records are JSON: numbers may arrive as int or float, booleans and nested objects/arrays appear; hashing/redacting non-str values must follow the SQL/Mongo conversion rules exactly, or hashes will not join across Source kinds.
- Sampling and redaction run in the adops process on every record; with the Rule Time Limit per value this may slow the connector-community job toward its 15-minute timeout and the existing 'elapsed < 11 s' assert.
- dlt_sync.py is already ~1167 lines; adding Community pii wiring there may push the adapter further toward a god module — the change may need to live in community_feed.py or pii_rows.py instead.
- The Step Fingerprint for Community Steps already hashes pin/config/manifest; adding pii and used rule definitions must not change fingerprints of unchanged Community Steps beyond the one-time change, or every Community Step reruns after upgrade.
- Open blocker (horizon 43) on killed-run recovery and the pii marker: a Community run killed mid-load with a pending package under an old pii plan must not replay raw values.
