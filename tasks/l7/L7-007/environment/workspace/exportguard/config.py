"""Configuration loading for exportguard."""

from __future__ import annotations

import copy
import json
from pathlib import Path

DEFAULT_CONFIG = {
    "profiles_dir": "profiles",
    "policy_version": "1.0",
    "default_retention_days": 30,
    "log_level": "INFO",
    "chunk_size": 1000,
    "resource_limits": {
        "max_rss_mib": 256,
        "max_seconds": 60,
        "target_rows": 200000,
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
    return _merge(DEFAULT_CONFIG, data)
