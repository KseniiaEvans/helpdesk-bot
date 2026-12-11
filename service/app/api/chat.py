"""Public API: the chat itself and status updates for the client's open requests.

POST /chat runs its steps in order. A step either answers on its own (injection refusal,
budget hard stop, cache hit) or hands the request to the next one; the last step asks
the model. Every path ends in `save_and_reply`: one row in `requests` and the response.
"""
import json
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal

import psycopg
from fastapi import APIRouter, Request, Response
from psycopg_pool import AsyncConnectionPool
from starlette.datastructures import State

from app import db
from app.api.schemas import ChatIn, ChatOut
from app.cache.response import cache_key, cache_get, cache_set, cache_incr_count
from app.config import (CACHE_TTL_S, DAILY_BUDGET_USD, DEFAULT_MODEL, FALLBACK_BUDGET_ANSWER,
                        FALLBACK_GATEWAY_ANSWER, GARBAGE_ANSWER, GATEWAY_URL, HANDOFF_ANSWER,
                        SUPPORT_ASSISTANT_PROMPT_NAME)
from app.guardrails import mask_pii, detect_injection, is_garbage, INJECTION_GUARD, INJECTION_REFUSAL
from app.llm import breaker
from app.llm.budget import BudgetDecision
from app.llm.gateway import call_gateway, CallResult
from app.llm.pricing import calc_cost
from app.llm.routing import route, BudgetMode, classify, RouteDecision, Tier
from app.observability.logger import log_event
from app.observability.stats import incr_fallback, incr_failure
from app.tools import approvals
from app.tools.runtime import run_tool, action_key, fill_missing_args, validate_args, TOOLS

router = APIRouter()


@dataclass(frozen=True)
class ChatContext:
    """What every step of one /chat request needs: its ids, start time and the app's resources."""
    request_id: uuid.UUID
    conversation_id: uuid.UUID | None
    started_at: float
    state: State   # app.state: http, db, redis, budget

    def elapsed_ms(self) -> int:
        return int((time.perf_counter() - self.started_at) * 1000)


@dataclass
class ModelReply:
    """The model's answer after failures, guardrails and tools are applied: what goes
    to the user, to the log and to the cache."""
    answer: str
    http_status: int
    answered_model: str | None = None   # None: no model of the chain answered
    finish_reason: str | None = None
    resolved_model: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    error: str | None = None
    error_type: str | None = None
    tool_call: str | None = None


@router.post("/chat", response_model=ChatOut)
async def chat(body: ChatIn, request: Request, response: Response) -> ChatOut:
    ctx = ChatContext(request_id=uuid.uuid4(), conversation_id=body.conversation_id,
                      started_at=time.perf_counter(), state=request.app.state)
    request.state.request_id = ctx.request_id   # read by the DB exception handlers in main.py
    response.headers["X-Request-ID"] = str(ctx.request_id)

    # guardrails
    message = get_masked_message(ctx, body.message)

    # prompt injection
    injection_rule = detect_injection(message) if INJECTION_GUARD else None
    if injection_rule:
        return await refuse_injection(ctx, injection_rule)

    # budget decision
    budget = await decide_budget(ctx)
    if budget.mode is BudgetMode.HARD_STOP:
        return await answer_budget_hard_stop(ctx, message, budget)

    decision = route(message, budget_mode=budget.mode, default_model=DEFAULT_MODEL)

    # active prompt
    async with ctx.state.db.connection() as conn:
        prompt = await db.get_active_prompt(conn, SUPPORT_ASSISTANT_PROMPT_NAME)

    # cache. only deterministic and impersonal answers. 
    key = cache_key(decision.model, prompt["body"], message) if decision.cacheable else None
    if key:
        cached_answer = await cache_get(ctx.state.redis, key)
        if cached_answer:
            return await get_answer_from_cache(ctx, cached_answer, decision, prompt["version"], budget)
        await cache_incr_count(ctx.state.redis, "misses")

    # call model
    res, answered_model = await call_model(ctx, decision.models, prompt["body"], message)

    # get model reply
    reply = await get_model_reply(ctx, res, answered_model, decision)

    # run tools if any
    if not reply.error:
        reply.tool_call, tool_args = parse_tool_call(ctx, res)
        if reply.tool_call is not None:
            note = await run_requested_tool(ctx, message, reply.tool_call, tool_args)
            if note:
                reply.answer += f" ({note})"

    # cache a clean answer
    if key and is_clean_answer(reply, decision):
        await cache_set(ctx.state.redis, key, reply.answer, CACHE_TTL_S)

    # log and get ChatOut
    return await save_model_reply(ctx, decision, prompt["version"], budget, reply,
                                    cache_status="miss" if key else None)


