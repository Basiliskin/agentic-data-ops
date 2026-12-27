# Horizon 60: small tables keep yesterday's rows when a run fails

## 🎯 What are we trying to achieve?

When a small table that is fully reloaded each run fails its load or one of its quality checks, users keep seeing yesterday's rows. Large tables already work this way. It is done when real MySQL, MariaDB, SQL Server and MongoDB databases prove it and one pull request is green and merged after the user says yes.

## 🧠 Why does this change need to happen?

Today a small table's new rows become visible before the checks run, so a failed run leaves bad or partial data in dashboards. Large tables first load into a hidden copy (the Staging Copy) and replace the visible rows in one transaction (the Swap) only after every check passed. The cost of doing this for small tables was measured first: 0.95x to 1.46x the run time, under the agreed 2x limit.

## At a glance

- **Phases:** 6 (revision 1 added phase 3)
- **Complexity:** Medium
- **Main risk:** full reload is the default for most tables, so a fault in the hidden copy or the Swap would now reach nearly every user
- **Target:** no more than 2x the run time (measured: at most 1.46x)
- **Testing focus:** visible row values after each kind of failure, on DuckDB and Postgres; tests that fail without the fix; tables that must not change

## Order of work

```
Phase 1 — Fix row counts for double-underscore table names
        (starts alone: wrong names could empty another table once small tables are swapped)
        ↓
Phase 2 — Protect visible tables before a staged load starts
        (independent of phase 1; closes two ways a visible table changes before the load)
        ↓
Phase 3 — Wait for the Heavy Read Slot before dropping
        (builds on phase 2; a wait that runs out must not cost the reloaded table)
        ↓
Phase 4 — Retry a Swap that clashes on Postgres
        (independent of phases 1 to 3; most Steps will use the Swap after phase 5)
        ↓
Phase 5 — Load small Full Refresh tables through the Swap
        (needs phases 1, 2 and 4, because each removes a fault this phase would make common)
        ↓
Phase 6 — Test real Sources and document the new guarantee
        (proves and documents what phase 5 switched on, and ships phase 3)
```

```mermaid
graph TD
  P1["Fix row counts for double-underscore table names (fix-loaded-names-with-double-underscore)"]
  P2["Protect visible tables before a staged load starts (protect-visible-tables-before-loading)"]
  P3["Wait for the Heavy Read Slot before dropping (take-heavy-slot-before-reload-drop)"]
  P4["Retry a Swap that clashes on Postgres (make-postgres-swaps-survive-lock-clashes)"]
  P5["Load small Full Refresh tables through the Swap (load-light-tables-through-staging-copy)"]
  P6["Test real Sources and document the new guarantee (prove-and-document-staged-light-tables)"]
  P2 --> P3
  P1 --> P5
  P2 --> P5
  P4 --> P5
  P5 --> P6
  P3 --> P6
```

## Implementation plan

### Phase 1 — Fix row counts for double-underscore table names

Technical ID: `fix-loaded-names-with-double-underscore` · Staging Copy · infrastructure · medium

**Goal** — Make every place that looks up a loaded main table use the exact name dlt (the library that writes rows into the Warehouse) gives it, so a table such as orders__items is counted, checked and swapped under its real name. One shared loaded-table-name function used by every main-table lookup, proved by a test where a staged orders__items is swapped correctly and a separate orders_items keeps its rows.

**Why** — adops looks for a table called orders__items under the name orders_items, while dlt really creates orders__items. With staged loading (rows go to a hidden copy first and replace the visible table in one transaction, the Swap) this mismatch can leave the visible table stale, or empty a different table called orders_items. It must be fixed before most tables start to load that way.

**Changes**

- First write a failing test: a staged SQL table orders__items with row_count_matches skipped, next to a separate visible table orders_items; assert the Swap refreshes orders__items and leaves every row of orders_items alone
- Add one small shared function beside NAMING in warehouse_connections.py that returns the loaded table name through NAMING.normalize_tables_path
- Replace all normalize_table_identifier calls on main table names with it: row counts, visible types, staged names, leftover names, measurement, dropping NOT NULL, table reset and the none_exist probe
- Leave column naming as it is, including the Community column handling in warehouse_measurement.py
- Test that row counts and measured rows of orders__items are right on the direct path too, that a reload drops orders__items and not orders_items, and that ordinary and mixed-case names give the same result as before

**Files / areas**

- src/adops/infrastructure/warehouse_connections.py
- src/adops/infrastructure/sql_table_load.py
- src/adops/infrastructure/document_load.py
- src/adops/infrastructure/raw_tables.py
- src/adops/infrastructure/warehouse_schemas.py
- src/adops/infrastructure/warehouse_measurement.py
- src/adops/infrastructure/dlt_sync.py
- tests/unit/infrastructure/test_staging_load.py
- tests/unit/infrastructure/test_raw_tables.py
- tests/unit/infrastructure/test_warehouse_schemas.py

**How to verify**

- A staged orders__items never touches orders_items: A test in tests/unit/infrastructure/test_staging_load.py loads orders__items staged and swaps it while a separate raw table orders_items holds rows; it asserts the new row values of orders__items and the unchanged row values of orders_items
- One function names loaded main tables everywhere: `grep -rn normalize_table_identifier src/adops` prints nothing
- Counts, Checks and reloads see the real table: A direct (not staged) load of orders__items with 3 rows reports rows_loaded 3 and measured warehouse rows 3 in its load facts
- Ordinary and mixed-case names load as before: A parametrised test pins the shared function's result for a plain name, a mixed-case name (OrderLines gives order_lines) and a name with a space or symbol

**Done when** — One shared loaded-table-name function used by every main-table lookup, proved by a test where a staged orders__items is swapped correctly and a separate orders_items keeps its rows. Every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g1: every changed line and branch is covered by the new and existing unit tests, with the Postgres test Warehouse running
- g2: the function needs dlt, so it stays in infrastructure; domain and application are not touched
- g5: the loaders change, so the connector tests that reach them must still pass; ordinary table names keep the same loaded name
- g7: ruff check passes with the 100-character line limit
- g6: the demo's table names have no double underscore, so both e2e jobs must stay green; confirmed on the final pull request

<details><summary>Reference: full rubric</summary>

| Check | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| A staged orders__items never touches orders_items (`no-neighbour-data-loss`) | The Swap of a staged SQL table named orders__items refreshes that table and leaves a separate visible table orders_items exactly as it was, also when row_count_matches is skipped. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 8. | • A test in tests/unit/infrastructure/test_staging_load.py loads orders__items staged and swaps it while a separate raw table orders_items holds rows; it asserts the new row values of orders__items and the unchanged row values of orders_items<br>• That test skips row_count_matches with a reason, or calls the adapter's sync and swap directly, so no Check can hide the fault<br>• With the src changes of this phase reverted, that test fails because orders__items is stale or orders_items is emptied, not because of a setup error<br>• The test passes on DuckDB and on Postgres (the file's shop fixture runs both) | • The test asserts only row counts, and both tables happen to hold the same number of rows, so a swap of the wrong table still passes<br>• The test leaves row_count_matches on, so the Step stops before the Swap and the data-loss path is never run<br>• Only orders__items is checked; the rows of orders_items are never read back | 8 |
| One function names loaded main tables everywhere (`every-main-table-lookup-uses-one-function`) | Every lookup of a loaded main table gets its name from one shared function in src/adops/infrastructure/warehouse_connections.py that uses NAMING.normalize_tables_path. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 8. | • `grep -rn normalize_table_identifier src/adops` prints nothing<br>• `grep -rn normalize_tables_path src/adops` shows it only inside the shared function<br>• The shared function is used in sql_table_load.py, document_load.py, raw_tables.py, warehouse_schemas.py, warehouse_measurement.py and dlt_sync.py, including the list of staged names used to settle a leftover and the names remembered for the Swap<br>• Column names are still built as before: the `_column` function in warehouse_measurement.py has no change in the diff | • The loaders are changed but WarehouseSchemaAdmin.none_exist still looks for orders_items, so a Warehouse that holds only orders__items is reported as having no raw tables<br>• The rename is made with a wide search and replace that also changes column names, so Community columns such as region_c are no longer found<br>• Two helpers with the same body are added in two modules | 8 |
| Counts, Checks and reloads see the real table (`counts-and-resets-are-right`) | Row counts, measured rows, visible types and the drop before a reload all act on orders__items, on the direct path as well as the staged one. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 7. | • A direct (not staged) load of orders__items with 3 rows reports rows_loaded 3 and measured warehouse rows 3 in its load facts<br>• A test drops orders__items for a reload while orders_items is present; afterwards orders__items is gone and orders_items still has its rows<br>• A test shows that none_exist returns False when the Warehouse holds only orders__items and that table is asked for<br>• A test covers an accepted type change or a column made nullable on orders__items, so the visible types are read from the right table | • Only the staged path is tested; the direct path still reports 0 rows for orders__items<br>• The reset test has no neighbouring orders_items, so dropping the wrong table goes unnoticed<br>• A parent table named orders is present and its reload also drops the separately synced orders__items | 7 |
| Ordinary and mixed-case names load as before (`ordinary-names-unchanged`) | Tables without a double underscore keep the loaded name they had, so no existing Warehouse table is orphaned. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 8. | • A parametrised test pins the shared function's result for a plain name, a mixed-case name (OrderLines gives order_lines) and a name with a space or symbol<br>• The existing test for a renamed table, test_a_lost_copy_of_a_table_dlt_renames_is_noticed_too, passes without a changed assertion<br>• The expected names in the new test are written as literals, or compared with the table names dlt really created, and are not computed with the function under test | • The test compares the function with NAMING.normalize_tables_path itself, so it can never fail<br>• Only lower-case names are tested, and a mixed-case table silently moves to another name | 8 |

Healer hint: The likeliest miss is one lookup left on the old function, usually none_exist, the settle list in dlt_sync.py or _drop_not_null; grep for normalize_table_identifier, switch the rest to the shared function and add the orders_items neighbour to that lookup's test.

</details>

### Phase 2 — Protect visible tables before a staged load starts

Technical ID: `protect-visible-tables-before-loading` · Yesterday's Table · cross-cutting · medium

**Goal** — Make sure that nothing a Step does before its load can change or remove a visible table that is to be swapped: rows left by a killed run are never replayed into a Full Refresh table, and a stop for lack of disk space happens before any table is dropped. A Step that stops or resumes before its load leaves its staged visible tables untouched, proved by the mixed MongoDB leftover test and the no-drop-when-space-is-short test.

**Why** — Two steps before the load can break the promise that a failed run keeps yesterday's table. In a MongoDB Step that mixes full-replace and incremental tables, rows left by a killed run are written straight into the visible table unless that table is read in batches, which small tables are not. The second disk-space check also runs only after tables that need a reload were dropped. This is one small slice across the run order and the Sync adapter.

**Changes**

- Write a failing test first: in a mixed MongoDB Step, a killed run's leftover holds rows of a Full Refresh collection that is staged but not batched; assert none of its rows reach the visible table and the incremental rows are read again
- In DltSync._preflight_collection, treat every Full Refresh table of the Step as staged when the leftover is settled, instead of only the batched ones; leave the Sync port, its callers and the fakes unchanged
- Run the second Free-Space Check before any Warehouse change (before columns are made nullable and before _drop_for_reload), after the reloads have been judged again
- Change the event order pinned in test_free_space_check.py: when space is short, no table was dropped
- Reword the pending_load.py message 'heavy tables load through a Staging Copy' to say 'staged tables', with its two test constants, and the free-disk docstrings in ports.py, free_space.py and run_lifecycle.py, so they are true before and after small tables are staged

**Files / areas**

- src/adops/infrastructure/dlt_sync.py
- src/adops/application/run_pipeline.py
- tests/unit/infrastructure/test_mongo_batches.py
- tests/unit/application/test_free_space_check.py
- src/adops/infrastructure/pending_load.py (user message only)
- src/adops/application/ports.py (FreeSpace docstring only)
- src/adops/domain/free_space.py (docstring only)
- src/adops/application/run_lifecycle.py (docstring only)
- tests/unit/infrastructure/test_staging_load.py (message constant)

**How to verify**

