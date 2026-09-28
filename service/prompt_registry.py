from psycopg import AsyncConnection
from psycopg.rows import dict_row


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