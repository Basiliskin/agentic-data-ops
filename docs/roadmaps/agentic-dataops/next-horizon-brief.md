# Next horizon brief — written by horizon 37 planning (2026-12-06)

> Consumed by horizon 38 planning on 2026-12-06. Not a brief for horizon 39.

For horizon 38. A scope hint, not a phase list.

## Recommended scope

The next horizon should finish the deferred `mongo-incremental-backfill` work and nothing larger. That means: Incremental Mongo Syncs that read past the stored cursor and merge on `_id` with every Child row of a re-synced parent replaced; the cursor-field-missing Check (CheckName, skip allowance, countDocuments fact, verdict, run hook); `adops backfill` rewinding a Mongo cursor from its stored value; and Incremental and backfill cases in the mongodb Connector Test Suite job against MongoDB 8. It should remove any temporary refusal of Incremental Mongo tables and close success item (2) of the original Mongo analysis. Start with a short spike proving dlt's merge with our own Child key columns, and decide the preflight/sync handoff before cutting phases, because both shape every phase after them. Keep the deferrals the user set in later horizons, each its own theme: ADR-0018 Heavy reads (it applies to every Source and needs its own horizon), the wide-field guard (200 new / 1,000 first-run columns, `wide:` approval), Assistant discovery sampling, and the cursor-index warning. Leave out online `adops validate`, a separate document Sync port, a Mongo service in the unit job, running the connector suite on a Postgres Warehouse, and generic Child tables for SQL JSON columns. All of these failed the YAGNI gates in this horizon, and nothing found since has changed that.

## Unknowns

- How will the Mongo shape check measure Incremental documents before writing? Preflight has to read only the documents past the stored cursor, so preflight must read dlt state from .adops/dlt/<env> before dlt's own incremental runs. Will the documents read in preflight be exactly the ones sync() loads, or could the collection change between the two calls?
- Does dlt 1.32 merge on `_id` with root_key propagation really remove every Child row of a re-merged parent when the Child key columns are our own (parent `_id` plus list position, or a named key) rather than dlt's `_dlt_parent_id`/`_dlt_list_idx`? So far this is known only from reading dlt/destinations/sql_jobs.py:748-811, not from a test.
- On Incremental, how does `adops backfill` find the cursor's type (date, datetime, ObjectId, number) for a Mongo table without sa.inspect? Can the type of the saved last_value be trusted, or does it need one sampled document?
- When a Child table goes missing on an Incremental run, is that a Breaking Change? The document rules count a missing column as dropped only on Full Refresh. Does the same mode rule hold for a whole Child table?
- Do the 'no row loss' and 'cursor not backwards' built-in Checks for an Incremental Mongo main table work over the facts the Full Refresh reader already measures, or do they need new Mongo-specific LoadFacts?
- Do the h32 stale-dlt-load drop, the Pending Load Package replay and the unstamped-folder move-aside behave correctly for a resource that is a custom @dlt.resource generator rather than sql_table?
- What did the Full Refresh horizon actually ship? Did the Child-table snapshot rows, DocumentFacts and the Child Checks land as planned, and is there a temporary fixed-reason refusal of Incremental Mongo tables in mongo_feed/dlt_sync that now has to be removed?

## Research before planning

- Re-read this horizon's ledger and the merged code for mongo_source.py, mongo_feed.py, document_shape.py, document_rules.py and document_step.py before planning. The deferred Incremental phase was written against a plan, not against shipped code.
- Read dlt_sync.py _load_table, _rewind_cursor, _cursor_start and _resource (around lines 301-460) to see how SQL Incremental gets its cursor, its rewind and its merge, and which pieces assume a sqlalchemy Engine.
- Read backfill_command.py, then the SyncRewind -> CursorRewind path in application/environment_warehouse.py and infrastructure/environment_warehouse.py, to see where a Mongo rewind plugs in.
- Write a throwaway check against dlt 1.32 with DuckDB and with Postgres: merge a parent with a nested list on `_id`, carrying our own Child key columns, then re-merge with a shorter list and confirm the old Child rows are gone. Do this before committing to the Child-replace design.
- Read checks.py CHECKS_BY_MODE, _PREFLIGHT_RULES and the skip_checks validation in pipeline.py:161-181 to decide where a Mongo-only cursor_field_present CheckName can go without changing SQL tables' allowed skip_checks.
- Read ADR-0017 again for its Incremental, cursor and backfill wording, and ADR-0018 to confirm Heavy reads stay out. Note the amendments this horizon already made: pymongo always installed, and capped/kind refusals at Sync start.
- Check tests/connectors/dialects/mongodb.py and test_mongodb_documents.py as shipped, to see which seeding operations an Incremental connector case would still need (insert newer documents, update a cursor field, a document missing its cursor field).

## Decisions needed

- Preflight/sync handoff for Incremental: cache the flattened documents read in preflight for sync() to load, or extract during preflight and only normalize and load in sync(), or read twice and accept the race.
- Where the Mongo cursor state lives and how it is read: dlt.sources.incremental state inside the custom resource, read back for preflight filtering, or our own reading of the dlt pipeline state.
- How a Mongo backfill rewind gets the cursor type: from the saved last_value, from sampling one document, or from a declared cursor type in the Pipeline file.
- Child-table replace on Incremental: rely on dlt's root_key merge propagation with our own key columns, or have adops delete a parent's Child rows explicitly before loading.
- Whether the cursor-field-missing Check is a new CheckName allowed only for Mongo tables, and so whether skip_checks validation becomes Source-type aware.
- Whether the Connector Test Suite gains Incremental and backfill cases for mongodb only, or whether the shared Incremental cases are generalized across all dialects.

## Artifacts to inspect

- src/adops/infrastructure/dlt_sync.py
- src/adops/infrastructure/mongo_feed.py
- src/adops/infrastructure/mongo_source.py
- src/adops/infrastructure/environment_warehouse.py
- src/adops/application/environment_warehouse.py
- src/adops/application/document_step.py
- src/adops/application/run_pipeline.py
- src/adops/interface/backfill_command.py
- src/adops/domain/document_rules.py
- src/adops/domain/document_shape.py
- src/adops/domain/checks.py
- src/adops/domain/pipeline.py
- src/adops/domain/schema_snapshot.py
- tests/connectors/dialects/mongodb.py
- tests/connectors/test_mongodb_documents.py
- tests/unit/infrastructure/test_dlt_sync.py
- docs/adr/0017-mongodb-verified-source-flattened-through-dlt.md
- docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md
