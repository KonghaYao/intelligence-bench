from __future__ import annotations

from typing import Any, Dict, Iterable, Optional

from ..domain.errors import validation_error
from ..domain.models import (
    DEFAULT_MAX_DEPTH,
    DEFAULT_MAX_OUTPUT_SIZE,
    DEFAULT_MAX_STEPS,
    HARD_MAX_DEPTH,
    HARD_MAX_OUTPUT_SIZE,
    HARD_MAX_STEPS,
    Limits,
)

MAX_PARSE_DEPTH = 300

_LIMIT_CONTAINER_KEYS = ("limits", "budget", "safety_limits", "resource_limits")


def _extract(source: Dict[str, Any], names: Iterable[str]) -> Optional[Any]:
    for name in names:
        if name in source:
            return source[name]
    return None


def _coerce_limit(
    value: Any,
    default: int,
    minimum: int,
    hard_max: int,
    label: str,
) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise validation_error(f"{label} must be an integer")
    if isinstance(value, int):
        number = value
    elif isinstance(value, float) and value.is_integer():
        number = int(value)
    else:
        raise validation_error(f"{label} must be an integer")
    if number < minimum:
        raise validation_error(f"{label} must be >= {minimum}", {label: number})
    return min(number, hard_max)


def parse_limits(payload: Dict[str, Any]) -> Limits:
    if not isinstance(payload, dict):
        raise validation_error("rule package must be a JSON object")
    containers = []
    for key in _LIMIT_CONTAINER_KEYS:
        value = payload.get(key)
        if value is None:
            continue
        if not isinstance(value, dict):
            raise validation_error(f"{key} must be an object")
        containers.append(value)

    def pick(names: Iterable[str], default: Any) -> Any:
        for container in containers:
            value = _extract(container, names)
            if value is not None:
                return value
        value = _extract(payload, names)
        return default if value is None else value

    max_steps = _coerce_limit(
        pick(("max_steps", "steps"), DEFAULT_MAX_STEPS),
        DEFAULT_MAX_STEPS,
        1,
        HARD_MAX_STEPS,
        "max_steps",
    )
    max_depth = _coerce_limit(
        pick(("max_depth", "depth"), DEFAULT_MAX_DEPTH),
        DEFAULT_MAX_DEPTH,
        1,
        HARD_MAX_DEPTH,
        "max_depth",
    )
    max_output_size = _coerce_limit(
        pick(("max_output_size", "max_output", "max_output_bytes"), DEFAULT_MAX_OUTPUT_SIZE),
        DEFAULT_MAX_OUTPUT_SIZE,
        0,
        HARD_MAX_OUTPUT_SIZE,
        "max_output_size",
    )
    return Limits(
        max_steps=max_steps,
        max_depth=max_depth,
        max_output_size=max_output_size,
    )
