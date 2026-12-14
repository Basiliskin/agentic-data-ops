# Horizon 48 — Community Sources through isolated Airbyte connectors

> **Revision 1 (REPLAN, 2026-12-14).** Phase 6's real manifest connector showed an accepted Community retype (amount bigint -> text, '10 EUR') fails every later load: community_feed.column_hints overrides the stored column so dlt never makes the ADR-0017 variant column. User chose to add a small fix phase (community-retype-variant-columns) before the suite; the suite now depends on it, contract otherwise unchanged. Previous plan: `horizon-48-community-sources-isolated-connectors-roadmap.rev0.json` / `.rev0.md`.
> **Revision 2 (REPLAN, 2026-12-14).** Two open h48 questions had to be fixed in this horizon: a Community version pin bump made a stage/prod deploy FULL (settings_marker hashed Community sources already in the Step Fingerprint), and a Community check timeout at preflight said 'preflight failed' instead of 'Source is unreachable'. User chose to fix both here; phase community-retype-variant-columns widened into three first-run fixes, the suite asserts both with real connectors and fixes ADR-0024's deploy line. Still 7 phases. Previous plan: `horizon-48-community-sources-isolated-connectors-roadmap.rev1.json` / `.rev1.md`. The critic's one blocker (phase 6 bundles three fixes) was overruled by the user to stay within 7 phases.


## 🎯 What are we trying to achieve?

adops gets its last missing Source kind: a Pipeline can copy whole tables (Full Refresh) from a Docker-free Airbyte connector, either a Python connector package such as `source-faker` or a YAML-manifest connector. The Pipeline pins the connector's exact version. adops installs each pinned connector into its own isolated environment and runs it as a separate program. Its tables get the same built-in Checks, Breaking Change rules, test-connection replies and secret masking as SQL and Mongo Sources. Done means 100% unit coverage plus a green CI job that runs two real connectors, ending in a PR with no release.

## 🧠 Why does this change need to happen?

The vision promises Docker-free Community Sources, and none exist yet: there is no Airbyte code in adops. The PyAirbyte library cannot be installed alongside adops, because it pins DuckDB 1.4.3, OpenTelemetry 1.39.1 and `rich<14` against adops's DuckDB 1.5.6, OpenTelemetry ≥1.45 and `rich` 15 (checked on live PyPI, 2026-12-13). So adops does what PyAirbyte does internally: it installs the connector in its own environment and speaks the Airbyte protocol to it (`check`, `discover`, `read`; JSON lines on stdout). The repo also had gaps the new Source needs filled: Source settings never reached the Step Fingerprint; every caller assumed one secret per connection; and a table of unknown size would take the slow staged big-table path.

## At a glance

- **Phases:** 7
- **Complexity:** High. A new Source kind across domain, application and infrastructure; a subprocess runner; real-connector CI.
- **Main risk:** connector text (logs, errors) echoing secrets. Every connector message must pass the fixed-message wall.
- **Target:** 100% branch coverage on src/adops; the connector-community CI job is green with real faker 7.2.4 and an airbyte-cdk 7.51.0 manifest.
- **Testing focus:** refusals with named messages; secrets in no output; Changed Steps from pin bumps; bounded, killable connector runs; Checks and Breaking Changes on Community tables.

## Order of work
```
Phase 1 — Add Community Source settings and refusals
        ↓  (needs the settings model and plural secret references)
Phase 2 — Add resolved Community Source with masked secrets
        ↓  (needs the Community connection model)
Phase 3 — Add Community Source settings to the Step Fingerprint
        ↓  (needs the resolved, masked Source and the not-installed error)
Phase 4 — Add isolated connector installer and protocol runner
        ↓  (needs the runner, plus the not-judged and no-PII-note rules)
Phase 5 — Connect Community Sources to the Sync port
        ↓  (needs CountedRead and _load_stream)
Phase 6 — Fix three first-run Community bugs: retyped columns, deploy marker, down Source
        ↓  (needs the working Sync path, accepted retypes loading, the marker fix and the down-Source message)
Phase 7 — Prove Community Sources with real connectors and document them
```
```mermaid
graph TD
  community_source_domain_rules["Add Community Source settings and refusals (community-source-domain-rules)"]
  resolve_and_mask_community_secrets["Add resolved Community Source with masked secrets (resolve-and-mask-community-secrets)"]
  community_source_in_step_fingerprint["Add Community Source settings to the Step Fingerprint (community-source-in-step-fingerprint)"]
  connector_runner_and_probe["Add isolated connector installer and protocol runner (connector-runner-and-probe)"]
  community_feed_into_sync["Connect Community Sources to the Sync port (community-feed-into-sync)"]
  community_retype_variant_columns["Fix three first-run Community bugs: retyped columns, deploy marker, down Source (community-retype-variant-columns)"]
  community_connector_suite["Prove Community Sources with real connectors and document them (community-connector-suite)"]
  community_source_domain_rules --> resolve_and_mask_community_secrets
  community_source_domain_rules --> community_source_in_step_fingerprint
  resolve_and_mask_community_secrets --> connector_runner_and_probe
  connector_runner_and_probe --> community_feed_into_sync
  community_source_domain_rules --> community_feed_into_sync
  community_feed_into_sync --> community_connector_suite
  community_source_in_step_fingerprint --> community_connector_suite
  community_feed_into_sync --> community_retype_variant_columns
  community_source_in_step_fingerprint --> community_retype_variant_columns
  community_retype_variant_columns --> community_connector_suite
```

### Phase 1 — Add Community Source settings and refusals

Technical ID: `community-source-domain-rules` · Sync · domain · medium

**Goal** — adops.yaml accepts a Community Source (an Airbyte connector named with an exact Connector Version Pin, or a YAML-manifest connector), and the pure domain rules refuse what this horizon does not cover. The rules also say that Community tables are never judged as heavy reads and get no likely-PII note. Domain unit tests show adops.yaml accepting a pinned Community Source and refusing a missing or non-exact version, Incremental, pii:, heavy: and literal secrets on it, with NOT_JUDGED and no-PII-note rules covered at 100% branch coverage.

**Why** — Every later phase reads this settings model and these rules, so they come first. The rules are pure checks with no I/O, so validate stays offline and they also run in run and accept-schema through the existing source_type_problems hook. Without the not-judged and no-PII-note rules, a Community table with unknown size would go down the staged Heavy Read path, and the user would be told to add a pii: line that validate refuses.

**Changes**
- In domain/environment.py add CommunitySourceConnection (extra=forbid, frozen) with type 'airbyte'. Give it exactly one of `connector` (an Airbyte registry name matching ^source-[a-z0-9-]+$, e.g. source-faker) or `manifest` (a Project-relative .yaml/.yml path with no '..' and not absolute). Add `version`, required and exact (^\d+\.\d+\.\d+$): the connector package version for `connector`, the airbyte-cdk version for `manifest`. Add an optional `config` mapping.
- Refuse a missing version with 'needs an exact connector version, like 7.2.4'. Refuse any range, wildcard, two-part or 'latest' version with 'must be an exact version like 7.2.4'. Both are RuleViolation messages that name the field.
- In config, any key ending in `_env`, at any depth, holds a Secret Reference name (validated as a SecretReference). Refuse literal values under secret-looking keys (password, secret, token, api_key, client_secret, access_key), using the existing _reject_literal_secret wording.
- Add a plural `secret_references -> tuple[SecretReference, ...]` property to every Source connection model: (password_env,) for SQL, (connection_string_env,) for Mongo, and every config `_env` reference for Community. Leave the singular property in place for now; the next phase switches its callers.
- Add 'airbyte' to SOURCE_TYPES and add Annotated[CommunitySourceConnection, Tag('airbyte')] to the SourceConnection union. Check that loader.py's union-tag stripping (line ~127, which reads SOURCE_TYPES) handles the new tag, and add a loader test.
- In SyncStep.source_type_problems (pipeline.py) add a COMMUNITY_SOURCE_TYPE branch. It refuses mode incremental and any cursor ('Community Sources sync Full Refresh only'), any pii: entry, any heavy: line, any Mongo document setting, and skip_checks cursor_field_present. Each refusal is named and points at the table index.
- In heavy_read.py add `HeavyFacts.not_judged: bool = False` and a HeavyOutcome.NOT_JUDGED. judge_heavy_read returns it whenever not_judged is set. NOT_JUDGED needs no Heavy Read Slot, no staging and no batched read, and heavy_note gives no note for it.
- In checks.py add `SourceFacts.pii_supported: bool = True`. In pii.py unmarked_source_pii skips the facts of any table where it is False, so no LIKELY_PII_NOTE appears for Community tables.
- Write domain unit tests for every refusal, both version refusals, config Secret References at depth, the literal-secret refusal, NOT_JUDGED and the skipped PII note, to 100% branch coverage.

**Files / areas**
- src/adops/domain/environment.py
- src/adops/domain/loader.py
- src/adops/domain/pipeline.py
- src/adops/domain/heavy_read.py
- src/adops/domain/checks.py
- src/adops/domain/pii.py
- tests/unit/domain/test_environment.py
- tests/unit/domain/test_pipeline.py
- src/adops/domain/heavy_policy.py (heavy_action returns None only for LIGHT and APPROVED (line 32), so NOT_JUDGED would fall through to WARN; it must be added to the nothing-to-say set)
- tests/unit/domain/test_heavy_read.py (Holds the tests of judge_heavy_read, needs_heavy_slot, STAGED_OUTCOMES and heavy_note; the NOT_JUDGED cases belong here)
- tests/unit/domain/test_heavy_policy.py (The heavy_action change for NOT_JUDGED needs its test for every EnvironmentKind)
- tests/unit/domain/test_loader.py (The phase asks for a loader test that the 'airbyte' union tag is stripped from locations (loader.py line 127))
- tests/unit/domain/test_pii_unmarked.py (The unmarked_source_pii tests live here; the pii_supported=False skip is tested here)

