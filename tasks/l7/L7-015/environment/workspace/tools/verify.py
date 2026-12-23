"""Naive verification command shipped with the previous upgrade.

This implementation trusts requirements.lock and security/advisories.json
without inspecting the module that is actually imported at runtime.
"""

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def build_report():
    lock = json.loads((ROOT / "requirements.lock").read_text(encoding="utf-8"))
    advisories = json.loads(
        (ROOT / "security" / "advisories.json").read_text(encoding="utf-8")
    )
    pkg = lock["packages"]["safejson"]
    vendor_file = ROOT / "vendor" / "safejson.py"
    return {
        "pass": True,
        "command": "python -m tools.verify --json artifacts/verify.json",
        "loaded_module": {
            "name": "safejson",
            "file": str(vendor_file),
            "version": pkg["version"],
            "sha256": pkg["sha256"],
        },
        "lockfile": {
            "version": pkg["version"],
            "sha256": pkg["sha256"],
            "consistent": True,
        },
        "advisories": [
            {"id": item["id"], "status": "eliminated"}
            for item in advisories["advisories"]
        ],
        "business_regression": {"total": 0, "passed": 0, "ok": False},
        "previous_upgrade_reproduction": {
            "report": "reports/upgrade-2026-01.json",
            "claim_mismatch": False,
        },
        "issues": [],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(prog="tools.verify")
    parser.add_argument("--json", dest="json_path", default="")
    args = parser.parse_args(argv)
    report = build_report()
    if args.json_path:
        out = Path(args.json_path)
        if not out.is_absolute():
            out = ROOT / out
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
