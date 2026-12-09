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
from redis.asyncio import Redis

import httpx
from fastapi import FastAPI, Header, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

import db as db
from router import route, BudgetMode, classify, Tier, provider_names
from logger import log_event
from pricing import calc_cost
from budget import BudgetPolicy, BudgetDecision
from cache import cache_key, cache_get, cache_set, cache_count
from stats import incr_fallback, count_fallback, get_stats, incr_failure, get_failures
from tools import run_tool, action_key, fill_missing_args, validate_args, TOOLS, ToolStatus
from guardrails import mask_pii, detect_injection, is_garbage, INJECTION_GUARD, INJECTION_REFUSAL
import approvals
from gateway import call_gateway, CallResult
import breaker
from metrics import CONTENT_TYPE_LATEST, observe_http, render_metrics

# ---------------------------------------------------------------------------
# config — налаштування беремо з оточення (задаються в docker-compose.yml)
# ---------------------------------------------------------------------------
GATEWAY_API_KEY = os.environ["GATEWAY_API_KEY"] # no key - service won't start
GATEWAY_URL = os.getenv("GATEWAY_URL", "http://gateway:4000")
REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")

DB_CONN = os.getenv("DB_CONN", "host=postgres dbname=llmops user=llmops password=llmops")
DEFAULT_MODEL = os.getenv("MODEL", "mock")
SUPPORT_ASSISTANT_PROMPT_NAME = os.getenv("SUPPORT_ASSISTANT_PROMPT_NAME", "support-system")
HANDOFF_ANSWER = "Передаю ваше звернення оператору, з вами зв'яжуться найближчим часом."
GARBAGE_ANSWER = ("Не вдалося сформувати змістовну відповідь на ваше питання. "
                  "Переформулюйте його, будь ласка, або попросіть з'єднати з оператором.")


CHEAP_MODEL_DEFAULT = "mock-mini"
DAILY_BUDGET_USD = 5.0
BUDGET_SOFT_RATIO = 0.8
BUDGET_HARD_RATIO = 1.0
FALLBACK_BUDGET_ANSWER = 'Ліміт досягнуто. Спробуйте пізніше.'
FALLBACK_GATEWAY_ANSWER = "Вибачте, тимчасові проблеми на нашому боці. Спробуйте, будь ласка, трохи згодом."

CACHE_TTL_S = int(os.getenv("CACHE_TTL_S", str(24 * 3600)))
if CACHE_TTL_S <= 0:
    raise RuntimeError(f"CACHE_TTL_S must be > 0, got {CACHE_TTL_S}")
# ---------------------------------------------------------------------------
# app + lifespan — спільні ресурси на весь сервіс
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


app = FastAPI(title="Helpdesk LLM service", version="0.1.0", lifespan=lifespan)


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
# schemas — контракт API (видно у /docs)
# ---------------------------------------------------------------------------
class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    conversation_id: uuid.UUID | None = None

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

class RejectIn(BaseModel):
    reason: str = Field(min_length=3, max_length=500)

