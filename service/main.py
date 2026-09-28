# Сервіс — це наш control plane. LiteLLM тільки ходить у модель, а рішення
# (яку модель брати, коли ретраїти, скільки коштує) робимо тут.
# MODEL=mock — дефолт, грошей не треба. MODEL=gpt-5-mini або claude-haiku + ключ у gateway/.env — реальна модель.

import json
import logging
import os
import time
import uuid
from pydantic import BaseModel, Field
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal

import httpx
from fastapi import FastAPI, Header, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

import prompt_registry as registry

# ---------------------------------------------------------------------------
# config — налаштування беремо з оточення (задаються в docker-compose.yml)
# ---------------------------------------------------------------------------
GATEWAY = os.getenv("GATEWAY_URL", "http://gateway:4000")
DB_CONN = os.getenv("DB_CONN", "host=postgres dbname=llmops user=llmops password=llmops")
DEFAULT_MODEL = os.getenv("MODEL", "mock")
SUPPORT_ASSISTANT_PROMPT_NAME = os.getenv("SUPPORT_ASSISTANT_PROMPT_NAME", "support-system")
DB_POOL_TIMEOUT_S = float(os.getenv("DB_POOL_TIMEOUT_S", "30"))

# structured logging: один JSON-рядок на подію → `docker compose logs service | jq`
logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("service")


def log_event(event: str, **fields) -> None:
    logger.info(json.dumps({"event": event, **fields}, default=str))


def format_version_id(name: str, major: int, minor: int, release_date: date) -> str:
    return f"{name}-v{major}.{minor}-{release_date:%Y%m%d}"


# ---------------------------------------------------------------------------
# app + lifespan — спільні ресурси на весь сервіс
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    # один HTTP-клієнт (аналог IHttpClientFactory) і один пул конектів до Postgres
    app.state.http = httpx.AsyncClient(timeout=60.0)
    app.state.db = AsyncConnectionPool(
        DB_CONN,
        min_size=1,
        max_size=10,
        open=False,
        timeout=DB_POOL_TIMEOUT_S,
        kwargs={"row_factory": dict_row},
    )
    await app.state.db.open()  # не чекає БД — сервіс підніметься навіть якщо Postgres ще стартує
    yield
    await app.state.db.close()
    await app.state.http.aclose()


app = FastAPI(title="Helpdesk LLM service", version="0.1.0", lifespan=lifespan)


# ---------------------------------------------------------------------------
# exception handlers — одне місце, де помилки БД перетворюються на HTTP-відповідь
# ---------------------------------------------------------------------------
@app.exception_handler(psycopg.OperationalError)  # БД недоступна, обрив, PoolTimeout
async def db_unavailable_handler(request: Request, exc: psycopg.OperationalError):
    log_event(
        "db_error",
        request_id=getattr(request.state, "request_id", None),
        path=request.url.path,
        kind="unavailable",
        error=repr(exc),
    )
    return JSONResponse(status_code=503, content={"detail": "database unavailable"})


@app.exception_handler(psycopg.Error)  # помилка в запиті чи схемі — це баг
async def db_error_handler(request: Request, exc: psycopg.Error):
    log_event(
        "db_error",
        request_id=getattr(request.state, "request_id", None),
        path=request.url.path,
        kind="query",
        error=repr(exc),
    )
    return JSONResponse(status_code=500, content={"detail": "database error"})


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
    prompt_version: str


class PromptOut(BaseModel):
    name: str
    version: str
    active: bool


# ---------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------
@app.post("/chat", response_model=ChatOut)
async def chat(body: ChatIn, request: Request, response: Response) -> ChatOut:
    request_id = uuid.uuid4()
    request.state.request_id = request_id
    response.headers["X-Request-ID"] = str(request_id)
    started_at = time.perf_counter()

    # guardrails (W4): тут перевірити вхід на PII / інʼєкції. поки нічого.
    # TODO(student, W4)

    # routing (W2): поки одна модель, а треба обирати за задачею
    model = DEFAULT_MODEL  # TODO(student, W2)

    # промпт (W1): активна версія з реєстру (таблиця prompts)
    async with app.state.db.connection() as conn: 
        prompt = await registry.get_active_prompt(conn, SUPPORT_ASSISTANT_PROMPT_NAME)

    if prompt is None:
        log_event("prompt_missing", request_id=request_id, prompt_name=SUPPORT_ASSISTANT_PROMPT_NAME)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"no active or fallback prompt '{SUPPORT_ASSISTANT_PROMPT_NAME}'",
        )

    prompt_version = prompt["version"]
    system_prompt = prompt["body"]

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
    tool_call: str | None = None
    error_type: str | None = None
    error: str | None = None
    prompt_tokens = completion_tokens = http_status = 0  # 0 = відповіді не було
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
        if isinstance(tools, list) and tools and isinstance(tools[0], dict):
            tool_call = (tools[0].get("function") or {}).get("name")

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
    cost_usd: Decimal | None = None  # TODO(student, W2)

    # лог кожного запиту: stdout (JSON) + рядок у requests — з цього живе observability (W1) і cost (W2)
    log_event(
        "llm_request",
        request_id=request_id,
        model=model,
        prompt_version=prompt_version,
        status=http_status,
        latency_ms=latency_ms,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        error_type=error_type,
        error=error,
    )
    await log_request(
        request_id, model, prompt_version, latency_ms,
        prompt_tokens, completion_tokens, cost_usd, http_status,
    )

    return ChatOut(
        request_id=request_id,
        content=answer,
        tool=tool_call,
        latency_ms=latency_ms,
        prompt_version=prompt_version,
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
    async with app.state.db.connection() as conn:
        return await registry.get_prompts(conn)


@app.post("/prompts/{version}/activate")
async def activate_prompt(
    version: str,
    x_actor: str | None = Header(default=None),
):
    async with app.state.db.connection() as conn:
        result = await registry.promote_prompt(
            conn, SUPPORT_ASSISTANT_PROMPT_NAME, version, x_actor
        )

    if result["status"] == "not_found":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Prompt version '{version}' not found",
        )

    if result["status"] == "activated":
        log_event(
            "prompt_activated",
            name=SUPPORT_ASSISTANT_PROMPT_NAME,
            from_version=result["from_version"],
            to_version=version,
            actor=x_actor,
        )

    return {"name": SUPPORT_ASSISTANT_PROMPT_NAME, "version": version, **result}


@app.get("/providers")  # W5: { providers: [ { name, status } ] }
async def providers():
    return {"todo": "provider health"}


@app.get("/approvals")  # W4: { pending: [ { id, action } ] }
async def approvals():
    return {"todo": "pending HITL approvals"}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
# пише один рядок у requests. якщо лог впав — запит користувача все одно віддаємо.
async def log_request(
    request_id: uuid.UUID,
    model: str,
    prompt_version: str,
    latency_ms: int,
    prompt_tokens: int,
    completion_tokens: int,
    cost_usd: Decimal | None,
    http_status: int,
) -> None:
    try:
        async with app.state.db.connection() as conn:
            await conn.execute(
                "INSERT INTO requests (request_id, model, prompt_version, latency_ms, "
                "prompt_tokens, completion_tokens, cost_usd, status) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (request_id, model, prompt_version, latency_ms,
                 prompt_tokens, completion_tokens, cost_usd, str(http_status)),
            )
    except Exception as e:
        log_event("log_request_failed", request_id=request_id, error=repr(e))  # не валимо запит через лог