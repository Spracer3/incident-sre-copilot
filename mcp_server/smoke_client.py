"""Manual MCP client smoke script calling all 9 tools over stdio."""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


def _parse_tool_text(res: Any) -> dict[str, Any]:
    for block in getattr(res, "content", []):
        txt = getattr(block, "text", None)
        if txt:
            return json.loads(txt)
    return {}


async def _run() -> None:
    server_params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mcp_server.server", "--transport", "stdio"],
    )
    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            print("Registered tools:", [t.name for t in tools.tools])

            overview = _parse_tool_text(
                await session.call_tool("service_overview", {"time_range": {"last": "15m"}})
            )
            print("\n[1] service_overview:", json.dumps(overview, indent=2))

            logs = _parse_tool_text(
                await session.call_tool("query_logs", {"time_range": {"last": "15m"}, "limit": 5})
            )
            print("\n[2] query_logs:", json.dumps(logs, indent=2))

            metrics = _parse_tool_text(
                await session.call_tool(
                    "query_metrics",
                    {
                        "promql": "sum by (service) (rate(app_requests_total[1m]))",
                        "time_range": {"last": "15m"},
                    },
                )
            )
            print("\n[3] query_metrics:", json.dumps(metrics, indent=2))

            slow = _parse_tool_text(
                await session.call_tool(
                    "find_slow_traces",
                    {"min_duration_ms": 10.0, "time_range": {"last": "15m"}, "limit": 3},
                )
            )
            print("\n[4] find_slow_traces:", json.dumps(slow, indent=2))

            trace_id = None
            traces_list = (slow.get("data") or {}).get("traces") or []
            if traces_list:
                trace_id = traces_list[0].get("trace_id")
            if trace_id:
                tr = _parse_tool_text(await session.call_tool("get_trace", {"trace_id": trace_id}))
                print("\n[5] get_trace:", json.dumps(tr, indent=2))
            else:
                print("\n[5] get_trace: skipped (no traces found in last 15m)")

            commits = _parse_tool_text(
                await session.call_tool("recent_commits", {"since": "7d", "limit": 5})
            )
            print("\n[6] recent_commits:", json.dumps(commits, indent=2))

            commit_list = (commits.get("data") or {}).get("commits") or []
            if commit_list:
                sha = commit_list[0]["sha"]
                diff = _parse_tool_text(await session.call_tool("commit_diff", {"sha": sha}))
                print("\n[7] commit_diff:", json.dumps(diff, indent=2))
            else:
                print("\n[7] commit_diff: skipped (no commits found)")

            deploys = _parse_tool_text(await session.call_tool("list_deploys", {"since": "24h"}))
            print("\n[8] list_deploys:", json.dumps(deploys, indent=2))

            past = _parse_tool_text(
                await session.call_tool(
                    "search_past_incidents", {"text": "payment timeout", "k": 3}
                )
            )
            print("\n[9] search_past_incidents:", json.dumps(past, indent=2))


if __name__ == "__main__":
    asyncio.run(_run())
