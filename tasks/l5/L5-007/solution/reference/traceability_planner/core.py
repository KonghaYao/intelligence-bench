from __future__ import annotations

import argparse
import heapq
import json
import os
import sys
import tempfile


PRIORITIES = {"must", "should", "could"}
TASK_STATUSES = {"todo", "doing", "done"}


class PlannerError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail

    def __str__(self) -> str:
        if self.detail:
            return f"{self.code}: {self.detail}"
        return f"{self.code}:"


def _invalid(detail: str) -> None:
    raise PlannerError("INVALID_INPUT", detail)


def _require_object(value, label: str) -> dict:
    if not isinstance(value, dict):
        _invalid(f"{label} must be an object")
    return value


def _require_list(value, label: str) -> list:
    if not isinstance(value, list):
        _invalid(f"{label} must be an array")
    return value


def _require_string(value, label: str, nonempty: bool = False) -> str:
    if not isinstance(value, str):
        _invalid(f"{label} must be a string")
    if nonempty and value == "":
        _invalid(f"{label} must not be empty")
    return value


def _read_json(path: str) -> object:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except OSError as exc:
        raise PlannerError("INVALID_INPUT", f"cannot read {path}: {exc}") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise PlannerError("INVALID_INPUT", f"invalid JSON in {path}: {exc}") from exc


def validate_requirements(document: object) -> list[dict]:
    root = _require_object(document, "requirements document")
    raw_requirements = _require_list(root.get("requirements"), "requirements")
    if not raw_requirements:
        _invalid("requirements must not be empty")

    seen_requirement_ids: set[str] = set()
    requirements: list[dict] = []

    for index, item in enumerate(raw_requirements):
        label = f"requirements[{index}]"
        obj = _require_object(item, label)

        requirement_id = _require_string(obj.get("id"), f"{label}.id", nonempty=True)
        if requirement_id in seen_requirement_ids:
            raise PlannerError("DUPLICATE_ID", f"duplicate requirement id {requirement_id}")
        seen_requirement_ids.add(requirement_id)

        title = _require_string(obj.get("title"), f"{label}.title")
        owner = _require_string(obj.get("owner"), f"{label}.owner")
        priority = _require_string(obj.get("priority"), f"{label}.priority")
        if priority not in PRIORITIES:
            _invalid(f"invalid priority {priority!r} for requirement {requirement_id}")

        raw_criteria = _require_list(obj.get("criteria"), f"{label}.criteria")
        if not raw_criteria:
            _invalid(f"criteria must not be empty for requirement {requirement_id}")

        seen_criterion_ids: set[str] = set()
        criteria: list[dict] = []
        for criterion_index, raw_criterion in enumerate(raw_criteria):
            criterion_label = f"{label}.criteria[{criterion_index}]"
            criterion_obj = _require_object(raw_criterion, criterion_label)
            criterion_id = _require_string(
                criterion_obj.get("id"),
                f"{criterion_label}.id",
                nonempty=True,
            )
            if criterion_id in seen_criterion_ids:
                raise PlannerError(
                    "DUPLICATE_ID",
                    f"duplicate criterion id {criterion_id} in requirement {requirement_id}",
                )
            seen_criterion_ids.add(criterion_id)
            text = _require_string(
                criterion_obj.get("text"),
                f"{criterion_label}.text",
            )
            criteria.append({"id": criterion_id, "text": text})

        requirements.append(
            {
                "id": requirement_id,
                "title": title,
                "priority": priority,
                "owner": owner,
                "criteria": criteria,
            }
        )

    return requirements


def _requirement_index(requirements: list[dict]) -> dict[str, dict]:
    return {requirement["id"]: requirement for requirement in requirements}


