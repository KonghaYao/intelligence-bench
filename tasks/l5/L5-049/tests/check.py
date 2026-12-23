import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path


PLAN_PROJECT = "acceptance-demo"
PLAN_TASKS = {
    "t1": {"owner": "alice", "required_evidence": ["evidence.txt"]},
    "t2": {"owner": "bob", "required_evidence": ["evidence.txt"]},
    "t3": {"owner": "carol", "required_evidence": ["proof.txt"]},
}


def sha256_bytes(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def write_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def add_attempt(
    results_dir: Path,
    task_id: str,
    attempt: int,
    *,
    status: str,
    tests,
    findings,
    coverage,
    artifacts,
    evidence,
):
    attempt_dir = results_dir / task_id / f"attempt-{attempt}"
    attempt_dir.mkdir(parents=True, exist_ok=True)

    artifact_records = []
    for name, rel_file, content in artifacts:
        file_path = attempt_dir / rel_file
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_bytes(content)
        artifact_records.append(
            {
                "name": name,
                "file": rel_file,
                "sha256": sha256_bytes(content),
                "size": len(content),
            }
        )

    for evidence_name in evidence:
        evidence_path = attempt_dir / evidence_name
        evidence_path.parent.mkdir(parents=True, exist_ok=True)
        evidence_path.write_text(
            f"evidence for {task_id} attempt {attempt}: {evidence_name}\n",
            encoding="utf-8",
        )

    result = {
        "task_id": task_id,
        "attempt": attempt,
        "status": status,
        "artifacts": artifact_records,
        "tests": tests,
        "evidence": list(evidence),
        "findings": dict(findings),
        "coverage": coverage,
    }
    write_json(attempt_dir / "result.json", result)
    return attempt_dir


def create_case(root: Path):
    base = Path(tempfile.mkdtemp(prefix="case_", dir=str(root)))
    results_dir = base / "results"
    plan_path = base / "plan.json"

    plan = {
        "project": PLAN_PROJECT,
        "tasks": [
            {
                "task_id": "t2",
                "owner": "bob",
                "required_evidence": ["evidence.txt"],
            },
            {
                "task_id": "t3",
                "owner": "carol",
                "required_evidence": ["proof.txt"],
            },
            {
                "task_id": "t1",
                "owner": "alice",
                "required_evidence": ["evidence.txt"],
            },
        ],
        "gates": [
            {"id": "g2-critical", "type": "max_critical_findings", "value": 2},
            {"id": "g1-coverage", "type": "min_coverage", "value": 0.8},
        ],
    }
    write_json(plan_path, plan)

    # t1: one selected passing attempt, with unsorted artifact declarations.
    add_attempt(
        results_dir,
        "t1",
        1,
        status="passed",
        tests=[
            {"name": "unit", "passed": True},
            {"name": "e2e", "passed": True},
        ],
        findings={"critical": 0, "high": 1, "low": 2},
        coverage=0.95,
        artifacts=[
            ("zeta.txt", "files/zeta.txt", b"zeta-selected-v1"),
            ("alpha.bin", "dist/alpha.bin", b"\x00alpha-selected-v1"),
        ],
        evidence=["evidence.txt", "log.txt"],
    )

    # t2 attempt 1 is intentionally failed and must not be selected.
    add_attempt(
        results_dir,
        "t2",
        1,
        status="failed",
        tests=[{"name": "legacy", "passed": False}],
        findings={"critical": 10, "high": 5, "low": 9},
        coverage=0.2,
        artifacts=[
            ("legacy.bin", "legacy.bin", b"legacy-attempt-must-not-ship"),
        ],
        evidence=["evidence.txt"],
    )

    # t2 attempt 2 is the maximum and selected.
    add_attempt(
        results_dir,
        "t2",
        2,
        status="passed",
        tests=[
            {"name": "unit", "passed": True},
            {"name": "integration", "passed": True},
            {"name": "lint", "passed": True},
        ],
        findings={"critical": 1, "high": 2, "low": 0},
        coverage=0.9,
        artifacts=[("beta.bin", "beta.bin", b"beta-selected-v2")],
        evidence=["evidence.txt"],
    )

    # t3 selected attempt.
    add_attempt(
        results_dir,
        "t3",
        1,
        status="passed",
        tests=[{"name": "smoke", "passed": True}],
        findings={"critical": 1, "high": 0, "low": 3},
        coverage=0.85,
        artifacts=[("gamma.bin", "gamma.bin", b"gamma-selected-v1")],
        evidence=["proof.txt"],
    )

    return {
        "base": base,
        "plan": plan_path,
        "results": results_dir,
        "final": base / "final",
    }


def invoke_build(workspace: Path, plan: Path, results: Path, out: Path):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(workspace)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    cmd = [
        sys.executable,
        "-m",
        "final_accept",
        "build",
        "--plan",
        str(plan),
        "--results",
        str(results),
        "--out",
        str(out),
    ]
    return subprocess.run(
        cmd,
        cwd=str(workspace),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def assert_return_code(proc, expected):
    require(
        proc.returncode == expected,
        f"expected exit code {expected}, got {proc.returncode}; "
        f"stdout={proc.stdout!r}; stderr={proc.stderr!r}",
    )


def get_report(out_dir: Path):
    report_path = out_dir / "acceptance-report.json"
    require(report_path.is_file(), f"missing report: {report_path}")
    return read_json(report_path)


def assert_failure_only_report(proc, out_dir: Path):
    assert_return_code(proc, 1)
    report_path = out_dir / "acceptance-report.json"
    zip_path = out_dir / "delivery.zip"
    require(report_path.is_file(), "failed build did not write acceptance-report.json")
    require(not zip_path.exists(), "failed build must not write delivery.zip")
    require(
        set(os.listdir(out_dir)) == {"acceptance-report.json"},
        f"failed build wrote unexpected files: {sorted(os.listdir(out_dir))}",
    )
    report = get_report(out_dir)
    require(report.get("accepted") is False, "accepted must be false on failure")
    require(isinstance(report.get("issues"), list), "issues must be a list")
    return report


def assert_invalid_input(proc, out_dir: Path):
    assert_return_code(proc, 2)
    require(
        proc.stderr.startswith("INVALID_INPUT:"),
        f"stderr must start with INVALID_INPUT:, got {proc.stderr!r}",
    )
    require(
        not out_dir.exists(),
        f"invalid input must not create output directory: {out_dir}",
    )


def issue_exists(report, code, task_id=None):
    issues = report.get("issues")
    if not isinstance(issues, list):
        return False
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        if issue.get("code") != code:
            continue
        if task_id is not None and issue.get("task_id") != task_id:
            continue
        return True
    return False


def find_gate(report, gate_id):
    gates = report.get("gates")
    require(isinstance(gates, list), "gates must be a list")
    for gate in gates:
        if isinstance(gate, dict) and gate.get("id") == gate_id:
            return gate
    raise AssertionError(f"gate {gate_id} not found")


def find_task(report, task_id):
    tasks = report.get("tasks")
    require(isinstance(tasks, list), "tasks must be a list")
    for task in tasks:
        if isinstance(task, dict) and task.get("task_id") == task_id:
            return task
    raise AssertionError(f"task {task_id} not found")


def assert_no_timestamp_keys(value, path=""):
    forbidden = {
        "timestamp",
        "time",
        "generated_at",
        "created_at",
        "built_at",
        "date_time",
    }
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}" if path else str(key)
            require(
                str(key).lower() not in forbidden,
                f"timestamp-like key found in report: {child_path}",
            )
            assert_no_timestamp_keys(child, child_path)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            assert_no_timestamp_keys(child, f"{path}[{index}]")


def expected_selected_attempts():
    return {"t1": 1, "t2": 2, "t3": 1}


def test_positive_report(workspace: Path, root: Path):
    case = create_case(root)
    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    assert_return_code(proc, 0)

    report_path = case["final"] / "acceptance-report.json"
    zip_path = case["final"] / "delivery.zip"
    require(report_path.is_file(), "positive build missing acceptance-report.json")
    require(zip_path.is_file(), "positive build missing delivery.zip")

    report = read_json(report_path)
    for key in ("accepted", "project", "tasks", "gates", "issues", "summary"):
        require(key in report, f"report missing top-level field {key}")

    require(report["accepted"] is True, "accepted must be true")
    require(report["project"] == PLAN_PROJECT, "project mismatch")
    require(report["issues"] == [], f"expected no issues, got {report['issues']!r}")

    tasks = report["tasks"]
    require(
        [task.get("task_id") for task in tasks] == ["t1", "t2", "t3"],
        f"tasks not sorted by task_id: {tasks!r}",
    )

    expected_task_fields = {
        "t1": {
            "owner": "alice",
            "attempt": 1,
            "tests_passed": 2,
            "tests_failed": 0,
            "findings": {"critical": 0, "high": 1, "low": 2},
        },
        "t2": {
            "owner": "bob",
            "attempt": 2,
            "tests_passed": 3,
            "tests_failed": 0,
            "findings": {"critical": 1, "high": 2, "low": 0},
        },
        "t3": {
            "owner": "carol",
            "attempt": 1,
            "tests_passed": 1,
            "tests_failed": 0,
            "findings": {"critical": 1, "high": 0, "low": 3},
        },
    }

    for task_id, expected in expected_task_fields.items():
        task = find_task(report, task_id)
        require(task.get("owner") == expected["owner"], f"{task_id} owner mismatch")
        require(
            task.get("chosen_attempt") == expected["attempt"],
            f"{task_id} chosen_attempt mismatch: {task.get('chosen_attempt')!r}",
        )
        require(
            task.get("status") == "passed",
            f"{task_id} status must be passed, got {task.get('status')!r}",
        )
        require(
            task.get("tests_passed") == expected["tests_passed"],
            f"{task_id} tests_passed mismatch",
        )
        require(
            task.get("tests_failed") == expected["tests_failed"],
            f"{task_id} tests_failed mismatch",
        )

        findings = task.get("findings")
        require(isinstance(findings, dict), f"{task_id} findings must be object")
        for finding_key in ("critical", "high", "low"):
            require(
                findings.get(finding_key) == expected["findings"][finding_key],
                f"{task_id} findings.{finding_key} mismatch",
            )

        selected_from = task.get("selected_from")
        require(isinstance(selected_from, str), f"{task_id} selected_from must be string")
        require(
            f"attempt-{expected['attempt']}" in selected_from,
            f"{task_id} selected_from does not point to attempt-{expected['attempt']}: "
            f"{selected_from!r}",
        )

        artifacts = task.get("artifacts")
        require(isinstance(artifacts, list), f"{task_id} artifacts must be list")
        names = [a.get("name") for a in artifacts if isinstance(a, dict)]
        require(names == sorted(names), f"{task_id} artifacts not sorted by name: {names!r}")

        result_path = (
            case["results"]
            / task_id
            / f"attempt-{expected['attempt']}"
            / "result.json"
        )
        source_result = read_json(result_path)
        expected_artifacts = {
            a["name"]: {"sha256": a["sha256"], "size": a["size"]}
            for a in source_result["artifacts"]
        }
        require(
            set(names) == set(expected_artifacts),
            f"{task_id} report artifacts differ from selected attempt artifacts",
        )
        for artifact in artifacts:
            name = artifact.get("name")
            require(
                artifact.get("sha256") == expected_artifacts[name]["sha256"],
                f"{task_id}/{name} sha256 mismatch in report",
            )
            require(
                artifact.get("size") == expected_artifacts[name]["size"],
                f"{task_id}/{name} size mismatch in report",
            )

    gates = report["gates"]
    require(
        [gate.get("id") for gate in gates] == ["g1-coverage", "g2-critical"],
        f"gates not sorted by id: {gates!r}",
    )

    coverage_gate = find_gate(report, "g1-coverage")
    require(coverage_gate.get("type") == "min_coverage", "g1 type mismatch")
    require(abs(float(coverage_gate.get("value")) - 0.8) < 1e-9, "g1 value mismatch")
    require(
        abs(float(coverage_gate.get("actual")) - 0.85) < 1e-9,
        f"g1 actual mismatch: {coverage_gate.get('actual')!r}",
    )
    require(coverage_gate.get("passed") is True, "g1 must pass")

    critical_gate = find_gate(report, "g2-critical")
    require(
        critical_gate.get("type") == "max_critical_findings",
        "g2 type mismatch",
    )
    require(critical_gate.get("value") == 2, "g2 value mismatch")
    require(critical_gate.get("actual") == 2, "g2 actual mismatch")
    require(critical_gate.get("passed") is True, "g2 must pass")

    summary = report["summary"]
    require(isinstance(summary, dict), "summary must be object")
    expected_summary = {
        "task_count": 3,
        "passed_count": 3,
        "failed_count": 0,
        "artifact_count": 4,
        "zip_entry_count": 5,
    }
    for key, value in expected_summary.items():
        require(
            summary.get(key) == value,
            f"summary.{key} expected {value}, got {summary.get(key)!r}",
        )

    assert_no_timestamp_keys(report)


def test_positive_zip_structure(workspace: Path, root: Path):
    case = create_case(root)
    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    assert_return_code(proc, 0)

    report_path = case["final"] / "acceptance-report.json"
    zip_path = case["final"] / "delivery.zip"
    require(zip_path.is_file(), "delivery.zip missing")

    selected = expected_selected_attempts()
    expected_entries = ["acceptance-report.json"]
    source_map = {}

    for task_id, attempt in selected.items():
        attempt_dir = case["results"] / task_id / f"attempt-{attempt}"
        result = read_json(attempt_dir / "result.json")
        for artifact in result["artifacts"]:
            entry = f"artifacts/{task_id}/{artifact['name']}"
            expected_entries.append(entry)
            source_map[entry] = (attempt_dir / artifact["file"]).read_bytes()

    expected_entries = sorted(expected_entries)

    with zipfile.ZipFile(zip_path, "r") as zf:
        actual_entries = zf.namelist()
        require(
            actual_entries == expected_entries,
            f"zip entries/order mismatch: expected {expected_entries!r}, "
            f"got {actual_entries!r}",
        )
        require(
            not any("legacy" in name or "attempt-1/legacy" in name for name in actual_entries),
            "zip contains artifact from unselected attempt",
        )

        for info in zf.infolist():
            require(
                info.compress_type == zipfile.ZIP_STORED,
                f"{info.filename} is not ZIP_STORED: {info.compress_type}",
            )
            require(
                info.date_time == (1980, 1, 1, 0, 0, 0),
                f"{info.filename} has non-fixed timestamp: {info.date_time}",
            )

        zip_report = zf.read("acceptance-report.json")
        disk_report = report_path.read_bytes()
        require(
            zip_report == disk_report,
            "acceptance-report.json inside zip differs from disk report",
        )

        for entry, source_bytes in source_map.items():
            require(
                zf.read(entry) == source_bytes,
                f"zip content mismatch for {entry}",
            )


def test_repeated_build_deterministic(workspace: Path, root: Path):
    case = create_case(root)
    out1 = case["base"] / "final-1"
    out2 = case["base"] / "final-2"

    proc1 = invoke_build(workspace, case["plan"], case["results"], out1)
    proc2 = invoke_build(workspace, case["plan"], case["results"], out2)
    assert_return_code(proc1, 0)
    assert_return_code(proc2, 0)

    require(
        (out1 / "delivery.zip").read_bytes() == (out2 / "delivery.zip").read_bytes(),
        "repeated builds produced different delivery.zip bytes",
    )
    require(
        (out1 / "acceptance-report.json").read_bytes()
        == (out2 / "acceptance-report.json").read_bytes(),
        "repeated builds produced different report bytes",
    )


def test_selected_test_failure(workspace: Path, root: Path):
    case = create_case(root)
    result_path = case["results"] / "t2" / "attempt-2" / "result.json"
    data = read_json(result_path)
    data["tests"][0]["passed"] = False
    write_json(result_path, data)

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    report = assert_failure_only_report(proc, case["final"])

    task = find_task(report, "t2")
    require(task.get("status") == "failed", "t2 status must be failed")
    require(task.get("tests_failed") == 1, "t2 tests_failed must be 1")
    require(task.get("tests_passed") == 2, "t2 tests_passed must be 2")
    require(issue_exists(report, "TASK_FAILED", "t2"), "TASK_FAILED issue for t2 missing")

    summary = report.get("summary", {})
    require(summary.get("failed_count") == 1, "summary.failed_count must be 1")
    require(summary.get("passed_count") == 2, "summary.passed_count must be 2")


def test_selected_status_failed(workspace: Path, root: Path):
    case = create_case(root)
    result_path = case["results"] / "t3" / "attempt-1" / "result.json"
    data = read_json(result_path)
    data["status"] = "failed"
    write_json(result_path, data)

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    report = assert_failure_only_report(proc, case["final"])
    require(find_task(report, "t3").get("status") == "failed", "t3 status must be failed")
    require(issue_exists(report, "TASK_FAILED", "t3"), "TASK_FAILED issue for t3 missing")


def test_artifact_content_tamper(workspace: Path, root: Path):
    case = create_case(root)
    artifact_path = case["results"] / "t1" / "attempt-1" / "dist" / "alpha.bin"
    artifact_path.write_bytes(artifact_path.read_bytes() + b"tampered")

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    report = assert_failure_only_report(proc, case["final"])
    require(
        issue_exists(report, "ARTIFACT_MISMATCH", "t1"),
        "ARTIFACT_MISMATCH issue for t1 missing",
    )


def test_artifact_file_missing(workspace: Path, root: Path):
    case = create_case(root)
    artifact_path = case["results"] / "t2" / "attempt-2" / "beta.bin"
    artifact_path.unlink()

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    report = assert_failure_only_report(proc, case["final"])
    require(
        issue_exists(report, "ARTIFACT_MISMATCH", "t2"),
        "ARTIFACT_MISMATCH issue for missing artifact file missing",
    )


def test_artifact_declared_size_mismatch(workspace: Path, root: Path):
    case = create_case(root)
    result_path = case["results"] / "t3" / "attempt-1" / "result.json"
    data = read_json(result_path)
    data["artifacts"][0]["size"] += 1
    write_json(result_path, data)

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    report = assert_failure_only_report(proc, case["final"])
    require(
        issue_exists(report, "ARTIFACT_MISMATCH", "t3"),
        "ARTIFACT_MISMATCH issue for declared size mismatch missing",
    )


def test_artifact_declared_sha_mismatch(workspace: Path, root: Path):
    case = create_case(root)
    result_path = case["results"] / "t1" / "attempt-1" / "result.json"
    data = read_json(result_path)
    data["artifacts"][0]["sha256"] = "0" * 64
    write_json(result_path, data)

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    report = assert_failure_only_report(proc, case["final"])
    require(
        issue_exists(report, "ARTIFACT_MISMATCH", "t1"),
        "ARTIFACT_MISMATCH issue for declared sha256 mismatch missing",
    )


def test_required_evidence_missing(workspace: Path, root: Path):
    case = create_case(root)
    (case["results"] / "t3" / "attempt-1" / "proof.txt").unlink()

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    report = assert_failure_only_report(proc, case["final"])
    require(
        issue_exists(report, "MISSING_EVIDENCE", "t3"),
        "MISSING_EVIDENCE issue for t3 missing",
    )


def test_result_evidence_missing(workspace: Path, root: Path):
    case = create_case(root)
    (case["results"] / "t1" / "attempt-1" / "log.txt").unlink()

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    report = assert_failure_only_report(proc, case["final"])
    require(
        issue_exists(report, "MISSING_EVIDENCE", "t1"),
        "MISSING_EVIDENCE issue for result.evidence file missing",
    )


def test_unknown_task(workspace: Path, root: Path):
    case = create_case(root)
    add_attempt(
        case["results"],
        "t_extra",
        1,
        status="passed",
        tests=[],
        findings={"critical": 0, "high": 0, "low": 0},
        coverage=1.0,
        artifacts=[],
        evidence=[],
    )

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    report = assert_failure_only_report(proc, case["final"])
    require(
        issue_exists(report, "UNKNOWN_TASK", "t_extra"),
        "UNKNOWN_TASK issue for t_extra missing",
    )


def test_missing_result(workspace: Path, root: Path):
    case = create_case(root)
    shutil.rmtree(case["results"] / "t3")

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    report = assert_failure_only_report(proc, case["final"])
    require(
        issue_exists(report, "MISSING_RESULT", "t3"),
        "MISSING_RESULT issue for t3 missing",
    )


def test_critical_gate_failure(workspace: Path, root: Path):
    case = create_case(root)
    result_path = case["results"] / "t3" / "attempt-1" / "result.json"
    data = read_json(result_path)
    data["findings"]["critical"] = 2
    write_json(result_path, data)

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    report = assert_failure_only_report(proc, case["final"])

    gate = find_gate(report, "g2-critical")
    require(gate.get("passed") is False, "g2-critical must fail")
    require(gate.get("actual") == 3, "g2-critical actual must be 3")
    require(issue_exists(report, "GATE_FAILED"), "GATE_FAILED issue missing")


def test_coverage_gate_failure(workspace: Path, root: Path):
    case = create_case(root)
    result_path = case["results"] / "t2" / "attempt-2" / "result.json"
    data = read_json(result_path)
    # Average coverage remains above 0.8, but one selected result is below it.
    data["coverage"] = 0.79
    write_json(result_path, data)

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    report = assert_failure_only_report(proc, case["final"])

    gate = find_gate(report, "g1-coverage")
    require(gate.get("passed") is False, "g1-coverage must fail")
    require(
        abs(float(gate.get("actual")) - 0.79) < 1e-9,
        f"g1-coverage actual must be 0.79, got {gate.get('actual')!r}",
    )
    require(issue_exists(report, "GATE_FAILED"), "GATE_FAILED issue missing")


def test_attempt_number_gap(workspace: Path, root: Path):
    case = create_case(root)
    old_dir = case["results"] / "t3" / "attempt-1"
    new_dir = case["results"] / "t3" / "attempt-2"
    old_dir.rename(new_dir)
    result_path = new_dir / "result.json"
    data = read_json(result_path)
    data["attempt"] = 2
    write_json(result_path, data)

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    report = assert_failure_only_report(proc, case["final"])
    require(
        issue_exists(report, "INVALID_ATTEMPT"),
        "INVALID_ATTEMPT issue missing for attempt number gap",
    )


def test_attempt_result_number_mismatch(workspace: Path, root: Path):
    case = create_case(root)
    result_path = case["results"] / "t1" / "attempt-1" / "result.json"
    data = read_json(result_path)
    data["attempt"] = 2
    write_json(result_path, data)

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    report = assert_failure_only_report(proc, case["final"])
    require(
        issue_exists(report, "INVALID_ATTEMPT"),
        "INVALID_ATTEMPT issue missing for result attempt mismatch",
    )


def test_attempt_result_task_mismatch(workspace: Path, root: Path):
    case = create_case(root)
    result_path = case["results"] / "t1" / "attempt-1" / "result.json"
    data = read_json(result_path)
    data["task_id"] = "not_t1"
    write_json(result_path, data)

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    report = assert_failure_only_report(proc, case["final"])
    require(
        issue_exists(report, "INVALID_ATTEMPT"),
        "INVALID_ATTEMPT issue missing for result task_id mismatch",
    )


def test_duplicate_attempt(workspace: Path, root: Path):
    case = create_case(root)
    src = case["results"] / "t1" / "attempt-1"
    dst = case["results"] / "t1" / "attempt-01"
    shutil.copytree(src, dst)

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    report = assert_failure_only_report(proc, case["final"])
    require(
        issue_exists(report, "DUPLICATE_ATTEMPT"),
        "DUPLICATE_ATTEMPT issue missing for duplicate attempt number",
    )


def test_unselected_attempt_not_validated(workspace: Path, root: Path):
    case = create_case(root)
    old_dir = case["results"] / "t2" / "attempt-1"
    (old_dir / "evidence.txt").unlink()
    (old_dir / "legacy.bin").unlink()

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    assert_return_code(proc, 0)
    report = get_report(case["final"])
    require(report.get("accepted") is True, "unselected attempt damage must not reject build")
    require(report.get("issues") == [], "unselected attempt damage must not create issues")
    require(find_task(report, "t2").get("chosen_attempt") == 2, "t2 must still choose attempt 2")
    require((case["final"] / "delivery.zip").is_file(), "delivery.zip must exist")


def test_issue_sorting(workspace: Path, root: Path):
    case = create_case(root)

    # ARTIFACT_MISMATCH for t1
    p1 = case["results"] / "t1" / "attempt-1" / "files" / "zeta.txt"
    p1.write_bytes(p1.read_bytes() + b"x")

    # ARTIFACT_MISMATCH for t3
    p3 = case["results"] / "t3" / "attempt-1" / "gamma.bin"
    p3.write_bytes(p3.read_bytes() + b"y")

    # TASK_FAILED for t2
    result_path = case["results"] / "t2" / "attempt-2" / "result.json"
    data = read_json(result_path)
    data["tests"][0]["passed"] = False
    write_json(result_path, data)

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    report = assert_failure_only_report(proc, case["final"])

    issues = report.get("issues")
    require(isinstance(issues, list) and issues, "issues must be non-empty")
    for issue in issues:
        require(isinstance(issue, dict), "issue must be an object")
        for key in ("code", "task_id", "detail"):
            require(key in issue, f"issue missing field {key}: {issue!r}")

    def issue_sort_key(issue):
        task_id = issue.get("task_id")
        detail = issue.get("detail")
        return (
            str(issue.get("code", "")),
            "" if task_id is None else str(task_id),
            "" if detail is None else str(detail),
        )

    require(
        issues == sorted(issues, key=issue_sort_key),
        f"issues are not sorted by (code, task_id, detail): {issues!r}",
    )

    pairs = {(issue.get("code"), issue.get("task_id")) for issue in issues}
    require(("ARTIFACT_MISMATCH", "t1") in pairs, "missing sorted ARTIFACT_MISMATCH t1")
    require(("ARTIFACT_MISMATCH", "t3") in pairs, "missing sorted ARTIFACT_MISMATCH t3")
    require(("TASK_FAILED", "t2") in pairs, "missing sorted TASK_FAILED t2")


def test_invalid_plan_missing_tasks(workspace: Path, root: Path):
    case = create_case(root)
    plan = read_json(case["plan"])
    plan.pop("tasks", None)
    write_json(case["plan"], plan)

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    assert_invalid_input(proc, case["final"])


def test_invalid_plan_task_missing_owner(workspace: Path, root: Path):
    case = create_case(root)
    plan = read_json(case["plan"])
    plan["tasks"][0].pop("owner", None)
    write_json(case["plan"], plan)

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    assert_invalid_input(proc, case["final"])


def test_corrupt_plan_json(workspace: Path, root: Path):
    case = create_case(root)
    case["plan"].write_text("{broken json", encoding="utf-8")

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    assert_invalid_input(proc, case["final"])


def test_corrupt_result_json(workspace: Path, root: Path):
    case = create_case(root)
    result_path = case["results"] / "t1" / "attempt-1" / "result.json"
    result_path.write_text("{broken result", encoding="utf-8")

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    assert_invalid_input(proc, case["final"])


def test_unknown_gate_type(workspace: Path, root: Path):
    case = create_case(root)
    plan = read_json(case["plan"])
    plan["gates"][0]["type"] = "unknown_gate_type"
    write_json(case["plan"], plan)

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    assert_invalid_input(proc, case["final"])


def test_negative_findings_invalid(workspace: Path, root: Path):
    case = create_case(root)
    result_path = case["results"] / "t1" / "attempt-1" / "result.json"
    data = read_json(result_path)
    data["findings"]["critical"] = -1
    write_json(result_path, data)

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    assert_invalid_input(proc, case["final"])


def test_non_integer_findings_invalid(workspace: Path, root: Path):
    case = create_case(root)
    result_path = case["results"] / "t1" / "attempt-1" / "result.json"
    data = read_json(result_path)
    data["findings"]["high"] = 1.5
    write_json(result_path, data)

    proc = invoke_build(workspace, case["plan"], case["results"], case["final"])
    assert_invalid_input(proc, case["final"])


def run_check(name, fn, workspace, root, checks, failures):
    try:
        fn(workspace, root)
        checks.append({"name": name, "pass": True})
    except Exception as exc:
        checks.append({"name": name, "pass": False})
        failures.append(f"{name}: {type(exc).__name__}: {exc}")


def main():
    checks = []
    failures = []

    if len(sys.argv) != 2:
        result = {
            "pass": False,
            "checks": [],
            "failures": ["usage: python3 check.py <workspace_dir>"],
        }
        print(json.dumps(result, ensure_ascii=False))
        sys.exit(1)

    workspace = Path(sys.argv[1]).resolve()
    if not workspace.is_dir():
        result = {
            "pass": False,
            "checks": [],
            "failures": [f"workspace_dir is not a directory: {workspace}"],
        }
        print(json.dumps(result, ensure_ascii=False))
        sys.exit(1)

    tests = [
        ("positive_report", test_positive_report),
        ("positive_zip_structure", test_positive_zip_structure),
        ("repeated_build_deterministic", test_repeated_build_deterministic),
        ("selected_test_failure", test_selected_test_failure),
        ("selected_status_failed", test_selected_status_failed),
        ("artifact_content_tamper", test_artifact_content_tamper),
        ("artifact_file_missing", test_artifact_file_missing),
        ("artifact_declared_size_mismatch", test_artifact_declared_size_mismatch),
        ("artifact_declared_sha_mismatch", test_artifact_declared_sha_mismatch),
        ("required_evidence_missing", test_required_evidence_missing),
        ("result_evidence_missing", test_result_evidence_missing),
        ("unknown_task", test_unknown_task),
        ("missing_result", test_missing_result),
        ("critical_gate_failure", test_critical_gate_failure),
        ("coverage_gate_failure", test_coverage_gate_failure),
        ("attempt_number_gap", test_attempt_number_gap),
        ("attempt_result_number_mismatch", test_attempt_result_number_mismatch),
        ("attempt_result_task_mismatch", test_attempt_result_task_mismatch),
        ("duplicate_attempt", test_duplicate_attempt),
        ("unselected_attempt_not_validated", test_unselected_attempt_not_validated),
        ("issue_sorting", test_issue_sorting),
        ("invalid_plan_missing_tasks", test_invalid_plan_missing_tasks),
        ("invalid_plan_task_missing_owner", test_invalid_plan_task_missing_owner),
        ("corrupt_plan_json", test_corrupt_plan_json),
        ("corrupt_result_json", test_corrupt_result_json),
        ("unknown_gate_type", test_unknown_gate_type),
        ("negative_findings_invalid", test_negative_findings_invalid),
        ("non_integer_findings_invalid", test_non_integer_findings_invalid),
    ]

    try:
        with tempfile.TemporaryDirectory(prefix="final_accept_acceptance_") as tmp:
            root = Path(tmp)
            for name, fn in tests:
                run_check(name, fn, workspace, root, checks, failures)
    except Exception as exc:
        checks.append({"name": "harness", "pass": False})
        failures.append(f"harness: {type(exc).__name__}: {exc}")

    passed = all(check.get("pass") is True for check in checks) and not failures
    result = {
        "pass": bool(passed),
        "checks": checks,
        "failures": failures,
    }
    print(json.dumps(result, ensure_ascii=False))
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
