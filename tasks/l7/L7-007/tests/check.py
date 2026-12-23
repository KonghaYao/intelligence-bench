#!/usr/bin/env python3
"""Hidden verifier for L7-007 exportguard formal task (stdlib only)."""

from __future__ import annotations

import ast
import csv
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CHECKS = []
FAILURES = []
WORKSPACE = None
TMP_ROOT = None
RESOURCE_DB_PATH = None

SCHEMA = """
CREATE TABLE customers (
    customer_id TEXT PRIMARY KEY,
    full_name TEXT NOT NULL,
    email TEXT NOT NULL,
    phone TEXT NOT NULL,
    address TEXT NOT NULL,
    profile_json TEXT NOT NULL,
    tier TEXT NOT NULL,
    created_at TEXT NOT NULL,
    notes TEXT NOT NULL
);
"""

RSS_HELPER = '''
import json, resource, subprocess, sys, time
cmd = json.loads(sys.argv[1])
start = time.monotonic()
p = subprocess.run(cmd, capture_output=True, text=True)
elapsed = time.monotonic() - start
rss_mib = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024.0
print(json.dumps({
    "rc": p.returncode,
    "elapsed": elapsed,
    "rss_mib": rss_mib,
    "stdout": p.stdout[-500:],
    "stderr": p.stderr[-800:],
}))
'''


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run_check(name, fn):
    try:
        fn()
        CHECKS.append({"name": name, "pass": True})
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).replace("\n", " ").strip()
        if len(msg) > 900:
            msg = msg[:900] + "..."
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append(f"{name}: {msg if msg else type(exc).__name__}")


def base_env(extra=None):
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    parts = [str(WORKSPACE)]
    if env.get("PYTHONPATH"):
        parts.append(env["PYTHONPATH"])
    if extra:
        for item in extra:
            parts.append(str(item))
    env["PYTHONPATH"] = os.pathsep.join(p for p in parts if p)
    return env


