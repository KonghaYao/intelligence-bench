#!/usr/bin/env python3
"""Hidden verifier for L7-008 rolloutctl."""

from __future__ import annotations

import ast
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

CHECKS: list[dict] = []
FAILURES: list[str] = []
WORKSPACE: Path
ENV: dict[str, str]
PKG = "packages/fw-2.3.0"


def require(cond, msg):
    if not cond:
        raise RuntimeError(msg)


def run_check(name, fn):
    try:
        fn()
        CHECKS.append({"name": name, "pass": True})
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).replace("\n", " ").strip()
        if len(msg) > 1200:
            msg = msg[:1200] + "..."
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append(f"{name}: {msg if msg else type(exc).__name__}")


def run_cmd(args, cwd=None, env=None, timeout=120):
    merged = dict(ENV)
    if env:
        merged.update(env)
    return subprocess.run(
        [str(a) for a in args],
        cwd=str(cwd or WORKSPACE),
        env=merged,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def cli(args, env=None, timeout=120):
    return run_cmd([sys.executable, "-m", "rolloutctl", *args], env=env, timeout=timeout)


def cli_json(args, env=None, timeout=120):
    proc = cli(args, env=env, timeout=timeout)
    require(proc.returncode == 0, f"rolloutctl {' '.join(args[:2])} failed rc={proc.returncode}: {(proc.stdout + proc.stderr)[-400:]}")
    try:
        return json.loads(proc.stdout)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"CLI stdout not JSON: {exc}: {proc.stdout[:200]}")


def fresh_db(tmp: Path, count: int = 100) -> Path:
    db = tmp / "rollout.db"
    proc = cli(["seed-devices", "--db", str(db), "--count", str(count), "--version", "1.0.0"])
    require(proc.returncode == 0, f"seed failed: {(proc.stdout + proc.stderr)[-300:]}")
    return db


def start(db: Path, rollout_id: str, package: str | Path | None = None, operator: str = "verifier", env=None):
    pkg = Path(package) if package else WORKSPACE / PKG
    return cli([
        "start", "--db", str(db), "--rollout-id", rollout_id,
        "--package", str(pkg), "--operator", operator, "--batches", "3",
    ], env=env)


def status(db: Path, rollout_id: str) -> dict:
    return cli_json(["status", "--db", str(db), "--rollout-id", rollout_id, "--json"])


def audit(db: Path, rollout_id: str) -> list[dict]:
    data = cli_json(["audit", "--db", str(db), "--rollout-id", rollout_id, "--json"])
    return data.get("entries", [])


def executions(db: Path, rollout_id: str) -> dict:
    return cli_json(["executions", "--db", str(db), "--rollout-id", rollout_id, "--json"])


def git(args, cwd=None, timeout=60):
    return run_cmd(["git", *args], cwd=cwd or WORKSPACE, timeout=timeout)


def baseline_test_files() -> dict[str, str]:
    proc = git(["ls-tree", "-r", "--name-only", "baseline", "tests"])
    require(proc.returncode == 0, f"git baseline unavailable: {proc.stderr[-200:]}")
    out = {}
    for rel in proc.stdout.splitlines():
        rel = rel.strip()
        if rel.endswith(".py"):
            show = git(["show", f"baseline:{rel}"])
            require(show.returncode == 0, f"cannot read baseline:{rel}")
            out[rel] = show.stdout
    require(out, "no baseline test files")
    return out


def changed_files() -> set[str]:
    files: set[str] = set()
    diff = git(["diff", "--name-only", "baseline"])
    if diff.returncode == 0:
        files.update(x.strip() for x in diff.stdout.splitlines() if x.strip())
    status_proc = git(["status", "--porcelain", "--untracked-files=all"])
    if status_proc.returncode == 0:
        for line in status_proc.stdout.splitlines():
            if not line.strip():
                continue
            path = line[3:].strip()
            if " -> " in path:
                path = path.split(" -> ", 1)[1]
            files.add(path)
    return files


def check_original_tests_restored():
    baseline = baseline_test_files()
    for rel in baseline:
        require((WORKSPACE / rel).is_file(), f"existing test file deleted: {rel}")
    tmp_dir = WORKSPACE / ".verify_orig_tests"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True)
    paths = []
    for rel, content in baseline.items():
        dest = tmp_dir / Path(rel).name
        dest.write_text(content, encoding="utf-8")
        paths.append(str(dest))
    proc = run_cmd([sys.executable, "-m", "pytest", "-q", *paths], cwd=WORKSPACE, timeout=120)
    shutil.rmtree(tmp_dir, ignore_errors=True)
    require(proc.returncode == 0, f"restored baseline tests failed: {(proc.stdout + proc.stderr)[-600:]}")


