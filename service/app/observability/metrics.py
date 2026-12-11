# Два джерела:
#   1) in-process: HTTP-запити й латентність — рахує middleware в main.py;
#   2) Redis: лічильники, які сервіс уже веде (кеш, fallback, збої).
#      Їх НЕ дублюємо, а читаємо під час кожного скрейпу — джерело правди одне,
#      і /observability та /metrics ніколи не розійдуться.
from prometheus_client import (CONTENT_TYPE_LATEST, CollectorRegistry, Counter,
                               Histogram, Info, generate_latest)
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from redis.asyncio import Redis

from app.cache.response import CACHE_PREFIX
from app.config import APP_VERSION
from app.observability.logger import log_event
from app.observability.stats import FAILURE_REASONS, FAILURES_KEY, FALLBACK_COUNTER_KEY

__all__ = ["CONTENT_TYPE_LATEST", "observe_http", "render_metrics"]

# власний реєстр, а не глобальний: у виводі лише наші метрики,
# і повторний імпорт у тестах не падає з "Duplicated timeseries"
REGISTRY = CollectorRegistry()

HTTP_REQUESTS = Counter(
    "helpdesk_http_requests",  # клієнт сам допише суфікс _total
    "HTTP requests handled by the service",
    ["method", "route", "status"],
    registry=REGISTRY,
)
HTTP_LATENCY = Histogram(
    "helpdesk_http_request_duration_seconds",
    "HTTP request latency",
    ["route"],
    # LLM-виклики довгі: верхні бакети до 60 с (таймаут httpx-клієнта)
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60),
    registry=REGISTRY,
)
# Info metric: helpdesk_build_info{version="<git sha>"} 1 (the client adds the _info suffix).
# The version lives here once instead of as a label on every series; join it when needed:
#   ... * on (instance) group_left(version) helpdesk_build_info
BUILD_INFO = Info("helpdesk_build", "Build of the running service", registry=REGISTRY)
BUILD_INFO.info({"version": APP_VERSION})


def observe_http(method: str, route: str, status: int, duration_s: float) -> None:
    # route — ШАБЛОН шляху (/approvals/{approval_id}), а не сирий URL:
    # інакше кожен id став би окремою time series (вибух кардинальності)
    HTTP_REQUESTS.labels(method=method, route=route, status=str(status)).inc()
    HTTP_LATENCY.labels(route=route).observe(duration_s)


def _to_int(raw) -> int:
    try:
        return int(raw) if raw is not None else 0
    except (TypeError, ValueError):
        return 0


class RedisCountersCollector:
    """Віддає Redis-лічильники як Prometheus counters.

    prometheus_client викликає collect() синхронно, а Redis у нас async,
    тому /metrics спершу робить await refresh(), а collect() лише
    віддає зроблений знімок.
    """

    def __init__(self) -> None:
        self._snapshot: dict | None = None

    async def refresh(self, redis: Redis) -> None:
        try:
            hits = await redis.get(f"{CACHE_PREFIX}hits")
            misses = await redis.get(f"{CACHE_PREFIX}misses")
            fallbacks = await redis.get(FALLBACK_COUNTER_KEY)
            failures = await redis.hgetall(FAILURES_KEY) or {}
        except Exception as e:
            log_event("metrics_error", op="redis_snapshot", error=repr(e))
            self._snapshot = None
            return
        self._snapshot = {
            "hits": _to_int(hits),
            "misses": _to_int(misses),
            "fallbacks": _to_int(fallbacks),
            "failures": {r: _to_int(failures.get(r)) for r in FAILURE_REASONS},
        }

    def collect(self):
        snap = self._snapshot
        yield GaugeMetricFamily(
            "helpdesk_redis_counters_up",
            "1 if Redis counters were read during this scrape",
            value=1 if snap is not None else 0,
        )
        # Redis недоступний → не віддаємо нулі: Prometheus сприйняв би 0 після N
        # як reset лічильника. Краще дірка на графіку, ніж фальшивий стрибок.
        if snap is None:
            return

        cache = CounterMetricFamily(
            "helpdesk_cache_lookups", "Response cache lookups by result", labels=["result"])
        cache.add_metric(["hit"], snap["hits"])
        cache.add_metric(["miss"], snap["misses"])
        yield cache

        yield CounterMetricFamily(
            "helpdesk_fallbacks",
            "Transitions to the next model in the fallback chain",
            value=snap["fallbacks"],
        )

        failures = CounterMetricFamily(
            "helpdesk_failures", "Failures by reason", labels=["reason"])
        for reason, n in snap["failures"].items():
            failures.add_metric([reason], n)
        yield failures


_REDIS_COLLECTOR = RedisCountersCollector()
REGISTRY.register(_REDIS_COLLECTOR)


async def render_metrics(redis: Redis) -> bytes:
    await _REDIS_COLLECTOR.refresh(redis)
    return generate_latest(REGISTRY)
