"""Structured JSON logger matching CONTRACTS.md section 4."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from typing import Any

from common.contracts import LogLine, ServiceName
from common.telemetry import current_trace_ids, emit_otel_log


def utc_now_iso() -> str:
    """Return UTC ISO-8601 timestamp with millisecond precision and trailing Z."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class ServiceLogger:
    """Writes one JSON LogLine per line to stdout."""

    def __init__(self, service: ServiceName, boot_id: str) -> None:
        self.service = service
        self.boot_id = boot_id

    def log(
        self,
        level: str,
        message: str,
        *,
        route: str = "",
        status: int | None = None,
        trace_id: str = "",
        span_id: str = "",
        extra: dict[str, Any] | None = None,
    ) -> None:
        otel_trace_id, otel_span_id = current_trace_ids()
        entry = LogLine(
            ts=utc_now_iso(),
            level=level,
            service=self.service,
            message=message,
            trace_id=otel_trace_id or trace_id,
            span_id=otel_span_id or span_id,
            route=route,
            status=status,
            boot_id=self.boot_id,
            extra=extra or {},
        )
        line = json.dumps(entry.model_dump(mode="json"), separators=(",", ":"))
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
        emit_otel_log(
            level=level,
            body=line,
            service=self.service,
            route=route,
            status=status,
            boot_id=self.boot_id,
        )

    def info(self, message: str, **kwargs: Any) -> None:
        self.log("INFO", message, **kwargs)

    def warning(self, message: str, **kwargs: Any) -> None:
        self.log("WARNING", message, **kwargs)

    def error(self, message: str, **kwargs: Any) -> None:
        self.log("ERROR", message, **kwargs)
