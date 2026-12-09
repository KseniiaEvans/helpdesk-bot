"""Fixtures for unit tests: the service app wired to fake gateway, Postgres and Redis."""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.tools import approvals
from app.llm import breaker
from app import db
from app import main
from app.api import chat as chat_api

from .fakes import PROMPT, FakeBudget, FakeGateway, FakePool, FakeRedis


@pytest.fixture
def stack(monkeypatch):
    """The service with fakes. Tests script the gateway and inspect what the service wrote.

    rows           - rows /chat wrote to the requests table
    created        - approvals /chat passed to approvals.create
    approval_reply - what approvals.create returns: (id, state, result)
    """
    s = SimpleNamespace(gateway=FakeGateway(), redis=FakeRedis(), rows=[], created=[],
                        approval_reply=("ab12cd34", "created", None))

    async def get_active_prompt(conn, name):
        return dict(PROMPT)

    async def log_request(conn, request_id, conversation_id=None, **fields):
        s.rows.append({"request_id": request_id, **fields})

    async def create_approval(conn, **kwargs):
        s.created.append(kwargs)
        return s.approval_reply

    monkeypatch.setattr(chat_api, "call_gateway", s.gateway)
    monkeypatch.setattr(db, "get_active_prompt", get_active_prompt)
    monkeypatch.setattr(db, "log_request", log_request)
    monkeypatch.setattr(approvals, "create", create_approval)
    monkeypatch.setattr(breaker, "_breakers", {})     # breaker state lives in process memory

    main.app.state.http = None                        # the gateway is fake, no client needed
    main.app.state.redis = s.redis
    main.app.state.db = FakePool()
    main.app.state.budget = FakeBudget()

    # no `with`: the lifespan with real Postgres and Redis does not start
    s.client = TestClient(main.app)

    def chat(text):
        r = s.client.post("/chat", json={"message": text})
        assert r.status_code == 200
        return r.json()

    s.chat = chat
    return s
