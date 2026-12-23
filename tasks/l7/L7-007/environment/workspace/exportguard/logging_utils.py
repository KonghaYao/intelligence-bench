"""Logging setup for exportguard."""

from __future__ import annotations

import logging
import sys
from pathlib import Path


def setup_logging(log_file: str | None, level_name: str = "INFO") -> logging.Logger:
    logger = logging.getLogger("exportguard")
    level = getattr(logging, str(level_name).upper(), logging.INFO)
    logger.setLevel(level)
    logger.handlers.clear()
    logger.propagate = False
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    if log_file:
        path = Path(log_file)
        if path.parent and str(path.parent) != ".":
            path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(path, encoding="utf-8")
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)
    return logger