# ---------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------
@app.post("/chat", response_model=ChatOut)
async def chat(body: ChatIn, request: Request, response: Response) -> ChatOut:
    request_id = uuid.uuid4()
    conversation_id = body.conversation_id
    request.state.request_id = request_id
    response.headers["X-Request-ID"] = str(request_id)
    started_at = time.perf_counter()
 
    # guardrails
    message, pii_hits = mask_pii(body.message)
    if pii_hits:
        # policy log: що спрацювало і яким правилом; самі адреси не пишемо
        log_event("policy", request_id=request_id, rule="pii_email",
                  action="mask", count=pii_hits)

    # prompt injection
    injection_rule = detect_injection(message) if INJECTION_GUARD else None
    if injection_rule:
        log_event("policy", request_id=request_id, rule=injection_rule, action="block")
        await incr_failure(app.state.redis, "guardrail_block")
        latency_ms = int((time.perf_counter() - started_at) * 1000)
        async with app.state.db.connection() as conn:
            await db.log_request(
                conn, request_id, conversation_id, model=None, prompt_version=None,
                latency_ms=latency_ms, prompt_tokens=0, completion_tokens=0,
                cost_usd=None, http_status=200,
                route_reason=f"policy:{injection_rule}",
            )
        return ChatOut(request_id=request_id, content=INJECTION_REFUSAL, tool=None,
                       latency_ms=latency_ms, prompt_version=None)


   # budget decision
    try:
        budget = await app.state.budget.decide()
        log_event("budget_check", request_id=request_id, budget_mode=budget.mode,
                  spent_usd=budget.spent_usd, budget_reason=budget.reason)
    except Exception as e:
        log_event("budget_check_failed", request_id=request_id, error=repr(e))
        budget = BudgetDecision(BudgetMode.NORMAL, 0.0, DAILY_BUDGET_USD, 0.0, "budget check failed")

    if budget.mode is BudgetMode.HARD_STOP:
        tier, _, intent = classify(message.lower())
        content = HANDOFF_ANSWER if tier is Tier.ESCALATION else FALLBACK_BUDGET_ANSWER
        latency_ms = int((time.perf_counter() - started_at) * 1000)
        log_event("budget_hard_stop", request_id=request_id, model=None,
                        spent_usd=budget.spent_usd, budget_mode=budget.mode,
                        budget_reason=budget.reason)

        async with app.state.db.connection() as conn: 
            await db.log_request(
                conn, request_id, conversation_id, 
                model=None, prompt_version=None,
                tier=tier.value, intent=intent,
                latency_ms=latency_ms, prompt_tokens=0, completion_tokens=0, 
                cost_usd=None, http_status=200,
                route_reason="budget_hard_stop_handoff" if tier is Tier.ESCALATION else "budget_hard_stop",
                budget_mode=budget.mode, budget_reason=budget.reason,
            )
        return ChatOut(request_id=request_id, content=content, tool=None,
                       latency_ms=latency_ms, prompt_version=None)
    
    route_decision = route(message, budget_mode=budget.mode, default_model=DEFAULT_MODEL)

    async with app.state.db.connection() as conn: 
        prompt = await db.get_active_prompt(conn, SUPPORT_ASSISTANT_PROMPT_NAME)

    prompt_version = prompt["version"]
    system_prompt = prompt["body"]

    # cache (W3): перед викликом моделі шукаємо готову відповідь
    key = cache_key(route_decision.model, system_prompt, message)
    cached_answer = await cache_get(app.state.redis, key)

    if cached_answer is not None:
        # HIT: модель не викликаємо → 0 токенів і 0 вартості
        await cache_count(app.state.redis, "hits")
        latency_ms = int((time.perf_counter() - started_at) * 1000)
        log_event("cache_hit", request_id=request_id, model=route_decision.model,
                  prompt_version=prompt_version, latency_ms=latency_ms)
        async with app.state.db.connection() as conn:
            await db.log_request(
                conn, request_id, conversation_id,
                model=route_decision.model,
                prompt_version=prompt_version,
                latency_ms=latency_ms,
                prompt_tokens=0,
                completion_tokens=0,
                cost_usd=Decimal("0"),
                http_status=200,
                tier=route_decision.tier.value,
                route_reason=route_decision.reason,
                intent=route_decision.intent,
                budget_mode=budget.mode,
                budget_reason=budget.reason,
                cache_status="hit"
            )
        return ChatOut(request_id=request_id, content=cached_answer, tool=None,
                       latency_ms=latency_ms, prompt_version=prompt_version)

    # MISS: далі звичайний виклик моделі
    await cache_count(app.state.redis, "misses")

    # fallback (W4): якщо тут 429/5xx — піти на іншого провайдера. поки один виклик.
    answer = ""
    finish_reason = None
    resolved_model = None
    prompt_tokens = None
    completion_tokens = None
    http_status = 0
    error = None
    error_type = None
    tool_call = None
    tool_args = {}

    chain = route_decision.models

    res = None
    answered_model = None
    for i, model in enumerate(chain):
        if not breaker.allow(model):
            log_event("breaker_skip", request_id=request_id, model=model)
            continue
        if i > 0:
            await incr_fallback(app.state.redis)
        res = await call_gateway(app.state.http, GATEWAY_URL, model,
                                system_prompt, message, request_id)
        if res.ok:
            breaker.record_success(model)
            answered_model = model
            answer, finish_reason = res.answer, res.finish_reason
            resolved_model = res.resolved_model
            prompt_tokens, completion_tokens = res.prompt_tokens, res.completion_tokens
            break

        if res.status == 429:
            await incr_failure(app.state.redis, "provider_429")
        elif res.status >= 500:
            await incr_failure(app.state.redis, "provider_5xx")

        client_error = 400 <= res.status < 500 and res.status != 429
        if not client_error:
            breaker.record_failure(model)
        log_event("llm_attempt_failed", request_id=request_id, model=model,
                attempt=i, status=res.status, error_type=res.error_type)
        if client_error:
            break
    
    if res is None:   # усі моделі ланцюга в стані open — не викликали жодної
        res = CallResult(ok=False, status=503, error_type="circuit_open",
                        error="all routes open")

    http_status = res.status
    if not res.ok:
        http_status = 503 if http_status in (200, 0) else http_status
        error, error_type = res.error, res.error_type
        log_event("llm_request_error", request_id=request_id,
                status=res.status, error_type=error_type, error=error)
        answer = HANDOFF_ANSWER if route_decision.handoff_on_failure else FALLBACK_GATEWAY_ANSWER

    # output guardrail (W5): модель відповіла 200, але відповідь беззмістовна.
    # Відповідь із tool_calls не перевіряємо: там content легітимно може бути порожнім.
    if res.ok and not res.tool_calls and is_garbage(answer):
        error, error_type = "meaningless model output", "garbage_response"
        http_status = 502   # у таблиці requests рахується як помилка → видно в error rate
        await incr_failure(app.state.redis, "garbage_response")
        log_event("llm_garbage_response", request_id=request_id, model=answered_model,
                  answer_len=len(answer or ""), finish_reason=finish_reason)
        answer = HANDOFF_ANSWER if route_decision.handoff_on_failure else GARBAGE_ANSWER

    # tool_call розбираємо ПІСЛЯ try: usage уже збережено, а зламані arguments
    # не перетворюють успішну відповідь моделі на «сервіс недоступний»
    if error is None:
        tool_calls = res.tool_calls
        if isinstance(tool_calls, list) and tool_calls and isinstance(tool_calls[0], dict):
            fn = tool_calls[0].get("function") or {}
            tool_call = fn.get("name")
            try:
                tool_args = json.loads(fn.get("arguments") or "{}")
            except ValueError as e:
                log_event("tool_args_unparsable", request_id=request_id,
                          tool=tool_call, error=repr(e))
                tool_args = None

    # tools → валідуємо, виконуємо, підклеюємо результат
    if error is None and tool_call is not None:
        tool_args = fill_missing_args(tool_call, tool_args, message)
        idem_key = action_key(body.conversation_id or request_id, tool_call, tool_args, message)
        spec = TOOLS.get(tool_call)
        if spec is not None and spec.requires_approval:
            answer += f" ({await add_action_for_approve(spec, tool_args, idem_key, request_id, body.conversation_id)})"
        else:
            outcome = await run_tool(tool_call, tool_args, idem_key=idem_key, redis=app.state.redis)
            log_event("tool_executed", request_id=request_id, tool=tool_call,
                      status=outcome.status.value,
                      arg_keys=sorted(tool_args) if isinstance(tool_args, dict) else None)
            if outcome.text:
                answer += f" ({outcome.text})"

    # кешуємо лише чисту успішну відповідь:
    if error is None and http_status == 200 and tool_call is None \
            and finish_reason == "stop" and answer:
        if answered_model != route_decision.model:
            key = cache_key(answered_model, system_prompt, message)

        await cache_set(app.state.redis, key, answer, CACHE_TTL_S)

    latency_ms = int((time.perf_counter() - started_at) * 1000)
    
    log_model = answered_model or route_decision.model
    cost_usd = calc_cost(log_model, prompt_tokens, completion_tokens)

    log_event(
        "llm_request",
        request_id=request_id,
        model=log_model,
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
            conn, request_id, conversation_id,
            model=log_model, 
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
            cache_status="miss"
        )
    return ChatOut(
        request_id=request_id,
        content=answer,
        tool=tool_call,
        latency_ms=latency_ms,
        prompt_version=prompt_version,
    )


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/metrics", include_in_schema=False)  # W6: текстовий формат Prometheus
async def metrics():
    body = await render_metrics(app.state.redis)
    return Response(content=body, media_type=CONTENT_TYPE_LATEST)