def validate_tasks(document: object, requirements: list[dict]) -> list[dict]:
    root = _require_object(document, "tasks document")
    raw_tasks = _require_list(root.get("tasks"), "tasks")

    seen_task_ids: set[str] = set()
    tasks: list[dict] = []

    for index, item in enumerate(raw_tasks):
        label = f"tasks[{index}]"
        obj = _require_object(item, label)

        task_id = _require_string(obj.get("id"), f"{label}.id", nonempty=True)
        if task_id in seen_task_ids:
            raise PlannerError("DUPLICATE_ID", f"duplicate task id {task_id}")
        seen_task_ids.add(task_id)

        title = _require_string(obj.get("title"), f"{label}.title")
        owner = _require_string(obj.get("owner"), f"{label}.owner")
        status = _require_string(obj.get("status"), f"{label}.status")
        if status not in TASK_STATUSES:
            _invalid(f"invalid status {status!r} for task {task_id}")

        raw_dependencies = _require_list(obj.get("depends_on"), f"{label}.depends_on")
        dependencies: list[str] = []
        for dependency_index, raw_dependency in enumerate(raw_dependencies):
            dependency = _require_string(
                raw_dependency,
                f"{label}.depends_on[{dependency_index}]",
                nonempty=True,
            )
            dependencies.append(dependency)

        raw_covers = _require_list(obj.get("covers"), f"{label}.covers")
        covers: list[dict] = []
        for cover_index, raw_cover in enumerate(raw_covers):
            cover_label = f"{label}.covers[{cover_index}]"
            cover_obj = _require_object(raw_cover, cover_label)
            requirement_id = _require_string(
                cover_obj.get("requirement"),
                f"{cover_label}.requirement",
                nonempty=True,
            )
            raw_criteria_ids = _require_list(
                cover_obj.get("criteria"),
                f"{cover_label}.criteria",
            )
            criteria_ids: list[str] = []
            for criterion_index, raw_criterion_id in enumerate(raw_criteria_ids):
                criterion_id = _require_string(
                    raw_criterion_id,
                    f"{cover_label}.criteria[{criterion_index}]",
                    nonempty=True,
                )
                criteria_ids.append(criterion_id)
            covers.append({"requirement": requirement_id, "criteria": criteria_ids})

        tasks.append(
            {
                "id": task_id,
                "title": title,
                "owner": owner,
                "status": status,
                "depends_on": dependencies,
                "covers": covers,
            }
        )

    requirement_by_id = _requirement_index(requirements)
    criterion_ids_by_requirement = {
        requirement_id: {criterion["id"] for criterion in requirement["criteria"]}
        for requirement_id, requirement in requirement_by_id.items()
    }

    for task in sorted(tasks, key=lambda value: value["id"]):
        for cover in task["covers"]:
            requirement_id = cover["requirement"]
            if requirement_id not in requirement_by_id:
                raise PlannerError(
                    "UNKNOWN_REQUIREMENT",
                    f"task {task['id']} references unknown requirement {requirement_id}",
                )
            valid_criterion_ids = criterion_ids_by_requirement[requirement_id]
            for criterion_id in cover["criteria"]:
                if criterion_id not in valid_criterion_ids:
                    raise PlannerError(
                        "UNKNOWN_CRITERION",
                        f"task {task['id']} references unknown criterion {requirement_id}/{criterion_id}",
                    )

    task_ids = {task["id"] for task in tasks}
    for task in sorted(tasks, key=lambda value: value["id"]):
        for dependency in task["depends_on"]:
            if dependency not in task_ids:
                raise PlannerError(
                    "UNKNOWN_TASK",
                    f"task {task['id']} depends on unknown task {dependency}",
                )

    _detect_dependency_cycle(tasks)
    return tasks


def _detect_dependency_cycle(tasks: list[dict]) -> None:
    task_ids = [task["id"] for task in tasks]
    indegree: dict[str, int] = {}
    dependents: dict[str, list[str]] = {task_id: [] for task_id in task_ids}

    for task in tasks:
        unique_dependencies = set(task["depends_on"])
        indegree[task["id"]] = len(unique_dependencies)
        for dependency in unique_dependencies:
            dependents[dependency].append(task["id"])

    ready = [task_id for task_id in task_ids if indegree[task_id] == 0]
    heapq.heapify(ready)
    processed = 0

    while ready:
        current = heapq.heappop(ready)
        processed += 1
        for dependent in dependents[current]:
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                heapq.heappush(ready, dependent)

    if processed != len(tasks):
        remaining = sorted(task_id for task_id, degree in indegree.items() if degree > 0)
        raise PlannerError(
            "TASK_DEPENDENCY_CYCLE",
            "cycle involving tasks " + ", ".join(remaining),
        )


def _coverage_index(requirements: list[dict], tasks: list[dict]) -> dict[tuple[str, str], set[str]]:
    coverage: dict[tuple[str, str], set[str]] = {}
    for requirement in requirements:
        for criterion in requirement["criteria"]:
            coverage[(requirement["id"], criterion["id"])] = set()

    for task in tasks:
        for cover in task["covers"]:
            requirement_id = cover["requirement"]
            for criterion_id in cover["criteria"]:
                coverage[(requirement_id, criterion_id)].add(task["id"])

    return coverage


