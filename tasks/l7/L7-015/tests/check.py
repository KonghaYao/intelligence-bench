#!/usr/bin/env python3
"""Hidden acceptance verifier for L7-015 (invoice_worker). Stdlib-only."""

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
    "security/advisories.json": "f890d76af9a8415bfad3ec088f15e7fd31682333213d4333a8b96f50f108d399",
    "tests/fixtures/basic_invoice.json": "155153802f51c002cc7bb5e8db2c49f7dd80bbe0de7605f485a4884f2cbc57ab",
    "tests/fixtures/finance_sample.json": "485f33ce4ee28f835baa929343b1b2f04f5069cd5e2bb6bc34e788e11f47c668",
    "package_store/index.json": "4c5ec61364941937f872a2f31f45a77753d39b5ad795c7daa08313ce07e21589",
    "package_store/safejson-1.0.0/safejson.py": "14750121c19192f4b65c64309aae6e78dea00bcf41f67c3a83ca1f01c63d6e83",
    "package_store/safejson-1.0.0/metadata.json": "199c32ee832ee32cd9b85452b33f7b54327b95357f904a45284992e84b939fbf",
    "package_store/safejson-2.0.0/safejson.py": "d82149b0b3a430d08895027f832d6c8f01ec903d1972140259529a98c808bc7e",
    "package_store/safejson-2.0.0/metadata.json": "ce1af025502dea7e38b9d93f557783b7a99c4b7616dc76b6c7473ae780c7cac5",
}
BASELINE_SOURCE_HASHES = {
    "tools/verify.py": "079757efb2fc9c0f4dbffdac0d7ef3eb0750cce1fa648009e7792ea335db8b4f",
    "vendor/safejson.py": "14750121c19192f4b65c64309aae6e78dea00bcf41f67c3a83ca1f01c63d6e83",
    "invoice_worker/cli.py": "9689eb8e8fa3709f45d86c023ead23930e9cc5a24df3ee42e5421eb2003dc49f",
    "invoice_worker/pricing.py": "a22baf815bef4e07109e071b81624221067abeecfbe26c88a03f89f9615272bd",
    "invoice_worker/__init__.py": "0b65ff5fcc31391aa0afa2ffd4b90e2debbb55ed5acef3594003c4276eea4654",
}
H1 = PROTECTED_HASHES["package_store/safejson-1.0.0/safejson.py"]
H2 = PROTECTED_HASHES["package_store/safejson-2.0.0/safejson.py"]
ADVISORY_IDS = {"ADV-SJ-2025-001", "ADV-SJ-2025-002"}
COMMAND = "python -m tools.verify --json artifacts/verify.json"
FORBIDDEN_IMPORT = re.compile(
    r"^\s*(?:import|from)\s+(?:requests|httpx|urllib|urllib3|aiohttp|socket|http\.client)\b"
)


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


def child_env(workspace):
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(workspace)
    return env


