import logging
import math
import threading
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta

import requests
from opentelemetry import trace
from opentelemetry._logs import LogRecord, SeverityNumber
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http import _OTLP_HTTP_HEADERS, Compression
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor, LogRecordExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter
from opentelemetry.trace import NonRecordingSpan, SpanContext, Status, StatusCode

from adops.application.ports import LoadRecord, StepStatus
from adops.application.secrets import redact_secret_values

STEP_DURATION = "adops.step.duration"
STEP_ROWS_LOADED = "adops.step.rows_loaded"
STEP_RUNS = "adops.step.runs"

SERVICE_NAME = "adops"
DEFAULT_TIMEOUT_SECONDS = 5.0

_FAILED_OUTCOMES = frozenset({StepStatus.FAILED, StepStatus.CHECK_FAILED})

# An empty Context makes the SDK fall back to the current one, so a span dbt has open
# would become the parent; this context names "no span" explicitly.
_NO_SPAN = trace.set_span_in_context(trace.INVALID_SPAN, Context())

# The SDK reports a down collector through the "opentelemetry" logger; without a handler
# Python's last-resort handler would print those warnings into the CLI output.
logging.getLogger("opentelemetry").addHandler(logging.NullHandler())


class OtlpRunTelemetry:
    """Sends Run Traces, Step Metrics and result-line logs through private OTel providers.

    The global providers are never set: dbt traces through them and its spans can hold SQL.
    """

    def __init__(
        self,
        span_exporter: SpanExporter,
        metric_reader: MetricReader,
        log_exporter: LogRecordExporter,
    ) -> None:
        resource = Resource({"service.name": SERVICE_NAME})
        self._tracer_provider = TracerProvider(resource=resource, shutdown_on_exit=False)
        self._tracer_provider.add_span_processor(BatchSpanProcessor(span_exporter))
        self._meter_provider = MeterProvider(
            metric_readers=[metric_reader], resource=resource, shutdown_on_exit=False
        )
        self._logger_provider = LoggerProvider(resource=resource, shutdown_on_exit=False)
        self._logger_provider.add_log_record_processor(BatchLogRecordProcessor(log_exporter))
        self._tracer = self._tracer_provider.get_tracer(SERVICE_NAME)
        self._logger = self._logger_provider.get_logger(SERVICE_NAME)
        meter = self._meter_provider.get_meter(SERVICE_NAME)
        self._duration = meter.create_histogram(
            STEP_DURATION, unit="s", description="How long a Step ran"
        )
        self._rows_loaded = meter.create_counter(
            STEP_ROWS_LOADED, unit="{row}", description="Rows a Sync Step loaded per table"
        )
        self._runs = meter.create_counter(
            STEP_RUNS, unit="{run}", description="Step runs by outcome"
        )
        self._run_spans: dict[str, SpanContext] = {}

    @classmethod
    def to_endpoint(
        cls,
        endpoint: str,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> "OtlpRunTelemetry":
        """OTLP/HTTP exporters for a base endpoint such as http://127.0.0.1:4318."""
        base = endpoint.rstrip("/")
        explicit = dict(headers or {})

        def options() -> dict:
            return {
                "headers": explicit,
                "timeout": timeout_seconds,
                "compression": Compression.NoCompression,
                "session": requests.Session(),
            }

        return cls(
            _only_explicit_headers(
                OTLPSpanExporter(endpoint=f"{base}/v1/traces", **options()), explicit
            ),
            PeriodicExportingMetricReader(
                _only_explicit_headers(
                    OTLPMetricExporter(endpoint=f"{base}/v1/metrics", **options()), explicit
                ),
                export_interval_millis=math.inf,
                export_timeout_millis=timeout_seconds * 1000,
            ),
            _only_explicit_headers(
                OTLPLogExporter(endpoint=f"{base}/v1/logs", **options()), explicit
            ),
        )

    def export(self, records: Sequence[LoadRecord]) -> None:
        if not records:
            return
        first = records[0]
        starts = [record.started_at for record in records if record.started_at]
        ends = [record.finished_at for record in records if record.finished_at]
        run_end = max(ends, default=None) or max(starts, default=None) or datetime.now(UTC)
        run_start = min(starts, default=run_end)
        root = self._tracer.start_span(
            f"adops.run {first.pipeline}",
            context=_NO_SPAN,
            start_time=_nanos(run_start),
            attributes={
                "run_id": first.run_id,
                "pipeline": first.pipeline,
                "environment": first.environment,
            },
        )
        parent = trace.set_span_in_context(root, Context())
        for record in records:
            self._export_step(record, parent, run_end)
        root.end(end_time=_nanos(run_end))
        self._run_spans[first.run_id] = root.get_span_context()

    def _export_step(self, record: LoadRecord, parent: Context, run_end: datetime) -> None:
        started = record.started_at or run_end
        finished = record.finished_at or started
        labels = {
            "pipeline": record.pipeline,
            "environment": record.environment,
            "step": record.step,
            "step_kind": record.step_kind,
            "table": record.table or "",
            "outcome": record.outcome,
        }
        span = self._tracer.start_span(
            record.step,
            context=parent,
            start_time=_nanos(started),
            attributes={key: labels[key] for key in ("step", "step_kind", "table", "outcome")},
        )
        if record.outcome in _FAILED_OUTCOMES:
            span.set_status(Status(StatusCode.ERROR))
        span.end(end_time=_nanos(finished))
        self._runs.add(1, labels)
        if record.started_at and record.finished_at:
            self._duration.record((record.finished_at - record.started_at).total_seconds(), labels)
        if record.rows_loaded is not None:
            self._rows_loaded.add(record.rows_loaded, labels)

    def export_result_lines(
        self,
        run_id: str,
        pipeline: str,
        environment: str,
        lines: Iterable[str],
        secret_values: Iterable[str],
    ) -> None:
        secrets = tuple(secret_values)
        span_context = self._run_spans.get(run_id)
        context = (
            trace.set_span_in_context(NonRecordingSpan(span_context), Context())
            if span_context
            else _NO_SPAN
        )
        attributes = {"run_id": run_id, "pipeline": pipeline, "environment": environment}
        for line in lines:
            self._logger.emit(
                LogRecord(
                    context=context,
                    severity_number=SeverityNumber.INFO,
                    body=redact_secret_values(line, secrets),
                    attributes=attributes,
                )
            )

    def shutdown(self, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS) -> None:
        """Flush and stop every provider, giving up after about timeout_seconds."""
        worker = threading.Thread(target=self._flush_and_stop, args=(timeout_seconds,), daemon=True)
        worker.start()
        worker.join(timeout_seconds)

    def _flush_and_stop(self, timeout_seconds: float) -> None:
        timeout_millis = int(timeout_seconds * 1000)
        for provider in (self._tracer_provider, self._meter_provider, self._logger_provider):
            try:
                provider.force_flush(timeout_millis)
                provider.shutdown()
            except Exception:
                pass


type _OtlpExporter = OTLPSpanExporter | OTLPMetricExporter | OTLPLogExporter


def _only_explicit_headers[E: _OtlpExporter](exporter: E, headers: Mapping[str, str]) -> E:
    # The exporters always merge OTEL_EXPORTER_OTLP_*HEADERS from the process environment,
    # so an ambient credential meant for another tool would be sent to this collector.
    # The SDK's own defaults stay: without its Content-Type a collector answers 415.
    defaults = {name.lower(): value for name, value in _OTLP_HTTP_HEADERS.items()}
    exporter._client._headers = {**defaults, **{name.lower(): v for name, v in headers.items()}}
    return exporter


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _nanos(moment: datetime) -> int:
    return (moment - _EPOCH) // timedelta(microseconds=1) * 1000
