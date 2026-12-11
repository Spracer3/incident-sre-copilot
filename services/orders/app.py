"""Orders FastAPI service: reserves inventory, charges payment, writes order to Postgres."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import psycopg_pool
from fastapi import FastAPI, HTTPException, Request

from common.config import get_settings
from common.contracts import CheckoutRequest, CheckoutResponse, ServiceName
from common.service_base import create_service_app

settings = get_settings()


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    pool = psycopg_pool.AsyncConnectionPool(
        conninfo=settings.database_url,
        min_size=1,
        max_size=settings.db_pool_size,
        open=False,
        timeout=1.5,
    )
    await pool.open()
    app.state.db_pool = pool
    # Orders -> inventory and orders -> payment timeouts are 2 s per CONTRACTS.md section 3.
    async with (
        httpx.AsyncClient(base_url=settings.inventory_url, timeout=2.0) as inv_client,
        httpx.AsyncClient(base_url=settings.payment_url, timeout=2.0) as pay_client,
    ):
        app.state.inventory_http = inv_client
        app.state.payment_http = pay_client
        try:
            yield
        finally:
            await pool.close()


app, log, _boot_id = create_service_app(
    ServiceName.ORDERS,
    startup_config={
        "db_pool_size": settings.db_pool_size,
        "inventory_timeout_s": 2.0,
        "payment_timeout_s": 2.0,
    },
    lifespan_hook=_lifespan,
)


@app.post("/orders", response_model=CheckoutResponse)
async def create_order(payload: CheckoutRequest, request: Request) -> CheckoutResponse:
    trace_id = getattr(request.state, "trace_id", "")
    headers = {"x-trace-id": trace_id} if trace_id else {}
    order_id = f"ord-{uuid.uuid4().hex[:12]}"
    total_items = sum(item.qty for item in payload.items)

    # 1. Reserve inventory
    try:
        inv_resp = await request.app.state.inventory_http.post(
            "/reserve",
            json={"order_id": order_id, "items": [i.model_dump() for i in payload.items]},
            headers=headers,
        )
    except httpx.TimeoutException as exc:
        log.error("inventory request failed", route="/orders", status=504, trace_id=trace_id)
        raise HTTPException(status_code=504, detail="inventory_timeout") from exc
    except httpx.HTTPError as exc:
        log.error(
            "inventory request failed",
            route="/orders",
            status=502,
            trace_id=trace_id,
            extra={"exc_type": type(exc).__name__},
        )
        raise HTTPException(status_code=502, detail="inventory_failed") from exc

    if inv_resp.status_code >= 400:
        status = inv_resp.status_code if inv_resp.status_code in (404, 409) else 502
        log.error(
            "inventory request failed",
            route="/orders",
            status=status,
            trace_id=trace_id,
            extra={"upstream_status": inv_resp.status_code},
        )
        raise HTTPException(status_code=status, detail="inventory_failed")

    # 2. Charge payment
    try:
        pay_resp = await request.app.state.payment_http.post(
            "/charge",
            json={
                "order_id": order_id,
                "user_id": payload.user_id,
                "amount_cents": total_items * 1500,
            },
            headers=headers,
        )
    except httpx.TimeoutException as exc:
        log.error("payment request failed", route="/orders", status=504, trace_id=trace_id)
        raise HTTPException(status_code=504, detail="payment_timeout") from exc
    except httpx.HTTPError as exc:
        log.error(
            "payment request failed",
            route="/orders",
            status=502,
            trace_id=trace_id,
            extra={"exc_type": type(exc).__name__},
        )
        raise HTTPException(status_code=502, detail="payment_failed") from exc

    if pay_resp.status_code >= 400:
        log.error(
            "payment request failed",
            route="/orders",
            status=502,
            trace_id=trace_id,
            extra={"upstream_status": pay_resp.status_code},
        )
        raise HTTPException(status_code=502, detail="payment_failed")

    # 3. Persist order in Postgres
    try:
        async with request.app.state.db_pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO orders (order_id, user_id, status, total_items) "
                    "VALUES (%s, %s, %s, %s)",
                    (order_id, payload.user_id, "confirmed", total_items),
                )
            await conn.commit()
    except psycopg_pool.PoolTimeout as exc:
        log.error(
            "timeout waiting for database connection",
            route="/orders",
            status=503,
            trace_id=trace_id,
        )
        raise HTTPException(status_code=503, detail="db_pool_timeout") from exc

    return CheckoutResponse(order_id=order_id, status="confirmed")