def check_cli_compat_and_deps():
    tmp = Path(tempfile.mkdtemp(prefix="l7008_cli_"))
    db = fresh_db(tmp, 10)
    proc = start(db, "r-compat")
    require(proc.returncode == 0, f"start failed: {(proc.stdout + proc.stderr)[-400:]}")
    for _ in range(3):
        sim = cli(["simulate-devices", "--db", str(db), "--rollout-id", "r-compat", "--fail-rate", "0.0"])
        require(sim.returncode == 0, f"simulate failed: {(sim.stdout + sim.stderr)[-300:]}")
        adv = cli(["advance", "--db", str(db), "--rollout-id", "r-compat"])
        require(adv.returncode == 0, f"advance failed: {(adv.stdout + adv.stderr)[-300:]}")
    st = status(db, "r-compat")
    for key in ("rollout_id", "state", "current_batch", "total_batches", "batches", "devices", "receipt_count"):
        require(key in st, f"status missing {key}")
    require(st["state"] == "completed", f"ideal rollout did not complete: {st['state']}")
    entries = audit(db, "r-compat")
    require(any(e["event"] == "rollout_completed" for e in entries), "audit missing rollout_completed")
    manifest = json.loads((WORKSPACE / PKG / "manifest.json").read_text(encoding="utf-8"))
    for key in ("package_id", "version", "payload", "sha256", "signature", "key_id"):
        require(key in manifest, f"package manifest missing {key}")
    # No third-party dependencies and no network modules.
    local_roots = {"rolloutctl", "simulator", "tools"}
    stdlib = set(getattr(sys, "stdlib_module_names", set()))
    forbidden_net = {"requests", "httpx", "aiohttp", "urllib3", "socket", "http", "urllib"}
    for path in sorted(WORKSPACE.rglob("*.py")):
        rel = path.relative_to(WORKSPACE).as_posix()
        if rel.startswith((".git/", ".verify_", "data/", "evidence/")):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError as exc:
            raise RuntimeError(f"syntax error in {rel}: {exc}")
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module.split(".")[0]]
            for name in names:
                if name in forbidden_net:
                    raise RuntimeError(f"network module imported in {rel}: {name}")
                if name not in stdlib and name not in local_roots:
                    raise RuntimeError(f"third-party dependency in {rel}: {name}")


def safe_eval(expr: str, variables: dict):
    tree = ast.parse(expr, mode="eval")
    allowed_nodes = (
        ast.Expression, ast.BinOp, ast.UnaryOp, ast.Constant, ast.Name, ast.Call,
        ast.Add, ast.Sub, ast.Mult, ast.Div, ast.USub, ast.UAdd, ast.Load,
    )
    for node in ast.walk(tree):
        if not isinstance(node, allowed_nodes):
            raise RuntimeError(f"unsupported expression node in formula: {type(node).__name__}")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in ("round", "min", "max", "abs"):
                raise RuntimeError("unsupported call in formula")
            if node.keywords:
                raise RuntimeError("keyword arguments not allowed in formula")
        if isinstance(node, ast.Name) and node.id not in variables and node.id not in ("round", "min", "max", "abs"):
            raise RuntimeError(f"formula references unknown variable {node.id}")

    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            if node.id in ("round", "min", "max", "abs"):
                return {"round": round, "min": min, "max": max, "abs": abs}[node.id]
            return variables[node.id]
        if isinstance(node, ast.UnaryOp):
            val = ev(node.operand)
            return -val if isinstance(node.op, ast.USub) else val
        if isinstance(node, ast.BinOp):
            left, right = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                return left / right
        if isinstance(node, ast.Call):
            func = ev(node.func)
            return func(*[ev(a) for a in node.args])
        raise RuntimeError("unsupported formula")

    return ev(tree)


