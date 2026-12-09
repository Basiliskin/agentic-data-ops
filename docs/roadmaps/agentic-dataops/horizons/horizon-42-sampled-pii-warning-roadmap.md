# Horizon 42 — Sampled PII warning

## 🎯 What are we trying to achieve?

Every SQL and Mongo Sync run checks the first 1,000 rows of each table for values that look like an email, phone number, card number, IP address or IBAN (the Built-in Rules) in columns that have no `pii:` setting. It then adds one warning note listing only counts (table, column, rule, hits out of rows checked). The note never shows a value, never fails a run and never changes the exit code. It is proven on real MySQL, SQL Server and MongoDB on a draft PR with green CI.

## 🧠 Why does this change need to happen?

Today adops warns about columns whose *names* look personal (e.g. `email`), but a free-text column called `remarks` full of email addresses goes unnoticed and loads raw. Horizon 41's decision allowed reading values for a warning if it reports counts only. The redaction code from h41 fails a Sync when a pattern runs too long, which is wrong for a warning, so sampling needs its own non-failing path. Notes a Sync returns are also lost today when a load Check fails.

## At a glance

- Phases: 5
- Complexity: Medium (two adapters, one port change, gate healed 2 major issues)
- Main risk: Never-fail collides with h41's timeout-fails-the-Sync: the sampling path must catch its own timeout while redact: keeps failing; shared _apply/redact code could leak a failure or weaken redact.
- Target: 100% unit branch coverage, no new pragma; connector jobs within 15 minutes; no value ever on any surface
- Testing focus: no-value sentinels on every surface, never-fail on timeout, row cap and exclusions, loaded data unchanged

## Order of work
```
Phase 1 — Add Unmarked Column rule and sample count type
        ↓  (Phase 2 uses the Unmarked Column rule and count type)
Phase 2 — Add Built-in Rule match counter for sampled rows
        ↓  (Phase 3 needs the count type; independent of the counter)
Phase 3 — Add Sampled PII Warning note to Sync Steps
        ↓  (Phase 4 plugs the counter into SQL rows and fills the new result field)
Phase 4 — Count Built-in Rule matches in SQL Sync rows
        ↓  (Phase 5 reuses the same dlt_sync.py plumbing and opens the PR carrying the SQL cases)
Phase 5 — Count Built-in Rule matches in Mongo Sync rows
```
```mermaid
graph TD
  unmarked_column_rule_and_sample_counts["Add Unmarked Column rule and sample count type (unmarked-column-rule-and-sample-counts)"]
  builtin_rule_match_counter["Add Built-in Rule match counter for sampled rows (builtin-rule-match-counter)"]
  sampled_pii_warning_step_note["Add Sampled PII Warning note to Sync Steps (sampled-pii-warning-step-note)"]
  sample_sql_sync_rows["Count Built-in Rule matches in SQL Sync rows (sample-sql-sync-rows)"]
  sample_mongo_sync_rows["Count Built-in Rule matches in Mongo Sync rows (sample-mongo-sync-rows)"]
  unmarked_column_rule_and_sample_counts --> builtin_rule_match_counter
  unmarked_column_rule_and_sample_counts --> sampled_pii_warning_step_note
  builtin_rule_match_counter --> sample_sql_sync_rows
  sampled_pii_warning_step_note --> sample_sql_sync_rows
  builtin_rule_match_counter --> sample_mongo_sync_rows
  sampled_pii_warning_step_note --> sample_mongo_sync_rows
  sample_sql_sync_rows --> sample_mongo_sync_rows
```

### Phase 1 — Add Unmarked Column rule and sample count type

Technical ID: `unmarked-column-rule-and-sample-counts` · Sync PII protection · domain · small

**Goal** — Give the domain layer a pure rule that decides whether a Sync table column is an Unmarked Column, a plain value type for one Match Count, and the fixed Sample size of 1,000 rows, so every later phase decides which columns to sample and carries counts the same way.

**Why** — Both the SQL and the Mongo sampling code, and the code that formats the warning, must agree on which columns count as unmarked and on what a count looks like. Putting that rule and type in the pure domain layer once stops two copies drifting apart. The existing PII plan cannot be reused for this because it drops columns marked keep in stage/prod.

**Changes**
- Make the private object-entry coverage helper _covered in domain/pii.py public (rename to covered_by_entry or similar) and update its one caller unmarked_likely_pii.
- Add a pure function is_unmarked_column(table: SyncTable, column_key: str) -> bool that returns False when the column (or an object-entry prefix of it) has any pii: entry of any form (drop|hash|keep|redact), when it is the table's primary key, its Incremental cursor, or Mongo _id (MONGODB_ID), and True otherwise; Child columns are keyed '<child>.<column>'.
- Add a frozen dataclass SampledPiiCount(table: str, column: str, rule: str, hits: int, rows_sampled: int, timed_out: bool) holding counts and names only, never a value.
- Add the constant PII_SAMPLE_ROWS = 1000.
- Write a new test module tests/unit/domain/test_pii_unmarked.py covering every branch: each pii: form, object-entry prefix coverage, primary key, cursor, _id, Child keys, and a plain unmarked column.

**Files / areas**
- `src/adops/domain/pii.py`
- `tests/unit/domain/test_pii_unmarked.py`

**How to verify**
- is_unmarked_column excludes every marked and key column, and nothing else — tests/unit/domain/test_pii_unmarked.py has one case each for pii: drop, hash, keep and {redact: [email]} on the column, and each returns False
- Object-entry coverage has one public implementation — grep -n 'def _covered' src/adops/domain/pii.py returns nothing, and the public helper is called from both unmarked_likely_pii and is_unmarked_column
- SampledPiiCount can hold counts and names only — dataclasses.fields(SampledPiiCount) names are exactly table, column, rule, hits, rows_sampled, timed_out
- The rule stays a pure domain decision — is_unmarked_column's signature takes a SyncTable and a str only (no SourceFacts, no row values)

**Done when** — domain/pii.py's Unmarked Column rule (is_unmarked_column with its SampledPiiCount type and PII_SAMPLE_ROWS constant), with 100% branch-covered unit tests. Every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**
- g5: only stdlib dataclasses and adops.domain imports; no time/os/regex.
- g1: new test module covers every branch of the predicate.
- g11: no pragma: no cover added.
- g2: ruff clean.

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| unmarked-rule-exclusions | is_unmarked_column(table, column_key) returns False for a column covered by any pii: entry (drop, hash, keep, {redact: [...]}), either directly or through an object-entry prefix. It also returns False for the table's primary key, its Incremental cursor and Mongo _id. It returns True for every other column, including Child columns keyed '<child>.<column>'. 10 = every branch has a named test, including the Child-table boundaries below; 8 = all forms and keys are tested but one boundary is untested; below 7 = a pii form or a key is not excluded. | tests/unit/domain/test_pii_unmarked.py has one case each for pii: drop, hash, keep and {redact: [email]} on the column, and each returns False<br>a pii: entry on object `contact` makes `contact__email` return False, while a pii: entry on `contact__email` does NOT make `contact` or `contact__phone` return False<br>a Child column `items.sku` returns False when pii: has an `items.sku` entry, and True when pii: only has a main-table `sku` entry<br>the primary key, the cursor column (when table.cursor is set) and `_id` each return False; a table with cursor None still returns True for an ordinary column<br>a Child column whose bare name equals the main table's primary key (e.g. `items.id` when primary_key is `id`) returns True, because the key exclusion applies to the main table only<br>uv run pytest tests/unit/domain/test_pii_unmarked.py --cov=adops.domain.pii --cov-branch reports no missed branch in is_unmarked_column | Checks only `column_key in table.pii`, so `contact__email` under a pii: entry on object `contact` is reported as unmarked (plausible: the object-entry prefix case is easy to forget)<br>Compares the bare column name of `items.id` to table.primary_key and wrongly excludes a Child column<br>Treats `{redact: [...]}` as not a pii entry because it is a mapping, not one of drop/hash/keep | 8 |
| one-coverage-helper | The private _covered helper in src/adops/domain/pii.py is made public. It is the only object-entry-prefix logic, used by both unmarked_likely_pii and is_unmarked_column, and no second copy of the prefix loop exists. 10 = one helper, both callers use it, and tests still pin its existing behaviour; 8 = shared, but its docstring or name is unclear; below 7 = a copied loop. | grep -n 'def _covered' src/adops/domain/pii.py returns nothing, and the public helper is called from both unmarked_likely_pii and is_unmarked_column<br>src/adops/domain/pii.py has no second object-entry prefix-coverage loop besides the public helper<br>the existing likely-PII note tests (test_run_pipeline.py around lines 4644-4700, incl. test_a_mongo_main_table_column_under_a_hashed_object_is_covered) pass unchanged | is_unmarked_column re-implements the prefix set with slightly different splitting, so `contact__email` is covered for warnings but not for sampling<br>The helper is renamed but unmarked_likely_pii still calls a leftover private alias | 8 |
| counts-only-type | SampledPiiCount is a frozen dataclass with exactly these fields: table, column and rule (str), hits and rows_sampled (int), and timed_out (bool). PII_SAMPLE_ROWS = 1000 is the single source of the sample size. 10 = exact field set, frozen, and no literal 1000 used anywhere else; 8 = correct type with a minor extra (e.g. an ordering helper); below 7 = any field that could hold a Source value. | dataclasses.fields(SampledPiiCount) names are exactly table, column, rule, hits, rows_sampled, timed_out<br>assigning to a field of a SampledPiiCount instance raises dataclasses.FrozenInstanceError (a test checks this)<br>grep -rn '1000\\|1_000' src/adops/domain/pii.py shows only the PII_SAMPLE_ROWS definition | An `example: str \| None` field is added 'for debugging', and a later phase fills it with the matched text<br>timed_out is stored as a str message containing the value that timed out | 8 |
| domain-layer-purity | The new code lives in src/adops/domain/pii.py. It depends only on domain types (SyncTable, MONGODB_ID) and stdlib dataclasses, and takes no Source facts, dlt resource or regex. 10 = the signature is (SyncTable, str) -> bool and the type can be imported from adops.domain.pii without loading infrastructure; below 7 = any outward import. | is_unmarked_column's signature takes a SyncTable and a str only (no SourceFacts, no row values)<br>it uses the existing MONGODB_ID constant ("_id") rather than a new string literal<br>uv run pytest tests/unit/domain/test_domain_purity.py passes<br>SampledPiiCount is defined in src/adops/domain/pii.py, not in application/ports.py or in infrastructure | SampledPiiCount is placed in application/ports.py, so the infrastructure counter has to import the application layer<br>is_unmarked_column calls likely_pii_name, mixing the name warning into the sampling rule | 8 |

