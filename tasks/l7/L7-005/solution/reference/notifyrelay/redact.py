"""Credential redaction helpers for notifyrelay."""

from __future__ import annotations

import re

SECRET_KEY_HINTS = (
    "token",
    "secret",
    "password",
    "authorization",
    "auth",
    "api_key",
    "credential",
)


def _is_secret_key(key: object) -> bool:
    if not isinstance(key, str):
        return False
    lowered = key.lower()
    return any(hint in lowered for hint in SECRET_KEY_HINTS)


def collect_secrets(obj) -> list[str]:
    """Collect non-empty secret string values from a config-like object."""
    found: set[str] = set()

    def walk(node) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if _is_secret_key(key) and isinstance(value, str) and value:
                    found.add(value)
                else:
                    walk(value)
        elif isinstance(node, (list, tuple)):
            for item in node:
                walk(item)

    walk(obj)
    return sorted(found, key=len, reverse=True)


def redact_text(text: object, secrets: list[str]) -> str:
    result = str(text)
    for secret in secrets:
        if secret:
            result = result.replace(secret, "[REDACTED]")
    result = re.sub(
        r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+",
        r"\1[REDACTED]",
        result,
    )
    return result


def redact_obj(obj, secrets: list[str]):
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            if _is_secret_key(key) and isinstance(value, str) and value:
                out[key] = "[REDACTED]"
            else:
                out[key] = redact_obj(value, secrets)
        return out
    if isinstance(obj, list):
        return [redact_obj(item, secrets) for item in obj]
    if isinstance(obj, str):
        return redact_text(obj, secrets)
    return obj
