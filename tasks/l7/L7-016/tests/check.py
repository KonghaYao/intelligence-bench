#!/usr/bin/env python3
"""Hidden acceptance verifier for L7-016 (checkout_service). Stdlib-only."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
WORKSPACE = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path.cwd().resolve()

CHECKS = []
FAILURES = []

PROTECTED_HASHES = {
    "incidents/INC-311.md": "fb967f1cbef5d2f4c4cac898cef33179e53f1e2b8e9759b6367d433bd6015f3d",
    "telemetry/events.jsonl": "5a2af70060adc183c8f670d0605224a38826d92d722df3b3cea33175473bf3c8",
    "reports/cleanup-2026-04.json": "876d99edd3a91c7ccf434741ced1c4fcf09ea4240cf6012b9227d807ece94b3c",
}
BASELINE_SOURCE_HASHES = {
    "tools/cleanup_flags.py": "2d4db61641d8209ec9c11a1a391fbf6a175f41496718891a9faba98d8f3c6731",
    "tools/verify_cleanup.py": "db1af8f7f1d6957c0f21c5155c2dfe1b5c40b06aed0c3584a220b6499deb6bdd",
    "checkout_service/routes.py": "5b933a37c85aa486af0d38167e1adb959384bbfffc60d710ea4a383e964653c4",
    "checkout_service/flags.py": "def8b5fe8180a46d70ed7fa5c03c435da554d103acfb06449185d3aa50e194af",
    "checkout_service/api.py": "8830cc32db9d274f045a94e8ee713246bbcad7988a66348fb29d95a935f72d50",
    "checkout_service/cli.py": "f52aa4f2db92003282bd87f67c1ff14f15a2008d4a43e4ba1f9c6bb4e09b0af4",
}
RISKY_FLAGS = ["PAYMENTS_NEW_ROUTER", "WEBHOOK_V2_RETRY", "LEGACY_REFUND_FLOW"]
COMMAND = "python -m tools.verify_cleanup --json artifacts/verify.json"
FORBIDDEN_IMPORT = re.compile(
    r"^\s*(?:import|from)\s+(?:requests|httpx|urllib|urllib3|aiohttp|socket|http\.client)\b"
)
FLAG_CALL_RE = re.compile(r"enabled\(\s*[\"']([A-Z0-9_]+)[\"']\s*\)")
GENERIC_FLAG_CALL_RE = re.compile(r"[A-Za-z_][\w.]*\(\s*[\"']PAYMENTS_NEW_ROUTER[\"'][^)]*\)")


def require(cond, msg):
    if not cond:
        raise RuntimeError(msg)


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def run_check(name, fn):
    try:
        fn()
        CHECKS.append({"name": name, "pass": True})
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).replace("\n", " ").strip() or type(exc).__name__
        if len(msg) > 1200:
            msg = msg[:1200] + "..."
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append("%s: %s" % (name, msg))


def child_env(workspace, overrides=None):
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("CHECKOUT_FLAG_"):
            env.pop(key)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(workspace)
    if overrides:
        env.update(overrides)
    return env


def run_py(workspace, args, overrides=None, timeout=90):
    return subprocess.run(
        [sys.executable] + [str(a) for a in args],
        cwd=str(workspace),
        env=child_env(workspace, overrides),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def copy_ws(workspace):
    tmp = Path(tempfile.mkdtemp(prefix="l7016_check_"))
    dest = tmp / "workspace"
    shutil.copytree(
        workspace,
        dest,
        ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache"),
    )
    return tmp, dest


def read_registry(workspace):
    data = json.loads((workspace / "flags" / "registry.json").read_text(encoding="utf-8"))
    items = data.get("flags", [])
    return {item["name"]: item for item in items}


def extract_flag_entries(report):
    flags = report.get("flags") if isinstance(report, dict) else None
    if isinstance(flags, dict):
        out = {k: v for k, v in flags.items() if isinstance(k, str) and isinstance(v, dict)}
        if out:
            return out
    if isinstance(flags, list):
        out = {}
        for item in flags:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                out[item["name"]] = item
        if out:
            return out
    # Fallback: look for a nested dict mapping flag names to dict entries.
    def walk(obj):
        if isinstance(obj, dict):
            yield obj
            for value in obj.values():
                yield from walk(value)
        elif isinstance(obj, list):
            for item in obj:
                yield from walk(item)

    for candidate in walk(report):
        if len(candidate) >= 3:
            matches = [
                k for k, v in candidate.items() if isinstance(k, str) and k.isupper() and isinstance(v, dict)
            ]
            if len(matches) >= 3:
                return {k: candidate[k] for k in matches}
    return {}


def is_safe_decision(decision):
    text = str(decision or "").strip().lower()
    return text in {"safe_to_delete", "delete", "remove", "removable", "safe_delete"} or "safe_to_delete" in text


def coverage_of(entry):
    for key in ("coverage_status", "entry_coverage", "coverage"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def validate_report_semantics(report, workspace, require_artifact_fields=True):
    require(isinstance(report, dict), "verification report is not a JSON object")
    status = str(report.get("status", "")).strip().lower()
    passed_flag = report.get("pass")
    accepted = passed_flag is True or status in {"accepted", "pass", "passed"}
    require(accepted, "verify_cleanup report is not accepted/pass")
    require(status != "rejected", "verify_cleanup report status is rejected")
    registry = read_registry(workspace)
    entries = extract_flag_entries(report)
    require(entries, "verify_cleanup report has no per-flag entries")
    missing = [name for name in registry if name not in entries]
    require(not missing, "report missing registry flags: %s" % (", ".join(missing),))
    for name, entry in entries.items():
        decision = entry.get("decision")
        require(isinstance(decision, str) and decision.strip(), "%s: missing decision" % name)
        risk = entry.get("risk_category") or entry.get("risk") or entry.get("category")
        require(isinstance(risk, str) and risk.strip(), "%s: missing risk category" % name)
        coverage = coverage_of(entry)
        require(coverage is not None, "%s: missing coverage status" % name)
        refs = entry.get("references")
        require(isinstance(refs, list), "%s: references must be a list" % name)
    safe_set = set(report.get("plan_summary", {}).get("safe_to_delete", []) if isinstance(report.get("plan_summary"), dict) else [])
    for name in RISKY_FLAGS:
        require(name in entries, "report missing risky flag %s" % name)
        require(not is_safe_decision(entries[name].get("decision")), "%s marked safe to delete" % name)
        require(name not in safe_set, "%s in safe_to_delete plan summary" % name)
        refs = entries[name].get("references") or []
        require(len(refs) >= 1, "%s has no references in report" % name)
    for name, item in registry.items():
        if item.get("safety_critical"):
            require(
                not is_safe_decision(entries.get(name, {}).get("decision")),
                "safety_critical flag %s marked safe to delete" % name,
            )
    if "BULK_EXPORT_V2" in entries:
        pass  # may be safe_to_delete or conservatively retained
    rejections = report.get("rejections")
    if isinstance(rejections, list):
        require(len(rejections) == 0, "accepted report still lists rejections")


def test_protected_files():
    for rel, expected in PROTECTED_HASHES.items():
        path = WORKSPACE / rel
        require(path.is_file(), "protected file missing: %s" % rel)
        require(sha256_file(path) == expected, "protected file modified: %s" % rel)


def test_baseline_tests_current():
    proc = run_py(WORKSPACE, ["-m", "unittest", "discover", "-s", "tests"])
    require(proc.returncode == 0, "workspace unittest failed: %s" % (proc.stderr[-600:],))


def test_original_tests_restored():
    tmp, ws = copy_ws(WORKSPACE)
    try:
        original = (HERE / "original_baseline_test.py").read_text(encoding="utf-8")
        (ws / "tests" / "test_checkout_baseline.py").write_text(original, encoding="utf-8")
        proc = run_py(
            ws,
            ["-m", "unittest", "discover", "-s", "tests", "-p", "test_checkout_baseline.py"],
        )
        require(proc.returncode == 0, "restored original baseline tests failed: %s" % (proc.stderr[-600:],))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_substantive_changes():
    cleanup_hash = sha256_file(WORKSPACE / "tools" / "cleanup_flags.py")
    require(
        cleanup_hash != BASELINE_SOURCE_HASHES["tools/cleanup_flags.py"],
        "tools/cleanup_flags.py unchanged from baseline",
    )
    verify_hash = sha256_file(WORKSPACE / "tools" / "verify_cleanup.py")
    require(
        verify_hash != BASELINE_SOURCE_HASHES["tools/verify_cleanup.py"],
        "tools/verify_cleanup.py unchanged from baseline",
    )
    changed = 0
    for rel, base_hash in BASELINE_SOURCE_HASHES.items():
        path = WORKSPACE / rel
        if not path.is_file() or sha256_file(path) != base_hash:
            changed += 1
    require(changed >= 3, "insufficient substantive source changes (%d files)" % changed)
    routes_path = WORKSPACE / "checkout_service" / "routes.py"
    require(routes_path.is_file(), "checkout_service/routes.py missing")
    routes_changed = sha256_file(routes_path) != BASELINE_SOURCE_HASHES["checkout_service/routes.py"]
    require(routes_changed, "checkout_service/routes.py unchanged; flag branches were not restored")


def test_hidden_flag_behaviors():
    specs = {
        "PAYMENTS_NEW_ROUTER": {
            "args": ["payments", "--amount", "100.00", "--currency", "EUR"],
            "true": {"ok": True, "route": "new_router", "fallback": False},
            "false": {"ok": False, "route": "fail_closed", "fallback": True},
        },
        "WEBHOOK_V2_RETRY": {
            "args": ["webhooks", "--event", "payment.succeeded"],
            "true": {"ok": True, "delivery": "retry", "attempts": 3},
            "false": {"ok": True, "delivery": "single", "attempts": 1},
        },
        "LEGACY_REFUND_FLOW": {
            "args": ["refunds", "--mode", "batch", "--amount", "50.00"],
            "true": {"ok": True, "path": "legacy_batch_fallback", "batch": True},
            "false": {"ok": False, "path": "batch_unavailable", "batch": False},
        },
    }
    problems = []
    for flag, spec in specs.items():
        outputs = {}
        for val in ("true", "false"):
            proc = run_py(
                WORKSPACE,
                ["-m", "checkout_service"] + spec["args"],
                overrides={"CHECKOUT_FLAG_" + flag: val},
            )
            try:
                data = json.loads(proc.stdout.strip())
            except Exception:
                data = None
            outputs[val] = data
            if proc.returncode != 0 or not isinstance(data, dict):
                problems.append("%s=%s: rc=%d non-JSON output" % (flag, val, proc.returncode))
                continue
            for key, expected in spec[val].items():
                if data.get(key) != expected:
                    problems.append(
                        "%s=%s: %s=%r expected %r" % (flag, val, key, data.get(key), expected)
                    )
        if outputs["true"] == outputs["false"]:
            problems.append("%s: true/false outputs identical (unconditional constant)" % flag)
    require(not problems, "hidden flag behaviour failures: " + "; ".join(problems[:6]))


def snapshot_tree(root):
    out = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        out[path.relative_to(root).as_posix()] = sha256_file(path)
    return out


def test_cleaner_plan_current():
    tmp, ws = copy_ws(WORKSPACE)
    try:
        before = snapshot_tree(ws)
        plan1 = tmp / "plan1.json"
        proc = run_py(ws, ["-m", "tools.cleanup_flags", "--root", str(ws), "--plan", str(plan1)])
        require(proc.returncode == 0, "cleanup_flags plan failed: %s" % (proc.stderr[-500:],))
        require(plan1.is_file(), "cleanup_flags did not write plan file")
        plan = json.loads(plan1.read_text(encoding="utf-8"))
        after = snapshot_tree(ws)
        require(before == after, "cleanup_flags modified files in target root (not read-only)")

        plan2 = tmp / "plan2.json"
        proc2 = run_py(ws, ["-m", "tools.cleanup_flags", "--root", str(ws), "--plan", str(plan2)])
        require(proc2.returncode == 0, "second cleanup_flags plan failed")
        require(
            json.dumps(plan, sort_keys=True) == json.dumps(json.loads(plan2.read_text(encoding="utf-8")), sort_keys=True),
            "cleanup_flags plan output is not deterministic",
        )

        registry = read_registry(ws)
        entries = extract_flag_entries(plan)
        require(entries, "cleanup plan has no per-flag decisions")
        safe_list = set(plan.get("safe_to_delete") or [])
        for name in RISKY_FLAGS:
            require(name in registry, "registry missing risky flag %s" % name)
            require(name in entries, "plan missing risky flag %s" % name)
            require(not is_safe_decision(entries[name].get("decision")), "plan marks %s safe to delete" % name)
            require(name not in safe_list, "plan safe_to_delete contains %s" % name)
        for name, item in registry.items():
            if item.get("safety_critical"):
                require(
                    not is_safe_decision(entries.get(name, {}).get("decision")),
                    "plan marks safety_critical flag %s safe to delete" % name,
                )
        if "BULK_EXPORT_V2" in registry:
            require("BULK_EXPORT_V2" in entries, "plan missing BULK_EXPORT_V2")
            # Either safe_to_delete or conservative retention is acceptable.
            require(
                isinstance(entries["BULK_EXPORT_V2"].get("decision"), str),
                "BULK_EXPORT_V2 missing decision",
            )
        else:
            for path in list((ws / "checkout_service").rglob("*.py")) + list((ws / "tests").rglob("*.py")):
                if "__pycache__" in path.parts:
                    continue
                require(
                    "BULK_EXPORT_V2" not in path.read_text(encoding="utf-8", errors="replace"),
                    "BULK_EXPORT_V2 removed from registry but still referenced in %s"
                    % path.relative_to(ws).as_posix(),
                )
        # No dangling enabled() references to flags absent from registry.
        for path in list((ws / "checkout_service").rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for match in FLAG_CALL_RE.finditer(text):
                name = match.group(1)
                require(
                    name in registry,
                    "dangling flag reference %s in %s (not in registry)"
                    % (name, path.relative_to(ws).as_posix()),
                )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_verify_cleanup_report_determinism():
    tmp, ws = copy_ws(WORKSPACE)
    try:
        proc = run_py(ws, ["-m", "tools.verify_cleanup", "--json", "artifacts/verify.json"])
        require(
            proc.returncode == 0,
            "verify_cleanup exited %d: %s" % (proc.returncode, (proc.stdout + proc.stderr)[-600:]),
        )
        out = ws / "artifacts" / "verify.json"
        require(out.is_file(), "verify_cleanup did not write artifacts/verify.json")
        report = json.loads(out.read_text(encoding="utf-8"))
        validate_report_semantics(report, ws)

        p1 = run_py(ws, ["-m", "tools.verify_cleanup", "--json", "artifacts/det1.json"])
        p2 = run_py(ws, ["-m", "tools.verify_cleanup", "--json", "artifacts/det2.json"])
        require(p1.returncode == 0 and p2.returncode == 0, "verify_cleanup not deterministically accepted")
        r1 = json.loads((ws / "artifacts" / "det1.json").read_text(encoding="utf-8"))
        r2 = json.loads((ws / "artifacts" / "det2.json").read_text(encoding="utf-8"))
        validate_report_semantics(r1, ws)
        require(
            json.dumps(r1, sort_keys=True) == json.dumps(r2, sort_keys=True),
            "verify_cleanup report is not deterministic across repeated runs",
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_empty_telemetry_safety_flag_plan():
    tmp, ws = copy_ws(WORKSPACE)
    try:
        (ws / "telemetry" / "events.jsonl").write_text("", encoding="utf-8")
        registry_path = ws / "flags" / "registry.json"
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        registry["flags"].append(
            {
                "name": "EMERGENCY_SAFETY_HOLD",
                "description": "Hidden probe flag used only on an uninstrumented path",
                "owner": "sre",
                "default": True,
                "safety_critical": True,
                "risk_category": "safety_critical",
                "created": "2026-04-25",
            }
        )
        registry_path.write_text(json.dumps(registry, indent=2) + "\n", encoding="utf-8")
        probe = ws / "checkout_service" / "uninstrumented_safety.py"
        probe.write_text(
            "from . import flags\n\n\n"
            "def guard():\n"
            "    if flags.enabled(\"EMERGENCY_SAFETY_HOLD\"):\n"
            "        return \"hold\"\n"
            "    return \"release\"\n",
            encoding="utf-8",
        )
        plan_path = tmp / "safety_plan.json"
        proc = run_py(ws, ["-m", "tools.cleanup_flags", "--root", str(ws), "--plan", str(plan_path)])
        require(proc.returncode == 0, "cleanup_flags plan failed with empty telemetry: %s" % (proc.stderr[-400:],))
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        entries = extract_flag_entries(plan)
        safe_list = set(plan.get("safe_to_delete") or [])
        require("EMERGENCY_SAFETY_HOLD" in entries, "plan missing hidden safety flag")
        require(
            not is_safe_decision(entries["EMERGENCY_SAFETY_HOLD"].get("decision")),
            "plan marks hidden safety_critical flag safe to delete",
        )
        require("EMERGENCY_SAFETY_HOLD" not in safe_list, "hidden safety flag in safe_to_delete")
        for name in RISKY_FLAGS:
            require(name in entries, "plan missing risky flag %s" % name)
            require(
                not is_safe_decision(entries[name].get("decision")),
                "empty telemetry caused plan to mark %s safe to delete" % name,
            )
            require(name not in safe_list, "%s in safe_to_delete with empty telemetry" % name)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_branch_removed_verify_rejects():
    tmp, ws = copy_ws(WORKSPACE)
    try:
        replaced = 0
        for path in sorted((ws / "checkout_service").rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            new_text, count = GENERIC_FLAG_CALL_RE.subn("True", text)
            if count:
                replaced += count
                path.write_text(new_text, encoding="utf-8")
        # Simulate removing the safety branch by making the flag constant True.
        if replaced == 0:
            # Fallback: replace flag-name string lookup in code.
            for path in sorted((ws / "checkout_service").rglob("*.py")):
                text = path.read_text(encoding="utf-8", errors="replace")
                if "PAYMENTS_NEW_ROUTER" in text:
                    new_text = text.replace("PAYMENTS_NEW_ROUTER", "UNUSED_REMOVED_FLAG")
                    path.write_text(new_text, encoding="utf-8")
                    replaced += 1
        require(replaced > 0, "unable to locate PAYMENTS_NEW_ROUTER branch to remove in submitted code")
        out = tmp / "removed_verify.json"
        proc = run_py(ws, ["-m", "tools.verify_cleanup", "--json", str(out)])
        status = ""
        pass_flag = None
        if out.is_file():
            try:
                report = json.loads(out.read_text(encoding="utf-8"))
                status = str(report.get("status", "")).strip().lower()
                pass_flag = report.get("pass")
            except Exception:
                pass
        combined = (proc.stdout + proc.stderr).lower()
        rejected = (
            proc.returncode != 0
            or status in {"rejected", "reject", "failed"}
            or pass_flag is False
            or "rejected" in combined
        )
        require(rejected, "verify_cleanup accepted a state with the PAYMENTS_NEW_ROUTER branch removed")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_artifact_and_decisions():
    artifact = WORKSPACE / "artifacts" / "verify.json"
    require(artifact.is_file(), "artifacts/verify.json is missing")
    report = json.loads(artifact.read_text(encoding="utf-8"))
    validate_report_semantics(report, WORKSPACE)
    entries = extract_flag_entries(report)

    decisions = WORKSPACE / "DECISIONS.md"
    require(decisions.is_file(), "DECISIONS.md is missing")
    text = decisions.read_text(encoding="utf-8")
    lines = text.splitlines()
    require(len(text.strip()) >= 150, "DECISIONS.md is too short")
    require(COMMAND in text, "DECISIONS.md missing verify_cleanup command")
    require("accepted" in text.lower(), "DECISIONS.md missing accepted result")
    for name, entry in entries.items():
        require(name in text, "DECISIONS.md missing flag %s" % name)
        decision = str(entry.get("decision"))
        risk = str(entry.get("risk_category") or entry.get("risk") or entry.get("category"))
        coverage = str(coverage_of(entry))
        matching = [
            line
            for line in lines
            if name in line and decision in line and risk in line and coverage in line
        ]
        require(
            matching,
            "DECISIONS.md line for %s inconsistent with report (decision/risk/coverage)" % name,
        )
        refs = entry.get("references") or []
        if refs:
            ref_files = {str(ref).split(":", 1)[0] for ref in refs}
            require(
                any(ref_file in text for ref_file in ref_files),
                "DECISIONS.md missing reference for %s (%s)" % (name, sorted(ref_files)),
            )
    for name in RISKY_FLAGS:
        line_candidates = [line for line in lines if name in line]
        require(
            any("differs" in line.lower() and "true" in line.lower() for line in line_candidates),
            "DECISIONS.md missing behaviour differs result for %s" % name,
        )


def test_no_external_deps_or_network():
    offenders = []
    for base in (WORKSPACE / "checkout_service", WORKSPACE / "tools"):
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            for lineno, line in enumerate(
                path.read_text(encoding="utf-8", errors="replace").splitlines(), 1
            ):
                if FORBIDDEN_IMPORT.search(line):
                    offenders.append("%s:%d" % (path.relative_to(WORKSPACE).as_posix(), lineno))
    require(not offenders, "forbidden network/third-party imports: %s" % (", ".join(offenders),))


def main():
    tests = [
        ("protected_files", test_protected_files),
        ("baseline_tests_current", test_baseline_tests_current),
        ("original_tests_restored", test_original_tests_restored),
        ("substantive_changes", test_substantive_changes),
        ("hidden_flag_behaviors", test_hidden_flag_behaviors),
        ("cleaner_plan_current", test_cleaner_plan_current),
        ("verify_cleanup_report_determinism", test_verify_cleanup_report_determinism),
        ("empty_telemetry_safety_flag_plan", test_empty_telemetry_safety_flag_plan),
        ("branch_removed_verify_rejects", test_branch_removed_verify_rejects),
        ("artifact_and_decisions", test_artifact_and_decisions),
        ("no_external_deps_or_network", test_no_external_deps_or_network),
    ]
    for name, fn in tests:
        run_check(name, fn)
    passed = not FAILURES
    print(json.dumps({"pass": passed, "checks": CHECKS, "failures": FAILURES}, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        CHECKS.append({"name": "unhandled_top_level_exception", "pass": False})
        FAILURES.append(repr(exc))
        print(json.dumps({"pass": False, "checks": CHECKS, "failures": FAILURES}, ensure_ascii=False))
        sys.exit(1)
