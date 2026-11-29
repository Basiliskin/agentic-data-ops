"""In-memory OTel exporters for OtlpRunTelemetry and a Secret Scan over everything they hold."""

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field

from opentelemetry.sdk._logs import ReadableLogRecord
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, MetricsData
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from adops.infrastructure.otel_export import DEFAULT_TIMEOUT_SECONDS, OtlpRunTelemetry


@dataclass
class Captured:
    """What the in-memory exporters hold; metrics are collected before shutdown stops the reader."""

    spans: Sequence[ReadableSpan] = ()
    metrics: MetricsData | None = None
    logs: Sequence[ReadableLogRecord] = ()


@dataclass
class InMemoryTelemetry:
    spans: InMemorySpanExporter = field(default_factory=InMemorySpanExporter)
    metrics: InMemoryMetricReader = field(default_factory=InMemoryMetricReader)
    logs: InMemoryLogRecordExporter = field(default_factory=InMemoryLogRecordExporter)
    telemetry: OtlpRunTelemetry = field(init=False)

    def __post_init__(self) -> None:
        self.telemetry = OtlpRunTelemetry(self.spans, self.metrics, self.logs)

    def capture(self) -> Captured:
        metrics = self.metrics.get_metrics_data()
        self.telemetry.shutdown(timeout_seconds=5)
        return Captured(self.spans.get_finished_spans(), metrics, self.logs.get_finished_logs())


@dataclass
class InMemoryEndpoints:
    """Stands in for OtlpRunTelemetry.to_endpoint; each run is captured when it shuts down."""

    built: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    runs: list[Captured] = field(default_factory=list)

    def __call__(
        self,
        endpoint: str,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> OtlpRunTelemetry:
        self.built.append((endpoint, dict(headers or {})))
        memory = InMemoryTelemetry()
        stop = memory.telemetry.shutdown

        def shutdown(timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS) -> None:
            metrics = memory.metrics.get_metrics_data()
            stop(timeout_seconds)
            self.runs.append(
                Captured(
                    memory.spans.get_finished_spans(), metrics, memory.logs.get_finished_logs()
                )
            )

        memory.telemetry.shutdown = shutdown  # type: ignore[method-assign]
        return memory.telemetry


def root_spans(captured: Captured) -> list[ReadableSpan]:
    return [span for span in captured.spans if span.parent is None]


def metric_points(captured: Captured) -> list[object]:
    data = captured.metrics
    return [
        point
        for resource_metrics in (data.resource_metrics if data else ())
        for scope_metrics in resource_metrics.scope_metrics
        for metric in scope_metrics.metrics
        for point in metric.data.data_points
    ]


def _texts(value: object) -> Iterator[str]:
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key)
            yield from _texts(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _texts(item)
    elif value is not None:
        yield str(value)


def _span_surfaces(span: ReadableSpan) -> Iterator[tuple[str, object]]:
    yield "span name", span.name
    yield "span attribute", span.attributes
    yield "span status", span.status.description
    yield "resource attribute", span.resource.attributes
    for event in span.events:
        yield "span event", (event.name, event.attributes)
    for link in span.links:
        yield "span link", link.attributes


def _metric_surfaces(data: MetricsData) -> Iterator[tuple[str, object]]:
    for resource_metrics in data.resource_metrics:
        yield "resource attribute", resource_metrics.resource.attributes
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                yield "metric name", (metric.name, metric.description, metric.unit)
                for point in metric.data.data_points:
                    yield "metric label", point.attributes
                    yield "metric value", point.to_json()


def _log_surfaces(log: ReadableLogRecord) -> Iterator[tuple[str, object]]:
    yield "log body", log.log_record.body
    yield "log attribute", log.log_record.attributes
    yield "log event name", log.log_record.event_name
    yield "resource attribute", log.resource.attributes


def secret_scan(captured: Captured, secrets: Sequence[str]) -> list[str]:
    """Each surface where a secret shows up, as '<surface>: <secret>'; empty means clean."""
    surfaces = [
        *(surface for span in captured.spans for surface in _span_surfaces(span)),
        *(_metric_surfaces(captured.metrics) if captured.metrics else ()),
        *(surface for log in captured.logs for surface in _log_surfaces(log)),
    ]
    return [
        f"{name}: {secret}"
        for name, value in surfaces
        for secret in secrets
        if secret and any(secret in text for text in _texts(value))
    ]
