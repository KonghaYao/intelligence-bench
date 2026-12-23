#!/usr/bin/env python3
import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor


def load_spec(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, UnicodeError) as exc:
        return None, ["cannot read spec: " + str(exc)]
    except json.JSONDecodeError as exc:
        return None, ["invalid JSON: " + str(exc)]

    if not isinstance(data, dict):
        return None, ["workflow definition must be a JSON object"]
    return data, []


def dedupe_errors(errors):
    result = []
    seen = set()
    for error in errors:
        if error not in seen:
            seen.add(error)
            result.append(error)
    return result


def validate_spec(data):
    errors = []

    if not isinstance(data, dict):
        return None, ["workflow definition must be a JSON object"]

    max_parallel = data.get("max_parallel", 2)
    if (
        isinstance(max_parallel, bool)
        or not isinstance(max_parallel, int)
        or max_parallel < 1
    ):
        errors.append("max_parallel must be a positive integer")

    tasks_raw = data.get("tasks")
    if not isinstance(tasks_raw, list):
        errors.append("tasks must be an array")
        tasks_raw = []

    tasks = {}
    seen_ids = set()

    for index, item in enumerate(tasks_raw):
        if not isinstance(item, dict):
            errors.append(f"task at index {index} must be an object")
            continue

        task_id = item.get("id")
        task_id_valid = False
        is_new_id = False

        if not isinstance(task_id, str) or task_id == "":
            errors.append(f"task at index {index} has an invalid id")
        else:
            task_id_valid = True
            if task_id in seen_ids:
                errors.append(f"duplicate task id: {task_id}")
            else:
                seen_ids.add(task_id)
                is_new_id = True

        cmd = item.get("cmd")
        cmd_valid = isinstance(cmd, str)
        if not cmd_valid:
            errors.append(f"task '{task_id}' must have a string cmd")

        depends_raw = item.get("depends_on", [])
        depends_on = []
        if not isinstance(depends_raw, list):
            errors.append(f"task '{task_id}' depends_on must be an array")
        else:
            for dep_index, dep in enumerate(depends_raw):
                if not isinstance(dep, str) or dep == "":
                    errors.append(
                        f"task '{task_id}' has an invalid dependency at index {dep_index}"
                    )
                else:
                    depends_on.append(dep)

        checks_raw = item.get("checks", [])
        checks = []
        if not isinstance(checks_raw, list):
            errors.append(f"task '{task_id}' checks must be an array")
        else:
            for check_index, check in enumerate(checks_raw):
                if not isinstance(check, str):
                    errors.append(
                        f"task '{task_id}' has an invalid check at index {check_index}"
                    )
                else:
                    checks.append(check)

        if task_id_valid and is_new_id and cmd_valid:
            tasks[task_id] = {
                "cmd": cmd,
                "depends_on": depends_on,
                "checks": checks,
            }

    if errors:
        return None, dedupe_errors(errors)

    for task_id in sorted(tasks):
        for dep in tasks[task_id]["depends_on"]:
            if dep not in tasks:
                errors.append(
                    f"task '{task_id}' depends on unknown task '{dep}'"
                )

    if errors:
        return None, dedupe_errors(errors)

    deps_by_task = {
        task_id: set(task["depends_on"])
        for task_id, task in tasks.items()
    }

    indegree = {
        task_id: len(deps_by_task[task_id])
        for task_id in tasks
    }
    graph = defaultdict(list)

    for task_id in sorted(tasks):
        for dep in sorted(deps_by_task[task_id]):
            graph[dep].append(task_id)

    queue = deque(
        sorted(task_id for task_id in tasks if indegree[task_id] == 0)
    )
    levels = {task_id: 0 for task_id in queue}
    max_dep_level = {}
    processed = 0

    while queue:
        current = queue.popleft()
        processed += 1

        for dependent in graph[current]:
            previous = max_dep_level.get(dependent)
            if previous is None or levels[current] > previous:
                max_dep_level[dependent] = levels[current]

            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                levels[dependent] = max_dep_level[dependent] + 1
                queue.append(dependent)

    if processed != len(tasks):
        return None, ["dependency cycle detected"]

    waves = []
    if levels:
        max_level = max(levels.values())
        for level in range(max_level + 1):
            wave = sorted(
                task_id
                for task_id, task_level in levels.items()
                if task_level == level
            )
            if wave:
                waves.append(wave)

    order = [task_id for wave in waves for task_id in wave]

    normalized_tasks = {}
    for task_id, task in tasks.items():
        normalized_tasks[task_id] = {
            "cmd": task["cmd"],
            "depends_on": sorted(deps_by_task[task_id]),
            "checks": list(task["checks"]),
        }

    return {
        "max_parallel": max_parallel,
        "tasks": normalized_tasks,
        "waves": waves,
        "order": order,
    }, []


