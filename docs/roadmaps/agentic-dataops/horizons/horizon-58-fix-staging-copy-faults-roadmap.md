# Horizon 58 — Fix the faults in loading through the hidden copy

## Executive Summary

### 🎯 What are we trying to achieve?

Large tables load into a hidden copy first and become visible only after every Check passes (the Swap). This plan repairs six faults in that path, so that a reload really removes old personal data, an accepted column type change loads into an extra column, and no run can delete or wrongly replace another run's rows. Each fault gets a test that fails before its fix.

### 🧠 Why does this change need to happen?

adops moves rows into the visible table itself, so dlt (the loading library) never learns the table exists. After a stricter `pii:` setting the 'drop and reload' step then drops nothing; when a number column is hashed, the reload fails and the old plain values stay readable. Accepted type changes on SQL tables fail although the docs promise an extra column. Both were reproduced on DuckDB and Postgres on 2026-12-25; the other faults were read from the code. Small tables will use the same path in the next horizon, so it has to be safe first.

### At a glance

- **Phases:** 5
- **Complexity:** Medium
- **Main risk:** an unchanged column is mistaken for a type change and gets an extra column on every SQL table
- **Target:** 100% unit coverage, all 8 CI jobs green, merged only after the user's yes, no release
- **Testing focus:** tests that fail on today's code, both Warehouses, exact values, look-alike tables, forced parallel runs

## Implementation plan

### Order of work

```
Phase 1 — Remove old rows from tables dlt never recorded
        ↓  (phase 2 builds on the new table lookup)
Phase 2 — Add extra columns for accepted type changes
        ↓  (phase 3 also uses the lookup from phase 1)
Phase 3 — Replace the shared staging schema with private ones
        ↓  (phase 4 needs the option from phase 2 and the private schema from phase 3)
Phase 4 — Remove leftover loads before a staged load
        ↓  (phase 5 proves all four fixes on real databases)
Phase 5 — Test fixes on real Sources and document them
```

```mermaid
graph TD
  P1["Remove old rows from tables dlt never recorded (drop-and-empty-swap-only-tables)"]
  P2["Add extra columns for accepted type changes (variant-columns-from-real-column-types)"]
  P3["Replace the shared staging schema with private ones (own-staging-schema-per-step)"]
  P4["Remove leftover loads before a staged load (settle-leftover-loads-before-staging)"]
  P5["Test fixes on real Sources and document them (prove-and-document-staging-fixes)"]
  P1 --> P2
  P1 --> P3
  P2 --> P4
  P3 --> P4
  P1 --> P5
  P2 --> P5
  P3 --> P5
  P4 --> P5
```

### Phase 1 — Remove old rows from tables dlt never recorded

Technical ID: `drop-and-empty-swap-only-tables` · Drop-first reload and Child table lookup in the raw schema · infrastructure · small blast radius

**Goal** — Make a drop-first reload, and the replacement of a MongoDB collection, find their tables in the Warehouse itself instead of in dlt's own notes, so old personal data and stale list rows never survive. Result: raw_tables.py, a Warehouse-based table lookup used by both the drop-first reload and the MongoDB Swap, with tests on both Warehouses showing that no old value or stale list row survives.

**Why** — adops loads data with a library called dlt, which keeps its own list of the tables it created. Large tables are loaded into a hidden copy and then moved into the visible table by adops itself (the Swap), so dlt never learns that the visible table exists. When a personal-data setting changes, the 'drop and reload' step then drops nothing: the old plain values stay readable and every later run fails. For the same reason, a table made from a list inside MongoDB documents keeps stale rows when the list becomes empty.

**Changes**

- First write tests that fail today, on DuckDB and Postgres. (a) Load a SQL table only through the hidden copy and Swap, then hash its bigint column: today the reload fails with 'swap failed' and the plain values stay. (b) The same with a pii: drop column. (c) The same for a MongoDB collection with a hashed column in a Child table (a table made from a list inside a document). (d) Load a collection twice through the Swap only, the second time with empty lists: today the Child table keeps its old rows.
- Add raw_tables.py, the only new place with SQL for this. child_tables(client, table) lists the real tables of client.dataset_name from information_schema. It returns those where domain is_child_table(name, table) is true AND the table has dlt's _dlt_parent_id column, except tables that belong to a longer-named main table (a matching table without _dlt_parent_id, such as a separately synced orders__items).
- Add drop_loaded_table(client, table) to raw_tables.py: drop the main table and its child_tables with client.drop_tables, which already uses DROP TABLE IF EXISTS. Match on names after NAMING.normalize_table_identifier.
- In pii_reset.reset_table keep today's order: abort the unfinished load, sync_destination, then dlt's pipeline_drop when dlt has a schema. Then always call drop_loaded_table through warehouse_client(pipeline), also when default_schema_name is None. When dlt already dropped the table this changes nothing, so Community reloads behave as today.
- Keep test_the_reset_module_runs_no_sql_of_its_own passing: pii_reset only calls raw_tables.
- In document_load._load_staged_documents take yesterday's Child tables from child_tables on the visible raw schema, not from _loaded_types, and add the Child tables fed in this run as today.
- Test that nothing else is dropped or emptied: another Step's main table orders__items, that table's own Child tables, a table orders_archive, and a table with a matching name that has no _dlt_parent_id column.
- Test accept-schema in dev: DltSync.drop_tables_for_reload removes a Swap-only table and its Child tables, and the next staged load creates them again.
- Test self-repair: start from a table whose reload already failed under the old code (visible bigint column, pii change not yet saved). The next run drops it and loads only hashed values.
- Test that a second reset, a reset of a table that was never loaded, and a reset of a table loaded directly still behave as before.

**Files / areas**

- src/adops/infrastructure/raw_tables.py (new)
- src/adops/infrastructure/pii_reset.py
- src/adops/infrastructure/document_load.py
- tests/unit/infrastructure/test_raw_tables.py (new)
- tests/unit/infrastructure/test_pii_reset.py
- tests/unit/infrastructure/test_staging_load.py
- tests/unit/infrastructure/test_mongo_batches.py

**How to verify**

- No old personal value survives a drop-first reload: In tests/unit/infrastructure/test_pii_reset.py or test_staging_load.py, a SQL table loaded only with a staged load plus swap, then given `hash` on its bigint column, reloads without 'swap failed', and the test reads the visible column and finds only hashes. It runs on DuckDB and Postgres.
- Look-alike tables are never dropped or emptied: A test puts these beside `orders` in one raw schema: a separately synced main table `orders__items` (no _dlt_parent_id column), that table's own Child table `orders__items__tags`, a table `orders_archive`, and a table `orders__notes` without _dlt_parent_id. After resetting `orders`, all four still hold their rows.
- A list that became empty empties its Child table: In tests/unit/infrastructure/test_mongo_batches.py a collection is loaded twice through staged load plus swap only, never through a direct load. The second read has empty lists, and afterwards raw_shop.orders__items has 0 rows. It runs on DuckDB and Postgres.
- Running the reset again, or on nothing, is harmless: Resetting the same table twice, resetting a table never loaded, and resetting when the raw schema does not exist each finish without an error on both Warehouses.

**Done when** — raw_tables.py, a Warehouse-based table lookup used by both the drop-first reload and the MongoDB Swap, with tests on both Warehouses showing that no old value or stale list row survives. Every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g1: the phase ships tests for every new line and branch on DuckDB and Postgres; ADOPS_TEST_POSTGRES_DSN points at the running local test container
- g8: ruff rules and the 100-character limit are followed; uv run ruff check runs before finishing
- g6: existing connector cases must stay green; they run in CI on the pull request in the last phase
- g7: no e2e test changes; both Docker e2e jobs run on the pull request in the last phase

**Rollback** — Revert the commit. Tables already dropped are read again from the Source by the next run.

<details><summary>Reference: full pass criteria</summary>

| Check | Rule | Pass criteria | Failure examples | Min score |
|---|---|---|---|---|
| No old personal value survives a drop-first reload | From the user's answers: 'Fix these faults first' and 'pii reloads stay drop-first'. A table filled only by a Swap must really be dropped by the reload, and the next load must hold only treated values. 10 = every table shape below is proven by reading the visible rows on both Warehouses; 8 = all shapes are proven, but one is checked only by column type or row count; below 8 = one shape or one Warehouse is untested. | In tests/unit/infrastructure/test_pii_reset.py or test_staging_load.py, a SQL table loaded only with a staged load plus swap, then given `hash` on its bigint column, reloads without 'swap failed', and the test reads the visible column and finds only hashes. It runs on DuckDB and Postgres.<br>The same kind of test exists for `drop` on a column (the column is absent afterwards) and for a hashed column in a MongoDB Child table such as orders__items.<br>One test calls DltSync.drop_tables_for_reload for a Swap-only MongoDB collection, asserts that the main table and its Child tables are absent from information_schema.tables, and then loads them again through a staged load.<br>One test starts from the state a failed old-version reload leaves (visible bigint column with plain values, hash setting active). The next reload and load succeed and no plain value is left.<br>With src/ taken from the commit before the phase, the new hash test fails; with the phase's src/ it passes. | reset_table still returns early when pipeline.default_schema_name is None, so a Step whose every table is Swap-only drops nothing, while a test that first did one light load passes.<br>The main table is dropped but orders__items stays, because Child tables are looked up after the main table's drop through dlt's schema.<br>The test asserts only that the reload raised no error and never reads the rows. | 9 |
| Look-alike tables are never dropped or emptied | Dropping by name is destructive, so the lookup must pick only the table and its real Child tables. 10 = every look-alike below sits in one schema with rows, and its rows are compared before and after both a drop and a Swap; 8 = all look-alikes are covered for the drop and the main ones for the Swap; below 8 = any look-alike is untested or lost. | A test puts these beside `orders` in one raw schema: a separately synced main table `orders__items` (no _dlt_parent_id column), that table's own Child table `orders__items__tags`, a table `orders_archive`, and a table `orders__notes` without _dlt_parent_id. After resetting `orders`, all four still hold their rows.<br>The same look-alikes keep their rows after a staged MongoDB load and Swap of `orders`.<br>A table with the same name in another schema (another Source's raw schema or a Branch's) is untouched, because the lookup filters on client.dataset_name.<br>A table declared with a mixed-case name (for example `OrderLines`) is found and dropped under its normalized Warehouse name. | is_child_table alone decides, so another Step's main table `orders__items` is dropped.<br>`orders__items` is spared, but `orders__items__tags`, which has _dlt_parent_id, is dropped as a grandchild of `orders`.<br>The name filter uses SQL LIKE 'orders__%', where _ matches any character, so orders_archive is taken too. | 9 |
| A list that became empty empties its Child table | A Swap-only collection must replace its Child tables too, in the same Swap. 10 = one-level and nested Child tables are covered on both Warehouses, with a failed Check keeping yesterday's rows; 8 = one-level lists are proven on both Warehouses; below 8 = the test table was ever loaded directly, so it does not show the fault. | In tests/unit/infrastructure/test_mongo_batches.py a collection is loaded twice through staged load plus swap only, never through a direct load. The second read has empty lists, and afterwards raw_shop.orders__items has 0 rows. It runs on DuckDB and Postgres.<br>A nested Child table (orders__items__opts) is emptied as well.<br>When the second staged load is discarded instead of swapped, the Child table still holds yesterday's rows. | The test does one light load first, so dlt already knows the Child table and the test passes on the old code too.<br>Child tables are looked up in the Staging Copy's schema instead of the visible one, so a table with no new rows is never listed. | 8 |
| Running the reset again, or on nothing, is harmless | A reload may run twice or on a table that does not exist, and dlt's own state must still be reset. 10 = repeat, missing-table, missing-schema and Community cases are all tested and pii_reset.py stays free of SQL; 8 = the existing reset tests pass unchanged and the missing cases are tested; below 8 = an existing reset test was weakened. | Resetting the same table twice, resetting a table never loaded, and resetting when the raw schema does not exist each finish without an error on both Warehouses.<br>The existing tests in test_pii_reset.py pass without edited assertions, including test_the_reset_module_runs_no_sql_of_its_own, the lost-local-folder test and the Incremental cursor test.<br>tests/unit/infrastructure/test_dlt_sync_community.py passes with no change to its assertions. | The unconditional drop runs before pipeline_drop, dlt then fails on a table it expects, or it keeps the saved Incremental cursor so old rows are not read again.<br>information_schema is queried through a client that raises when the dataset does not exist. | 8 |

