"""LangGraph investigator state machine: triage -> hypothesize -> gather -> evaluate -> conclude."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal

from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from agent.llm.client import LLMClient, LLMClientError
from agent.mcp_client import MCPToolExecutor
from agent.prompts.system import (
    SYSTEM_PROMPT,
    build_conclude_prompt,
    build_evaluate_prompt,
    build_hypothesize_prompt,
    format_tool_output,
)
from agent.schemas import (
    AgentState,
    EvaluateDecision,
    HypothesizePlan,
)
from common.config import Settings, get_settings
from common.contracts import (
    Alert,
    EvidenceItem,
    FaultId,
    HypothesisConsidered,
    HypothesisStatus,
    InvestigationResult,
    RootCause,
    RootCauseCategory,
    RunRecord,
    RunStatus,
    ServiceName,
    ThinkingLevel,
    ToolCallRecord,
)

_MAX_LOOPS = 4


def _utc_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _format_triage_summary(alert: dict[str, Any], overview_payload: dict[str, Any]) -> str:
    """Build a deterministic triage summary from alert and service_overview output."""
    symptom = str(alert.get("symptom", "")).strip()
    data = overview_payload.get("data") if isinstance(overview_payload, dict) else None
    services = data.get("services") if isinstance(data, dict) else None
    if not isinstance(services, list) or not services:
        return (
            f"Symptom: {symptom} | "
            "service_overview returned no service metrics (window may be empty)."
        )

    parts: list[str] = []
    anomalies: list[str] = []
    for svc in services:
        if not isinstance(svc, dict):
            continue
        name = str(svc.get("service", "unknown"))
        rps = float(svc.get("rps", 0.0) or 0.0)
        err = float(svc.get("error_rate", 0.0) or 0.0)
        p95 = float(svc.get("p95_ms", 0.0) or 0.0)
        mem = float(svc.get("memory_mb", 0.0) or 0.0)
        trend = str(svc.get("memory_trend", "flat"))
        restarts = int(svc.get("restarts", 0) or 0)
        parts.append(
            f"{name}(rps={rps:.2f}, err={err:.1%}, p95={p95:.0f}ms, "
            f"mem={mem:.0f}MB/{trend}, restarts={restarts})"
        )
        if err >= 0.02 or p95 >= 400.0 or restarts > 0 or trend == "up":
            anomalies.append(name)

    anom_str = ", ".join(anomalies) if anomalies else "none"
    return f"Symptom: {symptom} | Anomalies: {anom_str} | Services: {'; '.join(parts)}"


class InvestigatorAgent:
    """Bounded, prompt-injection-hardened LangGraph RCA investigator."""

    def __init__(
        self,
        llm: LLMClient,
        mcp_executor: MCPToolExecutor,
        settings: Settings | None = None,
        *,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._llm = llm
        self._mcp = mcp_executor
        self._settings = settings or get_settings()
        self._clock = clock_fn
        self._graph = self._build_graph()

    def _budget_status(self, state: AgentState) -> tuple[bool, str]:
        if state.get("budget_exhausted"):
            return True, state.get("budget_reason", "budget_exhausted")
        if len(state["tool_calls"]) >= self._settings.agent_max_tool_calls:
            return True, f"max_tool_calls ({self._settings.agent_max_tool_calls}) reached"
        elapsed = self._clock() - state["started_monotonic"]
        if elapsed >= self._settings.agent_max_seconds:
            return True, f"max_seconds ({self._settings.agent_max_seconds}s) reached"
        if state["total_tokens"] >= self._settings.agent_max_tokens:
            return True, f"max_tokens ({self._settings.agent_max_tokens}) reached"
        return False, ""

    async def _call_tool_recorded(
        self,
        state: AgentState,
        tool_name: str,
        args: dict[str, Any],
    ) -> tuple[ToolCallRecord, str, dict[str, Any]]:
        idx = len(state["tool_calls"]) + 1
        tc_id = f"tc-{idx}"
        payload, latency_ms, response_chars = await self._mcp.call_tool(tool_name, args)
        record = ToolCallRecord(
            id=tc_id,
            tool=tool_name,
            args=args,
            latency_ms=latency_ms,
            response_chars=response_chars,
        )
        block = format_tool_output(tc_id, tool_name, payload)
        return record, block, payload

    async def _call_llm_schema(
        self,
        state: AgentState,
        *,
        prompt: str,
        call_site: str,
        thinking_level: ThinkingLevel,
        schema: type[Any],
    ) -> tuple[Any, dict[str, Any], int]:
        resp = await asyncio.to_thread(
            self._llm.generate,
            prompt,
            call_site=call_site,
            thinking_level=thinking_level,
            system_instruction=SYSTEM_PROMPT,
            response_schema=schema,
            temperature=0.1,
        )
        rec_dict = resp.record.model_dump(mode="json")
        tokens_added = resp.record.input_tokens + resp.record.output_tokens
        parsed = schema.model_validate_json(resp.text)
        return parsed, rec_dict, tokens_added

    async def _node_triage(self, state: AgentState) -> dict[str, Any]:
        tool_calls = list(state["tool_calls"])
        evidence_blocks = list(state["evidence_blocks"])
        llm_calls = list(state["llm_calls"])
        total_tokens = state["total_tokens"]

        exhausted, reason = self._budget_status(state)
        overview_payload: dict[str, Any] = {}
        if not exhausted:
            tr = state["alert"].get("time_range") or {"last": "15m"}
            rec, block, overview_payload = await self._call_tool_recorded(
                {**state, "tool_calls": tool_calls},  # type: ignore[arg-type]
                "service_overview",
                {"time_range": tr},
            )
            tool_calls.append(rec.model_dump(mode="json"))
            evidence_blocks.append(block)

        exhausted, reason = self._budget_status(
            {**state, "tool_calls": tool_calls, "total_tokens": total_tokens}  # type: ignore[arg-type]
        )
        triage_summary = (
            _format_triage_summary(state["alert"], overview_payload)
            if evidence_blocks
            else str(state["alert"].get("symptom", ""))
        )

        return {
            "triage_summary": triage_summary,
            "tool_calls": tool_calls,
            "evidence_blocks": evidence_blocks,
            "llm_calls": llm_calls,
            "total_tokens": total_tokens,
            "budget_exhausted": exhausted,
            "budget_reason": reason,
        }

    async def _node_hypothesize(self, state: AgentState) -> dict[str, Any]:
        exhausted, reason = self._budget_status(state)
        if exhausted:
            return {"budget_exhausted": True, "budget_reason": reason, "planned_calls": []}

        plan, rec_dict, tok = await self._call_llm_schema(
            state,
            prompt=build_hypothesize_prompt(
                state["alert"], state["triage_summary"], state["evidence_blocks"]
            ),
            call_site="hypothesize",
            thinking_level=ThinkingLevel.MEDIUM,
            schema=HypothesizePlan,
        )
        default_last = (state["alert"].get("time_range") or {}).get("last") or "15m"
        planned = [
            {
                "tool": c.tool,
                "args": c.args.to_mcp_args(c.tool, default_last=default_last),
            }
            for c in plan.next_calls
        ]
        return {
            "hypotheses": [h.model_dump(mode="json") for h in plan.hypotheses],
            "planned_calls": planned,
            "llm_calls": [*state["llm_calls"], rec_dict],
            "total_tokens": state["total_tokens"] + tok,
        }

    async def _node_gather_evidence(self, state: AgentState) -> dict[str, Any]:
        tool_calls = list(state["tool_calls"])
        evidence_blocks = list(state["evidence_blocks"])
        exhausted, reason = self._budget_status(state)

        for call in state["planned_calls"]:
            tmp_state: AgentState = {
                **state,
                "tool_calls": tool_calls,
                "budget_exhausted": exhausted,
                "budget_reason": reason,
            }
            exhausted, reason = self._budget_status(tmp_state)
            if exhausted:
                break
            rec, block, _ = await self._call_tool_recorded(
                tmp_state,
                str(call["tool"]),
                dict(call.get("args") or {}),
            )
            tool_calls.append(rec.model_dump(mode="json"))
            evidence_blocks.append(block)

        # Re-evaluate budget after finishing the batch.
        exhausted, reason = self._budget_status(
            {
                **state,
                "tool_calls": tool_calls,
                "budget_exhausted": exhausted,
                "budget_reason": reason,
            }
        )
        return {
            "tool_calls": tool_calls,
            "evidence_blocks": evidence_blocks,
            "planned_calls": [],
            "loop_count": state["loop_count"] + 1,
            "budget_exhausted": exhausted,
            "budget_reason": reason,
        }

    async def _node_evaluate(self, state: AgentState) -> dict[str, Any]:
        exhausted, reason = self._budget_status(state)
        if exhausted or state["loop_count"] >= _MAX_LOOPS:
            return {
                "need_more_evidence": False,
                "planned_calls": [],
                "budget_exhausted": exhausted,
                "budget_reason": reason,
            }

        remaining = max(0, self._settings.agent_max_tool_calls - len(state["tool_calls"]))
        decision, rec_dict, tok = await self._call_llm_schema(
            state,
            prompt=build_evaluate_prompt(
                state["alert"],
                state["hypotheses"],
                state["evidence_blocks"],
                remaining,
            ),
            call_site="evaluate",
            thinking_level=ThinkingLevel.LOW,
            schema=EvaluateDecision,
        )
        default_last = (state["alert"].get("time_range") or {}).get("last") or "15m"
        planned = [
            {
                "tool": c.tool,
                "args": c.args.to_mcp_args(c.tool, default_last=default_last),
            }
            for c in decision.next_calls
        ]
        need_more = bool(decision.need_more_evidence and planned and remaining > 0)
        return {
            "hypotheses": [h.model_dump(mode="json") for h in decision.hypotheses],
            "need_more_evidence": need_more,
            "planned_calls": planned if need_more else [],
            "llm_calls": [*state["llm_calls"], rec_dict],
            "total_tokens": state["total_tokens"] + tok,
        }

    def _route_after_evaluate(self, state: AgentState) -> str:
        if state["need_more_evidence"] and not state["budget_exhausted"] and state["planned_calls"]:
            return "gather_evidence"
        return "conclude"

    async def _node_conclude(self, state: AgentState) -> dict[str, Any]:
        valid_ids = [str(tc["id"]) for tc in state["tool_calls"]]
        valid_id_set = set(valid_ids)
        llm_calls = list(state["llm_calls"])
        total_tokens = state["total_tokens"]
        budget_exhausted = state["budget_exhausted"]

        # Only call LLM conclude if wall-clock and token budgets have not already been exceeded.
        wall_ok = (self._clock() - state["started_monotonic"]) < self._settings.agent_max_seconds
        tok_ok = total_tokens < self._settings.agent_max_tokens

        result_model: InvestigationResult | None = None
        if wall_ok and tok_ok:
            try:
                parsed, rec_dict, tok = await self._call_llm_schema(
                    state,
                    prompt=build_conclude_prompt(
                        state["alert"],
                        state["hypotheses"],
                        state["evidence_blocks"],
                        valid_ids,
                        budget_exhausted=budget_exhausted,
                    ),
                    call_site="conclude",
                    thinking_level=ThinkingLevel.HIGH,
                    schema=InvestigationResult,
                )
                llm_calls.append(rec_dict)
                total_tokens += tok
                result_model = parsed

                invalid_cited = [
                    e.tool_call_id
                    for e in result_model.evidence
                    if e.tool_call_id not in valid_id_set
                ]
                elapsed_now = self._clock() - state["started_monotonic"]
                if (
                    invalid_cited
                    and elapsed_now < self._settings.agent_max_seconds
                    and total_tokens < self._settings.agent_max_tokens
                ):
                    parsed_retry, retry_rec, retry_tok = await self._call_llm_schema(
                        state,
                        prompt=build_conclude_prompt(
                            state["alert"],
                            state["hypotheses"],
                            state["evidence_blocks"],
                            valid_ids,
                            budget_exhausted=budget_exhausted,
                            retry_note=(
                                f"You cited invalid tool_call_id(s) {invalid_cited}. "
                                f"Cite ONLY from valid IDs {valid_ids}."
                            ),
                        ),
                        call_site="conclude",
                        thinking_level=ThinkingLevel.HIGH,
                        schema=InvestigationResult,
                    )
                    llm_calls.append(retry_rec)
                    total_tokens += retry_tok
                    result_model = parsed_retry
            except (LLMClientError, ValidationError):
                result_model = None

        if result_model is None:
            fallback_evidence = (
                [
                    EvidenceItem(
                        tool_call_id=valid_ids[0],
                        tool=str(state["tool_calls"][0]["tool"]),
                        finding=(
                            state["triage_summary"]
                            or "Partial telemetry collected before budget limit"
                        ),
                    )
                ]
                if valid_ids
                else []
            )
            summary = state["budget_reason"] or "Investigation incomplete; escalating to human"
            result_model = InvestigationResult(
                incident_id=str(state["alert"].get("alert_id", "unknown")),
                
                root_cause=RootCause(
                    service="none",
                    category=RootCauseCategory.NONE,
                    summary=summary,
                ),
                confidence=0.2,
                evidence=fallback_evidence,
                affected_services=[ServiceName.GATEWAY],
                timeline=[],
                suggested_fix="Inspect live service logs and metrics manually.",
                escalate_to_human=True,
                hypotheses_considered=[
                    HypothesisConsidered(**h) for h in state["hypotheses"]
                ],
            )

        # Enforce invariants: exact incident_id, real tool_call_ids, low confidence on exhaustion.
        clean_evidence = [e for e in result_model.evidence if e.tool_call_id in valid_id_set]
        if not clean_evidence and valid_ids:
            clean_evidence = [
                EvidenceItem(
                    tool_call_id=valid_ids[0],
                    tool=str(state["tool_calls"][0]["tool"]),
                    finding=state["triage_summary"] or "Observed anomaly in initial overview",
                )
            ]

        confidence = (
            min(result_model.confidence, 0.4)
            if budget_exhausted
            else result_model.confidence
        )
        escalate = True if budget_exhausted else result_model.escalate_to_human
        hypotheses_out = (
            result_model.hypotheses_considered
            or [HypothesisConsidered(**h) for h in state["hypotheses"]]
            or [
                HypothesisConsidered(
                    hypothesis="Unclassified incident",
                    status=HypothesisStatus.INCONCLUSIVE,
                    reason="No hypotheses recorded",
                )
            ]
        )

        final_result = result_model.model_copy(
            update={
                "incident_id": str(state["alert"].get("alert_id", result_model.incident_id)),
                "evidence": clean_evidence,
                "confidence": confidence,
                "escalate_to_human": escalate,
                "hypotheses_considered": hypotheses_out,
            }
        )
        return {
            "result": final_result.model_dump(mode="json"),
            "llm_calls": llm_calls,
            "total_tokens": total_tokens,
        }

    def _build_graph(self) -> Any:
        graph = StateGraph(AgentState)
        graph.add_node("triage", self._node_triage)
        graph.add_node("hypothesize", self._node_hypothesize)
        graph.add_node("gather_evidence", self._node_gather_evidence)
        graph.add_node("evaluate", self._node_evaluate)
        graph.add_node("conclude", self._node_conclude)

        graph.add_edge(START, "triage")
        graph.add_edge("triage", "hypothesize")
        graph.add_edge("hypothesize", "gather_evidence")
        graph.add_edge("gather_evidence", "evaluate")
        graph.add_conditional_edges(
            "evaluate",
            self._route_after_evaluate,
            {"gather_evidence": "gather_evidence", "conclude": "conclude"},
        )
        graph.add_edge("conclude", END)
        return graph.compile()

    async def run(
        self,
        alert: Alert,
        *,
        run_id: str | None = None,
        fault_id: FaultId | Literal["none"] = "none",
    ) -> RunRecord:
        """Execute one full investigation and return a schema-validated RunRecord."""
        rid = run_id or f"r-{uuid.uuid4().hex[:8]}"
        started_at = _utc_iso()
        initial_state: AgentState = {
            "alert": alert.model_dump(mode="json"),
            "triage_summary": "",
            "hypotheses": [],
            "planned_calls": [],
            "tool_calls": [],
            "evidence_blocks": [],
            "llm_calls": [],
            "need_more_evidence": False,
            "budget_exhausted": False,
            "budget_reason": "",
            "started_monotonic": self._clock(),
            "total_tokens": 0,
            "loop_count": 0,
            "result": None,
        }

        status = RunStatus.OK
        final_state = initial_state
        error_msg: str | None = None
        try:
            async with self._mcp.session():
                final_state = await self._graph.ainvoke(initial_state)
            if final_state.get("budget_exhausted"):
                status = RunStatus.BUDGET_EXHAUSTED
        except Exception as exc:
            status = RunStatus.ERROR
            error_msg = f"{type(exc).__name__}: {exc}"
        finally:
            ended_at = _utc_iso()

        result_obj = (
            InvestigationResult(**final_state["result"])
            if final_state.get("result") is not None
            else None
        )
        llm_records = final_state.get("llm_calls", [])
        model_used = (
            str(llm_records[-1]["model"])
            if llm_records
            else self._settings.llm_model
        )
        return RunRecord(
            run_id=rid,
            fault_id=fault_id,
            model=model_used,
            started_at=started_at,
            ended_at=ended_at,
            status=status,
            error=error_msg,
            tool_calls=final_state.get("tool_calls", []),
            llm_calls=llm_records,
            result=result_obj,
        )


def save_run_record(record: RunRecord, out_dir: Any) -> str:
    """Persist a RunRecord JSON file under evals/results/runs/ (git-ignored)."""
    target_dir = __import__("pathlib").Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    out_path = target_dir / f"{record.run_id}.json"
    out_path.write_text(
        json.dumps(record.model_dump(mode="json"), indent=2) + "\n",
        encoding="utf-8",
    )
    return str(out_path)