def run_shell(command):
    try:
        completed = subprocess.run(
            ["/bin/sh", "-c", command],
            cwd=os.getcwd(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return completed.returncode
    except OSError:
        return 127


def execute_task(task):
    started_at = time.time()

    exit_code = run_shell(task["cmd"])
    if exit_code == 0:
        for check in task["checks"]:
            exit_code = run_shell(check)
            if exit_code != 0:
                break

    finished_at = time.time()
    status = "success" if exit_code == 0 else "failed"

    return {
        "status": status,
        "exit_code": int(exit_code),
        "started_at": started_at,
        "finished_at": finished_at,
    }


def execute_workflow(model):
    tasks = model["tasks"]
    waves = model["waves"]
    max_parallel = model["max_parallel"]
    results = {}

    for wave in waves:
        runnable = []

        for task_id in wave:
            dependencies = tasks[task_id]["depends_on"]
            dependencies_succeeded = all(
                results.get(dep, {}).get("status") == "success"
                for dep in dependencies
            )

            if dependencies_succeeded:
                runnable.append(task_id)
            else:
                results[task_id] = {
                    "status": "skipped",
                    "exit_code": None,
                    "started_at": None,
                    "finished_at": None,
                }

        if runnable:
            worker_count = min(max_parallel, len(runnable))
            with ThreadPoolExecutor(max_workers=worker_count) as executor:
                future_map = {
                    executor.submit(execute_task, tasks[task_id]): task_id
                    for task_id in runnable
                }

                for future in future_map:
                    task_id = future_map[future]
                    results[task_id] = future.result()

    succeeded = 0
    failed = 0
    skipped = 0

    for result in results.values():
        if result["status"] == "success":
            succeeded += 1
        elif result["status"] == "failed":
            failed += 1
        else:
            skipped += 1

    report_status = "success" if failed == 0 and skipped == 0 else "failed"

    ordered_tasks = {}
    for task_id in sorted(results):
        result = results[task_id]
        ordered_tasks[task_id] = {
            "status": result["status"],
            "exit_code": result["exit_code"],
            "started_at": result["started_at"],
            "finished_at": result["finished_at"],
        }

    return {
        "status": report_status,
        "waves": waves,
        "tasks": ordered_tasks,
        "summary": {
            "succeeded": succeeded,
            "failed": failed,
            "skipped": skipped,
        },
    }


def write_report_atomic(report, path):
    target_path = os.path.abspath(path)
    directory = os.path.dirname(target_path)
    os.makedirs(directory, exist_ok=True)

    fd, temp_path = tempfile.mkstemp(
        prefix=".workflow-report-",
        suffix=".tmp",
        dir=directory,
    )

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, target_path)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def emit_json(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="workflow.py")
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate_parser = subparsers.add_parser("validate")
    validate_parser.add_argument("spec")

    plan_parser = subparsers.add_parser("plan")
    plan_parser.add_argument("spec")

    run_parser = subparsers.add_parser("run")
    run_parser.add_argument("spec")
    run_parser.add_argument("--report", default="run-report.json")

    args = parser.parse_args(argv)

    data, load_errors = load_spec(args.spec)
    if load_errors:
        emit_json({"valid": False, "errors": load_errors})
        return 2

    model, validation_errors = validate_spec(data)
    if validation_errors:
        emit_json({"valid": False, "errors": validation_errors})
        return 2

    if args.command == "validate":
        emit_json(
            {
                "valid": True,
                "waves": model["waves"],
                "order": model["order"],
            }
        )
        return 0

    if args.command == "plan":
        emit_json(
            {
                "waves": model["waves"],
                "max_parallel": model["max_parallel"],
            }
        )
        return 0

    report = execute_workflow(model)

    try:
        write_report_atomic(report, args.report)
    except OSError as exc:
        sys.stderr.write("failed to write report: " + str(exc) + "\n")
        return 1

    return 0 if report["status"] == "success" else 1


if __name__ == "__main__":
    sys.exit(main())
