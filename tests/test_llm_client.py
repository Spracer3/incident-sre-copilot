"""Unit tests for agent.llm.client (mocked SDK, cache, 429 retry, fallback, throttle)."""

from __future__ import annotations

import random
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import errors as genai_errors

from agent.llm.client import LLMClient, LLMClientError, LLMQuotaExhaustedError
from common.config import Settings


class _FakeModels:
    def __init__(self, outcomes: list[Any]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
        self.calls.append({"model": model, "contents": contents, "config": config})
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class _FakeGenAIClient:
    def __init__(self, outcomes: list[Any]) -> None:
        self.models = _FakeModels(outcomes)


def _ok_response(text: str = "OK", in_tok: int = 10, out_tok: int = 4, think_tok: int = 2) -> Any:
    return SimpleNamespace(
        text=text,
        usage_metadata=SimpleNamespace(
            prompt_token_count=in_tok,
            candidates_token_count=out_tok,
            thoughts_token_count=think_tok,
        ),
    )


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "gemini_api_key": "test-key",
        "llm_model": "gemini-4-hydrogen",
        "llm_fallback_models": "gemini-3.8-flash",
        "llm_rpm": 60,
        "llm_rpd": 100,
        "llm_cache_dir": tmp_path / "llm_cache",
    }
    defaults.update(overrides)
    return Settings(**defaults)


def test_cache_hit_skips_sdk_and_sets_cached_true(tmp_path: Path) -> None:
    fake_sdk = _FakeGenAIClient([_ok_response("hello world", in_tok=12, out_tok=5, think_tok=3)])
    client = LLMClient(
        _settings(tmp_path),
        genai_client=fake_sdk,
        sleep_fn=lambda _: None,
    )

    first = client.generate("ping", call_site="triage", thinking_level="low")
    second = client.generate("ping", call_site="triage", thinking_level="low")

    assert first.text == "hello world"
    assert first.record.cached is False
    assert first.record.input_tokens == 12
    assert first.record.output_tokens == 8

    assert second.text == "hello world"
    assert second.record.cached is True
    assert second.record.latency_ms == 0
    assert len(fake_sdk.models.calls) == 1


