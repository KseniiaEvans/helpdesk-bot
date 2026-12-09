"""Human in the loop: side-effect tools wait for an operator; only approve executes them."""
import asyncio
import uuid

import pytest

from app.tools import approvals
from app import config
from app.tools import runtime
from app.tools.runtime import ToolCategory, ToolSpec, ToolStatus, run_tool

from .fakes import ESCALATION, FakeRedis, tool_call


def test_run_tool_refuses_side_effect_without_approval(monkeypatch):
    assert runtime.TOOLS["create_ticket"].requires_approval   # tickets only go through HITL
    calls = 0

    async def ticket(args):
        nonlocal calls
        calls += 1
        return "тікет #1"

    spec = ToolSpec("gated_ticket", ToolCategory.SIDE_EFFECT, 1.0, {}, ticket,
                    requires_approval=True)
    monkeypatch.setitem(runtime.TOOLS, "gated_ticket", spec)
    r = FakeRedis()
    res = asyncio.run(run_tool("gated_ticket", {}, idem_key="k", redis=r))
    assert res.status is ToolStatus.NEEDS_APPROVAL
    assert calls == 0 and r.data == {}   # handler not called, key not claimed


def test_chat_creates_approval_instead_of_ticket(stack):
    stack.gateway.reply("mock-strong", tool_call("create_ticket", "Створюю тікет."))
    r = stack.chat(ESCALATION)
    assert r["tool"] == "create_ticket"
    assert "очікує підтвердження оператора, id=ab12cd34" in r["content"]
    assert stack.created[-1]["action"] == "create_ticket"
    assert stack.created[-1]["args"] == {"subject": ESCALATION}
    assert not any(k.startswith("idem:") for k in stack.redis.data)   # no ticket was created


@pytest.mark.parametrize("state, result, expected", [
    ("created", None, "очікує підтвердження оператора, id=ab12cd34"),
    ("pending", None, "очікує підтвердження оператора, id=ab12cd34"),
    ("executing", None, "вже обробляється, id=ab12cd34"),
    ("approved", "тікет #T-1a2b", "вже опрацьовано: тікет #T-1a2b"),
    ("rejected", "дублікат", "оператор відхилив це звернення: дублікат"),
    ("failed", "таймаут", config.HANDOFF_ANSWER),
])
def test_repeated_request_reports_approval_state(stack, state, result, expected):
    stack.approval_reply = ("ab12cd34", state, result)
    stack.gateway.reply("mock-strong", tool_call("create_ticket", "Створюю тікет."))
    assert expected in stack.chat(ESCALATION)["content"]


def test_approve_executes_the_tool_and_stores_the_result(stack, monkeypatch):
    finished = []

    async def claim(conn, approval_id, actor):
        return {"id": approval_id, "action": "create_ticket",
                "args": {"subject": "Повернення коштів"}, "request_id": uuid.uuid4()}

    async def finish(conn, approval_id, *, ok, result):
        finished.append((approval_id, ok, result))

    monkeypatch.setattr(approvals, "claim", claim)
    monkeypatch.setattr(approvals, "finish", finish)

    r = stack.client.post("/approvals/ab12cd34/approve", headers={"X-Actor": "oncall"})
    assert r.status_code == 200
    body = r.json()
    assert body["state"] == "approved" and body["result"].startswith("тікет #T-")
    assert finished == [("ab12cd34", True, body["result"])]


def test_approve_of_unknown_or_finished_request_is_404(stack, monkeypatch):
    async def claim(conn, approval_id, actor):
        return None

    monkeypatch.setattr(approvals, "claim", claim)
    assert stack.client.post("/approvals/nope/approve").status_code == 404
