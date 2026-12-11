"""Gateway FastAPI service: public POST /checkout entrypoint."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException, Request

from common.config import get_settings
from common.contracts import CheckoutRequest, CheckoutResponse, ServiceName
from common.service_base import create_service_app

settings = get_settings()


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Gateway -> orders timeout is 8 s per CONTRACTS.md section 3.
    async with httpx.AsyncClient(base_url=settings.orders_url, timeout=8.0) as client:
        app.state.http = client
        yield


app, log, _boot_id = create_service_app(
    ServiceName.GATEWAY,
    startup_config={"orders_url": settings.orders_url, "orders_timeout_s": 8.0},
    lifespan_hook=_lifespan,
)


@app.post("/checkout", response_model=CheckoutResponse)
async def checkout(payload: CheckoutRequest, request: Request) -> CheckoutResponse:
    trace_id = getattr(request.state, "trace_id", "")
    headers = {"x-trace-id": trace_id} if trace_id else {}
    try:
        resp = await request.app.state.http.post(
            "/orders",
            json=payload.model_dump(),
            headers=headers,
        )
    except httpx.TimeoutException as exc:
        log.error(
            "orders request timed out",
            route="/checkout",
            status=504,
            trace_id=trace_id,
        )
        raise HTTPException(status_code=504, detail="orders_timeout") from exc
    except httpx.HTTPError as exc:
        log.error(
            "orders request failed",
            route="/checkout",
            status=502,
            trace_id=trace_id,
            extra={"exc_type": type(exc).__name__},
        )
        raise HTTPException(status_code=502, detail="orders_unreachable") from exc

    if resp.status_code >= 400:
        err_code = "orders_error"
        try:
            body = resp.json()
            if isinstance(body, dict) and isinstance(body.get("error"), str):
                err_code = body["error"]
        except ValueError:
            pass
        status = resp.status_code if resp.status_code in (400, 404, 409, 503, 504) else 502
        log.error(
            "orders returned error",
            route="/checkout",
            status=status,
            trace_id=trace_id,
            extra={"upstream_status": resp.status_code, "error": err_code},
        )
        raise HTTPException(status_code=status, detail=err_code)

    return CheckoutResponse(**resp.json())
