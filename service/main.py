# Сервіс — це наш control plane. LiteLLM тільки ходить у модель, а рішення
# (яку модель брати, коли ретраїти, скільки коштує) робимо тут.
# MODEL=mock — дефолт, грошей не треба. MODEL=gpt-5-mini або claude-haiku + ключ у gateway/.env — реальна модель.

import json
import logging
import os
import time
import uuid
from pydantic import BaseModel, Field
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal

import httpx
from fastapi import FastAPI, Header, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from router import route, BudgetMode

from logger import log_event
import db as db
from pricing import calc_cost
from budget import BudgetPolicy, BudgetDecision


# ---------------------------------------------------------------------------
# config — налаштування беремо з оточення (задаються в docker-compose.yml)
# ---------------------------------------------------------------------------
GATEWAY = os.getenv("GATEWAY_URL", "http://gateway:4000")
DB_CONN = os.getenv("DB_CONN", "host=postgres dbname=llmops user=llmops password=llmops")
DEFAULT_MODEL = os.getenv("MODEL", "mock")
SUPPORT_ASSISTANT_PROMPT_NAME = os.getenv("SUPPORT_ASSISTANT_PROMPT_NAME", "support-system")

CHEAP_MODEL_DEFAULT = "mock-mini"
DAILY_BUDGET_USD = 5.0
BUDGET_SOFT_RATIO = 0.8
BUDGET_HARD_RATIO = 1.0
FALLBACK_BUDGET_ANSWER = 'Ліміт досягнуто. Спробуйте пізніше.'
# ---------------------------------------------------------------------------
# app + lifespan — спільні ресурси на весь сервіс
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.http = httpx.AsyncClient(timeout=60.0)
    app.state.db = AsyncConnectionPool(
        DB_CONN, min_size=1, max_size=10, open=False, kwargs={"row_factory": dict_row}
    )
    app.state.budget = BudgetPolicy(app.state.db, budget_usd=DAILY_BUDGET_USD,
                                soft=BUDGET_SOFT_RATIO, hard=BUDGET_HARD_RATIO)
    await app.state.db.open()
    yield
    await app.state.db.close()
    await app.state.http.aclose()


app = FastAPI(title="Helpdesk LLM service", version="0.1.0", lifespan=lifespan)


# ---------------------------------------------------------------------------
# exception handlers — одне місце, де помилки БД перетворюються на HTTP-відповідь
# ---------------------------------------------------------------------------
@app.exception_handler(psycopg.OperationalError)  # БД недоступна, обрив, PoolTimeout
async def db_unavailable_handler(request: Request, exc: psycopg.OperationalError):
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
    log_event(
        "db_error",
        request_id=getattr(request.state, "request_id", None),
        path=request.url.path,
        kind="query",
        error=repr(exc),
    )
    return JSONResponse(status_code=500, content={"detail": "database error"})


# ---------------------------------------------------------------------------
# schemas — контракт API (видно у /docs)
# ---------------------------------------------------------------------------
class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)


class ChatOut(BaseModel):
    request_id: uuid.UUID
    content: str
    tool: str | None = None
    latency_ms: int | None = None
    prompt_version: str | None = None


class PromptOut(BaseModel):
    name: str
    version: str
    active: bool