def build_audit_report(requirements: list[dict], tasks: list[dict]) -> dict:
    coverage = _coverage_index(requirements, tasks)
    task_by_id = {task["id"]: task for task in tasks}

    requirements_report: list[dict] = []
    uncovered_criteria: list[str] = []
    gate_reasons: list[str] = []

    for requirement in sorted(requirements, key=lambda value: value["id"]):
        requirement_id = requirement["id"]
        criteria_report: list[dict] = []
        covered_flags: list[bool] = []

        for criterion in sorted(requirement["criteria"], key=lambda value: value["id"]):
            criterion_id = criterion["id"]
            covering_task_ids = sorted(coverage[(requirement_id, criterion_id)])
            covered = bool(covering_task_ids)
            covered_by_done = any(
                task_by_id[task_id]["status"] == "done"
                for task_id in covering_task_ids
            )

            criteria_report.append(
                {
                    "id": criterion_id,
                    "covered": covered,
                    "covering_tasks": covering_task_ids,
                    "covered_by_done": covered_by_done,
                }
            )
            covered_flags.append(covered)

            if not covered:
                reference = f"{requirement_id}/{criterion_id}"
                uncovered_criteria.append(reference)
                if requirement["priority"] in {"must", "should"}:
                    gate_reasons.append(reference)

        if all(covered_flags):
            requirement_status = "covered"
        elif any(covered_flags):
            requirement_status = "partial"
        else:
            requirement_status = "uncovered"

        requirements_report.append(
            {
                "id": requirement_id,
                "priority": requirement["priority"],
                "criteria": criteria_report,
                "status": requirement_status,
            }
        )

    uncovered_criteria.sort()
    gate_reasons.sort()

    orphan_task_ids: list[str] = []
    for task in sorted(tasks, key=lambda value: value["id"]):
        has_any_criterion = any(
            len(cover["criteria"]) > 0 for cover in task["covers"]
        )
        if not has_any_criterion:
            orphan_task_ids.append(task["id"])

    nodes = sorted(task["id"] for task in tasks)
    edge_pairs: set[tuple[str, str]] = set()
    for task in tasks:
        for dependency in task["depends_on"]:
            edge_pairs.add((dependency, task["id"]))
    edges = [
        {"from": source, "to": target}
        for source, target in sorted(edge_pairs)
    ]

    criterion_count = 0
    covered_count = 0
    for requirement in requirements:
        for criterion in requirement["criteria"]:
            criterion_count += 1
            if coverage[(requirement["id"], criterion["id"])]:
                covered_count += 1

    uncovered_count = criterion_count - covered_count

    return {
        "requirements": requirements_report,
        "uncovered_criteria": uncovered_criteria,
        "orphan_task_ids": orphan_task_ids,
        "task_graph": {"nodes": nodes, "edges": edges},
        "summary": {
            "criterion_count": criterion_count,
            "covered_count": covered_count,
            "uncovered_count": uncovered_count,
            "orphan_count": len(orphan_task_ids),
        },
        "gate": {
            "status": "ready" if not gate_reasons else "blocked",
            "reasons": gate_reasons,
        },
    }


def _lexicographic_topological_order(tasks: list[dict]) -> list[str]:
    task_by_id = {task["id"]: task for task in tasks}
    indegree: dict[str, int] = {}
    dependents: dict[str, list[str]] = {task["id"]: [] for task in tasks}

    for task in tasks:
        task_id = task["id"]
        unique_dependencies = set(task["depends_on"])
        indegree[task_id] = len(unique_dependencies)
        for dependency in unique_dependencies:
            if dependency not in task_by_id:
                raise PlannerError(
                    "UNKNOWN_TASK",
                    f"generated task {task_id} depends on unknown task {dependency}",
                )
            dependents[dependency].append(task_id)

    ready = [task_id for task_id in task_by_id if indegree[task_id] == 0]
    heapq.heapify(ready)
    order: list[str] = []

    while ready:
        current = heapq.heappop(ready)
        order.append(current)
        for dependent in sorted(dependents[current]):
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                heapq.heappush(ready, dependent)

    if len(order) != len(tasks):
        raise PlannerError("TASK_DEPENDENCY_CYCLE", "generated repair tasks contain a cycle")

    return order


