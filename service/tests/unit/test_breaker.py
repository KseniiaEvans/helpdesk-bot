"""Circuit breaker: a failing model is skipped, and a probe request closes the breaker."""
from app.llm import breaker

from .fakes import STANDARD, fail, ok


def test_breaker_skips_model_after_threshold(stack):
    stack.gateway.reply("mock-mini", fail(503))
    stack.gateway.reply("mock-strong", ok("Відповідь сильної моделі"))
    for i in range(breaker.FAIL_THRESHOLD):
        stack.chat(f"{STANDARD} {i}")
    assert breaker.health("mock-mini") == "degraded"
    stack.gateway.calls.clear()
    r = stack.chat(f"{STANDARD} після")
    assert r["content"] == "Відповідь сильної моделі"
    assert stack.gateway.models == ["mock-strong"]      # mini is skipped without an attempt


def test_breaker_probe_closes_it_after_recovery(stack, monkeypatch):
    monkeypatch.setattr(breaker, "PROBE_EVERY_S", 0.0)  # allow the probe request right away
    stack.gateway.reply("mock-mini", *[fail(503)] * breaker.FAIL_THRESHOLD, ok("mini знову працює"))
    stack.gateway.reply("mock-strong", ok("Відповідь сильної моделі"))
    for i in range(breaker.FAIL_THRESHOLD):
        stack.chat(f"{STANDARD} {i}")
    r = stack.chat(f"{STANDARD} після")
    assert r["content"] == "mini знову працює"
    assert breaker.health("mock-mini") == "ok"
