"""Service settings: environment variables (set in docker-compose.yml) and constants.

Read once at import time; a missing GATEWAY_API_KEY stops the service on start.
"""
import os

# Build identity, written into every log event. The Docker build bakes the git SHA
# into APP_VERSION (build-arg); "dev" means a local run outside the image.
SERVICE_NAME = "helpdesk-service"
APP_VERSION = os.getenv("APP_VERSION", "dev")

# Connections
GATEWAY_API_KEY = os.environ["GATEWAY_API_KEY"] # no key - service won't start
GATEWAY_URL = os.getenv("GATEWAY_URL", "http://gateway:4000")
REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")
DB_CONN = os.getenv("DB_CONN", "host=postgres dbname=llmops user=llmops password=llmops")

# Model and prompt
DEFAULT_MODEL = os.getenv("MODEL", "mock")
CHEAP_MODEL_DEFAULT = "mock-mini"
SUPPORT_ASSISTANT_PROMPT_NAME = os.getenv("SUPPORT_ASSISTANT_PROMPT_NAME", "support-system")

# Daily budget
DAILY_BUDGET_USD = 5.0
BUDGET_SOFT_RATIO = 0.8
BUDGET_HARD_RATIO = 1.0

# Response cache
CACHE_TTL_S = int(os.getenv("CACHE_TTL_S", str(24 * 3600)))
if CACHE_TTL_S <= 0:
    raise RuntimeError(f"CACHE_TTL_S must be > 0, got {CACHE_TTL_S}")

# Canned answers shown to the user
HANDOFF_ANSWER = "Передаю ваше звернення оператору, з вами зв'яжуться найближчим часом."
GARBAGE_ANSWER = ("Не вдалося сформувати змістовну відповідь на ваше питання. "
                  "Переформулюйте його, будь ласка, або попросіть з'єднати з оператором.")
FALLBACK_BUDGET_ANSWER = 'Ліміт досягнуто. Спробуйте пізніше.'
FALLBACK_GATEWAY_ANSWER = "Вибачте, тимчасові проблеми на нашому боці. Спробуйте, будь ласка, трохи згодом."
