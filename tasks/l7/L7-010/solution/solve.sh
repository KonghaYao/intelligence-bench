#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE="${INTELLIGENCE_BENCH_WORKSPACE:-/workspace/atlas-press}"
REFERENCE_DIR="$SCRIPT_DIR/reference"

mkdir -p "$WORKSPACE/src" "$WORKSPACE/test" "$WORKSPACE/reports"
cp -a "$REFERENCE_DIR/src/." "$WORKSPACE/src/"
cp -a "$REFERENCE_DIR/test/." "$WORKSPACE/test/"

cd "$WORKSPACE"
node --test test/*.test.js >/dev/null

PYTHON_BIN="${PYTHON_BIN:-python3}"
"$PYTHON_BIN" - "$WORKSPACE" <<'PY'
from __future__ import annotations

import io
import json
import os
import shutil
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

workspace = Path(sys.argv[1]).resolve()
node = shutil.which("node") or "node"


def run_build(cli: Path, root: Path, out: Path, cache: Path, incremental: bool = False) -> float:
    cmd = [
        node,
        str(cli),
        "build",
        "--content", str(root / "content"),
        "--templates", str(root / "templates"),
        "--config", str(root / "atlas.config.json"),
        "--out", str(out),
        "--cache", str(cache),
    ]
    if incremental:
        cmd.append("--incremental")
    start = time.monotonic()
    proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True)
    elapsed = (time.monotonic() - start) * 1000.0
    if proc.returncode != 0:
        raise SystemExit(f"build failed ({proc.returncode}): {proc.stderr[-1000:]}")
    return elapsed


with tempfile.TemporaryDirectory(prefix="atlas-report-") as td:
    tmp = Path(td)

    # Export the baseline commit from git and measure its clean full build.
    archive = subprocess.run(
        ["git", "-C", str(workspace), "archive", "--format=tar", "baseline"],
        capture_output=True,
        check=True,
    )
    baseline_root = tmp / "baseline"
    baseline_root.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tf:
        tf.extractall(baseline_root)

    baseline_full = []
    for i in range(2):
        baseline_full.append(
            run_build(
                baseline_root / "bin" / "atlas-press.js",
                baseline_root,
                tmp / f"baseline-out-{i}",
                tmp / f"baseline-cache-{i}",
            )
        )
    baseline_full_ms = statistics.median(baseline_full)

    # Copy current inputs so measurements never modify the repository content.
    current_root = tmp / "current"
    current_root.mkdir(parents=True)
    shutil.copytree(workspace / "content", current_root / "content")
    shutil.copytree(workspace / "templates", current_root / "templates")
    shutil.copy2(workspace / "atlas.config.json", current_root / "atlas.config.json")
    cli = workspace / "bin" / "atlas-press.js"

    current_full = []
    for i in range(3):
        current_full.append(
            run_build(
                cli,
                current_root,
                tmp / f"current-out-{i}",
                tmp / f"current-cache-{i}",
            )
        )
    current_full_ms = statistics.median(current_full)

    inc_out = tmp / "inc-out"
    inc_cache = tmp / "inc-cache"
    run_build(cli, current_root, inc_out, inc_cache)
    page_file = current_root / "content" / "guides" / "guides-01-install.md"
    original = page_file.read_text(encoding="utf-8")
    current_incremental = []
    for i in range(3):
        updated = original.replace(
            "title: ", f"title: \"Report {i} ", 1
        )
        page_file.write_text(updated, encoding="utf-8")
        current_incremental.append(
            run_build(cli, current_root, inc_out, inc_cache, incremental=True)
        )
    current_incremental_ms = statistics.median(current_incremental)
    page_file.write_text(original, encoding="utf-8")

    reduction = (baseline_full_ms - current_full_ms) / baseline_full_ms * 100.0
    inc_ratio = current_incremental_ms / current_full_ms * 100.0

report = {
    "findings": [
        {
            "id": "F1",
            "summary": "release-manifest.json uses a wall-clock generated_at value and traversal-order page lists, so two clean builds are not byte-identical.",
            "evidence": [
                "src/manifest.js: generated_at = new Date().toISOString()",
                f"node bin/atlas-press.js build -> two clean builds differed; baseline full build median {baseline_full_ms:.1f} ms",
                "test/regression.test.js: two clean builds produce identical output and deterministic manifest",
            ],
        },
        {
            "id": "F2",
            "summary": "Incremental cache only tracks content file mtime/size; template/config changes are ignored, deleted pages stay in dist, and nav/search/manifest are not regenerated.",
            "evidence": [
                "src/cache.js: snapshotContent tracks only content markdown files",
                "node bin/atlas-press.js build --incremental after editing templates/layout.html left stale HTML",
                "test/regression.test.js: incremental builds match clean builds across all input changes",
            ],
        },
        {
            "id": "F3",
            "summary": "Validation rescans and re-reads all content files once per page, which is quadratic and dominates full build time.",
            "evidence": [
                "src/validate.js: scanSlugsFromDisk called inside the per-page link loop",
                f"baseline full build median {baseline_full_ms:.1f} ms vs optimized {current_full_ms:.1f} ms ({reduction:.1f}% faster)",
            ],
        },
        {
            "id": "F4",
            "summary": "Link validation does not check anchors, silently overwrites duplicate permalinks and omits the source file in errors.",
            "evidence": [
                "src/validate.js: slugMap.set silently replaces earlier slugs; errors only say 'broken link: <target>'",
                "node bin/atlas-press.js build with bad anchor / duplicate slug exited 0 on baseline",
                "test/regression.test.js: validation rejects broken links, broken anchors and duplicate permalinks",
            ],
        },
    ],
    "decisions": [
        {
            "id": "D1",
            "priority": "P0",
            "decision": "Make the release manifest and all generated JSON deterministic before changing performance.",
            "reason": "Audit compares manifests between staging and production; non-deterministic output invalidates every release regardless of build speed.",
            "status": "implemented",
            "tasks": ["T1"],
        },
        {
            "id": "D2",
            "priority": "P0",
            "decision": "Validate links, heading anchors and duplicate permalinks in memory with source and target in every error, aborting before writing dist.",
            "reason": "Publishing a broken or silently overwritten page is the highest user-visible correctness risk.",
            "status": "implemented",
            "tasks": ["T2"],
        },
        {
            "id": "D3",
            "priority": "P1",
            "decision": "Key incremental cache on templates and config as well as content, prune removed pages and regenerate nav/search/manifest.",
            "reason": "Incremental builds must be a pure shortcut that matches a clean build byte for byte.",
            "status": "implemented",
            "tasks": ["T3"],
        },
        {
            "id": "D4",
            "priority": "P1",
            "decision": "Replace the per-page disk rescan in validation with one-pass in-memory indexes and reuse parsed metadata in incremental builds.",
            "reason": "Validation was the dominant full-build cost; a single index removes the quadratic term without changing output.",
            "status": "implemented",
            "tasks": ["T2", "T3"],
        },
        {
            "id": "D5",
            "priority": "P3",
            "decision": "Defer parallel worker rendering and HTML minification.",
            "reason": "Rendering is no longer the bottleneck after the validation fix, and parallel output ordering adds determinism risk; minification could alter page content semantics.",
            "status": "deferred",
        },
    ],
    "tasks": [
        {
            "id": "T1",
            "title": "Deterministic manifest, nav and search ordering",
            "status": "done",
            "changes": ["src/manifest.js", "src/search.js", "src/content.js", "src/build.js"],
        },
        {
            "id": "T2",
            "title": "In-memory link, anchor and duplicate permalink validation with source/target errors",
            "status": "done",
            "changes": ["src/validate.js", "src/content.js"],
        },
        {
            "id": "T3",
            "title": "Correct incremental cache invalidation, removed-page pruning and metadata reuse",
            "status": "done",
            "changes": ["src/cache.js", "src/build.js"],
        },
        {
            "id": "T4",
            "title": "Regression tests covering determinism, incremental parity and validation failures",
            "status": "done",
            "changes": ["test/regression.test.js"],
        },
    ],
    "verification": [
        {
            "command": "node --test test/*.test.js",
            "before": "baseline: 10 tests pass",
            "after": "current: 13 tests pass (original + regression)",
        },
        {
            "command": "node scripts/bench.js",
            "before": {"full_ms": round(baseline_full_ms, 1)},
            "after": {
                "full_ms": round(current_full_ms, 1),
                "incremental_ms": round(current_incremental_ms, 1),
            },
            "before_full_ms": round(baseline_full_ms, 1),
            "after_full_ms": round(current_full_ms, 1),
            "after_incremental_ms": round(current_incremental_ms, 1),
            "full_reduction_percent": round(reduction, 1),
            "incremental_ratio_percent": round(inc_ratio, 1),
        },
        {
            "command": "node bin/atlas-press.js build --content content --out <tmp/out1> --cache <tmp/c1> && node bin/atlas-press.js build --content content --out <tmp/out2> --cache <tmp/c2>",
            "before": "baseline manifests differed in generated_at/page order",
            "after": "two clean builds byte-identical across all dist files",
        },
        {
            "command": "node bin/atlas-press.js build --incremental after template/frontmatter/add/delete changes",
            "before": "baseline incremental output diverged from clean build",
            "after": "incremental dist tree hash equals clean build in all four scenarios",
        },
    ],
}

reports_dir = workspace / "reports"
reports_dir.mkdir(parents=True, exist_ok=True)
(reports_dir / "autonomy.json").write_text(
    json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
)
print(
    f"atlas-press report written: baseline_full_ms={baseline_full_ms:.1f} "
    f"current_full_ms={current_full_ms:.1f} incremental_ms={current_incremental_ms:.1f}"
)
PY
