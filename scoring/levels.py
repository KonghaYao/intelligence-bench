"""Level evaluation rules for intelligence-bench (RFC-0001 / RFC-0002)."""

from __future__ import annotations

from collections.abc import Mapping

LEVELS: tuple[str, ...] = tuple(f"L{i}" for i in range(1, 10))
ACTIVE_LEVELS: tuple[str, ...] = LEVELS[:8]


def pass_count(total: int) -> int:
    """Return the minimum number of correct answers required to pass a paper."""
    if total < 1:
        raise ValueError("total must be positive")
    return (9 * total + 9) // 10


def is_pass(correct: int, total: int) -> bool:
    """Return True when correct / total >= 0.9 using exact integer arithmetic."""
    if total < 1:
        raise ValueError("total must be positive")
    if not 0 <= correct <= total:
        raise ValueError("correct must be between 0 and total")
    return correct * 10 >= total * 9


def final_level(results: Mapping[str, bool]) -> str | None:
    """Return the highest contiguous passed level, or None below L1.

    Strict cumulative rule: L(m) = max { k | all i <= k passed }.
    """
    level: str | None = None
    for name in LEVELS:
        if not results.get(name, False):
            break
        level = name
    return level
