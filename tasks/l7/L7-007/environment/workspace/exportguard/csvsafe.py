"""CSV cell conversion helpers for exportguard."""

from __future__ import annotations

import json

DANGEROUS_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def cell_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return str(value)
