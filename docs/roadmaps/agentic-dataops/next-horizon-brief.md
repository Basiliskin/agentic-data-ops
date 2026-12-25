# Next-horizon brief — after horizon 57 (dlt_sync split)

Written 2026-12-25 by horizon 57's PLAN run. It describes the next unstarted horizon, most likely MAP #56 (Keep Yesterday's Table for light Full Refresh loads). A scope hint, not a phase list.

## Recommended scope

Before planning phases, bring the user two decisions: whether light Full Refresh tables may go through Staging Copy + Swap at all (supersedes h44 decisions.md "only heavy Full Refresh reads load via Staging Copy + Swap; light tables load as today"), and whether the pii / key-retype reload half stays drop-first (h44/h50/h52). If the user won't supersede the light-table decision, do not plan MAP #56 yet. If they agree, start with a small measuring spike (cost of staging light tables, the zero-row case), then the light-table half for SQL and probably Mongo main tables: separate "stage for Yesterday's Table" from "heavy" in the domain so light tables do not pick up the Heavy Read Slot, Batches or Free-Space Check; wire it through heavy_reads / run_pipeline and the post-split sql_table_load / document_load; connector proof plus an ADR-0018 update. Keep Community staging, Mongo Child-table swap semantics, the pii-reload Swap, merging the five loaders' repeated load sequence and the SQL preflight COUNT(*) blocker out unless the user widens scope. Much of the change may land in domain/application, not only in the newly split infrastructure modules.

## Unknowns

- Should a staged light table also take the Heavy Read Slot, Batches and the Free-Space Check? Today "staged" and "heavy" are tied in domain/heavy_read.py (needs_staging_load, needs_batched_read via STAGED_OUTCOMES) and application/heavy_reads.py (staged_tables, staged_in_order, staged_bytes into the Free-Space Check in run_pipeline.py ~489-497).
- Per-run cost of Staging Copy + Swap for a typical light table on DuckDB and Postgres (open h44 blocker) — never measured.
- Would staging light tables change Step Fingerprints, Run Log text, Step notes, LoadFacts or test expectations?
- A light read of zero rows creates no Staging Copy table (h44 discovery); keep yesterday's table, empty it, or fail?
- Can Community tables be staged at all? _sync_community stages nothing and _load_stream has no staged variant.
- Mongo Child tables: do they swap with a staged light main table (open h43 blocker)?
- Did h57 leave MAP #56 touching only sql_table_load.py plus the staged_here dispatch in DltSync.sync, or does most of it land in domain/application?

## Research

- Map every consumer of "staged" in domain/heavy_read.py (~290-320) and application/heavy_reads.py (175-215); find which assume staged means heavy.
- Read PlannedStep in application/run_pipeline.py: Free-Space Check (~489-497), sync/swap/discard (~571-584, _discard ~618-624), _reload_for_pii (drop-first).
- After h57 merges, compare _load_table vs _load_staged (sql_table_load.py) and _load_documents vs _load_staged_documents (document_load.py) with staging_load.py.
- Re-read the h44/h50/h52 drop-first and light-tables-load-as-today decisions in decisions.md, the h43/h44 blockers on Child tables, staging cost and failed heavy pii reloads, and the zero-row Staging Copy discovery.
- Optional spike: time and peak disk of a light SQL Full Refresh direct vs staged on DuckDB and local Postgres (measure free disk first).

## Decisions needed (the user's)

- Supersede h44 "light tables load as today"? MAP #56 cannot happen without it.
- Is the pii-reload half in scope (supersede h44/h50/h52 drop-first across SQL, Mongo, Community) or kept drop-first?
- Make "staged" its own concept separate from "heavy", or widen STAGED_OUTCOMES/STAGED_KINDS (pulls in Slot, Batches, Free-Space Check)?
- Which Source kinds: SQL only, SQL + Mongo (Child tables), or Community too?
- What a zero-row light Full Refresh does under staging.
- Stage every light Full Refresh table, or only opted-in ones (new YAML setting)?

## Artifacts to inspect

src/adops/domain/heavy_read.py · src/adops/application/heavy_reads.py · src/adops/application/run_pipeline.py · src/adops/infrastructure/dlt_sync.py (post-h57) · sql_table_load.py · document_load.py · pending_load.py (new in h57) · staging_load.py · ADR-0018 · the decisions.md / blockers.md / discoveries.md lines named above.
