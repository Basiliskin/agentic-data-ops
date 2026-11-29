# Horizon 22 — Runs export OpenTelemetry telemetry

## 🎯 What are we trying to achieve?

Stage and prod runs send what they already record about each run (the Load Records: one row per Step, or per table for a Sync Step) to a local OpenTelemetry collector: one trace per run, metrics for Step duration, rows loaded and outcomes, plus the run's cleaned result lines as logs. The demo Project gets an optional Grafana compose profile to look at them, and tests prove no span, metric or log carries a secret value. Nothing is sent unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set in `.env`.

## 🧠 Why does this change need to happen?

Vision criteria 2 (an optional Grafana/OTel profile) and 6 (no secret in any span, asserted by tests) have nothing built yet. Horizon 21 started recording per-run load times and row counts in the Warehouse but nobody can chart them. Later work (volume-anomaly Checks, the soak test in MAP #23) needs this metric history.

## At a glance

- **Phases:** 5
- **Complexity:** Medium — one new infrastructure module, two entry points wired, one compose profile, one e2e case
- **Main risk:** the grafana/otel-lgtm image is large (>1 GB) and slow to start, so the e2e case could push the Postgres CI job toward its 20-minute limit or flake
- **Target:** 100% line+branch coverage kept; the e2e job stays under 20 minutes; a down collector changes nothing in a run's output
- **Testing focus:** in-memory OTel exporters, a Secret Scan over every span/metric/log, stage/prod-only scope, silent bounded shutdown, a real read-back through Grafana

## Order of work

```
Phase 1 — Add run telemetry port and return the run id
        ↓  (Phase 2 needs: run-telemetry-port-and-run-id)
Phase 2 — Add OTLP adapter for traces, metrics and logs
        ↓  (Phase 3 needs: otlp-telemetry-adapter)
Phase 3 — Connect OTLP export to CLI and Server runs
        ↓  (Phase 4 needs: otlp-telemetry-adapter)
Phase 4 — Ship Grafana Profile in the demo template
        ↓  (Phase 5 needs: connect-otel-to-runs, grafana-profile-demo-template)
Phase 5 — Test the Grafana Profile end to end
```

```mermaid
graph TD
  run_telemetry_port_and_run_id["1. Add run telemetry port and return the run id (run-telemetry-port-and-run-id)"]
  otlp_telemetry_adapter["2. Add OTLP adapter for traces, metrics and logs (otlp-telemetry-adapter)"]
  connect_otel_to_runs["3. Connect OTLP export to CLI and Server runs (connect-otel-to-runs)"]
  grafana_profile_demo_template["4. Ship Grafana Profile in the demo template (grafana-profile-demo-template)"]
  grafana_profile_e2e["5. Test the Grafana Profile end to end (grafana-profile-e2e)"]
  run_telemetry_port_and_run_id --> otlp_telemetry_adapter
  otlp_telemetry_adapter --> connect_otel_to_runs
  otlp_telemetry_adapter --> grafana_profile_demo_template
  connect_otel_to_runs --> grafana_profile_e2e
  grafana_profile_demo_template --> grafana_profile_e2e
```

### Phase 1 — Add run telemetry port and return the run id

Technical ID: `run-telemetry-port-and-run-id` · Run pipeline (application use case) · application · small blast radius

**Goal** — Give the application layer one place to hand a stage/prod run's Load Records (the rows written to adops._adops_load_history, one per Step, or per table for a Sync Step) to a telemetry sink, and put the run's run_id on RunResult so later phases can tie the run's log lines to its trace.

**Why** — Telemetry must be built from the same Load Records the run already writes, so nothing is measured twice. Those records exist only in run_pipeline's _recording_loads, which runs only for stage and prod; that code may not import any framework, so it needs a small port. The run_id is minted there as a local uuid4 and is lost today, so result lines built later in the interface cannot be joined to the trace.

**Changes**

- Add a RunTelemetry Protocol to ports.py with one method, export(records: Sequence[LoadRecord]) -> None (same shape as LoadHistory.record). Do not add any field to LoadRecord.
- Add an optional run_id: str | None = None field to RunResult and fill it in run_pipeline with the uuid4 that _recording_loads mints; it stays None for dev and Branch runs, which write no Load Records.
- Add an optional telemetry: RunTelemetry | None parameter to run_pipeline, used only when history is set (saves_stage_fingerprint(env)). After history.record(...), call telemetry.export(...) with the same records in its own try block: a failed store must not stop export, and a failed export must not stop the store.
- An export exception is swallowed silently inside run_pipeline: no problem line, no change to step statuses, outcome, CLI text or Run Log text (user choice: a down collector is visible only as missing data).
- Add FakeTelemetry (records each export call, can be told to raise) to tests/unit/application/fakes.py, and tests: stage exports the same records it stores; dev exports nothing; a store failure still exports; an export failure leaves steps, outcome and problems exactly as without telemetry; RunResult.run_id matches every record.

**Files / areas**

- `src/adops/application/ports.py`
- `src/adops/application/run_pipeline.py`
- `tests/unit/application/fakes.py`
- `tests/unit/application/test_run_pipeline.py`

**How to verify**

- **Stage/prod runs export exactly the stored Load Records** — Run `uv run pytest tests/unit/application/test_run_pipeline.py -k telemetry -v`: there is a test where FakeTelemetry's recorded export calls equal the fake LoadHistory's recorded rows for a stage run (compared with ==, not just by length).
- **Store and export failures do not affect each other or the run** — A unit test makes the fake LoadHistory raise and asserts FakeTelemetry still got the records.
- **RunResult.run_id identifies the stored records** — A unit test asserts `{r.run_id for r in stored_records} == {result.run_id}` for a stage run with two or more Steps.

**Done when** — run_pipeline hands each stage/prod run's Load Records to a RunTelemetry port and returns RunResult.run_id, shown by passing unit tests in tests/unit/application/test_run_pipeline.py, and every check under *How to verify* passes its bar.

**Depends on** — nothing — can start immediately

**Guards**

- g5: the port and the call site use only stdlib typing and adops.application types; no opentelemetry, os or framework import, so test_application_purity.py stays green.
- g1: every new branch (telemetry None, export raises, store raises with export ok) has a unit test; 100% line+branch coverage with no pragma.

<details><summary>Reference — full rubric</summary>

**stage-prod-export-mirrors-store** (minScore 8) — A stage or prod run calls RunTelemetry.export once, after history.record, with the very same Load Record sequence that was stored, and dev or Branch runs never call it. 10 = equality, call count and call order are all asserted for stage and prod plus a Sync Step that yields per-table records; 8 = equality and dev/Branch absence asserted for stage; minScore is the acceptable bar.

Pass:
- Run `uv run pytest tests/unit/application/test_run_pipeline.py -k telemetry -v`: there is a test where FakeTelemetry's recorded export calls equal the fake LoadHistory's recorded rows for a stage run (compared with ==, not just by length).
- The same file has a test that runs dev with a FakeTelemetry passed in and asserts it recorded zero export calls.
- FakeTelemetry records exactly one export call per run, not one call per Load Record.
- `git diff src/adops/application/ports.py` shows no new field on LoadRecord, and RunTelemetry has exactly one method `export(records: Sequence[LoadRecord]) -> None`.

Fails if:
- export is called inside the per-Step loop, so a 3-Step run gives 3 calls with 1 record each, and the dashboard double-counts once phase 2 builds a root span per call.
- The test checks `len(fake.exports[0]) == 3` but not that the records equal the stored ones, so a version that rebuilds records with fresh timestamps passes.
- telemetry is called when telemetry is set no matter the environment, so a dev run with an injected sink exports.

**store-and-export-fail-independently** (minScore 8) — A raising LoadHistory.record still lets export run, and a raising export leaves the RunResult (step statuses, outcome, problems) exactly the same as a run without telemetry: no new problem line, no log text. 10 = both directions tested, plus a test comparing the whole RunResult to a no-telemetry baseline; 8 = both directions tested with field-by-field asserts; minScore is the acceptable bar.

Pass:
- A unit test makes the fake LoadHistory raise and asserts FakeTelemetry still got the records.
- A unit test makes FakeTelemetry raise and asserts the RunResult's steps, outcome and problems equal those of the same run with telemetry=None (ideally the whole RunResult except run_id).
- `grep -n 'telemetry' src/adops/application/run_pipeline.py` shows the export call in its own try/except, separate from the history.record try block.
- The export-failure path adds nothing to result.problems (asserted with `== baseline.problems`, not `not in`).

Fails if:
- export sits in the same try block as history.record, so a store failure skips export.
- An export exception is caught but added as a 'telemetry export failed' problem line, which breaks the confirmed rule that failures stay silent.
- The test only asserts that the run did not raise and never compares problems or outcome to a baseline, so a changed outcome goes unnoticed.

**run-id-on-result** (minScore 8) — RunResult.run_id is the uuid4 that _recording_loads put on every Load Record of that run, and it is None for runs that write no Load Records. 10 = tested for stage, a multi-Step run, and dev/Branch None, and the id is minted once (not re-minted per Step); 8 = stage equality and dev None tested; minScore is the acceptable bar.

Pass:
- A unit test asserts `{r.run_id for r in stored_records} == {result.run_id}` for a stage run with two or more Steps.
- A unit test asserts `result.run_id is None` for a dev run.
- `grep -n 'uuid4' src/adops/application/run_pipeline.py` shows one minting site, and that value is used for both the records and RunResult.
- RunResult.run_id has the default None, so existing RunResult(...) constructors in tests and interface code still work (the unit suite runs unchanged).

Fails if:
- run_pipeline mints a second uuid4 for RunResult, so run_id looks valid but matches no Load Record, and phase 3's log-to-trace join silently fails.
- The equality test uses a single-Step run, so a per-Step id bug is not caught.
- run_id is set to '' for dev instead of None, so later phases cannot tell 'no records' from an id.

Healer hint: If the export-failure test fails because a problem line or changed outcome shows up, move telemetry.export into its own bare try/except that does nothing after history.record, and compare the whole RunResult to a telemetry=None baseline run.

</details>

### Phase 2 — Add OTLP adapter for traces, metrics and logs

Technical ID: `otlp-telemetry-adapter` · Telemetry Export (OTLP adapter) · infrastructure · medium blast radius

**Goal** — Implement RunTelemetry in infrastructure with the OpenTelemetry SDK: each run's Load Records become one Run Trace (root span keyed by run_id plus one child span per Load Record) and Step Metrics (Step duration, rows_loaded, outcome counts), and the run's cleaned result lines become OTel log records tied to the Run Trace, each masked again with resolved Secret values — all sent over OTLP/HTTP to an explicitly given endpoint.

**Why** — This is the export mechanism, isolated in one infrastructure module so the OTel SDK never leaks inward. It uses private provider instances, never the global ones, because dbt already calls the global tracer and its spans can hold SQL. Run Log masking is best-effort, so every log body is masked a second time before it leaves the process.

**Changes**

- Run `uv add opentelemetry-sdk opentelemetry-exporter-otlp-proto-http` at versions compatible with the opentelemetry-api 1.45.2 already in uv.lock, so the lockfile is regenerated.
- Create src/adops/infrastructure/otel_export.py with an OtlpRunTelemetry class built from explicit endpoint and optional headers (from project_env, never read implicitly from os.environ), with private TracerProvider, MeterProvider and LoggerProvider and a Resource holding only service.name=adops; no process/env resource detectors; never call set_tracer_provider/set_meter_provider/set_logger_provider and never attach a LoggingHandler to Python's root logger.
- Map records to spans: one root span 'adops.run <pipeline>' covering the run's records with attributes run_id, pipeline, environment; one child span per LoadRecord with started_at/finished_at as explicit start/end, attributes step, step_kind, table, outcome, status ERROR when failed. Only LoadRecord fields; no exception events or error text.
- Map records to Step Metrics with module-level name constants (the dashboard relies on them): histogram adops.step.duration (seconds), counters adops.step.rows_loaded and adops.step.runs, labelled pipeline, environment, step, step_kind, table, outcome; never run_id as a label.
- Add export_result_lines(run_id, pipeline, environment, lines, secret_values): each line passes through redact_secret_values from adops.application.secrets and becomes a log record with attributes run_id, pipeline, environment, and the Run Trace's trace_id when this adapter exported that run.
- Add shutdown(timeout_seconds) that force-flushes and shuts down all three providers with a bounded timeout and swallows exporter errors, so an unreachable collector cannot hang or fail a run.
- Unit tests with InMemorySpanExporter, InMemoryMetricReader and InMemoryLogExporter: span tree shape, times, attributes, metric points, one log per line with run_id and trace correlation, a sentinel secret in a line comes out masked; global providers are still proxies after use; shutdown against a closed local port returns within the timeout; a Secret Scan helper, placed in the shared test module tests/unit/otel_support.py so phase 3's interface tests can import it, walks span names, attributes, events, resource attributes, metric names/labels and log bodies/attributes and finds no sentinel secret or header value.

**Files / areas**

- `pyproject.toml`
- `uv.lock`
- `src/adops/infrastructure/otel_export.py`
- `tests/unit/infrastructure/test_otel_export.py`
- `tests/unit/otel_support.py`

**How to verify**

- **Private OTel providers, no global or ambient state** — Run `uv run pytest tests/unit/infrastructure/test_otel_export.py -v`: a test asserts, after a full export, that `trace.get_tracer_provider()` is still a ProxyTracerProvider and the metrics and logs global getters still return their proxy/no-op types.
- **Run Trace is one root span with one child per Load Record** — With InMemorySpanExporter, a 3-record export yields exactly 4 spans sharing one trace_id, and the 3 children's parent span_id equals the root's span_id.
- **Step Metrics use stable names and low-cardinality labels** — With InMemoryMetricReader, after exporting 2 records, the metric names collected equal the three module constants, and the constants equal 'adops.step.duration', 'adops.step.rows_loaded' and 'adops.step.runs'.
- **Result lines become re-masked logs tied to the Run Trace** — With InMemoryLogExporter, exporting N lines gives exactly N log records, in input order.
- **Shutdown is bounded and never raises** — A test builds OtlpRunTelemetry against `http://127.0.0.1:<closed port>` (a port taken from a socket that is bound and then closed), exports records and lines, calls shutdown(timeout_seconds=1), and asserts it returns without raising in under about 3 seconds of wall-clock time.
- **Secret Scan helper covers every exported surface** — The helper takes the in-memory exporters/reader plus a list of secret values, and a test with a sentinel secret and an OTLP header value (e.g. 'Authorization=Bearer SENTINEL_HDR') passed to the adapter asserts it finds nothing.

**Done when** — src/adops/infrastructure/otel_export.py turns Load Records into one Run Trace and Step Metrics and result lines into masked OTel logs, shown by passing in-memory-exporter unit tests in tests/unit/infrastructure/test_otel_export.py, and every check under *How to verify* passes its bar.

**Depends on** — Add run telemetry port and return the run id

**Guards**

- g4: dependencies added with uv add, so pyproject.toml and uv.lock change together and `uv sync --locked` passes.
- g5: opentelemetry is imported only under src/adops/infrastructure; domain and application stay framework-free.
- g1: unreachable-endpoint, failed-outcome, flush-timeout, masked/unmasked line and no-trace-id branches each have a test; no pragma.

**Rollback** — Revert removes otel_export.py and runs `uv remove opentelemetry-sdk opentelemetry-exporter-otlp-proto-http` to restore the lockfile; nothing imports it until a later phase connects it.

<details><summary>Reference — full rubric</summary>

**private-providers-no-global-leak** (minScore 8) — OtlpRunTelemetry uses only its own Tracer/Meter/Logger providers, never sets the global ones, attaches no handler to the root logger, reads no os.environ, and its Resource holds only service.name=adops. 10 = every one of these is asserted in a test, including that an OTEL_RESOURCE_ATTRIBUTES env var set in the test does not show up; 8 = global-proxy and resource-key asserts exist; minScore is the acceptable bar.

Pass:
- Run `uv run pytest tests/unit/infrastructure/test_otel_export.py -v`: a test asserts, after a full export, that `trace.get_tracer_provider()` is still a ProxyTracerProvider and the metrics and logs global getters still return their proxy/no-op types.
- A test sets OTEL_RESOURCE_ATTRIBUTES=leak=1 and OTEL_SERVICE_NAME=other via monkeypatch and asserts the exported resource attributes are exactly {'service.name': 'adops'} (plus only SDK telemetry.sdk.* keys if those cannot be disabled, and the test names them explicitly).
- `grep -nE 'set_(tracer|meter|logger)_provider|os\.environ|getenv|LoggingHandler' src/adops/infrastructure/otel_export.py` returns nothing.
- `logging.getLogger().handlers` is the same before and after building and using the adapter (asserted in a test).

Fails if:
- The class uses `Resource.create({...})`, which merges OTEL_RESOURCE_ATTRIBUTES and process detectors, so host and env values leave the process.
- OTLPSpanExporter is built with no endpoint argument and picks the endpoint up from OTEL_EXPORTER_OTLP_ENDPOINT on its own; it works in tests but ignores project_env.
- Tests check spans only and never check that dbt's global tracer stays a proxy.

**run-trace-shape** (minScore 8) — One run gives one trace: a root span named 'adops.run <pipeline>' with run_id, pipeline and environment, and one child span per Load Record whose start and end are that record's started_at/finished_at, carrying only LoadRecord-derived attributes, with ERROR status for failed records and no exception events. 10 = also asserts the root span covers the earliest start to the latest end and that a Sync table-level record set gives one child per table; 8 = tree shape, times, attributes and ERROR status asserted; minScore is the acceptable bar.

Pass:
- With InMemorySpanExporter, a 3-record export yields exactly 4 spans sharing one trace_id, and the 3 children's parent span_id equals the root's span_id.
- Each child's start_time/end_time equals its record's started_at/finished_at in epoch nanoseconds (an exact compare, not 'is set').
- Each child's attribute keys are exactly {step, step_kind, table, outcome} plus only documented extra keys; no key holds error text, SQL or a DSN.
- A record with a failed outcome gives a child with StatusCode.ERROR and `span.events == ()`; a succeeded record has no ERROR status.
- The root span has attributes run_id, pipeline and environment equal to the records' values.

Fails if:
- Child spans are started with the current time instead of explicit start_time/end_time, so every Step shows as 0 ms in Tempo.
- A failed span calls record_exception(...), which adds an event whose message holds the warehouse error text, possibly with a DSN.
- An empty record list still emits a bare root span, giving dashboards phantom runs.

**step-metric-names-and-labels** (minScore 8) — The adapter emits histogram adops.step.duration in seconds and counters adops.step.rows_loaded and adops.step.runs, with names held in module-level constants, labelled exactly pipeline, environment, step, step_kind, table, outcome, and never with run_id. 10 = label sets asserted exactly on every data point of all three instruments, and the unit is 's'; 8 = names, the no-run_id rule and values asserted; minScore is the acceptable bar.

Pass:
- With InMemoryMetricReader, after exporting 2 records, the metric names collected equal the three module constants, and the constants equal 'adops.step.duration', 'adops.step.rows_loaded' and 'adops.step.runs'.
- Every data point's attribute keys equal exactly {pipeline, environment, step, step_kind, table, outcome}, and 'run_id' is not among them (asserted for all three instruments).
- The duration histogram's sum equals the sum of (finished_at - started_at) in seconds, and the rows_loaded sum equals the sum of rows_loaded.
- A record with rows_loaded None does not crash, and a test pins how it is counted (skipped or 0).

Fails if:
- Duration is recorded in milliseconds while the unit says seconds, so the dashboard is off by 1000x.
- run_id is added as a label 'for drill-down', which creates a new series every run.
- The tests check only that the metric names exist, so a missing 'table' label on Sync per-table points goes unnoticed.

**log-lines-remasked-and-correlated** (minScore 8) — export_result_lines emits one log record per line, each body passed again through redact_secret_values, with run_id, pipeline and environment, and with the Run Trace's trace_id only when this adapter exported that run. 10 = also covers the case where a secret is split from its line's earlier masking (raw sentinel in the input) and asserts the order of lines; 8 = masking, one log per line and trace_id present/absent asserted; minScore is the acceptable bar.

Pass:
- With InMemoryLogExporter, exporting N lines gives exactly N log records, in input order.
- A line holding a raw sentinel secret comes out with the sentinel replaced, and `SENTINEL not in body` is asserted.
- After export(records) for run_id X, the logs for X carry a trace_id equal to the root span's trace_id; logs for a run_id this adapter never exported carry trace_id 0 (no correlation), and both cases have a test.
- Each log record has the attributes run_id, pipeline and environment.

Fails if:
- Bodies are sent as given on the assumption the Run Log was already masked, so a secret the Run Log masking missed leaves the process.
- trace_id is taken from the current span context, which is empty when lines are sent after the root span ends, so no log is correlated.
- All lines are joined into one log record, so Loki shows one blob per run.

**bounded-silent-shutdown** (minScore 8) — shutdown(timeout_seconds) force-flushes and shuts down all three providers within about that timeout and swallows every exporter error, so an unreachable collector cannot hang or fail a run. 10 = measured against a closed port and against an exporter that raises, with elapsed time asserted below a tight bound; 8 = the closed-port case asserted within a bound; minScore is the acceptable bar.

Pass:
- A test builds OtlpRunTelemetry against `http://127.0.0.1:<closed port>` (a port taken from a socket that is bound and then closed), exports records and lines, calls shutdown(timeout_seconds=1), and asserts it returns without raising in under about 3 seconds of wall-clock time.
- A test that injects an exporter raising from export/force_flush asserts shutdown still returns normally.
- All three providers are shut down (asserted by checking that a second export after shutdown emits nothing, or through spy exporters' shutdown calls).
- The test run does not wait for the OTLP exporter's default retry backoff (the whole file finishes in a few seconds; check with `uv run pytest tests/unit/infrastructure/test_otel_export.py --durations=5`).

Fails if:
- force_flush is called with no timeout, and OTLP/HTTP retries with exponential backoff for about 60s against a closed port, so CI takes minutes but still passes.
- Only the TracerProvider is shut down, so the metric reader thread stays alive and buffered logs are lost.
- shutdown catches Exception, but the SDK only logs the error, and the test never checks the elapsed time.

**secret-scan-helper-reach** (minScore 8) — A reusable Secret Scan helper walks span names, attributes, events, resource attributes, metric names, labels and values, and log bodies and attributes, and is shown to catch a planted sentinel on each surface. 10 = a test plants a sentinel on each surface in turn and shows the helper fails each time, and the helper is importable by phase 3 tests; 8 = the helper covers every surface and finds nothing in a real export that includes a header value; minScore is the acceptable bar.

Pass:
- The helper takes the in-memory exporters/reader plus a list of secret values, and a test with a sentinel secret and an OTLP header value (e.g. 'Authorization=Bearer SENTINEL_HDR') passed to the adapter asserts it finds nothing.
- A negative test shows the helper does catch a sentinel planted in a span attribute, a span event, a resource attribute, a metric label and a log body (one case per surface or parametrized).
- The helper turns every attribute value, including sequences, into a string before searching, so a sentinel inside a tuple-valued attribute is caught.

Fails if:
- The scan checks only log bodies and span attributes, so a secret in a resource attribute or a metric label passes.
- The scan never has a negative test, so a helper that always returns 'clean' (e.g. iterating an empty list because it read the exporter after clear()) goes unnoticed.
- Header values are never included in the secret list, so a header copied into a resource attribute is not caught.

Healer hint: The most likely failure is ambient OTel config leaking in (Resource.create or an exporter reading OTEL_* env vars, or unbounded retry backoff in shutdown); build Resource({'service.name':'adops'}) directly, pass endpoint, headers and a short timeout to each exporter explicitly, and assert the elapsed time against a closed port.

</details>

### Phase 3 — Connect OTLP export to CLI and Server runs

Technical ID: `connect-otel-to-runs` · Run command and Server runner (entry points) · interface · medium blast radius

**Goal** — When the Project's .env sets OTEL_EXPORTER_OTLP_ENDPOINT, every stage/prod run (adops run, run --all [--changed], deploys, and the scheduled Server run) sends its Run Trace, Step Metrics and result-line logs, then flushes with a bounded timeout; when unset, no exporter is built and no connection is made.

**Why** — All stage/prod runs pass through run_in_environment, and dev and Branch runs never get a Load History there, so connecting the exporter at that point gives the right scope without extra checks. The Server runner builds no result lines today, so it needs a shared helper that builds and masks them without writing a Run Log file. The exporter is built by the two callers and passed down, so one instance exports the records, sends the lines with the trace id, and is shut down.

**Changes**

- Add a monkeypatchable build_otel_export(env) factory next to build_load_history_store in run_command.py: returns None when OTEL_EXPORTER_OTLP_ENDPOINT is missing or empty in project_env(project), or when the Environment is not stage/prod; otherwise OtlpRunTelemetry built from that endpoint and OTEL_EXPORTER_OTLP_HEADERS.
- Build the exporter once per Pipeline run in run_project and in server._runner (the two callers), pass it into run_in_environment as a new optional telemetry argument that run_in_environment forwards to run_pipeline only where it builds the load history store; the same instance later sends the result lines and is shut down. Leave _run_branch and the dev path untouched.
- Add a shared helper that does nothing when telemetry is None or result.run_id is None (so dev and Branch runs can never send logs) (e.g. export_run_lines(project, result, telemetry)) that calls result_lines(result), masks with project_secret_values(project), calls export_result_lines with result.run_id, then shutdown with a bounded timeout. Call it from run_project after the Run Log is written and from server._runner after run_in_environment returns; the Server path still writes no Run Log file.
- Treat flush/shutdown as the real failure point (the SDK batches in the background): the helper calls shutdown with a bounded timeout and swallows every error, so no exporter failure changes the result, exit code or CLI/Run Log text — no problem line is added (user choice: silent).
- Unit tests with injected in-memory exporters: (a) endpoint unset builds no exporter and opens no socket; (b) dev and Branch runs export nothing even with the endpoint set; (c) a stage CLI run exports one trace, the metrics and one log per Run Log line with matching run_id; (d) a Server _runner run exports the same lines with no log file written; (e) an unreachable endpoint leaves outcome and Run Log text unchanged; (f) an end-to-end Secret Scan using LeakingOrchestrator and the STAGE_SECRET/SENTINEL/TARGET_SENTINEL pattern, also gathering every .env value and an OTEL_EXPORTER_OTLP_HEADERS value, finding none in any span, metric, log, event or resource attribute.

**Files / areas**

- `src/adops/interface/run_command.py`
- `src/adops/interface/server.py`
- `tests/unit/interface/test_run_command.py`
- `tests/unit/interface/test_server.py`

**How to verify**

- **No endpoint means no exporter and no connection** — Run `uv run pytest tests/unit/interface/test_run_command.py -k otel -v`: tests assert `build_otel_export(env) is None` with the variable missing and with it set to ''.
- **Only stage and prod runs export, on CLI and Server alike** — With injected in-memory exporters and the endpoint set, a dev run and a Branch run produce zero spans, metric points and log records (asserted on all three).
- **Exported logs equal the run's masked result lines** — A stage CLI test reads the written `.adops/logs/stage/<run>.log` and asserts `[r.body for r in logs] == log_file.read_text().splitlines()` (or the documented cleaned-line equivalent).
- **An unreachable collector changes nothing observable** — A test runs the same stage CLI run twice, endpoint unset and endpoint=http://127.0.0.1:<closed port>, and asserts equal exit codes, equal CliRunner output, and equal Run Log text after normalizing only the run_id and timestamps.
- **No .env, Secret or header value reaches any signal** — A test in tests/unit/interface/test_run_command.py uses LeakingOrchestrator with the endpoint set, gathers every value from the Project's .env (including OTEL_EXPORTER_OTLP_HEADERS and its token part) plus STAGE_SECRET, SENTINEL and TARGET_SENTINEL, and calls the shared Secret Scan helper from tests/unit/otel_support.py on all in-memory exporters; it finds nothing.

**Done when** — Stage/prod CLI and Server runs send traces, metrics and masked result-line logs only when OTEL_EXPORTER_OTLP_ENDPOINT is set, shown by the passing Secret Scan and scope tests in tests/unit/interface/test_run_command.py and tests/unit/interface/test_server.py, and every check under *How to verify* passes its bar.

**Depends on** — Add OTLP adapter for traces, metrics and logs

**Guards**

- g1: each branch (endpoint unset/empty/set, dev, Branch, Server path, export failure) is covered with in-memory exporters or a closed port; no pragma.
- g5: application code receives the exporter only through the RunTelemetry port; the interface imports infrastructure, which is allowed.

<details><summary>Reference — full rubric</summary>

**endpoint-gates-construction** (minScore 8) — build_otel_export returns None, and no OTel object or socket is created, when OTEL_EXPORTER_OTLP_ENDPOINT is missing or empty in project_env. It returns an OtlpRunTelemetry built from that endpoint and OTEL_EXPORTER_OTLP_HEADERS when it is set. 10 = missing, empty and whitespace-only cases are tested, plus a socket guard proving no connection during a full stage run; 8 = missing/empty tested and the factory result asserted; minScore is the acceptable bar.

Pass:
- Run `uv run pytest tests/unit/interface/test_run_command.py -k otel -v`: tests assert `build_otel_export(env) is None` with the variable missing and with it set to ''.
- A test runs a full stage `adops run` with the endpoint unset while socket.socket.connect is monkeypatched to raise, and the run succeeds with no connect call.
- A test with the endpoint and OTEL_EXPORTER_OTLP_HEADERS set in the Project .env (not os.environ) asserts the built exporter got that endpoint and those headers.
- An OTEL_EXPORTER_OTLP_ENDPOINT set only in os.environ is honoured like every other project_env value (process environment wins over .env), and a test asserts a dev or Branch run still exports nothing with it set.

Fails if:
- The factory checks `if endpoint is not None`, so an empty `OTEL_EXPORTER_OTLP_ENDPOINT=` line in .env builds an exporter pointed at '' that fails on every run.
- The OtlpRunTelemetry is built eagerly at module import or once per process, so a Project without the endpoint still starts exporter threads.
- The factory reads os.environ directly instead of project_env(project), so an endpoint set only in the Project's .env is ignored on the host CLI.

**stage-prod-only-scope** (minScore 8) — With the endpoint set, stage/prod runs through run_project (run, run --all, run --all --changed, deploy) and server._runner export, while dev and Branch runs export nothing. 10 = every entry point is covered, including a Server _runner run and a two-Pipeline run --all that yields two traces with distinct run_ids; 8 = CLI stage, dev, Branch and Server paths tested; minScore is the acceptable bar.

Pass:
- With injected in-memory exporters and the endpoint set, a dev run and a Branch run produce zero spans, metric points and log records (asserted on all three).
- A stage CLI run produces exactly one root span, and its run_id equals the Load Record run_id in the test's load history store.
- A test runs `run --all` over a Project with two Pipelines and asserts two root spans with two different run_ids (one exporter per Pipeline run).
- `git diff src/adops/interface/run_command.py` shows no telemetry argument added to the _run_branch path.

Fails if:
- The exporter is built once in run_project and shared across all Pipelines of run --all, so the second Pipeline's shutdown call is a no-op and its data is lost.
- Branch runs go through a path that also gets the telemetry argument, so Branch schemas show up in prod dashboards.
- Only the CLI is wired; server._runner never builds the exporter, so scheduled runs, the main production path, send nothing.

**result-lines-match-run-log** (minScore 8) — For a CLI run, the exported log bodies equal the written Run Log's lines in order, all with the result's run_id and trace correlation. A Server _runner run exports the same result lines and writes no Run Log file. 10 = exact line-for-line equality with the Run Log file and a Server-path check of the .adops/logs directory; 8 = count and run_id asserted for both paths; minScore is the acceptable bar.

Pass:
- A stage CLI test reads the written `.adops/logs/stage/<run>.log` and asserts `[r.body for r in logs] == log_file.read_text().splitlines()` (or the documented cleaned-line equivalent).
- Every exported log record's run_id attribute equals result.run_id, and its trace_id equals the root span's trace_id.
- A server._runner test asserts log records were exported and that no file exists under `.adops/logs/` afterwards.
- shutdown is called exactly once per Pipeline run (spy or fake), after the lines are sent.

Fails if:
- The helper sends lines before the Run Log is written and uses a different cleaning function, so Loki lines differ from the file (for example, missing the problem lines).
- shutdown runs inside run_pipeline before the result lines are sent, so log records are dropped or go out uncorrelated.
- The Server path reuses the CLI helper that writes the Run Log, which breaks the 'scheduled Server runs write no Run Log file' decision.

**down-collector-is-invisible** (minScore 8) — With the endpoint pointed at a closed port, the run's exit code, CLI stdout/stderr and Run Log text are byte-identical to the same run with the endpoint unset, and the extra wall time is bounded by the shutdown timeout. 10 = byte equality of all three outputs plus an elapsed-time bound, for both the CLI and Server paths; 8 = CLI exit code, output and Run Log equality asserted; minScore is the acceptable bar.

Pass:
- A test runs the same stage CLI run twice, endpoint unset and endpoint=http://127.0.0.1:<closed port>, and asserts equal exit codes, equal CliRunner output, and equal Run Log text after normalizing only the run_id and timestamps.
- The closed-port run finishes within the configured shutdown timeout plus a small margin (elapsed time asserted).
- A server._runner run with a closed-port endpoint returns the same outcome as without it, and nothing is raised.
- No output line in either run contains 'otel', 'telemetry' or 'export' (case-insensitive) as a sign of a leaked warning.

Fails if:
- The OTel SDK logs 'Failed to export batch' through Python logging, which the CLI's logging setup prints to stderr, so the run is not silent even though no problem line was added.
- The helper catches errors from export_result_lines but not from shutdown, so a timeout raises after the Run Log is written and the exit code turns 1.
- Equality is checked only for exit code, so a changed CLI summary line is missed.

**end-to-end-secret-scan** (minScore 9) — An end-to-end stage run with LeakingOrchestrator (STAGE_SECRET/SENTINEL/TARGET_SENTINEL) and an OTEL_EXPORTER_OTLP_HEADERS value runs the Secret Scan over every span, metric, log, event and resource attribute and finds no value from .env, the resolved Secrets or the headers. 10 = the scan runs on both the CLI and Server paths and the secret list is built from every .env value, not a hand-picked few; 8 = CLI path scanned with all three sentinels plus the header; minScore is the acceptable bar.

Pass:
- A test in tests/unit/interface/test_run_command.py uses LeakingOrchestrator with the endpoint set, gathers every value from the Project's .env (including OTEL_EXPORTER_OTLP_HEADERS and its token part) plus STAGE_SECRET, SENTINEL and TARGET_SENTINEL, and calls the shared Secret Scan helper from tests/unit/otel_support.py on all in-memory exporters; it finds nothing.
- An equivalent scan runs on a server._runner run in tests/unit/interface/test_server.py.
- The test asserts the leaking orchestrator's output did reach the exported logs in masked form (at least one log body contains the mask marker), which proves the scan is not passing because no logs were exported.

Fails if:
- The scan passes only because no log records were exported (lines were sent after shutdown), and the test never checks that logs exist.
- The secret list leaves out the endpoint headers, so a header token copied into a resource attribute is not caught.
- Only the CLI path is scanned; the Server helper skips project_secret_values masking and leaks TARGET_SENTINEL.

Healer hint: If logs come out empty or uncorrelated, or the silent-failure test sees SDK warnings on stderr, make the one exporter instance own the whole order (export records, then send lines with result.run_id, then a bounded shutdown) in a single helper wrapped in try/except, and silence the opentelemetry loggers' propagation in that helper.

</details>

### Phase 4 — Ship Grafana Profile in the demo template

Technical ID: `grafana-profile-demo-template` · Demo Project template (compose profile) · infrastructure · medium blast radius

**Goal** — Add an optional 'grafana' compose profile to the demo template: a pinned standalone OTel Collector (config file in the user's Project) published on 127.0.0.1:4318, forwarding to one pinned grafana/otel-lgtm container (all-in-one Grafana, Tempo, Loki, Prometheus) with one provisioned dashboard built on the Step Metric names, documented in the playbook.

**Why** — Users need a local place to see their telemetry. A collector between adops and the backend lets users filter attributes or forward to their own backend without touching adops. The Server services use network_mode: host, so the collector publishes on localhost and the Server services must not depend on it.

**Changes**

- Under a new 'grafana' profile in the demo docker-compose.yml add otel_collector and lgtm services with exact pinned image tags (no 'latest'); publish the collector as 127.0.0.1:${ADOPS_OTLP_PORT}:4318 and Grafana as 127.0.0.1:${ADOPS_GRAFANA_PORT}:3000; leave the Server services' ports and depends_on unchanged.
- Add otel/collector.yaml (OTLP/HTTP receiver → batch processor → OTLP exporter to lgtm, with a commented attribute-filter example) and an otel/grafana/ directory split into provisioning/dashboards.yaml and dashboards/adops-runs.json whose panels query the Step Metric names after Prometheus conversion (e.g. adops_step_duration_seconds, adops_step_runs_total). Because each CLI run is a new short-lived process whose counters start at zero, panels use sums over the dashboard time window (sum(increase(...[$__range])) / sum_over_time style), never rate().
- Add uncommented ADOPS_OTLP_PORT=4318 and ADOPS_GRAFANA_PORT=3000 to .env.example, and OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318 commented out, never referenced as ${...} in compose.
- Update test_compose_without_a_profile_starts_only_pinned_ready_checked_postgres for the demo so the new services must be profiled; add tests that the otel_collector and lgtm tags are pinned, that init copies the profile files, and that test_demo_dagster_instances_send_no_telemetry still holds; name new tests otel/grafana, not 'telemetry'.
- Add the new template files to the demo file loop in ci.yml's wheel-listing step.
- Add a '## Telemetry (OpenTelemetry and Grafana)' playbook section after '## Freshness alerts': check free disk first (the LGTM image is over 1 GB); set the endpoint in .env; `docker compose --profile grafana up -d`; open Grafana; edit collector.yaml to filter or forward elsewhere; only stage/prod runs export; a retried scheduled run gives one trace per attempt. Add a README feature bullet linking to it.

**Files / areas**

- `src/adops/templates/demo/docker-compose.yml`
- `src/adops/templates/demo/otel/collector.yaml`
- `src/adops/templates/demo/otel/grafana/`
- `src/adops/templates/demo/.env.example`
- `tests/unit/interface/test_init_command.py`
- `.github/workflows/ci.yml`
- `docs/playbooks/run-stage-and-prod-on-a-mac.md`
- `README.md`

**How to verify**

- **Grafana Profile is opt-in, localhost-only and leaves the Server alone** — In a Project made by `adops init --demo`, `docker compose config --services` (no profile) lists the same services as before this phase, and `docker compose --profile grafana config --services` adds exactly otel_collector and lgtm.
- **Collector and LGTM images are exactly pinned** — A test in tests/unit/interface/test_init_command.py asserts the otel_collector and lgtm image strings match a full version pattern (e.g. `:\d+\.\d+\.\d+`) and are not ':latest'.
- **Dashboard queries the real Step Metric names without rate()** — A test loads src/adops/templates/demo/otel/grafana/dashboards/adops-runs.json, collects every panel target expr, and asserts each references one of adops_step_duration_seconds_*, adops_step_rows_loaded_total or adops_step_runs_total, derived from the constants in src/adops/infrastructure/otel_export.py, not typed in again as string literals.
- **.env.example and collector config are consistent and safe** — `uv run pytest tests/unit/interface/test_init_command.py -k env_example -v` passes, including test_every_variable_the_demo_reads_is_in_env_example.
- **Profile files ship in the wheel, are copied by init, and are documented** — A test runs init into tmp_path and asserts otel/collector.yaml, otel/grafana/provisioning/dashboards.yaml and otel/grafana/dashboards/adops-runs.json exist with the same bytes as the template.

**Done when** — A Project created from the demo template contains a documented 'grafana' compose profile (pinned collector, pinned otel-lgtm, provisioned dashboard), shown by passing template tests in tests/unit/interface/test_init_command.py, and every check under *How to verify* passes its bar.

**Depends on** — Add OTLP adapter for traces, metrics and logs

**Guards**

- g3: every new file under src/adops/templates/demo/otel/ is added to ci.yml's demo wheel-listing loop.
- g2: the ci.yml edit touches only the unit job's wheel-listing loop; the e2e matrix and its timeouts are unchanged.
- g1: template and test files only; test_every_variable_the_demo_reads_is_in_env_example passes because every ${VAR} in compose is defined uncommented and the endpoint is only a commented line.

<details><summary>Reference — full rubric</summary>

**profile-is-opt-in-and-local** (minScore 8) — otel_collector and lgtm exist only under the 'grafana' profile, publish only on 127.0.0.1 through ADOPS_OTLP_PORT/ADOPS_GRAFANA_PORT, and the Server services' ports, depends_on and network_mode are unchanged. 10 = a test proves the profile-less service set is unchanged and every published port binds 127.0.0.1, and `docker compose config` validates with and without the profile; 8 = the profile-only and 127.0.0.1 binding tests pass; minScore is the acceptable bar.

Pass:
- In a Project made by `adops init --demo`, `docker compose config --services` (no profile) lists the same services as before this phase, and `docker compose --profile grafana config --services` adds exactly otel_collector and lgtm.
- `uv run pytest tests/unit/interface/test_init_command.py -k 'otel or grafana or compose' -v` passes, including the updated test_compose_without_a_profile_starts_only_pinned_ready_checked_postgres.
- Every `ports:` entry of the new services starts with '127.0.0.1:' and uses ${ADOPS_OTLP_PORT} or ${ADOPS_GRAFANA_PORT} (asserted in a test that parses the YAML).
- `git diff src/adops/templates/demo/docker-compose.yml` shows no change to any existing service's ports, depends_on or network_mode.

Fails if:
- The collector is published as '4318:4318', which binds 0.0.0.0 and exposes an unauthenticated OTLP receiver and Grafana on the LAN.
- A Server service gets `depends_on: otel_collector` 'so telemetry is ready', so `docker compose up` without the profile fails.
- The new services have no `profiles:` key and start for every user, pulling a 1 GB+ image.

**images-pinned** (minScore 8) — Both new images name an exact version tag (no 'latest', no floating major or minor), checked by a test. 10 = tags are pinned and a digest (@sha256) is also given, or the test rejects any tag without a full x.y.z version; 8 = exact version tags checked by a test; minScore is the acceptable bar.

Pass:
- A test in tests/unit/interface/test_init_command.py asserts the otel_collector and lgtm image strings match a full version pattern (e.g. `:\d+\.\d+\.\d+`) and are not ':latest'.
- `grep -nE 'image: .*(otel|lgtm)' src/adops/templates/demo/docker-compose.yml` shows a contrib or core collector image and grafana/otel-lgtm, each with an exact version.
- The collector image named is one whose config supports the receivers and exporters used in otel/collector.yaml (e.g. otel/opentelemetry-collector-contrib if a contrib-only processor such as attributes is used).

Fails if:
- grafana/otel-lgtm:0.8 is used, which floats across patch releases, and the test only checks for ':latest'.
- The core collector image is pinned, but collector.yaml uses the contrib-only `attributes` processor, so the container exits on start.
- The pin is checked only by eye; no test fails if someone later changes it to latest.

**dashboard-queries-real-metric-names** (minScore 8) — Every panel in dashboards/adops-runs.json queries a Prometheus name that follows from the adapter's Step Metric constants after OTLP-to-Prometheus conversion, uses window sums such as increase(...[$__range]) rather than rate(), and is provisioned by provisioning/dashboards.yaml. 10 = a unit test derives the expected Prometheus names from the otel_export constants and checks every panel expr against them, and no expr contains 'rate('; 8 = a test checks the names appear and rate() is absent; minScore is the acceptable bar.

Pass:
- A test loads src/adops/templates/demo/otel/grafana/dashboards/adops-runs.json, collects every panel target expr, and asserts each references one of adops_step_duration_seconds_*, adops_step_rows_loaded_total or adops_step_runs_total, derived from the constants in src/adops/infrastructure/otel_export.py, not typed in again as string literals.
- The same test asserts no expr contains 'rate(' or 'irate('.
- `python -c "import json;json.load(open('src/adops/templates/demo/otel/grafana/dashboards/adops-runs.json'))"` succeeds, and provisioning/dashboards.yaml points at the path where the compose file mounts the dashboards directory.
- Panel datasources refer to a datasource uid or name that otel-lgtm provides (e.g. its Prometheus datasource), not a uid from the author's local Grafana export.

Fails if:
- Panels query adops_step_duration_seconds_bucket with rate(...[5m]), which shows nothing for short-lived CLI processes whose counters reset to zero each run.
- The dashboard was exported from a local Grafana and holds a datasource uid that does not exist in otel-lgtm, so every panel shows 'datasource not found'.
- Panels use adops_step_runs (no _total suffix), so the counter conversion is wrong and the queries return nothing.

**env-example-and-collector-config** (minScore 8) — .env.example defines ADOPS_OTLP_PORT=4318 and ADOPS_GRAFANA_PORT=3000 uncommented, has OTEL_EXPORTER_OTLP_ENDPOINT only as a commented line that compose never interpolates, and otel/collector.yaml wires an OTLP/HTTP receiver through batch into an OTLP exporter to lgtm, with a commented attribute-filter example. 10 = the collector config is also validated by a test (pipeline references resolve to defined components) and the receiver binds 0.0.0.0:4318 only inside the container; 8 = env checks plus a parsed collector.yaml with the expected pipeline; minScore is the acceptable bar.

Pass:
- `uv run pytest tests/unit/interface/test_init_command.py -k env_example -v` passes, including test_every_variable_the_demo_reads_is_in_env_example.
- `grep -n 'OTEL_EXPORTER_OTLP_ENDPOINT' src/adops/templates/demo/.env.example` shows a line starting with '#' and pointing at http://127.0.0.1:4318, and `grep -n 'OTEL_EXPORTER_OTLP_ENDPOINT' src/adops/templates/demo/docker-compose.yml` returns nothing.
- A test parses otel/collector.yaml and asserts every receiver, processor and exporter named under service.pipelines (traces, metrics and logs) is defined in its section, and the otlp receiver has an http protocol.
- test_demo_dagster_instances_send_no_telemetry still passes unchanged.

Fails if:
- OTEL_EXPORTER_OTLP_ENDPOINT is uncommented in .env.example, so every new demo Project exports to a collector that is not running.
- The collector's logs pipeline is missing, so traces and metrics reach Grafana but Loki stays empty, which only phase 5 would catch.
- A test is named test_telemetry_..., which clashes with the existing 'Dagster sends no telemetry' test naming and selection.

**files-shipped-and-documented** (minScore 8) — Every new file under src/adops/templates/demo/otel/ is copied by `adops init --demo` and listed in ci.yml's wheel-listing loop, and the playbook has a runnable '## Telemetry (OpenTelemetry and Grafana)' section linked from the README. 10 = an init test compares the copied otel/ tree to the template tree, and the playbook's commands work as written; 8 = init test and wheel listing cover every file and the section exists with the disk-check, up and endpoint steps; minScore is the acceptable bar.

Pass:
- A test runs init into tmp_path and asserts otel/collector.yaml, otel/grafana/provisioning/dashboards.yaml and otel/grafana/dashboards/adops-runs.json exist with the same bytes as the template.
- `uv build --wheel && unzip -l dist/*.whl | grep adops/templates/demo/otel/` lists every file found by `find src/adops/templates/demo/otel -type f`.
- `git diff .github/workflows/ci.yml` touches only the demo wheel-listing loop.
- `grep -n '## Telemetry (OpenTelemetry and Grafana)' docs/playbooks/run-stage-and-prod-on-a-mac.md` finds the section after '## Freshness alerts', and it contains `docker compose --profile grafana up -d`, a free-disk check and the OTEL_EXPORTER_OTLP_ENDPOINT line; README.md links to that heading's anchor.

Fails if:
- The dashboard JSON is added to the template but not to the ci.yml loop, and the package-data glob does not include .json under otel/grafana, so pip-installed users get a profile with no dashboard.
- The playbook says to run `docker compose up --profile grafana`, a flag order that compose rejects.
- The README link uses a wrong anchor (e.g. #telemetry) that does not match the heading text.

Healer hint: The most likely failure is the dashboard querying names the OTLP-to-Prometheus conversion does not produce (missing _seconds or _total suffix, or rate() on short-lived counters); derive the expected names in a test from otel_export's constants, and use sum(increase(...[$__range])) with otel-lgtm's own datasource uid.

</details>

### Phase 5 — Test the Grafana Profile end to end

Technical ID: `grafana-profile-e2e` · Docker e2e suite · cross-cutting · small blast radius

**Goal** — Add one Docker e2e case that starts the demo's grafana profile, runs the demo in stage with OTEL_EXPORTER_OTLP_ENDPOINT pointed at the collector, and reads back at least one trace, one metric and one log through Grafana's datasource proxy (Tempo, Prometheus, Loki), inside the existing 'Server on Postgres' CI matrix job.

**Why** — Unit tests prove what adops emits; only a real collector and backend prove the endpoint, ports, collector config and dashboard metric names work together. The Postgres job has the most spare time (11:06 of 20 minutes), and its -k selection already picks up postgres-parametrized cases in test_server.py.

**Changes**

- Add test_server_exports_otel_to_the_grafana_profile to tests/e2e/test_server.py with @pytest.mark.parametrize('demo', ['postgres'], indirect=True) so the existing select 'test_server and postgres' runs it.
- Start the profile with its own -p project name and free ports via set_env/free_port (ADOPS_OTLP_PORT, ADOPS_GRAFANA_PORT, OTEL_EXPORTER_OTLP_ENDPOINT) using `docker compose --profile grafana up -d --wait`; tear down with `down -v` in a finalizer.
- Run `adops run --all` in stage, then poll Grafana's datasource proxy with a deadline and POLL_SECONDS: Tempo search for service.name=adops, Prometheus query adops_step_runs_total, Loki query {service_name="adops"}; assert at least one result each and that the trace's root span carries the same run_id as the Load Record.
- Print the case's duration as the freshness case does; on failure print the collector logs.
- Check free disk before pulling the otel-lgtm image locally, and confirm the Postgres job's total stays under timeout-minutes 20.

**Files / areas**

- `tests/e2e/test_server.py`
- `tests/e2e/conftest.py`

**How to verify**

- **Trace, metric and log are each read back through Grafana** — Run `uv run pytest tests/e2e/test_server.py -m e2e -k 'test_server_exports_otel_to_the_grafana_profile' -s`: it passes on a machine with Docker.
- **Read-back polls with a deadline and explains its failures** — `grep -n 'time.sleep' tests/e2e/test_server.py` shows no bare sleep in the new test outside the poll loop that uses POLL_SECONDS.
- **Profile stack is isolated and always torn down** — The test passes `-p <unique name>` to every docker compose call, and the ports come from free_port() rather than the 4318/3000 defaults.
- **Runs in the Postgres matrix job within its time budget** — `uv run pytest tests/e2e -m e2e -k "test_server and postgres" --collect-only -q | grep test_server_exports_otel_to_the_grafana_profile` prints exactly one item.

**Done when** — tests/e2e/test_server.py::test_server_exports_otel_to_the_grafana_profile passes in the 'Server on Postgres' CI matrix job, which stays under 20 minutes, and every check under *How to verify* passes its bar.

**Depends on** — Connect OTLP export to CLI and Server runs, Ship Grafana Profile in the demo template

**Guards**

- g2: postgres-parametrized in test_server.py so the existing -k selection runs it with no ci.yml change; the job stays under timeout-minutes 20 and the printed duration is checked.
- g1: no adops source change, so unit coverage is unaffected.

<details><summary>Reference — full rubric</summary>

**three-signals-read-back** (minScore 8) — After a stage `adops run --all` against the grafana profile, the case reads at least one Tempo trace for service.name=adops, one adops_step_runs_total Prometheus sample and one Loki line for {service_name="adops"}, all through Grafana's datasource proxy, and asserts the root span's run_id equals the run_id in adops._adops_load_history. 10 = it also asserts the Loki line carries the same run_id and the dashboard's provisioned panels load; 8 = all three signals plus the run_id match asserted; minScore is the acceptable bar.

Pass:
- Run `uv run pytest tests/e2e/test_server.py -m e2e -k 'test_server_exports_otel_to_the_grafana_profile' -s`: it passes on a machine with Docker.
- The test body has three separate asserts, on a non-empty Tempo search result, a non-empty Prometheus vector for adops_step_runs_total and a non-empty Loki stream, each made through http://127.0.0.1:<ADOPS_GRAFANA_PORT>/api/datasources/proxy/... (or /api/datasources/proxy/uid/...).
- The test queries adops._adops_load_history in the Postgres Warehouse for the latest run_id and asserts it equals the run_id attribute on the fetched trace's root span.
- The Prometheus query uses the same metric name the dashboard JSON uses (both reference adops_step_runs_total).

Fails if:
- The test queries Tempo, Prometheus and Loki on their own published ports instead of through Grafana, so a broken Grafana datasource wiring still passes.
- It asserts only the trace, because logs took longer to show up, so a missing collector logs pipeline is not caught.
- run_id is compared against a value parsed from CLI output rather than the Load Record, so a mismatch between RunResult.run_id and stored records slips through.

**deadline-bounded-polling** (minScore 8) — Each backend is polled with a deadline and POLL_SECONDS, not fixed sleeps, and on failure or timeout the test prints the collector's container logs and names which signal was missing. 10 = per-signal deadlines with a clear message per signal, and the collector and lgtm logs are both printed; 8 = a shared deadline loop with collector logs printed on failure; minScore is the acceptable bar.

Pass:
- `grep -n 'time.sleep' tests/e2e/test_server.py` shows no bare sleep in the new test outside the poll loop that uses POLL_SECONDS.
- The poll loop ends at a fixed deadline (e.g. time.monotonic() + N) and then fails with a message naming the missing signal (trace, metric or log).
- On failure, the test runs `docker compose -p <name> logs otel_collector` and prints the output (check by temporarily pointing the endpoint at a wrong port: the failure output includes collector log lines).
- The case prints its own duration in the same format as the freshness case.

Fails if:
- The test does time.sleep(30) and then queries once, which is flaky when the batch processor or Prometheus scrape is slow and wastes time when it is fast.
- The loop has no deadline and relies on the CI job timeout, so a missing signal costs the whole 20-minute job with no useful output.
- On failure it prints the adops output but not the collector logs, so an exporter auth or format error inside the collector cannot be seen.

**isolated-stack-teardown** (minScore 8) — The case starts the profile with its own compose project name and free ports (ADOPS_OTLP_PORT, ADOPS_GRAFANA_PORT, OTEL_EXPORTER_OTLP_ENDPOINT via set_env/free_port), uses `--profile grafana up -d --wait`, and tears down with `down -v` in a finalizer that runs even when the test fails. 10 = a check after the run shows no leftover containers or volumes for the project name, after both a passing and a forced-failing run; 8 = unique -p, free ports and finalizer teardown in place; minScore is the acceptable bar.

Pass:
- The test passes `-p <unique name>` to every docker compose call, and the ports come from free_port() rather than the 4318/3000 defaults.
- Teardown runs `docker compose -p <name> --profile grafana down -v` in request.addfinalizer or a fixture's finally block.
- After the test, passing or failing, `docker ps -a --filter label=com.docker.compose.project=<name> -q` and `docker volume ls --filter label=com.docker.compose.project=<name> -q` print nothing.
- OTEL_EXPORTER_OTLP_ENDPOINT is written so both the host CLI run and the network_mode: host Server pick up http://127.0.0.1:<free port>.

Fails if:
- The profile is started with the default ports 4318/3000, so the test collides with a developer's running demo or a parallel matrix job.
- Teardown sits at the end of the test body, so a failed assert leaves a 1 GB+ LGTM container and its volumes on the CI runner or the developer's disk.
- `down` runs without `--profile grafana`, so the profiled services are not removed.

**ci-selection-and-budget** (minScore 8) — The case is selected by the existing 'Server on Postgres' matrix `-k` expression with no ci.yml change, is parametrized only for postgres, and the job's total time stays under timeout-minutes 20 with margin. 10 = the CI run shows the case's printed duration and a job total at or under about 16 minutes, and the DuckDB job does not collect it; 8 = selection proven by --collect-only and the CI job passes under 20 minutes; minScore is the acceptable bar.

Pass:
- `uv run pytest tests/e2e -m e2e -k "test_server and postgres" --collect-only -q | grep test_server_exports_otel_to_the_grafana_profile` prints exactly one item.
- The DuckDB matrix job's -k expression from ci.yml, run with --collect-only, does not list the case.
- `git diff .github/workflows/ci.yml` is empty for this phase.
- The latest CI run of the 'Server on Postgres' job (`gh run view --log` or the job summary) passes, shows the case's printed duration, and the job's total time is under 20 minutes.

Fails if:
- The test is parametrized over ['duckdb','postgres'], so the DuckDB job also pulls the LGTM image and runs near its timeout.
- The test is named so that 'test_server' is not in its node id, so the -k selection silently skips it and CI is green without ever running it.
- The image pull plus the stack's start-up adds about 7 minutes, pushing the Postgres job to about 18.5 of 20 minutes, and nobody checks the printed duration until a slow runner times out.

Healer hint: If a signal never shows up within the deadline, read the printed collector logs first: usually the endpoint is not reaching the host-network Server (use http://127.0.0.1:<free port>) or the Prometheus metric name or suffix differs, so query through Grafana's /api/datasources/proxy/uid/<otel-lgtm uid> with the same name the dashboard uses.

</details>

## Discovery Findings

| Area | Finding | File | Implication |
|---|---|---|---|
| needs: LoadRecord and LoadHistory port | present: frozen LoadRecord (run_id, pipeline, environment, step, step_kind, table, outcome, started_at, finished_at, rows_loaded) and a LoadHistory Protocol with a single record(records) method. | `src/adops/application/ports.py` | A telemetry sink can be a second port with the same record(Sequence[LoadRecord]) shape, or a composite LoadHistory. Do not add fields to LoadRecord. |
| needs: single record point | present: run_pipeline sets history only when saves_stage_fingerprint(env) (stage/prod) is true. _recording_loads mints uuid4 run_id, calls history.record(load_records(...)), and on any exception adds the type-only problem 'load records could not be saved (X)'. | `src/adops/application/run_pipeline.py` | Plug the exporter in here, behind a port, after or apart from history.record. A store failure must not stop export. Export failure needs its own type-only problem, or silence. |
| conflict: run_id not exposed | run_id is a local uuid4 inside _recording_loads. RunResult has no run_id field, and result_lines are built later in interface/run_command.py. | `src/adops/application/run_pipeline.py` | To tie OTel logs to the run, surface run_id (e.g. RunResult.run_id, or pass a minted id into run_pipeline), or export logs from the same sink call that gets the records. |
| conflict: never-started runs produce no Load Records | WarehouseLocked raises (CLI fails; Server's _runner builds a synthetic FAILED result). _warehouse_unreachable and _deploy_state_unreadable return synthetic results without calling run_pipeline, so no Load Records exist for them. | `src/adops/interface/run_command.py` | Resolved in analysis: never-started runs export nothing; telemetry stays built only from Load Records. |
| needs: run_in_environment single path | present: CLI adops run and run --all (_run_one -> run_project -> _run_project -> run_in_environment), deploys (docker compose run dagster_daemon adops run --all) and Server _runner all call run_in_environment. Branch runs go through _run_branch, which passes no load_history. | `src/adops/interface/run_command.py` | Wire the exporter next to build_load_history_store inside run_in_environment (a new monkeypatchable build_ factory). Branch and dev are excluded for free. |
| needs: Server has result lines | present but unused: server._runner calls run_in_environment directly and never calls result_lines or _write_run_log. result_lines/result_output live in interface/run_command.py and can be imported. | `src/adops/interface/server.py` | The Server path must call result_lines(result) and mask with project_secret_values itself (no file write). Put log export in a helper shared by run_project and _runner. |
| needs: masking helper | present: redact_secret_values(text, values) in application/secrets.py. project_secret_values(project) returns only resolved Secret Reference values (warehouse, sources, targets, webhook), not every .env value. _write_run_log masks with it. | `src/adops/interface/project_secrets.py` | Reuse it for the export-time second mask. The Secret Scan also wants all .env values and OTEL_EXPORTER_OTLP_HEADERS, so the test must gather those itself. |
| needs: secret-leak tests to imitate | present: test_a_run_log_masks_every_project_secret_value with LeakingOrchestrator, assert_no_secret(STAGE_SECRET, SENTINEL, TARGET_SENTINEL) in test_run_command.py, and SENTINEL_PASSWORD in test_load_history_store.py. | `tests/unit/interface/test_run_command.py` | Model the telemetry Secret Scan on these sentinels and LeakingOrchestrator, applied to InMemorySpanExporter, InMemoryMetricReader and InMemoryLogExporter output. |
| needs: OTel packages in uv.lock | partially present: only opentelemetry-api 1.45.2 (via dbt-core and dbt-common). No opentelemetry-sdk or exporter. grpcio 1.85.1 and protobuf 6.33.6 already locked (via dagster). | `uv.lock` | uv add opentelemetry-sdk and opentelemetry-exporter-otlp-proto-http matching api 1.45.2, regenerate the lock (guard g4). |
| conflict: dbt uses the global tracer | dbt/task/runnable.py calls trace.get_tracer('dbt.runner') on the global provider. No dep calls set_tracer_provider, set_meter_provider or set_logger_provider. | `.venv/lib/python3.12/site-packages/dbt/task/runnable.py` | Never set global providers (dbt spans may hold SQL). Use private provider instances and test that the global provider stays a proxy. |
| guard g5: application purity test | test_application_purity.py allows only stdlib (minus os, sys, io, pathlib, subprocess, socket, sqlite3), adops.domain and adops.application. test_domain_purity.py also bans time and random. | `tests/unit/application/test_application_purity.py` | The port and LoadRecord-to-telemetry mapping may live in application. Any opentelemetry import stays in infrastructure or interface. |
| guard g1: coverage config | [tool.coverage.run] branch=true source=['adops']; report fail_under=100; exclude_also only 'if TYPE_CHECKING:'; no omit list. | `pyproject.toml` | Every branch of the OTel adapter (endpoint unset, export failure, flush timeout) needs unit tests with in-memory exporters or fakes. |
| needs: adapter test style | present: adapters tested against real local resources (real DuckDB, real ThreadingHTTPServer in unit conftest for webhooks), fakes in tests/unit/application/fakes.py (FakeLoadHistory), monkeypatched run_command.build_* factories. | `tests/unit/conftest.py` | Test the OTLP adapter against a local HTTP server or a closed port. Add a FakeTelemetry to fakes.py and a monkeypatchable build_ factory. |
| needs: env reaching runs | present: project_env merges .env under os.environ. The CLI's _scoped_environ copies .env into os.environ only when dagster.yaml exists. Server and deploy containers get .env via env_file. | `src/adops/interface/run_command.py` | The OTel SDK reads OTEL_* from os.environ implicitly; build exporters from explicit project_env values and turn off env-driven resource detectors. |
| conflict: network_mode host | The demo/plain dagster_daemon and webserver use network_mode: host, and test_server_services_run_from_the_bind_mounted_project asserts no ports and depends_on == only dagster_meta. | `src/adops/templates/demo/docker-compose.yml` | Publish the collector on 127.0.0.1:4318 and use http://127.0.0.1:4318 for both host CLI and Server. Do not add depends_on to the server services. |
| needs: compose template tests | test_compose_without_a_profile_starts_only_pinned_ready_checked_postgres asserts set(services) == databases / SERVER_SERVICES and that unprofiled services are postgres:17-alpine. | `tests/unit/interface/test_init_command.py` | The new otel-collector and lgtm services must sit under a profile, and this test must be updated (demo only). Add tests that image tags are pinned. |
| needs: .env.example variable test | test_every_variable_the_demo_reads_is_in_env_example requires every ${VAR} in compose to be defined uncommented in .env.example. It runs for demo and plain. | `tests/unit/interface/test_init_command.py` | The commented-out OTEL_EXPORTER_OTLP_ENDPOINT must not appear as ${...} in compose. Grafana/collector port vars must be defined uncommented, or hard-coded. |
| guard g3: wheel listing | ci.yml lists every demo template file explicitly. init copies templates/demo with _copy_tree (gitignore renamed). | `.github/workflows/ci.yml` | Add the new collector config and Grafana dashboard/provisioning files to the demo file loop in the unit job. |
| guard g2: e2e matrix selection | The Postgres job selects -k 'test_server and postgres'. The h21 freshness case lives in test_server.py with @pytest.mark.parametrize('demo',['postgres'],indirect=True) and prints its duration. | `tests/e2e/test_server.py` | Put the OTel case in test_server.py, parametrized postgres, or change ci.yml's select; otherwise no matrix job runs it. |
| needs: e2e compose helpers | present: stack fixture runs 'docker compose up --wait'. server fixture uses server_compose(project,name) + '--profile server' 'up -d --wait --no-build --no-deps', set_env(), free_port(), polling with deadline/POLL_SECONDS=5, daemon_log_tail. | `tests/e2e/conftest.py` | The OTel case adds '--profile <otel>' with its own -p name, free ports via set_env, polls LGTM APIs with a deadline, tears down with down -v. |
| needs: server image includes SDK | present: server_image fixture builds the image from this checkout's wheel, so new runtime deps install automatically. | `tests/e2e/test_server.py` | No Dockerfile change needed; image build grows slightly in both e2e jobs. |
| needs: Dagster retries | present: the dagster op raises RetryRequested on retryable results; each retry calls run_in_environment again, minting a new uuid4 run_id (h21). | `src/adops/infrastructure/dagster_server.py` | A retried scheduled run yields several traces; document it, do not key traces on the Dagster run id. |
| needs: MCP runs excluded | present: guarded_run_arguments allows only dev or a Branch, so MCP run/preview never reach stage/prod Load Records. | `src/adops/interface/mcp_server.py` | No extra MCP refusal needed; an explicit dev/Branch no-export test still added. |
| needs: playbook location | present: docs/playbooks/run-stage-and-prod-on-a-mac.md has a '## Freshness alerts' section linked from README via #freshness-alerts. README has no OTel or Grafana mention. | `docs/playbooks/run-stage-and-prod-on-a-mac.md` | Add a '## Telemetry (OpenTelemetry and Grafana)' section after Freshness alerts, and a README feature bullet linking to it. |
| needs: Dagster telemetry naming | test_init_command has 'telemetry' settings tests (test_demo_dagster_instances_send_no_telemetry): 'telemetry' already means Dagster's usage telemetry, which is off. | `tests/unit/interface/test_init_command.py` | Name new tests and files unambiguously (otel/OTLP) and keep Dagster telemetry disabled. |

## Repo guards this plan works under

| Id | Enforces | When | Defined in |
|---|---|---|---|
| g1 | ruff check passes and unit tests pass with 100% line+branch coverage of the adops package (pyproject fail_under=100, branch=true) | on pull request and push to main (job unit) | `.github/workflows/ci.yml` |
| g2 | Docker e2e passes in two parallel jobs (sync + Server on DuckDB; Server on Postgres) selected by -k, each within timeout-minutes 20 (last run 11:51 and 11:06) | on pull request and push to main (job e2e, 2-entry matrix) | `.github/workflows/ci.yml` |
| g3 | every listed Project template file is present in the built wheel; a new template file a Project needs should be added to that list | on pull request (unit job, wheel listing step) | `.github/workflows/ci.yml` |
| g4 | uv.lock matches pyproject.toml; a new dependency must be added with uv add so the lockfile is regenerated | on pull request (uv sync --locked) | `.github/workflows/ci.yml` |
| g5 | domain and application layers import no framework (dlt, dagster, typer, os.environ); no pragma: no cover except TYPE_CHECKING; secrets reach Dagster ops only by closure | always | `docs/roadmaps/agentic-dataops/decisions.md (horizon 1)` |

## Out of Scope

- Telemetry for dev and Branch runs: user confirmed stage/prod only, matching where Load Records exist.
- New measurements beyond Load Records (CPU, memory, dlt/dbt internals, per-query timings): nothing is measured twice.
- Dagster's own run/op telemetry and webserver instrumentation: Dagster internals stay unexposed (h9).
- Writing Run Log files for scheduled Server runs: h11 decision stands; Server runs only send their result lines as OTel logs.
- Volume-anomaly Checks that use metric history: a later consumer of these metrics.
- The multi-day soak test and fault injection: MAP #23.
- Grafana alert rules or routing: webhook Stale/Recovery alerts already cover alerting.
- Hardening LGTM for production (auth, TLS, retention, HA): it is a local single-container backend; users point the collector at their own backend.
- Ready-made exporter configs for hosted vendors: the standard OTLP endpoint is the only contract.
- The profile in the plain adops init template: vision criterion 2 names the demo; plain scaffold is MAP #27; plain Projects can still set the endpoint.
- Telemetry for validate, accept-schema, drop-branch, test-connection, server-recover or MCP tool calls: only Pipeline runs produce Load Records.
- An MCP tool or CLI command to query telemetry: Assistant interface unchanged.
- A PyPI release: separate commit and tag step after the horizon, on the user's call.
- An OTLP/gRPC exporter as an alternative to HTTP: YAGNI gate 3 (speculative); OTLP/HTTP is the only contract.
- A composite LoadHistory wrapper instead of a separate RunTelemetry port: YAGNI gate 4 (ceremony); two explicit calls keep failures independent.
- Telemetry for runs that never started (Warehouse locked/unreachable, Deploy State unreadable): YAGNI gate 1; they write no Load Records.
- A user setting for export interval or batch size: YAGNI gate 3; runs flush once at the end with a bounded timeout.
- The Grafana Profile in the plain adops init template: YAGNI gate 2; the demo is what was asked for, plain Projects can still set the endpoint.

## Success Criteria

- Done when ALL hold. (1) With OTEL_EXPORTER_OTLP_ENDPOINT unset, a stage/prod/dev/Branch run creates no exporter and makes no network connection to any OTLP port, asserted by a unit test. (2) With it set, a stage or prod run (CLI adops run, run --all [--changed], and the scheduled Server run, all through run_in_environment) exports, built only from the LoadRecord values written to adops._adops_load_history with nothing measured a second time: one trace per Pipeline run whose root span carries the Load Record run_id, one child span per Step (per table for Sync) using started_at/finished_at and outcome, and metrics for Step duration, rows_loaded and outcome counts. (3) The run's cleaned result lines (the Run Log text for CLI runs; the same result lines, with no file written, for scheduled Server runs) are exported as OTel log records tied to that run. (4) Dev and Branch runs export nothing, asserted by test. (5) A failed or unreachable collector never changes a run's outcome, exit code or CLI/Run Log text; telemetry is flushed with a bounded timeout before the CLI process exits. (6) Unit tests using in-memory span, metric and log exporters cover every emitted item, and a Secret Scan over all attributes, names, resource attributes, events and bodies finds no resolved Secret Reference value, no .env value and no OTEL_EXPORTER_OTLP_HEADERS value. (7) The demo template's docker-compose.yml has an optional profile with a standalone pinned otel-collector container (its user-editable config file in the Project) and a pinned grafana/otel-lgtm container with one provisioned dashboard; .env.example documents OTEL_EXPORTER_OTLP_ENDPOINT, commented out. (8) One Docker e2e case starts that profile, runs the demo in stage, and reads back at least one trace, one metric and one log through the LGTM query APIs, inside one of the 2 existing CI e2e matrix jobs, both staying under timeout-minutes 20. (9) The unit gate stays at 100% line+branch coverage with no new pragma; the OTel SDK is imported only in infrastructure/interface, behind a port. (10) A playbook section explains how to turn the profile on and point the collector elsewhere.
- Add run telemetry port and return the run id: run_pipeline hands each stage/prod run's Load Records to a RunTelemetry port and returns RunResult.run_id, shown by passing unit tests in tests/unit/application/test_run_pipeline.py
- Add OTLP adapter for traces, metrics and logs: src/adops/infrastructure/otel_export.py turns Load Records into one Run Trace and Step Metrics and result lines into masked OTel logs, shown by passing in-memory-exporter unit tests in tests/unit/infrastructure/test_otel_export.py
- Connect OTLP export to CLI and Server runs: Stage/prod CLI and Server runs send traces, metrics and masked result-line logs only when OTEL_EXPORTER_OTLP_ENDPOINT is set, shown by the passing Secret Scan and scope tests in tests/unit/interface/test_run_command.py and tests/unit/interface/test_server.py
- Ship Grafana Profile in the demo template: A Project created from the demo template contains a documented 'grafana' compose profile (pinned collector, pinned otel-lgtm, provisioned dashboard), shown by passing template tests in tests/unit/interface/test_init_command.py
- Test the Grafana Profile end to end: tests/e2e/test_server.py::test_server_exports_otel_to_the_grafana_profile passes in the 'Server on Postgres' CI matrix job, which stays under 20 minutes

## Alignment Preview

- Concerns raised: (1) export-failure line vs silent rule — user chose **silent**; (2) SDK fails at flush, not export — shutdown made the real failure point; (3) where the exporter is built — built by run_project / server._runner and passed down; (4) per-process counters — dashboard uses window sums, never rate().
- Accepted on the first preview, no redirect. The 6-phase decomposition had its small logs phase folded into the adapter phase (5 phases).

## Quality Gate

- Path: full. One critic pass: 0 blockers, 1 major, 10 minor/pass.
- Healed (orchestrator, exact fix — no healer call): grounded-in-discovery — the endpoint rubric claimed an os.environ-only endpoint builds no exporter, but `project_env` lets the process environment win; the criterion now honours it and dev/Branch still export nothing. Also corrected phase 5's inputs (set_env/free_port live in tests/e2e/test_server.py), placed the Secret Scan helper in tests/unit/otel_support.py, and made the line-export helper a no-op when run_id is None.
- Accepted debt (minor): phase 4 is the widest (8 files incl. playbook + README); requiredMaterials doesn't record the exact pinned collector/otel-lgtm versions, datasource uids and query paths — take them from release notes during phase 4/5.
- Verification call: not needed. Verdict: passed after heal.

## Cost

- Agent calls: 6 (Stage 1, Discovery, Stage 3, preview concerns, Stage 4, critic) against a budget of 8–10. Stage 3.5 skipped (nothing cut for size); healer call skipped (fix applied directly).

## Full analysis

**Domain shape:** technical — This horizon is observability machinery — exporting existing Load Records and result lines through an OTel SDK, collector and compose profile, plus secret-scan tests — and adds no new DataOps rule a domain expert would recognize.

| Term | Meaning |
|---|---|
| Load Record | One row in adops._adops_load_history for one Step (per table for Sync) of one stage/prod run; the only source of exported trace and metric values. |
| Run Log | The cleaned, secret-masked text .adops/logs/<env>/<run>.log written by CLI/MCP runs; its lines (or a Server run's same result lines) are exported as OTel logs. |
| Telemetry Export | Turning a run's Load Records into spans and metrics and its result lines into log records and sending them over OTLP, only for stage/prod and only when OTEL_EXPORTER_OTLP_ENDPOINT is set. |
| Run Trace | One trace per Pipeline run keyed by the Load Record run_id, with a root run span and one child span per Step (per table for Sync). |
| Step Metric | A metric derived from Load Records: Step duration, rows_loaded and outcome count, labelled by pipeline, environment, step, step_kind, table and outcome but never by run_id. |
| OTel Collector | The standalone collector container whose config the user owns, which receives OTLP from adops, can filter attributes, and forwards to the backend. |
| Grafana Profile | The optional demo compose profile that starts the OTel Collector and one grafana/otel-lgtm container with one pre-built dashboard. |
| Secret Scan | The test assertion that no span, metric, log record, event or resource attribute contains any resolved Secret Reference value, .env value or OTLP header value. |

**Assumptions**

- confirmed: telemetry is exported only for stage and prod runs, built from the same Load Records values horizon 21 already writes (adops._adops_load_history; one row per Step per run, per table for Sync) — nothing measured twice; dev and Branch runs export nothing.
- confirmed: the optional Grafana compose profile = a standalone OpenTelemetry collector container (user-owned config, where attribute filtering can happen) forwarding to one grafana/otel-lgtm container, with one pre-built dashboard.
- confirmed: the cleaned Run Log lines are ALSO exported as OTel logs, besides traces and metrics.
- confirmed: proof = unit tests (in-memory exporters + a Secret Scan over every span/metric/log) + ONE Docker e2e case that starts the profile, runs the demo in stage and reads data back, in whichever CI e2e matrix job has room (11:51 and 11:06 of 20 min).
- confirmed: telemetry is sent only when OTEL_EXPORTER_OTLP_ENDPOINT is set (in .env); off by default, no connection attempts when unset.
- confirmed: scheduled Server runs send the same cleaned result lines as OTel logs but still write no Run Log file — the h11 decision 'scheduled Server runs write none' stands for files.
- Telemetry is emitted at the point Load Records are written (run_pipeline.py ~652, stage/prod only) through a sink behind an application port (a TelemetryExporter port or composite LoadHistory); domain/application import no framework.
- LoadRecord's existing fields (run_id, pipeline, environment, step, step_kind, table, outcome, started_at, finished_at, rows_loaded) are the only span/metric attributes; no error text, SQL, DSN, row value or env value is added. run_id goes on spans and logs only, never as a metric label.
- opentelemetry-sdk and one OTLP exporter (HTTP or gRPC) become runtime dependencies, compatible with the opentelemetry-api already resolved transitively in uv.lock.
- Server and deploy containers receive OTEL_EXPORTER_OTLP_ENDPOINT from the Project .env through the existing env_file; inside compose it points at the collector service.
- The e2e case goes in the 'Server on Postgres' matrix job (most room) on the Postgres Warehouse only.
- Exported log bodies are the already-masked result lines, masked again with resolved Secret values before sending.
- A run that never started (Warehouse locked, Warehouse unreachable, Deploy State unreadable) writes no Load Records today, so it exports no trace or metric; telemetry stays built only from Load Records.
- Exporter is OTLP over HTTP (opentelemetry-exporter-otlp-proto-http, matching opentelemetry-api 1.45.2 in uv.lock); because Server services use network_mode: host, the collector publishes 127.0.0.1:4318 and the endpoint is http://127.0.0.1:4318 for both host CLI and Server.
- adops uses private Tracer/Meter/Logger providers and never sets the global ones, so dbt's global-tracer spans (which can hold SQL) are never exported; process/env resource detectors are off and exporters are built from explicit project_env values.
- run_id is surfaced on RunResult (or passed into run_pipeline) so log records join the Run Trace; a retried scheduled run yields one trace per attempt (new run_id per attempt, h21).
- confirmed: a failed or unreachable collector stays completely silent — no problem line in CLI output or Run Log; it shows only as missing data in Grafana.
- confirmed (closing list): OTLP/HTTP exporter; endpoint http://127.0.0.1:4318 for host CLI and Server; run_id on spans/logs only, never a metric label; one trace per retried attempt; compose profile 'grafana' with ADOPS_OTLP_PORT=4318 and ADOPS_GRAFANA_PORT=3000; missing prerequisites (OTel SDK dependency, run_id on RunResult, Server result lines) folded into this horizon.

**Risks**

- grafana/otel-lgtm is large (>1 GB) and slow to start (30-60 s); with export intervals and ingestion delays the e2e job could pass 20 min or flake — pin tags, shorten export intervals in the test, poll with a deadline.
- Pulling the LGTM image locally fills Mac disk; check free disk first (user was burned by OrbStack VMs).
- Short-lived CLI processes can exit before batch processors flush; force_flush/shutdown with a bounded timeout that cannot hang a run when the collector is unreachable.
- Secret leak channels beyond LoadRecord fields: OTEL_EXPORTER_OTLP_HEADERS, OTEL_RESOURCE_ATTRIBUTES, resource auto-detection (process command line, env), exception events on spans, exporter error logs; the Secret Scan must cover resource attributes and span events, and process/env detectors must be off.
- Run Log masking is best-effort (h11); a secret slipping past it would be exported too — a second mask pass at export time is needed.
- Dagster or dbt may pull opentelemetry-api and set a global TracerProvider or pin conflicting versions; use private provider instances, not the global one.
- Export failures must not change outcome or Run Log/CLI text (Run Log text equals CLI text, h11); at most a type-only problem line like the Load Record write failure.
- 100% branch coverage with real OTel SDK code needs in-memory exporters and fakes for every branch; no pragma allowed.
- LGTM query API paths/ports can change between otel-lgtm versions; pin the tag.
- Dashboard queries depend on exact metric names after OTel→Prometheus conversion (_seconds, _total suffixes); a rename silently breaks the dashboard.
- A user's other OTEL_* vars must not cause exports in dev/Branch, so the dev/Branch refusal lives in adops code, not SDK config.
