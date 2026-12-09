# The service is the control plane: LiteLLM only calls the model, while the decisions
# (which model to use, when to retry, what it costs) are made here.
# MODEL=mock is the default and costs nothing; a real model (e.g. MODEL=gemini-3.8-flash)
# needs its provider key in gateway/.env.
import time
from contextlib import asynccontextmanager

import httpx
import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from redis.asyncio import Redis

from app.api import chat, operator, system
from app.config import (APP_VERSION, BUDGET_HARD_RATIO, BUDGET_SOFT_RATIO, DAILY_BUDGET_USD,
                        DB_CONN, GATEWAY_API_KEY, REDIS_URL)
from app.llm.budget import BudgetPolicy
from app.observability.logger import log_event
from app.observability.metrics import observe_http
from app.observability.stats import incr_failure

# ---------------------------------------------------------------------------
# app + lifespan: resources shared by the whole service
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.http = httpx.AsyncClient(
        timeout=60.0, 
        headers={"Authorization": f"Bearer {GATEWAY_API_KEY}"}
    )
    app.state.db = AsyncConnectionPool(
        DB_CONN, min_size=1, max_size=10, open=False, kwargs={"row_factory": dict_row}
    )
    app.state.budget = BudgetPolicy(
        app.state.db, budget_usd=DAILY_BUDGET_USD,
        soft=BUDGET_SOFT_RATIO, hard=BUDGET_HARD_RATIO
    )
    app.state.redis = Redis.from_url(REDIS_URL, decode_responses=True)
    await app.state.db.open()

    try:
        await app.state.redis.ping()
        log_event("redis_connected")
    except Exception as e:
        log_event("redis_unavailable", error=repr(e))

    yield
    await app.state.redis.aclose()
    await app.state.db.close()
    await app.state.http.aclose()

app = FastAPI(title="Helpdesk LLM service", version=APP_VERSION, lifespan=lifespan)

# ---------------------------------------------------------------------------
# metrics middleware (W6) — рахує кожен HTTP-запит для GET /metrics
# ---------------------------------------------------------------------------
@app.middleware("http")
async def prometheus_middleware(request: Request, call_next):
    if request.url.path == "/metrics":   # скрейпи Prometheus не рахуємо як трафік
        return await call_next(request)
    started = time.perf_counter()
    status_code = 500                    # якщо виняток пролетить наскрізь — це 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        # FastAPI кладе знайдений роут у scope → беремо шаблон шляху, а не сирий URL
        matched_route = request.scope.get("route")
        observe_http(request.method, getattr(matched_route, "path", "unmatched"),
                     status_code, time.perf_counter() - started)

# ---------------------------------------------------------------------------
# exception handlers — одне місце, де помилки БД перетворюються на HTTP-відповідь
# ---------------------------------------------------------------------------
@app.exception_handler(psycopg.OperationalError)  # БД недоступна, обрив, PoolTimeout
async def db_unavailable_handler(request: Request, exc: psycopg.OperationalError):
    await incr_failure(request.app.state.redis, "db_error")
    log_event(
        "db_error",
        request_id=getattr(request.state, "request_id", None),
        path=request.url.path,
        kind="unavailable",
        error=repr(exc),
    )
    return JSONResponse(status_code=503, content={"detail": "database unavailable"})

@app.exception_handler(psycopg.Error)  # помилка в запиті чи схемі — це баг
async def db_error_handler(request: Request, exc: psycopg.Error):
    await incr_failure(request.app.state.redis, "db_error")
    log_event(
        "db_error",
        request_id=getattr(request.state, "request_id", None),
        path=request.url.path,
        kind="query",
        error=repr(exc),
    )
    return JSONResponse(status_code=500, content={"detail": "database error"})

# ---------------------------------------------------------------------------
# routers
# ---------------------------------------------------------------------------
app.include_router(chat.router)       # public: the chat UI
app.include_router(operator.router)   # operator console: prompts, approvals, cost, observability
app.include_router(system.router)     # health and Prometheus metrics
