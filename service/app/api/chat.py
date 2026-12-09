"""Public API: the chat itself and status updates for the client's open requests."""
import json
import time
import uuid
from decimal import Decimal

import psycopg
from fastapi import APIRouter, Request, Response
from psycopg_pool import AsyncConnectionPool

from app import db
from app.api.schemas import ChatIn, ChatOut
from app.cache.response import cache_key, cache_get, cache_set, cache_count
from app.config import (CACHE_TTL_S, DAILY_BUDGET_USD, DEFAULT_MODEL, FALLBACK_BUDGET_ANSWER,
                        FALLBACK_GATEWAY_ANSWER, GARBAGE_ANSWER, GATEWAY_URL, HANDOFF_ANSWER,
                        SUPPORT_ASSISTANT_PROMPT_NAME)
from app.guardrails import mask_pii, detect_injection, is_garbage, INJECTION_GUARD, INJECTION_REFUSAL
from app.llm import breaker
from app.llm.budget import BudgetDecision
from app.llm.gateway import call_gateway, CallResult
from app.llm.pricing import calc_cost
from app.llm.routing import route, BudgetMode, classify, Tier
from app.observability.logger import log_event
from app.observability.stats import incr_fallback, incr_failure
from app.tools import approvals
from app.tools.runtime import run_tool, action_key, fill_missing_args, validate_args, TOOLS

router = APIRouter()

@router.post("/chat", response_model=ChatOut)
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
        await incr_failure(request.app.state.redis, "guardrail_block")
        latency_ms = int((time.perf_counter() - started_at) * 1000)
        async with request.app.state.db.connection() as conn:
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
        budget = await request.app.state.budget.decide()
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

        async with request.app.state.db.connection() as conn: 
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

    async with request.app.state.db.connection() as conn: 
        prompt = await db.get_active_prompt(conn, SUPPORT_ASSISTANT_PROMPT_NAME)

    prompt_version = prompt["version"]
    system_prompt = prompt["body"]

    # cache (W3): перед викликом моделі шукаємо готову відповідь
    key = cache_key(route_decision.model, system_prompt, message)
    cached_answer = await cache_get(request.app.state.redis, key)

    if cached_answer is not None:
        # HIT: модель не викликаємо → 0 токенів і 0 вартості
        await cache_count(request.app.state.redis, "hits")
        latency_ms = int((time.perf_counter() - started_at) * 1000)
        log_event("cache_hit", request_id=request_id, model=route_decision.model,
                  prompt_version=prompt_version, latency_ms=latency_ms)
        async with request.app.state.db.connection() as conn:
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
    await cache_count(request.app.state.redis, "misses")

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
            await incr_fallback(request.app.state.redis)
        res = await call_gateway(request.app.state.http, GATEWAY_URL, model,
                                system_prompt, message, request_id)
        if res.ok:
            breaker.record_success(model)
            answered_model = model
            answer, finish_reason = res.answer, res.finish_reason
            resolved_model = res.resolved_model
            prompt_tokens, completion_tokens = res.prompt_tokens, res.completion_tokens
            break

        if res.status == 429:
            await incr_failure(request.app.state.redis, "provider_429")
        elif res.status >= 500:
            await incr_failure(request.app.state.redis, "provider_5xx")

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
        await incr_failure(request.app.state.redis, "garbage_response")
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
            answer += f" ({await add_action_for_approve(request.app.state.db, spec, tool_args, idem_key, request_id, body.conversation_id)})"
        else:
            outcome = await run_tool(tool_call, tool_args, idem_key=idem_key, redis=request.app.state.redis)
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

        await cache_set(request.app.state.redis, key, answer, CACHE_TTL_S)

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
    async with request.app.state.db.connection() as conn:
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

# HITL (W4): the single gate for actions with requires_approval
async def add_action_for_approve(pool: AsyncConnectionPool, spec, tool_args, idem_key: str, request_id, conversation_id) -> str:
    """Замість виконання — заявка. Повертає текст, який дописуємо у відповідь чату.
    Номера тікета тут бути не може: дія ще не сталася."""
    problem = validate_args(spec, tool_args)
    if problem:
        log_event("tool_args_invalid", request_id=request_id, tool=spec.name, error=problem)
        return spec.invalid_args_message

    try:
        async with pool.connection() as conn:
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

def _approval_update_text(a: dict) -> str:
    if a["state"] == "approved":
        return f"Заявку {a['id']} підтверджено оператором — {a['result']} створено"
    if a["state"] == "rejected":
        return f"Заявку {a['id']} відхилено оператором: {a['reject_reason']}"
    if a["state"] == "expired":
        return f"Заявку {a['id']} не опрацьовано вчасно. Напишіть, будь ласка, ще раз."
    return f"{HANDOFF_ANSWER} (заявка {a['id']})"

@router.get("/conversations/{conversation_id}/updates")
async def conversation_updates(request: Request, conversation_id: uuid.UUID):
    async with request.app.state.db.connection() as conn:
        snap = await approvals.for_conversation(conn, conversation_id)
    return {
        "open": snap["open"],
        "updates": [{"id": a["id"], "state": a["state"], "text": _approval_update_text(a)}
                    for a in snap["done"]],
    }
