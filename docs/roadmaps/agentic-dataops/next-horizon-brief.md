# Next-horizon brief — after horizon 58 (Staging Copy fixes)

Written 2026-12-25 by horizon 58's PLAN run. The next unstarted horizon is MAP #56: Keep Yesterday's Table for light Full Refresh loads. A scope hint, not a phase list.

## Already decided by the user (2026-12-25, in decisions.md)

- Light Full Refresh tables load through a Staging Copy + Swap (supersedes h44 "light tables load as today").
- Measure first: time and disk, direct versus staged, on DuckDB and Postgres. If staged light loads take more than 2x as long, stop and ask before building.
- SQL and MongoDB only; Community tables keep today's behaviour. pii and key-retype reloads stay drop-first.
- Ends as one merged PR after asking; no release.

## Recommended scope

Phase 1 measures with a throwaway script (h44's was never committed): tiny, medium and near-limit sizes, one-table and many-table Steps, first and repeat runs, MongoDB with a Child table; report absolute seconds as well as ratios. Then a separate domain rule for light staging (LIGHT with FULL_REFRESH or RELOAD_WAREHOUSE_SWITCH, Full Refresh mode only), leaving STAGED_OUTCOMES and needs_batched_read as the heavy rule; split staged_tables (sync, swap, discard) from the heavy set that feeds the Free-Space Check. Connector proof and docs last.

## Unconfirmed defaults to show the user

- Light staged tables take no Heavy Read Slot, no Batches, no approval, and add no heavy notes.
- They stay outside the Free-Space Check unless the measured peak for a Step with many light tables says otherwise.
- A light Full Refresh after a Warehouse Switch is staged too; there is no opt-out setting.

## Inspect first

- Whether horizon 58 landed as planned (private schema per Step, Variant Columns from visible types, leftovers settled once).
- The light-table findings in horizon-58's roadmap (Discovery Findings), and tests that will change: test_heavy_reads.py, test_run_pipeline.py, test_dagster_orchestrator.py.
- Docs that say the guarantee is heavy-only: ADR-0018, ADR-0004, ADR-0019, ADR-0021, GLOSSARY.md, README.md, promotion.md, site/index.html, site/llms-summary.md.

## Also open

- Releasing horizon 58's fixes: they repair faults in published versions, including old personal data staying readable, so a short release horizon could come first.
