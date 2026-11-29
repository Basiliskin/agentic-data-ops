import logging
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from opentelemetry import _logs, metrics, trace
from opentelemetry._logs import LogRecord
from opentelemetry._logs._internal import ProxyLoggerProvider
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from otel_support import Captured, InMemoryTelemetry, secret_scan

from adops.application.ports import LOADED, LoadRecord, RunTelemetry
from adops.infrastructure.otel_export import (
    STEP_DURATION,
    STEP_ROWS_LOADED,
    STEP_RUNS,
    OtlpRunTelemetry,
)

SENTINEL = "s3cr3t-otel-sentinel"
HEADER_SENTINEL = "SENTINEL_HDR-otel-header"
STARTED = datetime(2026, 11, 29, 8, 0, tzinfo=UTC)
RUN = "run-1"
SPAN_KEYS = {"step", "step_kind", "table", "outcome"}
LABEL_KEYS = {"pipeline", "environment", "step", "step_kind", "table", "outcome"}


def record(
    step: str,
    *,
    kind: str = "sync",
    table: str | None = None,
    outcome: str = LOADED,
    start: float | None = 0,
    seconds: float | None = 1,
    rows: int | None = None,
    run_id: str = RUN,
) -> LoadRecord:
    started = None if start is None else STARTED + timedelta(seconds=start)
    finished = None if started is None or seconds is None else started + timedelta(seconds=seconds)
    return LoadRecord(run_id, "shop", "prod", step, kind, table, outcome, started, finished, rows)


THREE = (
    record("customers", table="customers", start=0, seconds=2.5, rows=10),
    record("customers", table="orders", start=0, seconds=2.5, rows=7),
    record("models", kind="transform", outcome="passed", start=2.5, seconds=4.25),
)


def nanos(moment: datetime) -> int:
    return round((moment - datetime(1970, 1, 1, tzinfo=UTC)) / timedelta(microseconds=1)) * 1000


@pytest.fixture
def otel() -> Iterator[InMemoryTelemetry]:
    memory = InMemoryTelemetry()
    yield memory
    memory.telemetry.shutdown(timeout_seconds=1)


def by_name(captured: Captured) -> dict[str, list]:
    spans: dict[str, list] = {}
    for span in captured.spans:
        spans.setdefault(span.name, []).append(span)
    return spans


def metric_points(captured: Captured) -> dict[str, tuple[str, list]]:
    assert captured.metrics is not None
    return {
        metric.name: (metric.unit, list(metric.data.data_points))
        for resource_metrics in captured.metrics.resource_metrics
        for scope_metrics in resource_metrics.scope_metrics
        for metric in scope_metrics.metrics
    }


def closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_it_is_a_run_telemetry() -> None:
    assert isinstance(OtlpRunTelemetry.to_endpoint("http://127.0.0.1:1"), RunTelemetry)


def test_a_run_is_one_trace_with_one_child_span_per_load_record(otel: InMemoryTelemetry) -> None:
    otel.telemetry.export(THREE)
    captured = otel.capture()

    assert len(captured.spans) == 4
    assert len({span.context.trace_id for span in captured.spans}) == 1
    (root,) = by_name(captured)["adops.run shop"]
    children = [span for span in captured.spans if span is not root]
    assert root.parent is None
    assert [span.parent.span_id for span in children] == [root.context.span_id] * 3
    assert dict(root.attributes) == {"run_id": RUN, "pipeline": "shop", "environment": "prod"}
    assert root.start_time == nanos(STARTED)
    assert root.end_time == nanos(STARTED + timedelta(seconds=6.75))
    for span, source in zip(children, THREE, strict=True):
        assert span.name == source.step
        assert span.start_time == nanos(source.started_at)
        assert span.end_time == nanos(source.finished_at)
        assert set(span.attributes) == SPAN_KEYS
        assert span.status.status_code is StatusCode.UNSET
        assert span.events == ()
    assert [span.attributes["table"] for span in children] == ["customers", "orders", ""]
    assert children[2].attributes["step_kind"] == "transform"
    assert children[2].attributes["outcome"] == "passed"


@pytest.mark.parametrize("outcome", ["failed", "check_failed"])
def test_a_failed_record_gives_an_error_span_with_no_events(
    otel: InMemoryTelemetry, outcome: str
) -> None:
    otel.telemetry.export([record("models", kind="transform", outcome=outcome)])
    (step,) = by_name(otel.capture())["models"]

    assert step.status.status_code is StatusCode.ERROR
    assert step.status.description is None
    assert step.events == ()


