"""Tool runtime: argument handling, validation, timeouts, and a tool called from /chat."""
import asyncio
import pytest 

from app import config
from app.tools import runtime
from app.tools.runtime import ToolCategory, ToolSpec, ToolStatus, fill_missing_args, run_tool

from .fakes import BrokenRedis, tool_call


def test_lookup_order_returns_status():
    res = asyncio.run(run_tool("lookup_order", {"order_id": "123"}))
    assert res.status is ToolStatus.OK
    assert "#123" in res.text and "статус" in res.text


def test_unknown_tool_is_not_executed():
    assert asyncio.run(run_tool("delete_everything", {})).status is ToolStatus.UNKNOWN_TOOL


def test_tool_timeout_returns_message_from_spec(monkeypatch):
    async def slow(args):
        await asyncio.sleep(1)
        return "too late"

    spec = ToolSpec("slow_tool", ToolCategory.READ, 0.05, {}, slow,
                    requires_approval=False, timeout_message="таймаут!")
    monkeypatch.setitem(runtime.TOOLS, "slow_tool", spec)
    res = asyncio.run(run_tool("slow_tool", {}))
    assert res.status is ToolStatus.TIMEOUT
    assert res.text == "таймаут!"   # taken from ToolSpec, not hardcoded in the chat handler


def test_read_tool_works_when_redis_down():
    res = asyncio.run(run_tool("lookup_order", {"order_id": "1"}, redis=BrokenRedis()))
    assert res.status is ToolStatus.OK


# ---------- arguments ----------

def test_order_id_is_taken_from_message():
    assert fill_missing_args("lookup_order", {}, "Де моє замовлення #123?") == {"order_id": "123"}


def test_model_args_are_not_overwritten():
    assert fill_missing_args("lookup_order", {"order_id": "9"}, "#123")["order_id"] == "9"


def test_missing_order_id_is_rejected_not_executed():
    assert asyncio.run(run_tool("lookup_order", {})).status is ToolStatus.INVALID_ARGS


def test_unparsable_args_are_rejected():
    assert asyncio.run(run_tool("lookup_order", None)).status is ToolStatus.INVALID_ARGS


def test_wrong_arg_type_is_rejected():
    res = asyncio.run(run_tool("lookup_order", {"order_id": 123}))
    assert res.status is ToolStatus.INVALID_ARGS


# ---------- tools in /chat ----------

def test_chat_runs_read_tool_and_appends_its_result(stack):
    stack.gateway.reply("mock-mini", tool_call("lookup_order", "Перевіряю статус…"))
    r = stack.chat("Де моє замовлення #555?")
    assert r["tool"] == "lookup_order"
    assert "#555" in r["content"] and "оплачено" in r["content"]

@pytest.mark.xfail(strict=True, reason="P1-8: empty reply, fixed by the tool loop")
def test_unknown_tool_without_text_gets_safe_answer(stack):
    # run_tool returns UNKNOWN_TOOL with no text; the user must not get an empty reply
    stack.gateway.reply("mock-mini", tool_call("delete_everything", ""))
    r = stack.chat("Де моє замовлення #555?")
    assert r["content"] == config.GARBAGE_ANSWER
    assert stack.rows[-1]["http_status"] == 502        # counted in the error rate
