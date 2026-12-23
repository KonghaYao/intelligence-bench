from __future__ import annotations

import json
import math
from pathlib import Path

from . import policy
from .cache import compute_cache_key, declared_inputs

DEFAULT_RUNNER_CAPACITY = {"default": 4}
CONTENTION_TOTAL_FACTOR = 0.20
CONTENTION_SUITE_FACTOR = 0.25
OBJECTIVE_FORMULA = "mean_wall_seconds + 20 * timeouts + 5 * retries"


def load_events(history_dir) -> list:
    base = Path(history_dir)
    if not base.is_dir():
        raise FileNotFoundError(f"history directory not found: {base}")
    events_dir = base / "events"
    if events_dir.is_dir():
        files = sorted(events_dir.glob("*.json"))
    else:
        files = sorted(base.glob("*.json"))
    events = []
    for path in files:
        event = json.loads(path.read_text(encoding="utf-8"))
        event.setdefault("run_id", path.stem)
        events.append(event)
    events.sort(key=lambda item: (item.get("date", ""), item["run_id"]))
    return events


def _normalize_jobs(event: dict) -> list:
    jobs = []
    for raw in event.get("jobs", []):
        job = dict(raw)
        job.setdefault("depends_on", [])
        job.setdefault("suite", "core")
        job["depends_on"] = sorted(set(job.get("depends_on") or []))
        job["base_duration_sec"] = int(job["base_duration_sec"])
        cache = dict(job.get("cache") or {})
        cache.setdefault("enabled", bool(job.get("cacheable", False)))
        cache.setdefault("key_inputs", [])
        cache.setdefault(
            "restore_sec",
            max(10, int(job["base_duration_sec"] * 0.2)),
        )
        job["cache"] = {
            "enabled": bool(cache["enabled"]),
            "key_inputs": list(cache.get("key_inputs") or []),
            "restore_sec": int(cache["restore_sec"]),
        }
        job.setdefault("inputs", {})
        job.setdefault("failure", None)
        jobs.append(job)
    jobs.sort(key=lambda item: item["id"])
    return jobs


def _failure_kind(job: dict, attempt: int):
    failure = job.get("failure")
    if not failure:
        return None
    kind = failure.get("kind", "deterministic")
    if kind == "transient" and attempt > 1:
        return None
    return kind