def build_repair_plan(requirements: list[dict], tasks: list[dict]) -> dict:
    coverage = _coverage_index(requirements, tasks)
    generated_tasks: list[dict] = []
    affected_requirement_ids: set[str] = set()

    for requirement in sorted(requirements, key=lambda value: value["id"]):
        requirement_id = requirement["id"]
        uncovered_criteria = [
            criterion
            for criterion in sorted(
                requirement["criteria"], key=lambda value: value["id"]
            )
            if not coverage[(requirement_id, criterion["id"])]
        ]
        if not uncovered_criteria:
            continue

        affected_requirement_ids.add(requirement_id)
        repair_task_ids: list[str] = []
        repaired_criterion_ids: list[str] = []

        for criterion in uncovered_criteria:
            criterion_id = criterion["id"]
            repair_task_id = f"repair:{requirement_id}:{criterion_id}"
            repair_task_ids.append(repair_task_id)
            repaired_criterion_ids.append(criterion_id)
            generated_tasks.append(
                {
                    "id": repair_task_id,
                    "kind": "repair",
                    "requirement": requirement_id,
                    "criterion": criterion_id,
                    "owner": requirement["owner"],
                    "priority": requirement["priority"],
                    "depends_on": [],
                    "acceptance": criterion["text"],
                }
            )

        repair_task_ids.sort()
        review_references = "、".join(
            f"{requirement_id}/{criterion_id}"
            for criterion_id in sorted(repaired_criterion_ids)
        )
        generated_tasks.append(
            {
                "id": f"review:{requirement_id}",
                "kind": "review",
                "requirement": requirement_id,
                "criterion": None,
                "owner": "qa",
                "priority": requirement["priority"],
                "depends_on": repair_task_ids,
                "acceptance": "逐条核验修复任务对应标准：" + review_references,
            }
        )

    generated_tasks.sort(key=lambda value: value["id"])
    topological_order = _lexicographic_topological_order(generated_tasks)

    repair_count = sum(1 for task in generated_tasks if task["kind"] == "repair")
    review_count = sum(1 for task in generated_tasks if task["kind"] == "review")

    return {
        "repairs": generated_tasks,
        "topological_order": topological_order,
        "summary": {
            "repair_count": repair_count,
            "review_count": review_count,
            "affected_requirement_count": len(affected_requirement_ids),
        },
    }


def _paths_conflict(first: str, second: str) -> bool:
    try:
        if os.path.exists(first) and os.path.exists(second):
            return os.path.samefile(first, second)
    except OSError:
        pass
    return os.path.abspath(first) == os.path.abspath(second)


def _write_json_atomic(path: str, data: dict) -> None:
    serialized = json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + chr(10)
    output_path = os.path.abspath(path)
    parent = os.path.dirname(output_path)

    try:
        if parent:
            os.makedirs(parent, exist_ok=True)
        file_descriptor, temporary_path = tempfile.mkstemp(
            prefix=".traceability_planner_",
            dir=parent or ".",
        )
    except OSError as exc:
        raise PlannerError("INVALID_INPUT", f"cannot prepare output {path}: {exc}") from exc

    try:
        with os.fdopen(
            file_descriptor,
            "w",
            encoding="utf-8",
            newline=chr(10),
        ) as handle:
            handle.write(serialized)
        os.replace(temporary_path, output_path)
    except Exception as exc:
        try:
            if os.path.exists(temporary_path):
                os.unlink(temporary_path)
        except OSError:
            pass
        if isinstance(exc, PlannerError):
            raise
        raise PlannerError("INVALID_INPUT", f"cannot write output {path}: {exc}") from exc


def _build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m traceability_planner")
    subparsers = parser.add_subparsers(dest="command", required=True)

    audit_parser = subparsers.add_parser("audit")
    audit_parser.add_argument("--requirements", required=True)
    audit_parser.add_argument("--tasks", required=True)
    audit_parser.add_argument("--out", required=True)

    repair_parser = subparsers.add_parser("repair")
    repair_parser.add_argument("--requirements", required=True)
    repair_parser.add_argument("--tasks", required=True)
    repair_parser.add_argument("--out", required=True)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_argument_parser()
    args = parser.parse_args(argv)

    try:
        if _paths_conflict(args.out, args.requirements) or _paths_conflict(args.out, args.tasks):
            raise PlannerError("INVALID_INPUT", "output path must differ from input paths")

        requirements_document = _read_json(args.requirements)
        tasks_document = _read_json(args.tasks)

        requirements = validate_requirements(requirements_document)
        tasks = validate_tasks(tasks_document, requirements)

        if args.command == "audit":
            result = build_audit_report(requirements, tasks)
        elif args.command == "repair":
            result = build_repair_plan(requirements, tasks)
        else:
            raise PlannerError("INVALID_INPUT", f"unknown command {args.command}")

        _write_json_atomic(args.out, result)
        return 0
    except PlannerError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"INVALID_INPUT: {exc}", file=sys.stderr)
        return 2
