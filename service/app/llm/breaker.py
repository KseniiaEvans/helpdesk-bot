# breaker.py — circuit breaker на кожну модель (тема 7, опційно)
#
# Стани:
#   closed    — запити йдуть як завжди, рахуємо збої поспіль;
#   open      — після FAIL_THRESHOLD збоїв поспіль модель пропускаємо OPEN_S секунд,
#               запит одразу йде до наступного елемента fallback-ланцюга;
#   half-open — поки open, раз на PROBE_EVERY_S пропускаємо ОДИН пробний запит:
#               успіх → closed, збій → open ще на OPEN_S.
#
# Стан у пам'яті процесу (як кеш у Темі 5 до Redis): кожен екземпляр сервісу
# має свій breaker, після рестарту стан втрачається. Для одного екземпляра — ок.
# Тому і time.monotonic(): він має сенс лише в межах процесу, а тут це якраз так.
#
# Навчальні параметри, а не продові: у проді поріг і паузу підбирають за метриками.

import os
import time
from dataclasses import dataclass

from app.observability.logger import log_event

FAIL_THRESHOLD = 3
OPEN_S = 30.0
PROBE_EVERY_S = 5.0
# BREAKER_HALF_OPEN=0 — вимкнути пробні запити (експеримент з ДЗ):
# тоді модель заблокована на весь OPEN_S, навіть якщо провайдер уже відновився
HALF_OPEN = os.getenv("BREAKER_HALF_OPEN", "1") != "0"


@dataclass
class Breaker:
    fails: int = 0              # збої поспіль
    open_until: float = 0.0     # до якого моменту open (monotonic)
    next_probe: float = 0.0     # коли можна пропустити наступний пробний запит


_breakers: dict[str, Breaker] = {}


def _get(model: str) -> Breaker:
    return _breakers.setdefault(model, Breaker())


def allow(model: str) -> bool:
    """Чи можна зараз викликати модель. False → пропусти її в ланцюгу."""
    br = _get(model)
    now = time.monotonic()
    if br.open_until <= now:
        return True                         # closed (або період open уже минув)
    if HALF_OPEN and now >= br.next_probe:
        # half-open: один пробний запит. next_probe зсуваємо ДО виклику моделі,
        # щоб паралельні запити в це ж вікно не пройшли як ще кілька «пробних»
        br.next_probe = now + PROBE_EVERY_S
        log_event("breaker_probe", model=model)
        return True
    return False                            # open — блокуємо


def record_success(model: str) -> None:
    br = _get(model)
    if br.fails or br.open_until:
        log_event("breaker_closed", model=model, after_fails=br.fails)
    br.fails = 0
    br.open_until = 0.0
    br.next_probe = 0.0


def record_failure(model: str) -> None:
    br = _get(model)
    br.fails += 1
    if br.fails >= FAIL_THRESHOLD:
        now = time.monotonic()
        was_open = br.open_until > now
        br.open_until = now + OPEN_S
        br.next_probe = now + PROBE_EVERY_S   # перший probe — через 5 с, не одразу
        log_event("breaker_open", model=model, fails=br.fails,
                  reopened=was_open, open_s=OPEN_S)


def state(model: str) -> str:
    """Для логів і (на W5) для /providers."""
    br = _get(model)
    return "open" if br.open_until > time.monotonic() else "closed"

def health(model: str) -> str:
    """Статус для /providers.
    degraded — FAIL_THRESHOLD+ збоїв поспіль або breaker open;
    ok — штатно; перший успішний виклик (record_success) скидає fails → ok."""
    br = _get(model)
    if br.fails >= FAIL_THRESHOLD or br.open_until > time.monotonic():
        return "degraded"
    return "ok"