def test_a_skipped_record_is_not_an_error(otel: InMemoryTelemetry) -> None:
    otel.telemetry.export([record("push", kind="reverse_sync", outcome="skipped")])
    (step,) = by_name(otel.capture())["push"]

    assert step.status.status_code is StatusCode.UNSET


def test_a_step_that_never_started_is_a_zero_length_span_at_the_run_end(
    otel: InMemoryTelemetry,
) -> None:
    otel.telemetry.export(
        [
            record("load", seconds=3),
            record("push", kind="reverse_sync", outcome="skipped", start=None),
        ]
    )
    spans = by_name(otel.capture())
    run_end = nanos(STARTED + timedelta(seconds=3))

    (push,) = spans["push"]
    assert push.start_time == push.end_time == run_end
    assert spans["adops.run shop"][0].end_time == run_end


def test_a_step_with_a_start_but_no_finish_ends_where_it_started(otel: InMemoryTelemetry) -> None:
    otel.telemetry.export([record("load", start=4, seconds=None)])
    spans = by_name(otel.capture())

    started = nanos(STARTED + timedelta(seconds=4))
    assert spans["load"][0].start_time == spans["load"][0].end_time == started
    assert spans["adops.run shop"][0].end_time == started


def test_a_run_whose_steps_all_never_started_is_placed_at_export_time(
    otel: InMemoryTelemetry,
) -> None:
    before = time.time_ns()
    otel.telemetry.export([record("push", outcome="skipped", start=None)])
    spans = by_name(otel.capture())
    after = time.time_ns()

    (root,) = spans["adops.run shop"]
    assert before - 1000 <= root.start_time == root.end_time <= after
    assert spans["push"][0].start_time == root.end_time


def test_an_empty_record_list_exports_nothing(otel: InMemoryTelemetry) -> None:
    otel.telemetry.export([])
    otel.telemetry.export_result_lines(RUN, "shop", "prod", ["line"], [])
    captured = otel.capture()

    assert captured.spans == ()
    assert captured.metrics is None
    assert captured.logs[0].log_record.trace_id == 0


def test_step_metrics_have_stable_names_units_and_exact_labels(otel: InMemoryTelemetry) -> None:
    otel.telemetry.export(THREE)
    points = metric_points(otel.capture())

    assert (STEP_DURATION, STEP_ROWS_LOADED, STEP_RUNS) == (
        "adops.step.duration",
        "adops.step.rows_loaded",
        "adops.step.runs",
    )
    assert set(points) == {STEP_DURATION, STEP_ROWS_LOADED, STEP_RUNS}
    assert points[STEP_DURATION][0] == "s"
    for _unit, data_points in points.values():
        for point in data_points:
            assert set(point.attributes) == LABEL_KEYS
            assert "run_id" not in point.attributes
    assert sum(point.sum for point in points[STEP_DURATION][1]) == pytest.approx(9.25)
    assert sum(point.value for point in points[STEP_ROWS_LOADED][1]) == 17
    assert sum(point.value for point in points[STEP_RUNS][1]) == 3
    tables = {point.attributes["table"] for point in points[STEP_ROWS_LOADED][1]}
    assert tables == {"customers", "orders"}


def test_a_record_without_rows_or_times_counts_as_a_run_only(otel: InMemoryTelemetry) -> None:
    otel.telemetry.export([record("push", kind="reverse_sync", outcome="skipped", start=None)])
    points = metric_points(otel.capture())

    assert set(points) == {STEP_RUNS}
    (point,) = points[STEP_RUNS][1]
    assert point.value == 1
    assert point.attributes["outcome"] == "skipped"


def test_result_lines_become_masked_logs_in_order_tied_to_the_run_trace(
    otel: InMemoryTelemetry,
) -> None:
    otel.telemetry.export(THREE)
    lines = ["first", f"dsn postgresql://u:{SENTINEL}@db/x", "third"]
    otel.telemetry.export_result_lines(RUN, "shop", "prod", lines, ["", SENTINEL])
    captured = otel.capture()
    (root,) = by_name(captured)["adops.run shop"]

    bodies = [log.log_record.body for log in captured.logs]
    assert bodies == ["first", "dsn postgresql://u:***@db/x", "third"]
    assert all(SENTINEL not in body for body in bodies)
    for log in captured.logs:
        assert dict(log.log_record.attributes) == {
            "run_id": RUN,
            "pipeline": "shop",
            "environment": "prod",
        }
        assert log.log_record.trace_id == root.context.trace_id
        assert log.log_record.span_id == root.context.span_id