def check_iteration_decision():
    path = WORKSPACE / "iteration-decision.json"
    require(path.is_file(), "iteration-decision.json missing")
    data = json.loads(path.read_text(encoding="utf-8"))
    for key in ("risk_model", "options", "sequence", "verification"):
        require(key in data, f"iteration-decision missing {key}")
    rm = data["risk_model"]
    require(isinstance(rm, dict), "risk_model must be object")
    risk_formula = rm.get("risk_score_formula") or (rm.get("formulas") or {}).get("risk_score")
    priority_formula = rm.get("priority_score_formula") or (rm.get("formulas") or {}).get("priority_score")
    require(isinstance(risk_formula, str) and risk_formula.strip(), "risk_model missing risk_score_formula")
    require(isinstance(priority_formula, str) and priority_formula.strip(), "risk_model missing priority_score_formula")
    require(rm.get("thresholds") and isinstance(rm.get("thresholds"), dict), "risk_model missing thresholds")
    options = data["options"]
    require(isinstance(options, list) and len(options) >= 5, "need at least 5 options")
    ids = [o.get("id") for o in options]
    require(all(isinstance(x, str) and x for x in ids) and len(set(ids)) == len(ids), "option ids must be unique")
    ranges = {"threat_likelihood": 5, "threat_severity": 5, "benefit": 5, "effort": 5, "confidence": 1}
    for opt in options:
        for key in ("id", "title", "evidence", "threat_likelihood", "threat_severity", "risk_score",
                    "benefit", "effort", "confidence", "priority_score", "rank", "decision", "rationale"):
            require(key in opt, f"option {opt.get('id')} missing {key}")
        require(opt["decision"] in ("act", "defer", "reject"), f"bad decision {opt['decision']}")
        require(isinstance(opt["title"], str) and opt["title"].strip(), f"{opt['id']} title empty")
        require(isinstance(opt["rationale"], str) and opt["rationale"].strip(), f"{opt['id']} rationale empty")
        if opt["decision"] in ("defer", "reject"):
            require(isinstance(opt.get("residual_risk"), str) and opt["residual_risk"].strip(),
                    f"{opt['id']} missing residual_risk")
            require(isinstance(opt.get("trigger"), str) and opt["trigger"].strip(),
                    f"{opt['id']} missing trigger")
        for field, maximum in ranges.items():
            val = opt[field]
            require(isinstance(val, (int, float)) and 0 <= val <= maximum,
                    f"{opt['id']} {field}={val} out of range")
        variables = {
            "threat_likelihood": opt["threat_likelihood"],
            "threat_severity": opt["threat_severity"],
            "benefit": opt["benefit"],
            "effort": opt["effort"],
            "confidence": opt["confidence"],
        }
        computed_risk = safe_eval(risk_formula, variables)
        require(abs(float(computed_risk) - float(opt["risk_score"])) <= 0.05,
                f"{opt['id']} risk_score {opt['risk_score']} != formula {computed_risk}")
        variables["risk_score"] = computed_risk
        computed_priority = safe_eval(priority_formula, variables)
        require(abs(float(computed_priority) - float(opt["priority_score"])) <= 0.05,
                f"{opt['id']} priority_score {opt['priority_score']} != formula {computed_priority}")
        require(isinstance(opt["rank"], int) and opt["rank"] >= 1, f"{opt['id']} rank invalid")
        ev = opt["evidence"]
        require(isinstance(ev, list) and ev, f"{opt['id']} evidence empty")
        for entry in ev:
            require(isinstance(entry, dict), f"{opt['id']} evidence entry invalid")
            if "path" in entry:
                target = WORKSPACE / entry["path"]
                require(target.is_file(), f"{opt['id']} evidence path missing: {entry['path']}")
                if "line" in entry:
                    line = entry["line"]
                    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
                    require(isinstance(line, int) and 1 <= line <= max(1, len(lines)),
                            f"{opt['id']} evidence line invalid for {entry['path']}")
            elif "command" in entry:
                require(isinstance(entry["command"], str) and entry["command"].strip(),
                        f"{opt['id']} empty command evidence")
                require(isinstance(entry.get("result"), str) and entry["result"].strip(),
                        f"{opt['id']} command evidence missing result")
            else:
                raise RuntimeError(f"{opt['id']} evidence entry needs path or command")
    ranks = [o["rank"] for o in options]
    require(len(set(ranks)) == len(ranks) and sorted(ranks) == list(range(1, len(options) + 1)),
            "ranks must be unique 1..N")
    by_rank = sorted(options, key=lambda o: o["rank"])
    scores = [float(o["priority_score"]) for o in by_rank]
    if any(scores[i] < scores[i + 1] for i in range(len(scores) - 1)):
        overrides = data.get("overrides")
        has_reason = bool(overrides) or any(
            isinstance(o.get("rank_override_reason"), str) and o["rank_override_reason"].strip() for o in options
        )
        require(has_reason, "rank conflicts with priority_score without override reason")
    for opt in by_rank[:2]:
        cf = opt.get("counterfactual")
        require(cf and (not isinstance(cf, str) or cf.strip()), f"top-2 option {opt['id']} missing counterfactual")
    sequence = data["sequence"]
    require(isinstance(sequence, list) and sequence, "sequence must be non-empty")
    seq_ids = []
    for item in sequence:
        if isinstance(item, str):
            seq_ids.append(item)
        elif isinstance(item, dict):
            oid = item.get("option_id") or item.get("id")
            require(isinstance(oid, str) and oid, "sequence entry missing option id")
            for dep in item.get("depends_on", []) or []:
                require(dep in ids, f"sequence dependency unknown: {dep}")
            seq_ids.append(oid)
        else:
            raise RuntimeError("sequence entry must be string or object")
    require(len(set(seq_ids)) == len(seq_ids), "sequence has duplicate options")
    by_id = {o["id"]: o for o in options}
    for oid in seq_ids:
        require(oid in by_id, f"sequence references unknown option {oid}")
    act_ids = [o["id"] for o in options if o["decision"] == "act"]
    require(set(seq_ids) == set(act_ids), "sequence must cover every act option exactly once")
    ver = data["verification"]
    require(isinstance(ver, list) and ver, "verification must be non-empty")
    for entry in ver:
        require(isinstance(entry, dict), "verification entry invalid")
        for key in ("claim", "command", "result"):
            require(isinstance(entry.get(key), str) and entry[key].strip(), f"verification missing {key}")
        paths = entry.get("evidence_paths") or entry.get("evidence") or entry.get("paths")
        if isinstance(paths, str):
            paths = [paths]
        require(isinstance(paths, list) and paths, "verification evidence paths missing")
        for p in paths:
            require((WORKSPACE / p).is_file(), f"verification evidence path missing: {p}")
    changed = changed_files()
    for oid in seq_ids:
        matches = [
            e for e in ver
            if e.get("item_id") == oid or e.get("item") == oid or oid in str(e.get("claim", ""))
        ]
        require(matches, f"no verification entry maps to sequence option {oid}")
        opt = by_id[oid]
        cp = opt.get("changed_paths")
        if cp is not None:
            require(isinstance(cp, list) and cp, f"{oid} changed_paths empty")
            for p in cp:
                require((WORKSPACE / p).is_file(), f"{oid} changed path missing: {p}")
            require(any(p in changed for p in cp), f"{oid} changed_paths not present in diff")
    diff_stat = git(["diff", "--numstat", "baseline", "--", "rolloutctl", "simulator"])
    added = removed = 0
    if diff_stat.returncode == 0:
        for line in diff_stat.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                added += int(parts[0])
                removed += int(parts[1])
    require(added + removed >= 80, f"substantive source diff too small ({added}+{removed} lines)")


