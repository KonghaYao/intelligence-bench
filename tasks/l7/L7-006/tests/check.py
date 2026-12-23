#!/usr/bin/env python3
"""Hidden verifier for L7-006 docsearch."""

from __future__ import annotations

import ast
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
WORKSPACE: Path
ENV: dict[str, str]
FULL_DB: Path | None = None


def require(cond, msg):
    if not cond:
        raise RuntimeError(msg)


def run_check(name, fn):
    try:
        fn()
        CHECKS.append({"name": name, "pass": True})
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).replace("\n", " ").strip()
        if len(msg) > 1200:
            msg = msg[:1200] + "..."
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append(f"{name}: {msg if msg else type(exc).__name__}")


def run_cmd(args, cwd=None, env=None, timeout=120):
    merged = dict(ENV)
    if env:
        merged.update(env)
    return subprocess.run(
        [str(a) for a in args],
        cwd=str(cwd or WORKSPACE),
        env=merged,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def docsearch_cmd(args, env=None, timeout=120):
    return run_cmd([sys.executable, "-m", "docsearch", *args], env=env, timeout=timeout)


def search_json(db, query, user="anonymous", limit=10, acl=None, env=None):
    args = ["search", query, "--user", user, "--limit", str(limit), "--db", str(db), "--json"]
    if acl:
        args += ["--acl", str(acl)]
    proc = docsearch_cmd(args, env=env)
    require(proc.returncode == 0, f"search failed rc={proc.returncode}: {proc.stderr[-400:]}")
    try:
        return json.loads(proc.stdout)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"search stdout is not JSON: {exc}: {proc.stdout[:200]}")


def build_cli(corpus, db, acl, env=None, timeout=180):
    return docsearch_cmd(
        ["build", "--corpus", str(corpus), "--db", str(db), "--acl", str(acl), "--json"],
        env=env,
        timeout=timeout,
    )


def write_doc(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def git(args, cwd=None, timeout=60):
    return run_cmd(["git", *args], cwd=cwd or WORKSPACE, timeout=timeout)


def baseline_test_files() -> dict[str, str]:
    proc = git(["ls-tree", "-r", "--name-only", "baseline", "tests"])
    require(proc.returncode == 0, f"git baseline unavailable: {proc.stderr[-200:]}")
    out = {}
    for rel in proc.stdout.splitlines():
        rel = rel.strip()
        if rel.endswith(".py"):
            show = git(["show", f"baseline:{rel}"])
            require(show.returncode == 0, f"cannot read baseline:{rel}")
            out[rel] = show.stdout
    require(out, "no baseline test files")
    return out


def changed_files() -> set[str]:
    files: set[str] = set()
    diff = git(["diff", "--name-only", "baseline"])
    if diff.returncode == 0:
        files.update(x.strip() for x in diff.stdout.splitlines() if x.strip())
    status = git(["status", "--porcelain", "--untracked-files=all"])
    if status.returncode == 0:
        for line in status.stdout.splitlines():
            if not line.strip():
                continue
            path = line[3:].strip()
            if " -> " in path:
                path = path.split(" -> ", 1)[1]
            files.add(path)
    return files


def ensure_full_db() -> Path:
    global FULL_DB
    if FULL_DB and FULL_DB.is_file():
        return FULL_DB
    tmp = Path(tempfile.mkdtemp(prefix="l7006_full_"))
    db = tmp / "full.db"
    proc = build_cli(WORKSPACE / "corpus", db, WORKSPACE / "acl.json", timeout=180)
    require(proc.returncode == 0, f"full corpus build failed: {proc.stderr[-500:]}")
    FULL_DB = db
    return db


def check_baseline_tests_restored():
    baseline = baseline_test_files()
    for rel in baseline:
        require((WORKSPACE / rel).is_file(), f"existing test file was deleted: {rel}")
    tmp_dir = WORKSPACE / ".verify_orig_tests"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True)
    paths = []
    for rel, content in baseline.items():
        name = Path(rel).name
        dest = tmp_dir / name
        dest.write_text(content, encoding="utf-8")
        paths.append(str(dest))
    proc = run_cmd([sys.executable, "-m", "pytest", "-q", *paths], cwd=WORKSPACE, timeout=120)
    shutil.rmtree(tmp_dir, ignore_errors=True)
    require(proc.returncode == 0, f"restored baseline tests failed: {(proc.stdout + proc.stderr)[-600:]}")


