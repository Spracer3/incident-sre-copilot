"""Read-only MCP stdio client wrapper recording ToolCallRecord telemetry."""

from __future__ import annotations

import json
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Protocol

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ALLOWED_TOOLS: frozenset[str] = frozenset(
    {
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
)


class MCPToolExecutor(Protocol):
    """Abstraction allowing real stdio MCP execution or deterministic unit-test mocks."""

    @asynccontextmanager
    def session(self) -> AsyncIterator[MCPToolExecutor]: ...

    async def call_tool(
        self, tool_name: str, args: dict[str, Any]
    ) -> tuple[dict[str, Any], int, int]:
        """Execute allowlisted read-only tool and return (payload, latency_ms, response_chars)."""
        ...


class StdioMCPExecutor:
    """Runs mcp_server.server over stdio for the duration of an investigation run."""

    def __init__(self, python_executable: str | None = None) -> None:
        self._python = python_executable or sys.executable
        self._session: ClientSession | None = None

    @asynccontextmanager
    async def session(self) -> AsyncIterator[StdioMCPExecutor]:
        params = StdioServerParameters(
            command=self._python,
            args=["-m", "mcp_server.server", "--transport", "stdio"],
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                self._session = session
                try:
                    yield self
                finally:
                    self._session = None

    async def call_tool(
        self, tool_name: str, args: dict[str, Any]
    ) -> tuple[dict[str, Any], int, int]:
        if tool_name not in ALLOWED_TOOLS:
            raise ValueError(f"Tool {tool_name!r} is not in the read-only allowlist")
        if self._session is None:
            raise RuntimeError("StdioMCPExecutor.session() is not active")

        t0 = time.monotonic()
        res = await self._session.call_tool(tool_name, args)
        latency_ms = max(0, int(round((time.monotonic() - t0) * 1000)))

        raw_text = ""
        for block in getattr(res, "content", []):
            txt = getattr(block, "text", None)
            if txt:
                raw_text = txt
                break

        response_chars = len(raw_text)
        try:
            payload = json.loads(raw_text) if raw_text else {}
        except json.JSONDecodeError:
            payload = {"ok": False, "raw": raw_text}
        return payload, latency_ms, response_chars
