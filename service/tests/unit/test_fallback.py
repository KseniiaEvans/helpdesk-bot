"""Fallback chain: which errors move to the next model and what the user gets when all fail."""
import pytest

from app.llm import breaker
from app import config
from app.observability.stats import FAILURES_KEY, FALLBACK_COUNTER_KEY

from .fakes import ESCALATION, STANDARD, fail, ok


@pytest.mark.parametrize("status", [429, 500, 503, 0])
def test_fallback_to_strong_model_on_retryable_errors(stack, status):
    stack.gateway.reply("mock-mini", fail(status))
    stack.gateway.reply("mock-strong", ok("Відповідь сильної моделі"))
    r = stack.chat(STANDARD)
    assert r["content"] == "Відповідь сильної моделі"
    assert stack.gateway.models == ["mock-mini", "mock-strong"]
    assert stack.rows[-1]["model"] == "mock-strong"
    assert stack.redis.data[FALLBACK_COUNTER_KEY] == 1


def test_provider_failures_are_counted_by_reason(stack):
    stack.gateway.reply("mock-mini", fail(429))
    stack.gateway.reply("mock-strong", fail(503))
    stack.chat(STANDARD)
    assert stack.redis.hashes[FAILURES_KEY] == {"provider_429": 1, "provider_5xx": 1}


def test_client_error_does_not_fall_back_or_trip_breaker(stack):
    stack.gateway.reply("mock-mini", fail(400))
    r = stack.chat(STANDARD)
    assert r["content"] == config.FALLBACK_GATEWAY_ANSWER
    assert stack.gateway.models == ["mock-mini"]        # strong would fail the same way
    assert breaker.health("mock-mini") == "ok"


def test_all_models_down_gives_controlled_error(stack):
    stack.gateway.reply("mock-mini", fail(503))
    stack.gateway.reply("mock-strong", fail(503))
    r = stack.chat(STANDARD)
    assert r["content"] == config.FALLBACK_GATEWAY_ANSWER
    row = stack.rows[-1]
    assert row["http_status"] == 503 and row["cost_usd"] is None   # unknown is not free


def test_escalation_failure_hands_off_without_downgrade(stack):
    stack.gateway.reply("mock-strong", fail(503))
    r = stack.chat(ESCALATION)
    assert r["content"] == config.HANDOFF_ANSWER
    assert stack.gateway.models == ["mock-strong"]      # never downgrade to mini
