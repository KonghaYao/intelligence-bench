from __future__ import annotations

import json
from pathlib import Path

REQUIRED_JOB_FIELDS = ("id", "suite", "depends_on", "duration_sec")


def normalize_job(raw: dict) -> dict:
    job = dict(raw)
    for field in REQUIRED_JOB_FIELDS:
        if field not in job:
            raise ValueError(f"job missing field {field!r}: {raw!r}")
    job["depends_on"] = sorted(set(job.get("depends_on") or []))
    job["duration_sec"] = int(job["duration_sec"])
    cache = dict(job.get("cache") or {})
    cache.setdefault("enabled", bool(job.get("cacheable", False)))
    cache.setdefault("key_inputs", [])
    cache.setdefault("restore_sec", max(10, int(job["duration_sec"] * 0.2)))
    job["cache"] = {
        "enabled": bool(cache["enabled"]),
        "key_inputs": list(cache.get("key_inputs") or []),
        "restore_sec": int(cache["restore_sec"]),
    }
    job["cacheable"] = job["cache"]["enabled"]
    return job


def load_jobs(jobs_dir) -> dict:
    base = Path(jobs_dir)
    if not base.exists():
        raise FileNotFoundError(f"jobs directory not found: {base}")
    files = [base] if base.is_file() else sorted(base.glob("*.json"))
    if not files:
        raise ValueError(f"no job files in {base}")
    pipeline = None
    jobs = []
    seen = set()
    for path in files:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            raw_jobs = data
        elif isinstance(data, dict) and "jobs" in data:
            raw_jobs = data["jobs"]
            if pipeline is None:
                pipeline = data.get("pipeline")
        else:
            raise ValueError(f"invalid job file {path}: expected object with jobs")
        for raw in raw_jobs:
            job = normalize_job(raw)
            if job["id"] in seen:
                raise ValueError(f"duplicate job id: {job['id']}")
            seen.add(job["id"])
            jobs.append(job)
    jobs.sort(key=lambda item: item["id"])
    return {"pipeline": pipeline or "default", "jobs": jobs}