Healer hint: The likeliest miss is the object-entry prefix and Child-key boundaries in is_unmarked_column; route it through the now-public _covered helper and add the `items.id`-vs-primary-key test.

</details>

### Phase 2 — Add Built-in Rule match counter for sampled rows

Technical ID: `builtin-rule-match-counter` · Sync PII protection · infrastructure · small

**Goal** — Add an infrastructure counter that, for one Sync table, looks at string values of Unmarked Columns in the first 1,000 rows, checks each against the shipped Built-in Rules (email, phone, card, ip, iban) with their validators, and produces SampledPiiCount results, never raising and never keeping a value.

**Why** — The existing redaction code changes values and fails the Sync when a regex runs past the Rule Time Limit (0.1 s per value), which is right for redact: columns but wrong for a warning that must never fail a run. A separate non-raising yes/no match check plus a per-table counter gives sampling its own safe path while leaving redaction untouched.

**Changes**
- In pii_redact.py add a public function has_match(rule, value, time_limit=RULE_TIME_LIMIT) returning HIT, MISS or TIMED_OUT: iterate compiled_pattern(rule.pattern).finditer(value, timeout=time_limit) lazily, return HIT on the first match that passes the rule's validator (_passes), catch TimeoutError and return TIMED_OUT; matched text never leaves the function; leave redact()/_apply unchanged.
- Create infrastructure/pii_sample.py with a PiiSampleCounter built per table from the table name and an is-unmarked callable; method observe(column_key, value) ignores non-str values and columns that are not unmarked, stops counting once PII_SAMPLE_ROWS rows were seen (row counting via a separate row_seen() call per row), and for each rule in domain.redaction.BUILTIN_RULES (fixed order, never merge_rules or user pii_rules) records hits; once a rule times out for a column it is skipped for that column and marked timed_out.
- Wrap all counting in the counter so any unexpected error is swallowed and recorded as skipped, never raised (the run must not fail).
- Add counts() returning a tuple of SampledPiiCount for (column, rule) pairs that had hits or timed out; return () when nothing was found.
- Write the new test module tests/unit/infrastructure/test_pii_sample.py covering has_match hit/miss/validator-reject/timeout and every counter branch: the 1,000-row cap, non-str skip, marked-column skip, timeout skip, no-hit empty result, and a test that no counted value appears in any returned field.

**Files / areas**
- `src/adops/infrastructure/pii_redact.py`
- `src/adops/infrastructure/pii_sample.py`
- `tests/unit/infrastructure/test_pii_sample.py`

**How to verify**
- has_match returns HIT only for a validated match and never raises — a test calls has_match on BUILTIN_RULES['card'] with '4111 1111 1111 1112 and 4111 1111 1111 1111' and gets HIT (the first match fails Luhn, the second passes)
- Hits count rows, capped at the first 1,000 rows of the table — a value containing two email addresses adds 1 to hits, not 2
- Only Built-in Rules, on string values of unmarked columns — grep -n 'merge_rules\|pii_rules' src/adops/infrastructure/pii_sample.py returns nothing
- Counting cannot fail a run or retain a value — a test monkeypatches has_match to raise RuntimeError, and observe() returns normally
- Regex work stays in infrastructure and redaction is untouched — git diff --stat for the phase lists no file under src/adops/application/

**Done when** — infrastructure/pii_sample.py PiiSampleCounter (using the new non-raising pii_redact.has_match) returns per-column, per-rule Match Counts for one table, with 100% branch-covered tests. Every check under *How to verify* passes its bar.

**Depends on** — Add Unmarked Column rule and sample count type

**Guards**
- g6: regex use stays in infrastructure; nothing is added to application.
- g1: test_pii_sample.py covers every branch including timeout and the row cap.
- g11: no pragma: no cover added.
- g10: no new dependency (regex already locked).

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| has-match-semantics | pii_redact.has_match(rule, value, time_limit=RULE_TIME_LIMIT) returns HIT when any match passes the rule's validator, MISS otherwise, and TIMED_OUT when the regex runs past the limit. It never raises TimeoutError and never returns matched text. redact()/_apply still raise RuleTimedOut. 10 = all four outcomes are tested, including a case where a later match is the one that validates; 8 = outcomes tested but that later-match case is missing; below 7 = it can raise or it returns text. | a test calls has_match on BUILTIN_RULES['card'] with '4111 1111 1111 1112 and 4111 1111 1111 1111' and gets HIT (the first match fails Luhn, the second passes)<br>has_match on BUILTIN_RULES['card'] with '4111 1111 1111 1112' alone returns MISS<br>a test with a catastrophic pattern (e.g. '(a\|aa)+$' on 'a'*40+'b') and a tiny time_limit gets TIMED_OUT without an exception<br>the existing redact timeout test still passes: redact() raises RuleTimedOut on the same slow input, and git diff shows _apply in src/adops/infrastructure/pii_redact.py unchanged | Returns the validator result of only the first regex match, so a value whose first card-like number fails Luhn but whose second passes is a MISS (plausible: an early `return` inside the loop)<br>Reuses _found(), which lets TimeoutError escape from finditer, so one slow value aborts the counter | 8 |
| row-cap-and-hit-counting | A Match Count's hits is the number of sampled rows whose value had at least one validated match. rows_sampled stops at PII_SAMPLE_ROWS rows of the table, counted by row_seen() calls, not by observe() calls. 10 = tests pin several matches in one value, the 1,000/1,001 boundary and a multi-column table; below 7 = the cap counts values, or hits counts matches. | a value containing two email addresses adds 1 to hits, not 2<br>after 1,001 row_seen() calls, each followed by an email value, counts() reports hits == 1000 and rows_sampled == 1000<br>a table with 5 unmarked columns still samples 1,000 rows (the cap is per row, not per observed value)<br>a table with 3 rows reports rows_sampled == 3 | The cap is checked against the number of observe() calls, so a 5-column table stops after 200 rows (plausible: one counter used for both)<br>rows_sampled reports every row seen, including rows past the cap | 8 |
| builtin-rules-only-and-skips | The counter goes through domain.redaction.BUILTIN_RULES in its fixed order (email, phone, card, ip, iban) and never uses merge_rules or a Pipeline's pii_rules. It ignores non-str values and columns the is-unmarked callable rejects. Once a rule times out on a column it is not tried again on that column, and that (column, rule) pair is reported timed_out. 10 = each skip branch is tested and a user rule named 'email' is proven to be ignored; below 7 = user rules can reach sampling. | grep -n 'merge_rules\\|pii_rules' src/adops/infrastructure/pii_sample.py returns nothing<br>int, None, bytes and dict values passed to observe() change no count<br>a column the is-unmarked callable rejects never appears in counts(), even when its value is an email<br>in a test where has_match returns TIMED_OUT for one (column, rule), has_match is called for that pair only once across later rows, and counts() has that pair with timed_out=True<br>counts() returns () when no value matched and nothing timed out | After a timeout the rule is retried on every later row, so one slow column costs 1,000 × 0.1 s (plausible: timed_out is recorded but not checked)<br>The counter calls merge_rules(user_rules), so a user's redefined `email` pattern is used for warnings | 8 |
| never-raises-never-keeps-values | Any exception inside observe(), row_seen() or counts() is swallowed and recorded as a skip. No attribute of the counter and no returned field holds a Source value or matched text. 10 = a test injects an arbitrary exception from has_match, and a sentinel-value test inspects every returned field and the counter's vars(); below 7 = only TimeoutError is handled. | a test monkeypatches has_match to raise RuntimeError, and observe() returns normally<br>a test feeds a sentinel string such as 'jane.sentinel@example.com' and asserts it appears neither in repr(counter.counts()) nor in repr(vars(counter))<br>tests/unit/infrastructure/test_pii_sample.py reaches 100% branch coverage of pii_sample.py (uv run pytest tests/unit --cov reports no missing line in that file) | Catches TimeoutError and regex.error but lets a UnicodeEncodeError from an odd value escape and fail the Sync<br>Keys an internal dict by the matched text to remove duplicate hits | 8 |
| infrastructure-placement | pii_sample.py lives in src/adops/infrastructure and imports only stdlib, adops.domain and adops.infrastructure.pii_redact. The phase changes nothing in src/adops/application and nothing in redact(), _apply or check_rule. 10 = git diff shows only additions in pii_redact.py; below 7 = the application layer imports pii_sample, or redaction behaviour changes. | git diff --stat for the phase lists no file under src/adops/application/<br>grep -n '^from adops.application\\|^from adops.interface' src/adops/infrastructure/pii_sample.py returns nothing<br>git diff src/adops/infrastructure/pii_redact.py shows the existing redact, _apply and check_rule bodies unchanged | has_match is built by refactoring _apply's try/except into a shared helper, which changes the RuleTimedOut message<br>The counter imports SyncResult from application.ports to build its own result | 8 |

