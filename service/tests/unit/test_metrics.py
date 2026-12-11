"""Prometheus /metrics: Redis counters exported as-is, HTTP metrics keyed by route template."""
import asyncio

from app.config import APP_VERSION
from app.observability.metrics import REGISTRY, observe_http, render_metrics

from .fakes import BrokenRedis, FakeRedis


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
    # reasons that never happened are still exported, with 0
    assert 'helpdesk_failures_total{reason="db_error"} 0.0' in text
    assert 'helpdesk_failures_total{reason="provider_5xx"} 0.0' in text
    assert "helpdesk_redis_counters_up 1.0" in text


def test_redis_down_exports_no_fake_zeros():
    text = render(BrokenRedis())
    assert "helpdesk_redis_counters_up 0.0" in text
    assert "helpdesk_fallbacks_total" not in text


def test_build_info_exported():
    # the version is a label on a constant 1, so Prometheus can join it to other series
    text = render(FakeRedis())
    assert f'helpdesk_build_info{{version="{APP_VERSION}"}} 1.0' in text


def test_http_counter_uses_route_template():
    # the registry is shared by all tests (/chat tests count requests too),
    # so check the increment, not the absolute value
    labels = {"method": "POST", "route": "/approvals/{approval_id}/approve", "status": "200"}
    before = REGISTRY.get_sample_value("helpdesk_http_requests_total", labels) or 0.0
    observe_http("POST", "/approvals/{approval_id}/approve", 200, 0.01)
    text = render(FakeRedis())
    assert REGISTRY.get_sample_value("helpdesk_http_requests_total", labels) == before + 1
    assert 'route="/approvals/{approval_id}/approve"' in text   # route template, not the raw id
    assert "helpdesk_http_request_duration_seconds_bucket" in text
