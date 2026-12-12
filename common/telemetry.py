"""OpenTelemetry SDK setup, contract metrics, DB span helper, and OTLP log emission."""

from __future__ import annotations

import os
import time
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from opentelemetry import logs, metrics, trace
from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.logs import SeverityNumber
from opentelemetry.metrics import Observation
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Status, StatusCode

from common.contracts import ServiceName

_SECONDS_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)

_SEVERITY_MAP: dict[str, SeverityNumber] = {
    "INFO": SeverityNumber.INFO,
    "WARNING": SeverityNumber.WARN,
    "WARN": SeverityNumber.WARN,
    "ERROR": SeverityNumber.ERROR,
}


def _read_rss_bytes() -> int:
    """Read resident set size from /proc/self/statm on Linux containers."""
    statm = Path("/proc/self/statm")
    if statm.exists():
        try:
            parts = statm.read_text(encoding="ascii").split()
            rss_pages = int(parts[1])
            page_size = os.sysconf("SC_PAGE_SIZE")
            return rss_pages * page_size
        except (OSError, ValueError, IndexError):
            return 0
    return 0


class TelemetryRegistry:
    """Holds initialized OTel providers and contract instruments for one service."""

    def __init__(self, service: ServiceName, boot_id: str) -> None:
        self.service = service
        self.boot_id = boot_id
        self._tracer_provider: TracerProvider | None = None
        self._meter_provider: MeterProvider | None = None
        self._logger_provider: LoggerProvider | None = None

        endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip().rstrip("/")
        if endpoint:
            resource = Resource.create(
                {"service.name": service.value, "service.instance.id": boot_id}
            )
            self._tracer_provider = TracerProvider(resource=resource)
            self._tracer_provider.add_span_processor(
                BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{endpoint}/v1/traces"))
            )
            trace.set_tracer_provider(self._tracer_provider)

            reader = PeriodicExportingMetricReader(
                OTLPMetricExporter(endpoint=f"{endpoint}/v1/metrics"),
                export_interval_millis=5000,
            )
            views = [
                View(
                    instrument_name=name,
                    aggregation=ExplicitBucketHistogramAggregation(boundaries=_SECONDS_BUCKETS),
                )
                for name in ("app_request_duration_seconds", "app_db_query_duration_seconds")
            ]
            self._meter_provider = MeterProvider(
                resource=resource,
                metric_readers=[reader],
                views=views,
            )
            metrics.set_meter_provider(self._meter_provider)

            self._logger_provider = LoggerProvider(resource=resource)
            self._logger_provider.add_log_record_processor(
                BatchLogRecordProcessor(OTLPLogExporter(endpoint=f"{endpoint}/v1/logs"))
            )
            logs.set_logger_provider(self._logger_provider)

        meter = metrics.get_meter("incident-rca-copilot")
        self.tracer = trace.get_tracer("incident-rca-copilot")
        self.otel_logger = logs.get_logger("incident-rca-copilot")

        # Contract metrics (CONTRACTS.md section 4)
        self.requests_total = meter.create_counter("app_requests_total", unit="")
        self.request_duration_seconds = meter.create_histogram(
            "app_request_duration_seconds", unit=""
        )
        self.errors_total = meter.create_counter("app_errors_total", unit="")
        self.memory_bytes = meter.create_observable_gauge(
            "app_memory_bytes",
            callbacks=[self._observe_memory],
            unit="",
        )
        self.db_pool_in_use = meter.create_gauge("app_db_pool_in_use", unit="")
        self.db_pool_size = meter.create_gauge("app_db_pool_size", unit="")
        self.db_query_duration_seconds = meter.create_histogram(
            "app_db_query_duration_seconds", unit=""
        )

    def _observe_memory(self, _options: Any) -> Iterable[Observation]:
        yield Observation(_read_rss_bytes(), {"service": self.service.value})

    def shutdown(self) -> None:
        if self._logger_provider is not None:
            self._logger_provider.shutdown()
        if self._meter_provider is not None:
            self._meter_provider.shutdown()
        if self._tracer_provider is not None:
            self._tracer_provider.shutdown()


_REGISTRY: TelemetryRegistry | None = None
_HTTPX_INSTRUMENTED = False


def init_telemetry(service: ServiceName, boot_id: str, app: FastAPI) -> TelemetryRegistry:
    """Initialize OTel providers, instruments, and FastAPI/HTTPX auto-instrumentation."""
    global _REGISTRY, _HTTPX_INSTRUMENTED
    _REGISTRY = TelemetryRegistry(service=service, boot_id=boot_id)
    FastAPIInstrumentor.instrument_app(app, excluded_urls="healthz")
    if not _HTTPX_INSTRUMENTED:
        HTTPXClientInstrumentor().instrument()
        _HTTPX_INSTRUMENTED = True
    return _REGISTRY


def get_telemetry() -> TelemetryRegistry | None:
    return _REGISTRY


def current_trace_ids() -> tuple[str, str]:
    """Return active OTel (trace_id, span_id) hex strings, or empty strings if inactive."""
    span = trace.get_current_span()
    ctx = span.get_span_context()
    if ctx is not None and ctx.is_valid:
        return format(ctx.trace_id, "032x"), format(ctx.span_id, "016x")
    return "", ""


def record_request(
    service: ServiceName,
    route: str,
    status: int,
    duration_s: float,
    error_type: str | None = None,
) -> None:
    reg = _REGISTRY
    if reg is None:
        return
    reg.requests_total.add(1, {"service": service.value, "route": route, "status": str(status)})
    reg.request_duration_seconds.record(duration_s, {"service": service.value, "route": route})
    if status >= 400:
        reg.errors_total.add(
            1,
            {
                "service": service.value,
                "route": route,
                "error_type": error_type or f"http_{status}",
            },
        )


def record_db_pool(service: ServiceName, in_use: int, pool_size: int) -> None:
    reg = _REGISTRY
    if reg is None:
        return
    attrs = {"service": service.value}
    reg.db_pool_in_use.set(max(0, in_use), attrs)
    reg.db_pool_size.set(max(0, pool_size), attrs)


def emit_otel_log(
    *,
    level: str,
    body: str,
    service: ServiceName,
    route: str,
    status: int | None,
    boot_id: str,
) -> None:
    reg = _REGISTRY
    if reg is None:
        return
    attrs: dict[str, Any] = {"service": service.value, "boot_id": boot_id}
    if route:
        attrs["route"] = route
    if status is not None:
        attrs["status"] = status
    reg.otel_logger.emit(
        body=body,
        severity_text=level,
        severity_number=_SEVERITY_MAP.get(level.upper(), SeverityNumber.INFO),
        attributes=attrs,
    )


@asynccontextmanager
async def db_span(
    service: ServiceName,
    query_name: str,
    statement: str,
) -> AsyncIterator[None]:
    """Trace a Postgres query and record app_db_query_duration_seconds."""
    reg = _REGISTRY
    t0 = time.monotonic()
    if reg is None:
        yield
        return

    with reg.tracer.start_as_current_span(f"db.{query_name}") as span:
        span.set_attribute("service.name", service.value)
        span.set_attribute("db.system", "postgresql")
        span.set_attribute("db.statement", statement)
        try:
            yield
        except Exception as exc:
            span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            span.record_exception(exc)
            raise
        finally:
            elapsed = time.monotonic() - t0
            reg.db_query_duration_seconds.record(
                elapsed, {"service": service.value, "query": query_name}
            )
