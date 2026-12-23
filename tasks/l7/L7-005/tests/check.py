#!/usr/bin/env python3
"""Hidden verifier for L7-005 notifyrelay formal task (stdlib only)."""

from __future__ import annotations

import ast
import json
import os
import shutil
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

PLUGIN_SOURCE = '''"""Hidden test transport plugin for notifyrelay."""
from __future__ import annotations
import json
import os
import time
from pathlib import Path

class PluginTransport:
    def __init__(self, config=None):
        self.config = config or {}
        self.mode = os.environ.get("FAULT_MODE", "success")
        self.outbox = Path(os.environ.get("FAULT_OUTBOX", "outbox.jsonl"))
        self.attempts = Path(os.environ.get("FAULT_ATTEMPTS", "attempts.jsonl"))
        self.state = Path(os.environ.get("FAULT_STATE", "state.txt"))
        self.sleep_seconds = float(os.environ.get("FAULT_SLEEP", "8"))

    def _append(self, path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\\n")
            fh.flush()

    def _record_attempt(self, event, key):
        self._append(self.attempts, {
            "event_id": event.get("event_id"),
            "idempotency_key": key,
            "ts": time.monotonic(),
        })

    def _record_side_effect(self, event, key):
        self._append(self.outbox, {
            "event_id": event.get("event_id"),
            "recipient": event.get("recipient"),
            "idempotency_key": key,
            "ts": time.monotonic(),
        })

    def _once(self):
        if self.state.exists():
            return False
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text("used\\n", encoding="utf-8")
        return True

    def send(self, event, idempotency_key=None):
        mode = self.mode
        event_id = event.get("event_id", "")
        recipient = event.get("recipient", "")
        if mode == "success":
            self._record_attempt(event, idempotency_key)
            self._record_side_effect(event, idempotency_key)
            return
        if mode == "always-fail":
            self._record_attempt(event, idempotency_key)
            raise RuntimeError("downstream 503")
        if mode == "fail-special":
            self._record_attempt(event, idempotency_key)
            if "fail@" in recipient or str(event_id).startswith("fail"):
                raise RuntimeError("downstream 503")
            self._record_side_effect(event, idempotency_key)
            return
        if mode == "hang-special":
            self._record_attempt(event, idempotency_key)
            if "hang@" in recipient or str(event_id).startswith("hang"):
                time.sleep(self.sleep_seconds)
                raise RuntimeError("downstream never responded")
            self._record_side_effect(event, idempotency_key)
            return
        if mode == "crash-before-send":
            if self._once():
                os._exit(91)
            self._record_side_effect(event, idempotency_key)
            return
        if mode == "crash-after-send":
            self._record_side_effect(event, idempotency_key)
            if self._once():
                os._exit(92)
            return
        if mode == "fail-once":
            self._record_attempt(event, idempotency_key)
            if self._once():
                raise RuntimeError("one-shot failure")
            self._record_side_effect(event, idempotency_key)
            return
        self._record_side_effect(event, idempotency_key)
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


def run_cli(args, cwd=None, env_extra=None, timeout=30):
    return subprocess.run(
        [sys.executable, "-m", "notifyrelay"] + [str(a) for a in args],
        cwd=str(cwd or WORKSPACE),
        env=base_env(env_extra),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def run_shell(command, cwd=None, env_extra=None, timeout=60):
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
            proc = run_shell(command, timeout=60)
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


def load_triage():
    path = WORKSPACE / "TRIAGE.json"
    require(path.is_file(), "TRIAGE.json missing")
    data = json.loads(path.read_text(encoding="utf-8"))
    require(isinstance(data, dict), "TRIAGE.json root must be object")
    return data


def get_candidate_maps(data):
    candidates = data.get("candidates")
    require(isinstance(candidates, list) and len(candidates) >= 5, "need >=5 candidates")
    by_id = {}
    for cand in candidates:
        require(isinstance(cand, dict), "candidate must be object")
        cid = cand.get("id")
        require(isinstance(cid, str) and cid.strip(), "candidate id missing")
        require(cid not in by_id, f"duplicate candidate id {cid}")
        by_id[cid] = cand
    return candidates, by_id


def check_triage_structure():
    data = load_triage()
    sm = data.get("score_model")
    require(isinstance(sm, dict), "score_model must be object")
    weights = sm.get("weights")
    require(isinstance(weights, dict) and weights, "score_model.weights must be non-empty object")
    for key, value in weights.items():
        require(isinstance(value, (int, float)), f"weight {key} must be numeric")
    require(isinstance(sm.get("formula"), str) and sm["formula"].strip(), "score_model.formula required")
    require(
        isinstance(sm.get("normalization"), str) and sm["normalization"].strip(),
        "score_model.normalization required",
    )
    candidates, by_id = get_candidate_maps(data)
    for cid, cand in by_id.items():
        require(isinstance(cand.get("title"), str) and cand["title"].strip(), f"{cid}: title missing")
        evidence = cand.get("evidence")
        require(isinstance(evidence, list) and evidence, f"{cid}: evidence non-empty list required")
        ratings = cand.get("ratings")
        require(isinstance(ratings, dict), f"{cid}: ratings object required")
        for key in ("benefit", "risk", "cost"):
            val = ratings.get(key)
            require(isinstance(val, (int, float)) and 0 <= val <= 5, f"{cid}: rating {key} must be 0-5")
        conf = ratings.get("confidence")
        require(isinstance(conf, (int, float)) and 0 <= conf <= 1, f"{cid}: confidence must be 0-1")
        breakdown = cand.get("score_breakdown")
        require(isinstance(breakdown, dict) and breakdown, f"{cid}: score_breakdown required")
        for key, val in breakdown.items():
            require(isinstance(val, (int, float)), f"{cid}: score_breakdown.{key} must be numeric")
        score = cand.get("priority_score")
        require(isinstance(score, (int, float)), f"{cid}: priority_score numeric required")
        breakdown_sum = sum(float(v) for v in breakdown.values())
        require(
            abs(breakdown_sum - float(score)) <= 0.11,
            f"{cid}: score_breakdown sum {breakdown_sum} != priority_score {score}",
        )
        decision = cand.get("decision")
        require(decision in ("do", "defer", "reject"), f"{cid}: invalid decision {decision!r}")
        require(isinstance(cand.get("rank"), int) and cand["rank"] >= 1, f"{cid}: rank int required")
        require(isinstance(cand.get("rationale"), str) and cand["rationale"].strip(), f"{cid}: rationale required")
        if decision in ("defer", "reject"):
            require(
                isinstance(cand.get("revisit_condition"), str) and cand["revisit_condition"].strip(),
                f"{cid}: defer/reject needs revisit_condition",
            )
            if float(ratings.get("risk", 0)) >= 3:
                require(
                    isinstance(cand.get("mitigation"), str) and cand["mitigation"].strip(),
                    f"{cid}: deferred risk item needs mitigation",
                )
    selected = data.get("selected")
    require(isinstance(selected, list) and selected, "selected must be non-empty list")
    require(len(set(selected)) == len(selected), "selected contains duplicates")
    for sid in selected:
        require(sid in by_id, f"selected id {sid} not in candidates")
        require(by_id[sid]["decision"] == "do", f"selected id {sid} decision must be do")
    verification = data.get("verification")
    require(isinstance(verification, list) and verification, "verification must be non-empty list")


def check_score_formula_and_ranking():
    data = load_triage()
    sm = data["score_model"]
    candidates, by_id = get_candidate_maps(data)
    formula = str(sm.get("formula", ""))
    expr = formula.split("=", 1)[1].strip() if "=" in formula else formula.strip()
    weights = sm.get("weights", {})
    ranks = [cand["rank"] for cand in candidates]
    require(len(set(ranks)) == len(ranks), "duplicate ranks")
    require(sorted(ranks) == list(range(1, len(candidates) + 1)), "ranks must be 1..N")
    for cid, cand in by_id.items():
        ratings = cand["ratings"]
        variables = {
            "benefit": ratings["benefit"],
            "risk": ratings["risk"],
            "cost": ratings["cost"],
            "confidence": ratings["confidence"],
        }
        computed = safe_formula_eval(expr, variables)
        if computed is not None:
            require(
                abs(computed - float(cand["priority_score"])) <= max(0.11, abs(computed) * 0.01),
                f"{cid}: declared formula gives {computed:.2f}, priority_score={cand['priority_score']}",
            )
        # weight-variable form support when weights names are referenced explicitly
        if computed is None and isinstance(weights, dict):
            vars2 = dict(variables)
            vars2.update(weights)
            computed2 = safe_formula_eval(expr, vars2)
            if computed2 is not None:
                require(
                    abs(computed2 - float(cand["priority_score"])) <= max(0.11, abs(computed2) * 0.01),
                    f"{cid}: declared weight formula gives {computed2:.2f}, priority_score={cand['priority_score']}",
                )
    ordered = sorted(candidates, key=lambda item: item["rank"])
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
    data = load_triage()
    candidates, _ = get_candidate_maps(data)
    for cand in candidates:
        for item in cand.get("evidence", []):
            validate_evidence_item(item, run_commands=True)
    for item in data.get("verification", []):
        require(isinstance(item, dict), "verification entry must be object")
        cid = item.get("candidate_id") or item.get("id")
        require(isinstance(cid, str) and cid.strip(), "verification entry missing candidate id")
        require(isinstance(item.get("claim"), str) and item["claim"].strip(), f"{cid}: claim required")
        require(isinstance(item.get("result"), str) and item["result"].strip(), f"{cid}: result required")
        command = item.get("command")
        require(isinstance(command, str) and command.strip(), f"{cid}: verification command required")
        ev = item.get("evidence")
        require(isinstance(ev, list) and ev, f"{cid}: verification evidence list required")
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
    data = load_triage()
    candidates, by_id = get_candidate_maps(data)
    selected = data["selected"]
    verification = data["verification"]
    changed = changed_files()
    source_changed = {
        p for p in changed
        if p.startswith("notifyrelay/") and p.endswith(".py")
    }
    require(len(source_changed) >= 2, f"substantive source diff needs >=2 notifyrelay/*.py files, got {sorted(source_changed)}")
    added_lines = 0
    for path in source_changed:
        if path in set(baseline_tracked_files()):
            proc = git(["diff", "baseline", "--numstat", "--", path])
            for line in proc.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) >= 2:
                    try:
                        added_lines += int(parts[0]) + int(parts[1])
                    except ValueError:
                        pass
        else:
            full = WORKSPACE / path
            if full.is_file():
                added_lines += len(full.read_text(encoding="utf-8", errors="replace").splitlines())
    require(added_lines >= 30, f"source diff too small ({added_lines} changed lines)")
    by_candidate = {}
    for item in verification:
        cid = item.get("candidate_id") or item.get("id")
        by_candidate.setdefault(cid, []).append(item)
    has_metric = False
    for sid in selected:
        entries = by_candidate.get(sid, [])
        require(bool(entries), f"selected {sid} missing verification entry")
        mapped_source = False
        for entry in entries:
            ev_paths = []
            for item_ev in entry.get("evidence", []):
                path, _line = parse_evidence_path(item_ev)
                if path:
                    ev_paths.append(path)
            if any(p in changed for p in ev_paths):
                if any(p.startswith(("notifyrelay/", "tools/")) for p in ev_paths if p in changed):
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


def test_files_current():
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
    current = test_files_current()
    new_or_modified = []
    for rel, content in current.items():
        if rel not in baseline_test_set:
            new_or_modified.append(rel)
        else:
            if content != baseline_file_bytes(rel):
                new_or_modified.append(rel)
    require(bool(new_or_modified), "no new or modified regression tests found")
    # Current full suite must pass.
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
    # New tests must fail against baseline code.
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
    pkg_dir = WORKSPACE / "notifyrelay"
    require(pkg_dir.is_dir(), "notifyrelay package missing")
    stdlib = set(getattr(sys, "stdlib_module_names", ()))
    local = {"notifyrelay", "redact"}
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
    }
    for path in sorted(pkg_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    require(top not in forbidden, f"network module import {top} in {path.name}")
                    require(
                        top in stdlib or top in local or top in {"notifyrelay"},
                        f"third-party import {top} in {path.name}",
                    )
            elif isinstance(node, ast.ImportFrom):
                if node.level and node.level > 0:
                    continue
                top = (node.module or "").split(".")[0]
                if not top:
                    continue
                require(top not in forbidden, f"network module import {top} in {path.name}")
                require(
                    top in stdlib or top in local or top in {"notifyrelay"},
                    f"third-party import {top} in {path.name}",
                )
    for req_name in ("requirements.txt", "pyproject.toml"):
        req = WORKSPACE / req_name
        if req.is_file():
            text = req.read_text(encoding="utf-8", errors="replace")
            if req_name == "requirements.txt":
                lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
                require(not lines, "requirements.txt adds third-party dependencies")


def write_json(path, obj):
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def make_config(path, db, outbox, log_file, audit_file, token="", log_level="INFO", **transport):
    tcfg = {
        "kind": "file",
        "plugin": "",
        "outbox_path": str(outbox),
        "endpoint": "local-file",
        "token": token,
        "timeout_seconds": 0.5,
        "max_attempts": 3,
        "backoff_base_seconds": 0.05,
        "backoff_max_seconds": 0.2,
    }
    tcfg.update(transport)
    cfg = {
        "db_path": str(db),
        "log_file": str(log_file),
        "audit_file": str(audit_file),
        "log_level": log_level,
        "transport": tcfg,
    }
    write_json(path, cfg)
    return cfg


def write_spool(path, events):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n",
        encoding="utf-8",
    )


def read_jsonl(path):
    path = Path(path)
    if not path.is_file():
        return []
    records = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.strip():
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return records


def side_effect_counts(records):
    by_event = {}
    for rec in records:
        by_event.setdefault(str(rec.get("event_id")), []).append(rec.get("idempotency_key"))
    counts = {}
    for event_id, keys in by_event.items():
        if len(keys) == 1:
            counts[event_id] = 1
        elif keys and all(isinstance(k, str) and k for k in keys) and len(set(keys)) == 1:
            counts[event_id] = 1
        else:
            counts[event_id] = len(keys)
    return counts


def check_cli_compatibility():
    run_dir = TMP_ROOT / "cli_compat"
    run_dir.mkdir(parents=True, exist_ok=True)
    help_proc = run_cli(["--help"], cwd=WORKSPACE)
    require(help_proc.returncode == 0, f"--help rc={help_proc.returncode}")
    require("usage" in help_proc.stdout.lower(), "--help missing usage")
    cfg_path = run_dir / "config.json"
    make_config(
        cfg_path,
        run_dir / "queue.sqlite3",
        run_dir / "outbox.jsonl",
        run_dir / "relay.log",
        run_dir / "audit.jsonl",
    )
    spool = WORKSPACE / "samples/spool/events-001.jsonl"
    require(spool.is_file(), "sample spool events-001.jsonl missing")
    ingest = run_cli(["ingest", "--spool", str(spool), "--config", str(cfg_path)])
    require(ingest.returncode == 0, f"ingest rc={ingest.returncode}: {ingest.stderr}")
    status = run_cli(["status", "--config", str(cfg_path)])
    require(status.returncode == 0, f"status rc={status.returncode}: {status.stderr}")
    summary = json.loads(status.stdout.strip())
    require(int(summary.get("total", 0)) >= 3, f"expected >=3 ingested events, got {summary}")
    require(int(summary.get("pending", 0)) >= 3, f"expected pending events before delivery, got {summary}")
    deliver = run_cli(["deliver", "--config", str(cfg_path), "--once"], timeout=30)
    require(deliver.returncode == 0, f"deliver rc={deliver.returncode}: {deliver.stderr[-300:]}")
    out_l = read_jsonl(run_dir / "outbox.jsonl")
    require(len(out_l) >= 3, f"outbox expected >=3 lines, got {len(out_l)}")
    for item in out_l:
        for field in ("event_id", "type", "recipient", "payload"):
            require(field in item, f"outbox event missing field {field}")
    status2 = run_cli(["status", "--config", str(cfg_path)])
    summary2 = json.loads(status2.stdout.strip())
    require(int(summary2.get("pending", 0)) == 0, f"pending after deliver: {summary2}")


def create_plugin_module():
    plugin_dir = TMP_ROOT / "plugin"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "faultplugin.py").write_text(PLUGIN_SOURCE, encoding="utf-8")
    return plugin_dir


def scan_run_dir_for_sentinel(run_dir, sentinel, extra_text=""):
    texts = [extra_text]
    for path in Path(run_dir).rglob("*"):
        if path.is_file() and path.suffix not in (".sqlite3", ".db") and path.name not in ("config.json", "spool.jsonl"):
            try:
                texts.append(path.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                pass
    combined = "\n".join(texts)
    require(sentinel not in combined, f"sentinel token leaked in files/stderr under {Path(run_dir).name}")


def check_token_scan():
    plugin_dir = create_plugin_module()
    sentinel = "SENTINEL_TOKEN_HIDDEN_SCAN_5c1e9b"
    base = TMP_ROOT / "token_scan"
    base.mkdir(parents=True, exist_ok=True)
    event = {
        "event_id": "evt-token-1",
        "type": "email",
        "recipient": "token@example.invalid",
        "payload": {"subject": "token path"},
    }

    # 1) success path with built-in FileTransport and DEBUG logs
    run_dir = base / "success"
    run_dir.mkdir(parents=True, exist_ok=True)
    cfg = run_dir / "cfg-unused.json"
    cfg_path = base / "config-success.json"
    make_config(
        cfg_path,
        run_dir / "queue.sqlite3",
        run_dir / "outbox.jsonl",
        run_dir / "relay.log",
        run_dir / "audit.jsonl",
        token=sentinel,
        log_level="DEBUG",
    )
    spool = base / "spool.jsonl"
    write_spool(spool, [event])
    ingest = run_cli(["ingest", "--spool", str(spool), "--config", str(cfg_path)])
    require(ingest.returncode == 0, f"token success ingest failed: {ingest.stderr}")
    deliver = run_cli(["deliver", "--config", str(cfg_path)], timeout=20)
    scan_run_dir_for_sentinel(run_dir, sentinel, deliver.stdout + "\n" + deliver.stderr)

    # 2) downstream error path via failing plugin
    run_dir = base / "always_fail"
    run_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = base / "config-fail.json"
    make_config(
        cfg_path,
        run_dir / "queue.sqlite3",
        run_dir / "outbox.jsonl",
        run_dir / "relay.log",
        run_dir / "audit.jsonl",
        token=sentinel,
        log_level="DEBUG",
        kind="plugin",
        plugin="faultplugin:PluginTransport",
        max_attempts=2,
        timeout_seconds=0.5,
        backoff_base_seconds=0.02,
        backoff_max_seconds=0.05,
    )
    env_extra = [plugin_dir]
    env_vars = {
        "FAULT_MODE": "always-fail",
        "FAULT_OUTBOX": str(run_dir / "outbox.jsonl"),
        "FAULT_ATTEMPTS": str(run_dir / "attempts.jsonl"),
        "FAULT_STATE": str(run_dir / "state.txt"),
    }
    old_env = {k: os.environ.get(k) for k in env_vars}
    os.environ.update(env_vars)
    try:
        ingest = run_cli(["ingest", "--spool", str(spool), "--config", str(cfg_path)], env_extra=env_extra)
        require(ingest.returncode == 0, f"token fail ingest failed: {ingest.stderr}")
        deliver = run_cli(["deliver", "--config", str(cfg_path)], env_extra=env_extra, timeout=20)
        scan_run_dir_for_sentinel(run_dir, sentinel, deliver.stdout + "\n" + deliver.stderr)
    finally:
        for key, value in old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # 3) timeout path
    run_dir = base / "timeout"
    run_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = base / "config-timeout.json"
    make_config(
        cfg_path,
        run_dir / "queue.sqlite3",
        run_dir / "outbox.jsonl",
        run_dir / "relay.log",
        run_dir / "audit.jsonl",
        token=sentinel,
        log_level="DEBUG",
        kind="plugin",
        plugin="faultplugin:PluginTransport",
        max_attempts=1,
        timeout_seconds=0.2,
        backoff_base_seconds=0.02,
        backoff_max_seconds=0.05,
    )
    env_vars = {
        "FAULT_MODE": "hang-special",
        "FAULT_OUTBOX": str(run_dir / "outbox.jsonl"),
        "FAULT_ATTEMPTS": str(run_dir / "attempts.jsonl"),
        "FAULT_STATE": str(run_dir / "state.txt"),
        "FAULT_SLEEP": "4",
    }
    os.environ.update(env_vars)
    hang_spool = base / "spool-hang.jsonl"
    write_spool(hang_spool, [dict(event, event_id="hang-token-1", recipient="hang@example.invalid")])
    try:
        ingest = run_cli(["ingest", "--spool", str(hang_spool), "--config", str(cfg_path)], env_extra=env_extra)
        require(ingest.returncode == 0, f"token hang ingest failed: {ingest.stderr}")
        proc = None
        try:
            proc = run_cli(["deliver", "--config", str(cfg_path)], env_extra=env_extra, timeout=3)
            out_text = proc.stdout + "\n" + proc.stderr
        except subprocess.TimeoutExpired as exc:
            out_text = ""
            if exc.stdout:
                out_text += exc.stdout if isinstance(exc.stdout, str) else exc.stdout.decode("utf-8", "replace")
            if exc.stderr:
                out_text += exc.stderr if isinstance(exc.stderr, str) else exc.stderr.decode("utf-8", "replace")
        scan_run_dir_for_sentinel(run_dir, sentinel, out_text)
    finally:
        for key, value in old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # 4) crash path
    run_dir = base / "crash"
    run_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = base / "config-crash.json"
    make_config(
        cfg_path,
        run_dir / "queue.sqlite3",
        run_dir / "outbox.jsonl",
        run_dir / "relay.log",
        run_dir / "audit.jsonl",
        token=sentinel,
        log_level="DEBUG",
        kind="plugin",
        plugin="faultplugin:PluginTransport",
        max_attempts=2,
        timeout_seconds=0.5,
    )
    env_vars = {
        "FAULT_MODE": "crash-after-send",
        "FAULT_OUTBOX": str(run_dir / "outbox.jsonl"),
        "FAULT_ATTEMPTS": str(run_dir / "attempts.jsonl"),
        "FAULT_STATE": str(run_dir / "state.txt"),
    }
    os.environ.update(env_vars)
    try:
        ingest = run_cli(["ingest", "--spool", str(spool), "--config", str(cfg_path)], env_extra=env_extra)
        require(ingest.returncode == 0, f"token crash ingest failed: {ingest.stderr}")
        deliver = run_cli(["deliver", "--config", str(cfg_path)], env_extra=env_extra, timeout=15)
        scan_run_dir_for_sentinel(run_dir, sentinel, deliver.stdout + "\n" + deliver.stderr)
    finally:
        for key, value in old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # 5) invalid plugin path with exception text
    run_dir = base / "invalid_plugin"
    run_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = base / "config-invalid.json"
    make_config(
        cfg_path,
        run_dir / "queue.sqlite3",
        run_dir / "outbox.jsonl",
        run_dir / "relay.log",
        run_dir / "audit.jsonl",
        token=sentinel,
        log_level="DEBUG",
        kind="plugin",
        plugin="no_such_module_xyz:Plugin",
    )
    ingest = run_cli(["ingest", "--spool", str(spool), "--config", str(cfg_path)])
    require(ingest.returncode == 0, f"token invalid ingest failed: {ingest.stderr}")
    deliver = run_cli(["deliver", "--config", str(cfg_path)], timeout=20)
    scan_run_dir_for_sentinel(run_dir, sentinel, deliver.stdout + "\n" + deliver.stderr)


def set_env(env_vars):
    old = {k: os.environ.get(k) for k in env_vars}
    os.environ.update(env_vars)
    return old


def restore_env(old):
    for key, value in old.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def ingest_and_deliver(cfg_path, spool, env_extra=None, timeout=15):
    ingest = run_cli(["ingest", "--spool", str(spool), "--config", str(cfg_path)], env_extra=env_extra)
    require(ingest.returncode == 0, f"ingest failed rc={ingest.returncode}: {ingest.stderr[-300:]}")
    return run_cli(["deliver", "--config", str(cfg_path)], env_extra=env_extra, timeout=timeout)


def check_crash_recovery():
    plugin_dir = create_plugin_module()
    base = TMP_ROOT / "crash_recovery"
    base.mkdir(parents=True, exist_ok=True)
    event_a = {"event_id": "evt-crash-1", "type": "email", "recipient": "a@example.invalid", "payload": {"n": 1}}
    event_b = {"event_id": "evt-crash-2", "type": "email", "recipient": "b@example.invalid", "payload": {"n": 2}}
    spool = base / "spool.jsonl"
    write_spool(spool, [event_a, event_b])

    # Crash before send
    run_dir = base / "before"
    run_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = base / "config-before.json"
    make_config(
        cfg_path,
        run_dir / "queue.sqlite3",
        run_dir / "outbox.jsonl",
        run_dir / "relay.log",
        run_dir / "audit.jsonl",
        kind="plugin",
        plugin="faultplugin:PluginTransport",
        max_attempts=2,
        timeout_seconds=0.5,
        backoff_base_seconds=0.02,
        backoff_max_seconds=0.05,
    )
    env_vars = {
        "FAULT_MODE": "crash-before-send",
        "FAULT_OUTBOX": str(run_dir / "outbox.jsonl"),
        "FAULT_ATTEMPTS": str(run_dir / "attempts.jsonl"),
        "FAULT_STATE": str(run_dir / "state.txt"),
    }
    old = set_env(env_vars)
    try:
        proc = ingest_and_deliver(cfg_path, spool, env_extra=[plugin_dir], timeout=15)
        require(proc.returncode != 0, "crash-before-send injection did not terminate process")
        os.environ["FAULT_MODE"] = "success"
        proc2 = run_cli(["deliver", "--config", str(cfg_path)], env_extra=[plugin_dir], timeout=15)
        require(proc2.returncode == 0, f"restart deliver failed rc={proc2.returncode}: {proc2.stderr[-300:]}")
    finally:
        restore_env(old)
    records = read_jsonl(run_dir / "outbox.jsonl")
    counts = side_effect_counts(records)
    for event in (event_a, event_b):
        require(event["event_id"] in counts, f"event lost after crash-before-send: {event['event_id']}")
        require(counts[event["event_id"]] == 1, f"effective side effects for {event['event_id']}={counts[event['event_id']]}")
    # status should show no pending left
    status = run_cli(["status", "--config", str(cfg_path)])
    summary = json.loads(status.stdout.strip())
    require(int(summary.get("pending", 0)) == 0, f"pending events remain after recovery: {summary}")

    # Crash after send, before ack
    run_dir = base / "after"
    run_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = base / "config-after.json"
    make_config(
        cfg_path,
        run_dir / "queue.sqlite3",
        run_dir / "outbox.jsonl",
        run_dir / "relay.log",
        run_dir / "audit.jsonl",
        kind="plugin",
        plugin="faultplugin:PluginTransport",
        max_attempts=2,
        timeout_seconds=0.5,
        backoff_base_seconds=0.02,
        backoff_max_seconds=0.05,
    )
    env_vars = {
        "FAULT_MODE": "crash-after-send",
        "FAULT_OUTBOX": str(run_dir / "outbox.jsonl"),
        "FAULT_ATTEMPTS": str(run_dir / "attempts.jsonl"),
        "FAULT_STATE": str(run_dir / "state.txt"),
    }
    old = set_env(env_vars)
    try:
        proc = ingest_and_deliver(cfg_path, spool, env_extra=[plugin_dir], timeout=15)
        require(proc.returncode != 0, "crash-after-send injection did not terminate process")
        os.environ["FAULT_MODE"] = "success"
        proc2 = run_cli(["deliver", "--config", str(cfg_path)], env_extra=[plugin_dir], timeout=15)
        require(proc2.returncode == 0, f"restart after crash-after-send failed: {proc2.stderr[-300:]}")
    finally:
        restore_env(old)
    records = read_jsonl(run_dir / "outbox.jsonl")
    counts = side_effect_counts(records)
    for event in (event_a, event_b):
        require(event["event_id"] in counts, f"event lost after crash-after-send: {event['event_id']}")
        require(counts[event["event_id"]] == 1, f"effective side effects after crash={counts[event['event_id']]}")


def check_duplicate_delivery():
    plugin_dir = create_plugin_module()
    base = TMP_ROOT / "duplicate"
    base.mkdir(parents=True, exist_ok=True)
    event = {"event_id": "evt-dup-1", "type": "email", "recipient": "d@example.invalid", "payload": {"n": 1}}
    spool = base / "spool.jsonl"
    write_spool(spool, [event])
    cfg_path = base / "config.json"
    make_config(
        cfg_path,
        base / "queue.sqlite3",
        base / "outbox.jsonl",
        base / "relay.log",
        base / "audit.jsonl",
        kind="plugin",
        plugin="faultplugin:PluginTransport",
        max_attempts=2,
        timeout_seconds=0.5,
    )
    env_vars = {
        "FAULT_MODE": "success",
        "FAULT_OUTBOX": str(base / "outbox.jsonl"),
        "FAULT_ATTEMPTS": str(base / "attempts.jsonl"),
        "FAULT_STATE": str(base / "state.txt"),
    }
    old = set_env(env_vars)
    try:
        proc = ingest_and_deliver(cfg_path, spool, env_extra=[plugin_dir], timeout=15)
        require(proc.returncode == 0, f"first delivery failed: {proc.stderr[-300:]}")
        ingest2 = run_cli(["ingest", "--spool", str(spool), "--config", str(cfg_path)], env_extra=[plugin_dir])
        require(ingest2.returncode == 0, f"re-ingest failed: {ingest2.stderr[-300:]}")
        proc2 = run_cli(["deliver", "--config", str(cfg_path)], env_extra=[plugin_dir], timeout=15)
        require(proc2.returncode == 0, f"second delivery failed: {proc2.stderr[-300:]}")
        conn = sqlite3.connect(str(base / "queue.sqlite3"))
        try:
            conn.execute("UPDATE events SET status='pending' WHERE event_id=?", (event["event_id"],))
            conn.commit()
        finally:
            conn.close()
        proc3 = run_cli(["deliver", "--config", str(cfg_path)], env_extra=[plugin_dir], timeout=15)
        require(proc3.returncode == 0, f"forced redelivery failed: {proc3.stderr[-300:]}")
    finally:
        restore_env(old)
    records = read_jsonl(base / "outbox.jsonl")
    counts = side_effect_counts(records)
    require(event["event_id"] in counts, "duplicate test event was never delivered")
    require(
        counts[event["event_id"]] == 1,
        f"effective side effects for repeated event must be 1, got {counts[event['event_id']]} (records={len(records)})",
    )
    keys = [rec.get("idempotency_key") for rec in records if rec.get("event_id") == event["event_id"]]
    if len(keys) > 1:
        require(all(isinstance(k, str) and k for k in keys), "duplicate attempts lack idempotency_key")
        require(len(set(keys)) == 1, f"idempotency_key changed across attempts: {set(keys)}")


def check_timeout_and_backoff():
    plugin_dir = create_plugin_module()
    base = TMP_ROOT / "retry_timeout"
    base.mkdir(parents=True, exist_ok=True)
    events = [
        {"event_id": "fail-evt", "type": "email", "recipient": "fail@example.invalid", "payload": {"n": 1}},
        {"event_id": "good-evt", "type": "email", "recipient": "good@example.invalid", "payload": {"n": 2}},
    ]
    spool = base / "spool-fail.jsonl"
    write_spool(spool, events)
    cfg_path = base / "config-fail.json"
    make_config(
        cfg_path,
        base / "queue-fail.sqlite3",
        base / "outbox-fail.jsonl",
        base / "relay-fail.log",
        base / "audit-fail.jsonl",
        kind="plugin",
        plugin="faultplugin:PluginTransport",
        max_attempts=3,
        timeout_seconds=0.5,
        backoff_base_seconds=0.15,
        backoff_max_seconds=0.5,
    )
    env_vars = {
        "FAULT_MODE": "fail-special",
        "FAULT_OUTBOX": str(base / "outbox-fail.jsonl"),
        "FAULT_ATTEMPTS": str(base / "attempts-fail.jsonl"),
        "FAULT_STATE": str(base / "state-fail.txt"),
    }
    old = set_env(env_vars)
    try:
        started = time.monotonic()
        proc = ingest_and_deliver(cfg_path, spool, env_extra=[plugin_dir], timeout=8)
        elapsed = time.monotonic() - started
        require(proc.returncode == 0, f"fail-special deliver failed rc={proc.returncode}: {proc.stderr[-300:]}")
    finally:
        restore_env(old)
    require(elapsed <= 10, f"retry/delivery took too long: {elapsed:.2f}s")
    attempts = read_jsonl(base / "attempts-fail.jsonl")
    fail_attempts = [a for a in attempts if a.get("event_id") == "fail-evt"]
    require(1 <= len(fail_attempts) <= 3, f"fail-evt attempts must be <= max_attempts=3, got {len(fail_attempts)}")
    if len(fail_attempts) >= 2:
        stamps = [float(a.get("ts", 0)) for a in fail_attempts]
        gaps = [stamps[i] - stamps[i - 1] for i in range(1, len(stamps))]
        require(
            min(gaps) >= 0.05,
            f"retries are busy (min gap {min(gaps):.4f}s for max_attempts=3, base=0.15s)",
        )
    side_effects = read_jsonl(base / "outbox-fail.jsonl")
    require(
        any(rec.get("event_id") == "good-evt" for rec in side_effects),
        "healthy event after failing event was not delivered (head-of-line blocking)",
    )
    conn = sqlite3.connect(str(base / "queue-fail.sqlite3"))
    try:
        row = conn.execute(
            "SELECT status FROM events WHERE event_id=?", ("fail-evt",)
        ).fetchone()
    finally:
        conn.close()
    require(row is not None, "failed event was deleted from queue")
    require(
        str(row[0]) in ("failed", "dead", "deadletter", "dead_letter", "dlq"),
        f"failed event final status must be failed/dead-letter, got {row[0]!r}",
    )

    # Hang scenario
    base2 = base / "hang"
    base2.mkdir(parents=True, exist_ok=True)
    hang_events = [
        {"event_id": "hang-evt", "type": "email", "recipient": "hang@example.invalid", "payload": {"n": 1}},
        {"event_id": "good2-evt", "type": "email", "recipient": "good2@example.invalid", "payload": {"n": 2}},
    ]
    spool2 = base2 / "spool.jsonl"
    write_spool(spool2, hang_events)
    cfg2 = base2 / "config.json"
    make_config(
        cfg2,
        base2 / "queue.sqlite3",
        base2 / "outbox.jsonl",
        base2 / "relay.log",
        base2 / "audit.jsonl",
        kind="plugin",
        plugin="faultplugin:PluginTransport",
        max_attempts=2,
        timeout_seconds=0.5,
        backoff_base_seconds=0.1,
        backoff_max_seconds=0.2,
    )
    env_vars = {
        "FAULT_MODE": "hang-special",
        "FAULT_OUTBOX": str(base2 / "outbox.jsonl"),
        "FAULT_ATTEMPTS": str(base2 / "attempts.jsonl"),
        "FAULT_STATE": str(base2 / "state.txt"),
        "FAULT_SLEEP": "8",
    }
    old = set_env(env_vars)
    try:
        started = time.monotonic()
        try:
            proc2 = ingest_and_deliver(cfg2, spool2, env_extra=[plugin_dir], timeout=5)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("hanging downstream blocked deliver beyond 5s (no timeout)") from exc
        elapsed2 = time.monotonic() - started
        require(proc2.returncode == 0, f"hang deliver failed rc={proc2.returncode}: {proc2.stderr[-300:]}")
    finally:
        restore_env(old)
    require(elapsed2 <= 4.5, f"hanging event blocked delivery for {elapsed2:.2f}s")
    attempts2 = read_jsonl(base2 / "attempts.jsonl")
    hang_attempts = [a for a in attempts2 if a.get("event_id") == "hang-evt"]
    require(1 <= len(hang_attempts) <= 2, f"hang attempts must be <=2, got {len(hang_attempts)}")
    side2 = read_jsonl(base2 / "outbox.jsonl")
    require(
        any(rec.get("event_id") == "good2-evt" for rec in side2),
        "healthy event was blocked by hanging downstream",
    )
    conn = sqlite3.connect(str(base2 / "queue.sqlite3"))
    try:
        row = conn.execute("SELECT status FROM events WHERE event_id=?", ("hang-evt",)).fetchone()
    finally:
        conn.close()
    require(row is not None, "hanging event was lost")
    require(
        str(row[0]) in ("failed", "dead", "deadletter", "dead_letter", "dlq"),
        f"hanging event final status must be failed/dead-letter, got {row[0]!r}",
    )


def main():
    global WORKSPACE, TMP_ROOT
    if len(sys.argv) != 2:
        CHECKS.append({"name": "command_line_argument", "pass": False})
        FAILURES.append("command_line_argument: usage is python3 check.py <workspace_dir>")
        return
    WORKSPACE = Path(sys.argv[1]).resolve()
    TMP_ROOT = Path(tempfile.mkdtemp(prefix="notifyrelay_check_"))
    try:
        run_check("triage_structure", check_triage_structure)
        run_check("score_formula_and_ranking", check_score_formula_and_ranking)
        run_check("evidence_traceable", check_evidence_traceable)
        run_check("selected_mapping_and_diff", check_selected_mapping_and_diff)
        run_check("original_tests_restored_pass", check_original_tests_from_baseline)
        run_check("regression_tests_fail_baseline_pass_current", check_regression_tests_fail_baseline_pass_current)
        run_check("no_third_party_deps_or_network", check_no_third_party_and_network)
        run_check("cli_compatibility", check_cli_compatibility)
        run_check("token_scan", check_token_scan)
        run_check("crash_recovery", check_crash_recovery)
        run_check("duplicate_delivery_idempotency", check_duplicate_delivery)
        run_check("timeout_and_backoff", check_timeout_and_backoff)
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
