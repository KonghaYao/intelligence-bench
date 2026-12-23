from __future__ import annotations

import math
from typing import Any, Optional


class _Missing:
    def __repr__(self) -> str:
        return "<missing>"


MISSING = _Missing()


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def truthy(value: Any) -> bool:
    if value is MISSING:
        return False
    return bool(value)


def estimate_size(value: Any, cap: Optional[int] = None) -> int:
    """Estimate a bounded, JSON-like output size without recursion."""
    size = 0
    seen = set()
    stack = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > 64:
            return (cap + 1) if cap is not None else 10 ** 9
        if current is None:
            size += 4
        elif isinstance(current, bool):
            size += 5
        elif is_number(current):
            size += len(repr(current))
        elif isinstance(current, (str, bytes)):
            size += len(current) + 2
        elif isinstance(current, (list, tuple)):
            size += 2
            ident = id(current)
            if ident in seen:
                return (cap + 1) if cap is not None else 10 ** 9
            seen.add(ident)
            for item in current:
                stack.append((item, depth + 1))
        elif isinstance(current, dict):
            size += 2
            ident = id(current)
            if ident in seen:
                return (cap + 1) if cap is not None else 10 ** 9
            seen.add(ident)
            for key, item in current.items():
                stack.append((key, depth + 1))
                stack.append((item, depth + 1))
        elif current is MISSING:
            size += 9
        else:
            size += len(str(current))
        if cap is not None and size > cap:
            return size
    return size


def is_json_compatible(value: Any, depth: int = 0, seen: Optional[set] = None) -> bool:
    if depth > 64:
        return False
    if value is None or isinstance(value, (bool, int, str)):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if seen is None:
        seen = set()
    if isinstance(value, (list, tuple)):
        ident = id(value)
        if ident in seen:
            return False
        seen.add(ident)
        try:
            for item in value:
                if not is_json_compatible(item, depth + 1, seen):
                    return False
            return True
        finally:
            seen.remove(ident)
    if isinstance(value, dict):
        ident = id(value)
        if ident in seen:
            return False
        seen.add(ident)
        try:
            for key, item in value.items():
                if not isinstance(key, str):
                    return False
                if not is_json_compatible(item, depth + 1, seen):
                    return False
            return True
        finally:
            seen.remove(ident)
    return False
