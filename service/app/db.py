from psycopg import AsyncConnection
from psycopg.rows import dict_row

import uuid
from decimal import Decimal
import os
from app.config import APP_VERSION
from app.observability.logger import log_event

FALLBACK_VERSION = os.getenv("FALLBACK_VERSION", "none")
FALLBACK_PROMPT_BODY = os.getenv(
    "FALLBACK_PROMPT_BODY",
    "You are a helpful assistant. Answer the user's question briefly and accurately. "
    "If you don't know the answer, say so."
)


async def get_active_prompt(conn: AsyncConnection, name: str) -> dict:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT name, version, body
            FROM prompts
            WHERE name = %s AND active
            LIMIT 1
            """,
            (name,),
        )
        row = await cur.fetchone()

    if row is None:
        log_event("active_prompt_missing", prompt_name=name)
        return {
            "name": name,
            "version": FALLBACK_VERSION,
            "body": FALLBACK_PROMPT_BODY,
        }
    return row


async def promote_prompt(
    conn: AsyncConnection, name: str, version: str, actor: str | None = None
) -> dict:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT status, from_version FROM promote_prompt(%s, %s, %s)",
            (name, version, actor),
        )
        return await cur.fetchone()


async def get_prompts(conn: AsyncConnection) -> list[dict]:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT name, version, active
            FROM prompts
            ORDER BY name, created_at DESC
            """
        )
        return await cur.fetchall()


async def get_cost_usd_today(conn: AsyncConnection) -> list[dict]:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT SUM(cost_usd) AS cost_usd
            FROM requests
            WHERE CAST (created_at AS date) = CURRENT_DATE
            """
        )
        row = await cur.fetchone()
        if row["cost_usd"] is None:
            log_event("cost_usd_today_missing")
            return Decimal("0")
        return row["cost_usd"]


# пише один рядок у requests. якщо лог впав — запит користувача все одно віддаємо.
async def log_request(
    conn: AsyncConnection,
    request_id: uuid.UUID,
    conversation_id: uuid.UUID | None = None,
    *,
    model: str | None = None,
    prompt_version: str | None = None,
    latency_ms: int | None = None,
    finish_reason: str | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    cost_usd: Decimal | None = None,
    http_status: int | None = None,
    tier: str | None = None,
    route_reason: str | None = None,
    intent: str | None = None,
    resolved_model: str | None = None,
    budget_mode: str | None = None,
    budget_reason: str | None = None,
    cache_status: str | None = None,
) -> None:
    try:
        async with conn.cursor(row_factory=dict_row) as cur:
            # app_version is not a parameter: it is the same for every row this process writes
            await cur.execute(
                "INSERT INTO requests (request_id, conversation_id, model, prompt_version, latency_ms, finish_reason, "
                "prompt_tokens, completion_tokens, cost_usd, status, "
                "tier, route_reason, intent, resolved_model, budget_mode, budget_reason, cache_status, "
                "app_version) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (request_id, conversation_id, model, prompt_version, latency_ms, finish_reason,
                 prompt_tokens, completion_tokens, cost_usd, str(http_status) if http_status is not None else None,
                 tier, route_reason, intent, resolved_model, budget_mode, budget_reason, cache_status,
                 APP_VERSION),
            )
    except Exception as e:
        log_event("log_request_failed", request_id=request_id, error=repr(e))  # не валимо запит через лог