Healer hint: Most likely the counter retries a timed-out rule on every later row, or caps on observe() calls instead of row_seen(); keep a per-(column, rule) timed-out set and a separate row counter.

</details>

### Phase 3 — Add Sampled PII Warning note to Sync Steps

Technical ID: `sampled-pii-warning-step-note` · Sync PII protection · application · medium

**Goal** — Let a Sync return Match Counts through its result and turn them into one counts-only Sampled PII Warning Step note that reaches every existing surface (CLI result lines, Run Log, MCP run_status, OTel logs), including when a load Check fails the Step.

**Why** — The Sync port result is the single channel from a Source adapter back to the run, so counts need a field there before any adapter can report them. Formatting the note in the application layer, next to the existing likely-PII name warning, keeps wording and the never-show-a-value rule in one place. Today notes returned by a Sync are lost when a load Check fails, so that path must carry the note too.

**Changes**
- Add a defaulted field sampled_pii: tuple[SampledPiiCount, ...] = () to the SyncResult frozen dataclass in application/ports.py (not on LoadFacts).
- In run_pipeline.py add SAMPLED_PII_NOTE wording and a formatter beside LIKELY_PII_NOTE producing one note per Step listing table, column, rule and 'hits of rows_sampled', and for timed_out entries 'rule skipped on column (time limit)'; no note when the tuple is empty.
- In PlannedStep._sync attach the formatted note to StepOutcome notes, and attach it to CheckFailedError.notes (and VolumeAnomalyError via its base) before _raise_if_failed raises, so a failed Step still shows it.
- Add a sampled_pii field (default empty) to RecordingSync and FakeRunHandle.sync in tests/unit/application/fakes.py so existing tests stay green.
- Write the new module tests/unit/application/test_sampled_pii_notes.py: note present with hits, timeout wording, no note on empty counts, note kept on a load-Check failure, outcome and exit status unchanged, a no-value assertion over result lines, and a regression test that the Step Fingerprint and Settings Marker are unchanged by sampling. Also run a Step with seeded Match Counts through the Run Log record builder and the OTel log builder (export_result_lines) and assert no seeded value appears.

**Files / areas**
- `src/adops/application/ports.py`
- `src/adops/application/run_pipeline.py`
- `tests/unit/application/fakes.py`
- `tests/unit/application/test_sampled_pii_notes.py`

**How to verify**
- Exactly one counts-only note per Step, with fixed wording — tests/unit/application/test_sampled_pii_notes.py: a RecordingSync returning two tables' counts gives StepReport.notes with exactly one note that has text like 'customers.notes email 12 of 1000' for each entry
- The note survives a failed load Check — a test with a RecordingSync whose load_facts fail a load Check, and whose sampled_pii is non-empty, gets a StepReport with status CHECK_FAILED whose notes include the Sampled PII Warning
- Sampling never changes status, Checks, exit code or fingerprints — a test runs the same Step with and without seeded counts and asserts equal status, checks, rows_loaded and exit code
- The note reaches every surface and carries no value — a test feeds a Step result through adops.interface.run_command.result_lines and finds the note on an indented line under the Step line
- The SyncResult change is backward compatible and layer-clean — the existing `SyncResult(rows_loaded, load_facts, tuple(notes), child_load_facts)` call in src/adops/infrastructure/dlt_sync.py compiles unchanged

**Done when** — A Sync Step whose SyncResult carries Match Counts shows one counts-only Sampled PII Warning note in its StepReport notes, on success and on a load-Check failure, without changing the outcome. Every check under *How to verify* passes its bar.

**Depends on** — Add Unmarked Column rule and sample count type

**Guards**
- g6: application imports only adops.domain and stdlib; no regex or dlt.
- g1: new test module covers formatter branches and the Check-failure path; test_run_pipeline.py is not grown.
- g11: no pragma: no cover added.
- g8: no interface change; e2e surfaces consume the same notes path.

**Rollback** — The SyncResult field is defaulted; reverting removes the field and note formatter with no stored data to migrate.

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| one-counts-only-note | A Sync Step whose SyncResult.sampled_pii is non-empty gets exactly one Sampled PII Warning note. The note names each table, column, rule and 'hits of rows_sampled'; a timed-out entry says the rule was skipped on that column (time limit). An empty tuple adds no note. 10 = a test pins a stable order, and one note with both a hit entry and a timeout entry is tested; 8 = correct, but the order is untested; below 7 = several notes per Step, or a note when there are no counts. | tests/unit/application/test_sampled_pii_notes.py: a RecordingSync returning two tables' counts gives StepReport.notes with exactly one note that has text like 'customers.notes email 12 of 1000' for each entry<br>a timed_out entry shows the rule and column with the time-limit wording and no hit numbers<br>sampled_pii=() gives StepReport.notes with no Sampled PII Warning note (the existing likely-PII note is unaffected)<br>the order of entries in the note stays the same when the counts tuple is shuffled (sorted by table, column, rule) | One note per table, so a 3-table Step prints 3 warning lines (plausible: the formatter is called inside the per-table loop)<br>Entries appear in counter insertion order, so the note text differs between SQL and Mongo for the same data | 8 |
| note-survives-check-failure | When the Step's load Checks fail after sync() returned counts (CheckFailedError or VolumeAnomalyError raised by _raise_if_failed), the StepReport with status CHECK_FAILED still carries the note. Today PlannedStep._sync adds result.notes only on the success path, so this needs explicit wiring. 10 = both error classes are tested; below 7 = the note is lost on failure. | a test with a RecordingSync whose load_facts fail a load Check, and whose sampled_pii is non-empty, gets a StepReport with status CHECK_FAILED whose notes include the Sampled PII Warning<br>the same holds for a volume anomaly failure (VolumeAnomalyError)<br>on the failure path, the likely-PII name note, when present, still comes before the sampled note | The note is added only where StepOutcome is built at the end of _sync, so a failed row-count Check drops it (plausible: it copies how result.notes behave today)<br>Wiring is added for CheckFailedError, but VolumeAnomalyError is raised from a different branch and misses it | 8 |
| outcome-unchanged | A Step with sampled_pii hits has the same StepStatus, CheckResults, rows_loaded and run exit code as the same Step with sampled_pii=(), and its Step Fingerprint and Settings Marker are unchanged. 10 = a paired test compares both runs field by field; below 7 = the warning is a CheckResult or changes the fingerprint. | a test runs the same Step with and without seeded counts and asserts equal status, checks, rows_loaded and exit code<br>no CheckResult and no CheckName value is added for the warning (grep -n 'SAMPLED' src/adops/domain/checks.py returns nothing)<br>a regression test asserts that the Step Fingerprint and Settings Marker computed for the Step are identical with and without seeded counts | The warning is modelled as a WARN CheckResult, which then shows in the 'check ... :' lines and in Check counts<br>A test asserts only the status, while the exit code changes because a warning flag is set on RunResult | 8 |
| no-value-on-any-surface | The note travels through the existing StepReport.notes path to the CLI result lines (run_command.result_lines), the Run Log record and OTel export_result_lines. A test proves no seeded Source value appears on any of them. 10 = the result lines, the Run Log record and the OTel exporter's input are each asserted; 8 = two of the three; below 7 = only StepReport is checked. | a test feeds a Step result through adops.interface.run_command.result_lines and finds the note on an indented line under the Step line<br>the same result passes through the Run Log record builder and the OTel exporter's export_result_lines input, and each contains the note text<br>a sentinel value seeded into the test's source rows or facts is absent from all three outputs<br>MCP run_status reuses the same result lines (state the reading in the test docstring or assert it), so the no-value test covers it | Only StepReport.notes is asserted, so a later surface that filters notes by prefix could silently drop the warning<br>The note includes a sample snippet such as 'e.g. j***@example.com', leaking part of a value | 8 |
| port-and-layer | SyncResult gets a defaulted sampled_pii field after child_load_facts, so existing positional constructions keep working. The field is typed with the domain SampledPiiCount, and LoadFacts is unchanged. run_pipeline.py does the formatting and imports no regex or dlt. 10 = no existing SyncResult call site is edited; below 7 = a positional caller breaks, or the type is imported from infrastructure. | the existing `SyncResult(rows_loaded, load_facts, tuple(notes), child_load_facts)` call in src/adops/infrastructure/dlt_sync.py compiles unchanged<br>grep -n 'sampled_pii' src/adops/application/ports.py shows the field inside SyncResult and not inside LoadFacts<br>ports.py imports SampledPiiCount from adops.domain.pii<br>uv run pytest tests/unit/application/test_application_purity.py passes | sampled_pii is inserted before notes, so dlt_sync's positional call passes notes into sampled_pii<br>The note wording is built in dlt_sync.py and passed through SyncResult.notes, splitting the wording across layers | 8 |