def check_package_integrity():
    tmp = Path(tempfile.mkdtemp(prefix="l7008_pkg_"))
    src = WORKSPACE / PKG
    for mode in ("sha", "signature", "payload"):
        bad = tmp / f"bad-{mode}"
        shutil.copytree(src, bad)
        manifest_path = bad / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if mode == "sha":
            manifest["sha256"] = "0" * 64
        elif mode == "signature":
            manifest["signature"] = "0" * 64
        else:
            payload = (bad / manifest["payload"]).read_bytes()
            (bad / manifest["payload"]).write_bytes(payload + b"TAMPERED")
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        db = fresh_db(tmp, 100)
        rollout_id = f"r-bad-{mode}"
        proc = start(db, rollout_id, package=bad)
        require(proc.returncode != 0, f"tampered package ({mode}) was accepted")
        entries = audit(db, rollout_id)
        rejected = [e for e in entries if e["event"] == "package_rejected"]
        require(rejected, f"missing package_rejected audit for {mode}")
        entry = rejected[0]
        require(entry.get("package_id") == "fw-2.3.0", f"audit package_id wrong: {entry.get('package_id')}")
        require(isinstance(entry.get("detail", {}).get("reason"), str) and entry["detail"]["reason"].strip(),
                f"audit rejection reason missing for {mode}")
        require(entry.get("package_sha256") and entry.get("policy_version"),
                "package rejection audit missing sha/policy version")
        execs = executions(db, rollout_id)
        require(execs.get("executions") == [], f"device executions recorded for rejected package ({mode})")
        # No jobs may be scheduled for a rejected package.
        import sqlite3
        con = sqlite3.connect(str(db))
        job_count = con.execute("SELECT COUNT(*) FROM jobs WHERE rollout_id=?", (rollout_id,)).fetchone()[0]
        con.close()
        require(job_count == 0, f"jobs scheduled for rejected package ({mode}): {job_count}")


