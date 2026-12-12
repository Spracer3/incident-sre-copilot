"""Shared FastAPI app factory: /healthz, request logging, error format, startup log."""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from common.contracts import ErrorResponse, HealthResponse, ServiceName
from common.logging import ServiceLogger
from common.telemetry import current_trace_ids, init_telemetry, record_request


def create_service_app(
    service: ServiceName,
    *,
    startup_config: dict[str, Any] | None = None,
    lifespan_hook: Callable[[FastAPI], AsyncIterator[None]] | None = None,
) -> tuple[FastAPI, ServiceLogger, str]:
    """Create a FastAPI service with contract /healthz, error envelope, and JSON request logs."""
    boot_id = str(uuid.uuid4())
    log = ServiceLogger(service=service, boot_id=boot_id)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        log.info("service starting", extra=startup_config or {})
        try:
            if lifespan_hook is not None:
                async with lifespan_hook(app):
                    yield
            else:
                yield
        finally:
            log.info("service stopping")
            telemetry.shutdown()

    app = FastAPI(title=f"store-{service.value}", lifespan=lifespan)
    telemetry = init_telemetry(service=service, boot_id=boot_id, app=app)

    # Register runtime hooks before request logging so logging and OTel wrap hook behavior.
    try:
        from chaos.middleware import attach_chaos_middleware

        attach_chaos_middleware(app, service)
    except ImportError:
        pass

    @app.middleware("http")
    async def _request_logging_middleware(request: Request, call_next: Any) -> Any:
        otel_trace_id, otel_span_id = current_trace_ids()
        trace_id = otel_trace_id or request.headers.get("x-trace-id") or uuid.uuid4().hex
        span_id = otel_span_id or uuid.uuid4().hex[:16]
        request.state.trace_id = trace_id
        request.state.span_id = span_id
        t0 = time.monotonic()
        response = await call_next(request)
        elapsed_s = time.monotonic() - t0
        duration_ms = round(elapsed_s * 1000, 2)
        response.headers["x-trace-id"] = trace_id
        if request.url.path != "/healthz":
            error_type = getattr(request.state, "error_type", None)
            record_request(
                service,
                request.url.path,
                response.status_code,
                elapsed_s,
                error_type=error_type,
            )
            level = "ERROR" if response.status_code >= 500 else "INFO"
            log.log(
                level,
                "request completed",
                route=request.url.path,
                status=response.status_code,
                trace_id=trace_id,
                span_id=span_id,
                extra={"method": request.method, "duration_ms": duration_ms},
            )
        return response

    @app.exception_handler(HTTPException)
    async def _http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
        code = exc.detail if isinstance(exc.detail, str) else "http_error"
        request.state.error_type = code
        return JSONResponse(
            status_code=exc.status_code,
            content=ErrorResponse(error=code).model_dump(),
        )

    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        request.state.error_type = type(exc).__name__
        log.error(
            "unhandled exception",
            route=request.url.path,
            status=500,
            trace_id=getattr(request.state, "trace_id", ""),
            span_id=getattr(request.state, "span_id", ""),
            extra={"exc_type": type(exc).__name__},
        )
        return JSONResponse(
            status_code=500,
            content=ErrorResponse(error="internal_error").model_dump(),
        )

    @app.get("/healthz", response_model=HealthResponse)
    async def healthz() -> HealthResponse:
        return HealthResponse(status="ok", service=service, boot_id=boot_id)

    return app, log, boot_id
