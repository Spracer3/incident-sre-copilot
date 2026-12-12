"""Read-only Prometheus backend for service_overview and query_metrics."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

import httpx

from common.config import Settings
from common.contracts import (
    MetricSeriesSummary,
    QueryMetricsData,
    ServiceName,
    ServiceOverviewData,
    ServiceOverviewItem,
)
from mcp_server.backends.logs import count_restarts_by_service
from mcp_server.guardrails import parse_time_range


def _iso_utc(ts_seconds: float) -> str:
    return (
        datetime.fromtimestamp(ts_seconds, tz=UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _compute_step(start: datetime, end: datetime, step: str | None) -> str:
    if step and step.strip():
        return step.strip()
    span_s = max(10.0, (end - start).total_seconds())
    step_s = max(5, int(span_s // 60))
    return f"{step_s}s"


def _classify_trend(first: float, last: float) -> tuple[str, float]:
    if first == 0.0:
        pct = 100.0 if last > 0.0 else 0.0
    else:
        pct = ((last - first) / abs(first)) * 100.0
    if pct > 5.0:
        return "up", round(pct, 2)
    if pct < -5.0:
        return "down", round(pct, 2)
    return "flat", round(pct, 2)


async def _prom_instant(
    client: httpx.AsyncClient, prom_url: str, expr: str, end_ts: float
) -> list[dict[str, Any]]:
    resp = await client.get(
        f"{prom_url.rstrip('/')}/api/v1/query",
        params={"query": expr, "time": f"{end_ts:.3f}"},
    )
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("status") != "success":
        raise RuntimeError(payload.get("error", "Prometheus query failed"))
    return payload.get("data", {}).get("result", [])


async def _prom_range(
    client: httpx.AsyncClient,
    prom_url: str,
    expr: str,
    start_ts: float,
    end_ts: float,
    step: str,
) -> list[dict[str, Any]]:
    resp = await client.get(
        f"{prom_url.rstrip('/')}/api/v1/query_range",
        params={
            "query": expr,
            "start": f"{start_ts:.3f}",
            "end": f"{end_ts:.3f}",
            "step": step,
        },
    )
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("status") != "success":
        raise RuntimeError(payload.get("error", "Prometheus range query failed"))
    return payload.get("data", {}).get("result", [])


def _extract_by_service(results: list[dict[str, Any]]) -> dict[str, float]:
    out: dict[str, float] = {}
    for row in results:
        svc = row.get("metric", {}).get("service")
        val_pair = row.get("value")
        if svc and isinstance(val_pair, list) and len(val_pair) == 2:
            val = float(val_pair[1])
            if not math.isnan(val) and not math.isinf(val):
                out[svc] = val
    return out


async def fetch_service_overview(
    settings: Settings,
    time_range: Any,
) -> tuple[ServiceOverviewData, str]:
    start, end = parse_time_range(time_range)
    start_ts = start.timestamp()
    end_ts = end.timestamp()
    step = _compute_step(start, end, None)

    async with httpx.AsyncClient(timeout=5.0) as client:
        rps_rows = await _prom_instant(
            client,
            settings.prometheus_url,
            "sum by (service) (rate(app_requests_total[2m]))",
            end_ts,
        )
        err_rows = await _prom_instant(
            client, settings.prometheus_url, "sum by (service) (rate(app_errors_total[2m]))", end_ts
        )
        p95_rows = await _prom_instant(
            client,
            settings.prometheus_url,
            "1000 * histogram_quantile(0.95, sum by (le, service) "
            "(rate(app_request_duration_seconds_bucket[2m])))",
            end_ts,
        )
        mem_rows = await _prom_range(
            client, settings.prometheus_url, "app_memory_bytes", start_ts, end_ts, step
        )
        pool_rows = await _prom_instant(
            client, settings.prometheus_url, "app_db_pool_in_use", end_ts
        )

    rps_map = _extract_by_service(rps_rows)
    err_map = _extract_by_service(err_rows)
    p95_map = _extract_by_service(p95_rows)
    pool_map = _extract_by_service(pool_rows)

    mem_mb_map: dict[str, float] = {}
    mem_trend_map: dict[str, str] = {}
    for row in mem_rows:
        svc = row.get("metric", {}).get("service")
        values = [float(v[1]) for v in row.get("values", []) if not math.isnan(float(v[1]))]
        if svc and values:
            mem_mb_map[svc] = round(values[-1] / 1048576.0, 2)
            trend, _ = _classify_trend(values[0], values[-1])
            mem_trend_map[svc] = trend

    restarts_map = await count_restarts_by_service(settings, start, end)

    items: list[ServiceOverviewItem] = []
    for svc in ServiceName:
        key = svc.value
        rps = round(rps_map.get(key, 0.0), 3)
        err_rps = err_map.get(key, 0.0)
        err_rate = round((err_rps / rps) if rps > 0 else 0.0, 4)
        items.append(
            ServiceOverviewItem(
                service=svc,
                rps=rps,
                error_rate=min(1.0, max(0.0, err_rate)),
                p95_ms=round(p95_map.get(key, 0.0), 2),
                memory_mb=mem_mb_map.get(key, 0.0),
                memory_trend=mem_trend_map.get(key, "flat"),  # type: ignore[arg-type]
                restarts=restarts_map.get(key, 0),
                db_pool_in_use=int(round(pool_map.get(key, 0.0))),
            )
        )

    unhealthy = [
        f"{i.service.value}(err={i.error_rate:.0%},p95={i.p95_ms}ms)"
        for i in items
        if i.error_rate > 0.02 or i.p95_ms > 500 or i.restarts > 0
    ]
    summary = (
        f"Service overview across 4 services; elevated: {', '.join(unhealthy)}"
        if unhealthy
        else "Service overview across 4 services; all metrics nominal"
    )
    return ServiceOverviewData(services=items), summary


async def fetch_query_metrics(
    settings: Settings,
    promql: str,
    time_range: Any,
    step: str | None = None,
) -> tuple[QueryMetricsData, str]:
    expr = promql.strip()
    if not expr or len(expr) > 500:
        raise ValueError("promql must be a non-empty string under 500 characters")
    start, end = parse_time_range(time_range)
    resolved_step = _compute_step(start, end, step)

    async with httpx.AsyncClient(timeout=5.0) as client:
        rows = await _prom_range(
            client, settings.prometheus_url, expr, start.timestamp(), end.timestamp(), resolved_step
        )

    series_list: list[MetricSeriesSummary] = []
    for row in rows:
        pairs = [
            (float(ts), float(val))
            for ts, val in row.get("values", [])
            if not math.isnan(float(val)) and not math.isinf(float(val))
        ]
        if not pairs:
            continue
        vals = [v for _, v in pairs]
        trend, change_pct = _classify_trend(vals[0], vals[-1])
        series_list.append(
            MetricSeriesSummary(
                labels={str(k): str(v) for k, v in (row.get("metric") or {}).items()},
                min=round(min(vals), 4),
                max=round(max(vals), 4),
                avg=round(sum(vals) / len(vals), 4),
                last=round(vals[-1], 4),
                trend=trend,  # type: ignore[arg-type]
                change_pct=change_pct,
                first_ts=_iso_utc(pairs[0][0]),
                last_ts=_iso_utc(pairs[-1][0]),
            )
        )

    summary = f"PromQL returned {len(series_list)} series"
    return QueryMetricsData(series=series_list), summary
