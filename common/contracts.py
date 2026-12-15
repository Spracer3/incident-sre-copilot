"""Binding Pydantic v2 schemas and enums from CONTRACTS.md."""

import re
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

_LAST_RE = re.compile(r"^\d+[smh]$")


class ServiceName(StrEnum):
    GATEWAY = "gateway"
    ORDERS = "orders"
    PAYMENT = "payment"
    INVENTORY = "inventory"


class FaultId(StrEnum):
    SLOW_DEPENDENCY = "slow_dependency"
    ERROR_SPIKE = "error_spike"
    MEMORY_LEAK = "memory_leak"
    BAD_COMMIT = "bad_commit"
    BAD_CONFIG = "bad_config"


class RootCauseCategory(StrEnum):
    SLOW_DEPENDENCY = "slow_dependency"
    ERROR_SPIKE = "error_spike"
    MEMORY_LEAK = "memory_leak"
    BAD_COMMIT = "bad_commit"
    BAD_CONFIG = "bad_config"
    NONE = "none"


class TimeRange(BaseModel):
    """Either explicit UTC start/end ISO timestamps or shorthand like {'last': '15m'}."""

    start: str | None = None
    end: str | None = None
    last: str | None = None

    @model_validator(mode="after")
    def _validate_range(self) -> "TimeRange":
        has_bounds = self.start is not None and self.end is not None
        has_last = self.last is not None
        if has_last and not _LAST_RE.match(self.last or ""):
            raise ValueError("TimeRange.last must match '<int>(s|m|h)', e.g. '15m'")
        if not has_bounds and not has_last:
            raise ValueError("TimeRange requires either (start and end) or last")
        return self


# --- Section 3: Service API ---


class CheckoutItem(BaseModel):
    sku: str
    qty: int = Field(ge=1)


class CheckoutRequest(BaseModel):
    user_id: str
    items: list[CheckoutItem] = Field(min_length=1)


class CheckoutResponse(BaseModel):
    order_id: str
    status: str


class ErrorResponse(BaseModel):
    error: str


class HealthResponse(BaseModel):
    status: str
    service: ServiceName
    boot_id: str


# --- Section 4: Telemetry contract ---


class LogLine(BaseModel):
    ts: str
    level: str
    service: ServiceName
    message: str
    trace_id: str = ""
    span_id: str = ""
    route: str = ""
    status: int | None = None
    boot_id: str = ""
    extra: dict[str, Any] = Field(default_factory=dict)


# --- Section 5: MCP tool contracts ---


class MCPErrorCode(StrEnum):
    BAD_ARGS = "BAD_ARGS"
    UPSTREAM_ERROR = "UPSTREAM_ERROR"
    NOT_FOUND = "NOT_FOUND"


class MCPError(BaseModel):
    code: MCPErrorCode
    message: str


class MCPEnvelope(BaseModel):
    ok: bool
    data: dict[str, Any] | None = None
    truncated: bool = False
    summary: str = ""
    query: dict[str, Any] = Field(default_factory=dict)
    error: MCPError | None = None

    @model_validator(mode="after")
    def _check_envelope(self) -> "MCPEnvelope":
        if self.ok and self.error is not None:
            raise ValueError("Successful MCPEnvelope cannot include error")
        if not self.ok and self.error is None:
            raise ValueError("Failed MCPEnvelope must include error")
        return self


class ServiceOverviewItem(BaseModel):
    service: ServiceName
    rps: float
    error_rate: float
    p95_ms: float
    memory_mb: float
    memory_trend: Literal["up", "down", "flat"]
    restarts: int = Field(ge=0)
    db_pool_in_use: int = Field(ge=0)


class ServiceOverviewData(BaseModel):
    services: list[ServiceOverviewItem]


class LogPattern(BaseModel):
    pattern: str
    count: int = Field(ge=0)
    first_seen: str
    last_seen: str
    sample: str


class LogSample(BaseModel):
    ts: str
    service: ServiceName
    level: str
    message: str
    trace_id: str = ""


class QueryLogsData(BaseModel):
    total_matches: int = Field(ge=0)
    top_patterns: list[LogPattern]
    samples: list[LogSample]


class MetricSeriesSummary(BaseModel):
    labels: dict[str, str]
    min: float
    max: float
    avg: float
    last: float
    trend: Literal["up", "down", "flat"]
    change_pct: float
    first_ts: str
    last_ts: str


class QueryMetricsData(BaseModel):
    series: list[MetricSeriesSummary]


class SlowestSpan(BaseModel):
    service: ServiceName
    operation: str
    duration_ms: float


class SlowTraceItem(BaseModel):
    trace_id: str
    duration_ms: float
    root_service: ServiceName
    slowest_span: SlowestSpan


