"""Response cache: a hit costs nothing; failures and tool answers are never cached."""
import pytest

from app import config

from .fakes import FAQ, STANDARD, fail, ok, tool_call


def test_repeated_question_is_served_from_cache(stack):
    stack.gateway.reply("mock-mini", ok("Відкрийте сторінку входу"))
    stack.chat(FAQ)
    r = stack.chat("  як   скинути ПАРОЛЬ? ")          # same key after normalization
    assert r["content"] == "Відкрийте сторінку входу"
    assert stack.gateway.models == ["mock-mini"]        # the model was called only once
    hit = stack.rows[-1]
    assert (hit["cache_status"], hit["cost_usd"], hit["prompt_tokens"]) == ("hit", 0, 0)
    assert stack.redis.data["cache:hits"] == 1


def test_failed_answer_is_not_cached(stack):
    stack.gateway.reply("mock-mini", fail(503), ok("Тепер працює"))
    stack.gateway.reply("mock-strong", fail(503))
    assert stack.chat(STANDARD)["content"] == config.FALLBACK_GATEWAY_ANSWER
    assert stack.chat(STANDARD)["content"] == "Тепер працює"   # the stub answer was not cached


# finish_reason="stop" together with tool_calls: do not rely on how the provider
# fills finish_reason; an answer with a tool call is never cached
@pytest.mark.parametrize("finish_reason", ["tool_calls", "stop"])
def test_answer_with_tool_call_is_not_cached(stack, finish_reason):
    stack.gateway.reply("mock-mini", tool_call("lookup_order", "Перевіряю статус…",
                                               finish_reason=finish_reason))
    stack.chat("Де моє замовлення #555?")
    stack.chat("Де моє замовлення #555?")
    assert len(stack.gateway.calls) == 2               # order status is never cached
