# semantic.py — embeddings для semantic cache (тема 5, опційна частина)
import math
from dataclasses import dataclass

import httpx

from app.observability.logger import log_event


@dataclass(frozen=True)
class Embedding:
    vector: list[float]   # нормований: довжина вектора = 1
    prompt_tokens: int    # знадобиться для обліку вартості


def normalize_vector(v: list[float]) -> list[float]:
    # Gemini нормує лише повний вектор (3072). Вкорочений до 768 — ні,
    # тому нормуємо самі. Після цього косинусна схожість = просто скалярний добуток.
    norm = math.sqrt(sum(x * x for x in v))
    return [x / norm for x in v] if norm else v


def cosine(a: list[float], b: list[float]) -> float:
    # strict=True: вектори різної довжини = помилка, а не тихо обрізаний результат
    return sum(x * y for x, y in zip(a, b, strict=True))


async def embed(
    http: httpx.AsyncClient,
    gateway_url: str,
    model: str,
    text: str,
    dims: int,
    timeout_s: float = 2.0,
    request_id=None,
    extra: dict | None = None,  # provider-specific fields, e.g. {"task_type": "SEMANTIC_SIMILARITY"}
) -> Embedding | None:
    """None = embedding недоступний → semantic cache просто пропускаємо."""
    try:
        resp = await http.post(
            f"{gateway_url}/v1/embeddings",
            # extra goes first so it cannot override model, input or dimensions:
            # the dims check below must compare against the size we asked for
            json={**(extra or {}), "model": model, "input": [text], "dimensions": dims},
            headers={"X-Request-ID": str(request_id)} if request_id else None,
            timeout=timeout_s,   # коротко: цей виклик стоїть на шляху кожного запиту
        )
        resp.raise_for_status()
        data = resp.json()
        vector = data["data"][0]["embedding"]
        prompt_tokens = int((data.get("usage") or {}).get("prompt_tokens") or 0)
    except Exception as e:
        log_event("embedding_error", request_id=request_id, model=model, error=repr(e))
        return None

    if len(vector) != dims:
        log_event("embedding_bad_dims", request_id=request_id, model=model,
                  expected=dims, got=len(vector))
        return None
    return Embedding(vector=normalize_vector(vector), prompt_tokens=prompt_tokens)