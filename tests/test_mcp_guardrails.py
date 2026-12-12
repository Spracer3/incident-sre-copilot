"""Unit tests for MCP guardrails: truncation, redaction, path filters, and read-only tools."""

from __future__ import annotations

import json
from pathlib import Path

from common.config import Settings
from common.contracts import MCPErrorCode
from mcp_server.backends.repo import fetch_commit_diff, fetch_recent_commits
from mcp_server.guardrails import (
    MAX_RESPONSE_CHARS,
    is_allowed_code_path,
    is_hidden_path,
    make_envelope,
    redact_secrets,
)
from mcp_server.server import mcp


def test_secret_redaction_scrubs_keys_tokens_passwords_and_emails() -> None:
    sample = {
        "msg": (
            "auth failed with AIzaSyDummyKey1234567890ABCDEF and "
            "ghp_AbCdEfGhIjKlMnOpQrStUvWxYz12"
        ),
        "hdr": "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig",
        "dsn": "postgresql://store:supersecretpass@postgres:5432/store",
        "kv": "password=my_secret_pw token=tok_12345 user=alice@example.com",
    }
    redacted = redact_secrets(sample)
    serialized = json.dumps(redacted)
    assert "AIzaSyDummyKey1234567890ABCDEF" not in serialized
    assert "ghp_AbCdEfGhIjKlMnOpQrStUvWxYz12" not in serialized
    assert "eyJhbGciOiJIUzI1NiJ9" not in serialized
    assert "supersecretpass" not in serialized
    assert "my_secret_pw" not in serialized
    assert "tok_12345" not in serialized
    assert "alice@example.com" not in serialized


def test_response_truncation_enforces_4000_char_cap() -> None:
    big_samples = [
        {"ts": "2026-12-12T12:00:00Z", "service": "orders", "message": "x" * 200} for _ in range(40)
    ]
    env = make_envelope(
        {"total_matches": 40, "top_patterns": [], "samples": big_samples},
        summary="big response",
        query={"limit": 40},
    )
    encoded = json.dumps(env, separators=(",", ":"))
    assert len(encoded) <= MAX_RESPONSE_CHARS
    assert env["ok"] is True
    assert env["truncated"] is True
    assert len(env["data"]["samples"]) < 40


def test_path_filters_block_chaos_evals_faults_and_env() -> None:
    assert is_hidden_path("chaos/state.json")
    assert is_hidden_path("./evals/ground_truth/bad_commit.json")
    assert is_hidden_path("faults/cli.py")
    assert is_hidden_path(".env")
    assert not is_allowed_code_path("chaos/middleware.py")
    assert not is_allowed_code_path("evals/ground_truth/none.json")
    assert not is_allowed_code_path("scripts/deploy.sh")
    assert is_allowed_code_path("services/payment/app.py")
    assert is_allowed_code_path("common/config.py")


def test_repo_tools_reject_hidden_paths_and_bad_sha(tmp_path: Path) -> None:
    settings = Settings(repo_root=tmp_path)
    try:
        fetch_recent_commits(settings, since="24h", path="chaos/middleware.py")
        raise AssertionError("Expected ValueError for chaos/ path")
    except ValueError:
        pass

    try:
        fetch_commit_diff(settings, "--stat")
        raise AssertionError("Expected ValueError for non-hex SHA")
    except ValueError:
        pass


def test_all_nine_mcp_tools_are_registered_and_read_only() -> None:
    import asyncio

    expected = {
        "service_overview",
        "query_logs",
        "query_metrics",
        "find_slow_traces",
        "get_trace",
        "recent_commits",
        "commit_diff",
        "list_deploys",
        "search_past_incidents",
    }
    tools = asyncio.run(mcp.list_tools())
    names = {t.name for t in tools}
    assert names == expected
    for t in tools:
        assert t.annotations is not None
        assert t.annotations.read_only_hint is True
        assert t.annotations.destructive_hint is False
    assert MCPErrorCode.BAD_ARGS == "BAD_ARGS"
