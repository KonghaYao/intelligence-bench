"""File loading helpers for perfgate (stdlib only)."""

from __future__ import annotations

import json
from pathlib import Path


def load_json(path):
    with Path(path).open("r", encoding="utf-8") as fh:
        return json.load(fh)


def load_policy(path):
    policy = load_json(path)
    if not isinstance(policy, dict):
        raise ValueError("policy root must be a JSON object")
    if "threshold_pct" not in policy:
        raise ValueError("policy missing threshold_pct")
    return policy


def load_jsonl_file(path):
    rows = []
    with Path(path).open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            text = line.strip()
            if not text:
                continue
            try:
                row = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{lineno}: invalid JSON: {exc}") from exc
            if not isinstance(row, dict):
                raise ValueError(f"{path}:{lineno}: result row must be an object")
            rows.append(row)
    return rows


def load_cases(path):
    target = Path(path)
    if target.is_dir():
        rows = []
        for child in sorted(target.glob("*.jsonl")):
            rows.extend(load_jsonl_file(child))
        return rows
    if not target.is_file():
        raise FileNotFoundError(f"results path not found: {path}")
    return load_jsonl_file(target)