def test_429_retries_with_backoff_then_succeeds(tmp_path: Path) -> None:
    err_429 = genai_errors.APIError(
        429, {"error": {"message": "rate limit", "status": "RESOURCE_EXHAUSTED"}}
    )
    fake_sdk = _FakeGenAIClient([err_429, err_429, _ok_response("recovered")])
    sleeps: list[float] = []
    clock_val = [0.0]

    def fake_clock() -> float:
        return clock_val[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock_val[0] += seconds

    client = LLMClient(
        _settings(tmp_path, llm_rpm=600),
        genai_client=fake_sdk,
        sleep_fn=fake_sleep,
        clock_fn=fake_clock,
        rng=random.Random(0),
        max_retries=3,
        base_backoff_s=1.0,
        jitter_s=0.25,
    )

    resp = client.generate("retry me", call_site="hypothesize", thinking_level="medium")
    assert resp.text == "recovered"
    assert resp.record.model == "gemini-4-hydrogen"
    assert len(fake_sdk.models.calls) == 3
    assert len(sleeps) >= 2


def test_fallback_model_used_after_primary_exhausts_retries(tmp_path: Path) -> None:
    err_429 = genai_errors.APIError(
        429, {"error": {"message": "rate limit", "status": "RESOURCE_EXHAUSTED"}}
    )
    fake_sdk = _FakeGenAIClient([err_429, err_429, _ok_response("from fallback")])
    client = LLMClient(
        _settings(tmp_path, llm_rpm=600, llm_fallback_models="gemini-3.8-flash"),
        genai_client=fake_sdk,
        sleep_fn=lambda _: None,
        max_retries=1,
    )

    resp = client.generate("fallback please", call_site="conclude", thinking_level="high")
    assert resp.text == "from fallback"
    assert resp.record.model == "gemini-3.8-flash"
    assert [c["model"] for c in fake_sdk.models.calls] == [
        "gemini-4-hydrogen",
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
    ]


def test_xhigh_thinking_level_rejected(tmp_path: Path) -> None:
    client = LLMClient(_settings(tmp_path), genai_client=_FakeGenAIClient([]))
    with pytest.raises(ValueError):
        client.generate("test", thinking_level="xhigh")


def test_rpd_quota_enforced(tmp_path: Path) -> None:
    fake_sdk = _FakeGenAIClient([_ok_response("one"), _ok_response("two")])
    client = LLMClient(
        _settings(tmp_path, llm_rpd=1, llm_rpm=600),
        genai_client=fake_sdk,
        sleep_fn=lambda _: None,
    )
    assert client.generate("first", use_cache=False).text == "one"
    with pytest.raises(LLMQuotaExhaustedError):
        client.generate("second", use_cache=False)
    with pytest.raises(LLMClientError):
        client.generate("third", use_cache=False)


def test_429_per_day_quota_fails_over_immediately_and_persists(tmp_path: Path) -> None:
    per_day_429 = genai_errors.APIError(
        429,
        {
            "error": {
                "message": "Quota exceeded for quota metric 'GenerateContentRequestsPerDay'",
                "status": "RESOURCE_EXHAUSTED",
                "details": [{"violations": [{"quotaId": "GenerateRequestsPerDayPerProject"}]}],
            }
        },
    )
    sleeps: list[float] = []
    fake_sdk = _FakeGenAIClient([per_day_429, _ok_response("from fallback")])
    client = LLMClient(
        _settings(tmp_path, llm_rpm=60000, llm_fallback_models="gemini-3.8-flash"),
        genai_client=fake_sdk,
        sleep_fn=sleeps.append,
        max_retries=3,
    )

    resp = client.generate("quota test", use_cache=False)
    assert resp.text == "from fallback"
    assert resp.record.model == "gemini-3.8-flash"
    assert all(s < 0.5 for s in sleeps)
    assert [c["model"] for c in fake_sdk.models.calls] == [
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
    ]

    # A new client instance sharing llm_cache_dir skips the exhausted primary model immediately.
    fake_sdk_2 = _FakeGenAIClient([_ok_response("still fallback")])
    client_2 = LLMClient(
        _settings(tmp_path, llm_rpm=600, llm_fallback_models="gemini-3.8-flash"),
        genai_client=fake_sdk_2,
        sleep_fn=sleeps.append,
    )
    resp_2 = client_2.generate("quota test 2", use_cache=False)
    assert resp_2.record.model == "gemini-3.8-flash"
    assert [c["model"] for c in fake_sdk_2.models.calls] == ["gemini-3.8-flash"]


def test_429_per_day_quota_no_fallback_raises_clear_error(tmp_path: Path) -> None:
    per_day_429 = genai_errors.APIError(
        429,
        {
            "error": {
                "message": "requests per day limit exceeded",
                "status": "RESOURCE_EXHAUSTED",
            }
        },
    )
    sleeps: list[float] = []
    fake_sdk = _FakeGenAIClient([per_day_429])
    client = LLMClient(
        _settings(tmp_path, llm_rpm=600, llm_fallback_models=""),
        genai_client=fake_sdk,
        sleep_fn=sleeps.append,
        max_retries=3,
    )

    with pytest.raises(LLMClientError, match="daily quota exhausted for gemini-4-hydrogen"):
        client.generate("no fallback", use_cache=False)
    assert sleeps == []
    assert len(fake_sdk.models.calls) == 1


def test_rpd_persisted_across_client_instances(tmp_path: Path) -> None:
    fake_sdk_1 = _FakeGenAIClient([_ok_response("one")])
    client_1 = LLMClient(
        _settings(tmp_path, llm_rpd=1, llm_rpm=600),
        genai_client=fake_sdk_1,
        sleep_fn=lambda _: None,
    )
    assert client_1.generate("first", use_cache=False).text == "one"

    fake_sdk_2 = _FakeGenAIClient([_ok_response("two")])
    client_2 = LLMClient(
        _settings(tmp_path, llm_rpd=1, llm_rpm=600),
        genai_client=fake_sdk_2,
        sleep_fn=lambda _: None,
    )
    with pytest.raises(LLMQuotaExhaustedError):
        client_2.generate("second", use_cache=False)
    assert fake_sdk_2.models.calls == []
