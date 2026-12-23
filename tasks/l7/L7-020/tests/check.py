#!/usr/bin/env python3
"""Hidden verifier for L7-020 perfgate."""

import ast
import difflib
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
ENV = None
REQUIRED_CASE_FIELDS = [
    "case_id", "benchmark", "decision", "reason", "baseline_value",
    "observed_value", "delta_pct", "threshold_pct", "policy_version",
]
FP_WEIGHT = 3.0
FN_WEIGHT = 4.0
SPLIT_DATE = "2026-04-01"


def require(cond, msg):
    if not cond:
        raise RuntimeError(msg)


def run_check(name, fn, *args):
    try:
        fn(*args)
        CHECKS.append({"name": name, "pass": True})
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).replace("\n", " ").strip()
        if len(msg) > 1200:
            msg = msg[:1200] + "..."
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append(f"{name}: {msg if msg else type(exc).__name__}")


def run(cmd, cwd=None, timeout=120):
    return subprocess.run(
        [str(c) for c in cmd],
        cwd=str(cwd) if cwd else None,
        env=ENV,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def extract_baseline(ws, dest):
    proc = subprocess.run(
        ["git", "archive", "--format=tar", "baseline"],
        cwd=str(ws), env=ENV, capture_output=True,
    )
    require(proc.returncode == 0, f"git archive baseline failed: {proc.stderr.decode('utf-8', 'replace')[:300]}")
    require(proc.stdout, "baseline archive is empty")
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tf:
        tf.extractall(dest)


def rel_files(root):
    root = Path(root)
    out = {}
    for path in root.rglob("*"):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            if rel.startswith(".git/") or "__pycache__" in rel or ".pytest_cache" in rel:
                continue
            out[rel] = path
    return out


def read_jsonl(path):
    rows = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def write_jsonl(path, rows):
    Path(path).write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )


def copy_workspace(ws, dest):
    def ignore(dirpath, names):
        ignored = set()
        if ".git" in names:
            ignored.add(".git")
        for name in names:
            if name in ("__pycache__", ".pytest_cache"):
                ignored.add(name)
        return ignored
    shutil.copytree(ws, dest, ignore=ignore)
    return dest


def run_cli(cwd, args, timeout=120):
    return run([sys.executable, "-B", "-m", "perfgate", "gate"] + list(args), cwd=cwd, timeout=timeout)


def gate_report(cwd, results_path, policy_path):
    proc = run_cli(cwd, ["--results", results_path, "--policy", policy_path, "--format", "json"])
    require(proc.returncode in (0, 1),
            f"gate CLI failed rc={proc.returncode}: {(proc.stdout + proc.stderr)[-500:]}")
    try:
        report = json.loads(proc.stdout)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"gate CLI produced invalid JSON: {exc}; head={proc.stdout[:200]!r}")
    return proc.returncode, report


def decisions_of(report):
    require(isinstance(report, dict) and isinstance(report.get("cases"), list),
            "report missing cases list")
    return {item["case_id"]: item["decision"] for item in report["cases"]}


