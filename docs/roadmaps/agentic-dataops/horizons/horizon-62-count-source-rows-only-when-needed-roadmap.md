# Horizon 62: count Source rows only when needed

A horizon is one small, separately planned round of work.

## 🎯 What are we trying to achieve?

adops should stop reading whole Source tables just to measure them. Before a Sync it will ask a SQL table for one row instead of counting all of them, and MongoDB will be counted once instead of twice. It will also stop trusting indexes that cannot find changed rows. It is done when a tested pull request is open with green CI. There is no release in this round.

## 🧠 Why does this change need to happen?

Before every SQL Sync, even a small Incremental one, adops counts the whole table only to learn whether it is empty. On a big table that is slow and loads the Source. Separately, adops looks only at the first column of an index, not its kind. A hash or partial index then hides the missing-index note and lets adops run a count that may scan the whole table.

## At a glance

- Phases: 3
- Complexity: Medium
- Main risk: a stricter index rule can newly stop a small backfill on a big, unapproved table outside stage and prod. The user accepted this; the upgrade notes must say it.
- Quality target: 100% unit coverage, connector tests on real MySQL, MariaDB, SQL Server and MongoDB, all CI jobs green
- Testing focus: the queries really sent, near-miss index shapes, real query plans
- The user is asked before the push

## Order of work

```
Phase 1 — Replace the row count with a one-row check
        ↓  (Phase 2 edits the same MongoDB file and uses the branch from Phase 1)
Phase 2 — Accept only indexes that serve the cursor filter
        ↓  (Phase 3 proves both changes on real databases)
Phase 3 — Test on real databases and open the PR
```

```mermaid
graph TD
  P1["Replace the row count with a one-row check (sql-emptiness-probe)"]
  P2["Accept only indexes that serve the cursor filter (usable-cursor-index)"]
  P3["Test on real databases and open the PR (real-database-proof-and-pull-request)"]
  P1 --> P2
  P1 --> P3
  P2 --> P3
```

### Phase 1 — Replace the row count with a one-row check

Technical ID: `sql-emptiness-probe` · Preflight measurement of Source tables · cross-cutting · medium blast radius

**Goal:** Before a Sync, a SQL Source is asked only whether the table holds at least one row (the Emptiness Probe), and a MongoDB Incremental run counts the whole collection once instead of twice. Result: Preflight that reports has_rows without a full count of a SQL table, and with one filtered count instead of two on MongoDB, proved by unit tests that record the queries sent.

**Why:** Today adops counts a whole SQL table before each Sync only to learn whether it is empty, which is slow on big tables. Asking for one row gives the same answer. The exact count taken later, during a Full Refresh load, stays because a Check compares it with the loaded rows. MongoDB has a similar waste: an Incremental run counts every document only to learn whether any exist. The SQL and MongoDB parts land together because both fill the same field.

**Changes**

- Create a feature branch from main. Leave the unrelated .DS_Store changes out of every commit.
- Replace SourceFacts.row_count with one field, has_rows: bool | None = None, in the same position. Why this shape: the emptiness rule is the only reader, one fact cannot contradict itself, and a row_count of 0 or 1 from a probe would be an untrue name.
- Make _empty_in_source fail only when has_rows is False. None still means 'not measured' and passes. The Check name and message do not change.
- Add a probe function in source_reads.py: select a literal 1 from the table with limit(1), and return whether a row came back. SQLAlchemy writes TOP 1 for SQL Server and LIMIT 1 for the others, so no SQL per engine is needed.
- Use the probe in _source_facts. A missing table keeps has_rows None. This one edit covers both preflight calls in run_pipeline.py and the one in accept_schema.py.
- Leave _source_row_count unchanged; sql_table_load.py:83 and :130 still use it for the exact count at load.
- In mongo_feed.py drop count_documents({}) from _whole_collection. Ask instead whether one document holds a non-null cursor, reusing the find_one behind _held_value. If one does, the collection has rows and holds the cursor column. If none does, it has rows only when the count of documents missing the cursor is above 0.
- Keep the count of documents missing the cursor: the cursor_field_present Check reports that number. Full Refresh sets has_rows from main.rows > 0, already measured. Community Sources keep None.
- Update the tests that build or assert row_count, including the positional uses in test_run_pipeline.py:345 and test_checks.py:845. Where a MongoDB test cares about an exact number, assert it on the document facts instead.
- Rewrite test_dlt_sync.py:628-645 (exact preflight counts 3 and 3) to expect True, True, False and None, and rename the test.
- Add a test that records the SQL sent during preflight with a before_cursor_execute listener that is always removed. Assert no count over the Source table and one one-row query. Keep the exact-count test at test_dlt_sync.py:203 as it is.
- Add real-Postgres probe cases to the unit tests, using the postgres_source fixture: a filled table, an empty table and a view.
- Add MongoDB cases: no documents, all hold the cursor, some lack it, all lack it. Assert the same facts as before and that no unfiltered count is sent.
- In tests/unit/application/fakes.py (document_facts, line 205) pass facts.documents_read > 0, not the number: 0 is not False, so an empty collection would silently pass.
- Use a public MongoCollection method that runs inside _reachable() for the one-document query; never call _held_value from mongo_feed.py. Derive the held columns ('_id' and the cursor) only from that query.
- Correct one clause at ADR-0017 line 21: the two Checks judge the whole collection, not its document count. Fix the row_count wording in the stream_facts docstring in community_feed.py.

**Files / areas**

