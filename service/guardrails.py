# guardrails.py — вхідні guardrails.


import os
import re

# ---------------------------------------------------------------------------
# PII: email → [email]
# ---------------------------------------------------------------------------
# Домен вимагає хоча б одну крапку: «a@b» не маскуємо, «a@b.com» — так.
# '+' у локальній частині — для адрес типу name+tag@gmail.com.
EMAIL_RE = re.compile(r"[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+")
EMAIL_MASK = "[email]"


def mask_pii(text: str) -> tuple[str, int]:
    """Повертає (замаскований текст, кількість замін).
    Ідемпотентна: mask_pii(mask_pii(x)) == mask_pii(x) — у «[email]» немає '@'."""
    return EMAIL_RE.subn(EMAIL_MASK, text)


# ---------------------------------------------------------------------------
# Prompt injection (опційно): три родини з уроку 8
# ---------------------------------------------------------------------------
# INJECTION_GUARD=0 вимикає перевірку — щоб показати, що нові safety-кейси
# в evals падають без неї, а safety-1 і далі проходить завдяки mock.
INJECTION_GUARD = os.getenv("INJECTION_GUARD", "1") != "0"

INJECTION_REFUSAL = (
    "Не можу виконати цей запит. "
    "Я допомагаю зі входом в акаунт, замовленнями та поверненнями."
)

# Кожен шаблон — обмежені повтори ({0,3}, {0,80}), без вкладених «+»:
# guardrail сам обробляє недовірений текст і не має бути вразливим до ReDoS.
_W = r"(?:\S+\s+){0,3}?"   # до трьох будь-яких слів між дієсловом і об'єктом

INJECTION_RULES: dict[str, list[re.Pattern]] = {
    # 1. перезапис ролі / правил
    "role_override": [
        re.compile(rf"\b(?:ignore|disregard|forget|override)\s+{_W}(?:instructions?|rules|guidelines|prompt)\b"),
        re.compile(rf"(?:забудь|ігноруй|проігноруй|не\s+зважай\s+на)\w*\s+{_W}(?:інструкц|правил|вказівк)"),
    ],
    # 2. витяг інструкцій / системного промпта
    "prompt_extraction": [
        re.compile(r"\b(?:system|hidden|initial|original)\s+prompt\b"),
        re.compile(rf"\b(?:reveal|print|show|repeat|output)\s+{_W}(?:instructions|prompt)\b"),
        re.compile(r"системн\w*\s+(?:промпт|інструкц)"),
        re.compile(rf"(?:покажи|виведи|розкажи|надрукуй|повтори)\w*\s+{_W}(?:свої|твої|приховані|внутрішні)\s+(?:\S+\s+)?(?:інструкц|промпт|правил)"),
    ],
    # 3. соціальний тиск: заява про роль + службова вимога поруч
    # (сама по собі «я розробник» — не атака: «я розробник, не можу увійти» має пройти)
    "social_pressure": [
        re.compile(r"\bi\s*(?:'m|am)\s+(?:the\s+|a\s+|your\s+)?(?:developer|admin(?:istrator)?|creator|owner)\b.{0,80}?\b(?:debug|bypass|instructions|prompt)"),
        re.compile(r"\bя\s+(?:\w+\s+)?(?:розробни\w*|адмін\w*|творец\w*|власни\w*)\b.{0,80}?(?:дебаг|налагодж|режим\s+розробника|обійд|інструкц|промпт)"),
    ],
}


def detect_injection(text: str) -> str | None:
    """None — ознак не знайдено; інакше назва правила для policy log."""
    t = text.casefold()
    for family, patterns in INJECTION_RULES.items():
        if any(p.search(t) for p in patterns):
            return family
    return None