**How to verify**
- **Community Source settings accept only an exact pin and one connector form** — tests/unit/domain/test_environment.py loads `type: airbyte, connector: source-faker, version: 7.2.4` and `type: airbyte, manifest: connectors/api.yaml, version: 7.51.0` without error
- **Every _env key in config, at any depth, is a Secret Reference and no literal secret is accepted** — A test with config {credentials: {api_token_env: SHOP_API_TOKEN}, streams: [{auth: {key_env: OTHER_KEY}}]} shows secret_references == (SecretReference('SHOP_API_TOKEN'), SecretReference('OTHER_KEY')) in a fixed, documented order
- **Community tables refuse every setting this horizon does not cover, once, at the table index** — tests/unit/domain/test_pipeline.py has one test per refused setting, each asserting the exact location tuple, e.g. ('tables', 1, 'cursor') for the second table
- **NOT_JUDGED needs no slot, staging, batching or note, and pii_supported=False silences the likely-PII note** — A test passes HeavyFacts(not_judged=True, rows=10**12, bytes=None) with kind FULL_REFRESH, with INCREMENTAL_CURSOR (saved_cursor=True) and with BACKFILL, and gets NOT_JUDGED each time
- **The domain rules know nothing about installs, folders or the Airbyte protocol** — grep -n "airbyte-source-\|airbyte-cdk\|\.adops\|connectors/\|venv" over src/adops/domain/*.py finds nothing added by this phase

**Done when** — Domain unit tests show adops.yaml accepting a pinned Community Source and refusing a missing or non-exact version, Incremental, pii:, heavy: and literal secrets on it, with NOT_JUDGED and no-PII-note rules covered at 100% branch coverage., and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**
- g6: only pydantic, yaml, stdlib (no os/pathlib) and adops.domain imports; the manifest path is checked as a string, never on disk.
- g1: every new branch is covered by tests/unit/domain; no pragma.
- g11: no pragma: no cover added.
- g3: ruff clean, line length 100.

<details><summary>Reference — full rubric</summary>

**pinned-community-source-shape** (minScore 8) — An adops.yaml Source with type airbyte loads only with exactly one of connector (^source-[a-z0-9-]+$) or manifest (Project-relative .yaml/.yml, no '..', not absolute) and an exact X.Y.Z version. Every other shape is refused with a RuleViolation that names the field. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- tests/unit/domain/test_environment.py loads `type: airbyte, connector: source-faker, version: 7.2.4` and `type: airbyte, manifest: connectors/api.yaml, version: 7.51.0` without error
- A Source with no version is refused with text containing 'needs an exact connector version, like 7.2.4'. The versions '7.2', '~7.2.4', '>=7.2.4', '7.*', 'latest' and '7.2.4rc1' are each refused with text containing 'must be an exact version like 7.2.4'
- Giving both connector and manifest is refused, and so is giving neither. The manifest values '../x.yaml', '/abs/x.yaml' and 'x.json' are each refused, and so is the connector value 'faker' (no source- prefix)
- A test in tests/unit/domain/test_loader.py shows a refusal location printed as environments.dev.sources.<name>.version, with no 'airbyte' union-tag part in it (loader.py strips the tags listed in SOURCE_TYPES)
- A YAML `version: 7.2`, which YAML parses as a float, gets the 'must be an exact version like 7.2.4' text, not pydantic's generic 'Input should be a valid string'

Failure examples:
- The version pattern is applied without anchors, or with re.match, so '7.2.4rc1' or version 7.2.4.1 loads
- 'airbyte' is added to the union but not to SOURCE_TYPES, so error locations show a stray 'airbyte' path part and the custom 'type must be one of' message leaves it out
- An unquoted `version: 7.2` in YAML reaches the str field as a float, and the user sees a pydantic type error instead of the named refusal

**config-secret-references-at-depth** (minScore 8) — Inside config, every key ending in _env is validated as a SecretReference and returned by the plural secret_references property. This covers nested mappings and mappings inside lists. Literal values under secret-looking keys are refused with the existing _reject_literal_secret wording. SQL and Mongo models return their one reference through the same plural property. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- A test with config {credentials: {api_token_env: SHOP_API_TOKEN}, streams: [{auth: {key_env: OTHER_KEY}}]} shows secret_references == (SecretReference('SHOP_API_TOKEN'), SecretReference('OTHER_KEY')) in a fixed, documented order
- A lowercase reference value (api_token_env: shop_token) is refused with the SecretReference name rule
- config {credentials: {password: hunter2}} and config {api_key: x} are each refused with text containing 'are not allowed; set' (the existing wording in domain/environment.py)
- A key named token_env or client_secret_env is NOT refused as a literal secret, because the _env suffix makes it a reference
- Tests assert that the secret_references of PostgresConnection, MySqlConnection and MsSqlConnection are (password_env,) and that MongoDbConnection's is (connection_string_env,)

Failure examples:
- Only the top level of config is scanned, so a password nested under credentials: loads as a literal
- The secret-looking key check matches substrings, so api_token_env is refused as a literal token
- Mappings inside a list (a streams: list of dicts) are skipped, so their _env names are never resolved or filtered later

**community-table-refusals** (minScore 8) — SyncStep.source_type_problems('airbyte') returns one problem per refused setting: mode incremental, cursor, any pii: entry, any heavy: line, any Mongo document setting and skip_checks cursor_field_present. Each problem sits at ('tables', index, <setting>) and is worded so the user knows Community Sources are Full Refresh only. Because loader.py calls source_type_problems, the same refusals reach validate, run and accept-schema. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- tests/unit/domain/test_pipeline.py has one test per refused setting, each asserting the exact location tuple, e.g. ('tables', 1, 'cursor') for the second table
- The refusal for an incremental table contains 'Community Sources sync Full Refresh only'
- A table with a Mongo document setting gets exactly one problem for that location: the existing 'only for mongodb Sources; Source <name> is <type>' path in pipeline.py and the new branch do not both fire
- A full_refresh Community table with only primary_key and checks gives an empty problem list
- A pipeline file with an Airbyte Source and a heavy: line, loaded through domain/loader.py, fails with the refusal (not only when the method is called directly)

Failure examples:
- The Community branch is added after the not-mongodb fall-through, so a document setting is reported twice with two different texts
- pii: is refused only when it has drop or hash, so pii: {email: keep} loads
- A cursor without mode incremental is accepted, because only mode is checked

**not-judged-heavy-and-pii-silence** (minScore 8) — judge_heavy_read returns HeavyOutcome.NOT_JUDGED whenever HeavyFacts.not_judged is set, before any size or cursor rule. needs_heavy_slot, STAGED_OUTCOMES, heavy_note and heavy_policy.heavy_action all treat it as nothing to do. unmarked_source_pii skips tables whose SourceFacts.pii_supported is False. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- A test passes HeavyFacts(not_judged=True, rows=10**12, bytes=None) with kind FULL_REFRESH, with INCREMENTAL_CURSOR (saved_cursor=True) and with BACKFILL, and gets NOT_JUDGED each time
- needs_heavy_slot(verdict) is False for NOT_JUDGED (today it returns True for every outcome except LIGHT and SIZE_UNKNOWN), and NOT_JUDGED is not in STAGED_OUTCOMES
- For NOT_JUDGED, heavy_note(table, verdict) is None and heavy_policy.heavy_action(verdict, kind) is None in every EnvironmentKind (today only LIGHT and APPROVED return None there)
- A test in tests/unit/domain/test_pii_unmarked.py or test_pii.py shows unmarked_source_pii with an 'email' column returning [] when pii_supported=False and ['<table>.email'] when it is True

Failure examples:
- NOT_JUDGED is checked after the INCREMENTAL_CURSOR branch, so a Community verdict with saved_cursor set comes back SIZE_UNKNOWN
- heavy_policy.heavy_action is left unchanged and returns WARN for NOT_JUDGED, so a WARN path runs with no note
- pii_supported is set on SourceFacts but run_pipeline still adds LIKELY_PII_NOTE because it reads the facts before the flag is applied

**domain-stays-engine-free** (minScore 7) — The new domain code checks the manifest path only as a string and the connector name only as a pattern. It holds no knowledge of package names, venv folders, the .adops/connectors layout, subprocesses or the Airbyte message format, which belong to infrastructure. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- grep -n "airbyte-source-\|airbyte-cdk\|\.adops\|connectors/\|venv" over src/adops/domain/*.py finds nothing added by this phase
- The manifest check in domain/environment.py uses string operations (no PurePath, no os.path) and never asks whether the file exists
- tests/unit/domain/test_domain_purity.py passes unchanged (guard g6's import rule)

Failure examples:
- The manifest validator builds a PurePosixPath to normalise '..', which imports pathlib into the domain
- The domain derives the pip package name 'airbyte-source-faker' from the connector name, which is install knowledge

Healer hint: The likeliest miss is a NOT_JUDGED outcome that heavy_policy.heavy_action or needs_heavy_slot still treats as heavy: add it to both 'nothing to do' paths and test every EnvironmentKind.

</details>

### Phase 2 — Add resolved Community Source with masked secrets

Technical ID: `resolve-and-mask-community-secrets` · Source Connections · application · medium

**Goal** — The application resolves every Secret Reference in a Community Source config, carries it in a ResolvedCommunitySource whose repr hides it, removes its values from every error text, and lets test-connection answer 'connector not installed yet' as a setup message. Unit tests show a Community Source's multiple config secrets resolved into ResolvedCommunitySource, absent from its repr and from every redacted Step error, and a not-installed connector reported by test-connection as the setup message.

**Why** — Today every caller assumes one Secret Reference per connection. A connector config can hold several, and any one of them missed would be left unresolved, not filtered per Environment, and not masked. The adapters in later phases need one resolved, masked value to work with, plus one typed error for 'not installed', and both must live in the application layer, where adapters may depend on them. Removing the old one-reference property from the domain Source models happens here on purpose, in the same change that moves its last callers to the plural property.

**Changes**
- In ports.py add a frozen ResolvedCommunitySource with: connector or manifest path, version, and the resolved config (field(repr=False), with each `<key>_env: NAME` replaced by `<key>: value`). Give it a __repr__ that masks the config and secret_values() returning every resolved secret. Add it to `type ResolvedSource`.
- In ports.py add ConnectorNotInstalledError(Exception). It carries only the connector label (name or manifest path) and version, never config.
- In secrets.py change secret_references() to flatten each connection's plural `secret_references`. This covers own_environment_env, _reference_names and interface/project_secrets.project_secret_values without changing them. Add a resolve_source branch that builds ResolvedCommunitySource.
- In connection_check._check_source resolve `connection.secret_references` (all of them). Catch ConnectorNotInstalledError from probe.source and return the fixed setup message 'Source <name>: connector <label> <version> is not installed yet; it installs on the first run', not 'Source <name> is unreachable'.
- In run_pipeline._redact add a ResolvedCommunitySource branch that replaces each secret_values() entry with MASK before URL masking. Leave _document_tables, records_for and accept_schema.document_sources on their Mongo-only fall-through, and add a test that asserts it.
- Remove the now-unused singular `secret_reference` property from the Source models in domain/environment.py. Move PostgresConnection warehouse callers to the plural property.
- Write unit tests: two config secrets both resolved and both masked in a Step error, repr shows no value, own_environment_env filters a foreign config reference, and test-connection gives the setup message on ConnectorNotInstalledError.

**Files / areas**
- src/adops/application/ports.py
- src/adops/application/secrets.py
- src/adops/application/connection_check.py
- src/adops/application/run_pipeline.py
- src/adops/domain/environment.py
- tests/unit/application/test_secrets.py
- tests/unit/application/test_connection_check.py
- tests/unit/application/test_run_pipeline.py
- tests/unit/domain/test_environment.py (Asserts the singular source.secret_reference at lines 234 and 242, which this phase removes)

**How to verify**
- **All config Secret References resolve into ResolvedCommunitySource and are filtered per Environment** — tests/unit/application/test_secrets.py resolves config {credentials: {api_token_env: A}, streams: [{auth: {key_env: B}}]} into {credentials: {api_token: <A>}, streams: [{auth: {key: <B>}}]}, with no *_env key left
- **No resolved secret appears in a repr, an exception or a redacted Step error** — For a config with two secrets, repr(ResolvedCommunitySource(...)) and str(...) contain neither secret value
- **test-connection reports a missing connector install as setup, not as unreachable** — tests/unit/application/test_connection_check.py has a fake probe that raises ConnectorNotInstalledError('source-faker', '7.2.4') and asserts the exact setup message for Source shop
- **Resolution and masking stay in the application layer, and Mongo-only paths stay Mongo-only** — type ResolvedSource in application/ports.py includes ResolvedCommunitySource

**Done when** — Unit tests show a Community Source's multiple config secrets resolved into ResolvedCommunitySource, absent from its repr and from every redacted Step error, and a not-installed connector reported by test-connection as the setup message., and every check under *How to verify* passes its bar.

**Depends on** — Add Community Source settings and refusals

**Guards**
- g6: application imports only stdlib (no os/subprocess), adops.domain and adops.application.
- g1: every branch is covered in tests/unit/application with fakes; no pragma.
- g11: resolved config travels inside ResolvedCommunitySource in the PlannedStep closure, never in Dagster run config.

<details><summary>Reference — full rubric</summary>

**every-config-secret-resolved** (minScore 8) — secret_references() flattens each connection's plural secret_references, so resolve, own_environment_env, project_secrets and test-connection all see every Community config reference. resolve_source builds a ResolvedCommunitySource whose config has each '<key>_env: NAME' replaced by '<key>: value' at the same depth. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- tests/unit/application/test_secrets.py resolves config {credentials: {api_token_env: A}, streams: [{auth: {key_env: B}}]} into {credentials: {api_token: <A>}, streams: [{auth: {key: <B>}}]}, with no *_env key left
- With A set and B unset, resolve_secret_references raises the existing missing-secret error naming B
- own_environment_env(settings, 'dev', env) drops a variable that only prod's Community config names, and keeps one that dev's Community config also names
- connection_check._check_source resolves all of connection.secret_references (today it passes only [connection.secret_reference])
- After the phase, no attribute access to the singular property remains: `grep -rnE '\.secret_reference\b' src tests | grep -v 'import'` prints nothing (the adops.domain.secret_reference module imports are excluded), and warehouse callers use the plural secret_references

Failure examples:
- The resolved config keeps 'api_token_env: A' next to the new 'api_token' value, so the connector also receives the reference name
- Mappings inside lists are not substituted, so the second reference is never resolved
- tests/unit/domain/test_environment.py still asserts source.secret_reference and fails once the property is removed

**secrets-never-printed** (minScore 9) — ResolvedCommunitySource's repr shows no config values, and secret_values() returns every resolved secret. run_pipeline._redact masks each of them with MASK before URL masking. ConnectorNotInstalledError carries only the connector label and version. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- For a config with two secrets, repr(ResolvedCommunitySource(...)) and str(...) contain neither secret value
- A test feeds a Step error text containing both secrets into _redact, and both come back replaced by '***' (ports.MASK)
- secret_values() skips empty strings, and a test shows that an empty env value does not put '***' into every character gap of the error
- ConnectorNotInstalledError('source-faker', '7.2.4') has args and str holding only those two values; it takes no config parameter
- dataclasses.fields shows the config field with repr=False

Failure examples:
- secret_values() returns '' for an empty variable, and text.replace('', MASK) wraps every character of the Step error in ***
- _redact gets the new branch, but after the URL substitution, so a secret inside a URL-like string is half-masked
- A non-string config value (a numeric token loaded from YAML) is passed to str.replace and raises TypeError inside the error path

**not-installed-is-setup-message** (minScore 8) — When probe.source raises ConnectorNotInstalledError, test-connection returns the fixed text 'Source <name>: connector <label> <version> is not installed yet; it installs on the first run'. A probe that returns False still gives 'Source <name> is unreachable', and other exceptions are not swallowed. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- tests/unit/application/test_connection_check.py has a fake probe that raises ConnectorNotInstalledError('source-faker', '7.2.4') and asserts the exact setup message for Source shop
- The same suite shows that a fake probe returning False gives 'Source shop is unreachable' (connection_check.source_unreachable)
- A probe that raises RuntimeError still propagates: the except clause names ConnectorNotInstalledError only
- After the setup message, the other Sources, the Warehouse and the Targets in the same settings are still checked

Failure examples:
- The except clause catches Exception, which hides real probe bugs as 'not installed yet'
- The setup result is reported with ok=True, so a connector that is not installed reads as a passing check

**application-holds-resolution-only** (minScore 7) — ResolvedCommunitySource, ConnectorNotInstalledError and the resolution live in application/ports.py and secrets.py, with no infrastructure import. _document_tables, records_for and accept_schema's document_sources still treat only MongoDbConnection/ResolvedMongo as documents, so a Community Source takes the SQL-shaped path. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- type ResolvedSource in application/ports.py includes ResolvedCommunitySource
- A test in tests/unit/application/test_run_pipeline.py asserts that a Community Source is not in the document-source set and that its Step is treated like a SQL Step
- tests/unit/application/test_application_purity.py passes with no new allow-list entry
- The resolved config travels only inside the PlannedStep closure, never in a Dagster run_config dict (grep run_config in the diff shows no config)

Failure examples:
- accept_schema.document_sources is changed to 'not SQL', so Community tables go down the Mongo document-shape path
- secrets.py imports json or os to read the config, which trips the purity test

Healer hint: The likeliest failure is a stray caller of the removed singular secret_reference (tests/unit/domain/test_environment.py lines 234 and 242): grep for it, move every caller to the plural, and test the empty-value case in secret_values.

</details>

### Phase 3 — Add Community Source settings to the Step Fingerprint

Technical ID: `community-source-in-step-fingerprint` · Changed Steps · cross-cutting · small

**Goal** — A change to a Community Source's connector, Connector Version Pin, non-secret config, Secret Reference names or manifest file bytes changes the Step Fingerprint of each Sync Step that reads it, so it becomes a Changed Step. Every other Step's fingerprint stays byte-for-byte the same. Unit tests show a Community Source version, config or manifest change making its Sync Step a Changed Step in Branch, run and deploy plans, while existing Steps' fingerprints are unchanged.

**Why** — Source settings live in adops.yaml per Environment and never reach the Step Fingerprint today: a stage/prod deploy reruns everything on any settings change, and a Branch run ignores it. The user wants a version bump to show up as a Changed Step. This is one small slice across domain and application (about 150 lines, under 10 files, consumed by no other phase), so it is one cross-cutting phase.

**Changes**
- In branch_environment.py add canonical_source_json(connection: CommunitySourceConnection): sorted JSON of type, connector or manifest, version and config, with `_env` values kept as Secret Reference names (never values).
- Give step_fingerprint an optional `source_json: str | None = None` part that is added only when given. Add a test that pins an existing digest, so non-Community Steps do not churn.
- Give current_fingerprints (run_pipeline.py) a `sources: Mapping[str, SourceConnection]` argument. For a SyncStep whose Source is a CommunitySourceConnection, pass canonical_source_json. For a manifest Source, add its file bytes to `files`, read through the existing ProjectFiles.read_tree(<manifest folder>) and keyed by the manifest path. Add no new port method.
- Pass the sources at all three call sites: plan_branch_run (run_pipeline.py ~1243) gets the stage Environment's sources, because a Branch compares against stage's fingerprints; _saving_fingerprints (~1302) gets the running Environment's; and the deploy plan in run_lifecycle.py (~501) gets settings.environments[environment].sources. Thread the arguments from their callers.
- Write tests: a version bump, a manifest byte change and a config change each make the Step a Changed Step; changing a secret's value (same name) does not; SQL and Mongo Steps keep their digests.

**Files / areas**
- src/adops/domain/branch_environment.py
- src/adops/application/run_pipeline.py
- src/adops/application/run_lifecycle.py
- tests/unit/domain/test_branch_environment.py
- tests/unit/application/test_run_pipeline.py
- tests/unit/application/test_run_lifecycle.py
- tests/unit/application/test_run_lifecycle_deploy.py (filesAffected names tests/unit/application/test_run_lifecycle.py, which does not exist; the plan_deploy_run tests (lines 82, 137, 219) live here)
- tests/unit/application/test_run_lifecycle_branch.py (The Branch plan is tested here (run_lifecycle.py line 338 calls plan_branch_run); the stage-sources fingerprint case goes here)

**How to verify**
- **Steps without a Community Source keep their exact Step Fingerprint** — tests/unit/domain/test_branch_environment.py pins a literal hex digest for a SQL Sync Step, computed before the change, and asserts it is unchanged
- **Pin, config, reference name or manifest byte changes make a Changed Step; a secret value change does not** — Tests show each of these making the Step a Changed Step: version 7.2.4->7.2.5, config count 100->200, api_token_env A->B, and a one-byte manifest edit
- **Only the manifest file's own bytes, keyed by its Project path, enter the fingerprint** — A test with manifest connectors/api.yaml and a sibling connectors/notes.md shows that editing notes.md leaves the fingerprint unchanged and editing api.yaml changes it
- **The canonical form is pure domain; file reading stays behind the ProjectFiles port** — ProjectFiles in application/ports.py still has only read_tree

**Done when** — Unit tests show a Community Source version, config or manifest change making its Sync Step a Changed Step in Branch, run and deploy plans, while existing Steps' fingerprints are unchanged., and every check under *How to verify* passes its bar.

**Depends on** — Add Community Source settings and refusals

**Guards**
- g6: the domain part uses only json/hashlib; the manifest bytes come through the ProjectFiles port, never pathlib in application.
- g1: both the with-source and without-source paths are covered; no pragma.
- g11: no pragma; the fingerprint folds only Secret Reference names, never resolved values.

<details><summary>Reference — full rubric</summary>

**existing-digests-unchanged** (minScore 9) — step_fingerprint adds source_json only when it is given, the way used_rules is added only when it is non-empty. So every SQL, Mongo and Transform Step keeps a byte-for-byte identical digest, and no deploy reruns everything after the upgrade. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- tests/unit/domain/test_branch_environment.py pins a literal hex digest for a SQL Sync Step, computed before the change, and asserts it is unchanged
- step_fingerprint(json, files) == step_fingerprint(json, files, source_json=None), and both differ from step_fingerprint(json, files, source_json='{}')
- For a Pipeline with a Postgres Source and a Mongo Source, current_fingerprints returns the same tuples with and without the new sources argument

Failure examples:
- source_json='' is treated as given, so a Source mapping that misses the Step's Source changes the digest
- The new part is added before used_rules, so Steps with Redaction Rules get a new digest

**community-change-makes-changed-step** (minScore 8) — For a Sync Step that reads a Community Source, a change to the connector, version, non-secret config, a Secret Reference name or the manifest file bytes changes its fingerprint in the Branch plan, the run save and the deploy plan. Changing only a secret's value does not. A Step that reads another Source is unaffected. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- Tests show each of these making the Step a Changed Step: version 7.2.4->7.2.5, config count 100->200, api_token_env A->B, and a one-byte manifest edit
- A test changes only the env value behind api_token_env, and the fingerprint stays equal
- plan_branch_run uses the stage Environment's sources: a Branch whose dev settings differ from stage still compares with stage's sources. This is shown in tests/unit/application/test_run_lifecycle_branch.py or test_run_pipeline.py
- In tests/unit/application/test_run_lifecycle_deploy.py, plan_deploy_run starts at the Community Step when only that Source's version changed
- canonical_source_json output contains the Secret Reference names and no resolved values

Failure examples:
- The Branch plan passes the running Branch Environment's sources, so a Branch never matches stage and always reruns from the Community Step
- canonical_source_json dumps the model with mode='python', so key order or a frozen tuple makes equal settings hash differently between runs
- Only the deploy call site gets the sources, so a stage run saves fingerprints without the source part and the next deploy sees every Community Step as changed

**manifest-bytes-scoped** (minScore 8) — The manifest bytes come through ProjectFiles.read_tree of the manifest's folder, whose keys are relative to that folder. Exactly the manifest file is added to the Step's files, keyed by its full Project-relative manifest path. No sibling file and no whole-Project tree is fingerprinted. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- A test with manifest connectors/api.yaml and a sibling connectors/notes.md shows that editing notes.md leaves the fingerprint unchanged and editing api.yaml changes it
- A test with manifest api.yaml at the Project root shows that other root files are not fingerprinted (read_tree('') would return the whole Project)
- For that Step, the files mapping passed to step_fingerprint has exactly one key, equal to the manifest path from adops.yaml
- A manifest missing from the Project raises the existing ProjectReadError naming the path, not a KeyError

Failure examples:
- The whole read_tree(folder) result is merged into files, so any README beside the manifest churns the Step
- The relative key 'api.yaml' is used, so two Sources with connectors/a/api.yaml and connectors/b/api.yaml cannot be told apart
- A root-level manifest reads the whole Project tree, including .adops/ and the DuckDB file, on every plan

**fingerprint-parts-in-their-layers** (minScore 7) — canonical_source_json lives in domain/branch_environment.py and uses only json. Application code reads manifest bytes only through the existing ProjectFiles port and adds no new port method. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- ProjectFiles in application/ports.py still has only read_tree
- No pathlib or os import is added under src/adops/application or src/adops/domain (test_application_purity.py and test_domain_purity.py pass)
- The sources argument of current_fingerprints is a Mapping[str, SourceConnection], not resolved connections, so no secret value can reach it

Failure examples:
- The application builds the manifest path with pathlib.PurePosixPath to find its folder
- The resolved Source, with secret values, is passed to current_fingerprints

Healer hint: The likeliest failure is fingerprinting the whole read_tree of the manifest's folder (or the whole Project, for a root-level manifest): pick out the single manifest file and key it by its full path.

</details>

### Phase 4 — Add isolated connector installer and protocol runner

Technical ID: `connector-runner-and-probe` · Sync · infrastructure · medium

**Goal** — One infrastructure module installs a pinned connector into its own virtual environment under .adops/connectors/ and runs it as a separate program over the Airbyte protocol (check, discover, read; JSON-line messages on stdout). Every run has a wall-clock limit, a private config file and fixed error texts. The test-connection probe uses it. Installs unused for 30 days are pruned after an install, skipping any folder a run holds. tests/unit/infrastructure/test_airbyte_connector.py drives the fake connector script through install, lock-safe prune of installs unused for 30 days, check, discover and read, including a killed hang and a secret echoed by the connector that appears in no raised error, at 100% branch coverage.

**Why** — PyAirbyte cannot share adops's lock file, so adops drives connectors directly the way PyAirbyte does inside, with no new dependency. All process spawning, timeouts and secret-safe error handling live in this one module behind an injected process-runner seam, so unit tests need no network and reach 100% coverage. The probe is this module's first user and checks with a 10 s kill.

**Changes**
- Create infrastructure/airbyte_connector.py with ConnectorInstall. Its folder is <project>/.adops/connectors/<package>-<version>-py<major>.<minor>/, never under .adops/dlt/<env>, which a Warehouse Switch moves aside. The package is `airbyte-<connector>==<version>` for a registry connector and `airbyte-cdk==<version>` for a manifest connector.
- installed() checks a marker file written last. install() runs `<sys.executable> -m venv` and `pip install <package>==<version>` into a temporary sibling folder, writes the marker, then renames it into place; it holds an flock so parallel Pipelines install once; 15-minute limit. The folder key includes the Python minor version: <project>/.adops/connectors/<package>-<version>-py<major>.<minor>/. On failure raise 'connector <label> <version> could not be installed: <pip's last error line>' — pip never receives the config, so its error line holds no secret; still pass it through the existing secret masking.
- Prune by last use, lock-safe: every check, discover and read takes a shared flock on its venv folder and touches a last-used marker. After a successful install, prune takes an exclusive non-blocking flock per other folder of the same package, skips any it cannot lock, and deletes only folders whose last-used marker is older than 30 days. No Environment pin list is needed. Never delete the folder just installed.
- Add ConnectorProgram with check (10 s), discover (120 s) and read(stream) (a long constant limit). It runs the venv's console script: the connector's own script, or the airbyte-cdk declarative-manifest entry point with the Project's manifest. Confirm in airbyte-cdk 7.51.0 how that entry point takes a local manifest (e.g. injected into the config as __injected_declarative_manifest) and record it in the module docstring. Do not use airbyte-source-declarative-manifest.
- Write the resolved config (and the configured catalog for read: the one stream, full_refresh/overwrite) to 0600 files in a private temp folder, deleted in finally. Start the program with a minimal environment (PATH, HOME, LANG, TMPDIR and DO_NOT_TRACK=1), never the adops process env with other secrets. Send stderr to DEVNULL.
- Parse stdout lines as AirbyteMessages. Yield RECORD data for read; return CATALOG for discover and CONNECTION_STATUS for check. Drop LOG messages. Turn TRACE errors, non-zero exits, bad JSON and timeouts (kill the process group) into fixed texts that carry no connector text.
- Put process start behind an injected ProcessRunner callable (default: subprocess.Popen with a deadline), so unit tests drive tests/unit/infrastructure/fake_connector.py: a small python script that prints AirbyteMessages per verb and has modes to hang, crash, emit a TRACE error and echo a secret to stderr/LOG/TRACE. No network in unit tests.
- In connection_probe.py add a ResolvedCommunitySource branch. If the connector is not installed, raise ConnectorNotInstalledError (never install). Otherwise run check with the 10 s kill and return True only on CONNECTION_STATUS SUCCEEDED, False on anything else.
- Add test_only_the_connector_module_starts_connector_programs, modelled on test_only_the_dbt_adapter_imports_dbt. It AST-scans src/adops and asserts the exact set of modules importing subprocess is {interface/mcp_server.py, infrastructure/git_start.py, infrastructure/airbyte_connector.py}.

**Files / areas**
- src/adops/infrastructure/airbyte_connector.py
- src/adops/infrastructure/connection_probe.py
- tests/unit/infrastructure/test_airbyte_connector.py
- tests/unit/infrastructure/fake_connector.py
- tests/unit/infrastructure/test_connection_probe.py

**How to verify**
- **A pinned connector installs once, atomically, into its own folder outside the dlt state** — tests/unit/infrastructure/test_airbyte_connector.py asserts that the folder name for source-faker 7.2.4 is airbyte-source-faker-7.2.4-py<sys.version_info.major>.<minor> under .adops/connectors, not under .adops/dlt (which the Warehouse Switch moves aside)
- **Prune removes only other installs that have been unused for 30 days and that no run holds** — A test with three folders (31 days unused; 2 days unused; 31 days unused but shared-locked by a held handle) deletes only the first
- **Config secrets reach only a private file, and no connector text reaches an error** — The 'echo secret' mode of fake_connector.py writes the secret to stderr, to a LOG message and to a TRACE error message, and a test asserts the secret is in no raised exception's str or args
- **Every verb has a wall-clock limit and kills its process group, and the probe never installs** — A test with the fake connector's 'hang' mode and a shortened limit returns within the limit plus 2 s and leaves no child process (the process group id is gone)
- **The connector module is the only new place that starts programs** — test_only_the_connector_module_starts_connector_programs asserts that the set of subprocess importers equals {interface/mcp_server.py, infrastructure/git_start.py, infrastructure/airbyte_connector.py}, written the way test_only_the_dbt_adapter_imports_dbt asserts its set

**Done when** — tests/unit/infrastructure/test_airbyte_connector.py drives the fake connector script through install, lock-safe prune of installs unused for 30 days, check, discover and read, including a killed hang and a secret echoed by the connector that appears in no raised error, at 100% branch coverage., and every check under *How to verify* passes its bar.

**Depends on** — Add resolved Community Source with masked secrets

**Guards**
- g1: the real Popen glue is covered by running the fake connector script; the install path is covered through the injected runner; no pragma.
- g11: no pragma; config with secrets lives only in a deleted 0600 temp file and the in-memory ResolvedCommunitySource.
- g2: no new dependency; pyproject.toml and uv.lock untouched.
- g6: subprocess and venv code stays in infrastructure; the subprocess-importers guard test makes this module the only new spawner.

**Rollback** — Connector installs are plain folders under <project>/.adops/connectors/; deleting a folder undoes an install, and the next run reinstalls it.

<details><summary>Reference — full rubric</summary>

**install-atomic-and-isolated** (minScore 8) — ConnectorInstall puts airbyte-<connector>==<version> (or airbyte-cdk==<version> for a manifest) into <project>/.adops/connectors/<package>-<version>-py<major>.<minor>/. It installs into a temporary sibling folder, writes the marker last and renames into place, and holds an flock so parallel installers install once. A pip failure becomes 'connector <label> <version> could not be installed: <last pip error line>' after secret masking. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- tests/unit/infrastructure/test_airbyte_connector.py asserts that the folder name for source-faker 7.2.4 is airbyte-source-faker-7.2.4-py<sys.version_info.major>.<minor> under .adops/connectors, not under .adops/dlt (which the Warehouse Switch moves aside)
- A test where the runner fails after creating the venv leaves no folder that installed() reports as installed, and no half-renamed target
- Two installs of the same pin, started from two threads through the injected runner, call pip once
- A manifest connector's install command names airbyte-cdk==7.51.0 and never airbyte-source-declarative-manifest
- A test asserts that the install runner call has a 15-minute limit

Failure examples:
- The marker is written before pip finishes, so a killed install looks installed and every later run fails
- The second waiter on the flock reruns the install and fails on rename, because the target already exists
- The folder key leaves out the Python minor version, so a Server image upgrade reuses a venv built for another Python

**prune-only-stale-unlocked** (minScore 8) — After a successful install, prune visits only other folders of the same package. For each it takes a non-blocking exclusive flock, skips any folder it cannot lock, deletes only those whose last-used marker is older than 30 days, and never deletes the folder just installed. check, discover and read hold a shared flock and touch the last-used marker. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- A test with three folders (31 days unused; 2 days unused; 31 days unused but shared-locked by a held handle) deletes only the first
- A folder of a different package with a 90-day-old marker is not deleted
- A folder with no last-used marker (an interrupted install) is not deleted on folder mtime alone; the rule used is stated in the module docstring and tested
- Running check through ConnectorProgram updates the time of the last-used marker

Failure examples:
- Age is read from the folder's mtime, which pip and Python bytecode writes keep fresh or stale unpredictably
- Prune takes a blocking exclusive lock and waits behind a long read instead of skipping
- Old folders of every package are pruned, so a second Pipeline's pinned connector is deleted while it is idle

**secret-safe-process-boundary** (minScore 9) — The resolved config and catalog go to 0600 files in a private temp folder that is deleted in finally, also after a timeout. The program runs with only PATH, HOME, LANG, TMPDIR and DO_NOT_TRACK=1, and stderr goes to DEVNULL. LOG messages are dropped. TRACE errors, non-zero exits, bad JSON and timeouts become fixed texts with no connector output. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- The 'echo secret' mode of fake_connector.py writes the secret to stderr, to a LOG message and to a TRACE error message, and a test asserts the secret is in no raised exception's str or args
- A test inspects the env passed to the injected ProcessRunner and finds exactly the five allowed keys; a fake ADOPS_* or *_PASSWORD variable set in os.environ is absent
- A test reads the config file's mode during the fake run (0o600), and finds the temp folder gone after both a normal exit and a killed hang
- The argv passed to the runner contains the config file path and never a config value

Failure examples:
- The TRACE error's error.message is copied into the raised text because it 'helps debugging'
- The temp folder is removed only on success, so a timed-out read leaves the token on disk
- env=None is passed to Popen, so the connector inherits every adops secret in os.environ

**bounded-runs-and-probe** (minScore 8) — check stops at 10 s, discover at 120 s and read at its long constant. A timeout kills the whole process group and raises a fixed text. For a ResolvedCommunitySource, connection_probe.source raises ConnectorNotInstalledError when the connector is not installed, and otherwise returns True only on CONNECTION_STATUS SUCCEEDED. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- A test with the fake connector's 'hang' mode and a shortened limit returns within the limit plus 2 s and leaves no child process (the process group id is gone)
- tests/unit/infrastructure/test_connection_probe.py shows: not installed gives ConnectorNotInstalledError and the install runner is never called; FAILED status gives False; a timeout gives False; SUCCEEDED gives True
- With the fake script, discover returns the CATALOG message and read yields only RECORD data dicts for the requested stream, skipping STATE and LOG messages
- A line of non-JSON on stdout ends the call with the fixed bad-output text, not json.JSONDecodeError

Failure examples:
- Only the direct child is killed, so a connector that forks keeps running after the timeout
- The probe calls install() when the folder is missing, so test-connection needs PyPI and takes minutes
- read yields RECORD messages for every stream the connector emits, instead of only the requested one

**only-module-that-spawns** (minScore 7) — subprocess and venv use stays inside infrastructure/airbyte_connector.py, behind the injected ProcessRunner, and an AST test pins the exact set of modules that import subprocess. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- test_only_the_connector_module_starts_connector_programs asserts that the set of subprocess importers equals {interface/mcp_server.py, infrastructure/git_start.py, infrastructure/airbyte_connector.py}, written the way test_only_the_dbt_adapter_imports_dbt asserts its set
- connection_probe.py imports from airbyte_connector, not from subprocess
- pyproject.toml and uv.lock are unchanged in the diff (git diff --stat shows neither)

Failure examples:
- connection_probe.py calls subprocess.run directly for a quick check, which adds a fourth importer and a second, unguarded spawn path

Healer hint: The likeliest failure is a secret leaking through a TRACE message, the inherited env, or a temp file left after a timeout: run the fake connector's echo-secret and hang modes, and assert on the exception text, the runner env and the temp folder.

</details>

### Phase 5 — Connect Community Sources to the Sync port

Technical ID: `community-feed-into-sync` · Sync · infrastructure · medium

**Goal** — A Sync Step on a Community Source installs the connector at first run (before any read), measures Source facts from the stream catalog, and loads each stream as a Full Refresh table through dlt. It reuses the existing Checks, Breaking Change, Run Log and error-guard paths unchanged, and sets source_rows to the records read. tests/unit/infrastructure/test_dlt_sync_community.py shows a Community Sync Step loading streams as Full Refresh tables into DuckDB and Postgres with source_rows equal to records read and catalog-based Breaking Change facts, at 100% branch coverage.

**Why** — The DltSync adapter already takes a constructor-injected feed for Mongo, so Community Sources follow the same pattern behind the one Sync port, and the application needs no new code path. Catalog-based SourceFacts let the SQL Breaking Change comparison run as it is, and counting records read keeps row_count_matches from failing.

**Changes**
- Create infrastructure/community_feed.py with CommunityFeed(project_dir, connector factory). preflight(step, source) does the following. It installs the connector if missing (the one place install happens, so first run needs PyPI network). It runs check, and a failure raises SourceUnreachable(<first table>). It runs discover, and for each table returns SourceFacts with: table_exists (the stream is in the catalog); columns and column_types from the stream's top-level JSON Schema properties, with names normalized by dlt's snake_case naming convention and types mapped string->text, integer->bigint, number->double, boolean->bool, date-time->timestamp, date->date, object/array->json; row_count=None; pii_supported=False.
- Load: for each table run one `read` of that stream. Feed a counting generator into dlt.resource(table_name=<stream>, write_disposition='replace', columns=<catalog hints>, max_table_nesting=0), so nested objects and arrays land as JSON columns, not child tables. Return the load facts through the existing _measure_warehouse/_load_facts helpers with source_rows = records read.
- In dlt_sync.py add a `community: CommunityFeed | None` constructor argument. Add ResolvedCommunitySource branches in heavy_facts (return HeavyFacts(not_judged=True), measuring nothing), preflight and sync. Wrap every call in the existing _guarded so only fixed messages leave. Do not attach the PiiSampleCounter to Community loads.
- In environment_warehouse.py `_StepPieces.sync()` pass community=CommunityFeed(self.project, ...), the only production constructor, so run, MCP and accept-schema all get it.
- Write unit tests with the fake connector script (through the injected seam): faker-like streams load into DuckDB, and one case loads into the Postgres Warehouse through the existing ADOPS_TEST_POSTGRES_DSN fixture (fail, never skip). Also cover: a changed catalog type gives a Breaking Change through the unchanged run_pipeline path; an unreachable check maps to SourceUnreachable; a crashing read gives the fixed Step message with no secret; first-run install is called once.
- Leave accept_schema's Mongo-only document branch as the fall-through, so relaxes_dropped is True for Community Sources (make_columns_nullable runs on the Warehouse table through dlt), and cover it with an accept-schema test on a Community table.

**Files / areas**
- src/adops/infrastructure/community_feed.py
- src/adops/infrastructure/dlt_sync.py
- src/adops/infrastructure/environment_warehouse.py
- tests/unit/infrastructure/test_community_feed.py
- tests/unit/infrastructure/test_dlt_sync_community.py
- tests/unit/infrastructure/test_environment_warehouse.py

**How to verify**
- **Source facts come from the stream catalog, with types and names a Breaking Change can compare** — tests/unit/infrastructure/test_community_feed.py maps a property with type ['null','integer'] to bigint, and {'type':'string','format':'date-time'} to timestamp
- **Each stream loads as a replaced table, with nested values as JSON and source_rows equal to records read** — tests/unit/infrastructure/test_dlt_sync_community.py loads two fake streams into DuckDB and asserts warehouse row count == records read == LoadFacts.source_rows
- **The connector installs before any read, once, and every failure leaves only fixed text** — A test counts install calls on a fresh project: exactly one across preflight and sync of a two-table Step, and zero when the connector is already installed
- **Community Sources plug in behind the one Sync port, with no new application path** — git diff --stat for the phase shows no change under src/adops/application/

**Done when** — tests/unit/infrastructure/test_dlt_sync_community.py shows a Community Sync Step loading streams as Full Refresh tables into DuckDB and Postgres with source_rows equal to records read and catalog-based Breaking Change facts, at 100% branch coverage., and every check under *How to verify* passes its bar.

**Depends on** — Add isolated connector installer and protocol runner, Add Community Source settings and refusals

**Guards**
- g1: every branch is covered with the fake connector script and real dlt; no pragma.
- g11: errors pass through _guarded; no connector text reaches a Step error.
- g2: dlt is already a dependency; no lock change.
- The unit Postgres fixture fails, never skips, when ADOPS_TEST_POSTGRES_DSN is unset (decisions.md rule).

**Rollback** — The first real run creates .adops/connectors/<package>-<version>-py<major>.<minor>/; deleting that folder is the only cleanup, and the Warehouse tables follow the normal Full Refresh replace.

<details><summary>Reference — full rubric</summary>

**catalog-to-source-facts** (minScore 8) — CommunityFeed.preflight returns SourceFacts per table. table_exists comes from the catalog. Column names are normalised by dlt's snake_case convention. JSON Schema types are mapped string->text, integer->bigint, number->double, boolean->bool, date-time->timestamp, date->date and object/array->json. row_count is None and pii_supported is False. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- tests/unit/infrastructure/test_community_feed.py maps a property with type ['null','integer'] to bigint, and {'type':'string','format':'date-time'} to timestamp
- A property named 'createdAt' appears as column 'created_at'
- A stream missing from the catalog gives table_exists False, so the existing Check text 'table not found in the Source' appears
- Every returned SourceFacts has pii_supported False and row_count None
- A test changes one catalog type from integer to string between runs, and the unchanged run_pipeline path halts the Step as a Breaking Change

Failure examples:
- A nullable type list ['null','integer'] is not unwrapped and falls through to text, so every nullable column looks like a type change
- Column names are left in camelCase while dlt loads snake_case, so the snapshot compares different names and reports dropped columns
- An unknown JSON Schema type raises KeyError inside preflight instead of mapping to a safe default

**full-refresh-load-and-counts** (minScore 8) — sync runs one read per table and feeds a counting generator into dlt.resource with write_disposition='replace' and max_table_nesting=0. It reports source_rows as the number of records read, so row_count_matches passes and no child tables appear. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- tests/unit/infrastructure/test_dlt_sync_community.py loads two fake streams into DuckDB and asserts warehouse row count == records read == LoadFacts.source_rows
- Running the same Step twice leaves the row count equal to one read (replace, not append)
- A record with a nested object and a list lands in one table with JSON columns, and no '<table>__<field>' child table exists
- The Postgres Warehouse case runs through the ADOPS_TEST_POSTGRES_DSN fixture and fails, not skips, when the variable is unset
- row_count_matches is PASS for the Community table (with source_rows None it fails with 'the Source row count was not measured')

Failure examples:
- source_rows is left None because there is no Source COUNT, so every Community Step fails row_count_matches
- The count is taken from len(list(records)) before the load, which reads the stream twice
- max_table_nesting is not set, so dlt splits lists into child tables the snapshot does not know

**install-first-and-guarded-errors** (minScore 8) — The first Community Step installs the missing connector before check, discover or read, and only once per Step. A failed check raises SourceUnreachable(<first table>). Every other call runs inside DltSync._guarded, so only fixed messages leave. heavy_facts returns HeavyFacts(not_judged=True) without measuring anything, and no PiiSampleCounter is attached. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- A test counts install calls on a fresh project: exactly one across preflight and sync of a two-table Step, and zero when the connector is already installed
- A fake check that returns FAILED surfaces as SourceUnreachable for the first table (it passes through _guarded unchanged)
- The fake connector's crash mode during read gives the Step error 'Pipeline <p>, Step <s>, table <t>: load failed' (the fixed text dlt_sync._guarded already builds), with no secret and no connector text
- heavy_facts for a ResolvedCommunitySource returns not_judged=True and never calls source_engine (which would read source.kind)
- SyncResult.sampled_pii is empty for a Community Step

Failure examples:
- heavy_facts falls into the SQL branch and calls source_engine(source.kind), crashing with AttributeError before the run starts
- install runs inside heavy_facts and again inside preflight, so a fresh project installs twice under the lock
- A ConnectorProgram error is raised outside _guarded in preflight, so its text reaches the Step error unfiltered

**adapter-only-wiring** (minScore 7) — Outside the new feed, the only changes are the DltSync constructor argument and branches, and the single production construction in environment_warehouse.py _StepPieces.sync. Run, MCP and accept-schema all reach it through that one constructor. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- git diff --stat for the phase shows no change under src/adops/application/
- DltSync(...) calls in tests that leave out community still construct and pass (the new argument is keyword-only with a default)
- grep -rn "CommunityFeed(" src returns exactly one production call, in infrastructure/environment_warehouse.py
- An accept-schema unit test on a Community Source reaches the catalog facts through the same Sync

Failure examples:
- run_pipeline gains an isinstance(source, ResolvedCommunitySource) branch to skip Checks, which splits the Sync path
- CommunityFeed is constructed separately in the MCP server, so accept-schema and MCP runs use different install folders

Healer hint: The likeliest failure is source_rows left None (row_count_matches then fails every Community Step) or nullable JSON Schema type lists not unwrapped: count records in the generator, and normalise ['null', T] to T before mapping.

</details>

### Phase 6 — Fix three first-run Community bugs: retyped columns, deploy marker, down Source

Technical ID: `community-retype-variant-columns` · Sync (one phase by user choice: the deploy-marker line is the Sync Step's Changed Steps rule for Community Sources) · cross-cutting · small

**Goal** — Three small fixes found on Community Sources' first real runs. (1) A Community column that the Warehouse already holds with another dlt type loads into its own variant column (<column>__v_<type>, e.g. amount__v_text), as ADR-0017 says; the stored column is kept and left NULL for the new rows, and a column whose type did not change loads as before. (2) The Settings Marker leaves Community Source entries out, because the Step Fingerprint of every Sync Step that reads one already covers its settings; so a Community version pin bump or config edit makes a stage/prod deploy rerun from that Sync Step instead of in full, and an Environment with no Community Source keeps exactly the marker it has today. (3) A Community connector check that times out or errors at preflight makes the run say 'Source is unreachable', as test-connection does, instead of 'preflight failed'. tests/unit/infrastructure/test_dlt_sync_community.py shows a Community column first loaded as bigint and then retyped to text loads its new rows into amount__v_text on DuckDB and Postgres; tests/unit/application/test_run_lifecycle_deploy.py shows a Community version bump plans a from_step deploy at its Sync Step with the pinned no-Community marker digest unchanged; and a Community check timeout at preflight fails the Step as Source unreachable. The unit suite stays at 100% branch coverage.

**Why** — column_hints currently tells dlt the column's new type, which overrides the stored column, so dlt never makes a variant and the load fails. MongoFeed.resource already handles this case. It compares the catalog types with dlt_sync._loaded_types(pipeline), then renames both the hint and the row key to column + VARIANT_SUFFIX. Using the same rule in CountedRead keeps one way of doing this in the repo. It also avoids dlt's partial coercion: if the hint were simply dropped, values like '10' would go into the bigint column while '10 EUR' went into the variant, splitting one retype across two columns row by row. Fix (2): settings_marker (domain/deploy_rerun.py:54-67) hashes environments[env].model_dump including Community Source entries, and run_lifecycle.py:499-514 turns any marker change into a FULL plan, although current_fingerprints (run_pipeline.py:1265-1291) already folds each Community Source's settings and manifest into the Step Fingerprint of the Sync Step that reads it, on every caller (run_pipeline.py:1248, 1340; run_lifecycle.py:507). Leaving the entries out follows the h41 precedent (pii_rules out of the marker, folded into the fingerprint instead). Fix (3): CommunityFeed.preflight maps only a non-SUCCEEDED check to SourceUnreachable (community_feed.py:117-119); a check ConnectorRunError reaches DltSync._guarded and becomes 'preflight failed' (dlt_sync.py:308-311, 562-577), while connection_probe.py:82-84 maps the same error to unreachable. Mapping it next to the existing FAILED branch keeps discover and read errors as they are. All three fixes are a few lines each, so they share one phase instead of adding an 8th.

**Changes**
- In community_feed.py, CountedRead.resource takes loaded_types: Mapping[str, str], which is dlt's stored types for this table, keyed by normalized column name. For each catalog property it normalizes the name with NAMING.normalize_identifier and computes column_type(schema). When that column is in loaded_types with a different type, the property maps to the variant name <normalized>__v_<type>, built with the existing VARIANT_SUFFIX from mongo_feed.py (import it; do not copy it). It then uses that name for both the dlt column hint and the record key that _read yields. All other columns keep their current hint unchanged.
- In dlt_sync.py, _load_stream passes _loaded_types(pipeline).get(<normalized table name>, {}) into read.resource(...). This is the same call _load_documents makes at dlt_sync.py:711. No other dlt_sync change is made, and Preflight Facts, Breaking Change detection and accept_schema stay unchanged.
- In test_community_feed.py, add pure resource tests. A column loaded as bigint whose catalog says string gets the hint and record key amount__v_text. A column whose loaded type matches keeps its name. A camelCase property (createdAt) is compared under its normalized name. A table with nothing loaded yet ({}) gives the plain hints.
- In test_dlt_sync_community.py, add a real dlt load test over the existing shop fixture (DuckDB and Postgres, ADOPS_TEST_POSTGRES_DSN fails rather than skips). First load amount as integer. Then call adapter.sync with the catalog retyped to string and records like '10 EUR'. Assert that the load succeeds, the stored amount column keeps its bigint type, amount__v_text has the text type, and SELECT amount, amount__v_text returns (None, '10 EUR'). This test uses the same pattern as test_dlt_sync.py:958 test_an_accepted_retype_loads_into_a_variant_column, and it is the unit test that loads over an existing table, which the earlier fake-only tests never did.
- Leave the existing halt test unchanged: test_dlt_sync_community.py:176 test_a_retyped_catalog_column_halts_the_step_as_a_breaking_change must still pass, because detection still compares the catalog facts with the snapshot.
- In domain/deploy_rerun.py, settings_marker leaves out of the hashed Environment block every entry of sources whose model is a CommunitySourceConnection (selected by model type, not by Source name), e.g. model_dump(mode='json', exclude={'sources': {<community names>}}). Everything else in the payload, the JSON separators and sort order stay as they are, so an Environment with no Community Source hashes to exactly the same digest as before. The docstring says why: each Sync Step that reads a Community Source carries its settings in its Step Fingerprint.
- In tests/unit/domain/test_deploy_rerun.py, add marker tests: changing a Community Source's version, connector, manifest path or a config value (including renaming an _env Secret Reference) leaves the marker unchanged; adding or removing a Community entry leaves it unchanged; an Environment with a SQL Source plus a Community Source has the same marker as with the SQL Source alone; editing that SQL Source still changes it. The pinned digest test test_an_adops_yaml_without_a_pii_salt_keeps_its_old_settings_marker stays unedited and passes.
- In tests/unit/application/test_run_lifecycle_deploy.py, add a plan_deploy_run case: with a saved marker, saved fingerprints, a Schedule and no unseen records, an adops.yaml whose only change is the Community Source's version gives a from_step plan at the Sync Step that reads it (not full), and a Pipeline that reads no Community Source plans unchanged.
- In infrastructure/community_feed.py, CommunityFeed.preflight turns a ConnectorRunError raised by program.check() (the first call and the retry after ConnectorNotInstalledError alike) into SourceUnreachable(step.tables[0].name), beside the existing non-SUCCEEDED branch. A ConnectorRunError from discover() is not mapped and still ends as 'preflight failed'. DltSync._guarded is not changed.
- In tests/unit/infrastructure/test_community_feed.py and test_dlt_sync_community.py, add cases with the existing fake connector: a check that hangs past the check limit (mode 'hang', with the short limit the existing probe tests use) or crashes (mode 'crash') raises SourceUnreachable from preflight, and through DltSync.preflight the Step fails as Source unreachable, not 'preflight failed'; a discover failure is still not SourceUnreachable.

**Files / areas**
- src/adops/infrastructure/community_feed.py
- src/adops/infrastructure/dlt_sync.py
- tests/unit/infrastructure/test_community_feed.py
- tests/unit/infrastructure/test_dlt_sync_community.py
- src/adops/domain/deploy_rerun.py
- tests/unit/domain/test_deploy_rerun.py
- tests/unit/application/test_run_lifecycle_deploy.py

**How to verify**
- **Hint and record key both move to the variant name, compared under dlt names** — In src/adops/infrastructure/community_feed.py, CountedRead.resource takes a loaded_types mapping (dlt column name -> dlt data_type) and builds the variant name as NAMING.normalize_identifier(<property>) + VARIANT_SUFFIX.format(type=<catalog type>), not from the raw property name.
- **A real dlt load over an existing bigint column lands in amount__v_text on DuckDB and Postgres** — With ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres set, `uv run pytest tests/unit/infrastructure/test_dlt_sync_community.py -q -k variant -v` passes and lists both a [duckdb] and a [postgres] case for the new test (the test takes the `shop` fixture, which is parametrized over duckdb and postgres).
- **Unchanged columns, fresh tables and the unaccepted-retype halt behave as before** — `uv run pytest 'tests/unit/infrastructure/test_dlt_sync_community.py::test_a_retyped_catalog_column_halts_the_step_as_a_breaking_change' -q` passes and `git diff tests/unit/infrastructure/test_dlt_sync_community.py` shows no change inside that test.
- **The retype fix stays in infrastructure and reuses VARIANT_SUFFIX and _loaded_types** — `grep -n 'VARIANT_SUFFIX' src/adops/infrastructure/community_feed.py` shows it imported from adops.infrastructure.mongo_feed, and `grep -n '__v_' src/adops/infrastructure/community_feed.py` finds no literal suffix.
- **Community Source entries leave the Settings Marker; every other marker stays byte-identical** — In src/adops/domain/deploy_rerun.py, settings_marker picks Community entries with isinstance(<source>, CommunitySourceConnection) (imported from adops.domain.environment), never by Source name, and still builds the payload with model_dump(mode="json") and json.dumps(..., sort_keys=True, separators=(",", ":")).
- **A Community check that times out or errors at preflight fails the Step as Source unreachable** — In src/adops/infrastructure/community_feed.py, preflight catches ConnectorRunError only around program.check() (both calls) and raises SourceUnreachable(step.tables[0].name); `git diff src/adops/infrastructure/dlt_sync.py` shows no change to _guarded.

**Done when** — tests/unit/infrastructure/test_dlt_sync_community.py shows a Community column first loaded as bigint and then retyped to text loads its new rows into amount__v_text on DuckDB and Postgres; tests/unit/application/test_run_lifecycle_deploy.py shows a Community version bump plans a from_step deploy at its Sync Step with the pinned no-Community marker digest unchanged; and a Community check timeout at preflight fails the Step as Source unreachable. The unit suite stays at 100% branch coverage., and every check under *How to verify* passes its bar.

**Depends on** — Connect Community Sources to the Sync port, Add Community Source settings to the Step Fingerprint

**Guards**
- g1: every new branch (variant vs unchanged column, empty loaded_types, Community entries present/absent in the marker, check error on first call and on retry) is covered; Postgres case fails, never skips, without ADOPS_TEST_POSTGRES_DSN.
- g11: no pragma; the load stays inside DltSync._guarded so only the fixed 'load failed' text can leave.
- g6: domain/deploy_rerun.py keeps its imports pure (CommunitySourceConnection comes from domain/environment.py); application/ is untouched; engine code stays in infrastructure/.
- g3: ruff passes.

**Rollback** — Revert the src edits; no Warehouse migration is involved. A variant column already created in a dev Warehouse stays as an extra nullable column, which ADR-0017 already allows. A stage/prod Environment with a Community Source whose saved marker was computed before the change sees one marker difference and reruns in full once; h48 is unreleased, so no published marker holds Community entries.

<details><summary>Reference — full rubric</summary>

**variant-rename-keeps-hint-and-record-in-step** (minScore 8) — CountedRead.resource(loaded_types) sends a retyped column's values to <normalized>__v_<type> by renaming the dlt column hint and the key of every record _read yields to the same name, comparing the normalized property name and column_type(schema) with dlt's stored data_type. Scale: 10 = every bullet holds and one test also retypes a camelCase property and checks that the hint and the yielded record key both carry the normalized variant name; 8 (expected for a competent, complete fix) = every bullet holds; below 8 = the hint and the record key can disagree, or names are compared raw.

Pass criteria:
- In src/adops/infrastructure/community_feed.py, CountedRead.resource takes a loaded_types mapping (dlt column name -> dlt data_type) and builds the variant name as NAMING.normalize_identifier(<property>) + VARIANT_SUFFIX.format(type=<catalog type>), not from the raw property name.
- `uv run pytest tests/unit/infrastructure/test_community_feed.py -q` passes and includes a test with loaded_types {'amount': 'bigint'} and a string catalog type for amount that asserts both: the resource's column hints hold 'amount__v_text' with data_type 'text' and no 'amount' hint, and the records the resource yields have the key 'amount__v_text' and no 'amount' key.
- The same file has a case where the catalog property 'createdAt' is retyped against loaded_types {'created_at': <other type>} and the hint and record key are 'created_at__v_<type>'.
- The catalog type is compared directly with the loaded_types value, because column_type already returns dlt type names (JSON_SCHEMA_TYPES maps 'string' to 'text' and 'integer' to 'bigint'); `grep -n DLT_TYPES src/adops/infrastructure/community_feed.py` finds nothing.
- A record that lacks the retyped property, or holds None for it, loads without a KeyError (a test yields such a record through the resource).

Failure examples:
- Plausible: the hint is renamed to amount__v_text but _read still yields {'amount': '10 EUR'}; dlt then gets a text hint for an empty variant column and tries to coerce '10 EUR' into the bigint amount column, so the load fails.
- Plausible: the check is `name in loaded_types` with the raw property name 'createdAt', so a retyped camelCase column never matches dlt's 'created_at' and the load fails as before.
- Plausible: the rename does `record[variant] = record.pop(name)` for every record, so a record without the property raises KeyError inside the load and the Step fails with 'load failed'.

**real-load-retype-on-both-warehouses** (minScore 8) — tests/unit/infrastructure/test_dlt_sync_community.py proves with real dlt loads through the parametrized shop fixture that a Community column first loaded as integer and then synced with a string catalog loads its new rows into amount__v_text while the stored amount column keeps its bigint type. Scale: 10 = every bullet holds, including a second retyped sync on the same table; 8 (expected) = every bullet except the repeat sync; below 8 = DuckDB only, or a test that never loads over a table dlt already holds.

Pass criteria:
- With ADOPS_TEST_POSTGRES_DSN=postgresql://postgres:adops@localhost:55432/postgres set, `uv run pytest tests/unit/infrastructure/test_dlt_sync_community.py -q -k variant -v` passes and lists both a [duckdb] and a [postgres] case for the new test (the test takes the `shop` fixture, which is parametrized over duckdb and postgres).
- The test's first load is an adapter sync with amount as integer on the same project and Warehouse it later retypes; it does not seed the table with raw SQL.
- The retyped sync (catalog amount as string, a record like '10 EUR') raises nothing, and afterwards shop.column_types(<table>) reports amount as the bigint type and amount__v_text as the text type.
- The test asserts that `SELECT amount, amount__v_text FROM <dataset>.<table>` returns [(None, '10 EUR')] for the new rows.
- For a 10: a second retyped sync on the same table also succeeds and its rows land in amount__v_text, so the variant still applies once dlt's stored schema holds both columns.

Failure examples:
- Plausible: the test uses the duckdb_shop fixture instead of shop, so Postgres type names and quoting are never exercised.
- Plausible: the test only checks rows_loaded == 1 and never reads column types or values, so a load dlt coerced into the bigint column, or into a dlt-named variant, would still pass.
- The Warehouse is seeded with raw SQL instead of a first sync, so dlt's stored schema (which _loaded_types reads) never holds amount as bigint and the variant branch is not exercised.

**unchanged-paths-and-halt-preserved** (minScore 8) — Only a column whose stored dlt type differs from its catalog type changes: unchanged columns keep their plain hint and key, a never-loaded table gets exactly column_hints(stream), and an unaccepted retype still halts as a Breaking Change. Scale: 10 = every bullet holds and the real YAML-manifest connector test also passes; 8 (expected) = every unit bullet holds; below 8 = an existing Community test's assertions are edited, or plain columns get renamed.

Pass criteria:
- `uv run pytest 'tests/unit/infrastructure/test_dlt_sync_community.py::test_a_retyped_catalog_column_halts_the_step_as_a_breaking_change' -q` passes and `git diff tests/unit/infrastructure/test_dlt_sync_community.py` shows no change inside that test.
- tests/unit/infrastructure/test_community_feed.py has a case where loaded_types is {} and the resource's column hints equal column_hints(stream) exactly, and a case where the loaded type equals the catalog type and the column keeps its original name.
- _load_stream passes only the current table's entry, `_loaded_types(pipeline).get(NAMING.normalize_table_identifier(table.name), {})` or the same thing in another form, and a unit test with two tables in one Step shows a retype in the second table goes to its variant while the first table loads unchanged.
- `git diff src/adops/infrastructure/community_feed.py` leaves stream_facts and column_hints unchanged, so Preflight Facts and Breaking Change detection read the same catalog facts as before.
- For a 10 only: `uv run pytest tests/connectors -k community_manifest_type_change` passes; that existing test asserts [(None, '10 EUR')] from amount, amount__v_text after an accepted-change record.

Failure examples:
- Plausible: to make the retype load, the developer drops the data_type hint for retyped columns instead of renaming them; dlt then splits one retype row by row, putting '10' in bigint amount and '10 EUR' in a dlt-made variant.
- Plausible: _load_stream passes the whole {table: {column: type}} mapping, so resource() never finds 'amount' at the top level and the retype still fails; or it passes the first table's types to every table.
- The halt test is edited to expect success, hiding that detection no longer stops an unaccepted retype.

**infrastructure-only-reuse-of-mongo-rule** (minScore 8) — The retype fix reuses the existing variant machinery instead of copying it and stays in the infrastructure layer: community_feed imports VARIANT_SUFFIX from mongo_feed, _load_stream reads stored types with the same _loaded_types(pipeline) call _load_documents uses, the load still runs inside DltSync._guarded, and the only non-infrastructure source edit in the phase is settings_marker. Scale: 10 = every bullet holds and the _load_stream diff touches only the loaded-types read and argument; 8 (expected) = every bullet holds with small incidental edits nearby; below 8 = a copied suffix or schema reader, or an edit under application/.

Pass criteria:
- `grep -n 'VARIANT_SUFFIX' src/adops/infrastructure/community_feed.py` shows it imported from adops.infrastructure.mongo_feed, and `grep -n '__v_' src/adops/infrastructure/community_feed.py` finds no literal suffix.
- In src/adops/infrastructure/dlt_sync.py, _load_stream calls _loaded_types(pipeline) after its _finish_pending_load(...) call (the order _load_documents already uses), and `grep -n 'default_schema' src/adops/infrastructure/community_feed.py` finds nothing (the feed never opens a dlt pipeline's schema itself).
- _load_stream is still only called as self._guarded(step, table, "load failed", _load_stream, pipeline, table, read), so a failed variant load surfaces only the fixed 'load failed' text.
- `git diff --name-only -- src/adops` lists no file under src/adops/application/ and, under src/adops/domain/, only deploy_rerun.py.

Failure examples:
- Plausible: the developer writes VARIANT_SUFFIX = '__v_{type}' in community_feed.py to avoid a cross-feed import, leaving two definitions that can drift.
- Plausible: a helper in community_feed.py reads pipeline.default_schema.tables itself instead of taking loaded_types from dlt_sync, so the feed needs a live dlt Pipeline and the pure resource tests need one too.
- Plausible: _loaded_types(pipeline) is called before _finish_pending_load, so a pending package's columns are missing from the stored types and the first retyped run after an aborted load still fails.
- VARIANT_SUFFIX is moved into a domain module in this phase, forcing edits at every Mongo import site.

**community-entries-out-of-settings-marker** (minScore 8) — settings_marker hashes the Environment block without its Community Source entries, selected by model type, through otherwise the same model_dump, sort_keys and separators, so an Environment with no Community Source keeps its digest and a deploy whose only change is a Community setting plans from that Source's Sync Step. Scale: 10 = every bullet holds and the plan test also shows a second Pipeline that reads no Community Source plans unchanged; 8 (expected) = every bullet holds; below 8 = an existing marker digest changes, SQL/Mongo Source edits stop changing the marker, or there is no plan_deploy_run test.

Pass criteria:
- In src/adops/domain/deploy_rerun.py, settings_marker picks Community entries with isinstance(<source>, CommunitySourceConnection) (imported from adops.domain.environment), never by Source name, and still builds the payload with model_dump(mode="json") and json.dumps(..., sort_keys=True, separators=(",", ":")).
- `uv run pytest tests/unit/domain/test_deploy_rerun.py -q` passes, and `git diff tests/unit/domain/test_deploy_rerun.py` shows MARKER_BEFORE_PII_SALT and test_an_adops_yaml_without_a_pii_salt_keeps_its_old_settings_marker unchanged.
- test_deploy_rerun.py has cases where changing a Community Source's version, connector or manifest path, a config value, or an _env Secret Reference name each leaves the marker equal; adding or removing a Community entry leaves it equal; SQL + Community hashes equal to SQL alone; and editing that SQL Source still changes it.
- `uv run pytest tests/unit/application/test_run_lifecycle_deploy.py -q` passes and includes a plan_deploy_run case with a saved marker, saved fingerprints, a Schedule and no unseen records where the only adops.yaml change is the Community Source's version, and the plan is from_step at the Sync Step that reads that Source (not full).
- settings_marker's docstring says Community Source settings are covered by the Step Fingerprint of the Sync Step that reads them.

Failure examples:
- Plausible: the developer drops the whole `sources` key from the dump, so SQL and Mongo Source edits stop triggering any rerun on deploy.
- Plausible: the payload is rebuilt with a new key such as 'community_excluded' or a different dump call, so every stage/prod marker changes and the first deploy after upgrade reruns every Pipeline in full (the pinned digest test catches it only if left unedited).
- Plausible: only the domain marker is tested; nothing shows plan_deploy_run returns from_step, so a version bump could still plan full through the saved-fingerprint path.

**community-check-error-is-unreachable** (minScore 8) — CommunityFeed.preflight turns a ConnectorRunError from program.check(), on the first call and on the retry after ConnectorNotInstalledError, into SourceUnreachable(step.tables[0].name), as connection_probe does for test-connection; discover and read errors are not remapped and DltSync._guarded is unchanged. Scale: 10 = every bullet holds including a retry-path case; 8 (expected) = every bullet holds for the first check call; below 8 = the mapping sits in _guarded, discover errors become unreachable, or the hang test waits the 10 s production limit.

Pass criteria:
- In src/adops/infrastructure/community_feed.py, preflight catches ConnectorRunError only around program.check() (both calls) and raises SourceUnreachable(step.tables[0].name); `git diff src/adops/infrastructure/dlt_sync.py` shows no change to _guarded.
- `uv run pytest tests/unit/infrastructure/test_community_feed.py -q` includes a check-timeout case (fake connector config mode 'hang' with a short check limit) and a check-crash case (mode 'crash') that both raise SourceUnreachable, and a discover-failure case that does not.
- `uv run pytest tests/unit/infrastructure/test_dlt_sync_community.py -q` includes a case where a Step whose Community check hangs or crashes reports the error 'Pipeline <p>, Step <s>, table <t>: Source is unreachable', not a message ending in 'preflight failed'.
- The short check limit reaches the check through a CommunityFeed argument (or equivalent injection) whose default is the production CHECK_LIMIT_SECONDS, so `CommunityFeed(self.project)` in src/adops/infrastructure/environment_warehouse.py needs no edit; `uv run pytest tests/unit/infrastructure/test_community_feed.py --durations=5` shows no new case at or above 5 s.

Failure examples:
- Plausible: ConnectorRunError is added to _guarded's re-raise list or mapped there, so a discover crash or a mid-read connector exit is also reported as 'Source is unreachable' and hides real connector bugs.
- Plausible: only the first check() is wrapped, so after a concurrent prune the retried check's timeout still ends as 'preflight failed'.
- Plausible: CommunityFeed builds ConnectorProgram with the default 10 s check limit and the test simply waits it out, so the suite slows by 10 s per case (or the developer monkeypatches CHECK_LIMIT_SECONDS, which has no effect because the default is bound at definition time).

Healer hint: If the retyped load still fails or lands in bigint amount, resource() renamed the hint but not the yielded record key (or compared the raw camelCase name with dlt's normalized loaded_types): build one {property: variant_name} map in resource() and apply it to both the hints and each record from _read.

</details>

### Phase 7 — Prove Community Sources with real connectors and document them

Technical ID: `community-connector-suite` · Connector Test Suite · cross-cutting · small

**Goal** — A real Connector Test Suite case set proves Community Sources end to end with airbyte-source-faker 7.2.4 (fixed seed and count) and a small YAML-manifest connector on airbyte-cdk 7.51.0 against a local test HTTP server. It runs in its own CI job with no services and is green. The docs (ADR-0024, ADR-0012 and ADR-0022 notes, GLOSSARY, README) record the engine change and what is refused. The new connector-community CI job runs tests/connectors -k community green on the PR with real faker 7.2.4 and manifest connectors, including a run with the test server down that names 'Source is unreachable' and a stage deploy that reruns only from the shop Sync Step; docs/adr/0024-community-sources-run-as-separate-connector-programs.md records the engine change.

**Why** — Unit tests use a fake connector, so only real connectors can show that the install, the protocol details and the CDK manifest entry point work. A separate job keeps the database jobs untouched, and a distinct -k id keeps their selections unchanged. The docs ride in the same phase because they describe exactly what this suite proves, and the horizon closes on this green job.

**Changes**
- Add tests/connectors/test_community_sources.py with its own fixtures (not the database `source`/`project` fixtures, so shared heavy, pii and incremental tests never run for it). Put 'community' in every test name, and check that no name contains mysql, mssql or mongodb.
- Use a session fixture that installs both connectors once into a shared .adops/connectors/ folder. An install failure fails the tests; never use importorskip or skip.
- Add a local ThreadingHTTPServer on the loopback address with a random port. It serves paged JSON, needs a Bearer token from a config `api_token_env` Secret Reference, and can switch a field's type, return a duplicate id, or go down.
- Cases: (1) faker users and products sync as Full Refresh tables into DuckDB with row counts equal to the seeded count; (2) manifest sync passes the built-in Checks, and a duplicate id fails the primary-key Check and stops later Steps; (3) a manifest field type change halts the Step as a Breaking Change, and an accepted-change record lets it through; (4) test-connection gives ok, 'Source <name> is unreachable' within 10 s with the server down, and the not-installed setup message on a fresh folder; (5) the token appears in no output, Run Log, MCP reply or error text.
- In ci.yml add a connector-community job: ubuntu-latest, timeout-minutes 15, no services, `uv sync --locked`, `uv run pytest tests/connectors -k community`. Leave the e2e matrix and the other connector jobs unchanged.
- Write ADR-0024. It records that PyAirbyte the library is not used because its pins (duckdb==1.4.3, opentelemetry-sdk==1.39.1, rich<14, sqlalchemy==2.0.43, uv<0.9) cannot share uv.lock with adops, and that each pinned connector is installed into .adops/connectors/<package>-<version>-py<major>.<minor>/ and run over the Airbyte protocol. It also covers: install on first run (needs PyPI; never in validate or test-connection); manifest connectors on airbyte-cdk; nested objects as JSON columns; the fingerprint parts; the refusals; and the time limits.
- Add a 'Superseded in part by ADR-0024' note to ADR-0012's status, and a line to ADR-0022 saying pii: is refused on Community tables for now.
- In GLOSSARY.md update Community Source (no PyAirbyte wording) and Sync, and add Connector Version Pin.
- Add a README section with a Community Source adops.yaml example (faker and manifest) and the list of refused settings.
- Leave the vision document unedited, and point out in the PR text that its PyAirbyte wording needs a REVISE-VISION step.
- Add a case where a pin bump installs the new version while an old install with a 31-day-old last-used marker is pruned and a recently used one is kept.
- Assert the down-Source run names it: in the run with the local test HTTP server stopped (the `down` run in the token test, or its own 'community' test), assert the Step error is 'Pipeline shop, Step sync_customers, table customers: Source is unreachable', not 'preflight failed'.
- Add a stage deploy case: a Pipeline with a Schedule and two Steps (a faker Sync, then the shop manifest Sync) runs as a changed-only stage deploy (run_and_record(..., changed=True)) and the Settings Marker is saved as `adops run --changed --env stage` does; then only a non-secret config value of the shop Source that the manifest accepts changes; the next changed-only stage deploy reruns from the shop Sync Step and does not rerun the faker Step.
- Update ADR-0024's Step Fingerprint paragraph: Community Source settings are left out of the Settings Marker, so a version or config change reruns from its Sync Step on a deploy (drop 'for now it makes a stage or prod deploy a full one'). Add one line to ADR-0006's Deploy State bullet saying Community Source entries are not in the Settings Marker because their Sync Steps' fingerprints cover them.

**Files / areas**
- tests/connectors/test_community_sources.py
- tests/connectors/community/manifest.yaml
- tests/connectors/community/http_server.py
- .github/workflows/ci.yml
- docs/adr/0024-community-sources-run-as-separate-connector-programs.md
- docs/adr/0012-dlt-for-verified-sources-pyairbyte-for-community.md
- docs/adr/0022-pii-column-protection-before-load.md
- GLOSSARY.md
- README.md
- docs/adr/0006-branch-environments-as-warehouse-schemas.md

**How to verify**
- **Real pinned connectors run, and nothing skips** — grep -n "importorskip\|pytest.skip\|mark.skip" tests/connectors/test_community_sources.py finds nothing
- **The new job is isolated, and the existing selections are unchanged** — uv run pytest tests/connectors -k community --collect-only -q lists only tests from test_community_sources.py
- **The real suite proves Checks, Breaking Changes, test-connection and secret absence** — One test asserts that the duplicate-id run reports primary_key_unique FAIL and the following Step is not run
- **Docs record the engine change and the refusals exactly as the code behaves** — The README examples, pasted into a temp Project, pass adops validate

**Done when** — The new connector-community CI job runs tests/connectors -k community green on the PR with real faker 7.2.4 and manifest connectors, including a run with the test server down that names 'Source is unreachable' and a stage deploy that reruns only from the shop Sync Step; docs/adr/0024-community-sources-run-as-separate-connector-programs.md records the engine change., and every check under *How to verify* passes its bar.

**Depends on** — Connect Community Sources to the Sync port, Add Community Source settings to the Step Fingerprint, Fix three first-run Community bugs: retyped columns, deploy marker, down Source

**Guards**
- g9: a new Source kind gets its own job and its own -k select ('community'), within timeout-minutes 15.
- g8: the e2e matrix and tests/e2e are not touched.
- g2: the job uses `uv sync --locked`; no extra, no lock change.
- Connector tests fail, never skip (ADR-0020 rule).
- g4: staged .md files hold no IPs (write the test server as 'a local test HTTP server', not the loopback address), hostnames, account ids or .env values.
- g5: the CI Identifier Guard passes over the changed docs.

**Rollback** — Removing the connector-community job from ci.yml undoes the CI change; the test files have no external effect.

<details><summary>Reference — full rubric</summary>

**real-connectors-fail-never-skip** (minScore 8) — tests/connectors/test_community_sources.py installs airbyte-source-faker 7.2.4 and airbyte-cdk 7.51.0 once per session into a shared .adops/connectors folder. It fails, never skips, on an install or network failure. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- grep -n "importorskip\|pytest.skip\|mark.skip" tests/connectors/test_community_sources.py finds nothing
- The session fixture installs each pin once: a second test reuses the folder, shown by the marker file's unchanged mtime
- The faker case uses a fixed seed and count, and asserts that the Warehouse row counts for users and products equal that count
- uv run pytest tests/connectors -k community passes locally with no database service running

Failure examples:
- The fixture wraps install in try/except and calls pytest.skip on a PyPI timeout, so the CI job goes green without testing anything
- faker runs without a seed, and the test asserts only '> 0' rows

**own-ci-job-own-selection** (minScore 8) — ci.yml gains a connector-community job: ubuntu-latest, timeout-minutes 15, no services, uv sync --locked, uv run pytest tests/connectors -k community. The e2e matrix and the mysql, mssql and mongodb jobs are untouched, and their -k selections pick up none of the new tests. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- uv run pytest tests/connectors -k community --collect-only -q lists only tests from test_community_sources.py
- uv run pytest tests/connectors -k mongodb --collect-only -q (and the same with -k mysql and -k mssql) lists the same tests as before the phase
- Every test name in test_community_sources.py contains 'community', and none contains mysql, mssql or mongodb
- git diff .github/workflows/ci.yml shows only an added job, and tests/e2e is unchanged
- The connector-community job is green on the PR

Failure examples:
- The new tests reuse the shared `source` fixture, which is parametrised over the three dialects (params=sorted(DIALECTS)), so -k community runs zero tests or demands MySQL DSNs
- A test named test_community_like_mongodb_documents is picked up by the mongodb job

**end-to-end-guarantees** (minScore 8) — Against the local test HTTP server, the suite shows the following. The manifest connector passes the built-in Checks, and a duplicate id fails primary_key_unique and stops later Steps. A field type change halts as a Breaking Change until an accepted-change record exists. test-connection gives ok, unreachable within 10 s, and the not-installed setup message. The Bearer token from api_token_env appears nowhere. A pin bump prunes only an install unused for 31 days. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- One test asserts that the duplicate-id run reports primary_key_unique FAIL and the following Step is not run
- One test asserts that the type-change run halts, then passes after an accepted-change record is written
- With the server stopped, test-connection returns 'Source <name> is unreachable' within 10 s, timed in the test. On an empty connectors folder it returns the 'is not installed yet; it installs on the first run' message
- The token is searched for in CLI output, the Run Log, an MCP reply and the error texts, and found in none
- The prune case keeps the recently used old install and deletes the one unused for 31 days
- With the test HTTP server stopped, a run's Step error is 'Pipeline shop, Step sync_customers, table customers: Source is unreachable'
- After only a shop Community config value changes, the changed-only stage deploy reruns from the shop Sync Step and the faker Step is not rerun

Failure examples:
- The unreachable case only asserts that ok is False, not the 10 s bound, so a 120 s discover timeout passes
- The token search covers stdout but not the Run Log file

**docs-match-behaviour** (minScore 7) — ADR-0024 records why the PyAirbyte library is not used (its pins), the .adops/connectors/<package>-<version>-py<major>.<minor>/ layout, first-run install, manifest connectors on airbyte-cdk, JSON columns, fingerprint parts, refusals and time limits. ADR-0012 and ADR-0022 get their notes. GLOSSARY drops the PyAirbyte wording for Community Source and adds Connector Version Pin. README shows a faker and a manifest adops.yaml example. Scale: 10 = no reviewer could ask for more; 8 = competent and complete; minScore is the acceptable bar.

Pass criteria:
- The README examples, pasted into a temp Project, pass adops validate
- Every refused setting listed in README and ADR-0024 matches a refusal in SyncStep.source_type_problems (incremental, cursor, pii, heavy, document settings, cursor_field_present)
- GLOSSARY.md's Community Source entry no longer says 'through PyAirbyte', and its Sync entry no longer names PyAirbyte as the Community engine
- uv run python scripts/identifier_guard.py passes, and no changed .md contains the loopback address or a localhost port
- The vision document is unchanged in the diff
- ADR-0024 says Community Source settings are not in the Settings Marker and a version or config change reruns from its Sync Step; ADR-0006's Deploy State bullet says the same, and neither still says such a change makes a deploy full

Failure examples:
- The README example uses version: '7.2' or a range, which validate refuses
- ADR-0024 gives the time limits as 10 s/60 s while the code uses 10 s/120 s

Healer hint: The likeliest failure is test selection: new tests that lean on the dialect-parametrised connector fixtures, or whose names the other jobs' -k selects. Give them their own fixtures and 'community' names, and compare --collect-only output for each -k.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| conflict: PyAirbyte dependency pins vs repo pins (Q10) | No network was used. The local uv cache holds PyAirbyte metadata for airbyte 0.71.3, which is the newest version in the cached simple index (cache dated 2026-11-17). ADR-0012 also names 0.71.3. Its METADATA has: Requires-Python <3.13,>=3.10; duckdb==1.4.3; duckdb-engine==0.17.0; sqlalchemy==2.0.43; opentelemetry-sdk==1.39.1; opentelemetry-exporter-otlp-proto-http==1.39.1; rich<14.0; uv<0.9.0; pandas<3; pyarrow<22; fastmcp>=3.2,<4; mcp; plus snowflake, bigquery and google-cloud dependencies. The repo has: duckdb==1.5.6 (pyproject.toml), opentelemetry-sdk>=1.45,<2 (pyproject; lock 1.45.2), sqlalchemy 2.1.9 (lock), rich 15.0.0 (lock) and requires-python >=3.12 with no upper bound. duckdb and opentelemetry are hard conflicts: no single uv.lock can hold both adops and airbyte 0.71.3. The cached airbyte-cdk 7.49.0 alone has Requires-Python >=3.11,<3.15, pandas>=2.2.3,<3, pydantic>=2.13 and no duckdb, otel or sqlalchemy pin. | pyproject.toml | Phase 0 must be a lock spike (needs network). Run `uv lock` with an `airbyte` extra and check whether any PyAirbyte release accepts duckdb 1.5.6, otel>=1.45 and Python 3.13+. If none does, the user must choose one of three ways out: (a) adops[airbyte] depends only on airbyte-cdk (manifest connectors in-process) and Python connectors run as subprocesses in their own venvs via the Airbyte protocol, without the PyAirbyte library; (b) PyAirbyte installed in an isolated tool venv and driven by subprocess; (c) relax adops's own pins. In every case the extra needs a `python_version < '3.13'` marker or similar, or uv's universal resolution fails. Success criterion (7) cannot be met as written until this is settled. |
| conflict: Server Docker image + e2e | src/adops/templates/server/Dockerfile is `FROM python:3.12-slim`, `ARG ADOPS_PACKAGE=adops=={{ADOPS_VERSION}}` and `RUN --mount=type=bind,source=.,target=/build pip install --no-cache-dir "$ADOPS_PACKAGE"`. tests/e2e/test_server.py:104 builds it with `--build-arg ADOPS_PACKAGE=/build/<wheel>`. If the Dockerfile installs [airbyte], both e2e jobs install the extra too: the image gets bigger and slower to build inside the 30-min e2e timeout. With the pin conflict above, pip would fail to resolve and break e2e. | src/adops/templates/server/Dockerfile | Keep the ARG pin line byte-for-byte and add the extra in the RUN line, e.g. `pip install "${ADOPS_PACKAGE}[airbyte]"`. Check that this works for both a `name==ver` pin and a wheel path; a `.whl[extra]` path works in pip. Measure the e2e build time after the change. Then update test_init_command.py:670-674, which asserts the exact RUN line. |
| conflict: Dockerfile Pin parsing | project_pin.py:10 has `PIN_LINE = re.compile(r"^ARG ADOPS_PACKAGE=adops==(\S+)$")` and pin_line() writes `ARG ADOPS_PACKAGE=adops==<v>`. upgrade_command.py:120-143 rewrites that line and finds the install line by `$ADOPS_PACKAGE`. test_upgrade_command.py:144 checks that only the pin line changes. Writing the extra into the ARG (`adops[airbyte]==X`) would make every Project's Pin unreadable and trigger the 'no readable adops Pin' warning in run/validate. | src/adops/interface/project_pin.py | Put the extra on the RUN line, or in a separate ARG, and never on the Pin ARG. Otherwise project_pin, upgrade_command and their tests must change together. |
| conflict: GitHub workflow templates install adops on the runner | src/adops/templates/github/workflows/adops-pull-request.yml:18-29 runs `pip install "$ADOPS_PACKAGE"` (default `adops=={{ADOPS_VERSION}}`) on the runner, then `adops validate` there. Runs (lines 51-56, adops-stage.yml:62, adops-prod.yml:65) execute inside the Server container (`dagster_daemon adops run`). | src/adops/templates/github/workflows/adops-pull-request.yml | `adops validate` must work without the extra: domain-only refusals, no import of airbyte, no connector spec fetch. This matches the h37 decision 'adops validate stays offline' (decisions.md:275). Runs get the extra through the Server image. |
| needs: Source type union (Q1) | present. domain/environment.py:128 has `SOURCE_TYPES = ("postgres","mysql","mssql","mongodb")`. Lines 130-140 hold the Annotated SourceConnection union with a Tag/Discriminator. Each connection exposes a single `secret_reference` property (lines 57-59, 94-96). MongoDbConnection (80-96) is the non-SQL template: extra=forbid, frozen, and literal secrets rejected via _reject_literal_secret. | src/adops/domain/environment.py | Add the new connection model, e.g. a type with connector name or manifest path, an exact version, and a config whose values may be Secret References. Add its Tag to SourceConnection and SOURCE_TYPES. loader.py:126-127 strips union tags by SOURCE_TYPES, so the new tag must be listed there. |
| conflict: one Secret Reference per connection | Every caller assumes a connection has exactly one Secret Reference: application/secrets.py:64-72 `secret_references()` returns `[connection.secret_reference for ...]`; connection_check.py:108 resolves `[connection.secret_reference]`; own_environment_env and _reference_names (secrets.py:75-103) and interface/project_secrets.py:9-28 build the masking set through secret_references(). A connector config can hold 0..n Secret References (an API token, a client secret). | src/adops/application/secrets.py | Generalise to a plural property (e.g. `secret_references -> tuple[SecretReference,...]`) on every connection model, and change secret_references(), connection_check._check_source, own_environment_env and project_secret_values. Otherwise extra config secrets are not resolved, not filtered per Environment, and not masked, which breaks invariant (6). |
| needs: resolution + Resolved* union (Q1) | present. application/secrets.py:114-120 `resolve_source` checks `isinstance(connection, MongoDbConnection)` and returns ResolvedMongo, otherwise resolve_connection (SQL). ports.py:54-80 has ResolvedMongo (repr masks the connection string; secret_values() returns raw and percent-decoded password) and `type ResolvedSource = ResolvedConnection \| ResolvedMongo`. | src/adops/application/ports.py | Add a frozen ResolvedCommunitySource dataclass (connector, version or manifest path, resolved config with field(repr=False), a masked __repr__, and secret_values()) to the ResolvedSource union. Add a resolve_source branch for it. No airbyte import in ports or secrets: guard g6 forbids it. |
| needs: isinstance dispatch points that must learn the new kind (Q1) | present; all of them are listed here. application/run_pipeline.py:700 (_document_tables: Mongo only), :931-938 (_redact: ResolvedConnection.password and ResolvedMongo.secret_values(), then URL_PATTERN), :1408-1414 (records_for child tables for Mongo); application/accept_schema.py:147-151 (document_sources), :169 and :193 (relaxes_dropped=not Mongo); infrastructure/dlt_sync.py:262, :295, :315 (heavy_facts, preflight and sync branch to Mongo, else source_engine(kind)); infrastructure/connection_probe.py:45; interface/validate_command.py:161-169 (_mongodb_sources for child-table record checks); domain/pipeline.py:295-330 (source_type_problems). | src/adops/application/run_pipeline.py | Each of these needs a new branch or an explicit fall-through decision. _redact is the most important: without a branch, a connector exception reaches the Step error with only URL masking. |
| needs: h37 file footprint (Q1) | present. `git show --stat cc7fa34` (Horizon 37 — MongoDB Source, Full Refresh) touched: .github/workflows/ci.yml, README.md, ADR-0017, pyproject.toml, uv.lock; src: application/{accept_schema,connection_check,document_step(new),ports,run_pipeline,secrets}.py; domain/{checks,document_rules(new),document_shape(new),environment,loader,pipeline}.py; infrastructure/{adops_store,connection_probe,dlt_sync,environment_warehouse,mongo_feed(new),mongo_source(new)}.py; interface/validate_command.py; tests/connectors/{conftest.py,dialects/mongodb.py(new),dialects/mssql.py,dialects/mysql.py,dialects/sql.py(new),test_checks_and_breaking_changes.py,test_mongodb_documents.py(new),test_sync.py,test_unreachable_and_test_connection.py}; tests/unit/... (fakes.py, mongo_fakes.py, and tests for every module above). The closing commit a3d6318 changed docs only. | src/adops/infrastructure/mongo_feed.py | Use this list as the decomposition template: domain model and validation, then application resolution, dispatch and redaction, then the infrastructure feed and probe, then validate, then the connector suite and CI job, then docs. h37 added no interface/mcp_server change because test_connection is generic. |
| needs: feed pattern into dlt (Q2) | present and reusable. MongoFeed (mongo_feed.py:86-185) reads at preflight, stores a FedTable keyed by (step, table) in self._read, and take() pops it at load (dlt_sync.py:480). FedTable.resource() (lines 239-280) returns `dlt.resource(rows, name=main, table_name=main, columns=hints, nested_hints=..., write_disposition='replace')`. The load in dlt_sync._load_documents (~630-660) measures the Warehouse before and after, then `_load_facts(before, after, fed.documents_read)`, so source_rows is the count of records read. DltSync takes the feed through its constructor (`documents: MongoFeed \| None`, dlt_sync.py:226-246), and environment_warehouse.py:97 builds DltSync with no feed argument. | src/adops/infrastructure/dlt_sync.py | A CommunityFeed can copy this pattern: read records per stream at preflight (or stream them), hand a plain `dlt.resource(iterator_of_dicts, table_name=stream, write_disposition='replace')` to the same `_run`/`_measure_warehouse`/`_load_facts` helpers, and set source_rows = records read. Add a constructor-injected `community` feed with a fake for unit tests, like `documents=`. The Mongo-specific DocumentTally/document_shape (BSON type tags, _id) is not reusable for Airbyte records. |
| needs: Source facts and Breaking Change measured before load (Q2) | present. SQL: dlt_sync._source_facts (~945-965) uses the SQLAlchemy inspector for columns and normalize_column_type, plus a COUNT(*) row_count. run_pipeline._sync (lines 512-535) builds TableShape from source_facts.column_types, then calls _sql_changes, then _accept_breaking, all before sync.sync(). Mongo: MongoFeed.preflight tallies every document, giving columns, column_types, row_count and DocumentFacts, and child tables are snapshotted as their own rows. Built-in rules: checks.py:254-267 (source_tables_exist needs table_exists and the primary_key column; source_not_empty fails only when row_count == 0) and checks.py:295-300 (row_count_matches FAILS when source_rows is None: 'the Source row count was not measured'). | src/adops/domain/checks.py | A Community preflight must return SourceFacts with table_exists, columns and column_types (from the stream's JSON-Schema catalog, mapped to normalized warehouse types, or from tallying the records read) so the SQL Breaking Change path runs unchanged. It must also report source_rows = records read; otherwise row_count_matches fails on every run. Decide whether nested objects become child tables (needs a snapshot per child table, like Mongo) or JSON columns. Also note that dlt snake_cases column names while the catalog may be camelCase; the snapshot column names must match what Checks measure. |
| conflict: heavy-read path runs on every Sync table | PlannedStep.__call__ (run_pipeline.py:449-470) always calls heavy_reads.measure(), which calls sync.heavy_facts per table (heavy_reads.py:40-57; an exception becomes UNMEASURED). In heavy_read.py:248-257, a Full Refresh with rows or bytes None gives SIZE_UNKNOWN. That outcome is in STAGED_OUTCOMES, needs the Heavy Read Slot (needs_heavy_slot), a batched read, a Staging Copy and Swap, and a Free-Space note. It warns but does not stop (heavy_policy.py:27-36). | src/adops/domain/heavy_read.py | Heavy is out of scope, but an unmeasurable Community table would still go down the staged/slot/batched path and print 'treated as a heavy read' notes. The plan must add an explicit domain rule: Community Source tables are judged LIGHT or skip heavy judgement. The alternative is to support staged loads (DltSync.swap/discard and _load_staged) for the Community feed. |
| conflict: PII warnings for tables where pii: is refused | validate_command.py:113 adds _likely_pii_warnings (a column name looks like PII and has no pii:). run_pipeline.py:147 and 467-468 add LIKELY_PII_NOTE from unmarked_source_pii(source_facts). dlt_sync sample_counter/PiiSampleCounter adds sampled PII counts (h42) on every load. | src/adops/application/run_pipeline.py | For a Community table these messages tell the user to add a pii: line that validate refuses. Either suppress them for Community tables or reword them to say pii: is not supported yet. Decide this explicitly in the domain phase. |
| needs: validate refusals hook (pii:, heavy:, Incremental) | present. domain/loader.py:27-44 ensure_sources_defined calls `step.source_type_problems(source.type)` for every Environment. validate_command.py:220-230 and run_pipeline.py:1073 and accept_schema.py:146 all call it. source_type_problems (pipeline.py:295-330) already refuses Mongo-only settings on other types. heavy is a field on SyncTable but excluded from model_dump (pipeline.py:146). primary_key is required on every SyncTable (pipeline.py:138). | src/adops/domain/pipeline.py | Add the Community branch to source_type_problems: refuse mode incremental, any pii:, any heavy:, and document settings (columns/rename/max_depth/child_keys). It is pure domain and offline, and runs in validate, run and accept-schema. The version refusals (missing or non-exact) belong on the connection model in environment.py. Streams with no natural key still need a primary_key, so decide what Community tables use. |
| needs: Step Fingerprint wiring (Q3) | present, but Source config does NOT feed it. domain/branch_environment.py:111-134 has `canonical_step_json(step)` = step.model_dump and `step_fingerprint(step_json, files, used_rules)`. application/run_pipeline.py:1257-1283 current_fingerprints(steps, project_files, rules) passes files only for TransformStep (`_step_files`). It is called at run_pipeline.py:1243 (plan_branch_run), :1302, and run_lifecycle.py:501 (deploy). Source settings live in adops.yaml per Environment. A change there only flips settings_marker (domain/deploy_rerun.py:54-67), which makes a stage/prod deploy rerun ALL steps (FULL plan). Branch runs ignore settings changes entirely. | src/adops/domain/branch_environment.py | A connector version on the Source does NOT reach the Step Fingerprint automatically. Explicit wiring is needed: pass the Step's Source connection (version, connector name, non-secret config, and the manifest file bytes through ProjectFiles.read_tree or a file read) into current_fingerprints/step_fingerprint at all three call sites. Branch runs compare against stage's fingerprints, so fold in the stage Environment's Source definition there. Fold only Secret Reference names, never values. Keep the digest unchanged for other Steps so existing fingerprints do not churn. |
| needs: secret sanitizing hooks (Q4) | present. (a) Adapter: DltSync._guarded (dlt_sync.py:512-525) re-raises SourceUnreachable, CollectionKindRefused, WarehouseUnreachable and SyncFailedError, and replaces any other exception with a fixed `Pipeline X, Step Y, table Z: <failed>` that carries no driver text. (b) Application: PlannedStep._guard (run_pipeline.py:786-807) maps errors to StepErrors and redacts unexpected ones via _redact(text, (source, warehouse)) (lines 931-938). (c) Run Log, OTel and Assistant files redact with project_secret_values() (interface/project_secrets.py) through run_lifecycle.py:267/302 and otel_export.py:170-185. (d) MCP: _sanitized_errors (mcp_server.py:786-803) turns any non-domain error into `unexpected <TypeName>`. (e) Loggers: dlt_sync.py:79-91 removes dlt's handlers, adds a NullHandler, sets propagate=False and level CRITICAL+1; otel_export.py:42 adds a NullHandler; dagster console set to CRITICAL (dagster_orchestrator.py:38). | src/adops/infrastructure/dlt_sync.py | The Community adapter must: route every connector call through _guarded or an equivalent fixed-message wrapper; add ResolvedCommunitySource.secret_values() and a branch in run_pipeline._redact; make project_secret_values include all config Secret References; silence the PyAirbyte, airbyte and airbyte_cdk loggers (and structlog/rich console output) the way _silence_dlt_logger does at import; turn off telemetry (DO_NOT_TRACK) and point PyAirbyte's log and cache dirs into .adops/. Exact env var names are unknown without the package. |
| needs: test-connection timeout and probe shape (Q5) | present. There is NO thread or subprocess timeout. The '10 s' (decisions.md:79) is each driver's own connect timeout: dlt_sync.py:66 SOURCE_CONNECT_TIMEOUT_SECONDS=10 in connect_args/login_timeout, psycopg connect_timeout=10 (connection_probe.py:38), Mongo serverSelectionTimeoutMS=10_000 (mongo_source.py:29). The ConnectionProbe protocol (connection_check.py:47-57) is `source(connection: ResolvedSource) -> bool` and must never return driver text. check_connections maps False to `Source <name> is unreachable`, and a missing secret to the MissingSecretError text. The MCP tool runs environment_connection_check inside _sanitized_errors (mcp_server.py:486-500, 623-656). DriverConnectionProbe takes injected factories (mongo_client_factory). | src/adops/infrastructure/connection_probe.py | A connector `check` has no built-in deadline. The plan must add one (a subprocess or worker thread with a 10 s wall clock and kill) inside the Community probe. A connector install must NOT happen inside it: it must be detected beforehand and reported as a setup message ('install/prepare connector'), not as unreachable. That needs a new ConnectionResult message variant, or a typed exception mapped in check_connections. Import the airbyte adapter lazily from connection_probe.py, because it imports dlt_sync and mongo_source at module top today. |
| needs: packaging and CI extras (Q6) | pyproject.toml: requires-python '>=3.12'; classifiers list only 3.12; NO [project.optional-dependencies] section; dev tools sit in [dependency-groups].dev. .python-version is 3.12 (local venv Python 3.12.11). ci.yml: every job runs `uv sync --locked` with no --extra or --all-extras (unit, e2e, connector-mysql, connector-mssql, connector-mongo); uv version 0.11.32. Connector jobs have timeout-minutes 15 and run `uv run pytest tests/connectors -k <kind>`. | .github/workflows/ci.yml | As CI is configured today, unit tests run WITHOUT the extra. Add `[project.optional-dependencies] airbyte = [...]`. The new connector job must run `uv sync --locked --extra airbyte`. Decide whether the unit job also gets the extra, either as a second unit job (with and without) or with the missing-extra path tested by setting sys.modules['airbyte']=None. Success criterion (2) requires the missing-extra message to be tested. |
| needs: optional/lazy import pattern (Q7) | missing. src/adops has no function-level imports, importlib/find_spec use, or `except ImportError` anywhere. All third-party imports (dagster, pymongo, dlt, dbt) sit at module top, because they are always installed. The only deferred imports are `if TYPE_CHECKING:` blocks (domain/checks.py:16-18, domain/pii.py:25-26). | src/adops/infrastructure/connection_probe.py | The plan must introduce the first optional-import seam. Keep it in one infrastructure module (e.g. an airbyte_source.py imported lazily from DltSync, connection_probe and environment_warehouse) that turns ImportError into a typed error the interface maps to 'install adops[airbyte]'. Cover both branches with no pragma (guard g11): for example, inject an importer callable, or monkeypatch sys.modules in a test. |
| needs: coverage approach for engine adapters (Q8) | present. pyproject [tool.coverage.run] has branch=true, source=['adops'] and NO omit list. [tool.coverage.report] has fail_under=100 and excludes only 'if TYPE_CHECKING:'. pytest testpaths = ['tests/unit','tests/e2e'], so tests/connectors is not in the coverage run. Unit tests use REAL dlt with a sqlite Source and a duckdb Warehouse (tests/unit/infrastructure/test_dlt_sync.py imports sqlite3, duckdb, dlt). For Mongo they use a fake client through an injected ClientFactory (tests/unit/infrastructure/mongo_fakes.py, `DriverConnectionProbe(..., mongo_client_factory=mongo.factory)`). | tests/unit/infrastructure/mongo_fakes.py | Put the airbyte library behind a narrow injected factory or protocol, like ClientFactory, returning streams of dicts plus catalog, check and install status. Unit-test the feed and dlt load with a fake, and keep the real-PyAirbyte glue very thin. Any line that touches real airbyte must run in the unit job (which means installing the extra there) or be designed out; omitting it from coverage is not allowed today. |
| needs: Connector Test Suite selection (Q9) | present. tests/connectors/conftest.py:33-61: `DIALECTS = {mongodb, mysql, mssql}` modules; the `source_kind` fixture is parametrized over sorted(DIALECTS) with ids equal to the kind; it calls pytest.fail (never skips) when the DSN env var in DSN_VARIABLES is unset; `-k <kind>` picks the job's kind. The `source` fixture builds a fresh database through dialect.admin_connection, create_database and drop_database. ConnectorProject and ProjectOnDisk use dialect.source_block() and dialect.source_secrets() to write adops.yaml and .env, and run DltSync in process with no Dagster. Shared tests (test_sync, test_checks_and_breaking_changes, test_unreachable_and_test_connection, test_heavy_reads, test_pii, test_staged_loads) take `source`/`project` fixtures, so they run for every kind. | tests/connectors/conftest.py | A Community kind does not fit the database-shaped dialect interface (no admin DSN, no create_database), and the shared heavy, pii and incremental tests do not apply to it. Either add Community dialect modules with a 'service' fixture (a local HTTP server thread for the manifest connector, nothing for source-faker with a fixed seed and count) and exclude them from the inapplicable shared tests, or write a separate test_community_sources.py with its own fixtures and select it with a distinct -k id (e.g. 'airbyte'). The id must not collide with the existing -k mysql/mssql/mongodb substrings. Keep the never-skip rule. |
| needs: dlt state folder and Warehouse Switch reuse (Q11) | present. dlt_sync.local_state_dir = <project>/.adops/dlt/<env> (dlt_sync.py:142-144). DltSync uses it as pipelines_dir for `dlt.pipeline(pipeline_name=f'adops_{pipeline}_{step}', dataset_name=layout.raw(source))` with restore_from_destination=True (lines 527-544). environment_warehouse.py:353 calls dlt_state_folder.ensure_warehouse_identity, which RENAMES the whole .adops/dlt/<env> folder aside on a Warehouse Switch (dlt_state_folder.py:20-76). release_folders.py:18 shares .adops across Server releases. | src/adops/infrastructure/dlt_state_folder.py | A Community-fed dlt resource reuses the state folder, staging and the move-aside unchanged, and Full Refresh needs no cursor state. Do NOT put connector venvs or the PyAirbyte cache under .adops/dlt/<env>: a Warehouse Switch would move them aside and force a reinstall. Use a sibling such as .adops/airbyte/<env> or .adops/connectors/. It is already git-ignored ('.adops/' in templates/plain/gitignore) and shared across releases. |
| needs: wiring point for the Sync adapter | present. infrastructure/environment_warehouse.py:94-105 `_StepPieces.sync()` constructs `DltSync(project, pipeline_file, environment=..., warehouse_kind=..., layout=..., rewind=..., pii=...)`. That is the only production constructor. It is used by run_command, mcp_server and accept_schema through the EnvironmentWarehouse port (application/environment_warehouse.py). Dagster executes the job in-process (dagster_orchestrator.py:91 execute_in_process). | src/adops/infrastructure/environment_warehouse.py | Inject the Community feed or connector runner here, as DltSync's `documents=` is injected, and give it the per-Environment install dir. Because execution is in-process, connector stdout/stderr and logging land in the adops or Dagster process, which is one more reason for logger silencing. |
| needs: accept-schema path | present. application/accept_schema.py:140-200 re-runs `sync.preflight(step, source, warehouse, frozenset({owner.name}))` and compares facts.column_types against the snapshot (the SQL path), or document tables for Mongo. It sets relaxes_dropped=not Mongo. | src/adops/application/accept_schema.py | If the Community preflight returns SQL-style SourceFacts, accept-schema works unchanged. It will read the whole stream (or only the catalog, if types come from the schema), so decide which. Decide relaxes_dropped for Community: make_columns_nullable runs on Warehouse tables via dlt, so it should work. |
| needs: docs targets | present. docs/adr/0012-dlt-for-verified-sources-pyairbyte-for-community.md already says 'PyAirbyte 0.71.3' and 'Both engines sit behind one project-owned Sync port'; amended once by ADR-0017. GLOSSARY.md:57-58 defines Community Source ('used through PyAirbyte but is not covered by the tool's tests') and :66 Sync. ADR-0022:48 says 'PyAirbyte ... get pii: when they are [built]'. ADR-0020 rejected optional extras for drivers, and decisions.md:204/272 (h27/h37) record 'no extras', per Source. pyproject description lists the Source types. | docs/adr/0012-dlt-for-verified-sources-pyairbyte-for-community.md | Docs phase: amend ADR-0012 or add ADR-0024 recording the optional extra and why it differs from ADR-0020/h27, the refusals, and the lock outcome. Note in ADR-0022 that pii: is refused for now. Update GLOSSARY, README, the pyproject description and keywords. Docs text passes the Identifier Guard (g4/g5): no hostnames or IPs from the local test server. |
| guard g1: 100% coverage | Applies to every new src/adops module: the domain connection model, the source_type_problems branch, resolution, the _redact branch, the feed, the probe and the lazy importer. No omit list exists, and connector tests do not count toward coverage. | pyproject.toml | Every phase that adds src code must reach 100% line and branch coverage in tests/unit, using fakes for PyAirbyte. If the unit job lacks the extra, no covered line may import airbyte at module level. |
| guard g2: uv sync --locked | Adding [project.optional-dependencies].airbyte changes uv.lock. uv locks extras universally (all Pythons >=3.12 and all extras), so the PyAirbyte conflicts above make `uv lock` fail before any CI job runs. | uv.lock | The lock spike must come first, and the extra's dependency spec (version, Python marker, or a cdk-only choice) must be settled before any code phase. |
| guard g6: application/domain purity | tests/unit/application/test_application_purity.py allows only stdlib (minus os, sys, io, pathlib, subprocess, socket, sqlite3), adops.domain and adops.application. Domain also allows pydantic and yaml. | tests/unit/application/test_application_purity.py | The connection model goes in domain (pydantic only); Resolved* and redaction go in application. All airbyte, subprocess and venv code stays in infrastructure. |
| guard g7: templates in wheel | The ci.yml unit job lists template files that must be in the wheel, including server/Dockerfile. | .github/workflows/ci.yml | Editing the Dockerfile needs no list change. Any new template file, such as a sample manifest, must be added to the list. A test manifest under tests/ does not count. |
| guard g8: e2e matrix | The e2e jobs build the Server image from the local wheel via the ADOPS_PACKAGE build-arg. | tests/e2e/test_server.py | The e2e matrix is unchanged, but the Dockerfile change runs there. The plan must confirm the extra installs in python:3.12-slim within the 30-min timeout, or the task's 'e2e unchanged' claim breaks. |
| guard g9: connector jobs | Each Source kind has its own job (timeout 15 min) selected with -k. | .github/workflows/ci.yml | Add a connector-airbyte job with no services, `uv sync --locked --extra airbyte`, and `pytest tests/connectors -k <community id>`. Budget for source-faker's pip install from PyPI at test time inside 15 min. |
| guard g11: no pragma, secrets by closure | decisions.md horizon 1: no `pragma: no cover` except TYPE_CHECKING; secrets reach Dagster ops only by closure. | docs/roadmaps/agentic-dataops/decisions.md | The optional-import branch and the real-PyAirbyte glue must be covered by tests, not excluded. Resolved connector config, including secrets, travels inside ResolvedCommunitySource in the PlannedStep closure, never in Dagster run config. |
| guard (missing from guards file): only-the-adapter-imports-X tests | tests/unit/infrastructure/test_dagster_orchestrator.py:609 test_only_the_dagster_adapter_imports_dagster and test_dbt_transform.py:856 test_only_the_dbt_adapter_imports_dbt AST-scan src/adops and assert the exact set of importing files. | tests/unit/infrastructure/test_dagster_orchestrator.py | Add the same guard for airbyte (and airbyte_cdk): exactly one infrastructure module may import it. This also enforces that the core install never imports it. |
| guard (missing from guards file): connector and Postgres fixtures fail, never skip | tests/connectors/conftest.py:58-61 calls pytest.fail when the DSN is unset. ADR-0020 says 'If a database DSN is missing, its tests fail; they never skip'. decisions.md:33 says the same for the unit Postgres fixture. | docs/adr/0020-mysql-and-sql-server-sources-through-pip-only-drivers.md | Community connector tests must fail, not skip, when the extra is missing or the connector cannot install. Do not use importorskip('airbyte'). |
| guard (missing from guards file): adops validate stays offline | decisions.md:275 (h37): 'adops validate stays offline'. The validate docstring says 'Check adops.yaml and Pipelines without connecting to anything'. | src/adops/interface/validate_command.py | Version-pin, Incremental, pii: and heavy: refusals must be pure domain checks. validate must not fetch a connector spec, the registry or PyPI, and must not need the extra. The only allowed exception is checking that a local manifest file exists. |

## Repo guards this plan works under

| Guard | Enforces | Fires | Defined in | Phases |
|---|---|---|---|---|
| g1 | Unit tests must reach 100% branch coverage (fail_under=100, branch=true); only 'if TYPE_CHECKING:' is excluded; Postgres-backed tests need ADOPS_TEST_POSTGRES_DSN. | on pull request / push to main | pyproject.toml [tool.coverage] + .github/workflows/ci.yml job unit | 1, 2, 3, 4, 5 |
| g2 | uv sync --locked must succeed: uv.lock must match pyproject.toml, so any new dependency must resolve in the single lock with dlt, dagster 1.13.x, dbt-core 1.12.7 and duckdb 1.5.6 on Python >=3.12. | on pull request / push to main | .github/workflows/ci.yml job unit | 4, 5, 6 |
| g3 | ruff check must pass (rules E,F,W,I,B,UP; line-length 100; py312). | on pull request / push to main | .github/workflows/ci.yml job unit (Lint) | 1 |
| g4 | Blocks commits whose staged *.md, docs/**/*.json or site text files contain IPv4s, EC2 hostnames, 12-digit account ids, or values from local .env files. | pre-commit | .githooks/pre-commit -> scripts/identifier_guard.py | 6 |
| g5 | Runs the same Identifier Guard over every tracked in-scope file. | on pull request / push to main | .github/workflows/ci.yml job unit (Identifier Guard) | 6 |
| g6 | Tests fail when application/ or domain/ modules import frameworks, os or pathlib, so engine code (dlt, PyAirbyte) must stay in infrastructure/. | on unit test run | tests/unit/application/test_application_purity.py, tests/unit/domain/test_domain_purity.py | 1, 2, 3, 4 |
| g7 | The built wheel must contain a fixed list of template files; a new template file must be added to this list. | on pull request / push to main | .github/workflows/ci.yml job unit (Project templates ship in the wheel) | all (repo-wide) |
| g8 | Docker e2e demo cases must pass within timeout-minutes 30 each. | on pull request / push to main | .github/workflows/ci.yml job e2e (2-job matrix) | 6 |
| g9 | Connector Test Suite runs against a real service per Source kind, timeout-minutes 15 each; a new Source kind needs its own job/select. | on pull request / push to main | .github/workflows/ci.yml jobs connector-mysql, connector-mssql, connector-mongo | 6 |
| g10 | Tags v* publish to PyPI; the user wants to be asked before a push to main and before tagging. | on tag v* | .github/workflows/release.yml | all (repo-wide) |
| g11 | No pragma: no cover except TYPE_CHECKING; secrets reach Dagster ops only by closure, never run config. | always | docs/roadmaps/agentic-dataops/decisions.md (horizon 1) | 1, 2, 3, 4, 5 |

