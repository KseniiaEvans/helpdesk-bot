from dataclasses import dataclass
from enum import Enum


class Tier(str, Enum):
    FAQ = "faq"
    STANDARD = "standard"
    ESCALATION = "escalation"


class BudgetMode(str, Enum):
    NORMAL = "normal"
    ECONOMY = "economy"      # >= soft-порогу (80%)
    HARD_STOP = "hard_stop"  # >= 100%; обробляється в /chat ДО route()


# Fallback-політика (реалізація — тиждень 4, заняття 8).
#
# Порядок: перший елемент — основний маршрут, далі fallback-черга.
#   faq:        mini; після збою — контрольована помилка
#   standard:   mini → strong; перехід угору: дорожче, але без втрати якості
#   escalation: strong; деградація до mini неприпустима → handoff людині
#
# Перемикаємо на: timeout, 429, 5xx, помилка з'єднання з провайдером.
# НЕ перемикаємо на: 4xx (крім 429) — помилка в запиті, на іншій моделі буде та сама.
# Кожен маршрут у черзі пробуємо один раз; черга закінчилась → handoff або контрольована помилка.
#
# Допустимий рівень погіршення якості вимірюється evals під кожен tier
#
# Обмеження навчального контуру: mock-mini і mock-strong ведуть до одного
# mock-провайдера, тому справжнього резерву немає. У production fallback має
# вести на незалежного провайдера або deployment.
# Fallback — лише тут, у сервісі; у конфігу LiteLLM fallbacks не налаштовуємо.

TIER_ROUTES: dict[Tier, tuple[str, ...]] = {
    Tier.FAQ:        ("mock-mini", "mock-strong"),
    Tier.STANDARD:   ("mock-mini", "mock-strong"),  # fallback "вгору": дорожче, але якість не падає
    Tier.ESCALATION: ("mock-strong",),              # без деградації до mini → далі handoff людині
}

# Budget-політика: маршрути в економ-режимі.
#   faq:        без змін (вже найдешевша модель)
#   standard:   прибираємо дорогий fallback угору; після збою mini → контрольована помилка
#   escalation: без змін — деградація до mini неприпустима навіть в економ-режимі;
#               якщо бюджет вичерпано повністю, /chat віддає handoff (hard_stop)
ECONOMY_ROUTES: dict[Tier, tuple[str, ...]] = {
    Tier.FAQ:        ("mock-mini",),
    Tier.STANDARD:   ("mock-mini",),
    Tier.ESCALATION: ("mock-strong",),
}

ROUTES_BY_BUDGET: dict[BudgetMode, dict[Tier, tuple[str, ...]]] = {
    BudgetMode.NORMAL:  TIER_ROUTES,
    BudgetMode.ECONOMY: ECONOMY_ROUTES,
}

FAQ_INTENTS: dict[str, tuple[str, ...]] = {
    "reset_password": ("скинути пароль", "забув пароль", "reset password"),
    "working_hours":  ("графік роботи", "години роботи", "working hours"),
    "delivery_time":  ("термін доставки", "скільки йде доставка"),
    "return_policy": ("правила повернення", "як повернути", "return policy"),
    "instruction": ("інструкція", "як користуватися", "instruction"),
}

ESCALATION_STRONG = ("поверніть", "повернути гроші", "повернення коштів",
                     "терміново", "refund", "скарг", "urgent")

ESCALATION_WEAK = ("поверн",)

@dataclass(frozen=True)
class RouteDecision:
    tier: Tier
    models: tuple[str, ...]
    reason: str
    intent: str | None = None
    handoff_on_failure: bool = False
    budget_mode: BudgetMode = BudgetMode.NORMAL
    budget_restricted: bool = False  # чи бюджет реально змінив маршрут (для логів/дашборду)

    @property
    def model(self) -> str:
        return self.models[0]

    @property
    def fallbacks(self) -> tuple[str, ...]:
        return self.models[1:]


def provider_names() -> list[str]:
    routes = list(TIER_ROUTES.values()) + list(ECONOMY_ROUTES.values())
    return sorted({m for chain in routes for m in chain})


def classify(text: str) -> tuple[Tier, str, str | None]:
    # Порядок важливий:
    # 1) сильна ескалація — «Забув пароль, і я подам скаргу» → escalation, не FAQ;
    # 2) FAQ — «Які правила повернення?» це питання, а не вимога повернути гроші;
    # 3) слабка ескалація — решта «поверн…» (напр. «хочу повернути товар»).
    for kw in ESCALATION_STRONG:
        if kw in text:
            return Tier.ESCALATION, f"escalation_kw:{kw}", None

    for intent, keywords in FAQ_INTENTS.items():
        if any(kw in text for kw in keywords):
            return Tier.FAQ, f"faq_intent:{intent}", intent

    for kw in ESCALATION_WEAK:
        if kw in text:
            return Tier.ESCALATION, f"escalation_kw:{kw}", None

    return Tier.STANDARD, "default", None


def route(message: str, budget_mode: BudgetMode | str, default_model: str) -> RouteDecision:
    budget_mode = BudgetMode(budget_mode)  # приймає і "economy", і BudgetMode.ECONOMY
    if budget_mode is BudgetMode.HARD_STOP:
        raise ValueError("hard_stop must be handled in /chat before routing")

    tier, reason, intent = classify(message.lower())

    # Реальний ключ: модель задана явно, але tier все одно рахуємо для логів.
    # Бюджет маршрут не змінює (дешевшої альтернативи немає), але режим логуємо.
    if default_model != "mock":
        return RouteDecision(
            tier=tier,
            models=(default_model,),
            reason="explicit_model",
            intent=intent,
            budget_mode=budget_mode,
        )

    models = ROUTES_BY_BUDGET[budget_mode][tier]

    return RouteDecision(
        tier=tier,
        models=models,
        reason=reason,
        intent=intent,
        handoff_on_failure=(tier is Tier.ESCALATION),
        budget_mode=budget_mode,
        budget_restricted=(models != TIER_ROUTES[tier]), # якщо бюджет обмежив вибір моделі - True, інакше False
    )