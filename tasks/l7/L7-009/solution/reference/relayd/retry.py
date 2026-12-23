"""Retry policy helpers."""

from __future__ import annotations


def classify_failure(returncode: int | None, stderr: str, timed_out: bool = False) -> str:
    """Return 'permanent' or 'transient' for a failed execution."""
    if timed_out:
        return "transient"
    if returncode == 2:
        return "permanent"
    text = (stderr or "").strip()
    if "PERMANENT" in text or text.lower().startswith("permanent:"):
        return "permanent"
    return "transient"


def compute_backoff(attempts: int, base: float = 0.2, cap: float = 30.0) -> float:
    """Bounded exponential delay in seconds before the next attempt."""
    base = max(0.0, float(base))
    cap = max(0.0, float(cap))
    if base == 0.0 or cap == 0.0:
        return 0.0
    exponent = max(0, int(attempts) - 1)
    if exponent > 20:
        delay = cap
    else:
        delay = base * (2 ** exponent)
    return float(min(cap, delay))
