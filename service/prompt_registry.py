from psycopg import AsyncConnection
from psycopg.rows import dict_row
import os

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
            """,
            (name,),
        )
        row = await cur.fetchone()

    if row is None:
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