"""Structured logging: one JSON line per event -> `docker compose logs service | jq`.

Every event carries the same envelope (ts, level, service, version), so lines from
different builds and services can be filtered and compared without parsing text.
"""
import json
import logging
from datetime import datetime, timezone

from app.config import APP_VERSION, SERVICE_NAME

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger(__name__)


def log_event(event: str, level: int = logging.INFO, **fields) -> None:
    """Write one event as a JSON line. `level` is a logging constant, e.g. logging.WARNING."""
    if not logger.isEnabledFor(level):  # skip building JSON for events below the log level
        return
    record = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),  # UTC, ISO 8601
        "level": logging.getLevelName(level),
        "service": SERVICE_NAME,
        "version": APP_VERSION,
        "event": event,
        **fields,
    }
    logger.log(level, json.dumps(record, default=str))