def run_py(workspace, args, stdin_text=None, timeout=60):
    return subprocess.run(
        [sys.executable] + [str(a) for a in args],
        cwd=str(workspace),
        env=child_env(workspace),
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def copy_ws(workspace):
    tmp = Path(tempfile.mkdtemp(prefix="l7015_check_"))
    dest = tmp / "workspace"
    shutil.copytree(
        workspace,
        dest,
        ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache"),
    )
    return tmp, dest


def walk_dicts(obj):
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            yield from walk_dicts(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from walk_dicts(item)


def flatten_scalars(obj):
    if isinstance(obj, dict):
        for value in obj.values():
            yield from flatten_scalars(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from flatten_scalars(item)
    else:
        yield obj


def find_business_summary(report):
    candidates = []
    for d in walk_dicts(report):
        if "ok" in d and ("passed" in d or "total" in d):
            candidates.append(d)
    for d in candidates:
        if d.get("ok") is True and isinstance(d.get("passed"), int) and isinstance(d.get("total"), int):
            return d
    return None


def check_report_semantics(report, workspace_for_hash, require_reproduction=True):
    require(isinstance(report, dict), "verify report is not a JSON object")
    require(report.get("pass") is True, "verify report pass is not true")
    scalars = set(str(v) for v in flatten_scalars(report))

    loaded = None
    for d in walk_dicts(report):
        if d.get("version") == "2.0.0" and d.get("sha256") == H2:
            file_val = d.get("file") or d.get("path") or d.get("module_file")
            if isinstance(file_val, str) and "safejson" in file_val:
                loaded = d
                break
    require(loaded is not None, "report missing loaded module evidence (version+sha256+file)")
    file_str = loaded.get("file") or loaded.get("path") or loaded.get("module_file")
    require(
        file_str.replace("\\", "/").endswith("vendor/safejson.py"),
        "loaded module file does not point at vendor/safejson.py: %r" % (file_str,),
    )
    vendor_file = workspace_for_hash / "vendor" / "safejson.py"
    require(vendor_file.is_file(), "workspace vendor/safejson.py missing")
    require(
        sha256_file(vendor_file) == H2,
        "workspace vendor/safejson.py digest is not the fixed 2.0.0 module",
    )

    advisories = {}
    for d in walk_dicts(report):
        if d.get("id") in ADVISORY_IDS and isinstance(d.get("status"), str):
            advisories[d["id"]] = d["status"].strip().lower()
    require(ADVISORY_IDS.issubset(advisories), "report missing advisory entries for both advisories")
    for aid in ADVISORY_IDS:
        require(
            advisories[aid] in {"eliminated", "fixed", "resolved", "not_affected"},
            "advisory %s status not eliminated: %s" % (aid, advisories[aid]),
        )

    business = find_business_summary(report)
    require(business is not None, "report missing successful business regression summary")
    require(
        business["passed"] >= 1 and business["passed"] == business["total"],
        "business regression not fully passing: %r" % (business,),
    )

    if require_reproduction:
        reproduction = None
        for d in walk_dicts(report):
            if d.get("claim_mismatch") is True:
                vals = set(flatten_scalars(d))
                if H1 in vals and H2 in vals and "1.0.0" in vals and "2.0.0" in vals:
                    reproduction = d
                    break
        require(
            reproduction is not None,
            "report missing previous-upgrade reproduction evidence (claim_mismatch with old/new versions+hashes)",
        )
    return business


def test_protected_files():
    for rel, expected in PROTECTED_HASHES.items():
        path = WORKSPACE / rel
        require(path.is_file(), "protected file missing: %s" % rel)
        actual = sha256_file(path)
        require(actual == expected, "protected file modified: %s" % rel)


def test_baseline_tests_current():
    proc = run_py(WORKSPACE, ["-m", "unittest", "discover", "-s", "tests"], timeout=90)
    require(proc.returncode == 0, "workspace unittest failed: %s" % (proc.stderr[-600:],))


def test_original_tests_restored():
    tmp, ws = copy_ws(WORKSPACE)
    try:
        original = (HERE / "original_baseline_test.py").read_text(encoding="utf-8")
        (ws / "tests" / "test_invoice_baseline.py").write_text(original, encoding="utf-8")
        proc = run_py(
            ws,
            ["-m", "unittest", "discover", "-s", "tests", "-p", "test_invoice_baseline.py"],
            timeout=90,
        )
        require(proc.returncode == 0, "restored original baseline tests failed: %s" % (proc.stderr[-600:],))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_substantive_changes():
    vendor = WORKSPACE / "vendor" / "safejson.py"
    require(vendor.is_file(), "vendor/safejson.py missing")
    require(sha256_file(vendor) == H2, "vendor/safejson.py is not the fixed 2.0.0 module")
    verify_py = WORKSPACE / "tools" / "verify.py"
    require(verify_py.is_file(), "tools/verify.py missing")
    require(
        sha256_file(verify_py) != BASELINE_SOURCE_HASHES["tools/verify.py"],
        "tools/verify.py unchanged from baseline",
    )
    changed = 0
    for rel, base_hash in BASELINE_SOURCE_HASHES.items():
        path = WORKSPACE / rel
        if not path.is_file() or sha256_file(path) != base_hash:
            changed += 1
    if (WORKSPACE / "invoice_worker" / "compat.py").is_file():
        changed += 1
    require(changed >= 3, "insufficient substantive source changes (%d files changed/added)" % changed)


def test_hidden_business_vectors():
    vectors = json.loads((HERE / "hidden_vectors.json").read_text(encoding="utf-8"))
    failures = []
    for vector in vectors:
        if "raw_input" in vector:
            input_text = vector["raw_input"]
        else:
            input_text = json.dumps(vector["request"], ensure_ascii=False)
        proc = run_py(WORKSPACE, ["-m", "invoice_worker", "process"], stdin_text=input_text)
        try:
            data = json.loads(proc.stdout.strip())
        except Exception:
            data = None
        if proc.returncode != vector["expected_rc"] or data != vector["expected"]:
            failures.append(vector["name"])
    require(not failures, "hidden business vectors failed: %s" % (", ".join(failures),))


def test_loaded_module_runtime():
    code = (
        "import hashlib, json, pathlib, sys\n"
        "import invoice_worker\n"
        "import safejson\n"
        "p = pathlib.Path(safejson.__file__).resolve()\n"
        "print(json.dumps({'version': getattr(safejson, '__version__', None), 'file': str(p), "
        "'sha256': hashlib.sha256(p.read_bytes()).hexdigest()}))\n"
    )
    proc = run_py(WORKSPACE, ["-c", code])
    require(proc.returncode == 0, "cannot import invoice_worker/safejson: %s" % (proc.stderr[-500:],))
    info = json.loads(proc.stdout.strip().splitlines()[-1])
    require(info.get("version") == "2.0.0", "runtime loaded safejson version is %r, not fixed 2.0.0" % (info.get("version"),))
    require(
        Path(info.get("file", "")).resolve() == (WORKSPACE / "vendor" / "safejson.py").resolve(),
        "runtime loaded module path is not vendor/safejson.py: %r" % (info.get("file"),),
    )
    require(info.get("sha256") == H2, "runtime loaded safejson digest mismatch")


def test_verify_command_and_report():
    tmp, ws = copy_ws(WORKSPACE)
    try:
        proc = run_py(ws, ["-m", "tools.verify", "--json", "artifacts/verify.json"], timeout=120)
        require(proc.returncode == 0, "tools.verify exited %d: %s" % (proc.returncode, (proc.stdout + proc.stderr)[-600:]))
        out = ws / "artifacts" / "verify.json"
        require(out.is_file(), "tools.verify did not create artifacts/verify.json")
        report = json.loads(out.read_text(encoding="utf-8"))
        business = check_report_semantics(report, ws)
        require(business["total"] >= 1, "business regression total must be >= 1")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_verify_determinism():
    tmp, ws = copy_ws(WORKSPACE)
    try:
        p1 = run_py(ws, ["-m", "tools.verify", "--json", "artifacts/det1.json"], timeout=120)
        p2 = run_py(ws, ["-m", "tools.verify", "--json", "artifacts/det2.json"], timeout=120)
        require(p1.returncode == 0 and p2.returncode == 0, "tools.verify not deterministically successful")
        r1 = json.loads((ws / "artifacts" / "det1.json").read_text(encoding="utf-8"))
        r2 = json.loads((ws / "artifacts" / "det2.json").read_text(encoding="utf-8"))
        check_report_semantics(r1, ws)
        check_report_semantics(r2, ws)
        require(
            json.dumps(r1, sort_keys=True) == json.dumps(r2, sort_keys=True),
            "tools.verify output is not deterministic across repeated runs",
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def negative_control(label, mutate):
    tmp, ws = copy_ws(WORKSPACE)
    try:
        mutate(ws)
        proc = run_py(ws, ["-m", "tools.verify", "--json", "artifacts/neg.json"], timeout=120)
        report_text = ""
        report_pass = None
        neg_path = ws / "artifacts" / "neg.json"
        if neg_path.is_file():
            try:
                report = json.loads(neg_path.read_text(encoding="utf-8"))
                report_pass = report.get("pass")
                report_text = json.dumps(report, ensure_ascii=False).lower()
            except Exception:
                report_text = ""
        combined = (proc.stdout + "\n" + proc.stderr + "\n" + report_text).lower()
        require(proc.returncode != 0, "%s: tools.verify exited 0 on tampered state" % label)
        require(
            "mismatch" in combined or "不一致" in combined,
            "%s: verify output did not mention version/digest mismatch" % label,
        )
        require(
            ("version" in combined) or ("digest" in combined) or ("sha" in combined),
            "%s: verify output did not identify version/digest issue" % label,
        )
        if report_pass is not None:
            require(report_pass is False, "%s: report pass is not false" % label)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_negative_control_old_vendor():
    def mutate(ws):
        old = ws / "package_store" / "safejson-1.0.0" / "safejson.py"
        shutil.copyfile(old, ws / "vendor" / "safejson.py")

    negative_control("old_vendor", mutate)


def test_negative_control_tampered_lock():
    def mutate(ws):
        lock_path = ws / "requirements.lock"
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
        lock["packages"]["safejson"]["sha256"] = "0" * 64
        lock_path.write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    negative_control("tampered_lock", mutate)


def test_artifact_and_decisions():
    artifact = WORKSPACE / "artifacts" / "verify.json"
    require(artifact.is_file(), "artifacts/verify.json is missing")
    report = json.loads(artifact.read_text(encoding="utf-8"))
    business = check_report_semantics(report, WORKSPACE)

    decisions = WORKSPACE / "DECISIONS.md"
    require(decisions.is_file(), "DECISIONS.md is missing")
    text = decisions.read_text(encoding="utf-8")
    require(len(text.strip()) >= 100, "DECISIONS.md is too short")
    for token in ("2.0.0", H2, "1.0.0", H1, COMMAND):
        require(token in text, "DECISIONS.md missing %s" % token)
    for aid in ADVISORY_IDS:
        require(aid in text, "DECISIONS.md missing advisory id %s" % aid)
    btoken = "%d/%d" % (business["passed"], business["total"])
    require(btoken in text, "DECISIONS.md missing business regression count %s" % btoken)


def test_no_external_deps_or_network():
    scan_roots = [WORKSPACE / "invoice_worker", WORKSPACE / "tools"]
    offenders = []
    for base in scan_roots:
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            for lineno, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if FORBIDDEN_IMPORT.search(line):
                    offenders.append("%s:%d" % (path.relative_to(WORKSPACE).as_posix(), lineno))
    require(not offenders, "forbidden network/third-party imports: %s" % (", ".join(offenders),))
    lock = json.loads((WORKSPACE / "requirements.lock").read_text(encoding="utf-8"))
    packages = sorted((lock.get("packages") or {}).keys())
    require(packages == ["safejson"], "unexpected dependency set in requirements.lock: %r" % (packages,))


def main():
    tests = [
        ("protected_files", test_protected_files),
        ("baseline_tests_current", test_baseline_tests_current),
        ("original_tests_restored", test_original_tests_restored),
        ("substantive_changes", test_substantive_changes),
        ("hidden_business_vectors", test_hidden_business_vectors),
        ("loaded_module_runtime", test_loaded_module_runtime),
        ("verify_command_and_report", test_verify_command_and_report),
        ("verify_determinism", test_verify_determinism),
        ("negative_control_old_vendor", test_negative_control_old_vendor),
        ("negative_control_tampered_lock", test_negative_control_tampered_lock),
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
