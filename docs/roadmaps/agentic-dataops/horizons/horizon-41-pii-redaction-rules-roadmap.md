# Horizon 41 — PII redaction rules for free-text columns

## 🎯 What are we trying to achieve?

Let a Pipeline owner hide personal data (emails, phone numbers, card numbers, IP addresses, IBANs) *inside* free-text Sync columns before anything reaches the Warehouse. Owners name regex rules in `adops.yaml` (`pii_rules`), or use five built-in rules, and attach them to a column with `pii: {column: {redact: [rules]}}`. `adops validate` checks each rule against its own examples. Changing a column's redaction reloads its table, a deploy reruns only the Pipelines that use an edited rule, and a per-value time limit stops a badly written pattern from hanging a Sync.

## 🧠 Why does this change need to happen?

Horizon 40 can only drop, hash or keep a *whole* column. A free-text column such as `notes` or `comment` holds useful text with personal data mixed in. Today the only choices are to load it raw or destroy it. Redaction keeps the text and replaces only the matched pieces. Python's built-in regex has no time limit, so a user rule could hang a Sync forever, which is why the `regex` library is added.

## At a glance

- **Phases:** 7 (the hard ceiling; kept by user choice)
- **Complexity:** High. It touches settings, domain rules, both row writers (SQL and Mongo), the saved PII record, deploy fingerprints and validate.
- **Main risk:** after this change, rule-definition edits must reach both the saved per-column record and the Step Fingerprint. If either path misses them, an edit silently reruns or reloads nothing.
- **Target:** 100% unit line+branch coverage, plus real MySQL / SQL Server / MongoDB connector cases green on a draft PR. No release.
- **Testing focus:** byte-identical h40 fingerprints and markers; values and the salt never appear in errors; a deterministic timeout test; checksum-gated replacement; any redaction change reloads, loosening included.

## Order of work

```
Phase 1 — Add Redaction Rules and redact column setting
        ↓  (needs: Add Redaction Rules and redact column setting)
Phase 2 — Add regex redaction engine with per-value time limit
        ↓  (needs: Add Redaction Rules and redact column setting, Add regex redaction engine with per-value time limit)
Phase 3 — Check Redaction Rules in adops validate
        ↓  (needs: Add Redaction Rules and redact column setting, Add regex redaction engine with per-value time limit)
Phase 4 — Redact column values in SQL and Mongo Syncs
        ↓  (needs: Add Redaction Rules and redact column setting, Redact column values in SQL and Mongo Syncs)
Phase 5 — Reload a table when its redaction changes
        ↓  (needs: Add Redaction Rules and redact column setting)
Phase 6 — Add used rule definitions to Step Fingerprint
        ↓  (needs: Redact column values in SQL and Mongo Syncs, Reload a table when its redaction changes, Add used rule definitions to Step Fingerprint, Check Redaction Rules in adops validate)
Phase 7 — Test redact against real databases and document it
```

```mermaid
graph TD
  redaction_rule_model["1. Add Redaction Rules and redact column setting (redaction-rule-model)"]
  regex_rule_engine["2. Add regex redaction engine with per-value time limit (regex-rule-engine)"]
  validate_redaction_rules["3. Check Redaction Rules in adops validate (validate-redaction-rules)"]
  redact_rows_before_load["4. Redact column values in SQL and Mongo Syncs (redact-rows-before-load)"]
  reload_on_redaction_change["5. Reload a table when its redaction changes (reload-on-redaction-change)"]
  fingerprint_used_rules["6. Add used rule definitions to Step Fingerprint (fingerprint-used-rules)"]
  redact_connector_proof["7. Test redact against real databases and document it (redact-connector-proof)"]
  redaction_rule_model --> regex_rule_engine
  redaction_rule_model --> validate_redaction_rules
  regex_rule_engine --> validate_redaction_rules
  redaction_rule_model --> redact_rows_before_load
  regex_rule_engine --> redact_rows_before_load
  redaction_rule_model --> reload_on_redaction_change
  redact_rows_before_load --> reload_on_redaction_change
  redaction_rule_model --> fingerprint_used_rules
  redact_rows_before_load --> redact_connector_proof
  reload_on_redaction_change --> redact_connector_proof
  fingerprint_used_rules --> redact_connector_proof
  validate_redaction_rules --> redact_connector_proof
```

### Phase 1 — Add Redaction Rules and redact column setting

Technical ID: `redaction-rule-model` · PII protection · domain · medium

**Goal** — Model the Redaction Rule library, the five Built-in Rules, the checksum Validators and the pii: {column: {redact: [rules]}} form as pure domain types and rules, so every later phase works from one shared definition.

**Why** — Every later phase (the rule engine, adops validate, the Sync row maps, the table reload and the Step Fingerprint) needs the same notion of what a Redaction Rule is and which rules a column uses. Defining it once in the pure domain layer, with no regex engine and no clock, keeps the business rules testable and keeps the regex library out of the domain as the repo's purity test requires.

**Changes**

- Add a frozen RedactionRule model (extra=forbid): pattern as a plain string, a Replacement Style that is one of token | hash | mask (with mask character and number of trailing characters kept) | fixed (with the literal text), an optional Validator luhn | iban, and match / no_match Rule Example lists
- Add pure Luhn and IBAN mod-97 checksum functions (string arithmetic only) that a matched value must pass when the rule names a Validator
- Ship the Built-in Rules email, phone, card (Validator luhn), ip and iban as domain data in the same RedactionRule form, each with match and no_match examples
- Add an optional top-level pii_rules map to ProjectSettings (name -> RedactionRule) and a merge function where a user rule of the same name replaces the Built-in Rule and reports which names were overridden
- Widen SyncTable.pii values from drop | hash | keep to that string or a frozen RedactSetting {redact: [rule names], at least one}; keep string settings dumping byte-identically so existing Step Fingerprints do not change
- Add a resolve function that turns a column's rule names into an ordered tuple of full rule definitions, raising a domain error that names the unknown rule
- Add a Redaction treatment value holding those resolved definitions with a canonical JSON form, and a redaction_changed(saved, current) rule where any difference (including a saved record with no redaction) counts as a Redaction Change, loosening included
- Make the Branch keep re-sync helpers and the likely-PII name check treat a redact column as marked and never as keep
- Test that the existing primary key, Incremental cursor, Mongo _id, type-pin and rename-target refusals also refuse redact, and that a pii_rules edit leaves the Settings Marker unchanged
- Make tightened_columns (and its _STRICTNESS ranking) consider only drop/hash/keep treatments and skip Redaction treatments, so the h40 tightening comparison never sees a redact value

**Files / areas**

- `src/adops/domain/redaction.py` (new)
- `src/adops/domain/pii.py`
- `src/adops/domain/pipeline.py`
- `src/adops/domain/environment.py`
- `tests/unit/domain/test_redaction.py` (new)
- `tests/unit/domain/test_pii.py`
- `tests/unit/domain/test_deploy_rerun.py`

**How to verify**

- **A redact column gets its own treatment everywhere pii: values are read** — A test in tests/unit/domain/test_pii.py or test_redaction.py calls table_treatments on a table with pii: {notes: {redact: [email]}} and asserts the notes column maps to a Redaction treatment, not PiiTreatment.HASH
- **String pii settings and adops.yaml without pii_rules keep their old bytes** — A test asserts canonical_step_json of a Sync Step with pii: {email: hash} equals a literal JSON string containing "pii":{"email":"hash"} (no added keys such as null redact fields)
- **Built-in Rules, Luhn and IBAN checksums are correct at their edges** — test_redaction.py asserts the Built-in Rule names are exactly email, phone, card, ip, iban and that card names Validator luhn
- **Rule merge, resolve and Redaction Change follow the stated rules** — A test merges pii_rules {email: <custom rule>} and asserts the merged email is the custom one and the overridden names are exactly {'email'}
- **redaction.py stays a pure domain module** — uv run pytest tests/unit/domain/test_domain_purity.py passes

**Done when** — src/adops/domain/redaction.py with RedactionRule, Built-in Rules, Validators, rule resolution and the Redaction Change rule, covered 100% by tests/unit/domain/test_redaction.py, and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g1: ships tests/unit/domain/test_redaction.py and extends test_pii.py / test_deploy_rerun.py so adops stays at 100% line and branch coverage
- g2: new code is ruff clean at line length 100
- g3: patterns are held as plain strings and the checksums are pure arithmetic; no regex package, time or os import enters src/adops/domain

<details><summary>Reference — full rubric</summary>

**redact-setting-never-hashes-by-accident** (minScore 8) — Every domain function that reads SyncTable.pii values handles a RedactSetting explicitly: it yields a Redaction treatment (never DROP, HASH or RAW), counts as marked, and is never keep. 10 = every reader of pii values in src/adops/domain has a test with a redact column; 8 = the treatment and keep helpers are covered but one secondary reader is only covered indirectly; minScore 8.

Pass:
- A test in tests/unit/domain/test_pii.py or test_redaction.py calls table_treatments on a table with pii: {notes: {redact: [email]}} and asserts the notes column maps to a Redaction treatment, not PiiTreatment.HASH
- has_keep_column and first_keep_sync_index return False/None for a table whose only pii entry is redact (test asserts it)
- unmarked_likely_pii does not list an `email` column marked with redact (test asserts it)
- Loading a Pipeline with pii: {email: {redact: []}} raises PipelineValidationError (at least one rule required), and {email: {redact: [email], extra: 1}} is refused (extra=forbid)
- Tests show redact on the primary key, the Incremental cursor, Mongo _id, a type-pinned column and a rename target is refused with the same message texts as drop/hash/keep (e.g. 'is the primary key; merge loads need it as it is, so pii cannot be set on it')
- tightened_columns given a saved and a current mapping that both contain a Redaction treatment returns no column for it and does not raise (test asserts it)

Failure examples:
- treatment() in pii.py still does `if setting == "drop" ... return PiiTreatment.HASH` as its fall-through, so a RedactSetting silently becomes a hashed column
- RedactSetting accepts an empty redact list, so a column is 'marked' but redacts nothing
- pii_on_keys is covered for redact but mongodb_pii_problems is not tested with a redact value