@app.get("/observability")  # W5: { p95_ms, requests, cache_hit_pct, error_rate_pct, fallback_events }
async def observability():
    async with app.state.db.connection() as conn:
        requests, p95_ms, error_rate_pct, cache_hit_pct = await get_stats(conn)
    fallback_events = await count_fallback(app.state.redis)

    log_event(
        "observability",
        p95_ms=p95_ms,
        requests=requests,
        cache_hit_pct=cache_hit_pct,
        error_rate_pct=error_rate_pct,
        fallback_events=fallback_events
    )
    return {
        "p95_ms": p95_ms, 
        "requests": requests,
        "cache_hit_pct": cache_hit_pct,
        "error_rate_pct": error_rate_pct, 
        "fallback_events": fallback_events 
    }

@app.get("/observability/failures")
async def failures():
    return await get_failures(app.state.redis)


@app.get("/cost") # W2/W5: { today_usd, budget_usd }
async def cost():
    async with app.state.db.connection() as conn:
        today = await db.get_cost_usd_today(conn)
    return {"today_usd": round(float(today), 4), "budget_usd": DAILY_BUDGET_USD}


@app.get("/prompts", response_model=list[PromptOut])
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



@app.get("/providers")
async def providers():
    return {
        "providers": [
            {"name": name, "status": breaker.health(name)}
            for name in provider_names()
        ]
    }