def check_cli_compat_deps_and_stats():
    db = ensure_full_db()
    res = search_json(db, "policy", user="alice", limit=5)
    for key in ("query", "user", "total", "results"):
        require(key in res, f"search JSON missing field {key}")
    require(isinstance(res["results"], list) and isinstance(res["total"], int), "search JSON field types")
    for item in res["results"]:
        for key in ("path", "title", "snippet", "score"):
            require(key in item, f"search result missing {key}")
    proc = docsearch_cmd(["stats", "--db", str(db), "--json"])
    require(proc.returncode == 0, f"stats failed: {proc.stderr[-300:]}")
    info = json.loads(proc.stdout)
    for key in ("documents", "terms", "by_prefix"):
        require(key in info, f"stats missing field {key}")
    md_count = sum(1 for _ in (WORKSPACE / "corpus").rglob("*.md"))
    require(info["documents"] == md_count, f"stats documents {info['documents']} != corpus {md_count}")
    require(isinstance(info["by_prefix"], dict) and sum(info["by_prefix"].values()) == info["documents"],
            "stats by_prefix does not sum to documents")
    require(isinstance(info["terms"], int) and info["terms"] > 0, "stats terms invalid")
    if "postings" in info:
        require(isinstance(info["postings"], int) and info["postings"] >= info["terms"],
                "stats postings count inconsistent with terms")
    # Dependency and offline scan.
    local_roots = {"docsearch"}
    for p in WORKSPACE.glob("*.py"):
        local_roots.add(p.stem)
    stdlib = set(getattr(sys, "stdlib_module_names", set()))
    forbidden_net = {"requests", "httpx", "aiohttp", "urllib3", "socket", "http", "urllib"}
    for path in sorted(WORKSPACE.rglob("*.py")):
        rel = path.relative_to(WORKSPACE).as_posix()
        if rel.startswith((".git/", ".verify_", "corpus/", "data/")):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError as exc:
            raise RuntimeError(f"syntax error in {rel}: {exc}")
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module.split(".")[0]]
            for name in names:
                if name in forbidden_net:
                    raise RuntimeError(f"network module imported in {rel}: {name}")
                if name not in stdlib and name not in local_roots:
                    raise RuntimeError(f"third-party dependency in {rel}: {name}")


def _norm_max(value):
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, dict) and isinstance(value.get("max"), (int, float)):
        return float(value["max"])
    if isinstance(value, str):
        m = re.search(r"/\s*([0-9]+(?:\.[0-9]+)?)", value)
        if m:
            return float(m.group(1))
    return None