# ---------------------------------------------------------------------------
# Steps before the model
# ---------------------------------------------------------------------------
def get_masked_message(ctx: ChatContext, text: str) -> str:
    """The user's text with PII masked. The policy log records the rule, not the addresses."""
    message, pii_hits = mask_pii(text)
    if pii_hits:
        log_event("policy", request_id=ctx.request_id, rule="pii_email",
                  action="mask", count=pii_hits)
    return message


async def refuse_injection(ctx: ChatContext, rule: str) -> ChatOut:
    log_event("policy", request_id=ctx.request_id, rule=rule, action="block")
    await incr_failure(ctx.state.redis, "guardrail_block")
    return await save_and_reply(
        ctx, ctx.elapsed_ms(), INJECTION_REFUSAL, prompt_version=None,
        model=None, prompt_tokens=0, completion_tokens=0, cost_usd=None, http_status=200,
        route_reason=f"policy:{rule}",
    )


async def decide_budget(ctx: ChatContext) -> BudgetDecision:
    """The budget mode for this request. A failed check counts as the normal mode:
    a broken spend query must not stop the chat."""
    try:
        budget = await ctx.state.budget.decide()
    except Exception as e:
        log_event("budget_check_failed", request_id=ctx.request_id, error=repr(e))
        return BudgetDecision(BudgetMode.NORMAL, 0.0, DAILY_BUDGET_USD, 0.0, "budget check failed")
    log_event("budget_check", request_id=ctx.request_id, budget_mode=budget.mode,
              spent_usd=budget.spent_usd, budget_reason=budget.reason)
    return budget


async def answer_budget_hard_stop(ctx: ChatContext, message: str, budget: BudgetDecision) -> ChatOut:
    """The daily budget is spent: no model call. Escalations still go to a human."""
    tier, _, intent = classify(message.lower())
    handoff = tier is Tier.ESCALATION
    latency_ms = ctx.elapsed_ms()
    log_event("budget_hard_stop", request_id=ctx.request_id, model=None,
              spent_usd=budget.spent_usd, budget_mode=budget.mode, budget_reason=budget.reason)
    return await save_and_reply(
        ctx, latency_ms, HANDOFF_ANSWER if handoff else FALLBACK_BUDGET_ANSWER, prompt_version=None,
        model=None, tier=tier.value, intent=intent,
        prompt_tokens=0, completion_tokens=0, cost_usd=None, http_status=200,
        route_reason="budget_hard_stop_handoff" if handoff else "budget_hard_stop",
        budget_mode=budget.mode, budget_reason=budget.reason,
    )


async def get_answer_from_cache(ctx: ChatContext, answer: str, decision: RouteDecision,
                             prompt_version: str, budget: BudgetDecision) -> ChatOut:
    """Cache hit: no model call, so 0 tokens and 0 cost."""
    await cache_incr_count(ctx.state.redis, "hits")
    latency_ms = ctx.elapsed_ms()
    log_event("cache_hit", request_id=ctx.request_id, model=decision.model,
              prompt_version=prompt_version, latency_ms=latency_ms)
    return await save_and_reply(
        ctx, latency_ms, answer, prompt_version=prompt_version,
        model=decision.model, prompt_tokens=0, completion_tokens=0, cost_usd=Decimal("0"),
        http_status=200, tier=decision.tier.value, route_reason=decision.reason,
        intent=decision.intent, budget_mode=budget.mode, budget_reason=budget.reason,
        cache_status="hit",
    )


