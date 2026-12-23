"""Logging setup for notifyrelay with credential redaction."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from .redact import collect_secrets, redact_text


class RedactingFilter(logging.Filter):
    def __init__(self, secrets: list[str]):
        super().__init__()
        self.secrets = secrets

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        record.msg = redact_text(message, self.secrets)
        record.args = ()
        return True


def setup_logging(config: dict) -> logging.Logger:
    logger = logging.getLogger("notifyrelay")
    level_name = str(config.get("log_level", "INFO")).upper()
    level = getattr(logging, level_name, logging.INFO)
    logger.setLevel(level)
    logger.handlers.clear()
    logger.propagate = False
    secrets = collect_secrets(config)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    log_file = config.get("log_file")
    if log_file:
        path = Path(log_file)
        if path.parent and str(path.parent) != ".":
            path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(path, encoding="utf-8")
        file_handler.setFormatter(formatter)
        file_handler.addFilter(RedactingFilter(secrets))
        logger.addHandler(file_handler)
    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(RedactingFilter(secrets))
    logger.addHandler(stream_handler)
    return logger