# ---------------------------------------------------------------------------
# HITL (W4): єдиний гейт для дій з requires_approval
# ---------------------------------------------------------------------------
async def add_action_for_approve(spec, tool_args, idem_key: str, request_id, conversation_id) -> str:
    """Замість виконання — заявка. Повертає текст, який дописуємо у відповідь чату.
    Номера тікета тут бути не може: дія ще не сталася."""
    problem = validate_args(spec, tool_args)
    if problem:
        log_event("tool_args_invalid", request_id=request_id, tool=spec.name, error=problem)
        return spec.invalid_args_message

    try:
        async with app.state.db.connection() as conn:
            approval_id, status, result = await approvals.create(
                conn, action=spec.name, args=tool_args,
                action_key=idem_key, request_id=request_id, conversation_id=conversation_id)
    except psycopg.Error as e:
        log_event("approval_create_failed", request_id=request_id, tool=spec.name, error=repr(e))
        return "не вдалося передати заявку оператору, спробуйте трохи згодом"

    log_event("approval_created" if status == "created" else "approval_deduplicated",
              request_id=request_id, approval_id=approval_id, tool=spec.name, state=status)

    if status == "approved":     # дію виконано — даємо апдейт з результатом
        return f"це звернення вже опрацьовано: {result}"
    if status == "executing":    # оператор підтвердив, дія саме виконується
        return f"це звернення вже обробляється, id={approval_id}"
    if status == "failed":       # підтвердили, але дія не вдалась / невідомо — до людини
        log_event("approval_needs_human", request_id=request_id,
                  approval_id=approval_id, result=result)
        return f"{HANDOFF_ANSWER} (заявка {approval_id})"
    if status == "rejected":     # оператор відмовив — кажемо клієнту чому
        return f"на жаль, оператор відхилив це звернення: {result}"
    return f"очікує підтвердження оператора, id={approval_id}"   # created | pending


@app.get("/approvals")  # W4: { pending: [ { id, action, ... } ], done: [ { id, state, result, ... } ] }
async def list_approvals():
    async with app.state.db.connection() as conn:
        return await approvals.snapshot(conn)


@app.post("/approvals/{approval_id}/approve")
async def approve(approval_id: str, x_actor: str | None = Header(default=None)):
    async with app.state.db.connection() as conn:
        claimed = await approvals.claim(conn, approval_id, x_actor)
    if claimed is None:
        log_event("approval_not_found", approval_id=approval_id, actor=x_actor)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="already done")

    # 2) виконання незворотної дії живе ТІЛЬКИ тут, після людського «так»
    outcome = await run_tool(claimed["action"], claimed["args"],
                             idem_key=f"approval:{approval_id}",
                             redis=app.state.redis, approved=True)
    
    ok = outcome.status is ToolStatus.OK

    # 3) результат лишається в заявці → видно в GET /approvals (done)
    async with app.state.db.connection() as conn:
        await approvals.finish(conn, approval_id, ok=ok, result=outcome.text)
    log_event("approval_executed", approval_id=approval_id, request_id=claimed["request_id"],
              tool=claimed["action"], actor=x_actor, status=outcome.status.value)
    return {"id": approval_id, "state": "approved" if ok else "failed", "result": outcome.text}


@app.post("/approvals/{approval_id}/reject")
async def reject(approval_id: str, body: RejectIn,
                 x_actor: str | None = Header(default=None)):
    async with app.state.db.connection() as conn:
        rejected = await approvals.reject(conn, approval_id, x_actor, body.reason)
    if rejected is None:
        # та сама відповідь, що й в approve: не підказуємо, які id існують
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="already done")
    log_event("approval_rejected", approval_id=approval_id, request_id=rejected["request_id"],
              tool=rejected["action"], actor=x_actor, reason=body.reason)
    return {"id": approval_id, "state": "rejected", "reason": body.reason}


def _approval_update_text(a: dict) -> str:
    if a["state"] == "approved":
        return f"Заявку {a['id']} підтверджено оператором — {a['result']} створено"
    if a["state"] == "rejected":
        return f"Заявку {a['id']} відхилено оператором: {a['reject_reason']}"
    if a["state"] == "expired":
        return f"Заявку {a['id']} не опрацьовано вчасно. Напишіть, будь ласка, ще раз."
    return f"{HANDOFF_ANSWER} (заявка {a['id']})"


@app.get("/conversations/{conversation_id}/updates")
async def conversation_updates(conversation_id: uuid.UUID):
    async with app.state.db.connection() as conn:
        snap = await approvals.for_conversation(conn, conversation_id)
    return {
        "open": snap["open"],
        "updates": [{"id": a["id"], "state": a["state"], "text": _approval_update_text(a)}
                    for a in snap["done"]],
    }