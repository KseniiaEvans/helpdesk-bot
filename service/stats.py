# stats.py — підрахунок статистики
from redis.asyncio import Redis
from logger import log_event
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

FALLBACK_COUNTER_KEY = "stats:fallbacks"
FAILURES_KEY = "stats:failures"
FAILURE_REASONS = ("provider_429", 
                   "provider_5xx", 
                   "tool_timeout", 
                   "guardrail_block",
                   "db_error", 
                   "garbage_response"
)

async def incr_fallback(redis: Redis) -> int:
    try:
        return await redis.incr(FALLBACK_COUNTER_KEY)
    except Exception as e:
        log_event("stats_error", op="incr", key=FALLBACK_COUNTER_KEY, error=repr(e))
        return 0
    

async def count_fallback(redis: Redis) -> int:
    # кожен перехід до наступного елемента fallback-ланцюга;
    try:
        raw = await redis.get(FALLBACK_COUNTER_KEY)
    except Exception as e:
        log_event("stats_error", op="get", key=FALLBACK_COUNTER_KEY, error=repr(e))
        return 0
    # ключа ще немає (жодного fallback після старту / flush) — це норма
    if raw is None:
        return 0
    try:
        return int(raw)
    except (TypeError, ValueError) as e:
        log_event("stats_error", op="parse", key=FALLBACK_COUNTER_KEY, value=raw, error=repr(e))
        return 0

async def incr_failure(redis: Redis, reason: str) -> None:
    try:
        await redis.hincrby(FAILURES_KEY, reason, 1)
    except Exception as e:
        log_event("stats_error", op="hincrby", key=FAILURES_KEY, reason=reason, error=repr(e))

async def get_failures(redis: Redis) -> dict[str, int]:
    try:
        raw = await redis.hgetall(FAILURES_KEY)
    except Exception as e:
        log_event("stats_error", op="hgetall", key=FAILURES_KEY, error=repr(e))
        raw = {}
    # нулі для причин, яких ще не було — щоб формат відповіді був стабільний
    return {r: int(raw.get(r, 0)) for r in FAILURE_REASONS}


async def get_stats(conn: AsyncConnection) -> tuple[str, str, str | None, str | None]:
    '''Повертає статистику за поточний день у вигляді кортежу:
    (requests, p95_ms, error_rate_pct, cache_hit_pct)
    Якщо даних немає, повертає None для всіх полів.'''
    
    requests, p95_ms, error_rate_pct, cache_hit_pct = None, None, None, None

    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            '''
            SELECT 
                count(*) AS requests,
                round(percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms))::int AS p95_ms,
                round(AVG(CASE WHEN status <> '200' THEN 1.0 ELSE 0 END) * 100, 1) AS error_rate_pct ,
                round(AVG(CASE WHEN cache_status='hit' THEN 1.0 ELSE 0 END) * 100, 1) AS cache_hit_pct
            FROM requests 
            WHERE created_at::date = CURRENT_DATE;''',
        )
        row = await cur.fetchone()

    if row:
        requests = row["requests"]
        p95_ms = row["p95_ms"]
        error_rate_pct = row["error_rate_pct"]
        cache_hit_pct = row["cache_hit_pct"]
    else:
        log_event("stats_error", op="get_stats", error="No statistics available for CURRENT_DATE")

    return requests, p95_ms, error_rate_pct, cache_hit_pct


    