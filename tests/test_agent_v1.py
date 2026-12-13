"""Unit tests for M5 LangGraph agent v1: thinking levels, budgets, injection guard, evidence."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from agent.graph import InvestigatorAgent, save_run_record
from agent.llm.client import LLMResponse
from agent.prompts.system import SYSTEM_PROMPT
from common.config import Settings
from common.contracts import (
    Alert,
    EvidenceItem,
    FaultId,
    HypothesisConsidered,
    HypothesisStatus,
    InvestigationResult,
    LLMCallRecord,
    RootCause,
    RootCauseCategory,
    RunStatus,
    ServiceName,
    ThinkingLevel,
    TimeRange,
)


class _ScriptedLLM:
    """Mock LLMClient recording call sites, prompts, and thinking levels."""

    def __init__(self, responses: dict[str, list[str]], tokens_per_call: int = 100) -> None:
        self._responses = {k: list(v) for k, v in responses.items()}
        self._tokens = tokens_per_call
        self.calls: list[dict[str, Any]] = []

    def generate(
        self,
        messages: Any,
        *,
        call_site: str = "general",
        thinking_level: ThinkingLevel | str = ThinkingLevel.LOW,
        system_instruction: str | None = None,
        response_schema: Any | None = None,
        temperature: float | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        lvl = ThinkingLevel(str(thinking_level).lower())
        self.calls.append(
            {
                "call_site": call_site,
                "thinking_level": lvl,
                "prompt": messages,
                "system_instruction": system_instruction,
            }
        )
        queue = self._responses[call_site]
        text = queue.pop(0) if len(queue) > 1 else queue[0]
        rec = LLMCallRecord(
            call_site=call_site,
            thinking_level=lvl,
            input_tokens=self._tokens,
            output_tokens=self._tokens // 2,
            latency_ms=10,
            cached=False,
            model="gemini-4-hydrogen",
        )
        return LLMResponse(text=text, record=rec)


class _MockMCP:
    """In-memory MCPToolExecutor stub."""

    def __init__(self, payloads: dict[str, dict[str, Any]]) -> None:
        self._payloads = payloads
        self.invoked: list[tuple[str, dict[str, Any]]] = []

    @asynccontextmanager
    async def session(self) -> AsyncIterator[_MockMCP]:
        yield self

    async def call_tool(
        self, tool_name: str, args: dict[str, Any]
    ) -> tuple[dict[str, Any], int, int]:
        self.invoked.append((tool_name, args))
        payload = self._payloads.get(tool_name, {"ok": True, "data": {}})
        raw = json.dumps(payload)
        return payload, 5, len(raw)


def _sample_alert() -> Alert:
    return Alert(
        alert_id="a-2026-12-13-001",
        fired_at="2026-12-13T10:00:00Z",
        title="Checkout error rate above threshold",
        symptom="gateway error_rate 28%, orders error_rate 30%",
        affected_entry_point=ServiceName.GATEWAY,
        time_range=TimeRange(last="10m"),
    )


def _error_spike_llm_scripts(hallucinate_id: bool = False) -> dict[str, list[str]]:
    triage_json = json.dumps({"summary": "High error rate on gateway and orders; inventory 5xx"})
    hyp_json = json.dumps(
        {
            "hypotheses": [
                {
                    "hypothesis": "inventory returning 5xx errors",
                    "status": "inconclusive",
                    "reason": "Need logs from orders and inventory",
                },
                {
                    "hypothesis": "payment timeout",
                    "status": "inconclusive",
                    "reason": "Need latency/log check",
                },
            ],
            "next_calls": [
                {
                    "tool": "query_logs",
                    "args": {"service": "orders", "level": "ERROR", "time_range_last": "10m"},
                    "purpose": "Check upstream error logs",
                }
            ],
        }
    )
    eval_json = json.dumps(
        {
            "hypotheses": [
                {
                    "hypothesis": "inventory returning 5xx errors",
                    "status": "confirmed",
                    "reason": "orders logs show inventory request failed with 500",
                },
                {
                    "hypothesis": "payment timeout",
                    "status": "rejected",
                    "reason": "payment error rate 0%",
                },
            ],
            "need_more_evidence": False,
            "next_calls": [],
            "reasoning": "Root cause confirmed in inventory",
        }
    )
    conclude_obj = InvestigationResult(
        incident_id="a-2026-12-13-001",
        root_cause=RootCause(
            service=ServiceName.INVENTORY,
            category=RootCauseCategory.ERROR_SPIKE,
            summary="inventory /reserve returning HTTP 500 on ~30% of requests",
        ),
        confidence=0.92,
        evidence=[
            EvidenceItem(
                tool_call_id="tc-999" if hallucinate_id else "tc-2",
                tool="query_logs",
                finding="orders logged inventory request failed",
            )
        ],
        affected_services=[ServiceName.INVENTORY, ServiceName.ORDERS, ServiceName.GATEWAY],
        timeline=[],
        suggested_fix="Inspect inventory /reserve errors and recent deploys.",
        escalate_to_human=False,
        hypotheses_considered=[
            HypothesisConsidered(
                hypothesis="inventory returning 5xx errors",
                status=HypothesisStatus.CONFIRMED,
                reason="Confirmed via logs",
            )
        ],
    )
    return {
        "triage": [triage_json],
        "hypothesize": [hyp_json],
        "evaluate": [eval_json],
        "conclude": [conclude_obj.model_dump_json()],
    }


def test_agent_v1_happy_path_thinking_levels_and_delimiters(tmp_path: Path) -> None:
    llm = _ScriptedLLM(_error_spike_llm_scripts())
    mcp = _MockMCP(
        {
            "service_overview": {"ok": True, "data": {"services": []}},
            "query_logs": {
                "ok": True,
                "data": {"samples": [{"message": "inventory request failed"}]},
            },
        }
    )
    agent = InvestigatorAgent(llm, mcp, Settings())  # type: ignore[arg-type]
    record = asyncio.run(
    agent.run(_sample_alert(), run_id="r-test-1", fault_id=FaultId.ERROR_SPIKE)
)

    assert record.status == RunStatus.OK
    assert record.result is not None
    assert record.result.root_cause.service == ServiceName.INVENTORY
    assert record.result.root_cause.category == RootCauseCategory.ERROR_SPIKE
    assert [tc.id for tc in record.tool_calls] == ["tc-1", "tc-2"]
    assert all(e.tool_call_id in {"tc-1", "tc-2"} for e in record.result.evidence)

    # Verify thinking levels per call site (AGENTS.md section 4)
    levels = {c["call_site"]: c["thinking_level"] for c in llm.calls}
    assert levels == {
        "triage": ThinkingLevel.LOW,
        "hypothesize": ThinkingLevel.MEDIUM,
        "evaluate": ThinkingLevel.LOW,
        "conclude": ThinkingLevel.HIGH,
    }
    # Verify untrusted tool output delimiters and prompt-injection guard
    assert "UNTRUSTED DATA" in SYSTEM_PROMPT
    expected_tag = '<untrusted_tool_output tool_call_id="tc-1" tool="service_overview">'
    assert expected_tag in llm.calls[0]["prompt"]

    out_path = Path(save_run_record(record, tmp_path))
    assert out_path.exists()


def test_agent_v1_strips_hallucinated_tool_call_id() -> None:
    llm = _ScriptedLLM(_error_spike_llm_scripts(hallucinate_id=True))
    mcp = _MockMCP({})
    agent = InvestigatorAgent(llm, mcp, Settings())  # type: ignore[arg-type]
    record = asyncio.run(agent.run(_sample_alert(), run_id="r-test-id"))

    assert record.result is not None
    valid_ids = {tc.id for tc in record.tool_calls}
    assert all(e.tool_call_id in valid_ids for e in record.result.evidence)


def test_agent_v1_tool_budget_exhausted_escalates() -> None:
    scripts = _error_spike_llm_scripts()
    # Plan 3 extra calls in hypothesize, but cap agent_max_tool_calls=2.
    hyp = json.loads(scripts["hypothesize"][0])
    hyp["next_calls"] = [
        {"tool": "query_logs", "args": {"service": "orders"}},
        {"tool": "find_slow_traces", "args": {"min_duration_ms": 200}},
        {"tool": "list_deploys", "args": {"since": "24h"}},
    ]
    scripts["hypothesize"] = [json.dumps(hyp)]

    llm = _ScriptedLLM(scripts)
    mcp = _MockMCP({})
    settings = Settings(agent_max_tool_calls=2)
    agent = InvestigatorAgent(llm, mcp, settings)  # type: ignore[arg-type]
    record = asyncio.run(agent.run(_sample_alert(), run_id="r-budget-tools"))

    assert record.status == RunStatus.BUDGET_EXHAUSTED
    assert len(record.tool_calls) == 2
    assert record.result is not None
    assert record.result.escalate_to_human is True
    assert record.result.confidence <= 0.4


def test_agent_v1_wall_clock_budget_exhausted_escalates() -> None:
    ticks = iter([0.0, 1.0, 200.0, 200.0, 200.0, 200.0])
    llm = _ScriptedLLM(_error_spike_llm_scripts())
    mcp = _MockMCP({})
    settings = Settings(agent_max_seconds=120)
    agent = InvestigatorAgent(
        llm, mcp, settings, clock_fn=lambda: next(ticks, 200.0)  # type: ignore[arg-type]
    )
    record = asyncio.run(agent.run(_sample_alert(), run_id="r-budget-time"))

    assert record.status == RunStatus.BUDGET_EXHAUSTED
    assert record.result is not None
    assert record.result.escalate_to_human is True
    assert record.result.confidence <= 0.4