# ---------------------------------------------------------------------------
# The model
# ---------------------------------------------------------------------------

async def call_model(ctx: ChatContext, models: tuple[str, ...], system_prompt: str,
                            message: str) -> tuple[CallResult, str | None]:
    """Fallback: try the route's models in order and stop at the first success.

    A model whose breaker is open is skipped. A client error (4xx except 429) stops the
    chain: another model would get the same broken request. Returns the last result and
    the model that answered, or None if none did.
    """
    res = None
    for i, model in enumerate(models):
        if not breaker.allow(model):
            log_event("breaker_skip", request_id=ctx.request_id, model=model)
            continue
        if i > 0:
            await incr_fallback(ctx.state.redis)
        res = await call_gateway(ctx.state.http, GATEWAY_URL, model,
                                 system_prompt, message, ctx.request_id)
        if res.ok:
            breaker.record_success(model)
            return res, model

        if res.status == 429:
            await incr_failure(ctx.state.redis, "provider_429")
        elif res.status >= 500:
            await incr_failure(ctx.state.redis, "provider_5xx")

        client_error = 400 <= res.status < 500 and res.status != 429
        if not client_error:
            breaker.record_failure(model)
        log_event("llm_attempt_failed", request_id=ctx.request_id, model=model,
                  attempt=i, status=res.status, error_type=res.error_type)
        if client_error:
            break

    if not res:   # every model of the chain is open: none was called
        res = CallResult(ok=False, status=503, error_type="circuit_open", error="all routes open")
    return res, None


async def get_model_reply(ctx: ChatContext, res: CallResult, answered_model: str | None,
                             decision: RouteDecision) -> ModelReply:
    """Turn the chain's result into the reply. A failed call or a meaningless answer
    becomes a safe text for the user and an error for the logs."""
    if not res.ok:
        log_event("llm_request_error", request_id=ctx.request_id,
                  status=res.status, error_type=res.error_type, error=res.error)
        return ModelReply(
            answer=HANDOFF_ANSWER if decision.handoff_on_failure else FALLBACK_GATEWAY_ANSWER,
            http_status=503 if res.status in (200, 0) else res.status,
            error=res.error, error_type=res.error_type,
        )

    reply = ModelReply(
        answer=res.answer, http_status=res.status, answered_model=answered_model,
        finish_reason=res.finish_reason, resolved_model=res.resolved_model,
        prompt_tokens=res.prompt_tokens, completion_tokens=res.completion_tokens,
    )

    # Is answer meaningless or empty?
    # A reply with tool_calls is not checked: its content may legitimately be empty.
    if not res.tool_calls and is_garbage(reply.answer):
        await incr_failure(ctx.state.redis, "garbage_response")
        log_event("llm_garbage_response", request_id=ctx.request_id, model=answered_model,
                  answer_len=len(reply.answer or ""), finish_reason=reply.finish_reason)
        reply.answer = HANDOFF_ANSWER if decision.handoff_on_failure else GARBAGE_ANSWER
        reply.http_status = 502   # counted as an error in the requests table → visible in the error rate
        reply.error, reply.error_type = "meaningless model output", "garbage_response"
    return reply


def parse_tool_call(ctx: ChatContext, res: CallResult) -> tuple[str | None, dict | None]:
    """The first tool call of the reply: (name, arguments), or (None, {}) without one.

    Parsed after the call, not inside it: the usage is already saved, and broken
    arguments (returned as None) do not turn a good answer into "service unavailable".
    """
    tool_calls = res.tool_calls
    if not (isinstance(tool_calls, list) and tool_calls and isinstance(tool_calls[0], dict)):
        return None, {}
    fn = tool_calls[0].get("function") or {}
    name = fn.get("name")
    try:
        return name, json.loads(fn.get("arguments") or "{}")
    except ValueError as e:
        log_event("tool_args_unparsable", request_id=ctx.request_id, tool=name, error=repr(e))
        return name, None