def simulate_event(event: dict, cache_store: dict) -> dict:
    jobs = _normalize_jobs(event)
    job_map = {job["id"]: job for job in jobs}
    runner_capacity = dict(DEFAULT_RUNNER_CAPACITY)
    runner_capacity.update(event.get("runner_capacity") or {})
    total_cap = int(runner_capacity.get("default", 4))
    max_par = policy.max_parallel()
    caps = policy.policy_snapshot()["suite_caps"]

    cache_keys = {}
    cache_snapshots = {}
    base_for_job = {}
    cache_hits = 0
    cache_misses = 0
    cache_violations = 0
    for job in jobs:
        base_for_job[job["id"]] = job["base_duration_sec"]
        if not job["cache"]["enabled"]:
            continue
        key = compute_cache_key(job, job["inputs"])
        snapshot = declared_inputs(job, job["inputs"])
        cache_keys[job["id"]] = key
        cache_snapshots[job["id"]] = snapshot
        stored = cache_store.get(job["id"], {})
        if key in stored:
            if stored[key] == snapshot:
                cache_hits += 1
                base_for_job[job["id"]] = job["cache"]["restore_sec"]
            else:
                cache_violations += 1
                cache_misses += 1
        else:
            cache_misses += 1

    pending = {job["id"] for job in jobs}
    done = set()
    retry_queue = []
    active = []
    timeouts = 0
    retries = 0
    failures = 0
    t = 0

    def suite_count(active_list):
        counts = {}
        for item in active_list:
            suite = item["job"]["suite"]
            counts[suite] = counts.get(suite, 0) + 1
        return counts

    while len(done) < len(jobs) or active:
        finished = [item for item in active if item["end"] <= t]
        finished.sort(key=lambda item: (item["end"], item["job"]["id"], item["attempt"]))
        for item in finished:
            active.remove(item)
            job = item["job"]
            outcome = item["outcome"]
            if outcome is None:
                done.add(job["id"])
                if job["cache"]["enabled"]:
                    cache_store.setdefault(job["id"], {})[
                        cache_keys[job["id"]]
                    ] = cache_snapshots[job["id"]]
                continue
            if outcome == "timeout":
                timeouts += 1
            attempt = item["attempt"]
            if attempt <= policy.max_retries() and policy.retry_allowed(outcome):
                retry_queue.append(
                    {
                        "job": job,
                        "attempt": attempt + 1,
                        "base_duration": item["base_duration"],
                    }
                )
            else:
                failures += 1
                done.add(job["id"])

        candidates = []
        for job in jobs:
            if job["id"] in pending and all(dep in done for dep in job["depends_on"]):
                candidates.append(
                    {
                        "job": job,
                        "attempt": 1,
                        "base_duration": base_for_job[job["id"]],
                    }
                )
        candidates.extend(retry_queue)
        candidates.sort(
            key=lambda item: (-item["base_duration"], item["job"]["id"], item["attempt"])
        )
        retry_queue = []

        while candidates and len(active) < max_par:
            suite_active = suite_count(active)
            chosen_index = None
            for idx, candidate in enumerate(candidates):
                suite = candidate["job"]["suite"]
                cap = caps.get(suite)
                if cap is not None and suite_active.get(suite, 0) >= int(cap):
                    continue
                chosen_index = idx
                break
            if chosen_index is None:
                break
            candidate = candidates.pop(chosen_index)
            job = candidate["job"]
            suite = job["suite"]
            pending.discard(job["id"])
            suite_active_after = suite_active.get(suite, 0) + 1
            total_active = len(active) + 1
            suite_excess = 0
            if suite != "default" and suite in runner_capacity:
                suite_runner_cap = int(runner_capacity[suite])
                suite_excess = max(0, suite_active_after - suite_runner_cap)
            slowdown = (
                1.0
                + CONTENTION_TOTAL_FACTOR * max(0, total_active - total_cap)
                + CONTENTION_SUITE_FACTOR * suite_excess
            )
            effective_duration = max(
                1, int(math.ceil(candidate["base_duration"] * slowdown))
            )
            timeout = policy.effective_timeout(job)
            outcome = _failure_kind(job, candidate["attempt"])
            if effective_duration > timeout:
                duration = timeout
                outcome = "timeout"
            else:
                duration = effective_duration
            if candidate["attempt"] > 1:
                retries += 1
            active.append(
                {
                    "job": job,
                    "attempt": candidate["attempt"],
                    "base_duration": candidate["base_duration"],
                    "end": t + duration,
                    "outcome": outcome,
                }
            )

        if active:
            t = min(item["end"] for item in active)
        else:
            if len(done) >= len(jobs):
                break
            raise ValueError(f"replay stalled in run {event.get('run_id')}: unresolved dependencies")

    return {
        "run_id": event.get("run_id", "unknown"),
        "wall_seconds": t,
        "timeouts": timeouts,
        "retries": retries,
        "failures": failures,
        "cache_hits": cache_hits,
        "cache_misses": cache_misses,
        "cache_violations": cache_violations,
    }


def replay_history(history_dir) -> dict:
    events = load_events(history_dir)
    cache_store = {}
    results = []
    for event in events:
        results.append(simulate_event(event, cache_store))
    runs = len(results)
    total_wall = sum(item["wall_seconds"] for item in results)
    timeouts = sum(item["timeouts"] for item in results)
    retries = sum(item["retries"] for item in results)
    failures = sum(item["failures"] for item in results)
    cache_hits = sum(item["cache_hits"] for item in results)
    cache_misses = sum(item["cache_misses"] for item in results)
    cache_violations = sum(item["cache_violations"] for item in results)
    mean_wall = round(total_wall / runs, 2) if runs else 0.0
    objective = round(mean_wall + 20 * timeouts + 5 * retries, 2)
    return {
        "runs": runs,
        "run_ids": [item["run_id"] for item in results],
        "total_wall_seconds": total_wall,
        "mean_wall_seconds": mean_wall,
        "timeouts": timeouts,
        "retries": retries,
        "failures": failures,
        "cache_hits": cache_hits,
        "cache_misses": cache_misses,
        "cache_violations": cache_violations,
        "objective": objective,
        "objective_formula": OBJECTIVE_FORMULA,
    }