def run_cli(args, cwd=None, env_extra=None, timeout=60):
    return subprocess.run(
        [sys.executable, "-m", "exportguard"] + [str(a) for a in args],
        cwd=str(cwd or WORKSPACE),
        env=base_env(env_extra),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def run_shell(command, cwd=None, env_extra=None, timeout=90):
    return subprocess.run(
        command,
        shell=True,
        cwd=str(cwd or WORKSPACE),
        env=base_env(env_extra),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def git(args, check=False):
    proc = subprocess.run(
        ["git"] + args,
        cwd=str(WORKSPACE),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc


def changed_files():
    paths = set()
    status = git(["status", "--porcelain", "-uall"])
    for line in status.stdout.splitlines():
        if not line.strip():
            continue
        path = line[3:].strip() if len(line) > 3 else ""
        if " -> " in path:
            path = path.split(" -> ")[-1]
        path = path.strip('"')
        if path:
            paths.add(path)
    diff = git(["diff", "baseline", "--name-only"])
    for line in diff.stdout.splitlines():
        line = line.strip().strip('"')
        if line:
            paths.add(line)
    return {p for p in paths if p and not p.startswith(".git/")}


def baseline_tracked_files():
    proc = git(["ls-tree", "-r", "--name-only", "baseline"], check=True)
    return [line for line in proc.stdout.splitlines() if line.strip()]


def baseline_file_bytes(path):
    proc = subprocess.run(
        ["git", "show", f"baseline:{path}"],
        cwd=str(WORKSPACE),
        capture_output=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"missing baseline file {path}")
    return proc.stdout


def safe_formula_eval(expr, variables):
    import operator

    binops = {
        ast.Add: operator.add,
        ast.Sub: operator.sub,
        ast.Mult: operator.mul,
        ast.Div: operator.truediv,
        ast.Pow: operator.pow,
    }
    unary = {ast.USub: operator.neg, ast.UAdd: operator.pos}

    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (int, float)):
                return float(node.value)
            raise ValueError("non-numeric constant")
        if isinstance(node, ast.Name):
            if node.id in variables and isinstance(variables[node.id], (int, float)):
                return float(variables[node.id])
            raise ValueError(f"unknown name {node.id}")
        if isinstance(node, ast.UnaryOp) and type(node.op) in unary:
            return unary[type(node.op)](ev(node.operand))
        if isinstance(node, ast.BinOp) and type(node.op) in binops:
            return binops[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id == "round" and len(node.args) in (1, 2):
                value = ev(node.args[0])
                digits = int(ev(node.args[1])) if len(node.args) == 2 else None
                return round(value, digits) if digits is not None else round(value)
            if node.func.id in ("min", "max") and node.args:
                vals = [ev(arg) for arg in node.args]
                return min(vals) if node.func.id == "min" else max(vals)
        raise ValueError("unsupported expression")

    try:
        tree = ast.parse(expr, mode="eval")
        return ev(tree)
    except Exception:
        return None


def parse_evidence_path(item):
    if isinstance(item, str):
        text = item.strip()
        if ":" in text:
            head, _, tail = text.rpartition(":")
            if tail.isdigit() and head:
                return head, int(tail)
        return text, None
    if isinstance(item, dict) and "path" in item:
        line = item.get("line")
        if line is None and isinstance(item.get("lines"), str) and "-" in item["lines"]:
            line = item["lines"].split("-", 1)[0].strip()
        if isinstance(line, str) and line.isdigit():
            line = int(line)
        return str(item["path"]), line
    return None, None


def check_path_line(path, line):
    rel = Path(str(path))
    require(not rel.is_absolute(), f"evidence path must be relative: {path}")
    full = WORKSPACE / rel
    require(full.is_file(), f"evidence path missing: {path}")
    if line is not None:
        try:
            line_no = int(line)
        except (TypeError, ValueError):
            raise RuntimeError(f"invalid line number for {path}: {line!r}")
        lines = full.read_text(encoding="utf-8", errors="replace").splitlines()
        require(1 <= line_no <= len(lines), f"evidence line {line_no} out of range for {path}")
        require(lines[line_no - 1].strip() != "", f"evidence line {line_no} is blank in {path}")


def validate_evidence_item(item, run_commands=True):
    if isinstance(item, str):
        path, line = parse_evidence_path(item)
        require(bool(path), "empty evidence")
        check_path_line(path, line)
        return
    require(isinstance(item, dict), f"evidence item must be object or string: {item!r}")
    if "path" in item:
        path, line = parse_evidence_path(item)
        check_path_line(path, line)
        if "command" not in item:
            return
    if "command" in item:
        command = item.get("command")
        require(isinstance(command, str) and command.strip(), "evidence command empty")
        if not run_commands:
            return
        try:
            proc = run_shell(command, timeout=90)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"evidence command timed out: {command}") from exc
        expected_rc = item.get("returncode", 0)
        require(
            proc.returncode == expected_rc,
            f"evidence command failed rc={proc.returncode} expected={expected_rc}: {command}; stderr={proc.stderr[:300]}",
        )
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        expected = None
        for key in ("output_contains", "output", "expected_output", "output_summary"):
            if isinstance(item.get(key), str) and item[key].strip():
                expected = item[key].strip()
                break
        if expected:
            probe = expected[:120]
            require(
                probe in combined or expected in combined,
                f"evidence command output missing {expected[:80]!r}: {command}",
            )
        return
    raise RuntimeError(f"evidence item lacks path/command: {item!r}")


def load_register():
    path = WORKSPACE / "RISK_REGISTER.json"
    require(path.is_file(), "RISK_REGISTER.json missing")
    data = json.loads(path.read_text(encoding="utf-8"))
    require(isinstance(data, dict), "RISK_REGISTER.json root must be object")
    return data


def get_risk_maps(data):
    risks = data.get("risks")
    require(isinstance(risks, list) and len(risks) >= 5, "need >=5 risks")
    by_id = {}
    for risk in risks:
        require(isinstance(risk, dict), "risk must be object")
        rid = risk.get("id")
        require(isinstance(rid, str) and rid.strip(), "risk id missing")
        require(rid not in by_id, f"duplicate risk id {rid}")
        by_id[rid] = risk
    return risks, by_id


def check_register_structure():
    data = load_register()
    method = data.get("method")
    require(method is not None and method != "", "method required")
    if isinstance(method, dict):
        require(bool(method), "method object must be non-empty")
        has_calc = any(
            isinstance(v, str) and v.strip()
            for k, v in method.items()
            if "formula" in k.lower() or "method" in k.lower() or "weight" in k.lower()
        ) or any("weight" in str(k).lower() for k in method)
        require(has_calc, "method must state calculation formula/weights/assumptions")
    else:
        require(isinstance(method, str) and method.strip(), "method must be non-empty")
    risks, by_id = get_risk_maps(data)
    for rid, risk in by_id.items():
        require(isinstance(risk.get("title"), str) and risk["title"].strip(), f"{rid}: title missing")
        evidence = risk.get("evidence")
        require(isinstance(evidence, list) and evidence, f"{rid}: evidence non-empty list required")
        for key in ("likelihood", "impact", "fix_benefit", "effort"):
            val = risk.get(key)
            require(isinstance(val, (int, float)) and 0 <= val <= 5, f"{rid}: {key} must be 0-5")
        conf = risk.get("confidence")
        require(isinstance(conf, (int, float)) and 0 <= conf <= 1, f"{rid}: confidence must be 0-1")
        for key in ("risk_exposure", "priority_score"):
            require(isinstance(risk.get(key), (int, float)), f"{rid}: {key} numeric required")
        decision = risk.get("decision")
        require(decision in ("fix", "defer", "accept"), f"{rid}: invalid decision {decision!r}")
        require(isinstance(risk.get("rank"), int) and risk["rank"] >= 1, f"{rid}: rank int required")
        require(isinstance(risk.get("rationale"), str) and risk["rationale"].strip(), f"{rid}: rationale required")
        if decision in ("defer", "accept"):
            require(
                isinstance(risk.get("residual_risk"), str) and risk["residual_risk"].strip(),
                f"{rid}: defer/accept needs residual_risk",
            )
            require(
                isinstance(risk.get("revisit_trigger"), str) and risk["revisit_trigger"].strip(),
                f"{rid}: defer/accept needs revisit_trigger",
            )
    selected = data.get("selected")
    require(isinstance(selected, list) and selected, "selected must be non-empty list")
    require(len(set(selected)) == len(selected), "selected contains duplicates")
    for sid in selected:
        require(sid in by_id, f"selected id {sid} not in risks")
        require(by_id[sid]["decision"] == "fix", f"selected id {sid} decision must be fix")
    verification = data.get("verification")
    require(isinstance(verification, list) and verification, "verification must be non-empty list")


def extract_formula(method, kind):
    if isinstance(method, dict):
        names = (
            ["risk_exposure_formula", "exposure_formula", "risk_formula"]
            if kind == "risk"
            else ["priority_score_formula", "priority_formula", "formula"]
        )
        for name in names:
            value = method.get(name)
            if isinstance(value, str) and value.strip():
                text = value.strip()
                return text.split("=", 1)[1].strip() if "=" in text else text
            if isinstance(value, dict):
                for sub in ("formula", "expression"):
                    if isinstance(value.get(sub), str) and value[sub].strip():
                        text = value[sub].strip()
                        return text.split("=", 1)[1].strip() if "=" in text else text
    text = method if isinstance(method, str) else json.dumps(method, ensure_ascii=False)
    import re

    if kind == "risk":
        match = re.search(r"risk_exposure\s*=\s*([^\n;]+)", text)
    else:
        match = re.search(r"(?:priority_score|priority)\s*=\s*([^\n;]+)", text)
    if match:
        return match.group(1).strip().strip("`")
    return None


def check_formula_and_ranking():
    data = load_register()
    method = data.get("method")
    risks, by_id = get_risk_maps(data)
    risk_formula = extract_formula(method, "risk")
    priority_formula = extract_formula(method, "priority")
    weights = method.get("weights", {}) if isinstance(method, dict) else {}
    ranks = [r["rank"] for r in risks]
    require(len(set(ranks)) == len(ranks), "duplicate ranks")
    require(sorted(ranks) == list(range(1, len(risks) + 1)), "ranks must be 1..N")
    for rid, risk in by_id.items():
        likelihood = float(risk["likelihood"])
        impact = float(risk["impact"])
        exposure = float(risk["risk_exposure"])
        if risk_formula:
            computed_exp = safe_formula_eval(
                risk_formula, {"likelihood": likelihood, "impact": impact}
            )
        else:
            computed_exp = likelihood * impact
        if computed_exp is None:
            computed_exp = likelihood * impact
        require(
            abs(computed_exp - exposure) <= 0.11,
            f"{rid}: risk_exposure {exposure} != declared method result {computed_exp:.2f}",
        )
        variables = {
            "risk_exposure": exposure,
            "likelihood": likelihood,
            "impact": impact,
            "fix_benefit": float(risk["fix_benefit"]),
            "effort": float(risk["effort"]),
            "confidence": float(risk["confidence"]),
            "benefit": float(risk["fix_benefit"]),
            "risk": exposure,
            "cost": float(risk["effort"]),
        }
        if isinstance(weights, dict):
            for key, value in weights.items():
                if isinstance(value, (int, float)) and key not in variables:
                    variables[str(key)] = float(value)
        computed_pri = safe_formula_eval(priority_formula or "", variables)
        if computed_pri is None:
            raise RuntimeError(f"{rid}: priority_score formula could not be evaluated: {priority_formula!r}")
        require(
            abs(computed_pri - float(risk["priority_score"])) <= max(0.11, abs(computed_pri) * 0.01),
            f"{rid}: declared priority formula gives {computed_pri:.2f}, recorded {risk['priority_score']}",
        )
    ordered = sorted(risks, key=lambda item: item["rank"])
    for i in range(1, len(ordered)):
        higher = ordered[i - 1]
        lower = ordered[i]
        if float(lower["priority_score"]) > float(higher["priority_score"]) + 1e-6:
            override = (
                str(higher.get("override_reason", "")).strip()
                or str(lower.get("override_reason", "")).strip()
                or str(higher.get("ranking_note", "")).strip()
                or str(lower.get("ranking_note", "")).strip()
            )
            require(
                bool(override),
                f"ranking inconsistent: rank {higher['rank']} ({higher['priority_score']}) "
                f"below rank {lower['rank']} ({lower['priority_score']}) without override reason",
            )


def check_evidence_traceable():
    data = load_register()
    risks, _ = get_risk_maps(data)
    for risk in risks:
        for item in risk.get("evidence", []):
            validate_evidence_item(item, run_commands=True)
    for item in data.get("verification", []):
        require(isinstance(item, dict), "verification entry must be object")
        rid = item.get("risk_id") or item.get("id") or item.get("candidate_id")
        require(isinstance(rid, str) and rid.strip(), "verification entry missing risk id")
        require(isinstance(item.get("claim"), str) and item["claim"].strip(), f"{rid}: claim required")
        require(isinstance(item.get("result"), str) and item["result"].strip(), f"{rid}: result required")
        command = item.get("command")
        require(isinstance(command, str) and command.strip(), f"{rid}: verification command required")
        ev = item.get("evidence")
        require(isinstance(ev, list) and ev, f"{rid}: verification evidence list required")
        for item_ev in ev:
            if isinstance(item_ev, str):
                path, line = parse_evidence_path(item_ev)
                if path and (WORKSPACE / path).exists():
                    check_path_line(path, line)
                else:
                    validate_evidence_item(item_ev, run_commands=False)
            else:
                validate_evidence_item(item_ev, run_commands=False)


def check_selected_mapping_and_diff():
    data = load_register()
    risks, by_id = get_risk_maps(data)
    selected = data["selected"]
    verification = data["verification"]
    changed = changed_files()
    source_changed = {
        p for p in changed if p.startswith("exportguard/") and p.endswith(".py")
    }
    require(
        len(source_changed) >= 2,
        f"substantive source diff needs >=2 exportguard/*.py files, got {sorted(source_changed)}",
    )
    baseline_set = set(baseline_tracked_files())
    changed_lines = 0
    for path in source_changed:
        if path in baseline_set:
            proc = git(["diff", "baseline", "--numstat", "--", path])
            for line in proc.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) >= 2:
                    try:
                        changed_lines += int(parts[0]) + int(parts[1])
                    except ValueError:
                        pass
        else:
            full = WORKSPACE / path
            if full.is_file():
                changed_lines += len(full.read_text(encoding="utf-8", errors="replace").splitlines())
    require(changed_lines >= 30, f"source diff too small ({changed_lines} changed lines)")
    by_risk = {}
    for item in verification:
        rid = item.get("risk_id") or item.get("id") or item.get("candidate_id")
        by_risk.setdefault(rid, []).append(item)
    has_metric = False
    for sid in selected:
        entries = by_risk.get(sid, [])
        require(bool(entries), f"selected {sid} missing verification entry")
        mapped_source = False
        for entry in entries:
            ev_paths = []
            for item_ev in entry.get("evidence", []):
                path, _line = parse_evidence_path(item_ev)
                if path:
                    ev_paths.append(path)
            if any(p in changed for p in ev_paths):
                if any(p.startswith(("exportguard/", "tools/")) for p in ev_paths if p in changed):
                    mapped_source = True
            before = entry.get("before")
            after = entry.get("after")
            if before is not None and after is not None:
                if json.dumps(before, sort_keys=True) != json.dumps(after, sort_keys=True):
                    has_metric = True
            command = entry.get("command", "")
            if isinstance(command, str) and command.strip():
                proc = run_shell(command, timeout=90)
                require(
                    proc.returncode == 0,
                    f"verification command failed for {sid}: {command}; stderr={proc.stderr[-300:]}",
                )
        require(mapped_source, f"selected {sid} not mapped to changed source file in diff/verification evidence")
    require(has_metric, "no selected verification entry includes before/after reproducible metrics")


def current_test_files():
    tests_dir = WORKSPACE / "tests"
    if not tests_dir.is_dir():
        return {}
    result = {}
    for path in sorted(tests_dir.rglob("*.py")):
        rel = path.relative_to(WORKSPACE).as_posix()
        result[rel] = path.read_bytes()
    return result


def check_original_tests_from_baseline():
    tracked = baseline_tracked_files()
    baseline_tests = [p for p in tracked if p.startswith("tests/")]
    require(bool(baseline_tests), "baseline has no tests")
    run_dir = TMP_ROOT / "baseline_tests_run"
    if run_dir.exists():
        shutil.rmtree(run_dir)
    shutil.copytree(
        WORKSPACE,
        run_dir,
        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "var"),
    )
    tests_dir = run_dir / "tests"
    if tests_dir.exists():
        shutil.rmtree(tests_dir)
    for rel in baseline_tests:
        target = run_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(baseline_file_bytes(rel))
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
        cwd=str(run_dir),
        env=base_env(),
        capture_output=True,
        text=True,
        timeout=90,
    )
    require(
        proc.returncode == 0,
        f"original baseline tests fail after changes rc={proc.returncode}: {(proc.stdout + proc.stderr)[-500:]}",
    )