- A killed run's rows never reach a visible Full Refresh collection: A test in tests/unit/infrastructure/test_mongo_batches.py leaves an unfinished load holding a changed Full Refresh document, then calls preflight and sync on the mixed Step with the collection staged and the batched set empty
- Dropping the leftover loses no Incremental rows: The mixed test asserts that every Incremental document, including those only in the dropped leftover, is in the visible table after the run
- Too little disk stops the Step before anything is dropped: In src/adops/application/run_pipeline.py the second call of _check_free_space comes after rejudge_reloads and before both _relax_dropped and _drop_for_reload
- The fix stays inside the adapter and the run order: `git diff` for this phase shows no change in src/adops/application/accept_schema.py or tests/unit/application/fakes.py, and only a docstring change in src/adops/application/ports.py

**Done when** — A Step that stops or resumes before its load leaves its staged visible tables untouched, proved by the mixed MongoDB leftover test and the no-drop-when-space-is-short test. Every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g1: both reload branches and both leftover cases have unit tests, so line and branch coverage stays at 100%
- g2: application gains no framework import
- g5: heavy MongoDB Steps behave as before, so the MongoDB connector job must still pass
- g7: ruff check passes with the 100-character line limit
- g6: the demo has no reload that runs short of disk and no MongoDB leftover, so both e2e jobs must stay green; confirmed on the final pull request

<details><summary>Reference: full rubric</summary>

| Check | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| A killed run's rows never reach a visible Full Refresh collection (`killed-run-rows-stay-out`) | In a run, rows left by a killed run never reach a staged light table before its Checks, also in a MongoDB Step that mixes light Full Refresh and Incremental tables. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 8. | • A test in tests/unit/infrastructure/test_mongo_batches.py leaves an unfinished load holding a changed Full Refresh document, then calls preflight and sync on the mixed Step with the collection staged and the batched set empty<br>• Before any Swap, the test reads the visible collection and its Child table and finds exactly yesterday's rows<br>• The test fails when _preflight_collection in src/adops/infrastructure/dlt_sync.py is put back to its old form, which takes only batched tables<br>• The test runs on DuckDB and Postgres and also checks the Step note that names the dropped tables | • The test passes the same set as staged and as batched, as the current helper does, so it was green before the fix<br>• The test looks at the visible rows only after the Swap, when leaked rows have already been replaced<br>• Only the main collection is checked and the leaked Child table rows are missed | 8 |
| Dropping the leftover loses no Incremental rows (`incremental-rows-not-lost`) | When a mixed leftover is dropped, the Incremental collection's cursor moves back and its rows are read again; a leftover with no Full Refresh rows is still finished as before. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 8. | • The mixed test asserts that every Incremental document, including those only in the dropped leftover, is in the visible table after the run<br>• The test asserts the filter of the Incremental read starts at the older cursor value, not at the one the killed run had reached<br>• A second case with the batched set empty leaves a leftover holding only Incremental rows; it is finished, the Step has no note about it, and the read starts at the newer cursor | • The cursor is read before the leftover is settled, so the killed run's Incremental rows are skipped for good<br>• All leftovers of a mixed Step are now dropped, also those with only Incremental rows, and the second case is not tested | 8 |
| Too little disk stops the Step before anything is dropped (`space-check-before-any-change`) | The Free-Space Check that follows a reload decision runs before the first change to the Warehouse, on the tables as judged again after the reload was found. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 8. | • In src/adops/application/run_pipeline.py the second call of _check_free_space comes after rejudge_reloads and before both _relax_dropped and _drop_for_reload<br>• In tests/unit/application/test_free_space_check.py the test of a table that is heavy only as a pii reload now expects no drop_tables_for_reload event, and still expects NotEnoughDiskSpaceError with the 6.0 GB text<br>• A test or an added assertion shows that no column was made nullable when space was short<br>• The test in which the reload fits still drops the table, swaps it and asks for the free space once | • The check is moved above rejudge_reloads, so a table that becomes heavy only through the reload is never counted<br>• The check is moved between _relax_dropped and _drop_for_reload, so columns are already changed when the Step stops<br>• The old event list is loosened to a check that the error was raised, so the order is no longer pinned | 8 |
| The fix stays inside the adapter and the run order (`sync-port-unchanged`) | The Sync port keeps its signature: the adapter works out the Full Refresh tables from the Step itself, and the application layer learns nothing about leftovers. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 8. | • `git diff` for this phase shows no change in src/adops/application/accept_schema.py or tests/unit/application/fakes.py, and only a docstring change in src/adops/application/ports.py<br>• The staged list in _preflight_collection depends on each table's mode only, not on the batched argument<br>• The batched argument still decides alone whether a collection is read in Batches: a preflight with an empty batched set reads no Batch<br>• run_pipeline.py gains no import from src/adops/infrastructure<br>• `grep -rn "heavy tables load through" src tests` prints nothing | • Every Full Refresh collection is added to the batched set to reach the same result, so small collections are now read in Batches<br>• A new optional argument is added to preflight on the adapter only, so the port and the adapter differ | 8 |

Healer hint: The likeliest failure is a leftover test that already passed before the fix because it passes the staged collection as batched too; call preflight with an empty batched set, keep the staged set for sync, and read the visible rows before the Swap.

</details>

### Phase 3 — Wait for the Heavy Read Slot before dropping

Technical ID: `take-heavy-slot-before-reload-drop` · Yesterday's Table · application · small

**Goal** — Make a Step that must reload a heavy table wait for the Heavy Read Slot, and then check the free disk, before it changes or drops anything in the Warehouse, so a wait that runs out leaves the loaded table as it was. A reload Step whose wait for the Heavy Read Slot runs out leaves the loaded table and its columns untouched, proved by unit tests.

**Why** — Only one big read may run at a time, so a Step waits its turn (the Heavy Read Slot) for up to 2 hours. When a privacy or key change forces a table to be loaded again, the Step now drops the table first and waits afterwards; if its turn never comes, the table is gone until a later run succeeds. The disk check goes after the wait because free space measured before it can be 2 hours old, and dropping a table on an old number could lose it too.

**Changes**

- Write a failing test first: an approved table that is heavy only as a pii reload, with a dropped column to make nullable and a slot that gives up (RecordingHeavyReadSlot(gives_up=True)); assert the Step fails without retry, no table was dropped, no column was made nullable, and no table shape was saved for it
- In PlannedStep._sync, when tables are reloaded, run in this order: judge again and refuse unapproved reads, take the Heavy Read Slot, run the Free-Space Check, make dropped columns nullable, drop for reload, then the second preflight
- Keep the second Free-Space Check after the slot wait and before the first Warehouse change, with a short code comment saying why: a number measured before the wait can be up to 2 hours old. The cost is that a Step that will not fit may wait first; leave the check at the start of the Step before the slot, because nothing is dropped there
- Test that a slot that gives up leaves the free disk unmeasured for a table heavy only as a reload, and that a short disk found after the wait drops nothing and releases the slot
- Update the one pinned event list in test_a_table_heavy_only_as_a_reload_takes_the_slot_before_it_is_read_again so the slot is entered before the drop; the other slot-order tests stay unchanged
- Add to ADR-0018 that a reload takes the slot and then checks the disk before it drops anything, so a wait that runs out keeps the loaded table

**Files / areas**

- src/adops/application/run_pipeline.py
- tests/unit/application/test_run_pipeline.py
- tests/unit/application/test_free_space_check.py
- docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md (one or two sentences)

**How to verify**

- A wait that runs out changes nothing in the Warehouse: A test in tests/unit/application/test_run_pipeline.py uses RecordingHeavyReadSlot(gives_up=True), an approved table that is light at the start of the Step and heavy only as a pii reload (like the FEW_CHANGED facts), and an accepted dropped column that would otherwise be made nullable
- The reload's disk check uses a number taken after the wait: A test in tests/unit/application/test_free_space_check.py reloads a Full Refresh table that is heavy only as a reload (the reloading helper with FEW_MATCHED facts) on DuckDB with a slot that gives up, and asserts free_space.asked == []
- Only the reload order changes: test_a_table_heavy_only_as_a_reload_takes_the_slot_before_it_is_read_again now expects ('slot', 'enter') directly before ('drop_tables_for_reload', 'orders'), and still expects the second preflight, the sync and then the slot exit
- The ordering rule stays in the application layer and reuses what exists: For this fix the only edited file under src/ is src/adops/application/run_pipeline.py, and it gains no import
- ADR-0018 says what a reload now protects, and no more: docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md says that a reload which needs the Heavy Read Slot takes it, then checks the free disk, and only then drops the table

**Done when** — A reload Step whose wait for the Heavy Read Slot runs out leaves the loaded table and its columns untouched, proved by unit tests. Every check under *How to verify* passes its bar.

**Depends on** — Protect visible tables before a staged load starts

**Guards**

- g1: the slot-gives-up and short-disk-after-wait cases have unit tests, so line and branch coverage stays at 100%
- g2: only existing calls move; application gains no import
- g3: the ADR-0018 text holds no addresses, hostnames or account ids, so the pre-commit Identifier Guard passes
- g4: the same Identifier Guard must pass over all tracked files in CI
- g5: loads without a reload keep their order, so the connector jobs must still pass; confirmed on the final pull request
- g6: no e2e expectation about a slot wait on a reload is known; both jobs must stay green on the final pull request
- g7: ruff check passes with the 100-character line limit
- g10: the ADR change adds no link, so the site build and link check must still pass; it goes live only on merge

<details><summary>Reference: full rubric</summary>

