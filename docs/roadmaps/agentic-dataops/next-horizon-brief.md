# Next-horizon brief (written by horizon 44 planning, 2026-12-10)

## Recommended scope

Start from what h44 measured, not from the ADR-0018 wish list. If the h44 spike recorded real DuckDB main-file bloat, or the connector runs showed the Free-Space multiplier is wrong, make the next horizon a small DuckDB follow-up: a Staging File or a recalibrated check. It could also route light replace tables through the Swap, so that "a failed Check keeps Yesterday's Table" holds for every table. If neither happened, the main remaining ADR-0018 item is the release decision to stop unapproved and stale heavy reads in dev and Branch, together with the stage/prod heavy-read alert. That alert needs a warning carrier in the alerts path. Throttling and the Branch slice are separate, larger pieces and should not be bundled with it. Pick up the lock shortening and the COUNT(*) estimate only if measurements show they hurt.

## Unknowns
- Did the h44 phase 0 spike measure real DuckDB main-file growth that remains after the Staging Copy schema is dropped (with and without CHECKPOINT)? Is it big enough to justify a separate DuckDB Staging File?
- How large is the gap between the Source-statistics size (HeavyFacts.bytes) and the peak DuckDB disk use measured in h44? Does the Free-Space multiplier give false refusals on real tables, or let a disk fill anyway?
- What would it cost in time and disk to send light replace tables through the Staging Copy and Swap too? Today DuckDB truncate-and-insert is not atomic. Would it change Step Fingerprints, Run Log output or existing test expectations?
- Can the DuckDB Warehouse flock be released while a heavy table loads, given that dlt state is restored from the main file and that dbt, WarehouseBusy read-only checks and the Assistant expect the whole-run lock?
- Can the SQL preflight exact COUNT(*) be replaced by a statistics estimate without weakening the ADR-0013 source_rows Built-in Check, now that the Staging Copy row count is measured before the Swap?
- With h44's drop-first rule, a failed heavy pii reload leaves the table missing until the next run. Is that acceptable, or should pii reloads also use the Swap?
- Should Mongo cursor_indexed count only ascending or descending keys? This question is still open from h43.
- How would a 100,000-row Branch slice fit with ADR-0013 whole-table Checks, Defer and the ADR-0022 keep-column Branch re-sync, now that heavy Checks run on a Staging Copy?
- Does the alerts path need a warning carrier before a stage/prod heavy-read alert can exist?

## Research
- The "Staging design" section h44 added to ADR-0018 and the matching h44 lines in decisions.md: the measured Swap timings, the DuckDB peak ratio and the bloat result.
- The h44 draft PR's CI connector job durations, against the 15-minute limit.
- The DuckDB 1.5.x documentation on reclaiming free blocks (CHECKPOINT, VACUUM, dropped schemas).
- dlt 1.32.0: whether a second DuckDB destination file can hold a resource's load while `_dlt` state stays in the main file.
- The open h43/h44 questions in blockers.md.
- The current MAP ranking: continue ADR-0018 deferred items, or move to MAP #41 (PyAirbyte).

## Decisions the next horizon must make
- Whether to build a separate DuckDB Staging File or keep the in-file Staging Copy schema (depends on measured bloat).
- Whether "a failed Check keeps Yesterday's Table" stays heavy-only, or every replace table goes through the Swap.
- The DuckDB lock model: keep the whole-run flock, or hold it only for the copy-in.
- Which ADR-0018 deferred item comes next: the warn->stop flip with the stage/prod alert, throttling or the Branch slice. Or pause heavy reads for another MAP item.
- Whether a heavy pii reload keeps drop-first.
- Whether to replace the SQL preflight COUNT(*) with a statistics estimate.

## Artifacts to inspect
- src/adops/infrastructure/staging_load.py, dlt_sync.py, warehouse_lock.py, environment_warehouse.py, mongo_feed.py, mongo_batches.py, mongo_source.py, source_statistics.py, pii_reset.py, disk_space.py, webhook_alerts.py
- src/adops/domain/heavy_read.py, free_space.py
- src/adops/application/run_pipeline.py, heavy_reads.py, alerts.py
- docs/adr/0018-heavy-reads-need-a-size-bound-approval-in-git.md, GLOSSARY.md, tests/connectors/conftest.py, .github/workflows/ci.yml
