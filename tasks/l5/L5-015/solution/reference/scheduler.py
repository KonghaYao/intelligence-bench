#!/usr/bin/env python3
"""Deterministic batch job scheduler and schedule verifier."""

import heapq
import json
import sys
from collections import Counter


class InputError(Exception):
    """Raised for structurally invalid input or an invalid job configuration."""


class Config:
    __slots__ = ("parallelism", "ids", "id_set", "durations", "deps", "topo")

    def __init__(self, parallelism, ids, durations, deps, topo):
        self.parallelism = parallelism
        self.ids = ids
        self.id_set = set(ids)
        self.durations = durations
        self.deps = deps
        self.topo = topo


def is_int(value):
    return type(value) is int


def _bad_json_constant(value):
    raise ValueError("invalid JSON constant: " + value)


def load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except OSError as exc:
        raise InputError("cannot read %s: %s" % (path, exc)) from None

    try:
        return json.loads(text, parse_constant=_bad_json_constant)
    except ValueError as exc:
        raise InputError("invalid JSON in %s: %s" % (path, exc)) from None


def parse_config(data):
    if not isinstance(data, dict):
        raise InputError("jobs configuration must be a JSON object")

    if "parallelism" not in data:
        raise InputError("missing field: parallelism")
    parallelism = data["parallelism"]
    if not is_int(parallelism) or parallelism <= 0:
        raise InputError("parallelism must be a positive integer")

    if "jobs" not in data:
        raise InputError("missing field: jobs")
    jobs = data["jobs"]
    if not isinstance(jobs, list):
        raise InputError("jobs must be a list")

    ids = []
    durations = {}
    raw_deps = {}

    for index, job in enumerate(jobs):
        if not isinstance(job, dict):
            raise InputError("job at index %d must be an object" % index)

        if "id" not in job:
            raise InputError("job at index %d is missing id" % index)
        job_id = job["id"]
        if not isinstance(job_id, str) or job_id == "":
            raise InputError("job at index %d has a non-string or empty id" % index)
        if job_id in durations:
            raise InputError("duplicate job id: %r" % job_id)

        if "duration" not in job:
            raise InputError("job %r is missing duration" % job_id)
        duration = job["duration"]
        if not is_int(duration) or duration <= 0:
            raise InputError("job %r duration must be a positive integer" % job_id)

        if "deps" not in job:
            raise InputError("job %r is missing deps" % job_id)
        deps_value = job["deps"]
        if not isinstance(deps_value, list):
            raise InputError("job %r deps must be a list" % job_id)
        for dep in deps_value:
            if not isinstance(dep, str):
                raise InputError("job %r has a non-string dependency" % job_id)

        ids.append(job_id)
        durations[job_id] = duration
        raw_deps[job_id] = deps_value

    deps = {}
    for job_id in ids:
        dep_set = set()
        for dep in raw_deps[job_id]:
            if dep == job_id:
                raise InputError("job %r depends on itself" % job_id)
            if dep not in durations:
                raise InputError("job %r has unknown dependency %r" % (job_id, dep))
            dep_set.add(dep)
        deps[job_id] = dep_set

    indegree = {job_id: len(deps[job_id]) for job_id in ids}
    dependents = {job_id: [] for job_id in ids}
    for job_id in ids:
        for dep in deps[job_id]:
            dependents[dep].append(job_id)

    heap = [job_id for job_id in ids if indegree[job_id] == 0]
    heapq.heapify(heap)
    topo = []

    while heap:
        job_id = heapq.heappop(heap)
        topo.append(job_id)
        for nxt in dependents[job_id]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                heapq.heappush(heap, nxt)

    if len(topo) != len(ids):
        raise InputError("dependency graph contains a cycle")

    return Config(parallelism, ids, durations, deps, topo)


def build_schedule(config):
    parallelism = config.parallelism
    not_started = set(config.ids)
    ready = set()
    running = {}
    completed = set()
    starts = {}
    finishes = {}

    total = len(config.ids)
    current_time = 0

    while len(completed) < total:
        released = [
            job_id
            for job_id, finish_time in running.items()
            if finish_time <= current_time
        ]
        for job_id in released:
            del running[job_id]
            completed.add(job_id)

        for job_id in list(not_started):
            if config.deps[job_id].issubset(completed):
                not_started.remove(job_id)
                ready.add(job_id)

        while len(running) < parallelism and ready:
            job_id = min(ready)
            ready.remove(job_id)
            starts[job_id] = current_time
            finishes[job_id] = current_time + config.durations[job_id]
            running[job_id] = finishes[job_id]

        if len(completed) == total:
            break

        if not running:
            raise InputError(
                "scheduling deadlock: unfinished jobs exist but none are running or ready"
            )

        current_time = min(running.values())

    return [
        {"id": job_id, "start": starts[job_id], "finish": finishes[job_id]}
        for job_id in sorted(config.ids)
    ]


def compute_critical_path(config):
    dp = {}
    best = 0

    for job_id in config.topo:
        dependency_best = 0
        for dep in config.deps[job_id]:
            if dp[dep] > dependency_best:
                dependency_best = dp[dep]
        dp[job_id] = config.durations[job_id] + dependency_best
        if dp[job_id] > best:
            best = dp[job_id]

    return best


