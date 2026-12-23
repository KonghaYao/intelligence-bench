from __future__ import annotations

import hashlib
import json


def compute_cache_key(job: dict, inputs: dict) -> str:
    """Derive a cache key for a job from its recorded inputs."""
    payload = {"job": job["id"], "inputs": dict(inputs)}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
