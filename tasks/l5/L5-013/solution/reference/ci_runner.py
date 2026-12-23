import argparse
import itertools
import json
import os
import subprocess
import sys
import tempfile
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED


class ConfigError(Exception):
    pass


def is_positive_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def load_config(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except OSError as exc:
        raise ConfigError(f"cannot read config: {exc}")
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise ConfigError(f"invalid JSON: {exc}")


def validate_and_expand(data):
    if not isinstance(data, dict):
        raise ConfigError("config root must be an object")
    if "jobs" not in data or not isinstance(data["jobs"], dict):
        raise ConfigError("jobs must be an object")

    max_parallel = data.get("max_parallel", 1)
    if not is_positive_int(max_parallel):
        raise ConfigError("max_parallel must be a positive integer")

    raw_jobs = data["jobs"]
    jobs = {}

    for name, raw_job in raw_jobs.items():
        if not isinstance(name, str):
            raise ConfigError("job name must be a string")
        if not isinstance(raw_job, dict):
            raise ConfigError(f"job {name} must be an object")
        if "cmd" not in raw_job or not isinstance(raw_job["cmd"], str):
            raise ConfigError(f"job {name} must have a string cmd")

        if "needs" in raw_job:
            raw_needs = raw_job["needs"]
            if not isinstance(raw_needs, list) or any(not isinstance(x, str) for x in raw_needs):
                raise ConfigError(f"job {name} needs must be a list of strings")
            needs = list(dict.fromkeys(raw_needs))
        else:
            needs = []

        matrix = None
        if "matrix" in raw_job:
            raw_matrix = raw_job["matrix"]
            if not isinstance(raw_matrix, dict) or len(raw_matrix) == 0:
                raise ConfigError(f"job {name} matrix must not be empty")
            normalized_matrix = {}
            for key, raw_values in raw_matrix.items():
                if not isinstance(key, str) or key == "":
                    raise ConfigError(f"job {name} matrix key must be a non-empty string")
                if not isinstance(raw_values, list) or len(raw_values) == 0:
                    raise ConfigError(f"job {name} matrix dimension {key} must not be empty")
                if any(not isinstance(value, str) for value in raw_values):
                    raise ConfigError(f"job {name} matrix values must be strings")
                if len(set(raw_values)) != len(raw_values):
                    raise ConfigError(f"job {name} matrix dimension {key} has duplicate values")
                normalized_matrix[key] = list(raw_values)
            matrix = normalized_matrix

        jobs[name] = {"cmd": raw_job["cmd"], "needs": needs, "matrix": matrix}

    for name, job in jobs.items():
        for dep in job["needs"]:
            if dep not in jobs:
                raise ConfigError(f"job {name} references unknown need {dep}")

    instance_meta = {}
    job_instances = {}

    for name, job in jobs.items():
        matrix = job["matrix"]
        if matrix is None:
            combinations = [{}]
        else:
            keys = sorted(matrix.keys())
            combinations = [
                dict(zip(keys, values))
                for values in itertools.product(*(matrix[key] for key in keys))
            ]

        ids = []
        for combo in combinations:
            if combo:
                suffix = ",".join(f"{key}={combo[key]}" for key in sorted(combo.keys()))
                instance_id = f"{name}[{suffix}]"
            else:
                instance_id = name

            if instance_id in instance_meta:
                raise ConfigError(f"duplicate instance id: {instance_id}")

            instance_meta[instance_id] = {
                "job": name,
                "cmd": job["cmd"],
                "matrix": combo,
            }
            ids.append(instance_id)

        job_instances[name] = ids

    deps_map = {}
    for instance_id, meta in instance_meta.items():
        job = jobs[meta["job"]]
        dependency_ids = set()
        for needed_job in job["needs"]:
            dependency_ids.update(job_instances[needed_job])
        deps_map[instance_id] = sorted(dependency_ids)

    dependents = {instance_id: [] for instance_id in instance_meta}
    indegree = {}
    for instance_id, dependencies in deps_map.items():
        indegree[instance_id] = len(dependencies)
        for dep in dependencies:
            dependents[dep].append(instance_id)

    queue = deque(
        instance_id for instance_id in instance_meta if indegree[instance_id] == 0
    )
    wave_of = {}
    processed = 0

    while queue:
        instance_id = queue.popleft()
        processed += 1
        dependencies = deps_map[instance_id]
        if dependencies:
            wave_of[instance_id] = max(wave_of[dep] + 1 for dep in dependencies)
        else:
            wave_of[instance_id] = 0

        for dependent in dependents[instance_id]:
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                queue.append(dependent)

    if processed != len(instance_meta):
        raise ConfigError("dependency cycle detected")

    buckets = {}
    for instance_id, wave_number in wave_of.items():
        buckets.setdefault(wave_number, []).append(instance_id)

    if buckets:
        max_wave = max(buckets.keys())
        waves = [
            sorted(buckets.get(wave_number, []))
            for wave_number in range(max_wave + 1)
        ]
    else:
        waves = []

    return {
        "max_parallel": max_parallel,
        "waves": waves,
        "instance_meta": instance_meta,
        "deps": deps_map,
    }


def execute_plan(plan, max_parallel, fail_fast):
    waves = plan["waves"]
    deps_map = plan["deps"]
    metas = plan["instance_meta"]
    results = {}
    fail_event = threading.Event()

    def worker(instance_id):
        meta = metas[instance_id]
        env = os.environ.copy()
        env["CI_JOB_ID"] = instance_id
        for key, value in meta["matrix"].items():
            env[f"MATRIX_{key.upper()}"] = value

        try:
            completed = subprocess.run(
                meta["cmd"],
                shell=True,
                cwd=os.getcwd(),
                env=env,
            )
            return_code = completed.returncode
        except Exception:
            return_code = 1

        if return_code != 0 and fail_fast:
            fail_event.set()
        return return_code

    with ThreadPoolExecutor(max_workers=max_parallel) as executor:
        for wave in waves:
            pending = deque(wave)
            futures = {}

            while pending or futures:
                if fail_fast and fail_event.is_set():
                    while pending:
                        instance_id = pending.popleft()
                        if instance_id not in results:
                            results[instance_id] = {
                                "status": "skipped",
                                "exit_code": None,
                            }

                while pending and len(futures) < max_parallel:
                    if fail_fast and fail_event.is_set():
                        break

                    instance_id = pending.popleft()
                    dependencies = deps_map[instance_id]

                    dependency_failed = any(
                        dep not in results or results[dep]["status"] != "success"
                        for dep in dependencies
                    )
                    if dependency_failed:
                        results[instance_id] = {
                            "status": "skipped",
                            "exit_code": None,
                        }
                        continue

                    future = executor.submit(worker, instance_id)
                    futures[future] = instance_id

                if futures:
                    done, _ = wait(list(futures.keys()), return_when=FIRST_COMPLETED)
                    for future in done:
                        instance_id = futures.pop(future)
                        try:
                            return_code = future.result()
                        except Exception:
                            return_code = 1

                        status = "success" if return_code == 0 else "failed"
                        results[instance_id] = {
                            "status": status,
                            "exit_code": return_code,
                        }
                        if return_code != 0 and fail_fast:
                            fail_event.set()

    return results


def build_report(plan, results):
    jobs_report = {}
    for instance_id in sorted(results.keys()):
        entry = results[instance_id]
        jobs_report[instance_id] = {
            "status": entry["status"],
            "exit_code": entry["exit_code"],
        }

    succeeded = 0
    failed = 0
    skipped = 0
    for entry in jobs_report.values():
        status = entry["status"]
        if status == "success":
            succeeded += 1
        elif status == "failed":
            failed += 1
        elif status == "skipped":
            skipped += 1

    overall_status = "success" if failed == 0 and skipped == 0 else "failed"

    return {
        "status": overall_status,
        "waves": [list(wave) for wave in plan["waves"]],
        "jobs": jobs_report,
        "summary": {
            "succeeded": succeeded,
            "failed": failed,
            "skipped": skipped,
        },
    }


def validate_report(report, plan):
    planned_ids = [instance_id for wave in plan["waves"] for instance_id in wave]
    jobs = report.get("jobs")

    if not isinstance(jobs, dict):
        raise RuntimeError("report jobs must be an object")
    if len(jobs) != len(planned_ids) or set(jobs.keys()) != set(planned_ids):
        raise RuntimeError("report does not contain each planned instance exactly once")
    if report.get("waves") != plan["waves"]:
        raise RuntimeError("report waves do not match plan")

    counts = {"succeeded": 0, "failed": 0, "skipped": 0}
    valid_statuses = {"success", "failed", "skipped"}

    for instance_id, entry in jobs.items():
        if not isinstance(entry, dict):
            raise RuntimeError(f"invalid entry for {instance_id}")
        status = entry.get("status")
        if status not in valid_statuses:
            raise RuntimeError(f"invalid status for {instance_id}")
        if "exit_code" not in entry:
            raise RuntimeError(f"missing exit_code for {instance_id}")

        exit_code = entry["exit_code"]
        if status == "success":
            if not isinstance(exit_code, int) or isinstance(exit_code, bool) or exit_code != 0:
                raise RuntimeError(f"invalid success exit_code for {instance_id}")
            counts["succeeded"] += 1
        elif status == "failed":
            if not isinstance(exit_code, int) or isinstance(exit_code, bool) or exit_code == 0:
                raise RuntimeError(f"invalid failed exit_code for {instance_id}")
            counts["failed"] += 1
        else:
            if exit_code is not None:
                raise RuntimeError(f"invalid skipped exit_code for {instance_id}")
            counts["skipped"] += 1

    if report.get("summary") != counts:
        raise RuntimeError("report summary is inconsistent")

    expected_status = "success" if counts["failed"] == 0 and counts["skipped"] == 0 else "failed"
    if report.get("status") != expected_status:
        raise RuntimeError("report status is inconsistent")


def atomic_write_json(path, payload):
    target = os.path.abspath(path)
    directory = os.path.dirname(target)
    os.makedirs(directory, exist_ok=True)

    fd, temp_path = tempfile.mkstemp(
        prefix=".ci-report-", suffix=".tmp", dir=directory, text=True
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, sort_keys=True, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp_path, target)
    except Exception:
        try:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
        except OSError:
            pass
        raise


def emit_json(payload):
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ci_runner.py")
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan_parser = subparsers.add_parser("plan")
    plan_parser.add_argument("config")

    run_parser = subparsers.add_parser("run")
    run_parser.add_argument("config")
    run_parser.add_argument("--report", default="report.json")
    run_parser.add_argument("--max-parallel", type=int, default=None)
    run_parser.add_argument("--fail-fast", action="store_true")

    args = parser.parse_args(argv)

    if args.command == "run" and args.max_parallel is not None and args.max_parallel <= 0:
        emit_json({"error": "max parallel must be a positive integer"})
        return 2

    try:
        data = load_config(args.config)
        plan = validate_and_expand(data)
    except ConfigError as exc:
        emit_json({"error": str(exc)})
        return 2

    if args.command == "plan":
        emit_json({"waves": plan["waves"]})
        return 0

    max_parallel = (
        args.max_parallel
        if args.max_parallel is not None
        else plan["max_parallel"]
    )

    results = execute_plan(plan, max_parallel, args.fail_fast)
    report = build_report(plan, results)

    try:
        validate_report(report, plan)
        atomic_write_json(args.report, report)
    except Exception as exc:
        emit_json({"error": f"finalization failed: {exc}"})
        return 1

    return 0 if report["status"] == "success" else 1


if __name__ == "__main__":
    sys.exit(main())