def validate_schedule_structure(data):
    if not isinstance(data, dict):
        raise InputError("schedule file must be a JSON object")

    if "schedule" not in data:
        raise InputError("schedule file is missing field: schedule")
    raw_schedule = data["schedule"]
    if not isinstance(raw_schedule, list):
        raise InputError("schedule must be a list")

    records = []
    for index, item in enumerate(raw_schedule):
        if not isinstance(item, dict):
            raise InputError("schedule entry at index %d must be an object" % index)

        if "id" not in item:
            raise InputError("schedule entry at index %d is missing id" % index)
        if "start" not in item:
            raise InputError("schedule entry at index %d is missing start" % index)
        if "finish" not in item:
            raise InputError("schedule entry at index %d is missing finish" % index)

        job_id = item["id"]
        start = item["start"]
        finish = item["finish"]

        if not isinstance(job_id, str):
            raise InputError("schedule entry at index %d has a non-string id" % index)
        if not is_int(start):
            raise InputError("schedule entry at index %d has a non-integer start" % index)
        if not is_int(finish):
            raise InputError("schedule entry at index %d has a non-integer finish" % index)

        records.append({"id": job_id, "start": start, "finish": finish})

    return records


def verify_schedule(config, records):
    errors = []
    counts = Counter()
    by_id = {}

    for record in records:
        job_id = record["id"]
        counts[job_id] += 1
        if job_id not in by_id:
            by_id[job_id] = record

    for job_id in sorted(config.id_set):
        if counts.get(job_id, 0) == 0:
            errors.append("missing schedule entry for job %r" % job_id)

    for job_id in sorted(counts):
        if job_id not in config.id_set:
            errors.append("unknown job in schedule: %r" % job_id)
        elif counts[job_id] > 1:
            errors.append(
                "duplicate schedule entry for job %r: %d entries"
                % (job_id, counts[job_id])
            )

    for record in records:
        job_id = record["id"]
        start = record["start"]
        finish = record["finish"]

        if start < 0:
            errors.append("negative start for job %r: %d" % (job_id, start))

        if job_id in config.id_set:
            duration = config.durations[job_id]
            expected_finish = start + duration
            if finish != expected_finish:
                errors.append(
                    "finish mismatch for job %r: finish=%d, expected=%d "
                    "(start=%d, duration=%d)"
                    % (job_id, finish, expected_finish, start, duration)
                )

    for job_id in sorted(config.id_set):
        record = by_id.get(job_id)
        if record is None:
            continue

        for dep in sorted(config.deps[job_id]):
            dep_record = by_id.get(dep)
            if dep_record is None:
                continue
            if dep_record["finish"] > record["start"]:
                errors.append(
                    "dependency violation: job %r starts at %d before dependency %r "
                    "finishes at %d"
                    % (
                        job_id,
                        record["start"],
                        dep,
                        dep_record["finish"],
                    )
                )

    start_events = Counter()
    end_events = Counter()

    for record in records:
        start = record["start"]
        finish = record["finish"]
        if finish > start:
            start_events[start] += 1
            end_events[finish] += 1

    event_times = sorted(set(start_events) | set(end_events))
    concurrency = 0

    for moment in event_times:
        concurrency -= end_events.get(moment, 0)
        concurrency += start_events.get(moment, 0)
        if concurrency > config.parallelism:
            errors.append(
                "capacity violation at time %d: %d running jobs exceeds parallelism %d"
                % (moment, concurrency, config.parallelism)
            )

    errors.sort()
    return errors


def emit(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")


def usage_error():
    emit(
        {
            "error": (
                "usage: scheduler.py plan <jobs.json> | "
                "scheduler.py verify <jobs.json> <schedule.json>"
            )
        }
    )
    return 2


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]

    if not argv:
        return usage_error()

    command = argv[0]

    if command == "plan":
        if len(argv) != 2:
            return usage_error()

        try:
            data = load_json(argv[1])
            config = parse_config(data)
            records = build_schedule(config)
        except InputError as exc:
            emit({"error": str(exc)})
            return 2

        internal_errors = verify_schedule(config, records)
        if internal_errors:
            emit({"error": "internal verification failed: " + "; ".join(internal_errors)})
            return 2

        makespan = max((record["finish"] for record in records), default=0)
        critical_path = compute_critical_path(config)

        emit(
            {
                "schedule": records,
                "makespan": makespan,
                "critical_path": critical_path,
                "verified": True,
            }
        )
        return 0

    if command == "verify":
        if len(argv) != 3:
            return usage_error()

        try:
            config_data = load_json(argv[1])
            config = parse_config(config_data)
            schedule_data = load_json(argv[2])
            records = validate_schedule_structure(schedule_data)
        except InputError as exc:
            emit({"error": str(exc)})
            return 2

        errors = verify_schedule(config, records)
        if errors:
            emit({"valid": False, "errors": errors})
            return 1

        emit({"valid": True, "errors": []})
        return 0

    return usage_error()


if __name__ == "__main__":
    raise SystemExit(main())
