"""Payment FastAPI service: records payment and looks it up by order_id."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import psycopg_pool
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from common.config import get_settings
from common.contracts import ServiceName
from common.service_base import create_service_app
from common.telemetry import db_span, record_db_pool

settings = get_settings()


class ChargeRequest(BaseModel):
    order_id: str
    user_id: str
    amount_cents: int = Field(ge=1)


class ChargeResponse(BaseModel):
    payment_id: str
    order_id: str
    status: str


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
    record_db_pool(ServiceName.PAYMENT, 0, 10)
    try:
        yield
    finally:
        await pool.close()


app, log, _boot_id = create_service_app(
    ServiceName.PAYMENT,
    startup_config={"db_pool_size": 10},
    lifespan_hook=_lifespan,
)


@app.post("/charge", response_model=ChargeResponse)
async def charge(payload: ChargeRequest, request: Request) -> ChargeResponse:
    payment_id = f"pay-{uuid.uuid4().hex[:12]}"
    async with request.app.state.db_pool.connection() as conn:
        async with conn.cursor() as cur:
            async with db_span(
                ServiceName.PAYMENT,
                "insert_payment",
                "INSERT INTO payments (payment_id, order_id, user_id, amount_cents, status) "
                "VALUES (?, ?, ?, ?, ?)",
            ):
                await cur.execute(
                    "INSERT INTO payments (payment_id, order_id, user_id, amount_cents, status) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (
                        payment_id,
                        payload.order_id,
                        payload.user_id,
                        payload.amount_cents,
                        "charged",
                    ),
                )
            # Lookup by order_id per PRD section 7.
            async with db_span(
                ServiceName.PAYMENT,
                "lookup_payment_by_order",
                "SELECT payment_id, status FROM payments WHERE order_id = ?",
            ):
                await cur.execute(
                    "SELECT payment_id, status FROM payments WHERE LOWER(order_id) = LOWER(%s) ORDER BY created_at DESC LIMIT 1",
                    (payload.order_id,),
                )
                row = await cur.fetchone()
        await conn.commit()

    if row is None:
        raise HTTPException(status_code=500, detail="payment_lookup_failed")

    return ChargeResponse(payment_id=row[0], order_id=payload.order_id, status=row[1])