class FindSlowTracesData(BaseModel):
    traces: list[SlowTraceItem]


class TraceSpan(BaseModel):
    service: ServiceName
    operation: str
    duration_ms: float
    self_ms: float
    status: str
    parent: str | None = None


class GetTraceData(BaseModel):
    trace_id: str
    duration_ms: float
    spans: list[TraceSpan]
    critical_path: str


class CommitSummary(BaseModel):
    sha: str
    author: str
    ts: str
    message: str
    files: list[str]


class RecentCommitsData(BaseModel):
    commits: list[CommitSummary]


class CommitFilePatch(BaseModel):
    path: str
    patch: str


class CommitDiffData(BaseModel):
    sha: str
    files: list[CommitFilePatch]
    truncated: bool = False


class ConfigChange(BaseModel):
    key: str
    old: str | None = None
    new: str | None = None


class DeployEvent(BaseModel):
    ts: str
    service: ServiceName
    sha: str
    config_changes: list[ConfigChange] = Field(default_factory=list)


class ListDeploysData(BaseModel):
    deploys: list[DeployEvent]


class PastIncidentMatch(BaseModel):
    id: str
    title: str
    root_cause: str
    fix: str
    similarity: float


class SearchPastIncidentsData(BaseModel):
    matches: list[PastIncidentMatch]


# --- Section 6: Alert schema ---


class Alert(BaseModel):
    alert_id: str
    fired_at: str
    title: str
    symptom: str
    affected_entry_point: ServiceName
    time_range: TimeRange


# --- Section 7: Investigation result schema ---


class RootCause(BaseModel):
    service: ServiceName | Literal["none"]
    category: RootCauseCategory
    summary: str
    commit_sha: str | None = None

    @model_validator(mode="after")
    def _validate_bad_commit_sha(self) -> "RootCause":
        if self.category == RootCauseCategory.BAD_COMMIT:
            if not self.commit_sha or len(self.commit_sha.strip()) < 7:
                raise ValueError("commit_sha (7+ chars) is required when category is bad_commit")
        return self


class EvidenceItem(BaseModel):
    tool_call_id: str
    tool: str
    finding: str


class TimelineEvent(BaseModel):
    ts: str
    event: str


class HypothesisStatus(StrEnum):
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    INCONCLUSIVE = "inconclusive"


class HypothesisConsidered(BaseModel):
    hypothesis: str
    status: HypothesisStatus
    reason: str


class InvestigationResult(BaseModel):
    incident_id: str
    root_cause: RootCause
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[EvidenceItem]
    affected_services: list[ServiceName]
    timeline: list[TimelineEvent]
    suggested_fix: str
    escalate_to_human: bool
    hypotheses_considered: list[HypothesisConsidered]


# --- Section 8: Fault definition & chaos state ---


class FaultDefinition(BaseModel):
    fault_id: FaultId
    target_service: ServiceName
    category: RootCauseCategory
    mechanism: str
    params: dict[str, Any] = Field(default_factory=dict)
    commit_sha: str | None = None
    expected_symptoms: list[str] = Field(default_factory=list)
    max_wait_for_alert_s: int = Field(default=180, ge=1)


class ChaosState(BaseModel):
    fault_id: FaultId | Literal["none"]
    active: bool
    params: dict[str, Any] = Field(default_factory=dict)
    since: str | None = None


# --- Section 9: Run record ---


class ThinkingLevel(StrEnum):
    """Allowed thinking levels (xhigh intentionally excluded per AGENTS.md)."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class RunStatus(StrEnum):
    OK = "ok"
    BUDGET_EXHAUSTED = "budget_exhausted"
    ERROR = "error"


class ToolCallRecord(BaseModel):
    id: str
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    latency_ms: int = Field(ge=0)
    response_chars: int = Field(ge=0)


class LLMCallRecord(BaseModel):
    call_site: str
    thinking_level: ThinkingLevel
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    latency_ms: int = Field(ge=0)
    cached: bool
    model: str


class RunRecord(BaseModel):
    run_id: str
    fault_id: FaultId | Literal["none"]
    model: str
    started_at: str
    ended_at: str
    status: RunStatus
    error: str | None = None
    tool_calls: list[ToolCallRecord] = Field(default_factory=list)
    llm_calls: list[LLMCallRecord] = Field(default_factory=list)
    result: InvestigationResult | None = None


# --- Section 11: Judge score ---


class JudgeScore(BaseModel):
    accuracy: int = Field(ge=1, le=5)
    grounding: int = Field(ge=1, le=5)
    clarity: int = Field(ge=1, le=5)
    actionability: int = Field(ge=1, le=5)
