from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import zipfile
from pathlib import Path
from typing import Any


ALLOWED_GATE_TYPES = {"max_critical_findings", "min_coverage"}
ATTEMPT_RE = re.compile(r"^attempt-(\d+)$")
FIXED_DATETIME = (1980, 1, 1, 0, 0, 0)
TASK_ISSUE_CODES = {
    "INVALID_ATTEMPT",
    "DUPLICATE_ATTEMPT",
    "MISSING_RESULT",
    "MISSING_EVIDENCE",
    "ARTIFACT_MISMATCH",
    "TASK_FAILED",
}


class InvalidInput(Exception):
    """Raised when input is structurally invalid and exit code 2 is required."""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _read_json(path: Path) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
        return json.loads(text, parse_constant=_reject_json_constant)
    except (OSError, UnicodeError, ValueError) as exc:
        raise InvalidInput(f"cannot read valid JSON from {path}: {exc}") from exc


def _validate_plan(plan: Any) -> dict[str, Any]:
    if not isinstance(plan, dict):
        raise InvalidInput("plan root must be an object")

    if "project" not in plan or not isinstance(plan["project"], str):
        raise InvalidInput("plan.project must be a string")

    if "tasks" not in plan or not isinstance(plan["tasks"], list):
        raise InvalidInput("plan.tasks must be a list")

    if "gates" not in plan or not isinstance(plan["gates"], list):
        raise InvalidInput("plan.gates must be a list")

    task_ids: set[str] = set()
    for index, task in enumerate(plan["tasks"]):
        if not isinstance(task, dict):
            raise InvalidInput(f"plan.tasks[{index}] must be an object")

        task_id = task.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise InvalidInput(f"plan.tasks[{index}].task_id must be a non-empty string")
        if task_id in task_ids:
            raise InvalidInput(f"duplicate task_id in plan: {task_id}")
        task_ids.add(task_id)

        if "owner" not in task or not isinstance(task["owner"], str):
            raise InvalidInput(f"plan.tasks[{index}].owner must be a string")

        evidence = task.get("required_evidence")
        if not isinstance(evidence, list) or not all(isinstance(item, str) for item in evidence):
            raise InvalidInput(
                f"plan.tasks[{index}].required_evidence must be a list of strings"
            )

    gate_ids: set[str] = set()
    for index, gate in enumerate(plan["gates"]):
        if not isinstance(gate, dict):
            raise InvalidInput(f"plan.gates[{index}] must be an object")

        gate_id = gate.get("id")
        if not isinstance(gate_id, str) or not gate_id:
            raise InvalidInput(f"plan.gates[{index}].id must be a non-empty string")
        if gate_id in gate_ids:
            raise InvalidInput(f"duplicate gate id in plan: {gate_id}")
        gate_ids.add(gate_id)

        gate_type = gate.get("type")
        if gate_type not in ALLOWED_GATE_TYPES:
            raise InvalidInput(f"unknown gate type: {gate_type!r}")

        value = gate.get("value")
        if gate_type == "max_critical_findings":
            if not _is_int(value) or value < 0:
                raise InvalidInput(
                    f"plan.gates[{index}].value must be a non-negative integer"
                )
        else:
            if not _is_number(value) or float(value) < 0:
                raise InvalidInput(
                    f"plan.gates[{index}].value must be a non-negative number"
                )

    return plan


