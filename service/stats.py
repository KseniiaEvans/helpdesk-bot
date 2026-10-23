# stats.py — підрахунок статистики
from redis.asyncio import Redis
from logger import log_event

FALLBACK_COUNTER_KEY = "stats:fallbacks"

async def count_fallback(redis: Redis) -> None:
    # кожен перехід до наступного елемента fallback-ланцюга;
    # на W5 /observability віддасть це як fallback_events
    try:
        await redis.incr(FALLBACK_COUNTER_KEY)
    except Exception as e:
        log_event("stats_error", op="incr", key=FALLBACK_COUNTER_KEY, error=repr(e))