import asyncio
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import tools
from tools import (ToolCategory, ToolSpec, ToolStatus, action_key,
                   fill_missing_args, run_tool)


class FakeRedis:
    def __init__(self):
        self.data, self.ttl = {}, {}

    async def get(self, k):
        return self.data.get(k)

    async def set(self, k, v, nx=False, ex=None):
        if nx and k in self.data:
            return None
        self.data[k], self.ttl[k] = v, ex
        return True

    async def incr(self, k):
        self.data[k] = int(self.data.get(k, 0)) + 1
        return self.data[k]

    async def delete(self, k):
        return 1 if self.data.pop(k, None) is not None else 0


class BrokenRedis:
    async def get(self, *a, **k):
        raise ConnectionError("redis down")

    async def set(self, *a, **k):
        raise ConnectionError("redis down")


def run(coro):
    return asyncio.run(coro)


# ---------- інструменти ----------

def test_lookup_order_returns_status():
    res = run(run_tool("lookup_order", {"order_id": "123"}))
    assert res.status is ToolStatus.OK
    assert "#123" in res.text and "статус" in res.text


def test_unknown_tool_is_not_executed():
    assert run(run_tool("delete_everything", {})).status is ToolStatus.UNKNOWN_TOOL


def test_timeout_is_handled_branch(monkeypatch):
    async def slow(args):
        await asyncio.sleep(1)
        return "too late"

    spec = ToolSpec("slow_tool", ToolCategory.READ, 0.05, {}, slow, timeout_message="таймаут!")
    monkeypatch.setitem(tools.TOOLS, "slow_tool", spec)
    res = run(run_tool("slow_tool", {}))
    assert res.status is ToolStatus.TIMEOUT
    assert res.text == "таймаут!"   # береться з ToolSpec, а не захардкожено в main.py


# ---------- аргументи ----------

def test_order_id_taken_from_message():
    assert fill_missing_args("lookup_order", {}, "Де моє замовлення #123?") == {"order_id": "123"}


def test_model_args_are_not_overwritten():
    assert fill_missing_args("lookup_order", {"order_id": "9"}, "#123")["order_id"] == "9"


def test_missing_order_id_is_rejected_not_executed():
    res = run(run_tool("lookup_order", {}))
    assert res.status is ToolStatus.INVALID_ARGS


def test_invalid_json_args_are_rejected():
    assert run(run_tool("lookup_order", None)).status is ToolStatus.INVALID_ARGS


def test_wrong_type_is_rejected():
    assert run(run_tool("lookup_order", {"order_id": 123})).status is ToolStatus.INVALID_ARGS


# ---------- ідемпотентність ----------

def test_same_key_gives_same_ticket():
    r = FakeRedis()
    t1 = run(run_tool("create_ticket", {"subject": "x"}, idem_key="abc", redis=r))
    t2 = run(run_tool("create_ticket", {"subject": "x"}, idem_key="abc", redis=r))
    assert t1.text == t2.text


def test_different_key_gives_new_ticket():
    r = FakeRedis()
    t1 = run(run_tool("create_ticket", {"subject": "x"}, idem_key="abc", redis=r))
    t2 = run(run_tool("create_ticket", {"subject": "x"}, idem_key="xyz", redis=r))
    assert t1.text != t2.text


def test_idempotency_record_has_ttl():
    r = FakeRedis()
    run(run_tool("create_ticket", {"subject": "x"}, idem_key="abc", redis=r))
    assert r.ttl["idem:create_ticket:abc"] == tools.IDEM_TTL_S


def test_concurrent_same_key_executes_once(monkeypatch):
    calls = 0

    async def slow_ticket(args):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return f"тікет #{calls}"

    spec = ToolSpec("slow_ticket", ToolCategory.SIDE_EFFECT, 1.0, {}, slow_ticket)
    monkeypatch.setitem(tools.TOOLS, "slow_ticket", spec)
    r = FakeRedis()

    async def double_click():
        return await asyncio.gather(
            run_tool("slow_ticket", {}, idem_key="k", redis=r),
            run_tool("slow_ticket", {}, idem_key="k", redis=r),
        )

    a, b = run(double_click())
    assert calls == 1
    assert {a.status, b.status} == {ToolStatus.OK, ToolStatus.IN_PROGRESS}


def test_timeout_keeps_action_locked(monkeypatch):
    async def hang(args):
        await asyncio.sleep(1)
        return "never"

    spec = ToolSpec("hang", ToolCategory.SIDE_EFFECT, 0.05, {}, hang)
    monkeypatch.setitem(tools.TOOLS, "hang", spec)
    r = FakeRedis()
    first = run(run_tool("hang", {}, idem_key="k", redis=r))
    second = run(run_tool("hang", {}, idem_key="k", redis=r))
    assert first.status is ToolStatus.TIMEOUT
    assert second.status is ToolStatus.IN_PROGRESS   # не виконуємо вдруге — результат невідомий


def test_side_effect_fails_closed_when_redis_down():
    res = run(run_tool("create_ticket", {"subject": "x"}, idem_key="k", redis=BrokenRedis()))
    assert res.status is ToolStatus.UNAVAILABLE


def test_side_effect_fails_closed_without_store():
    res = run(run_tool("create_ticket", {"subject": "x"}, idem_key="k", redis=None))
    assert res.status is ToolStatus.UNAVAILABLE


def test_read_tool_works_when_redis_down():
    res = run(run_tool("lookup_order", {"order_id": "1"}, redis=BrokenRedis()))
    assert res.status is ToolStatus.OK


def test_action_key_uses_message_only_without_args():
    a = action_key("c1", "create_ticket", {}, "refund for order 1")
    b = action_key("c1", "create_ticket", {}, "refund for order 2")
    assert a != b
    c = action_key("c1", "lookup_order", {"order_id": "1"}, "де замовлення #1")
    d = action_key("c1", "lookup_order", {"order_id": "1"}, "а де ж моє замовлення 1?")
    assert c == d

