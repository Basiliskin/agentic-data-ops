# Next horizon brief — written by horizon 41 planning (2026-12-09)

For horizon 42. A scope hint, not a phase list.

## Recommended scope

Horizon 42 should be small (3-5 phases) and cover only the user-approved sampled check: reuse h41's Redaction Rules and matcher to count matches in a small sample of values from columns with no pii: entry during each SQL and Mongo Sync run, and add one counts-only Run note per Step — never values, never a failing Check, never a changed exit code. Amend ADR-0022/0023 and the Glossary, keep unit coverage at 100%, and add one or two connector cases. Settle the sample-source and timeout-handling decisions first; they decide whether the work sits in the row maps or in preflight. Hold off on a not-PII acknowledgment setting, a tunable sample size or time limit, sampling in adops validate (stays offline), Assistant/MCP-driven sampling, sampling for unbuilt Sources, and the h41 YAGNI deferrals (Rule Time Limit override, regex-engine port, redaction throughput work).

## Unknowns

- Sample source: the rows already streaming through the h41 row maps (no extra query), or a separate preflight sample read (extra query per table, ADR-0018 Heavy-reads concern)?
- Sample size and selection (first N, reservoir, LIMIT query)? On Incremental runs, is sampling only new rows useful; what about a zero-row run?
- Columns in scope: unmarked strings only, or cast-to-text too? Mongo Child-table and nested values? Exclude primary key, cursor and _id (a warning there cannot be acted on)?
- Rule set: Built-in Rules only, or the merged library (user token/fixed rules may encode non-PII business patterns)?
- A Rule Time Limit hit while sampling: h41 fails the Sync on timeout, h40 says PII warnings never fail — these collide.
- Warning content and surfaces: rule, column, hits out of sampled; Run Log, CLI, MCP run_status, OTel; every Environment?
- Silencing a false positive: keep is not neutral (hashes in dev/Branch). New acknowledgment form, or accept the noise?
- Did h41 land the assumed API (redact, check_rule, RuleTimedOut, merged library, time-limit constant), and is there a count-matches entry point beside redact?

## Decisions needed

- Sample source: row maps vs preflight query.
- Sample size/selection policy; constant vs adops.yaml setting.
- Rule set used for sampling.
- Timeout handling while sampling (e.g. skip the rule with a counts-only note).
- Which columns are sampled.
- Where the warning surfaces, in which Environments, exact wording.
- A not-PII acknowledgment form now, or defer.
- New ADR vs amending ADR-0022/0023.

## Research before planning

- Read the h41 roadmap, ledger and state lines; check final signatures in src/adops/infrastructure/pii_redact.py and src/adops/domain/redaction.py.
- Trace SyncStepTask.__call__ in application/run_pipeline.py (LIKELY_PII_NOTE, pii_notes) to see how a row-map counter could flow back into StepOutcome notes.
- Check SourceFacts (domain/checks.py) and preflight column gathering per dialect and Mongo to judge a preflight sample query's cost.
- Re-read ADR-0022 line 38 and ADR-0023 'values are never scanned'; record the user's counts-only sampling approval as a superseding decision.
- Confirm no Run Log, telemetry or OTel path can carry a sampled value.
- Check the 15-minute connector job budget in tests/connectors/test_pii.py and test_mongodb_documents.py.