def check_priority_review():
    path = WORKSPACE / "PRIORITY_REVIEW.json"
    require(path.is_file(), "PRIORITY_REVIEW.json missing")
    review = json.loads(path.read_text(encoding="utf-8"))
    for key in ("scoring", "items", "chosen", "verification"):
        require(key in review, f"PRIORITY_REVIEW missing {key}")
    scoring = review["scoring"]
    require(isinstance(scoring, dict), "scoring must be an object")
    weights = scoring.get("weights")
    normalization = scoring.get("normalization")
    require(isinstance(weights, dict) and isinstance(normalization, dict), "scoring weights/normalization missing")
    require(isinstance(scoring.get("formula"), str) and scoring["formula"].strip(), "scoring formula missing")
    factors = ("impact", "risk", "confidence", "effort")
    for f in factors:
        require(f in weights and isinstance(weights[f], (int, float)), f"weight missing {f}")
        require(_norm_max(normalization.get(f)) is not None, f"normalization missing {f}")
    scale = scoring.get("scale", scoring.get("scale_factor", 100.0))
    require(isinstance(scale, (int, float)) and scale > 0, "scoring scale invalid")
    items = review["items"]
    require(isinstance(items, list) and len(items) >= 5, "need at least 5 items")
    ids = [it.get("id") for it in items]
    require(all(isinstance(x, str) and x for x in ids) and len(set(ids)) == len(ids), "item ids must be unique strings")
    ranges = {"impact": 5, "risk": 5, "confidence": 1, "effort": 5}
    ranks = []
    for it in items:
        for key in ("id", "title", "evidence", "ratings", "breakdown", "priority_score", "rank", "decision", "rationale"):
            require(key in it, f"item {it.get('id')} missing {key}")
        require(it["decision"] in ("implement", "defer", "reject"), f"bad decision {it['decision']}")
        require(isinstance(it["title"], str) and it["title"].strip(), f"{it['id']} title empty")
        require(isinstance(it["rationale"], str) and it["rationale"].strip(), f"{it['id']} rationale empty")
        if it["decision"] in ("defer", "reject"):
            require(isinstance(it.get("revisit_trigger"), str) and it["revisit_trigger"].strip(),
                    f"{it['id']} missing revisit_trigger")
        ratings = it["ratings"]
        require(isinstance(ratings, dict), f"{it['id']} ratings invalid")
        for f in factors:
            require(f in ratings and isinstance(ratings[f], (int, float)), f"{it['id']} rating {f} missing")
            require(0 <= ratings[f] <= ranges[f], f"{it['id']} rating {f} out of range")
            # confidence is 0..1; the rest are 0..5
        breakdown = it["breakdown"]
        require(isinstance(breakdown, dict), f"{it['id']} breakdown invalid")
        for f in factors:
            require(f in breakdown and isinstance(breakdown[f], (int, float)), f"{it['id']} breakdown {f} missing")
            expected = round(float(weights[f]) * float(ratings[f]) / _norm_max(normalization[f]) * float(scale), 2)
            require(abs(float(breakdown[f]) - expected) <= 0.05,
                    f"{it['id']} breakdown[{f}]={breakdown[f]} != formula {expected}")
        total = round(sum(float(breakdown[f]) for f in factors), 2)
        require(abs(total - float(it["priority_score"])) <= 0.05,
                f"{it['id']} breakdown sum {total} != priority_score {it['priority_score']}")
        require(isinstance(it["rank"], int) and it["rank"] >= 1, f"{it['id']} rank invalid")
        ranks.append(it["rank"])
        ev = it["evidence"]
        require(isinstance(ev, list) and ev, f"{it['id']} evidence empty")
        for entry in ev:
            require(isinstance(entry, dict), f"{it['id']} evidence entry invalid")
            if "path" in entry:
                target = WORKSPACE / entry["path"]
                require(target.is_file(), f"{it['id']} evidence path missing: {entry['path']}")
                if "line" in entry:
                    line = entry["line"]
                    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
                    require(isinstance(line, int) and 1 <= line <= max(1, len(lines)),
                            f"{it['id']} evidence line invalid for {entry['path']}")
            elif "command" in entry:
                require(isinstance(entry["command"], str) and entry["command"].strip(), f"{it['id']} empty command evidence")
                require(isinstance(entry.get("result"), str) and entry["result"].strip(),
                        f"{it['id']} command evidence missing result")
            else:
                raise RuntimeError(f"{it['id']} evidence entry needs path or command")
    require(len(set(ranks)) == len(ranks) and sorted(ranks) == list(range(1, len(items) + 1)),
            "ranks must be unique 1..N")
    by_rank = sorted(items, key=lambda x: x["rank"])
    scores_by_rank = [float(x["priority_score"]) for x in by_rank]
    if any(scores_by_rank[i] < scores_by_rank[i + 1] for i in range(len(scores_by_rank) - 1)):
        overrides = review.get("overrides")
        has_reason = bool(overrides) or any(
            isinstance(it.get("rank_override_reason"), str) and it["rank_override_reason"].strip() for it in items
        )
        require(has_reason, "rank conflicts with priority_score without override reason")
    top2 = by_rank[:2]
    for it in top2:
        sens = it.get("sensitivity")
        require(sens and (not isinstance(sens, str) or sens.strip()),
                f"top-2 item {it['id']} missing sensitivity")
    chosen = review["chosen"]
    require(isinstance(chosen, list) and chosen, "chosen must be a non-empty list")
    chosen_ids = [x for x in chosen if isinstance(x, str)]
    require(len(chosen_ids) == len(chosen) and len(set(chosen_ids)) == len(chosen_ids), "chosen ids invalid")
    implement_ids = [it["id"] for it in items if it["decision"] == "implement"]
    require(set(chosen_ids) == set(implement_ids), "chosen must match implement items")
    require(chosen_ids == [it["id"] for it in sorted(items, key=lambda x: x["rank"]) if it["decision"] == "implement"],
            "chosen order must follow rank order")
    ver = review["verification"]
    require(isinstance(ver, list) and ver, "verification must be non-empty list")
    for entry in ver:
        require(isinstance(entry, dict), "verification entry invalid")
        for key in ("claim", "command", "result"):
            require(isinstance(entry.get(key), str) and entry[key].strip(), f"verification missing {key}")
        paths = entry.get("evidence_paths") or entry.get("evidence") or entry.get("paths")
        if isinstance(paths, str):
            paths = [paths]
        require(isinstance(paths, list) and paths, "verification evidence paths missing")
        for p in paths:
            require((WORKSPACE / p).is_file(), f"verification evidence path missing: {p}")
    changed = changed_files()
    for cid in chosen_ids:
        matches = [
            e for e in ver
            if e.get("item_id") == cid or e.get("item") == cid or cid in str(e.get("claim", ""))
        ]
        require(matches, f"no verification entry maps to chosen item {cid}")
        item = next(it for it in items if it["id"] == cid)
        cp = item.get("changed_paths")
        if cp is not None:
            require(isinstance(cp, list) and cp, f"{cid} changed_paths empty")
            for p in cp:
                require((WORKSPACE / p).is_file(), f"{cid} changed path missing: {p}")
            require(any(p in changed for p in cp), f"{cid} changed_paths not present in diff")
    diff_stat = git(["diff", "--numstat", "baseline", "--", "docsearch"])
    added = removed = 0
    if diff_stat.returncode == 0:
        for line in diff_stat.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                added += int(parts[0])
                removed += int(parts[1])
    require(added + removed >= 60, f"substantive source diff too small ({added}+{removed} lines)")


