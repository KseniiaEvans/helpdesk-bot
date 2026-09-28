# Сервіс — це наш control plane. LiteLLM тільки ходить у модель, а рішення
# (яку модель брати, коли ретраїти, скільки коштує) робимо тут.
# MODEL=mock — дефолт, грошей не треба. MODEL=gpt-5-mini або claude-haiku + ключ у gateway/.env — реальна модель.

import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal

import httpx
import psycopg
from fastapi import FastAPI, HTTPException, Response, status
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# config — налаштування беремо з оточення (задаються в docker-compose.yml)
# ---------------------------------------------------------------------------
GATEWAY = os.getenv("GATEWAY_URL", "http://gateway:4000")
DB_CONN = os.getenv("DB_CONN", "host=postgres dbname=llmops user=llmops password=llmops")
DEFAULT_MODEL = os.getenv("MODEL", "mock")
SUPPORT_ASSISTANT_PROMPT_NAME = os.getenv("SUPPORT_ASSISTANT_PROMPT_NAME", "support-system")

# structured logging: один JSON-рядок на подію → `docker compose logs service | jq`
logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("service")


def log_event(event: str, **fields) -> None:
    logger.info(json.dumps({"event": event, **fields}, default=str))


# ---------------------------------------------------------------------------
# app + lifespan — спільні ресурси на весь сервіс
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    # один HTTP-клієнт (аналог IHttpClientFactory) і один пул конектів до Postgres
    app.state.http = httpx.AsyncClient(timeout=60.0)
    app.state.db = AsyncConnectionPool(
        DB_CONN, min_size=1, max_size=10, open=False, kwargs={"row_factory": dict_row}
    )
    await app.state.db.open()  # не чекає БД — сервіс підніметься навіть якщо Postgres ще стартує
    yield
    await app.state.db.close()
    await app.state.http.aclose()


app = FastAPI(title="Helpdesk LLM service", version="0.1.0", lifespan=lifespan)


# ---------------------------------------------------------------------------
# schemas — контракт API (видно у /docs)
# ---------------------------------------------------------------------------
class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)


class ChatOut(BaseModel):
    request_id: uuid.UUID
    content: str
    tool: str | None = None
    latency_ms: int


class PromptOut(BaseModel):
    name: str
    version: str
    active: bool


# ---------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------
@app.post("/chat", response_model=ChatOut)
async def chat(body: ChatIn, response: Response) -> ChatOut:
    request_id = uuid.uuid4()
    response.headers["X-Request-ID"] = str(request_id)
    started_at = time.perf_counter()

    # guardrails (W4): тут перевірити вхід на PII / інʼєкції. поки нічого.
    # TODO(student, W4)

    # routing (W2): поки одна модель, а треба обирати за задачею
    model = DEFAULT_MODEL  # TODO(student, W2)

    # промпт (W1): активна версія з реєстру (таблиця prompts)
    system_prompt = "You are a support assistant.";  # TODO(student, W1)

    # cache (W3): перед викликом глянути в Redis — раптом вже відповідали
    # TODO(student, W3)

    # fallback (W4): якщо тут 429/5xx — піти на іншого провайдера. поки один виклик.
    # TODO(student, W4)
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": body.message},
        ],
    }

    answer = ""
    tool_call = None
    error = None
    prompt_tokens = 0
    completion_tokens = 0
    http_status = 0  # 0 = відповіді не було

    try:
        response = await app.state.http.post(
            f"{GATEWAY}/v1/chat/completions",
            json=payload,
            headers={"X-Request-ID": str(request_id)},  # наскрізний ID до gateway
        )
        http_status = response.status_code
        data = response.json()

        message = data["choices"][0]["message"]
        answer = message.get("content") or ""

        # tools + HITL (W3/W4): якщо модель попросила інструмент — виконати;
        # перед незворотною дією (створити тікет) спитати людину. поки лише читаємо назву.
        # TODO(student, W3/W4)
        tools = message.get("tool_calls")
        if isinstance(tools, list) and tools:
            tool_call = tools[0]["function"]["name"]

        usage = data["usage"]
        prompt_tokens = int(usage["prompt_tokens"])
        completion_tokens = int(usage["completion_tokens"])
    except Exception as e:
        # мережа/gateway недоступні або відповідь не розпарсилась (status лишиться 0/5xx).
        # TODO(student, W4): тут краще graceful degradation
        error = repr(e)
        answer = "Сервіс тимчасово недоступний."

    latency_ms = int((time.perf_counter() - started_at) * 1000)

    # cost (W2): порахувати tokens * ціна і покласти в cost_usd
    cost_usd = None  # TODO(student, W2)

    # лог кожного запиту: stdout (JSON) + рядок у requests — з цього живе observability (W1) і cost (W2)
    log_event(
        "llm_request",
        request_id=request_id,
        model=model,
        status=http_status,
        latency_ms=latency_ms,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        error=error,
    )
    await log_request(
        request_id, model, latency_ms,
        prompt_tokens, completion_tokens, cost_usd, http_status,
    )

    return ChatOut(
        request_id=request_id,
        content=answer,
        tool=tool_call,
        latency_ms=latency_ms
    )


@app.get("/health")  # ліфнес, не для консолі
async def health():
    return {"status": "ok"}


@app.get("/observability")  # W5: { p95_ms, requests, cache_hit_pct, error_rate_pct, fallback_events }
async def observability():
    return {"todo": "aggregate from requests table"}


@app.get("/cost")  # W2/W5: { today_usd, budget_usd }
async def cost():
    return {"todo": "sum cost_usd for today + budget"}


@app.get("/prompts", response_model=list[PromptOut])  # W1/W2: [ { name, version, active } ]
async def list_prompts():
    return []

@app.get("/providers")  # W5: { providers: [ { name, status } ] }
async def providers():
    return {"todo": "provider health"}


@app.get("/approvals")  # W4: { pending: [ { id, action } ] }
async def approvals():
    return {"todo": "pending HITL approvals"}


# пише один рядок у requests. якщо лог впав — запит користувача все одно віддаємо.
async def log_request(
    request_id: uuid.UUID,
    model: str,
    latency_ms: int,
    prompt_tokens: int,
    completion_tokens: int,
    cost_usd: Decimal | None,
    http_status: int,
) -> None:
    try:
        async with app.state.db.connection() as conn:
            await conn.execute(
                "INSERT INTO requests (request_id, model, latency_ms, "
                "prompt_tokens, completion_tokens, cost_usd, status) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (request_id, model, latency_ms,
                 prompt_tokens, completion_tokens, cost_usd, str(http_status)),
            )
    except Exception as e:
        log_event("log_request_failed", request_id=request_id, error=repr(e))  # не валимо запит через лог