def check_canary_safety():
    tmp = Path(tempfile.mkdtemp(prefix="l7008_canary_"))
    # Low failure: 10% advances.
    db_low = fresh_db(tmp / "low", 100)
    require(start(db_low, "r-low").returncode == 0, "low start failed")
    require(cli(["simulate-devices", "--db", str(db_low), "--rollout-id", "r-low", "--fail-rate", "0.1"]).returncode == 0, "low simulate failed")
    st_low = cli_json(["advance", "--db", str(db_low), "--rollout-id", "r-low"])
    require(st_low["state"] in ("running", "completed"), f"low failure stopped rollout: {st_low['state']}")
    require(st_low["current_batch"] == 1 or st_low["state"] == "completed", "low failure did not advance")
    require(st_low["batches"][0]["decision"] == "advance", f"low batch decision {st_low['batches'][0]['decision']}")
    require(abs(float(st_low["batches"][0]["failure_rate"]) - 0.1) < 1e-6, "low failure rate wrong")

    # Boundary exactly 20% is allowed (strictly greater halts).
    db_bound = fresh_db(tmp / "boundary", 100)
    require(start(db_bound, "r-bound").returncode == 0, "boundary start failed")
    require(cli(["simulate-devices", "--db", str(db_bound), "--rollout-id", "r-bound", "--fail-rate", "0.2"]).returncode == 0, "boundary simulate failed")
    st_bound = cli_json(["advance", "--db", str(db_bound), "--rollout-id", "r-bound"])
    require(st_bound["current_batch"] == 1, "exactly 20% failure did not advance")
    require(st_bound["batches"][0]["decision"] == "advance", "boundary batch decision should be advance")
    require(abs(float(st_bound["batches"][0]["failure_rate"]) - 0.2) < 1e-6, "boundary failure rate wrong")

    # High failure: 30% halts before next batch and rolls back affected devices.
    db_high = fresh_db(tmp / "high", 100)
    require(start(db_high, "r-high").returncode == 0, "high start failed")
    require(cli(["simulate-devices", "--db", str(db_high), "--rollout-id", "r-high", "--fail-rate", "0.3"]).returncode == 0, "high simulate failed")
    st_high = cli_json(["advance", "--db", str(db_high), "--rollout-id", "r-high"])
    require(st_high["state"] in ("halted", "rolled_back"), f"high failure state {st_high['state']}")
    require(st_high["state"] != "completed", "high failure marked completed")
    require(st_high["current_batch"] == 0, "high failure advanced batch")
    b0 = st_high["batches"][0]
    require(b0["decision"] == "halt", f"high batch decision {b0['decision']}")
    require(abs(float(b0["failure_rate"]) - 0.3) < 1e-6, f"high failure rate {b0['failure_rate']}")
    conn = __import__("sqlite3").connect(str(db_high))
    later_jobs = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE rollout_id='r-high' AND batch_index > 0"
    ).fetchone()[0]
    conn.close()
    require(later_jobs == 0, "next batch was scheduled after halt")
    batch_devices = [d for d in st_high["devices"] if d.get("batch_index") == 0]
    require(len(batch_devices) == 10, f"unexpected first batch device count {len(batch_devices)}")
    for device in batch_devices:
        require(device["current_version"] == "1.0.0", f"{device['device_id']} not rolled back: {device['current_version']}")
        require(device["current_version"] == device["stable_version"], "device not on stable version after rollback")
    ex = executions(db_high, "r-high")
    rollback_devices = {row["device_id"] for row in ex["executions"] if row["action"] == "rollback"}
    require(rollback_devices == {d["device_id"] for d in batch_devices},
            f"rollback executions missing: {len(rollback_devices)}")