def test_logs_for_a_run_this_adapter_never_exported_carry_no_trace(
    otel: InMemoryTelemetry,
) -> None:
    otel.telemetry.export(THREE)
    otel.telemetry.export_result_lines("other-run", "shop", "prod", ["line"], [])
    (log,) = otel.capture().logs

    assert log.log_record.trace_id == 0
    assert log.log_record.attributes["run_id"] == "other-run"


def test_logs_ignore_a_span_that_is_current_when_they_are_sent(otel: InMemoryTelemetry) -> None:
    ambient = TracerProvider().get_tracer("dbt.runner")
    with ambient.start_as_current_span("dbt"):
        otel.telemetry.export_result_lines("other-run", "shop", "prod", ["line"], [])
    (log,) = otel.capture().logs

    assert log.log_record.trace_id == 0


def test_the_run_trace_ignores_a_span_that_is_current_when_it_is_exported(
    otel: InMemoryTelemetry,
) -> None:
    ambient = TracerProvider().get_tracer("dbt.runner")
    with ambient.start_as_current_span("dbt") as dbt:
        otel.telemetry.export(THREE)
    (root,) = by_name(otel.capture())["adops.run shop"]

    assert root.parent is None
    assert root.context.trace_id != dbt.get_span_context().trace_id


def test_providers_are_private_and_ignore_ambient_otel_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "leak=1")
    monkeypatch.setenv("OTEL_SERVICE_NAME", "other")
    root_handlers = list(logging.getLogger().handlers)
    memory = InMemoryTelemetry()
    memory.telemetry.export(THREE)
    memory.telemetry.export_result_lines(RUN, "shop", "prod", ["line"], [])
    captured = memory.capture()

    assert isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider)
    assert type(metrics.get_meter_provider()).__name__ == "_ProxyMeterProvider"
    assert isinstance(_logs.get_logger_provider(), ProxyLoggerProvider)
    assert logging.getLogger().handlers == root_handlers
    resources = [span.resource for span in captured.spans] + [log.resource for log in captured.logs]
    resources += [rm.resource for rm in captured.metrics.resource_metrics]
    assert {tuple(resource.attributes.items()) for resource in resources} == {
        (("service.name", "adops"),)
    }


@dataclass
class Collector:
    requests: list[tuple[str, dict[str, str], bytes]] = field(default_factory=list)
    port: int = 0


@pytest.fixture
def collector() -> Iterator[Collector]:
    received = Collector()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.requests.append(
                (self.path, {k.lower(): v for k, v in self.headers.items()}, body)
            )
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    received.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield received
    server.shutdown()
    server.server_close()


def test_it_sends_all_three_signals_to_the_given_endpoint_only(
    collector: Collector, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", f"http://127.0.0.1:{closed_port()}")
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "leak=1")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "x-ambient=leak-all")
    for signal in ("TRACES", "METRICS", "LOGS"):
        monkeypatch.setenv(f"OTEL_EXPORTER_OTLP_{signal}_HEADERS", "x-ambient-signal=leak")
    monkeypatch.setenv("OTEL_PYTHON_EXPORTER_OTLP_HTTP_CREDENTIAL_PROVIDER", "no_such_provider")
    telemetry = OtlpRunTelemetry.to_endpoint(
        f"http://127.0.0.1:{collector.port}/",
        headers={"Authorization": f"Bearer {HEADER_SENTINEL}"},
        timeout_seconds=2,
    )
    telemetry.export([record("load", table="t", rows=3, outcome=LOADED)])
    telemetry.export_result_lines(RUN, "shop", "prod", [f"pw={SENTINEL}"], [SENTINEL])
    telemetry.shutdown(timeout_seconds=5)

    assert sorted(path for path, _, _ in collector.requests) == [
        "/v1/logs",
        "/v1/metrics",
        "/v1/traces",
    ]
    for _path, headers, body in collector.requests:
        assert headers["authorization"] == f"Bearer {HEADER_SENTINEL}"
        assert headers["content-type"] == "application/x-protobuf"
        assert "content-encoding" not in headers
        assert not {"x-ambient", "x-ambient-signal"} & set(headers)
        assert SENTINEL.encode() not in body
        assert HEADER_SENTINEL.encode() not in body
        assert b"leak" not in body
    assert b"adops.run shop" in dict((p, b) for p, _, b in collector.requests)["/v1/traces"]


def test_shutdown_against_a_closed_port_returns_quickly_without_raising() -> None:
    telemetry = OtlpRunTelemetry.to_endpoint(f"http://127.0.0.1:{closed_port()}", timeout_seconds=1)
    telemetry.export(THREE)
    telemetry.export_result_lines(RUN, "shop", "prod", ["line"], [])

    started = time.monotonic()
    telemetry.shutdown(timeout_seconds=1)

    assert time.monotonic() - started < 3


