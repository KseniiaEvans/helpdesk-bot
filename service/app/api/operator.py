"""Operator API: prompt registry, HITL approvals, cost, providers and observability.

Meant for the operator console only. Not protected yet: authentication is still to be added.
"""
from fastapi import APIRouter, Header, HTTPException, Request, status

from app import db
from app.api.schemas import PromptOut, RejectIn
from app.config import DAILY_BUDGET_USD, SUPPORT_ASSISTANT_PROMPT_NAME
from app.llm import breaker
from app.llm.routing import provider_names
from app.observability.logger import log_event
from app.observability.stats import count_fallback, get_stats, get_failures
from app.tools import approvals
from app.tools.runtime import run_tool, ToolStatus

router = APIRouter()

@router.get("/observability")  # W5: { p95_ms, requests, cache_hit_pct, error_rate_pct, fallback_events }
async def observability(request: Request):
    async with request.app.state.db.connection() as conn:
        requests, p95_ms, error_rate_pct, cache_hit_pct = await get_stats(conn)
    fallback_events = await count_fallback(request.app.state.redis)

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

@router.get("/observability/failures")
async def failures(request: Request):
    return await get_failures(request.app.state.redis)

@router.get("/cost") # W2/W5: { today_usd, budget_usd }
async def cost(request: Request):
    async with request.app.state.db.connection() as conn:
        today = await db.get_cost_usd_today(conn)
    return {"today_usd": round(float(today), 4), "budget_usd": DAILY_BUDGET_USD}

@router.get("/prompts", response_model=list[PromptOut])
async def list_prompts(request: Request):
    async with request.app.state.db.connection() as conn:
        return await db.get_prompts(conn)

@router.post("/prompts/{version}/activate")
async def activate_prompt(
    request: Request,
    version: str,
    x_actor: str | None = Header(default=None),
):
    async with request.app.state.db.connection() as conn:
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

@router.get("/providers")
async def providers():
    return {
        "providers": [
            {"name": name, "status": breaker.health(name)}
            for name in provider_names()
        ]
    }

@router.get("/approvals")  # W4: { pending: [ { id, action, ... } ], done: [ { id, state, result, ... } ] }
async def list_approvals(request: Request):
    async with request.app.state.db.connection() as conn:
        return await approvals.snapshot(conn)

@router.post("/approvals/{approval_id}/approve")
async def approve(request: Request, approval_id: str, x_actor: str | None = Header(default=None)):
    async with request.app.state.db.connection() as conn:
        claimed = await approvals.claim(conn, approval_id, x_actor)
    if claimed is None:
        log_event("approval_not_found", approval_id=approval_id, actor=x_actor)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="already done")

    # 2) виконання незворотної дії живе ТІЛЬКИ тут, після людського «так»
    outcome = await run_tool(claimed["action"], claimed["args"],
                             idem_key=f"approval:{approval_id}",
                             redis=request.app.state.redis, approved=True)
    
    ok = outcome.status is ToolStatus.OK

    # 3) результат лишається в заявці → видно в GET /approvals (done)
    async with request.app.state.db.connection() as conn:
        await approvals.finish(conn, approval_id, ok=ok, result=outcome.text)
    log_event("approval_executed", approval_id=approval_id, request_id=claimed["request_id"],
              tool=claimed["action"], actor=x_actor, status=outcome.status.value)
    return {"id": approval_id, "state": "approved" if ok else "failed", "result": outcome.text}

@router.post("/approvals/{approval_id}/reject")
async def reject(request: Request, approval_id: str, body: RejectIn,
                 x_actor: str | None = Header(default=None)):
    async with request.app.state.db.connection() as conn:
        rejected = await approvals.reject(conn, approval_id, x_actor, body.reason)
    if rejected is None:
        # та сама відповідь, що й в approve: не підказуємо, які id існують
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="already done")
    log_event("approval_rejected", approval_id=approval_id, request_id=rejected["request_id"],
              tool=rejected["action"], actor=x_actor, reason=body.reason)
    return {"id": approval_id, "state": "rejected", "reason": body.reason}
