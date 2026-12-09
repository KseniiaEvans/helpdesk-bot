# approvals.py — HITL-черга у Postgres.
# Модель лише пропонує дію → тут створюється заявка → виконання тільки в approve.

import os
import secrets

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.observability.logger import log_event

APPROVAL_TTL_S = int(os.getenv("APPROVAL_TTL_S", "3600"))
DEDUP_WINDOW_S = 24 * 3600
DONE_LIMIT = 20

async def _expire_stale(cur) -> None:
    # Сама логіка — в SQL (expire_stale_approvals); тут лише лог.
    # У проді це робить фоновий процес/планувальник, а не GET.
    await cur.execute(
        "SELECT approval_id, action, request_id FROM expire_stale_approvals(%s)",
        (APPROVAL_TTL_S,),
    )
    for row in await cur.fetchall():
        log_event("approval_expired", approval_id=row["approval_id"], action=row["action"],
                  request_id=row["request_id"], ttl_s=APPROVAL_TTL_S)

         
async def create(conn: AsyncConnection, *, action: str, args: dict,
                 action_key: str, request_id, conversation_id) -> tuple[str, str, str | None]:
    """(id, status, result). status: created | pending | executing | approved | failed."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT approval_id, status, result FROM create_approval(%s, %s, %s, %s, %s, %s, %s, %s)",
            (secrets.token_hex(4), action, Jsonb(args), action_key, request_id,
             conversation_id, APPROVAL_TTL_S, DEDUP_WINDOW_S),
        )
        row = await cur.fetchone()
    if not row:
        raise RuntimeError("could not create approval")
    
    return row["approval_id"], row["status"], row["result"]


async def claim(conn: AsyncConnection, approval_id: str, actor: str | None) -> dict | None:
    """Атомарно pending → executing. None = заявки немає, вона вже опрацьована
    або прострочена (для клієнта це одне й те саме: 404 already done)."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            UPDATE approvals
            SET state = 'executing', decided_at = now(), decided_by = %s
            WHERE id = %s
              AND state = 'pending'
              AND created_at > now() - make_interval(secs => %s)
            RETURNING id, action, args, request_id
            """,
            (actor or "operator", approval_id, APPROVAL_TTL_S),
        )
        return await cur.fetchone()


async def finish(conn: AsyncConnection, approval_id: str, *, ok: bool, result: str | None) -> None:
    async with conn.cursor() as cur:
        await cur.execute(
            """
            UPDATE approvals SET state = %s, result = %s
            WHERE id = %s AND state = 'executing'
            """,
            ("approved" if ok else "failed", result, approval_id),
        )


async def snapshot(conn: AsyncConnection) -> dict:
    """{ pending: [...], done: [...] } — pending у форматі, який читає консоль
    ({id, action}), плюс контекст для оператора: що, чому і скільки чекає."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await _expire_stale(cur)
        await cur.execute(
            """
            SELECT id, action, args, request_id, created_at, reject_reason,
                   floor(extract(epoch FROM now() - created_at))::int AS waiting_s
            FROM approvals WHERE state = 'pending'
            ORDER BY created_at
            """
        )
        pending = await cur.fetchall()
        await cur.execute(
            """
            SELECT id, action, state, result, decided_by, decided_at, reject_reason
            FROM approvals WHERE state <> 'pending'
            ORDER BY coalesce(decided_at, created_at) DESC
            LIMIT %s
            """,
            (DONE_LIMIT,),
        )
        done = await cur.fetchall()
    return {"pending": pending, "done": done, "ttl_s": APPROVAL_TTL_S}


async def reject(conn: AsyncConnection, approval_id: str,
                 actor: str | None, reason: str) -> dict | None:
    """pending → rejected. None = заявки немає / вже опрацьована / прострочена."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            UPDATE approvals
            SET state = 'rejected', decided_at = now(),
                decided_by = %s, reject_reason = %s
            WHERE id = %s
              AND state = 'pending'
              AND created_at > now() - make_interval(secs => %s)
            RETURNING id, action, request_id
            """,
            (actor or "operator", reason, approval_id, APPROVAL_TTL_S),
        )
        return await cur.fetchone()


async def for_conversation(conn: AsyncConnection, conversation_id) -> dict:
    """Рішення по заявках цієї розмови + скільки ще відкритих (щоб UI знав, коли
    перестати опитувати)."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT id, state, result, reject_reason, decided_at
            FROM approvals
            WHERE conversation_id = %s
              AND state IN ('approved', 'failed', 'rejected', 'expired')
            ORDER BY decided_at
            """,
            (conversation_id,),
        )
        done = await cur.fetchall()
        await cur.execute(
            """SELECT count(*) AS n FROM approvals
               WHERE conversation_id = %s AND state IN ('pending', 'executing')""",
            (conversation_id,),
        )
        open_n = (await cur.fetchone())["n"]
    return {"done": done, "open": open_n}