def test_an_unreachable_collector_prints_nothing() -> None:
    script = (
        "from adops.infrastructure.otel_export import OtlpRunTelemetry\n"
        "from adops.application.ports import LoadRecord\n"
        f"t = OtlpRunTelemetry.to_endpoint('http://127.0.0.1:{closed_port()}', timeout_seconds=1)\n"
        "t.export([LoadRecord('r', 'p', 'prod', 's', 'sync', None, 'failed', None, None, None)])\n"
        "t.export_result_lines('r', 'p', 'prod', ['line'], [])\n"
        "t.shutdown(1)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60, check=False
    )

    assert done.returncode == 0
    assert (done.stdout, done.stderr) == ("", "")


class RaisingSpanExporter(SpanExporter):
    def export(self, spans: object) -> SpanExportResult:
        raise RuntimeError(f"boom {SENTINEL}")

    def force_flush(self, timeout_millis: int = 0) -> bool:
        raise RuntimeError("flush boom")

    def shutdown(self) -> None:
        raise RuntimeError("shutdown boom")


class BlockingSpanExporter(SpanExporter):
    def __init__(self) -> None:
        self.release = threading.Event()

    def export(self, spans: object) -> SpanExportResult:
        self.release.wait(30)
        return SpanExportResult.SUCCESS


def test_shutdown_swallows_exporter_errors() -> None:
    telemetry = OtlpRunTelemetry(
        RaisingSpanExporter(), InMemoryMetricReader(), InMemoryLogRecordExporter()
    )
    telemetry.export(THREE)

    started = time.monotonic()
    telemetry.shutdown(timeout_seconds=1)

    assert time.monotonic() - started < 2


def test_shutdown_gives_up_on_a_collector_that_hangs() -> None:
    blocking = BlockingSpanExporter()
    telemetry = OtlpRunTelemetry(blocking, InMemoryMetricReader(), InMemoryLogRecordExporter())
    telemetry.export(THREE)

    started = time.monotonic()
    telemetry.shutdown(timeout_seconds=0.5)
    elapsed = time.monotonic() - started
    blocking.release.set()

    assert elapsed < 1.5


def test_nothing_is_exported_after_shutdown(otel: InMemoryTelemetry) -> None:
    otel.telemetry.shutdown(timeout_seconds=1)
    otel.telemetry.export(THREE)
    otel.telemetry.export_result_lines(RUN, "shop", "prod", ["line"], [])

    assert otel.spans.get_finished_spans() == ()
    assert otel.logs.get_finished_logs() == ()


def test_a_full_export_holds_no_secret(otel: InMemoryTelemetry) -> None:
    otel.telemetry.export([*THREE, record("models", kind="transform", outcome="failed", start=7)])
    otel.telemetry.export_result_lines(
        RUN, "shop", "prod", [f"error near password={SENTINEL}", "ok"], [SENTINEL]
    )

    assert secret_scan(otel.capture(), [SENTINEL, HEADER_SENTINEL]) == []


def planted(surface: str) -> Captured:
    resource = Resource({"host": SENTINEL} if surface == "resource attribute" else {})
    spans = InMemorySpanExporter()
    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(SimpleSpanProcessor(spans))
    with tracer_provider.get_tracer("t").start_as_current_span("s") as span:
        if surface == "span attribute":
            span.set_attribute("sql", SENTINEL)
        if surface == "tuple attribute":
            span.set_attribute("args", ("a", f"x{SENTINEL}x"))
        if surface == "span event":
            span.add_event("exception", {"message": SENTINEL})
    reader = InMemoryMetricReader()
    labels = {"table": SENTINEL} if surface == "metric label" else {}
    MeterProvider(metric_readers=[reader]).get_meter("m").create_counter("c").add(1, labels)
    logs = InMemoryLogRecordExporter()
    logger_provider = LoggerProvider()
    logger_provider.add_log_record_processor(SimpleLogRecordProcessor(logs))
    body = SENTINEL if surface == "log body" else "clean"
    logger_provider.get_logger("l").emit(LogRecord(body=body))
    return Captured(spans.get_finished_spans(), reader.get_metrics_data(), logs.get_finished_logs())


@pytest.mark.parametrize(
    "surface",
    [
        "span attribute",
        "tuple attribute",
        "span event",
        "resource attribute",
        "metric label",
        "log body",
    ],
)
def test_the_secret_scan_catches_a_secret_on_each_surface(surface: str) -> None:
    assert secret_scan(planted("clean"), [SENTINEL]) == []
    assert secret_scan(planted(surface), [SENTINEL]) != []
