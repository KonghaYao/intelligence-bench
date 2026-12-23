from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional

from ..compiler import compile_package
from ..domain.errors import PolicyError


def load_json_file(path: str) -> Any:
    p = Path(path)
    if not p.exists() or not p.is_file():
        raise PolicyError("PACKAGE_NOT_FOUND", f"file not found: {path}")
    try:
        with p.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except json.JSONDecodeError as exc:
        raise PolicyError("INVALID_PACKAGE_JSON", f"invalid JSON: {exc.msg}")
    except OSError as exc:
        raise PolicyError("PACKAGE_READ_ERROR", f"failed to read file: {exc}")


def save_json_file(path: str, value: Any) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    p.write_text(text, encoding="utf-8")


def load_compiled_package(path: str, requested_rule_version: Optional[Any] = None):
    payload = load_json_file(path)
    if not isinstance(payload, dict):
        raise PolicyError("VALIDATION_ERROR", "rule package root must be an object")
    return compile_package(payload, requested_rule_version)