def _validate_result(result: Any, path: Path) -> dict[str, Any]:
    if not isinstance(result, dict):
        raise InvalidInput(f"{path}: result root must be an object")

    if not isinstance(result.get("task_id"), str):
        raise InvalidInput(f"{path}: result.task_id must be a string")

    if not _is_int(result.get("attempt")):
        raise InvalidInput(f"{path}: result.attempt must be an integer")

    if result.get("status") not in {"passed", "failed"}:
        raise InvalidInput(f"{path}: result.status must be 'passed' or 'failed'")

    artifacts = result.get("artifacts")
    if not isinstance(artifacts, list):
        raise InvalidInput(f"{path}: result.artifacts must be a list")
    for index, artifact in enumerate(artifacts):
        if not isinstance(artifact, dict):
            raise InvalidInput(f"{path}: result.artifacts[{index}] must be an object")
        if not isinstance(artifact.get("name"), str):
            raise InvalidInput(f"{path}: artifact name must be a string")
        if not isinstance(artifact.get("file"), str):
            raise InvalidInput(f"{path}: artifact file must be a string")
        if not isinstance(artifact.get("sha256"), str):
            raise InvalidInput(f"{path}: artifact sha256 must be a string")
        size = artifact.get("size")
        if not _is_int(size) or size < 0:
            raise InvalidInput(
                f"{path}: artifact size must be a non-negative integer"
            )

    tests = result.get("tests")
    if not isinstance(tests, list):
        raise InvalidInput(f"{path}: result.tests must be a list")
    for index, test in enumerate(tests):
        if not isinstance(test, dict):
            raise InvalidInput(f"{path}: result.tests[{index}] must be an object")
        if not isinstance(test.get("name"), str):
            raise InvalidInput(f"{path}: test name must be a string")
        if not isinstance(test.get("passed"), bool):
            raise InvalidInput(f"{path}: test passed must be a boolean")

    evidence = result.get("evidence")
    if not isinstance(evidence, list) or not all(isinstance(item, str) for item in evidence):
        raise InvalidInput(f"{path}: result.evidence must be a list of strings")

    findings = result.get("findings")
    if not isinstance(findings, dict):
        raise InvalidInput(f"{path}: result.findings must be an object")
    for key in ("critical", "high", "low"):
        value = findings.get(key)
        if not _is_int(value) or value < 0:
            raise InvalidInput(
                f"{path}: findings.{key} must be a non-negative integer"
            )

    coverage = result.get("coverage")
    if not _is_number(coverage):
        raise InvalidInput(f"{path}: result.coverage must be a finite number")

    return result


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _write_deterministic_zip(
    zip_path: Path, entries: list[tuple[str, bytes | Path]]
) -> None:
    ordered = sorted(entries, key=lambda item: item[0])

    with zipfile.ZipFile(
        zip_path,
        mode="w",
        compression=zipfile.ZIP_STORED,
        allowZip64=True,
    ) as archive:
        for archive_name, source in ordered:
            if isinstance(source, bytes):
                payload = source
            else:
                payload = source.read_bytes()

            info = zipfile.ZipInfo(
                filename=archive_name,
                date_time=FIXED_DATETIME,
            )
            info.compress_type = zipfile.ZIP_STORED
            info.create_system = 3
            info.create_version = 20
            info.extract_version = 20
            info.external_attr = 0o100644 << 16
            info.internal_attr = 0
            archive.writestr(info, payload)


