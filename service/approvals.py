# approvals.py — HITL-черга у Postgres.
# Модель лише пропонує дію → тут створюється заявка → виконання тільки в approve.

import os
import secrets

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from logger import log_event

APPROVAL_TTL_S = int(os.getenv("APPROVAL_TTL_S", "3600"))
DONE_LIMIT = 20


async def _expire_stale(cur) -> None:
    # Перевіряємо строк під час звернення до черги, а не таймером.
    # У проді це робить фоновий процес/планувальник.
    await cur.execute(
        """
        UPDATE approvals
        SET state = 'expired', decided_at = now(), decided_by = 'system:ttl'
        WHERE state = 'pending'
          AND created_at <= now() - make_interval(secs => %s)
        RETURNING id, action, request_id
        """,
        (APPROVAL_TTL_S,),
    )
    for row in await cur.fetchall():
        log_event("approval_expired", approval_id=row["id"], action=row["action"],
                  request_id=row["request_id"], ttl_s=APPROVAL_TTL_S)


async def create(conn: AsyncConnection, *, action: str, args: dict,
                 action_key: str, request_id) -> tuple[str, bool]:
    """Повертає (id заявки, чи створено нову). Якщо на цей самий намір уже є
    відкрита заявка — повертаємо її id замість дубліката."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await _expire_stale(cur)   # прострочена pending не має «поглинати» новий намір
        for _ in range(2):
            await cur.execute(
                """
                INSERT INTO approvals (id, action, args, action_key, request_id)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (action_key) WHERE state = 'pending' DO NOTHING
                RETURNING id
                """,
                (secrets.token_hex(4), action, Jsonb(args), action_key, request_id),
            )
            row = await cur.fetchone()
            if row:
                return row["id"], True
            await cur.execute(
                "SELECT id FROM approvals WHERE action_key = %s AND state = 'pending'",
                (action_key,),
            )
            row = await cur.fetchone()
            if row:
                return row["id"], False
            # між INSERT і SELECT ту заявку встигли підтвердити → пробуємо вставити ще раз
    raise RuntimeError("could not create approval")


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
            SELECT id, action, args, request_id, created_at,
                   floor(extract(epoch FROM now() - created_at))::int AS waiting_s
            FROM approvals WHERE state = 'pending'
            ORDER BY created_at
            """
        )
        pending = await cur.fetchall()
        await cur.execute(
            """
            SELECT id, action, state, result, decided_by, decided_at
            FROM approvals WHERE state <> 'pending'
            ORDER BY coalesce(decided_at, created_at) DESC
            LIMIT %s
            """,
            (DONE_LIMIT,),
        )
        done = await cur.fetchall()
    return {"pending": pending, "done": done, "ttl_s": APPROVAL_TTL_S}