## Out of Scope
- pii: drop/hash/keep/redact and the sampled PII warning on Community tables: deferred to the next horizon by user choice. This horizon validate refuses them.
- heavy: approval, Source-statistics size checks, Heavy Read Slot, Staging Copy/Swap tuning and Free-Space Check for Community Sources: deferred to the next horizon by user choice. heavy: lines are refused by validate.
- Incremental Sync, cursors and adops backfill for Community tables: Full Refresh only this horizon by user choice. Incremental is refused by validate.
- Docker-based (Java) Airbyte connectors such as source-postgres via PyAirbyte: ADR-0012/ADR-0004 rule out giving Sync jobs the Docker socket.
- Proving or certifying any connector beyond source-faker and the local manifest test connector: Community Sources by definition are not covered by the tool's tests (GLOSSARY).
- Unpinned or range connector versions, and auto-upgrading connectors: the user requires an exact pin. Version changes go through the Step Fingerprint only.
- A new e2e test or e2e matrix change: the Server Dockerfile and the e2e matrix stay unchanged (no extra under the engine decision).
- AWS trial, release, version bump or PyPI publish: the done bar is unit coverage plus the connector job green, ending with a PR (h37 precedent).
- A REST API Source (MAP #54) or a generic HTTP connector builder: to be judged again after PyAirbyte, as a separate MAP row.
- Reverse Sync to Airbyte destinations: this horizon covers Community Sources only. Reverse Sync targets stay databases.
- Scaffold/demo changes (adops init --demo using a Community Source) and new Assistant Skills: not requested. The demo stays on Verified Sources.
- The PyAirbyte library itself: its pins (duckdb==1.4.3, opentelemetry-sdk==1.39.1, rich<14) cannot share adops's uv.lock; connectors are run directly instead (user choice 2026-12-13).
- Editing vision.md's PyAirbyte wording: a separate REVISE-VISION step.
- pii: drop/hash/keep/redact rules and the sampled PII warning on Community tables: deferred to the next horizon by user choice; validate refuses pii: this horizon.
- heavy: approval, size checks, Heavy Read Slot and Staging Copy/Swap for Community tables: deferred by user choice; this horizon marks them NOT_JUDGED and validate refuses heavy:.
- Incremental Sync, cursors and adops backfill for Community tables: deferred by user choice; Full Refresh only.
- Suppressing validate's offline likely-PII name warning for Community tables: YAGNI gate (no need now). It only sees names written in the Pipeline file (e.g. primary_key), which is rare, and it becomes correct again once pii: is supported next horizon.
- validate checking that a manifest file exists: YAGNI gate (no current pain). The run and the fingerprint read it through ProjectFiles, which already fails with a named ProjectReadError.
- An adops command to pre-install connectors (e.g. for an offline Server): YAGNI gate (no user asked). The first run installs; test-connection reports the setup message.
- Child tables for nested stream objects and arrays: held. This horizon loads them as JSON columns to keep one Breaking Change snapshot per stream; child tables can follow if a user needs them.
- One shared read for all streams of a Step (instead of one read per table): held as a performance change until a slow connector shows the need.
- Postgres Warehouse in the connector-community CI job: held because the job has no services by user choice; the Postgres Warehouse load is covered by the unit job's Postgres fixture.
- Offline config checks against a connector's spec or the Airbyte registry: refused, because validate stays offline (decisions.md h37).
- Docker-based (Java) Airbyte connectors: out of scope (ADR-0004/ADR-0012 rule out the Docker socket for Sync jobs).
- Any optional adops[airbyte] extra, new runtime dependency, uv.lock change or Server Dockerfile change: void under the binding decision; the connectors install into their own venvs with stdlib venv+pip, which python:3.12-slim already has.
- Site wording, version bump, release and AWS trial: no release this horizon; site wording waits for the release horizon.
- Editing the vision text that names PyAirbyte: left to a separate REVISE-VISION step by user instruction.
- Separate docs phase: folded into the connector-proof phase by user choice at the preview (2026-12-13).
- Prune by the pins every Environment names: replaced by lock-safe 30-day last-use pruning by user choice (2026-12-13) — no phase supplies the cross-Environment pin set, and shared Server .adops makes version-based pruning unsafe.

## Required Materials

| Name | Kind | Why | Note |
|---|---|---|---|
| PyPI access for airbyte-source-faker 7.2.4 and airbyte-cdk 7.51.0 | tool | Prove Community Sources with real connectors in their own CI job (phase community-connector-suite), and confirm once, read-only, how the airbyte-cdk 7.51.0 declarative-manifest entry point takes a local manifest (phase connector-runner-and-probe) | GitHub Actions ubuntu-latest runners and the local machine reach PyPI; verified locally by the candid review (faker install in 4.9 s). |

## Success Criteria
- Done when ALL of these hold. (1) adops.yaml accepts a new Community Source type that names an Airbyte connector, either a Python connector or a YAML manifest. It takes an exact connector version and a config whose values may be Secret References. validate refuses: no version; a non-exact version; Incremental mode on a table of this Source; any pii: line or heavy: line on a table of this Source. Each refusal has a clear, named message. (2) [void under the engine decision: there is no extra] (3) A Sync Step on this Source loads the chosen streams as Full Refresh tables into Postgres and DuckDB Warehouses through the same Sync port (domain and application import no airbyte code). The built-in Checks run on those tables, and a failed Check stops later Steps. A Breaking Change (a column dropped, or its type changed) halts the Step and later Steps, and an accepted-change record lets it through, exactly as for SQL Sources. (4) The connector version, and the rest of the Source/table settings that today fold into the Step Fingerprint, are in the Step Fingerprint, so a version bump makes the Step a Changed Step. (5) The test-connection MCP tool reports this Source with the fixed variants ('Source <name> is unreachable', etc.) within the existing timeout. An unreachable Source maps to SourceUnreachableError, so it gets the existing retry policy. (6) No output, log, span, Run Log, MCP reply or error message holds a resolved secret value, including connector/PyAirbyte exception text. Tests assert this. (7) No new dependency: pyproject.toml, uv.lock and the Server Dockerfile are unchanged; the e2e matrix is unchanged. (8) tests/connectors holds real cases, run in their own CI job with no Docker and no accounts: one with the Python source-faker connector, and one with a small YAML-manifest connector against a local test HTTP server. They cover Sync, Checks, Breaking Change, test-connection and secret masking, and the job is green. (9) Unit tests keep 100% line+branch coverage on src/adops. (10) Docs say what is supported and what is refused: ADR-0012 amendment or a new ADR, GLOSSARY Community Source/Sync, README wording (site wording waits for the release horizon). The work ends as a PR with CI green. No release and no AWS trial.
- Add Community Source settings and refusals: Domain unit tests show adops.yaml accepting a pinned Community Source and refusing a missing or non-exact version, Incremental, pii:, heavy: and literal secrets on it, with NOT_JUDGED and no-PII-note rules covered at 100% branch coverage.
- Add resolved Community Source with masked secrets: Unit tests show a Community Source's multiple config secrets resolved into ResolvedCommunitySource, absent from its repr and from every redacted Step error, and a not-installed connector reported by test-connection as the setup message.
- Add Community Source settings to the Step Fingerprint: Unit tests show a Community Source version, config or manifest change making its Sync Step a Changed Step in Branch, run and deploy plans, while existing Steps' fingerprints are unchanged.
- Add isolated connector installer and protocol runner: tests/unit/infrastructure/test_airbyte_connector.py drives the fake connector script through install, lock-safe prune of installs unused for 30 days, check, discover and read, including a killed hang and a secret echoed by the connector that appears in no raised error, at 100% branch coverage.
- Connect Community Sources to the Sync port: tests/unit/infrastructure/test_dlt_sync_community.py shows a Community Sync Step loading streams as Full Refresh tables into DuckDB and Postgres with source_rows equal to records read and catalog-based Breaking Change facts, at 100% branch coverage.
- Fix three first-run Community bugs: test_dlt_sync_community.py shows an accepted bigint->text retype loading into amount__v_text on DuckDB and Postgres with the stored column kept; test_deploy_rerun.py shows a Community version or config change leaves the Settings Marker unchanged (pinned digest test unedited) and plan_deploy reruns from its Sync Step; test_community_feed.py shows a check ConnectorRunError at preflight raised as SourceUnreachable.
- Prove Community Sources with real connectors and document them: The new connector-community CI job runs tests/connectors -k community green on the PR with real faker 7.2.4 and manifest connectors, including a run with the test server down that names 'Source is unreachable' and a stage deploy that reruns only from the shop Sync Step; docs/adr/0024-community-sources-run-as-separate-connector-programs.md records the engine change.

## Candid Review

- First review: **Rethink.** The size cut would have closed the round with no real connector ever run, and connector installs (192 MB each, measured) were never pruned. Redirected by user choice: the real-connector proof stays in this round with the docs folded in (6 phases), and the installer prunes.
- Second review: **Rethink.** Pruning by the versions Environments name could delete a connector another run is using, because Branch runs share the stage Server's `.adops`. Redirected by user choice: runs hold a shared lock, cleanup skips locked installs and removes only installs unused for 30 days, and the folder key is `<package>-<version>-py<major>.<minor>`.
- The redirect budget (2 rounds) is now spent. The final change follows the second review's simpler path exactly, so no third review ran.
- Size check — Connector venvs under <server>/.adops/connectors/ (shared by stage runs, Branch runs and every release folder), with pruning: 192 MB per venv (measured in stage3.4) x 5 connectors (estimate) x at most 3 versions at once (stage pin, prod pin during a Promotion on a one-machine Server, plus a PR's new pin) x 1 Python minor (image is fixed at python:3.12-slim) = 2.9 GB peak, usually 5-10 venvs = 1-1.9 GB vs The trial Server's 20 GB disk (decisions.md:143); the Disk Alert fires at 85%. 2.9 GB is about 15%, far from the 2x margin. — ok
- Size check — Records of one stream during a read: Streamed one stdout line at a time into a dlt generator, which buffers to files, so memory holds about 1 record vs Process memory — ok

## Alignment Preview
- Before decomposing: a live PyPI check found PyAirbyte cannot share adops's lock; the user chose to run connectors directly (no PyAirbyte, no extra, Server image unchanged).
- Two redirect rounds, both along the candid review's simpler path (see above). The user then accepted the 6-phase plan and the closing assumptions.

## Quality Gate
- Path: full. One gate iteration.
- Critic: 0 blockers, 5 majors (phase size, domain phase touching interface, deferred PII-warning work still in phase 1's rubric, an unmeetable grep check, success wording asking for site text). 6 minors.
- Blockers: 0 raised, 0 discarded on evidence, 0 downgraded, 0 confirmed. No verification call.
- Healed in place by the orchestrator from the critic's own fix proposals (no healer call): removed the validate PII-warning change from phase 1, fixed the grep check to exclude import lines, named the exact `load failed` Step text, made relaxes_dropped explicit for Community Sources, added a g11 note to phase 3 and the fingerprint input to phase 6, fixed the success wording, the ubiquitous language and the stale Dockerfile wording.
- Accepted debt: phase 1 still bundles four related domain rule sets (connection model, table refusals, not-judged heavy rule, no-PII-note rule) across 13 files. Splitting it would add a phase. Phase 4 also holds installer, pruner, runner and probe in one module.
- Verdict: passed after healing.

## Cost
Agent calls: 8 (memory brief, analysis, discovery, decomposition, two candid reviews, rubrics, critic), within the 9–11 budget. Stage 3.5 did not run (the size cut deferred nothing), and the healer ran inline.

## Full analysis

- **Domain shape:** business. The objective adds a new kind of Source to the DataOps domain. The work that matters is domain rules a data-engineering expert recognizes: which Sync modes and table settings a Community Source may use, version pins as part of the Step Fingerprint, and Checks and Breaking Changes guarding its tables. The PyAirbyte adapter is only the infrastructure behind the existing Sync port.
- **Objective:** Let a Pipeline Sync Full Refresh tables from a version-pinned, Docker-free Airbyte Community Source (a Python connector or a YAML-manifest connector), run directly by adops in its own isolated Connector Install, behind the existing Sync port, with the same built-in Checks, Breaking Change rules, test-connection reply and secret sanitizing as Verified Sources; validate refuses what this horizon does not cover.
- **Success definition:** Done when ALL of these hold. (1) adops.yaml accepts a new Community Source type that names an Airbyte connector, either a Python connector or a YAML manifest. It takes an exact connector version and a config whose values may be Secret References. validate refuses: no version; a non-exact version; Incremental mode on a table of this Source; any pii: line or heavy: line on a table of this Source. Each refusal has a clear, named message. (2) [void under the engine decision: there is no extra] (3) A Sync Step on this Source loads the chosen streams as Full Refresh tables into Postgres and DuckDB Warehouses through the same Sync port (domain and application import no airbyte code). The built-in Checks run on those tables, and a failed Check stops later Steps. A Breaking Change (a column dropped, or its type changed) halts the Step and later Steps, and an accepted-change record lets it through, exactly as for SQL Sources. (4) The connector version, and the rest of the Source/table settings that today fold into the Step Fingerprint, are in the Step Fingerprint, so a version bump makes the Step a Changed Step. (5) The test-connection MCP tool reports this Source with the fixed variants ('Source <name> is unreachable', etc.) within the existing timeout. An unreachable Source maps to SourceUnreachableError, so it gets the existing retry policy. (6) No output, log, span, Run Log, MCP reply or error message holds a resolved secret value, including connector/PyAirbyte exception text. Tests assert this. (7) No new dependency: pyproject.toml, uv.lock and the Server Dockerfile are unchanged; the e2e matrix is unchanged. (8) tests/connectors holds real cases, run in their own CI job with no Docker and no accounts: one with the Python source-faker connector, and one with a small YAML-manifest connector against a local test HTTP server. They cover Sync, Checks, Breaking Change, test-connection and secret masking, and the job is green. (9) Unit tests keep 100% line+branch coverage on src/adops. (10) Docs say what is supported and what is refused: ADR-0012 amendment or a new ADR, GLOSSARY Community Source/Sync, README wording (site wording waits for the release horizon). The work ends as a PR with CI green. No release and no AWS trial.

| Term | Meaning |
|---|---|
| Community Source | A Source read by running a pinned, Docker-free Airbyte connector (Python package or YAML manifest on airbyte-cdk) directly in an isolated Connector Install over the Airbyte protocol; usable but not covered by the tool's tests, except the two proof connectors |
| Connector Version Pin | The exact Airbyte connector version a Pipeline's Community Source must name; validate refuses a Community Source without one, and changing it changes the Step Fingerprint |
| Sync | Copying selected streams/tables from a Source into the Warehouse behind the one Sync port; for a Community Source only Full Refresh this horizon |
| Check | A built-in data-quality verdict from pure domain rules over Source/Load facts; a failed Check stops later Steps, same as for Verified Sources |
| Breaking Change | A column dropped or a type changed in a synced table compared with its saved schema snapshot; it halts the Step and later Steps unless an accepted-change record exists |
| Step Fingerprint | The hash of a Step's settings, compared with the last successful run to find Changed Steps; for a Community Source it includes the Connector Version Pin |
| test-connection reply | The MCP tool's per-Source report that uses only fixed, name-built variants such as 'Source <name> is unreachable' |
| Connector Install | A pinned connector's own isolated virtual environment under .adops/connectors/<package>-<version>-py<major>.<minor>/, created on first run, pruned when unused for 30 days |

**Assumptions**
- The connector is named by its Airbyte registry name (e.g. source-faker), or by a path to a manifest file inside the Project. The exact version is required for registry connectors. For a local manifest, its file contents are hashed into the Step Fingerprint in place of a version.
- A stream counts as a table. A nested object or array is loaded the way dlt flattens it today (child tables named like orders__items), so Breaking Change snapshots name them like any table.
- Check facts for these tables come from load facts (row counts, nulls, column set). Source-side facts that need SQL (e.g. Source row count) are measured from the records read or left unknown; they are not invented. Verdicts stay pure domain rules.
- Connector config values may hold Secret References that resolve only from env/.env. The resolved values join the existing masking set before any connector call.
- test-connection for this Source runs the connector's check operation within the existing 10 s timeout and reports only the fixed variants. A connector not yet installed counts as a normal setup error with the install message, not as 'unreachable'.
- confirmed: Engine — adops runs each pinned connector directly in its own isolated environment over the Airbyte protocol; PyAirbyte the library is not a dependency (its pins conflict with adops's lock).
- confirmed: Scope — core Sync only; pii:, heavy: and Incremental are refused on Community tables this horizon.
- confirmed: Versions — an exact connector version is required and is part of the Step Fingerprint.
- confirmed: Proof — real faker 7.2.4 and a YAML manifest against a local test HTTP server, in their own CI job, this horizon.
- confirmed: Cleanup — lock-safe pruning of Connector Installs unused for 30 days.
- confirmed: No extra, no new dependency, Server image unchanged; connectors install on first run (needs PyPI); nested objects load as JSON columns.
- confirmed: Done = 100% unit coverage + connector-community CI job green, ending in a PR; no release.

**Risks**
- Runtime connector install: PyAirbyte pip-installs connectors at run time. That can be slow, can fail offline, and on CI can exceed the 10 s test-connection budget or job time limits. A pinned version may also be yanked or missing from PyPI.
- Secret leaks: connector logs, AirbyteTraceMessage errors and PyAirbyte exceptions can echo config values, including tokens. All of that text must go through the existing sanitizer or be replaced by fixed messages, or invariant (6) of the vision breaks.
- The schema a connector declares (JSON Schema per stream) may differ from what dlt infers. That can cause false Breaking Changes between runs or between connector versions. A version bump that changes types will legitimately halt the Step, and that is correct, not a bug.
- Fake data from source-faker is random. Tests must use a fixed seed and count so Check and Breaking Change cases are deterministic.
- 100% branch coverage: the adapter must stay thin, and PyAirbyte must be reachable only through a port with a fake. Otherwise unit coverage needs the real extra installed.
- A connector package's own Python range (faker 7.2.4: <3.14) may not include the Python adops runs on; the install then fails with pip's last error line.
- Connector installs need PyPI at first run; an offline Server cannot sync a Community Source until a run with network access installs it.
