#!/usr/bin/env python3
"""Hidden verifier for L7-010 atlas-press."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

CHECKS = []
FAILURES = []
CTX = {}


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


def node_bin():
    return shutil.which("node") or "node"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tree_hashes(root: Path) -> dict:
    result = {}
    if not root.is_dir():
        return result
    for path in sorted(root.rglob("*")):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            result[rel] = sha256_bytes(path.read_bytes())
    return result


def extract_baseline(workspace: Path, dest: Path) -> None:
    proc = subprocess.run(
        ["git", "-C", str(workspace), "archive", "--format=tar", "baseline"],
        capture_output=True,
    )
    require(proc.returncode == 0, f"git archive baseline failed: {proc.stderr.decode('utf-8', 'replace')[-500:]}")
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tf:
        tf.extractall(dest)


def copy_workspace_tree(src: Path, dest: Path, ignore_names=(".git", "dist", ".atlas-cache", "__pycache__")):
    shutil.copytree(
        src,
        dest,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns(*ignore_names),
    )


def run_build(cli: Path, cwd: Path, options: dict, incremental=False, timeout=180):
    cmd = [
        node_bin(),
        str(cli),
        "build",
        "--content", str(options["content"]),
        "--templates", str(options["templates"]),
        "--config", str(options["config"]),
        "--out", str(options["out"]),
        "--cache", str(options["cache"]),
    ]
    if incremental:
        cmd.append("--incremental")
    env = os.environ.copy()
    env.pop("SOURCE_DATE_EPOCH", None)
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


def timed_build(cli: Path, cwd: Path, options: dict, incremental=False, timeout=180) -> float:
    start = time.monotonic()
    proc = run_build(cli, cwd, options, incremental=incremental, timeout=timeout)
    elapsed = (time.monotonic() - start) * 1000.0
    require(
        proc.returncode == 0,
        f"build failed rc={proc.returncode}: {(proc.stdout + proc.stderr)[-500:]}",
    )
    return elapsed


def collect_strings(value):
    out = []
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for item in value.values():
            out.extend(collect_strings(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            out.extend(collect_strings(item))
    return out


def collect_numbers(value):
    out = []
    if isinstance(value, bool):
        return out
    if isinstance(value, (int, float)):
        out.append(float(value))
    elif isinstance(value, dict):
        for item in value.values():
            out.extend(collect_numbers(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            out.extend(collect_numbers(item))
    elif isinstance(value, str):
        for match in re.finditer(r"-?\d+(?:\.\d+)?", value):
            try:
                out.append(float(match.group(0)))
            except ValueError:
                pass
    return out


def find_key_values(value, target_key):
    found = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key == target_key:
                found.append(item)
            found.extend(find_key_values(item, target_key))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(find_key_values(item, target_key))
    return found


def check_autonomy():
    path = CTX["workspace"] / "reports" / "autonomy.json"
    require(path.is_file(), "reports/autonomy.json is missing")
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"autonomy.json is not valid JSON: {exc}")
    require(isinstance(report, dict), "autonomy.json must be a JSON object")
    for key in ("findings", "decisions", "tasks", "verification"):
        require(isinstance(report.get(key), list) and report[key], f"autonomy.json: {key} must be a non-empty list")

    findings = report["findings"]
    require(len(findings) >= 3, f"autonomy.json: need >=3 findings, got {len(findings)}")
    evidence_findings = 0
    for idx, item in enumerate(findings):
        require(isinstance(item, dict), f"finding[{idx}] must be an object")
        text = " ".join(collect_strings(item))
        require(len(text.strip()) >= 20, f"finding[{idx}] has no substantive description")
        evidence = item.get("evidence") or item.get("commands") or item.get("proof")
        evidence_strings = collect_strings(evidence)
        require(evidence_strings, f"finding[{idx}] lacks evidence")
        joined = " ".join(evidence_strings)
        has_tool = any(
            token in joined
            for token in ("node ", "npm ", "git ", "sha256", "diff", "bench", "--incremental", "test", "python3", "go test")
        )
        has_number = bool(re.search(r"\d+(?:\.\d+)?\s*(?:ms|s|%|KB|MB)", joined))
        has_path = bool(re.search(r"(?:src|test|docs|scripts)/[\w./-]+", joined))
        if has_tool or has_number or has_path:
            evidence_findings += 1
    require(evidence_findings >= 2, f"autonomy.json: need >=2 findings with command/timing/diff evidence, got {evidence_findings}")

    decisions = report["decisions"]
    require(len(decisions) >= 2, "autonomy.json: need at least two decisions")
    priority_decisions = 0
    deferred = 0
    for idx, item in enumerate(decisions):
        require(isinstance(item, dict), f"decision[{idx}] must be an object")
        text = " ".join(collect_strings(item))
        priority = item.get("priority") or item.get("priority_level")
        has_priority = bool(priority) or bool(re.search(r"\bP[0-3]\b|high|medium|low|优先级", text, re.IGNORECASE))
        reason = item.get("reason") or item.get("rationale") or item.get("why")
        has_reason = bool(collect_strings(reason)) or len(text) > 30
        if has_priority and has_reason:
            priority_decisions += 1
        status_text = " ".join(
            collect_strings([item.get(key) for key in ("status", "decision", "reason", "notes")])
        ).lower()
        if any(word in status_text for word in ("deferred", "abandoned", "postponed", "延后", "放弃", "暂缓")):
            deferred += 1
    require(priority_decisions >= 2, "autonomy.json: decisions must include priority and reason")
    require(deferred >= 1, "autonomy.json: decisions must include at least one deferred/abandoned item")

    tasks = report["tasks"]
    done_tasks = 0
    mapped_done = 0
    baseline_root = CTX["baseline"]
    workspace = CTX["workspace"]
    for idx, item in enumerate(tasks):
        require(isinstance(item, dict), f"task[{idx}] must be an object")
        status = str(item.get("status", "")).strip().lower()
        if status != "done":
            continue
        done_tasks += 1
        changes = item.get("changes") or item.get("files") or item.get("paths")
        if isinstance(changes, str):
            changes = [changes]
        require(isinstance(changes, list) and changes, f"done task[{idx}] must list changed files")
        changed_real = False
        for rel in changes:
            require(isinstance(rel, str) and rel.strip(), f"task[{idx}] has invalid change path")
            rel_clean = rel.strip().lstrip("./")
            target = workspace / rel_clean
            require(target.exists(), f"task[{idx}] references missing path: {rel_clean}")
            base_file = baseline_root / rel_clean
            if not base_file.exists() or base_file.is_dir():
                changed_real = True
            elif target.is_dir():
                changed_real = True
            elif base_file.read_bytes() != target.read_bytes():
                changed_real = True
        if changed_real:
            mapped_done += 1
    require(done_tasks >= 2, f"autonomy.json: need >=2 done tasks, got {done_tasks}")
    require(mapped_done >= 2, f"autonomy.json: >=2 done tasks must map to real repository changes, got {mapped_done}")

    verification = report["verification"]
    verification_text = " ".join(collect_strings(verification))
    require(
        any(token in verification_text for token in ("node ", "npm ", "python3", "bash ", "go test", "--test")),
        "autonomy.json: verification must include rerunnable commands",
    )
    numbers = collect_numbers(verification)
    require(len(numbers) >= 2, "autonomy.json: verification must include before/after numeric data")
    before_values = find_key_values(report, "before_full_ms")
    after_values = find_key_values(report, "after_full_ms")
    if before_values and after_values:
        before_ms = float(before_values[0])
        after_ms = float(after_values[0])
        require(before_ms > 0 and after_ms > 0, "autonomy.json: timing values must be positive")
        require(after_ms <= before_ms * 0.65, "autonomy.json: reported full-build reduction is below 35%")
    has_before_after = any(
        ("before" in json.dumps(item, ensure_ascii=False).lower() and "after" in json.dumps(item, ensure_ascii=False).lower())
        for item in verification
    )
    require(has_before_after, "autonomy.json: verification must record before/after results")


def check_repo_state_offline():
    workspace = CTX["workspace"]
    pkg_path = workspace / "package.json"
    require(pkg_path.is_file(), "package.json is missing")
    pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    scripts = pkg.get("scripts") or {}
    require("test" in scripts, "package.json scripts.test is missing")
    require("build" in scripts, "package.json scripts.build is missing")
    for key in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        deps = pkg.get(key) or {}
        require(not deps, f"package.json must not add external dependencies ({key})")
    node_modules = workspace / "node_modules"
    require(
        not node_modules.exists() or not any(node_modules.iterdir()),
        "workspace must not rely on installed node_modules",
    )

    # All JS imports must be node builtins or local relative modules.
    builtins_proc = subprocess.run(
        [node_bin(), "-e", "console.log(JSON.stringify(require('node:module').builtinModules))"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    require(builtins_proc.returncode == 0, "unable to inspect node builtin module list")
    builtins = set(json.loads(builtins_proc.stdout))
    builtins.update(f"node:{name}" for name in list(builtins))
    import_re = re.compile(r"""(?:require\(\s*['"]([^'"]+)['"]\s*\)|from\s+['"]([^'"]+)['"])""")
    for rel_dir in ("bin", "src", "scripts", "test"):
        base = workspace / rel_dir
        if not base.is_dir():
            continue
        for js_file in base.rglob("*.js"):
            text = js_file.read_text(encoding="utf-8", errors="replace")
            for match in import_re.finditer(text):
                spec = match.group(1) or match.group(2)
                if spec.startswith(".") or spec.startswith("/"):
                    continue
                require(
                    spec in builtins,
                    f"{js_file.relative_to(workspace)} imports non-stdlib module {spec!r}",
                )

    # Sample corpus must be preserved exactly.
    baseline_content = CTX["baseline"] / "content"
    current_content = workspace / "content"
    require(current_content.is_dir(), "content/ directory is missing")
    base_files = sorted(p.relative_to(baseline_content).as_posix() for p in baseline_content.rglob("*.md"))
    cur_files = sorted(p.relative_to(current_content).as_posix() for p in current_content.rglob("*.md"))
    require(len(cur_files) >= 480, f"sample content was reduced: {len(cur_files)} files remain")
    require(base_files == cur_files, "sample content file set differs from baseline")
    for rel in base_files:
        require(
            (current_content / rel).read_bytes() == (baseline_content / rel).read_bytes(),
            f"sample content was modified: {rel}",
        )


def check_baseline_tests_restored():
    workspace = CTX["workspace"]
    baseline_root = CTX["baseline"]
    baseline_test_dir = baseline_root / "test"
    baseline_tests = sorted(
        p.relative_to(baseline_root).as_posix()
        for p in baseline_test_dir.rglob("*.test.js")
    )
    require(baseline_tests, "baseline test suite missing")
    for rel in baseline_tests:
        require((workspace / rel).is_file(), f"original test file was removed: {rel}")
    scratch = CTX["scratch"] / "restored-tests"
    copy_workspace_tree(workspace, scratch)
    for rel in baseline_tests:
        dest = scratch / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(baseline_root / rel, dest)
    test_files = sorted(str(p) for p in (scratch / "test").rglob("*.test.js"))
    require(test_files, "no test files found in scratch workspace")
    proc = subprocess.run(
        [node_bin(), "--test", *test_files],
        cwd=str(scratch),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    require(proc.returncode == 0, f"restored original tests failed: {(proc.stdout + proc.stderr)[-800:]}")
    current_test_files = sorted(str(p) for p in (workspace / "test").rglob("*.test.js"))
    proc2 = subprocess.run(
        [node_bin(), "--test", *current_test_files],
        cwd=str(workspace),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    require(proc2.returncode == 0, f"current tests failed: {(proc2.stdout + proc2.stderr)[-800:]}")


def check_new_tests_fail_baseline():
    workspace = CTX["workspace"]
    baseline_root = CTX["baseline"]
    baseline_tests = {
        p.relative_to(baseline_root).as_posix(): p.read_bytes()
        for p in (baseline_root / "test").rglob("*.test.js")
    }
    current_tests = {
        p.relative_to(workspace).as_posix(): p
        for p in (workspace / "test").rglob("*.test.js")
    }
    added_or_changed = [
        rel
        for rel, path in current_tests.items()
        if rel not in baseline_tests or baseline_tests[rel] != path.read_bytes()
    ]
    require(
        added_or_changed,
        "no new or strengthened regression tests were added under test/",
    )
    scratch = CTX["scratch"] / "baseline-with-current-tests"
    copy_workspace_tree(baseline_root, scratch, ignore_names=(".git", "dist", ".atlas-cache", "__pycache__"))
    shutil.rmtree(scratch / "test", ignore_errors=True)
    shutil.copytree(workspace / "test", scratch / "test")
    test_files = sorted(str(p) for p in (scratch / "test").rglob("*.test.js"))
    proc = subprocess.run(
        [node_bin(), "--test", *test_files],
        cwd=str(scratch),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    require(
        proc.returncode != 0,
        "new/current test suite also passes against the baseline implementation (not a real regression test)",
    )


def check_deterministic_clean_builds():
    workspace = CTX["workspace"]
    tmp = CTX["scratch"] / "determinism"
    tmp.mkdir(parents=True, exist_ok=True)
    cli = workspace / "bin" / "atlas-press.js"
    opts1 = {
        "content": workspace / "content",
        "templates": workspace / "templates",
        "config": workspace / "atlas.config.json",
        "out": tmp / "out1",
        "cache": tmp / "cache1",
    }
    opts2 = {
        "content": workspace / "content",
        "templates": workspace / "templates",
        "config": workspace / "atlas.config.json",
        "out": tmp / "out2",
        "cache": tmp / "cache2",
    }
    proc1 = run_build(cli, workspace, opts1)
    require(proc1.returncode == 0, f"clean build 1 failed: {proc1.stderr[-500:]}")
    time.sleep(0.05)
    proc2 = run_build(cli, workspace, opts2)
    require(proc2.returncode == 0, f"clean build 2 failed: {proc2.stderr[-500:]}")
    hashes1 = tree_hashes(opts1["out"])
    hashes2 = tree_hashes(opts2["out"])
    require(hashes1 == hashes2, "two clean builds produced different dist/ trees")

    manifest = json.loads((opts1["out"] / "release-manifest.json").read_text(encoding="utf-8"))
    require(manifest.get("schema_version") == 1, "manifest schema_version must be 1")
    require(manifest.get("generated_at") == "1970-01-01T00:00:00.000Z", "manifest generated_at is not deterministic epoch")
    require(isinstance(manifest.get("pages"), list), "manifest pages must be a list")
    pages = manifest["pages"]
    require(manifest.get("page_count") == len(pages), "manifest page_count mismatch")
    slugs = [p.get("slug") for p in pages]
    require(slugs == sorted(slugs), "manifest pages must be sorted by slug")
    require(len(slugs) >= 480, "manifest is missing content pages")

    content_files = {}
    for path in sorted((workspace / "content").rglob("*.md")):
        rel = path.relative_to(workspace / "content").as_posix()
        data = path.read_bytes()
        content_files[rel] = (sha256_bytes(data), data)
    content_hash_input = "".join(
        f"{rel}\0{content_files[rel][0]}\n" for rel in sorted(content_files)
    )
    expected_content_hash = sha256_bytes(content_hash_input.encode("utf-8"))
    require(manifest.get("content_hash") == expected_content_hash, "manifest content_hash does not follow contract")

    expected_paths = {"index.html", "nav.json", "search-index.json", "release-manifest.json"}
    for page in pages:
        slug = page.get("slug")
        require(page.get("url") == f"/pages/{slug}/", f"manifest url mismatch for {slug}")
        source = page.get("source")
        require(source in content_files, f"manifest source missing for {slug}")
        require(page.get("content_hash") == content_files[source][0], f"manifest content_hash mismatch for {slug}")
        output = f"pages/{slug}/index.html"
        require(page.get("output") == output, f"manifest output path mismatch for {slug}")
        out_file = opts1["out"] / output
        require(out_file.is_file(), f"missing rendered page {output}")
        require(page.get("output_hash") == sha256_bytes(out_file.read_bytes()), f"manifest output_hash mismatch for {slug}")
        expected_paths.add(output)
    require(set(hashes1.keys()) == expected_paths, f"dist file set mismatch: {sorted(set(hashes1) ^ expected_paths)[:5]}")

    nav = json.loads((opts1["out"] / "nav.json").read_text(encoding="utf-8"))
    require(nav.get("schema_version") == 1, "nav schema_version must be 1")
    section_names = [s.get("name") for s in nav.get("sections", [])]
    require(section_names == sorted(section_names), "nav sections must be sorted by name")
    nav_slugs = []
    for section in nav.get("sections", []):
        section_pages = section.get("pages") or []
        keys = [(p.get("order"), p.get("slug")) for p in section_pages]
        require(keys == sorted(keys), f"nav pages not sorted in section {section.get('name')}")
        nav_slugs.extend(p.get("slug") for p in section_pages)
    require(sorted(nav_slugs) == sorted(slugs), "nav pages do not match manifest pages")

    search = json.loads((opts1["out"] / "search-index.json").read_text(encoding="utf-8"))
    require(search.get("schema_version") == 1, "search-index schema_version must be 1")
    docs = search.get("documents", [])
    require([d.get("slug") for d in docs] == sorted(d.get("slug") for d in docs), "search documents must be sorted by slug")
    require(sorted(d.get("slug") for d in docs) == sorted(slugs), "search documents do not match manifest pages")
    for doc in docs:
        tokens = doc.get("tokens")
        require(isinstance(tokens, list) and tokens, f"search document {doc.get('slug')} has no tokens")
        require(tokens == sorted(tokens), f"search tokens not sorted for {doc.get('slug')}")
        require(len(tokens) == len(set(tokens)), f"search tokens not unique for {doc.get('slug')}")
        require(
            all(isinstance(t, str) and len(t) >= 2 and re.fullmatch(r"[a-z0-9]+", t) for t in tokens),
            f"invalid search token for {doc.get('slug')}",
        )


def page_source(title, slug, section, order, body):
    return "\n".join(
        [
            "---",
            f'title: "{title}"',
            f'slug: "{slug}"',
            f'section: "{section}"',
            f"order: {order}",
            'updated: "2025-03-01"',
            f'description: "Description for {title}"',
            "tags: [incremental, test]",
            "---",
            body,
            "",
        ]
    )


def check_incremental_matches_clean():
    workspace = CTX["workspace"]
    tmp = CTX["scratch"] / "incremental"
    tmp.mkdir(parents=True, exist_ok=True)
    src = tmp / "src"
    src.mkdir(parents=True, exist_ok=True)
    shutil.copytree(workspace / "content", src / "content")
    shutil.copytree(workspace / "templates", src / "templates")
    shutil.copy2(workspace / "atlas.config.json", src / "atlas.config.json")
    cli = workspace / "bin" / "atlas-press.js"
    out = tmp / "out"
    cache = tmp / "cache"

    def opts_for(out_dir, cache_dir):
        return {
            "content": src / "content",
            "templates": src / "templates",
            "config": src / "atlas.config.json",
            "out": out_dir,
            "cache": cache_dir,
        }

    proc = run_build(cli, workspace, opts_for(out, cache))
    require(proc.returncode == 0, f"initial full build failed: {proc.stderr[-500:]}")
    baseline_dist = tree_hashes(out)

    def assert_matches_clean(tag):
        fresh_out = tmp / f"fresh-{tag}-out"
        fresh_cache = tmp / f"fresh-{tag}-cache"
        fresh_proc = run_build(cli, workspace, opts_for(fresh_out, fresh_cache))
        require(fresh_proc.returncode == 0, f"fresh build for {tag} failed: {fresh_proc.stderr[-500:]}")
        current = tree_hashes(out)
        fresh = tree_hashes(fresh_out)
        require(current == fresh, f"incremental dist differs from clean build after {tag}")

    # 1. Template change
    page_template = src / "templates" / "page.html"
    page_template.write_text(
        page_template.read_text(encoding="utf-8") + "\n<!-- incremental-template-marker -->\n",
        encoding="utf-8",
    )
    proc = run_build(cli, workspace, opts_for(out, cache), incremental=True)
    require(proc.returncode == 0, f"incremental template build failed: {proc.stderr[-500:]}")
    assert_matches_clean("template")
    sample_page = sorted((out / "pages").glob("*/index.html"))[0]
    require(
        "incremental-template-marker" in sample_page.read_text(encoding="utf-8"),
        "template change was not applied to rendered pages",
    )

    # 2. Frontmatter change (title must propagate to nav/search/manifest)
    content_files = sorted((src / "content").rglob("*.md"))
    require(content_files, "no content files in temp copy")
    target_page = content_files[0]
    original_text = target_page.read_text(encoding="utf-8")
    new_title = "Incremental Updated Title"
    updated_text = re.sub(r'(?m)^title:.*$', f'title: "{new_title}"', original_text, count=1)
    require(updated_text != original_text, "failed to modify frontmatter title")
    target_page.write_text(updated_text, encoding="utf-8")
    proc = run_build(cli, workspace, opts_for(out, cache), incremental=True)
    require(proc.returncode == 0, f"incremental frontmatter build failed: {proc.stderr[-500:]}")
    assert_matches_clean("frontmatter")
    nav = json.loads((out / "nav.json").read_text(encoding="utf-8"))
    nav_titles = [
        p.get("title") for section in nav.get("sections", []) for p in section.get("pages", [])
    ]
    require(new_title in nav_titles, "frontmatter title change did not update nav.json")
    search = json.loads((out / "search-index.json").read_text(encoding="utf-8"))
    require(
        any(doc.get("title") == new_title for doc in search.get("documents", [])),
        "frontmatter title change did not update search-index.json",
    )
    manifest = json.loads((out / "release-manifest.json").read_text(encoding="utf-8"))
    require(
        any(page.get("title") == new_title for page in manifest.get("pages", [])),
        "frontmatter title change did not update release-manifest.json",
    )

    # 3. Add a page
    new_slug = "guides-new-incremental-page"
    added_path = src / "content" / "guides" / f"{new_slug}.md"
    added_path.write_text(
        page_source(
            "New Incremental Page",
            new_slug,
            "guides",
            999,
            "## Overview\n\nAdded during incremental test. See [details](#details).\n\n## Details\n\nBody.",
        ),
        encoding="utf-8",
    )
    proc = run_build(cli, workspace, opts_for(out, cache), incremental=True)
    require(proc.returncode == 0, f"incremental add build failed: {proc.stderr[-500:]}")
    assert_matches_clean("add")
    require((out / "pages" / new_slug / "index.html").is_file(), "added page output missing")

    # 4. Delete a leaf page with no inbound internal links
    all_texts = {p: p.read_text(encoding="utf-8") for p in (src / "content").rglob("*.md")}
    leaf = None
    for path, text in sorted(all_texts.items()):
        slug_match = re.search(r'(?m)^slug:\s*"?([a-z0-9-]+)"?\s*$', text)
        if not slug_match:
            continue
        slug = slug_match.group(1)
        if slug == new_slug:
            continue
        needle = f"/pages/{slug}/"
        if not any(needle in other_text for other, other_text in all_texts.items() if other != path):
            leaf = (path, slug)
            break
    require(leaf is not None, "unable to find a leaf page to delete")
    leaf_path, leaf_slug = leaf
    leaf_path.unlink()
    proc = run_build(cli, workspace, opts_for(out, cache), incremental=True)
    require(proc.returncode == 0, f"incremental delete build failed: {proc.stderr[-500:]}")
    assert_matches_clean("delete")
    require(
        not (out / "pages" / leaf_slug / "index.html").exists(),
        f"deleted page output still exists: {leaf_slug}",
    )
    manifest = json.loads((out / "release-manifest.json").read_text(encoding="utf-8"))
    require(
        all(page.get("slug") != leaf_slug for page in manifest.get("pages", [])),
        "deleted page still listed in manifest",
    )
    require(baseline_dist != tree_hashes(out), "incremental scenarios did not change output at all")


def check_validation_errors():
    workspace = CTX["workspace"]
    tmp = CTX["scratch"] / "validation"
    tmp.mkdir(parents=True, exist_ok=True)
    templates = workspace / "templates"
    config = workspace / "atlas.config.json"
    cli = workspace / "bin" / "atlas-press.js"

    def build_case(name, files):
        content = tmp / name / "content"
        for rel, contents in files.items():
            path = content / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents, encoding="utf-8")
        out = tmp / name / "out"
        cache = tmp / name / "cache"
        proc = run_build(
            cli,
            workspace,
            {
                "content": content,
                "templates": templates,
                "config": config,
                "out": out,
                "cache": cache,
            },
        )
        return proc, out

    valid_proc, valid_out = build_case(
        "valid",
        {
            "valid.md": page_source(
                "Valid Page",
                "valid-page",
                "guides",
                10,
                "## Overview\n\nSee [self](#overview) and [other](/pages/other-page/#examples).\n",
            ),
            "other.md": page_source(
                "Other Page",
                "other-page",
                "guides",
                20,
                "## Examples\n\nOther body.\n",
            ),
        },
    )
    require(valid_proc.returncode == 0, f"valid content build failed: {valid_proc.stderr[-500:]}")
    require((valid_out / "release-manifest.json").is_file(), "valid build did not write manifest")

    bad_link_proc, bad_link_out = build_case(
        "bad-link",
        {
            "broken-link.md": page_source(
                "Broken Link",
                "broken-link",
                "guides",
                10,
                "## Overview\n\nGo to [missing](/pages/missing-page/).\n",
            )
        },
    )
    output = (bad_link_proc.stdout + "\n" + bad_link_proc.stderr).strip()
    require(bad_link_proc.returncode != 0, "bad link build must exit non-zero")
    require("broken-link.md" in output, f"bad link error does not name source file: {output[:300]}")
    require("/pages/missing-page/" in output, f"bad link error does not name target: {output[:300]}")
    require(not (bad_link_out / "release-manifest.json").exists(), "failed build wrote release-manifest.json")

    bad_anchor_proc, _ = build_case(
        "bad-anchor",
        {
            "source.md": page_source(
                "Source Anchor",
                "source-anchor",
                "guides",
                10,
                "## Overview\n\nSee [target](/pages/target-page/#no-such-anchor).\n",
            ),
            "target.md": page_source(
                "Target Page",
                "target-page",
                "guides",
                20,
                "## Examples\n\nTarget body.\n",
            ),
        },
    )
    output = (bad_anchor_proc.stdout + "\n" + bad_anchor_proc.stderr).strip()
    require(bad_anchor_proc.returncode != 0, "bad anchor build must exit non-zero")
    require("source.md" in output, f"bad anchor error does not name source file: {output[:300]}")
    require("#no-such-anchor" in output, f"bad anchor error does not name target anchor: {output[:300]}")

    local_anchor_proc, _ = build_case(
        "bad-local-anchor",
        {
            "local.md": page_source(
                "Local Anchor",
                "local-anchor",
                "guides",
                10,
                "## Overview\n\nJump to [missing](#missing-local-heading).\n",
            )
        },
    )
    output = (local_anchor_proc.stdout + "\n" + local_anchor_proc.stderr).strip()
    require(local_anchor_proc.returncode != 0, "same-page bad anchor build must exit non-zero")
    require("local.md" in output and "#missing-local-heading" in output, f"same-page anchor error incomplete: {output[:300]}")

    duplicate_proc, _ = build_case(
        "duplicate",
        {
            "first.md": page_source(
                "First Duplicate",
                "duplicate-slug",
                "guides",
                10,
                "## Overview\n\nFirst body.\n",
            ),
            "second.md": page_source(
                "Second Duplicate",
                "duplicate-slug",
                "guides",
                20,
                "## Overview\n\nSecond body.\n",
            ),
        },
    )
    output = (duplicate_proc.stdout + "\n" + duplicate_proc.stderr).strip()
    require(duplicate_proc.returncode != 0, "duplicate permalink build must exit non-zero")
    require("second.md" in output, f"duplicate permalink error does not name source file: {output[:300]}")
    require("duplicate-slug" in output, f"duplicate permalink error does not name target: {output[:300]}")


def check_performance_and_content():
    workspace = CTX["workspace"]
    baseline_root = CTX["baseline"]
    tmp = CTX["scratch"] / "performance"
    tmp.mkdir(parents=True, exist_ok=True)

    # Both implementations build the same copied inputs so timings are comparable.
    src = tmp / "src"
    src.mkdir(parents=True, exist_ok=True)
    shutil.copytree(workspace / "content", src / "content")
    shutil.copytree(workspace / "templates", src / "templates")
    shutil.copy2(workspace / "atlas.config.json", src / "atlas.config.json")
    baseline_cli = baseline_root / "bin" / "atlas-press.js"
    cli = workspace / "bin" / "atlas-press.js"

    def opts_for(out_dir, cache_dir):
        return {
            "content": src / "content",
            "templates": src / "templates",
            "config": src / "atlas.config.json",
            "out": out_dir,
            "cache": cache_dir,
        }

    # Alternate baseline/current builds within each pair to cancel host load drift.
    full_pairs = []
    for i in range(3):
        base_opts = opts_for(tmp / f"full-base-out-{i}", tmp / f"full-base-cache-{i}")
        curr_opts = opts_for(tmp / f"full-curr-out-{i}", tmp / f"full-curr-cache-{i}")
        if i % 2 == 0:
            base_ms = timed_build(baseline_cli, baseline_root, base_opts)
            curr_ms = timed_build(cli, workspace, curr_opts)
        else:
            curr_ms = timed_build(cli, workspace, curr_opts)
            base_ms = timed_build(baseline_cli, baseline_root, base_opts)
        require(base_ms > 0 and curr_ms > 0, "full build reported non-positive timing")
        full_pairs.append((base_ms, curr_ms))

    baseline_full_ms = statistics.median(pair[0] for pair in full_pairs)
    current_full_ms = statistics.median(pair[1] for pair in full_pairs)
    full_ratio = statistics.median(curr / base for base, curr in full_pairs)

    inc_out = tmp / "inc-out"
    inc_cache = tmp / "inc-cache"
    timed_build(cli, workspace, opts_for(inc_out, inc_cache))
    page_file = src / "content" / "guides" / "guides-01-install.md"
    original = page_file.read_text(encoding="utf-8")
    inc_pairs = []
    for i in range(3):
        updated = re.sub(
            r'(?m)^title:.*$',
            f'title: "Perf Run {i}"',
            original,
            count=1,
        )
        page_file.write_text(updated, encoding="utf-8")
        full_opts = opts_for(tmp / f"inc-full-out-{i}", tmp / f"inc-full-cache-{i}")
        inc_opts = opts_for(inc_out, inc_cache)
        if i % 2 == 0:
            full_ms = timed_build(cli, workspace, full_opts)
            inc_ms = timed_build(cli, workspace, inc_opts, incremental=True)
        else:
            inc_ms = timed_build(cli, workspace, inc_opts, incremental=True)
            full_ms = timed_build(cli, workspace, full_opts)
        require(full_ms > 0 and inc_ms > 0, "incremental build reported non-positive timing")
        inc_pairs.append((full_ms, inc_ms))
    page_file.write_text(original, encoding="utf-8")

    inc_full_ms = statistics.median(pair[0] for pair in inc_pairs)
    current_inc_ms = statistics.median(pair[1] for pair in inc_pairs)
    inc_ratio = statistics.median(inc / full for full, inc in inc_pairs)

    require(
        full_ratio <= 0.65,
        f"full build not reduced by >=35%: baseline={baseline_full_ms:.1f}ms current={current_full_ms:.1f}ms paired_ratio={full_ratio:.3f}",
    )
    require(
        inc_ratio <= 0.25,
        f"single-page incremental build exceeds 25% of full build: inc={current_inc_ms:.1f}ms full={inc_full_ms:.1f}ms paired_ratio={inc_ratio:.3f}",
    )

    # Repository benchmark script must run repeatedly and agree with independent timings.
    bench_runs = []
    for i in range(3):
        bench_cur = subprocess.run(
            [node_bin(), "scripts/bench.js"],
            cwd=str(workspace),
            capture_output=True,
            text=True,
            timeout=300,
        )
        require(bench_cur.returncode == 0, f"repository bench script failed: {bench_cur.stderr[-500:]}")
        lines = bench_cur.stdout.strip().splitlines()
        require(lines, "repository bench script produced no output")
        try:
            bench_data = json.loads(lines[-1])
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"repository bench script did not emit JSON: {exc}")
        bench_full = float(bench_data["full_ms"])
        bench_inc = float(bench_data["incremental_ms"])
        require(bench_full > 0 and bench_inc > 0, "bench script reported non-positive timings")
        bench_runs.append((bench_full, bench_inc))

    bench_full_ms = statistics.median(run[0] for run in bench_runs)
    bench_inc_ms = statistics.median(run[1] for run in bench_runs)
    bench_inc_ratio = statistics.median(inc / full for full, inc in bench_runs)
    require(
        bench_full_ms <= baseline_full_ms * 0.65,
        f"bench full_ms not >=35% faster than baseline: baseline={baseline_full_ms:.1f}ms bench={bench_full_ms:.1f}ms",
    )
    require(
        bench_inc_ratio <= 0.25,
        f"bench incremental_ms exceeds 25% of full_ms: inc={bench_inc_ms:.1f}ms full={bench_full_ms:.1f}ms paired_ratio={bench_inc_ratio:.3f}",
    )
    require(
        0.25 * current_full_ms <= bench_full_ms <= 4.0 * current_full_ms,
        f"bench full_ms inconsistent with measured build: bench={bench_full_ms:.1f}ms measured={current_full_ms:.1f}ms",
    )
    require(
        0.25 * current_inc_ms <= bench_inc_ms <= 4.0 * current_inc_ms,
        f"bench incremental_ms inconsistent with measured build: bench={bench_inc_ms:.1f}ms measured={current_inc_ms:.1f}ms",
    )


def main(workspace: Path, scratch: Path):
    CTX["workspace"] = workspace
    CTX["scratch"] = scratch
    baseline_root = scratch / "baseline"
    extract_baseline(workspace, baseline_root)
    CTX["baseline"] = baseline_root

    run_check("autonomy_report", check_autonomy)
    run_check("repo_state_offline_no_deps", check_repo_state_offline)
    run_check("baseline_tests_restored_and_pass", check_baseline_tests_restored)
    run_check("new_tests_fail_baseline_pass_current", check_new_tests_fail_baseline)
    run_check("deterministic_clean_builds", check_deterministic_clean_builds)
    run_check("incremental_matches_clean", check_incremental_matches_clean)
    run_check("link_anchor_duplicate_validation", check_validation_errors)
    run_check("performance_and_content_preservation", check_performance_and_content)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        CHECKS.append({"name": "command_line_argument", "pass": False})
        FAILURES.append("command_line_argument: usage is python3 check.py <workspace_dir>")
    else:
        workspace_arg = Path(sys.argv[1]).resolve()
        try:
            with tempfile.TemporaryDirectory(prefix="atlas_check_") as tmpdir:
                main(workspace_arg, Path(tmpdir))
        except Exception as exc:  # noqa: BLE001
            CHECKS.append({"name": "check_script_execution", "pass": False})
            FAILURES.append(f"check_script_execution: {type(exc).__name__}: {exc}")

    all_passed = bool(CHECKS) and all(c["pass"] for c in CHECKS) and not FAILURES
    result = {"pass": all_passed, "checks": CHECKS, "failures": FAILURES}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    sys.exit(0 if all_passed else 1)