- src/adops/domain/checks.py
- src/adops/infrastructure/source_reads.py
- src/adops/infrastructure/mongo_feed.py
- tests/unit/domain/test_checks.py
- tests/unit/application/test_run_pipeline.py
- tests/unit/application/test_sampled_pii_notes.py
- tests/unit/infrastructure/test_dlt_sync.py
- tests/unit/infrastructure/test_source_statistics.py
- tests/unit/infrastructure/test_mongo_feed.py
- tests/unit/infrastructure/test_mongo_batches.py
- tests/unit/infrastructure/test_community_feed.py
- src/adops/infrastructure/mongo_source.py
- tests/unit/infrastructure/test_mongo_source.py
- src/adops/infrastructure/community_feed.py (The docstring of stream_facts (line 84) says 'nothing counts rows, so row_count stays unmeasured'; the field is renamed to has_rows)
- tests/unit/application/fakes.py (document_facts (line 205) passes facts.documents_read as the 4th positional SourceFacts argument, which is row_count today)
- docs/adr/0017-mongodb-verified-source-flattened-through-dlt.md (Line 21 says source_not_empty and source_tables_exist 'judge the collection's document count'; after this phase no whole-collection count exists)

**How to verify**

- SQL preflight sends a one-row query and no count: A unit test in tests/unit/infrastructure/test_dlt_sync.py records the statements sent while DltSync.preflight runs and asserts that none contains count( over the Source table, and that each existing table gets exactly one query with a one-row limit.
- source_not_empty keeps exactly the same verdict and message: tests/unit/domain/test_checks.py covers has_rows False, True and None for a Full Refresh and an Incremental table, giving FAIL, PASS and PASS.
- The exact count at load is untouched: git diff against main shows no change to the body of _source_row_count in src/adops/infrastructure/source_reads.py.
- MongoDB reports the same facts with one filtered count: Unit cases in tests/unit/infrastructure/test_mongo_feed.py cover an Incremental collection with no documents, with every document holding the cursor, with some lacking it or holding null, and with all lacking it. Expected has_rows is False, True, True and True.
- The new MongoDB query fails like the old one: mongo_feed.py calls a public method of MongoCollection, such as cursor_kind or a new small one, and not _held_value.

**Done when:** Preflight that reports has_rows without a full count of a SQL table, and with one filtered count instead of two on MongoDB, proved by unit tests that record the queries sent, and every check under *How to verify* passes its bar.

**Depends on:** nothing — can start immediately

**Guards**

- g1: unit tests reach True, False and None of has_rows on every path; run the coverage command with ADOPS_TEST_POSTGRES_DSN set.
- g2: checks.py only gets a renamed plain field and a comparison; the query stays in infrastructure.
- g5: no connector test reads row_count, and the empty-table case at test_checks_and_breaking_changes.py:77 must still pass with the same message.
- g6: Check names and messages are unchanged, so the e2e tests need no edit in this phase.
- g7: run ruff check and keep lines within 100 characters.
- g3: the ADR-0017 clause holds no addresses, hosts or account ids; the pre-commit hook stays on.
- g4: run identifier_guard.py over all tracked files before committing.
- g10: run build_site.py after the ADR-0017 edit.

<details><summary>Reference: full grading rubric</summary>

**SQL preflight sends a one-row query and no count** (`no-full-count-before-sql-sync`, minimum 8)

Measuring a SQL Source before a Sync asks for at most one row per table and never counts the table. 10: the sent SQL is recorded and asserted in every mode, on SQLite and on real Postgres. 8: the recorded SQL is asserted for Full Refresh and Incremental tables. Below 7: only the returned value is tested, so a hidden count would go unnoticed.

Pass:

- A unit test in tests/unit/infrastructure/test_dlt_sync.py records the statements sent while DltSync.preflight runs and asserts that none contains count( over the Source table, and that each existing table gets exactly one query with a one-row limit.
- The recording listener is removed even when the test fails (a fixture with try/finally or a context manager).
- _source_facts in src/adops/infrastructure/source_reads.py no longer calls _source_row_count, and the new query is built with SQLAlchemy select(...).limit(1), with no SQL string per engine.
- Real-Postgres unit cases using the postgres_source fixture return True for a filled table, False for an empty table and True for the recent_orders view.

Fail examples:

- The listener covers the whole run, not only preflight, so the exact count at load makes the test fail and the developer loosens the assertion until it proves nothing.
- The probe is written as SELECT count(*) FROM (SELECT 1 FROM t LIMIT 1): it is cheap, but the 'no count' assertion then needs an exception.
- The query uses text 'LIMIT 1', which passes on SQLite and Postgres and breaks on SQL Server.

**source_not_empty keeps exactly the same verdict and message** (`empty-verdict-unchanged`, minimum 9)

source_not_empty keeps exactly the same verdict and message. Three states stay apart: False (measured, no rows) fails, True passes, None (not measured) passes. 10: every fact builder, test fakes included, passes a real bool or None. 8: all three states and the message are tested. Below 8: an unmeasured or missing table can fail, or an empty one can pass.

Pass:

- tests/unit/domain/test_checks.py covers has_rows False, True and None for a Full Refresh and an Incremental table, giving FAIL, PASS and PASS.
- The failure text is still 'customers: source_not_empty failed — table customers is empty in the Source', with no edit to that expected string.
- A table that does not exist in the Source has has_rows None and fails only source_tables_exist.
- Every value passed as has_rows is a bool or None. This includes the positional arguments in tests/unit/application/fakes.py (document_facts), tests/unit/application/test_run_pipeline.py and tests/unit/domain/test_checks.py.
- A search for row_count in src finds no remaining use on SourceFacts, including the docstring of stream_facts in src/adops/infrastructure/community_feed.py.

Fail examples:

- document_facts in tests/unit/application/fakes.py still passes facts.documents_read as the fourth positional argument. The number 0 is not False, so an empty collection silently passes and no test fails.
- The rule is written as 'if not facts.has_rows', so every Community table, which reports None, now fails as empty.
- A missing table is given has_rows=False and gets a second, misleading 'is empty' failure.

**The exact count at load is untouched** (`exact-load-count-kept`, minimum 9)

row_count_matches stays exact and independent of dlt's own read. 10: the counting function and its two callers have no diff, and the existing exact-count test is unedited. 8: behaviour is the same after a harmless move. Below 8: a load can report a probe result or dlt's own number as the Source count.

Pass:

- git diff against main shows no change to the body of _source_row_count in src/adops/infrastructure/source_reads.py.
- git diff against main shows no change to src/adops/infrastructure/sql_table_load.py, whose direct load and Staging Copy both still call _source_row_count.
- test_full_refresh_source_row_count_is_measured_on_the_source passes without being edited and still expects 3.

Fail examples:

- _source_row_count is changed in place to return 0 or 1, because preflight was its most visible caller, and Full Refresh loads then fail row_count_matches.
- The count at load is replaced with the number of rows dlt extracted, so both sides of the Check come from the same read.

**MongoDB reports the same facts with one filtered count** (`mongo-same-facts-one-count`, minimum 8)

The count of documents missing the cursor behind MongoDB's cursor_field_present Check stays; only the unfiltered whole-collection count goes. The set of held columns ('_id' and the cursor) must appear exactly when at least one document has a non-null cursor. 10: all four collection shapes assert facts and queries. 8: all four assert facts, and the missing unfiltered count is asserted once. Below 8: one shape gives a different fact than before.

Pass:

- Unit cases in tests/unit/infrastructure/test_mongo_feed.py cover an Incremental collection with no documents, with every document holding the cursor, with some lacking it or holding null, and with all lacking it. Expected has_rows is False, True, True and True.
- In the same four cases documents_without_cursor is the exact number, and columns include '_id' and the cursor when at least one document holds it, even when the batch read is empty.
- When no document holds the cursor, columns stay empty for a batch that read nothing, as they do today.
- The tests assert that ('count_documents', {}) is not among the recorded queries and that the filtered count for a missing or null cursor still is.
- Full Refresh collections, whole and batched, set has_rows from the rows already read and send no extra query.

Fail examples:

- has_rows is taken only from 'a document holds the cursor'. A collection where every document lacks the cursor is then reported empty instead of failing cursor_field_present with its count.
- The held columns are derived from has_rows instead of from the one-document query, so a collection where no document has the cursor claims to have the column and source_tables_exist passes.
- A cursor value of 0, False or an empty string is tested for truth instead of 'is not None' and counts as not held.

**The new MongoDB query fails like the old one** (`mongo-probe-hides-connection-details`, minimum 8)

The one-document query used at preflight keeps the existing error handling: an unreachable server becomes SourceUnreachable that names only the table, never the connection string. 10: the preflight path itself has a test for it. 8: the query goes through a MongoCollection method that has this test. Below 8: a pymongo error reaches the caller.

Pass:

- mongo_feed.py calls a public method of MongoCollection, such as cursor_kind or a new small one, and not _held_value.
- The method runs its query inside the _reachable() block, as cursor_kind does.
- A unit test sets find_one_error to a connection error and asserts SourceUnreachable for table orders with no secret text in the message.

Fail examples:

- A new method calls _held_value directly without _reachable(), because _held_value has no such protection itself, so a dropped connection surfaces as a raw pymongo error containing the host.
- mongo_feed.py calls find_one on the database object and bypasses the module that owns all MongoDB access.

Hint: The likely failure is a leftover numeric has_rows (0 is not False), above all the positional documents_read in tests/unit/application/fakes.py, or MongoDB held columns derived from has_rows; pass real bools everywhere and derive held columns only from the one-document cursor query.

</details>

### Phase 2 — Accept only indexes that serve the cursor filter

Technical ID: `usable-cursor-index` · Source index and size measurement · cross-cutting · medium blast radius

**Goal:** On SQL and MongoDB Sources, a cursor counts as indexed only when an index led by it can serve the filter 'cursor at or after the saved value'. Any other index is treated exactly like no index. Result: A cursor-index rule on SQL and MongoDB Sources that accepts only usable indexes, with matching notes, unit tests and rule text.

**Why:** An index is a lookup structure that lets a database skip rows. Some kinds, such as hash or partial ones, cannot find a range of values, yet adops trusts them and then runs a count that scans the whole table. Checking the kind of index stops these hidden scans and tells the user the truth. SQL and MongoDB land together because they share the wording of the notes.

**Changes**

- SQL: keep the rule that the cursor must be the first column, then check each index's reflected dialect_options. Read them with .get, because SQLite and test fakes may return none. A primary key led by the cursor stays usable.
- Postgres: accept btree (postgresql_using absent) and BRIN, a block-range index that serves range filters. Reject every other method, invalid indexes (postgresql_invalid) and partial ones (postgresql_where), except the not-null case below.
- Postgres operator classes: reject the index when the cursor column appears in postgresql_ops, which lists only non-default classes. text_pattern_ops, for example, does not serve a plain >=. A few good ones, such as BRIN minmax_multi, then get a spare note; record that in the ADR.
- MySQL and MariaDB: reject FULLTEXT and SPATIAL, found under mysql_prefix or mariadb_prefix.
- SQL Server: reject columnstore (mssql_columnstore) indexes, those with no mssql_clustered entry (hash, XML, spatial) and filtered ones (mssql_where), except the not-null case below.
- MongoDB: require the cursor as first key and a numeric direction on every key. Test with isinstance on int and float, so 1, -1, 1.0 and Int64 all pass. This rejects hashed, and compound text or 2dsphere, indexes led by the cursor.
- MongoDB: reject an index that has a true hidden option or a partialFilterExpression, except the not-null case below. Accept sparse ones, because $gte never matches a missing field.
- Not-null case: accept a partial index whose ONLY condition is that the cursor itself is not null (Postgres, SQL Server) or exists (MongoDB {cursor: {$exists: true}}). Match the reflected text strictly, quotes, brackets and outer parentheses included; anything else is rejected. If an engine's real query plan does not use such an index, reject it there and say so in the ADR.
- MongoDB collation (language sorting rules): do not reject it, because date, number and ObjectId cursors are not affected. Record in the ADR that an index with its own collation may not serve a text cursor.
- Keep unreadable index facts as None (unknown), never a failure. The Sync port and HeavyFacts do not change.
- Change the note to '<table>: cursor <cursor> has no usable index on the Source; every Incremental run scans the whole table to find changed rows'.
- Change the second note's reason to 'they are not counted without a usable index on the cursor'.
- Update the exact strings in tests/unit/domain/test_heavy_read.py:584 and :617, tests/unit/application/test_heavy_reads.py:80, and tests/connectors/test_heavy_reads.py:43 and :47.
- Update the marker at tests/e2e/test_demo_sync.py:128 to 'has no usable index on the Source'. It is a 'must not appear' check, so an old string would pass without testing anything.
- Let FakeInspector carry dialect_options and add one case per accepted and rejected index kind for each engine, including mariadb_ keys. Add the MongoDB shapes, using the real _fts and _ftsx keys for text.
- Add real-Postgres unit cases: hash, partial on another condition, partial on cursor not null, invalid, BRIN, descending, INCLUDE and text_pattern_ops. For each rejected index, assert that no changed-rows count is sent. For the not-null case, check with EXPLAIN (enable_seqscan off) that the index serves the filter.
- Add a run test for the confirmed rule: a small backfill on a big unapproved table with an unusable cursor index stops in dev and only gets a note in stage.
- Update ADR-0018 line 13 and the two GLOSSARY entries (Unplanned Big Incremental Run, Cursor Index Warning) to say 'usable index', from the release after 0.17.0.
- List the known limits in ADR-0018. SQLAlchemy does not show MySQL invisible indexes or a leading expression, nor SQL Server disabled indexes or hash primary keys. A MongoDB cursor index with a trailing hashed key gets a spare note. No extra catalog query is added. MySQL MEMORY-engine hash indexes and VECTOR indexes look usable. On a partitioned SQL Server table the partitioning column may be reported first (untested), which gives a spare note.
- Record in ADR-0018 that a BRIN index on a cursor out of storage order can still read most of the table.
- Make two commits: first the SQL rule with the shared note wording and its tests, then the MongoDB rule with its tests and the ADR and GLOSSARY text.
- Judge a SQL Server index by whether the mssql_clustered key is present, not by its value: an ordinary index has the value False.
- Update the docstrings that state the old rule (source_statistics.py lines 3-4, mongo_source.py line 143).

**Files / areas**

- src/adops/infrastructure/source_statistics.py
- src/adops/infrastructure/mongo_source.py
- src/adops/domain/heavy_read.py
- tests/unit/infrastructure/test_source_statistics.py
- tests/unit/infrastructure/test_mongo_source.py
- tests/unit/domain/test_heavy_read.py
- tests/unit/application/test_heavy_reads.py
- tests/unit/application/test_run_pipeline.py
- tests/connectors/test_heavy_reads.py
- tests/e2e/test_demo_sync.py
- docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md
- GLOSSARY.md

**How to verify**

- Each SQL engine accepts only indexes that serve a range filter: Postgres cases: btree, descending, compound, unique, INCLUDE and BRIN give True. Hash, invalid, text_pattern_ops on the cursor, and partial on another condition give False.
- MongoDB accepts only visible, whole, ordered indexes: Cases giving True: directions 1, -1, 1.0 and Int64(1), a compound index led by the cursor, a sparse index, and the built-in _id index.
- Only an exact 'cursor is not null' partial index is accepted: Postgres accepts the reflected text '(updated_at IS NOT NULL)' and a quoted cursor name; SQL Server accepts '([updated_at] IS NOT NULL)'; MongoDB accepts exactly {cursor: {$exists: true}}.
- A missing usable index gives a note, treated exactly like no index today: For each index that real Postgres reports and the rule rejects, a test asserts cursor_indexed is False and that no count over the orders table was sent.
- Both notes say 'usable index', and no test keeps the old text: The first note is exactly '<table>: cursor <cursor> has no usable index on the Source; every Incremental run scans the whole table to find changed rows'.
- The decision record and glossary state the rule and its limits: ADR-0018 says which index kinds count for Postgres, MySQL/MariaDB, SQL Server and MongoDB, including the not-null exception and BRIN's cost on a cursor out of storage order.

**Done when:** A cursor-index rule on SQL and MongoDB Sources that accepts only usable indexes, with matching notes, unit tests and rule text, and every check under *How to verify* passes its bar.

**Depends on:** Replace the row count with a one-row check

**Guards**

- g1: every accept and reject branch for each engine is covered by unit tests with fakes, because connector jobs do not count towards coverage.
- g2: index logic stays in infrastructure; heavy_read.py gets only new wording.
- g3: the ADR and glossary text holds no addresses, hosts, account ids or .env values; the pre-commit hook stays on.
- g4: run identifier_guard.py over all tracked files before committing.
- g5: the exact note strings in tests/connectors/test_heavy_reads.py change in this same phase.
- g6: the e2e marker in test_demo_sync.py changes in this same phase; the demo's plain cursor indexes stay usable.
- g7: run ruff check and keep lines within 100 characters.
- g10: run build_site.py after editing ADR-0018 and GLOSSARY.md; the merged text goes live before the release, so it names the release after 0.17.0.

<details><summary>Reference: full grading rubric</summary>

**Each SQL engine accepts only indexes that serve a range filter** (`sql-index-kinds-judged`, minimum 8)

An index led by the cursor counts only when its kind and state can serve 'cursor at or after a value'. 10: each accept and reject rule has a named case for its engine, with option dictionaries shaped as SQLAlchemy really returns them. 8: every rule is covered, with one or two shapes simplified. Below 8: an unusable kind is accepted, or a normal index is rejected.

Pass:

- Postgres cases: btree, descending, compound, unique, INCLUDE and BRIN give True. Hash, invalid, text_pattern_ops on the cursor, and partial on another condition give False.
- MySQL and MariaDB cases: a plain index gives True; FULLTEXT and SPATIAL give False under both the mysql_prefix and the mariadb_prefix key.
- SQL Server cases: an index with mssql_clustered False or True gives True. One with mssql_columnstore, one without any mssql_clustered key and one with a filter on another condition give False.
- An index description with no dialect_options key, as the fakes and some engines return, is judged on its columns alone and raises nothing.
- A usable index next to an unusable one led by the same cursor still gives True, and a primary key led by the cursor gives True.

Fail examples:

- The SQL Server rule tests options.get('mssql_clustered') for truth. An ordinary nonclustered index has the value False, so nearly every good index is rejected.
- The code reads index['dialect_options'] directly and raises KeyError; the caller catches any error, so the table silently becomes 'statistics could not be read'.
- postgresql_ops rejects an index when any later column has a special operator class, not only the cursor column.

**MongoDB accepts only visible, whole, ordered indexes** (`mongo-index-kinds-judged`, minimum 8)

On MongoDB an index counts only when the cursor is its first key, every key has a numeric direction, it is not hidden and it is not partial beyond the allowed case. 10: real key shapes and number types are used. 8: every rule has a case. Below 8: a hashed, hidden or text index is accepted, or a normal one is rejected.

Pass:

- Cases giving True: directions 1, -1, 1.0 and Int64(1), a compound index led by the cursor, a sparse index, and the built-in _id index.
- Cases giving False: a hashed cursor, a compound text index led by the cursor with the real _fts and _ftsx keys, a compound 2dsphere index led by the cursor, hidden true, and a partialFilterExpression on another field or value.
- An index with hidden set to false is accepted.
- When MongoDB refuses to list indexes, the result is still None, not False.

Fail examples:

- The direction is compared with 'in (1, -1)' after a type check for int, so an index created from the mongo shell with 1.0 is rejected.
- Only the first key's direction is checked, so {updated_at: 1, _fts: 'text', _ftsx: 1} is accepted.
- The rule tests whether the key 'hidden' is present, so an index that was hidden and later shown again is rejected.

**Only an exact 'cursor is not null' partial index is accepted** (`not-null-partial-exception`, minimum 8)

A partial index is usable only when its single condition is that the cursor itself is not null (SQL) or exists (MongoDB). Anything the matcher does not fully recognise is rejected. 10: near-misses are tested for each engine and a real Postgres plan proves the accepted case. 8: the accepted text and several near-misses are tested. Below 8: a compound or other-column condition is accepted.

Pass:

- Postgres accepts the reflected text '(updated_at IS NOT NULL)' and a quoted cursor name; SQL Server accepts '([updated_at] IS NOT NULL)'; MongoDB accepts exactly {cursor: {$exists: true}}.
- Rejected cases include: the same condition on another column, the condition joined with AND or OR to another one, a column whose name only starts with or contains the cursor's name, and for MongoDB {$exists: true} together with $gt or a second field.
- A real-Postgres unit test creates the not-null partial index, runs EXPLAIN on the changed-rows filter with enable_seqscan off, and finds that index's name in the plan.

Fail examples:

- The matcher searches for the text 'updated_at IS NOT NULL' anywhere, so '(updated_at IS NOT NULL AND status = 1)' is accepted.
- Quotes, brackets and parentheses are removed everywhere before comparing, so an unusual column name or a nested condition is matched by accident.
- A cursor name with characters special to regular expressions is put into the pattern without escaping.

**A missing usable index gives a note, treated exactly like no index today** (`unusable-equals-no-index`, minimum 8)

A missing usable index gives a note, treated exactly like no index today: False, not None, no changed-rows count, no Heavy Read Slot, and a run stop only through the existing backfill rule. 10: a real unusable index and no index give equal facts in the same test file. 8: the count, the notes and the backfill outcome are each asserted. Below 8: an unusable index still triggers the count, or is reported as unknown.

Pass:

- For each index that real Postgres reports and the rule rejects, a test asserts cursor_indexed is False and that no count over the orders table was sent.
- A run test with a small backfill, a table over the limit, no approval and an unusable cursor index fails the Step in dev, and in stage passes with a note.
- A cursor run with cursor_indexed False takes no Heavy Read Slot and passes in every Environment.
- Statistics or index lists that cannot be read still give None and the 'Source statistics could not be read' note.
- git diff shows no change to the Sync port or to the fields of HeavyFacts.

Fail examples:

- A rejected index returns None because 'we are not sure', so the user reads 'Source statistics could not be read' instead of learning about the index.
- The backfill test uses a small table, which is light with or without the window count, so it never reaches the newly stopped case.

**Both notes say 'usable index', and no test keeps the old text** (`note-wording-and-stale-markers`, minimum 8)

The two user-visible notes say that no usable index exists, and every check that looks for them uses the new text. 10: no old phrase is left in code or tests, and the negative check in the demo test is updated. 8: all positive assertions are updated and exact. Below 8: a 'must not appear' check looks for text that can no longer appear.

Pass:

- The first note is exactly '<table>: cursor <cursor> has no usable index on the Source; every Incremental run scans the whole table to find changed rows'.
- The second note ends with 'they are not counted without a usable index on the cursor'.
- Searching src and tests for 'has no index on the Source' and 'without an index on the cursor' finds nothing.
- The marker in tests/e2e/test_demo_sync.py is 'has no usable index on the Source', and the demo seed's plain index on orders.updated_at is still judged usable.

Fail examples:

- The e2e marker keeps the old phrase. The demo test still passes, because the phrase must not appear, and it no longer guards anything.
- Only one of the two notes is changed, so the same run says 'no usable index' and 'without an index'.

**The decision record and glossary state the rule and its limits** (`rule-and-limits-documented`, minimum 7)

A reader of ADR-0018 and GLOSSARY.md can tell which indexes count, from which release, and where adops cannot tell. 10: every accepted kind, rejected kind and known limit in the code has one plain sentence. 8: the rule and all listed limits are present. Below 7: the text still says that any leading index is enough.

Pass:

- ADR-0018 says which index kinds count for Postgres, MySQL/MariaDB, SQL Server and MongoDB, including the not-null exception and BRIN's cost on a cursor out of storage order.
- ADR-0018 lists the limits: MySQL invisible and leading-expression indexes, SQL Server disabled indexes and hash primary keys, a MongoDB index with its own collation for a text cursor, a trailing hashed key and special operator classes that give a spare note. It also names MySQL MEMORY hash and VECTOR indexes, and the untested SQL Server partitioning column.
- The GLOSSARY.md entries Unplanned Big Incremental Run and Cursor Index Warning say 'usable index', and the texts say the rule comes with the release after 0.17.0.
- uv run python scripts/build_site.py finishes without an error after these edits.

Fail examples:

- The ADR states the rule as already live in 0.17.0, although the site publishes on merge and 0.17.0 users do not have it.
- The ADR says hidden or disabled indexes are rejected on every engine, although MySQL invisible and SQL Server disabled indexes are not visible to adops.

Hint: The likely failure is rejecting good SQL Server indexes by testing mssql_clustered for truth, or a loose match of the not-null condition; test for the key's presence, match the whole reflected condition, and add a near-miss case for each.

</details>

### Phase 3 — Test on real databases and open the PR

Technical ID: `real-database-proof-and-pull-request` · Connector Test Suite · cross-cutting · medium blast radius

**Goal:** Prove both changes on real MySQL, MariaDB, SQL Server and MongoDB, tell users what changes on upgrade, and open the pull request. Result: An open pull request with green CI that carries both changes, their real-database tests and the upgrade note.

**Why:** Unit tests use fake index descriptions, so only real databases show that the one-row query and the index facts behave as expected. Some users will see a new note, or a backfill that newly stops, so the upgrade notes must say so before the change is merged.

**Changes**

- Start fresh test containers with the commands in tests/connectors/conftest.py LOCAL_HINTS: mongo:8 on port 57017 and SQL Server 2022. h37-mssql holds port 51433 and refuses the documented password, so use another free port, such as 51434, and leave that container alone.
- Start MariaDB with the MySQL command, the image mariadb:11.4 and another free port, such as 53307. LOCAL_HINTS has no MariaDB line. MySQL 8.4 already runs on port 53306.
- Never use the MongoDB containers on ports 27017 and 37017; they belong to other projects. Afterwards remove only the containers this phase started.
- Add a connector case for the SQL engines that records the SQL sent during preflight. It asserts no COUNT over the Source table, and the right answer for a filled and an empty table.
- Add a helper that creates an unusable cursor index: hashed and partial for MongoDB, filtered for SQL Server. Check that later inserts still work with the filtered index, since SQL Server needs certain session settings for it.
- Add cases on MongoDB and SQL Server: an unusable cursor index gives both new notes and no changed-rows count, and a small backfill on an unapproved heavy table is refused in dev.
- For MySQL and MariaDB, test the index function directly with a FULLTEXT index on a text column, since a date cursor cannot have one. These engines have no partial indexes.
- Prove the not-null case on real SQL Server and MongoDB: create the index, read the query plan of the changed-rows filter, and assert it uses that index.
- Keep the engine name in every new test id, so the CI filters -k mysql, -k mssql and -k mongodb select it.
- Run the connector suite on all four databases. If a real engine differs from ADR-0018's text or known limits, correct the rule or the text here.
- Add a README section 'Upgrading from 0.17.0' above the 0.16.0 one, opening with 'This is not published yet. It comes with the release after 0.17.0'. Horizon 60 did the same in its feature PR (commit 427c2fc), and the release horizon replaces that wording.
- Say in that section: big SQL tables are no longer counted before a Sync; an unusable cursor index now gives the note; a small backfill on a big table without approval can newly stop outside stage and prod. Give the two ways out: add a usable index on the Source, or a heavy: approval that a person agreed to.
- Add a short '0.17.0 to the release after it' line to the list in docs/playbooks/upgrade-a-server.md, linking to the README section. Change 'a cursor without an index' at README.md:808 to 'without a usable index'.
- Run the full unit suite with coverage, ruff, the identifier guard and the site build. Change no version number.
- Commit on the feature branch, then ask the user before pushing. After they agree, push, open the pull request with the backfill change stated in its text, and wait until every CI job is green. Do not merge or release.

**Files / areas**

- tests/connectors/test_heavy_reads.py
- tests/connectors/test_checks_and_breaking_changes.py
- tests/connectors/dialects/mongodb.py
- tests/connectors/dialects/mssql.py
- tests/connectors/dialects/mysql.py
- README.md
- docs/playbooks/upgrade-a-server.md
- docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md
- src/adops/infrastructure/source_statistics.py (only if a real engine differs)
- src/adops/infrastructure/mongo_source.py (only if a real engine differs)
- tests/unit/infrastructure/test_source_statistics.py (only if a real engine differs)
- tests/unit/infrastructure/test_mongo_source.py (only if a real engine differs)

**How to verify**

- Real MySQL, MariaDB and SQL Server show no count before a Sync: A connector case with source_kind mysql and mssql records the statements sent during preflight only, and asserts no count( over orders.
- Real unusable indexes give the notes, no count and a dev refusal: On MongoDB (hashed, and partial on another condition) and on SQL Server (filtered on another condition) a second Incremental run has both new notes, and no changed-rows count is sent.
- Real query plans back the not-null exception: A MongoDB connector test creates a partial index with {updated_at: {$exists: true}}, runs explain on the {updated_at: {$gte: <datetime>}} filter and asserts an index scan using that index's name.
- Users can read what changes and what to do: README.md has a section 'Upgrading from 0.17.0' above 'Upgrading from 0.16.0' that opens by saying it is not published yet and comes with the release after 0.17.0.
- The pull request is open, green and limited to this work: The branch was pushed only after the user said yes in the session that ran this phase.

**Done when:** An open pull request with green CI that carries both changes, their real-database tests and the upgrade note, and every check under *How to verify* passes its bar.

**Depends on:** Replace the row count with a one-row check, Accept only indexes that serve the cursor filter

**Guards**

- g1: run the unit suite with coverage and the Postgres DSN before the push; any src fix found here gets its own unit test.
- g3: keep container DSNs and addresses out of README, playbook and ADR text; the pre-commit hook stays on.
- g4: run identifier_guard.py over all tracked files before the push.
- g5: new cases keep the engine name in their ids and add only a few runs; the jobs take 2 to 5 minutes of their 15.
- g6: no e2e test changes here; both e2e jobs must be green on the pull request.
- g7: run ruff check and keep lines within 100 characters.
- g10: run build_site.py after the playbook and ADR edits; the text says the change is not published yet, because the site goes live on merge.

**Rollback:** Close the pull request and delete the pushed branch. Nothing is released, and main is unchanged.

<details><summary>Reference: full grading rubric</summary>

**Real MySQL, MariaDB and SQL Server show no count before a Sync** (`real-engines-preflight-proof`, minimum 8)

The connector tests prove on each real SQL engine that preflight sends no count over the Source table and still tells empty from filled. 10: the same case runs on both SQL kinds, and MariaDB, with filled, empty and missing tables. 8: filled and empty are covered on all three databases. Below 8: an engine is skipped or only the result is checked.

Pass:

- A connector case with source_kind mysql and mssql records the statements sent during preflight only, and asserts no count( over orders.
- The same case asserts has_rows True for the seeded table and False after truncate.
- uv run pytest tests/connectors passes with -k mysql against MySQL 8.4, again with -k mysql against MariaDB 11.4, with -k mssql against SQL Server 2022, and with -k mongodb against MongoDB 8.
- test_an_empty_source_table_raises_empty_source_table_error passes without being edited.

Fail examples:

- The assertion looks for lowercase 'select count' with one exact spacing, so a count written another way is missed.
- MariaDB is forgotten, because it has no dialect module of its own and no line in LOCAL_HINTS; it is first run in CI.

**Real unusable indexes give the notes, no count and a dev refusal** (`real-unusable-index-behaviour`, minimum 8)

Indexes created on real databases, not fake descriptions, are judged unusable and lead to the documented result. 10: MongoDB hashed and partial, SQL Server filtered, and MySQL and MariaDB FULLTEXT are all created for real and also paired with a usable one. 8: each listed index is covered once. Below 8: a listed engine has only unit tests.

Pass:

- On MongoDB (hashed, and partial on another condition) and on SQL Server (filtered on another condition) a second Incremental run has both new notes, and no changed-rows count is sent.
- On the same two engines, a backfill whose window is within the two-row limit, on an unapproved table over the limit, fails in dev with the Heavy Read refusal. The same backfill with a plain index passes.
- On MySQL and MariaDB a FULLTEXT index led by a text column gives False from the index function, and a plain index on that column gives True.
- Rows inserted after the filtered index was created are loaded by the next run.
- Each new test id contains mysql, mssql or mongodb, so 'pytest --collect-only -k <engine>' lists it.

Fail examples:

- The first dev load is itself refused, because the table is over the limit and unapproved, and the test takes that refusal for the backfill's. It must first load with an approval and then drop it.
- The backfill window holds three rows, over the two-row limit, so it is refused with a good index as well and proves nothing about the index.
- The new test is parametrized without the engine in its id, so no CI job selects it.

**Real query plans back the not-null exception** (`not-null-index-plan-proof`, minimum 7)

The one accepted kind of partial index is kept only for engines whose own plan shows it serves the changed-rows filter. 10: the plan is taken for the same filter shape and value type that adops sends, and the index is named in it. 8: the plan names the index. Below 8: only the index function's answer is checked.

Pass:

- A MongoDB connector test creates a partial index with {updated_at: {$exists: true}}, runs explain on the {updated_at: {$gte: <datetime>}} filter and asserts an index scan using that index's name.
- A SQL Server connector test creates a filtered index WHERE updated_at IS NOT NULL, reads the plan of the updated_at >= value filter and asserts that index's name.
- In the same tests cursor_indexed gives True for that index, so the text the engine really reports is matched.
- If an engine's plan does not use the index, the rule rejects it there, a unit test covers that, and ADR-0018 says so.

Fail examples:

- On a three-row table SQL Server prefers to scan the clustered index, and the test is weakened to 'a plan came back' instead of making the choice clear with more rows, a covering count or an index hint.
- The plan is read for a literal value, while adops sends a bound parameter, and the difference is not noted.

**Users can read what changes and what to do** (`upgrade-text-tells-the-truth`, minimum 8)

The README and the Server upgrade playbook warn that a backfill can newly stop and give both ways out, without claiming a release that does not exist. 10: a user can find their own case and copy the fix. 8: all three changes and both ways out are present. Below 8: the newly stopped backfill is missing or hidden.

Pass:

- README.md has a section 'Upgrading from 0.17.0' above 'Upgrading from 0.16.0' that opens by saying it is not published yet and comes with the release after 0.17.0.
- The section says that big SQL tables are no longer counted before a Sync, that an index that cannot serve the cursor filter now gives a note, and that a small backfill on a big unapproved table can newly stop everywhere except stage and prod.
- It names both ways out: a usable index on the Source, or a heavy: approval that a person agreed to.
- docs/playbooks/upgrade-a-server.md has a line for 0.17.0 to the release after it that links to that README section, and the link's anchor matches the heading.
- The Heavy Reads bullet in README.md says 'without a usable index', and no version number changes in src/adops/__init__.py or pyproject.toml.

Fail examples:

- The text says 'a backfill may be stopped in dev', although every Environment except stage and prod is affected, a pull request's Branch included.
- The section recommends adding a heavy: line without saying that a person must agree to the read first.
- The playbook link uses an anchor made from a different heading, so it opens the top of the README.

**The pull request is open, green and limited to this work** (`pull-request-reviewable-and-green`, minimum 8)

No release or version bump; the push needs the user's yes. The result is one open pull request whose last commit passed every CI job. 10: the diff holds only this work and the description leads with the behaviour change. 8: green, open and complete. Below 8: a job is red, skipped or still running, or an unrelated file is included.

Pass:

- The branch was pushed only after the user said yes in the session that ran this phase.
- gh pr checks shows every job passed for the newest commit, including both connector-mysql jobs, connector-mssql, connector-mongo, connector-community and both e2e jobs.
- The pull request is open and not merged, and its description states that a small backfill on a big unapproved table with an unusable cursor index can newly stop outside stage and prod.
- git diff --name-only main...HEAD lists no .DS_Store file and no docs/roadmaps/.tmp file, and no v* tag was created.
- Only the database containers started in this phase were removed; h37-mssql and the MongoDB containers on ports 27017 and 37017 are still running as before.

Fail examples:

- A fix is pushed after the green run, and the phase is reported done on the older commit's result.
- git add -A brings in the already changed tests/.DS_Store.
- A connector fix changes src without its own unit test, so the coverage job turns red only on the pull request.

Hint: The likely failure is a backfill test that is refused for the wrong reason; load first with an approval, keep the window within two rows, and run the same backfill with a plain index as the passing control.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| SourceFacts.row_count readers and builders | The only reader in src is _empty_in_source (src/adops/domain/checks.py:267, `row_count == 0`; the field is at :121). Builders: SQL source_reads.py:40 and :46-53 (exact COUNT); Mongo mongo_feed.py:120, :140-144 (rows walked) and :149-153 (count_documents({})); Community community_feed.py:63 and :89 (row_count stays None); run_pipeline.py:149 (NOT_IN_SOURCE); test fakes tests/unit/application/fakes.py:204 and :210. accept_schema.py:166 builds nothing: it calls the same sync.preflight. So do run_pipeline.py:468 and :568. | src/adops/infrastructure/source_reads.py | One edit in _source_facts covers all three SQL preflight calls. Keep three states: None = not measured (passes), empty (fails), has rows (passes). |
| Emptiness shape and tests that assert counts | For SQL, only tests/unit/infrastructure/test_dlt_sync.py:640 asserts exact non-zero preflight counts (orders 3, customers 3). Lines :459 and :588 assert 0. Mongo tests assert exact counts (test_mongo_feed.py:59,324,341,358,373,382,389; test_mongo_batches.py:212). Domain and application tests build facts with row_count=0/1/3/None (test_checks.py:239-312; test_run_pipeline.py:260,4298,4803; test_sampled_pii_notes.py:174). | tests/unit/infrastructure/test_dlt_sync.py | Smallest diff: keep row_count and return 0 or 1 from the probe, which breaks only test :640 but makes the name untrue for SQL. Cleaner: a separate optional emptiness field that SQL sets, with row_count left for Mongo; the domain rule then reads both. The plan should pick one explicitly. |
| Exact count at load is shared | _source_row_count is also imported by sql_table_load.py:35 and called at :83 (direct Full Refresh) and :130 (Staging Copy). It feeds LoadFacts.source_rows, which row_count_matches judges at checks.py:298-301. Incremental SQL loads take no source count, so the preflight COUNT is their only one. | src/adops/infrastructure/sql_table_load.py | Add a new probe function and leave _source_row_count unchanged. test_dlt_sync.py:203 already guards the exact load count. |
| conflict: a missing usable index can stop a backfill | A run stop is possible through backfill. With cursor_indexed False the window is not counted (source_statistics.py:80, mongo_feed.py:174). _window_within(None) is then False (heavy_read.py), so judge_heavy_read falls back to the whole table size. A small backfill window on a big table that was LIGHT becomes UNAPPROVED or STALE, and that is a Heavy Read Stop everywhere except stage and prod. | src/adops/domain/heavy_read.py | This is the existing no-index rule, but it contradicts 'a missing usable index stays a note' for tables whose index is newly rejected. Ask the user or record it in the ADR and PR text, and add a test for the chosen behaviour. |
| heavy_facts flow: cursor_indexed False versus None | Neither value counts changed rows. On a cursor run with a saved cursor both give SIZE_UNKNOWN and no Heavy Read Slot. False adds two notes: '<t>: changed rows this run unknown; they are not counted without an index on the cursor' and '<t>: cursor <c> has no index on the Source; every Incremental run scans the whole table to find changed rows'. None adds one: '...changed rows this run unknown; Source statistics could not be read'. A user with a hash or partial index newly sees the two False notes on each cursor run, never the 'unplanned big Incremental' note, and such a big run no longer takes the slot. A first run gets only the second note extra; its size verdict and slot do not change. | src/adops/domain/heavy_read.py | The words 'has no index' (heavy_read.py:415-419 and about :403) become untrue for a hash or partial index. Plan a wording change such as 'no usable index', and update the exact strings in tests/connectors/test_heavy_reads.py:43 and :47 and in the unit tests. |
| SQLAlchemy 2.1.9 reflection: Postgres | get_multi_indexes (sqlalchemy/dialects/postgresql/base.py:5390-5548) sets dialect_options postgresql_using only when the method is not btree (:5521-5528), postgresql_where for a partial index (:5529-5532) and postgresql_invalid=True (:5541-5542). Descending is in column_sorting (:5491-5506). Expression keys are None in column_names, with the text in 'expressions' (:5466-5473). INCLUDE columns are visible as postgresql_include and are cut out of column_names (:5441-5458, :5534). A non-default operator class is in postgresql_ops (:5479-5489). Primary-key indexes are left out (:5364). | .venv/lib/python3.12/site-packages/sqlalchemy/dialects/postgresql/base.py | Postgres needs no catalog query. Accept when postgresql_using is absent or 'brin', with no postgresql_where and no postgresql_invalid. Decide on postgresql_ops: from general Postgres knowledge, text_pattern_ops does not serve a plain >=. |
| SQLAlchemy 2.1.9 reflection: MySQL and MariaDB | get_indexes (mysql/base.py:3509-3557) returns only name, column_names, unique, and dialect_options <dialect>_prefix = FULLTEXT or SPATIAL (:3530-3531), _with_parser and _length. The key prefix is self.name, so handle both mysql_ and mariadb_. DESC and USING HASH are parsed but dropped. I ran the installed parser on sample SHOW CREATE lines: INVISIBLE is parsed and dropped, so it looks usable. A MariaDB IGNORED line does not match, so that index is omitted with an 'Unknown schema content' warning, which gives the right answer. An expression key is dropped: ((year(`u`)),`id`) gives column_names ['id'], so `id` wrongly looks like the leading column. VECTOR only warns and looks like a plain key. | .venv/lib/python3.12/site-packages/sqlalchemy/dialects/mysql/base.py | Reflection covers FULLTEXT and SPATIAL. Invisible, MEMORY-engine hash and leading-expression indexes need a catalog query (information_schema.statistics) or a recorded limit. MySQL has no partial indexes, so there is no such case to test. |
| SQLAlchemy 2.1.9 reflection: SQL Server | _fetch_multi_indexes (mssql/base.py:4619-4697) always sets mssql_include. It sets mssql_clustered only for types 1, 2, 5 and 6 (:4652-4655), mssql_columnstore=True for 5 and 6 (:4656) and mssql_where for a filtered index (:4657-4658). Nonclustered hash (type 7), XML and spatial therefore show as a missing mssql_clustered key. is_disabled is never selected (:4542-4549) and descending is not reported. INCLUDE columns go to mssql_include, except on a nonclustered columnstore, where they are in column_names (:4684-4689). The primary key gives only mssql_clustered true/false (:4312-4314), so a hash primary key looks like a normal nonclustered one. | .venv/lib/python3.12/site-packages/sqlalchemy/dialects/mssql/base.py | Accept when mssql_clustered is present, with no mssql_columnstore and no mssql_where. Disabled indexes and hash primary keys need a sys.indexes query or a recorded limit. Columns are ordered by key_ordinal (:4614); by SQL Server's documented catalog rules an implicit partitioning column has ordinal 0 and would come first. I did not test that. |
| pymongo 4.20.2 index_information | It returns listIndexes output unchanged: 'key' becomes a list of (field, direction) and every other option is kept; only 'name' is popped (pymongo/synchronous/collection.py:2612-2618). So partialFilterExpression, hidden, sparse, collation and similar appear as top-level entries when the server sends them. Directions keep their BSON type: a local encode/decode gave float for 1.0 and Int64 (an int subclass) for a long; 'hashed' stays a string. From MongoDB knowledge, not run here: 2dsphere and text are strings, a text index stores _fts/_ftsx keys, a wildcard key is '$**', and _id_ is [('_id', 1)] with no partial or hidden option. | .venv/lib/python3.12/site-packages/pymongo/synchronous/collection.py | Test direction with isinstance int or float, never `== 1` or `in (1, -1)` by type. Requiring every key in the index to be numeric also rejects compound text and 2dsphere indexes led by the cursor; it would also reject cursor + hashed, which costs only a spare note. Reject partialFilterExpression and hidden, accept sparse, and decide on collation. |
| Current index checks to change | SQL cursor_indexed (source_statistics.py:124-128) looks only at the first column of the primary key and of each index. Mongo cursor_indexed (mongo_source.py:142-150) checks only index['key'][0][0]. SQL maps SQLAlchemyError to None through _attempt; Mongo maps OperationFailure to None. Any other exception becomes UNMEASURED in heavy_reads._measure. | src/adops/infrastructure/source_statistics.py | Both fixes stay inside these two infrastructure functions; the Sync port and HeavyFacts do not change. Read reflected options with .get, because FakeInspector (test_source_statistics.py, get_indexes at :92) and SQLite may return no dialect_options. |
| Existing unit tests and Postgres coverage | test_source_statistics.py has the index table test at :211 (FakeInspector returns only column_names), SQLite cases at :294, and real-Postgres cases through the postgres_source fixture (:322, :375). These run in the CI unit job, which has a postgres:17 service. test_mongo_source.py:523-538 covers single, compound, second-key, _id and refused. FakeCollection.indexes in mongo_fakes.py is a plain dict, so new index shapes can be set directly. Preflight unit tests use a SQLite Source. | tests/unit/infrastructure/test_source_statistics.py | Extend FakeInspector to carry dialect_options. Add real-Postgres hash, partial, invalid, BRIN and INCLUDE cases in the unit job, plus a real-Postgres preflight probe case. The connector suite has no Postgres dialect. |
| Proving no COUNT(*) at preflight | No test or src file uses SQLAlchemy events (before_cursor_execute / event.listen). The nearest helper is RecordingConnection.counted() in test_source_statistics.py, which filters 'count(' plus 'FROM orders'. DltSync.preflight creates its own engine (dlt_sync.py:180). The Postgres size query also contains count(*), but over the catalog (source_statistics.py POSTGRES_SIZE). | src/adops/infrastructure/dlt_sync.py | Use a small fixture that listens on the sa.Engine class for before_cursor_execute and always removes the listener, or call _source_facts with a test engine. Capture only around preflight and match the Source table name, since heavy_facts and the load may legally count. |
| Connector heavy-read cases | tests/connectors/test_heavy_reads.py runs per engine through the source_kind fixture: no-index case :179, indexed case :191, backfill :206. The dialects are mongodb, mysql and mssql; MariaDB uses the mysql dialect in a second CI matrix entry. A missing DSN fails the test, never skips. Index helpers are create_cursor_index in dialects/sql.py:53-54 (plain CREATE INDEX) and dialects/mongodb.py:100-102 (create_index(field)). CI selects with -k mysql, -k mssql or -k mongodb. | tests/connectors/test_heavy_reads.py | Add a per-dialect 'create an unusable cursor index' helper: hashed or partial for Mongo, filtered for SQL Server. For MySQL/MariaDB a FULLTEXT index needs a text column, not the datetime cursor, so choose a fitting table or test at cursor_indexed level. Test names or ids must keep the engine name for -k. |
| Docs that state the rules | The index rule is in ADR-0018:13, ADR-0017:29 (count 'through its index'), GLOSSARY.md:405 (Unplanned Big Incremental Run) and GLOSSARY.md:412-413 (Cursor Index Warning), and briefly in README.md:808. ADR-0018:104 says the warning is only a Step note. My searches of docs/playbooks, site and src/adops/templates found no index rule beyond a seed comment in templates/demo/seed/01_shop.sql:36-38. I found no doc that says preflight takes an exact count; ADR-0013:3 only promises the Full Refresh row-count match after the load. | docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md | Update ADR-0018 and both GLOSSARY entries; README is optional. ADR-0013, the playbooks and the skill templates need no change for this. |
| guard g1, g3, g4, g5, g6, g7, g10: rules this change meets | g1 needs 100% line and branch coverage of src/adops with a Postgres DSN. g5 runs the connector jobs with a 15-minute limit each and g6 the e2e jobs. g7 is ruff with 100-character lines. g3 and g4 scan docs and Markdown for IPs, hosts and account ids. g10 rebuilds the site and checks links when ADRs or GLOSSARY.md change. | .github/workflows/ci.yml | Every new per-dialect branch must be reached by unit tests with fakes, since connector jobs do not feed the coverage gate. Keep DSNs and addresses out of the ADR text. g2 (pure domain) is met if index logic stays in infrastructure. I found no missing guard. |
| needs: a dialect-neutral one-row query | present. sa.select(sa.literal_column('1')).select_from(sa.table('orders')).limit(1) compiled with the installed SQLAlchemy to 'SELECT TOP 1 1 FROM orders' on SQL Server, 'LIMIT 1' on MySQL and Postgres, and 'LIMIT 1 OFFSET 0' on SQLite. It was compiled only, not run on the databases. | src/adops/infrastructure/source_reads.py | No per-dialect SQL is needed. Execute it and test whether a first row came back. |
| needs: local databases for each engine | partly missing. Running and accepting the documented test login: h37-mysql (MySQL 8.4.13, port 53306) and adops-test-pg (Postgres 17, port 55432). h37-mssql (port 51433) is up but refuses the documented sa password (login failed, error 18456, tried today). No MariaDB or adops MongoDB test container is running; the mongo containers on 27017 and 37017 belong to other projects. Images for mariadb:11.4, mongo:8 and SQL Server 2022 are already pulled. | tests/connectors/conftest.py | Before the connector phase, start fresh SQL Server, mongo:8 (port 57017) and MariaDB containers with the commands in conftest.py LOCAL_HINTS. Do not point tests at the other projects' MongoDB. |
| needs: connector jobs that finish within 15 minutes | present. In CI run 52157938989 (0.17.0) the jobs took: mysql 2m28s, mariadb 2m41s, mongo 2m40s, mssql 3m33s, community 4m56s. The unit job took about 22 minutes and has no timeout set. | .github/workflows/ci.yml | There is ample room for a few more connector cases. Expect the unit job, not the connectors, to set the PR waiting time. |

## Repo guards this plan works under

| Id | Enforces | When | Source | Phases |
|---|---|---|---|---|
| g1 | 100% line+branch coverage of adops; Postgres tests need ADOPS_TEST_POSTGRES_DSN. | on pull request and push to main | .github/workflows/ci.yml (unit) + pyproject.toml [tool.coverage] | 1, 2, 3 |
| g2 | Domain may import only stdlib (minus os, sys, io, pathlib, time, etc.), pydantic, yaml and itself, and never reads the clock; application only stdlib (minus os, sys, io, pathlib, etc.), domain and itself. | unit job | tests/unit/application/test_application_purity.py, tests/unit/domain/test_domain_purity.py | 1, 2 |
| g3 | Blocks a commit when staged docs, site or *.md files hold a public IP, EC2 hostname, AWS account id or local .env value. | pre-commit | .githooks/pre-commit (core.hooksPath=.githooks) | 1, 2, 3 |
| g4 | The same Identifier Guard over all tracked files in scope. | on pull request and push to main | .github/workflows/ci.yml (unit), .github/workflows/pages.yml | 1, 2, 3 |
| g5 | The Connector Test Suite must pass on each real Source, 15 minutes per job. | on pull request and push to main | .github/workflows/ci.yml (connector-mysql x2, connector-mssql, connector-mongo, connector-community) | 1, 2, 3 |
| g6 | Both Docker e2e matrix jobs must pass, 30 minutes each. | on pull request and push to main | .github/workflows/ci.yml (e2e) | 1, 2, 3 |
| g7 | ruff rules E, F, W, I, B, UP; line length 100. | on lint | pyproject.toml [tool.ruff], .github/workflows/ci.yml (unit) | 1, 2, 3 |
| g8 | uv.lock must match pyproject.toml. | on pull request and push to main | .github/workflows/ci.yml (every job) | — |
| g9 | A fixed list of Project template files must be in the wheel. | on pull request and push to main | .github/workflows/ci.yml (unit) | — |
| g10 | The site build and link check must pass; the site is deployed on push to main. | on push to main | .github/workflows/pages.yml | 1, 2, 3 |
| g11 | The tag must equal v + __version__; a pushed v* tag publishes to PyPI. | on tag v* | .github/workflows/release.yml | — |

## Out of Scope

- Removing or estimating the exact count at load: row_count_matches needs an exact, independent number.
- Removing MongoDB's count of documents that lack the cursor: the cursor_field_present Check reports that number. The unfiltered whole-collection count is removed.
- Changing how MongoDB Full Refresh preflight reads documents: that read is the load itself.
- Merging the two preflight calls into one: the second follows a reload decision, and the probe makes it cheap.
- Adding a new stop for a missing usable index: it stays a note; only the existing backfill rule can stop a run.
- Changing heavy limits, approvals, the Heavy Read Slot or size statistics: they are separate decided rules.
- Creating or suggesting indexes on the Source: adops only reads Sources.
- Asking the database for a query plan (EXPLAIN): the task only needs index kind, partial and hidden state.
- Community Sources: nothing counts their rows and they are not judged as Heavy Reads.
- The Branch slice, Free-Space multiplier and other open questions: they are unrelated to these scans.
- Catalog queries for MySQL invisible or leading-expression indexes and SQL Server disabled or hash-primary-key indexes, MySQL MEMORY hash and VECTOR indexes, and SQL Server partitioning columns: not needed now; the user confirmed recording them as known limits.
- Judging MongoDB index collation against a text cursor: no known user has this, so it is a recorded limit.
- Accepting special but usable cases (BRIN minmax_multi, a MongoDB cursor index with a trailing hashed key): rare, and the cost is one spare note.
- Adding a MariaDB line to LOCAL_HINTS: not needed for this change; the MySQL command works with another image.
- The release and version bump: outside the task. The release horizon picks up the 'not published yet' section in README.md, the line in docs/playbooks/upgrade-a-server.md, and the 'release after 0.17.0' wording in ADR-0018 and GLOSSARY.md.

## Success Criteria

- On Postgres, MySQL/MariaDB and SQL Server, preflight (both calls in run_pipeline.py and the one in accept_schema.py) sends no COUNT(*) over the Source table, only a one-row probe, and source_not_empty gives the same verdict and message for empty, filled and missing tables. Full Refresh loads still get an exact, independent count for row_count_matches. An unusable index led by the cursor (for example hashed or partial on MongoDB; hash, partial, invalid, full-text or columnstore on SQL, where the engine has it) gives the Cursor Index Warning and no changed-rows count; a usable one still gives a count. Proof: 100% unit coverage, connector cases on real MySQL/MariaDB, SQL Server and MongoDB, Postgres cases in the unit job, and a pull request with green CI. A MongoDB Incremental preflight sends no unfiltered count_documents.
- Replace the row count with a one-row check: Preflight that reports has_rows without a full count of a SQL table, and with one filtered count instead of two on MongoDB, proved by unit tests that record the queries sent
- Accept only indexes that serve the cursor filter: A cursor-index rule on SQL and MongoDB Sources that accepts only usable indexes, with matching notes, unit tests and rule text
- Test on real databases and open the PR: An open pull request with green CI that carries both changes, their real-database tests and the upgrade note

## Candid Review

Verdict: Go. Biggest worry: A MongoDB full count survives on a wrong reason: phase 1 says cursor_field_present needs both counts, but it reads only documents_without_cursor (checks.py:273). count_documents({}) feeds just emptiness and 'cursor held' (mongo_feed.py:148). Fixed in phase 1 before the gate.

**Size checks**

- Source rows examined by one preflight; nothing is stored. Example size only: 20,000,000 rows, from the sample note in ADR-0018:13, not a measured table. SQL today 1 count x 20M = 20M rows; with the probe, 1 row returned (dead rows or a view can add reading). MongoDB Incremental: 2 counts x 20M = up to 40M index or document entries today and still after this plan; up to 20M if count_documents({}) goes. A reload runs preflight twice, doubling each. Limit: No storage limit applies because nothing accumulates. For scale, a read is heavy above 1,000,000 rows (heavy_read.py:14). — ok

## Alignment Preview

The user accepted the first preview, with the review changes already folded in:

- The unneeded MongoDB count is dropped.
- A partial index whose only condition is 'cursor is not null' counts as usable, if real query plans prove it.
- BRIN's cost is written down in ADR-0018.
- Phase 2 is made in two commits.

## Quality Gate

Lite path. One review pass: 0 blockers, 0 majors, 2 minor points below their bar (phase 2's dependency reason, three index limits missing from the list). Both were fixed in place, with four optional wording fixes. The fixes were not reviewed again. Phases 1 and 2 are at the upper edge of size. Final verdict: passed.

## Cost

7 helper calls (memory, analysis, discovery, steps, candid review, rubrics, final review) against a budget of 7–9.

## Full analysis

Domain shape: technical — The task changes how adapters measure Source tables and judge database indexes; no business rule or verdict changes.

| Term | Meaning |
|---|---|
| Preflight | The Source measurement made before a Sync loads anything, giving the facts the first Checks judge. |
| Emptiness Probe | A question to the Source that only learns whether a table has at least one row. |
| Exact Source Count | The full row count taken at load of a Full Refresh and used by row_count_matches. |
| source_not_empty | The built-in Check that stops a Sync when the Source table has no rows. |
| Changed-Rows Query | The filter an Incremental read uses: cursor at or after the saved cursor. |
| Usable Cursor Index | An index led by the cursor whose kind and state let it serve the Changed-Rows Query. |
| Cursor Index Warning | The note an Incremental table gets when its cursor has no Usable Cursor Index; it never stops a run. |
| Connector Test Suite | The shared tests in tests/connectors that prove each Source against a real database in CI. |

**Assumptions**

- Input: preflight counts through _source_row_count in source_reads.py; sql_table_load.py (:83 and :130) shares that function and keeps it.
- In src, only _empty_in_source reads SourceFacts.row_count, so SQL can report emptiness another way. Some unit tests assert exact preflight counts and will need updating.
- Domain rules stay pure: adapters measure, the domain gives the verdict. The Sync port signature does not change.
- Unmeasured emptiness stays distinct from empty: Community Sources leave row_count as None and must still not fail source_not_empty.
- Preflight may still run twice per run; with a cheap probe that is acceptable.
- A primary key led by the cursor stays usable, except where the engine shows it is not a range index.
- If index facts cannot be read, the answer stays unknown (None), never a failure.
- ADR-0018 and the Cursor Index Warning entry in GLOSSARY.md get a short update, since both say any leading index is enough.
- confirmed: fix the index check on both MongoDB and SQL Sources.
- confirmed: the work ends in a tested pull request; no release or version bump.
- confirmed: an index that cannot serve the query is treated exactly like no index, so a small backfill on a big unapproved table newly stops outside stage and prod; the upgrade notes must say so.
- confirmed: a partial index whose only condition is that the cursor is not null (or exists) is usable, if real query plans prove it; every other partial index counts as no index.
- confirmed: Postgres BRIN counts as usable although it can still scan a lot; hash, invalid and other kinds do not.
- confirmed: index states the libraries cannot show (MySQL invisible or leading-expression, SQL Server disabled or hash primary key) are documented limits, with no extra query.
- confirmed: a big Incremental run with an unusable index takes no Heavy Read Slot, as with no index today.
- A usable MongoDB index has numeric directions on every key and is not hidden; a sparse one is usable.

**Risks**

- Changing the shared _source_row_count in place would weaken row_count_matches at load; the probe must be separate.
- SourceFacts is shared by SQL, MongoDB and Community Sources; a careless change could turn 'not measured' into 'empty', or alter MongoDB's counts.
- SQLAlchemy 2.1.9 reflection shows Postgres method, WHERE and invalid flags, MySQL FULLTEXT/SPATIAL, and SQL Server filter and columnstore flags. The MySQL code read shows no invisible/ignored flag, and disabled SQL Server indexes were not checked; these may need a catalog query or a recorded limit.
- Existing Incremental tables with an unusable index will newly show the note and lose their changed-rows count. A big run then becomes 'changed rows unknown' and no longer takes the Heavy Read Slot. This follows the existing no-index rule but is a visible change.
- Being too strict would drop good indexes (descending, compound, sparse, unique) and add false notes.
- Index kinds differ by engine: InnoDB turns a hash index into a btree and MySQL has no partial indexes, so one shared connector case cannot cover all.
- A MongoDB text index stores its key as _fts, so a plain one is already rejected. The real gap is a compound text index with the cursor as prefix; tests need the real key shape.
- A MongoDB index with its own collation cannot serve a string cursor query; decide whether to reject it or record it as a limit.
- Even a usable index does not promise the database picks it, or that a wide range is cheap.
- The one-row probe can still be slow on a view or on a table full of dead rows, though it should not be worse than the count.
- The row probe must work on every dialect (SQL Server uses TOP, not LIMIT).
- The local SQL Server test container rejects its documented password (h58 discovery); recreate it before running those cases.
