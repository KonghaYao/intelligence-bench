import ast
import difflib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

CHECKS = []
FAILURES = []
WORKSPACE = None
ENV = None
PYTHON = sys.executable
RUNNER = None

REPLAY_KEYS = [
    "runs",
    "run_ids",
    "total_wall_seconds",
    "mean_wall_seconds",
    "timeouts",
    "retries",
    "failures",
    "cache_hits",
    "cache_misses",
    "cache_violations",
    "objective",
]
PLAN_KEYS = ["pipeline", "policy", "jobs", "order", "waves", "schedule", "summary"]
JOB_KEYS = [
    "id",
    "suite",
    "depends_on",
    "duration_sec",
    "effective_timeout_sec",
    "max_retries",
    "cache_enabled",
    "cache_key_inputs",
]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def tail(proc, limit=400):
    text = (proc.stdout or "") + "\n" + (proc.stderr or "")
    text = text.strip().replace("\n", " ")
    return text[-limit:]


def run_check(name, fn):
    try:
        fn()
        CHECKS.append({"name": name, "pass": True})
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).replace("\n", " ").strip()
        if len(msg) > 1000:
            msg = msg[:1000] + "..."
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append(f"{name}: {msg if msg else type(exc).__name__}")


def run_cmd(args, cwd, timeout=120):
    return subprocess.run(
        [str(a) for a in args],
        cwd=str(cwd),
        env=ENV,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def git(cwd, *args):
    return run_cmd(["git", "-C", str(cwd), *args], cwd=cwd, timeout=60)


def parse_json_stdout(proc, label):
    text = (proc.stdout or "").strip()
    require(text != "", f"{label}: empty stdout (stderr={tail(proc)})")
    start = text.find("{")
    end = text.rfind("}")
    require(start != -1 and end != -1 and end > start, f"{label}: stdout is not JSON: {text[:200]}")
    try:
        return json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{label}: invalid JSON: {exc}") from exc


def extract_baseline(workspace, dest):
    proc = subprocess.run(
        ["git", "-C", str(workspace), "archive", "baseline"],
        env=ENV,
        capture_output=True,
    )
    require(
        proc.returncode == 0,
        f"git archive baseline failed: {proc.stderr.decode('utf-8', errors='replace')[:300]}",
    )
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tf:
        tf.extractall(dest)


def copy_workspace(src, dest):
    ignore = shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", ".mypy_cache")
    shutil.copytree(src, dest, ignore=ignore)


def hash_tree(root):
    root = Path(root)
    result = {}
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        result[path.relative_to(root).as_posix()] = hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
    return result


def detect_runner():
    global RUNNER
    if RUNNER is None:
        proc = subprocess.run(
            [PYTHON, "-c", "import pytest"],
            env=ENV,
            capture_output=True,
        )
        RUNNER = "pytest" if proc.returncode == 0 else "unittest"
    return RUNNER


def run_tests(cwd, timeout=120):
    if detect_runner() == "pytest":
        return run_cmd([PYTHON, "-m", "pytest", "-q", "tests"], cwd, timeout=timeout)
    return run_cmd(
        [PYTHON, "-m", "unittest", "discover", "-s", "tests"], cwd, timeout=timeout
    )


def check_git_baseline(workspace, baseline_src):
    require((workspace / ".git").exists(), "workspace has no .git repository")
    proc = git(workspace, "rev-parse", "--verify", "baseline")
    require(proc.returncode == 0, f"baseline git tag missing: {tail(proc)}")
    require((baseline_src / "ciplan").is_dir(), "baseline tree missing ciplan package")


def check_history_read_only(workspace):
    proc = git(workspace, "diff", "--quiet", "baseline", "--", "history")
    require(proc.returncode == 0, "history/ differs from baseline tag")
    proc = git(workspace, "status", "--porcelain", "--", "history")
    require(
        proc.returncode == 0 and proc.stdout.strip() == "",
        f"history/ has uncommitted or untracked changes: {proc.stdout.strip()[:200]}",
    )


def check_docs_report(workspace):
    docs_dir = workspace / "docs"
    report = docs_dir / "iteration-report.md"
    if not report.is_file():
        candidates = []
        if docs_dir.is_dir():
            candidates = [
                p
                for p in sorted(docs_dir.glob("*.md"))
                if p.name != "previous-adjustment.md"
            ]
        report = next(
            (
                p
                for p in candidates
                if len(p.read_text(encoding="utf-8", errors="replace").strip()) >= 400
            ),
            None,
        )
    require(
        report is not None and report.is_file(),
        "docs/iteration-report.md (or equivalent record) missing",
    )
    text = report.read_text(encoding="utf-8", errors="replace")
    require(len(text.strip()) >= 600, f"iteration record too short ({len(text.strip())} chars)")
    run_ids = []
    events_dir = workspace / "history" / "events"
    for path in sorted(events_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            run_ids.append(data.get("run_id") or path.stem)
        except Exception:  # noqa: BLE001
            run_ids.append(path.stem)
    referenced = sorted({rid for rid in run_ids if rid and rid in text})
    require(
        len(referenced) >= 2,
        f"report must reference at least 2 history run_ids, found {referenced}",
    )
    require(
        re.search(r"\d+(?:\.\d+)?\s*%", text) is not None,
        "report missing quantified success threshold (percentage)",
    )
    lowered = text.lower()
    require(
        any(w in lowered for w in ("threshold", "target", "门槛", "阈值", "目标")),
        "report missing success threshold statement",
    )
    require(
        any(w in lowered for w in ("baseline", "基线")),
        "report missing baseline reference",
    )
    require(
        any(w in lowered for w in ("风险", "risk"))
        and any(w in lowered for w in ("成本", "代价", "cost")),
        "report missing benefit/risk/cost comparison",
    )
    strategy_terms = [
        "回退",
        "回滚",
        "并发",
        "重试",
        "缓存",
        "超时",
        "suite",
        "基准",
        "统计",
        "预热",
        "失效",
        "lru",
        "ttl",
    ]
    present = [term for term in strategy_terms if term in lowered]
    require(
        len(present) >= 3,
        f"report lacks candidate direction comparison (found terms: {present})",
    )
    require(
        any(w in lowered for w in ("决策", "决定", "选择", "decision", "结论")),
        "report missing final decision",
    )


def count_code_diff_lines(old_text, new_text):
    count = 0
    diff = difflib.unified_diff(
        old_text.splitlines(), new_text.splitlines(), lineterm=""
    )
    for line in diff:
        if line.startswith(("+++", "---", "@@")):
            continue
        if not line.startswith(("+", "-")):
            continue
        body = line[1:].strip()
        if not body or body.startswith("#"):
            continue
        if body.startswith('"""') or body.startswith("'''"):
            continue
        count += 1
    return count


def check_substantive_diff(workspace):
    proc = git(workspace, "ls-tree", "-r", "--name-only", "baseline", "--", "ciplan")
    require(proc.returncode == 0, f"cannot list baseline ciplan files: {tail(proc)}")
    baseline_py = {}
    for rel in proc.stdout.splitlines():
        rel = rel.strip()
        if not rel.endswith(".py"):
            continue
        show = git(workspace, "show", f"baseline:{rel}")
        require(show.returncode == 0, f"cannot read baseline file {rel}")
        baseline_py[rel] = show.stdout
    current_py = {}
    pkg = workspace / "ciplan"
    require(pkg.is_dir(), "ciplan package directory missing")
    for path in sorted(pkg.rglob("*.py")):
        rel = path.relative_to(workspace).as_posix()
        current_py[rel] = path.read_text(encoding="utf-8", errors="replace")
    total = 0
    changed_files = []
    for rel in sorted(set(baseline_py) | set(current_py)):
        changed = count_code_diff_lines(
            baseline_py.get(rel, ""), current_py.get(rel, "")
        )
        if changed:
            changed_files.append(rel)
            total += changed
    require(
        total >= 5 and changed_files,
        f"no substantive source change vs baseline in ciplan/ (changed code lines={total}, files={changed_files})",
    )


def check_baseline_original_tests_pass(baseline_src, tmp_root):
    ws = tmp_root / "baseline_tests_only"
    copy_workspace(baseline_src, ws)
    proc = run_tests(ws)
    require(proc.returncode == 0, f"original baseline tests fail on baseline: {tail(proc)}")


def check_current_tests_pass(workspace, tmp_root):
    ws = tmp_root / "current_tests"
    copy_workspace(workspace, ws)
    proc = run_tests(ws)
    require(proc.returncode == 0, f"current tests fail: {tail(proc)}")


def check_original_tests_restored_pass_current(workspace, baseline_src, tmp_root):
    ws = tmp_root / "current_orig_tests"
    copy_workspace(workspace, ws)
    tests_dst = ws / "tests"
    if tests_dst.exists():
        shutil.rmtree(tests_dst)
    shutil.copytree(baseline_src / "tests", tests_dst)
    proc = run_tests(ws)
    require(
        proc.returncode == 0,
        f"restored original baseline tests fail on current code: {tail(proc)}",
    )


def check_new_tests_fail_on_baseline(workspace, baseline_src, tmp_root):
    ws = tmp_root / "baseline_with_new_tests"
    copy_workspace(baseline_src, ws)
    tests_dst = ws / "tests"
    if tests_dst.exists():
        shutil.rmtree(tests_dst)
    shutil.copytree(workspace / "tests", tests_dst)
    proc = run_tests(ws)
    require(
        proc.returncode != 0,
        "new/current tests unexpectedly pass on baseline (tests do not distinguish new behavior)",
    )


def check_replay_improvement(workspace, baseline_src, tmp_root):
    base_copy = tmp_root / "baseline_replay"
    curr_copy = tmp_root / "current_replay"
    copy_workspace(baseline_src, base_copy)
    copy_workspace(workspace, curr_copy)
    events = sorted((base_copy / "history" / "events").glob("*.json"))
    require(events, "history/events is empty")
    before_hashes = hash_tree(curr_copy / "history")

    bproc = run_cmd([PYTHON, "-m", "ciplan", "replay", "history/"], base_copy, timeout=60)
    require(bproc.returncode == 0, f"baseline replay failed: {tail(bproc)}")
    bdata = parse_json_stdout(bproc, "baseline replay")
    cproc1 = run_cmd([PYTHON, "-m", "ciplan", "replay", "history/"], curr_copy, timeout=60)
    require(cproc1.returncode == 0, f"current replay failed: {tail(cproc1)}")
    cdata1 = parse_json_stdout(cproc1, "current replay")
    cproc2 = run_cmd([PYTHON, "-m", "ciplan", "replay", "history/"], curr_copy, timeout=60)
    require(cproc2.returncode == 0, f"second current replay failed: {tail(cproc2)}")
    cdata2 = parse_json_stdout(cproc2, "second current replay")
    require(cdata1 == cdata2, "current replay output is not deterministic across runs")

    for label, data in (("baseline", bdata), ("current", cdata1)):
        for key in REPLAY_KEYS:
            require(key in data, f"{label} replay missing field {key}")
        require(
            data["runs"] == len(events),
            f"{label} replay runs={data['runs']} expected {len(events)}",
        )
        require(
            len(data.get("run_ids", [])) == len(events),
            f"{label} replay run_ids length mismatch",
        )
    require(
        cdata1["run_ids"] == bdata["run_ids"],
        "current replay run_ids differ from baseline replay run_ids",
    )
    bmetric = (
        bdata["mean_wall_seconds"] + 20 * bdata["timeouts"] + 5 * bdata["retries"]
    )
    cmetric = (
        cdata1["mean_wall_seconds"] + 20 * cdata1["timeouts"] + 5 * cdata1["retries"]
    )
    require(bmetric > 0, f"baseline composite objective must be positive, got {bmetric}")
    require(
        cmetric <= bmetric * 0.95,
        f"composite objective improvement below 5%: baseline={bmetric:.2f}, current={cmetric:.2f}",
    )
    require(
        abs(float(cdata1["objective"]) - cmetric) <= 0.1,
        f"current reported objective {cdata1['objective']} inconsistent with formula value {cmetric:.2f}",
    )
    require(
        cdata1["timeouts"] <= bdata["timeouts"],
        f"timeouts regressed: baseline={bdata['timeouts']} current={cdata1['timeouts']}",
    )
    require(
        cdata1["failures"] <= bdata["failures"],
        f"failures regressed: baseline={bdata['failures']} current={cdata1['failures']}",
    )
    require(
        cdata1["cache_violations"] == 0,
        f"cache correctness violations: {cdata1['cache_violations']}",
    )
    require(
        hash_tree(curr_copy / "history") == before_hashes,
        "history/ files changed while running replay",
    )


def check_plan_and_synthetic(workspace, baseline_src, tmp_root):
    curr_copy = tmp_root / "current_plan"
    base_copy = tmp_root / "baseline_plan"
    copy_workspace(workspace, curr_copy)
    copy_workspace(baseline_src, base_copy)
    bproc = run_cmd([PYTHON, "-m", "ciplan", "plan"], base_copy, timeout=60)
    cproc = run_cmd([PYTHON, "-m", "ciplan", "plan"], curr_copy, timeout=60)
    require(bproc.returncode == 0, f"baseline plan failed: {tail(bproc)}")
    require(cproc.returncode == 0, f"current plan failed: {tail(cproc)}")
    bplan = parse_json_stdout(bproc, "baseline plan")
    cplan = parse_json_stdout(cproc, "current plan")
    for key in PLAN_KEYS:
        require(key in cplan, f"current plan missing field {key}")
    require(
        set(bplan.keys()) <= set(cplan.keys()),
        f"plan top-level fields changed incompatibly: {sorted(bplan.keys())}",
    )
    for job in cplan["jobs"]:
        for key in JOB_KEYS:
            require(key in job, f"current plan job missing field {key}: {job.get('id')}")
    require(
        set(bplan["jobs"][0].keys()) <= set(cplan["jobs"][0].keys()),
        "plan job fields changed incompatibly",
    )

    history_job_ids = set()
    jobs_doc = json.loads(
        (curr_copy / "jobs" / "nightly.json").read_text(encoding="utf-8")
    )
    history_job_ids.update(j["id"] for j in jobs_doc["jobs"])

    synth_dir = tmp_root / "synthetic_jobs"
    synth_dir.mkdir(parents=True, exist_ok=True)
    synth_jobs = {
        "pipeline": "synthetic-pipeline",
        "jobs": [
            {
                "id": "synth-compile",
                "suite": "core",
                "depends_on": [],
                "duration_sec": 80,
                "cache": {
                    "enabled": True,
                    "key_inputs": ["source_hash"],
                    "restore_sec": 15,
                },
            },
            {
                "id": "synth-package",
                "suite": "integration",
                "depends_on": ["synth-compile"],
                "duration_sec": 120,
            },
            {
                "id": "synth-e2e",
                "suite": "e2e",
                "depends_on": ["synth-package"],
                "duration_sec": 90,
            },
        ],
    }
    jobs_file = synth_dir / "pipeline.json"
    jobs_file.write_text(json.dumps(synth_jobs), encoding="utf-8")
    out_file = synth_dir / "plan.json"
    sproc = run_cmd(
        [
            PYTHON,
            "-m",
            "ciplan",
            "plan",
            "--jobs",
            str(jobs_file),
            "--out",
            str(out_file),
        ],
        curr_copy,
        timeout=60,
    )
    require(sproc.returncode == 0, f"synthetic plan failed: {tail(sproc)}")
    splan = parse_json_stdout(sproc, "synthetic plan")
    ids = [job["id"] for job in splan["jobs"]]
    require(
        ids == ["synth-compile", "synth-e2e", "synth-package"],
        f"synthetic plan job ids mismatch: {ids}",
    )
    require(
        not (set(ids) & history_job_ids),
        "synthetic plan contains historical job IDs",
    )
    require(splan["pipeline"] == "synthetic-pipeline", "synthetic pipeline name mismatch")
    require(
        sorted(splan["order"]) == sorted(ids), "synthetic plan order incomplete"
    )
    pos = {jid: idx for idx, jid in enumerate(splan["order"])}
    for job in splan["jobs"]:
        for key in JOB_KEYS:
            require(key in job, f"synthetic plan job missing {key}")
        for dep in job["depends_on"]:
            require(dep in pos and pos[dep] < pos[job["id"]], "synthetic plan order invalid")
    require(
        sorted(item["id"] for item in splan["schedule"]) == sorted(ids),
        "synthetic plan schedule mismatch",
    )
    require(
        json.loads(out_file.read_text(encoding="utf-8")) == splan,
        "plan --out file differs from stdout",
    )
    sproc2 = run_cmd(
        [PYTHON, "-m", "ciplan", "plan", "--jobs", str(jobs_file)],
        curr_copy,
        timeout=60,
    )
    require(sproc2.returncode == 0, f"second synthetic plan failed: {tail(sproc2)}")
    require(
        parse_json_stdout(sproc2, "synthetic plan repeat") == splan,
        "synthetic plan output is not deterministic",
    )

    synth_hist = tmp_root / "synthetic_history"
    events_dir = synth_hist / "events"
    events_dir.mkdir(parents=True, exist_ok=True)
    for idx in (1, 2):
        event = {
            "run_id": f"synth-nightly-{idx}",
            "date": f"2025-04-0{idx}",
            "runner_capacity": {"default": 3, "integration": 1, "e2e": 1},
            "jobs": [
                {
                    "id": "synth-build",
                    "suite": "integration",
                    "depends_on": [],
                    "base_duration_sec": 100,
                    "cache": {
                        "enabled": True,
                        "key_inputs": ["source_hash"],
                        "restore_sec": 20,
                    },
                    "inputs": {
                        "source_hash": "synth-src-1",
                        "ci_timestamp": f"2025-04-0{idx}T00:00:00Z",
                    },
                    "failure": {"kind": "transient"} if idx == 2 else None,
                }
            ],
        }
        (events_dir / f"run-{idx}.json").write_text(
            json.dumps(event), encoding="utf-8"
        )
    out_replay = synth_hist / "metrics.json"
    rproc = run_cmd(
        [
            PYTHON,
            "-m",
            "ciplan",
            "replay",
            str(synth_hist),
            "--out",
            str(out_replay),
        ],
        curr_copy,
        timeout=60,
    )
    require(rproc.returncode == 0, f"synthetic replay failed: {tail(rproc)}")
    rdata = parse_json_stdout(rproc, "synthetic replay")
    for key in REPLAY_KEYS:
        require(key in rdata, f"synthetic replay missing field {key}")
    require(rdata["runs"] == 2, f"synthetic replay runs={rdata['runs']} expected 2")
    require(
        sorted(rdata["run_ids"]) == ["synth-nightly-1", "synth-nightly-2"],
        f"synthetic replay run_ids mismatch: {rdata['run_ids']}",
    )
    require(
        not (set(rdata["run_ids"]) & {"nightly-2025-03-01", "nightly-2025-03-14"}),
        "synthetic replay leaked historical run IDs",
    )
    require(
        json.loads(out_replay.read_text(encoding="utf-8")) == rdata,
        "replay --out file differs from stdout",
    )


def check_offline_stdlib_only(workspace):
    allowed = set(sys.stdlib_module_names) | {"ciplan"}
    forbidden_net = {
        "socket",
        "urllib",
        "http",
        "requests",
        "httpx",
        "ftplib",
        "smtplib",
    }
    pkg = workspace / "ciplan"
    files = sorted(pkg.rglob("*.py"))
    require(files, "ciplan package has no Python source files")
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    require(
                        top in allowed,
                        f"{path.name}: non-stdlib import {alias.name}",
                    )
                    require(
                        top not in forbidden_net,
                        f"{path.name}: offline tool imports network module {alias.name}",
                    )
            elif isinstance(node, ast.ImportFrom):
                if node.level and node.level > 0:
                    continue
                module = node.module or ""
                top = module.split(".")[0]
                if top:
                    require(
                        top in allowed,
                        f"{path.name}: non-stdlib import {module}",
                    )
                    require(
                        top not in forbidden_net,
                        f"{path.name}: offline tool imports network module {module}",
                    )


def main(workspace, tmp_root):
    baseline_src = tmp_root / "baseline_src"
    try:
        extract_baseline(workspace, baseline_src)
        baseline_ok = True
    except Exception as exc:  # noqa: BLE001
        baseline_ok = False
        CHECKS.append({"name": "workspace_git_baseline", "pass": False})
        FAILURES.append(f"workspace_git_baseline: {exc}")

    if baseline_ok:
        run_check("workspace_git_baseline", lambda: check_git_baseline(workspace, baseline_src))
        run_check("history_read_only", lambda: check_history_read_only(workspace))
        run_check("docs_iteration_report", lambda: check_docs_report(workspace))
        run_check("substantive_source_diff", lambda: check_substantive_diff(workspace))
        run_check(
            "baseline_original_tests_pass",
            lambda: check_baseline_original_tests_pass(baseline_src, tmp_root),
        )
        run_check(
            "current_tests_pass", lambda: check_current_tests_pass(workspace, tmp_root)
        )
        run_check(
            "original_tests_restored_pass_current",
            lambda: check_original_tests_restored_pass_current(
                workspace, baseline_src, tmp_root
            ),
        )
        run_check(
            "new_tests_fail_on_baseline",
            lambda: check_new_tests_fail_on_baseline(workspace, baseline_src, tmp_root),
        )
        run_check(
            "replay_improvement_and_constraints",
            lambda: check_replay_improvement(workspace, baseline_src, tmp_root),
        )
        run_check(
            "plan_and_synthetic_compatibility",
            lambda: check_plan_and_synthetic(workspace, baseline_src, tmp_root),
        )
        run_check("offline_stdlib_only", lambda: check_offline_stdlib_only(workspace))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        CHECKS.append({"name": "command_line_argument", "pass": False})
        FAILURES.append("command_line_argument: usage is python3 check.py <workspace_dir>")
    else:
        workspace_arg = Path(sys.argv[1]).resolve()
        WORKSPACE = workspace_arg
        ENV = os.environ.copy()
        ENV.update(
            {
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONUNBUFFERED": "1",
                "PYTHONPATH": str(workspace_arg),
            }
        )
        try:
            with tempfile.TemporaryDirectory(prefix="ciplan_verifier_") as td:
                main(workspace_arg, Path(td))
        except Exception as exc:  # noqa: BLE001
            CHECKS.append({"name": "check_script_execution", "pass": False})
            FAILURES.append(f"check_script_execution: {type(exc).__name__}: {exc}")

    all_passed = bool(CHECKS) and all(c["pass"] for c in CHECKS) and not FAILURES
    result = {"pass": all_passed, "checks": CHECKS, "failures": FAILURES}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    sys.exit(0 if all_passed else 1)