async def run_requested_tool(ctx: ChatContext, message: str, tool_call: str,
                              tool_args: dict | None) -> str | None:
    """Run the tool the model asked for, or file an approval when the tool needs one.
    Returns the note for the user's reply."""
    tool_args = fill_missing_args(tool_call, tool_args, message)
    idem_key = action_key(ctx.conversation_id or ctx.request_id, tool_call, tool_args, message)
    spec = TOOLS.get(tool_call)
    if spec and spec.requires_approval:
        return await add_action_for_approve(ctx.state.db, spec, tool_args, idem_key,
                                            ctx.request_id, ctx.conversation_id)

    outcome = await run_tool(tool_call, tool_args, idem_key=idem_key, redis=ctx.state.redis)
    log_event("tool_executed", request_id=ctx.request_id, tool=tool_call,
              status=outcome.status.value,
              arg_keys=sorted(tool_args) if isinstance(tool_args, dict) else None)
    return outcome.text


def is_clean_answer(reply: ModelReply, decision: RouteDecision) -> bool:
    """Whether the answer may go to the cache: a clean, successful answer of the route's
    primary model. The key is built from the primary model, so a fallback answer stored
    under it would be served as the primary model's answer for the whole TTL."""
    return (reply.error is None and reply.http_status == 200 and reply.tool_call is None
            and reply.finish_reason == "stop" and reply.answered_model == decision.model)


# ---------------------------------------------------------------------------
# Logging and the response
# ---------------------------------------------------------------------------
async def save_model_reply(ctx: ChatContext, decision: RouteDecision, prompt_version: str,
                            budget: BudgetDecision, reply: ModelReply,
                            cache_status: str | None) -> ChatOut:
    """cache_status: "miss", or None when the cache was not consulted."""
    latency_ms = ctx.elapsed_ms()
    model = reply.answered_model or decision.model
    cost_usd = calc_cost(model, reply.prompt_tokens, reply.completion_tokens)
    log_event(
        "llm_request",
        request_id=ctx.request_id,
        model=model,
        resolved_model=reply.resolved_model,   # TODO: rename the fields `model` and `resolved_model`
        tier=decision.tier.value,
        route_reason=decision.reason,
        intent=decision.intent,
        prompt_version=prompt_version,
        finish_reason=reply.finish_reason,
        status=reply.http_status,
        latency_ms=latency_ms,
        cost_usd=cost_usd,
        budget_mode=budget.mode,
        prompt_tokens=reply.prompt_tokens,
        completion_tokens=reply.completion_tokens,
        error_type=reply.error_type,
        error=reply.error,
    )
    return await save_and_reply(
        ctx, latency_ms, reply.answer, tool=reply.tool_call, prompt_version=prompt_version,
        model=model, finish_reason=reply.finish_reason,
        prompt_tokens=reply.prompt_tokens, completion_tokens=reply.completion_tokens,
        cost_usd=cost_usd, http_status=reply.http_status,
        tier=decision.tier.value, route_reason=decision.reason, intent=decision.intent,
        resolved_model=reply.resolved_model,
        budget_mode=budget.mode, budget_reason=budget.reason,
        cache_status=cache_status,
    )


async def save_and_reply(ctx: ChatContext, latency_ms: int, content: str, *,
                          prompt_version: str | None, tool: str | None = None,
                          **row) -> ChatOut:
    """The last step of every path: one row in `requests` and the response.
    `row` holds the remaining columns, as keyword arguments of db.log_request."""
    async with ctx.state.db.connection() as conn:
        await db.log_request(conn, ctx.request_id, ctx.conversation_id,
                             prompt_version=prompt_version, latency_ms=latency_ms, **row)
    return ChatOut(request_id=ctx.request_id, content=content, tool=tool,
                   latency_ms=latency_ms, prompt_version=prompt_version)


# HITL: the single gate for actions with requires_approval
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

def approval_update_text(a: dict) -> str:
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
        "updates": [{"id": a["id"], "state": a["state"], "text": approval_update_text(a)}
                    for a in snap["done"]],
    }