| Check | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| A wait that runs out changes nothing in the Warehouse (`lost-wait-leaves-table-untouched`) | When a table is heavy only because it must be reloaded and the Heavy Read Slot never comes free, the Step fails before any Warehouse change, and a unit test proves each part of that. 8 = the test covers the drop, the nullable change and the saved shape together; 10 = it also pins the complete event list and the error, so no other Warehouse call could slip in. | • A test in tests/unit/application/test_run_pipeline.py uses RecordingHeavyReadSlot(gives_up=True), an approved table that is light at the start of the Step and heavy only as a pii reload (like the FEW_CHANGED facts), and an accepted dropped column that would otherwise be made nullable<br>• That test asserts the Step is FAILED and not retryable, and that its error contains 'gave up waiting for the Heavy Read Slot'<br>• That test asserts sync.reloaded == [] and sync.nullable == [], and that the store has no new save for the reloaded table (its saved shape is still the old one)<br>• That test shows the slot was really asked for after the first read of the Source: slot.waits has one entry and the Step's events hold one preflight, with no drop, second preflight or sync<br>• Moving the _relax_dropped call or the _drop_for_reload call in PlannedStep._sync back above the slot call makes this test fail | • Only the drop is moved below the slot; _relax_dropped still runs first, so a lost wait leaves a column's NOT NULL removed, and the test has no dropped column to show it<br>• The test table is already heavy at Step start, so the Step gives up in __call__ before _sync runs and the test passes even with the old order<br>• The test table has no Heavy Approval in an Environment that refuses such reads, so it fails with a Heavy Read Stop and never reaches the slot | 8 |
| The reload's disk check uses a number taken after the wait (`disk-measured-after-the-wait`) | For a reload, the free disk is measured after the slot is obtained and before the first Warehouse change; a short disk then fails the Step, keeps the table and gives the slot back. 8 = both the lost-wait and the short-disk cases are tested on a DuckDB Warehouse with a staged table; 10 = the tests pin the full order, and also cover a Step that already held the slot and finds the disk short only at the second measurement. | • A test in tests/unit/application/test_free_space_check.py reloads a Full Refresh table that is heavy only as a reload (the reloading helper with FEW_MATCHED facts) on DuckDB with a slot that gives up, and asserts free_space.asked == []<br>• A test with a slot that is granted and FakeFreeSpace([GB]) asserts NotEnoughDiskSpaceError, one disk measurement, and events showing the slot entered and exited with no make_columns_nullable, drop, second preflight or sync<br>• Swapping the slot call and the _check_free_space call inside PlannedStep._sync makes at least one of these tests fail<br>• The _check_free_space call at the start of PlannedStep.__call__ is still before the first slot call, and test_unapproved_reads_are_reported_before_the_disk_the_slot_and_the_source passes with its event list unchanged<br>• A short comment beside the second check in PlannedStep._sync says that a number measured before the wait can be up to 2 hours old | • The unmeasured-disk test uses the Incremental orders table, which is never staged, so the disk is never measured in any order and the assertion proves nothing<br>• The check is left above the slot call because the existing short-disk tests pass without a slot, so the drop still relies on a 2-hour-old number<br>• The short-disk test checks that nothing was dropped but never looks for the slot's exit event<br>• The developer moves the start-of-Step check after the slot too, so a Step that plainly will not fit waits 2 hours before saying so | 8 |
| Only the reload order changes (`other-paths-keep-their-order`) | A reload runs as: judge again and refuse, slot, disk check, make columns nullable, drop, second preflight; every other load runs as before. 8 = the one pinned list is updated and the other order tests pass unedited; 10 = the new order also reads clearly in _sync, with no repeated steps or duplicated branches. | • test_a_table_heavy_only_as_a_reload_takes_the_slot_before_it_is_read_again now expects ('slot', 'enter') directly before ('drop_tables_for_reload', 'orders'), and still expects the second preflight, the sync and then the slot exit<br>• test_a_step_holding_the_slot_from_the_start_does_not_take_it_again_for_a_reload and test_a_reloaded_collection_takes_the_slot_before_its_second_read pass with their event lists unedited<br>• test_a_refused_reload_leaves_the_warehouse_as_it_was passes unedited: an unapproved reload is refused without entering the slot<br>• In PlannedStep._sync the report of unapproved reads still comes before the slot call, and the second preflight still comes after the drop<br>• A SQL Step with an accepted dropped column and no reload still makes that column nullable before its sync, and does not check the disk a second time<br>• uv run pytest tests/unit/application passes | • _relax_dropped is moved inside the 'if reloaded' block, so a plain accepted column drop no longer removes NOT NULL and the next load fails<br>• The second preflight moves up together with the slot call, so a MongoDB read is planned from the saved cursor that the drop then clears<br>• The slot call is put above the refusal, so an unapproved reload waits up to 2 hours just to be refused | 8 |
| The ordering rule stays in the application layer and reuses what exists (`application-reuses-existing-slot-and-disk-calls`) | The order is decided in PlannedStep using the existing slot and free-disk interfaces, with no lock, file or database detail added. 8 = existing calls are reordered and nothing else in the source changes for this fix; 10 = the result is also no harder to read than before, with no new flag, helper or parameter. | • For this fix the only edited file under src/ is src/adops/application/run_pipeline.py, and it gains no import<br>• The reload still goes through _take_heavy_slot and _check_free_space; no second function takes the slot or measures the disk<br>• HeavySlotHold.take_if_needed keeps its own check for a slot that is already held, and _sync does not repeat that check<br>• HeavyReadSlot.hold, FreeSpace.free_bytes and PlannedStep's fields have the same signatures as before | • _sync gains its own 'if not slot.held' or 'if heavy.needs_slot' test, copying the rule that take_if_needed already owns<br>• The drop is passed into the slot code as a callback, so the lock code now knows about reloading tables<br>• A new flag on PlannedStep chooses between the old and the new order, leaving the unsafe order reachable | 8 |
| ADR-0018 says what a reload now protects, and no more (`adr-states-the-limited-promise`) | A reader of ADR-0018 learns the new order and which failures it protects against. 8 = one or two correct sentences beside the existing slot or Free-Space Check text; 10 = they also make clear that a failure after the drop can still leave the table missing. | • docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md says that a reload which needs the Heavy Read Slot takes it, then checks the free disk, and only then drops the table<br>• It says that a wait that runs out keeps the loaded table<br>• The new text does not promise that a reload always keeps Yesterday's Table, and agrees with the existing sentence that pii reloads drop the table first<br>• The text does not suggest that every reload waits: a reload that is not heavy takes no slot<br>• The addition is one or two sentences and leaves the start-of-Step check described as happening before any row is read | • The ADR says 'a failed reload now keeps Yesterday's Table', although a load that fails after the drop still leaves no table<br>• The sentence gives the new order but leaves out the disk check, so the reason for measuring after the wait is lost<br>• The new text says the disk is always checked after the slot, contradicting the check at the start of the Step | 8 |

Healer hint: Most likely _relax_dropped still runs before the slot, or a test passes without reaching the reload; in PlannedStep._sync put the slot and then the disk check above both Warehouse changes, and test with a table that is heavy only as a reload (a staged Full Refresh table for the disk cases).

</details>

### Phase 4 — Retry a Swap that clashes on Postgres

Technical ID: `make-postgres-swaps-survive-lock-clashes` · Staging Copy · infrastructure · medium

**Goal** — Make a Swap on Postgres succeed when it clashes with something else at the same moment: another Pipeline creating the same new raw schema, or a query that joins two of the Step's tables and deadlocks with it. A Swap on Postgres that retries after a clash, proved by a parallel first-Swap test and a reader deadlock test in which every Step's table holds its new rows.

**Why** — The Swap (the transaction that puts new rows into the visible tables) creates the Source's schema on a first run and locks the Step's tables one after another. Postgres can then reject it when another Pipeline creates the same schema, or cancel it to end a deadlock with a reader that holds one table and waits for another. The direct load retries the first case; the Swap retries neither, and once small tables use it, most Steps will go through it.

**Changes**

- Add a two-process test in test_parallel_runs_postgres.py, using the existing barrier helpers, in which both Pipelines reach CREATE SCHEMA for one new raw schema inside their first Swaps
- Add a test in which a reader holds one visible table of a two-table Step and then asks for the other, so the Swap and the reader deadlock; record which side Postgres cancels
- On Postgres, lock all existing visible tables of the Swap in one statement at the start of its transaction, in a fixed order, so the window for a deadlock is short; keep the lock order the same for every Swap
- Retry the whole Swap transaction a bounded number of times, following the direct load's pattern in pending_load.py, only for a deadlock or for the duplicate-schema or duplicate-table error of the first-Swap race; add a retry for the race only if its test reproduces it
- Check which driver error the Swap really raises; dlt's own race test recognises only dlt load errors and may not match a raw driver error
- Test that other Swap errors are not retried and that a clash on every attempt still ends in the existing 'swap failed' error with yesterday's rows kept; DuckDB behaviour is unchanged
- Reword the staging_load.py message 'the Step's next heavy load drops it' to 'next staged load', with its test constant, and the module docstring that names only heavy tables

**Files / areas**

- src/adops/infrastructure/staging_load.py
- tests/unit/infrastructure/test_parallel_runs_postgres.py
- tests/unit/infrastructure/test_staging_load.py

**How to verify**

- A Swap cancelled by a deadlock is retried and succeeds: A test in tests/unit/infrastructure/test_parallel_runs_postgres.py makes a reader hold one visible table of a two-table Step and then ask for the other while the Swap waits; it uses events or barriers, not only sleeps
- The first-Swap race is tested and the code matches the result: A two-process test makes both Swaps overlap at CREATE SCHEMA for one new raw schema, with one side sending it while the other side's transaction is still open, and shows that both processes reached that point
- Other errors fail at once and attempts are limited: A test raises a different database error in the Swap, for example a unique or not-null violation on a data table, and counts exactly one attempt
- Visible tables are locked together, first and in a fixed order: The first locking statement in the Swap transaction is one LOCK TABLE that names every existing visible table of the Swap, Child tables included
- A retried Swap stays all-or-nothing, and DuckDB is untouched: A test on DuckDB records the statements of a Swap, or raises an error in it, and shows no LOCK statement and exactly one attempt

**Done when** — A Swap on Postgres that retries after a clash, proved by a parallel first-Swap test and a reader deadlock test in which every Step's table holds its new rows. Every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g1: any retry branch (success after a race, attempts used up, other error) has its own test; the Postgres test Warehouse must be running
- g7: ruff check passes with the 100-character line limit
- g2: no domain or application file changes; the retry stays in infrastructure
- g5: connector tests swap on DuckDB, whose statements stay the same, so they must still pass; confirmed on the final pull request
- g6: the Postgres e2e job runs the changed Swap for any table of unknown size and must stay green; confirmed on the final pull request

<details><summary>Reference: full rubric</summary>

| Check | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| A Swap cancelled by a deadlock is retried and succeeds (`deadlock-retry-proved`) | A Swap that Postgres cancels to end a deadlock runs again as a whole new transaction and leaves the new rows in every table of the Step; a test proves this. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 8. | • A test in tests/unit/infrastructure/test_parallel_runs_postgres.py makes a reader hold one visible table of a two-table Step and then ask for the other while the Swap waits; it uses events or barriers, not only sleeps<br>• The test fixes or records which side Postgres cancels, and at least one test has the Swap as the cancelled side and shows a second attempt<br>• After the Swap both visible tables hold exactly the new rows, once each, and the Staging Copy schema is gone<br>• The test for the Swap as the cancelled side fails when the retry is removed | • Postgres always cancels the reader in the test, so it passes with no retry in the code<br>• The new lock at the start removes the deadlock from the test, and no other test forces the Swap to be cancelled<br>• Only the failed statement is run again inside the aborted transaction, which Postgres refuses | 8 |
| The first-Swap race is tested and the code matches the result (`first-swap-race-tested-honestly`) | Two Pipelines whose first Swaps create the same raw schema at the same moment are really run against Postgres. If the clash reproduces, it is retried; if it does not, the phase still passes with the test kept and no retry added for it. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 8. | • A two-process test makes both Swaps overlap at CREATE SCHEMA for one new raw schema, with one side sending it while the other side's transaction is still open, and shows that both processes reached that point<br>• The test asserts that both Pipelines succeed and that each visible table holds its own rows<br>• If the clash was reproduced: the retry condition matches the error Postgres really raised, and the test fails without that retry<br>• If the clash was not reproduced: the overlap test is kept and passes, src/adops has no retry branch for a schema or table race, and a comment or docstring at the test says what was tried and seen | • Both processes meet at a barrier long before the Swap, never overlap, and the race is reported as not reproduced<br>• A retry for DuplicateSchema is added by assumption, while the overlap raises a UniqueViolation on the schema catalogue, so the real clash still fails the Step<br>• A race that did not reproduce is still given a retry branch covered only by a made-up error | 8 |
| Other errors fail at once and attempts are limited (`only-clashes-are-retried`) | Only the named clashes are retried, a fixed number of times. Every other error, and a clash on every attempt, ends in the existing error with yesterday's rows kept. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 8. | • A test raises a different database error in the Swap, for example a unique or not-null violation on a data table, and counts exactly one attempt<br>• A test makes every attempt clash: the number of attempts equals the named constant, the error is SyncFailedError ending in 'swap failed', and all visible tables hold yesterday's rows<br>• The error text shown to the user holds no driver text, host, or row value<br>• The clash is recognised by the psycopg2 error type or SQLSTATE under dlt's wrapper, not by searching the message text | • Every DatabaseTransientException is retried, which also covers lost connections and other operational errors<br>• The retry is placed outside _in_warehouse, where the driver error has already been replaced by SyncFailedError, so it never matches<br>• StagingCopyLostError is retried, which hides lost rows behind several attempts | 8 |
| Visible tables are locked together, first and in a fixed order (`one-lock-order`) | On Postgres the Swap takes the strong lock it needs on all visible tables that exist, in one statement at the start of its transaction, in an order that does not depend on how the Step lists them. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 7. | • The first locking statement in the Swap transaction is one LOCK TABLE that names every existing visible table of the Swap, Child tables included<br>• The lock mode is ACCESS EXCLUSIVE, the one TRUNCATE needs, so no lock is raised later in the transaction<br>• A test shows the same lock order for two different orders of the tables<br>• A test shows that a first run, where some or all visible tables are missing, sends no LOCK for the missing ones and still swaps | • A weaker lock is taken first and TRUNCATE then raises it, which creates a new way to deadlock with a reader<br>• A Step with one new table fails because LOCK TABLE names a table that does not exist yet<br>• The tables are locked in the order of the Step file, so two Swaps of the same tables can still wait for each other | 7 |
| A retried Swap stays all-or-nothing, and DuckDB is untouched (`duckdb-and-atomicity-kept`) | Each attempt is one complete transaction, and a DuckDB Warehouse runs the same statements as before this phase. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 8. | • A test on DuckDB records the statements of a Swap, or raises an error in it, and shows no LOCK statement and exactly one attempt<br>• The existing tests test_a_failing_insert_on_the_second_table_rolls_back_the_first and test_the_swap_keeps_the_postgres_table_identity pass without changed assertions<br>• The Staging Copy is dropped only after a successful attempt, so a retry still finds its rows<br>• `grep -rn "next heavy load" src tests` prints nothing | • The clean-up runs in a finally block between attempts, so the second attempt finds no Staging Copy<br>• The retry also wraps DuckDB, so a locked file waits through several attempts before it is reported | 8 |

