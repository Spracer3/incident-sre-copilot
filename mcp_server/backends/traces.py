"""Read-only Jaeger v2 (/api/v3/traces) backend for find_slow_traces and get_trace."""

from __future__ import annotations

import base64
import json
import re
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

import httpx

from common.config import Settings
from common.contracts import (
    FindSlowTracesData,
    GetTraceData,
    ServiceName,
    SlowestSpan,
    SlowTraceItem,
    TraceSpan,
)
from mcp_server.guardrails import parse_time_range

_TRACE_ID_RE = re.compile(r"^[0-9a-fA-F]{16,32}$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_VALID_SERVICES = {s.value for s in ServiceName}


def _service_enum(name: str) -> ServiceName:
    return ServiceName(name) if name in _VALID_SERVICES else ServiceName.GATEWAY


def _rfc3339(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _normalize_id(raw: Any) -> str:
    """Handle OTLP JSON IDs serialized as either hex or base64 strings."""
    if not raw:
        return ""
    val = str(raw).strip()
    if _HEX_RE.match(val) and len(val) in (16, 32):
        return val.lower()
    try:
        decoded = base64.b64decode(val, validate=True)
        return decoded.hex()
    except (ValueError, base64.binascii.Error):
        return val.lower()


def _attr_value(attrs: list[dict[str, Any]], key: str) -> Any:
    for item in attrs:
        if item.get("key") == key:
            val_obj = item.get("value") or {}
            for k in ("stringValue", "intValue", "doubleValue", "boolValue"):
                if k in val_obj:
                    return val_obj[k]
    return None


def _parse_v3_spans(body_text: str) -> list[dict[str, Any]]:
    """Parse Jaeger /api/v3 JSON or NDJSON stream into normalized flat span dicts."""
    stripped = body_text.strip()
    if not stripped:
        return []

    payloads: list[dict[str, Any]] = []
    try:
        obj = json.loads(stripped)
        if isinstance(obj, dict):
            payloads.append(obj)
    except json.JSONDecodeError:
        # gRPC-gateway streams one JSON object per line for FindTraces.
        for line in stripped.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    payloads.append(obj)
            except json.JSONDecodeError:
                continue

    flat: list[dict[str, Any]] = []
    for payload in payloads:
        root = payload.get("result") if isinstance(payload.get("result"), dict) else payload
        for res_span in root.get("resourceSpans") or []:
            res_attrs = (res_span.get("resource") or {}).get("attributes") or []
            svc = str(_attr_value(res_attrs, "service.name") or "gateway")
            for scope_span in res_span.get("scopeSpans") or []:
                for span in scope_span.get("spans") or []:
                    trace_id = _normalize_id(span.get("traceId"))
                    span_id = _normalize_id(span.get("spanId"))
                    parent_id = _normalize_id(span.get("parentSpanId")) or None
                    start_ns = int(span.get("startTimeUnixNano") or 0)
                    end_ns = int(span.get("endTimeUnixNano") or start_ns)
                    dur_ns = max(0, end_ns - start_ns)
                    status_obj = span.get("status") or {}
                    status_code = status_obj.get("code")
                    attrs = span.get("attributes") or []
                    http_status = _attr_value(attrs, "http.status_code")
                    if http_status is None:
                        http_status = _attr_value(attrs, "http.response.status_code")
                    is_err = (
                        status_code in (2, "STATUS_CODE_ERROR")
                        or _attr_value(attrs, "error") is True
                        or (
                            http_status is not None
                            and str(http_status).isdigit()
                            and int(http_status) >= 500
                        )
                    )
                    flat.append(
                        {
                            "trace_id": trace_id,
                            "span_id": span_id,
                            "parent_id": parent_id,
                            "service": svc,
                            "operation": str(span.get("name") or ""),
                            "start_ns": start_ns,
                            "end_ns": end_ns,
                            "dur_ns": dur_ns,
                            "status": "error" if is_err else "ok",
                        }
                    )
    return flat


def _summarize_grouped_trace(trace_id: str, spans: list[dict[str, Any]]) -> SlowTraceItem | None:
    if not spans:
        return None
    min_start = min(s["start_ns"] for s in spans)
    max_end = max(s["end_ns"] for s in spans)
    total_ms = round((max_end - min_start) / 1_000_000.0, 2)

    span_ids = {s["span_id"] for s in spans}
    root = next((s for s in spans if not s["parent_id"] or s["parent_id"] not in span_ids), None)
    if root is None:
        root = min(spans, key=lambda s: s["start_ns"])
    slowest = max(spans, key=lambda s: s["dur_ns"])

    return SlowTraceItem(
        trace_id=trace_id,
        duration_ms=total_ms,
        root_service=_service_enum(root["service"]),
        slowest_span=SlowestSpan(
            service=_service_enum(slowest["service"]),
            operation=slowest["operation"],
            duration_ms=round(slowest["dur_ns"] / 1_000_000.0, 2),
        ),
    )


async def fetch_slow_traces(
    settings: Settings,
    *,
    time_range: Any,
    service: str | None = None,
    min_duration_ms: float = 200.0,
    limit: int = 10,
) -> tuple[FindSlowTracesData, str]:
    if limit < 1 or limit > 10:
        raise ValueError("limit must be between 1 and 10")
    if min_duration_ms < 0:
        raise ValueError("min_duration_ms must be non-negative")
    target_services = [ServiceName(service).value] if service else ["gateway", "orders"]

    start, end = parse_time_range(time_range)
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)

    async with httpx.AsyncClient(timeout=5.0) as client:
        for svc in target_services:
            resp = await client.get(
                f"{settings.jaeger_url.rstrip('/')}/api/v3/traces",
                params={
                    "query.serviceName": svc,
                    "query.startTimeMin": _rfc3339(start),
                    "query.startTimeMax": _rfc3339(end),
                    "query.durationMin": f"{int(min_duration_ms)}ms",
                    "query.searchDepth": limit,
                },
            )
            if resp.status_code == 404:
                continue
            resp.raise_for_status()
            for span in _parse_v3_spans(resp.text):
                if span["trace_id"]:
                    grouped[span["trace_id"]].append(span)

    items: list[SlowTraceItem] = []
    for trace_id, spans in grouped.items():
        # Deduplicate spans if the same trace was returned for multiple queried services.
        unique_spans = list({s["span_id"]: s for s in spans}.values())
        item = _summarize_grouped_trace(trace_id, unique_spans)
        if item and item.duration_ms >= min_duration_ms:
            items.append(item)

    ordered = sorted(items, key=lambda t: t.duration_ms, reverse=True)[:limit]
    summary = f"Found {len(ordered)} traces slower than {int(min_duration_ms)}ms"
    return FindSlowTracesData(traces=ordered), summary


async def fetch_trace(settings: Settings, trace_id: str) -> tuple[GetTraceData, str]:
    clean_id = trace_id.strip().lower()
    if not _TRACE_ID_RE.match(clean_id):
        raise ValueError("trace_id must be 16-32 hexadecimal characters")

    async with httpx.AsyncClient(timeout=5.0) as client:
        resp = await client.get(f"{settings.jaeger_url.rstrip('/')}/api/v3/traces/{clean_id}")
        if resp.status_code == 404:
            raise LookupError(f"Trace {clean_id} not found")
        resp.raise_for_status()
        raw_spans = _parse_v3_spans(resp.text)

    if not raw_spans:
        raise LookupError(f"Trace {clean_id} not found")

    unique_spans = list({s["span_id"]: s for s in raw_spans}.values())
    min_start = min(s["start_ns"] for s in unique_spans)
    max_end = max(s["end_ns"] for s in unique_spans)
    total_ms = round((max_end - min_start) / 1_000_000.0, 2)

    children: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_id: dict[str, dict[str, Any]] = {}
    for s in unique_spans:
        by_id[s["span_id"]] = s
        if s["parent_id"]:
            children[s["parent_id"]].append(s)

    span_models: list[TraceSpan] = []
    for s in sorted(unique_spans, key=lambda x: x["start_ns"]):
        dur_ns = s["dur_ns"]
        child_ns = sum(c["dur_ns"] for c in children.get(s["span_id"], []))
        self_ms = round(max(0, dur_ns - child_ns) / 1_000_000.0, 2)
        span_models.append(
            TraceSpan(
                service=_service_enum(s["service"]),
                operation=s["operation"],
                duration_ms=round(dur_ns / 1_000_000.0, 2),
                self_ms=self_ms,
                status=s["status"],
                parent=s["parent_id"],
            )
        )

    root = next(
        (s for s in unique_spans if not s["parent_id"] or s["parent_id"] not in by_id),
        unique_spans[0],
    )
    path_parts: list[str] = []
    cur: dict[str, Any] | None = root
    visited: set[str] = set()
    while cur is not None:
        sid = cur["span_id"]
        if sid in visited:
            break
        visited.add(sid)
        dur_ms = round(cur["dur_ns"] / 1_000_000.0, 1)
        path_parts.append(f"{cur['service']}:{cur['operation']}({dur_ms}ms)")
        kids = children.get(sid, [])
        cur = max(kids, key=lambda c: c["dur_ns"]) if kids else None

    critical_path = " -> ".join(path_parts)
    data = GetTraceData(
        trace_id=clean_id,
        duration_ms=total_ms,
        spans=span_models,
        critical_path=critical_path,
    )
    summary = f"Trace {clean_id} ({total_ms}ms, {len(span_models)} spans): {critical_path}"
    return data, summary