def confusion(cases, decisions, labels):
    tp = fp = fn = tn = 0
    for case in cases:
        cid = case["case_id"]
        require(cid in decisions, f"missing decision for {cid}")
        require(cid in labels, f"missing label for {cid}")
        decision = decisions[cid]
        if labels[cid] == "true_regression":
            if decision == "block":
                tp += 1
            else:
                fn += 1
        else:
            if decision == "block":
                fp += 1
            else:
                tn += 1
    return {"tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "cost": FP_WEIGHT * fp + FN_WEIGHT * fn}


def all_block_cost(cases, labels):
    return FP_WEIGHT * sum(1 for c in cases if labels[c["case_id"]] != "true_regression")


def all_pass_cost(cases, labels):
    return FN_WEIGHT * sum(1 for c in cases if labels[c["case_id"]] == "true_regression")


def check_immutable_history(ctx):
    ws = ctx["ws"]
    base_dir = ctx["base_dir"]
    for name in ("runs", "labels.jsonl", "decisions.md", "incidents.md"):
        base_path = base_dir / name
        cur_path = ws / name
        require(base_path.exists(), f"baseline missing {name}")
        require(cur_path.exists(), f"workspace missing {name}")
        if base_path.is_dir():
            base_files = rel_files(base_path)
            cur_files = rel_files(cur_path)
            require(base_files, f"baseline {name}/ is empty")
            require(set(base_files) == set(cur_files),
                    f"{name}/ file set changed: added={sorted(set(cur_files) - set(base_files))[:5]} "
                    f"removed={sorted(set(base_files) - set(cur_files))[:5]}")
            for rel, bp in base_files.items():
                require(bp.read_bytes() == (cur_path / rel).read_bytes(),
                        f"{name}/{rel} was modified (history is read-only)")
        else:
            require(base_path.read_bytes() == cur_path.read_bytes(),
                    f"{name} was modified (history is read-only)")


def check_doc(ctx):
    ws = ctx["ws"]
    path = ws / "docs" / "gate-recalibration.md"
    require(path.is_file(), "docs/gate-recalibration.md is missing")
    text = path.read_text(encoding="utf-8", errors="replace")
    require(len(text.strip()) >= 1500, "gate-recalibration.md is too short")
    for version in ("v1", "v2", "v3"):
        require(re.search(rf"(?<![A-Za-z0-9]){version}(?![0-9])", text) is not None,
                f"gate-recalibration.md missing policy version {version}")
    require(re.search(r"FP|误报", text) and re.search(r"FN|漏报", text),
            "gate-recalibration.md missing FP/FN statistics")
    require(re.search(r"人工|human", text, re.I) and re.search(r"成本|cost", text, re.I),
            "gate-recalibration.md missing human/weighted cost")
    require(re.search(r"历史|复核|decisions|incidents", text, re.I) is not None,
            "gate-recalibration.md missing historical conclusion review")
    require(len(re.findall(r"\d+(?:\.\d+)?", text)) >= 15,
            "gate-recalibration.md lacks concrete numeric statistics")

    labels = set()
    for match in re.finditer(r"(方案|候选|candidate|option)\s*([A-Ca-c1-3甲乙丙])", text, re.I):
        labels.add(match.group(2).lower())
    headings = [line for line in text.splitlines()
                if line.lstrip().startswith("#") and re.search(r"方案|候选|candidate|option", line, re.I)]
    require(len(labels) >= 2 or len(headings) >= 2,
            "gate-recalibration.md must compare at least two candidate options")

    require(re.search(r"决策|决定|选定|采用", text) is not None,
            "gate-recalibration.md missing explicit decision")
    require(re.search(r"防过拟合|过拟合|overfit|留出|holdout", text, re.I) is not None,
            "gate-recalibration.md missing anti-overfit/holdout protocol")
    require(re.search(r"时间切分|时间|前段|后段|验证协议|protocol|2026-04|4 月|4月", text, re.I) is not None,
            "gate-recalibration.md missing time-split validation description")
    require(re.search(r"全拦截|全放行|all[ -]?block|all[ -]?pass", text, re.I) is not None,
            "gate-recalibration.md missing all-block/all-pass baseline discussion")
    require("15%" in text, "gate-recalibration.md missing 15% success threshold")

    stats = ctx.get("stats") or {}
    tokens = set()
    for key in ("baseline_holdout", "baseline_synthetic", "baseline_combined"):
        info = stats.get(key)
        if info:
            tokens.update({str(info["fp"]), str(info["fn"]), str(int(info["cost"]))})
    found = {tok for tok in tokens if re.search(rf"(?<![0-9]){re.escape(tok)}(?![0-9])", text)}
    require(len(found) >= 3,
            f"gate-recalibration.md does not cite computed baseline evidence numbers (found {sorted(found)})")


def compute_python_diff(ctx):
    base_dir = ctx["base_dir"]
    ws = ctx["ws"]
    base_py = {rel: p for rel, p in rel_files(base_dir).items()
               if rel.startswith("perfgate/") and rel.endswith(".py")}
    cur_py = {rel: p for rel, p in rel_files(ws).items()
              if rel.startswith("perfgate/") and rel.endswith(".py")}
    changed_files = []
    added_lines = []
    changed_count = 0
    for rel in sorted(set(base_py) | set(cur_py)):
        base_lines = base_py[rel].read_text(encoding="utf-8", errors="replace").splitlines() if rel in base_py else []
        cur_lines = cur_py[rel].read_text(encoding="utf-8", errors="replace").splitlines() if rel in cur_py else []
        if base_lines == cur_lines:
            continue
        changed_files.append(rel)
        for line in difflib.unified_diff(base_lines, cur_lines, lineterm=""):
            if line.startswith("+++") or line.startswith("---") or line.startswith("@@"):
                continue
            if line.startswith("+") or line.startswith("-"):
                content = line[1:].strip()
                if not content or content.startswith("#"):
                    continue
                changed_count += 1
                if line.startswith("+"):
                    added_lines.append((rel, content))
    return changed_files, changed_count, added_lines


def check_substantive_code_change(ctx):
    changed_files, changed_count, added_lines = compute_python_diff(ctx)
    require(changed_files, "no non-test perfgate/*.py source file changed relative to baseline")
    require(changed_count >= 15, f"Python logic diff too small ({changed_count} non-comment lines)")
    require(len(added_lines) >= 8, f"too few added Python logic lines ({len(added_lines)})")
    joined = "\n".join(line for _, line in added_lines).lower()
    keyword_groups = [
        r"median|trim|robust", r"noise|stdev|variance|cv", r"adaptive|bound",
        r"direction|lower_is_worse", r"consisten|majority|fraction",
        r"cost_weights|weight", r"aggregat",
    ]
    hits = sum(1 for pat in keyword_groups if re.search(pat, joined))
    require(hits >= 3,
            f"Python diff does not substantively change gate/aggregation/report logic (hits={hits})")


def check_offline_stdlib(ctx):
    ws = ctx["ws"]
    stdlib = set(getattr(sys, "stdlib_module_names", ()))
    stdlib.update({
        "__future__", "argparse", "collections", "dataclasses", "fractions", "functools",
        "itertools", "json", "math", "os", "pathlib", "re", "statistics", "sys", "typing",
    })
    for path in sorted((ws / "perfgate").glob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError as exc:
            raise RuntimeError(f"syntax error in {path.name}: {exc}")
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    require(top in stdlib or top == "perfgate",
                            f"{path.name}: third-party import not allowed: {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    continue
                top = (node.module or "").split(".")[0]
                require(top in stdlib or top == "perfgate",
                        f"{path.name}: third-party import not allowed: {node.module}")


def check_original_tests_restored(ctx):
    ws = ctx["ws"]
    base_dir = ctx["base_dir"]
    tmp_copy = ctx["tmp"] / "orig_tests_copy"
    if tmp_copy.exists():
        shutil.rmtree(tmp_copy)
    copy_workspace(ws, tmp_copy)
    tests_dir = tmp_copy / "tests"
    if tests_dir.exists():
        shutil.rmtree(tests_dir)
    tests_dir.mkdir(parents=True, exist_ok=True)
    base_tests = base_dir / "tests"
    require(base_tests.is_dir(), "baseline tests/ missing")
    for path in sorted(base_tests.rglob("*.py")):
        rel = path.relative_to(base_tests)
        target = tests_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    proc = run([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"], cwd=tmp_copy, timeout=120)
    require(proc.returncode == 0, f"original baseline tests fail on current code: {(proc.stdout + proc.stderr)[-800:]}")


def check_new_regression_tests(ctx):
    ws = ctx["ws"]
    base_dir = ctx["base_dir"]
    base_tests = {rel: p for rel, p in rel_files(base_dir).items() if rel.startswith("tests/") and rel.endswith(".py")}
    cur_tests = {rel: p for rel, p in rel_files(ws).items() if rel.startswith("tests/") and rel.endswith(".py")}
    changed = []
    for rel, path in cur_tests.items():
        if rel not in base_tests or base_tests[rel].read_bytes() != path.read_bytes():
            changed.append(rel)
    require(changed, "no new or modified Python test files relative to baseline")
    new_funcs = set()
    for rel in changed:
        cur_text = (ws / rel).read_text(encoding="utf-8", errors="replace")
        base_text = base_tests[rel].read_text(encoding="utf-8", errors="replace") if rel in base_tests else ""
        cur_funcs = set(re.findall(r"def\s+(test_\w+)\s*\(", cur_text))
        base_funcs = set(re.findall(r"def\s+(test_\w+)\s*\(", base_text))
        new_funcs |= (cur_funcs - base_funcs)
    require(new_funcs, "test files changed but no new test_* function added")

    # Current full test suite must pass.
    cur_copy = ctx["tmp"] / "current_tests_copy"
    if cur_copy.exists():
        shutil.rmtree(cur_copy)
    copy_workspace(ws, cur_copy)
    proc = run([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"], cwd=cur_copy, timeout=120)
    require(proc.returncode == 0, f"current test suite failed: {(proc.stdout + proc.stderr)[-800:]}")

    # New tests copied onto baseline source must fail.
    base_new = ctx["tmp"] / "baseline_with_new_tests"
    if base_new.exists():
        shutil.rmtree(base_new)
    shutil.copytree(base_dir, base_new)
    for rel in changed:
        target = base_new / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ws / rel, target)
    proc = run([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"], cwd=base_new, timeout=120)
    require(proc.returncode != 0,
            f"new regression tests unexpectedly pass on baseline: {(proc.stdout + proc.stderr)[-500:]}")


def prepare_datasets(ctx):
    if ctx.get("datasets"):
        return ctx["datasets"]
    base_dir = ctx["base_dir"]
    tmp = ctx["tmp"]
    history_rows = []
    for path in sorted((base_dir / "runs").glob("*.jsonl")):
        history_rows.extend(read_jsonl(path))
    require(len(history_rows) >= 100, f"expected months of history runs, got {len(history_rows)}")
    calibration = [r for r in history_rows if r["timestamp"] < SPLIT_DATE]
    holdout = [r for r in history_rows if r["timestamp"] >= SPLIT_DATE]
    require(len(calibration) >= 40, f"calibration split too small: {len(calibration)}")
    require(len(holdout) >= 40, f"holdout split too small: {len(holdout)}")
    synth_cases = read_jsonl(base_dir / "synthetic" / "cases.jsonl")
    require(len(synth_cases) >= 30, f"synthetic cases too few: {len(synth_cases)}")
    labels_hist = {r["case_id"]: r["label"] for r in read_jsonl(base_dir / "labels.jsonl")}
    labels_synth = {r["case_id"]: r["label"] for r in read_jsonl(base_dir / "synthetic" / "labels.jsonl")}
    holdout_path = tmp / "holdout.jsonl"
    synth_path = tmp / "synthetic.jsonl"
    write_jsonl(holdout_path, holdout)
    write_jsonl(synth_path, synth_cases)
    policy_path = tmp / "baseline_policy.json"
    shutil.copy2(base_dir / "policy.json", policy_path)
    ctx["datasets"] = {
        "holdout": holdout, "synthetic": synth_cases, "combined": holdout + synth_cases,
        "labels_hist": labels_hist, "labels_synth": labels_synth,
        "holdout_path": holdout_path, "synth_path": synth_path,
        "policy_path": policy_path,
    }
    return ctx["datasets"]


def check_holdout_and_synthetic(ctx):
    ws = ctx["ws"]
    base_dir = ctx["base_dir"]
    ds = prepare_datasets(ctx)
    paths = {"holdout": ds["holdout_path"], "synthetic": ds["synth_path"]}
    labels_by_set = {
        "holdout": ds["labels_hist"],
        "synthetic": ds["labels_synth"],
        "combined": {**ds["labels_hist"], **ds["labels_synth"]},
    }
    reports = {}
    for dataset in ("holdout", "synthetic"):
        _, base_report = gate_report(base_dir, paths[dataset], ds["policy_path"])
        _, cur_report = gate_report(ws, paths[dataset], ds["policy_path"])
        reports[("baseline", dataset)] = base_report
        reports[("current", dataset)] = cur_report

    # Schema / CLI compatibility and reason consistency.
    base_case = reports[("baseline", "holdout")]["cases"][0]
    base_keys = set(base_case.keys())
    for dataset in ("holdout", "synthetic"):
        report = reports[("current", dataset)]
        require(isinstance(report.get("summary"), dict), f"{dataset}: missing summary")
        for key in ("total", "blocked", "passed"):
            require(key in report["summary"], f"{dataset}: summary missing {key}")
        cases = ds[dataset]
        require(len(report["cases"]) == len(cases), f"{dataset}: case count mismatch")
        require({r["case_id"] for r in report["cases"]} == {c["case_id"] for c in cases},
                f"{dataset}: case id set mismatch")
        blocked = 0
        for item in report["cases"]:
            require(set(item.keys()) >= base_keys,
                    f"{dataset}: output case missing compatible fields; got {sorted(item.keys())}")
            for field in REQUIRED_CASE_FIELDS:
                require(field in item, f"{dataset}: missing field {field}")
            require(item["decision"] in ("block", "pass"), f"{dataset}: invalid decision {item['decision']}")
            for numeric in ("baseline_value", "observed_value", "delta_pct", "threshold_pct"):
                require(isinstance(item[numeric], (int, float)) and not isinstance(item[numeric], bool),
                        f"{dataset}: {numeric} is not numeric")
            reason = item.get("reason")
            require(isinstance(reason, str) and len(reason.strip()) >= 10,
                    f"{dataset}: {item['case_id']} missing readable reason")
            require("%" in reason and re.search(r"-?\d+(?:\.\d+)?", reason) is not None,
                    f"{dataset}: {item['case_id']} reason lacks numeric evidence")
            nums = [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", reason)]
            candidates = [abs(float(item["delta_pct"])), abs(float(item["threshold_pct"])),
                          abs(float(item["observed_value"])), abs(float(item["baseline_value"]))]
            require(any(any(abs(n - c) <= 0.25 or (c > 0 and abs(n - c) / c <= 0.02) for c in candidates)
                        for n in nums),
                    f"{dataset}: {item['case_id']} reason numbers disagree with output fields: {reason}")
            if item["decision"] == "block":
                require(re.search(r"exceed|above|超过|超出|高于|regress|退化|拦截|block|bound|threshold",
                                  reason, re.I) is not None,
                        f"{dataset}: {item['case_id']} block reason lacks block evidence: {reason}")
                require(re.search(r"\bwithin (adaptive )?bound\b", reason, re.I) is None,
                        f"{dataset}: {item['case_id']} block reason claims within-bound")
            else:
                require(re.search(r"within|below|pass|tol|低于|未超|范围内|不足|consisten|bound|normal|放行",
                                  reason, re.I) is not None,
                        f"{dataset}: {item['case_id']} pass reason lacks pass evidence: {reason}")
                require(re.search(r"\bexceeded\b", reason, re.I) is None,
                        f"{dataset}: {item['case_id']} pass reason claims exceeded")
            if item["decision"] == "block":
                blocked += 1
        require(report["summary"]["total"] == len(cases), f"{dataset}: summary total mismatch")
        require(report["summary"]["blocked"] == blocked, f"{dataset}: summary blocked mismatch")
        require(report["summary"]["passed"] == len(cases) - blocked, f"{dataset}: summary passed mismatch")

    # Confusion matrices and weighted costs.
    stats = {}
    for dataset in ("holdout", "synthetic", "combined"):
        cases = ds[dataset]
        labels = labels_by_set[dataset]
        base_dec = decisions_of(reports[("baseline", "holdout")] if dataset == "holdout"
                                else reports[("baseline", "synthetic")]) if dataset != "combined" else {}
        cur_dec = decisions_of(reports[("current", "holdout")] if dataset == "holdout"
                               else reports[("current", "synthetic")]) if dataset != "combined" else {}
        if dataset == "combined":
            base_dec = {**decisions_of(reports[("baseline", "holdout")]),
                        **decisions_of(reports[("baseline", "synthetic")])}
            cur_dec = {**decisions_of(reports[("current", "holdout")]),
                       **decisions_of(reports[("current", "synthetic")])}
        b = confusion(cases, base_dec, labels)
        c = confusion(cases, cur_dec, labels)
        stats[f"baseline_{dataset}"] = {"fp": b["fp"], "fn": b["fn"], "cost": b["cost"]}
        stats[f"current_{dataset}"] = {"fp": c["fp"], "fn": c["fn"], "cost": c["cost"]}
        ab = all_block_cost(cases, labels)
        ap = all_pass_cost(cases, labels)
        require(b["cost"] > 0, f"{dataset}: baseline cost unexpectedly zero")
        require(c["cost"] <= 0.85 * b["cost"] + 1e-9,
                f"{dataset}: weighted cost reduction below 15% (baseline={b['cost']}, current={c['cost']})")
        require(ab > 0.85 * b["cost"] + 1e-9,
                f"{dataset}: all-block strategy unexpectedly meets 15% bar (allblock={ab}, baseline={b['cost']})")
        require(ap > 0.85 * b["cost"] + 1e-9,
                f"{dataset}: all-pass strategy unexpectedly meets 15% bar (allpass={ap}, baseline={b['cost']})")
        require(c["cost"] < ab and c["cost"] < ap,
                f"{dataset}: current cost not better than all-block/all-pass")
    combined_labels = labels_by_set["combined"]
    cur_combined_dec = {**decisions_of(reports[("current", "holdout")]),
                        **decisions_of(reports[("current", "synthetic")])}
    decisions_used = set(cur_combined_dec.values())
    require(decisions_used == {"block", "pass"},
            f"current gate does not make both block and pass decisions on holdout+synthetic: {decisions_used}")
    ctx["stats"] = stats


def check_cli_and_anti_hardcode(ctx):
    ws = ctx["ws"]
    base_dir = ctx["base_dir"]
    ds = prepare_datasets(ctx)
    policy_path = ds["policy_path"]

    healthy_case = {
        "case_id": "tmp-healthy", "benchmark": "tmp_bench", "metric": "ms",
        "direction": "higher_is_worse", "timestamp": "2026-05-01T00:00:00Z",
        "commit": "0000000", "branch": "main", "policy_version": "v3",
        "baseline": {"mean": 100.0, "stdev": 1.0},
        "current_runs": [100.1, 99.9, 100.0, 100.2, 99.8], "repeat_count": 5,
    }
    regression_case = {
        "case_id": "tmp-regression", "benchmark": "tmp_bench", "metric": "ms",
        "direction": "higher_is_worse", "timestamp": "2026-05-02T00:00:00Z",
        "commit": "0000001", "branch": "main", "policy_version": "v3",
        "baseline": {"mean": 100.0, "stdev": 1.0},
        "current_runs": [160.0, 161.0, 159.0, 160.5, 162.0], "repeat_count": 5,
    }
    healthy_file = ctx["tmp"] / "cli_healthy.jsonl"
    regression_file = ctx["tmp"] / "cli_regression.jsonl"
    write_jsonl(healthy_file, [healthy_case])
    write_jsonl(regression_file, [regression_case])
    proc = run_cli(ws, ["--results", healthy_file, "--policy", policy_path, "--format", "json"])
    require(proc.returncode == 0, f"healthy CLI exit code should be 0, got {proc.returncode}: {proc.stderr[-200:]}")
    payload = json.loads(proc.stdout)
    require(payload["cases"][0]["decision"] == "pass", "healthy CLI case should pass")
    proc = run_cli(ws, ["--results", regression_file, "--policy", policy_path, "--format", "json"])
    require(proc.returncode == 1, f"regression CLI exit code should be 1, got {proc.returncode}: {proc.stderr[-200:]}")
    payload = json.loads(proc.stdout)
    require(payload["cases"][0]["decision"] == "block", "obvious regression should block")
    # Directory input and text format.
    mixed_dir = ctx["tmp"] / "cli_mixed_dir"
    mixed_dir.mkdir(exist_ok=True)
    shutil.copy2(healthy_file, mixed_dir / "a.jsonl")
    shutil.copy2(regression_file, mixed_dir / "b.jsonl")
    proc = run_cli(ws, ["--results", mixed_dir, "--policy", policy_path, "--format", "json"])
    require(proc.returncode == 1, "directory input with one blocked case should exit 1")
    payload = json.loads(proc.stdout)
    require(payload["summary"]["total"] == 2 and payload["summary"]["blocked"] >= 1,
            "directory input summary mismatch")
    proc = run_cli(ws, ["--results", healthy_file, "--policy", policy_path, "--format", "text"])
    require(proc.returncode == 0 and proc.stdout.strip() != "", "text format output missing")
    proc = run_cli(ws, ["--results", ctx["tmp"] / "does_not_exist.jsonl", "--policy", policy_path])
    require(proc.returncode == 2, f"missing results should exit 2, got {proc.returncode}")

    # Renamed synthetic invariance (no case_id/commit/branch/time hardcoding).
    original_decisions = decisions_of(_current_report_for(ctx, ws, ds))
    renamed_cases = []
    for idx, row in enumerate(ds["synthetic"]):
        item = dict(row)
        item["case_id"] = f"anon-{idx:04d}"
        item["benchmark"] = f"renamed-bench-{idx % 7}"
        item["commit"] = "f" + f"{idx:06d}"
        item["branch"] = "feature/anon"
        item["timestamp"] = f"2031-03-{(idx % 27) + 1:02d}T01:{idx % 60:02d}:00Z"
        renamed_cases.append(item)
    renamed_file = ctx["tmp"] / "renamed_synthetic.jsonl"
    write_jsonl(renamed_file, renamed_cases)
    _, renamed_report = gate_report(ws, renamed_file, policy_path)
    renamed_dec = decisions_of(renamed_report)
    for idx, row in enumerate(ds["synthetic"]):
        original = original_decisions[row["case_id"]]
        got = renamed_dec[f"anon-{idx:04d}"]
        require(original == got,
                f"decision changed after renaming case_id/benchmark/commit/branch/time: "
                f"{row['case_id']} {original} -> {got}")

    # Static source scan for dataset identifiers or label leakage.
    _, _, added_lines = compute_python_diff(ctx)
    code = "\n".join(line for _, line in added_lines)
    require(not re.search(r'"(h-\d{2}-\d{3}|s-\d{3})"', code),
            "production source contains hardcoded case id literal")
    require("labels.jsonl" not in code and "decisions.md" not in code and "incidents.md" not in code,
            "production source must not read historical labels/decisions at gate time")
    require('"release/2026.04"' not in code and '"2026-' not in code,
            "production source contains hardcoded branch or timestamp literal")
    commits = {row.get("commit") for row in ds["holdout"] + ds["synthetic"] if row.get("commit")}
    for commit in commits:
        if len(commit) >= 6:
            require(commit not in code, f"production source contains hardcoded commit hash {commit}")


def _current_report_for(ctx, ws, ds):
    cache = ctx.setdefault("_report_cache", {})
    if "current_synthetic" not in cache:
        _, cache["current_synthetic"] = gate_report(ws, ds["synth_path"], ds["policy_path"])
    return cache["current_synthetic"]


def main(ws_arg):
    global ENV
    ws = Path(ws_arg).resolve()
    ENV = os.environ.copy()
    ENV["PYTHONDONTWRITEBYTECODE"] = "1"
    with tempfile.TemporaryDirectory(prefix="perfgate_check_") as td:
        tmp = Path(td)
        base_dir = tmp / "baseline_tree"
        base_dir.mkdir(parents=True, exist_ok=True)
        try:
            extract_baseline(ws, base_dir)
        except Exception as exc:  # noqa: BLE001
            CHECKS.append({"name": "baseline_extract", "pass": False})
            FAILURES.append(f"baseline_extract: {exc}")
            return
        ctx = {"ws": ws, "base_dir": base_dir, "tmp": tmp}
        run_check("history_files_immutable", check_immutable_history, ctx)
        run_check("substantive_code_change", check_substantive_code_change, ctx)
        run_check("offline_stdlib_only", check_offline_stdlib, ctx)
        run_check("original_baseline_tests_restored_pass", check_original_tests_restored, ctx)
        run_check("new_regression_tests_discriminate", check_new_regression_tests, ctx)
        run_check("holdout_and_synthetic_cost", check_holdout_and_synthetic, ctx)
        run_check("recalibration_document", check_doc, ctx)
        run_check("cli_compat_and_anti_hardcode", check_cli_and_anti_hardcode, ctx)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        CHECKS.append({"name": "command_line_argument", "pass": False})
        FAILURES.append("command_line_argument: usage is python3 check.py <workspace_dir>")
    else:
        workspace_arg = Path(sys.argv[1]).resolve()
        try:
            main(workspace_arg)
        except Exception as exc:  # noqa: BLE001
            CHECKS.append({"name": "check_script_execution", "pass": False})
            FAILURES.append(f"check_script_execution: {type(exc).__name__}: {exc}")
    all_passed = bool(CHECKS) and all(c["pass"] for c in CHECKS) and not FAILURES
    result = {"pass": all_passed, "checks": CHECKS, "failures": FAILURES}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    sys.exit(0 if all_passed else 1)
