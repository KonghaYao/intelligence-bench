"""ACL loading and evaluation (reference implementation)."""

from __future__ import annotations

import json
from pathlib import Path


def load_acl(path: str | Path) -> dict:
    with Path(path).open(encoding="utf-8") as fh:
        data = json.load(fh)
    data.setdefault("groups", {})
    data.setdefault("rules", [])
    data.setdefault("default", "deny")
    return data


def user_groups(acl: dict, user: str) -> set[str]:
    """Effective groups: direct membership plus recursively included groups."""
    groups_info = acl.get("groups", {})
    effective: set[str] = set()
    pending: list[str] = []
    for name, info in groups_info.items():
        members = info.get("members", []) if isinstance(info, dict) else list(info)
        if user in members:
            effective.add(str(name))
            pending.append(str(name))
    while pending:
        name = pending.pop()
        info = groups_info.get(name, {})
        includes = info.get("includes", []) if isinstance(info, dict) else []
        for included in includes:
            included = str(included)
            if included not in effective:
                effective.add(included)
                pending.append(included)
    return effective


def _matches(entries: list, user: str, groups: set[str]) -> bool:
    for entry in entries or []:
        entry = str(entry)
        if entry == "*" or entry == user or entry in groups:
            return True
    return False


def _prefix_matches(path: str, prefix: str) -> bool:
    if not prefix:
        return False
    if prefix.endswith("/"):
        return path.startswith(prefix)
    return path == prefix or path.startswith(prefix + "/")


def is_visible(acl: dict, user: str, path: str) -> bool:
    """Evaluate ACL: longest prefix wins, deny beats allow, groups inherit."""
    groups = user_groups(acl, user)
    rules = [
        rule
        for rule in acl.get("rules", [])
        if _prefix_matches(path, str(rule.get("prefix", "")))
    ]
    if not rules:
        return str(acl.get("default", "deny")) == "allow"
    best_len = max(len(str(rule.get("prefix", ""))) for rule in rules)
    governing = [r for r in rules if len(str(r.get("prefix", ""))) == best_len]
    if any(_matches(r.get("deny", []), user, groups) for r in governing):
        return False
    if any(_matches(r.get("allow", []), user, groups) for r in governing):
        return True
    return False