**existing-fingerprints-and-marker-unchanged** (minScore 8) — Widening SyncTable.pii and adding pii_rules must not change canonical_step_json for any existing Step or the Settings Marker for an adops.yaml without pii_rules, so an upgrade reruns nothing. 10 = both proven by tests comparing against a literal hash or JSON string captured before the change; 8 = proven by equality between two computations that both go through the new code; minScore 8.

Pass:
- A test asserts canonical_step_json of a Sync Step with pii: {email: hash} equals a literal JSON string containing "pii":{"email":"hash"} (no added keys such as null redact fields)
- tests/unit/domain/test_deploy_rerun.py has a test that two adops.yaml texts differing only in a pii_rules entry give the same settings_marker for stage
- An existing literal-marker test in test_deploy_rerun.py (the one asserting the marker computed before pii_salt_env) still passes unchanged

Failure examples:
- pii values are typed as a union model whose dump writes {"setting": "hash"} or adds "redact": null, changing every saved Step Fingerprint
- pii_rules is dumped with model_dump(mode="json") defaults so ProjectSettings without it now includes "pii_rules": {} in some payload
- The test compares two values that both use the new dump, so it would pass even if the byte form changed

**builtin-rules-and-validators-correct** (minScore 7) — The five Built-in Rules exist in the RedactionRule form with match and no_match examples, and the Luhn and IBAN mod-97 functions are correct on valid, invalid and malformed input. 10 = checksum tests include separators/spaces, lowercase IBAN letters, non-digit input and a one-digit-off card; 8 = valid and invalid cases only; minScore 7.

Pass:
- test_redaction.py asserts the Built-in Rule names are exactly email, phone, card, ip, iban and that card names Validator luhn
- Every Built-in Rule has at least one match and one no_match example (test iterates them)
- luhn accepts a standard test card number and rejects the same number with its last digit changed; it returns False (not raises) on non-digit text
- iban accepts a valid IBAN written with spaces and rejects one with a changed check digit; a too-short string returns False

Failure examples:
- The Luhn function raises ValueError on a value containing spaces or dashes, so a matched '4111 1111 ...' crashes the Sync instead of being checked
- IBAN check upper-cases nothing, so a lowercase IBAN fails validation and leaks through
- card has no no_match example, so a pattern matching any 16 digits passes validate

**rule-merge-resolve-and-change** (minScore 8) — merge lets a user rule replace a Built-in Rule by name and reports the overridden names; resolve keeps the column's listed order and names an unknown rule; redaction_changed reports any difference, loosening and a missing saved record included. 10 = order sensitivity and the no-saved-record case are both tested; 8 = all three functions tested on the main path; minScore 8.

Pass:
- A test merges pii_rules {email: <custom rule>} and asserts the merged email is the custom one and the overridden names are exactly {'email'}
- resolve(['email', 'nope'], library) raises a domain error whose message contains 'nope'
- redaction_changed(None, current_redaction) is True, and redaction_changed(saved, same) is False
- Removing one rule from a column's list (loosening) and reordering the list both make redaction_changed True
- The canonical JSON of a Redaction treatment is identical for two equal rule definitions built in different field orders

Failure examples:
- resolve sorts rule names, so [email, phone] and [phone, email] look identical though they redact differently
- redaction_changed only reports added rules (tightening), copying the h40 tightened_columns logic
- merge silently drops the overridden-names report, so phase validate-redaction-rules cannot warn

**domain-layer-purity** (minScore 9) — src/adops/domain/redaction.py and the pii.py / pipeline.py / environment.py edits import only what the domain purity test allows; patterns are plain strings, never compiled. 10 = no `re` compile of user patterns either; 8 = purity test passes; minScore 9.

Pass:
- uv run pytest tests/unit/domain/test_domain_purity.py passes
- grep -n "import regex\|import time\|re.compile" src/adops/domain/redaction.py returns nothing
- RedactionRule.pattern is typed str and stored as written in adops.yaml

Failure examples:
- redaction.py validates the pattern with re.compile inside a pydantic validator, pulling regex semantics (and a second, different engine) into the domain
- The Rule Time Limit constant is defined in domain with a time.monotonic helper

Healer hint: If tests fail on redact columns being hashed, the fall-through in pii.treatment() is still mapping any non-drop/non-keep value to HASH — add an explicit RedactSetting branch before it and re-run test_pii.py.

</details>

### Phase 2 — Add regex redaction engine with per-value time limit

Technical ID: `regex-rule-engine` · PII protection · infrastructure · medium

**Goal** — Run Redaction Rules against string values with the third-party regex library under a per-value Rule Time Limit, apply each Replacement Style, and check a rule's pattern and Rule Examples.

**Why** — Matching and replacing text needs a real regex engine, and a badly written pattern can run for minutes on one value; the third-party regex library can stop a single match after a time limit, which Python's built-in re cannot. Keeping this engine in the infrastructure layer lets the domain and application stay free of regex and clock code.

**Changes**

- Add regex to [project].dependencies (always installed, no extra) and relock uv.lock
- Compile each rule pattern once with the regex library and cache it by pattern text
- Add redact(value, rules, salt) that, for string values only, applies the rules in the listed order and replaces each match whose Validator passes (or every match when there is none): token writes a marker naming the rule such as <email>, hash writes the HMAC-SHA256 hex of the match keyed by the existing pii_salt_env salt, mask keeps the configured trailing characters, fixed writes the literal; non-string values pass through unchanged
- Run every match under a per-value Rule Time Limit (a constant, about 100 ms) via the library's timeout argument, and turn a timeout into a RuleTimedOut error defined in the domain whose message names the rule and never the value or salt
- Add check_rule(name, rule) returning problems for a pattern that does not compile, a match example that does not match or fails its Validator, and a no_match example that matches
- Test every Built-in Rule's examples through check_rule, and test the timeout deterministically with a tiny time limit on a known catastrophic pattern rather than relying on machine speed
- Run check_rule example matching under the same Rule Time Limit, so a catastrophic pattern makes check_rule report a timeout problem naming the rule instead of hanging adops validate

**Files / areas**

- `pyproject.toml`
- `uv.lock`
- `src/adops/infrastructure/pii_redact.py` (new)
- `src/adops/domain/redaction.py`
- `tests/unit/infrastructure/test_pii_redact.py` (new)

**How to verify**

- **Each Replacement Style writes exactly the documented text** — A test asserts redact('mail a@b.io now', [email token rule], salt) == 'mail <email> now'
- **A match is replaced only when its Validator passes** — A test with the Built-in card rule redacts a Luhn-valid number and leaves a Luhn-invalid 16-digit number unchanged in the same value
- **Rule Time Limit fires deterministically and leaks nothing** — tests/unit/infrastructure/test_pii_redact.py has a test using a pattern like (a+)+$ on 'a'*N+'!' with a time limit small enough that it fails in well under 1 s, and asserts RuleTimedOut is raised
- **check_rule reports every bad rule shape** — check_rule on pattern '(' returns a problem and does not raise
- **regex is a core dependency and locked** — grep -n regex pyproject.toml shows it under [project] dependencies, not under optional-dependencies

**Done when** — src/adops/infrastructure/pii_redact.py providing redact() with the Rule Time Limit and check_rule(), covered 100% by tests/unit/infrastructure/test_pii_redact.py, and every check under *How to verify* passes its bar.

**Depends on** — Phase 1 (Add Redaction Rules and redact column setting)

**Guards**

- g1: ships tests/unit/infrastructure/test_pii_redact.py with a deterministic timeout test; coverage stays 100%
- g2: ruff clean
- g3: the RuleTimedOut error type lives in domain with no time or regex import; regex and timing stay in infrastructure

**Rollback** — Remove the regex dependency from pyproject.toml and relock if a later phase drops the engine.

<details><summary>Reference — full rubric</summary>

**replacement-styles-exact-output** (minScore 8) — redact() applies rules in listed order and writes token, hash, mask and fixed output exactly; non-string values pass through by identity. 10 = tests assert exact output strings for every style including multiple matches in one value and a mask on a match shorter than the kept tail; 8 = one exact assertion per style; minScore 8.

Pass:
- A test asserts redact('mail a@b.io now', [email token rule], salt) == 'mail <email> now'
- A hash-style test asserts the replacement equals hmac.new(salt.encode(), match.encode(), hashlib.sha256).hexdigest() for the matched text only, not the whole value
- A mask test keeping 4 characters asserts a card match becomes mask characters plus its last 4 digits, and a match shorter than 4 is fully kept or fully masked as the code documents (tested either way)
- redact(12345, rules, salt), redact(None, ...) and redact({'a': 'x@y.io'}, ...) return the input unchanged
- A value with two matches of one rule has both replaced; a test with two rules shows the second rule sees the first rule's output

Failure examples:
- hash style hashes the whole cell instead of each match, so surrounding free text is lost
- mask with keep=4 on a 3-character match slices with a negative index and returns the match unmasked
- redact on a dict value json-dumps it and returns a string, changing a Mongo object column's type

**validator-gates-replacement** (minScore 8) — With a Validator, only matches passing the checksum are replaced; others stay as written. 10 = test includes a value holding both a valid and an invalid card number and asserts only the valid one changes; 8 = separate valid/invalid tests; minScore 8.

Pass:
- A test with the Built-in card rule redacts a Luhn-valid number and leaves a Luhn-invalid 16-digit number unchanged in the same value
- The IBAN rule test leaves a string with a wrong check digit unchanged

Failure examples:
- The Validator is checked once per value (any match valid -> replace all), so an order number next to a card is redacted too
- The Validator receives the match with spaces and fails every formatted card number, so formatted cards leak

**time-limit-deterministic-and-sanitized** (minScore 8) — Every match runs under the regex library's timeout; a timeout raises the domain RuleTimedOut naming the rule only. 10 = test uses a tiny injected limit on a known catastrophic pattern, asserts the message excludes both the value and the salt, and the check_rule path reports a timeout problem; 8 = redact timeout tested, check_rule timeout tested without the leak assertions; minScore 8.

