"""Single LLM client gateway for all Gemini API calls (AGENTS.md section 4)."""

from __future__ import annotations

import hashlib
import json
import logging
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel

from common.config import Settings, get_settings
from common.contracts import LLMCallRecord, ThinkingLevel

logger = logging.getLogger(__name__)

_THINKING_MAP: dict[ThinkingLevel, types.ThinkingLevel] = {
    ThinkingLevel.LOW: types.ThinkingLevel.LOW,
    ThinkingLevel.MEDIUM: types.ThinkingLevel.MEDIUM,
    ThinkingLevel.HIGH: types.ThinkingLevel.HIGH,
}


class LLMClientError(RuntimeError):
    """Raised when all candidate models fail or configuration is invalid."""


class LLMQuotaExhaustedError(LLMClientError):
    """Raised when the configured daily request budget (LLM_RPD) is exhausted."""


@dataclass(slots=True)
class LLMResponse:
    """Normalized response returned to agent callers alongside telemetry."""

    text: str
    record: LLMCallRecord
    raw_response: Any = None


def _normalize_for_hash(value: Any) -> Any:
    """Convert messages, tools, or schemas into deterministic JSON-serializable data."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, type) and issubclass(value, BaseModel):
        return value.model_json_schema()
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {
            str(k): _normalize_for_hash(v)
            for k, v in sorted(value.items(), key=lambda i: str(i[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_normalize_for_hash(item) for item in value]
    if callable(value):
        mod = getattr(value, "__module__", "")
        qual = getattr(value, "__qualname__", str(value))
        return f"callable:{mod}.{qual}"
    return repr(value)


def _extract_status_code(exc: Exception) -> int | None:
    """Read HTTP status code from google-genai APIError or compatible test exceptions."""
    for attr in ("code", "status_code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            return val
    return None


def _is_retryable_status(code: int | None) -> bool:
    """Retry transient rate limits (429) and server errors (5xx)."""
    return code == 429 or (code is not None and 500 <= code < 600)


class LLMClient:
    """Rate-limited, cached, retrying, fallback-aware Gemini client."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        genai_client: Any | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        date_fn: Callable[[], date] | None = None,
        rng: random.Random | None = None,
        max_retries: int = 3,
        base_backoff_s: float = 1.0,
        max_backoff_s: float = 30.0,
        jitter_s: float = 0.5,
    ) -> None:
        self.settings = settings or get_settings()
        self._genai_client = genai_client
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._date_fn = date_fn or (lambda: datetime.now(UTC).date())
        self._rng = rng or random.Random()
        self._max_retries = max_retries
        self._base_backoff_s = base_backoff_s
        self._max_backoff_s = max_backoff_s
        self._jitter_s = jitter_s

        # Rate-limit state guarded across threads so parallel tool/agent steps respect RPM/RPD.
        self._lock = threading.Lock()
        self._last_request_ts: float | None = None
        self._rpd_date: date = self._date_fn()
        self._rpd_count: int = 0

    def _get_sdk_client(self) -> Any:
        if self._genai_client is None:
            if not self.settings.gemini_api_key:
                raise LLMClientError("GEMINI_API_KEY is not configured")
            self._genai_client = genai.Client(api_key=self.settings.gemini_api_key)
        return self._genai_client

    def _candidate_models(self) -> list[str]:
        candidates = [self.settings.llm_model, *self.settings.fallback_models]
        seen: set[str] = set()
        ordered: list[str] = []
        for model in candidates:
            if model and model not in seen:
                seen.add(model)
                ordered.append(model)
        if not ordered:
            raise LLMClientError("LLM_MODEL is not configured")
        return ordered

    def _validate_thinking_level(self, level: ThinkingLevel | str) -> ThinkingLevel:
        try:
            return ThinkingLevel(level.lower() if isinstance(level, str) else level)
        except ValueError as exc:
            raise ValueError(
                f"Invalid thinking_level {level!r}; allowed values are low, medium, high"
            ) from exc

    def _cache_path(
        self,
        *,
        model: str,
        messages: Any,
        tools: list[Any] | None,
        thinking_level: ThinkingLevel,
        system_instruction: str | None,
        response_schema: Any | None,
        temperature: float | None,
    ) -> Path:
        payload = {
            "model": model,
            "messages": _normalize_for_hash(messages),
            "tools": _normalize_for_hash(tools),
            "thinking_level": thinking_level.value,
            "system_instruction": system_instruction,
            "response_schema": _normalize_for_hash(response_schema),
            "temperature": temperature,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return self.settings.llm_cache_dir / f"{digest}.json"

    def _read_cache(self, path: Path) -> dict[str, Any] | None:
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict) or "text" not in data:
            return None
        return data

    def _write_cache(
        self,
        path: Path,
        *,
        text: str,
        input_tokens: int,
        output_tokens: int,
        model: str,
    ) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "text": text,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "model": model,
        }
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def _throttle_and_count(self) -> None:
        """Enforce LLM_RPM spacing and LLM_RPD daily cap before each live API call."""
        min_interval = 60.0 / float(self.settings.llm_rpm)
        with self._lock:
            today = self._date_fn()
            if today != self._rpd_date:
                self._rpd_date = today
                self._rpd_count = 0
            if self._rpd_count >= self.settings.llm_rpd:
                raise LLMQuotaExhaustedError(
                    f"Daily request cap reached ({self.settings.llm_rpd} RPD)"
                )

            now = self._clock()
            if self._last_request_ts is not None:
                elapsed = now - self._last_request_ts
                if elapsed < min_interval:
                    self._sleep(min_interval - elapsed)
                    now = self._clock()

            self._last_request_ts = now
            self._rpd_count += 1

    def _build_config(
        self,
        *,
        thinking_level: ThinkingLevel,
        tools: list[Any] | None,
        system_instruction: str | None,
        response_schema: Any | None,
        temperature: float | None,
    ) -> types.GenerateContentConfig:
        kwargs: dict[str, Any] = {
            "thinking_config": types.ThinkingConfig(
                thinking_level=_THINKING_MAP[thinking_level]
            )
        }
        if tools is not None:
            kwargs["tools"] = tools
        if system_instruction is not None:
            kwargs["system_instruction"] = system_instruction
        if temperature is not None:
            kwargs["temperature"] = temperature
        if response_schema is not None:
            kwargs["response_mime_type"] = "application/json"
            kwargs["response_schema"] = response_schema
        return types.GenerateContentConfig(**kwargs)

    def _log_call(self, record: LLMCallRecord) -> None:
        logger.info(json.dumps(record.model_dump(mode="json"), separators=(",", ":")))

    def generate(
        self,
        messages: str | list[Any],
        *,
        call_site: str = "general",
        thinking_level: ThinkingLevel | str = ThinkingLevel.LOW,
        tools: list[Any] | None = None,
        system_instruction: str | None = None,
        response_schema: Any | None = None,
        temperature: float | None = None,
        use_cache: bool = True,
    ) -> LLMResponse:
        """Generate content via Gemini with caching, throttling, retries, and fallback."""
        validated_level = self._validate_thinking_level(thinking_level)
        models = self._candidate_models()

        if use_cache:
            for candidate in models:
                cache_path = self._cache_path(
                    model=candidate,
                    messages=messages,
                    tools=tools,
                    thinking_level=validated_level,
                    system_instruction=system_instruction,
                    response_schema=response_schema,
                    temperature=temperature,
                )
                cached = self._read_cache(cache_path)
                if cached is not None:
                    record = LLMCallRecord(
                        call_site=call_site,
                        thinking_level=validated_level,
                        input_tokens=int(cached.get("input_tokens", 0)),
                        output_tokens=int(cached.get("output_tokens", 0)),
                        latency_ms=0,
                        cached=True,
                        model=str(cached.get("model", candidate)),
                    )
                    self._log_call(record)
                    return LLMResponse(text=str(cached["text"]), record=record)

        sdk_client = self._get_sdk_client()
        config = self._build_config(
            thinking_level=validated_level,
            tools=tools,
            system_instruction=system_instruction,
            response_schema=response_schema,
            temperature=temperature,
        )

        last_error: Exception | None = None
        for model in models:
            for attempt in range(self._max_retries + 1):
                self._throttle_and_count()
                t0 = self._clock()
                try:
                    response = sdk_client.models.generate_content(
                        model=model,
                        contents=messages,
                        config=config,
                    )
                    latency_ms = max(0, int(round((self._clock() - t0) * 1000)))
                    usage = getattr(response, "usage_metadata", None)
                    input_tokens = int(getattr(usage, "prompt_token_count", 0) or 0)
                    candidates_tokens = int(getattr(usage, "candidates_token_count", 0) or 0)
                    thoughts_tokens = int(getattr(usage, "thoughts_token_count", 0) or 0)
                    output_tokens = candidates_tokens + thoughts_tokens
                    text = getattr(response, "text", None) or ""

                    if use_cache:
                        cache_path = self._cache_path(
                            model=model,
                            messages=messages,
                            tools=tools,
                            thinking_level=validated_level,
                            system_instruction=system_instruction,
                            response_schema=response_schema,
                            temperature=temperature,
                        )
                        self._write_cache(
                            cache_path,
                            text=text,
                            input_tokens=input_tokens,
                            output_tokens=output_tokens,
                            model=model,
                        )

                    record = LLMCallRecord(
                        call_site=call_site,
                        thinking_level=validated_level,
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                        latency_ms=latency_ms,
                        cached=False,
                        model=model,
                    )
                    self._log_call(record)
                    return LLMResponse(text=text, record=record, raw_response=response)
                except genai_errors.APIError as exc:
                    last_error = exc
                    code = _extract_status_code(exc)
                    if _is_retryable_status(code) and attempt < self._max_retries:
                        delay = min(self._max_backoff_s, self._base_backoff_s * (2**attempt))
                        delay += self._rng.uniform(0.0, self._jitter_s)
                        self._sleep(delay)
                        continue
                    if _is_retryable_status(code):
                        logger.warning(
                            "Model %s exhausted retries (status=%s); failing over", model, code
                        )
                        break
                    raise LLMClientError(
                        f"Non-retryable Gemini API error (status={code}): {exc}"
                    ) from exc
                except Exception as exc:
                    last_error = exc
                    if attempt < self._max_retries:
                        delay = min(self._max_backoff_s, self._base_backoff_s * (2**attempt))
                        delay += self._rng.uniform(0.0, self._jitter_s)
                        self._sleep(delay)
                        continue
                    logger.warning(
                        "Model %s failed after retries (%s); failing over",
                        model,
                        type(exc).__name__,
                    )
                    break

        raise LLMClientError(f"All models failed ({models}): {last_error}") from last_error


def _run_smoke() -> None:
    """M0 live smoke check: call configured model twice and verify second call hits cache."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    client = LLMClient()
    prompt = "Reply with the single word OK."
    first = client.generate(prompt, call_site="smoke", thinking_level="low")
    second = client.generate(prompt, call_site="smoke", thinking_level="low")
    print("First call:", first.record.model_dump(mode="json"), "text=", first.text.strip())
    print("Second call:", second.record.model_dump(mode="json"), "text=", second.text.strip())


if __name__ == "__main__":
    _run_smoke()
