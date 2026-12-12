"""Read-only Loki backend for query_logs and restart counting."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

import httpx

from common.config import Settings
from common.contracts import LogPattern, LogSample, QueryLogsData, ServiceName
from mcp_server.guardrails import is_hidden_path, parse_time_range

_HEX_OR_UUID_RE = re.compile(r"\b[0-9a-f]{8,}\b|[0-9a-f]{8}-[0-9a-f-]{27}", re.IGNORECASE)
_INT_RE = re.compile(r"\b\d+\b")


def _normalize_pattern(message: str) -> str:
    collapsed = _HEX_OR_UUID_RE.sub("<id>", message)
    return _INT_RE.sub("<n>", collapsed)


def _ns_str(dt: datetime) -> str:
    return str(int(dt.timestamp() * 1_000_000_000))


def _parse_loki_line(raw: str, stream_labels: dict[str, str]) -> dict[str, Any] | None:
    if is_hidden_path(raw):
        return None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    svc = stream_labels.get("service_name", "gateway")
    return {
        "ts": "",
        "level": "INFO",
        "service": svc,
        "message": raw,
        "trace_id": "",
    }


async def _query_loki_raw(
    settings: Settings,
    logql: str,
    start: datetime,
    end: datetime,
    limit: int,
) -> list[dict[str, Any]]:
    async with httpx.AsyncClient(timeout=5.0) as client:
        resp = await client.get(
            f"{settings.loki_url.rstrip('/')}/loki/api/v1/query_range",
            params={
                "query": logql,
                "start": _ns_str(start),
                "end": _ns_str(end),
                "limit": limit,
                "direction": "backward",
            },
        )
        resp.raise_for_status()
        payload = resp.json()
    if payload.get("status") != "success":
        raise RuntimeError(payload.get("error", "Loki query failed"))
    return payload.get("data", {}).get("result", [])


async def count_restarts_by_service(
    settings: Settings,
    start: datetime,
    end: datetime,
) -> dict[str, int]:
    """Count distinct boot_ids per service from 'service starting' logs in Loki."""
    counts: dict[str, int] = {s.value: 0 for s in ServiceName}
    try:
        streams = await _query_loki_raw(
            settings,
            '{service_name=~"gateway|orders|payment|inventory"} |= "service starting"',
            start,
            end,
            limit=200,
        )
    except httpx.HTTPError:
        return counts

    boots: dict[str, set[str]] = defaultdict(set)
    for stream in streams:
        labels = stream.get("stream", {})
        for _ts_ns, raw in stream.get("values", []):
            entry = _parse_loki_line(raw, labels)
            if not entry:
                continue
            svc = str(entry.get("service") or labels.get("service_name") or "")
            boot_id = str(entry.get("boot_id") or "")
            if svc in counts and boot_id:
                boots[svc].add(boot_id)
    for svc, ids in boots.items():
        counts[svc] = max(0, len(ids) - 1)
    return counts


async def fetch_logs(
    settings: Settings,
    *,
    time_range: Any,
    service: str | None = None,
    level: str | None = None,
    contains: str | None = None,
    limit: int = 20,
) -> tuple[QueryLogsData, str]:
    if limit < 1 or limit > 50:
        raise ValueError("limit must be between 1 and 50")
    svc_name: ServiceName | None = None
    if service is not None:
        svc_name = ServiceName(service)
    level_filter = level.upper().strip() if level else None
    needle = contains.lower().strip() if contains else None

    start, end = parse_time_range(time_range)
    selector = (
        f'{{service_name="{svc_name.value}"}}'
        if svc_name
        else '{service_name=~"gateway|orders|payment|inventory"}'
    )
    streams = await _query_loki_raw(settings, selector, start, end, limit=min(limit * 10, 500))

    matches: list[LogSample] = []
    pattern_stats: dict[str, dict[str, Any]] = {}
    for stream in streams:
        labels = stream.get("stream", {})
        for ts_ns, raw in stream.get("values", []):
            entry = _parse_loki_line(raw, labels)
            if not entry:
                continue
            raw_svc = str(entry.get("service") or labels.get("service_name") or "gateway")
            if raw_svc not in {s.value for s in ServiceName}:
                continue
            entry_level = str(entry.get("level", "INFO")).upper()
            msg = str(entry.get("message", ""))
            if level_filter and entry_level != level_filter:
                continue
            if needle and needle not in msg.lower() and needle not in raw.lower():
                continue

            ts_str = str(entry.get("ts") or "")
            if not ts_str:
                ts_sec = int(ts_ns) / 1_000_000_000
                ts_str = (
                    datetime.fromtimestamp(ts_sec, tz=UTC)
                    .isoformat(timespec="milliseconds")
                    .replace("+00:00", "Z")
                )

            sample = LogSample(
                ts=ts_str,
                service=ServiceName(raw_svc),
                level=entry_level,
                message=msg,
                trace_id=str(entry.get("trace_id") or ""),
            )
            matches.append(sample)

            pat = _normalize_pattern(msg)
            stat = pattern_stats.get(pat)
            if stat is None:
                pattern_stats[pat] = {
                    "count": 1,
                    "first_seen": ts_str,
                    "last_seen": ts_str,
                    "sample": msg,
                }
            else:
                stat["count"] += 1
                stat["first_seen"] = min(stat["first_seen"], ts_str)
                stat["last_seen"] = max(stat["last_seen"], ts_str)

    matches.sort(key=lambda s: s.ts, reverse=True)
    top_patterns = [
        LogPattern(
            pattern=pat,
            count=info["count"],
            first_seen=info["first_seen"],
            last_seen=info["last_seen"],
            sample=info["sample"],
        )
        for pat, info in sorted(
            pattern_stats.items(), key=lambda kv: kv[1]["count"], reverse=True
        )[:5]
    ]
    data = QueryLogsData(
        total_matches=len(matches),
        top_patterns=top_patterns,
        samples=matches[: min(limit, 10)],
    )
    summary = f"Found {len(matches)} matching logs across {len(top_patterns)} top patterns"
    return data, summary
