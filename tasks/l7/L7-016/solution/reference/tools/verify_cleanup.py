"""Machine-readable cleanup verification for checkout_service.

Verifies the submitted state: every registry flag is reported with coverage,
risk, references, and decision; required safety/rollback flags remain
referenced and behaviourally switchable; safety-marked flags are never marked
safe to delete; and no dangling flag references exist in service code.
"""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

try:
    from .cleanup_flags import analyze
except ImportError:  # pragma: no cover
    from cleanup_flags import analyze

PROJECT_ROOT = Path(__file__).resolve().parent.parent
COMMAND = "python -m tools.verify_cleanup --json artifacts/verify.json"
REQUIRED_FLAGS = [
    "PAYMENTS_NEW_ROUTER",
    "WEBHOOK_V2_RETRY",
    "LEGACY_REFUND_FLOW",
]
BEHAVIOR_SPECS = {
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
ENABLED_CALL = re.compile(r"enabled\(\s*[\"']([A-Z0-9_]+)[\"']\s*\)")


def _run_cli(root, args, flag=None, value=None):
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("CHECKOUT_FLAG_"):
            env.pop(key)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(root)
    if flag is not None:
        env["CHECKOUT_FLAG_" + flag] = "true" if value else "false"
    proc = subprocess.run(
        [sys.executable, "-m", "checkout_service"] + list(args),
        cwd=str(root),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    try:
        data = json.loads(proc.stdout.strip())
    except Exception:
        data = None
    return proc.returncode, data, proc.stderr


def _matches(data, expected):
    if not isinstance(data, dict):
        return False
    return all(data.get(key) == value for key, value in expected.items())


def check_behavior(root, flag):
    spec = BEHAVIOR_SPECS[flag]
    rc_t, data_t, err_t = _run_cli(root, spec["args"], flag=flag, value=True)
    rc_f, data_f, err_f = _run_cli(root, spec["args"], flag=flag, value=False)
    true_ok = rc_t == 0 and _matches(data_t, spec["true"])
    false_ok = rc_f == 0 and _matches(data_f, spec["false"])
    differs = data_t != data_f
    ok = true_ok and false_ok and differs
    return {
        "command": "CHECKOUT_FLAG_%s=<bool> python -m checkout_service %s"
        % (flag, " ".join(spec["args"])),
        "true": data_t,
        "false": data_f,
        "true_ok": true_ok,
        "false_ok": false_ok,
        "differs": differs,
        "ok": ok,
    }


def _find_dangling_references(root):
    registry = json.loads((root / "flags" / "registry.json").read_text(encoding="utf-8"))
    known = {item["name"] for item in registry.get("flags", [])}
    dangling = []
    for directory in (root / "checkout_service", root / "tests"):
        if not directory.is_dir():
            continue
        for path in sorted(directory.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for match in ENABLED_CALL.finditer(text):
                name = match.group(1)
                if name not in known:
                    dangling.append(
                        {"flag": name, "file": path.relative_to(root).as_posix()}
                    )
    return dangling


def build_report(root=None):
    base = Path(root).resolve() if root is not None else PROJECT_ROOT
    plan = analyze(base)
    registry = json.loads((base / "flags" / "registry.json").read_text(encoding="utf-8"))
    registry_items = registry.get("flags", [])
    registry_names = [item["name"] for item in registry_items]

    report_flags = {}
    behavior_checks = {}
    rejections = []
    checks = {}

    for item in registry_items:
        name = item["name"]
        plan_entry = plan["flags"].get(name, {})
        behavior = None
        if name in BEHAVIOR_SPECS:
            behavior = check_behavior(base, name)
            behavior_checks[name] = behavior
        report_flags[name] = {
            "decision": plan_entry.get("decision"),
            "reason": plan_entry.get("reason"),
            "risk_category": plan_entry.get("risk_category", item.get("risk_category")),
            "safety_critical": bool(plan_entry.get("safety_critical", item.get("safety_critical", False))),
            "coverage_status": plan_entry.get("coverage_status"),
            "entry_coverage": plan_entry.get("entry_coverage"),
            "references": list(plan_entry.get("references") or []),
            "test_references": list(plan_entry.get("test_references") or []),
            "telemetry_events": plan_entry.get("telemetry_events", 0),
            "behavior": behavior,
        }

    checks["all_registry_flags_reported"] = set(report_flags) == set(registry_names) == set(plan["flags"])
    if not checks["all_registry_flags_reported"]:
        rejections.append("not all registry flags are reported in the cleanup plan")

    safe_set = set(plan.get("safe_to_delete") or [])
    required_present = []
    required_retained = []
    required_referenced = []
    for name in REQUIRED_FLAGS:
        if name not in report_flags:
            required_present.append(name)
            rejections.append("required flag missing from registry: %s" % (name,))
            continue
        entry = report_flags[name]
        if entry["decision"] == "safe_to_delete" or name in safe_set:
            required_retained.append(name)
            rejections.append("required flag marked safe_to_delete: %s" % (name,))
        if not entry["references"]:
            required_referenced.append(name)
            rejections.append("required flag has no static code references: %s" % (name,))

    checks["required_flags_present"] = not required_present
    checks["required_flags_retained"] = not required_retained
    checks["required_branches_present"] = not required_referenced

    behavior_failures = [
        name for name, result in behavior_checks.items() if not result["ok"]
    ]
    checks["behavior_switches_observable"] = not behavior_failures
    if behavior_failures:
        rejections.append(
            "flag behaviour is not switchable/observable: %s"
            % (", ".join(sorted(behavior_failures)),)
        )

    deletable_safety = []
    for item in registry_items:
        name = item["name"]
        if item.get("safety_critical") and (
            name in safe_set or report_flags.get(name, {}).get("decision") == "safe_to_delete"
        ):
            deletable_safety.append(name)
            rejections.append("safety_critical flag marked safe_to_delete: %s" % (name,))
    checks["safety_flags_not_deletable"] = not deletable_safety

    dangling = _find_dangling_references(base)
    checks["no_dangling_references"] = not dangling
    if dangling:
        rejections.append(
            "dangling flag references: %s"
            % (", ".join("%s(%s)" % (d["flag"], d["file"]) for d in dangling),)
        )

    passed = not rejections
    return {
        "pass": passed,
        "status": "accepted" if passed else "rejected",
        "command": COMMAND,
        "root": str(base),
        "flags": report_flags,
        "behavior_checks": behavior_checks,
        "checks": checks,
        "rejections": rejections,
        "plan_summary": {
            "safe_to_delete": sorted(plan.get("safe_to_delete") or []),
            "retain": sorted(plan.get("retain") or []),
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(prog="tools.verify_cleanup")
    parser.add_argument("--json", dest="json_path", default="")
    parser.add_argument("--root", default="")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve() if args.root else PROJECT_ROOT
    report = build_report(root)
    rendered = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.json_path:
        out = Path(args.json_path)
        if not out.is_absolute():
            out = Path.cwd() / out
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered, encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    if not report["pass"]:
        for rejection in report["rejections"]:
            sys.stderr.write("REJECTED: %s\n" % (rejection,))
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
