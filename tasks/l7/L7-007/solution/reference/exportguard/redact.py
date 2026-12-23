"""Recursive policy redaction for exportguard."""

from __future__ import annotations

import json

DEFAULT_REPLACEMENT = "[REDACTED]"


class RedactionError(ValueError):
    pass


def _redact_value(value, sensitive_paths: set[str], replacement: str):
    def walk(node, prefix: list[str]):
        if isinstance(node, dict):
            out = {}
            for key, item in node.items():
                key_str = str(key)
                new_prefix = prefix + [key_str]
                dotted = ".".join(new_prefix)
                if dotted in sensitive_paths:
                    out[key] = replacement
                else:
                    out[key] = walk(item, new_prefix)
            return out
        if isinstance(node, list):
            return [walk(item, prefix) for item in node]
        return node

    return walk(value, [])


def redact_row(row, profile: dict) -> dict:
    redaction = profile.get("redaction", {})
    replacement = redaction.get("replacement", DEFAULT_REPLACEMENT)
    sensitive_sources = set(redaction.get("sensitive_sources", []))
    json_columns = set(redaction.get("json_columns", []))
    sensitive_paths = set(redaction.get("sensitive_paths", []))
    primary_key = profile.get("primary_key", "id")
    try:
        row_key = row[primary_key]
    except Exception:
        row_key = "<unknown>"

    out = {}
    for col in profile.get("columns", []):
        name = col["name"]
        source = col.get("source", name)
        value = row[source] if source in row.keys() else None
        if source in sensitive_sources or col.get("sensitive") is True:
            out[name] = replacement
            continue
        if source in json_columns:
            if value is None or (isinstance(value, str) and value == ""):
                out[name] = value
                continue
            if isinstance(value, str):
                try:
                    parsed = json.loads(value)
                except json.JSONDecodeError as exc:
                    raise RedactionError(
                        f"invalid JSON in column {source} for row {primary_key}={row_key}"
                    ) from exc
                out[name] = _redact_value(parsed, sensitive_paths, replacement)
            else:
                out[name] = _redact_value(value, sensitive_paths, replacement)
            continue
        out[name] = value
    return out


def redaction_rules(profile: dict) -> list[str]:
    redaction = profile.get("redaction", {})
    sensitive_sources = set(redaction.get("sensitive_sources", []))
    rules = set()
    for source in sensitive_sources:
        rules.add(f"source:{source}")
    for path in redaction.get("sensitive_paths", []):
        rules.add(f"path:{path}")
    for col in profile.get("columns", []):
        name = col["name"]
        source = col.get("source", name)
        if source in sensitive_sources and name != source:
            rules.add(f"alias:{name}->{source}")
    return sorted(rules)