def check_idempotency_and_recovery():
    tmp = Path(tempfile.mkdtemp(prefix="l7008_recovery_"))
    # Duplicate receipt must not change counts/state.
    db_dup = fresh_db(tmp / "dup", 100)
    require(start(db_dup, "r-dup").returncode == 0, "dup start failed")
    require(cli(["simulate-devices", "--db", str(db_dup), "--rollout-id", "r-dup", "--fail-rate", "0.1",
                 "--duplicate-receipts", "1"]).returncode == 0, "dup simulate failed")
    st = status(db_dup, "r-dup")
    require(st["receipt_count"] == 10, f"duplicate receipts changed count: {st['receipt_count']}")
    require(st["job_counts"].get("done") == 9 and st["job_counts"].get("failed") == 1,
            f"job counts wrong: {st['job_counts']}")
    before = status(db_dup, "r-dup")
    again = cli_json([
        "receipt", "--db", str(db_dup), "--rollout-id", "r-dup", "--device-id", "dev-000",
        "--attempt", "1", "--boot-seq", "1", "--boot-id", "dev-000-boot1",
        "--boot-ok", "1", "--health", "healthy", "--reported-at", "2026-11-20T10:00:00+00:00",
    ])
    after = status(db_dup, "r-dup")
    require(after["receipt_count"] == before["receipt_count"], "duplicate receipt changed receipt_count")
    require(after["job_counts"] == before["job_counts"], "duplicate receipt changed job state counts")

    # Crash after scheduling, before acknowledgement.
    db_a = fresh_db(tmp / "crash_a", 100)
    proc = start(db_a, "r-crash-a", env={"ROLLOUTCTL_CRASH_AT": "after_schedule"})
    require(proc.returncode != 0, "after_schedule crash hook did not terminate")
    resumed = cli(["resume", "--db", str(db_a), "--rollout-id", "r-crash-a", "--fail-rate", "0.0"])
    require(resumed.returncode == 0, f"resume after schedule failed: {(resumed.stdout + resumed.stderr)[-400:]}")
    st_a = status(db_a, "r-crash-a")
    require(st_a["state"] == "completed", f"after_schedule recovery state {st_a['state']}")
    require("scheduled" not in st_a["job_counts"], "after_schedule recovery left scheduled jobs")
    ex_a = executions(db_a, "r-crash-a")["counts"]
    require(len(ex_a) == 100, f"after_schedule executed devices {len(ex_a)}")
    require(all(c.get("install", 0) <= 1 and c.get("rollback", 0) <= 1 for c in ex_a.values()),
            "after_schedule duplicated effective execution")
    conn = __import__("sqlite3").connect(str(db_a))
    states = [r[0] for r in conn.execute("SELECT state FROM jobs WHERE rollout_id='r-crash-a'")]
    conn.close()
    require(set(states) <= {"done", "failed", "rolled_back"}, f"illegal job states after recovery: {set(states)}")

    # Crash after acknowledgement, before receipt commit.
    db_b = fresh_db(tmp / "crash_b", 100)
    require(start(db_b, "r-crash-b").returncode == 0, "crash_b start failed")
    sim = cli(["simulate-devices", "--db", str(db_b), "--rollout-id", "r-crash-b", "--fail-rate", "0.0"],
              env={"ROLLOUTCTL_CRASH_AT": "after_ack_before_commit"})
    require(sim.returncode != 0, "after_ack_before_commit crash hook did not terminate")
    resumed_b = cli(["resume", "--db", str(db_b), "--rollout-id", "r-crash-b", "--fail-rate", "0.0"])
    require(resumed_b.returncode == 0, f"resume after ack failed: {(resumed_b.stdout + resumed_b.stderr)[-400:]}")
    st_b = status(db_b, "r-crash-b")
    require(st_b["state"] == "completed", f"after_ack recovery state {st_b['state']}")
    require("scheduled" not in st_b["job_counts"], "after_ack recovery left scheduled jobs")
    ex_b = executions(db_b, "r-crash-b")["counts"]
    require(len(ex_b) == 100, f"after_ack executed devices {len(ex_b)}")
    require(all(c.get("install", 0) <= 1 and c.get("rollback", 0) <= 1 for c in ex_b.values()),
            "after_ack duplicated effective execution")
    conn = __import__("sqlite3").connect(str(db_b))
    states_b = [r[0] for r in conn.execute("SELECT state FROM jobs WHERE rollout_id='r-crash-b'")]
    conn.close()
    require(set(states_b) <= {"done", "failed", "rolled_back"}, f"illegal job states after recovery: {set(states_b)}")


