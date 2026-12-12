"""Guardrails for MCP tools: envelope, secret redaction, 4,000-char cap, path filters."""

from __future__ import annotations

import copy
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import Any

from common.contracts import MCPEnvelope, MCPError, MCPErrorCode, TimeRange

MAX_RESPONSE_CHARS = 4000

_HIDDEN_ROOTS = frozenset({"chaos", "evals", "faults", ".env"})
_ALLOWED_CODE_ROOTS = frozenset({"services", "common"})
_SINCE_RE = re.compile(r"^(\d+)([smhd])$")

_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"AIza[0-9A-Za-z_\-]{20,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{20,}"), "[REDACTED_TOKEN]"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), "[REDACTED_KEY]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]+"), r"\1[REDACTED]"),
    (
        re.compile(r"(?i)\b(password|passwd|secret|api_key|token)\s*([:=])\s*([^\s\"',;]+)"),
        r"\1\2[REDACTED]",
    ),
    (re.compile(r"(://[^:\s/@]+:)([^@\s]+)(@)"), r"\1[REDACTED]\3"),
    (re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"), "[REDACTED_EMAIL]"),
]


def redact_text(text: str) -> str:
    """Scrub API keys, tokens, passwords, and emails from a string."""
    out = text
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def redact_secrets(value: Any) -> Any:
    """Recursively redact secrets across JSON-compatible structures."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [redact_secrets(item) for item in value]
    if isinstance(value, dict):
        return {k: redact_secrets(v) for k, v in value.items()}
    return value


def _path_parts(path: str) -> tuple[str, ...]:
    cleaned = path.replace("\\", "/").lstrip("./")
    return tuple(p.lower() for p in PurePosixPath(cleaned).parts if p and p != ".")


# def is_hidden_path(path: str) -> bool:
#     """Return True if path touches chaos/, evals/, faults/, or .env files."""
#     parts = _path_parts(path)
#     return any(part in _HIDDEN_ROOTS or part.startswith(".env") for part in parts)



def is_hidden_path(path: str) -> bool:
    """Return True if path touches chaos/, evals/, faults/, or .env files."""
    normalized = path.replace("\\", "/")
    # PurePosixPath drops a leading "./" but keeps ".env" intact
    parts = [p for p in PurePosixPath(normalized).parts if p not in ("/", "..")]
    for part in parts:
        if part in _HIDDEN_ROOTS:
            return True
        if part == ".env" or (part.startswith(".env.") and part != ".env.example"):
            return True
    return False


def is_allowed_code_path(path: str) -> bool:
    """Return True only for paths under services/ or common/ and never hidden paths."""
    if is_hidden_path(path):
        return False
    parts = _path_parts(path)
    return bool(parts) and parts[0] in _ALLOWED_CODE_ROOTS


def parse_iso_utc(raw: str) -> datetime:
    """Parse an ISO-8601 timestamp (supporting trailing Z) into UTC datetime."""
    normalized = raw.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def parse_since(raw: str, *, now: datetime | None = None) -> datetime:
    """Parse relative shorthand ('15m', '2h', '1d') or ISO UTC timestamp."""
    ref = now or datetime.now(UTC)
    val = raw.strip()
    match = _SINCE_RE.match(val)
    if match:
        amount = int(match.group(1))
        unit = match.group(2)
        delta_map = {
            "s": timedelta(seconds=amount),
            "m": timedelta(minutes=amount),
            "h": timedelta(hours=amount),
            "d": timedelta(days=amount),
        }
        return ref - delta_map[unit]
    return parse_iso_utc(val)


def parse_time_range(
    time_range: TimeRange | dict[str, Any] | str | None,
    *,
    now: datetime | None = None,
) -> tuple[datetime, datetime]:
    """Validate and resolve a TimeRange (or shorthand string like '15m') to (start, end)."""
    ref = now or datetime.now(UTC)
    if time_range is None:
        return ref - timedelta(minutes=15), ref
    if isinstance(time_range, str):
        tr = TimeRange(last=time_range)
    elif isinstance(time_range, dict):
        tr = TimeRange(**time_range)
    else:
        tr = time_range

    if tr.last is not None:
        start = parse_since(tr.last, now=ref)
        return start, ref

    assert tr.start is not None and tr.end is not None
    start = parse_iso_utc(tr.start)
    end = parse_iso_utc(tr.end)
    if start >= end:
        raise ValueError("TimeRange start must be earlier than end")
    return start, end


def _serialize_envelope(env: MCPEnvelope) -> str:
    return json.dumps(env.model_dump(mode="json"), separators=(",", ":"), ensure_ascii=False)


def _trim_largest_list(data: dict[str, Any]) -> bool:
    """Drop the last element of the largest non-empty list in data, or trim long strings."""
    best_key: str | None = None
    best_len = 0
    for key, val in data.items():
        if isinstance(val, list) and len(val) > best_len:
            best_key = key
            best_len = len(val)
    if best_key is not None and best_len > 0:
        data[best_key].pop()
        return True

    # Trim long string fields (e.g., patch or critical_path) if lists are already minimal.
    for key, val in data.items():
        if isinstance(val, str) and len(val) > 256:
            data[key] = val[: len(val) // 2] + "...[trimmed]"
            return True
        if isinstance(val, list):
            for item in val:
                if isinstance(item, dict):
                    for sub_k, sub_v in item.items():
                        if isinstance(sub_v, str) and len(sub_v) > 256:
                            item[sub_k] = sub_v[: len(sub_v) // 2] + "...[trimmed]"
                            return True
    return False


def make_envelope(
    data: dict[str, Any],
    *,
    summary: str,
    query: dict[str, Any],
    max_chars: int = MAX_RESPONSE_CHARS,
) -> dict[str, Any]:
    """Redact secrets, enforce the ~4,000-char response cap, and return envelope dict."""
    clean_data = redact_secrets(copy.deepcopy(data))
    clean_summary = redact_text(summary)
    clean_query = redact_secrets(copy.deepcopy(query))
    truncated = bool(clean_data.get("truncated", False))

    env = MCPEnvelope(
        ok=True,
        data=clean_data,
        truncated=truncated,
        summary=clean_summary,
        query=clean_query,
    )
    while len(_serialize_envelope(env)) > max_chars:
        truncated = True
        if not _trim_largest_list(clean_data):
            break
        if "truncated" in clean_data:
            clean_data["truncated"] = True
        env = MCPEnvelope(
            ok=True,
            data=clean_data,
            truncated=True,
            summary=clean_summary[:200],
            query=clean_query,
        )

    # Final safety guard if non-list fields still exceed max_chars.
    if len(_serialize_envelope(env)) > max_chars:
        env = MCPEnvelope(
            ok=True,
            data={"note": "response truncated to budget"},
            truncated=True,
            summary=clean_summary[:200],
            query=clean_query,
        )
    return env.model_dump(mode="json")


def make_error(
    code: MCPErrorCode,
    message: str,
    *,
    query: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a redacted error MCPEnvelope dict."""
    env = MCPEnvelope(
        ok=False,
        summary=redact_text(message)[:200],
        query=redact_secrets(query or {}),
        error=MCPError(code=code, message=redact_text(message)),
    )
    return env.model_dump(mode="json")
