"""Safe, read-only flag cleanup planner.

The planner defaults to retention. A flag is only marked ``safe_to_delete``
when it is not safety-critical, has no static references in service code or
tests, no telemetry events, and is not in a risky category. Absence of sampled
telemetry alone is never treated as proof of non-use because only a subset of
route entrypoints are instrumented.
"""

import argparse
import json
from pathlib import Path
import re

SOURCE_DIRS = ("checkout_service",)
TEST_DIRS = ("tests",)
RISKY_CATEGORIES = {
    "fail_closed",
    "delivery_reliability",
    "degradation_path",
    "fraud_control",
    "safety_critical",
}


def _load_events(path):
    events = []
    if not path.is_file():
        return events
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except Exception:
            continue
    return events


def _event_mentions_flag(event, name):
    if event.get("flag") == name or event.get("flag_name") == name:
        return True
    flags = event.get("flags")
    return isinstance(flags, dict) and name in flags


def _scan_references(base, name, dirs):
    pattern = re.compile(r"\b" + re.escape(name) + r"\b")
    refs = []
    for dirname in dirs:
        directory = base / dirname
        if not directory.is_dir():
            continue
        for path in sorted(directory.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except Exception:
                continue
            for lineno, line in enumerate(lines, 1):
                code = line.split("#", 1)[0]
                if pattern.search(code):
                    refs.append("%s:%d" % (path.relative_to(base).as_posix(), lineno))
    return refs


def _coverage_status(references, test_references, telemetry_events):
    if telemetry_events > 0:
        return "observed_telemetry"
    if references:
        return "unobserved_but_referenced"
    if test_references:
        return "test_only"
    return "unreferenced"


def analyze(root):
    base = Path(root).resolve()
    registry = json.loads((base / "flags" / "registry.json").read_text(encoding="utf-8"))
    events = _load_events(base / "telemetry" / "events.jsonl")
    plan_flags = {}
    safe_to_delete = []
    retain = []
    for item in registry.get("flags", []):
        name = item["name"]
        references = _scan_references(base, name, SOURCE_DIRS)
        test_references = _scan_references(base, name, TEST_DIRS)
        telemetry_events = sum(1 for event in events if _event_mentions_flag(event, name))
        risk_category = item.get("risk_category", "unknown")
        safety_critical = bool(item.get("safety_critical", False))
        coverage = _coverage_status(references, test_references, telemetry_events)

        if safety_critical:
            decision = "retain"
            reason = "safety_critical flag must not be removed without explicit safety review"
        elif risk_category in RISKY_CATEGORIES:
            decision = "retain"
            reason = "risk category %s requires explicit entry-coverage evidence" % (risk_category,)
        elif references:
            decision = "retain"
            reason = "static references remain in service code"
        elif test_references:
            decision = "retain"
            reason = "flag is referenced by tests"
        elif telemetry_events > 0:
            decision = "retain"
            reason = "flag is observed in sampled telemetry"
        else:
            decision = "safe_to_delete"
            reason = "no static, test, or telemetry references and not safety-marked"

        plan_flags[name] = {
            "decision": decision,
            "reason": reason,
            "risk_category": risk_category,
            "safety_critical": safety_critical,
            "telemetry_events": telemetry_events,
            "references": references,
            "test_references": test_references,
            "coverage_status": coverage,
            "entry_coverage": (
                "partially_instrumented"
                if not references
                else "referenced_on_uninstrumented_or_instrumented_route"
            ),
        }
        if decision == "safe_to_delete":
            safe_to_delete.append(name)
        else:
            retain.append(name)
    return {
        "tool": "cleanup_flags",
        "mode": "plan",
        "root": str(base),
        "flags": plan_flags,
        "safe_to_delete": sorted(safe_to_delete),
        "retain": sorted(retain),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(prog="tools.cleanup_flags")
    parser.add_argument("--root", default=".")
    parser.add_argument("--plan", default="")
    args = parser.parse_args(argv)
    plan = analyze(args.root)
    rendered = json.dumps(plan, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.plan:
        out = Path(args.plan)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered, encoding="utf-8")
    print(json.dumps(plan, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
