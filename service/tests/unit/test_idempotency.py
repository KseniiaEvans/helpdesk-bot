"""Exactly-once execution of side-effect tools via idempotency keys in Redis.

create_ticket needs operator approval, hence approved=True here,
the same way POST /approvals/{id}/approve calls it.
"""
import asyncio

from app.tools import runtime
from app.tools.runtime import ToolCategory, ToolSpec, ToolStatus, action_key, run_tool

from .fakes import BrokenRedis, FakeRedis


def create_ticket(redis, idem_key):
    return asyncio.run(run_tool("create_ticket", {"subject": "x"}, idem_key=idem_key,
                                redis=redis, approved=True))


def test_same_key_gives_same_ticket():
    r = FakeRedis()
    t1, t2 = create_ticket(r, "abc"), create_ticket(r, "abc")
    assert t1.status is t2.status is ToolStatus.OK
    assert t1.text.startswith("тікет #T-")
    assert t1.text == t2.text


def test_different_key_gives_new_ticket():
    r = FakeRedis()
    assert create_ticket(r, "abc").text != create_ticket(r, "xyz").text


def test_idempotency_record_has_ttl():
    r = FakeRedis()
    create_ticket(r, "abc")
    assert r.ttl["idem:create_ticket:abc"] == runtime.IDEM_TTL_S


def test_concurrent_same_key_executes_once(monkeypatch):
    calls = 0

    async def slow_ticket(args):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return f"тікет #{calls}"

    spec = ToolSpec("slow_ticket", ToolCategory.SIDE_EFFECT, 1.0, {}, slow_ticket,
                    requires_approval=False)
    monkeypatch.setitem(runtime.TOOLS, "slow_ticket", spec)
    r = FakeRedis()

    async def double_click():
        return await asyncio.gather(
            run_tool("slow_ticket", {}, idem_key="k", redis=r),
            run_tool("slow_ticket", {}, idem_key="k", redis=r),
        )

    a, b = asyncio.run(double_click())
    assert calls == 1
    assert {a.status, b.status} == {ToolStatus.OK, ToolStatus.IN_PROGRESS}


def test_timeout_keeps_action_locked(monkeypatch):
    async def hang(args):
        await asyncio.sleep(1)
        return "never"

    spec = ToolSpec("hang", ToolCategory.SIDE_EFFECT, 0.05, {}, hang, requires_approval=False)
    monkeypatch.setitem(runtime.TOOLS, "hang", spec)
    r = FakeRedis()
    first = asyncio.run(run_tool("hang", {}, idem_key="k", redis=r))
    second = asyncio.run(run_tool("hang", {}, idem_key="k", redis=r))
    assert first.status is ToolStatus.TIMEOUT
    assert second.status is ToolStatus.IN_PROGRESS   # outcome unknown: do not run it again


def test_fails_closed_when_redis_down():
    assert create_ticket(BrokenRedis(), "k").status is ToolStatus.UNAVAILABLE


def test_fails_closed_without_store():
    assert create_ticket(None, "k").status is ToolStatus.UNAVAILABLE


def test_action_key_uses_message_only_without_args():
    a = action_key("c1", "create_ticket", {}, "refund for order 1")
    b = action_key("c1", "create_ticket", {}, "refund for order 2")
    assert a != b
    c = action_key("c1", "lookup_order", {"order_id": "1"}, "де замовлення #1")
    d = action_key("c1", "lookup_order", {"order_id": "1"}, "а де ж моє замовлення 1?")
    assert c == d
