"""Read-only flag cleanup planner (previous version)."""

import argparse
import json
from pathlib import Path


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


def analyze(root):
    base = Path(root).resolve()
    registry = json.loads((base / "flags" / "registry.json").read_text(encoding="utf-8"))
    events = _load_events(base / "telemetry" / "events.jsonl")
    plan_flags = {}
    safe_to_delete = []
    retain = []
    for item in registry.get("flags", []):
        name = item["name"]
        count = sum(1 for event in events if _event_mentions_flag(event, name))
        # BUG: treats zero sampled telemetry as proof that the flag is dead,
        # ignoring static references, test coverage, and safety markers.
        if count == 0:
            decision = "safe_to_delete"
            reason = "no_recent_telemetry"
        else:
            decision = "retain"
            reason = "active_telemetry"
        plan_flags[name] = {
            "decision": decision,
            "reason": reason,
            "risk_category": item.get("risk_category", "unknown"),
            "safety_critical": bool(item.get("safety_critical", False)),
            "telemetry_events": count,
            "references": [],
            "coverage_status": "observed" if count else "not_observed",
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