Healer hint: The likeliest miss is the note being lost when _raise_if_failed raises inside _sync; attach the formatted note to the CheckFailedError before it is raised, exactly as __call__ does for the likely-PII note.

</details>

### Phase 4 — Count Built-in Rule matches in SQL Sync rows

Technical ID: `sample-sql-sync-rows` · Sync PII protection · infrastructure · medium

**Goal** — Make every SQL Sync table (MySQL, SQL Server, and the shared dlt path used by Postgres) count Match Counts in its row map while rows load, and return them in SyncResult.sampled_pii, proven against real MySQL and SQL Server.

**Why** — SQL rows already pass through a per-table dlt row map before load, but that map is only attached when a table has pii: columns, so unmarked tables are never seen. Attaching a counting map to every table, which returns each row unchanged, samples data without an extra Source query and only sees the new rows an Incremental run loads.

**Changes**
- In DltSync.sync create one PiiSampleCounter per table per sync() call (never stored on the DltSync instance) using is_unmarked_column for that SyncTable.
- Pass the counter through _load_table into _resource and always add a counting map (resource.add_map) that calls row_seen and observe for each column and returns the row unchanged; keep the existing apply_row PII map for tables with pii: columns and run counting before treatment so marked columns are simply skipped.
- Collect counts from all table counters into SyncResult(sampled_pii=...).
- Write the new module tests/unit/infrastructure/test_dlt_sync_pii_sample.py on the sqlite source: tables with and without pii: columns, primary key and cursor never counted, Incremental run counting only new rows, zero-row run producing no counts, loaded data identical with and without sampling, and a Built-in Rule timeout leaving the Sync successful.
- Add one @sql_only case to tests/connectors/test_pii.py reusing the people fixture with an email/phone in an unmarked column, asserting the Step note shows the counts and no seeded value.

**Files / areas**
- `src/adops/infrastructure/dlt_sync.py`
- `tests/unit/infrastructure/test_dlt_sync_pii_sample.py`
- `tests/connectors/test_pii.py`

**How to verify**
- Tables with and without pii: columns are sampled — tests/unit/infrastructure/test_dlt_sync_pii_sample.py: a sqlite table with no pii: setting and an email in a text column returns a SampledPiiCount for that column
- Keys excluded, only new rows counted, empty run silent — a string primary key and a string cursor holding email-shaped values produce no SampledPiiCount
- Sampling returns each row unchanged and never fails the Sync — a sqlite test compares the Warehouse rows of a table synced with the counting map against the rows loaded with sampling off (or the expected fixture), and they are equal, types included
- Infrastructure returns counts, never wording — grep -n ' of \|time limit' src/adops/infrastructure/dlt_sync.py shows no new Sampled PII Warning wording
- MySQL and SQL Server connector cases see the note — uv run pytest tests/connectors/test_pii.py -k mysql passes with the new case

**Done when** — SQL Syncs return Match Counts for Unmarked Columns in SyncResult.sampled_pii, shown as a Sampled PII Warning note in the MySQL and SQL Server connector cases. Every check under *How to verify* passes its bar.

**Depends on** — Add Built-in Rule match counter for sampled rows, Add Sampled PII Warning note to Sync Steps

**Guards**
- g7: one parametrized @sql_only case reusing the existing people fixture keeps each connector job within 15 minutes.
- g1: new unit module covers every new branch; test_dlt_sync.py is not grown.
- g11: no pragma: no cover added.
- g2: ruff clean.

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| every-sql-table-counted | DltSync attaches a counting map to every SQL table resource, not only to tables with pii: columns (today add_map runs only when pii.columns is set), and returns all counts in SyncResult.sampled_pii. 10 = sqlite tests cover a table with no pii:, a table with pii: columns and a two-table Step; below 7 = tables with no pii: setting are never counted. | tests/unit/infrastructure/test_dlt_sync_pii_sample.py: a sqlite table with no pii: setting and an email in a text column returns a SampledPiiCount for that column<br>a table with pii: {email: hash} and an unmarked `notes` column holding an email returns a count for `notes` and none for `email`<br>a two-table Step returns counts for both tables in one SyncResult.sampled_pii | The counting map is added inside the existing `if pii.columns:` block, so the common case of a table with no pii: setting never warns (plausible: it is the easiest place to add it)<br>Only the last table's counts are returned because the result is overwritten in the per-table loop | 8 |
| sample-scope | The primary key and cursor are never counted, an Incremental run counts only the rows it loads, and a run that loads zero rows produces no counts. 10 = each is tested on sqlite with explicit rows_sampled values; below 7 = an Incremental rerun counts old rows again. | a string primary key and a string cursor holding email-shaped values produce no SampledPiiCount<br>after a first Incremental run of 5 rows, adding 2 rows and running again gives rows_sampled == 2<br>a second run with no new rows returns sampled_pii == () | The counter is stored on the DltSync instance, so the second sync() call's rows_sampled includes the first call's rows (plausible: it is built once in __init__)<br>row_seen() is called per column, so rows_sampled is a multiple of the row count | 8 |
| loaded-data-unchanged | Warehouse contents after a Sync are identical with and without sampling, and PII treatments still apply to marked columns. A Built-in Rule timeout during sampling leaves the Sync successful, while a redact: column still fails on timeout as in h41. 10 = all four are tested; below 7 = any loaded value differs. | a sqlite test compares the Warehouse rows of a table synced with the counting map against the rows loaded with sampling off (or the expected fixture), and they are equal, types included<br>a hashed column still lands as its HMAC after the change<br>a test that forces has_match to return TIMED_OUT for one column gets a successful SyncResult with a timed_out count<br>an existing redact timeout test (RuleTimedOut) still fails the Sync<br>uv run pytest tests/unit/infrastructure/test_dlt_sync.py passes unchanged | The counting map returns a new dict with values converted by str(), so integers land as text<br>Counting runs after apply_row, and a redact column's redacted text is counted as unmarked | 8 |
| wording-stays-in-application | dlt_sync.py hands counts back only through SyncResult(sampled_pii=...) and builds no warning text; the note's wording lives only in run_pipeline.py. 10 = no note text in infrastructure, and a new counter per sync() call; below 7 = a note string appended to SyncResult.notes. | grep -n ' of \\|time limit' src/adops/infrastructure/dlt_sync.py shows no new Sampled PII Warning wording<br>PiiSampleCounter is created inside DltSync.sync (or a helper it calls) and never assigned to self<br>the DltSync(...) construction in src/adops/infrastructure/environment_warehouse.py is unchanged | dlt_sync formats 'email 3 of 1000' and appends it to notes, so the note shows twice once run_pipeline also formats sampled_pii | 8 |
| real-database-proof | One parametrized @sql_only case in tests/connectors/test_pii.py, reusing the people fixture, syncs an unmarked column holding an email or phone. It asserts the Step note shows table, column, rule and counts, and no seeded value. 10 = the case passes on both dialects within the job budget and asserts exact counts; 8 = it asserts the note and the absence of the value, but not exact numbers; below 7 = sqlite only. | uv run pytest tests/connectors/test_pii.py -k mysql passes with the new case<br>uv run pytest tests/connectors/test_pii.py -k mssql passes with the new case<br>the case asserts the note contains the column name, 'email' (or 'phone') and the exact hits and rows_sampled numbers for the seeded rows<br>the case asserts the seeded email or phone string appears in no note of the StepReport | The connector case asserts `any('email' in n for n in report.notes)`, which the existing likely-PII name note already satisfies for a column named `email`, so the case passes without sampling working (plausible with a column named `email`; use an unmarked column with a neutral name like `remarks`) | 8 |

Healer hint: The likeliest miss is leaving the counting map inside the `if pii.columns:` branch of _resource, or building the counter once per DltSync; always call add_map, and create a new counter per table on each sync() call.

</details>

### Phase 5 — Count Built-in Rule matches in Mongo Sync rows

