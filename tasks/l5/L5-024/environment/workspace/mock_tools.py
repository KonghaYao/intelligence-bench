"""Deterministic mock tool executor for the tool-broker project.

Fails the first ``simulate_fail_count`` calls for a tool id found in the
nearest ``data/tools.json`` and otherwise returns a deterministic success.
"""

import json
from pathlib import Path

_calls = {}


def _load_fail_counts():
    candidates = [
        Path.cwd() / "data" / "tools.json",
        Path(__file__).resolve().parent / "data" / "tools.json",
    ]
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        counts = {}
        if isinstance(data, list):
            for tool in data:
                if isinstance(tool, dict) and isinstance(tool.get("id"), str):
                    try:
                        value = int(tool.get("simulate_fail_count", 0) or 0)
                    except (TypeError, ValueError):
                        value = 0
                    counts[tool["id"]] = max(0, value)
        return counts
    return {}


def call_tool(tool_id, payload):
    call_index = _calls.get(tool_id, 0) + 1
    _calls[tool_id] = call_index

    fail_count = _load_fail_counts().get(tool_id, 0)
    if call_index <= fail_count:
        return {
            "ok": False,
            "output": None,
            "error": "simulated failure for %s (call %d)" % (tool_id, call_index),
        }

    return {
        "ok": True,
        "output": {
            "tool_id": tool_id,
            "payload": dict(payload) if isinstance(payload, dict) else payload,
        },
        "error": None,
    }
