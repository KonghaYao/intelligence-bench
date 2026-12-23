"""Row redaction for exportguard (pilot implementation)."""

from __future__ import annotations

REDACted = "[REDACTED]"


def redact_row(row: dict, profile: dict) -> dict:
    redaction = profile.get("redaction", {})
    replacement = redaction.get("replacement", REDACted)
    sensitive = set(redaction.get("sensitive_sources", []))
    out = {}
    for col in profile.get("columns", []):
        name = col["name"]
        source = col.get("source", name)
        value = row.get(source)
        if name in sensitive:
            value = replacement
        out[name] = value
    return out
