"""Inventory FastAPI service: checks and decrements SKU stock."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import psycopg_pool
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

from common.config import get_settings
from common.contracts import CheckoutItem, ServiceName
from common.service_base import create_service_app
from common.telemetry import db_span, record_db_pool

settings = get_settings()


class ReserveRequest(BaseModel):
    order_id: str
    items: list[CheckoutItem]


class ReserveResponse(BaseModel):
    order_id: str
    reserved: bool


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    pool = psycopg_pool.AsyncConnectionPool(
        conninfo=settings.database_url,
        min_size=1,
        max_size=10,
        open=False,
        timeout=2.0,
    )
    await pool.open()
    app.state.db_pool = pool
    record_db_pool(ServiceName.INVENTORY, 0, 10)
    try:
        yield
    finally:
        await pool.close()


app, log, _boot_id = create_service_app(
    ServiceName.INVENTORY,
    startup_config={"db_pool_size": 10},
    lifespan_hook=_lifespan,
)


@app.post("/reserve", response_model=ReserveResponse)
async def reserve(payload: ReserveRequest, request: Request) -> ReserveResponse:
    async with request.app.state.db_pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cur:
                for item in payload.items:
                    async with db_span(
                        ServiceName.INVENTORY,
                        "reserve_sku",
                        "UPDATE inventory SET stock = stock - ? WHERE sku = ? AND stock >= ?",
                    ):
                        await cur.execute(
                            "UPDATE inventory SET stock = stock - %s, updated_at = NOW() "
                            "WHERE sku = %s AND stock >= %s RETURNING stock",
                            (item.qty, item.sku, item.qty),
                        )
                        updated = await cur.fetchone()
                    if updated is None:
                        await cur.execute(
                            "SELECT stock FROM inventory WHERE sku = %s", (item.sku,)
                        )
                        exists = await cur.fetchone()
                        if exists is None:
                            raise HTTPException(status_code=404, detail="sku_not_found")
                        raise HTTPException(status_code=409, detail="insufficient_stock")

    return ReserveResponse(order_id=payload.order_id, reserved=True)