# ---------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------
@app.post("/chat", response_model=ChatOut)
async def chat(body: ChatIn, request: Request, response: Response) -> ChatOut:
    request_id = uuid.uuid4()
    request.state.request_id = request_id
    response.headers["X-Request-ID"] = str(request_id)
    started_at = time.perf_counter()

   # budget decision
    try:
        budget = await app.state.budget.decide()
        log_event("budget_check", request_id=request_id, budget_mode=budget.mode,
                  spent_usd=budget.spent_usd, budget_reason=budget.reason)
    except Exception as e:
        log_event("budget_check_failed", request_id=request_id, error=repr(e))
        budget = BudgetDecision(BudgetMode.NORMAL, 0.0, DAILY_BUDGET_USD, 0.0, "budget check failed")

    if budget.mode is BudgetMode.HARD_STOP:
        latency_ms = int((time.perf_counter() - started_at) * 1000)
        log_event("budget_hard_stop", request_id=request_id, model=None,
                        spent_usd=budget.spent_usd, budget_mode=budget.mode,
                        budget_reason=budget.reason)

        async with app.state.db.connection() as conn: 
            await db.log_request(
                conn, request_id, model=None, prompt_version=None,
                latency_ms=latency_ms, prompt_tokens=0, completion_tokens=0, 
                cost_usd=Decimal("0"), http_status=200, route_reason="budget_hard_stop",
                budget_mode=budget.mode, budget_reason=budget.reason,
            )
        return ChatOut(request_id=request_id, content=FALLBACK_BUDGET_ANSWER, tool=None,
                       latency_ms=latency_ms, prompt_version=None)

    
    route_decision = route(body.message, budget_mode=budget.mode, default_model=DEFAULT_MODEL)

    async with app.state.db.connection() as conn: 
        prompt = await db.get_active_prompt(conn, SUPPORT_ASSISTANT_PROMPT_NAME)

    prompt_version = prompt["version"]
    system_prompt = prompt["body"]
    
    # guardrails (W4): тут перевірити вхід на PII / інʼєкції. поки нічого.
    # TODO(student, W4)

    # cache (W3): перед викликом глянути в Redis — раптом вже відповідали
    # TODO(student, W3)

    # fallback (W4): якщо тут 429/5xx — піти на іншого провайдера. поки один виклик.
    # TODO(student, W4)

    payload = {
        "model": route_decision.model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": body.message},
        ],
    }

    answer = ""
    tool_call = None
    error = None
    error_type = None
    finish_reason = None
    resolved_model = None
    prompt_tokens = 0
    completion_tokens = 0
    http_status = 0  # 0 = відповіді не було
    try:
        response = await app.state.http.post(
            f"{GATEWAY}/v1/chat/completions",
            json=payload,
            headers={"X-Request-ID": str(request_id)},  # наскрізний ID до gateway
        )
        http_status = response.status_code
        data = response.json()

        message = data["choices"][0].get("message")
        finish_reason = data["choices"][0].get("finish_reason")
        answer = message.get("content") or ""
        resolved_model = data.get("model")

        # tools + HITL (W3/W4): якщо модель попросила інструмент — виконати;
        # перед незворотною дією (створити тікет) спитати людину. поки лише читаємо назву.
        # TODO(student, W3/W4)
        tools = message.get("tool_calls")
        if isinstance(tools, list) and tools and isinstance(tools[0], dict):
            tool_call = (tools[0].get("function") or {}).get("name")

        usage = data["usage"]
        prompt_tokens = int(usage["prompt_tokens"])
        completion_tokens = int(usage["completion_tokens"])
    except Exception as e:
        # мережа/gateway недоступні або відповідь не розпарсилась (status лишиться 0/5xx).
        # TODO(student, W4): тут краще graceful degradation
        error = repr(e)
        log_event('llm_request_error', request_id=request_id, error=error)
        answer = "Сервіс тимчасово недоступний."

    latency_ms = int((time.perf_counter() - started_at) * 1000)

    cost_usd = calc_cost(route_decision.model, prompt_tokens, completion_tokens)

    # лог кожного запиту: stdout (JSON) + рядок у requests — з цього живе observability (W1) і cost (W2)
    log_event(
        "llm_request",
        request_id=request_id,
        model=route_decision.model,
        resolved_model=resolved_model, #TO DO: change field names `model` and `resolved_model`
        tier=route_decision.tier.value,
        route_reason=route_decision.reason,
        intent=route_decision.intent,
        prompt_version=prompt_version,
        finish_reason=finish_reason,
        status=http_status,
        latency_ms=latency_ms,
        cost_usd=cost_usd,
        budget_mode=budget.mode,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        error_type=error_type,
        error=error,
    )
    async with app.state.db.connection() as conn:
        await db.log_request(
            conn, request_id,
            model=route_decision.model, 
            prompt_version=prompt_version,
            latency_ms=latency_ms, 
            finish_reason=finish_reason,
            prompt_tokens=prompt_tokens, 
            completion_tokens=completion_tokens,
            cost_usd=cost_usd, 
            http_status=http_status,
            tier=route_decision.tier.value, 
            route_reason=route_decision.reason,
            intent=route_decision.intent, 
            resolved_model=resolved_model,
            budget_mode=budget.mode,
            budget_reason=budget.reason,
        )
    return ChatOut(
        request_id=request_id,
        content=answer,
        tool=tool_call,
        latency_ms=latency_ms,
        prompt_version=prompt_version,
    )


@app.get("/health")  # ліфнес, не для консолі
async def health():
    return {"status": "ok"}


@app.get("/observability")  # W5: { p95_ms, requests, cache_hit_pct, error_rate_pct, fallback_events }
async def observability():
    return {"todo": "aggregate from requests table"}


@app.get("/cost") # W2/W5: { today_usd, budget_usd }
async def cost():
    async with app.state.db.connection() as conn:
        today = await db.get_cost_usd_today(conn)
    return {"today_usd": round(float(today), 4), "budget_usd": DAILY_BUDGET_USD}


@app.get("/prompts", response_model=list[PromptOut])  # W1/W2: [ { name, version, active } ]
async def list_prompts():
    async with app.state.db.connection() as conn:
        return await db.get_prompts(conn)


@app.post("/prompts/{version}/activate")
async def activate_prompt(
    version: str,
    x_actor: str | None = Header(default=None),
):
    async with app.state.db.connection() as conn:
        result = await db.promote_prompt(
            conn, SUPPORT_ASSISTANT_PROMPT_NAME, version, x_actor
        )

    if result["status"] == "not_found":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Prompt version '{version}' not found",
        )

    if result["status"] == "activated":
        log_event(
            "prompt_activated",
            name=SUPPORT_ASSISTANT_PROMPT_NAME,
            from_version=result["from_version"],
            to_version=version,
            actor=x_actor,
        )

    return {"name": SUPPORT_ASSISTANT_PROMPT_NAME, "version": version, **result}


@app.get("/providers")  # W5: { providers: [ { name, status } ] }
async def providers():
    return {"todo": "provider health"}


@app.get("/approvals")  # W4: { pending: [ { id, action } ] }
async def approvals():
    return {"todo": "pending HITL approvals"}