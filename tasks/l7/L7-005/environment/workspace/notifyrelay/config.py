"""Configuration loading for notifyrelay."""

from __future__ import annotations

import copy
import json
from pathlib import Path

DEFAULT_CONFIG = {
    "db_path": "var/notifyrelay.sqlite3",
    "spool_dir": "samples/spool",
    "log_file": "var/notifyrelay.log",
    "audit_file": "var/audit.jsonl",
    "log_level": "INFO",
    "transport": {
        "kind": "file",
        "plugin": "",
        "outbox_path": "var/outbox.jsonl",
        "endpoint": "local-file",
        "token": "",
        "timeout_seconds": 2.0,
        "max_attempts": 5,
        "backoff_base_seconds": 0.2,
        "backoff_max_seconds": 2.0,
    },
}


class ConfigError(ValueError):
    pass


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(path: str | None = None) -> dict:
    data: dict = {}
    if path:
        cfg_path = Path(path)
        if not cfg_path.is_file():
            raise ConfigError(f"config file not found: {cfg_path}")
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"invalid config JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError("config root must be an object")
    cfg = _merge(DEFAULT_CONFIG, data)
    if not isinstance(cfg.get("transport"), dict):
        raise ConfigError("config.transport must be an object")
    return cfg
