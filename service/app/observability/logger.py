import logging
import json

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger(__name__)

# structured logging: один JSON-рядок на подію → `docker compose logs service | jq`
def log_event(event: str, **fields) -> None:
    logger.info(json.dumps({"event": event, **fields}, default=str))