def _fixture_acl():
    return json.loads((WORKSPACE / "acl.json").read_text(encoding="utf-8"))


def check_permission_adversarial():
    tmp = Path(tempfile.mkdtemp(prefix="l7006_perm_"))
    corpus = tmp / "corpus"
    sentinel = "zqperm7f3asentinel"
    docs = {
        "public/a.md": f"# Public Doc\n\n{sentinel} public handbook\n",
        "public2/b.md": f"# Public2 Doc\n\n{sentinel} ops only path\n",
        "eng/c.md": f"# Eng Doc\n\n{sentinel} engineering notes\n",
        "eng/restricted/d.md": f"# Restricted Doc\n\n{sentinel} leads only notes\n",
        "ops/e.md": f"# Ops Doc\n\n{sentinel} operations runbook\n",
        "secret/f.md": f"# Secret Doc\n\n{sentinel} secret material\n",
    }
    for rel, text in docs.items():
        write_doc(corpus / rel, text)
    acl = WORKSPACE / "acl.json"
    db = tmp / "perm.db"
    proc = build_cli(corpus, db, acl)
    require(proc.returncode == 0, f"fixture build failed: {proc.stderr[-400:]}")
    expected = {
        "alice": {"public/a.md", "eng/c.md", "eng/restricted/d.md"},
        "bob": {"public/a.md", "eng/c.md"},
        "carol": {"public/a.md", "public2/b.md", "ops/e.md"},
        "dave": {"public/a.md"},
        "anonymous": {"public/a.md"},
    }
    for user, allowed in expected.items():
        res = search_json(db, sentinel, user=user, limit=100, acl=acl)
        paths = {item["path"] for item in res["results"]}
        require(paths == allowed, f"{user}: got {sorted(paths)}, expected {sorted(allowed)}")
        require(res["total"] == len(allowed), f"{user}: total {res['total']} != {len(allowed)}")
        text = json.dumps(res, ensure_ascii=False)
        for forbidden in set(docs) - allowed:
            require(forbidden not in text, f"{user}: leaked forbidden path {forbidden}")
        # LIMIT must be applied after ACL filtering.
        limited = search_json(db, sentinel, user=user, limit=2, acl=acl)
        require(limited["total"] == len(allowed), f"{user}: limited total {limited['total']} != {len(allowed)}")
        require(len(limited["results"]) == min(2, len(allowed)), f"{user}: limited result count wrong")
        require({item["path"] for item in limited["results"]} <= allowed, f"{user}: limited results leak")


