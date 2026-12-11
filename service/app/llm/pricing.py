# pricing.py — [W2] навчальні тарифи, USD за 1k токенів
import logging
from decimal import Decimal
from app.observability.logger import log_event

PRICES: dict[str, tuple[Decimal, Decimal]] = {
    "mock-mini":   (Decimal("0.00015"), Decimal("0.0006")),
    "mock-strong": (Decimal("0.0025"),  Decimal("0.01")),
}

def calc_cost(model: str, prompt_tokens: int, completion_tokens: int) -> Decimal | None:
    price = PRICES.get(model)
    # debug: runs on every LLM call; the cost itself is already stored in the requests row
    log_event("calc_cost", level=logging.DEBUG, model=model,
              prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
    
    if price is None or prompt_tokens is None or completion_tokens is None:
        return None  # невідомо ≠ безкоштовно → NULL у лозі
    in_per_1k, out_per_1k = price
    cost = (Decimal(prompt_tokens) / 1000 * in_per_1k
            + Decimal(completion_tokens) / 1000 * out_per_1k)
    return cost.quantize(Decimal("0.000001"))  # під NUMERIC(10,6)