def _run_build(plan_path: Path, results_path: Path, out_path: Path) -> int:
    plan = _validate_plan(_read_json(plan_path))

    plan_tasks_by_id = {task["task_id"]: task for task in plan["tasks"]}
    issues: set[tuple[str, str | None, str]] = set()

    def add_issue(code: str, task_id: str | None, detail: str) -> None:
        issues.add((code, task_id, detail))

    # Discover result directories and unknown task directories.
    result_children: list[Path] = []
    if results_path.is_dir():
        try:
            result_children = list(results_path.iterdir())
        except OSError as exc:
            raise InvalidInput(f"cannot list results directory {results_path}: {exc}") from exc

    for child in sorted(result_children, key=lambda item: item.name):
        if child.is_dir() and child.name not in plan_tasks_by_id:
            add_issue(
                "UNKNOWN_TASK",
                child.name,
                f"unknown task directory: {child.name}",
            )

    task_reports: list[dict[str, Any]] = []
    selected_coverages: list[float | int] = []
    selected_critical_total = 0
    zip_entries: list[tuple[str, Path]] = []

    for task in sorted(plan["tasks"], key=lambda item: item["task_id"]):
        task_id = task["task_id"]
        task_dir = results_path / task_id
        attempt_dirs: list[tuple[int, Path]] = []

        if task_dir.is_dir():
            try:
                task_children = list(task_dir.iterdir())
            except OSError as exc:
                raise InvalidInput(
                    f"cannot list task result directory {task_dir}: {exc}"
                ) from exc

            for child in sorted(task_children, key=lambda item: item.name):
                if not child.is_dir():
                    continue

                if not child.name.startswith("attempt-"):
                    continue

                match = ATTEMPT_RE.fullmatch(child.name)
                if match is None:
                    add_issue(
                        "INVALID_ATTEMPT",
                        task_id,
                        f"invalid attempt directory name: {child.name}",
                    )
                    continue

                number = int(match.group(1))
                if number < 1:
                    add_issue(
                        "INVALID_ATTEMPT",
                        task_id,
                        f"attempt number must be positive: {child.name}",
                    )
                    continue

                attempt_dirs.append((number, child))

        if not attempt_dirs:
            add_issue(
                "MISSING_RESULT",
                task_id,
                "no attempt result directories found",
            )
            task_reports.append(
                {
                    "task_id": task_id,
                    "owner": task["owner"],
                    "chosen_attempt": None,
                    "status": "failed",
                    "tests_passed": 0,
                    "tests_failed": 0,
                    "findings": {"critical": 0, "high": 0, "low": 0},
                    "artifacts": [],
                    "selected_from": None,
                }
            )
            continue

        attempt_dirs.sort(key=lambda item: (item[0], item[1].name))
        numbers_to_dirs: dict[int, list[Path]] = {}
        for number, directory in attempt_dirs:
            numbers_to_dirs.setdefault(number, []).append(directory)

        unique_numbers = sorted(numbers_to_dirs)
        expected_numbers = list(range(1, unique_numbers[-1] + 1))
        if unique_numbers != expected_numbers:
            add_issue(
                "INVALID_ATTEMPT",
                task_id,
                "attempt numbers are not continuous from 1: "
                + ",".join(str(number) for number in unique_numbers),
            )

        for number in unique_numbers:
            directories = numbers_to_dirs[number]
            if len(directories) > 1:
                names = ",".join(sorted(directory.name for directory in directories))
                add_issue(
                    "DUPLICATE_ATTEMPT",
                    task_id,
                    f"duplicate attempt {number}: {names}",
                )

        loaded_attempts: list[tuple[int, Path, dict[str, Any]]] = []
        for number, directory in attempt_dirs:
            result_file = directory / "result.json"
            result = _validate_result(_read_json(result_file), result_file)

            if result["task_id"] != task_id or result["attempt"] != number:
                add_issue(
                    "INVALID_ATTEMPT",
                    task_id,
                    (
                        f"{directory.name} result identifies "
                        f"task_id={result['task_id']!r}, attempt={result['attempt']!r}; "
                        f"expected task_id={task_id!r}, attempt={number!r}"
                    ),
                )

            loaded_attempts.append((number, directory, result))

        maximum_attempt = max(number for number, _, _ in loaded_attempts)
        candidates = [
            item for item in loaded_attempts if item[0] == maximum_attempt
        ]
        canonical_name = f"attempt-{maximum_attempt}"
        canonical = [item for item in candidates if item[1].name == canonical_name]
        if canonical:
            selected_number, selected_dir, selected_result = canonical[0]
        else:
            selected_number, selected_dir, selected_result = sorted(
                candidates, key=lambda item: item[1].name
            )[0]

        selected_from = selected_dir.as_posix()

        # Verify required and declared evidence files.
        needed_evidence = sorted(
            set(task["required_evidence"]) | set(selected_result["evidence"])
        )
        for evidence_name in needed_evidence:
            evidence_path = selected_dir / evidence_name
            if not evidence_path.is_file():
                add_issue(
                    "MISSING_EVIDENCE",
                    task_id,
                    f"missing evidence file: {evidence_name}",
                )

        # Verify artifacts and collect archive entries.
        for artifact in selected_result["artifacts"]:
            artifact_path = selected_dir / artifact["file"]
            problems: list[str] = []

            try:
                if not artifact_path.is_file():
                    problems.append(f"file missing: {artifact['file']}")
                else:
                    actual_size = artifact_path.stat().st_size
                    if actual_size != artifact["size"]:
                        problems.append(
                            f"size mismatch: actual {actual_size}, declared {artifact['size']}"
                        )

                    actual_hash = _sha256_file(artifact_path)
                    if actual_hash.lower() != artifact["sha256"].lower():
                        problems.append(
                            f"sha256 mismatch: actual {actual_hash}, declared {artifact['sha256']}"
                        )
            except OSError as exc:
                problems.append(f"cannot read artifact: {exc}")

            if problems:
                add_issue(
                    "ARTIFACT_MISMATCH",
                    task_id,
                    f"{artifact['name']}: " + "; ".join(problems),
                )

            zip_entries.append(
                (
                    f"artifacts/{task_id}/{artifact['name']}",
                    artifact_path,
                )
            )

        tests = selected_result["tests"]
        tests_passed = sum(1 for test in tests if test["passed"])
        tests_failed = len(tests) - tests_passed
        failed_test_names = [test["name"] for test in tests if not test["passed"]]

        raw_passed = selected_result["status"] == "passed" and tests_failed == 0
        if not raw_passed:
            details: list[str] = [f"status={selected_result['status']}"]
            if failed_test_names:
                details.append("failed tests: " + ",".join(failed_test_names))
            add_issue("TASK_FAILED", task_id, "; ".join(details))

        findings = {
            "critical": selected_result["findings"]["critical"],
            "high": selected_result["findings"]["high"],
            "low": selected_result["findings"]["low"],
        }

        selected_critical_total += findings["critical"]
        selected_coverages.append(selected_result["coverage"])

        report_artifacts = [
            {
                "name": artifact["name"],
                "sha256": artifact["sha256"],
                "size": artifact["size"],
            }
            for artifact in selected_result["artifacts"]
        ]
        report_artifacts.sort(key=lambda item: item["name"])

        has_task_issue = any(
            issue_task_id == task_id and issue_code in TASK_ISSUE_CODES
            for issue_code, issue_task_id, _ in issues
        )
        final_status = "passed" if raw_passed and not has_task_issue else "failed"

        task_reports.append(
            {
                "task_id": task_id,
                "owner": task["owner"],
                "chosen_attempt": selected_number,
                "status": final_status,
                "tests_passed": tests_passed,
                "tests_failed": tests_failed,
                "findings": findings,
                "artifacts": report_artifacts,
                "selected_from": selected_from,
            }
        )

    # Evaluate gates.
    gate_reports: list[dict[str, Any]] = []
    for gate in sorted(plan["gates"], key=lambda item: item["id"]):
        gate_id = gate["id"]
        gate_type = gate["type"]
        value = gate["value"]

        if gate_type == "max_critical_findings":
            actual: int | float = selected_critical_total
            passed = actual <= value
            failure_text = (
                f"gate {gate_id} requires critical findings <= {value}, actual {actual}"
            )
        else:
            if selected_coverages:
                actual = min(selected_coverages)
                passed = all(coverage >= value for coverage in selected_coverages)
            else:
                actual = 0.0
                passed = 0.0 >= value
            failure_text = (
                f"gate {gate_id} requires coverage >= {value}, actual {actual}"
            )

        if not passed:
            add_issue("GATE_FAILED", None, failure_text)

        gate_reports.append(
            {
                "id": gate_id,
                "type": gate_type,
                "value": value,
                "actual": actual,
                "passed": passed,
            }
        )

    sorted_issues = sorted(
        issues,
        key=lambda item: (
            item[0],
            "" if item[1] is None else item[1],
            item[2],
        ),
    )
    issue_reports = [
        {"code": code, "task_id": task_id, "detail": detail}
        for code, task_id, detail in sorted_issues
    ]

    accepted = len(issue_reports) == 0
    passed_count = sum(1 for task in task_reports if task["status"] == "passed")
    failed_count = sum(1 for task in task_reports if task["status"] == "failed")
    artifact_count = sum(len(task["artifacts"]) for task in task_reports)
    zip_entry_count = (len(zip_entries) + 1) if accepted else 0

    report = {
        "accepted": accepted,
        "project": plan["project"],
        "tasks": task_reports,
        "gates": gate_reports,
        "issues": issue_reports,
        "summary": {
            "task_count": len(task_reports),
            "passed_count": passed_count,
            "failed_count": failed_count,
            "artifact_count": artifact_count,
            "zip_entry_count": zip_entry_count,
        },
    }

    report_bytes = (
        json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")

    out_path.mkdir(parents=True, exist_ok=True)
    report_path = out_path / "acceptance-report.json"
    delivery_path = out_path / "delivery.zip"

    if delivery_path.exists() or delivery_path.is_symlink():
        try:
            delivery_path.unlink()
        except IsADirectoryError:
            pass

    report_path.write_bytes(report_bytes)

    if accepted:
        archive_entries: list[tuple[str, bytes | Path]] = [
            ("acceptance-report.json", report_bytes)
        ]
        archive_entries.extend(zip_entries)
        _write_deterministic_zip(delivery_path, archive_entries)
        return 0

    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m final_accept")
    subparsers = parser.add_subparsers(dest="command", required=True)

    build_parser = subparsers.add_parser("build")
    build_parser.add_argument("--plan", required=True)
    build_parser.add_argument("--results", required=True)
    build_parser.add_argument("--out", required=True)

    args = parser.parse_args(argv)

    if args.command == "build":
        try:
            return _run_build(
                Path(args.plan),
                Path(args.results),
                Path(args.out),
            )
        except InvalidInput as exc:
            print(f"INVALID_INPUT: {exc}", file=sys.stderr)
            return 2

    return 2
