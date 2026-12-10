"""Response cache: only cacheable FAQ intents; failures, fallback and tool answers are never cached."""
from dataclasses import replace

import pytest

from app import config
from app.cache.response import RESPONSE_PREFIX, cache_key
from app.llm import routing
import json
import time

from .fakes import ESCALATION, FAQ, STANDARD, PROMPT, fail, ok, tool_call


def cached_keys(redis):
    return [k for k in redis.data if k.startswith(RESPONSE_PREFIX)]


def test_repeated_question_is_served_from_cache(stack):
    stack.gateway.reply("mock-mini", ok("Відкрийте сторінку входу"))
    stack.chat(FAQ)
    r = stack.chat("  як   скинути ПАРОЛЬ? ")          # same key after normalization
    assert r["content"] == "Відкрийте сторінку входу"
    assert stack.gateway.models == ["mock-mini"]        # the model was called only once
    hit = stack.rows[-1]
    assert (hit["cache_status"], hit["cost_usd"], hit["prompt_tokens"]) == ("hit", 0, 0)
    assert stack.redis.data["cache:hits"] == 1


@pytest.mark.parametrize("message, model", [(STANDARD, "mock-mini"), (ESCALATION, "mock-strong")])
def test_only_faq_answers_are_cached(stack, message, model):
    stack.gateway.reply(model, ok("Відповідь"))
    stack.chat(message)
    stack.chat(message)
    assert len(stack.gateway.calls) == 2                # no cache for non-FAQ tiers
    assert cached_keys(stack.redis) == []
    assert stack.rows[-1]["cache_status"] is None       # the cache was not consulted
    assert "cache:misses" not in stack.redis.data       # hit ratio counts FAQ lookups only


def test_faq_intent_marked_not_cacheable_is_not_cached(stack, monkeypatch):
    spec = routing.FAQ_INTENTS["reset_password"]
    monkeypatch.setitem(routing.FAQ_INTENTS, "reset_password", replace(spec, cacheable=False))
    stack.gateway.reply("mock-mini", ok("Відкрийте сторінку входу"))
    stack.chat(FAQ)
    stack.chat(FAQ)
    assert len(stack.gateway.calls) == 2
    assert cached_keys(stack.redis) == []
    assert stack.rows[-1]["tier"] == "faq"              # still routed as FAQ...
    assert stack.rows[-1]["cache_status"] is None       # ...but the cache was not consulted


def test_failed_answer_is_not_cached(stack):
    stack.gateway.reply("mock-mini", fail(503), ok("Тепер працює"))
    stack.gateway.reply("mock-strong", fail(503))
    assert stack.chat(FAQ)["content"] == config.FALLBACK_GATEWAY_ANSWER
    assert stack.chat(FAQ)["content"] == "Тепер працює"   # the stub answer was not cached


def test_fallback_model_answer_is_not_cached(stack):
    # a lookup always builds the key from the route's primary model, so an answer
    # of the fallback model would be stored where nobody reads it
    stack.gateway.reply("mock-mini", fail(503), ok("Відповідь mini"))
    stack.gateway.reply("mock-strong", ok("Відповідь strong"))
    assert stack.chat(FAQ)["content"] == "Відповідь strong"
    assert cached_keys(stack.redis) == []
    assert stack.chat(FAQ)["content"] == "Відповідь mini"


# finish_reason="stop" together with tool_calls: do not rely on how the provider
# fills finish_reason; an answer with a tool call is never cached, even in the FAQ tier
@pytest.mark.parametrize("finish_reason", ["tool_calls", "stop"])
def test_answer_with_tool_call_is_not_cached(stack, finish_reason):
    stack.gateway.reply("mock-mini", tool_call("lookup_order", "Перевіряю статус…",
                                               finish_reason=finish_reason))
    stack.chat(FAQ)
    stack.chat(FAQ)
    assert len(stack.gateway.calls) == 2


def test_empty_cache_entry_is_a_miss_and_gets_overwritten(stack):
    key = cache_key("mock-mini", PROMPT["body"], FAQ)
    stack.redis.data[key] = json.dumps({"answer": "", "created_at": time.time(), "ttl_s": 3600})
    stack.gateway.reply("mock-mini", ok("Відкрийте сторінку входу"))
    assert stack.chat(FAQ)["content"] == "Відкрийте сторінку входу"
    assert json.loads(stack.redis.data[key])["answer"] == "Відкрийте сторінку входу"