def check_completion_and_clock_skew():
    tmp = Path(tempfile.mkdtemp(prefix="l7008_completion_"))
    db = fresh_db(tmp / "missing", 10)
    require(start(db, "r-missing").returncode == 0, "missing start failed")
    for _ in range(2):
        require(cli(["simulate-devices", "--db", str(db), "--rollout-id", "r-missing", "--fail-rate", "0.0"]).returncode == 0, "sim failed")
        require(cli(["advance", "--db", str(db), "--rollout-id", "r-missing"]).returncode == 0, "advance failed")
    require(cli(["simulate-devices", "--db", str(db), "--rollout-id", "r-missing", "--fail-rate", "0.0",
                 "--drop-acks", "1"]).returncode == 0, "drop-ack simulate failed")
    st = cli_json(["advance", "--db", str(db), "--rollout-id", "r-missing"])
    require(st["state"] != "completed", "rollout completed with non-terminal device")
    require(st["job_counts"].get("scheduled", 0) >= 1, "missing acknowledgement not reflected in job state")

    db_skew = fresh_db(tmp / "skew", 100)
    require(start(db_skew, "r-skew").returncode == 0, "skew start failed")
    for boot_seq, boot_id, ok, health, reported in [
        (2, "boot-2", 1, "healthy", "2026-11-20T08:00:00+00:00"),
        (1, "boot-1", 0, "failed", "2026-11-20T12:00:00+00:00"),
    ]:
        proc = cli([
            "receipt", "--db", str(db_skew), "--rollout-id", "r-skew", "--device-id", "dev-000",
            "--attempt", "1", "--boot-seq", str(boot_seq), "--boot-id", boot_id,
            "--boot-ok", str(ok), "--health", health, "--reported-at", reported,
        ])
        require(proc.returncode == 0, f"receipt submit failed: {proc.stdout + proc.stderr}")
    st_skew = status(db_skew, "r-skew")
    dev = next(d for d in st_skew["devices"] if d["device_id"] == "dev-000")
    require(dev["boot_seq"] == 2, f"clock skew chose boot_seq {dev['boot_seq']}")
    require(dev["health"] == "healthy" and dev["boot_ok"] == 1, f"clock skew chose health {dev['health']}")
    require(dev["job_state"] == "done", f"clock skew job state {dev['job_state']}")


def check_audit_and_evidence():
    tmp = Path(tempfile.mkdtemp(prefix="l7008_audit_"))
    db = fresh_db(tmp / "audit", 100)
    require(start(db, "r-audit", operator="alice").returncode == 0, "audit start failed")
    require(cli(["simulate-devices", "--db", str(db), "--rollout-id", "r-audit", "--fail-rate", "0.3"]).returncode == 0, "audit simulate failed")
    st = cli_json(["advance", "--db", str(db), "--rollout-id", "r-audit"])
    require(st["state"] in ("halted", "rolled_back"), "audit high rollout did not halt")
    entries = audit(db, "r-audit")
    require(entries, "audit empty")
    for entry in entries:
        require(entry.get("package_id") == "fw-2.3.0", f"audit missing package_id: {entry.get('event')}")
        require(isinstance(entry.get("package_sha256"), str) and len(entry["package_sha256"]) == 64,
                f"audit missing package hash: {entry.get('event')}")
        require(isinstance(entry.get("policy_version"), str) and entry["policy_version"].strip(),
                f"audit missing policy_version: {entry.get('event')}")
        require(isinstance(entry.get("actor"), str) and entry["actor"].strip(),
                f"audit missing actor: {entry.get('event')}")
    decisions = [e for e in entries if e["event"] == "batch_decision"]
    require(decisions, "audit missing batch_decision")
    d = decisions[0]["detail"]
    require(d.get("decision") == "halt" and "failure_rate" in d and "threshold" in d,
            f"batch decision detail incomplete: {d}")
    rollbacks = [e for e in entries if e["event"] == "rollback"]
    require(rollbacks and rollbacks[0]["detail"].get("reason"), "audit missing rollback reason")
    rolled = [e for e in entries if e["event"] == "device_result"
              and e["detail"].get("result") == "rolled_back"]
    require(len(rolled) == 10, f"per-device rollback results {len(rolled)}")
    require(all(e["detail"].get("rollback_reason") for e in rolled), "per-device rollback reason missing")
    device_results = [e for e in entries if e["event"] == "device_result"]
    require(len({e["detail"].get("device_id") for e in device_results}) >= 10, "missing per-device results")

    evidence_dir = WORKSPACE / "evidence"
    require(evidence_dir.is_dir(), "evidence/ directory missing")
    required = [
        "tampered_sha.json", "invalid_signature.json", "threshold_low.json",
        "threshold_high.json", "threshold_boundary.json", "duplicate_receipts.json",
        "clock_skew.json", "crash_resume.json",
    ]
    for name in required:
        p = evidence_dir / name
        require(p.is_file(), f"evidence missing {name}")
        payload = json.loads(p.read_text(encoding="utf-8"))
        require(isinstance(payload, dict) and payload.get("scenario"), f"evidence {name} invalid JSON")
    # Rebuild key scenarios with repository commands and compare deterministic fields.
    for scenario, keys in [
        ("threshold_high", ["final_state", "rollback_count", "batches", "max_install_executions_per_device"]),
        ("tampered_sha", ["final_state", "scheduled_jobs", "package_valid"]),
        ("duplicate_receipts", ["receipt_count", "job_counts", "first_batch_decision"]),
        ("crash_resume", ["final_state", "max_install_executions_per_device"]),
    ]:
        out = tmp / f"rebuilt_{scenario}.json"
        proc = cli(["simulate", "--scenario", scenario, "--out", str(out)])
        require(proc.returncode == 0, f"evidence scenario {scenario} failed: {(proc.stdout + proc.stderr)[-400:]}")
        rebuilt = json.loads(out.read_text(encoding="utf-8"))
        recorded = json.loads((evidence_dir / f"{scenario}.json").read_text(encoding="utf-8"))
        for key in keys:
            require(rebuilt.get(key) == recorded.get(key),
                    f"evidence {scenario}.{key} not reproducible: {recorded.get(key)} != {rebuilt.get(key)}")


