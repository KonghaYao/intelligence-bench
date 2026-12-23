"""ACL loading and evaluation (baseline implementation)."""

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


def direct_groups(acl: dict, user: str) -> set[str]:
    groups = set()
    for name, info in acl.get("groups", {}).items():
        members = info.get("members", []) if isinstance(info, dict) else list(info)
        if user in members:
            groups.add(name)
    return groups


def is_visible(acl: dict, user: str, path: str) -> bool:
    """Baseline evaluator: direct groups only, ignores deny and path boundaries."""
    groups = direct_groups(acl, user)
    for rule in acl.get("rules", []):
        prefix = str(rule.get("prefix", "")).strip("/")
        if prefix and path.startswith(prefix):
            allow = rule.get("allow", [])
            for entry in allow:
                if entry == "*" or entry == user or entry in groups:
                    return True
    return str(acl.get("default", "deny")) == "allow"
