"""A small reusable workflow engine using only the Python standard library."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any, Callable, Iterable

__all__ = ["WorkflowError", "Engine"]


class WorkflowError(Exception):
    """Raised for workflow definition, planning, state, or consistency errors."""


@dataclass(frozen=True)
class _Task:
    name: str
    fn: Callable[[dict[str, Any]], object]
    depends_on: tuple[str, ...]
    verify: Callable[[object, dict[str, Any]], bool] | None = None


class Engine:
    """Dependency-aware workflow engine with verification and checkpoints."""

    def __init__(self, max_parallel: int = 2, state_path: str | None = None) -> None:
        if isinstance(max_parallel, bool) or not isinstance(max_parallel, int) or max_parallel < 1:
            raise WorkflowError("max_parallel must be a positive integer")

        if state_path is not None:
            try:
                state_path = os.fspath(state_path)
            except TypeError as exc:
                raise WorkflowError("state_path must be a path string or None") from exc
            if not isinstance(state_path, str) or state_path == "":
                raise WorkflowError("state_path must be a non-empty string or None")

        self.max_parallel = max_parallel
        self.state_path = state_path
        self._tasks: list[_Task] = []
        self._lock = threading.RLock()

    def add_task(
        self,
        name: str,
        fn: Callable[[dict[str, Any]], object],
        depends_on: Iterable[str] = (),
        verify: Callable[[object, dict[str, Any]], bool] | None = None,
    ) -> None:
        if not isinstance(name, str):
            raise WorkflowError("Task name must be a string")
        if not callable(fn):
            raise WorkflowError(f"Task {name!r} function must be callable")
        if verify is not None and not callable(verify):
            raise WorkflowError(f"Task {name!r} verify callback must be callable or None")

        try:
            if isinstance(depends_on, str):
                raw_dependencies = (depends_on,)
            else:
                raw_dependencies = tuple(depends_on)
        except TypeError as exc:
            raise WorkflowError(f"Task {name!r} depends_on must be iterable") from exc

        for dependency in raw_dependencies:
            if not isinstance(dependency, str):
                raise WorkflowError(f"Task {name!r} dependency names must be strings")

        dependencies = tuple(dict.fromkeys(raw_dependencies))
        task = _Task(
            name=name,
            fn=fn,
            depends_on=dependencies,
            verify=verify,
        )
        with self._lock:
            self._tasks.append(task)

    def plan(self) -> list[list[str]]:
        with self._lock:
            tasks = list(self._tasks)

        if not tasks:
            return []

        counts: dict[str, int] = {}
        for task in tasks:
            counts[task.name] = counts.get(task.name, 0) + 1
        duplicates = sorted(name for name, count in counts.items() if count > 1)
        if duplicates:
            raise WorkflowError(f"Duplicate task name(s): {', '.join(duplicates)}")

        names = [task.name for task in tasks]
        name_set = set(names)

        unknown: list[str] = []
        for task in tasks:
            for dependency in task.depends_on:
                if dependency not in name_set:
                    unknown.append(f"{task.name}->{dependency}")
        if unknown:
            raise WorkflowError(f"Unknown dependency reference(s): {', '.join(sorted(unknown))}")

        indegree = {task.name: len(task.depends_on) for task in tasks}
        dependents: dict[str, list[str]] = {name: [] for name in names}
        for task in tasks:
            for dependency in task.depends_on:
                dependents[dependency].append(task.name)

        levels = {name: 0 for name in names}
        queue = deque(sorted(name for name in names if indegree[name] == 0))
        processed = 0

        while queue:
            node = queue.popleft()
            processed += 1
            candidate_level = levels[node] + 1
            for child in dependents[node]:
                if candidate_level > levels[child]:
                    levels[child] = candidate_level
                indegree[child] -= 1
                if indegree[child] == 0:
                    queue.append(child)

        if processed != len(names):
            raise WorkflowError("Workflow contains a dependency cycle")

        max_level = max(levels.values(), default=0)
        waves: list[list[str]] = [[] for _ in range(max_level + 1)]
        for name in names:
            waves[levels[name]].append(name)

        return [sorted(wave) for wave in waves if wave]

    def _load_checkpoint(self) -> dict[str, dict[str, Any]]:
        if self.state_path is None:
            return {}

        try:
            with open(self.state_path, "r", encoding="utf-8") as handle:
                raw = handle.read()
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeDecodeError) as exc:
            raise WorkflowError(
                f"Unable to read state file {self.state_path!r}: {exc}"
            ) from exc

        def reject_constant(token: str) -> None:
            raise ValueError(f"invalid JSON constant {token}")

        try:
            data = json.loads(raw, parse_constant=reject_constant)
        except (json.JSONDecodeError, ValueError) as exc:
            raise WorkflowError(
                f"Corrupted state file {self.state_path!r}: invalid JSON"
            ) from exc

        if not isinstance(data, dict) or not isinstance(data.get("tasks"), dict):
            raise WorkflowError(
                f"Corrupted state file {self.state_path!r}: expected a task mapping"
            )

        loaded: dict[str, dict[str, Any]] = {}
        for name, entry in data["tasks"].items():
            if not isinstance(name, str) or not isinstance(entry, dict):
                raise WorkflowError(
                    f"Corrupted state file {self.state_path!r}: invalid task entry"
                )
            status = entry.get("status")
            if status not in {"success", "failed", "skipped"}:
                raise WorkflowError(
                    f"Corrupted state file {self.state_path!r}: invalid status for {name!r}"
                )
            if "result" not in entry:
                raise WorkflowError(
                    f"Corrupted state file {self.state_path!r}: missing result for {name!r}"
                )
            result = entry["result"]
            error = entry.get("error")
            if error is not None and not isinstance(error, str):
                raise WorkflowError(
                    f"Corrupted state file {self.state_path!r}: invalid error for {name!r}"
                )
            loaded[name] = {
                "status": status,
                "result": result,
                "error": error,
            }

        return loaded

    @staticmethod
    def _format_exception(prefix: str, exc: Exception) -> str:
        detail = str(exc)
        if detail:
            return f"{prefix}: {type(exc).__name__}: {detail}"
        return f"{prefix}: {type(exc).__name__}"

    @staticmethod
    def _execute_task(task: _Task, context: dict[str, Any]) -> dict[str, Any]:
        try:
            result = task.fn(context)
        except Exception as exc:
            return {
                "status": "failed",
                "result": None,
                "error": Engine._format_exception("task execution error", exc),
            }

        if task.verify is not None:
            try:
                valid = task.verify(result, context)
                if not valid:
                    return {
                        "status": "failed",
                        "result": None,
                        "error": "verification failed",
                    }
            except Exception as exc:
                return {
                    "status": "failed",
                    "result": None,
                    "error": Engine._format_exception("verification error", exc),
                }

        try:
            json.dumps(result, ensure_ascii=False, allow_nan=False)
        except Exception as exc:
            return {
                "status": "failed",
                "result": None,
                "error": Engine._format_exception(
                    "result is not JSON serializable", exc
                ),
            }

        return {
            "status": "success",
            "result": result,
            "error": None,
        }

    def _write_checkpoint(self, task_entries: dict[str, dict[str, Any]]) -> None:
        if self.state_path is None:
            return

        payload = {
            "version": 1,
            "tasks": {
                name: {
                    "status": task_entries[name].get("status"),
                    "result": task_entries[name].get("result"),
                    "error": task_entries[name].get("error"),
                }
                for name in sorted(task_entries)
            },
        }

        absolute_path = os.path.abspath(self.state_path)
        parent = os.path.dirname(absolute_path) or "."
        temporary_path: str | None = None

        try:
            os.makedirs(parent, exist_ok=True)
            fd, temporary_path = tempfile.mkstemp(
                prefix=f".{os.path.basename(absolute_path)}.",
                suffix=".tmp",
                dir=parent,
                text=True,
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(
                    payload,
                    handle,
                    ensure_ascii=False,
                    allow_nan=False,
                    indent=2,
                )
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, absolute_path)
            temporary_path = None
        except Exception as exc:
            raise WorkflowError(
                f"Failed to write state file {self.state_path!r}: {exc}"
            ) from exc
        finally:
            if temporary_path is not None:
                try:
                    os.unlink(temporary_path)
                except OSError:
                    pass

    def _self_check(
        self,
        report_tasks: dict[str, dict[str, Any]],
        waves: list[list[str]],
        expected_names: set[str],
    ) -> None:
        current_waves = self.plan()
        if current_waves != waves:
            raise WorkflowError("Inconsistent report: waves do not match current plan")

        flattened = [name for wave in waves for name in wave]
        if (
            len(flattened) != len(expected_names)
            or set(flattened) != expected_names
            or len(set(flattened)) != len(flattened)
        ):
            raise WorkflowError("Inconsistent report: tasks do not appear exactly once in waves")

        if list(report_tasks.keys()) != sorted(expected_names):
            raise WorkflowError("Inconsistent report: task entries are missing, extra, or unsorted")

        allowed_statuses = {"success", "failed", "skipped"}
        for name in sorted(expected_names):
            entry = report_tasks[name]
            if not isinstance(entry, dict) or not {"status", "result", "error"} <= set(entry):
                raise WorkflowError(f"Inconsistent report entry for task {name!r}")

            status = entry["status"]
            if status not in allowed_statuses:
                raise WorkflowError(
                    f"Inconsistent report: invalid status {status!r} for task {name!r}"
                )

            error = entry["error"]
            if error is not None and not isinstance(error, str):
                raise WorkflowError(
                    f"Inconsistent report: invalid error value for task {name!r}"
                )
            if status == "failed" and (not isinstance(error, str) or not error):
                raise WorkflowError(
                    f"Inconsistent report: failed task {name!r} has no error string"
                )

            try:
                json.dumps(entry["result"], ensure_ascii=False, allow_nan=False)
            except Exception as exc:
                raise WorkflowError(
                    f"Inconsistent report: result for task {name!r} is not JSON serializable"
                ) from exc

    def run(self) -> dict[str, Any]:
        with self._lock:
            waves = self.plan()
            tasks_list = list(self._tasks)

        tasks_by_name = {task.name: task for task in tasks_list}
        loaded = self._load_checkpoint() if self.state_path is not None else {}

        report: dict[str, dict[str, Any]] = {}
        results: dict[str, Any] = {}
        checkpoint_tasks: dict[str, dict[str, Any]] = {}

        for name in tasks_by_name:
            if name in loaded:
                previous = loaded[name]
                checkpoint_tasks[name] = {
                    "status": previous["status"],
                    "result": previous["result"],
                    "error": previous["error"],
                }

        for wave in waves:
            for name in wave:
                previous = loaded.get(name)
                if previous is not None and previous["status"] == "success":
                    entry = {
                        "status": "success",
                        "result": previous["result"],
                        "error": None,
                    }
                    report[name] = entry
                    results[name] = previous["result"]
                    checkpoint_tasks[name] = dict(entry)

            runnable: list[_Task] = []
            for name in wave:
                if name in report:
                    continue

                task = tasks_by_name[name]
                dependencies_succeeded = True
                for dependency in task.depends_on:
                    dependency_entry = report.get(dependency)
                    if dependency_entry is None:
                        raise WorkflowError(
                            f"Internal planning error: dependency {dependency!r} of {name!r} is unavailable"
                        )
                    if dependency_entry["status"] != "success":
                        dependencies_succeeded = False
                        break

                if not dependencies_succeeded:
                    entry = {
                        "status": "skipped",
                        "result": None,
                        "error": None,
                    }
                    report[name] = entry
                    checkpoint_tasks[name] = dict(entry)
                    self._write_checkpoint(checkpoint_tasks)
                else:
                    runnable.append(task)

            if not runnable:
                continue

            base_results = dict(results)
            worker_count = min(self.max_parallel, len(runnable))

            with ThreadPoolExecutor(
                max_workers=worker_count,
                thread_name_prefix="workflow",
            ) as executor:
                future_to_name: dict[Any, str] = {}
                for task in runnable:
                    context = {
                        "task": task.name,
                        "results": dict(base_results),
                    }
                    future = executor.submit(self._execute_task, task, context)
                    future_to_name[future] = task.name

                for future in as_completed(future_to_name):
                    name = future_to_name[future]
                    try:
                        entry = future.result()
                    except Exception as exc:
                        entry = {
                            "status": "failed",
                            "result": None,
                            "error": self._format_exception("internal task error", exc),
                        }

                    report[name] = entry
                    checkpoint_tasks[name] = dict(entry)
                    if entry["status"] == "success":
                        results[name] = entry["result"]
                    self._write_checkpoint(checkpoint_tasks)

        sorted_report = {name: report[name] for name in sorted(report)}
        waves_out = [list(wave) for wave in waves]
        expected_names = set(tasks_by_name.keys())

        self._self_check(sorted_report, waves_out, expected_names)

        overall_status = (
            "success"
            if all(entry["status"] == "success" for entry in sorted_report.values())
            else "failed"
        )

        final_report = {
            "status": overall_status,
            "waves": waves_out,
            "tasks": sorted_report,
        }

        if self.state_path is not None:
            self._write_checkpoint(sorted_report)

        return final_report


def _main() -> int:
    print("workflow_engine: import Engine and WorkflowError to use this library.")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