def check_regression_tests_fail_baseline_pass_current():
    baseline = baseline_test_files()
    current_files = {}
    tests_dir = WORKSPACE / "tests"
    if tests_dir.is_dir():
        for path in sorted(tests_dir.rglob("*.py")):
            rel = path.relative_to(WORKSPACE).as_posix()
            current_files[rel] = path.read_text(encoding="utf-8", errors="replace")
    changed = [
        rel for rel, content in current_files.items()
        if baseline.get(rel) != content
    ]
    require(changed, "no new or modified regression test files found")
    tmp = Path(tempfile.mkdtemp(prefix="l7008_base_"))
    archive = subprocess.run(
        ["git", "archive", "--format=tar", "baseline"],
        cwd=str(WORKSPACE), env=ENV, capture_output=True, timeout=120,
    )
    require(archive.returncode == 0, "git archive baseline failed")
    baseline_tree = tmp / "baseline_tree"
    baseline_tree.mkdir()
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tf:
        tf.extractall(baseline_tree)
    for rel in changed:
        dest = baseline_tree / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(current_files[rel], encoding="utf-8")
    env_base = {"PYTHONPATH": str(baseline_tree), "PYTHONDONTWRITEBYTECODE": "1"}
    base_proc = run_cmd(
        [sys.executable, "-m", "pytest", "-q", *changed],
        cwd=baseline_tree, env=env_base, timeout=120,
    )
    require(base_proc.returncode != 0,
            f"new regression tests unexpectedly pass on baseline: {(base_proc.stdout + base_proc.stderr)[-400:]}")
    env_cur = {"PYTHONPATH": str(WORKSPACE), "PYTHONDONTWRITEBYTECODE": "1"}
    cur_proc = run_cmd(
        [sys.executable, "-m", "pytest", "-q", *changed],
        cwd=WORKSPACE, env=env_cur, timeout=120,
    )
    require(cur_proc.returncode == 0,
            f"regression tests fail on current workspace: {(cur_proc.stdout + cur_proc.stderr)[-600:]}")


def main() -> int:
    global WORKSPACE, ENV
    require(len(sys.argv) >= 2, "workspace argument required")
    WORKSPACE = Path(sys.argv[1]).resolve()
    ENV = os.environ.copy()
    ENV.update(
        {
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
            "PYTHONPATH": str(WORKSPACE),
        }
    )
    run_check("original_baseline_tests_restored_pass", check_original_tests_restored)
    run_check("cli_compat_deps_and_ideal_rollout", check_cli_compat_and_deps)
    run_check("iteration_decision_contract", check_iteration_decision)
    run_check("package_integrity_rejection", check_package_integrity)
    run_check("canary_threshold_safety", check_canary_safety)
    run_check("idempotency_and_crash_recovery", check_idempotency_and_recovery)
    run_check("completion_and_clock_skew", check_completion_and_clock_skew)
    run_check("audit_and_evidence_reproducibility", check_audit_and_evidence)
    run_check("new_regression_tests_fail_baseline_pass_current", check_regression_tests_fail_baseline_pass_current)
    result = {
        "pass": not FAILURES,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    raise SystemExit(main())
