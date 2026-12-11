"""Starlette middleware reading /chaos/state.json to apply active fault behavior."""

from __future__ import annotations

import asyncio
import json
import os
import random
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from common.contracts import ServiceName

_STATE_PATH = Path(os.environ.get("CHAOS_STATE_PATH", "/chaos/state.json"))
_CACHE_TTL_S = 0.5

_cached_state: dict[str, Any] = {"fault_id": "none", "active": False, "params": {}}
_cached_at: float = 0.0
_cached_mtime_ns: int = -1

# Module-level retention list for memory_leak; pages are touched so OS RSS climbs.
_LEAK_BUFFER: list[bytearray] = []


def _read_state() -> dict[str, Any]:
    global _cached_state, _cached_at, _cached_mtime_ns
    now = time.monotonic()
    if now - _cached_at < _CACHE_TTL_S:
        return _cached_state

    _cached_at = now
    try:
        st = _STATE_PATH.stat()
        if st.st_mtime_ns != _cached_mtime_ns:
            _cached_mtime_ns = st.st_mtime_ns
            data = json.loads(_STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _cached_state = data
    except (OSError, json.JSONDecodeError):
        _cached_state = {"fault_id": "none", "active": False, "params": {}}
    return _cached_state


def attach_chaos_middleware(app: FastAPI, service: ServiceName) -> None:
    """Attach HTTP fault hook inside request logging so symptoms appear in service logs."""

    @app.middleware("http")
    async def _runtime_hook(request: Request, call_next: Any) -> Any:
        state = _read_state()
        if not state.get("active"):
            if _LEAK_BUFFER:
                _LEAK_BUFFER.clear()
            return await call_next(request)

        fault_id = state.get("fault_id")
        params = state.get("params") or {}
        path = request.url.path

        if fault_id == "slow_dependency" and service == ServiceName.PAYMENT and path == "/charge":
            delay_s = float(params.get("latency_ms", 3000)) / 1000.0
            await asyncio.sleep(delay_s)

        elif fault_id == "error_spike" and service == ServiceName.INVENTORY and path == "/reserve":
            error_rate = float(params.get("error_rate", 0.30))
            if random.random() < error_rate:
                return JSONResponse(status_code=500, content={"error": "inventory_unavailable"})

        elif fault_id == "memory_leak" and service == ServiceName.ORDERS and path == "/orders":
            leak_bytes = int(params.get("leak_bytes", 1048576))
            chunk = bytearray(leak_bytes)
            # Touch one byte per 4 KB page so Linux allocates physical RSS pages.
            for idx in range(0, leak_bytes, 4096):
                chunk[idx] = 1
            _LEAK_BUFFER.append(chunk)

        return await call_next(request)
