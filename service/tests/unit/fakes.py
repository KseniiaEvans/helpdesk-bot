"""Test doubles for the service's external systems, plus the messages tests send.

The service's own logic (router, guardrails, cache, breaker, tools, cost) runs as is;
only what lives behind the network in production is replaced.
"""
from contextlib import asynccontextmanager

from app.llm.budget import BudgetDecision
from app.llm.gateway import CallResult
from app.llm.routing import BudgetMode

# Messages with a known route (see router.classify)
FAQ = "Як скинути пароль?"                            # faq tier: mock-mini -> mock-strong
STANDARD = "Розкажіть про тарифи"                     # standard tier: mock-mini -> mock-strong
ESCALATION = "Хочу повернути гроші, це терміново"      # escalation tier: mock-strong only

PROMPT = {"name": "support-system", "version": "v2", "body": "You are a support assistant."}


class FakeRedis:
    """In-memory dict with the Redis commands the service uses."""

    def __init__(self, data=None, hashes=None):
        self.data, self.hashes, self.ttl = dict(data or {}), dict(hashes or {}), {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.data:
            return None
        self.data[key], self.ttl[key] = value, ex
        return True

    async def incr(self, key):
        self.data[key] = int(self.data.get(key, 0)) + 1
        return self.data[key]

    async def delete(self, key):
        return 1 if self.data.pop(key, None) is not None else 0

    async def hincrby(self, key, field, amount):
        h = self.hashes.setdefault(key, {})
        h[field] = int(h.get(field, 0)) + amount
        return h[field]

    async def hgetall(self, key):
        return dict(self.hashes.get(key, {}))


class BrokenRedis:
    """Every command fails as if Redis were down."""

    def __getattr__(self, name):
        async def down(*args, **kwargs):
            raise ConnectionError("redis down")
        return down


class FakePool:
    """Stands in for AsyncConnectionPool. No real connection is needed:
    the tests replace every function that runs SQL."""

    @asynccontextmanager
    async def connection(self):
        yield None


class FakeGateway:
    """Replaces app.api.chat.call_gateway.

    Each model has a queue of replies; the last reply repeats until replaced.
    A call to a model without a scripted reply fails the test, so an
    unexpected fallback is visible.
    """

    def __init__(self):
        self.calls = []      # (model, text that reached the model)
        self._replies = {}

    def reply(self, model, *results):
        self._replies.setdefault(model, []).extend(results)

    @property
    def models(self):
        return [model for model, _ in self.calls]

    async def __call__(self, http, gateway_url, model, system, user, request_id):
        self.calls.append((model, user))
        queue = self._replies.get(model)
        if not queue:
            raise AssertionError(f"unexpected call to {model}")
        return queue.pop(0) if len(queue) > 1 else queue[0]


class FakeBudget:
    """BudgetPolicy with a fixed mode and no spend query."""

    def __init__(self, mode=BudgetMode.NORMAL):
        self.mode = mode

    async def decide(self):
        return BudgetDecision(self.mode, 0.0, 5.0, 0.0, f"test:{self.mode.value}")


def ok(answer, prompt_tokens=100, completion_tokens=50):
    return CallResult(ok=True, status=200, answer=answer, finish_reason="stop",
                      resolved_model="fake", prompt_tokens=prompt_tokens,
                      completion_tokens=completion_tokens)


def fail(status):
    """status=0 means no response at all (timeout); otherwise a provider HTTP error."""
    if status == 0:
        return CallResult(ok=False, status=0, error_type="timeout", error="fake timeout")
    return CallResult(ok=False, status=status, error_type="http_error", error=f"fake {status}")


def tool_call(name, answer="", arguments="{}", finish_reason="tool_calls"):
    return CallResult(ok=True, status=200, answer=answer, finish_reason=finish_reason,
                      resolved_model="fake", prompt_tokens=100, completion_tokens=20,
                      tool_calls=[{"id": f"call_{name}", "type": "function",
                                   "function": {"name": name, "arguments": arguments}}])
