# Model response cache in Redis (topic 5).
import hashlib
import json
import time

from redis.asyncio import Redis

from app.observability.logger import log_event

RESPONSE_PREFIX = "resp:"
CACHE_PREFIX = "cache:"

def normalize(message: str) -> str:
    return " ".join(message.split()).lower()


def cache_key(model: str, system_prompt: str, message: str) -> str:
    # у ключі все, що впливає на відповідь: модель, ТЕКСТ промпта, повідомлення.
    # sha256 — щоб ключ мав фіксовану довжину і текст повідомлення не лежав у ключах Redis.
    raw = json.dumps([model, system_prompt, normalize(message)], ensure_ascii=False)
    return RESPONSE_PREFIX + hashlib.sha256(raw.encode("utf-8")).hexdigest()


# Усі виклики Redis загорнуті в try: якщо Redis недоступний — працюємо без кешу,
# а не віддаємо користувачу 500. Кеш — оптимізація, а не обов'язкова частина.
async def cache_get(redis: Redis, key: str) -> str | None:
    try:
        raw = await redis.get(key)
    except Exception as e:
        log_event("cache_error", op="get", error=repr(e))
        return None
    if raw is None:
        return None

    try:
        entry = json.loads(raw)
        answer = entry["answer"]
        created_at = float(entry["created_at"])
        ttl_s = int(entry["ttl_s"])
    except (ValueError, KeyError, TypeError) as e:
        # пошкоджений або старий формат запису — вважаємо, що його немає
        log_event("cache_corrupted", cache_key=key, error=repr(e))
        return None
    
    if not isinstance(answer, str) or not answer.strip():
        # An empty answer is not a hit: report it and treat it as a miss,
        # so the next clean answer overwrites the entry.
        log_event("cache_corrupted", cache_key=key, error="empty answer")
        return None

    age_s = time.time() - created_at
    if age_s >= ttl_s:
        # прострочений запис обробляємо як miss
        log_event("cache_expired", cache_key=key, age_s=round(age_s, 1), ttl_s=ttl_s)
        return None
    return answer


async def cache_set(redis: Redis, key: str, answer: str, ttl_s: int) -> None:
    # time.time(), а не time.monotonic(): Redis спільний для всіх екземплярів сервісу,
    # а monotonic має сенс лише всередині одного процесу.
    entry = json.dumps(
        {"answer": answer, "created_at": time.time(), "ttl_s": ttl_s},
        ensure_ascii=False,
    )
    try:
        await redis.set(key, entry, ex=ttl_s)   # ex = Redis сам видалить запис через ttl_s секунд
    except Exception as e:
        log_event("cache_error", op="set", error=repr(e))


async def cache_incr_count(redis: Redis, name: str) -> None:
    # лічильники в Redis: спільні для всіх екземплярів сервісу й переживають рестарт
    try:
        await redis.incr(f"{CACHE_PREFIX}{name}")
    except Exception as e:
        log_event("cache_error", op="incr", error=repr(e))
