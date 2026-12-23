from __future__ import annotations

import hashlib
import json


def declared_inputs(job: dict, inputs: dict) -> dict:
    """Select only the cache inputs a job declares as semantically relevant."""
    key_inputs = list((job.get("cache") or {}).get("key_inputs") or [])
    if not key_inputs:
        return {name: inputs.get(name) for name in sorted(inputs)}
    return {name: inputs.get(name) for name in sorted(set(key_inputs))}


def compute_cache_key(job: dict, inputs: dict) -> str:
    """Derive a cache key from declared inputs, ignoring volatile metadata."""
    payload = {"job": job["id"], "inputs": declared_inputs(job, inputs)}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
