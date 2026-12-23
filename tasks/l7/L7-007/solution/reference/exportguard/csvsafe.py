"""CSV cell conversion with formula-injection neutralization."""

from __future__ import annotations

import json

DANGEROUS_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def sanitize_csv_text(text: str) -> str:
    if text and text[0] in DANGEROUS_PREFIXES:
        return "'" + text
    return text


def cell_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    else:
        text = str(value)
    return sanitize_csv_text(text)
