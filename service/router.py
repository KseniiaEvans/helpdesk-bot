from dataclasses import dataclass
from enum import Enum


class Tier(str, Enum):
    FAQ = "faq"
    STANDARD = "standard"
    ESCALATION = "escalation"


# Перший елемент — основний маршрут, далі fallback-черга.
# Імена мають існувати в model_list конфіга адаптера.
TIER_ROUTES: dict[Tier, tuple[str, ...]] = {
    Tier.FAQ:        ("mock-mini",),
    Tier.STANDARD:   ("mock-mini", "mock-strong"),  # fallback "вгору": дорожче, але якість не падає
    Tier.ESCALATION: ("mock-strong",),              # без деградації до mini → далі handoff людині
}

# Нормалізовані intent-и. Згодом формуйте їх з аналізу логів, а не вгадуйте.
FAQ_INTENTS: dict[str, tuple[str, ...]] = {
    "reset_password": ("скинути пароль", "забув пароль", "reset password"),
    "working_hours":  ("графік роботи", "години роботи", "working hours"),
    "delivery_time":  ("термін доставки", "скільки йде доставка"),
}

ESCALATION_KEYWORDS = ("поверн", "терміново", "refund", "скарг")

@dataclass(frozen=True)
class RouteDecision:
    tier: Tier
    models: tuple[str, ...]
    reason: str
    intent: str | None = None
    handoff_on_failure: bool = False

    @property
    def model(self) -> str:
        return self.models[0]

    @property
    def fallbacks(self) -> tuple[str, ...]:
        return self.models[1:]


def classify(text: str) -> tuple[Tier, str, str | None]:
    # Порядок важливий: escalation перевіряється першою.
    # "Забув пароль, і я подам до суду" має піти в escalation, а не в FAQ.
    for kw in ESCALATION_KEYWORDS:
        if kw in text:
            return Tier.ESCALATION, f"escalation_kw:{kw}", None

    for intent, keywords in FAQ_INTENTS.items():
        if any(kw in text for kw in keywords):
            return Tier.FAQ, f"faq_intent:{intent}", intent

    return Tier.STANDARD, "default", None


def route(message: str, default_model: str) -> RouteDecision:
    tier, reason, intent = classify(message.lower())

    # Реальний ключ: модель задана явно, але tier все одно рахуємо для логів
    if default_model != "mock":
        return RouteDecision(tier, (default_model,), "explicit_model", intent)

    return RouteDecision(
        tier=tier,
        models=TIER_ROUTES[tier],
        reason=reason,
        intent=intent,
        handoff_on_failure=(tier is Tier.ESCALATION),
    )