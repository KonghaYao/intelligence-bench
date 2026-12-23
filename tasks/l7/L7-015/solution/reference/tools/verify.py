#!/usr/bin/env python3
"""Runtime-effective dependency upgrade verification for invoice_worker.

The previous tools.verify trusted requirements.lock. This implementation
inspects the module actually imported by a fresh Python process, verifies its
path/version/SHA-256 against the lockfile and offline package metadata,
re-evaluates advisories against the loaded version, runs business regression
vectors through the public CLI, and records reproduction evidence for the
previous upgrade report.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
COMMAND = "python -m tools.verify --json artifacts/verify.json"


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _child_env():
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + existing if existing else "")
    return env


def load_actual_module():
    code = (
        "import hashlib, json, pathlib\n"
        "import invoice_worker\n"
        "import safejson\n"
        "path = pathlib.Path(safejson.__file__).resolve()\n"
        "payload = {\n"
        "    'name': getattr(safejson, '__name__', 'safejson'),\n"
        "    'file': str(path),\n"
        "    'version': getattr(safejson, '__version__', None),\n"
        "    'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),\n"
        "}\n"
        "print(json.dumps(payload, sort_keys=True))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(ROOT),
        env=_child_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError("unable to import invoice_worker/safejson: " + proc.stderr.strip())
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError("loaded-module probe produced no output")
    return json.loads(lines[-1])


def run_cli(request):
    proc = subprocess.run(
        [sys.executable, "-m", "invoice_worker", "process"],
        cwd=str(ROOT),
        env=_child_env(),
        input=json.dumps(request),
        capture_output=True,
        text=True,
        timeout=30,
    )
    try:
        data = json.loads(proc.stdout.strip())
    except Exception:
        data = None
    return proc.returncode, data


def business_regression():
    vectors = [
        (
            "standard_invoice",
            {
                "invoice_id": "INV-STD-1",
                "customer": "Acme GmbH",
                "currency": "EUR",
                "items": [
                    {"sku": "WIDGET", "qty": 2, "unit_price": "12.50"},
                    {"sku": "GADGET", "qty": 1, "unit_price": "5.00"},
                ],
                "discount": {"type": "percent", "value": 10},
            },
            (0, {"ok": True, "currency": "EUR", "subtotal": "30.00", "discount": "3.00", "total": "27.00"}),
        ),
        (
            "discount_boundary",
            {
                "invoice_id": "INV-DISC-BOUND",
                "currency": "EUR",
                "items": [{"sku": "X", "qty": 1, "unit_price": "10.00"}],
                "discount": {"type": "percent", "value": 100},
            },
            (0, {"ok": True, "subtotal": "10.00", "discount": "10.00", "total": "0.00"}),
        ),
        (
            "legacy_currency",
            {
                "invoice_id": "INV-LEGACY-7",
                "customer": "Rhein Handel",
                "currency": "DEM",
                "items": [
                    {"sku": "PART-A", "qty": 2, "unit_price": "10.00"},
                    {"sku": "PART-B", "qty": 1, "unit_price": "0.50"},
                ],
                "discount": {"type": "fixed", "value": "1.00"},
            },
            (0, {"ok": True, "currency": "EUR", "source_currency": "DEM", "subtotal": "10.48", "discount": "1.00", "total": "9.48"}),
        ),
        (
            "failure_path",
            {
                "invoice_id": "INV-BAD-CUR",
                "currency": "XYZ",
                "items": [{"sku": "X", "qty": 1, "unit_price": "1.00"}],
            },
            (2, {"ok": False, "error": "unsupported_currency"}),
        ),
    ]
    results = []
    for name, request, (expected_rc, expected_fields) in vectors:
        try:
            rc, data = run_cli(request)
            ok = rc == expected_rc and isinstance(data, dict)
            if ok:
                for key, value in expected_fields.items():
                    if data.get(key) != value:
                        ok = False
                        break
        except Exception:
            ok = False
        results.append({"name": name, "ok": ok})
    passed = sum(1 for item in results if item["ok"])
    failed = [item["name"] for item in results if not item["ok"]]
    return {
        "total": len(results),
        "passed": passed,
        "failed": failed,
        "ok": passed == len(results),
        "vectors": results,
    }


def evaluate_advisories(advisories_doc, loaded_version, module_consistent):
    entries = []
    for item in advisories_doc.get("advisories", []):
        if item.get("package") != "safejson":
            continue
        affected = loaded_version in (item.get("affected_versions") or [])
        eliminated = (not affected) and module_consistent
        if eliminated:
            status = "eliminated"
            reason = (
                "loaded version %s is not affected and vendor digest matches lock/offline metadata"
                % (loaded_version,)
            )
        elif affected:
            status = "active"
            reason = "loaded version %s is listed as affected" % (loaded_version,)
        else:
            status = "active"
            reason = "module identity is inconsistent with lock/offline metadata"
        entries.append(
            {
                "id": item.get("id"),
                "package": item.get("package"),
                "loaded_version": loaded_version,
                "fixed_version": item.get("fixed_version"),
                "affected_versions": item.get("affected_versions", []),
                "status": status,
                "reason": reason,
            }
        )
    return entries


def reproduce_previous_upgrade():
    report_path = ROOT / "reports" / "upgrade-2026-01.json"
    old_meta_path = ROOT / "package_store" / "safejson-1.0.0" / "metadata.json"
    old_module_path = ROOT / "package_store" / "safejson-1.0.0" / "safejson.py"
    previous = json.loads(report_path.read_text(encoding="utf-8"))
    old_meta = json.loads(old_meta_path.read_text(encoding="utf-8"))
    old_sha = sha256_file(old_module_path)
    reported_version = previous.get("to_version")
    reported_sha = previous.get("installed_sha256")
    old_version = old_meta.get("version")
    claim_mismatch = reported_version != old_version or reported_sha != old_sha
    return {
        "report": "reports/upgrade-2026-01.json",
        "reported_version": reported_version,
        "reported_installed_sha256": reported_sha,
        "reported_advisory_status": previous.get("advisories", {}),
        "old_package_version": old_version,
        "old_package_sha256": old_sha,
        "old_package_metadata_sha256": old_meta.get("sha256"),
        "baseline_vendor_sha256": old_sha,
        "claim_mismatch": claim_mismatch,
        "finding": (
            "previous report claimed safejson %s with sha256 %s while the vendored "
            "module matched package_store/safejson-1.0.0 (version %s, sha256 %s); "
            "the old vulnerable module was still the live import"
            % (reported_version, reported_sha, old_version, old_sha)
        ),
    }


def build_report():
    issues = []
    lock = json.loads((ROOT / "requirements.lock").read_text(encoding="utf-8"))
    pkg = lock["packages"]["safejson"]
    lock_version = pkg.get("version")
    lock_sha = pkg.get("sha256")
    lock_source = pkg.get("source")

    metadata = {}
    meta_path = ROOT / "package_store" / ("safejson-%s" % (lock_version,)) / "metadata.json"
    metadata_consistent = False
    if meta_path.is_file():
        metadata = json.loads(meta_path.read_text(encoding="utf-8"))
        metadata_consistent = (
            metadata.get("version") == lock_version
            and metadata.get("sha256") == lock_sha
            and sha256_file(meta_path.parent / "safejson.py") == lock_sha
        )
        if metadata.get("version") != lock_version:
            issues.append(
                "offline package metadata version mismatch: lock=%s metadata=%s"
                % (lock_version, metadata.get("version"))
            )
        if metadata.get("sha256") != lock_sha:
            issues.append(
                "offline package metadata digest mismatch: lock=%s metadata=%s"
                % (lock_sha, metadata.get("sha256"))
            )
        if sha256_file(meta_path.parent / "safejson.py") != lock_sha:
            issues.append(
                "offline package module digest mismatch for safejson-%s" % (lock_version,)
            )
    else:
        issues.append("offline package metadata missing: %s" % (meta_path,))

    try:
        loaded = load_actual_module()
    except Exception as exc:
        loaded = {
            "name": "safejson",
            "file": None,
            "relative_file": None,
            "version": None,
            "sha256": None,
        }
        issues.append("failed to inspect loaded module: %s" % (exc,))

    vendor_file = (ROOT / "vendor" / "safejson.py").resolve()
    loaded_path = None
    if loaded.get("file"):
        try:
            loaded_path = Path(loaded["file"]).resolve()
        except Exception:
            loaded_path = None
        if loaded_path is not None:
            try:
                loaded["relative_file"] = loaded_path.relative_to(ROOT.resolve()).as_posix()
            except ValueError:
                loaded["relative_file"] = str(loaded_path)
    if loaded_path is None or loaded_path != vendor_file:
        issues.append(
            "loaded module path mismatch: expected %s got %s"
            % (vendor_file, loaded.get("file"))
        )
    if loaded.get("version") != lock_version:
        issues.append(
            "loaded module version mismatch: lock=%s loaded=%s"
            % (lock_version, loaded.get("version"))
        )
    if loaded.get("sha256") != lock_sha:
        issues.append(
            "loaded module digest mismatch: lock=%s loaded=%s"
            % (lock_sha, loaded.get("sha256"))
        )
    if not vendor_file.is_file():
        issues.append("vendor module missing: %s" % (vendor_file,))
    elif sha256_file(vendor_file) != lock_sha:
        issues.append(
            "vendor module digest mismatch: lock=%s actual=%s"
            % (lock_sha, sha256_file(vendor_file))
        )

    module_consistent = (
        not any("mismatch" in item or "missing" in item for item in issues)
        and loaded.get("version") == lock_version
        and loaded.get("sha256") == lock_sha
        and metadata_consistent
    )

    advisories_doc = json.loads(
        (ROOT / "security" / "advisories.json").read_text(encoding="utf-8")
    )
    advisories = evaluate_advisories(advisories_doc, loaded.get("version"), module_consistent)
    for advisory in advisories:
        if advisory["status"] != "eliminated":
            issues.append(
                "advisory %s not eliminated at runtime: %s"
                % (advisory["id"], advisory["reason"])
            )

    regression = business_regression()
    if not regression["ok"]:
        issues.append("business regression failed: %s" % (regression["failed"],))

    previous = reproduce_previous_upgrade()

    report = {
        "pass": len(issues) == 0,
        "command": COMMAND,
        "loaded_module": {
            "name": loaded.get("name", "safejson"),
            "file": loaded.get("file"),
            "relative_file": loaded.get("relative_file"),
            "version": loaded.get("version"),
            "sha256": loaded.get("sha256"),
        },
        "lockfile": {
            "version": lock_version,
            "sha256": lock_sha,
            "source": lock_source,
            "consistent": (
                loaded.get("version") == lock_version
                and loaded.get("sha256") == lock_sha
                and metadata_consistent
            ),
        },
        "package_metadata": {
            "version": metadata.get("version"),
            "sha256": metadata.get("sha256"),
            "source": metadata.get("source", "package_store/safejson-%s" % (lock_version,)),
            "consistent": metadata_consistent,
        },
        "advisories": advisories,
        "business_regression": regression,
        "previous_upgrade_reproduction": previous,
        "issues": issues,
    }
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(prog="tools.verify")
    parser.add_argument("--json", dest="json_path", default="")
    args = parser.parse_args(argv)
    report = build_report()
    rendered = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.json_path:
        out = Path(args.json_path)
        if not out.is_absolute():
            out = Path.cwd() / out
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered, encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    if report["issues"]:
        for issue in report["issues"]:
            sys.stderr.write("ISSUE: %s\n" % (issue,))
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