Healer hint: The likeliest failure is a deadlock test in which Postgres cancels the reader and not the Swap; give the reader's session a longer deadlock_timeout so the Swap is the one cancelled, and catch the psycopg2 cause inside _in_warehouse before it becomes SyncFailedError.

</details>

### Phase 5 — Load small Full Refresh tables through the Swap

Technical ID: `load-light-tables-through-staging-copy` · Yesterday's Table · cross-cutting · medium

**Goal** — Turn on staged loading for light Full Refresh tables (tables measured as within the size limit and fully replaced on each run) from SQL Sources and MongoDB, so a failed load or a failed Check keeps yesterday's table. A light Full Refresh Step from a SQL Source or MongoDB that fails its load or a Check keeps yesterday's rows in every staged table, on DuckDB and Postgres, proved by unit tests.

**Why** — Today a small table's new rows become visible before its quality checks run, so a failed run leaves bad or partial data for users. Large tables already avoid this by loading into a hidden copy first. This is one small slice across layers: a rule in the domain and its use in the application; the loading code itself needs no change.

**Changes**

- Add a separate pure rule in heavy_read.py: a LIGHT verdict with kind FULL_REFRESH or RELOAD_WAREHOUSE_SWITCH is staged; leave STAGED_OUTCOMES, needs_staging_load, needs_batched_read and needs_heavy_slot as they are
- Use the new rule in HeavyReads.staged_tables only, so light tables get no Heavy Read Slot, Batches, approval, stop, alert or heavy note, and add no setting
- Let the Free-Space Check cover light staged tables on DuckDB, and show 'Free-Space Check skipped on Postgres' only when the Step has a heavy staged table
- Correct the staging docstrings in heavy_reads.py and run_pipeline.py that still say heavy only
- Rewrite the roughly 8 unit tests that expect no Swap for light tables one by one; treat any wider list of failures as a possible regression
- Test every read kind with a LIGHT verdict: pii, redaction and key-retype reloads, Community tables and Incremental tables stay unstaged
- Test failed load, failed Check, Breaking Change, zero rows with and without source_not_empty, first run and Warehouse Switch for light tables, plus a staged but unbatched MongoDB collection with Child tables
- Test a light table loaded after accept-schema dropped it, a staged light table later changed to Incremental, and that the Step Fingerprint does not change

**Files / areas**

- src/adops/domain/heavy_read.py
- src/adops/application/heavy_reads.py
- src/adops/application/run_pipeline.py
- tests/unit/domain/test_heavy_read.py
- tests/unit/application/test_heavy_reads.py
- tests/unit/application/test_free_space_check.py
- tests/unit/application/test_run_pipeline.py
- tests/unit/infrastructure (test_staging_load.py, test_mongo_batches.py)
- tests/connectors/test_staged_loads.py

**How to verify**

- A failed light Step keeps yesterday's rows: Tests with a measured size under the limit cover each failure: failed load, Built-in Check, declared Check, volume Check and Breaking Change
- Excluded tables load as before and light tables get no heavy treatment: The new rule is its own function in src/adops/domain/heavy_read.py; STAGED_OUTCOMES, STAGED_KINDS, needs_staging_load, needs_batched_read and needs_heavy_slot are not changed in the diff
- The disk check counts light and heavy staged tables together: A test with several light tables, each fitting alone but not together, ends in NotEnoughDiskSpaceError that names all of them, with no preflight or sync event
- Empty reads, first runs and changed tables behave as agreed: Two light tests cover zero rows: with source_not_empty the visible rows stay; with it skipped the visible table, and for MongoDB its Child tables, end with 0 rows
- Old expectations and messages are changed one by one: Every changed existing assertion in the diff is about a light Full Refresh table gaining a Swap, discard or space check; none is removed without a replacement

**Done when** — A light Full Refresh Step from a SQL Source or MongoDB that fails its load or a Check keeps yesterday's rows in every staged table, on DuckDB and Postgres, proved by unit tests. Every check under *How to verify* passes its bar.

**Depends on** — Fix row counts for double-underscore table names, Protect visible tables before a staged load starts, Retry a Swap that clashes on Postgres

**Guards**

- g1: the new rule and the Postgres note condition are covered in both directions; coverage stays at 100% line and branch
- g2: the rule is pure Python in domain and is only called from application
- g5: tests/connectors/test_staged_loads.py has three tests that expect no Swap for light tables; change those expectations in this phase so the connector tests stay green
- g6: no e2e expectation about Swaps is known; the whole-Warehouse comparison in test_demo_sync.py must still pass
- g7: ruff check passes with the 100-character line limit

**Rollback** — Remove the light rule from HeavyReads.staged_tables and restore the changed messages and test expectations; light tables then load directly again, with no data migration. A Staging Copy left by a killed light run would have to be dropped by hand.

<details><summary>Reference: full rubric</summary>

| Check | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| A failed light Step keeps yesterday's rows (`failed-light-step-keeps-yesterday`) | On DuckDB and Postgres Warehouses, a light Full Refresh Step from a SQL Source or MongoDB (Child tables included) that fails in its load, a Built-in or declared Check, a volume Check or on a Breaking Change leaves every one of its staged visible tables with exactly yesterday's rows, and a good run shows the new rows after one Swap transaction. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 8. | • Tests with a measured size under the limit cover each failure: failed load, Built-in Check, declared Check, volume Check and Breaking Change<br>• At least one failed Check on a light SQL table and one on a light MongoDB collection with a Child table compare the visible row values, not only counts or events, on DuckDB and on Postgres<br>• In a Step with two light tables where the second fails, both visible tables keep yesterday's rows<br>• A good run calls the Swap once with all staged tables of the Step, after the last Check and before the saved shape is written<br>• The MongoDB test loads the collection as staged with an empty batched set | • The test uses a SQLite Source with no given size; that size is unknown, so the table was already staged and nothing new is proved<br>• The MongoDB case passes the collection as batched too, so the staged but unbatched path is never run<br>• Only the first table of a failing Step is checked | 8 |
| Excluded tables load as before and light tables get no heavy treatment (`excluded-reads-unchanged`) | Light tables still take no Heavy Read Slot, Batches, approval, Heavy Read Stop, Heavy Read Alert or heavy note, and pii and key-retype reloads, Community tables and Incremental tables load exactly as before this phase. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 8. | • The new rule is its own function in src/adops/domain/heavy_read.py; STAGED_OUTCOMES, STAGED_KINDS, needs_staging_load, needs_batched_read and needs_heavy_slot are not changed in the diff<br>• A domain test goes through every ReadKind with a LIGHT verdict and expects staging only for FULL_REFRESH and RELOAD_WAREHOUSE_SWITCH<br>• An application test with a light table that has a pii reload shows a drop, a sync call whose staged set leaves that table out, and no Swap for it, while a light neighbour in the same Step is swapped<br>• A run test with only light tables shows no Slot event, an empty batched set, no alert and no heavy note<br>• Tests show that Community tables, Incremental first runs, cursor runs and backfills with a light size stay out of the staged set | • LIGHT is added to STAGED_OUTCOMES, so small tables are also read in Batches and light pii reloads are staged<br>• The set of kinds is copied from STAGED_KINDS, so redaction reloads keep rows that should have been removed<br>• The rule forgets the Full Refresh mode, so an Incremental table after a Warehouse Switch is staged and loses its cursor | 8 |
| The disk check counts light and heavy staged tables together (`space-check-covers-light`) | On DuckDB, a Step whose staged tables together (light and heavy) do not fit on the disk stops before any Source read, with a clear message and yesterday's rows kept. A Postgres Step gets the 'skipped' note only when it has a heavy staged table. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 8. | • A test with several light tables, each fitting alone but not together, ends in NotEnoughDiskSpaceError that names all of them, with no preflight or sync event<br>• A test with one light and one heavy staged table shows that the needed size is 1.5 times the sum of both<br>• On Postgres a Step with only light tables has no Free-Space Check note, and a Step with a heavy or unknown-size staged table still has 'Free-Space Check skipped on Postgres'<br>• The former test test_a_light_step_gets_no_free_space_note_and_no_measurement is split: the DuckDB case with 0 bytes free now expects a refusal, and the Postgres case still expects no note | • The Postgres note is shown only for approved or unapproved tables, so a table of unknown size loses its note<br>• The DuckDB case is removed from the old test and no refusal test takes its place<br>• The test has only one light table, so a check that looks at the largest table instead of the sum would pass | 8 |
| Empty reads, first runs and changed tables behave as agreed (`edge-runs-covered`) | A zero-row light read keeps Yesterday's Table through source_not_empty, and empties the table only when that Check is skipped; first runs, a Warehouse Switch and mode changes also work for light tables. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 7. | • Two light tests cover zero rows: with source_not_empty the visible rows stay; with it skipped the visible table, and for MongoDB its Child tables, end with 0 rows<br>• Tests cover a light first run and a light run after a Warehouse Switch, where the visible table is created by the Swap<br>• A test loads a light table again after accept-schema has dropped it<br>• A test changes a staged light table to Incremental: the next run loads all rows, and the one after starts from the saved cursor without duplicates<br>• A test or a short code check shows that the Step Fingerprint of a light Step is the same as before this phase | • The table changed to Incremental is run only once, so a cursor that was never saved is not noticed<br>• The zero-row test empties the main collection and forgets yesterday's Child rows | 7 |
| Old expectations and messages are changed one by one (`tests-and-texts-changed-on-purpose`) | Only tests that said light tables are not swapped get new expectations, and no user message or docstring still says that only heavy tables use a Staging Copy. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 7. | • Every changed existing assertion in the diff is about a light Full Refresh table gaining a Swap, discard or space check; none is removed without a replacement<br>• A light Step with only Incremental tables still has a test that expects no Swap and no discard<br>• `grep -rn "next heavy load\\|heavy tables load through" src tests` prints nothing<br>• The docstrings in heavy_reads.py, run_pipeline.py and staging_load.py that describe staging no longer limit it to heavy tables<br>• The three tests in tests/connectors/test_staged_loads.py that use the limit None now expect a Swap for each such run, with exact counts | • Exact event lists are replaced by 'swap is in events', so the order of Check, Swap and saved shape is no longer tested<br>• needs_batched_read's text is changed too, although Batches are still for heavy tables only | 7 |

Healer hint: The likeliest failure is a test that never reaches the light path because its Source has no measured size; give the table explicit rows and bytes under the limit, assert the batched set is empty, and compare the visible row values after the failure.

</details>

### Phase 6 — Test real Sources and document the new guarantee

Technical ID: `prove-and-document-staged-light-tables` · Yesterday's Table · cross-cutting · medium

**Goal** — Prove on real MySQL, MariaDB, SQL Server and MongoDB that a failed run of a small Full Refresh table keeps yesterday's rows, correct every document that limits this promise to heavy tables, and bring the whole change to main through one pull request. One pull request with the real-Source tests and corrected documents, all CI jobs green, merged to main only after the user agrees.

**Why** — Unit tests use stand-in Sources, so the promise must also be shown on the real databases users connect to. The documents and website now say that small tables have no such protection, which becomes wrong with this change, and they are published as soon as the change is merged.

**Changes**

- Turn the 'direct' cases in test_staged_loads.py into 'light staged' cases and add a failed Check and a failed load on a light table for each real Source, with MongoDB Child tables included; keep the tables tiny
- Add a dated round to ADR-0018 with the rule and the measured 0.95x to 1.46x run time, take 'every replace table through the Swap' off its deferred list, and add short corrections to ADR-0004, 0019 and 0021
- Correct the general README texts, the six GLOSSARY entries and the volume-check text in promotion.md, which says loaded rows stay after a halt
- Correct the website feature texts; keep dated comparison lines and the 0.16.0 upgrade notes as history
- Say everywhere that the change comes with the release after 0.16.0, since the site goes live on merge and no release is made
- Write upgrade notes: a DuckDB Step can now stop when the copies of all its staged tables do not fit; _dlt_load_id of a swapped row has no match in _dlt_loads; removed or renamed Steps can leave a Staging Copy behind
- Keep the exceptions in the texts: pii and key-retype reloads, Community and Incremental tables; there is no Yesterday's Table on a new Warehouse after a switch; state two known limits: accept-schema on one MongoDB table can still replay a leftover of a neighbour table, and readers wait while a Swap holds its locks on Postgres
- Work on a branch, commit only this horizon's files, open one pull request, get every CI job green, show the user the chosen defaults and the gap between site and release, and ask before merging

**Files / areas**