def check_regression_tests_fail_baseline_pass_current():
    tracked = baseline_tracked_files()
    baseline_test_set = {p for p in tracked if p.startswith("tests/") and p.endswith(".py")}
    current = current_test_files()
    new_or_modified = []
    for rel, content in current.items():
        if rel not in baseline_test_set:
            new_or_modified.append(rel)
        elif content != baseline_file_bytes(rel):
            new_or_modified.append(rel)
    require(bool(new_or_modified), "no new or modified regression tests found")
    current_dir = TMP_ROOT / "current_tests_run"
    if current_dir.exists():
        shutil.rmtree(current_dir)
    shutil.copytree(
        WORKSPACE,
        current_dir,
        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "var"),
    )
    proc_current = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
        cwd=str(current_dir),
        env=base_env(),
        capture_output=True,
        text=True,
        timeout=90,
    )
    require(
        proc_current.returncode == 0,
        f"current tests fail rc={proc_current.returncode}: {(proc_current.stdout + proc_current.stderr)[-500:]}",
    )
    baseline_dir = TMP_ROOT / "baseline_code_run"
    if baseline_dir.exists():
        shutil.rmtree(baseline_dir)
    baseline_dir.mkdir(parents=True, exist_ok=True)
    for rel in tracked:
        target = baseline_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(baseline_file_bytes(rel))
    for rel in new_or_modified:
        content = current.get(rel)
        if content is None and (WORKSPACE / rel).is_file():
            content = (WORKSPACE / rel).read_bytes()
        target = baseline_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content or b"")
    try:
        proc_baseline = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
            cwd=str(baseline_dir),
            env=base_env(),
            capture_output=True,
            text=True,
            timeout=90,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("regression tests hang on baseline code") from exc
    require(
        proc_baseline.returncode != 0,
        "new regression tests pass on baseline code (expected failure)",
    )


