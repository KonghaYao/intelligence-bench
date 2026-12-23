from __future__ import annotations

import heapq

from . import policy


def topological_order(job_map: dict) -> list:
    indegree = {jid: len(job["depends_on"]) for jid, job in job_map.items()}
    dependents = {jid: [] for jid in job_map}
    for jid, job in job_map.items():
        for dep in job["depends_on"]:
            if dep not in job_map:
                raise ValueError(f"unknown dependency {dep!r} of job {jid!r}")
            dependents[dep].append(jid)
    ready = [jid for jid, deg in indegree.items() if deg == 0]
    heapq.heapify(ready)
    order = []
    while ready:
        current = heapq.heappop(ready)
        order.append(current)
        for nxt in dependents[current]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                heapq.heappush(ready, nxt)
    if len(order) != len(job_map):
        raise ValueError("dependency cycle detected")
    return order


def build_waves(job_map: dict, order: list) -> list:
    level = {}
    for jid in order:
        deps = job_map[jid]["depends_on"]
        level[jid] = 0 if not deps else 1 + max(level[dep] for dep in deps)
    waves = []
    for jid in sorted(job_map, key=lambda item: (level[item], item)):
        while len(waves) <= level[jid]:
            waves.append([])
        waves[level[jid]].append(jid)
    return waves


def schedule_jobs(job_map: dict, order: list) -> list:
    max_par = policy.max_parallel()
    caps = policy.policy_snapshot()["suite_caps"]
    completed = set()
    started = set()
    active = {}
    schedule = []
    t = 0
    while len(completed) < len(order):
        for jid in [j for j, end in active.items() if end <= t]:
            del active[jid]
            completed.add(jid)
        ready = [
            jid
            for jid in order
            if jid not in started
            and all(dep in completed for dep in job_map[jid]["depends_on"])
        ]
        ready.sort(key=lambda jid: (-job_map[jid]["duration_sec"], jid))
        suite_active = {}
        for jid in active:
            suite = job_map[jid]["suite"]
            suite_active[suite] = suite_active.get(suite, 0) + 1
        for jid in ready:
            if len(active) >= max_par:
                break
            suite = job_map[jid]["suite"]
            cap = caps.get(suite)
            if cap is not None and suite_active.get(suite, 0) >= int(cap):
                continue
            dur = job_map[jid]["duration_sec"]
            active[jid] = t + dur
            started.add(jid)
            suite_active[suite] = suite_active.get(suite, 0) + 1
            schedule.append({"id": jid, "start_sec": t, "end_sec": t + dur})
        if not active:
            if len(started) == len(order):
                break
            raise ValueError("scheduling stalled")
        t = min(active.values())
    schedule.sort(key=lambda item: (item["start_sec"], item["id"]))
    return schedule


def build_plan(jobs_doc: dict) -> dict:
    jobs = jobs_doc["jobs"]
    job_map = {job["id"]: job for job in jobs}
    order = topological_order(job_map)
    waves = build_waves(job_map, order)
    schedule = schedule_jobs(job_map, order)
    plan_jobs = []
    for jid in sorted(job_map):
        job = job_map[jid]
        plan_jobs.append(
            {
                "id": job["id"],
                "suite": job["suite"],
                "depends_on": list(job["depends_on"]),
                "duration_sec": job["duration_sec"],
                "effective_timeout_sec": policy.effective_timeout(job),
                "max_retries": policy.max_retries(),
                "cache_enabled": job["cache"]["enabled"],
                "cache_key_inputs": list(job["cache"]["key_inputs"]),
            }
        )
    peak = 0
    for tpoint in sorted({item["start_sec"] for item in schedule}):
        concurrent = sum(
            1 for item in schedule if item["start_sec"] <= tpoint < item["end_sec"]
        )
        peak = max(peak, concurrent)
    wall = max((item["end_sec"] for item in schedule), default=0)
    return {
        "pipeline": jobs_doc.get("pipeline", "default"),
        "policy": policy.policy_snapshot(),
        "jobs": plan_jobs,
        "order": order,
        "waves": waves,
        "schedule": schedule,
        "summary": {
            "job_count": len(jobs),
            "estimated_wall_seconds": wall,
            "max_parallelism": max((len(w) for w in waves), default=0),
            "planned_peak_concurrency": peak,
        },
    }
