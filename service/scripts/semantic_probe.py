# semantic_probe.py — калібрування порогу semantic cache.
# Run from service/: GATEWAY_URL=http://localhost:4000 python -m scripts.semantic_probe
import asyncio
import logging
import os

import httpx

from app.cache.response import normalize
from app.cache.semantic import cosine, embed

logging.getLogger("httpx").setLevel(logging.WARNING)  # прибрати "HTTP Request: ..." з виводу

GATEWAY = os.getenv("GATEWAY_URL", "http://localhost:4000")

# (назва колонки, модель у gateway, розмірність, додаткові параметри)
VARIANTS = [
    ("gem-768", "gemini-embedding", 768, None),
    ("gem-768-sim", "gemini-embedding", 768, {"task_type": "SEMANTIC_SIMILARITY"}),
    ("gem-3072-sim", "gemini-embedding", 3072, {"task_type": "SEMANTIC_SIMILARITY"}),
    ("granite", "granite-embedding", 768, None),  # розкоментуйте, коли Ollama готова
]

MATCH, DIFFER, NEVER = "match", "differ", "never"  # never = не кешується взагалі (tool-виклик)

PAIRS = [
    # мають збігатися
    ("Як скинути пароль?", "Забула пароль, що робити?", MATCH),
    ("Як скинути пароль?", "не можу згадати пароль від акаунту", MATCH),
    ("Який графік роботи?", "О котрій ви працюєте?", MATCH),
    ("Скільки йде доставка?", "Як довго чекати на доставку?", MATCH),
    ("Які способи оплати?", "Чим можна заплатити?", MATCH),
    ("Як змінити email в акаунті?", "Хочу поміняти пошту в профілі", MATCH),
    # не мають збігатися
    ("Як змінити пароль?", "Як змінити тариф?", DIFFER),
    ("Як скинути пароль?", "Як видалити акаунт?", DIFFER),
    ("Скільки йде доставка?", "Скільки коштує доставка?", DIFFER),
    ("Які способи оплати?", "Які способи доставки?", DIFFER),
    ("Як змінити email?", "Як змінити пароль?", DIFFER),
    ("Чи можна оплатити карткою?", "Чи можна оплатити готівкою?", DIFFER),
    ("Який графік роботи в суботу?", "Який графік роботи в неділю?", DIFFER),
    # ілюстрація: такі відповіді не кешуються взагалі, у розрахунок порогу не йдуть
    ("Де моє замовлення #10482?", "Де моє замовлення #10483?", NEVER),
]


async def main():
    memo = {}  # той самий текст для того самого варіанта рахуємо один раз

    async def vec(http, variant, text):
        name, model, dims, extra = variant
        if (name, text) not in memo:
            memo[(name, text)] = await embed(http, GATEWAY, model, normalize(text), dims,
                                             timeout_s=15, extra=extra)
        return memo[(name, text)]

    scores = {v[0]: {MATCH: [], DIFFER: []} for v in VARIANTS}
    async with httpx.AsyncClient() as http:
        print("  ".join(f"{v[0]:>12}" for v in VARIANTS) + "  expect  pair")
        for a, b, expect in PAIRS:
            cells = []
            for v in VARIANTS:
                ea, eb = await vec(http, v, a), await vec(http, v, b)
                if ea is None or eb is None:
                    cells.append(f"{'fail':>12}")
                    continue
                s = cosine(ea.vector, eb.vector)
                cells.append(f"{s:>12.3f}")
                if expect in (MATCH, DIFFER):
                    scores[v[0]][expect].append(s)
            print("  ".join(cells) + f"  {expect:<6}  {a!r} ↔ {b!r}")

    print("\nрозрив = min(MATCH) − max(DIFFER); > 0 означає, що поріг між ними існує")
    for name, s in scores.items():
        if s[MATCH] and s[DIFFER]:
            lo, hi = min(s[MATCH]), max(s[DIFFER])
            print(f"{name:>12}: min MATCH {lo:.3f}  max DIFFER {hi:.3f}  розрив {lo - hi:+.3f}")


asyncio.run(main())