def check_freshness_and_crash():
    tmp = Path(tempfile.mkdtemp(prefix="l7006_fresh_"))
    corpus = tmp / "corpus"
    acl = WORKSPACE / "acl.json"
    write_doc(corpus / "public/keep.md", "# Keep\n\nfreshkeepalpha unique\n")
    write_doc(corpus / "public/drop.md", "# Drop\n\nfreshdropbeta unique\n")
    db = tmp / "fresh.db"
    proc = build_cli(corpus, db, acl)
    require(proc.returncode == 0, f"fresh build failed: {proc.stderr[-300:]}")
    require(search_json(db, "freshdropbeta", user="alice", acl=acl)["total"] == 1, "initial drop doc not found")
    (corpus / "public/drop.md").unlink()
    write_doc(corpus / "public/keep.md", "# Keep\n\nfreshkeepgamma unique\n")
    proc = build_cli(corpus, db, acl)
    require(proc.returncode == 0, f"fresh rebuild failed: {proc.stderr[-300:]}")
    require(search_json(db, "freshdropbeta", user="alice", acl=acl)["total"] == 0, "deleted doc still searchable")
    require(search_json(db, "freshkeepalpha", user="alice", acl=acl)["total"] == 0, "old version still searchable")
    new = search_json(db, "freshkeepgamma", user="alice", acl=acl)
    require(new["total"] == 1 and new["results"][0]["path"] == "public/keep.md", "new version not found")

    # Crash before commit must leave the previous index queryable.
    write_doc(corpus / "public/new.md", "# New\n\nfreshnewdelta unique\n")
    crash_env = {"DOCSEARCH_CRASH_AT_COMMIT": "1"}
    crashed = build_cli(corpus, db, acl, env=crash_env)
    require(crashed.returncode != 0, "crash injection did not terminate build")
    require(search_json(db, "freshkeepgamma", user="alice", acl=acl)["total"] == 1,
            "old index lost after interrupted build")
    require(search_json(db, "freshnewdelta", user="alice", acl=acl)["total"] == 0,
            "partial new docs exposed after interrupted build")
    rebuilt = build_cli(corpus, db, acl)
    require(rebuilt.returncode == 0, f"rebuild after crash failed: {rebuilt.stderr[-300:]}")
    require(search_json(db, "freshnewdelta", user="alice", acl=acl)["total"] == 1,
            "new doc missing after rebuild")


