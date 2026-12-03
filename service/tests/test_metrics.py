import asyncio
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import metrics
from metrics import observe_http, render_metrics


class FakeRedis:
    def __init__(self, data=None, hashes=None, broken=False):
        self.data, self.hashes, self.broken = data or {}, hashes or {}, broken

    async def get(self, k):
        if self.broken:
            raise ConnectionError("redis down")
        return self.data.get(k)

    async def hgetall(self, k):
        if self.broken:
            raise ConnectionError("redis down")
        return self.hashes.get(k, {})


def render(redis) -> str:
    return asyncio.run(render_metrics(redis)).decode()


def test_redis_counters_exported():
    redis = FakeRedis(
        data={"cache:hits": "3", "cache:misses": "7", "stats:fallbacks": "2"},
        hashes={"stats:failures": {"provider_429": "4"}},
    )
    text = render(redis)
    assert 'helpdesk_cache_lookups_total{result="hit"} 3.0' in text
    assert 'helpdesk_cache_lookups_total{result="miss"} 7.0' in text
    assert "helpdesk_fallbacks_total 2.0" in text
    assert 'helpdesk_failures_total{reason="provider_429"} 4.0' in text
    # причини, яких ще не було, все одно є — зі значенням 0
    assert 'helpdesk_failures_total{reason="db_error"} 0.0' in text
    assert "helpdesk_redis_counters_up 1.0" in text
    assert 'helpdesk_failures_total{reason="provider_5xx"} 0.0' in text


def test_redis_down_no_fake_zeros():
    text = render(FakeRedis(broken=True))
    assert "helpdesk_redis_counters_up 0.0" in text
    assert "helpdesk_fallbacks_total" not in text


def test_http_counter_uses_route_template():
    observe_http("POST", "/approvals/{approval_id}/approve", 200, 0.01)
    text = render(FakeRedis())
    assert ('helpdesk_http_requests_total{method="POST",'
            'route="/approvals/{approval_id}/approve",status="200"} 1.0') in text
    assert "helpdesk_http_request_duration_seconds_bucket" in text