Technical ID: `sample-mongo-sync-rows` · Sync PII protection · infrastructure · medium

**Goal** — Make Mongo Syncs count Match Counts for Unmarked Columns in both main and Child tables while rows are built, return them in SyncResult.sampled_pii, and prove it against real MongoDB on a draft PR with green CI. Amend ADR-0022/0023 and GLOSSARY.md, which still say values are never scanned.

**Why** — Mongo rows, including Child tables made by flattening nested arrays, all pass through one row builder (FedTable._row), so one hook there covers every table without an extra read. Without it Mongo Syncs, and especially Child tables, would silently never warn.

**Changes**
- Pass a per-loaded-table counter map from _load_documents into FedTable.resource; in FedTable._row, when a leaf value has no treatment and is a str, call observe on the counter for that loaded table (place.table) with keys '<child>.<column>' for Child tables; call row_seen once per built row so each table caps at 1,000 rows.
- Exclude main _id and the cursor path via is_unmarked_column; Child key columns added by _keys are never counted.
- Return all Mongo table counts in SyncResult.sampled_pii from _sync_documents.
- Write the new module tests/unit/infrastructure/test_mongo_feed_pii_sample.py using mongo_fakes: main and Child hits, scalar-list 'value' column, object-entry coverage, _id/cursor skip, cap, and timeout skip.
- Add one Mongo case (main plus a Child table) to tests/connectors/test_mongodb_documents.py reusing sync_orders, asserting the note's counts and that no seeded value appears.
- Amend ADR-0022 (lines saying values are never scanned/read) and ADR-0023 (sampled warning 'planned separately') to say Unmarked Columns are sampled (first 1,000 rows, Built-in Rules) with counts-only reporting; update GLOSSARY Likely-PII Name and add Sampled PII Warning and Unmarked Column terms; cite decisions.md h41 approval.
- Push the h42 branch (based on h41-pii-redaction-rules), open a draft PR, and confirm CI is green (unit, connector-mysql, connector-mssql, connector-mongo, e2e).

**Files / areas**
- `src/adops/infrastructure/mongo_feed.py`
- `src/adops/infrastructure/dlt_sync.py`
- `tests/unit/infrastructure/test_mongo_feed_pii_sample.py`
- `tests/connectors/test_mongodb_documents.py`
- `docs/adr/0022-pii-column-protection-before-load.md`
- `docs/adr/0023-redaction-rules-for-free-text-columns.md`
- `GLOSSARY.md`

**How to verify**
- Main and Child tables each get their own counts and cap — tests/unit/infrastructure/test_mongo_feed_pii_sample.py: a document with an email in a main-table field and in an array item yields one count for the main table and one for the Child table, each with the right table name
- Treated, key and non-string Mongo values are never counted — a string `_id` and a string cursor field holding emails give no count
- No extra read and no change to loaded rows — a mongo_fakes test shows the same number of find/aggregate calls with and without counting
- Counts return through SyncResult and nowhere else — the return in _sync_documents passes sampled_pii with counts for the main and Child tables
- Real MongoDB case and green CI on a draft PR — uv run pytest tests/connectors -k mongodb passes with the new case
- ADRs and Glossary say values are sampled, counts only — grep -n 'Values are never scanned' docs/adr/0022-pii-column-protection-before-load.md returns nothing

**Done when** — Mongo Syncs show a Sampled PII Warning note for main and Child Unmarked Columns in the Mongo connector case on a green draft PR, and ADR-0022/0023 plus GLOSSARY describe counts-only sampling. Every check under *How to verify* passes its bar.

**Depends on** — Add Built-in Rule match counter for sampled rows, Add Sampled PII Warning note to Sync Steps, Count Built-in Rule matches in SQL Sync rows

**Guards**
- g7: one Mongo case reusing sync_orders keeps the connector-mongo job within 15 minutes.
- g1: new unit module covers every new branch in mongo_feed.py.
- g11: no pragma: no cover added.
- g8: e2e matrix untouched; must stay green on the draft PR.
- g3/g4: doc examples use only documentation IP ranges (192.0.2.x, 203.0.113.x), no hostnames or account ids.

<details><summary>Reference — full rubric</summary>

| Dimension | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| main-and-child-counted | Mongo Syncs count Unmarked Columns of the main table and of every Child table. Counts are keyed by the loaded table (place.table), with Child columns keyed '<child>.<column>', and each table caps at 1,000 built rows. 10 = main, Child, the scalar-list 'value' column and the per-table cap are all tested; below 7 = Child tables are never counted. | tests/unit/infrastructure/test_mongo_feed_pii_sample.py: a document with an email in a main-table field and in an array item yields one count for the main table and one for the Child table, each with the right table name<br>an array of plain strings (a scalar-list Child table, column `value`) containing emails is counted under that Child table<br>1,200 documents, each with 2 array items, give rows_sampled == 1000 for the Child table and rows_sampled == 1000 for the main table<br>uv run pytest tests/unit --cov reports 100% for src/adops/infrastructure/mongo_feed.py | row_seen() is called once per document, so a Child table with 3 items per document caps at 1,000 documents (3,000 rows) and rows_sampled is wrong (plausible: the hook is placed in _document_row)<br>Child-column counts are filed under the main table name | 8 |
| mongo-exclusions | These are never counted: _id, the cursor path, Child key columns added by _keys, any column the pii: setting covers (directly or through an object entry), and non-str values (ObjectId, Decimal128, datetime, numbers). Values are observed before a treatment is applied, never after. 10 = each exclusion has a test with an email-shaped value; below 7 = redacted or hashed output is counted. | a string `_id` and a string cursor field holding emails give no count<br>Child parent-id and list-position key columns never appear in counts()<br>a field under a pii: entry on its object (e.g. `contact` hashed, with `contact.email` holding an email) gives no count<br>an ObjectId and a datetime value give no count | observe is called after treat_value, so a redact: column's output text is counted as unmarked (plausible: it is placed at the `if leaf:` assignment for all columns)<br>ObjectId is converted with str() before counting because later code turns it into text | 8 |
| mongo-data-and-reads-unchanged | Sampling adds no Mongo query, and the rows FedTable builds are identical with and without the counter. A counting error or a rule timeout never fails the Sync. 10 = fake call counts and built rows are both compared; below 7 = any built row differs. | a mongo_fakes test shows the same number of find/aggregate calls with and without counting<br>FedTable's built rows for a fixed set of documents are equal with and without a counter<br>a forced TIMED_OUT for one column still returns a successful SyncResult with a timed_out count<br>uv run pytest tests/unit/infrastructure/test_dlt_sync_mongo_incremental.py passes unchanged | The counter needs a separate read of 1,000 sample documents before the load | 8 |
| mongo-result-wiring | _sync_documents in dlt_sync.py returns every Mongo table's counts in SyncResult.sampled_pii. mongo_feed.py builds no note text, and the counter map is created per sync and per loaded table. 10 = every table's counts are collected and there is no wording in infrastructure; below 7 = Child-table counts are lost where the result is built. | the return in _sync_documents passes sampled_pii with counts for the main and Child tables<br>grep -n ' of \\|time limit' src/adops/infrastructure/mongo_feed.py shows no Sampled PII Warning wording<br>the counter map is passed into FedTable.resource as an argument, not stored in a module-level variable or a DltSync attribute | Only the main table's counter is collected into SyncResult because Child resources are built in a different loop | 8 |
| mongo-proof-and-ci | One Mongo case in tests/connectors/test_mongodb_documents.py, reusing sync_orders, shows the note for a main table and a Child table, with counts and no seeded value. The draft PR's CI is green for unit, connector-mysql, connector-mssql, connector-mongo and e2e. 10 = exact counts asserted for both tables and all checks green on the first run; below 7 = any required check is red. | uv run pytest tests/connectors -k mongodb passes with the new case<br>the case asserts the note names the main-table column and the Child-table column (e.g. `orders__items`), with their rule and counts<br>the case asserts the seeded email string appears in no note<br>gh pr checks <draft PR number> shows unit, connector-mysql, connector-mssql, connector-mongo and both e2e jobs passing | The case uses a field named `email`, so the likely-PII name note alone makes a loose `'email' in note` assertion pass without sampling working<br>The draft PR is based on main rather than h41-pii-redaction-rules, so the diff includes all of h41 and CI tests the wrong base | 8 |
| docs-describe-sampling | ADR-0022 no longer says values are never scanned, ADR-0023 no longer calls the sampled warning planned, and GLOSSARY.md defines Sampled PII Warning and Unmarked Column. All examples pass the Identifier Guard. 10 = each old sentence is replaced with the 1,000-row, Built-in-Rules, counts-only behaviour and the timeout skip; below 7 = an old 'never scanned' claim remains. | grep -n 'Values are never scanned' docs/adr/0022-pii-column-protection-before-load.md returns nothing<br>grep -n 'planned separately' docs/adr/0023-redaction-rules-for-free-text-columns.md returns nothing<br>GLOSSARY.md has '**Sampled PII Warning**' and '**Unmarked Column**' entries, and the Likely-PII Name entry mentions the sampled warning<br>uv run python scripts/identifier_guard.py passes | ADR-0022 line 44 is edited, but ADR-0023's 'still never searched' bullet still contradicts it<br>A Glossary example uses a real-looking IP outside 192.0.2.x / 203.0.113.x and the guard blocks the commit | 7 |

