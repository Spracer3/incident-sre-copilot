"""CLI entrypoint to run the investigator agent on a symptom-only Alert."""

from __future__ import annotations

import argparse
import asyncio
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from agent.graph import InvestigatorAgent, save_run_record
from agent.llm.client import LLMClient
from agent.mcp_client import StdioMCPExecutor
from common.config import Settings, get_settings
from common.contracts import Alert, FaultId, RunRecord, RunStatus, ServiceName, TimeRange
from mcp_server.backends.metrics import fetch_service_overview

_MIN_GATEWAY_RPS = 0.05


class NoTrafficError(RuntimeError):
    """Raised when gateway traffic in the lookback window is ~0."""


def _utc_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


async def build_alert_from_symptoms(settings: Settings, last: str = "10m") -> Alert:
    """Build a symptom-only Alert from Prometheus service_overview (no ground truth read)."""
    overview, _ = await fetch_service_overview(settings, {"last": last})
    gw = next((s for s in overview.services if s.service == ServiceName.GATEWAY), None)
    if gw is None or gw.rps < _MIN_GATEWAY_RPS:
        raise NoTrafficError("no traffic in window; start load")
    unhealthy = [
        s
        for s in overview.services
        if s.error_rate >= 0.02 or s.p95_ms >= 400.0 or s.restarts > 0 or s.memory_trend == "up"
    ]
    if gw is not None and not unhealthy:
        title = "On-call paged: verify checkout health"
        symptom = (
            f"on-call paged: verify checkout health (gateway error_rate {gw.error_rate:.1%}, "
            f"p95 {gw.p95_ms:.0f} ms, rps {gw.rps:.2f})"
        )
    elif gw is not None:
        symptom = (
            f"gateway error_rate {gw.error_rate:.1%} (baseline <1%), "
            f"p95 {gw.p95_ms:.0f} ms (baseline <400 ms), rps {gw.rps:.2f}"
        )
        title = (
            "Checkout error rate above threshold"
            if gw.error_rate > 0.02
            else "Checkout latency or service anomaly detected"
        )
    else:
        symptom = "on-call paged: verify checkout health"
        title = "On-call paged: verify checkout health"

    return Alert(
        alert_id=f"a-{datetime.now(UTC).strftime('%Y-%m-%d')}-{uuid.uuid4().hex[:6]}",
        fired_at=_utc_iso(),
        title=title,
        symptom=symptom,
        affected_entry_point=ServiceName.GATEWAY,
        time_range=TimeRange(last=last),
    )


async def _run_cli(args: argparse.Namespace) -> int:
    settings = get_settings()
    if args.no_cache:
        settings = settings.model_copy(update={"llm_cache_enabled": False})
    fault_label: FaultId | Literal["none"] = (
        "none" if args.fault_label == "none" else FaultId(args.fault_label)
    )
    started_at = _utc_iso()
    try:
        if args.alert_file:
            alert = Alert.model_validate_json(Path(args.alert_file).read_text(encoding="utf-8"))
        else:
            alert = await build_alert_from_symptoms(settings, last=args.time_range)
    except NoTrafficError as exc:
        print(str(exc))
        return 1
    except Exception as exc:
        record = RunRecord(
            run_id=f"r-{uuid.uuid4().hex[:8]}",
            fault_id=fault_label,
            model=settings.llm_model,
            started_at=started_at,
            ended_at=_utc_iso(),
            status=RunStatus.ERROR,
            error=f"{type(exc).__name__}: {exc}",
        )
        saved = save_run_record(record, args.save_dir)
        print(f"Run {record.run_id} status={record.status.value} saved={saved}")
        print(f"Error: {record.error}")
        return 1

    agent = InvestigatorAgent(LLMClient(settings), StdioMCPExecutor(), settings)
    record = await agent.run(alert, fault_id=fault_label)
    saved = save_run_record(record, args.save_dir)

    print(f"Run {record.run_id} status={record.status.value} saved={saved}")
    print(f"Tool calls: {len(record.tool_calls)} | LLM calls: {len(record.llm_calls)}")
    if record.error:
        print(f"Error: {record.error}")
    if record.result is not None:
        print(json.dumps(record.result.model_dump(mode="json"), indent=2))
    return 0 if record.result is not None else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Incident Root-Cause Copilot agent.")
    parser.add_argument("--alert-file", help="Optional path to an Alert JSON file.")
    parser.add_argument(
        "--fault-label",
        default="none",
        choices=["none", *[f.value for f in FaultId]],
        help="RunRecord metadata label only (never passed to the agent).",
    )
    parser.add_argument("--time-range", default="10m", help="Alert lookback window, e.g. 10m.")
    parser.add_argument(
        "--save-dir",
        default="evals/results/runs",
        help="Directory to write RunRecord JSON files.",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass the on-disk LLM response cache for live runs.",
    )
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run_cli(args)))


if __name__ == "__main__":
    main()
