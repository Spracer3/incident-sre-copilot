"""Internal schemas for LangGraph investigator nodes and state."""

from __future__ import annotations

from typing import Any, Literal, TypedDict

from pydantic import BaseModel, Field

from common.contracts import HypothesisConsidered

MCPToolName = Literal[
    "service_overview",
    "query_logs",
    "query_metrics",
    "find_slow_traces",
    "get_trace",
    "recent_commits",
    "commit_diff",
    "list_deploys",
    "search_past_incidents",
]


class ToolCallArgs(BaseModel):
    """Explicit scalar tool arguments compatible with Gemini response_schema."""

    time_range_last: str | None = None
    service: str | None = None
    level: str | None = None
    contains: str | None = None
    limit: int | None = None
    promql: str | None = None
    step: str | None = None
    min_duration_ms: float | None = None
    trace_id: str | None = None
    since: str | None = None
    path: str | None = None
    sha: str | None = None
    text: str | None = None
    k: int | None = None

    def to_mcp_args(self, tool: str, default_last: str = "15m") -> dict[str, Any]:
        """Convert flat schema fields into the exact argument dict expected by MCPServer."""
        tr = {"last": self.time_range_last or default_last}
        if tool == "service_overview":
            return {"time_range": tr}
        if tool == "query_logs":
            out: dict[str, Any] = {"time_range": tr, "limit": min(50, max(1, self.limit or 20))}
            if self.service:
                out["service"] = self.service
            if self.level:
                out["level"] = self.level
            if self.contains:
                out["contains"] = self.contains
            return out
        if tool == "query_metrics":
            promql = self.promql or "sum by (service) (rate(app_requests_total[1m]))"
            out = {"promql": promql, "time_range": tr}
            if self.step:
                out["step"] = self.step
            return out
        if tool == "find_slow_traces":
            min_dur = self.min_duration_ms if self.min_duration_ms is not None else 200.0
            out = {
                "time_range": tr,
                "min_duration_ms": min_dur,
                "limit": min(10, max(1, self.limit or 5)),
            }
            if self.service:
                out["service"] = self.service
            return out
        if tool == "get_trace":
            return {"trace_id": self.trace_id or ""}
        if tool == "recent_commits":
            out = {"since": self.since or "24h", "limit": min(20, max(1, self.limit or 10))}
            if self.path:
                out["path"] = self.path
            return out
        if tool == "commit_diff":
            return {"sha": self.sha or ""}
        if tool == "list_deploys":
            return {"since": self.since or "24h"}
        if tool == "search_past_incidents":
            return {"text": self.text or "error", "k": min(3, max(1, self.k or 3))}
        return {}


class PlannedToolCall(BaseModel):
    tool: MCPToolName
    args: ToolCallArgs = Field(default_factory=ToolCallArgs)
    purpose: str = ""


class TriagePlan(BaseModel):
    summary: str


class HypothesizePlan(BaseModel):
    hypotheses: list[HypothesisConsidered] = Field(min_length=1, max_length=4)
    next_calls: list[PlannedToolCall] = Field(default_factory=list, max_length=3)


class EvaluateDecision(BaseModel):
    hypotheses: list[HypothesisConsidered] = Field(min_length=1, max_length=6)
    need_more_evidence: bool
    next_calls: list[PlannedToolCall] = Field(default_factory=list, max_length=3)
    reasoning: str


class AgentState(TypedDict):
    alert: dict[str, Any]
    triage_summary: str
    hypotheses: list[dict[str, Any]]
    planned_calls: list[dict[str, Any]]
    tool_calls: list[dict[str, Any]]
    evidence_blocks: list[str]
    llm_calls: list[dict[str, Any]]
    need_more_evidence: bool
    budget_exhausted: bool
    budget_reason: str
    started_monotonic: float
    total_tokens: int
    loop_count: int
    result: dict[str, Any] | None
