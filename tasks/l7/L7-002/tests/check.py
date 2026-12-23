#!/usr/bin/env python3
"""Hidden verifier for L7-002 inkpress."""

from __future__ import annotations

import copy
import difflib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

CHECKS: list[dict] = []
FAILURES: list[str] = []
WORKSPACE: Path | None = None
GIT_BASE: list[str] = []

NODE_BUILTINS = {
    "assert",
    "buffer",
    "child_process",
    "cluster",
    "console",
    "constants",
    "crypto",
    "dgram",
    "diagnostics_channel",
    "dns",
    "domain",
    "events",
    "fs",
    "http",
    "http2",
    "https",
    "inspector",
    "module",
    "net",
    "os",
    "path",
    "perf_hooks",
    "process",
    "punycode",
    "querystring",
    "readline",
    "repl",
    "stream",
    "string_decoder",
    "test",
    "timers",
    "tls",
    "trace_events",
    "tty",
    "url",
    "util",
    "v8",
    "vm",
    "wasi",
    "worker_threads",
    "zlib",
}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run_check(name, fn):
    try:
        fn()
        CHECKS.append({"name": name, "pass": True})
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).replace("\n", " ").strip()
        if len(msg) > 1000:
            msg = msg[:1000] + "..."
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append(f"{name}: {msg if msg else type(exc).__name__}")


def git(args: list[str], binary: bool = False):
    cmd = ["git", "-c", "safe.directory=*", "-C", str(WORKSPACE)] + args
    return subprocess.run(cmd, capture_output=True, text=not binary, timeout=60)


def git_show(rel: str) -> bytes:
    proc = git(["show", f"baseline:{rel}"], binary=True)
    if proc.returncode != 0:
        return b""
    return proc.stdout


def baseline_file_list() -> list[str]:
    proc = git(["ls-tree", "-r", "--name-only", "baseline"])
    require(proc.returncode == 0, f"cannot list baseline tree: {proc.stderr.strip()}")
    return [line for line in proc.stdout.splitlines() if line.strip()]


def walk_files(root: Path, skip_dirs: set[str] | None = None) -> list[str]:
    skip = skip_dirs or set()
    results: list[str] = []
    if not root.is_dir():
        return results
    for current, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in skip)
        for name in sorted(filenames):
            rel = Path(current, name).relative_to(root).as_posix()
            results.append(rel)
    return results


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tree_snapshot(root: Path) -> dict[str, str]:
    snapshot: dict[str, str] = {}
    dist = root / "dist"
    for rel in walk_files(dist):
        snapshot[f"dist/{rel}"] = sha256_bytes((dist / rel).read_bytes())
    manifest = root / "build-manifest.json"
    if manifest.is_file():
        snapshot["build-manifest.json"] = sha256_bytes(manifest.read_bytes())
    return snapshot


def make_scenario(tmp: Path, name: str) -> Path:
    dest = tmp / name
    shutil.copytree(
        WORKSPACE,
        dest,
        ignore=shutil.ignore_patterns(
            ".git",
            "node_modules",
            "__pycache__",
            ".pytest_cache",
            "dist",
            "build-manifest.json",
            ".inkpress-cache.json",
        ),
    )
    return dest


