# Next-horizon brief (written by horizon 50 planning, 2026-12-18)

## Recommended scope

Make the next horizon a short release horizon (0.13.0) built the same way as h45/h47/h49, if the user ships after every feature horizon. It should bump the version, add Community pii wording to README/site and the upgrade notes, push, check CI, tag and publish, and ask the user before the push and again before the tag. It should not take on new feature work. After that, plan Community Incremental Syncs and backfill (MAP #51), but only once the Airbyte-state-vs-adops-cursor choice and the meaning of a pii reload on an Incremental Community table are settled with the user. The first phase of that horizon should be a spike that runs a real faker or manifest stream with STATE. That horizon should not also pick up Warehouse Switch heavy judging (#52) or Keep Yesterday's Table (#53). If horizon 50 grew dlt_sync.py instead of keeping the per-record work in community_feed.py, consider moving the dlt_sync split (#54) ahead of #51. Keep Staging Copy/Swap for pii reloads and heavy: approval for Community tables out of scope until the user supersedes the h44 drop-first decision and the h50 no-approval decision.

## Unknowns
- How should an Incremental Community table (MAP #51) keep its place in the stream: by the connector's own Airbyte STATE messages, by an adops cursor over a loaded column like SQL/Mongo, or by both? Today CountedRead only forwards RECORD messages and the connector is always run without a state file.
- Once Community tables can be Incremental, what does a pii reload of one mean? Horizon 50 reloads Community tables as drop table + dlt state followed by the usual full read, which is only correct because every Community table is Full Refresh. Must the reload also reset the Airbyte state or the adops cursor, and will a rewound full read of a big API stay without size judging (NOT_JUDGED)?
- Does a Community primary-key retype whose values cannot convert (open h48 blocker: 'load failed') get worse once rows are merged by primary key instead of replaced? MAP #51 says this blocker gates it.
- Do the float values in real Airbyte JSON records (10.0) give hashes that never join with SQL Decimal hashes (10.00)? Horizon 50 only records this as a known limit. Does any user Pipeline actually join hashed numbers across Source kinds?
- How much longer does the connector-community CI job take after horizon 50 adds pii tests, including the second check+discover subprocess after a reload? Is there room left under timeout-minutes 15 for Incremental and backfill connector tests?
- Did horizon 50 put the per-record pii and sampling work in community_feed.py as planned, or did dlt_sync.py (1,167 lines before h50) grow? The answer decides whether MAP #54 (split the dlt Sync load path) should come before Community Incremental.

## Research
- Read the finished horizon-50 code in src/adops/infrastructure/community_feed.py (CountedRead._read loop order: sample hook, treat by normalized name, variant rename; _variants comparing against Environment-resolved treatments) and DltSync._sync_community / _load_stream, before planning any other change to the Community load path.
- Read how airbyte_connector.py runs `read` (arguments, catalog sync_mode, and whether STATE messages are parsed or dropped) to scope Incremental Community syncs. Check which streams of source-faker 7.2.4 and the airbyte-cdk manifest test server support incremental sync_mode and expose a cursor_field.
- Re-read ADR-0017 (Cursor + Backfill), domain cursor rules (cursor_field_present, CursorBound, rewind_start) and the never-synced backfill refusal, and judge which can apply unchanged to a Community stream.
- Run `uv run pytest tests/connectors -k community` locally (or read the CI timing of the h50 PR) and note the wall-clock time against the 15-minute job limit.
- Grep for ReadKind.RELOAD_WAREHOUSE_SWITCH and the Warehouse Switch reload path to size MAP #52. The MAP says this kind exists only in domain/heavy_read.py and is never produced.
- Check that the h50 PR is merged and CI is green, and list what is on main but not released since 0.12.0. Horizon 50 ends with a PR and no release, so a 0.13.0 release horizon is an option.

## Decisions the next horizon must make
- Next horizon: ship 0.13.0 first (h50 Community pii + release wording), or start the next feature (Community Incremental, MAP #51) and release later with more in it.
- Community Incremental state model: Airbyte connector state vs an adops-owned cursor vs a mix, and where that state is stored (dlt state, the adops schema, or a state file per Step).
- Whether Community Incremental tables become heavy-read judged (they still have no Source statistics), or stay NOT_JUDGED with backfill and pii reloads allowed without heavy: approval, which extends the h50 choice.
- Whether to split dlt_sync.py (MAP #54) before Community Incremental and Keep Yesterday's Table, both of which change the same load path, or after them.
- For Keep Yesterday's Table (MAP #53): whether the user supersedes the binding h44 'pii reloads keep drop-first' decision. Horizon 50 extended that decision to Community tables, so superseding it now covers three Source kinds.

## Artifacts to inspect
- src/adops/infrastructure/community_feed.py
- src/adops/infrastructure/airbyte_connector.py
- src/adops/infrastructure/dlt_sync.py
- src/adops/domain/pipeline.py (_community_table_problems: the Incremental/cursor/heavy: refusals that h50 kept)
- src/adops/domain/heavy_read.py and src/adops/domain/heavy_policy.py (NOT_JUDGED for Community; the unused RELOAD_WAREHOUSE_SWITCH)
- src/adops/application/run_pipeline.py (_reloads_for_pii, _drop_for_reload, current_fingerprints)
- src/adops/infrastructure/pii_reset.py
- tests/connectors/test_community_sources.py and tests/connectors/community/manifest.yaml
- .github/workflows/ci.yml (connector-community job, timeout-minutes 15)
- docs/adr/0024-community-sources-run-as-separate-connector-programs.md and docs/adr/0017 (Cursor + Backfill)
