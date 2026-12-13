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
from common.contracts import Alert, FaultId, ServiceName, TimeRange
from mcp_server.backends.metrics import fetch_service_overview


def _utc_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


async def build_alert_from_symptoms(settings: Settings, last: str = "10m") -> Alert:
    """Build a symptom-only Alert from Prometheus service_overview (no ground truth read)."""
    overview, _ = await fetch_service_overview(settings, {"last": last})
    gw = next((s for s in overview.services if s.service == ServiceName.GATEWAY), None)
    if gw is not None:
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
        symptom = "gateway health anomaly detected"
        title = "Service anomaly detected"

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
    if args.alert_file:
        alert = Alert.model_validate_json(Path(args.alert_file).read_text(encoding="utf-8"))
    else:
        alert = await build_alert_from_symptoms(settings, last=args.time_range)

    fault_label: FaultId | Literal["none"] = (
        "none" if args.fault_label == "none" else FaultId(args.fault_label)
    )
    agent = InvestigatorAgent(LLMClient(settings), StdioMCPExecutor(), settings)
    record = await agent.run(alert, fault_id=fault_label)
    saved = save_run_record(record, args.save_dir)

    print(f"Run {record.run_id} status={record.status.value} saved={saved}")
    print(f"Tool calls: {len(record.tool_calls)} | LLM calls: {len(record.llm_calls)}")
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
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run_cli(args)))


if __name__ == "__main__":
    main()