Pass:
- tests/unit/infrastructure/test_pii_redact.py has a test using a pattern like (a+)+$ on 'a'*N+'!' with a time limit small enough that it fails in well under 1 s, and asserts RuleTimedOut is raised
- The test asserts the RuleTimedOut message contains the rule name and does not contain the input value or the salt
- check_rule on the same catastrophic rule with a long no_match example returns a problem mentioning the rule and timing out, and returns (does not hang)
- RuleTimedOut is defined under src/adops/domain/ and uv run pytest tests/unit/domain/test_domain_purity.py passes

Failure examples:
- The timeout is passed to compile() instead of to each search/sub call, so it never fires
- The test relies on machine speed with the production 100 ms limit and flakes in CI
- RuleTimedOut's message is built with f'{rule} timed out on {value!r}', leaking the personal data it was meant to hide
- check_rule runs examples without a timeout, so adops validate hangs on a catastrophic user rule

**check-rule-problems** (minScore 8) — check_rule returns one problem per defect: uncompilable pattern, match example not matching or failing its Validator, no_match example matching. 10 = each defect tested separately and a rule with two defects returns two problems; 8 = each defect tested; minScore 8.

Pass:
- check_rule on pattern '(' returns a problem and does not raise
- A match example that the pattern matches but whose Validator fails is reported
- Every Built-in Rule passes check_rule with no problems (parametrised test over the built-ins)
- Compiled patterns are cached: a test or a cache_info() check shows the same pattern text compiles once

Failure examples:
- check_rule uses fullmatch for examples while redact uses search, so an example 'passes' validate but behaves differently at run time
- An uncompilable pattern raises regex.error out of check_rule instead of returning a problem

**dependency-declared-in-core** (minScore 9) — regex is in [project].dependencies (not an optional extra) and uv.lock is updated so a plain install can run redact. 10 = lock check passes and the import is only in infrastructure; minScore 9.

Pass:
- grep -n regex pyproject.toml shows it under [project] dependencies, not under optional-dependencies
- uv lock --check exits 0
- grep -rn "import regex" src/adops returns only src/adops/infrastructure/ files

Failure examples:
- regex is added to a dev group only, so tests pass but an installed adops crashes on the first redact run
- pyproject.toml is edited but uv.lock is not, so CI's locked install fails

Healer hint: If the timeout test flakes or never fires, pass the time limit as a parameter defaulting to the constant, give the test a tiny value, and make sure timeout= is passed on each search/sub call rather than on compile.

</details>

### Phase 3 — Check Redaction Rules in adops validate

Technical ID: `validate-redaction-rules` · Project validation · interface · small

**Goal** — Make adops validate fail, naming the rule and the example, on bad patterns, failing Rule Examples, invalid Replacement Style parameters and unknown rule names on a column, and warn when a user rule overrides a Built-in Rule.

**Why** — A rule that silently matches nothing lets personal data through, so a Pipeline owner must learn about it before any run. adops validate already loads adops.yaml next to each Pipeline, so it is the natural place to run the rule examples and to check that every column names a rule that exists.

**Changes**

- Run check_rule over the merged rule library (Built-in Rules plus pii_rules) when adops.yaml loads, reporting each problem as a validate failure that names the rule and the example
- Report invalid Replacement Style parameters (for example a mask without a keep count) as validate failures through the settings model errors
- For each Pipeline, fail when a redact column names a rule that is not in the merged library, in the existing '<relative path>: ...' problem format
- Add a warning for every user rule that replaces a Built-in Rule, since it changes every column using that name
- Change the likely-PII name warning text to list redact next to drop, hash and keep

**Files / areas**

- `src/adops/interface/validate_command.py`
- `tests/unit/interface/test_validate_pii_rules.py` (new)
- `tests/unit/interface/test_validate_command.py`

**How to verify**

- **Bad rules make adops validate exit 1 naming rule and example** — tests/unit/interface/test_validate_pii_rules.py runs validate on a project whose adops.yaml has pii_rules with a no_match example the pattern matches, and asserts exit code 1 and stderr containing the rule name and that example text
- **A column naming a missing rule fails in the existing problem format** — A test asserts a stderr line beginning with 'pipelines/<file>.yaml: ' that contains the unknown rule name and the column
- **Override warnings and the new likely-PII text are warnings only** — A test with pii_rules overriding email (valid examples) asserts exit code 0 and a stderr line starting 'Warning: ' that names email
- **validate calls the engine; it does not re-implement it** — grep -n "import regex\|re.compile\|luhn" src/adops/interface/validate_command.py returns nothing

**Done when** — adops validate reporting Redaction Rule problems and unknown rule names, proven by tests/unit/interface/test_validate_pii_rules.py, and every check under *How to verify* passes its bar.

**Depends on** — Phase 1 (Add Redaction Rules and redact column setting), Phase 2 (Add regex redaction engine with per-value time limit)

**Guards**

- g1: ships tests/unit/interface/test_validate_pii_rules.py; coverage stays 100%
- g2: ruff clean

<details><summary>Reference — full rubric</summary>

**rule-problems-fail-validate** (minScore 8) — Each check_rule problem and each invalid Replacement Style parameter becomes a validate problem on adops.yaml that names the rule and, where relevant, the example; validate exits 1. 10 = tests cover bad pattern, failing match example, matching no_match example, mask without keep count, and an overridden Built-in Rule whose override breaks its examples; 8 = all but the override case; minScore 8.

Pass:
- tests/unit/interface/test_validate_pii_rules.py runs validate on a project whose adops.yaml has pii_rules with a no_match example the pattern matches, and asserts exit code 1 and stderr containing the rule name and that example text
- A pattern that does not compile is reported as a problem, not a traceback
- A mask rule without its keep count is reported through the adops.yaml settings error path (stderr line starts with 'adops.yaml:')
- With problems in adops.yaml, Pipeline-level checks that need the rule library are not run on a half-built library (no traceback, no duplicate unknown-rule errors)

Failure examples:
- check_rule problems are appended to report.warnings, so validate prints them but exits 0
- check_rule runs only on user rules, so a user rule that overrides email with a broken pattern is never checked
- A bad adops.yaml rule also produces 'unknown rule' errors on every column using it, burying the real problem

**unknown-rule-on-column** (minScore 8) — A redact column naming a rule absent from the merged library fails validate with a '<relative path>: ...' problem naming the Step, table, column and rule. 10 = also covers a Child-table key like orders__items.note and a rule only defined in pii_rules (passes); 8 = main-table case; minScore 8.

Pass:
- A test asserts a stderr line beginning with 'pipelines/<file>.yaml: ' that contains the unknown rule name and the column
- A column naming a rule defined only in pii_rules passes validate (exit 0)
- A column naming a Built-in Rule with no pii_rules section at all passes validate

Failure examples:
- The unknown-rule check resolves against the Built-in Rules only, so a valid pii_rules-defined rule is reported as unknown
- The problem is reported without the pipeline file path, breaking the existing format that the Assistant parses

**warnings-dont-fail** (minScore 8) — A user rule replacing a Built-in Rule prints 'Warning: ...' on stderr and does not change the exit code; the likely-PII warning text lists redact. 10 = both asserted with exit code 0; minScore 8.

Pass:
- A test with pii_rules overriding email (valid examples) asserts exit code 0 and a stderr line starting 'Warning: ' that names email
- The likely-PII warning test asserts the text '(drop, hash, keep or redact)' or equivalent listing redact, replacing the current 'has no pii: setting (drop, hash or keep)'
- Existing tests in tests/unit/interface/test_validate_command.py that assert the old likely-PII text are updated, not deleted

Failure examples:
- The override note is added to report.problems so a deliberate override blocks every deploy
- LIKELY_PII_WARNING is changed but the old assertion in test_validate_command.py is removed rather than updated

**interface-layer-only** (minScore 8) — validate_command.py calls check_rule, merge and resolve from their phases and holds no regex or checksum logic of its own. 10 = no regex import and no rule logic duplicated; minScore 8.

Pass:
- grep -n "import regex\|re.compile\|luhn" src/adops/interface/validate_command.py returns nothing
- The unknown-rule check calls the domain resolve function (or its error) rather than a hand-written name lookup

Failure examples:
- validate_command.py builds its own set of built-in names to check columns, which drifts from the domain list when a rule is added

Healer hint: If unknown-rule or override tests fail, the column check is probably resolving against BUILTIN_RULES instead of the merged library from adops.yaml — load settings once, merge, and pass the merged library into the per-Pipeline check.

</details>

### Phase 4 — Redact column values in SQL and Mongo Syncs

Technical ID: `redact-rows-before-load` · PII protection · cross-cutting · medium

**Goal** — Carry each redact column's resolved rules into the Sync's PII plan and replace matches in string values row by row before dlt loads them, in SQL Sources and Mongo, Child-table columns included.

**Why** — This is the slice that actually keeps raw personal data out of the Warehouse: the run must resolve the rules, fetch the salt when a hash-style rule needs it, and rewrite every value before the loading library (dlt) writes it. It is one vertical path through the run use case and both row adapters, so it is planned as one cross-layer phase.

**Changes**

- Pass the merged rule library from ProjectSettings into build_pii_plan and store a Redaction treatment (resolved rule definitions) for each redact column, the same in every Environment and never triggering the Branch keep re-sync
- Look up the salt when any redact column uses a hash-style rule, so a missing salt stops the run before any row is written; fail before any row when a column names an unknown rule
- Call redact() from apply_row for SQL rows and from mongo_feed._row for Mongo top-level and 'child.col' Child-table columns; non-string values pass through and Mongo flattening is unchanged for them
- Include the canonical rule definitions of redact columns in the pending-load marker (plan_marker) so a load package extracted under different redaction is thrown away; drop/hash marker payloads stay byte-identical
- Make DltSync._guarded find RuleTimedOut in the error cause chain (SQL errors arrive wrapped by dlt) and fail the Sync Step with a sanitized reason naming the rule and table, never the value
- Pass merged rule library -> Redaction treatment per column through src/adops/domain/environment.py, src/adops/application/run_lifecycle.py, src/adops/application/pii_plan.py, src/adops/infrastructure/dlt_sync.py, src/adops/infrastructure/pii_rows.py, src/adops/infrastructure/mongo_feed.py, src/adops/application/document_step.py, none of which carries it today
- Make snapshot_treatments leave Redaction treatments out of the saved record for now, so a full run with a redact column completes and saves its snapshot; phase reload-on-redaction-change starts saving and comparing them

