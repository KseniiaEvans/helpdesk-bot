# Сервіс — це наш control plane. LiteLLM тільки ходить у модель, а рішення
# (яку модель брати, коли ретраїти, скільки коштує) робимо тут.
# MODEL=mock — дефолт, грошей не треба. MODEL=gpt-5-mini або claude-haiku + ключ у gateway/.env — реальна модель.

import os
import time
import uuid
from decimal import Decimal
from datetime import date

import httpx
import psycopg
from fastapi import FastAPI
from pydantic import BaseModel

# налаштування беремо з оточення (задаються в docker-compose.yml)
GATEWAY = os.getenv("GATEWAY_URL", "http://gateway:4000")
DB_CONN = os.getenv("DB_CONN", "host=postgres dbname=llmops user=llmops password=llmops")
DEFAULT_MODEL = os.getenv("MODEL", "mock")
SUPPORT_ASSISTANT_PROMPT_NAME = os.getenv("SUPPORT_ASSISTANT_PROMPT_NAME", "support-system")

app = FastAPI()

def format_version_id(name: str, major: int, minor: int, release_date: date) -> str:
    return f"{name}-v{major}.{minor}-{release_date:%Y%m%d}"


class ChatIn(BaseModel):
    message: str


@app.on_event("startup")
async def startup() -> None:
    # один HTTP-клієнт на весь сервіс (аналог IHttpClientFactory)
    app.state.http = httpx.AsyncClient(timeout=60.0)


@app.on_event("shutdown")
async def shutdown() -> None:
    await app.state.http.aclose()


@app.post("/chat")
async def chat(body: ChatIn):
    request_id = uuid.uuid4()
    started_at = time.perf_counter()

    # guardrails (W4): тут перевірити вхід на PII / інʼєкції. поки нічого.
    # TODO(student, W4)

    # routing (W2): поки одна модель, а треба обирати за задачею
    model = DEFAULT_MODEL  # TODO(student, W2)

    # промпт (W1): захардкодили — має братися з реєстру (таблиця prompts) з версією
    system_prompt = get_active_prompt(db, SUPPORT_ASSISTANT_PROMPT_NAME)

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
    prompt_tokens = completion_tokens = status = 0  # 0 = відповіді не було
    try:
        response = await app.state.http.post(
            f"{GATEWAY}/v1/chat/completions", json=payload
        )
        status = response.status_code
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
    except Exception:
        # мережа/gateway недоступні або відповідь не розпарсилась (status лишиться 0/5xx).
        # TODO(student, W4): тут краще graceful degradation
        answer = "Сервіс тимчасово недоступний."

    latency_ms = int((time.perf_counter() - started_at) * 1000)

    # cost (W2): порахувати tokens * ціна і покласти в cost_usd
    cost_usd: Decimal | None = None  # TODO(student, W2)

    # лог кожного запиту — з цього живе observability (W1) і cost (W2)
    await log_request(
        request_id, model, latency_ms, prompt_tokens, completion_tokens, cost_usd, status
    )

    return {
        "request_id": str(request_id),
        "content": answer,
        "tool": tool_call,
        "latency_ms": latency_ms,
    }


# ці ендпоінти читає готова консоль. поверни потрібну форму — картки оживуть.
@app.get("/health")  # ліфнес, не для консолі
async def health():
    return {"status": "ok"}


@app.get("/observability")  # W5: { p95_ms, requests, cache_hit_pct, error_rate_pct, fallback_events }
async def observability():
    return {"todo": "aggregate from requests table"}


@app.get("/cost")  # W2/W5: { today_usd, budget_usd }
async def cost():
    return {"todo": "sum cost_usd for today + budget"}


@app.get("/prompts")  # W1/W2: [ { name, version, active } ]
async def list_prompts() -> list[dict]:
    try:
        async with await psycopg.AsyncConnection.connect(
            DB_CONN, row_factory=psycopg.rows.dict_row
        ) as db:
            cur = await db.execute(
                """
                SELECT name, version, active
                FROM prompts
                ORDER BY created_at DESC;
                """
            )
            return await cur.fetchall()
    except psycopg.Error as e:
        print(f"[list_prompts] db error: {e!r}", flush=True)
        raise FastAPI.HTTPException(status_code=503, detail="prompt registry unavailable")

async def get_active_prompt(db: psycopg.AsyncConnection, name: str) -> dict | None:
    cur = await db.execute(
        """
        SELECT name, version, body
        FROM prompts
        WHERE name = %s AND active = true
        LIMIT 1;
        """,
        (name,),
    )
    return await cur.fetchone()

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
    latency: int,
    prompt_tokens: int,
    completion_tokens: int,
    cost: Decimal | None,
    status: int,
) -> None:
    try:
        async with await psycopg.AsyncConnection.connect(DB_CONN) as db:
            await db.execute(
                "INSERT INTO requests (request_id, model, latency_ms, prompt_tokens, "
                "completion_tokens, cost_usd, status) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (request_id, model, latency, prompt_tokens, completion_tokens, cost, str(status)),
            )
    except Exception as e:
        print(f"[log_request] failed: {e!r}", flush=True)  # не валимо запит через лог
