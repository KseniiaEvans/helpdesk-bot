"""Tier routing, request logging and the daily budget policy."""
import pytest

from app import config, main
from app.llm.routing import BudgetMode, route

from .fakes import ESCALATION, FAQ, STANDARD, FakeBudget, fail, ok


# "mock" takes the tier routes, any other model the explicit-model branch of route()
@pytest.mark.parametrize("default_model", ["mock", "gemini-3.8-flash"])
@pytest.mark.parametrize("message, cacheable", [(FAQ, True), (STANDARD, False), (ESCALATION, False)])
def test_route_sets_cacheable_for_mock_and_explicit_model(default_model, message, cacheable):
    decision = route(message, BudgetMode.NORMAL, default_model=default_model)
    assert decision.cacheable is cacheable


@pytest.mark.parametrize("message, tier, model", [
    (FAQ, "faq", "mock-mini"),
    (STANDARD, "standard", "mock-mini"),
    (ESCALATION, "escalation", "mock-strong"),
])
def test_message_is_routed_by_tier(stack, message, tier, model):
    stack.gateway.reply(model, ok("Відповідь"))
    stack.chat(message)
    assert stack.gateway.models == [model]
    assert stack.rows[-1]["tier"] == tier


def test_answer_is_logged_with_prompt_version_and_cost(stack):
    stack.gateway.reply("mock-mini", ok("Відкрийте сторінку входу"))
    r = stack.chat(FAQ)
    assert (r["content"], r["prompt_version"]) == ("Відкрийте сторінку входу", "v2")
    row = stack.rows[-1]
    assert (row["model"], row["prompt_version"], row["cache_status"], row["http_status"]) == \
        ("mock-mini", "v2", "miss", 200)
    assert row["cost_usd"] > 0


def test_economy_mode_drops_the_expensive_fallback(stack):
    main.app.state.budget = FakeBudget(BudgetMode.ECONOMY)
    stack.gateway.reply("mock-mini", fail(503))
    r = stack.chat(STANDARD)
    assert r["content"] == config.FALLBACK_GATEWAY_ANSWER
    assert stack.gateway.models == ["mock-mini"]        # no fallback to mock-strong


def test_hard_stop_answers_without_calling_the_model(stack):
    main.app.state.budget = FakeBudget(BudgetMode.HARD_STOP)
    r = stack.chat(STANDARD)
    assert r["content"] == config.FALLBACK_BUDGET_ANSWER
    assert stack.gateway.calls == []