- tests/connectors/test_staged_loads.py
- docs/adr/ (0018, 0004, 0019 and 0021)
- GLOSSARY.md
- README.md
- docs/playbooks/ (promotion.md, upgrade-a-server.md)
- site/index.html
- site/llms-summary.md

**How to verify**

- Real databases show that a failed light run keeps yesterday's rows: tests/connectors/test_staged_loads.py has light cases (no heavy limit set) for a good run, a failed declared Check and a failed load, run for every real Source kind the file supports
- No current text limits the guarantee to heavy tables: GLOSSARY.md: the six entries that mention it (Heavy read, Heavy Read, Staging Copy, Free-Space Check, Yesterday's Table and Volume Anomaly Check) describe light Full Refresh tables correctly; 'A light table has no such guarantee' and 'A halt does not roll back the loaded rows' no longer stand as general statements
- A reader learns what is not covered and what can go wrong: Wherever the new guarantee is described in full (README, ADR-0018 and GLOSSARY), pii and key-retype reloads, Community tables and Incremental tables are named as exceptions
- One green pull request, merged only after a yes, with no release: `gh pr checks <number>` shows every job as passed for the last commit of the pull request, with no job skipped or left out

**Done when** — One pull request with the real-Source tests and corrected documents, all CI jobs green, merged to main only after the user agrees. Every check under *How to verify* passes its bar.

**Depends on** — Load small Full Refresh tables through the Swap, Wait for the Heavy Read Slot before dropping

**Guards**

- g1: no new src code is planned; the unit job must stay at 100% line and branch coverage on the pull request
- g3: run the Identifier Guard on the staged docs and site files before each commit; use no real addresses, hostnames or account ids in examples
- g4: the same guard must pass over all tracked files in CI
- g5: only tiny tables are added, so each connector job stays under 15 minutes
- g6: both Docker e2e jobs must pass on the pull request within 30 minutes each
- g7: ruff check passes on the changed connector tests
- g10: run scripts/build_site.py locally so links and pages build; the texts name the release after 0.16.0 because they go live on merge
- g11: no version change and no tag, so nothing is published to PyPI

**Rollback** — Revert the merge commit on main; this restores the old behaviour and republishes the old site and documents.

<details><summary>Reference: full rubric</summary>

| Check | Rule | Pass criteria | Failure examples | Min |
|---|---|---|---|---|
| Real databases show that a failed light run keeps yesterday's rows (`real-sources-proved`) | Staged light loads are proved on real MySQL/MariaDB, SQL Server and MongoDB: a good run swaps, and a failed Check and a failed load both leave exactly yesterday's rows. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 8. | • tests/connectors/test_staged_loads.py has light cases (no heavy limit set) for a good run, a failed declared Check and a failed load, run for every real Source kind the file supports<br>• Each failure case first loads the table, then changes the Source rows, and after the failure compares the visible row values with the first load<br>• The MongoDB cases also compare the Child table orders__items, and show that no Batch was read<br>• The good run asserts exactly one Swap naming all its tables, and every case asserts that no heavy_ schema is left<br>• The failed load gets past the first read of the Source, so rows were on their way when it failed<br>• `uv run pytest tests/connectors -k <mysql\|mssql\|mongodb>` passes on the pull request with no new case skipped | • The failed-load case uses a wrong password or a missing table, so the run stops before any load and proves nothing about the Staging Copy<br>• The Source is not changed between the two runs, so new rows and yesterday's rows look the same<br>• The cases still set the heavy limit of 2 rows, so they repeat the heavy proof<br>• Table statistics are not refreshed, so the size is unknown and the light rule is not reached | 8 |
| No current text limits the guarantee to heavy tables (`no-heavy-only-claim-left`) | ADR-0018, GLOSSARY, README, playbooks, site text and other docs that call the guarantee heavy-only are corrected, while text about past versions stays as history. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 8. | • GLOSSARY.md: the six entries that mention it (Heavy read, Heavy Read, Staging Copy, Free-Space Check, Yesterday's Table and Volume Anomaly Check) describe light Full Refresh tables correctly; 'A light table has no such guarantee' and 'A halt does not roll back the loaded rows' no longer stand as general statements<br>• docs/playbooks/promotion.md and docs/adr/0021 say that after a volume halt a staged Full Refresh table keeps yesterday's rows, while an Incremental table keeps the loaded ones<br>• docs/adr/0018 has a dated round with the rule and the measured 0.95x to 1.46x, says which cases were not measured, and no longer lists 'Routing every replace table through the Swap' as deferred<br>• docs/adr/0004 and docs/adr/0019 carry a short correction<br>• The feature texts in README.md, site/index.html and site/llms-summary.md are corrected; the 0.16.0 upgrade notes and the dated 're-checked' lines are unchanged in the diff | • Only texts with the word 'heavy' are searched, so the volume-halt statements in promotion.md and ADR-0021 stay wrong<br>• The dated 0.16 line on the website is rewritten, so it now claims something 0.16.0 does not do<br>• ADR-0018 gets the new round but its older paragraph still says 'heavy tables only' with no pointer to it | 8 |
| A reader learns what is not covered and what can go wrong (`exceptions-and-limits-stated`) | The documents promise no more than the software does, and tell an upgrading user what can change for them. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 8. | • Wherever the new guarantee is described in full (README, ADR-0018 and GLOSSARY), pii and key-retype reloads, Community tables and Incremental tables are named as exceptions<br>• The upgrade notes say that a DuckDB Step can now stop when the copies of all its staged tables do not fit, how much space is needed, and what the user can do<br>• The upgrade notes say that _dlt_load_id of a swapped row has no match in _dlt_loads, and that a renamed or removed Step can leave a schema to drop by hand, with the way to find it<br>• ADR-0018 states that a new Warehouse has no Yesterday's Table after a switch, that accept-schema on one MongoDB table can still replay a neighbour's leftover, and that readers wait while a Swap holds its locks on Postgres<br>• README, the playbook and the site text say that the change comes with the release after 0.16.0 | • The text says 'every failed run keeps yesterday's table', which is wrong for a pii reload that drops the table first<br>• The upgrade note names the disk rule but not the 1.5 times size or the message the user will see<br>• The site says small tables are protected with no version, while PyPI still offers 0.16.0 | 8 |
| One green pull request, merged only after a yes, with no release (`clean-merge-without-release`) | All CI jobs are green on one pull request, it is merged only after the user is asked, and nothing is published to PyPI. Scale: 10 = nothing left to ask for, 8 = competent and complete; pass from 8. | • `gh pr checks <number>` shows every job as passed for the last commit of the pull request, with no job skipped or left out<br>• The pull request's file list has no .DS_Store and no file unrelated to this change<br>• The pull request text names the chosen defaults (no opt-out, no Slot or note for light tables, the disk check covers light tables) and the gap between the live site and the published version<br>• The merge commit exists only if the user agreed to it after the checks were green; without an answer the pull request stays open and ready<br>• `git diff <base> -- src/adops/__init__.py pyproject.toml` shows no version change, and `git tag --contains <merge commit>` prints nothing | • A flaky job is run again until it is green, and the failure is not mentioned<br>• A last documents commit is pushed after the user agreed, and the merge happens before its checks finish<br>• The untracked .DS_Store files in the working folder are added with a broad git add | 8 |

Healer hint: The likeliest failure is a heavy-only statement that does not use the word heavy, such as the volume-halt text in promotion.md and ADR-0021; search for 'halt', 'loaded rows', 'Yesterday' and 'Staging Copy' across docs, README, GLOSSARY and site, and correct every general statement.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| measurement | # Measurement, 2026-12-26 (throwaway script, whole runs through run_and_record, commit a0012c6)<br>Machine: Apple Silicon Mac, 10 CPUs. Real postgres:17 and mongo:8 in Docker as Source; Warehouse DuckDB file or Postgres 17.<br>Staged mode = today's staged path with needs_staging_load also true for LIGHT tables (nothing else changed).<br>Columns: first run s; median repeat s [min-max]; swap s; peak MB (DuckDB file+wal or pg_database_size); end MB.<br>Gate: more than 2x -> stop and ask. Result: PASSED (0.95x-1.46x; worst is a 100-row table's first run, +0.22 s).<br>Not measured: a table at the 1M-row limit; failed runs; 300k rows has one repeat only.<br>pg 1x100 duckdb direct 0.49 / 0.50, staged 0.71 / 0.57 (1.46x first, 1.14x repeat)<br>pg 1x100 postgres direct 0.49 / 0.49, staged 0.66 / 0.64 (1.36x first, 1.32x repeat)<br>pg       10x1000 duckdb   direct    4.48       4.60 [4.54-4.81]   0.00     6.2    5.5<br>pg       10x1000 duckdb   staged    4.66       4.76 [4.61-4.79]   0.04    10.8   10.8<br>                 duckdb   ratio: first 1.04x, repeat 1.03x, +0.16s<br>pg       10x1000 postgres direct    4.04       4.18 [4.14-4.50]   0.00    13.7   13.6<br>pg       10x1000 postgres staged    3.95       4.23 [4.17-4.28]   0.04    13.4   10.6<br>                 postgres ratio: first 0.98x, repeat 1.01x, +0.04s<br>pg       1x50000 duckdb   direct    4.30       4.30 [4.25-4.33]   0.00    10.7    4.7<br>pg       1x50000 duckdb   staged    4.63       4.36 [4.36-4.38]   0.03     8.4    8.4<br>                 duckdb   ratio: first 1.07x, repeat 1.02x, +0.07s<br>pg       1x50000 postgres direct    2.45       2.44 [2.42-2.52]   0.00    32.6   29.2<br>pg       1x50000 postgres staged    2.46       2.40 [2.37-2.42]   0.05    32.3   16.4<br>                 postgres ratio: first 1.00x, repeat 0.98x, +-0.04s<br>mongo      1x100 duckdb   direct    0.44       0.53 [0.52-0.60]   0.00     3.7    3.7<br>mongo      1x100 duckdb   staged    0.64       0.64 [0.63-0.70]   0.01     3.4    2.9<br>                 duckdb   ratio: first 1.43x, repeat 1.19x, +0.10s<br>mongo      1x100 postgres direct    0.51       0.53 [0.53-0.68]   0.00     8.4    8.4<br>mongo      1x100 postgres staged    0.70       0.61 [0.58-0.71]   0.01     8.4    8.2<br>                 postgres ratio: first 1.37x, repeat 1.14x, +0.08s<br>mongo    1x10000 duckdb   direct    2.05       2.14 [2.12-2.25]   0.00     6.3    3.9<br>mongo    1x10000 duckdb   staged    2.19       2.29 [2.28-2.39]   0.02     6.3    5.0<br>                 duckdb   ratio: first 1.07x, repeat 1.07x, +0.15s<br>mongo    1x10000 postgres direct    1.99       1.96 [1.95-2.00]   0.00    17.2   17.0<br>mongo    1x10000 postgres staged    1.93       2.01 [2.01-2.11]   0.02    15.9   11.3<br>                 postgres ratio: first 0.97x, repeat 1.03x, +0.05s<br>mongo     5x1000 duckdb   direct    2.68       3.12 [3.08-3.16]   0.00     6.1    5.8<br>mongo     5x1000 duckdb   staged    2.95       3.40 [3.40-3.40]   0.04    10.8   10.8<br>                 duckdb   ratio: first 1.10x, repeat 1.09x, +0.28s<br>mongo     5x1000 postgres direct    2.98       3.16 [3.14-3.18]   0.00    13.9   13.9<br>mongo     5x1000 postgres staged    2.93       3.28 [3.23-3.33]   0.04    13.0   10.3<br>                 postgres ratio: first 0.98x, repeat 1.04x, +0.12s<br>pg      1x300000 duckdb   direct   23.08      23.27 [23.27-23.27]   0.00    14.2   14.4<br>pg      1x300000 duckdb   staged   23.57      23.36 [23.36-23.36]   0.15    38.0   38.0<br>                 duckdb   ratio: first 1.02x, repeat 1.00x, +0.09s<br>pg      1x300000 postgres direct   11.84      11.91 [11.91-11.91]   0.00   189.3  132.5<br>pg      1x300000 postgres staged   11.20      11.46 [11.46-11.46]   0.25   168.9   58.2<br>                 postgres ratio: first 0.95x, repeat 0.96x, +-0.46s<br>DuckDB file over 12 runs, 1x40000 rows, end MB: direct 4.2-4.5, staged 4.5-7.6, no growth trend; peak up to 9.4 direct, 12.6 staged.<br> |  | The 2x gate passed (0.95x-1.46x), so no measuring phase is needed; quote these numbers in ADR-0018. |
| needs: single place that decides staging | present. domain/heavy_read.py:287-311 holds STAGED_OUTCOMES, STAGED_KINDS, needs_staging_load and needs_batched_read. HeavyReads.staged_tables (application/heavy_reads.py:184-192) adds the Full Refresh mode filter. staged_in_order (:203) and staged_bytes (:208) derive from it; batched_tables (:195) and needs_slot (:176) do not. The only src consumers are run_pipeline.py:468, 491, 497, 564 and 571. | src/adops/application/heavy_reads.py | Add a separate pure rule (LIGHT + FULL_REFRESH or RELOAD_WAREHOUSE_SWITCH) and OR it into staged_tables only. Batches, Slot, approvals, stops, alerts and heavy notes then stay heavy-only. Everything reading staged_tables (sync, swap, discard, Free-Space Check) picks up light tables automatically. |
| needs: load, swap and discard work for a staged but not batched table | present, by code reading. SQL _load_staged never looks at batched (sql_table_load.py:115-133). Mongo preflight with batched=False keeps the documents in memory (mongo_feed.py:128-130) and _load_staged_documents uses fed.resource either way (document_load.py:86-117). measurement.md says the staged mode was run on Postgres and Mongo Sources with only needs_staging_load widened to LIGHT, so batched stayed false there. | src/adops/infrastructure/document_load.py | No loader change is needed. Existing Mongo staged tests pass STAGED as batched too (test_mongo_batches.py:98-101), so add a staged-but-not-batched Mongo test with Child tables. |
| conflict: Mongo preflight derives the staged set from batched | _preflight_collection computes staged as Full Refresh tables in `batched` (dlt_sync.py:368-371) and settles the leftover there. In a Mongo Step mixing a light Full Refresh and an Incremental collection, the light one would be missing from that list, so _finish_pending_load replays the package into the visible table (pending_load.py:128-139). _sync_documents then sees `settled` is not None and skips the staged-aware settle (dlt_sync.py:390-398). An all-Full-Refresh Mongo Step is safe (returns at :359-360, settled at :397), and so is SQL (:211-213). | src/adops/infrastructure/dlt_sync.py | Must be fixed in or before the phase that turns the light rule on. After the change light tables stop entering the Step's own pipeline, so the leftover mostly comes from a run killed before the upgrade, or from a table that was Incremental or pii-reloaded. The first run after upgrade is exactly when it can happen. Reuse events_after_a_killed_mixed_run (test_mongo_batches.py ~:607) with batched empty. |
| Sync.preflight signature: implementers, fakes, callers | Port: ports.py:221-230. Implementer: DltSync.preflight (dlt_sync.py:166), passed on through _preflight_documents (:324) and _preflight_collection (:346). MongoFeed.preflight (mongo_feed.py:96) and CommunityFeed.preflight (community_feed.py:263) are not the port. Callers: run_pipeline.py:468 and :564, accept_schema.py:166. Fakes: tests/unit/application/fakes.py:272, test_dagster_orchestrator.py:145, test_mcp_server.py:193, plus closures with exactly (step, source, warehouse, batched) at test_run_pipeline.py:243 and test_accept_schema.py:118. About 25 direct adapter calls in tests rely on the adapter's default for batched. | src/adops/application/ports.py | Option A: add `staged: frozenset[str]` after batched (default empty on the adapter), and update 3 callers, 3 fakes and 2 closures in the same phase. Option B: no port change; in _preflight_collection treat every Full Refresh table of the Step as staged. B looks safe because a light pii reload aborts the leftover anyway (pii_reset.py:31-34) and a dropped leftover is read again, but it hides the rule in the adapter. A matches the port's explicit style. |
| accept-schema can replay a neighbour's leftover | accept_schema.py:166 runs preflight on a Step cut down to the one table (_only_step_with, :358-373). For an Incremental Mongo collection that still settles the leftover (dlt_sync.py:368-371), and the staged list cannot name a Full Refresh neighbour that was cut away, so its rows could be replayed into the visible table. The same gap exists today for heavy tables. Inferred from code, not run. | src/adops/application/accept_schema.py | Neither signature option fixes this. Decide: fix it narrowly or record it as a known limit. Do not claim killed-run rows can never reach a light table unless it is covered. |
| LIGHT verdict on pii, redaction and key-retype reloads | Yes, a reload can be LIGHT: _judge_table_size ignores kind (heavy_read.py:256-272). rejudge_reloads changes the kind to RELOAD_PII_* or RELOAD_REDACTION_CHANGE (heavy_reads.py:152-155) before staged is read at run_pipeline.py:571, so the proposed kind filter excludes them and they drop first and load direct. A reload cause wins over a Warehouse Switch (heavy_reads.py:66-72). Key-retype reloads exist only for Community (run_pipeline.py:627-635), whose verdict is always NOT_JUDGED (heavy_read.py:232). Heavy pii reloads drop first and are then staged, as today. | src/adops/application/heavy_reads.py | The rule is enough by itself. Add domain tests over every kind x LIGHT, and an application test that a light pii reload calls sync with an empty staged set for that table. Before the rejudge the table counts as FULL_REFRESH, so the first Free-Space Check includes it; harmless. |
| staging after accept-schema dropped the table | In dev or --branch, accept-schema drops the table itself. ADR-0018 says the next run reads it again; by then its accepted shape is saved, so the expected kind is plain FULL_REFRESH and a light one would be staged with no visible table. _swap_table creates it (staging_load.py:203-205). The saved-shape step was not traced line by line. | src/adops/infrastructure/staging_load.py | Works, but 'pii reloads stay drop-first' is exact only for reloads found inside a run. Cover the path with one test. |
| first-ever run and Warehouse Switch, visible table absent | Kind is FULL_REFRESH or RELOAD_WAREHOUSE_SWITCH (heavy_reads.py:70-74); both are in the proposed rule. Swap creates the raw schema and table with CREATE TABLE AS, then inserts (staging_load.py:203-211); covered by test_staging_load.py:219. A zero-row first read creates no visible table (test_staging_load.py:239). With no visible table visible_types is empty, so no Variant Column is made. switched_away needs the Step's own dlt folder (dlt_state_folder.py:56), and _copy builds that pipeline (dlt_sync.py:294), whose construction makes the folder per the docstring at dlt_state_folder.py:53. | src/adops/infrastructure/staging_load.py | No code change needed for either case. After a Switch there is no Yesterday's Table on the new Warehouse, so docs must not promise one. Add a light Switch test (heavy one: test_heavy_reads.py:791). |
| dlt schema and type knowledge for light staged tables | Staged loads compare the Source with the visible table's real columns, not dlt's schema (sql_table_load.py:136-155; document_load.py:41-52), so Variant Columns work the same. test_staging_load.py:560 covers heavy to light and back, test_mongo_batches.py:406 compares staged with light output, and connector test_staged_loads.py:203 mixes both paths over every column type. A Step whose tables are all staged never loads through its own pipeline, so its raw schema gets no _dlt_loads, _dlt_version or _dlt_pipeline_state rows from it. | src/adops/infrastructure/sql_table_load.py | No retype work needed. Existing direct-loaded tables move to the Swap in place. Worth one test: a light staged table later changed to Incremental. |
| Free-Space Check: timing and double run | First run at run_pipeline.py:463, after heavy_facts and the approval stop, before the Slot and any preflight read. Second run at :560 whenever anything was reloaded, which is AFTER _drop_for_reload (:558). The second check covers all staged tables, not only the reloaded one. test_free_space_check.py:212 pins refusal after the drop. | src/adops/application/run_pipeline.py | With light tables counted, a light Full Refresh neighbour can make the second check stop the Step after a pii table is already dropped, while the message says 'yesterday's table is kept'. Cheapest fix: run the second check before _drop_for_reload, next to the refusal at :551-555 that already carries the comment 'Before the first Warehouse change'; then update the event list at test_free_space_check.py:212. Otherwise state the limit. |
| Free-Space Check: exact texts | SHORT raises NotEnoughDiskSpaceError with: 'Step {step}: not enough free disk to read {tables}: needs {1.5x} (1.5 x {size} Source size), {free} free; yesterday's table is kept' (free_space.py:41-47); it is not in RETRYABLE_ERRORS (run_pipeline.py:260). UNKNOWN adds: 'Free-Space Check could not measure the Source size or the free disk for {tables}; the read went ahead' (:50-54). Postgres adds: 'Free-Space Check skipped on Postgres' (:57). A repeated note is shown once (run_pipeline.py:506). | src/adops/domain/free_space.py | Texts work for light tables. The module docstring (:1) and ports.py:190 say 'heavy'. A Step with many small tables lists every name; acceptable. |
| Free-Space Check: what a light-only Step prints | DuckDB with room: nothing. DuckDB short: the Step fails before any read. DuckDB with unmeasurable disk: the UNKNOWN note; the size itself is always known because LIGHT needs both rows and bytes (heavy_read.py:259-265), but one SIZE_UNKNOWN neighbour makes the whole sum None (free_space.py:23-30). Postgres: 'Free-Space Check skipped on Postgres' on every run, because _check_free_space only asks whether any table is staged (run_pipeline.py:491-495). | src/adops/application/run_pipeline.py | To keep light-only Postgres Steps quiet, the note needs a heavy-staged condition, e.g. staged_tables & batched_tables (every heavy staged table is batched, test_heavy_read.py:483). This is a visible choice the user has not confirmed. test_free_space_check.py:163 expects no note and no measurement on both Warehouses; its DuckDB case has 0 free bytes and will now refuse. |
| needs: LIGHT means measured | present. An unmeasured size is SIZE_UNKNOWN and already staged today. That includes a Postgres Source table never analyzed (reltuples -1, source_statistics.py:25-39 and heavy_read.py:263-264) and every SQLite test Source (table_size returns None for unknown dialects). | src/adops/infrastructure/source_statistics.py | Unit tests that run a real DltSync through a planned Step with SQLite already use the staged path and should not change. Tests that must prove LIGHT need explicit facts (MeasuredMongo or fake heavy_facts) or a real analyzed Source. |
| conflict: '__' in SQL table names, name mismatch | Checked by snippet: NAMING.normalize_table_identifier('orders__items') = 'orders_items', but dlt names the table with normalize_tables_path = 'orders__items' (dlt json/helpers.py:35-39; compute_table_schema also gave 'orders__items'). adops uses the first form for row counts (sql_table_load.py:92, 133), measurement (warehouse_measurement.py:82), visible types (sql_table_load.py:147), _remember_staged (dlt_sync.py:278), the settle list (dlt_sync.py:272), pii reset (raw_tables.py:113), none_exist (warehouse_schemas.py:130) and Mongo loads (document_load.py:46, 80, 113). So rows_loaded and measured rows are 0 on both paths. SQL table names have no pattern that forbids '__' (pipeline.py:138). | src/adops/infrastructure/sql_table_load.py | Names without '__' give the same result from both functions in the samples tried, so switching the main-table lookups to normalize_tables_path is a small shared fix. Community column handling (warehouse_measurement.py:119-124) is a separate matter; leave it. |
| conflict: '__' light tables would silently go stale or empty another table | Path by code reading, not run. Normal case: row_count_matches sees 0 against N and fails (checks.py:297-302); staged then discards, so yesterday's rows stay (today the rows land and the Step still fails). If row_count_matches is skipped with a reason: Checks pass, _remember_staged stores {'orders_items': 0}, _swap_table finds no staging columns for 'orders_items' and rows is 0, so StagingCopyLostError is not raised (staging_load.py:191-200). If a visible table named orders_items exists (another table) it is EMPTIED; otherwise nothing happens. clear() then drops the Staging Copy with the real rows and the Step PASSES. Today the same setup does refresh orders__items. | src/adops/infrastructure/staging_load.py | Real data-loss and silent-staleness regression for light tables; heavy ones have it already. Fix before enabling the rule: use one correct loaded-name function for the staged names and row counts, or as a minimum keep tables whose two normalized names differ on the direct path. Add a test with row_count_matches skipped and a separate orders_items table present. |
| zero-row light read | source_not_empty runs on preflight facts before any load (run_pipeline.py:524-528), so Yesterday's Table stays. When it is skipped, the Swap empties a present visible table (staging_load.py:194-200; test_staging_load.py:228). For Mongo, yesterday's Child tables are listed with 0 rows and are emptied too (document_load.py:102-103). | src/adops/infrastructure/staging_load.py | Matches the decided behaviour; needs only a light-path test. |
| first Swaps racing on Postgres | _swap_table runs CREATE SCHEMA IF NOT EXISTS (staging_load.py:204). The dlt load has a schema-race retry (pending_load.py:36-57), but the Swap has none: any error becomes SyncFailedError 'swap failed' (staging_load.py:122-130), which is not retryable (run_pipeline.py:260). test_parallel_runs_postgres.py:128 covers two first loads on the direct path only. The race on the Swap is inferred, not reproduced. | src/adops/infrastructure/staging_load.py | First runs of new light Pipelines on one Source would now meet it, where today dlt retries. Either retry the Swap on a schema race and add a parallel staged test, or record it as a known limit. |
| tests: assertions that will break, unit | About 8 tests. tests/unit/application/test_heavy_reads.py: :344 facts_for_every_table (gains swap), :766 staged_tables_are_the_heavy_full_refresh_ones, :818 reloaded_incremental_never_staged (light order_items becomes staged), :931 light_step_makes_no_swap, :942 failing_light_step_no_discard. test_free_space_check.py:163 (2 params) and :212 if the second check moves. test_run_pipeline.py:5305 (light order_items adds a swap event). Tests on RecordingSync.calls are safe because fakes.py records swap and discard only in events. | tests/unit/application/test_heavy_reads.py | Rewrite these on purpose, one by one: invert the light ones and keep a light-only Incremental Step with no swap. A wider failure list than this is a warning sign, not something to bulk-update. |
| tests: domain, adapter-level and Dagster | tests/unit/domain/test_heavy_read.py:441, 471 and 483 assert LIGHT is not in needs_staging_load and that every staged read is batched; they stay true if the light rule is a separate function. Adapter tests in test_staging_load.py (:318, :560, :720) and test_mongo_batches.py (:675) pass staged explicitly and stay green. The Dagster RecordingSync returns LIGHT facts and records swap in calls (test_dagster_orchestrator.py:142, :173), but its exact-equality assertion (:355) stops at preflight. Community tests stay unstaged (test_run_pipeline.py:5777). | tests/unit/domain/test_heavy_read.py | Adding LIGHT to STAGED_OUTCOMES would break these guards, which is the signal wanted. Names that say 'light' for the direct path become misleading; rename only where touched. |
| tests: connectors and e2e | tests/connectors/test_staged_loads.py uses limit None to mean the direct path and asserts no Swap there: :219, :242 and :268 (3 sql_only tests, run per SQL Source) will fail, and the 'direct' ids (:181, :202) lose their meaning. No assertion on _dlt_loads or _dlt_load_id was found in tests/connectors or tests/e2e; test_mongodb_documents.py:321 uses _dlt_id and _dlt_root_id on an updated-document case. In e2e no assertion on swaps or staging was found; tests/e2e/test_demo_sync.py:404 compares whole Warehouse contents, which a Swap should not disturb as staging schemas are dropped. | tests/connectors/test_staged_loads.py | Turn limit None into 'light staged' and heavy LIMIT into 'heavy staged', and extend this file for failed Check and failed load on light tables. That proves criterion 8 on real Sources with few new tests and stays inside the 15-minute job limit (g5). |
| consumers of _dlt_loads and _dlt_load_id | None in src: grep finds no use. Freshness alerts and the volume baseline read adops's own load history, outcome 'loaded' only (adops_store.py:530-576), filled from StepReport.rows_loaded (run_pipeline.py:1195-1236). A failed Check still reports the rows it read, as for heavy tables. Tests that touch dlt tables: test_staging_load.py:364-370 and test_parallel_runs_postgres.py:168 (direct adapter load). No template mentions these tables. | src/adops/infrastructure/adops_store.py | No code change. User-visible effect: rows of a swapped light table carry a _dlt_load_id that has no row in raw_<source>._dlt_loads (ADR-0018:70), so a user's own dbt join on it returns nothing. Now common, so mention it in the upgrade notes. |
| Step Fingerprint and Run Log | heavy and stale_after are excluded from the table's model_dump (pipeline.py:146-148) and the task adds no Pipeline or project setting. Step notes for light tables change only if the Postgres skipped note is left on, if a leftover is dropped, or if clean-up fails. | src/adops/domain/pipeline.py | No fingerprint change expected, so no redeploy of unchanged Steps. ADR-0018:131 names this as unmeasured; close that sentence. |
| source strings and docstrings that say heavy-only | User-visible: staging_load.py:32-35 'the Step's next heavy load drops it' (asserted at test_staging_load.py:498); pending_load.py:131-134 'heavy tables load through a Staging Copy' (asserted at test_staging_load.py:626 and test_mongo_batches.py:555). Docstrings: staging_load.py:1-7, heavy_reads.py:186 and :196-197, heavy_read.py:303-305, free_space.py:1, ports.py:190, run_lifecycle.py:79, run_pipeline.py:1079. | src/adops/infrastructure/staging_load.py | Change both user strings with their three test constants in one phase, e.g. 'next staged load' and 'Full Refresh tables load through a Staging Copy'. |
| docs: README and GLOSSARY | README.md:62-66 and :724-727 tie the Staging Copy and Yesterday's Table to heavy Full Refresh; :533 and :543 say 'next heavy load' and 'no longer heavy' inside the 0.15 to 0.16 notes (true for 0.16.0). GLOSSARY.md:94, :377, :417 ('Light tables never use one'), :429, :433 ('A light table has no such guarantee'), and :291 (Volume check: 'A halt does not roll back the loaded rows'). | GLOSSARY.md | Update the general texts and all six GLOSSARY entries; leave 0.16.0 upgrade notes as history. There is no version bump, so new upgrade notes need an 'unreleased' home or wait for the release horizon. Keep the exceptions: pii reloads, Community, Incremental. |
| docs: ADRs and playbooks | ADR-0018 lines 5, 29, 31 ('heavy tables only'), 87 (Free-Space Check), 122 and 125 ('next heavy load', 'no longer heavy'), 131 (deferred 'Routing every replace table through the Swap'). ADR-0004:5 and ADR-0019:5 say only a heavy Full Refresh is staged. ADR-0021:20 and docs/playbooks/promotion.md:467 say a volume halt leaves the loaded rows in the Warehouse, which becomes wrong for Full Refresh tables. docs/playbooks/upgrade-a-server.md:75 and :79 are 0.16.0 notes. | docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md | Amend ADR-0018 with a dated fifth round and the measured 0.95x-1.46x, move line 131 out of Deferred, and add short amendments to 0004, 0019 and 0021. ADR-0021 and promotion.md are easy to miss because they never say 'heavy'. |
| docs: site and Skills | site/index.html:62-64, :118 and :124 ('light tables still have no Yesterday's Table guarantee'); site/llms-summary.md:37-39, :44 and :58-60. The demo and plain Skills under src/adops/templates never mention staging or Yesterday's Table; their only heavy: hit is adops-build/SKILL.md:94 (Community). | site/index.html | Update the feature text. The dated scorecard re-check lines describe released versions, and the site goes live on merge while 0.16.0 is the published version, so word this as coming in the next release or keep the dated lines. No Skill edit needed. |
| guard g10: site and docs publish on merge | pages.yml publishes site, ADRs, GLOSSARY and playbooks on push to main (stage0-guards.json g10), but this horizon ends at a merged PR with no release. |  | Docs would describe behaviour PyPI users do not have yet. State the version boundary in the texts, or show the user this gap when asking to merge. |
| guard g1 and g2: coverage and purity | 100% line and branch coverage applies to src/adops, and domain and application must stay framework-free. The planned changes sit in domain/heavy_read.py, application/heavy_reads.py, run_pipeline.py, ports.py and the infrastructure loaders. |  | Each phase must bring its own tests. The '__' naming decision needs dlt's NAMING, so keep it in infrastructure and not in the domain rule. |

## Repo guards this plan works under

| Guard | Enforces | When | Defined in | Phases |
|---|---|---|---|---|
| g1 | 100% line+branch coverage of adops; Postgres tests need ADOPS_TEST_POSTGRES_DSN. | on pull request and push to main | .github/workflows/ci.yml (unit) + pyproject.toml [tool.coverage] | 1, 2, 3, 4, 5 |
| g2 | Domain and application may not import frameworks, os, pathlib, etc. | unit job | tests/unit/application/test_application_purity.py, tests/unit/domain/test_domain_purity.py | 1, 2, 3, 4 |
| g3 | Identifier Guard: public IPs, EC2 hostnames, account ids and local .env values in staged docs/site files. | pre-commit | .githooks/pre-commit (core.hooksPath=.githooks) | 5 |
| g4 | The same Identifier Guard over all tracked files in scope. | on pull request and push to main | .github/workflows/ci.yml (unit), pages.yml | 5 |
| g5 | The Connector Test Suite must pass on each real Source, 15 minutes per job. | on pull request and push to main | .github/workflows/ci.yml (connector-mysql x2, connector-mssql, connector-mongo, connector-community) | 1, 2, 3, 4, 5 |
| g6 | Both Docker e2e matrix jobs must pass, 30 minutes each. | on pull request and push to main | .github/workflows/ci.yml (e2e) | 1, 2, 3, 4, 5 |
| g7 | ruff rules E, F, W, I, B, UP; line length 100. | on lint | pyproject.toml [tool.ruff], ci.yml (unit) | 1, 2, 3, 4, 5 |
| g8 | uv.lock must match pyproject.toml. | on pull request and push to main | .github/workflows/ci.yml (every job) | all (repo-wide) |
| g9 | A fixed list of Project template files must be in the wheel. | on pull request and push to main | .github/workflows/ci.yml (unit) | all (repo-wide) |
| g10 | The site build and link check must pass; ADRs, GLOSSARY and playbooks go live on merge. | on push to main | .github/workflows/pages.yml | 5 |
| g11 | Tag must equal __version__; a pushed tag publishes to PyPI. | on tag v* | .github/workflows/release.yml | 5 |

## Out of Scope

- Version bump, tag, PyPI release: the user chose to end at a merged PR.
- A new measuring phase: the measurement is done and the 2x gate passed.
- Making pii and primary-key-retype reloads keep Yesterday's Table: they stay drop-first by user choice, because old values must not remain.
- Staging Community tables: their size is never judged and the user chose to leave them unstaged.
- Staging Incremental tables, their first runs and backfills: a Staging Copy would lose the cursor or has no table to keep.
- Heavy Read Slot, Batches, approvals, stops and alerts for light tables: those protect the Source from big reads, which light reads are not.
- An opt-out setting for light staging: no need shown, and it would add a second path to maintain.
- A Free-Space Check on Postgres Warehouses: the server may be remote with no disk access, so it stays skipped.
- A separate DuckDB staging file or releasing the DuckDB lock during a load: earlier rounds deferred both and nothing here needs them.
- Automatic clean-up of Staging Copies left by renamed or removed Steps: document the limit; it needs its own design.
- Renaming the heavy_ staging schema or the heavy_read modules: names only, and a schema rename would strand existing leftovers.
- General refactoring of the loaders, or a fix for '__' table names beyond what is needed to avoid data loss through the Swap: separate old issues.
- Measuring staged against direct loads: gate 2 (needed now) - already done on 2026-12-26, 0.95x to 1.46x, under the 2x limit.
- Version bump, tag and PyPI release: gate 1 (asked for) - the user chose to end at a merged pull request.
- Setting to opt out of staging light tables: gate 3 (speculative) - nobody has asked for it and it would keep a second path alive.
- Automatic clean-up of Staging Copies left by renamed or removed Steps: gate 2 (needed now) - an existing limit that blocks nothing here; it is documented and needs its own design.
- Staging pii and key-retype reloads, Community tables or Incremental tables: gate 1 (asked for) - the user decided these stay as they are.
- Free-Space Check on Postgres Warehouses: gate 1 (asked for) - the server may be remote and its disk cannot be read; the check stays skipped.
- Renaming the heavy_ staging schema and the heavy_read modules: gate 1 (asked for) - names only, and a new schema name would strand existing leftovers.
- Tuning the 1.5x disk estimate for many tiny tables: gate 2 (needed now) - the extra space measured was a few MB; revisit if a user meets it.
- Stopping accept-schema from replaying a neighbour MongoDB table's leftover: gate 2 (needed now) - an old gap that heavy tables have too; the user agreed to document it.

## Success Criteria

- All of these hold: (1) On DuckDB and Postgres Warehouses, a light Full Refresh Step from a SQL Source or MongoDB (Child tables included) that fails in its load, a Built-in or declared Check, a volume Check or on a Breaking Change leaves every one of its staged visible tables with exactly yesterday's rows, and a good run shows the new rows after one Swap transaction. (2) A zero-row light read keeps Yesterday's Table through source_not_empty, and empties the table only when that Check is skipped. (3) On DuckDB, a Step whose staged tables together (light and heavy) do not fit on the disk stops before any Source read, with a clear message and yesterday's rows kept. (4) Light tables still take no Heavy Read Slot, Batches, approval, Heavy Read Stop, Heavy Read Alert or heavy note. (5) pii and key-retype reloads, Community tables and Incremental tables load exactly as before, except that a heavy reload now gets the Heavy Read Slot and then, where the Free-Space Check applies, passes it before its table is dropped. (6) In a run, rows left by a killed run never reach a staged light table before its Checks, also in a MongoDB Step that mixes light Full Refresh and Incremental tables. (7) ADR-0018, GLOSSARY, README, playbooks, site text and other docs that call the guarantee heavy-only are corrected. (8) Unit tests keep 100% line and branch coverage, staged light loads are proved on real MySQL/MariaDB, SQL Server and MongoDB, all CI jobs are green on one PR, and it is merged only after the user is asked.
- Fix row counts for double-underscore table names: One shared loaded-table-name function used by every main-table lookup, proved by a test where a staged orders__items is swapped correctly and a separate orders_items keeps its rows.
- Protect visible tables before a staged load starts: A Step that stops or resumes before its load leaves its staged visible tables untouched, proved by the mixed MongoDB leftover test and the no-drop-when-space-is-short test.
- Wait for the Heavy Read Slot before dropping: A reload Step whose wait for the Heavy Read Slot runs out leaves the loaded table and its columns untouched, proved by unit tests.
- Retry a Swap that clashes on Postgres: A Swap on Postgres that retries after a clash, proved by a parallel first-Swap test and a reader deadlock test in which every Step's table holds its new rows.
- Load small Full Refresh tables through the Swap: A light Full Refresh Step from a SQL Source or MongoDB that fails its load or a Check keeps yesterday's rows in every staged table, on DuckDB and Postgres, proved by unit tests.
- Test real Sources and document the new guarantee: One pull request with the real-Source tests and corrected documents, all CI jobs green, merged to main only after the user agrees.

## Revision 1 (2026-12-26)

Phase 2's review found that a table heavy only as a reload is dropped before the Step waits for the Heavy Read Slot, so a wait that runs out loses it; the user agreed to add one small phase that fixes the order.

- Added phase 3; the old phases 3, 4 and 5 are now 4, 5 and 6. The review, preview and gate sections below keep the old numbers.
- The final phase now also depends on phase 3, because its pull request ships it.
- Success criterion (5) names the new reload order as an exception.
- Candid review of the change: **Go**. Biggest worry: a reload that will never fit on the disk may wait up to 2 hours before it is refused; accepted, because the table is kept either way. Nothing accumulates, so there is no size check.
- One critic pass: 0 blockers, 0 majors; its minor wording points were applied. 21 code citations confirmed by script. 3 Agent calls; the separate discovery call was skipped because the code had been read directly.
- Previous plan: `horizon-60-keep-yesterdays-light-tables-roadmap.rev0.json`.

## Candid Review

**Verdict: Go.** **Biggest worry:** Postgres: the Swap locks a Step's tables one by one and holds them all to commit (staging_load.py:174-184). A query joining two of them can deadlock with it. Direct SQL loads lock one table at a time. No phase covers this. The user agreed to cover it in phase 3.

- Staging Copies of all staged tables in one Step, inside the DuckDB Warehouse file: 1 GB (default light limit, heavy_read.py DEFAULT_LIMIT_BYTES) x 10 tables (largest Step in measurement.md; real Steps may have more) x 0.71 measured peak (ADR-0018) = about 7.1 GB extra, against Free disk: the check demands 1.5 x 10 GB = 15 GB free or stops before any read, so the need stays about 2.1x under what is required, at any table count. ADR-0018 measured the file staying between 1.5x and 2x the visible table over repeated runs, not growing each run — ok
- Fixed DuckDB overhead of many tiny staged tables, which the 1.5x estimate does not model: (10.8 MB staged peak - 6.2 MB direct peak) / 10 tables = about 0.46 MB per table (measurement.md); x 100 tables (estimate) = about 46 MB, against Free disk on the Warehouse machine, normally many GB; matters only on a disk that is already almost full — ok
- MongoDB documents of light collections, held in process memory from preflight to load (mongo_feed.py: fed.documents): Added by this plan: 0 bytes, because light collections are held the same way today and staging does not change the read. Existing worst case: up to 1 GB of source data x 5 light collections (measured Step shape) = 5 GB or more in Python memory, against Machine memory. The existing worst case has no guard and is a separate old limit, not caused or made worse by this work — ok
- Staging Copy on a Postgres Warehouse: 300,000 rows: peak 168.9 MB staged against 189.3 MB direct; end size 58.2 MB against 132.5 MB (measurement.md). The direct path already writes a staging copy (insert-from-staging, warehouse_connections.py:117), against Postgres server disk, not checked by adops; measured use is no higher than today — ok

## Alignment Preview

The user accepted the preview with the two changes the review suggested: phase 3 also covers Postgres deadlocks, and phase 2 keeps the shared Sync interface unchanged. Third concern: `accept-schema` on one MongoDB table can still replay a neighbour table's leftover rows; the user agreed to document it. No redirect rounds.

## Quality Gate

Full path, one iteration: 0 blockers, 2 majors, 9 dimensions passed. Both majors were fixed directly by the orchestrator, without a healer call and without a second critic pass: wording edits moved from phase 4 to phases 2 and 3 (phase 4 went from 14 to 9 file entries), and guard notes g2, g5 and g6 were added to phases 1 to 3. Accepted debt: some out-of-scope items appear twice in different words. All 33 code citations were confirmed by script.

## Cost

7 Agent calls, against a budget of 9 to 11. Stage 2 was skipped because Discovery ran; Stage 3.5 because nothing was cut to a later horizon. The run-time measurement was done during planning with a throwaway script.

## Full analysis

**Domain shape:** business — The task changes a guarantee and its rules in adops's own domain (which Sync tables are staged, when a Step stops, what a failed Check leaves visible), and those rules live in the pure domain layer.

| Term | Meaning |
|---|---|
| Light table | A Sync table whose measured size is within the Heavy Limit; here, a Full Refresh one that will now be staged. |
| Full Refresh | The Sync mode that replaces a table's whole contents on every run. |
| Staging Copy | The hidden, per-Step schema in the Warehouse that new rows load into before anyone can see them. |
| Swap | The one transaction that replaces the visible tables' rows with the Staging Copy's after every Check has passed. |
| Yesterday's Table | The visible table as the last successful run left it, which a failed Step must keep. |
| Free-Space Check | The rule that stops a Step before any read when a DuckDB Warehouse's disk cannot hold the copies of all its staged tables. |
| Drop-first reload | A reload after a pii or primary-key change that drops the visible table before loading, so it does not keep Yesterday's Table. |
| Heavy Read | A read over the Heavy Limit, or of unknown size, which alone needs an approval, the Heavy Read Slot and Batches. |

**Assumptions**

- confirmed: the measurement is done (2026-12-26, whole runs, staged against direct: 0.95x-1.46x, worst +0.22 s on a 100-row table's first run), so the 2x gate has passed and no measuring phase is planned.
- confirmed: on DuckDB the Free-Space Check also covers light staged tables; a Step stops before any read when the copies of all its staged tables will not fit, and yesterday's rows stay.
- confirmed: the horizon ends as one merged PR with all CI jobs green, merged only after asking the user; no version bump, tag or release.
- confirmed: pii and primary-key-retype reloads stay drop-first, Community tables stay unstaged and Incremental tables are not staged (decided in horizon 58).
- confirmed: a staged light read of zero rows behaves as a heavy one does: source_not_empty keeps Yesterday's Table; when that Check is skipped the table is emptied (blocker resolved 2026-12-25).
- confirmed: light staged tables take no Heavy Read Slot, no Batches, no approval and no heavy notes.
- confirmed: a light Full Refresh after a Warehouse Switch is staged too.
- confirmed: there is no setting to opt out of staging light tables.
- The rule is a separate pure domain rule in src/adops/domain/heavy_read.py: outcome LIGHT with kind FULL_REFRESH or RELOAD_WAREHOUSE_SWITCH, on Full Refresh mode tables only. STAGED_OUTCOMES, needs_batched_read and needs_heavy_slot stay heavy-only.
- The existing machinery is reused unchanged in design: the private heavy_<source>_<token> schema per Step, truncate-and-insert staging load, Swap in one transaction after all Checks, and discard on failure. The schema name keeps its heavy_ prefix.
- The Free-Space Check keeps its 1.5x multiplier of the Source-statistics size and its behaviour on an unknown size (go ahead with a note). A LIGHT verdict already requires both rows and bytes to be measured, so light tables add no unknown sizes.
- confirmed: On a Postgres Warehouse a Step with only light staged tables should not gain the note 'Free-Space Check skipped on Postgres' on every run; the note stays for Steps with heavy staged tables.
- Approvals and size limits stay outside the Step Fingerprint, and staging light tables adds no Pipeline setting, so no Step Fingerprint change is expected; a test or a code check should confirm it.
- confirmed: docs say the change comes with the release after 0.16.0, because the site goes live on merge.
- confirmed: accept-schema replaying a neighbour MongoDB table's leftover stays an old, documented gap.
- confirmed: the Swap retries deadlocks on Postgres, and the Sync port keeps its signature (candid review changes).

**Risks**

- MongoDB preflight takes its staged set from the batched set (dlt_sync.py _preflight_collection: Full Refresh tables whose name is in batched). Light tables will be staged but not batched, so in a Step that also has an Incremental collection a killed run's leftover rows could be replayed over the visible light table before any Check. Sync.preflight must learn the staged set separately from the batched set.
- Light Full Refresh is the default path for most Pipelines, so a fault in the Staging Copy or Swap now reaches nearly every user, not only those with heavy tables.
- If the light rule is added by widening STAGED_OUTCOMES or needs_staging_load, light tables could also get Batches, and light pii or key-retype reloads could become staged; the rules must stay separate, with tests for each excluded case.
- The Free-Space Check sums every staged table in the Step, so a DuckDB Step that ran before on a nearly full disk can now stop before reading, in stage and prod too. The message and upgrade notes must explain it.
- The 1.5x multiplier was measured on a 1M-row table. Small tables carry fixed DuckDB file overhead (10 tables of 1,000 rows peaked at 10.8 MB staged against 6.2 MB direct), so many tiny tables may need more than the estimate says.
- A table heavy only as a reload is dropped before the Step waits for the Heavy Read Slot, so a wait that runs out loses it; phase take-heavy-slot-before-reload-drop fixes this. The second Free-Space Check already runs before the drop (phase 2) and moves after the wait there. A load that fails after the drop still loses the table: 'yesterday's rows stay' does not cover reloaded tables.
- The table at the 1M-row light limit, failed runs and many repeats at 300,000 rows were not measured; the end size of the DuckDB file was up to about 2.7x the direct one in one case (38.0 against 14.4 MB).
- A Staging Copy left by a killed run or failed clean-up is dropped only by that Step's next staged load; more Steps can now leave one behind, and a renamed or removed Step never cleans up. Texts that say 'next heavy load' become wrong.
- Several Pipelines can now stage and Swap in parallel on Postgres far more often; two Pipelines creating the same raw schema in their first Swap may collide (known, no retry today).
- Many unit tests and fakes expect no swap or discard events for light tables and will change; an expectation updated without thought could hide a real regression. The known SQL fault for table names with '__' (measured as 0 rows) could matter more once the Swap relies on row counts, so it must be checked for data loss.
- ADR-0018 and other decisions from horizons 44 and 55 still say only heavy tables are staged. The horizon 58 decision supersedes that part; the docs must be corrected without weakening the Incremental and Community parts.
- CI limits (15 minutes per connector job, 30 minutes per e2e job) and known timing-sensitive tests could delay a green PR; the connector tests must stay small.