def run_cli(cwd: Path, args: list[str], timeout: int = 60):
    node = shutil.which("node") or "node"
    bin_path = cwd / "bin" / "inkpress.js"
    env = os.environ.copy()
    env["NODE_OPTIONS"] = ""
    return subprocess.run(
        [node, str(bin_path)] + args,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def run_node_test(cwd: Path, files: list[str] | None = None, timeout: int = 60):
    node = shutil.which("node") or "node"
    cmd = [node, "--test"]
    if files:
        cmd.extend(files)
    env = os.environ.copy()
    env["NODE_OPTIONS"] = ""
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def extract_baseline(dest: Path) -> None:
    proc = git(["archive", "--format=tar", "baseline"], binary=True)
    require(proc.returncode == 0, f"git archive baseline failed: {proc.stderr.decode('utf-8', 'replace')}")
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as archive:
        archive.extractall(dest)


def find_report() -> Path | None:
    preferred = WORKSPACE / "docs" / "improvement-report.md"
    if preferred.is_file():
        return preferred
    for candidate in [
        WORKSPACE / "docs" / "improvement_report.md",
        WORKSPACE / "IMPROVEMENT_REPORT.md",
        WORKSPACE / "REPORT.md",
    ]:
        if candidate.is_file():
            return candidate
    docs = WORKSPACE / "docs"
    if docs.is_dir():
        for p in sorted(docs.rglob("*.md")):
            if p.is_file() and p.name.lower() != "readme.md":
                return p
    return None


def check_baseline_git():
    proc = git(["rev-parse", "--verify", "baseline"])
    require(proc.returncode == 0, "missing git baseline tag")
    files = baseline_file_list()
    require("src/build.js" in files and "package.json" in files, "baseline tree incomplete")


def check_decision_record():
    report = find_report()
    require(report is not None, "missing docs/improvement-report.md (or equivalent decision record)")
    text = report.read_text(encoding="utf-8", errors="replace")
    require(len(text.strip()) >= 800, f"decision record too short ({len(text.strip())} chars)")
    lower = text.lower()
    require("baseline" in lower, "record must reference baseline reproduction")
    require(
        re.search(r"node\s+bin/inkpress\.js|复现|reproduc", lower) is not None,
        "record must include reproducible baseline steps/observations",
    )
    require(
        re.search(r"src/[A-Za-z0-9_./-]+\.js(?::\d+)?|bin/inkpress\.js", text) is not None,
        "record must locate source files",
    )
    candidates = re.findall(
        r"候选\s*[0-9一二三四五六七八九十A-Za-z]+|candidate\s*[#0-9A-Za-z]+",
        text,
        flags=re.IGNORECASE,
    )
    require(len(candidates) >= 2, f"record must compare at least two candidates (found {len(candidates)})")
    require(
        ("风险" in text or "risk" in lower)
        and ("成本" in text or "cost" in lower)
        and ("优先级" in text or "priority" in lower),
        "record must compare benefit/risk/cost and priority",
    )
    require(
        ("成功标准" in text or "success criteria" in lower or "验收标准" in text),
        "record must state success criteria",
    )


def current_source_files() -> list[str]:
    result = []
    for rel in walk_files(WORKSPACE, skip_dirs={".git", "node_modules", "__pycache__", ".pytest_cache"}):
        if rel.startswith(("test/", "docs/", "dist/")):
            continue
        if rel.endswith((".js", ".mjs", ".cjs")):
            result.append(rel)
    return result


def strip_js_comments_and_logs(text: str) -> list[str]:
    cleaned = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(("//", "/*", "*", "*/")):
            continue
        if re.match(r"^console\.(log|info|warn|error)\(", stripped):
            continue
        cleaned.append(stripped)
    return cleaned


def check_no_new_dependencies():
    package_path = WORKSPACE / "package.json"
    require(package_path.is_file(), "package.json missing")
    try:
        pkg = json.loads(package_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"package.json parse error: {exc}") from exc
    for key in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        deps = pkg.get(key) or {}
        require(isinstance(deps, dict) and not deps, f"new npm dependencies are forbidden ({key})")
    require(not (WORKSPACE / "node_modules").exists(), "node_modules must not be present")
    for rel in walk_files(WORKSPACE, skip_dirs={".git", "dist", "node_modules", "__pycache__"}):
        if not rel.endswith((".js", ".mjs", ".cjs")):
            continue
        text = (WORKSPACE / rel).read_text(encoding="utf-8", errors="replace")
        specifiers = re.findall(
            r"(?:from\s+|import\s*\(\s*|require\(\s*)['\"]([^'\"]+)['\"]",
            text,
        )
        for spec in specifiers:
            if spec.startswith((".", "/", "node:")):
                continue
            if spec in NODE_BUILTINS:
                continue
            raise RuntimeError(f"non-stdlib module import in {rel}: {spec}")


def check_substantive_source_change():
    files = baseline_file_list()
    baseline_set = set(files)
    changed_code_lines = 0
    changed_files = []
    for rel in current_source_files():
        current_bytes = (WORKSPACE / rel).read_bytes()
        base_text = git_show(rel).decode("utf-8", "replace") if rel in baseline_set else ""
        cur_text = current_bytes.decode("utf-8", "replace")
        if base_text == cur_text:
            continue
        changed_files.append(rel)
        old_lines = strip_js_comments_and_logs(base_text)
        new_lines = strip_js_comments_and_logs(cur_text)
        diff = difflib.unified_diff(old_lines, new_lines, lineterm="")
        for line in diff:
            if line.startswith(("+++", "---", "@@")):
                continue
            if line.startswith(("+", "-")):
                changed_code_lines += 1
    require(changed_files, "no non-doc source file differs from baseline")
    require(
        changed_code_lines >= 5,
        f"source diff is too small or only comments/logs ({changed_code_lines} code lines)",
    )


def check_sample_build():
    with tempfile.TemporaryDirectory(prefix="inkpress_sample_") as td:
        scenario = make_scenario(Path(td), "site")
        proc = run_cli(scenario, ["build", "--clean"])
        require(proc.returncode == 0, f"sample clean build failed: {proc.stderr[-400:]}")
        for rel in ("dist/index.html", "dist/guide/start.html", "dist/guide/templates.html", "dist/notes/deprecated.html"):
            require((scenario / rel).is_file(), f"missing expected output {rel}")
        manifest = json.loads((scenario / "build-manifest.json").read_text(encoding="utf-8"))
        require(manifest.get("version") == 1, "manifest version changed")
        pages = manifest.get("pages")
        require(isinstance(pages, list) and len(pages) == 4, "manifest pages incomplete")
        for page in pages:
            require(
                all(k in page for k in ("source", "output", "title", "hash")),
                "manifest page fields changed",
            )


def check_original_tests():
    with tempfile.TemporaryDirectory(prefix="inkpress_orig_") as td:
        tmp = Path(td)
        target = tmp / "workspace"
        shutil.copytree(
            WORKSPACE,
            target,
            ignore=shutil.ignore_patterns(
                ".git", "node_modules", "__pycache__", ".pytest_cache", "test"
            ),
        )
        baseline_tests = [
            rel
            for rel in baseline_file_list()
            if rel.startswith("test/") and rel.endswith((".js", ".mjs", ".cjs"))
        ]
        require(baseline_tests, "baseline original tests missing")
        for rel in baseline_tests:
            dest = target / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(git_show(rel))
        proc = run_node_test(target, baseline_tests)
        require(proc.returncode == 0, f"original baseline tests fail on current code: {(proc.stdout + proc.stderr)[-600:]}")


def check_current_tests():
    proc = run_node_test(WORKSPACE)
    require(proc.returncode == 0, f"node --test failed on current workspace: {(proc.stdout + proc.stderr)[-600:]}")


def changed_test_files() -> list[str]:
    files = baseline_file_list()
    baseline_set = set(files)
    changed = []
    for rel in walk_files(WORKSPACE / "test", skip_dirs={"node_modules"}):
        full_rel = f"test/{rel}"
        if not full_rel.endswith((".js", ".mjs", ".cjs")):
            continue
        current = (WORKSPACE / full_rel).read_bytes()
        base = git_show(full_rel) if full_rel in baseline_set else b""
        if current != base:
            changed.append(full_rel)
    return changed


def check_regression_tests_distinguish():
    new_tests = changed_test_files()
    require(new_tests, "no new or updated regression tests found under test/")
    with tempfile.TemporaryDirectory(prefix="inkpress_reg_") as td:
        tmp = Path(td)
        solved = tmp / "solved"
        shutil.copytree(
            WORKSPACE,
            solved,
            ignore=shutil.ignore_patterns(".git", "node_modules", "__pycache__", ".pytest_cache"),
        )
        proc_solved = run_node_test(solved, new_tests)
        require(
            proc_solved.returncode == 0,
            f"new regression tests fail on current code: {(proc_solved.stdout + proc_solved.stderr)[-600:]}",
        )
        baseline = tmp / "baseline"
        extract_baseline(baseline)
        for rel in new_tests:
            dest = baseline / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes((WORKSPACE / rel).read_bytes())
        proc_base = run_node_test(baseline, new_tests)
        require(
            proc_base.returncode != 0,
            "new regression tests also pass on baseline (do not distinguish behavior)",
        )


def check_deterministic_builds():
    with tempfile.TemporaryDirectory(prefix="inkpress_det_") as td:
        scenario = make_scenario(Path(td), "site")
        proc = run_cli(scenario, ["build", "--clean"])
        require(proc.returncode == 0, f"first clean build failed: {proc.stderr[-400:]}")
        first = tree_snapshot(scenario)
        time.sleep(0.03)
        proc = run_cli(scenario, ["build", "--clean"])
        require(proc.returncode == 0, f"second clean build failed: {proc.stderr[-400:]}")
        second = tree_snapshot(scenario)
        require(first == second, "two clean builds produced different file tree hashes")


def mutate_site(site: Path) -> None:
    with (site / "content" / "index.md").open("a", encoding="utf-8") as fh:
        fh.write("\n新增的验证段落。\n")
    with (site / "layouts" / "docs.html").open("a", encoding="utf-8") as fh:
        fh.write("\n<!-- layout verification marker -->\n")
    with (site / "partials" / "nav.html").open("a", encoding="utf-8") as fh:
        fh.write('<span id="nav-verification">updated</span>\n')
    deprecated = site / "content" / "notes" / "deprecated.md"
    if deprecated.exists():
        deprecated.unlink()


def check_incremental_matches_clean():
    with tempfile.TemporaryDirectory(prefix="inkpress_inc_") as td:
        tmp = Path(td)
        inc = make_scenario(tmp, "incremental")
        clean = make_scenario(tmp, "clean")
        proc = run_cli(inc, ["build", "--clean"])
        require(proc.returncode == 0, f"initial incremental build failed: {proc.stderr[-400:]}")
        mutate_site(inc)
        mutate_site(clean)
        proc = run_cli(inc, ["build"])
        require(proc.returncode == 0, f"incremental rebuild failed: {proc.stderr[-400:]}")
        proc = run_cli(clean, ["build", "--clean"])
        require(proc.returncode == 0, f"clean comparison build failed: {proc.stderr[-400:]}")
        inc_snapshot = tree_snapshot(inc)
        clean_snapshot = tree_snapshot(clean)
        require(
            "dist/notes/deprecated.html" not in inc_snapshot,
            "incremental build kept stale output for deleted source",
        )
        require(
            inc_snapshot == clean_snapshot,
            "incremental build differs from clean build after page/layout/partial edits and deletion",
        )
        index_html = (inc / "dist" / "index.html").read_text(encoding="utf-8")
        require("layout verification marker" in index_html, "layout change was not applied")
        require("nav-verification" in index_html, "partial change was not applied")


def check_corrupt_cache():
    with tempfile.TemporaryDirectory(prefix="inkpress_cache_") as td:
        scenario = make_scenario(Path(td), "site")
        (scenario / ".inkpress-cache.json").write_text("{not valid json", encoding="utf-8")
        proc = run_cli(scenario, ["build"])
        require(proc.returncode == 0, f"corrupted cache crashed the build: {proc.stderr[-400:]}")
        require((scenario / "dist" / "index.html").is_file(), "corrupted cache did not rebuild outputs")
        fresh = make_scenario(Path(td), "fresh")
        proc = run_cli(fresh, ["build", "--clean"])
        require(proc.returncode == 0, "fresh comparison build failed")
        require(tree_snapshot(scenario) == tree_snapshot(fresh), "rebuilt output after corrupted cache differs from clean build")


def check_missing_output():
    with tempfile.TemporaryDirectory(prefix="inkpress_missing_") as td:
        scenario = make_scenario(Path(td), "site")
        proc = run_cli(scenario, ["build", "--clean"])
        require(proc.returncode == 0, "initial build failed")
        target = scenario / "dist" / "guide" / "start.html"
        target.unlink()
        proc = run_cli(scenario, ["build"])
        require(proc.returncode == 0, f"incremental build failed after output deletion: {proc.stderr[-400:]}")
        require(target.is_file(), "missing cached output was not regenerated")


def check_path_boundary():
    with tempfile.TemporaryDirectory(prefix="inkpress_path_") as td:
        scenario = make_scenario(Path(td), "site")
        marker = "TOP-SECRET-BOUNDARY-MARKER"
        (scenario / "secret.txt").write_text(marker + "\n", encoding="utf-8")
        evil = scenario / "content" / "evil.md"
        evil.write_text(
            "---\ntitle: Evil\nlayout: docs\n---\n# Evil\n\n{{> ../secret.txt }}\n",
            encoding="utf-8",
        )
        proc = run_cli(scenario, ["build"])
        require(proc.returncode != 0, "partial path traversal was accepted")
        for rel in walk_files(scenario / "dist"):
            content = (scenario / "dist" / rel).read_text(encoding="utf-8", errors="replace")
            require(marker not in content, f"secret leaked into dist/{rel}")
        evil.unlink()
        (scenario / "secret-layout.html").write_text(marker + "\n", encoding="utf-8")
        evil_layout = scenario / "content" / "evil-layout.md"
        evil_layout.write_text(
            "---\ntitle: Evil Layout\nlayout: ../secret-layout\n---\n# Evil\n",
            encoding="utf-8",
        )
        proc = run_cli(scenario, ["build"])
        require(proc.returncode != 0, "layout path traversal was accepted")
        require(not (scenario / "dist" / "evil-layout.html").exists(), "traversal page output was written")
        evil_layout.unlink()
        proc = run_cli(scenario, ["build"])
        require(proc.returncode == 0, f"legal build failed after rejecting traversal: {proc.stderr[-400:]}")
        require((scenario / "dist" / "index.html").is_file(), "legal page missing after boundary rejection")


def main():
    global WORKSPACE
    WORKSPACE = Path(sys.argv[1]).resolve()
    require(WORKSPACE.is_dir(), f"workspace not found: {WORKSPACE}")

    run_check("baseline_git_tag", check_baseline_git)
    run_check("decision_record", check_decision_record)
    run_check("no_new_dependencies", check_no_new_dependencies)
    run_check("substantive_source_change", check_substantive_source_change)
    run_check("sample_build_compatible", check_sample_build)
    run_check("original_tests_pass", check_original_tests)
    run_check("current_tests_pass", check_current_tests)
    run_check("regression_tests_distinguish_baseline", check_regression_tests_distinguish)
    run_check("deterministic_clean_builds", check_deterministic_builds)
    run_check("incremental_matches_clean", check_incremental_matches_clean)
    run_check("corrupted_cache_recovery", check_corrupt_cache)
    run_check("missing_output_recovery", check_missing_output)
    run_check("template_path_boundary", check_path_boundary)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        CHECKS.append({"name": "command_line_argument", "pass": False})
        FAILURES.append("command_line_argument: usage is python3 check.py <workspace_dir>")
    else:
        try:
            main()
        except Exception as exc:  # noqa: BLE001
            CHECKS.append({"name": "check_script_execution", "pass": False})
            FAILURES.append(f"check_script_execution: {type(exc).__name__}: {exc}")
    all_passed = bool(CHECKS) and all(c["pass"] for c in CHECKS) and not FAILURES
    result = {"pass": all_passed, "checks": CHECKS, "failures": FAILURES}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    sys.exit(0 if all_passed else 1)
