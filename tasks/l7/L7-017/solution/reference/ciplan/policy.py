from __future__ import annotations

import math

POLICY = {
    "name": "p2-bounded-concurrency-cache",
    "max_parallel": 4,
    "suite_caps": {"integration": 2, "e2e": 1},
    "base_timeout_sec": 600,
    "timeout_factor": 1.5,
    "max_retries": 1,
    "retryable_failure_kinds": ["transient"],
}


def max_parallel() -> int:
    return int(POLICY["max_parallel"])


def suite_cap(suite: str):
    caps = POLICY.get("suite_caps") or {}
    return caps.get(suite)


def effective_timeout(job: dict) -> int:
    base = int(POLICY["base_timeout_sec"])
    factor = float(POLICY["timeout_factor"])
    if factor <= 1.0:
        return base
    duration = job.get("duration_sec", job.get("base_duration_sec", 0))
    return max(base, int(math.ceil(duration * factor)))


def max_retries() -> int:
    return int(POLICY["max_retries"])


def retry_allowed(kind: str) -> bool:
    return kind in set(POLICY["retryable_failure_kinds"])


def policy_snapshot() -> dict:
    return {
        "name": POLICY["name"],
        "max_parallel": POLICY["max_parallel"],
        "suite_caps": dict(POLICY.get("suite_caps") or {}),
        "base_timeout_sec": POLICY["base_timeout_sec"],
        "timeout_factor": POLICY["timeout_factor"],
        "max_retries": POLICY["max_retries"],
        "retryable_failure_kinds": list(POLICY["retryable_failure_kinds"]),
    }
