# Horizon 53 — Incremental Syncs and backfill for Community tables

## 🎯 What are we trying to achieve?

Today a Community Source table (one served by a pinned Airbyte connector that adops runs as its own program) rereads the whole stream on every run. After this horizon such a table can be set to Incremental: each run hands the connector the bookmark it reported last time, reads only what is new or changed, and merges it into the Warehouse table by primary key, so nothing is duplicated. `adops backfill --from <date>` can rewind one such table when its bookmark is a single date, and refuses otherwise. It ends in a PR with 100% unit coverage and a real-connector proof in CI; no release.

## 🧠 Why does this change need to happen?

Full Refresh on every run is slow and wasteful for large APIs, and it was the largest gap left in Community Sources (MAP #53). adops cannot filter a connector's read itself — only the connector can skip old rows, and it does so only when given its own saved state back. The runner today always asks for a full read, ignores the state messages and the validator refuses `mode: incremental` on these tables.

## At a glance

- Phases: 6
- Complexity: Medium–High (one medium core phase; bookmark must commit atomically with the load)
- Main risk: backfill must write the date back in the connector's exact format, or a real connector rereads everything or fails
- Target: 100% line+branch unit coverage; connector-community CI job under 15 min (≈3 min now, ≈6–7 min expected)
- Testing focus: no duplicate rows after merge, bookmark moves only with its load, refusals before any read, exact rows reread on real connectors

## Order of work
```
Phase 1 — Allow Incremental mode on Community tables
        ↓  (Add incremental reads with saved connector state depends on: nothing — can start in parallel)
Phase 2 — Add incremental reads with saved connector state
        ↓  (Add Incremental Sync for Community tables depends on: Allow Incremental mode on Community tables, Add incremental reads with saved connector state)
Phase 3 — Add Incremental Sync for Community tables
        ↓  (Add backfill rewind for Community Connector Bookmarks depends on: Add Incremental Sync for Community tables)
Phase 4 — Add backfill rewind for Community Connector Bookmarks
        ↓  (Test Community Incremental on real connectors depends on: Add Incremental Sync for Community tables, Add backfill rewind for Community Connector Bookmarks)
Phase 5 — Test Community Incremental on real connectors
        ↓  (Document Community Incremental in ADRs, glossary, Skills depends on: Test Community Incremental on real connectors)
Phase 6 — Document Community Incremental in ADRs, glossary, Skills
```
```mermaid
graph TD
  allow_community_incremental_in_validate["Allow Incremental mode on Community tables (allow-community-incremental-in-validate)"]
  connector_read_with_state["Add incremental reads with saved connector state (connector-read-with-state)"]
  community_incremental_sync["Add Incremental Sync for Community tables (community-incremental-sync)"]
  community_bookmark_backfill["Add backfill rewind for Community Connector Bookmarks (community-bookmark-backfill)"]
  community_incremental_connector_proof["Test Community Incremental on real connectors (community-incremental-connector-proof)"]
  document_community_incremental["Document Community Incremental in ADRs, glossary, Skills (document-community-incremental)"]
  allow_community_incremental_in_validate --> community_incremental_sync
  connector_read_with_state --> community_incremental_sync
  community_incremental_sync --> community_bookmark_backfill
  community_incremental_sync --> community_incremental_connector_proof
  community_bookmark_backfill --> community_incremental_connector_proof
  community_incremental_connector_proof --> document_community_incremental
```

### Phase 1 — Allow Incremental mode on Community tables

Technical ID: `allow-community-incremental-in-validate` · Pipeline definition (project file rules) · domain · small blast radius

**Goal** — `adops validate` accepts `mode: incremental` with a `cursor:` on a Community Source table, and still refuses `heavy:`, the document-only settings, `pii:` on the primary key; `pii:` on the cursor column stays refused once, by the existing generic rule.

**Why** — A Community Source is a third-party Airbyte connector that adops runs as its own program. Today the project file checker (`adops validate`) refuses Incremental on its tables (Incremental means reading only rows newer than the last run). The user decided to allow it, and to require a named `cursor:` column the way SQL tables do, so this rule has to change before any run code can use it.

**Changes**
- In `_community_table_problems` (pipeline.py around lines 341-361), remove the refusal of `mode: incremental` and of `cursor:`; keep the `heavy:` refusal, the document-setting refusals and the `skip_checks: cursor_field_present` refusal (that check is about Mongo documents)
- Rename or reword the `FULL_REFRESH_ONLY` text (line 121) so the remaining refusals no longer say 'Full Refresh only'; keep each message plain and fixed
- Keep the generic rule in `SyncTable._consistent_with_mode` that an Incremental table must name `cursor:` (user decision: Community Incremental tables name the loaded, dlt-normalized cursor column, for example `updated_at`)
- Do not add a Community-specific pii-on-cursor refusal: the generic pii_on_keys rule (PII_ON_CURSOR, src/adops/domain/pii.py) already refuses pii: on the cursor once Incremental with cursor: is accepted; add a test proving it fires exactly once on an airbyte Step
- Update the unit tests that asserted the old Incremental/cursor refusal, and add tests for: Incremental with cursor accepted, Incremental without cursor refused, heavy: still refused, pii on the cursor refused

**Files / areas**
- `src/adops/domain/pipeline.py`
- tests/unit/domain/test_pipeline*.py (the tests that assert the Community refusal messages)
- `tests/unit/domain/test_pipeline.py`

**How to verify**
- Incremental with cursor is accepted; every other Community refusal still fires at its place — A unit test in tests/unit/domain/test_pipeline.py asserts `community_step(mode="incremental", cursor="updated_at").source_type_problems("airbyte") == []`
- No remaining refusal tells the user Community is Full Refresh only — `grep -rn "Full Refresh only" src/adops/domain/` returns nothing
- Missing cursor and pii on the cursor are refused once, by the existing generic rules — A test builds an Incremental Community table with no `cursor:` and asserts the RuleViolation location is ("cursor",) with text "required for an incremental table"
- The rule stays a pure YAML rule in the domain layer — `git diff --stat` for this phase touches only src/adops/domain/ and tests/unit/domain/

**Done when** — `adops validate` accepts a Community table declared `mode: incremental` with `cursor:` and still refuses heavy:, pii on the key or cursor, and an Incremental table with no cursor, proven by unit tests. — and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**
- g8: pipeline.py stays pure; the new rule uses only the existing domain types and imports no framework
- g1: every new and removed branch is covered by domain unit tests so coverage stays at 100% line+branch
- g9: no pragma: no cover is added
- g7: ruff check passes on the changed files
- g10: tests here need no DSN or keep failing (never skipping) when it is missing

**Rollback** — Restore the two removed refusals in _community_table_problems and the old tests; nothing outside the repo depends on the change because this horizon ships no release.

<details><summary>Reference — full rubric</summary>

**incremental-accepted-other-refusals-kept** (min 8) — On an airbyte Source, a table with `mode: incremental` and `cursor:` yields no source-type problem, while `heavy:`, the four document settings, a dotted `pii:` key and `skip_checks: cursor_field_present` are still refused at the same location they are refused today. 10 = every one of those refusals is asserted for an Incremental Community table (not only a Full Refresh one) and the full-refresh-with-cursor case has an explicit, tested outcome; 8 = acceptance plus the kept refusals tested on one mode; below 7 = any kept refusal disappeared.

Pass:
- A unit test in tests/unit/domain/test_pipeline.py asserts `community_step(mode="incremental", cursor="updated_at").source_type_problems("airbyte") == []`
- The parametrized refusal test (heavy, columns, rename, max_depth, child_keys) still passes, and at least `heavy:` is also asserted refused on a table that is `mode: incremental` with a cursor
- `skip_checks: [cursor_field_present]` on an Incremental Community table is still refused at location ("tables", 1, "skip_checks", "checks", <position>)
- The old case `{"mode": "full_refresh", "cursor": "updated_at"}` is either still refused or deliberately accepted, and a test asserts whichever outcome was chosen (it is not just deleted from the parametrize list)
- `uv run pytest tests/unit/domain/test_pipeline.py` passes

Fails:
- Deleting the whole `skipped = ...` block together with the mode branch, so `skip_checks: cursor_field_present` on a Community table is silently accepted
- Removing the `({"mode": "full_refresh", "cursor": "updated_at"}, ...)` parametrize row with no replacement test, leaving the full-refresh-with-cursor behaviour unpinned
- Testing the kept refusals only on Full Refresh tables, so a regression that skips them for Incremental tables goes unseen

**no-full-refresh-only-wording-left** (min 8) — After the change no message reachable from `adops validate` for a Community table says Community Sources are Full Refresh only, and each remaining message is a fixed string that names the setting's fix. 10 = the `FULL_REFRESH_ONLY` constant is gone from both src and tests and every Community message is asserted verbatim; 8 = wording fixed and asserted by prefix; below 7 = the old wording still reaches a user.

Pass:
- `grep -rn "Full Refresh only" src/adops/domain/` returns nothing
- The test-file constant `FULL_REFRESH_ONLY` in tests/unit/domain/test_pipeline.py is removed or renamed to match the new text
- The message for `skip_checks: cursor_field_present` on a Community table is asserted in a test and does not mention Full Refresh
- Each Community refusal message is a constant string (plus the Source name/type already used by `not_mongodb`), with no YAML values interpolated other than names

Fails:
- Keeping `FULL_REFRESH_ONLY` as the message for the skip_checks refusal, so a user with a valid Incremental Community table is told Community Sources sync Full Refresh only
- Renaming the constant in pipeline.py but leaving the old literal in test_pipeline.py, so the test still asserts the stale wording via `startswith` on a shorter prefix

**cursor-and-pii-rules-reported-once** (min 8) — An Incremental Community table without `cursor:` is refused by the generic SyncTable rule, and `pii:` on its cursor column is refused exactly once with the existing PII_ON_CURSOR text, not a second Community-only copy. 10 = both asserted on an airbyte Step including the exact location and count of problems; 8 = both asserted; below 7 = either missing or reported twice.

Pass:
- A test builds an Incremental Community table with no `cursor:` and asserts the RuleViolation location is ("cursor",) with text "required for an incremental table"
- A test builds an Incremental Community table with `cursor: updated_at` and `pii: {updated_at: hash}` and asserts exactly one problem at ("pii", "updated_at") whose text is "is the Incremental cursor; Incremental reads need it as it is, so pii cannot be set on it"
- `pii:` on the primary key of a Community table is still refused once (existing PII_ON_PRIMARY_KEY behaviour)
- `grep -n "cursor" src/adops/domain/pipeline.py` shows no new Community-specific pii-on-cursor branch duplicating `pii_on_keys`

Fails:
- Adding a pii-on-cursor refusal inside `_community_table_problems` although `pii_on_keys` already raises one, so `adops validate` lists the same column twice
- Testing pii on the primary key only, so the cursor refusal for Community tables is never exercised

**rule-stays-in-domain-without-connector-knowledge** (min 7) — The change lives in src/adops/domain/pipeline.py (and pii.py if touched), imports nothing new outside the standard library and existing domain modules, and does not try to know connector facts (supported sync modes, catalog cursors) that only the run can learn. 10 = diff limited to the domain rule and its tests; 8 = one harmless helper added; below 7 = connector or catalog knowledge leaks into the domain or the rule is moved to interface code.

Pass:
- `git diff --stat` for this phase touches only src/adops/domain/ and tests/unit/domain/
- `uv run pytest tests/unit/application/test_application_purity.py` passes
- No domain code references `supported_sync_modes`, `source_defined_cursor` or `default_cursor_field`

Fails:
- Putting a check that the cursor is a known faker column into pipeline.py, which cannot know a connector's catalog
- Moving the Community acceptance into src/adops/interface/validate code so `run` and the Server still refuse the same YAML

Healer hint: The likeliest miss is deleting too much from `_community_table_problems` (the skip_checks refusal) or leaving the Full Refresh only text on it; restore that branch with a new fixed message and assert it on an Incremental table.

</details>

### Phase 2 — Add incremental reads with saved connector state

Technical ID: `connector-read-with-state` · Community Source connector runner · infrastructure · small blast radius

**Goal** — `ConnectorProgram.read` can run one stream in Airbyte incremental mode, pass the saved Connector Bookmark (the connector's own per-stream Airbyte STATE) through `--state`, and hand back that stream's STATE messages next to its RECORD messages.

**Why** — An Airbyte connector only reads new rows when it is started in incremental mode and given the state (its saved position) from the previous run, and it reports its new position in STATE messages. The runner today always asks for a full read, never passes state and throws STATE messages away, so nothing above it can do an Incremental Sync.

**Changes**
- Give `read` an optional incremental request (cursor field and saved bookmark); without it, keep today's `full_refresh`/`overwrite` catalog exactly
- For an incremental request, build the one-stream configured catalog with `sync_mode: incremental`, `destination_sync_mode: append_dedup`, the stream's `cursor_field` and `primary_key`
- When a saved bookmark exists, wrap it as a STREAM state message for this stream (or pass a saved GLOBAL/LEGACY blob back unchanged), write it as `state.json` with the existing private 0600 `_private_file` helper in the same private temp folder as config.json, and add `--state <file>` to the command line
- Return the stream's STATE messages (type STREAM whose stream_descriptor name is this stream, plus GLOBAL/LEGACY ones) to the caller next to RECORD data, as a small tagged item, without logging their contents
- Extend fake_connector.py to read `--state`, record what it received, and emit, on request, a single ISO datetime state, a date-only state, a number state, a multi-key state, a nested state, a GLOBAL state, a LEGACY state and no state; add unit tests for each path
- Adapt CountedRead._read in community_feed.py to the tagged read items, so Full Refresh loads are unchanged

**Files / areas**
- `src/adops/infrastructure/airbyte_connector.py`
- `tests/unit/infrastructure/fake_connector.py`
- `tests/unit/infrastructure/community_fakes.py`
- `tests/unit/infrastructure/test_airbyte_connector.py`
- src/adops/infrastructure/community_feed.py (caller: adapt to the new read item shape)

**How to verify**
- A read without an incremental request is exactly today's read — A test in tests/unit/infrastructure/test_airbyte_connector.py reads what the fake connector recorded and asserts the stream's `sync_mode` is "full_refresh" and `destination_sync_mode` is "overwrite"
- Incremental catalog and state file follow the Airbyte protocol shape — A test asserts the recorded catalog stream has `"cursor_field": ["updated_at"]` (a list) and `"primary_key": [["id"]]` (a list of lists)
- Only this stream's STATE messages come back, in order, next to its records — tests/unit/infrastructure/fake_connector.py can emit, on request, each of: single ISO datetime, date-only, number, multi-key, nested, GLOBAL, LEGACY and no state
- Bookmark contents never reach logs or error text — A test passes a bookmark containing a sentinel string, makes the fake connector crash after reading `--state`, and asserts the sentinel is not in `str(error)` nor in `caplog.text`

**Done when** — `ConnectorProgram.read` runs a stream incrementally with a private state file and yields that stream's STATE messages, proven by unit tests against the extended fake connector. — and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**
- g1: every new branch (no state, STREAM, GLOBAL, LEGACY, foreign-stream state, full-refresh unchanged) has a unit test using the real subprocess fake connector
- g9: no pragma: no cover
- g10: the fake connector needs no DSN; no fixture is made to skip
- g8: all Airbyte message handling stays in infrastructure
- g7: ruff check passes

<details><summary>Reference — full rubric</summary>

**full-refresh-read-unchanged** (min 8) — When no incremental request is passed, the configured catalog, the command line and the yielded data are the same as before: `full_refresh`/`overwrite`, no `--state` argument and no state file. Callers of `read` keep loading Full Refresh tables. 10 = a test compares the catalog file the fake connector received and asserts `--state` is absent, and existing Community feed and sync tests pass untouched; 8 = catalog checked, absence of --state implied; below 7 = Full Refresh behaviour changed.

Pass:
- A test in tests/unit/infrastructure/test_airbyte_connector.py reads what the fake connector recorded and asserts the stream's `sync_mode` is "full_refresh" and `destination_sync_mode` is "overwrite"
- The same test asserts `--state` is not on the recorded command line
- `uv run pytest tests/unit/infrastructure/test_community_feed.py tests/unit/infrastructure/test_dlt_sync_community.py` passes, with `CountedRead._read` in community_feed.py adapted to the new item shape if `read` now yields tagged items

Fails:
- Always writing a state file (empty `[]`) and passing `--state`, which some connectors reject on a Full Refresh
- Changing `read` to yield tagged items but leaving `CountedRead._read` treating each item as a record dict, so Full Refresh loads a `kind`/`data` column

**incremental-catalog-and-state-file-shape** (min 8) — An incremental request builds a one-stream catalog with `sync_mode: incremental`, `destination_sync_mode: append_dedup`, `cursor_field` as a list of path parts and `primary_key` as a list of lists, and writes the saved bookmark as a private 0600 `state.json` in the same private temp folder, passed as `--state`. 10 = each field and the file mode are asserted, a STREAM bookmark is wrapped with this stream's descriptor (namespace kept when the discovered stream has one), and a GLOBAL/LEGACY blob is passed back byte-for-byte; 8 = shapes asserted for the STREAM case; below 7 = a protocol shape is wrong.

Pass:
- A test asserts the recorded catalog stream has `"cursor_field": ["updated_at"]` (a list) and `"primary_key": [["id"]]` (a list of lists)
- A test asserts the recorded state is a list holding one `{"type": "STREAM", "stream": {"stream_descriptor": {"name": <stream>...}, "stream_state": <saved>}}`
- A test passes a saved GLOBAL and a saved LEGACY bookmark and asserts the connector received each unchanged
- The state file is created through the existing `_private_file` helper (O_EXCL, mode 0o600) and is gone after the read ends, asserted by a test that checks the private folder no longer exists

Fails:
- Writing `"cursor_field": "updated_at"` as a string or `"primary_key": ["id"]`, which the CDK rejects or misreads
- Dropping the stream's `namespace` from `stream_descriptor`, so a namespaced connector ignores the state and rereads everything
- Writing state.json with `open(..., 'w')` so it is world-readable

**state-messages-for-this-stream-only** (min 8) — `read` hands back STATE messages of type STREAM whose descriptor names this stream, plus GLOBAL and LEGACY ones, in the order the connector printed them relative to the records, and drops STATE for other streams. 10 = foreign-stream, GLOBAL, LEGACY (including the old form with only `data` and no `type`) and no-state outputs are each tested with the real subprocess fake connector; 8 = STREAM, foreign and GLOBAL tested; below 7 = a foreign stream's state can reach the caller.

Pass:
- tests/unit/infrastructure/fake_connector.py can emit, on request, each of: single ISO datetime, date-only, number, multi-key, nested, GLOBAL, LEGACY and no state
- A test where the fake connector emits a STATE for another stream asserts the caller receives no state item for it
- A test asserts that records and states come back interleaved in emission order, so the last state item is the connector's final position
- The existing fake connector STATE with an empty `"stream": {}` (no descriptor) is not returned as this stream's bookmark

Fails:
- Filtering on `message["state"]["type"] == "STREAM"` only, so a LEGACY state written as `{"data": {...}}` with no type is dropped and the bookmark never saves
- Returning every STATE message, so a multi-stream connector's last state for `products` is saved as the bookmark of `users`

**bookmark-never-in-logs-or-errors** (min 8) — State contents (which can include values from the Source) are never logged and never appear in ConnectorRunError text; a failed incremental read still reports only `connector <label> <version> read <what>`. 10 = a test with a sentinel value in the saved bookmark and in an emitted STATE asserts it is absent from captured logs and from the error of a crashing read; 8 = error text asserted; below 7 = state text can leak.

Pass:
- A test passes a bookmark containing a sentinel string, makes the fake connector crash after reading `--state`, and asserts the sentinel is not in `str(error)` nor in `caplog.text`
- The error raised for a crashing incremental read still starts with `connector ` and ends with the existing `exited with code <n>` wording
- No new `log`/`print` call in airbyte_connector.py formats a state value

Fails:
- Adding a debug log of the state file contents to diagnose connector trouble
- Raising a new error such as `ConnectorRunError(f"bad state {state}")` when a STATE message has an unexpected shape

Healer hint: Most likely failures are protocol shapes (cursor_field/primary_key not lists, namespace dropped) or a caller still treating tagged items as records; assert the recorded catalog and state with the subprocess fake and adapt `CountedRead._read`.

</details>

### Phase 3 — Add Incremental Sync for Community tables

Technical ID: `community-incremental-sync` · Sync (Community Source loading) · infrastructure · medium blast radius

**Goal** — An Incremental Community table checks the connector catalog at run start, passes its saved Connector Bookmark to the connector, replaces the table on its first run, merges by primary key on later runs, and saves the new bookmark in dlt resource state so it is committed with the load.

**Why** — This is the user-visible feature: after this phase a Community table set to Incremental reads only what the connector says is new and never duplicates rows. The bookmark must live inside dlt's own saved pipeline state (stored in the Warehouse together with each load) so a crash never moves it forward, a lost local folder restores it, and existing reloads clear it for free.

**Changes**
- In `CommunityFeed.preflight`, for an Incremental table, raise `SyncFailedError` with fixed, sanitized text naming the Pipeline, Step and table when the discovered stream has no `incremental` in `supported_sync_modes`, when the catalog's source-defined primary key does not match the YAML primary key, or when the catalog's source-defined or default cursor does not match the YAML `cursor:` after name normalization; never fall back to Full Refresh
- Add `community_bookmark.py` with: read the saved bookmark for a table from `sources[*].resources[<table>]` in the pipeline state after `sync_destination()` (same pattern as `mongo_cursor.saved_cursor`), and write it through `dlt.current.resource_state(<table>)` inside the resource generator
- In `CountedRead`, follow the Mongo `FedTable._disposition` precedent (mongo_feed.py 289-299), not the SQL one: no bookmark means `write_disposition='replace'`; a saved bookmark means `merge` with `primary_key` set to the normalized YAML key
- In `CountedRead._read`, pass the saved bookmark and cursor to `ConnectorProgram.read`, keep the last STATE for the stream, and write it to resource state only after the stream ends, so a failure mid-stream commits no new bookmark
- In dlt_sync.py `_sync_community`/`_load_stream`, only pass the table mode and the pipeline into the feed; keep `heavy_facts` returning not_judged for Community tables unchanged
- Add unit tests: first run replaces, second run merges with no duplicate rows and updates changed rows in place, a killed load leaves a package that the next run replays and the bookmark moves only with that package (answers the open h37 pending-load blocker for custom resources), deleting the local dlt folder restores the bookmark from the Warehouse, `reset_table` (pii and key-retype reloads) and the Warehouse Switch move-aside both clear the bookmark so the next run replaces, Incremental Community runs get no heavy note, and the h50 pii treatment, variant columns and Sampled PII still apply to the new rows
- Write the tests in order of risk: killed-load replay and restore-from-Warehouse first, then reload clearing, then pii/variant carry-over
- Pass the table's mode and cursor from CommunityFeed.read into CountedRead (today only name and primary key reach it)
- When the catalog has no source-defined primary key, accept the YAML primary key (merge uses it)

**Files / areas**
- `src/adops/infrastructure/community_feed.py`
- src/adops/infrastructure/community_bookmark.py (new, small)
- src/adops/infrastructure/dlt_sync.py (wiring only, about 20 lines at most)
- `tests/unit/infrastructure/test_community_feed.py`
- `tests/unit/infrastructure/test_dlt_sync_community.py`
- `tests/unit/infrastructure/test_pii_reset.py`

**How to verify**
- Preflight refuses an Incremental table the connector cannot serve, never falling back — tests/unit/infrastructure/test_community_feed.py has one test per refusal (no incremental mode, key mismatch, cursor mismatch), each asserting the message starts with `Pipeline <p>, Step <s>, table <t>:` and holds no catalog values beyond names
- First run replaces; later runs merge by key with no duplicate rows — tests/unit/infrastructure/test_dlt_sync_community.py runs an Incremental Community table twice with the fake connector re-emitting a boundary row and an updated row, and asserts `count(*) == count(distinct id)` and the updated value in the Warehouse
- The bookmark is saved with the load and read after any pending load is settled — A test kills (or simulates killing) the load after extract, runs again, and asserts the replayed package's rows are present and the bookmark sent on the following run equals the one saved with that package
- Every Reload clears the bookmark so the next run replaces — A test in tests/unit/infrastructure/test_pii_reset.py (or test_dlt_sync_community.py) syncs an Incremental Community table, calls `reset_table`, and asserts the next run's fake connector received no `--state` and the table holds only that run's rows
- Heavy, pii, variant and sample behaviour hold for Incremental rows; wiring stays small — A test asserts `heavy_facts` for an Incremental Community table returns not_judged and the Step result has no heavy note

**Done when** — An Incremental Community table syncs with a saved Connector Bookmark (replace first, merge by key after) that is committed with the load and cleared by reloads, proven by unit tests with the fake connector. — and every check under *How to verify* passes its bar.

**Depends on** — Allow Incremental mode on Community tables, Add incremental reads with saved connector state

**Guards**
- g1: every new branch in community_feed.py, community_bookmark.py and the dlt_sync wiring is unit-covered, including the preflight refusals and the replay case
- g9: no pragma: no cover
- g10: tests that need Postgres keep using ADOPS_TEST_POSTGRES_DSN and fail, never skip, when it is missing
- g8: dlt state access stays in infrastructure; no domain or application module imports dlt
- g7: ruff check passes

**Rollback** — Revert the feed, bookmark module and wiring; a table synced Incrementally on a dev Warehouse keeps a harmless extra key in its dlt resource state that a reload or a Full Refresh replace clears.

<details><summary>Reference — full rubric</summary>

**preflight-refuses-mismatched-catalog** (min 8) — For an Incremental Community table, preflight raises SyncFailedError with fixed text naming Pipeline, Step and table when the stream lacks `incremental` in `supported_sync_modes`, when a source-defined primary key differs from the YAML key, or when a source-defined/default cursor differs from the YAML `cursor:` after dlt name normalization; it never silently reads as Full Refresh. 10 = each refusal and each accept case (camelCase cursor normalizing to the YAML name, stream with no default cursor, table missing from the catalog left to `source_tables_exist`) is tested; 8 = the three refusals tested; below 7 = any mismatch falls back or crashes.

Pass:
- tests/unit/infrastructure/test_community_feed.py has one test per refusal (no incremental mode, key mismatch, cursor mismatch), each asserting the message starts with `Pipeline <p>, Step <s>, table <t>:` and holds no catalog values beyond names
- A test with catalog cursor `["updatedAt"]` and YAML `cursor: updated_at` is accepted
- A test where the stream declares `source_defined_cursor: false` and no `default_cursor_field` accepts the YAML cursor
- A test with an Incremental table not in the catalog does not raise KeyError and still returns the not-in-catalog Source facts
- Full Refresh tables in the same Step are not checked for incremental support

Fails:
- Comparing the YAML key `id` to `source_defined_primary_key` `[["id"]]` without unwrapping, so every keyed stream is refused
- Refusing streams that have no default cursor although Airbyte lets the user pick one
- Looking up `streams[table.name]` for the incremental check before the not-in-catalog branch, so a missing stream crashes preflight

**replace-first-merge-after-no-duplicates** (min 8) — With no saved bookmark the resource uses `write_disposition="replace"`; with one it uses `merge` with `primary_key` set to the normalized YAML key, following the Mongo `FedTable._disposition` precedent. A second run that rereads boundary rows and an updated row leaves one row per key with the new values. 10 = tests cover first run, second run with overlap and an update, and a table that already exists but has no bookmark (mode switched from Full Refresh) which must replace; 8 = first and second run covered; below 7 = duplicates possible.

Pass:
- tests/unit/infrastructure/test_dlt_sync_community.py runs an Incremental Community table twice with the fake connector re-emitting a boundary row and an updated row, and asserts `count(*) == count(distinct id)` and the updated value in the Warehouse
- A test asserts the first run sent no `--state` to the fake connector and the second sent the bookmark saved by the first
- A test switches a loaded Full Refresh table to Incremental and asserts the first Incremental run replaces (no stale rows left)
- The merge key passed to dlt is the normalized YAML primary key, asserted for a key spelled `ID` or `customerId`

Fails:
- Choosing merge when the Warehouse table exists instead of when a bookmark exists, so the first Incremental run after a Full Refresh merges a partial read into old rows
- Wrapping the resource in `dlt.sources.incremental` with dlt's own boundary dedup, which drops re-read boundary rows after they were counted
- Using `append`, so every boundary re-read duplicates a row

**bookmark-moves-only-with-its-load** (min 8) — The last STATE of the stream is written to `dlt.current.resource_state(<table>)` only after the stream ends, so a mid-stream failure commits no new bookmark; the saved bookmark is read after `_finish_pending_load` has replayed or aborted an earlier package, and after `sync_destination()`, so a lost local folder restores it from the Warehouse. 10 = killed-load replay, mid-stream connector crash and deleted-local-folder cases each have a test asserting the `--state` the next run sent; 8 = two of the three; below 7 = the bookmark can move ahead of its rows.

Pass:
- A test kills (or simulates killing) the load after extract, runs again, and asserts the replayed package's rows are present and the bookmark sent on the following run equals the one saved with that package
- A test makes the fake connector crash after emitting records and one STATE, and asserts the next run sends the previous bookmark, not the new one
- A test deletes the local dlt pipelines folder between runs and asserts the next run sends the saved bookmark (not a first-run read with no `--state`)
- The bookmark is read after `_load_stream` settles pending loads (`aborted = _finish_pending_load(pipeline, pii.marker)` runs first), or an equivalent ordering is proven by the replay test

Fails:
- Reading the bookmark in `_community_read`, which runs before `_load_stream` finishes the pending package, so the run sends the older bookmark and rereads rows the replay already loaded
- Writing resource state on every STATE message inside the generator, so a connector crash after a STATE commits a bookmark past rows that failed to load
- Reading `pipeline.state` without `sync_destination()`, so deleting `.adops/` makes the next run reread everything

**reloads-clear-the-bookmark** (min 8) — The bookmark lives in the resource state of the table's own resource name, so `reset_table` (pii change and key-retype reloads) and the Warehouse Switch move-aside clear it and the next run sends no `--state` and replaces the table. 10 = both reload paths tested end to end asserting no `--state` and replace; 8 = reset_table tested; below 7 = a reload keeps an old bookmark.

Pass:
- A test in tests/unit/infrastructure/test_pii_reset.py (or test_dlt_sync_community.py) syncs an Incremental Community table, calls `reset_table`, and asserts the next run's fake connector received no `--state` and the table holds only that run's rows
- A test for the Warehouse Switch move-aside asserts the same
- The bookmark key is under `sources[*].resources[<table name>]`, the path `pipeline_drop(pipeline, resources=[table])` resets

Fails:
- Saving the bookmark in source-level or pipeline-level state (`dlt.current.source_state()`), which `pipeline_drop(..., resources=[table])` does not reset, so a pii reload merges a partial read into an empty table
- Naming the resource differently from the table, so the drop finds no resource state to reset

**existing-community-guarantees-carry-over** (min 7) — Incremental Community tables still get `HeavyFacts(not_judged=True)` and no heavy note, the h50 pii drop/hash/redact, variant columns and Sampled PII apply to merged rows, and dlt state access stays in infrastructure with dlt_sync.py changed only for wiring. 10 = each carry-over has an Incremental test and dlt_sync.py's diff is about 20 lines; 8 = heavy and pii tested; below 7 = a carry-over broken.

Pass:
- A test asserts `heavy_facts` for an Incremental Community table returns not_judged and the Step result has no heavy note
- A test with `pii: {email: hash}` on an Incremental Community table asserts the merged second-run rows hold hashed emails
- A test asserts a retyped non-key column on a second Incremental run lands in a `__v_` variant column
- `git diff --stat src/adops/infrastructure/dlt_sync.py` shows a small wiring change; `uv run pytest tests/unit/application/test_application_purity.py` passes
- A test asserts Sampled PII on an Incremental Community run counts only the rows read in that run
- A test asserts a row-count drop on an Incremental Community table does not halt the run (h33 rule)

Fails:
- Building the merge resource through a new path that skips `apply_row`, so merged rows carry raw PII
- Moving bookmark logic into dlt_sync.py so it grows by a hundred lines and duplicates the feed's read

Healer hint: The likeliest real defect is ordering: the bookmark is read before the pending package is settled or written before the stream ends; read it inside `_load_stream` after `_finish_pending_load` and write resource state only after the last record.

</details>

### Phase 4 — Add backfill rewind for Community Connector Bookmarks

Technical ID: `community-bookmark-backfill` · Backfill (rewinding an Incremental table) · cross-cutting · small blast radius

**Goal** — `adops backfill <pipeline> <table> --from <date>` on a Community table rewrites the Connector Bookmark only when it is a single date or datetime value, then rereads from that point and merges by key; every other bookmark shape is refused before anything is read.

**Why** — Backfill rereads a table from a past date. For a Community table the only position is the connector's own bookmark, and each connector shapes it differently, so the user chose to rewrite it only in the one shape adops can understand safely (one date or datetime value) and to refuse everything else with a clear reason. This is one small slice across layers: a pure shape rule, the state rewrite and a few lines of wiring.

**Changes**
- Add a framework-free domain function that takes a stream state (plain dict) and a start datetime and returns the rewritten state when it has exactly one key whose value is an ISO date or datetime (keep date-only versus datetime, the original format and the offset), or a refusal reason for: a number, more than one key, a nested value, an unparseable string
- In community_bookmark.py, before any read, raise `SyncFailedError` reusing the Mongo wording when the table was never synced Incrementally or has no bookmark, and refuse GLOBAL and LEGACY bookmarks; otherwise apply the domain rewrite and write it back with `pipeline.managed_state()` after `sync_destination()`, as `_save_cursor` does
- Rely on the existing shared path for `is_backfill` on the Load Record, the volume_anomaly skip and the NOT_JUDGED heavy verdict; add a test that a Community backfill gets no heavy note and is marked is_backfill
- Add unit tests for every refusal shape using the fake connector's number, multi-key, nested, GLOBAL, LEGACY and no-state outputs, and assert nothing is reread when refused
- Pass the backfill start (CursorRewind) from _sync_community through CommunityFeed.read to the bookmark rewrite; today it stops in dlt_sync.py

**Files / areas**
- src/adops/domain/connector_bookmark.py (new, pure rule)
- `src/adops/infrastructure/community_bookmark.py`
- `src/adops/infrastructure/community_feed.py`
- src/adops/infrastructure/dlt_sync.py (pass self._rewind_for(table) only)
- `tests/unit/domain/test_connector_bookmark.py`
- `tests/unit/infrastructure/test_dlt_sync_community.py`
- `tests/unit/interface/test_backfill_command.py`

**How to verify**
- The rewrite keeps the bookmark's exact date or datetime format — tests/unit/domain/test_connector_bookmark.py asserts `{"updated_at": "2024-05-01"}` rewinds to a date-only string
- Every other bookmark shape is refused before any read or state write — The never-synced refusal text contains "it has never been synced Incrementally, " and "so run it once before a backfill", as the Mongo/SQL path does
- The rewound bookmark is the one the connector receives, for the named table only — A test asserts the fake connector's recorded `--state` holds the rewound date string
- A Community backfill is a normal backfill: allowed by the command, marked, unchecked — tests/unit/interface/test_backfill_command.py has a case with an airbyte Source table in `mode: incremental` that is not refused, while a Full Refresh Community table still gets "only an incremental table can be backfilled"
- Pure shape rule in domain; dlt and errors in infrastructure — `grep -n "^import\|^from" src/adops/domain/connector_bookmark.py` shows only standard-library imports (datetime, re, typing)

**Done when** — A Community backfill rewinds a single date/datetime bookmark and rereads from it, and refuses every other bookmark shape before reading, proven by unit tests. — and every check under *How to verify* passes its bar.

**Depends on** — Add Incremental Sync for Community tables

**Guards**
- g8: connector_bookmark.py in domain imports only the standard library (datetime), no dlt or json-schema library; test_application_purity keeps passing
- g1: each refusal branch and both date and datetime rewrites are unit-covered
- g9: no pragma: no cover
- g7: ruff check passes
- g10: tests here need no DSN or keep failing (never skipping) when it is missing

<details><summary>Reference — full rubric</summary>

**shape-rule-keeps-the-format** (min 8) — The domain function rewrites a one-key bookmark whose value is an ISO date or datetime to the backfill start in the same textual form: date-only stays `YYYY-MM-DD`, a datetime keeps its separator, `Z` versus `+00:00`, its offset and its fractional-second precision; the start is converted to the original value's offset first. 10 = a table of examples covers each of those forms plus a naive datetime; 8 = date, Z datetime and offset datetime covered; below 7 = the format changes.

Pass:
- tests/unit/domain/test_connector_bookmark.py asserts `{"updated_at": "2024-05-01"}` rewinds to a date-only string
- It asserts a `...T10:00:00Z` value rewinds to a `Z` string with no `+00:00`, and a `+02:00` value keeps `+02:00` with the start converted to that offset
- It asserts a value with milliseconds keeps millisecond precision and one without keeps none
- The key name and any value type other than the rewritten one are unchanged in the returned state

Fails:
- Formatting with `datetime.isoformat()`, turning `2024-05-01T00:00:00Z` into `2024-05-01T00:00:00+00:00`, which a manifest `datetime_format` of `%Y-%m-%dT%H:%M:%SZ` cannot parse
- Writing the start in UTC while the original carried `+02:00`, so the connector reads from two hours off

**every-other-shape-refused-before-reading** (min 8) — A number, a boolean, more than one key, an empty dict, a nested value, an unparseable string, a GLOBAL or LEGACY bookmark, and a table never synced Incrementally all raise SyncFailedError before the connector is started and before saved state changes; the never-synced case reuses the Mongo wording. 10 = each shape tested with the fake connector's matching output, each asserting the connector recorded no read and the saved bookmark is unchanged; 8 = each shape refused with no read asserted; below 7 = any shape falls back to a full reread.

Pass:
- The never-synced refusal text contains "it has never been synced Incrementally, " and "so run it once before a backfill", as the Mongo/SQL path does
- For each of number, multi-key, nested, GLOBAL, LEGACY and no-state, a test in tests/unit/infrastructure/test_dlt_sync_community.py asserts SyncFailedError, that the fake connector recorded no `read` call, and that the bookmark in pipeline state is unchanged
- Domain tests assert `True` and `1700000000` (number) and `"1700000000"` (numeric text) are refused, not read as dates
- Each refusal message names Pipeline, Step and table and why the shape cannot be rewound, with no bookmark values in it

Fails:
- Writing the rewound state with `managed_state()` and only then validating, so a refused backfill still moved the bookmark
- Treating `True` as a number-like value that passes, because bool is a subclass of int
- Dropping the bookmark on an unknown shape so the 'backfill' becomes a full reread

**rewind-survives-the-run-and-reaches-the-connector** (min 8) — The rewrite is saved with `pipeline.managed_state()` after `sync_destination()` (as `_save_cursor` does), so the Warehouse restore inside `pipeline.run` keeps it; the connector receives the rewound value via `--state`, rows merge by key, and after the run the bookmark advances to the connector's newest STATE. Only the table named by the backfill is rewound. 10 = all asserted including a second Incremental table in the same Step keeping its bookmark; 8 = rewound `--state` and merge asserted; below 7 = rewind lost or applied to other tables.

Pass:
- A test asserts the fake connector's recorded `--state` holds the rewound date string
- A test asserts no duplicate keys after the backfill and that the bookmark after the run equals the connector's last emitted STATE
- A test with two Incremental Community tables in one Step asserts only the named one was sent a rewound bookmark
- dlt_sync.py passes `self._rewind_for(table)` into the Community read; `grep -n "_rewind_for" src/adops/infrastructure/dlt_sync.py` shows the new call

Fails:
- Rewriting `pipeline.state` without `sync_destination()` first, so the newer Warehouse state restored in `pipeline.run` overwrites the rewind
- Applying the rewind to every table of the Step because `_sync_community` ignores `rewind.table`

**backfill-shared-path-and-command** (min 7) — `adops backfill` accepts an Incremental Community table (the command only refuses non-incremental tables), the Load Record is `is_backfill`, volume_anomaly is skipped for that table and no heavy note appears, because Community stays NOT_JUDGED. 10 = command, Load Record, volume skip and heavy note each asserted; 8 = command and is_backfill asserted; below 7 = Community backfill blocked or judged heavy.

Pass:
- tests/unit/interface/test_backfill_command.py has a case with an airbyte Source table in `mode: incremental` that is not refused, while a Full Refresh Community table still gets "only an incremental table can be backfilled"
- A test asserts the Load Record of the backfilled Community table has `is_backfill` true and no heavy note
- A test asserts volume_anomaly gives no result for the backfilled table

Fails:
- Adding a Community-specific branch to the backfill command that bypasses the shared run path, so the Load Record is not marked is_backfill
- Calling the SQL heavy_facts path for a rewound Community table because a rewind is present

**domain-rule-returns-reason-infrastructure-raises** (min 7) — src/adops/domain/connector_bookmark.py imports only the standard library, takes a plain dict and a datetime, and returns either the rewritten dict or a refusal reason; infrastructure turns the reason into SyncFailedError with the Pipeline/Step/table prefix and does the dlt state work. 10 = domain module stdlib-only, no exception types from application/infrastructure, and the function never mutates its input; 8 = layering right; below 7 = dlt or SyncFailedError in the domain.

Pass:
- `grep -n "^import\|^from" src/adops/domain/connector_bookmark.py` shows only standard-library imports (datetime, re, typing)
- `uv run pytest tests/unit/application/test_application_purity.py` passes
- A domain test asserts the input dict is unchanged after a rewrite

Fails:
- Importing `SyncFailedError` from adops.application.run_pipeline into the domain module so it can raise directly
- Mutating the caller's state dict in place, so a refused later check leaves a half-rewritten bookmark in memory

Healer hint: Expect format drift (isoformat turning Z into +00:00) and refusals that run after the state write; format from the original string's own pattern and validate before calling `managed_state()`.

</details>

### Phase 5 — Test Community Incremental on real connectors

Technical ID: `community-incremental-connector-proof` · Community Source connector proof and documentation · cross-cutting · medium blast radius

**Goal** — The connector-community CI job proves Incremental and backfill against real source-faker 7.2.4 and the airbyte-cdk 7.51.0 YAML-manifest connector.

**Why** — The unit fake connector cannot show that real connectors accept the passed state and honour a rewound date, so the real connectors must prove it in CI.

**Changes**
- Extend the test manifest: add `updated_at` to the customers schema and data, and an `incremental_sync` DatetimeBasedCursor on `updated_at` with an ISO `datetime_format`, a start date from config and a request parameter (for example `updated_since`); make the test HTTP server filter by it and let a test add or update a customer between runs
- Add manifest cases: first run replaces, a second run reads only the new and changed rows and merges them in place, deleting the local dlt folder still runs incrementally, a pii reload clears the bookmark and the next run replaces, and `adops backfill --from <date>` rereads exactly the rows after that date (assert the reread rows, not just success)
- Add faker cases (count 25, reuse the session installs): Incremental plumbing with no duplicate rows on a second run, and backfill refused because faker's bookmark has several keys
- Keep the job inside its 15-minute limit (about 11 minutes of headroom today) by reusing installs and keeping row counts small
- Resolve or annotate the h37 pending-load blocker in blockers.md with the replay test from the Incremental Sync phase
- In the manifest backfill case, assert the exact rows reread after --from and that the rewritten bookmark string matches the manifest datetime_format exactly

**Files / areas**
- `tests/connectors/community/manifest.yaml`
- `tests/connectors/community/http_server.py`
- `tests/connectors/test_community_sources.py`
- docs/roadmaps/agentic-dataops/blockers.md (annotate the h37 pending-load question with the replay test)

**How to verify**
- The manifest connector proves it read only new and changed rows — tests/connectors/community/manifest.yaml has an `incremental_sync` of type DatetimeBasedCursor on `updated_at` with a `datetime_format` and a request parameter the HTTP server filters on
- Backfill rereads exactly the rows after --from, and faker is refused — A test asserts the set of ids the HTTP server returned during the backfill equals the ids with `updated_at` >= the --from date
- The connector-community job stays well inside 15 minutes and other jobs are untouched — New tests use the existing session-scoped install fixtures; `grep -n "scope=" tests/connectors/test_community_sources.py` shows no new function-scoped install

**Done when** — The connector-community suite passes with real-connector Incremental and backfill cases. — and every check under *How to verify* passes its bar.

**Depends on** — Add Incremental Sync for Community tables, Add backfill rewind for Community Connector Bookmarks

**Guards**
- g3: new cases run under `uv run pytest tests/connectors -k community`, reuse the session installs and keep counts small to stay under timeout-minutes 15
- g4: no MySQL/SQL Server/Mongo connector file changes; those jobs must still pass
- g10: the connector fixtures fail, never skip, when a requirement is missing
- g2: ADR, GLOSSARY, blockers and SKILL.md text names no hostnames, paths or machine identifiers; the identifier guard runs at commit
- g1: no src change here; unit coverage stays at 100%

<details><summary>Reference — full rubric</summary>

**manifest-proves-only-new-rows-are-read** (min 8) — Against the real airbyte-cdk 7.51.0 manifest and the test HTTP server, a second Incremental run is shown to request and read only rows after the bookmark (not just to end with the right total), updates a changed row in place, still runs incrementally after the local dlt folder is deleted, and replaces after a pii reload. 10 = the server's request log or the Load Record's records-read count proves the narrow read in each case; 8 = narrow read proven for the plain second run; below 7 = only end totals asserted.

Pass:
- tests/connectors/community/manifest.yaml has an `incremental_sync` of type DatetimeBasedCursor on `updated_at` with a `datetime_format` and a request parameter the HTTP server filters on
- A test in tests/connectors/test_community_sources.py asserts the second run read exactly the added and updated rows (by the server's received `updated_since` value or the records-read count), and the Warehouse has one row per id with the updated value
- The deleted-local-folder case asserts the run after deletion also read only the new rows
- The pii-reload case asserts the run after the reload read every row and the table holds no rows from before
- `uv run pytest tests/connectors -k community` passes

Fails:
- Asserting only that the Warehouse holds N distinct rows after the second run, which a full reread plus merge would also produce, so a connector ignoring `--state` passes
- The HTTP server ignoring `updated_since`, so the manifest connector always returns every row and the test cannot tell

**real-backfill-rereads-exactly-from-the-date** (min 8) — On the manifest connector `adops backfill --from <date>` rereads exactly the rows whose `updated_at` is at or after that date, and the bookmark it sends matches the manifest `datetime_format` exactly; on source-faker 7.2.4 the backfill is refused before reading because its bookmark has several keys. 10 = the reread id set and the exact bookmark string are asserted, and faker's refusal asserts no rows reread; 8 = reread set and faker refusal asserted; below 7 = success-only assertions.

Pass:
- A test asserts the set of ids the HTTP server returned during the backfill equals the ids with `updated_at` >= the --from date
- A test asserts the rewound bookmark string sent to the connector matches the manifest's `datetime_format` (for example it ends in `Z` if the format does)
- A faker test runs Incremental twice with count 25 and asserts no duplicate ids, then asserts `adops backfill` fails with a message naming the bookmark shape and that the Load Record count did not change

Fails:
- Asserting the backfill exit code is 0 without checking which rows were reread
- Choosing a --from date before every row, so a backfill that rereads everything passes

**suite-stays-inside-its-ci-limit** (min 7) — The new cases reuse the session-scoped connector installs and small row counts so the `connector-community` job keeps clear headroom under its `timeout-minutes: 15`, and no MySQL, SQL Server or Mongo connector file changes. 10 = the PR's connector-community job time is recorded and under about 8 minutes with no new install fixture; 8 = under the limit with reuse; below 7 = new per-test installs or a job near the limit.

Pass:
- New tests use the existing session-scoped install fixtures; `grep -n "scope=" tests/connectors/test_community_sources.py` shows no new function-scoped install
- The connector-community CI job on the PR (or `time uv run pytest tests/connectors -k community` locally) finishes in under about 8 minutes
- `git diff --stat` shows no change to tests/connectors files for mysql, mssql or mongodb

Fails:
- A new fixture that installs source-faker per test, adding about a minute per case and pushing the job toward its 15-minute limit
- Raising faker's count to hundreds of rows to make an incremental difference visible

Healer hint: The weak spot is tests that only check end totals, which a connector ignoring --state also passes; make the HTTP server record the updated_since it received and assert on that and on the reread id set.

</details>

### Phase 6 — Document Community Incremental in ADRs, glossary, Skills

Technical ID: `document-community-incremental` · Community Source documentation · cross-cutting · small blast radius

**Goal** — ADR-0024, ADR-0018, GLOSSARY and both demo and plain copies of the adops-build and adops-breaking-change Skills describe Community Incremental, the Connector Bookmark and the backfill limits.

**Why** — Users and their Assistant learn the rules from the ADRs, the glossary and the Skills shipped in each new project, which still say Community tables are Full Refresh only.

**Changes**
- Amend ADR-0024 (Incremental now allowed, Connector Bookmark, first-run replace then merge, backfill shape rule and refusals) and ADR-0018 (record the user decision that Community Incremental runs, backfills and reloads stay NOT_JUDGED, so they need no heavy: approval); update the GLOSSARY Community Source entry and add Connector Bookmark; update both demo and plain copies of the two Skills
- Write the GLOSSARY Connector Bookmark entry and the Community Source update in plain words, with no hostnames or paths

**Files / areas**
- `docs/adr/0024-community-sources-run-as-separate-connector-programs.md`
- `docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md`
- `GLOSSARY.md`
- src/adops/templates/demo/.claude/skills/adops-build/SKILL.md, adops-breaking-change/SKILL.md and the same two files under src/adops/templates/plain/.claude/skills/

**How to verify**
- ADRs, GLOSSARY and both Skill copies describe Community Incremental and its backfill limits — `grep -n "Full Refresh only" GLOSSARY.md docs/adr/0024-community-sources-run-as-separate-connector-programs.md` returns nothing about Community Sources
- The user's decisions for this round are stated in the ADRs — ADR-0024 names the Connector Bookmark and says reloads (pii change, key retype, Warehouse Switch) clear it
- Docs commit cleanly and Skills still ship — `uv run python scripts/identifier_guard.py` passes on the changed files

**Done when** — ADR-0024, ADR-0018, GLOSSARY and both copies of the two Skills describe Community Incremental and its backfill limits. — and every check under *How to verify* passes its bar.

**Depends on** — Test Community Incremental on real connectors

**Guards**
- g2: ADR, GLOSSARY and SKILL.md text names no hostnames, paths or machine identifiers; the identifier guard runs at commit
- g6: only existing SKILL.md files are edited, in both demo and plain copies, so the wheel still contains all six
- g9: text-only change under src/adops/templates; no code, no pragma

<details><summary>Reference — full rubric</summary>

**user-docs-and-both-skill-copies-agree** (min 7) — The user-facing text no longer says Community tables are Full Refresh only; it describes Connector Bookmark, replace-then-merge, the single date/datetime backfill rule with its refusals, and that Community Incremental runs, backfills and reloads stay NOT_JUDGED; the demo and plain copies of each changed SKILL.md carry the same change. 10 = every place is updated and the two copies are identical in the changed sections; 8 = all places updated; below 7 = a stale Full Refresh only claim remains or one Skill copy lags.

Pass:
- `grep -n "Full Refresh only" GLOSSARY.md docs/adr/0024-community-sources-run-as-separate-connector-programs.md` returns nothing about Community Sources
- ADR-0024's "How a Sync reads" paragraph no longer says each table is read as a Full Refresh and replaced without qualification
- GLOSSARY.md has a **Connector Bookmark** entry and the Community Source entry mentions Incremental
- `diff src/adops/templates/demo/.claude/skills/adops-build/SKILL.md src/adops/templates/plain/.claude/skills/adops-build/SKILL.md` (and the same for adops-breaking-change) shows no new differences
- ADR-0018 states Community Incremental runs, backfills and reloads need no heavy: approval

Fails:
- Updating the demo Skill and forgetting the plain copy
- Writing that backfill works for every Community table, when faker-style multi-key bookmarks are refused

**decisions-stated-where-users-read** (min 8) — ADR-0024 states that the connector's own state is the only Incremental position (no adops cursor filter), that the first run replaces and later runs merge by key, and that backfill refuses every bookmark that is not one date/datetime value; ADR-0018 states Community Incremental runs, backfills and reloads stay unjudged for heavy reads and why. 10 = each decision stated with its reason; 8 = all stated; below 7 = one missing or contradicted.

Pass:
- ADR-0024 names the Connector Bookmark and says reloads (pii change, key retype, Warehouse Switch) clear it
- ADR-0024 lists the refused bookmark shapes (number, several keys, nested, GLOBAL, LEGACY, never synced)
- ADR-0018 says Community tables have no Source statistics, so Incremental runs, backfills and reloads need no heavy: approval
- No ADR text still says Community tables reject `mode: incremental`

Fails:
- Writing in ADR-0024 that backfill works on every Community table
- Leaving ADR-0018's old reason ('every run already reads the whole stream') as the only reason Community is not judged

**docs-pass-the-repo-guards** (min 8) — The changed Markdown passes the identifier guard and the wheel still contains every template Skill. 10 = both commands run and pass; 8 = guard passes, wheel check by CI; below 7 = a guard fails.

Pass:
- `uv run python scripts/identifier_guard.py` passes on the changed files
- `uv build --wheel` then `unzip -l dist/*.whl | grep -c SKILL.md` still lists all six adops-* SKILL.md files
- `uv run pytest tests/unit` still passes (template tests unchanged or updated)

Fails:
- Quoting a local path or hostname from a test run into the GLOSSARY example
- Renaming a SKILL.md file so the wheel check misses it

Healer hint: The likeliest miss is the plain Skill copy lagging the demo copy, or an ADR still saying backfill works on any Community table.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| needs: airbyte_connector.read can run incremental with state | missing. ConnectorProgram.read(stream) at airbyte_connector.py:301-316 always builds a one-stream configured catalog with sync_mode 'full_refresh' and destination_sync_mode 'overwrite' (lines 303-311). It takes no state argument. _call (342-359) writes only config.json and catalog.json as 0600 private files in a mkdtemp folder (_private_folder 389-395, _private_file 398-402) and never passes --state. _record_data (375-380) passes on only RECORD messages for the named stream, so STATE messages are dropped. TRACE ERROR messages raise (_is_trace_error 383-386). | src/adops/infrastructure/airbyte_connector.py | Phase work: add a mode/state parameter to read, write state.json through the existing _private_file helper (this already meets the 'private temp file like config.json' risk), add a --state argv, and pass back STATE messages for the stream (type STREAM, stream_descriptor.name == stream name) next to RECORDs, for example as a tagged union or a callback. --state takes a JSON list of AirbyteStateMessage. Wrapping a saved stream_state into {type:STREAM, stream:{stream_descriptor:{name, namespace?}, stream_state}} belongs here. The file is 402 lines, so it has room. |
| needs: CountedRead builds a merge resource with primary key and bookmark state | missing. CountedRead.resource (community_feed.py:112-141) returns dlt.resource(self._read(...), name=table, table_name=table, columns=hints, write_disposition='replace', max_table_nesting=0). It sets no primary_key hint, even though CountedRead keeps a normalized self._primary_key (line 108) and uses it only for variants and sampling. _read (143-156) iterates self._program.read(stream) and counts records. CommunityFeed.read (223-230) builds a CountedRead from the stream cached by preflight in self._catalogs[step.name] (line 215). | src/adops/infrastructure/community_feed.py | Put the Connector Bookmark logic here, which keeps dlt_sync.py from growing: a disposition of merge plus primary_key=self._primary_key when a bookmark exists, and replace when none exists, plus reading and writing dlt resource state inside _read. Because the resource is built from a generator object, call dlt.current.resource_state(table_name) with the explicit name (dlt 1.32 resolves the name from a contextvar pipe_context; dlt/extract/state.py:77,194-202), or read the state from pipeline.state before the run and write it as Mongo/SQL _save_cursor does. Write the bookmark only after the stream finishes, so a mid-stream failure, which makes extract fail, commits nothing. The file is 238 lines. |
| precedent: first Incremental run uses replace, later runs merge | present for Mongo but not for SQL. MongoFeed FedTable._disposition (mongo_feed.py:289-299) returns replace when there is no cursor, merge with primary_key '_id' plus incremental only when self.merge is set, and replace plus incremental otherwise. merge is set as 'after is not None', meaning a saved cursor exists (mongo_feed.py:124). SQL _disposition (dlt_sync.py:975-981) always returns merge plus dlt.sources.incremental for INCREMENTAL, including the first run. | src/adops/infrastructure/mongo_feed.py | Follow the Mongo pattern for Community, so merge is used only when a bookmark exists. Do not copy SQL _disposition. The plan should name the Mongo precedent explicitly. |
| needs: DltSync Community sync path aware of Incremental and rewind | present but Full Refresh only. _sync_community (dlt_sync.py:521-543) loops over tables, gets a CountedRead through _guarded(self._community_read) and calls _load_stream (670-685). _load_stream runs _finish_pending_load, takes _loaded_types and before-measure, then _save_marker, _run(read.resource(...)), _remove_loaded_packages and after-measure, passing read.records as source_rows. Nothing in it looks at table.mode or self._rewind_for(table) (563-566). heavy_facts returns HeavyFacts(not_judged=True) for a ResolvedCommunitySource before any saved-cursor lookup (268-269). The Community preflight (308-311) only calls feed.preflight. dlt_sync.py is 1,177 lines. | src/adops/infrastructure/dlt_sync.py | Keep the dlt_sync.py change small: pass the rewind (self._rewind_for(table)) and the pipeline or state into the feed or CountedRead, and keep the bookmark rewrite in a new community module, for example community_bookmark.py next to mongo_cursor.py. _finish_pending_load already runs before the resource is consumed, because the generator is lazy, so an aborted package restores the state before the bookmark is read. The never-synced or bad-shape backfill refusal must be raised before any read. Mongo does this in _preflight_collection (474-478) with SyncFailedError, which _guarded re-raises as-is (573-574). |
| precedent: SQL/Mongo cursor storage and rewind | present. saved_cursor (mongo_cursor.py:20-32) calls pipeline.sync_destination(), which restores the Warehouse copy, then reads state['sources'][*]['resources'][table]['incremental'][cursor]['last_value']. _save_cursor (dlt_sync.py:906-920) runs sync_destination and then rewrites last_value, start_value and unique_hashes inside pipeline.managed_state(), so the newer state version wins over the restore inside pipeline.run. rewind_start (mongo_cursor.py:40-54) maps a CursorKind to a start value or raises SyncFailedError '...is not a date or ObjectId, so it cannot be backfilled from a date'. _cursor_start (dlt_sync.py:923-933) is the SQL version. | src/adops/infrastructure/mongo_cursor.py | The Community bookmark rewind should use the same managed_state rewrite: find sources[*].resources[table][<bookmark key>], check that stream_state is a dict with exactly one key whose value parses as an ISO date or datetime, write the value back in the same format (date-only versus datetime, keeping the offset), and refuse every other shape with a SyncFailedError naming Pipeline/Step/table. Place it next to the existing cursor helpers in infrastructure. Classifying a bookmark shape as single date/datetime, number, multi-key or nested could be a framework-free domain function (see guard g8). |
| needs: refusal of a never-synced backfill | present for Mongo only. Mongo refuses at preflight with 'it has never been synced Incrementally, so run it once before a backfill' (dlt_sync.py:474-478). SQL does not refuse: _save_cursor silently does nothing when no state exists (918-920), so a SQL backfill on a never-synced table reads everything. | src/adops/infrastructure/dlt_sync.py | The Community never-synced and no-state refusal should reuse the Mongo wording and timing, raised in preflight or before the read, so that nothing is reread. |
| needs: validate accepts Incremental on Community tables | present as a refusal that must be lifted. _community_table_problems (pipeline.py:341-361) refuses mode incremental and any cursor with FULL_REFRESH_ONLY = 'Community Sources sync Full Refresh only' (line 121). It also refuses heavy:, the document settings, pii pin keys, and skipping cursor_field_present. It is called at pipeline.py:320. | src/adops/domain/pipeline.py | Remove the mode/cursor refusals but keep heavy: and the document settings refused. Decide on the skip_checks cursor_field_present refusal. Tests that assert the FULL_REFRESH_ONLY messages must be updated. ADR-0024 line 32 lists these refusals and must be amended. |
| conflict: SyncTable requires cursor for every Incremental table | present. SyncTable._consistent_with_mode (pipeline.py:191-204) adds 'cursor: required for an incremental table' whenever mode is INCREMENTAL and cursor is None (194-195). The analysis assumes the cursor comes from the connector catalog with an optional YAML cursor. The INCREMENTAL built-in checks (checks.py:63-71) include NO_ROW_LOSS and CURSOR_NOT_BACKWARDS, and _measure_warehouse runs max(table.cursor) (dlt_sync.py:1089-1091), so cursor_not_backwards needs a column name. | src/adops/domain/pipeline.py | Decide explicitly. Option (a): require a YAML cursor on Community Incremental tables that names the loaded column (dlt-normalized, e.g. updated_at), check it at run preflight against the catalog cursor (source_defined_cursor/default_cursor_field), and keep using it for cursor_not_backwards and max(). Option (b): relax the generic validator for Community tables and give the cursor checks a different source. Option (a) is the smaller change. Also, with faker's always_updated rewrite, cursor_not_backwards stays monotonic. |
| needs: backfill CLI hook for Community | present and source-agnostic. backfill_command.py (82 lines) only checks that the table is INCREMENTAL in some SyncStep (_refuse_unless_incremental 60-74), builds SyncRewind(table, aware datetime), and calls run_one(rewind=...). The rewind reaches DltSync as CursorRewind. Load Record is_backfill and the volume_anomaly skip come from backfill_table (run_pipeline.py:701-706, 1225). read_kind_for returns ReadKind.BACKFILL (heavy_reads.py:68-69), and Community facts are not_judged, so the verdict is NOT_JUDGED and stays quiet (heavy_read.py:230-231, heavy_policy.py:28). | src/adops/interface/backfill_command.py | No CLI change is needed once validate accepts Community Incremental. The only Community-specific hook is in DltSync/CommunityFeed (bookmark rewrite or refusal). The is_backfill, volume_anomaly skip and NOT_JUDGED behaviour already work through the shared path. Add a test that proves a Community backfill gets no heavy note. |
| needs: pii/key-retype reload clears the bookmark | present by construction if the bookmark lives in resource state under the table's resource name. reset_table (pii_reset.py:17-33) aborts pending packages, runs sync_destination, then calls dlt pipeline_drop(pipeline, resources=[table]). That drops the table, its schema and that resource's state (the incremental cursor today), and the drop is saved in the Warehouse. drop_tables_for_reload (dlt_sync.py:413-424) calls it. _drop_for_reload (run_pipeline.py:654-665) runs it for pii and key-retype causes. _key_retypes applies only to a ResolvedCommunitySource (626-632). | src/adops/infrastructure/pii_reset.py | Store the bookmark under state['sources'][<source>]['resources'][<table>] (the resource name equals the table name in CountedRead), so pipeline_drop clears it with no new code. A unit or connector test must assert that the bookmark is gone after a reload and that the next run uses replace. |
| needs: Warehouse Switch move-aside clears the bookmark | present. ensure_warehouse_identity / _move_aside (dlt_state_folder.py:20-44,70-77) renames the whole .adops/dlt/<env> State Folder aside when the Warehouse identity changes. The fresh folder then restores only from the new Warehouse (restore_from_destination=True, dlt_sync.py:602-604), which holds no state. | src/adops/infrastructure/dlt_state_folder.py | No change is needed. A resource-state bookmark moves aside with the folder. A test can confirm it. |
| needs: bookmark restored from the Warehouse after .adops/ is lost | present. _warehouse_pipeline pins pipeline.config.restore_from_destination = True (dlt_sync.py:602-604). saved_cursor, _save_cursor, _loaded_types and reset_table all call pipeline.sync_destination(). dlt stores resource state in _dlt_pipeline_state together with the load package, so it is committed atomically with the data. _finish_pending_load's comment (841-846) says local state has already moved at extract time and abort_packages moves it back. Staging copies set restore_from_destination False (staging_load.py:136), but Community is never staged. | src/adops/infrastructure/dlt_sync.py | A resource-state bookmark gets the same atomicity and restore as the SQL/Mongo cursor. The bookmark must be written through dlt state, not a side file such as the PII marker file. Add a connector test that deletes .adops/dlt and checks that the second run still reads incrementally. |
| open blocker h37: pending-load replay for custom generator resources | unknown, still open. blockers.md:101 asks whether the h32 stale-load drop, the Pending Load replay and the unstamped move-aside work for a custom @dlt.resource generator, and has no resolution. The MongoFeed custom resource has shipped Incremental since h38 using the same _finish_pending_load, which is partial evidence that it works. | docs/roadmaps/agentic-dataops/blockers.md | Include a test where a killed load leaves a package, the next run replays it, and the bookmark only moves with the package. Cite the Mongo precedent. Resolve or annotate the h37 blocker in this horizon. |
| conflict: 'disputed' key-retype blocker | not disputed. The uncommitted diff to blockers.md (git status M) only rewords the h50 line. Both the old and new text end with 'resolved by horizon 52'. The h48 line 131 also says resolved by horizon 52. | docs/roadmaps/agentic-dataops/blockers.md | Treat the merge-plus-key-retype risk as settled by h52 (accepted retypes reload drop-first). Only an un-accepted retype under merge stays a real risk; it halts as a Breaking Change before the load. |
| needs: source-faker 7.2.4 supports incremental and emits usable state | present but with caveats (from the uv cache copy ~/.cache/uv/archive-v0/*/source_faker, METADATA Version 7.2.4, Requires airbyte-cdk>=7,<8). Products, Users and Purchases are all Stream+IncrementalMixin with primary_key 'id' and cursor_field 'updated_at' (streams.py:17-19,67-69,127-129). Users state is {seed, updated_at, loop_offset} and Products state is {seed, updated_at}, so both are multi-key. Faker ignores the cursor value. With always_updated true (the default, and the test config does not set it) it re-emits every row with a new updated_at=now on every run. With always_updated false and any 'updated_at' in state it emits nothing (streams.py:48-49,101-102). updated_at is schema {type:string, format:date-time}, which maps to timestamp. The test config is count 25, seed 7, parallelism 1 (test_community_sources.py:83-90). | tests/connectors/test_community_sources.py | Faker can prove Incremental plumbing: state is passed back, a second run adds no duplicate rows because merge by id updates them in place, and the bookmark is saved and restored. It cannot prove 'reads only new rows', because it re-reads everything. Its multi-key state is the natural refusal case for backfill ('not a single date/datetime value'). Proving only new rows and backfill rereads must use the manifest server. The phase-1 spike should still capture the real STATE envelope (STREAM versus LEGACY, sourceStats) faker emits under CDK 7.x. |
| needs: manifest test server supports a DatetimeBasedCursor | missing. manifest.yaml (customers stream, primary_key [id], CursorPagination, InlineSchemaLoader id/name/amount/address/note) has no incremental_sync and no updated_at field. http_server.py ShopApi serves 5 fixed CUSTOMERS by page and per_page and takes no date filter parameter. The airbyte-cdk 7.51.0 cache shows that declarative DatetimeBasedCursor runs as a ConcurrentCursor with CustomFormatConcurrentStreamStateConverter(is_sequential_state=True) (model_to_component_factory.py:1532-1535,1834-1837). convert_to_state_message then emits the sequential shape {<cursor_field>: <value in the manifest's datetime_format>} (abstract_stream_state_converter.py:33-51). | tests/connectors/community/manifest.yaml | Add updated_at to the schema and the CUSTOMERS data, plus incremental_sync: {type: DatetimeBasedCursor, cursor_field: updated_at, datetime_format (ISO, e.g. '%Y-%m-%dT%H:%M:%SZ'), start_datetime from config, start_time_option inject_into request_parameter (e.g. updated_since)}. Make http_server filter rows by that parameter and let a test add or update a customer between runs. That proves 'only new rows', in-place updates, and a backfill reread from a date with a single-key ISO state. Note that a manifest with an epoch datetime_format ('%s') would give a number-like value, which backfill must refuse. This edits a fixture under tests/connectors, which falls under guard g3. |
| guard g3: connector-community CI 15-minute limit | present. ci.yml:193-204 sets timeout-minutes 15 and runs 'uv run pytest tests/connectors -k community'. Recent runs took 2m50s (main run 50511381340, 16:30:42-16:33:32) and 3m36s (h52 run 50509185550). test_community_sources.py is 570 lines, and installs are built once per session (community_installs fixture). | .github/workflows/ci.yml | There is about 11 minutes of headroom. Adding about 6-10 more check+discover+read runs (first incremental, second run, reload, backfill, restore, refusal) is safe. Keep faker count small (25) and reuse the session installs. The plan does not need to split the job. |
| guard g8: domain/application stay framework-free | present. decisions h1 and tests/unit test_application_purity.py. HeavyFacts(not_judged), ReadKind and SyncRewind are already framework-free. | src/adops/domain/pipeline.py | Bookmark parsing, dlt state access and Airbyte message handling stay in infrastructure. If a pure 'bookmark shape' or 'rewind allowed?' rule is put in the domain, it must not import dlt or json-schema libs. |
| guard g1/g9: 100% line+branch coverage, no pragma | present. Unit tests for this area exist: tests/unit/infrastructure/test_airbyte_connector.py, test_community_feed.py, test_dlt_sync_community.py, test_pii_reset.py, test_dlt_sync_mongo_incremental.py, and tests/unit/interface/test_backfill_command.py. A fake connector that really runs as a subprocess (community_fakes.py and fake_connector.py, 112 lines) already emits a STATE message on read (fake_connector.py:78) and reads --catalog. | tests/unit/infrastructure/fake_connector.py | Extend fake_connector.py to read --state and emit STREAM/GLOBAL/LEGACY/number/multi-key states, so that every refusal branch and the state passing are unit-covered without a real connector. Every new branch needs a unit test. |
| guard g2/g6: identifier guard on docs and skills in the wheel | present. ADR-0024 (line 32 lists Incremental and cursor as refused), GLOSSARY.md (Community Source line 57, Connector Test Suite line 50) and the adops-* SKILL.md templates under src/adops/templates/{demo,plain}/.claude/skills/ must be updated. The pre-commit identifier guard blocks machine identifiers in .md and docs JSON. | docs/adr/0024-community-sources-run-as-separate-connector-programs.md | Doc phases must avoid hostnames and paths in the text, and both demo and plain SKILL.md copies must be edited. The analysis cites 'ADR-0017 (Cursor + Backfill)', but ADR-0017 is 'MongoDB is a Verified Source, flattened through dlt'. Backfill and cursor rules are in ADR-0013, 0017, 0018 and 0021 (grep 'backfill'). The plan should name the correct ADR to amend, most likely 0018 for heavy/backfill and 0024 for Community. |
| needs: Sync Step fingerprint changes when mode changes | present. current_fingerprints (run_pipeline.py:1290-1311) hash canonical_step_json(step) plus the Community Source JSON and the manifest bytes. A mode or cursor change in YAML changes the fingerprint, and the bookmark (dlt state) is not part of it. | src/adops/application/run_pipeline.py | A switch from Full Refresh to Incremental naturally reruns the Step. The first-run replace comes from 'no bookmark yet', not from the fingerprint. Editing the manifest (e.g. adding incremental_sync) also changes the fingerprint. |
| needs: preflight checks that discover allows incremental | missing. CommunityFeed.preflight (community_feed.py:201-221) caches the discovered streams and turns them into SourceFacts through stream_facts (73-81). It never reads supported_sync_modes, source_defined_primary_key, source_defined_cursor or default_cursor_field. SourceFacts has no field for them. | src/adops/infrastructure/community_feed.py | Add the run-preflight refusal (a stream with no 'incremental' in supported_sync_modes, or a catalog primary key that does not match the YAML key) inside CommunityFeed.preflight as a SyncFailedError with fixed text. Do not return a SourceFacts there, so the domain stays generic. It must not fall back to Full Refresh. |
| line counts | dlt_sync.py 1,177; community_feed.py 238; airbyte_connector.py 402; mongo_cursor.py 54; backfill_command.py 82; pii_reset.py 33; pipeline.py 421; run_pipeline.py 1,514; tests/connectors/test_community_sources.py 570. |  | Put the new logic in community_feed.py, airbyte_connector.py and a new small community bookmark module. dlt_sync.py should get at most about 20 lines of wiring (MAP #55 split candidate). |

## Repo guards this plan works under

| Id | Enforces | When | Where |
|---|---|---|---|
| g1 | Runs ruff check, the Identifier Guard, and pytest tests/unit with branch coverage at fail_under = 100 (needs ADOPS_TEST_POSTGRES_DSN). | on push / pull request | .github/workflows/ci.yml (job unit) + pyproject.toml [tool.coverage] |
| g2 | Blocks staged .md, docs/*.json and site text that contain machine identifiers or .env values. | pre-commit | .githooks/pre-commit -> scripts/identifier_guard.py (core.hooksPath=.githooks) |
| g3 | Real Community connector tests (source-faker 7.2.4, airbyte-cdk manifest against a local HTTP server) must pass within timeout-minutes 15. | on push / pull request | .github/workflows/ci.yml (job connector-community, lines 193-204) |
| g4 | MySQL/MariaDB, SQL Server and MongoDB connector tests must each pass within timeout-minutes 15. | on push / pull request | .github/workflows/ci.yml (connector-mysql, connector-mssql, connector-mongo) |
| g5 | Docker e2e tests must pass within timeout-minutes 30. | on push / pull request | .github/workflows/ci.yml (job e2e, 2-job matrix) |
| g6 | The wheel must contain every template file, including the six adops-* SKILL.md files. | on push / pull request | .github/workflows/ci.yml (unit step 'Project templates ship in the wheel') |
| g7 | Ruff rules E,F,W,I,B,UP with line-length 100. | on lint | pyproject.toml [tool.ruff] |
| g8 | domain/ and application/ import no framework (dlt, dagster, typer, os.environ). | always | decisions.md h1 (+ tests/unit test_application_purity.py) |
| g9 | No pragma: no cover; only 'if TYPE_CHECKING:' is excluded. | always | decisions.md h1 + pyproject.toml exclude_also |
| g10 | Postgres and connector fixtures fail, and never skip, when their DSN is missing. | on test run | decisions.md h5 |

## Out of Scope

- Heavy-read judging, heavy: approval or heavy notes for Community tables: the user chose to keep them NOT_JUDGED.
- An adops-owned cursor column filter, or a fallback full reread when backfill cannot rewrite the bookmark: the user chose the connector's bookmark and chose refusal.
- Backfill on number, ObjectId-like, multi-field, nested/per-partition, GLOBAL or LEGACY bookmarks: refused by user choice; supporting them needs per-connector shape knowledge.
- Staging Copy/Swap or Keep Yesterday's Table for Community reloads: the h44/h50/h52 drop-first decision stands; MAP #53/54 are separate horizons.
- Warehouse Switch heavy judging (RELOAD_WAREHOUSE_SWITCH): separate MAP item; only the existing move-aside behaviour must keep working.
- Splitting dlt_sync.py (MAP #55): a refactor horizon of its own; this horizon only keeps the new logic out of dlt_sync.py where it can.
- Propagating Source deletes or CDC for Community streams: Airbyte incremental append_dedup does not report deletes, the same known limit as SQL/Mongo Incremental.
- Primary-key retypes on SQL or Mongo Sources, and changes to CommunityFeed.preflight/_guarded error mapping: the h52/h48 deferrals stand.
- A new MCP tool for backfill: h24 made backfill CLI only.
- A release/PyPI publish: done in its own short release horizon, following the h49/h51 pattern.
- Docker-based Airbyte connectors or PyAirbyte: excluded by ADR-0024 and the h48 decision.
- A separate spike phase to record real connector STATE output: fails YAGNI gate 2 (needed now) because discovery already read the faker 7.2.4 and CDK 7.51.0 state code; the proof phase asserts the real shapes.
- A separate phase for the run-start catalog check (incremental support, key and cursor match): folded into the Incremental Sync phase because it is a few lines in CommunityFeed.preflight that no other phase consumes (gate 4, not worth its own implement-and-verify pass).
- A separate docs phase: kept inside the proof phase as the orchestrator asked; split it off only if that phase proves oversize.
- Splitting the connector-community CI job: fails gate 2; discovery shows about 11 minutes of headroom.
- A domain port for the Connector Bookmark store: fails gates 3 and 4; dlt resource state is a technical mechanism with one adapter, so it stays a plain infrastructure module.
- A backfill MCP tool or any CLI change to backfill_command.py: fails gate 2; the existing source-agnostic CLI path already reaches the Community read once validate accepts the table.

## Success Criteria

- Done when ALL hold: (1) validate accepts `Incremental` on a Community table (this supersedes the h48 refusal and the Incremental/cursor part of the h50 refusal) and still refuses heavy: on Community tables. pii: stays refused on the primary key and on any cursor column. (2) At run preflight, when discover says a stream cannot run incremental (no `incremental` in supported_sync_modes, or no usable primary key for merge), the Sync Step fails with a clear, sanitized reason and does not fall back to Full Refresh. (3) airbyte_connector.read runs the stream with sync_mode incremental and destination_sync_mode append_dedup, passes `--state` with the saved bookmark when one exists, and forwards the STATE messages for that stream as well as its RECORD messages. The connector-community CI job proves this against both real source-faker 7.2.4 and the CDK 7.51.0 manifest test server. (4) The bookmark is kept in dlt resource state under .adops/dlt/<env> and is committed atomically with the load package. A failed or killed load does not move the bookmark forward. A restore after .adops/ is lost brings the bookmark back from the Warehouse. (5) A first run with no bookmark, including a switch from Full Refresh, reads the whole stream and loads with replace. Later runs merge by primary key, so a second run with no source changes adds no duplicate rows, and rows the source updated are changed in place. (6) pii reloads, accepted key-retype reloads (h52) and the Warehouse Switch move-aside clear the bookmark together with the table and dlt state, so the next read starts from scratch. Those reloads stay drop-first. (7) `adops backfill <pipeline> <table> --from <date>` on a Community table rewrites the bookmark only when that stream's state is a single date/datetime cursor-field value. It then reads from that point, merges by key, skips volume_anomaly and marks the Load Record is_backfill, following the h24/h33 rules. A never-synced table, a number cursor, a nested or multi-key state, global/legacy state, or a stream with no state is refused with a clear reason, and nothing is reread. (8) Community Incremental runs, backfills and reloads stay NOT_JUDGED: they need no heavy: approval and get no heavy note. (9) Incremental Community runs keep the h50 pii treatment, the variant-column logic, Sampled PII on new rows only, and the h33 rule that Incremental tables never halt on a drop. (10) Unit coverage stays at 100% line+branch, and the domain and application layers stay free of frameworks. The connector-community job passes within its 15-minute limit, all other CI jobs pass, and ADR-0024, the backfill ADR, GLOSSARY and the Skills describe Community Incremental and backfill. The work ends in a PR with no release (h48/h38 precedent).
- Allow Incremental mode on Community tables: `adops validate` accepts a Community table declared `mode: incremental` with `cursor:` and still refuses heavy:, pii on the key or cursor, and an Incremental table with no cursor, proven by unit tests.
- Add incremental reads with saved connector state: `ConnectorProgram.read` runs a stream incrementally with a private state file and yields that stream's STATE messages, proven by unit tests against the extended fake connector.
- Add Incremental Sync for Community tables: An Incremental Community table syncs with a saved Connector Bookmark (replace first, merge by key after) that is committed with the load and cleared by reloads, proven by unit tests with the fake connector.
- Add backfill rewind for Community Connector Bookmarks: A Community backfill rewinds a single date/datetime bookmark and rereads from it, and refuses every other bookmark shape before reading, proven by unit tests.
- Test Community Incremental on real connectors: The connector-community suite passes with real-connector Incremental and backfill cases.
- Document Community Incremental in ADRs, glossary, Skills: ADR-0024, ADR-0018, GLOSSARY and both copies of the two Skills describe Community Incremental and its backfill limits.

## Candid Review

Verdict: **Go**. Biggest worry: Backfill writes a rewound date back into the connector's bookmark, and the bookmark has to keep the exact format the connector uses (for example '%Y-%m-%dT%H:%M:%SZ' versus '+00:00'). If the format is wrong, a real connector may reread the whole stream or fail. Only the manifest connector case can catch this, and phase 4 must assert the exact rows that were reread.

- Connector Bookmark per Community table, kept in dlt resource state and copied into a _dlt_pipeline_state row in the Warehouse on each load: Largest real bookmark in this repo is faker 7.2.4 {seed, updated_at, loop_offset} at about 80 B (from discovery, streams.py). The manifest sequential state {updated_at: ISO} is about 40 B. Worst case in theory is a CDK per-partition state capped at 25,000 partitions (concurrent_partition_cursor.py:123) × about 200 B = about 5 MB of JSON before dlt compresses it. vs _dlt_pipeline_state.state is a text column: 1 GB on Postgres, no fixed limit on DuckDB VARCHAR. The state.json temp file and memory easily hold 5 MB. One row per load is dlt's existing behaviour for SQL and Mongo Incremental too; this horizon adds bytes per row, not a new store. — ok
- connector-community CI job time, as phase 4 adds real-connector runs: Recent runs took 2m50s and 3m36s (runs 50511381340 and 50509185550). Adding about 8 check+discover+read runs at roughly 15-20 s each (an estimate, with installs reused per session) gives about 2-3 min more, so about 6-7 min in total. vs timeout-minutes 15 (ci.yml:193-204) — ok

The two concerns' cheapest fixes were folded in: risk-ordered tests in phase 3, exact rows and exact bookmark string asserted in phase 5.

## Alignment Preview

Accepted on the first preview, no redirect.

## Quality Gate

Full path, one iteration. Critic: 0 blockers, 2 majors, 6 minors. Healed: (1) the proof phase was split into real-connector proof + docs (user confirmed); (2) phase 1's contradictory pii-on-cursor change replaced with "rely on the existing generic refusal". Minors fixed in place: stale spike/retype risk text, outOfScope wording on preflight errors, auto-generated wiring bullets rewritten, two pass criteria added (Sampled PII on new rows only, Incremental never halts on a drop). Heals were applied by the orchestrator directly against the named fixProposals instead of a healer call. No verification call. Verdict: passed after heal.

## Cost

Agent calls: 7 (memory brief, analyze, discovery, decompose, candid review, rubrics, critic) against a 9–11 budget; no patch, verify or healer call.

## Full analysis

Domain shape: **business** — The objective is about DataOps rules a data engineer recognizes: when a table reads only new rows, how it merges by key, when a rewind is allowed or refused, and how reloads reset progress. These are domain rules on Sync Steps and Environments, not just plumbing, which matches the project vision's business classification.

| Term | Meaning |
|---|---|
| Community Source | A Source served by an exact-pinned Airbyte connector, either a registry package or an airbyte-cdk YAML manifest, that adops installs in its own venv and runs over the Airbyte protocol. |
| Connector Bookmark | The connector's own per-stream Airbyte STATE (its saved position in the stream). adops stores it in dlt resource state for the table and passes it back on the next read. It is the only Incremental position for a Community table. |
| Incremental Sync | A Sync of a table that reads only the rows after its saved position and merges them into the Warehouse table by primary key. The first run, with no position, reads everything and replaces the table. |
| Full Refresh | A Sync that reads the whole stream and replaces the table on every run. Before this horizon it was the only mode for Community tables. |
| Merge by primary key | The load rule for Incremental tables: an incoming row replaces the stored row with the same primary key, so boundary re-reads and updated rows never make duplicates. |
| Backfill | `adops backfill <pipeline> <table> --from <date>`, which rewinds one Incremental table's position to a date, rereads from there, merges by key, skips volume_anomaly for that table and marks its Load Record is_backfill. For Community tables it works only when the Connector Bookmark is a single date/datetime cursor value. |
| Reload | A drop-first reset of a table (drop the Warehouse table, its dlt state and the Connector Bookmark, then a full read), started by a pii change, an accepted key retype or the Warehouse Switch move-aside. |
| NOT_JUDGED | The heavy-read verdict for Community tables. They have no Source statistics, so Incremental runs, backfills and reloads need no heavy: approval and get no heavy note. |
| Pipeline definition (project file rules) | The part of adops this phase changes: `adops validate` accepts `mode: incremental` with a `cursor:` on a Community Source table, and still refuses `heavy:`, the document-only set |
| Community Source connector runner | The part of adops this phase changes: `ConnectorProgram.read` can run one stream in Airbyte incremental mode, pass the saved Connector Bookmark (the connector's own per-stream Ai |
| Sync (Community Source loading) | The part of adops this phase changes: An Incremental Community table checks the connector catalog at run start, passes its saved Connector Bookmark to the connector, replaces the |
| Backfill (rewinding an Incremental table) | The part of adops this phase changes: `adops backfill <pipeline> <table> --from <date>` on a Community table rewrites the Connector Bookmark only when it is a single date or date |
| Community Source connector proof and documentation | The part of adops this phase changes: The connector-community CI job proves Incremental and backfill against real source-faker 7.2.4 and the airbyte-cdk 7.51.0 YAML-manifest conn |

**Assumptions**
- The user's scope answers are binding. The connector's own Airbyte STATE is the Connector Bookmark, stored in dlt resource state, with no adops cursor-column filtering. Community tables stay NOT_JUDGED. Backfill rewrites only a single date/datetime cursor value and refuses every other shape.
- This horizon supersedes the h48 'Full Refresh only' decision and the h50 'Incremental and cursor stay refused' clause, for Incremental only. heavy: on Community tables stays refused.
- validate stays offline (h48 rule: no install or discover in validate). Whether a stream supports incremental can therefore only be checked at run preflight, from discover's supported_sync_modes.
- Boundary duplicates are fine: most connectors re-emit the boundary record, and merge by primary key keeps one row, as Mongo's $gte read does (h38).
- Per-stream STATE (type STREAM, stream_state) is the shape we support. Each Step runs its own connector read for each table, so the bookmark is scoped to one table/resource. GLOBAL and LEGACY state are stored opaquely and passed back unchanged for Incremental reads, but backfill refuses them.
- Changing a table from Full Refresh to Incremental changes the Sync Step Fingerprint and its first run reloads with replace. The bookmark never enters the fingerprint.
- A Branch Environment re-sync starts with no bookmark in its own schema, so it reads the whole stream, which follows the existing Branch Incremental behaviour.
- Rows deleted at the Source are not removed by Incremental merges, the same known limit as SQL/Mongo Incremental.
- No new Python dependency is added, and no PyAirbyte (h48).
- confirmed: state model = the connector's own Airbyte STATE (Connector Bookmark) stored in dlt resource state under the table's resource name — user choice
- confirmed: Community Incremental runs, backfills and reloads stay NOT_JUDGED (no heavy: approval, no heavy note) — user choice
- confirmed: backfill rewrites the bookmark only when it is a single date/datetime value; every other shape is refused, never a fallback reread — user choice
- confirmed: Community Incremental tables name cursor: in YAML like SQL tables (dlt-normalized loaded column); run preflight checks it and the primary key against the connector catalog and stops on mismatch — user choice
- Discovery already read the real faker 7.2.4 and CDK 7.51.0 state code, so no separate spike phase: faker proves plumbing (multi-key state, re-emits all rows), the manifest server (extended with updated_at + DatetimeBasedCursor + a date filter) proves only-new-rows and backfill
- First Incremental run with no bookmark uses replace; later runs merge by primary key (Mongo FedTable._disposition precedent, not the SQL one)
- Docs to amend are ADR-0024 (Community) and ADR-0018/ADR-0013 for backfill, not ADR-0017 (that ADR is about MongoDB)

**Risks**
- The Airbyte state shape differs between connectors (STREAM vs GLOBAL vs LEGACY, multi-key, string vs typed values). Discovery read faker 7.2.4 and CDK 7.51.0 state code, so there is no spike phase; the real-connector proof phase asserts the real shapes.
- Atomicity. If the bookmark is saved after the connector emits STATE but before the dlt load commits, a crash loses rows for good. It must live in dlt resource state, which is committed with the package, and the Pending Load replay (_finish_pending_load, should_replay) and the h32 stale-load drop must still behave correctly for a custom @dlt.resource generator. The h37 blocker on that is still open.
- Connectors checkpoint STATE only every N records, so the bookmark cannot be read until the stream ends. A partial read that fails mid-stream must not commit an intermediate bookmark unless the rows before it were committed too.
- The first Incremental run and every backfill/reload read the whole stream or a rewound range with no size judging (NOT_JUDGED by user choice). A big API could then run for a very long time or hit rate limits without warning.
- Merging by primary key and key retypes: h52 made accepted retypes reload drop-first; only an un-accepted retype under merge remains, and it halts as a Breaking Change before the load.
- dlt_sync.py is already 1,177 lines and _sync_community/_load_stream/_disposition need merge, state and rewind branches. It may grow further unless the work stays in community_feed.py and airbyte_connector.py (MAP #55 split candidate).
- The connector-community CI job may go over timeout-minutes 15 once it adds Incremental, second-run, reload and backfill subprocess runs (each one is a check, a discover and a read).
- Backfill rewriting depends on the connector honouring an edited cursor value in its state, including format and timezone. A connector that ignores or rejects it would silently do a full or no-op read, so the connector proof must assert the rows that are actually reread.
- The h43 decision (auto reloads and backfills over the limit need heavy: approval) is satisfied here only because Community tables are NOT_JUDGED. That reason must be recorded as a new user decision, or the decision looks contradicted.
- Bookmark contents can carry Source data values (cursor values, sometimes IDs). They must never leak secrets, they stay out of Run Log and MCP output beyond sanitized text, and the state file passed to the connector must be a private temp file like config.json.