**Files / areas**

- `src/adops/application/pii_plan.py`
- `src/adops/application/run_lifecycle.py`
- `src/adops/infrastructure/pii_rows.py`
- `src/adops/infrastructure/mongo_feed.py`
- `src/adops/infrastructure/dlt_sync.py`
- `tests/unit/application/test_pii_plan.py`
- `tests/unit/infrastructure/test_pii_rows.py`
- `tests/unit/infrastructure/test_mongo_feed.py`
- `tests/unit/infrastructure/test_dlt_sync.py`
- `src/adops/application/document_step.py` (reads PiiPlan treatments via loaded_shape for Mongo facts; a Redaction treatment reaches it)
- `src/adops/domain/environment.py` (reads pii_rules added in phase redaction-rule-model)
- `src/adops/application/pii_cleanup.py` (snapshot_treatments leaves Redaction treatments out until phase reload-on-redaction-change saves them)

**How to verify**

- **Every row path rewrites redact columns before dlt sees them** — tests/unit/infrastructure/test_pii_rows.py asserts apply_row on {'notes': 'call a@b.io'} with a redact email treatment returns {'notes': 'call <email>'}
- **Missing salt or unknown rule stops the run before any row is written** — tests/unit/application/test_pii_plan.py: a plan whose only salt need is a redact column with a hash-style rule and no pii_salt_env raises PipelineValidationError with the existing text starting 'adops.yaml: pii_salt_env: pii: hashes columns in this run'
- **The pending-load marker changes with redaction and only with it** — A test asserts plan_marker({'people': {'email': PiiTreatment.HASH}}) equals the same hex string it produced before this phase (literal in the test)
- **A RuleTimedOut anywhere in the cause chain fails the Step without the value** — tests/unit/infrastructure/test_dlt_sync.py raises RuleTimedOut inside a wrapper exception (as dlt's PipelineStepFailed would) and asserts SyncFailedError text starts with 'Pipeline <name>, Step <step>, table <table>: ' and contains the rule name
- **The plan carries definitions; only infrastructure runs regex** — uv run pytest tests/unit/application/test_application_purity.py passes

**Done when** — SQL and Mongo Syncs that write redacted string values for redact columns, proven by unit tests over pii_plan, pii_rows, mongo_feed and dlt_sync, and every check under *How to verify* passes its bar.

**Depends on** — Phase 1 (Add Redaction Rules and redact column setting), Phase 2 (Add regex redaction engine with per-value time limit)

**Guards**

- g1: extends the named unit test files so every new branch is covered
- g2: ruff clean
- g4: pii_plan.py and run_lifecycle.py only import adops.domain and adops.application; the regex call stays in infrastructure

<details><summary>Reference — full rubric</summary>

**no-raw-match-reaches-load** (minScore 8) — SQL rows (apply_row) and Mongo rows (top-level and 'child.col' Child-table columns) have rule matches replaced before load; non-string values pass through. 10 = tests cover SQL, Mongo top-level, a Mongo Child-table column, and a Mongo non-string value in a redact column; 8 = SQL and Mongo top-level only; minScore 8.

Pass:
- tests/unit/infrastructure/test_pii_rows.py asserts apply_row on {'notes': 'call a@b.io'} with a redact email treatment returns {'notes': 'call <email>'}
- tests/unit/infrastructure/test_mongo_feed.py asserts a document with an orders__items.note redact column has its Child-table row's note redacted
- A Mongo test with a redact column whose value is an int or a nested object asserts the value is loaded unchanged and flattening of that object is unchanged
- Drop and hash columns in the same table still drop and hash (existing tests unchanged and passing)
- A SyncStepTask-level unit test (tests/unit/application) runs a Sync Step with a redact column through the fake Sync and asserts the run succeeds and its snapshot is saved without error

Failure examples:
- mongo_feed._row handles redact only at the top level, so Child-table columns load raw
- apply_row treats an unknown treatment type as pass-through, so a mis-built plan silently loads raw values
- A redact column on a Mongo object is stringified before redaction, changing its loaded shape

**fail-before-any-row** (minScore 8) — build_pii_plan resolves every redact column and looks up the salt when any used rule has hash style, raising before the Sync starts. 10 = tests cover a hash-style redact as the only salt user and an unknown rule name, each asserting no rows are written; 8 = plan-level raise tested; minScore 8.

Pass:
- tests/unit/application/test_pii_plan.py: a plan whose only salt need is a redact column with a hash-style rule and no pii_salt_env raises PipelineValidationError with the existing text starting 'adops.yaml: pii_salt_env: pii: hashes columns in this run'
- The same plan with pii_salt_env set but the variable unset raises MissingSecretError
- A redact column naming a rule absent from the library raises before any Sync call (test asserts the fake Sync recorded no calls)
- A token-only redact plan does not look up the salt (env without the variable succeeds)

Failure examples:
- PiiPlan.hashes still checks only PiiTreatment.HASH, so a hash-style redact rule reaches hash with salt None and fails mid-load after earlier tables were written
- The salt is looked up for every redact column, so token-only users are forced to configure a salt

**marker-discards-stale-package** (minScore 8) — plan_marker includes the canonical rule definitions of redact columns so a load package extracted under different redaction is aborted, while drop/hash/keep-only markers stay byte-identical. 10 = a literal-hash test for an existing drop/hash marker plus a test that editing a rule's pattern changes the marker; 8 = inequality tests only; minScore 8.

Pass:
- A test asserts plan_marker({'people': {'email': PiiTreatment.HASH}}) equals the same hex string it produced before this phase (literal in the test)
- plan_marker({}) still equals the NO_PII value
- Two plans differing only in one redact rule's pattern give different markers
- A dlt_sync test with a pending package under a different redaction marker asserts the note 'Dropped an unfinished load: it was read under different pii: settings; ' is returned

Failure examples:
- The marker uses only the rule names, so editing a rule's pattern keeps a stale package extracted under the old pattern
- The marker encoding of drop/hash changes (e.g. treatments now dump as objects), so every in-flight package after an upgrade is aborted

**timeout-fails-sync-sanitized** (minScore 8) — DltSync._guarded finds RuleTimedOut through __cause__/__context__ (dlt wraps errors raised in add_map) and raises SyncFailedError naming Pipeline, Step, table and rule, never the value. 10 = tested with RuleTimedOut wrapped at least two levels deep and asserting the value string is absent; 8 = one level of wrapping; minScore 8.

Pass:
- tests/unit/infrastructure/test_dlt_sync.py raises RuleTimedOut inside a wrapper exception (as dlt's PipelineStepFailed would) and asserts SyncFailedError text starts with 'Pipeline <name>, Step <step>, table <table>: ' and contains the rule name
- The same test asserts the offending value does not appear in str(error) or in any chained exception's message surfaced to the Run Log
- Other exceptions still produce the generic 'load failed' reason

Failure examples:
- _guarded adds `except RuleTimedOut` as a sibling clause, which never fires because dlt wraps it, so the user sees only 'load failed'
- The chain walk loops forever on a self-referencing __context__

**regex-stays-in-infrastructure** (minScore 9) — pii_plan.py and run_lifecycle.py pass resolved rule definitions and import only adops.domain/adops.application; redact() is called only from infrastructure row code. minScore 9.

Pass:
- uv run pytest tests/unit/application/test_application_purity.py passes
- grep -rn "pii_redact" src/adops/application returns nothing

Failure examples:
- pii_plan.py pre-compiles patterns with re to 'fail early', importing a regex engine into the application layer

Healer hint: If a hash-style redact run fails mid-load with 'no salt', widen PiiPlan.hashes to also look at redact treatments whose rules use hash style, so the salt lookup happens in build_pii_plan before any row.

</details>

### Phase 5 — Reload a table when its redaction changes

Technical ID: `reload-on-redaction-change` · PII protection · cross-cutting · medium

**Goal** — Save each column's Redaction treatment with its rule definitions and drop and fully reload a table on the next run in each Environment whenever a column's redaction differs from the saved one, loosening included.

**Why** — Redaction rewrites text into text, so the only way to know already-loaded rows were redacted differently is to compare the saved rule definitions with the current ones. Unlike drop/hash/keep, where only tightening reloads, any redaction difference must reload so the Warehouse never mixes old and new redaction.

**Changes**

- Widen the snapshot store port to a column treatment that is either the drop/hash/keep value or a Redaction treatment
- Encode a Redaction treatment in the existing pii_json column as {column: {redact: [canonical rule definitions]}} and decode it back; drop/hash/keep entries stay byte-identical so no migration is needed
- In pii_cleanup, keep the h40 tightening rule for drop/hash/keep columns and add a table to the reload set whenever redaction_changed reports a Redaction Change for any of its columns (no saved record plus redact counts as a change)
- Treat a redact column like a raw text column when computing the loaded table shape, and update the accept_schema and environment_warehouse readers for the widened treatment
- Reuse the existing drop-and-reload path, reload note and volume-check skip unchanged
- Pass saved column treatment (pii_json) through src/adops/application/ports.py, src/adops/infrastructure/adops_store.py, src/adops/infrastructure/environment_warehouse.py, src/adops/application/pii_cleanup.py, src/adops/application/accept_schema.py, tests/unit/application/fakes.py, none of which carries it today
- Remove the phase redact-rows-before-load exclusion in snapshot_treatments so Redaction treatments are saved and compared from now on

**Files / areas**

- `src/adops/application/ports.py`
- `src/adops/application/pii_cleanup.py`
- `src/adops/application/accept_schema.py`
- `src/adops/application/run_pipeline.py`
- `src/adops/infrastructure/adops_store.py`
- `src/adops/infrastructure/environment_warehouse.py`
- `tests/unit/application/test_pii_cleanup.py`
- `tests/unit/infrastructure/adops_store/test_adops_store_snapshots.py` (real store tests for load_treatments/save pii_json live here; tests/unit/infrastructure/test_adops_store.py does not exist)
- `tests/unit/application/fakes.py` (implements the snapshot store port; must accept the widened treatment type)
- `src/adops/application/document_step.py` (calls loaded_shape with pii treatments for Mongo facts; must treat a Redaction treatment as raw)

**How to verify**

- **pii_json stores redaction and still reads old rows** — tests/unit/infrastructure/adops_store/test_adops_store_snapshots.py saves treatments {email: HASH, notes: <Redaction>} and asserts load_treatments returns an equal mapping
- **Any Redaction Change reloads; drop/hash/keep rule unchanged** — tests/unit/application/test_pii_cleanup.py: removing a rule from a redact column (loosening) puts the table in the reload set
- **A redact column's loaded shape is its Source type, with no false Breaking Change** — A test asserts loaded_shape keeps a redact column's Source type (not forced to 'text' as hashed columns are, and not removed)
- **Widened port types live in domain/application** — uv run pytest tests/unit/application/test_application_purity.py passes

**Done when** — Table reload on any Redaction Change, proven by tests/unit/application/test_pii_cleanup.py and tests/unit/infrastructure/adops_store/test_adops_store_snapshots.py, and every check under *How to verify* passes its bar.

**Depends on** — Phase 1 (Add Redaction Rules and redact column setting), Phase 4 (Redact column values in SQL and Mongo Syncs)

**Guards**

- g1: extends test_pii_cleanup.py and the store tests (Postgres cases need ADOPS_TEST_POSTGRES_DSN); coverage stays 100%
- g2: ruff clean
- g4: pii_cleanup.py, ports.py and accept_schema.py stay free of infrastructure imports

**Rollback** — Saved pii_json values with a redact entry are only written by this unreleased branch; reverting means clearing those rows' pii_json to NULL, which the next run treats as a change and reloads.

<details><summary>Reference — full rubric</summary>

**pii-json-roundtrip-backward-compatible** (minScore 8) — save() encodes a Redaction treatment as {column: {redact: [canonical rule definitions]}} and load_treatments decodes it, while drop/hash rows stay byte-identical and old rows still decode. 10 = DuckDB and Postgres cases both prove round-trip, a literal pre-existing pii_json string decodes, and a mixed table (hash + redact) round-trips; 8 = DuckDB only; minScore 8.

Pass:
- tests/unit/infrastructure/adops_store/test_adops_store_snapshots.py saves treatments {email: HASH, notes: <Redaction>} and asserts load_treatments returns an equal mapping
- A test inserts the literal pii_json '{"email": "hash"}' written by h40 and asserts it decodes to {email: PiiTreatment.HASH}
- Saving {email: HASH} writes exactly the same pii_json string as before this phase (asserted against the literal)
- The Postgres variant passes with ADOPS_TEST_POSTGRES_DSN set

Failure examples:
- load_treatments still calls PiiTreatment(done) on every value, raising ValueError on a dict entry the first time a redact table is read
- Redaction is saved as rule names only, so a pattern edit is invisible on the next run
- The store fake in tests/unit/application/fakes.py is not widened, so application tests pass on a type the real store cannot save

**any-redaction-change-reloads** (minScore 8) — pii_cleanup adds a table to the reload set when any column's saved redaction differs from the current one (added, removed, reordered, pattern edited, no saved record), and leaves h40's tightening-only rule for drop/hash/keep. 10 = tests for each difference kind plus a Child-table redact column reloading its main table and a loosened hash column still not reloading; 8 = add/edit/remove cases; minScore 8.

Pass:
- tests/unit/application/test_pii_cleanup.py: removing a rule from a redact column (loosening) puts the table in the reload set
- A saved snapshot with no pii record plus a current redact column reloads the table
- A Child-table key orders__items.note whose rule pattern changed reloads the main table orders
- Changing a column from hash to keep in stage still does not reload (existing h40 behaviour test passes)
- A table whose redaction is identical to the saved one is not reloaded on a second run

Failure examples:
- The redact comparison is fed into tightened_columns, so removing a rule is treated as loosening and never reloads
- A redact column with no saved snapshot at all (first load) triggers a reload attempt of a table that does not exist
- Redaction comparison runs per loaded table but ignores Child tables, so a Child-table rule edit leaves mixed redaction

**loaded-shape-redact-is-raw-text** (minScore 8) — loaded_shape, accept_schema and environment_warehouse treat a redact column like a raw column (its type is unchanged), so adding redact creates no Breaking Change and no 'text' retype. 10 = tested in accept_schema with a redact column on a text Source column and on Mongo document facts; minScore 8.

Pass:
- A test asserts loaded_shape keeps a redact column's Source type (not forced to 'text' as hashed columns are, and not removed)
- An accept_schema test adding redact to a loaded column reports no Breaking Change for that column
- The reload uses the existing drop-and-reload path: the RunResult note matches the existing reload note text and the volume check is skipped for that table

Failure examples:
- Redaction treatment is mapped to HASHED_COLUMN_TYPE in loaded_shape, so an integer column marked redact shows a spurious RETYPED Breaking Change
- A new reload code path is added that does not skip the volume check, so every rule edit raises a volume-drop alert

**ports-stay-pure** (minScore 9) — The snapshot store port's treatment type is a domain type; pii_cleanup.py, ports.py and accept_schema.py import no infrastructure. minScore 9.

Pass:
- uv run pytest tests/unit/application/test_application_purity.py passes
- The port signature in src/adops/application/ports.py names a domain type for the widened treatment, not a dict[str, Any]

Failure examples:
- The port is widened to Mapping[str, Any] to make the JSON decode easy, losing type checking for every caller

Healer hint: If old-snapshot or mixed-table tests fail, the store decoder is still calling PiiTreatment() on every value — branch on str vs dict in load_treatments and keep the encoder's drop/hash output byte-identical.

</details>

### Phase 6 — Add used rule definitions to Step Fingerprint

Technical ID: `fingerprint-used-rules` · Deploy reruns · cross-cutting · medium

**Goal** — Fold the canonical definitions of the Redaction Rules each Sync Step uses into its Step Fingerprint, so a deploy reruns only Pipelines whose Syncs use an edited rule.

**Why** — A deploy decides what to rerun from a fingerprint of each Step's own settings, and a Step only holds rule names, so editing a rule's pattern in adops.yaml would rerun nothing. Adding the used rule definitions to that fingerprint makes an edit rerun exactly the affected Pipelines while unused-rule edits rerun nothing. It touches a pure domain fingerprint function and the application callers, so it is one small cross-layer slice.

**Changes**

- Give step_fingerprint an optional used-rules input and fold the rules' canonical JSON in only when it is non-empty, so Steps without redact keep their h40 fingerprints
- Add a rule-library parameter to current_fingerprints and thread the merged rules from settings through plan_deploy_run, plan_branch_run and _saving_fingerprints so every caller fingerprints the same way
- Test that editing a used rule (including overriding a Built-in Rule) changes only the using Step's fingerprint, and editing an unused rule changes none
- Pass used rule definitions -> Step Fingerprint through src/adops/application/run_lifecycle.py, src/adops/application/run_pipeline.py, src/adops/domain/branch_environment.py, none of which carries it today

**Files / areas**

- `src/adops/domain/branch_environment.py`
- `src/adops/application/run_pipeline.py`
- `src/adops/application/run_lifecycle.py`
- `tests/unit/domain/test_branch_environment.py`
- `tests/unit/application/test_run_lifecycle_branch.py`
- `tests/unit/interface/test_run_command.py`

**How to verify**

- **Editing a rule changes only the fingerprints of Steps that use it** — tests/unit/domain/test_branch_environment.py: step_fingerprint with used rules differs when one rule's pattern changes
- **Steps without redact keep their h40 fingerprints** — A test asserts step_fingerprint(canonical_step_json(step), {}) for a fixed Sync Step without redact equals a literal hex string captured before this phase
- **Deploy, Branch and saving paths fingerprint the same way** — grep -n "current_fingerprints(" src/adops/application shows every call passing a rule-library argument (no call relying on a default that drops rules)
- **The fold is pure JSON in domain** — uv run pytest tests/unit/domain/test_domain_purity.py tests/unit/application/test_application_purity.py passes

**Done when** — Step Fingerprints that change only for Sync Steps using an edited Redaction Rule, proven by tests in test_branch_environment.py and test_run_lifecycle_branch.py, and every check under *How to verify* passes its bar.

**Depends on** — Phase 1 (Add Redaction Rules and redact column setting)

**Guards**

- g1: extends the named tests and updates the fingerprint callers in tests; coverage stays 100%
- g2: ruff clean
- g3: the branch_environment.py change is pure JSON folding
- g4: run_pipeline.py and run_lifecycle.py import only adops.domain and adops.application

<details><summary>Reference — full rubric</summary>

**only-users-of-edited-rule-change** (minScore 8) — A Sync Step's fingerprint folds in the canonical definitions of the rules its redact columns use; editing a used rule (including overriding a Built-in Rule) changes that Step's fingerprint, editing an unused rule changes none. 10 = tests over a two-Pipeline project show exactly one Pipeline's plan_deploy restarts, and a Built-in override case; 8 = step_fingerprint-level tests only; minScore 8.

Pass:
- tests/unit/domain/test_branch_environment.py: step_fingerprint with used rules differs when one rule's pattern changes
- A test with pii_rules overriding email changes the fingerprint of a Step using email and not of a Step using only phone
- Editing a pii_rules entry no Step uses leaves every current_fingerprints result equal
- A plan_deploy_run (run_lifecycle) test shows a changed-only deploy restarts at the using Sync Step and not in a Pipeline whose Syncs do not use the rule

Failure examples:
- The whole merged library is folded into every Step, so any rule edit reruns every Pipeline
- Rules are folded in by name only, so a pattern edit reruns nothing
- Used rules are collected from main-table columns only, missing a Child-table key's rule

**old-fingerprints-unchanged** (minScore 9) — With an empty used-rules input, step_fingerprint returns exactly the previous digest so an upgrade reruns nothing. 10 = asserted against a literal hex digest for a Sync Step and a Transform Step; minScore 9.

Pass:
- A test asserts step_fingerprint(canonical_step_json(step), {}) for a fixed Sync Step without redact equals a literal hex string captured before this phase
- A Transform Step's fingerprint is unchanged (same literal-style check or existing test passing untouched)

Failure examples:
- An empty rules part is always added via add(b''), which changes every digest because the length prefix '0:' is hashed
- Rules JSON is folded in as '[]' when empty

**all-callers-agree** (minScore 8) — plan_deploy_run, plan_branch_run and _saving_fingerprints all pass the same merged rule library, so the fingerprint saved after a run equals the one the next deploy computes. 10 = a test saves via _saving_fingerprints then plans a deploy with no edits and gets 'nothing to rerun'; minScore 8.

Pass:
- grep -n "current_fingerprints(" src/adops/application shows every call passing a rule-library argument (no call relying on a default that drops rules)
- A test runs a Pipeline with a redact column, then plans a deploy with unchanged settings and asserts no Step reruns
- A Branch run test (test_run_lifecycle_branch.py) shows a rule edit makes the Branch re-sync from the using Step

Failure examples:
- current_fingerprints gets a default rules=None, and _saving_fingerprints is not updated, so after every run the saved fingerprint omits the rules and the next deploy reruns the Step forever
- plan_branch_run passes Built-in Rules only, ignoring user pii_rules

**fingerprint-domain-pure** (minScore 9) — The branch_environment.py change is canonical JSON folding with no I/O; settings are read in application and passed in. minScore 9.

Pass:
- uv run pytest tests/unit/domain/test_domain_purity.py tests/unit/application/test_application_purity.py passes
- step_fingerprint's new parameter takes already-resolved rule definitions, not a settings file path or text

Failure examples:
- step_fingerprint loads adops.yaml itself to find rules, adding file I/O to a domain function

Healer hint: If a deploy reruns a redact Step forever, one fingerprint caller (usually _saving_fingerprints) is not passing the merged rule library — make the parameter required so every caller is forced to pass it.

</details>

### Phase 7 — Test redact against real databases and document it

Technical ID: `redact-connector-proof` · PII protection · cross-cutting · medium

**Goal** — Prove redact before load, a rule-edit reload and the timeout failure on real MySQL, SQL Server and MongoDB in CI on a draft PR, and document redact in a new ADR, the README and the Glossary.

**Why** — Unit tests use fakes, so only real databases show that no raw match reaches the Warehouse through each dialect and the Mongo reader. This phase finishes the feature, so the decision record and user docs land with it, including replacing the old record's claim that column values are never scanned.

**Changes**

- Add parametrised SQL connector cases for MySQL and SQL Server: an email and card redacted before load, a rule pattern edit that reloads the table, and a hanging pattern that fails the Sync with a message naming the rule and not the value
- Add matching MongoDB cases including a Child-table column
- Keep the new cases few so the 15-minute connector job limit holds
- Write ADR-0023 for redaction rules (any change reloads, used rules in the Step Fingerprint, regex time limit) and amend ADR-0022's 'values are never scanned' and 'loosening never reloads' lines to point at it
- Describe pii_rules, the Built-in Rules and pii: {column: {redact: [...]}} in the README, add Redaction Rule, Built-in Rule, Replacement Style, Validator and Rule Time Limit to GLOSSARY.md, and fix the 'Avoid: masking rule' wording
- Open the draft PR and confirm CI is green; no PyPI release

**Files / areas**

- `tests/connectors/test_pii.py`
- `tests/connectors/test_mongodb_documents.py`
- `docs/adr/0023-redaction-rules-for-free-text-columns.md` (new)
- `docs/adr/0022-pii-column-protection-before-load.md`
- `README.md`
- `GLOSSARY.md`

**How to verify**

- **Real MySQL, SQL Server and MongoDB load redacted values only** — uv run pytest tests/connectors -k mysql and -k mssql (with ADOPS_TEST_MYSQL_DSN / ADOPS_TEST_MSSQL_DSN) pass a test in tests/connectors/test_pii.py that asserts loaded notes contain '<email>' and none of the source email addresses
- **Rule edit reloads and a hanging rule fails cleanly on real databases** — A connector test runs once, changes a pii_rules pattern, runs again, and asserts every loaded row uses the new replacement (no mix of old and new)
- **ADR-0023, ADR-0022, README and Glossary describe what the code does** — docs/adr/0023-redaction-rules-for-free-text-columns.md exists
- **Docs pass the Identifier Guard** — uv run python scripts/identifier_guard.py exits 0

**Done when** — A draft PR with green CI whose MySQL, SQL Server and MongoDB connector cases prove redact before load, rule-edit reload and the timeout failure, with ADR-0023, README and Glossary updated, and every check under *How to verify* passes its bar.

**Depends on** — Phase 4 (Redact column values in SQL and Mongo Syncs), Phase 5 (Reload a table when its redaction changes), Phase 6 (Add used rule definitions to Step Fingerprint), Phase 3 (Check Redaction Rules in adops validate)

**Guards**

- g1: unit coverage re-checked at 100% before the PR
- g2: ruff clean
- g5: docs use only email, card and iban examples and placeholder text for ip; concrete ip examples stay in src/ and tests/ so the pre-commit Identifier Guard passes
- g6: the CI Identifier Guard runs over the new ADR, README, Glossary and roadmap JSON with no IPv4 literals
- g8: connector cases run in the existing MySQL, SQL Server and MongoDB CI jobs within the 15-minute limit

<details><summary>Reference — full rubric</summary>

**real-db-no-raw-match** (minScore 8) — Connector cases read back the Warehouse and assert no raw email or card match remains for redact columns. 10 = the assertion scans every loaded value of the column for the raw strings, including a Mongo Child-table column, and the card case includes a Luhn-invalid number left unchanged; 8 = one value checked per dialect; minScore 8.

Pass:
- uv run pytest tests/connectors -k mysql and -k mssql (with ADOPS_TEST_MYSQL_DSN / ADOPS_TEST_MSSQL_DSN) pass a test in tests/connectors/test_pii.py that asserts loaded notes contain '<email>' and none of the source email addresses
- tests/connectors/test_mongodb_documents.py has a case asserting a Child-table column's loaded values are redacted
- The card case asserts a Luhn-valid number is replaced and a Luhn-invalid 16-digit number is kept

Failure examples:
- The test checks only row counts, so a run that loaded raw values passes
- Only the SQL path is parametrised over dialects; Mongo is tested without a Child table
- SQL Server NVARCHAR values arrive with a different type and the test only runs on MySQL

**real-db-reload-and-timeout** (minScore 8) — On a real source, editing a used rule's pattern reloads the table with the new redaction, and a catastrophic pattern fails the Sync with a message naming the rule and not the value. 10 = reload case asserts no row keeps the old replacement and the timeout case asserts the failure text and that the value is absent; minScore 8.

Pass:
- A connector test runs once, changes a pii_rules pattern, runs again, and asserts every loaded row uses the new replacement (no mix of old and new)
- A connector test with a catastrophic pattern asserts the Step failed, the error names the rule, and the source value text is not in the error
- The connector CI jobs finish under their 15-minute limit (gh run view on the draft PR shows the MySQL, SQL Server and MongoDB jobs green)

Failure examples:
- The reload test edits the rule but the second run is a changed-only deploy that skips the Step, and the test passes because it only checks the first run's data
- The timeout case uses a pattern that is merely slow, taking a minute per row and pushing the job past 15 minutes

**docs-match-behaviour** (minScore 8) — ADR-0023 records that any change reloads, used rules enter the Step Fingerprint and the Rule Time Limit; ADR-0022 no longer claims values are never scanned or loosening never reloads without pointing to ADR-0023; README and GLOSSARY.md define the new terms. 10 = README example YAML validates with adops validate; 8 = text present; minScore 8.

Pass:
- docs/adr/0023-redaction-rules-for-free-text-columns.md exists
- grep -n "never scanned" docs/adr/0022-pii-column-protection-before-load.md shows the line now references ADR-0023 (or is removed)
- GLOSSARY.md has entries for Redaction Rule, Built-in Rule, Replacement Style, Validator and Rule Time Limit, and its '_Avoid_: masking rule' line is reworded
- The README pii_rules / redact example, pasted into a scratch project, passes uv run adops validate

Failure examples:
- README shows redact as pii: {notes: redact} (a string), which the model rejects
- ADR-0022's 'Loosening ... never reloads' paragraph is left as is, contradicting the redact behaviour

**identifier-guard-clean** (minScore 9) — New and changed docs contain no IPv4 literals or other guarded identifiers; ip examples in docs use placeholder text. minScore 9.

Pass:
- uv run python scripts/identifier_guard.py exits 0
- The commit was made without --no-verify (pre-commit hook passed)

Failure examples:
- The README's ip Built-in Rule example uses a documentation-range IPv4 address, which the guard still blocks

Healer hint: If a connector job times out, shrink the catastrophic-pattern input to one short row and reuse one Source table across the new cases instead of creating fresh ones.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| needs: pii: value can take a map form | missing — SyncTable.pii is dict[str, PiiSetting], PiiSetting = Literal['drop','hash','keep']; field uses exclude_if=_unset. Validators _outside_child_tables('pii'), pii_on_keys, mongodb_pii_problems iterate keys only so they cover redact keys unchanged; PII_ON_TYPE_PIN already refuses any type pin. | src/adops/domain/pipeline.py | Widen to PiiSetting / RedactSetting (frozen extra=forbid, redact: list[str] min_length 1). String settings must dump identically so h40 Step Fingerprints don't change. |
| needs: pii_rules in adops.yaml | missing — ProjectSettings extra='forbid' with environments, timezone, alert_webhook_env, pii_salt_env; no pii_rules/redact anywhere in src, docs/adr, README, GLOSSARY. | src/adops/domain/environment.py | Add pii_rules: dict[str, RedactionRule] + domain RedactionRule (pattern str, style+params, validator luhn/iban, match/no_match). Built-ins as domain data. Compile/run only in infrastructure (g3). |
| needs: Step Fingerprint can take extra input | present but rules cannot reach it. canonical_step_json(step) dumps step model only; step_fingerprint(step_json, files). current_fingerprints(steps, project_files) called from plan_branch_run, _saving_fingerprints, plan_deploy_run and tests. StepFingerprinting holds store + files only. | src/adops/application/run_pipeline.py | Add resolved-rules param to current_fingerprints; fold canonical JSON of each Sync Step's used rules into step_fingerprint only when non-empty (h40 fingerprints stable). All callers must pass the same rules. plan_deploy_run has settings_text; plan_branch_run and _saving_fingerprints need settings threaded. |
| Settings Marker excludes pii_rules by design | settings_marker hashes env block + timezone + alert_webhook_env + pii_salt_env via model_dump(include=shared). | src/adops/domain/deploy_rerun.py | Add a test that a pii_rules edit leaves the marker unchanged. |
| needs: saved pii record holds map-shaped treatment | pii_json TEXT column (NULL = no record) can hold any JSON, but load_treatments decodes {column: PiiTreatment(str)}; save writes {column: value}. Port signatures Mapping[str, PiiTreatment]. Other readers accept_schema.py:141, environment_warehouse.py:490. | src/adops/infrastructure/adops_store.py | No migration. New ColumnTreatment union (PiiTreatment / Redaction with canonical ordered rule defs); h40 strings stay byte-identical. Update port, store encode/decode, both readers. |
| pii_cleanup only knows tightening | tables_to_reload_for_tightening uses tightened_columns ranking RAW<HASH<DROP; table_treatments filters RAW. | src/adops/application/pii_cleanup.py | For redact columns any inequality saved vs current reloads (NULL + redact = change). Keep h40 strictness for drop/hash/keep. |
| run_pipeline reload path reusable | SyncStepTask._reload_for_pii unions tables_to_reload with tightening, calls sync.drop_tables_for_reload (pii_reset.reset_table), adds RELOADED_NOTE, volume check skips reloaded tables; _save_shape saves snapshot_treatments. | src/adops/application/run_pipeline.py | Only the comparison and saved treatments change. loaded_shape(table_treatments(...)) must treat redact like raw (type unchanged). |
| needs: PII Plan carries rules into the Sync | build_pii_plan(steps, environment, is_branch, salt_env, env) -> PiiPlan(tables={(step,table):{col: PiiTreatment}}, salt); salt looked up only when plan.hashes. Called from run_lifecycle for Branch and deploy runs which hold ProjectSettings. | src/adops/application/pii_plan.py | Pass merged pii_rules (built-ins + user) into build_pii_plan; resolve redact columns to ordered rule defs; a hash-style rule also needs the salt; unknown rule at run time fails before any row. |
| row-map seams (SQL and Mongo) | SQL: _resource add_map(lambda row: apply_row(row, pii.columns, pii.salt)) + text hints for hashed columns. Mongo: FedTable.resource builds rows eagerly; _row switches on _pii_for(place.table, column) for DROP/HASH; Child keys 'child.col'; _under_pii stops flattening and variant columns. apply_row knows DROP/HASH only. | src/adops/infrastructure/pii_rows.py | New infrastructure pii_redact.py owning regex import + timeout; redact(value, rules, salt) on strings only, called from apply_row and mongo_feed._row. Decide Mongo 'under pii' for redact (non-string passes through). |
| conflict: row-map errors swallowed as 'load failed' | DltSync._guarded re-raises only SourceUnreachable, CollectionKindRefused, WarehouseUnreachable, SyncFailedError; keeps reason only for UnsupportedFreshnessColumnError; others become 'load failed'. SQL map errors arrive wrapped in PipelineStepFailed; Mongo eager build raises inside _load_documents. | src/adops/infrastructure/dlt_sync.py | Add RuleTimedOut with sanitized reason (rule + table, never value); _guarded unwraps it from the cause chain like the freshness reason. |
| pending-load marker | plan_marker hashes {table:{column: treatment.value}}, never salt; saved per pipeline in adops_pii_marker; _finish_pending_load aborts a package whose marker differs; NO_PII = plan_marker({}). | src/adops/infrastructure/pii_rows.py | Include canonical rule defs for redact columns; drop/hash payload unchanged. |
| needs: validate has adops.yaml settings when checking pipelines | present — validate_project loads settings (None if invalid), per Pipeline _check_connections(relative, loaded, settings, report); problems are '<relative path>: ...' strings; warnings to report.warnings. load_pipeline does not see settings. | src/adops/interface/validate_command.py | Add _check_redact_rules for unknown rule names, plus settings-level checks for pii_rules examples, pattern compile, replacement params via an infrastructure checker. Interface may import infrastructure. Warn on built-in override. |
| needs: regex library dependency | missing — not in pyproject, uv.lock or venv; only stdlib re (domain/pii.py:5). | pyproject.toml | Add regex to [project].dependencies and relock; confirm timeout= keyword on match/search/sub. |
| guard g3: domain purity | Domain allows stdlib minus os,sys,io,pathlib,random,time,subprocess,socket,sqlite3 plus pydantic,yaml. | tests/unit/domain/test_domain_purity.py | Rules hold patterns as str; Luhn/IBAN arithmetic may live in domain; regex compile/match/timeout infrastructure only. |
| guard g4: application purity | Application stdlib minus os,sys,io,pathlib,subprocess,socket,sqlite3 plus adops.domain/application. | tests/unit/application/test_application_purity.py | Rule resolution, change comparison, fingerprint folding regex-free; timeout error type defined in domain/application. |
| guard g5/g6: identifier guard on docs | Staged *.md, site/, docs/**/*.json must hold no IPv4 addresses etc. |  | No literal IPv4 examples in README/GLOSSARY/ADR/roadmap JSON; keep concrete ip examples in src/tests. |
| guard g1: 100% coverage | Tests: tests/unit/domain/test_pii.py (495), application/test_pii_plan.py, test_pii_cleanup.py (278), infrastructure/test_pii_rows.py (88), test_pii_reset.py, interface/test_validate_command.py (956), domain/test_deploy_rerun.py, test_branch_environment.py. |  | Each phase ships tests; timeout tested deterministically; consider new test_validate_pii_rules.py. |
| guard g8: connector tests | tests/connectors/test_pii.py (198) parametrises SQL dialects: drop/hash, keep in branch, missing salt, accepted reloads, tightening reload. Mongo PII cases in test_mongodb_documents.py. 15-min CI limit. | tests/connectors/test_pii.py | Add redact, rule-edit reload, timeout cases; keep count small. |
| ADR-0022 text to amend | ADR-0022: loosening never reloads (34), marker by treatments (36), names-only warnings (38), 'Values are never scanned' (44). GLOSSARY PII Setting drop/hash/keep, 'Avoid: masking rule'; Likely-PII Name. | docs/adr/0022-pii-column-protection-before-load.md | New ADR-0023 (or amend 0022); glossary adds Redaction Rule, Built-in Rule, Rule Time Limit; fix 'masking rule' Avoid wording. |
| needs: Branch keep re-sync unaffected | present — first_keep_sync_index / has_keep_column look for 'keep' only. | src/adops/domain/pii.py | Must keep working with RedactSetting values; redact never triggers Branch re-sync. |
| needs: likely-PII warning treats redact as marked | present — unmarked_likely_pii/_covered check pii: keys only. | src/adops/domain/pii.py | Warning text '(drop, hash or keep)' should mention redact. |

## Repo guards this plan works under

| Id | Enforces | When | Defined in | Phases |
|---|---|---|---|---|
| g1 | Unit tests pass with 100% line+branch coverage of adops (only TYPE_CHECKING excluded); Postgres tests need ADOPS_TEST_POSTGRES_DSN. | on pull request / push to main | .github/workflows/ci.yml + pyproject.toml [tool.coverage] | 1, 2, 3, 4, 5, 6, 7 |
| g2 | ruff check E,F,W,I,B,UP, line-length 100 clean. | on pull request / push to main | pyproject.toml [tool.ruff] | 1, 2, 3, 4, 5, 6, 7 |
| g3 | src/adops/domain imports only stdlib (minus os, sys, io, pathlib, random, time, subprocess, socket, sqlite3), pydantic, yaml — no time-based guard or third-party regex package in domain. | on unit tests | tests/unit/domain/test_domain_purity.py | 1, 2, 6 |
| g4 | src/adops/application imports only stdlib (minus os, sys, io, pathlib, subprocess, socket, sqlite3) and adops.domain/application. | on unit tests | tests/unit/application/test_application_purity.py | 4, 5, 6 |
| g5 | Staged *.md, site/ and docs/**/*.json contain no IPv4 addresses, cloud hostnames, AWS account ids or .env values — relevant to ip-rule examples in docs. | pre-commit | .githooks/pre-commit -> scripts/identifier_guard.py | 7 |
| g6 | Same Identifier Guard over all tracked in-scope files. | on pull request / push to main | .github/workflows/ci.yml Identifier Guard step | 7 |
| g7 | Wheel contains every listed template file; new template files must be added to the list. | on pull request / push to main | .github/workflows/ci.yml templates-in-wheel step | all (repo-wide) / none |
| g8 | tests/connectors pass against MySQL 8.4, MariaDB 11.4, SQL Server 2022, MongoDB 8 (15-min limit). | on pull request / push to main | .github/workflows/ci.yml connector jobs | 7 |
| g9 | Docker demo e2e in two jobs, 20-min limit each. | on pull request / push to main | .github/workflows/ci.yml e2e matrix | all (repo-wide) / none |
| g10 | Skill templates never quote banned commands, name MCP tools that exist, byte-identical in plain and demo templates. | on unit tests | decisions.md (horizon 15) | all (repo-wide) / none |

## Out of Scope

- Sampled unmarked-column warning: deferred to horizon 42 by user choice, built on this horizon's rule library.
- Redact in dbt models, Transform outputs or Reverse Sync payloads (ADR-0022 stance).
- Scrubbing backups, time travel, dlt load history, or tables whose redaction never changed.
- redact for PyAirbyte, REST API and CDC Sources: not built yet.
- Combining redact with drop/hash/keep on one column, or redacting non-string values.
- Salt rotation, reversible tokenization, column-level access control, compliance reporting.
- Letting the Assistant edit pii_rules through MCP (h10).
- PyPI release and AWS trial (done bar same as h40).
- Locale-complete built-in rules.
- An adops.yaml setting to override the Rule Time Limit — speculative; a fixed default constant meets the done bar
- A separate rule-resolution port or regex-engine interface in application — ceremony; one implementation called from infrastructure row maps
- Throughput measurement or caching of redaction on large free-text columns — no performance bar asked

## Success Criteria

- All of these hold on a draft PR with CI green: (1) adops.yaml accepts a top-level pii_rules map. Each rule has a name, a pattern, a replacement style (token | hash | mask | fixed, with its parameters), an optional validator (at least luhn and iban mod-97) and match/no_match examples. Built-in rules email, phone, card (Luhn-validated), ip and iban ship in the same form, and a user rule with the same name replaces the built-in. (2) adops validate fails, naming the rule and the example, when a match example does not match (or does not pass the validator), when a no_match example matches, when a pattern does not compile, when the replacement style or its parameters are not valid, or when a column names a rule that does not exist. It also refuses redact on a primary key, an Incremental cursor, Mongo _id, a type-pinned column or a rename target, the same as h40 pii:. (3) pii: {column: {redact: [r1, r2]}} replaces every validated match in that column's string values before dlt loads the row, in SQL Sources (Postgres/MySQL/SQL Server) and Mongo, Child-table columns included, so no raw match reaches the Warehouse. The hash style is the h40 HMAC-SHA256 keyed by pii_salt_env, and a missing salt stops the run before any row is written. Redaction is the same in every Environment. (4) Adding or removing a rule on a column, or editing the pattern, replacement or validator of a rule the column uses, reloads that table (drop + full reload through the h40 pii_reset path) on the next run in each Environment, loosening included. The saved per-column treatment records the rule definitions, and a pending load package read under different redaction is thrown away. (5) Each Sync Step's Step Fingerprint includes the canonical definitions of the rules it uses, so a deploy reruns only the Pipelines whose Syncs use an edited rule. Editing an unused rule reruns nothing. (6) Every rule runs through the third-party regex library, installed always (no extra), with a per-value time limit, from infrastructure only. A value that times out fails the Sync with a sanitized error that names the rule and table and never the value. Domain and application stay free of regex/time imports, and the purity guards pass. (7) 100% unit line+branch coverage on the adops package. Real MySQL, SQL Server and Mongo connector cases cover redact before load, a rule-edit reload and the timeout failure, and run in CI on the draft PR. ADR-0022 is amended or a new ADR is added, and the README and Glossary describe redact. No PyPI release, no AWS trial.
- Add Redaction Rules and redact column setting: src/adops/domain/redaction.py with RedactionRule, Built-in Rules, Validators, rule resolution and the Redaction Change rule, covered 100% by tests/unit/domain/test_redaction.py
- Add regex redaction engine with per-value time limit: src/adops/infrastructure/pii_redact.py providing redact() with the Rule Time Limit and check_rule(), covered 100% by tests/unit/infrastructure/test_pii_redact.py
- Check Redaction Rules in adops validate: adops validate reporting Redaction Rule problems and unknown rule names, proven by tests/unit/interface/test_validate_pii_rules.py
- Redact column values in SQL and Mongo Syncs: SQL and Mongo Syncs that write redacted string values for redact columns, proven by unit tests over pii_plan, pii_rows, mongo_feed and dlt_sync
- Reload a table when its redaction changes: Table reload on any Redaction Change, proven by tests/unit/application/test_pii_cleanup.py and tests/unit/infrastructure/adops_store/test_adops_store_snapshots.py
- Add used rule definitions to Step Fingerprint: Step Fingerprints that change only for Sync Steps using an edited Redaction Rule, proven by tests in test_branch_environment.py and test_run_lifecycle_branch.py
- Test redact against real databases and document it: A draft PR with green CI whose MySQL, SQL Server and MongoDB connector cases prove redact before load, rule-edit reload and the timeout failure, with ADR-0023, README and Glossary updated

## Alignment Preview

User accepted the first preview, with no redirect. Two concerns came up. (1) Seven phases is the ceiling; the user chose to keep 7 rather than merge them to 5. (2) Rule examples could hang `adops validate`; this was fixed before the gate (examples now run under the Rule Time Limit).

## Quality Gate

- Path: full. Discovery ran; Stage 2 was skipped.
- Critic: 11 dimensions scored, 0 blockers, 1 major, 10 minor (all of the minors pass).
- Healed (major, `valid-dependencies`): Phase 1 now makes `tightened_columns` skip Redaction treatments. Phase 4 keeps Redaction treatments out of the saved snapshot until Phase 5, and adds a whole-Step run test. Phase 5 removes that exclusion. The orchestrator applied this small contract fix directly instead of making a Healer call.
- Healed (minor): added *Redaction treatment* to the language; Phase 6 relabelled cross-cutting; `environment.py` added to Phase 4's files.
- Accepted debt: Phase 4 now lists 12 files, above the 10-file size line for a cross-layer slice. The critic suggests moving the pending-load marker change to Phase 5 if Phase 4 grows past ~250 lines.
- Verification call: not needed. Verdict: **passed after one heal**.

## Cost

12 Agent calls against a 9–11 budget. Over by one: the extra call was Stage 3.5, the brief for the next round, run because round 42 (the sampled warning) was already agreed.

## Full analysis

**Domain shape:** business — The work models data-governance rules a data engineer recognizes (which personal data may land where, when a protection-rule change forces a reload, which Pipelines rerun), with regex engine and timeout as infrastructure details.

| Term | Meaning |
|---|---|
| Redaction Rule | A named entry in pii_rules (or a built-in): regex pattern, replacement style, optional checksum validator, match/no_match examples. |
| Built-in Rule | A Redaction Rule shipped with adops (email, phone, card with Luhn, ip, iban), replaced by a user rule of the same name. |
| Replacement Style | token, hash (salted HMAC-SHA256), mask (keeping a set tail) or fixed (literal). |
| Validator | Optional checksum (Luhn, IBAN mod-97) a match must pass before it is redacted. |
| Rule Example | A match or no_match string on a rule that adops validate runs. |
| redact | The pii: form {column: {redact: [rules]}} replacing rule matches in a free-text column before load, in every Environment. |
| Redaction Change | Any difference between a column's saved and current redaction; always reloads the table, loosening included. |
| Rule Time Limit | Per-value time limit every rule runs under; a timeout fails the Sync naming the rule, never the value. |
| Redaction treatment | The resolved, ordered rule definitions saved per redact column; compared run to run to detect a Redaction Change. |

**Assumptions**

- The pii: value for a column becomes either the h40 string (drop | hash | keep) or a mapping {redact: [rule names]}. A column takes one form or the other, never both.
- Redaction is applied the same way in every Environment; it does not trigger the h40 Branch keep re-sync.
- Redaction acts only on string values; a non-string value passes through unchanged, and validate refuses redact on a column pinned to a non-text type.
- Rules run in the order listed on the column. Each rule replaces every match whose validator passes (or every match with no validator); a match failing the validator stays.
- Replacement styles: token = marker naming the rule (e.g. <email>); hash = HMAC-SHA256 hex of the match with the h40 salt; mask = mask chars keeping N trailing chars; fixed = a literal string.
- pii_rules lives in adops.yaml, which the Assistant cannot edit (h10 decision).
- Rule definitions do not join the shared Settings Marker; they reach each Sync Step's Step Fingerprint as canonical JSON of the rules that Step uses, built-ins included.
- The h40 reload machinery (pii_json in snapshot store, pii_reset, volume-anomaly skip, reload note) is extended to compare redaction definitions without a new store.
- The regex library's timeout argument gives a per-call wall-clock limit; default (e.g. 100 ms per value) is a constant, optionally overridable in adops.yaml.
- A value that times out fails the Sync Step with a sanitized error; no silent fallback to drop/hash.

**Risks**

- h40 'Loosening never reloads' is superseded for redact only; pii_cleanup comparison must branch on the form.
- Step Fingerprint is canonical_step_json(step) holding only rule names; rule definitions must be resolved and folded in from outside the step model, else rule edits rerun nothing.
- ADR-0022 'values are never scanned' text must be amended.
- A regex timeout inside a dlt resource generator or Mongo feed may surface wrapped in PipelineStepFailed; the error must still name the rule and never include the value or salt.
- Wall-clock per-call timeout may flake under CPU load; needs a sane default and non-flaky tests.
- Row-by-row Python redaction of big free-text columns may slow Syncs; no perf bar set.
- Redaction is text->text; only the pii_json definition comparison catches edits; NULL saved record = no redaction, so the first run after adding redact reloads the table.
- Built-in phone/iban/ip regexes over/under-match in some locales; examples set the bar.
- Overriding a built-in by name changes every column using it; validate should note overrides.
- Pending load packages extracted under older rules must be thrown away; the h40 package mark must include a digest of rule definitions.
- Hash-style redaction needs the salt; a project using only redact-with-hash must still trigger the salt lookup and missing-salt stop.