Healer hint: The likeliest miss is calling row_seen() once per document instead of once per built row per loaded table, which breaks Child-table caps; call row_seen where each table's row dict is completed.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| pii_redact: signatures | pii_redact.py: RULE_TIME_LIMIT = 0.1 (:22); NamedRules (:24); redact(value, rules, salt, time_limit) (:49-57); _apply (:60-70) runs compiled_pattern(rule.pattern).sub(..., timeout=time_limit) and turns TimeoutError into RuleTimedOut(name); check_rule (:73-101) catches TimeoutError from _found; _found(rule, text, time_limit) -> list[str] (:104-105) via finditer(timeout=); _passes(rule, text) -> bool (:112-113) applies the validator; compiled_pattern lru_cached (:44-46). | src/adops/infrastructure/pii_redact.py | Add a public non-raising function (e.g. has_match(rule, value, time_limit) -> hit/no-hit/timed-out) built on lazy finditer + _passes that returns on the first validated match; never reuse redact()/_apply (they raise RuleTimedOut which fails the Sync). Matched text never leaves the function. |
| domain/redaction: Built-in Rules | BUILTIN_RULES at domain/redaction.py:121-156 (email, phone, card[luhn], ip, iban); VALIDATORS :119; RuleTimedOut :86-91 carries only the name; merge_rules :159-164 lets a user rule override a built-in name; PlannedStep.pii_rules holds the merged library (run_pipeline.py:385). | src/adops/domain/redaction.py | Sampler reads domain.redaction.BUILTIN_RULES directly, in its fixed order, never merge_rules() or PlannedStep.pii_rules. |
| dlt_sync: SQL row map | _resource (dlt_sync.py:652-666) calls resource.add_map(apply_row...) only if pii.columns (:661-662). _TablePii frozen dataclass :431-438, built per table in DltSync.sync (:271-275) and _sync_documents (:358). _load_table :441-461. DltSync.sync returns SyncResult(rows_loaded, load_facts, notes) (:280). dlt MapItem applies the map per dict. dlt>=1.32,<2. | src/adops/infrastructure/dlt_sync.py | Attach a counting map to every table unconditionally, returning the row unchanged; pass a per-table mutable counter through _load_table; convert counts into SyncResult data. Incremental runs only count rows past the incremental filter; zero-row runs never call the map. Tests cover tables with and without pii columns. |
| dlt_sync: thread safety | No parallel extract configured; dlt runs sync-generator maps in the calling thread. DltSync is built per run (environment_warehouse.py:97). Dagster runs steps in-process (dagster_orchestrator.py:119-135). Parallel Run Slots are separate runs. | src/adops/infrastructure/dlt_sync.py | Create counters per sync() call and return them in SyncResult; never keep counts on the DltSync instance. |
| ports: Sync result shape | Sync.sync -> SyncResult (ports.py:142-144). SyncResult frozen dataclass ports.py:126-131: rows_loaded, load_facts, notes=(), child_load_facts={}. StepOutcome :379-384; StepReport :367-376. LoadFacts/ChildLoadFacts feed Checks. | src/adops/application/ports.py | Add a defaulted SyncResult field (e.g. sampled_pii: tuple[SampledPiiCount,...] = ()) with plain counts (table, column, rule, hits, rows_sampled, timed_out). Value type in domain/application. Never on LoadFacts. Note text formatted in application, not infrastructure. |
| conflict: SyncResult.notes lost on a load-Check failure | PlannedStep._sync: result = sync.sync(...) (run_pipeline.py:437), _raise_if_failed (:453) raises CheckFailedError before notes assembled at :460. CheckFailedError (:147-157) notes=(); only __call__ prepends pii_notes (:395-397). VolumeAnomalyError subclasses it. | src/adops/application/run_pipeline.py | Explicitly attach the sampled note to the error around :453 (or thread counts to __call__); unit test 'a Step failing a load Check still shows the sampled note'. |
| mongo: one place every row passes | Mongo rows built eagerly: FedTable.resource (mongo_feed.py:184-221) builds rows from preflight documents (:208). Every main and Child column value goes through FedTable._row (:307-342) where PII treatment is applied (:321-328). Child key columns added by _keys (:368-373). Scalar list items use column 'value'. ObjectIds already str (mongo_source.py:216-221). _load_documents (dlt_sync.py:464-483) calls fed.resource(types, pii.columns, pii.salt). Incremental reads re-include boundary documents (mongo_feed.py:226-230). | src/adops/infrastructure/mongo_feed.py | Count in FedTable._row where treatment is None and value is a leaf str: one hook covers main and Child tables. Cap rows sampled per loaded table (place.table). Exclude main '_id' and the cursor path; key Child columns as '<child>.<column>' and honour object-entry prefix coverage. 'Only new rows' is approximate on Mongo Incremental. |
| run_pipeline: LIKELY_PII_NOTE wiring | LIKELY_PII_NOTE (run_pipeline.py:124). PlannedStep.__call__ (:390-399) builds pii_notes from unmarked_source_pii and prepends to outcome.notes or error.notes. run_step (:808-834) copies notes into StepReport. CLI prints notes (interface/run_command.py:564); Run Log, OTel (run_lifecycle.py:215, :265-280) and MCP run_status consume result lines. | src/adops/application/run_pipeline.py | Add SAMPLED_PII_NOTE constant + formatter beside LIKELY_PII_NOTE; every surface gets it with no interface change. Existing tests at test_run_pipeline.py:4644-4697 stay green if the fake returns no counts by default. |
| pii_plan: unmarked columns | PiiPlan (application/pii_plan.py:27-45) via table_treatments (domain/pii.py:134-143) REMOVES keep (RAW) treatments in stage/prod and stores no untreated tables. Primary key/cursor on SyncTable; MONGODB_ID at domain/pii.py:31. Object-entry coverage in private domain.pii._covered (:298-306) used by unmarked_likely_pii (:286-295). | src/adops/application/pii_plan.py | Do not derive Unmarked Columns from PiiPlan. Add a pure domain predicate in domain/pii.py from SyncTable.pii keys (any form), primary_key, cursor and _id, reusing _covered (made public). |
| fingerprint and Settings Marker unaffected | step_fingerprint (domain/branch_environment.py:115-133) hashes step JSON + redact used_rules + dbt files; used_rules (domain/pii.py) collects only redact: names. settings_marker (domain/deploy_rerun.py:54-68); plan_marker (pii_rows.py:49-59) built from treatments. None read runtime data. | src/adops/domain/branch_environment.py | No new YAML/adops.yaml field; don't feed BUILTIN_RULES into used_rules; add one regression test that fingerprint and markers are unchanged. |
| never-fail vs redact timeout | DltSync._guarded (dlt_sync.py:383-396) turns any exception (incl. from a map) into SyncFailedError; _rule_timed_out (:419-428) names the rule. h41 tests at test_dlt_sync.py:~2450-2510. | src/adops/infrastructure/dlt_sync.py | The counting path must catch TimeoutError (and any counting error) itself and record a 'skipped on timeout' marker, never raising; build the timeout note fresh, never str(exception). |
| tests: unit files and sizes | test_dlt_sync.py 2566 lines (sqlite source); test_dlt_sync_mongo_incremental.py 580; test_mongo_feed.py 448; test_mongo_source.py 429; test_pii_redact.py 173; test_pii_rows.py 141; test_run_pipeline.py 5024 (likely-PII tests :4644-4697); test_pii_plan.py, domain/test_pii.py, test_redaction.py exist; mongo_fakes.py. | tests/unit/infrastructure/test_dlt_sync.py | Prefer new test modules (e.g. test_pii_sample.py, test_sampled_pii_notes.py) to keep the 2,500-5,000-line files from growing. |
| tests: fake Syncs | SyncResult( built in ~14 test sites incl. tests/unit/application/fakes.py RecordingSync (:213-291, sync :247-265) and FakeRunHandle.sync :951, connectors/conftest.py, test_mongodb_documents.py. | tests/unit/application/fakes.py | Default the new field; add a sampled-counts field to RecordingSync (default empty). |
| tests: connector suite structure | tests/connectors/test_pii.py (270 lines) SQL-only, sql_only parametrize over ['mssql','mysql']; people fixture with note column holding emails/cards; notes(project) helper :208; h41 redact cases :212-270. Mongo PII cases are in test_mongodb_documents.py (506 lines; sync_orders(**pii) :387, Child-table hash test :399). Postgres is not a connector Source dialect. CI connector jobs timeout 15 min (ci.yml:104,142,170). | tests/connectors/test_pii.py | SQL case in test_pii.py with @sql_only reusing people (seed a real phone/email match in an unmarked column); Mongo case (main + Child) in test_mongodb_documents.py. Postgres-as-Source is unit-covered only (sqlite path). |
| docs: sentences to amend | ADR-0022 :38 ('...by name only... neither ever reads values') and :44 ('Values are never scanned...'); ADR-0023 :32 and :34 ('Columns without a redact: entry are still never searched... sampled warning ... planned separately and will report counts only'); GLOSSARY.md :314-316 Likely-PII Name ('no value is read'; _Avoid_: PII detection, PII scan). decisions.md :290 (h40 names only), :304 (h41 counts-only approval). | docs/adr/0022-pii-column-protection-before-load.md | Docs phase edits ADR-0022:38,:44, ADR-0023:32,:34, GLOSSARY Likely-PII Name; add Sampled PII Warning and Unmarked Column terms; cite decisions.md:304. |
| guard g6/g5: purity | application may not import regex/dlt; domain only stdlib (no time/os...), pydantic, yaml, adops.domain. run_pipeline already imports BUILTIN_RULES from domain.redaction (:112). | tests/unit/application/test_application_purity.py | Matching/counting in infrastructure; counts value type, Unmarked predicate and sample-size constant in domain; note formatter in application. |
| guard g1/g11: coverage | fail_under = 100 branch coverage; only TYPE_CHECKING excluded. | pyproject.toml | Unit-test every branch: 1,000-row cap, non-str skip, PK/cursor/_id skip, object-prefix coverage, timeout skip, zero rows, Check-failure note path. |
| guard g3/g4: identifier guard | Blocks public IPv4s in .md and docs/**/*.json. Built-in ip rule examples use 192.0.2.10 and 203.0.113.7 (redaction.py:147). | scripts/identifier_guard.py | Doc/roadmap ip examples use documentation ranges only. |
| guard g7: connector job budget | Each connector job timeout 15 minutes. | .github/workflows/ci.yml | One sampled-warning case per family reusing existing fixtures. |
| needs: public validated-match function | missing: only private _found/_passes and the failing redact/_apply path. | src/adops/infrastructure/pii_redact.py | First phase adds a public non-raising match function with unit tests; redact() untouched. |
| needs: row map reports counts back | missing: map only added when pii.columns non-empty; _TablePii frozen with no counter; SyncResult has no counts field; FedTable._row has no hook. Building blocks present (in-thread maps, SyncResult single return channel). | src/adops/application/ports.py | A phase adds the defaulted SyncResult field and a per-call counter passed into _load_table/_resource and FedTable.resource. |
| needs: domain Unmarked Column predicate | missing as public function; private _covered exists; PiiPlan unusable (drops keep). | src/adops/domain/pii.py | Pure domain function deciding unmarked (table, column-key), excluding PK, cursor, _id. |
| needs: Step note path to all surfaces | present: StepOutcome.notes / CheckFailedError.notes -> StepReport.notes -> result_lines -> Run Log, OTel, MCP run_status. | src/adops/application/run_pipeline.py | No interface change; only fix CheckFailedError propagation of Sync-time notes. |
| needs: Built-in Rules and validators | present: BUILTIN_RULES, VALIDATORS, regex timeout via compiled_pattern. | src/adops/domain/redaction.py | Reuse as-is. |
| needs: h41 base branch | present: current branch h41-pii-redaction-rules at 1d6c9e5. |  | Branch h42 from h41-pii-redaction-rules; rebase onto main if PR #6 merges first. |
| needs: decision allowing value sampling | present: decisions.md:304 (h41). | docs/roadmaps/agentic-dataops/decisions.md | ADRs only catch up to it. |

## Repo guards this plan works under

| Id | Enforces | When | Defined in | Phases |
|---|---|---|---|---|
| g1 | Unit tests pass with 100% branch coverage (fail_under = 100, only 'if TYPE_CHECKING:' excluded), using a Postgres service DSN. | on pull request / push to main (unit job) | .github/workflows/ci.yml + pyproject.toml [tool.coverage] | 1, 2, 3, 4, 5 |
| g2 | ruff check must pass (rules E,F,W,I,B,UP; line-length 100; py312). | on pull request / push to main (unit job) | .github/workflows/ci.yml + pyproject.toml [tool.ruff] | 1, 4 |
| g3 | Blocks commits whose staged .md files, docs/**/*.json or site text files contain public IPv4s, EC2/private-DNS hostnames, 12-digit account ids, or values from local .env files. | pre-commit | .githooks/pre-commit -> scripts/identifier_guard.py | 5 |
| g4 | Identifier Guard runs over all tracked in-scope files (same rules as g3, minus .env values). | on pull request / push to main | .github/workflows/ci.yml (unit job) + pages.yml | 5 |
| g5 | src/adops/domain/*.py may import only stdlib (not os, sys, io, pathlib, random, time, subprocess, socket, sqlite3), pydantic, yaml and adops.domain, and must never call now/utcnow/today. | on unit test run | tests/unit/domain/test_domain_purity.py | 1 |
| g6 | src/adops/application/*.py may import only stdlib (not os, sys, io, pathlib, subprocess, socket, sqlite3), adops.domain and adops.application — so regex/dlt/pymongo stay in infrastructure. | on unit test run | tests/unit/application/test_application_purity.py | 2, 3 |
| g7 | Connector Test Suite passes against MySQL 8.4 + MariaDB 11.4 (-k mysql), SQL Server 2022 (-k mssql) and MongoDB 8 (-k mongodb), each job with a 15-minute timeout. | on pull request / push to main | .github/workflows/ci.yml (connector-mysql, connector-mssql, connector-mongo) | 4, 5 |
| g8 | Docker e2e jobs 'sync and Server on DuckDB' and 'Server on Postgres' pass within 20 minutes each. | on pull request / push to main | .github/workflows/ci.yml (e2e matrix) | 3, 5 |
| g9 | The built wheel must contain every listed demo/plain/server/github template file. | on pull request / push to main | .github/workflows/ci.yml (unit job, wheel step) | repo-wide |
| g10 | uv sync --locked: uv.lock must match pyproject.toml (a new dependency needs a lock update). | on pull request / push to main | .github/workflows/ci.yml | 2 |
| g11 | No pragma: no cover except TYPE_CHECKING; secrets reach Dagster ops only by closure, never run config. | always | docs/roadmaps/agentic-dataops/decisions.md (horizon 1) | 1, 2, 3, 4, 5 |
| g12 | Skill templates never quote a banned command (git add -A, --env stage/prod, gh release), checked by text tests in tests/. | always | docs/roadmaps/agentic-dataops/decisions.md (horizon 15) | repo-wide |

## Out of Scope

- Not-PII acknowledgment setting (user chose to accept noise).
- Tunable sample size or Rule Time Limit.
- Sampling with user pii_rules (Built-in Rules only).
- A separate preflight sample query or reservoir/LIMIT sampling.
- Sampling in adops validate (stays offline, h37).
- Assistant/MCP-driven on-demand sampling.
- Sampling for Sources not yet built (PyAirbyte etc.).
- Turning the warning into a Check or changing outcome/exit code.
- Showing any value, matched text, position or hash.
- Changing h41 redact: timeout behaviour, regex-engine port, redaction throughput work.
- PyPI release and AWS trial.
- Postgres-as-Source connector case — Postgres is not a connector Source dialect; unit-covered via sqlite
- Exact 'only new rows' sampling for Mongo Incremental boundary documents — approximate counts acceptable for a warning
- Sampling for not-yet-built Sources — those Sources do not exist yet

## Success Criteria

- Done when ALL of these hold. (1) A SQL Sync (MySQL and SQL Server proven on real databases; Postgres covered by the shared dlt code path and sqlite unit tests only, no real Postgres run) and a Mongo Sync (main and Child tables) whose Unmarked Columns hold values matching a Built-in Rule produce one Step note per Step naming table, column, rule and hits out of rows sampled, holding no Source value, matched text or hash. (2) Columns with any pii: entry (drop|hash|keep|redact), non-string values, the primary key, the Incremental cursor and Mongo _id are never counted; user pii_rules are never used for sampling. (3) Only the first 1,000 rows per table per run are sampled (fixed constant); Incremental runs count only the new rows they load (Mongo Incremental counts may include the re-read boundary documents); a zero-row run adds no sampled note. (4) Sampling adds no extra Source query and does not change loaded data, the Step Fingerprint, the Settings Marker, Check verdicts, the run outcome or the exit code. (5) A Built-in Rule hitting the Rule Time Limit while counting is skipped for that column with a counts-only note naming rule and column; the run continues; redact: columns still fail the Sync on timeout as in h41. (6) The note reaches CLI result lines, the Run Log, MCP run_status and OTel logs (stage/prod) through the existing StepOutcome notes path, in every Environment; a test asserts no sampled value appears on any surface. (7) Domain and application layers import no regex or dlt; unit line+branch coverage stays 100% with no new pragma. (8) The shared Connector Test Suite has MySQL, SQL Server and Mongo cases (Mongo incl. a Child table) seeing the note and its counts, within the 15-minute connector job budget, on a draft PR (based on the h41 branch) with green CI. (9) ADR-0022, ADR-0023 and GLOSSARY.md are amended to say values are sampled with counts-only reporting (replacing 'values are never scanned'). No release, no AWS trial.
- Add Unmarked Column rule and sample count type: domain/pii.py's Unmarked Column rule (is_unmarked_column with its SampledPiiCount type and PII_SAMPLE_ROWS constant), with 100% branch-covered unit tests.
- Add Built-in Rule match counter for sampled rows: infrastructure/pii_sample.py PiiSampleCounter (using the new non-raising pii_redact.has_match) returns per-column, per-rule Match Counts for one table, with 100% branch-covered tests.
- Add Sampled PII Warning note to Sync Steps: A Sync Step whose SyncResult carries Match Counts shows one counts-only Sampled PII Warning note in its StepReport notes, on success and on a load-Check failure, without changing the outcome.
- Count Built-in Rule matches in SQL Sync rows: SQL Syncs return Match Counts for Unmarked Columns in SyncResult.sampled_pii, shown as a Sampled PII Warning note in the MySQL and SQL Server connector cases.
- Count Built-in Rule matches in Mongo Sync rows: Mongo Syncs show a Sampled PII Warning note for main and Child Unmarked Columns in the Mongo connector case on a green draft PR, and ADR-0022/0023 plus GLOSSARY describe counts-only sampling.

## Alignment Preview

Accepted on the first preview. Five concerns were raised and fixed before the gate: Mongo Incremental counts may include re-read boundary documents (done-bar reworded); Postgres-as-Source is unit-covered only (done-bar reworded); the no-value test now covers the Run Log and OTel builders; the last phase opens the draft PR; the ADR/Glossary edits got an owner.

## Quality Gate

Full path, one iteration. The critic raised 0 blockers and 2 majors, both fixed by applying the critic's own fix proposals directly (no healer call):
- phase-blast-radius: the step-note phase had two deliverables (code + docs). The docs amendment and its rubric dimension moved to the last phase.
- valid-dependencies: the Mongo phase now depends on the SQL phase, because they share dlt_sync.py and its PR must carry the SQL connector cases.

Minor fixes were also applied: two phase-1 rubric lines that guessed at code were replaced, and an MCP run_status line was added to the no-value check. Accepted debt: none. Verification call: not needed. Citations: 23 of 23 confirmed. Candidate files: 38 ruled out, 0 added. Verdict: passed after the fixes.

## Cost

8 Agent calls against a budget of 9–11: memory brief, analysis, discovery, decomposition, preview concerns, rubrics, critic, plus one short follow-up asking the rubric helper to save its output. Stage 3.5 was skipped because the size cut deferred no phases. No healer or verification call was needed.

## Full analysis

Domain shape: **business** — The objective encodes data-governance rules (which columns are Unmarked, counts-only PII reporting, warnings that never become failing Checks, per-Environment surfacing); the regex work only serves those rules.

| Term | Meaning |
|---|---|
| Sampled PII Warning | One counts-only Step note per Sync Step listing table, column, Built-in Rule and hits out of rows sampled for Unmarked Columns; never a value, never fails a run, never changes the exit code. |
| Unmarked Column | A Sync table column with no pii: entry at all, excluding the primary key, Incremental cursor and Mongo _id; only its string values are sampled. |
| Sample | The first 1,000 rows per table per run, taken from rows already flowing through the row maps; no extra Source query. |
| Built-in Rules | The Redaction Rules shipped in domain/redaction.py with their validators; the only rules used for sampling. |
| Match Count | For one (table, column, rule), the number of sampled rows whose value contains at least one validated match, against rows sampled. |
| Rule Time Limit | h41's 0.1 s per-value regex limit; while sampling it skips the rule for that column with a counts-only note; it still fails the Sync for redact: columns. |
| Row Map | The per-table function applied to each row before load (apply_row via dlt add_map; Mongo feed flattening incl. Child tables); where counts are gathered. |
| Step note | A line in StepOutcome.notes that flows to CLI result lines, Run Log, MCP run_status and OTel logs (stage/prod), like LIKELY_PII_NOTE. |

**Assumptions**
- confirmed: sample from rows already flowing through the row maps; no extra Source query; Incremental runs check only new rows; zero-row runs check nothing
- confirmed: a Rule Time Limit hit while counting skips that rule for that column with a counts-only note; run continues; redact: timeout behaviour unchanged
- confirmed: no not-PII acknowledgment setting this horizon; accept the noise
- confirmed: first 1,000 rows per table per run, fixed constant in code
- confirmed: Mongo main and Child tables are both sampled
- The h41 matcher exists in infrastructure/pii_redact.py (redact, check_rule, RULE_TIME_LIMIT = 0.1) and domain/redaction.py (BUILTIN_RULES, RuleTimedOut, luhn/iban validators); no public count-matches entry point yet, so a new infrastructure function counts a rule's validated matches on one value without changing it.
- Built-in Rules only means the shipped BUILTIN_RULES definitions; a user pii_rules entry overriding a built-in name does not change what sampling uses.
- A value is a hit for a rule when at least one validated match is found; counts are per (table, column, rule): rows-with-hit out of rows sampled.
- Counts gather in the existing per-table row maps (dlt add_map in dlt_sync.py; Mongo feed flattening in mongo_feed.py) and return to SyncStepTask through the Sync port's result as plain counts; the application layer formats the note next to LIKELY_PII_NOTE.
- Unmarked Column is decided per Sync table from the PiiPlan / step.tables treatments; a string value is a Python str at row-map time; numbers, dates, bytes, nested dicts/lists are skipped.
- If the Sync fails on a Check after loading, the sampled note rides on CheckFailedError.notes like pii_notes; if the load raises before finishing, no note is promised.
- The note appears only when at least one rule has hits or a rule was skipped on timeout; no 'nothing found' note.
- Branch Environments sample like any other; dev/Branch emit no OTel per h22.
- h41's draft PR #6 (branch h41-pii-redaction-rules) is the base.
- confirmed: Built-in Rules only; text values only; note only when something matched or a rule was skipped; every Environment (OTel stage/prod only); no fingerprint/marker change; amend ADR-0022/0023, no new ADR; done bar as h41; branch from h41-pii-redaction-rules

**Risks**
- Never-fail collides with h41's timeout-fails-the-Sync: the sampling path must catch its own timeout while redact: keeps failing; shared _apply/redact code could leak a failure or weaken redact.
- Value leakage via rule name, exception message (RuleTimedOut text, regex errors) or debug log; every surface needs a no-value test.
- ADR-0022/0023 say values are never scanned and h40 says Sync-run warnings are names only; superseded by the h41 counts-only decision but docs must be amended.
- Throughput: every Built-in Rule on every string column of 1,000 rows adds CPU; worst case 1,000 x columns x rules x 0.1 s.
- Row maps run inside dlt extraction, possibly in a worker thread/process; counts must reach the application reliably and not be shared across concurrent Pipelines on parallel Run Slots.
- Mongo Child tables are made in flattening; if sampling is not wired at Child level they are silently skipped.
- Noise: Built-in Rules will warn on non-PII free text and there is no silencer this horizon.
- 100% branch coverage of the counter plus Sync-port plumbing for SQL and Mongo may push past 3-5 phases.
- The connector job's 15-minute budget may not fit three more cases.
- Vision drift: post-v1 data-governance track; tie to the 'no output contains a secret value' safety stance.

**Success definition** — Done when ALL of these hold. (1) A SQL Sync (MySQL and SQL Server proven on real databases; Postgres covered by the shared dlt code path and sqlite unit tests only, no real Postgres run) and a Mongo Sync (main and Child tables) whose Unmarked Columns hold values matching a Built-in Rule produce one Step note per Step naming table, column, rule and hits out of rows sampled, holding no Source value, matched text or hash. (2) Columns with any pii: entry (drop|hash|keep|redact), non-string values, the primary key, the Incremental cursor and Mongo _id are never counted; user pii_rules are never used for sampling. (3) Only the first 1,000 rows per table per run are sampled (fixed constant); Incremental runs count only the new rows they load (Mongo Incremental counts may include the re-read boundary documents); a zero-row run adds no sampled note. (4) Sampling adds no extra Source query and does not change loaded data, the Step Fingerprint, the Settings Marker, Check verdicts, the run outcome or the exit code. (5) A Built-in Rule hitting the Rule Time Limit while counting is skipped for that column with a counts-only note naming rule and column; the run continues; redact: columns still fail the Sync on timeout as in h41. (6) The note reaches CLI result lines, the Run Log, MCP run_status and OTel logs (stage/prod) through the existing StepOutcome notes path, in every Environment; a test asserts no sampled value appears on any surface. (7) Domain and application layers import no regex or dlt; unit line+branch coverage stays 100% with no new pragma. (8) The shared Connector Test Suite has MySQL, SQL Server and Mongo cases (Mongo incl. a Child table) seeing the note and its counts, within the 15-minute connector job budget, on a draft PR (based on the h41 branch) with green CI. (9) ADR-0022, ADR-0023 and GLOSSARY.md are amended to say values are sampled with counts-only reporting (replacing 'values are never scanned'). No release, no AWS trial.