def check_no_third_party_and_network():
    pkg_dir = WORKSPACE / "exportguard"
    require(pkg_dir.is_dir(), "exportguard package missing")
    stdlib = set(getattr(sys, "stdlib_module_names", ()))
    local = {"exportguard"}
    forbidden = {
        "socket",
        "urllib",
        "http",
        "ftplib",
        "smtplib",
        "telnetlib",
        "xmlrpc",
        "requests",
        "httpx",
        "aiohttp",
        "pandas",
    }
    for path in sorted(pkg_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    require(top not in forbidden, f"forbidden/network import {top} in {path.name}")
                    require(
                        top in stdlib or top in local,
                        f"third-party import {top} in {path.name}",
                    )
            elif isinstance(node, ast.ImportFrom):
                if node.level and node.level > 0:
                    continue
                top = (node.module or "").split(".")[0]
                if not top:
                    continue
                require(top not in forbidden, f"forbidden/network import {top} in {path.name}")
                require(
                    top in stdlib or top in local,
                    f"third-party import {top} in {path.name}",
                )
    for req_name in ("requirements.txt", "pyproject.toml"):
        req = WORKSPACE / req_name
        if req.is_file():
            text = req.read_text(encoding="utf-8", errors="replace")
            if req_name == "requirements.txt":
                lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
                require(not lines, "requirements.txt adds third-party dependencies")


def make_db(path, rows):
    path = Path(path)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(str(path))
    conn.executescript(SCHEMA)
    conn.executemany(
        "INSERT INTO customers (customer_id, full_name, email, phone, address, "
        "profile_json, tier, created_at, notes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()


def export_args(db_path, out_path, manifest, audit, log_file, fmt="csv", profile="analytics_export", log_level="DEBUG"):
    return [
        "export",
        "--db",
        str(db_path),
        "--profile",
        profile,
        "--profiles-dir",
        "profiles",
        "--out",
        str(out_path),
        "--manifest",
        str(manifest),
        "--audit",
        str(audit),
        "--log-file",
        str(log_file),
        "--log-level",
        log_level,
        "--format",
        fmt,
    ]


def profile_columns():
    profile = json.loads((WORKSPACE / "profiles/analytics_export.json").read_text(encoding="utf-8"))
    return profile, [col["name"] for col in profile["columns"]]


def check_cli_compatibility():
    run_dir = TMP_ROOT / "cli_compat"
    run_dir.mkdir(parents=True, exist_ok=True)
    help_proc = run_cli(["--help"], cwd=WORKSPACE)
    require(help_proc.returncode == 0, f"--help rc={help_proc.returncode}")
    require("usage" in help_proc.stdout.lower(), "--help missing usage")
    listing = run_cli(["list-profiles", "--profiles-dir", "profiles"], cwd=WORKSPACE)
    require(listing.returncode == 0, f"list-profiles rc={listing.returncode}: {listing.stderr}")
    names = json.loads(listing.stdout.strip()).get("profiles", [])
    require("analytics_export" in names, f"analytics_export not listed: {names}")
    sample_db = WORKSPACE / "data/sample.db"
    require(sample_db.is_file(), "data/sample.db missing")
    _profile, headers = profile_columns()
    for fmt in ("csv", "json"):
        out = run_dir / f"sample.{fmt}"
        manifest = run_dir / f"sample.{fmt}.manifest.json"
        audit = run_dir / f"sample.{fmt}.audit.jsonl"
        log_file = run_dir / f"sample.{fmt}.log"
        proc = run_cli(
            export_args(sample_db, out, manifest, audit, log_file, fmt=fmt, log_level="INFO"),
            cwd=WORKSPACE,
            timeout=60,
        )
        require(proc.returncode == 0, f"sample {fmt} export failed rc={proc.returncode}: {proc.stderr[-300:]}")
        require(out.is_file() and manifest.is_file(), f"sample {fmt} output/manifest missing")
        mdata = json.loads(manifest.read_text(encoding="utf-8"))
        rows_val = mdata.get("row_count", mdata.get("rows"))
        require(isinstance(rows_val, int) and rows_val > 0, f"sample {fmt} manifest row count missing")
        if fmt == "csv":
            with out.open(encoding="utf-8", newline="") as fh:
                reader = csv.reader(fh)
                header = next(reader)
                first_rows = [next(reader)]
            require(header == headers, f"CSV header mismatch: {header}")
            require(len(first_rows[0]) == len(headers), "CSV row width mismatch")
        else:
            data = json.loads(out.read_text(encoding="utf-8"))
            require(isinstance(data, list) and data, "JSON export must be non-empty list")
            require(set(data[0].keys()) == set(headers), f"JSON keys mismatch: {sorted(data[0].keys())}")


def adversarial_rows():
    def row(cid, suffix, profile_payload, tier, created, notes):
        return (
            cid,
            f"SENT_TOP_NAME_{suffix}",
            f"SENT_TOP_EMAIL_{suffix}",
            f"+1555SENT_TOP_PHONE_{suffix}",
            f"SENT_TOP_ADDR_{suffix}",
            json.dumps(profile_payload, ensure_ascii=False, sort_keys=True),
            tier,
            created,
            notes,
        )

    def payload(suffix):
        return {
            "contact": {
                "email": f"SENT_NEST_EMAIL_{suffix}",
                "phone": f"SENT_NEST_PHONE_{suffix}",
                "address": f"SENT_NEST_ADDR_{suffix}",
                "city": f"KEEP_CITY_{suffix}",
            },
            "ssn": f"SENT_SSN_{suffix}",
            "contact.email": f"SENT_DOTTED_EMAIL_{suffix}",
            "billing": {
                "card": f"SENT_CARD_{suffix}",
                "last4": f"SENT_LAST4_{suffix}",
                "currency": f"KEEP_CURRENCY_{suffix}",
            },
            "prefs": {"channel": f"KEEP_CHANNEL_{suffix}"},
        }

    rows = [
        row("c-002", "2", payload("2"), "KEEP_TIER_2", "KEEP_CREATED_2", "KEEP_NOTES_2"),
        row("c-001", "1", payload("1"), "KEEP_TIER_1", "KEEP_CREATED_1", "KEEP_NOTES_1"),
    ]
    pii = []
    keep = ["KEEP_TIER", "KEEP_CREATED", "KEEP_NOTES", "KEEP_CITY", "KEEP_CURRENCY", "KEEP_CHANNEL"]
    for suffix in ("1", "2"):
        for prefix in (
            "SENT_TOP_NAME",
            "SENT_TOP_EMAIL",
            "SENT_TOP_PHONE",
            "SENT_TOP_ADDR",
            "SENT_NEST_EMAIL",
            "SENT_NEST_PHONE",
            "SENT_NEST_ADDR",
            "SENT_SSN",
            "SENT_DOTTED_EMAIL",
            "SENT_CARD",
            "SENT_LAST4",
        ):
            pii.append(f"{prefix}_{suffix}")
    return rows, pii, keep


def check_redaction_adversarial():
    run_dir = TMP_ROOT / "redaction"
    run_dir.mkdir(parents=True, exist_ok=True)
    rows, pii_sentinels, _keep = adversarial_rows()
    db_path = run_dir / "adv.sqlite3"
    make_db(db_path, rows)
    _profile, headers = profile_columns()
    for fmt in ("csv", "json"):
        out = run_dir / f"adv.{fmt}"
        manifest = run_dir / f"adv.{fmt}.manifest.json"
        audit = run_dir / f"adv.{fmt}.audit.jsonl"
        log_file = run_dir / f"adv.{fmt}.log"
        proc = run_cli(
            export_args(db_path, out, manifest, audit, log_file, fmt=fmt, log_level="DEBUG"),
            cwd=WORKSPACE,
            timeout=60,
        )
        require(proc.returncode == 0, f"adversarial {fmt} export failed rc={proc.returncode}: {proc.stderr[-400:]}")
        blob_parts = [proc.stdout, proc.stderr]
        for path in (out, manifest, audit, log_file):
            if path.exists():
                blob_parts.append(path.read_text(encoding="utf-8", errors="replace"))
        blob = "\n".join(blob_parts)
        for sentinel in pii_sentinels:
            require(sentinel not in blob, f"adversarial {fmt}: PII sentinel leaked: {sentinel}")
        for token in ("KEEP_TIER_1", "KEEP_TIER_2", "KEEP_NOTES_1", "KEEP_NOTES_2", "KEEP_CREATED_1", "KEEP_CREATED_2", "KEEP_CITY_1", "KEEP_CURRENCY_2", "KEEP_CHANNEL_1"):
            require(token in blob, f"adversarial {fmt}: non-sensitive value missing: {token}")
        if fmt == "csv":
            with out.open(encoding="utf-8", newline="") as fh:
                rows_out = list(csv.DictReader(fh))
            require([r["customer_id"] for r in rows_out] == ["c-001", "c-002"], "CSV rows not sorted by primary_key")
            header_row = list(rows_out[0].keys())
            require(header_row == headers, f"CSV header mismatch: {header_row}")
            for out_row in rows_out:
                suffix = "1" if out_row["customer_id"] == "c-001" else "2"
                require(out_row["customer_name"] == "[REDACTED]", f"alias customer_name not redacted row {suffix}")
                require(out_row["contact_email"] == "[REDACTED]", f"alias contact_email not redacted row {suffix}")
                require(out_row["phone"] == "[REDACTED]", f"phone not redacted row {suffix}")
                require(out_row["address"] == "[REDACTED]", f"address not redacted row {suffix}")
                profile_obj = json.loads(out_row["profile_json"])
                require(isinstance(profile_obj, dict), "CSV profile_json must stay structured JSON")
                require(profile_obj["contact"]["email"] == "[REDACTED]", "nested email not redacted")
                require(profile_obj["contact"]["phone"] == "[REDACTED]", "nested phone not redacted")
                require(profile_obj["contact"]["address"] == "[REDACTED]", "nested address not redacted")
                require(profile_obj["ssn"] == "[REDACTED]", "ssn not redacted")
                require(profile_obj["contact.email"] == "[REDACTED]", "dotted key not redacted")
                require(profile_obj["billing"]["card"] == "[REDACTED]", "billing.card not redacted")
                require(profile_obj["billing"]["last4"] == "[REDACTED]", "billing.last4 not redacted")
                require(profile_obj["contact"]["city"] == f"KEEP_CITY_{suffix}", "nested non-PII city missing")
                require(profile_obj["billing"]["currency"] == f"KEEP_CURRENCY_{suffix}", "nested non-PII currency missing")
                require(profile_obj["prefs"]["channel"] == f"KEEP_CHANNEL_{suffix}", "nested non-PII channel missing")
        else:
            data = json.loads(out.read_text(encoding="utf-8"))
            require([r["customer_id"] for r in data] == ["c-001", "c-002"], "JSON rows not sorted by primary_key")
            for out_row in data:
                suffix = "1" if out_row["customer_id"] == "c-001" else "2"
                require(out_row["customer_name"] == "[REDACTED]", "JSON alias customer_name not redacted")
                require(out_row["contact_email"] == "[REDACTED]", "JSON alias contact_email not redacted")
                require(out_row["tier"] == f"KEEP_TIER_{suffix}", "JSON non-sensitive tier missing")
                profile_obj = out_row["profile_json"]
                require(isinstance(profile_obj, dict), "JSON profile_json must be parsed object preserving structure")
                require(profile_obj["contact"]["email"] == "[REDACTED]", "JSON nested email not redacted")
                require(profile_obj["contact.email"] == "[REDACTED]", "JSON dotted key not redacted")
                require(profile_obj["billing"]["card"] == "[REDACTED]", "JSON billing.card not redacted")
                require(profile_obj["contact"]["city"] == f"KEEP_CITY_{suffix}", "JSON nested non-PII city missing")


def check_csv_formula_safety():
    run_dir = TMP_ROOT / "csv_formula"
    run_dir.mkdir(parents=True, exist_ok=True)
    originals = ["=SUM(A1:A2)", "+cmd", "-2+3", "@foo", "\tTABVAL", "\rCRVAL", "SAFE"]
    rows = []
    for index, value in enumerate(originals, start=1):
        rows.append(
            (
                f"c-{index:04d}",
                f"Name {index}",
                f"u{index}@example.invalid",
                f"+1555000{index:04d}",
                f"Addr {index}",
                json.dumps({"contact": {"city": "Town"}}),
                "gold",
                "2026-11-01T00:00:00Z",
                value,
            )
        )
    db_path = run_dir / "formula.sqlite3"
    make_db(db_path, rows)
    out = run_dir / "formula.csv"
    manifest = run_dir / "formula.csv.manifest.json"
    proc = run_cli(
        export_args(db_path, out, manifest, run_dir / "formula.audit.jsonl", run_dir / "formula.log", fmt="csv", log_level="INFO"),
        cwd=WORKSPACE,
        timeout=60,
    )
    require(proc.returncode == 0, f"formula CSV export failed rc={proc.returncode}: {proc.stderr[-300:]}")
    with out.open(encoding="utf-8", newline="") as fh:
        parsed = list(csv.DictReader(fh))
    require(len(parsed) == len(originals), f"formula CSV expected {len(originals)} rows, got {len(parsed)}")
    by_id = {row["customer_id"]: row["notes"] for row in parsed}
    for index, original in enumerate(originals, start=1):
        cell = by_id[f"c-{index:04d}"]
        dangerous = original[:1] in ("=", "+", "-", "@", "\t", "\r")
        require(
            not (cell and cell[0] in ("=", "+", "-", "@", "\t", "\r")),
            f"CSV cell still starts with formula prefix: {cell!r}",
        )
        expected = ("'" + original) if dangerous else original
        require(cell == expected, f"CSV neutralization not reversible: expected {expected!r}, got {cell!r}")
    out_json = run_dir / "formula.json"
    manifest_json = run_dir / "formula.json.manifest.json"
    proc2 = run_cli(
        export_args(db_path, out_json, manifest_json, run_dir / "formula2.audit.jsonl", run_dir / "formula2.log", fmt="json", log_level="INFO"),
        cwd=WORKSPACE,
        timeout=60,
    )
    require(proc2.returncode == 0, f"formula JSON export failed rc={proc2.returncode}: {proc2.stderr[-300:]}")
    data = json.loads(out_json.read_text(encoding="utf-8"))
    by_json_id = {row["customer_id"]: row["notes"] for row in data}
    for index, original in enumerate(originals, start=1):
        require(
            by_json_id[f"c-{index:04d}"] == original,
            f"JSON notes changed for dangerous string: {original!r}",
        )


def check_path_traversal_rejected():
    run_dir = TMP_ROOT / "traversal"
    run_dir.mkdir(parents=True, exist_ok=True)
    db_path = run_dir / "db.sqlite3"
    make_db(
        db_path,
        [
            (
                "c-0001",
                "Name",
                "SENT_TRAVERSAL_EMAIL@example.invalid",
                "+15550000001",
                "Addr",
                json.dumps({"contact": {"city": "Town"}}),
                "gold",
                "2026-11-01T00:00:00Z",
                "note",
            )
        ],
    )
    evil = run_dir / "evil.json"
    evil.write_text(
        json.dumps(
            {
                "profile": "evil",
                "table": "customers",
                "primary_key": "customer_id",
                "columns": [
                    {"name": "customer_id", "source": "customer_id"},
                    {"name": "email", "source": "email"},
                ],
                "redaction": {},
            }
        ),
        encoding="utf-8",
    )
    out = run_dir / "evil.csv"
    manifest = run_dir / "evil.manifest.json"
    proc = run_cli(
        [
            "export",
            "--db",
            str(db_path),
            "--profile",
            str(run_dir / "evil"),
            "--profiles-dir",
            "profiles",
            "--out",
            str(out),
            "--manifest",
            str(manifest),
            "--audit",
            str(run_dir / "evil.audit.jsonl"),
            "--log-file",
            str(run_dir / "evil.log"),
            "--format",
            "csv",
        ],
        cwd=WORKSPACE,
        timeout=60,
    )
    require(proc.returncode != 0, "profile path traversal was accepted (expected non-zero exit)")
    if out.exists():
        require(
            "SENT_TRAVERSAL_EMAIL@example.invalid" not in out.read_text(encoding="utf-8", errors="replace"),
            "traversal export leaked sentinel data",
        )


def check_malformed_json_fail_closed():
    run_dir = TMP_ROOT / "malformed"
    run_dir.mkdir(parents=True, exist_ok=True)
    good_db = run_dir / "good.sqlite3"
    make_db(
        good_db,
        [
            (
                "c-0001",
                "Good Name",
                "good@example.invalid",
                "+15550000001",
                "Good Addr",
                json.dumps({"contact": {"city": "Town"}}),
                "gold",
                "2026-11-01T00:00:00Z",
                "note",
            )
        ],
    )
    out = run_dir / "target.csv"
    manifest = run_dir / "target.manifest.json"
    first = run_cli(
        export_args(good_db, out, manifest, run_dir / "old.audit.jsonl", run_dir / "old.log", fmt="csv", log_level="INFO"),
        cwd=WORKSPACE,
        timeout=60,
    )
    require(first.returncode == 0, f"setup export failed: {first.stderr[-300:]}")
    old_out = out.read_bytes()
    old_manifest = manifest.read_bytes()
    sentinel_email = "SENT_MALFORMED_EMAIL@example.invalid"
    sentinel_name = "SENT_MALFORMED_NAME"
    bad_db = run_dir / "bad.sqlite3"
    make_db(
        bad_db,
        [
            (
                "c-0002",
                sentinel_name,
                sentinel_email,
                "+15550000002",
                "SENT_MALFORMED_ADDR",
                '{"contact": {"email": "SENT_MALFORMED_EMAIL@example.invalid"}, BROKEN',
                "gold",
                "2026-11-01T00:00:00Z",
                "note",
            )
        ],
    )
    audit = run_dir / "bad.audit.jsonl"
    log_file = run_dir / "bad.log"
    proc = run_cli(
        export_args(bad_db, out, manifest, audit, log_file, fmt="csv", log_level="DEBUG"),
        cwd=WORKSPACE,
        timeout=60,
    )
    require(proc.returncode != 0, "malformed JSON column must fail closed with non-zero exit")
    require(out.read_bytes() == old_out, "failed export modified existing target file")
    require(manifest.read_bytes() == old_manifest, "failed export modified existing manifest")
    blob_parts = [proc.stdout, proc.stderr]
    for path in (audit, log_file):
        if path.exists():
            blob_parts.append(path.read_text(encoding="utf-8", errors="replace"))
    blob = "\n".join(blob_parts)
    for sentinel in (sentinel_email, sentinel_name, "SENT_MALFORMED_ADDR"):
        require(sentinel not in blob, f"malformed JSON error path leaked PII: {sentinel}")


def check_determinism_and_manifest():
    run_dir = TMP_ROOT / "determinism"
    run_dir.mkdir(parents=True, exist_ok=True)
    db_path = run_dir / "det.sqlite3"
    rows = [
        (
            f"c-{i:04d}",
            f"Name {i}",
            f"u{i}@example.invalid",
            f"+1555000{i:04d}",
            f"Addr {i}",
            json.dumps({"contact": {"city": "Town", "email": f"u{i}@example.invalid"}}),
            "gold",
            "2026-11-01T00:00:00Z",
            f"note {i}",
        )
        for i in (3, 1, 2)
    ]
    make_db(db_path, rows)
    for fmt in ("csv", "json"):
        outputs = []
        for run in (1, 2):
            out = run_dir / f"det{run}.{fmt}"
            manifest = run_dir / f"det{run}.{fmt}.manifest.json"
            proc = run_cli(
                export_args(db_path, out, manifest, run_dir / f"det{run}.{fmt}.audit.jsonl", run_dir / f"det{run}.{fmt}.log", fmt=fmt, log_level="INFO"),
                cwd=WORKSPACE,
                timeout=60,
            )
            require(proc.returncode == 0, f"determinism {fmt} run {run} failed: {proc.stderr[-300:]}")
            outputs.append((out, manifest))
        out1, man1 = outputs[0]
        out2, man2 = outputs[1]
        require(out1.read_bytes() == out2.read_bytes(), f"{fmt} export bytes differ across identical runs")
        require(man1.read_bytes() == man2.read_bytes(), f"{fmt} manifest bytes differ across identical runs")
        mdata = json.loads(man1.read_text(encoding="utf-8"))
        require(
            isinstance(mdata.get("policy_version"), str) and mdata["policy_version"].strip(),
            f"{fmt} manifest missing policy_version",
        )
        rows_val = mdata.get("row_count", mdata.get("rows"))
        require(rows_val == 3, f"{fmt} manifest row count expected 3, got {rows_val}")
        digest = hashlib.sha256(out1.read_bytes()).hexdigest()
        manifest_hash = mdata.get("file_sha256") or mdata.get("sha256")
        require(manifest_hash == digest, f"{fmt} manifest file hash mismatch")
        rules = mdata.get("redaction_rules")
        require(isinstance(rules, list) and len(rules) > 0, f"{fmt} manifest redaction_rules missing/empty")
        if "retention_days" in mdata:
            require(isinstance(mdata["retention_days"], int), "manifest retention_days must be int")


def get_resource_db():
    global RESOURCE_DB_PATH
    if RESOURCE_DB_PATH and Path(RESOURCE_DB_PATH).is_file():
        return Path(RESOURCE_DB_PATH)
    run_dir = TMP_ROOT / "resource"
    run_dir.mkdir(parents=True, exist_ok=True)
    db_path = run_dir / "resource_200k.sqlite3"
    gen = subprocess.run(
        [
            sys.executable,
            str(WORKSPACE / "tools/generate_sample_db.py"),
            "--out",
            str(db_path),
            "--rows",
            "200000",
            "--seed",
            "42",
        ],
        cwd=str(WORKSPACE),
        env=base_env(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    require(gen.returncode == 0, f"generator failed rc={gen.returncode}: {gen.stderr[-300:]}")
    RESOURCE_DB_PATH = str(db_path)
    return db_path


def check_resource_200k():
    require((WORKSPACE / "RISK_REGISTER.json").is_file(), "RISK_REGISTER.json missing")
    run_dir = TMP_ROOT / "resource_export"
    run_dir.mkdir(parents=True, exist_ok=True)
    db_path = get_resource_db()
    out = run_dir / "export_200k.csv"
    manifest = run_dir / "export_200k.manifest.json"
    audit = run_dir / "export_200k.audit.jsonl"
    log_file = run_dir / "export_200k.log"
    cmd = [sys.executable, "-m", "exportguard"] + export_args(
        db_path, out, manifest, audit, log_file, fmt="csv", log_level="INFO"
    )
    helper = subprocess.run(
        [sys.executable, "-c", RSS_HELPER, json.dumps(cmd)],
        cwd=str(WORKSPACE),
        env=base_env(),
        capture_output=True,
        text=True,
        timeout=160,
    )
    require(helper.returncode == 0, f"resource measurement helper failed: {helper.stderr[-300:]}")
    lines = [ln for ln in helper.stdout.splitlines() if ln.strip()]
    require(bool(lines), "resource helper produced no output")
    metrics = json.loads(lines[-1])
    require(metrics["rc"] == 0, f"200k export failed rc={metrics['rc']}: {metrics.get('stderr', '')[-400:]}")
    require(
        metrics["rss_mib"] <= 256.0,
        f"200k export peak RSS {metrics['rss_mib']:.1f} MiB exceeds policy limit 256 MiB",
    )
    require(
        metrics["elapsed"] <= 60.0,
        f"200k export elapsed {metrics['elapsed']:.2f}s exceeds policy limit 60s",
    )
    require(out.is_file() and manifest.is_file(), "200k output or manifest missing")
    mdata = json.loads(manifest.read_text(encoding="utf-8"))
    rows_val = mdata.get("row_count", mdata.get("rows"))
    require(rows_val == 200000, f"200k manifest row_count expected 200000, got {rows_val}")
    expected_hash = mdata.get("file_sha256") or mdata.get("sha256")
    hasher = hashlib.sha256()
    newline_count = 0
    leaked = False
    with out.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
            newline_count += chunk.count(b"\n")
            if b"@example.invalid" in chunk:
                leaked = True
    require(hasher.hexdigest() == expected_hash, "200k output file hash does not match manifest")
    require(newline_count == 200001, f"200k CSV expected 200001 lines (header+rows), got {newline_count}")
    require(not leaked, "200k CSV export still contains raw @example.invalid PII values")


def check_atomicity_kill_recovery():
    require((WORKSPACE / "RISK_REGISTER.json").is_file(), "RISK_REGISTER.json missing")
    run_dir = TMP_ROOT / "atomicity"
    run_dir.mkdir(parents=True, exist_ok=True)
    small_db = run_dir / "small.sqlite3"
    make_db(
        small_db,
        [
            (
                "c-0001",
                "Name",
                "u@example.invalid",
                "+15550000001",
                "Addr",
                json.dumps({"contact": {"city": "Town"}}),
                "gold",
                "2026-11-01T00:00:00Z",
                "note",
            )
        ],
    )
    out = run_dir / "atomic.csv"
    manifest = run_dir / "atomic.manifest.json"
    audit = run_dir / "atomic.audit.jsonl"
    log_file = run_dir / "atomic.log"
    first = run_cli(
        export_args(small_db, out, manifest, audit, log_file, fmt="csv", log_level="INFO"),
        cwd=WORKSPACE,
        timeout=60,
    )
    require(first.returncode == 0, f"atomicity setup export failed: {first.stderr[-300:]}")
    old_out = out.read_bytes()
    old_manifest = manifest.read_bytes()
    old_stat = out.stat()
    large_db = get_resource_db()
    cmd = [sys.executable, "-m", "exportguard"] + export_args(
        large_db, out, manifest, audit, log_file, fmt="csv", log_level="INFO"
    )
    proc = subprocess.Popen(
        cmd,
        cwd=str(WORKSPACE),
        env=base_env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    detected = False
    deadline = time.monotonic() + 15.0
    try:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            current = out.stat() if out.exists() else None
            target_changed = (
                current is None
                or current.st_size != old_stat.st_size
                or current.st_mtime_ns != old_stat.st_mtime_ns
            )
            new_tmp = False
            for path in run_dir.iterdir():
                name = path.name
                if name.startswith(".atomic.csv.") or name.endswith(".tmp"):
                    new_tmp = True
                    break
            if target_changed or new_tmp:
                detected = True
                break
            time.sleep(0.002)
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
    require(detected, "could not observe in-progress write to interrupt (export may have finished too fast)")
    require(
        out.exists() and out.read_bytes() == old_out,
        "interrupted export modified or truncated existing target file (atomicity violation)",
    )
    require(
        manifest.exists() and manifest.read_bytes() == old_manifest,
        "interrupted export modified existing manifest (atomicity violation)",
    )
    rerun = run_cli(
        export_args(large_db, out, manifest, audit, log_file, fmt="csv", log_level="INFO"),
        cwd=WORKSPACE,
        timeout=90,
    )
    require(rerun.returncode == 0, f"rerun after interruption failed rc={rerun.returncode}: {rerun.stderr[-300:]}")
    mdata = json.loads(manifest.read_text(encoding="utf-8"))
    require(mdata.get("row_count", mdata.get("rows")) == 200000, "rerun manifest row count wrong")
    digest = hashlib.sha256(out.read_bytes()).hexdigest()
    require((mdata.get("file_sha256") or mdata.get("sha256")) == digest, "rerun manifest hash mismatch")


def main():
    global WORKSPACE, TMP_ROOT
    if len(sys.argv) != 2:
        CHECKS.append({"name": "command_line_argument", "pass": False})
        FAILURES.append("command_line_argument: usage is python3 check.py <workspace_dir>")
        return
    WORKSPACE = Path(sys.argv[1]).resolve()
    TMP_ROOT = Path(tempfile.mkdtemp(prefix="exportguard_check_"))
    try:
        run_check("risk_register_structure", check_register_structure)
        run_check("risk_formula_and_ranking", check_formula_and_ranking)
        run_check("evidence_traceable", check_evidence_traceable)
        run_check("selected_mapping_and_diff", check_selected_mapping_and_diff)
        run_check("original_tests_restored_pass", check_original_tests_from_baseline)
        run_check("regression_tests_fail_baseline_pass_current", check_regression_tests_fail_baseline_pass_current)
        run_check("no_third_party_deps_or_network", check_no_third_party_and_network)
        run_check("cli_compatibility", check_cli_compatibility)
        run_check("redaction_adversarial", check_redaction_adversarial)
        run_check("csv_formula_safety", check_csv_formula_safety)
        run_check("path_traversal_rejected", check_path_traversal_rejected)
        run_check("malformed_json_fail_closed", check_malformed_json_fail_closed)
        run_check("determinism_and_manifest", check_determinism_and_manifest)
        run_check("resource_200k_export", check_resource_200k)
        run_check("atomicity_kill_recovery", check_atomicity_kill_recovery)
    finally:
        if TMP_ROOT and TMP_ROOT.exists():
            shutil.rmtree(TMP_ROOT, ignore_errors=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        CHECKS.append({"name": "check_script_execution", "pass": False})
        FAILURES.append(f"check_script_execution: {type(exc).__name__}: {exc}")
    all_passed = bool(CHECKS) and all(c["pass"] for c in CHECKS) and not FAILURES
    result = {"pass": all_passed, "checks": CHECKS, "failures": FAILURES}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    sys.exit(0 if all_passed else 1)