Healer hint: Most likely a look-alike table is dropped, or the default_schema_name early return stays in reset_table: decide Child tables from _dlt_parent_id plus the longest matching main table, and always call drop_loaded_table.

</details>

### Phase 2 — Add extra columns for accepted type changes

Technical ID: `variant-columns-from-real-column-types` · Column type changes in SQL and MongoDB loads · infrastructure · medium blast radius

**Goal** — When a person accepts a column type change on a SQL or MongoDB table, load the new values into <column>__v_<type> beside the old column, on direct and hidden-copy loads and on every later run. Result: SQL and MongoDB loads that put accepted type changes into <column>__v_<type> on both load paths, proven on both Warehouses together with a test that no unchanged column of any type ever gets one.

**Why** — The docs promise that after an accepted type change the old column stays and new values go into an extra column, for example amount__v_text. SQL tables never did this, so the load fails when the new values do not fit, and on DuckDB a failed direct load even leaves the visible table empty. MongoDB does it only for tables dlt itself created, not for tables filled only by the Swap.

**Changes**

- First write tests that fail today, on both Warehouses, for direct and staged loads: a SQL column goes from bigint to text with the value '10 EUR', and with the value '12' on Postgres staged. Also a MongoDB collection loaded only through the Swap whose field changes type.
- Add visible_types(client, tables) to raw_tables.py. It reads column_name, data_type, numeric_precision and numeric_scale of the visible raw tables from information_schema and translates each with dlt's own type mapper: client.capabilities.get_type_mapper().from_destination_type(...).
- Compare dlt's type names, never raw Warehouse names, integer widths, text lengths or timezone: varchar and character varying are both text, every integer width is bigint, jsonb and JSON are json. Fold 'wei' (dlt's name for NUMERIC(38,0)) into decimal on both sides. dlt silently calls an unknown Warehouse type 'text', so look the type up in the mapper's dbt_to_sct table first (after removing any '(...)') and leave out a type that is not there; Postgres json counts as json. A column with no known type on either side never gets an extra column.
- Decimals are the one size that counts: when the Source declares precision and scale and either its whole-number digits or its fraction digits exceed the visible column's, the column is retyped too. A Source that declares no size is skipped. Give the extra column <column>__v_decimal dlt's default size (38,9), or the Source's own when that is larger, so a later growth fits it. Test NUMERIC(6,2) to (12,2) and to (8,4) with the value 12.3456, then a second growth to (14,2), direct and staged on both Warehouses; a decimal that shrinks gets no extra column.
- Guard this with a test over every dlt data type (text, bigint with several precisions, double, decimal including precision 38 scale 0, bool, timestamp with and without timezone, date, time, binary, json) on both Warehouses: load the unchanged table twice, directly and staged, and assert that no column containing __v_ exists.
- In sql_table_load._resource compute the retyped columns: source hint type differs from the visible type, column names compared after NAMING.normalize_identifier. Skip columns that pii: drops or hashes; treat a redacted column as an ordinary one, as MongoDB does. Pass visible types into both _load_table and _load_staged.
- For each retyped column add a hint for <column>__v_<type> with the Source's new type, nullable. Rename the value in a row step that runs after the pii: step, so the Incremental cursor and the personal-data treatment still see the original name.
- Keep the old column in the load as an empty, nullable column with its OLD type. A planning trial on DuckDB showed that the hidden copy then has a matching column, so declared Checks can still measure it and the Swap copies NULLs of the right type. Its hint must keep nothing of the new type's precision, scale or timezone; test DECIMAL(20,0) replacing a bigint and replacing a timestamp column.
- Before the load call the existing _drop_not_null for the retyped columns. New rows leave the old column empty, and the same trial showed the load failing with a NOT NULL error without it. It already covers the visible table and dlt's merge staging table.
- Use visible_types in _load_documents and _load_staged_documents in place of _loaded_types, and let FedTable._hints also name the old column with its old type for each extra column. Leave _load_stream and community_feed.py on _loaded_types, so Community loads do not change.
- Handle the stuck leftover: in the planning trial, a direct load that failed on the type change left an unfinished package that dlt retried, and failed, on every run. Give _finish_pending_load a keyword never_replay (table names, default empty). When the package holds one of these tables or its Child tables, call abort_packages, which also moves the cursor back, and return a note. SQL and MongoDB callers pass the tables whose column types in the Step's dlt schema differ from visible_types; Community passes nothing.
- Do the same in DltSync._preflight_collection, which settles the leftover of a MongoDB Step with an Incremental table before the loaders run: compute the retyped tables of the whole Step (the Step's dlt schema types compared with visible_types) and pass them as never_replay before the cursor is read.
- Never give a SQL primary key an extra column: a retyped SQL key keeps its own column, by the user's choice. Test that a bigint key turned text holding '12' still loads directly on both Warehouses with no empty key, and that a key which does not fit fails as today; on the staged path yesterday's rows stay visible. MongoDB keys keep the behaviour they have today (extra column, then primary_key_not_null fails).
- Test later runs: a second and third run keep using the same extra column, and a Source column that goes back to its old type fills the old column again.
- Test that a type change whose new values happened to fit the old column (text '12' into bigint) now also uses the extra column. This follows the user's decision and is a visible change for Projects that accepted such a change earlier; record it for the docs phase.
- Test and record what a declared Check does after an accepted type change: on a Full Refresh table a not_null Check on the old column fails, and accepted_values on it passes without checking the new values.
- Correct the comments in accept_schema.py and run_pipeline.py that say a SQL key keeps its Variant Column path.
- When a Source decimal outgrows an existing <column>__v_decimal (for example (20,12) after (38,9)), fail the Step with a clear message that names the column; never round the value silently.

**Files / areas**

- src/adops/infrastructure/raw_tables.py
- src/adops/infrastructure/sql_table_load.py
- src/adops/infrastructure/document_load.py
- src/adops/infrastructure/mongo_feed.py
- src/adops/infrastructure/pending_load.py
- tests/unit/infrastructure/test_raw_tables.py
- tests/unit/infrastructure/test_dlt_sync.py
- tests/unit/infrastructure/test_staging_load.py
- tests/unit/infrastructure/test_mongo_feed.py
- tests/unit/infrastructure/test_mongo_batches.py
- src/adops/application/accept_schema.py (The comment in _key_retypes says a SQL key keeps its Variant Column path; after this phase a retyped SQL key keeps its own column, so the comment must be corrected (no logic change).)
- src/adops/application/run_pipeline.py (Same outdated comment about SQL keys in _key_retypes (no logic change).)
- src/adops/infrastructure/dlt_sync.py (_preflight_collection settles leftovers before an Incremental MongoDB read)
- tests/unit/infrastructure/test_dlt_sync_mongo_incremental.py (its test)

**How to verify**

- Accepted SQL retypes land in the extra column: Tests run on DuckDB and Postgres, each for a direct load and for a staged load plus swap: bigint turned text with the value '10 EUR' gives amount = NULL and amount__v_text = '10 EUR'.
- No unchanged column ever gets an extra column: One test loads a table with text, small, normal and big integers, double, decimal with a size, decimal without a size, decimal(38,0), bool, timestamp with and without timezone, date, time, binary and json columns twice, directly and staged, on both Warehouses. It asserts that information_schema.columns has no column name containing '__v_'.
- A decimal column that grows gets a column that fits: NUMERIC(6,2) to (12,2) and NUMERIC(6,2) to (8,4) with the value 12.3456 store the exact value in <column>__v_decimal, direct and staged, on DuckDB and Postgres.
- Primary keys, personal data and Community tables keep their behaviour: A SQL key turned from bigint to text with the value '12' loads directly on both Warehouses with no id__v_text column and no empty id. A key that does not fit fails the Step, and on the staged path yesterday's rows stay visible.
- A leftover from a failed type change does not block later runs: A test leaves an unfinished package holding the new type for a retyped column. The next run finishes without a manual step, returns a note naming the table, and all Source rows are in the visible table.

**Done when** — SQL and MongoDB loads that put accepted type changes into <column>__v_<type> on both load paths, proven on both Warehouses together with a test that no unchanged column of any type ever gets one. Every check under *How to verify* passes its bar.

**Depends on** — Remove old rows from tables dlt never recorded

**Guards**

- g1: every branch, including unknown Warehouse types and Postgres-only paths, is covered by unit tests on both Warehouses
- g6: existing connector cases stay green; the real-Source type-change cases are added in the last phase
- g8: uv run ruff check runs before finishing
- g7: no e2e test changes; both Docker e2e jobs run on the pull request in the last phase
- g3: accept_schema.py and run_pipeline.py get a corrected comment only, no new import

**Rollback** — Revert the commit. Extra columns already created stay in the Warehouse and are harmless; values loaded into them are not moved back.

<details><summary>Reference: full pass criteria</summary>

| Check | Rule | Pass criteria | Failure examples | Min score |
|---|---|---|---|---|
| Accepted SQL retypes land in the extra column | From the user's answers: 'Accepted SQL retype: new values go into a Variant Column, old column stays, on direct and staged loads, like MongoDB', also when the new values would have fitted the old column. 10 = first, second and third runs plus a return to the old type are proven on both paths and both Warehouses, for Full Refresh and Incremental tables; 8 = both paths and both Warehouses are proven with a later run; below 8 = a path, a Warehouse or later runs are missing. | Tests run on DuckDB and Postgres, each for a direct load and for a staged load plus swap: bigint turned text with the value '10 EUR' gives amount = NULL and amount__v_text = '10 EUR'.<br>The same holds for a value that would have fitted: '12' goes to amount__v_text, not to amount.<br>A second and a third run still use amount__v_text and create no further column such as amount__v_text__v_text. When the Source returns to bigint, new values fill amount again.<br>On an Incremental table, rows loaded before the change keep their value in amount, and the row loaded after it has amount NULL and amount__v_text filled, also when amount was NOT NULL before.<br>A MongoDB collection loaded only through the Swap puts a retyped field into its extra column, in the main table and in a Child table. | The comparison uses the Step's dlt schema, so the first run after the change works and a later run goes back to the old column.<br>The old column is left out of the hidden copy, so a declared Check on it fails with a missing column.<br>_drop_not_null covers the visible table but not dlt's merge staging table, so only the Incremental load fails. | 9 |
| No unchanged column ever gets an extra column | The most dangerous mistake is taking a different spelling of the same type for a type change, because it would hit every SQL table on upgrade. 10 = every dlt type and an unknown Warehouse type is loaded unchanged at least twice on both paths and both Warehouses, starting from both a direct and a Swap-only table; 8 = every type is covered on both paths and Warehouses; below 8 = a type is missing. | One test loads a table with text, small, normal and big integers, double, decimal with a size, decimal without a size, decimal(38,0), bool, timestamp with and without timezone, date, time, binary and json columns twice, directly and staged, on both Warehouses. It asserts that information_schema.columns has no column name containing '__v_'.<br>The same assertion holds when a table loaded directly is then loaded staged, and the other way round.<br>A visible column whose Warehouse type dlt does not know (for example uuid or inet on Postgres, UUID on DuckDB) gets no extra column when the Source reports text.<br>A visible Postgres `json` column is read as json, and a mixed-case Source column name is matched to its normalized Warehouse name. | decimal(38,0) is read back as dlt's 'wei' and compared with 'decimal', so it is split on every run.<br>DuckDB returns 'DECIMAL(18,3)', which is not a key of the type table, so the column is skipped as unknown and a real decimal retype is missed.<br>SQLite as the test Source declares no sizes, so the decimal cases never run although the test looks complete. | 9 |
| A decimal column that grows gets a column that fits | Confirmed by the user: growth of a decimal column's size counts as a type change and gets an extra column. 10 = growth of whole digits, of fraction digits and a second growth are checked by exact value on both paths and Warehouses, and shrinking or an undeclared size is shown to do nothing; 8 = all growth cases are exact; below 8 = any value is rounded or lost. | NUMERIC(6,2) to (12,2) and NUMERIC(6,2) to (8,4) with the value 12.3456 store the exact value in <column>__v_decimal, direct and staged, on DuckDB and Postgres.<br>A second growth to (14,2) loads into the same <column>__v_decimal with the exact value.<br>A decimal that shrinks, and a Source decimal with no declared size, create no extra column.<br>The kept old column has its old type: replacing a bigint or a timestamp column by DECIMAL(20,0) loads on both paths without a type error.<br>A Source decimal(20,12) arriving after <column>__v_decimal was created as (38,9) fails the Step with a message naming the column, on both paths and both Warehouses; no rounded value is stored. | Total digits are compared instead of whole and fraction digits apart, so (6,2) to (6,4) is missed and the two new fraction digits are rounded away.<br>The extra column gets dlt's default (38,9) even when the Source declares more fraction digits, so digits are cut off. | 8 |
| Primary keys, personal data and Community tables keep their behaviour | From the user's confirmed answers: 'a retyped SQL primary key keeps its own column; MongoDB keys keep today's behaviour' and 'Community behaviour is unchanged'. 10 = every case is asserted on column names and stored values; 8 = all cases are tested; below 8 = a treated value appears raw anywhere or a SQL key gets an extra column. | A SQL key turned from bigint to text with the value '12' loads directly on both Warehouses with no id__v_text column and no empty id. A key that does not fit fails the Step, and on the staged path yesterday's rows stay visible.<br>A column with pii `hash` or `drop` whose Source type changes gets no extra column. A `redact` column that changes type stores the redacted text in the extra column, never the raw text.<br>The Incremental cursor still advances when another column of the table is moved to its extra column.<br>A MongoDB collection whose _id type changes still fails the primary_key_not_null Check, as before the phase.<br>The assertions in test_dlt_sync_community.py and test_community_feed.py are unchanged and pass. The two comments that say a SQL key 'keeps its Variant Column path' (accept_schema.py and run_pipeline.py) are corrected. | The rename step is placed before the pii: step, so treatment looks for `note`, finds `note__v_text` and lets the raw text through.<br>The key is compared with table.primary_key before name normalization, so a key named `OrderId` gets an extra column.<br>_load_stream is switched to visible_types too, which changes Community loads. | 9 |
| A leftover from a failed type change does not block later runs | A load that failed under the old version must not be retried forever and must not cost rows. 10 = the stuck state is recreated for SQL and MongoDB and a leftover holding a Child table is covered; 8 = SQL and MongoDB recover on both Warehouses; below 8 = recovery needs a manual step. | A test leaves an unfinished package holding the new type for a retyped column. The next run finishes without a manual step, returns a note naming the table, and all Source rows are in the visible table.<br>For an Incremental table, the rows of the dropped package are read again (the final row count equals the Source's).<br>Calling _finish_pending_load without never_replay behaves as before: the existing pending-load tests pass with unchanged assertions.<br>A MongoDB Step with an Incremental table, whose leftover holds a retyped column and is settled during preflight, also finishes on the next run with every Source row present. | The check looks at the visible types only when the package's own schema change is empty, so a normalized but not loaded package is still replayed.<br>The package is dropped by deleting its folder instead of abort_packages, so the cursor stays ahead and its rows are lost. | 8 |

Healer hint: Most likely an unchanged column is split because one Warehouse spells its type differently (wei, DECIMAL(p,s), json): run the every-type test on both Warehouses first and compare only mapped dlt type names.

</details>

### Phase 3 — Replace the shared staging schema with private ones

Technical ID: `own-staging-schema-per-step` · Staging Copy and Swap · infrastructure · medium blast radius

**Goal** — Give each Step its own hidden schema and make the Swap safe, so one run cannot drop another run's copy, a failed clean-up cannot fail a finished load, and a lost copy cannot empty the visible table. Result: A Staging Copy that belongs to one Step only, with a Swap that never empties a table by mistake, proven by a forced two-process Postgres test and failure tests on both Warehouses.

**Why** — Two Pipelines that read the same Source can run at the same time on Postgres, and today both use one hidden schema. One run can delete the other's rows while cleaning up. If a copy is missing, adops treats that as 'the Source is empty' and silently empties the visible table. If only the clean-up fails after the new rows are already visible, the Step is wrongly reported as failed.

**Changes**

- First write tests that fail today. In test_parallel_runs_postgres.py start two processes for two Pipelines on one Source and use its Barrier and wait_once_at helpers to hold one run between listing the tables and DROP SCHEMA while the other finishes its load; both must end with their own rows. In test_staging_load.py make clear fail after the Swap committed, and drop the copy before the Swap of a load that reported rows.
- Change staging_schema(layout, source, pipeline, step) to return <branch prefix>heavy_<source>_<token>. The token is the first 5 lowercase base32 characters of a sha256 over Pipeline, Step and Source, joined with a character their names cannot contain.
- Make the name adops computes the name dlt creates: outside Branches dlt rewrites a dataset name that contains '-', '$' or '__' to single underscores, so turn enable_dataset_name_normalization off for the staging destination (warehouse_connections.py does this only for Branches today). Test that the schema dlt created is exactly staging_schema(...), inside and outside a Branch, on both Warehouses.
- Keep the token at 5 characters: 'heavy_' + source + '_' + 5 is exactly as long as 'raw_' + source + '_staging', the name the Branch budget already reserves. So MAX_IDENTIFIER_BYTES logic does not change and no Branch Environment is renamed. Add a test at the 63-byte limit. The Branch prefix stays first, so drop-branch still removes the schema.
- Replace the list-then-drop clean-up with one statement, DROP SCHEMA IF EXISTS <own schema> CASCADE. Only this Step uses the schema, and the Pipeline Lock stops a second run of the same Pipeline, so the race is gone. Remove the per-owner deletes from the _dlt_ tables, which are no longer needed.
- Handle an old heavy_<source> schema left by a run killed before the upgrade. When a Step opens its hidden copy, drop only that Step's own tables from the old schema with DROP TABLE IF EXISTS, and never drop the old schema itself, because an older adops version may still be loading there. An empty old schema may remain. Test that this Step's old table goes, that another Step's table stays, and the case where the old schema does not exist.
- Let DltSync remember the rows each staged table and Child table loaded: rows_loaded for the main table, rows_written for Child tables, 0 for yesterday's Child tables with no rows today. Pass this mapping to StagingCopy.swap instead of the bare list of Child tables.
- In _swap_table empty the visible table for a missing copy only when the load reported zero rows. Otherwise raise inside the transaction, so every table keeps yesterday's rows and the Step reports the existing fixed 'swap failed' message without driver text.
- In StagingCopy.swap ignore an error from the clean-up once the Swap has committed. The Step's next staged load drops the leftover before it starts. An error in the Swap itself is still reported.
- Update the literal heavy_shop names in test_staging_load.py and test_mongo_batches.py to use staging_schema, and turn the shared-schema test into one that shows two Steps with separate schemas.
- Keep staging_load.swap's four positional arguments (client, visible, staging, tables), because the recorders in tests/connectors/test_staged_loads.py and test_heavy_reads.py wrap it; let `tables` carry the row counts.

**Files / areas**

- src/adops/infrastructure/staging_load.py
- src/adops/infrastructure/dlt_sync.py
- src/adops/infrastructure/document_load.py
- tests/unit/infrastructure/test_staging_load.py
- tests/unit/infrastructure/test_mongo_batches.py
- tests/unit/infrastructure/test_parallel_runs_postgres.py
- tests/unit/infrastructure/test_warehouse_schemas.py (Calls staging_schema(layout, "shop") twice; the function now also needs the Pipeline and the Step.)
- tests/unit/domain/test_branch_environment.py (The existing home of the 63-byte Branch name tests; the limit test for the private staging schema name goes here or must match it.)
- src/adops/infrastructure/warehouse_connections.py (dataset name normalization off for the staging destination)

**How to verify**

- Two Pipelines on one Source cannot delete each other's copy: tests/unit/infrastructure/test_parallel_runs_postgres.py has a test with two processes, two Pipelines and one Source that holds one run at its clean-up while the other finishes its staged load. Both swap, both visible tables hold their own rows, and neither process reports an error.
- The private schema name survives dlt and fits Postgres: A test runs a staged load on both Warehouses, outside a Branch and in a Branch, and finds the exact string returned by staging_schema(...) in information_schema.schemata before the swap.
- A missing copy keeps yesterday's rows: A test drops the hidden copy after a load that reported rows and then swaps. SyncFailedError ends with 'swap failed', holds no driver text, and the visible table still has yesterday's rows. It runs on DuckDB and Postgres.
- A failed clean-up neither fails the Step nor leaves a trap: A test makes the clean-up fail after the commit. swap() raises nothing and the visible table holds the new rows.

**Done when** — A Staging Copy that belongs to one Step only, with a Swap that never empties a table by mistake, proven by a forced two-process Postgres test and failure tests on both Warehouses. Every check under *How to verify* passes its bar.

**Depends on** — Remove old rows from tables dlt never recorded

**Guards**

- g1: both Warehouses, the old-schema cases and the failure paths are covered; the race test runs on the Postgres test database
- g2: branch_environment.py is not changed; only a limit test is added
- g6: tests/connectors/test_staged_loads.py matches schemas with 'heavy_%', which still fits the new name
- g8: uv run ruff check runs before finishing
- g7: no e2e test changes; both Docker e2e jobs run on the pull request in the last phase

**Rollback** — Revert the commit. A leftover heavy_<source>_<token> schema can then be dropped by hand; no visible table depends on it.

<details><summary>Reference: full pass criteria</summary>

| Check | Rule | Pass criteria | Failure examples | Min score |
|---|---|---|---|---|
| Two Pipelines on one Source cannot delete each other's copy | From the task: 'no run can lose or wrongly replace another run's rows'. 10 = a forced two-process test proves the exact bad moment and shows both processes reached it; 8 = the interleaving is forced and both runs finish with their own rows; below 8 = the test only starts two runs and hopes they overlap. | tests/unit/infrastructure/test_parallel_runs_postgres.py has a test with two processes, two Pipelines and one Source that holds one run at its clean-up while the other finishes its staged load. Both swap, both visible tables hold their own rows, and neither process reports an error.<br>That test asserts that both processes reached the meeting point, like the existing `met` lists do, so it cannot pass without the overlap.<br>With src/ from the commit before the phase, the test fails.<br>Two Steps of one Pipeline on the same Source, and two Pipelines whose Steps have the same name, get different schema names. | The barrier is attached to a method the new clean-up no longer calls, so the test passes without ever pausing.<br>Pipeline, Step and Source are joined with '_' before hashing, so ('a_b','c') and ('a','b_c') share a schema. | 9 |
| The private schema name survives dlt and fits Postgres | The name adops computes must be the name dlt creates. dlt rewrites a dataset name containing '-', '$' or '__' to single underscores unless enable_dataset_name_normalization is off, which today happens only for Branches. 10 = the created schema is compared with staging_schema() for a normal and a Branch Environment, a collision with another Source is excluded, and the 63-byte edge is tested on Postgres; 8 = names match in both layouts and the length limit is tested; below 8 = the name is only compared with a string. | A test runs a staged load on both Warehouses, outside a Branch and in a Branch, and finds the exact string returned by staging_schema(...) in information_schema.schemata before the swap.<br>The staging schema of Source `shop` can never equal the staging schema of a Source named `shop_<five characters>`, and never starts with raw_ or ends with _staging.<br>For the longest Branch name and Source the budget allows, the staging schema name is at most 63 bytes, src/adops/domain/branch_environment.py is unchanged, and its existing expected Branch names are unchanged.<br>test_drop_branch_drops_the_branchs_staging_copy_and_keeps_stages in test_warehouse_schemas.py passes with the new signature. | The token is joined with '-' while dlt's name normalization stays on outside Branches: dlt creates heavy_shop_ab2c7, the Swap looks in heavy_shop-ab2c7, and every staged load fails.<br>Upper-case base32 characters or '=' padding end up in the name.<br>The token depends on Python's hash(), so it changes between processes and leftovers are never found. | 9 |
| A missing copy keeps yesterday's rows | A missing hidden copy may empty the visible table only when the read really had no rows. 10 = main and Child tables, all-or-nothing rollback and the honest empty read are each proven on both Warehouses; 8 = main and Child tables are proven on both; below 8 = any path can still empty a table whose load reported rows. | A test drops the hidden copy after a load that reported rows and then swaps. SyncFailedError ends with 'swap failed', holds no driver text, and the visible table still has yesterday's rows. It runs on DuckDB and Postgres.<br>The same holds when only a Child table's copy is missing, and when the second of two staged tables is missing: the first table also keeps yesterday's rows.<br>The existing tests for a Source table or collection that is now empty still end with 0 visible rows and no error.<br>The row counts reach the Swap: no staged table with an unknown count is silently treated as zero rows.<br>staging_load.swap still takes client, visible, staging and tables as four positional arguments with table names as the keys or items of the last, or the recorders in tests/connectors/test_staged_loads.py and test_heavy_reads.py are updated with it. | rows.get(table, 0) hides a name mismatch between the declared `OrderLines` and the loaded `order_lines`, so a lost copy still empties the table.<br>The error is raised after the first table was already committed. | 9 |
| A failed clean-up neither fails the Step nor leaves a trap | Once new rows are visible the Step has succeeded, and leftovers must go on the next run. 10 = clean-up failure, its later removal, a real Swap error and the old shared schema are all tested on both Warehouses; 8 = all but one of these are; below 8 = a Swap error can be swallowed or another run's table can be dropped. | A test makes the clean-up fail after the commit. swap() raises nothing and the visible table holds the new rows.<br>The next staged load of that Step drops the leftover, and no private schema remains after its swap.<br>An error inside the Swap itself is still raised as 'swap failed'.<br>With an old schema heavy_<source> holding this Step's table and another Step's table, a staged load removes only this Step's table (with its Child tables). With no old schema, nothing fails.<br>On failure paths before the Swap the visible table is unchanged, as in the existing discard tests. | The try block wraps both the Swap and the clean-up, so a rolled-back Swap is reported as success.<br>The local dlt folder removal is skipped when the Warehouse clean-up fails, so the next run replays it.<br>The old shared schema is dropped as a whole while an older adops version is still loading into it. | 8 |

Healer hint: Most likely every staged load ends in 'swap failed' because dlt normalizes the joining character to '_' outside Branches: turn off dataset name normalization for the staging destination and assert the schema name dlt really created.

</details>

### Phase 4 — Remove leftover loads before a staged load

Technical ID: `settle-leftover-loads-before-staging` · Pending Load Package handling · infrastructure · small blast radius

**Goal** — Make sure rows left behind by a killed run are never written into the visible table of a staged table before the Checks and the Swap. Result: A single settling step before every staged load that discards leftovers of staged tables, with tests on both Warehouses for SQL, MongoDB and mixed Steps.

**Why** — When a run is killed, dlt keeps the rows it already read in a local folder and writes them on a later run. For a table that now loads through the hidden copy this would put old, unchecked rows straight into the visible table. MongoDB does this today; SQL ignores the leftover, so it can appear many runs later.

**Changes**

- First write tests that fail today, on both Warehouses: leave an unfinished direct load of a Full Refresh table, then run it staged and stop before the Swap. For MongoDB the visible table must still hold yesterday's rows. For SQL the leftover must be gone, and a later direct run must not bring it back.
- In DltSync.sync, when the Step has staged tables, call _finish_pending_load once before the hidden copy is opened and before any table loads. Pass the staged tables in never_replay together with the retyped tables from the previous phase, and add the returned note to the Step's notes.
- In _sync_documents do the same once at the start of a staged Step when preflight has not settled the leftover already, and remove the settling call inside _load_staged_documents.
- In _preflight_collection, which settles leftovers before it reads an Incremental cursor, also pass the staged tables: the Step's Full Refresh tables whose names are in batched. Without this a mixed MongoDB Step would still write the leftover before the load starts. Add the staged names to the retyped set from the previous phase; do not replace it.
- Abort instead of writing the leftover: abort_packages also moves the Incremental cursor back. Test a mixed Step whose leftover holds an Incremental table's rows: with no staged table in the package it is finished as today, and after an abort the Incremental rows are read again, so none is lost.
- Add one clear note, for example 'Dropped an unfinished load for orders: this table now loads through a Staging Copy; the rows will be read again'.
- Test that Steps with no staged table, and Community Steps, settle leftovers exactly as before.

**Files / areas**

- src/adops/infrastructure/pending_load.py
- src/adops/infrastructure/dlt_sync.py
- src/adops/infrastructure/document_load.py
- tests/unit/infrastructure/test_staging_load.py
- tests/unit/infrastructure/test_mongo_batches.py
- tests/unit/infrastructure/test_dlt_sync_mongo_incremental.py

**How to verify**

- Leftover rows never appear before the Checks and the Swap: A test leaves an unfinished direct load of a Full Refresh collection holding a recognisable row, runs the Step staged, and reads the visible table before the swap: it holds exactly yesterday's rows and not that row. It runs on DuckDB and Postgres.
- Incremental rows sharing the Step are not lost: A mixed Step (one staged Full Refresh table, one Incremental table) whose leftover holds both ends with every Source row of the Incremental table, for SQL and for MongoDB.
- One settling step and one clear note: SyncResult.notes holds exactly one note that names the discarded table and says its rows will be read again, for SQL and for MongoDB, also when preflight did the settling.
- Steps without a staged table behave as before: Existing pending-load tests in test_dlt_sync.py, test_dlt_sync_mongo_incremental.py, test_dlt_sync_community.py and test_pii_reset.py pass with no edited assertions.

**Done when** — A single settling step before every staged load that discards leftovers of staged tables, with tests on both Warehouses for SQL, MongoDB and mixed Steps. Every check under *How to verify* passes its bar.

**Depends on** — Add extra columns for accepted type changes, Replace the shared staging schema with private ones

**Guards**

- g1: each new branch has a unit test on both Warehouses
- g8: uv run ruff check runs before finishing
- g6: existing connector cases must stay green; they run in CI on the pull request in the last phase
- g7: no e2e test changes; both Docker e2e jobs run on the pull request in the last phase

**Rollback** — Revert the commit. Discarded leftovers need no repair because their rows are read again from the Source.

<details><summary>Reference: full pass criteria</summary>

| Check | Rule | Pass criteria | Failure examples | Min score |
|---|---|---|---|---|
| Leftover rows never appear before the Checks and the Swap | Confirmed by the user: 'leftover rows of a killed run for a staged table are discarded and read again'. 10 = SQL, MongoDB, Child tables and mixed Steps are proven by reading the visible rows between load and Swap on both Warehouses; 8 = SQL and MongoDB are proven on both; below 8 = any kind can still write a leftover. | A test leaves an unfinished direct load of a Full Refresh collection holding a recognisable row, runs the Step staged, and reads the visible table before the swap: it holds exactly yesterday's rows and not that row. It runs on DuckDB and Postgres.<br>The same test for a SQL table also asserts that the Step's own pipeline has no pending data after the staged run, and that a later direct run does not bring the row back.<br>A leftover that holds only a Child table of a staged collection (orders__items) is discarded too.<br>Both an extracted and a normalized unfinished package are covered.<br>With src/ from the commit before the phase, the MongoDB test fails. | The test looks at the table only after the Swap, where the leftover has already been overwritten.<br>The package's tables are compared with the declared table names, not the normalized ones, so `OrderLines` is replayed.<br>Only SQL settles before the hidden copy is opened, and the MongoDB Step still replays inside its first light table's load. | 9 |
| Incremental rows sharing the Step are not lost | Discarding a package must move the Incremental cursor back so its rows are read again in the same run. 10 = mixed SQL and mixed MongoDB Steps are tested with and without a staged table in the package, checking rows and cursor; 8 = both kinds end with every Source row; below 8 = one kind is untested. | A mixed Step (one staged Full Refresh table, one Incremental table) whose leftover holds both ends with every Source row of the Incremental table, for SQL and for MongoDB.<br>When the leftover holds only the Incremental table, it is finished and not discarded, and no 'Dropped an unfinished load' note appears.<br>For MongoDB, the leftover is settled before the Incremental cursor is read in _preflight_collection, and the rows that run reads include those from the discarded package. | Preflight discards the package but the cursor was already read, so the run starts after the lost rows and they never arrive.<br>preflight passes only `table.name in batched` for the current Incremental table, which is never true, so the staged sibling is not known there. | 9 |
| One settling step and one clear note | A staged Step settles its leftover once, before the hidden copy is opened, and tells the reader. 10 = one place per Source kind, exactly one note, and the order is asserted; 8 = one note and correct order; below 8 = duplicate or missing notes. | SyncResult.notes holds exactly one note that names the discarded table and says its rows will be read again, for SQL and for MongoDB, also when preflight did the settling.<br>_load_staged_documents no longer calls _finish_pending_load.<br>When the leftover was read under other pii: settings, the existing note 'it was read under different pii: settings' is still the one shown.<br>The note contains no row value and no connection detail. | Preflight and sync both add the note, so it is shown twice.<br>The preflight note is lost because sync starts a new notes list for staged Steps. | 7 |
| Steps without a staged table behave as before | The normal recovery after a killed run must not change. 10 = existing tests pass untouched and a new test pins the unchanged path for each Source kind; 8 = existing tests pass untouched; below 8 = any existing assertion was relaxed. | Existing pending-load tests in test_dlt_sync.py, test_dlt_sync_mongo_incremental.py, test_dlt_sync_community.py and test_pii_reset.py pass with no edited assertions.<br>A direct Full Refresh run after a killed run still finishes a leftover whose tables exist in the Warehouse.<br>A table that was staged in one run and is light in the next loads all its Source rows. | never_replay is filled with every Full Refresh table of the Step instead of the staged ones, so ordinary leftovers are thrown away.<br>The new call runs before the engine's cleanup block, so a failure leaves the Source connection open. | 8 |

Healer hint: Most likely a mixed MongoDB Step still replays the leftover, because preflight settles it before sync knows the staged tables: pass the Step's staged Full Refresh names into _preflight_collection and settle before the cursor is read.

</details>

### Phase 5 — Test fixes on real Sources and document them

Technical ID: `prove-and-document-staging-fixes` · Connector proof and documentation · cross-cutting · medium blast radius

**Goal** — Show the fixes on real MySQL, MariaDB, SQL Server and MongoDB, bring the docs in line with the new behaviour, and offer everything as one pull request. Result: One pull request holding the four fixes, their real-Source connector cases and the matching docs, with all 8 CI jobs green, merged only after the user's yes.

**Why** — The unit tests use SQLite and a fake MongoDB as Sources. Real databases report column types differently, and a wrong comparison would add an unwanted column to ordinary tables. The docs also still describe one shared hidden schema and do not say what happens to the old column.

**Changes**

- Add connector cases on each real SQL Source: load the test table with all its column types twice, directly and staged, and assert that no __v_ column appears. Then accept a number-to-text change and assert that '10 EUR' lands in the extra column on both paths, and widen a decimal column and assert that the full value lands in <column>__v_decimal.
- Add a connector case on each SQL Source and on MongoDB: load a table only through the Swap, hash a number column, run again, and assert that no plain value is left. For MongoDB also change a list to empty and assert that its Child table is empty.
- Update GLOSSARY.md. Variant Column: SQL too, on direct and staged loads, decimal growth included; the old column is empty for new rows; a retyped SQL key keeps its own column, while a retyped MongoDB key gets an extra column and then fails primary_key_not_null. Staging Copy: the new schema name, one per Step. Swap: a missing copy empties the table only when the read had no rows.
- Correct ADR-0024 and GLOSSARY.md's Primary-Key Retype entry: a retyped SQL key keeps its own column; a MongoDB key keeps the Variant Column path.
- Update ADR-0018: schema name and why it is per Step, the single DROP SCHEMA, how an old heavy_<source> is cleaned, best-effort clean-up after a committed Swap, leftovers of staged tables being discarded, and the table lookup that reads the Warehouse. Correct the schema name in ADR-0004 and in README.md's Heavy Read section.
- Update both copies of the adops-breaking-change Skill with the same text: the old column gets no new values, so dbt models that read it, and declared Checks on it (not_null, accepted_values), must move to the new column when the change is accepted; a retyped SQL key stays in its own column.
- Describe the upgrade effects in ADR-0018 and the pull request. Accepted type changes whose values used to fit the old column now go to the extra column, except primary keys. An empty old heavy_<source> schema may remain and can be dropped by hand. In dev, a Swap-only table whose hashing was accepted under an older version, and which still fails, must be dropped by hand once, because that setting is already saved.
- Run the unit suite with coverage, ruff, scripts/identifier_guard.py and scripts/build_site.py. Then open one pull request from a branch and wait for all 8 CI jobs to pass.
- Ask the user before merging. Do not bump the version, tag or release.

**Files / areas**

- tests/connectors/test_staged_loads.py
- tests/connectors/test_checks_and_breaking_changes.py
- tests/connectors/test_pii.py
- GLOSSARY.md
- docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md
- docs/adr/0004-duckdb-local-postgres-warehouse.md
- README.md
- src/adops/templates/demo/.claude/skills/adops-breaking-change/SKILL.md
- src/adops/templates/plain/.claude/skills/adops-breaking-change/SKILL.md
- tests/connectors/dialects/mssql.py (retype_column can only change a column to VARCHAR(20); adding and widening a decimal column needs SQL Server's own ALTER COLUMN helper.)
- tests/connectors/dialects/mysql.py (retype_column can only change a column to VARCHAR(20); adding and widening a decimal column needs MySQL's own MODIFY helper.)
- docs/adr/0024-community-sources-run-as-separate-connector-programs.md (Says a SQL or MongoDB table's retyped primary key keeps the Variant Column path, which is no longer true for SQL.)

**How to verify**

- Real databases do not trigger unwanted extra columns: `uv run pytest tests/connectors -k mysql`, run against MySQL 8.4 and again against MariaDB 11.4, and `-k mssql` pass. They include a case that loads one table twice directly and twice staged and asserts that no column name contains '__v_'.
- The repaired behaviour is shown on every real Source: On MySQL, MariaDB and SQL Server, an accepted number-to-text change stores '10 EUR' in amount__v_text on a direct load and on a staged load.
- Readers are told what really happens now: `grep -n 'heavy_<source>' GLOSSARY.md README.md docs/adr/0004-*.md docs/adr/0018-*.md` finds the bare old name only where it is described as the former name.
- One pull request, all checks green, no release: `gh pr checks <number>` shows all 8 jobs as passed on the pull request's last commit: unit, two e2e, two connector-mysql, connector-mssql, connector-mongo and connector-community.

**Done when** — One pull request holding the four fixes, their real-Source connector cases and the matching docs, with all 8 CI jobs green, merged only after the user's yes. Every check under *How to verify* passes its bar.

**Depends on** — Remove old rows from tables dlt never recorded, Add extra columns for accepted type changes, Replace the shared staging schema with private ones, Remove leftover loads before a staged load

**Guards**

- g1: the full unit suite runs with 100% coverage before the pull request
- g4: docs contain no IPs, cloud hostnames, account ids or .env values, so the pre-commit check passes
- g5: scripts/identifier_guard.py runs over the tracked docs before pushing
- g6: the new connector cases reuse the existing small tables, so each connector job stays under 15 minutes
- g7: both Docker e2e jobs run on the pull request and must pass unchanged
- g9: scripts/build_site.py with its link check runs locally before the merge, because pages.yml runs only on main
- g8: uv run ruff check runs before the pull request, connector tests included

**Rollback** — Close the pull request, or revert the merge commit if it was already merged.

<details><summary>Reference: full pass criteria</summary>

| Check | Rule | Pass criteria | Failure examples | Min score |
|---|---|---|---|---|
| Real databases do not trigger unwanted extra columns | Real drivers report types in ways the unit tests' SQLite cannot. 10 = a table with every common column type of each database stays unchanged over a direct and a staged second load; 8 = the types used in the existing connector tables plus decimal, boolean-like and timestamp are covered; below 8 = only integers and text are covered. | `uv run pytest tests/connectors -k mysql`, run against MySQL 8.4 and again against MariaDB 11.4, and `-k mssql` pass. They include a case that loads one table twice directly and twice staged and asserts that no column name contains '__v_'.<br>That table has integer widths, DECIMAL with a size, a boolean-like column (TINYINT(1) or BIT), text of limited and unlimited length, a date, a time and a date-time column of the database's own kind.<br>The case checks that the staged load really used a Swap, for example through the existing `swaps` fixture, so a table judged light fails it. | The type list is tested on MySQL only, and SQL Server's BIT, MONEY or DATETIMEOFFSET is never loaded.<br>MariaDB is assumed equal to MySQL and not run, although it reports JSON as LONGTEXT.<br>The table is too small to be judged heavy, so the 'staged' half loads directly. | 9 |
| The repaired behaviour is shown on every real Source | From the user's answers: 'SQL and MongoDB only' and new values go to a Variant Column on direct and staged loads. 10 = each case runs on every Source it applies to and reads exact values; 8 = all cases run with exact values; below 8 = one Source or path is skipped. | On MySQL, MariaDB and SQL Server, an accepted number-to-text change stores '10 EUR' in amount__v_text on a direct load and on a staged load.<br>On the same three, a widened decimal column stores the exact new value in <column>__v_decimal.<br>On all SQL Sources and MongoDB, a table loaded only through the Swap and then given `hash` on a number column holds no plain value after the next run.<br>On MongoDB, a Swap-only collection whose list becomes empty has 0 rows in its Child table.<br>The change is accepted through the normal accepted-change record or accept-schema, not by editing saved state in the test. | The accepted change is recorded with SQL Server's own type name while the Source reports another spelling, so the run halts and the test is marked as skipped for that database.<br>The table is loaded directly once during setup, so the Swap-only fault is never exercised. | 8 |
| Readers are told what really happens now | A person who follows the docs must end up with working models and Checks. 10 = no published page contradicts another and each upgrade effect has an action; 8 = all listed pages are right; below 8 = an old statement about one shared schema or SQL keys is left. | `grep -n 'heavy_<source>' GLOSSARY.md README.md docs/adr/0004-*.md docs/adr/0018-*.md` finds the bare old name only where it is described as the former name.<br>GLOSSARY.md (both the Variant Column and the Primary-Key Retype entries), ADR-0024 and the Skill no longer say that a retyped SQL primary key gets a column beside it. They say that a SQL key keeps its own column, and that a MongoDB key gets an extra column and then fails primary_key_not_null.<br>The Skill tells the person that the old column stays empty for new rows, and that dbt models and declared Checks (not_null, accepted_values) reading it must move to the new column.<br>ADR-0018 names three upgrade effects with what to do: types that used to fit now go to the extra column, an empty old heavy_<source> schema can be dropped by hand, and a dev table stuck on the hashing fault needs one manual drop.<br>`diff` of the two adops-breaking-change SKILL.md files prints nothing, and `uv run python scripts/build_site.py` succeeds. | Only the Variant Column entry is updated, while GLOSSARY's Primary-Key Retype entry still says a SQL key 'keeps the Variant Column path'.<br>The Skill explains the new column but not that accepted_values on the old column now passes without checking anything.<br>ADR-0018's sample SQL and its DROP SCHEMA sentence still use heavy_shop. | 8 |
| One pull request, all checks green, no release | From the user's answers: 'one PR, all 8 CI jobs green, merged only after asking the user. No version bump, tag or release.' 10 = the first full run on the final commit is green and the description lets a reviewer judge the upgrade; 8 = all jobs are green on the final commit and the description lists the effects; below 8 = a job was skipped, a limit raised or the version touched. | `gh pr checks <number>` shows all 8 jobs as passed on the pull request's last commit: unit, two e2e, two connector-mysql, connector-mssql, connector-mongo and connector-community.<br>`gh pr view <number> --json state` prints OPEN unless the user has said yes to the merge.<br>`git diff main...HEAD -- pyproject.toml .github` is empty, and `git tag --points-at HEAD` prints nothing.<br>The pull request description lists the three upgrade effects in plain words. | The new connector cases push a job past its 15 minutes and the limit is raised instead of reusing the small tables.<br>A failing job is re-run until green, although the new parallel test is flaky.<br>CI is green on an earlier commit, and a later docs commit was never checked. | 8 |

Healer hint: Most likely a real database reports a type differently and an ordinary column gets a __v_ column, or an older sentence about SQL keys stays in GLOSSARY or ADR-0024: run the every-type case per database first, then grep the docs for 'Variant Column'.

</details>

## Discovery Findings

Gathered for the wider light-table task; findings that only serve light tables are kept for the next horizon.

| Area | Finding | File | Implication |
|---|---|---|---|
| risk 1: SQL retype, direct path | Partly refuted. No adops code makes a Variant Column for SQL; only Mongo (mongo_feed.py:258) and Community (community_feed.py:166) do. sql_table reflects full types, and dlt's merge_table overwrites the known type (checked in memory: bigint became text). dlt then ignores type differences in the Warehouse, so new values go into the old column. | src/adops/infrastructure/sql_table_load.py | Do not plan on `amount__v_text` existing for SQL today. First write a characterisation test: accepted SQL retype, direct load, DuckDB and Postgres, numeric and non-numeric text. |
| risk 1: SQL retype, staged path | Confirmed from code: _load_staged passes no loaded types, so the copy has the new type and _swap_table (staging_load.py:200-205) inserts into the old-typed column. In-memory DuckDB: '12' into BIGINT works, '10 EUR' fails. Postgres should refuse every varchar-to-bigint INSERT SELECT (not run). | src/adops/infrastructure/sql_table_load.py:91 | Existing bug for heavy SQL tables. For light tables on Postgres, numeric text that probably loads today would start failing on every run. Fix it before light SQL tables are staged; only an end-to-end test settles it. |
| risk 1: fix candidates | The Variant rule exists twice, in FedTable.resource and community_feed._variants, both fed by _loaded_types. _loaded_types reads the Step's dlt schema, not the real Warehouse columns, so it is empty or stale for Swap-only tables. After a direct SQL retype that schema may also already hold the new type. | src/adops/infrastructure/warehouse_measurement.py:20 | Derive loaded types from the visible table's real columns, then rename retyped SQL columns to `<column>__v_<type>` before the load. A fix based only on _loaded_types would miss Swap-only tables. |
| conflict: Variant Column wording for SQL | GLOSSARY.md:110 and the adops-breaking-change Skill (line 69, demo and plain) promise a Variant Column for retyped columns, SQL included. No SQL test proves it: test_dlt_sync.py:959 is Mongo, and test_checks_and_breaking_changes.py:54 only tests the halt. | GLOSSARY.md | Either make SQL do what the docs promise, on staged and direct loads, or correct the docs. This is a scope choice to show the user in the preview. |
| risk 2: drop-first reload of a Swap-only table | Confirmed from code. reset_table returns early when the Step's pipeline has no schema (pii_reset.py:28). If the schema exists but lacks the table, pipeline_drop selects nothing. The Swap never teaches that schema, so the visible table and its old PII rows stay. | src/adops/infrastructure/pii_reset.py:17 | Must fix: drop the visible table and its Child tables directly when dlt does not know them. Existing bug for heavy-only tables, and common once light tables are staged. No test covers it. |
| risk 2: load after a no-op reset | By reading: the reload then writes into the old table. A number column now hashed sends text into bigint and should fail each run; a dropped pii column stays, filled with NULLs. test_pii_reset.py only resets tables loaded directly. | tests/unit/infrastructure/test_pii_reset.py | Add tests on both Warehouses: Swap-only load, then hash on a number column, then drop. Include accept-schema in dev, which calls the same drop (accept_schema.py:281). |
| risk 2: Mongo Child tables after Swap-only loads | Confirmed from code. Yesterday's Child tables come only from _loaded_types (document_load.py:91), empty for a Swap-only collection. A Child table with no rows today is then not swapped and keeps stale rows. The existing test (test_mongo_batches.py:286) loads directly first, which hides this. | src/adops/infrastructure/document_load.py:69 | Find Yesterday's Child tables from the Warehouse's own table list (is_child_table over the raw schema). Test two Swap-only runs, the second with empty lists. Also an existing heavy bug. |
| risk 2: Mongo Variant Columns after Swap-only loads | Confirmed from code: _load_staged_documents takes loaded types from the same dlt schema, so a Swap-only collection gets no variants and a retyped field meets the old column type in the Swap. Columns added by a Swap since the last direct load are unknown too. | src/adops/infrastructure/document_load.py:84 | Use the same real-column type source as the SQL fix, so one change covers both Sources. |
| risk 2: Pending Load Package, SQL | Confirmed: _load_staged never calls _finish_pending_load, while the Mongo version does (document_load.py:83). In a mixed Step, an Incremental table's _load_table settles the shared pipeline and could replay an old Full Refresh package straight into the visible table, before Checks and Swap. | src/adops/infrastructure/pending_load.py:73 | Settle once at the start of a staged Step. For a package of a staged table, abort rather than replay: replaying (as Mongo does now) also replaces Yesterday's Table with unchecked rows. |
| risk 2: what already works for Swap-only tables | Refuted for measurement: _measure_warehouse queries the visible table through information_schema, not dlt's schema. Moving between staged and direct loads with added columns is tested (test_staging_load.py:368). The Step's dlt folder is still created, so Warehouse Switch detection keeps working. | src/adops/infrastructure/warehouse_measurement.py:74 | No change needed to row counts, Checks or the Switch rule. |
| risk 3: who runs in parallel | Different Pipelines run together on Postgres (Pipeline Lock per name; server dagster.yaml allows 4 runs). Steps of one Pipeline run in order. DuckDB holds one file lock for the whole run. Branches have their own prefix. The Heavy Read Slot's file-lock form is not shared between CLI and Server. | src/adops/infrastructure/warehouse_lock.py:145 | Only two Pipelines on one Source on Postgres race, so isolation per Pipeline is enough. Heavy tables can already race when CLI and Server do not share the Slot. |
| risk 3: racing statements | Confirmed from code, not reproduced. clear() lists tables (staging_load.py:160), drops its own (169), then runs DROP SCHEMA CASCADE (172), each separately. Another run's table created in between is dropped. Two clears at once can also fail, because neither DROP uses IF EXISTS. | src/adops/infrastructure/staging_load.py:151 | Needs a two-process Postgres test. test_parallel_runs_postgres.py already has the spawn, Barrier and method-patching helpers for it. |
| risk 3: clear-up failing after a committed Swap | StagingCopy.swap commits, then calls clear() (lines 85-86). If clear fails, for example in the race, PlannedStep reports the Step as failed and saves no snapshot (run_pipeline.py:581-586), although the new rows are already visible. | src/adops/infrastructure/staging_load.py:82 | This breaks 'a failed Step keeps Yesterday's Table'. Make clean-up after a committed Swap best-effort: the next staged load clears leftovers anyway. Add a test. |
| risk 3: a missing copy empties the visible table | _swap_table treats a missing Staging Copy table as a zero-row read and empties the visible table (lines 190-194). If another run dropped the copy after the Checks, the Step would pass with an empty table. The window is narrow, but the loss is silent. | src/adops/infrastructure/staging_load.py:186 | Empty the visible table only when the load reported zero rows; otherwise fail the Swap. Worth adding whichever race fix is chosen. |
| risk 3: fix options | A: own schema per Pipeline, closes every race including Child-name overlap. B: never drop the schema, leaves an empty heavy_ schema and breaks tests that assert it is gone. C: advisory lock, must also cover dlt's own schema creation and load, so it would serialise loads. | src/adops/infrastructure/staging_load.py:110 | Prefer A. It touches staging_schema/for_step, about 30 literal heavy_shop uses in two unit test files, ADR-0018, GLOSSARY and README. Also drop an old heavy_<source> left by a killed run before the upgrade. |
| risk 3: schema name limits | The 63-byte Branch budget covers only raw_<longest source>_staging (branch_environment.py:30). Pipeline and Step names have no length limit, and joining them with _ is ambiguous. heavy_<source>_<8 hex> is 3 bytes over that budget. | src/adops/domain/branch_environment.py:23 | Use a short hash of the Pipeline name and extend the budget calculation to the new name, with a test at the limit. Changing the budget can shorten long Branch Environment names differently, so check for renamed Branches. |
| risk 3: code that lists schemas | drop-branch removes every schema starting with the Branch prefix (drop_branch.py:57-59), so any prefixed staging name is cleaned. No source code filters on heavy_. The soak scripts read only raw, analytics and adops schemas. test_staged_loads.py:86 matches 'heavy_%'. | src/adops/application/drop_branch.py | Keep the Branch prefix first and the heavy_ start, and no Branch clean-up code needs to change. |
| risk 4: judging light reloads | The domain can already tell them apart. Light pii reloads are LIGHT with RELOAD_PII_TIGHTENING, RELOAD_PII_CLEANUP or RELOAD_REDACTION_CHANGE; an ordinary light load is LIGHT with FULL_REFRESH or RELOAD_WAREHOUSE_SWITCH. staged_tables is read after rejudge_reloads (run_pipeline.py:550, 571). | src/adops/domain/heavy_read.py:174 | Rule: LIGHT plus {FULL_REFRESH, RELOAD_WAREHOUSE_SWITCH}. Keep the Full Refresh mode filter in heavy_reads.py:190, because Incremental tables can also get the Switch kind. NOT_JUDGED stays out by outcome. |
| risk 4: key retype is Community only | _key_retypes returns nothing unless the Source is a Community Source (run_pipeline.py:630). SQL and Mongo primary keys follow the ordinary retype path (test_accept_schema.py:1299, 1310). | src/adops/application/run_pipeline.py:626 | The user's 'key retype stays drop-first' needs no work in this scope. A retyped SQL or Mongo key goes through the Swap, so the retype fix and its tests must include key columns. |
| risk 4: accept-schema in dev | In dev or with --branch, accept-schema drops the table itself (accept_schema.py:281). As I read it the snapshot is saved too, so the next run is judged plain FULL_REFRESH and would be staged, not loaded directly. | src/adops/application/accept_schema.py:268 | Harmless, since the Swap creates a missing table, but the analysis's 'a light reload keeps today's direct load' is not true here. Add one test and word the docs accordingly. |
| risk 5: domain consumers | needs_staging_load is used only by HeavyReads.staged_tables (heavy_reads.py:191), and needs_batched_read only by batched_tables (199). STAGED_OUTCOMES and STAGED_KINDS are used only inside heavy_read.py, by those two rules. The Slot, Stop, Alert and notes use separate outcome rules that already ignore LIGHT. | src/adops/domain/heavy_read.py:287 | Leave both sets and needs_batched_read as the heavy rule, and add a separate rule for light staging. Widening STAGED_OUTCOMES would wrongly turn on Batches. |
| risk 5: application consumers | staged_tables feeds sync, swap and discard (run_pipeline.py:571-584). staged_in_order and staged_bytes feed only the Free-Space Check (491, 497), which can refuse the Step or add the Postgres note. batched_tables feeds preflight (468, 564). | src/adops/application/heavy_reads.py:184 | Split the set: all staged tables for sync/swap/discard, heavy staged tables for the Free-Space Check. The Sync port signature need not change. test_free_space_check.py's light-step test then guards the split. |
| risk: Fingerprints, notes, Mongo memory | step_fingerprint hashes the Step settings and files only (branch_environment.py:122), so staging changes no Fingerprint. Light verdicts produce no notes. An unbatched Mongo collection is read once at preflight and handed over by take(), on the staged path too. | src/adops/infrastructure/mongo_feed.py:96 | These risks are refuted by reading. Lock them in with a test that a light staged collection makes exactly one find() call and adds no note. |
| risk 6: application and domain tests to change | The RecordingSync fake is LIGHT by default (fakes.py:213), so exact event lists for light Full Refresh gain a swap or discard. Rough estimate: 10-15 in test_heavy_reads.py (766-823, three light/mixed tests from about 930), up to 9 event lists in test_run_pipeline.py, 1-2 in test_dagster_orchestrator.py. | tests/unit/application/test_heavy_reads.py | Change them in the phase that changes the rule, and list each changed expectation. test_heavy_read.py:434-487 can stay as it is if the light rule is a new function. |
| risk 6: infrastructure, connector and e2e tests | test_staging_load.py and test_mongo_batches.py choose staging per call, so they survive except for schema-name literals. Connector light Full Refresh cases will silently move to the staged path. The e2e volume test (test_server.py:869) checks outcome and rows_loaded only and looks unaffected. | tests/connectors/test_staged_loads.py | Run the connector cases with and without LIMIT. The `swaps` fixture proves a Swap happened, but its comment and heavy_project name assume heavy. h44's connector jobs took under 2 minutes of the 15 allowed. |
| needs: real Postgres Warehouse in tests | present: the postgres_warehouse fixture (tests/unit/conftest.py:176) makes a fresh database from ADOPS_TEST_POSTGRES_DSN, and test_staging_load.py and test_mongo_batches.py already run on both Warehouses. The connector harness writes DuckDB Warehouses only (conftest.py:177). | tests/unit/conftest.py | Put the Postgres Swap, retype, reset and parallel proof in the unit suite. No new connector harness is needed. |
| needs: measuring script | missing: h44's spike.py was a throwaway in the session scratchpad and was never committed. It ran 1,000,000 rows, 5 columns, on dlt 1.32.0 and DuckDB 1.5.6. ADR-0018 gives staged load and Swap times but no direct-load time. | docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md:61 | Phase 1 must write a new script, outside the repo as h44 did, and time direct loads as well. Without that baseline the 2x gate cannot be judged. Commit only the numbers. |
| risk: 2x gate | Can only be settled by running. By code, a staged Step adds a clear, a second pipeline, schema and dlt table creation, the Swap and a drop. On Postgres the direct path already loads through raw_<source>_staging (warehouse_connections.py:115-117), so the extra cost may be mostly fixed. | src/adops/infrastructure/dlt_sync.py:246 | Measure tiny, medium and near-limit sizes, one-table and many-table Steps, first and repeat runs, and Mongo with a Child table. Report absolute seconds as well as ratios, because tiny tables may exceed 2x. |
| risk: DuckDB disk | h44 measured the file staying between 1.5x and 2x the visible table, with freed blocks reused, not growing each run (ADR-0018:83). A light table can be up to 1 GB under the default limit, and a Step holds all its copies until one Swap. | docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md:71 | Measure the peak for a Step with several light tables: it grows with their sum. That number decides whether light tables may stay outside the Free-Space Check. |
| needs: Docker, Postgres and DSNs | unknown: the docker CLI, OrbStack and uv are installed and the docker context is orbstack, but I did not check whether it runs. No ADOPS_* variables are set in this shell and psql is absent. About 70 GB of disk is free. | tests/unit/conftest.py:106 | Before phase 1, start the containers from the printed hints (Postgres 55432; Mongo 57017, MySQL 53306, SQL Server 51433 in tests/connectors/conftest.py) and set the DSNs. |
| docs: heavy-only guarantee | Heavy-only wording: ADR-0018:29-31, 68, 114; ADR-0004:5; ADR-0019:5; GLOSSARY.md:417, 429, 433; README.md:62-65, 677-678; site/index.html:62-63, 118; site/llms-summary.md:37-38, 44. Docstrings: staging_load.py:1-5, heavy_reads.py:186, heavy_read.py:303, dlt_sync.py:391. | GLOSSARY.md | Update all of these. site/index.html:118 and llms-summary.md:44 are dated re-check notes, so add a new note instead of rewriting them. No template or Skill copy mentions the guarantee. |
| docs: 'a halt does not undo the load' | Not in the brief's codeMap: promotion.md:467, ADR-0021:20 and GLOSSARY.md:291 say rows are already in the Warehouse after a volume_anomaly halt. That is already wrong for heavy Full Refresh and becomes wrong for light SQL and Mongo Full Refresh. | docs/playbooks/promotion.md:467 | Add these three to the docs phase: Full Refresh keeps Yesterday's Table; Incremental, Community and reloaded tables still keep the new rows. promotion.md is the page a person reads during a halt. |
| guard g1/g2/g3: tests and layer purity | 100% line and branch coverage of src/adops, and domain/application code may not import infrastructure. The staged rule fits in heavy_read.py and heavy_reads.py; the reset, type-lookup and schema-name fixes belong in infrastructure, except the Branch name budget, which is domain. | src/adops/domain/heavy_read.py | Each phase ships its own tests on both Warehouses. Postgres-only branches need ADOPS_TEST_POSTGRES_DSN set locally or the coverage gate cannot pass. |
| guard g4/g5/g9: published docs | The Identifier Guard scans every .md file, docs/**/*.json and site text for IPs, cloud hostnames, 12-digit ids and local .env values. ADRs, playbooks and GLOSSARY.md are also published by the site build with a link check. | scripts/identifier_guard.py | Keep DSNs and hostnames out of the measurement notes. Run identifier_guard.py and build_site.py before the PR; pages.yml runs only after the merge to main. |

## Repo guards this plan works under

| Guard | Enforces | When | Defined in | Phases |
|---|---|---|---|---|
| g1 | Unit tests must pass with 100% line and branch coverage of src/adops; needs a Postgres reachable through ADOPS_TEST_POSTGRES_DSN. | on pull request and push to main (unit job) | .github/workflows/ci.yml + pyproject.toml | 1, 2, 3, 4, 5 |
| g2 | Domain code may import only stdlib, pydantic, yaml and itself, not os/sys/io/pathlib/random/time/subprocess/socket/sqlite3, and never reads the clock. | in the unit job | tests/unit/domain/test_domain_purity.py | 3 |
| g3 | Application code may import only stdlib, domain and itself, not os/sys/io/pathlib/subprocess/socket/sqlite3. | in the unit job | tests/unit/application/test_application_purity.py | 2 |
| g4 | Identifier Guard blocks a commit whose staged docs hold IPs, cloud hostnames, 12-digit account ids or local .env values. | pre-commit | .githooks/pre-commit (core.hooksPath=.githooks) | 5 |
| g5 | Identifier Guard must pass over the tracked docs and *.md files. | on pull request and push to main (unit job) | .github/workflows/ci.yml | 5 |
| g6 | Each connector job (mysql with MariaDB, mssql, mongodb, community) must pass within 15 minutes. | on pull request and push to main | .github/workflows/ci.yml | 1, 2, 3, 4, 5 |
| g7 | Both Docker e2e matrix jobs must pass within 30 minutes each. | on pull request and push to main | .github/workflows/ci.yml | 1, 2, 3, 4, 5 |
| g8 | ruff rules E, F, W, I, B, UP with line length 100. | on lint in the unit job | pyproject.toml [tool.ruff], run in ci.yml | 1, 2, 3, 4, 5 |
| g9 | The site build with link check and the Identifier Guard must pass before the site deploys; ADRs and GLOSSARY.md are published there. | on push to main | .github/workflows/pages.yml | 5 |

## Out of Scope

- Light tables through the Staging Copy, the cost measurement and the 2x gate: next horizon, by user choice.
- Community Sources: they are never staged and already make Variant Columns.
- Reloads behind a Swap: the user confirmed drop-first.
- Heavy Limit, Approval, Stop, Alert, Slot, Batches and the Free-Space Check: settled rules, unaffected.
- Merging the loaders' repeated sequence or splitting large files: refactoring with no visible effect.
- Version bump, tag and PyPI release: a separate short horizon.
- Load light tables through the Staging Copy, measure the cost and apply the 2x gate: not needed now; the user moved it to the next horizon, after these faults are fixed.
- Put pii: and Community key-type reloads behind a Swap: rejected by the user, who confirmed they stay drop-first.
- Use one shared extra-column rule for Community, SQL and MongoDB: no visible benefit now, and Community behaviour must not change.
- Special handling for a retyped Incremental cursor column: not one of the reported faults and not tried in planning; the measured cursor stays on the old column, as for MongoDB today.
- Drop a reloaded table on Postgres when a view depends on it: not one of the reported faults. From reading the code, dlt's plain DROP TABLE should already be refused there for tables it knows; the new drop uses the same statement and fails loudly instead of removing a user's view.
- Retry when two Pipelines create the same raw schema in their very first Swap at the same moment: speculative; it would fail loudly and a second run should succeed.
- Repair dev tables automatically when hashing was accepted under an older version but the drop did nothing: too rare for its own mechanism; the docs phase tells the user to drop the table once.
- Version bump, tag and PyPI release: excluded by the user; a separate short horizon.
- Automatic reload or an earlier refusal for a retyped SQL or MongoDB primary key: the user chose to keep SQL keys in their own column; MongoDB keys keep today's behaviour.

## Success Criteria

- On DuckDB and Postgres Warehouses, each fault F1-F6 in task.md has a test that failed before its fix and passes after: (1) a pii reload or accept-schema drop removes a Swap-only table with its Child tables, and hashing a number column then loads; (2) an accepted SQL retype loads new values into `<column>__v_<type>` and keeps the old column, direct and staged, on every later run too; (3) a Swap-only MongoDB collection empties a Child table that got no rows and gets Variant Columns; (4) two Pipelines on one Source running at once on Postgres both finish with their own rows; (5) a failed clean-up after a committed Swap does not fail the Step, and a missing copy never empties a table whose load reported rows; (6) a leftover load package of a staged table never reaches the visible table unchecked. Connector tests on real Sources pass, docs match, unit coverage is 100%, one PR has all 8 CI jobs green and is merged only after the user's yes. No release.
- Remove old rows from tables dlt never recorded: raw_tables.py, a Warehouse-based table lookup used by both the drop-first reload and the MongoDB Swap, with tests on both Warehouses showing that no old value or stale list row survives.
- Add extra columns for accepted type changes: SQL and MongoDB loads that put accepted type changes into <column>__v_<type> on both load paths, proven on both Warehouses together with a test that no unchanged column of any type ever gets one.
- Replace the shared staging schema with private ones: A Staging Copy that belongs to one Step only, with a Swap that never empties a table by mistake, proven by a forced two-process Postgres test and failure tests on both Warehouses.
- Remove leftover loads before a staged load: A single settling step before every staged load that discards leftovers of staged tables, with tests on both Warehouses for SQL, MongoDB and mixed Steps.
- Test fixes on real Sources and document them: One pull request holding the four fixes, their real-Source connector cases and the matching docs, with all 8 CI jobs green, merged only after the user's yes.

## Candid Review

Verdict: **Go**. Biggest worry: changes in a decimal column's size were missed; `NUMERIC(6,2)` to `(12,2)` fails and to `(8,4)` rounds silently. No size checks apply: at most one leftover copy per Step, dropped by its next staged load. All four concerns were worked into the plan before approval: decimal growth, SQL keys stay in place (user choice), docs for declared Checks, and never dropping the old shared schema.

## Alignment Preview

The user first chose to protect light tables; the code check then showed the Staging Copy itself was faulty, and the user chose to fix those faults first. The five-step preview was accepted without a redirect.

## Quality Gate

Full path, one critic pass: 0 blockers, 1 major, 3 failing or flagged minors. All four were fixed directly by the orchestrator from the critic's own fix proposals, without a healer call and without a second critic pass: the missed `_preflight_collection` caller, a decimal that outgrows its extra column, two outdated glossary meanings, and a missing ruff note. Citations: 24 of 24 confirmed by script. No accepted debt. Verdict: passed.

## Cost

7 helper calls (memory brief, analysis, discovery, phases, candid review, pass criteria, critic) against a budget of 9–11.

## Full analysis

Domain shape: **technical** — The work repairs the load adapters and their Warehouse bookkeeping; the business rules for heavy, staged and Breaking Change are already settled and stay as they are.

| Term | Meaning |
|---|---|
| Yesterday's Table | The visible table as the last successful run left it, which a failed Step keeps for a heavy (staged) Full Refresh table; light tables follow in the next horizon. |
| Staging Copy | The hidden schema a staged table is loaded into and checked in before anyone can see it. It belongs to one Step after this horizon; before, it was heavy_<source>, shared by every Pipeline on that Source. |
| Swap | The one transaction that, after every Check has passed, replaces the visible table's rows with the Staging Copy's, together with a MongoDB table's Child tables. |
| Child table | A table made from a list inside a MongoDB document, which must be staged, checked and swapped with its main table. |
| PII Reload | A drop-first reload after a stricter or changed pii setting; like the reload after a Primary-Key Retype, it stays outside the Yesterday's Table guarantee. |
| Swap-only table | A table that has only ever been filled by a Swap, so the Step's own dlt pipeline does not know it exists. |
| Variant Column | The extra column `<column>__v_<type>` that takes new values after an accepted type change, while the old column stays. |
| Pending Load Package | Rows a killed run read but did not finish loading, kept in the Step's dlt folder. |

**Assumptions**

- confirmed: fix the Staging Copy faults first; light tables, the measurement and the 2x gate are the next horizon
- confirmed: an accepted SQL retype loads into a Variant Column on direct and staged loads
- confirmed: pii and Community key-retype reloads stay drop-first; Community behaviour is unchanged
- confirmed: one merged PR after asking, no version bump or release
- The Swap itself stays as decided in horizon 44 (one transaction, named columns, TRUNCATE or DELETE)
- A table whose reload failed under the old version repairs itself on the next run after upgrading, because the pii change is still pending in the saved settings; to be proven by a test
- A SQL column whose retype already loaded into the old column (Postgres/DuckDB accepted the values) keeps loading as it did; only values of a type that differs from the visible column go to a Variant Column
- confirmed: a retyped SQL primary key keeps its own column; MongoDB keys keep today's behaviour
- confirmed: after an accepted type change the old column stays empty for new rows, also when the new values would have fitted
- confirmed: growth of a decimal column's size counts as a type change and gets an extra column
- confirmed: leftover rows of a killed run for a staged table are discarded and read again
- confirmed: in dev, a table already stuck on the pii fault needs one manual drop

**Risks**

- Loaded types read from the real Warehouse columns may name types differently from dlt (varchar vs text, numeric precision, timestamps), so an unchanged column could be taken for a retype and get a Variant Column on every upgrade. This is the most dangerous mistake here: it would hit direct loads of every SQL table.
- After a direct SQL retype the Step's dlt schema may already hold the new type while the Warehouse column has the old one, so a fix based on the dlt schema alone misses it.
- The new staging schema name must fit Postgres's 63 bytes with a Branch prefix; changing the Branch name budget can rename existing long Branch Environments.
- A heavy_<source> schema left by a run killed before the upgrade would never be cleaned once names change.
- Checks, declared checks, dbt models and snapshots refer to column names; a Variant Column for SQL must be measured and snapshotted as Mongo's is.
- Dropping tables directly must not touch another Pipeline's or Step's table in the same raw schema, nor a table whose name only looks like a Child table.
- Aborting instead of replaying a leftover package must read the rows again and not lose an Incremental table's package in a mixed Step.
- The parallel race is read from code; the test must force the interleaving, not hope for it.
