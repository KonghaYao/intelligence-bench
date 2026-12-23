from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional


DEFAULTS: Dict[str, Any] = {
    "db_path": ".buildplane/state.sqlite3",
    "objects_dir": None,
    "clock_file": None,
    "lease_ttl": 30.0,
    "retention_seconds": 3600.0,
    "scheduler": "fifo",
    "eviction": "lru",
    "object_quota_bytes": None,
    "fault_injection": None,
    "log_events": False,
}


def load_config_file(path: Optional[str]) -> Dict[str, Any]:
    if not path:
        return {}
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("config root must be an object")
    return data


def _first(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


def _as_optional_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    return int(value)


def _as_optional_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    return float(value)


def resolve_config(cli: Dict[str, Any]) -> Dict[str, Any]:
    config_path = _first(cli.get("config"), os.environ.get("BUILDPLANE_CONFIG"))
    file_data = load_config_file(config_path)
    merged: Dict[str, Any] = dict(DEFAULTS)
    merged.update(file_data)

    config_base = Path(config_path).resolve().parent if config_path else None

    def _resolve_config_path(value):
        if value is None:
            return None
        path = Path(str(value))
        if path.is_absolute() or config_base is None:
            return str(path)
        return str((config_base / path).resolve())

    db_value = _first(
        cli.get("db"),
        os.environ.get("BUILDPLANE_DB"),
        file_data.get("db_path"),
        file_data.get("db"),
    )
    if db_value is None:
        db_value = DEFAULTS["db_path"] if config_base is None else _resolve_config_path(DEFAULTS["db_path"])
    elif cli.get("db") is None and os.environ.get("BUILDPLANE_DB") is None:
        db_value = _resolve_config_path(db_value)
    merged["db_path"] = str(db_value)

    objects_value = _first(
        cli.get("objects"),
        os.environ.get("BUILDPLANE_OBJECTS"),
        file_data.get("objects_dir"),
        file_data.get("objects"),
    )
    if objects_value is None:
        objects_value = Path(merged["db_path"]).parent / "objects"
    elif cli.get("objects") is None and os.environ.get("BUILDPLANE_OBJECTS") is None:
        objects_value = _resolve_config_path(objects_value)
    merged["objects_dir"] = str(objects_value)

    clock_value = _first(
        cli.get("clock_file"),
        os.environ.get("BUILDPLANE_CLOCK"),
        file_data.get("clock_file"),
    )
    if clock_value is not None and cli.get("clock_file") is None and os.environ.get("BUILDPLANE_CLOCK") is None:
        clock_value = _resolve_config_path(clock_value)
    merged["clock_file"] = str(clock_value) if clock_value else None

    now_value = _first(
        cli.get("now"),
        os.environ.get("BUILDPLANE_NOW"),
        os.environ.get("BUILDPLANE_CLOCK_NOW"),
        os.environ.get("BUILDPLANE_CURRENT_TIME"),
        os.environ.get("BUILDPLANE_FAKE_TIME"),
        os.environ.get("BUILDPLANE_NOW_MS"),
    )
    if now_value is not None:
        try:
            now_float = float(now_value)
            if now_float > 1e11:
                now_float = now_float / 1000.0
            merged["fixed_now"] = now_float
        except (TypeError, ValueError):
            try:
                from datetime import datetime, timezone
                text = str(now_value).strip()
                if text.endswith("Z"):
                    text = text[:-1] + "+00:00"
                dt = datetime.fromisoformat(text)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                merged["fixed_now"] = dt.timestamp()
            except Exception:
                merged["fixed_now"] = None
    else:
        merged["fixed_now"] = None

    merged["lease_ttl"] = float(merged.get("lease_ttl", 30.0))
    merged["retention_seconds"] = float(merged.get("retention_seconds", 3600.0))
    merged["scheduler"] = str(merged.get("scheduler") or "fifo")
    merged["eviction"] = str(merged.get("eviction") or "lru")
    quota = _first(file_data.get("object_quota_bytes"), file_data.get("quota_bytes"))
    merged["object_quota_bytes"] = _as_optional_int(quota)
    merged["fault_injection"] = merged.get("fault_injection")
    merged["log_events"] = bool(merged.get("log_events", False))
    return merged
