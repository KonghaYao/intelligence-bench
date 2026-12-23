"""Retry policy helpers."""

from __future__ import annotations


def classify_failure(returncode: int | None, stderr: str, timed_out: bool = False) -> str:
    """Return 'permanent' or 'transient' for a failed execution."""
    return "transient"


def compute_backoff(attempts: int, base: float = 0.2, cap: float = 30.0) -> float:
    """Delay in seconds before the next attempt."""
    return 0.0
