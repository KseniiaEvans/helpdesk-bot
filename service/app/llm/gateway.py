# Одна спроба виклику моделі через LiteLLM gateway.
# Збій повертається як значення (ok=False), а не як виняток —
# так fallback-ланцюг в api/chat.py вирішує «наступна модель чи стоп» без try.
#
# Що тут НЕ робимо (свідомо): не виконуємо інструменти, не розбираємо їхні
# arguments, не пишемо в кеш і БД. Це підсумок запиту, а не спроби, і
# повтор спроби має лишатися безпечним (чистий виклик моделі).

from typing import NamedTuple

import httpx


class CallResult(NamedTuple):
    ok: bool
    status: int                      # HTTP-статус; 0 = відповіді не було взагалі
    answer: str = ""
    tool_calls: list | None = None   # сирі tool_calls — розбір і виконання в api/chat.py
    finish_reason: str | None = None
    resolved_model: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    error_type: str | None = None    # timeout | transport | http_error | bad_body
    error: str | None = None


async def call_gateway(
    http: httpx.AsyncClient,
    gateway: str,
    model: str,
    system: str,
    user: str,
    request_id: str,
) -> CallResult:
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }

    # 1. транспорт: відповіді може не бути взагалі → status = 0
    try:
        response = await http.post(
            f"{gateway}/v1/chat/completions",
            json=payload,
            headers={"X-Request-ID": str(request_id)},
        )
    except httpx.TimeoutException as e:   # підклас TransportError — тому перший
        return CallResult(ok=False, status=0, error_type="timeout", error=repr(e))
    except httpx.TransportError as e:     # connect refused, DNS, обрив
        return CallResult(ok=False, status=0, error_type="transport", error=repr(e))

    status = response.status_code

    # 2. провайдер відповів, але помилкою (429, 5xx, 4xx)
    if status >= 400:
        return CallResult(ok=False, status=status, error_type="http_error",
                          error=response.text[:500])

    # 3. 200, але тіло непридатне → теж збій, статус лишається 200
    #    (в api/chat.py заглушка замінить його на 503)
    try:
        data = response.json()
        choice = data["choices"][0]
        message = choice.get("message") or {}
        usage = data["usage"]
        return CallResult(
            ok=True,
            status=status,
            answer=message.get("content") or "",
            tool_calls=message.get("tool_calls"),
            finish_reason=choice.get("finish_reason"),
            resolved_model=data.get("model"),
            prompt_tokens=int(usage["prompt_tokens"]),
            completion_tokens=int(usage["completion_tokens"]),
        )
    except (ValueError, KeyError, IndexError, TypeError) as e:
        return CallResult(ok=False, status=status, error_type="bad_body", error=repr(e))