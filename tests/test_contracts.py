"""Contract model validation tests matching CONTRACTS.md."""

import pytest
from pydantic import ValidationError

from common.contracts import (
    Alert,
    InvestigationResult,
    MCPEnvelope,
    MCPError,
    MCPErrorCode,
    RootCause,
    RootCauseCategory,
    RunRecord,
    RunStatus,
    ServiceName,
    TimeRange,
)


def test_time_range_validation() -> None:
    assert TimeRange(last="15m").last == "15m"
    assert TimeRange(start="2026-12-12T14:00:00Z", end="2026-12-12T14:15:00Z").start is not None
    with pytest.raises(ValidationError):
        TimeRange(last="15d")
    with pytest.raises(ValidationError):
        TimeRange()


def test_investigation_result_bad_commit_requires_sha() -> None:
    with pytest.raises(ValidationError):
        RootCause(service=ServiceName.PAYMENT, category=RootCauseCategory.BAD_COMMIT, summary="x")

    rc = RootCause(
        service=ServiceName.PAYMENT,
        category=RootCauseCategory.BAD_COMMIT,
        summary="Missing index",
        commit_sha="a1b2c3d",
    )
    res = InvestigationResult(
        incident_id="a-2026-12-12-001",
        root_cause=rc,
        confidence=0.9,
        evidence=[],
        affected_services=[ServiceName.PAYMENT],
        timeline=[],
        suggested_fix="Revert a1b2c3d",
        escalate_to_human=False,
        hypotheses_considered=[],
    )
    assert res.root_cause.commit_sha == "a1b2c3d"


def test_alert_run_record_and_mcp_envelope() -> None:
    alert = Alert(
        alert_id="a-1",
        fired_at="2026-12-12T14:03:00Z",
        title="High error rate",
        symptom="gateway 5xx 18%",
        affected_entry_point=ServiceName.GATEWAY,
        time_range=TimeRange(last="15m"),
    )
    run = RunRecord(
        run_id="r-0001",
        fault_id="none",
        model="gemini-4-hydrogen",
        started_at="2026-12-12T14:03:05Z",
        ended_at="2026-12-12T14:03:20Z",
        status=RunStatus.OK,
    )
    err_env = MCPEnvelope(ok=False, error=MCPError(code=MCPErrorCode.BAD_ARGS, message="bad"))
    assert alert.affected_entry_point == ServiceName.GATEWAY
    assert run.status == RunStatus.OK
    assert err_env.error is not None