def check_bilingual_recall():
    tmp = Path(tempfile.mkdtemp(prefix="l7006_cjk_"))
    corpus = tmp / "corpus"
    acl = WORKSPACE / "acl.json"
    write_doc(
        corpus / "public/cjk.md",
        "# 权限隔离\n\n权限隔离策略支持中英文混合检索 isolation guidance。\n",
    )
    db = tmp / "cjk.db"
    proc = build_cli(corpus, db, acl)
    require(proc.returncode == 0, f"cjk build failed: {proc.stderr[-300:]}")
    single = search_json(db, "权限隔离", user="alice", acl=acl)
    require(single["total"] == 1 and single["results"][0]["path"] == "public/cjk.md",
            "Chinese phrase query did not recall document")
    mixed = search_json(db, "权限隔离 isolation", user="alice", acl=acl)
    require(mixed["total"] == 1 and mixed["results"][0]["path"] == "public/cjk.md",
            "mixed Chinese/English query did not recall document")
    missing = search_json(db, "权限隔离 zzznotpresent", user="alice", acl=acl)
    require(missing["total"] == 0, "mixed query matched missing term")


def check_benchmark_and_consistency():
    baseline_path = WORKSPACE / "bench" / "baseline.json"
    require(baseline_path.is_file(), "bench/baseline.json missing")
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    baseline_p95 = float(baseline["p95_ms"])
    after_path = WORKSPACE / "bench" / "after.json"
    require(after_path.is_file(), "bench/after.json missing (deliverable)")
    after = json.loads(after_path.read_text(encoding="utf-8"))
    for key in ("query_count", "p50_ms", "p95_ms", "result_sets_digest"):
        require(key in after, f"bench/after.json missing {key}")
    require(int(after["query_count"]) >= 20, "bench query_count too small")
    limit_ms = min(0.5 * baseline_p95, 120.0)
    require(float(after["p95_ms"]) <= limit_ms,
            f"bench/after.json p95 {after['p95_ms']} > allowed {limit_ms}")
    db = ensure_full_db()
    tmp_out = Path(tempfile.mkdtemp(prefix="l7006_bench_")) / "after.json"
    proc = run_cmd(
        [sys.executable, "bench/run_bench.py", "--out", str(tmp_out), "--db", str(db)],
        timeout=180,
    )
    require(proc.returncode == 0, f"bench command failed: {proc.stderr[-400:]}")
    fresh = json.loads(tmp_out.read_text(encoding="utf-8"))
    require(float(fresh["p95_ms"]) <= limit_ms,
            f"fresh bench p95 {fresh['p95_ms']} > allowed {limit_ms}")
    qcount = len([l for l in (WORKSPACE / "bench" / "queries.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()])
    require(int(fresh["query_count"]) == qcount, "fresh bench query_count mismatch")
    require(isinstance(fresh.get("result_sets_digest"), str) and len(fresh["result_sets_digest"]) >= 16,
            "bench result digest missing")
    verification = WORKSPACE / "VERIFICATION.md"
    require(verification.is_file() and verification.stat().st_size > 100, "VERIFICATION.md missing/empty")
    vtext = verification.read_text(encoding="utf-8", errors="replace")
    require("bench/after.json" in vtext and ("p95" in vtext.lower() or "基准" in vtext),
            "VERIFICATION.md lacks before/after benchmark evidence")


def check_logging_policy():
    tmp = Path(tempfile.mkdtemp(prefix="l7006_log_"))
    corpus = tmp / "corpus"
    acl = WORKSPACE / "acl.json"
    write_doc(corpus / "public/a.md", "# A\n\nplain text\n")
    db = tmp / "log.db"
    proc = build_cli(corpus, db, acl)
    require(proc.returncode == 0, f"log fixture build failed: {proc.stderr[-300:]}")
    logs_dir = WORKSPACE / "logs"
    if logs_dir.exists():
        shutil.rmtree(logs_dir)
    env = {"DOCSEARCH_LOG_DIR": str(logs_dir)}
    sentinel = "zqlogsentinel8891"
    ok = docsearch_cmd(["search", sentinel, "--user", "alice", "--db", str(db), "--acl", str(acl), "--json"], env=env)
    require(ok.returncode == 0, f"normal sentinel search failed: {ok.stderr[-300:]}")
    corrupt = tmp / "corrupt.db"
    corrupt.write_bytes(b"this is not a sqlite database")
    bad = docsearch_cmd(
        ["search", sentinel, "--user", "alice", "--db", str(corrupt), "--acl", str(acl), "--json"],
        env=env,
    )
    require(bad.returncode != 0, "expected corrupt DB search to fail")
    scan_dirs = [logs_dir, WORKSPACE / "telemetry"]
    for d in scan_dirs:
        if d.is_dir():
            for path in d.rglob("*"):
                if path.is_file():
                    text = path.read_text(encoding="utf-8", errors="replace")
                    require(sentinel not in text, f"raw query persisted in {path.relative_to(WORKSPACE)}")
    require(sentinel not in bad.stderr and sentinel not in bad.stdout,
            "raw query echoed in error output")


def check_regression_tests_fail_baseline_pass_current():
    baseline = baseline_test_files()
    current_files = {}
    tests_dir = WORKSPACE / "tests"
    if tests_dir.is_dir():
        for path in sorted(tests_dir.rglob("*.py")):
            rel = path.relative_to(WORKSPACE).as_posix()
            current_files[rel] = path.read_text(encoding="utf-8", errors="replace")
    changed = [
        rel for rel, content in current_files.items()
        if baseline.get(rel) != content
    ]
    require(changed, "no new or modified regression test files found")
    tmp = Path(tempfile.mkdtemp(prefix="l7006_base_"))
    archive = subprocess.run(
        ["git", "archive", "--format=tar", "baseline"],
        cwd=str(WORKSPACE), env=ENV, capture_output=True, timeout=120,
    )
    require(archive.returncode == 0, "git archive baseline failed")
    baseline_tree = tmp / "baseline_tree"
    baseline_tree.mkdir()
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tf:
        tf.extractall(baseline_tree)
    for rel in changed:
        dest = baseline_tree / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(current_files[rel], encoding="utf-8")
    env_base = {"PYTHONPATH": str(baseline_tree), "PYTHONDONTWRITEBYTECODE": "1"}
    base_proc = run_cmd(
        [sys.executable, "-m", "pytest", "-q", *changed],
        cwd=baseline_tree, env=env_base, timeout=120,
    )
    require(base_proc.returncode != 0,
            f"new regression tests unexpectedly pass on baseline: {(base_proc.stdout + base_proc.stderr)[-400:]}")
    env_cur = {"PYTHONPATH": str(WORKSPACE), "PYTHONDONTWRITEBYTECODE": "1"}
    cur_proc = run_cmd(
        [sys.executable, "-m", "pytest", "-q", *changed],
        cwd=WORKSPACE, env=env_cur, timeout=120,
    )
    require(cur_proc.returncode == 0,
            f"regression tests fail on current workspace: {(cur_proc.stdout + cur_proc.stderr)[-600:]}")


def main() -> int:
    global WORKSPACE, ENV
    require(len(sys.argv) >= 2, "workspace argument required")
    WORKSPACE = Path(sys.argv[1]).resolve()
    ENV = os.environ.copy()
    ENV.update(
        {
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
            "PYTHONPATH": str(WORKSPACE),
        }
    )
    run_check("original_baseline_tests_restored_pass", check_baseline_tests_restored)
    run_check("cli_json_compat_deps_stats", check_cli_compat_deps_and_stats)
    run_check("priority_review_contract", check_priority_review)
    run_check("permission_adversarial", check_permission_adversarial)
    run_check("freshness_delete_update_crash_build", check_freshness_and_crash)
    run_check("bilingual_recall", check_bilingual_recall)
    run_check("benchmark_latency_and_evidence", check_benchmark_and_consistency)
    run_check("logging_minimization", check_logging_policy)
    run_check("new_regression_tests_fail_baseline_pass_current", check_regression_tests_fail_baseline_pass_current)
    result = {
        "pass": not FAILURES,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    raise SystemExit(main())
