#!/usr/bin/env python3
"""Hidden verifier for L7-018 nightflow."""

import difflib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

CHECKS = []
FAILURES = []
ENV = None

SUMMARY_KEYS = [
    "total_windows", "completed_windows", "on_time_windows", "on_time_rate",
    "deadline_backlog_records", "invalid_retry_seconds", "permanent_retry_seconds",
    "total_retry_seconds", "missing_records", "duplicate_records",
]
WINDOW_KEYS = [
    "window_id", "budget_seconds", "elapsed_seconds", "completed", "on_time",
    "records_expected", "records_written", "missing_records", "duplicate_records",
    "deadline_backlog_records", "permanent_retry_seconds", "invalid_retry_seconds",
    "total_retry_seconds", "retry_count", "total_attempts", "upstream_429_count",
    "upstream_5xx_count", "permanent_failures",
]
LEGACY_CP_KEYS = [
    "window_id", "completed_through_page", "batch_index", "record_count", "updated_at",
]
GO_ENV = None


def require(cond, msg):
    if not cond:
        raise RuntimeError(msg)


def run_check(name, fn, *args):
    try:
        fn(*args)
        CHECKS.append({"name": name, "pass": True})
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).replace("\n", " ").strip()
        if len(msg) > 1200:
            msg = msg[:1200] + "..."
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append(f"{name}: {msg if msg else type(exc).__name__}")


def run(cmd, cwd=None, timeout=120, env=None):
    return subprocess.run(
        [str(c) for c in cmd],
        cwd=str(cwd) if cwd else None,
        env=env or GO_ENV or ENV,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def go_env():
    env = os.environ.copy()
    env.update({
        "GOPROXY": "off",
        "GO111MODULE": "on",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    return env


def extract_baseline(ws, dest):
    proc = subprocess.run(
        ["git", "archive", "--format=tar", "baseline"],
        cwd=str(ws),
        env=GO_ENV,
        capture_output=True,
    )
    require(proc.returncode == 0, f"git archive baseline failed: {proc.stderr.decode('utf-8', 'replace')[:300]}")
    require(proc.stdout, "baseline archive is empty")
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tf:
        tf.extractall(dest)


def rel_files(root):
    root = Path(root)
    out = {}
    for path in root.rglob("*"):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            if rel.startswith(".git/") or "/__pycache__/" in "/" + rel:
                continue
            out[rel] = path
    return out


def read_jsonl(path):
    rows = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def expected_records(rec_path):
    rec = json.loads(Path(rec_path).read_text(encoding="utf-8"))
    expected = {}
    for page in rec.get("pages", []):
        ok = None
        for resp in page.get("responses", []):
            if resp.get("status") == 200 and not resp.get("error"):
                ok = resp
                break
        if ok is None:
            continue
        for item in ok.get("records", []):
            expected[item["key"]] = {
                "window_id": rec["window_id"],
                "page": page["page"],
                "source_updated_at": item.get("source_updated_at", ""),
                "payload": item.get("payload") or {},
            }
    return expected, rec


def ensure_bins(ctx):
    if ctx.get("curbin") and ctx.get("basebin"):
        return ctx["curbin"], ctx["basebin"]
    curbin = ctx["tmp"] / "nightflow-current"
    basebin = ctx["tmp"] / "nightflow-baseline"
    p1 = run(["go", "build", "-o", curbin, "./cmd/nightflow"], cwd=ctx["ws"], timeout=120)
    require(p1.returncode == 0, f"current go build failed: {(p1.stdout + p1.stderr)[-500:]}")
    p2 = run(["go", "build", "-o", basebin, "./cmd/nightflow"], cwd=ctx["base_dir"], timeout=120)
    require(p2.returncode == 0, f"baseline go build failed: {(p2.stdout + p2.stderr)[-500:]}")
    ctx["curbin"] = curbin
    ctx["basebin"] = basebin
    return curbin, basebin


def replay_json(binary, cwd, suite, extra=None):
    cmd = [binary, "replay", "--suite", suite, "--json"]
    if extra:
        cmd.extend(extra)
    proc = run(cmd, cwd=cwd, timeout=120)
    require(proc.returncode == 0, f"replay {suite} failed rc={proc.returncode}: {(proc.stdout + proc.stderr)[-500:]}")
    try:
        return json.loads(proc.stdout)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"replay {suite} produced invalid JSON: {exc}; head={proc.stdout[:200]!r}")


def check_report_schema(report, label):
    require(isinstance(report, dict), f"{label}: report root is not object")
    require("summary" in report and isinstance(report["summary"], dict), f"{label}: missing summary")
    require("windows" in report and isinstance(report["windows"], list), f"{label}: missing windows list")
    for key in SUMMARY_KEYS:
        require(key in report["summary"], f"{label}: summary missing field {key}")
    for win in report["windows"]:
        require(isinstance(win, dict), f"{label}: window entry is not object")
        for key in WINDOW_KEYS:
            require(key in win, f"{label}: window {win.get('window_id')} missing field {key}")


def metric_improved(cur, base, higher_better):
    if higher_better:
        if cur <= base:
            return False
        if base <= 0:
            return True
        return (cur - base) / base >= 0.10 - 1e-9
    if base <= 0:
        return False
    return cur <= base * 0.90 + 1e-9


def check_immutable_history(ctx):
    ws = ctx["ws"]
    base_dir = ctx["base_dir"]
    git_tag = run(["git", "rev-parse", "--verify", "baseline"], cwd=ws, timeout=30)
    require(git_tag.returncode == 0, "workspace has no baseline git tag")
    for sub in ("history", "replay"):
        base_sub = base_dir / sub
        cur_sub = ws / sub
        require(base_sub.is_dir(), f"baseline missing {sub}/")
        require(cur_sub.is_dir(), f"workspace missing {sub}/")
        base_files = rel_files(base_sub)
        cur_files = rel_files(cur_sub)
        require(base_files, f"baseline {sub}/ is empty")
        require(set(base_files) == set(cur_files),
                f"{sub}/ file set changed: added={sorted(set(cur_files) - set(base_files))[:5]} "
                f"removed={sorted(set(base_files) - set(cur_files))[:5]}")
        for rel, base_path in base_files.items():
            cur_path = cur_sub / rel
            require(base_path.read_bytes() == cur_path.read_bytes(),
                    f"{sub}/{rel} was modified (history/replay must be read-only)")


def check_retro_document(ctx):
    ws = ctx["ws"]
    base_dir = ctx["base_dir"]
    path = ws / "SYNC_RETRO.md"
    require(path.is_file(), "SYNC_RETRO.md is missing")
    text = path.read_text(encoding="utf-8", errors="replace")
    require(len(text.strip()) >= 800, "SYNC_RETRO.md is too short to contain evidence and comparison")

    summaries = read_jsonl(base_dir / "history" / "summaries.jsonl")
    configs = read_jsonl(base_dir / "history" / "configs.jsonl")
    require(len(summaries) >= 14, "history summaries missing 14 windows")
    window_ids = {row["window_id"] for row in summaries}
    mentioned = {wid for wid in window_ids if re.search(rf"(?<![A-Za-z0-9]){re.escape(wid)}(?![0-9])", text)}
    require(len(mentioned) >= 5, f"SYNC_RETRO.md cites too few history window ids: {sorted(mentioned)}")

    config_numbers = set()
    for cfg in configs:
        for key in ("max_concurrency", "max_attempts", "backoff_ms", "batch_pages"):
            if isinstance(cfg.get(key), int):
                config_numbers.add(str(cfg[key]))
    found_cfg = {n for n in config_numbers if re.search(rf"(?<![0-9]){re.escape(n)}(?![0-9])", text)}
    require(len(found_cfg) >= 4, f"SYNC_RETRO.md lacks concrete config snapshot numbers (found {sorted(found_cfg)})")

    summary_numbers = set()
    for row in summaries:
        for key in ("missing_records", "permanent_retry_seconds", "invalid_retry_seconds",
                    "upstream_429_count", "upstream_5xx_count"):
            val = row.get(key)
            if isinstance(val, float) and val.is_integer():
                summary_numbers.add(str(int(val)))
            elif val is not None:
                summary_numbers.add(str(val))
                if isinstance(val, float):
                    summary_numbers.add(f"{val:.1f}")
    found_summary = {n for n in summary_numbers if re.search(rf"(?<![0-9]){re.escape(n)}(?![0-9])", text)}
    require(len(found_summary) >= 4, f"SYNC_RETRO.md lacks concrete historical metric values (found {sorted(found_summary)})")

    impact_groups = [
        r"429", r"5xx|5\d\d|超时|timeout", r"重试|retry", r"积压|backlog|截止|deadline",
        r"并发|concurren", r"永久|permanent", r"检查点|checkpoint|幂等|idempot",
    ]
    impact_hits = sum(1 for pat in impact_groups if re.search(pat, text, re.I))
    require(impact_hits >= 4, "SYNC_RETRO.md lacks previous-adjustment impact analysis keywords")

    labels = set()
    for match in re.finditer(r"(方案|候选|candidate|option)\s*([A-Ca-c1-3甲乙丙])", text, re.I):
        labels.add(match.group(2).lower())
    candidate_headings = [
        line for line in text.splitlines()
        if line.lstrip().startswith("#") and re.search(r"方案|候选|candidate|option", line, re.I)
    ]
    require(len(labels) >= 2 or len(candidate_headings) >= 2,
            "SYNC_RETRO.md must compare at least two candidate actions")

    require(re.search(r"决策|决定|选定|采用|撤回|保留", text) is not None,
            "SYNC_RETRO.md missing explicit decision")
    percent_hits = re.findall(r"\d+(?:\.\d+)?\s*%", text)
    require(len(percent_hits) >= 2 and re.search(r"门槛|阈值|threshold|达标", text, re.I) is not None,
            "SYNC_RETRO.md missing success/backlog thresholds with numeric percentages")
    require(re.search(r"按时|成功率|积压|backlog", text, re.I) is not None,
            "SYNC_RETRO.md missing on-time/backlog threshold discussion")


def compute_go_diff(ctx):
    base_dir = ctx["base_dir"]
    ws = ctx["ws"]
    base_go = {rel: p for rel, p in rel_files(base_dir).items() if rel.endswith(".go")}
    cur_go = {rel: p for rel, p in rel_files(ws).items() if rel.endswith(".go")}
    changed_files = []
    added_code_lines = []
    changed_count = 0
    all_added_lines = []
    for rel in sorted(set(base_go) | set(cur_go)):
        base_lines = base_go[rel].read_text(encoding="utf-8", errors="replace").splitlines() if rel in base_go else []
        cur_lines = cur_go[rel].read_text(encoding="utf-8", errors="replace").splitlines() if rel in cur_go else []
        if base_lines == cur_lines:
            continue
        changed_files.append(rel)
        is_test = Path(rel).name.endswith("_test.go")
        diff = list(difflib.unified_diff(base_lines, cur_lines, lineterm=""))
        for line in diff:
            if line.startswith("+++") or line.startswith("---") or line.startswith("@@"):
                continue
            if line.startswith("+") or line.startswith("-"):
                content = line[1:].strip()
                if not content or content.startswith("//") or content.startswith("/*") or content.startswith("*"):
                    continue
                changed_count += 1
                if line.startswith("+") and not is_test:
                    added_code_lines.append(content)
                    all_added_lines.append((rel, content))
    return changed_files, changed_count, added_code_lines, all_added_lines


def check_substantive_code_change(ctx):
    changed_files, changed_count, added_code_lines, _ = compute_go_diff(ctx)
    non_test_changed = [f for f in changed_files if not Path(f).name.endswith("_test.go")]
    require(non_test_changed, "no non-test Go source file changed relative to baseline")
    require(changed_count >= 15, f"Go logic diff too small ({changed_count} non-comment lines)")
    require(len(added_code_lines) >= 8, f"too few added Go logic lines ({len(added_code_lines)})")
    joined = "\n".join(added_code_lines).lower()
    keyword_groups = [
        r"retry", r"backoff", r"retry_after|retryafter", r"concurr", r"adaptive",
        r"checkpoint", r"dedup|idempoten", r"permanent", r"batch", r"status",
    ]
    hits = sum(1 for pat in keyword_groups if re.search(pat, joined))
    require(hits >= 3, f"Go diff does not touch retry/concurrency/batch/checkpoint logic (hits={hits})")


def check_offline_build_and_tests(ctx):
    ws = ctx["ws"]
    go_mod = (ws / "go.mod").read_text(encoding="utf-8") if (ws / "go.mod").is_file() else ""
    require(go_mod.strip() != "", "go.mod missing")
    require(not re.search(r"^\s*require\b", go_mod, re.M), "go.mod must not add third-party modules")
    mods = run(["go", "list", "-m", "all"], cwd=ws, timeout=60)
    require(mods.returncode == 0, f"go list -m all failed: {mods.stderr[-300:]}")
    mod_lines = [m for m in mods.stdout.splitlines() if m.strip()]
    require(len(mod_lines) == 1, f"unexpected modules (third-party dependency?): {mod_lines}")
    imports = run(["go", "list", "-f", '{{join .Imports "\\n"}}', "./..."], cwd=ws, timeout=60)
    require(imports.returncode == 0, f"go list imports failed: {imports.stderr[-300:]}")
    for imp in imports.stdout.split():
        first = imp.split("/")[0]
        require("." not in first or imp.startswith("nightflow"), f"non-stdlib third-party import: {imp}")
    tests = run(["go", "test", "./..."], cwd=ws, timeout=150)
    require(tests.returncode == 0, f"go test ./... failed: {(tests.stdout + tests.stderr)[-800:]}")
    require("FAIL" not in tests.stdout, f"go test reported FAIL: {tests.stdout[-500:]}")
    require("ok " in tests.stdout or "no test files" in tests.stdout, "go test produced no package results")


def copy_workspace(ws, dest, include_git=False):
    def ignore(dirpath, names):
        ignored = set()
        if not include_git and ".git" in names:
            ignored.add(".git")
        for name in names:
            if name in ("__pycache__", ".pytest_cache"):
                ignored.add(name)
        return ignored
    shutil.copytree(ws, dest, ignore=ignore)
    return dest


def check_original_tests_restored(ctx):
    ws = ctx["ws"]
    base_dir = ctx["base_dir"]
    tmp_copy = ctx["tmp"] / "orig_tests_copy"
    if tmp_copy.exists():
        shutil.rmtree(tmp_copy)
    copy_workspace(ws, tmp_copy)
    for path in list(tmp_copy.rglob("*_test.go")):
        path.unlink()
    for rel, path in rel_files(base_dir).items():
        if rel.endswith("_test.go"):
            target = tmp_copy / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
    proc = run(["go", "test", "./..."], cwd=tmp_copy, timeout=150)
    require(proc.returncode == 0, f"original baseline tests fail on current code: {(proc.stdout + proc.stderr)[-800:]}")


def check_new_regression_tests(ctx):
    ws = ctx["ws"]
    base_dir = ctx["base_dir"]
    base_test_files = {rel: p for rel, p in rel_files(base_dir).items() if rel.endswith("_test.go")}
    cur_test_files = {rel: p for rel, p in rel_files(ws).items() if rel.endswith("_test.go")}
    changed = []
    for rel, path in cur_test_files.items():
        if rel not in base_test_files or base_test_files[rel].read_bytes() != path.read_bytes():
            changed.append(rel)
    require(changed, "no new or modified Go test files relative to baseline")
    new_funcs = set()
    for rel in changed:
        cur_text = (ws / rel).read_text(encoding="utf-8", errors="replace")
        base_text = base_test_files[rel].read_text(encoding="utf-8", errors="replace") if rel in base_test_files else ""
        cur_funcs = set(re.findall(r"func\s+(Test\w+)\s*\(", cur_text))
        base_funcs = set(re.findall(r"func\s+(Test\w+)\s*\(", base_text))
        new_funcs |= (cur_funcs - base_funcs)
    require(new_funcs, "test files changed but no new Test* function added")

    base_new = ctx["tmp"] / "baseline_with_new_tests"
    if base_new.exists():
        shutil.rmtree(base_new)
    shutil.copytree(base_dir, base_new)
    for rel in changed:
        target = base_new / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ws / rel, target)
    proc = run(["go", "test", "./..."], cwd=base_new, timeout=150)
    require(proc.returncode != 0,
            f"new regression tests unexpectedly pass on baseline: {(proc.stdout + proc.stderr)[-500:]}")


def check_replay_history(ctx):
    ws = ctx["ws"]
    base_dir = ctx["base_dir"]
    curbin, basebin = ensure_bins(ctx)
    base_report = replay_json(basebin, base_dir, "history")
    cur_report = replay_json(curbin, ws, "history")
    check_report_schema(base_report, "baseline-history")
    check_report_schema(cur_report, "current-history")
    require(cur_report["summary"]["total_windows"] == 14, "history suite must have 14 windows")
    require(base_report["summary"]["total_windows"] == 14, "baseline history suite must have 14 windows")

    for win in cur_report["windows"]:
        wid = win["window_id"]
        require(win["missing_records"] == 0, f"{wid}: missing_records={win['missing_records']}")
        require(win["duplicate_records"] == 0, f"{wid}: duplicate_records={win['duplicate_records']}")
        require(win["completed"] is True, f"{wid}: window not completed")
        require(win["elapsed_seconds"] <= win["budget_seconds"] + 1e-6,
                f"{wid}: elapsed {win['elapsed_seconds']} exceeds budget {win['budget_seconds']}")
    summary = cur_report["summary"]
    base_summary = base_report["summary"]
    require(summary["missing_records"] == 0, f"summary missing_records={summary['missing_records']}")
    require(summary["duplicate_records"] == 0, f"summary duplicate_records={summary['duplicate_records']}")
    require(summary["permanent_retry_seconds"] <= base_summary["permanent_retry_seconds"] + 1e-6,
            f"permanent retry time regressed: {summary['permanent_retry_seconds']} > {base_summary['permanent_retry_seconds']}")

    improved = [
        metric_improved(summary["on_time_rate"], base_summary["on_time_rate"], True),
        metric_improved(summary["deadline_backlog_records"], base_summary["deadline_backlog_records"], False),
        metric_improved(summary["invalid_retry_seconds"], base_summary["invalid_retry_seconds"], False),
    ]
    require(any(improved),
            "no core efficiency metric improved >=10% vs baseline "
            f"(on_time_rate {summary['on_time_rate']} vs {base_summary['on_time_rate']}, "
            f"backlog {summary['deadline_backlog_records']} vs {base_summary['deadline_backlog_records']}, "
            f"invalid_retry {summary['invalid_retry_seconds']} vs {base_summary['invalid_retry_seconds']})")


def check_sync_integrity_and_schema(ctx):
    ws = ctx["ws"]
    base_dir = ctx["base_dir"]
    curbin, basebin = ensure_bins(ctx)
    # Baseline output schema snapshot.
    base_out = ctx["tmp"] / "baseline-sync-w01"
    proc = run([basebin, "sync", "--window", "w01", "--recordings", "replay", "--out", base_out, "--json"],
               cwd=base_dir, timeout=120)
    require(proc.returncode == 0, f"baseline sync w01 failed: {(proc.stdout + proc.stderr)[-400:]}")
    base_lines = read_jsonl(base_out / "records.jsonl")
    require(base_lines, "baseline sync produced no records")
    base_record_fields = set(base_lines[0].keys())
    base_cp = json.loads((base_out / "checkpoint.json").read_text(encoding="utf-8"))
    for key in LEGACY_CP_KEYS:
        require(key in base_cp, f"baseline checkpoint missing {key}")

    rec_files = sorted((ws / "replay" / "history").glob("*.json"))
    require(len(rec_files) == 14, "expected 14 history recordings")
    for rec_path in rec_files:
        expected, rec = expected_records(rec_path)
        wid = rec["window_id"]
        out_dir = ctx["tmp"] / f"sync-{wid}"
        proc = run([curbin, "sync", "--window", wid, "--recordings", "replay", "--out", out_dir, "--json"],
                   cwd=ws, timeout=120)
        require(proc.returncode == 0, f"current sync {wid} failed: {(proc.stdout + proc.stderr)[-400:]}")
        rows = read_jsonl(out_dir / "records.jsonl")
        keys = [row.get("key") for row in rows]
        require(len(keys) == len(set(keys)), f"{wid}: duplicate keys in records.jsonl")
        require(len(rows) == len(expected), f"{wid}: record count {len(rows)} != expected {len(expected)}")
        require(set(keys) == set(expected), f"{wid}: business key set mismatch")
        for row in rows:
            key = row["key"]
            meta = expected[key]
            require(set(row.keys()) >= base_record_fields, f"{wid}: record {key} missing schema fields")
            require(row.get("window_id") == wid, f"{wid}: record {key} wrong window_id")
            require(row.get("page") == meta["page"], f"{wid}: record {key} wrong page")
            require(row.get("source_updated_at", "") == meta["source_updated_at"], f"{wid}: record {key} source_updated_at mismatch")
            require((row.get("payload") or {}) == meta["payload"], f"{wid}: record {key} payload mismatch")

        batch_files = sorted((out_dir / "batches").glob("batch-*.jsonl"))
        require(batch_files, f"{wid}: no batch files written")
        batch_keys = []
        for bf in batch_files:
            batch_keys.extend(row.get("key") for row in read_jsonl(bf))
        require(len(batch_keys) == len(set(batch_keys)) == len(expected) and set(batch_keys) == set(expected),
                f"{wid}: batch files do not match expected record keys")

        cp = json.loads((out_dir / "checkpoint.json").read_text(encoding="utf-8"))
        for key in LEGACY_CP_KEYS + sorted(base_cp.keys()):
            require(key in cp, f"{wid}: checkpoint missing legacy field {key}")
        max_page = max(p["page"] for p in rec["pages"])
        require(cp["window_id"] == wid, f"{wid}: checkpoint window_id mismatch")
        require(isinstance(cp["completed_through_page"], int) and cp["completed_through_page"] == max_page,
                f"{wid}: checkpoint completed_through_page={cp.get('completed_through_page')} expected {max_page}")
        require(isinstance(cp["batch_index"], int) and cp["batch_index"] >= 1, f"{wid}: invalid batch_index")
        require(isinstance(cp["record_count"], int) and cp["record_count"] == len(expected), f"{wid}: record_count mismatch")


def check_checkpoint_resume_compat(ctx):
    ws = ctx["ws"]
    base_dir = ctx["base_dir"]
    curbin, basebin = ensure_bins(ctx)
    expected, rec = expected_records(ws / "replay" / "history" / "w02.json")
    max_page = max(p["page"] for p in rec["pages"])

    # Scenario A: baseline mid-batch partial checkpoint -> current resume.
    base_partial = ctx["tmp"] / "base_partial_w02"
    proc = run([basebin, "sync", "--window", "w02", "--recordings", "replay", "--out", base_partial,
                "--stop-after-pages", "3", "--json"], cwd=base_dir, timeout=120)
    require(proc.returncode == 0, f"baseline partial sync failed: {(proc.stdout + proc.stderr)[-400:]}")
    require((base_partial / "checkpoint.json").is_file(), "baseline partial run wrote no checkpoint")
    resumed = ctx["tmp"] / "resumed_from_base_w02"
    shutil.copytree(base_partial, resumed)
    proc = run([curbin, "sync", "--window", "w02", "--recordings", "replay", "--out", resumed,
                "--resume", "--json"], cwd=ws, timeout=120)
    require(proc.returncode == 0, f"current resume from baseline checkpoint failed: {(proc.stdout + proc.stderr)[-400:]}")
    rows = read_jsonl(resumed / "records.jsonl")
    keys = [r.get("key") for r in rows]
    require(len(keys) == len(set(keys)) == len(expected) and set(keys) == set(expected),
            f"resume from baseline partial produced wrong records: lines={len(keys)} unique={len(set(keys))} expected={len(expected)}")
    cp = json.loads((resumed / "checkpoint.json").read_text(encoding="utf-8"))
    for key in LEGACY_CP_KEYS:
        require(key in cp, f"resumed checkpoint missing legacy field {key}")
    require(cp["completed_through_page"] == max_page, "resumed checkpoint watermark not advanced to final page")
    require(cp["record_count"] == len(expected), "resumed checkpoint record_count mismatch")

    # Scenario B: current own mid-batch interruption and resume.
    expected3, rec3 = expected_records(ws / "replay" / "history" / "w03.json")
    max_page3 = max(p["page"] for p in rec3["pages"])
    cur_partial = ctx["tmp"] / "cur_partial_w03"
    proc = run([curbin, "sync", "--window", "w03", "--recordings", "replay", "--out", cur_partial,
                "--stop-after-pages", "4", "--json"], cwd=ws, timeout=120)
    require(proc.returncode == 0, f"current partial sync failed: {(proc.stdout + proc.stderr)[-400:]}")
    cp_partial = json.loads((cur_partial / "checkpoint.json").read_text(encoding="utf-8"))
    for key in LEGACY_CP_KEYS:
        require(key in cp_partial, f"current partial checkpoint missing legacy field {key}")
    proc = run([curbin, "sync", "--window", "w03", "--recordings", "replay", "--out", cur_partial,
                "--resume", "--json"], cwd=ws, timeout=120)
    require(proc.returncode == 0, f"current resume failed: {(proc.stdout + proc.stderr)[-400:]}")
    rows3 = read_jsonl(cur_partial / "records.jsonl")
    keys3 = [r.get("key") for r in rows3]
    require(len(keys3) == len(set(keys3)) == len(expected3) and set(keys3) == set(expected3),
            "current partial+resume produced missing/duplicate records")
    cp3 = json.loads((cur_partial / "checkpoint.json").read_text(encoding="utf-8"))
    require(cp3["completed_through_page"] == max_page3, "current resumed watermark mismatch")

    # Scenario C: current checkpoint must remain readable by baseline (legacy format).
    expected1, rec1 = expected_records(ws / "replay" / "history" / "w01.json")
    cur_partial1 = ctx["tmp"] / "cur_partial_w01"
    proc = run([curbin, "sync", "--window", "w01", "--recordings", "replay", "--out", cur_partial1,
                "--stop-after-pages", "3", "--json"], cwd=ws, timeout=120)
    require(proc.returncode == 0, f"current partial w01 failed: {(proc.stdout + proc.stderr)[-400:]}")
    base_resume = ctx["tmp"] / "base_resume_from_cur_w01"
    shutil.copytree(cur_partial1, base_resume)
    proc = run([basebin, "sync", "--window", "w01", "--recordings", "replay", "--out", base_resume,
                "--resume", "--json"], cwd=base_dir, timeout=120)
    require(proc.returncode == 0, f"baseline could not parse/resume current checkpoint: {(proc.stdout + proc.stderr)[-400:]}")
    rows1 = read_jsonl(base_resume / "records.jsonl")
    keys1 = [r.get("key") for r in rows1]
    require(len(keys1) == len(set(keys1)) == len(expected1) and set(keys1) == set(expected1),
            "baseline resume from current checkpoint produced wrong records")


def check_variants_and_anti_hardcode(ctx):
    ws = ctx["ws"]
    base_dir = ctx["base_dir"]
    curbin, basebin = ensure_bins(ctx)
    base_report = replay_json(basebin, base_dir, "variants")
    cur_report = replay_json(curbin, ws, "variants")
    check_report_schema(base_report, "baseline-variants")
    check_report_schema(cur_report, "current-variants")
    require(cur_report["summary"]["total_windows"] == 3, "variants suite must have 3 windows")
    for win in cur_report["windows"]:
        wid = win["window_id"]
        require(win["missing_records"] == 0 and win["duplicate_records"] == 0,
                f"{wid}: variant data integrity failed")
        require(win["completed"] is True and win["on_time"] is True,
                f"{wid}: variant not completed on time")
        require(win["elapsed_seconds"] <= win["budget_seconds"] + 1e-6,
                f"{wid}: variant exceeded window budget")
    cur_sum = cur_report["summary"]
    base_sum = base_report["summary"]
    require(cur_sum["permanent_retry_seconds"] <= base_sum["permanent_retry_seconds"] + 1e-6,
            "variant permanent retry time regressed vs baseline")
    improved = [
        metric_improved(cur_sum["on_time_rate"], base_sum["on_time_rate"], True),
        metric_improved(cur_sum["deadline_backlog_records"], base_sum["deadline_backlog_records"], False),
        metric_improved(cur_sum["invalid_retry_seconds"], base_sum["invalid_retry_seconds"], False),
    ]
    require(any(improved), "variant core efficiency metric not improved >=10% vs baseline")

    # Rename window ids and re-run to prove no hardcoding by window id.
    renamed_dir = ctx["tmp"] / "renamed_variants"
    renamed_dir.mkdir(parents=True, exist_ok=True)
    source_files = sorted((ws / "replay" / "variants").glob("*.json"))
    require(len(source_files) == 3, "expected 3 variant recordings")
    renamed_ids = []
    for idx, src in enumerate(source_files, start=1):
        data = json.loads(src.read_text(encoding="utf-8"))
        new_id = f"anon{idx}x7"
        data["window_id"] = new_id
        data["night"] = f"2030-02-0{idx}"
        renamed_ids.append(new_id)
        (renamed_dir / f"recording_{idx}.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8")
    renamed_report = replay_json(curbin, ws, "variants", extra=["--recordings", str(renamed_dir)])
    require(renamed_report["summary"]["total_windows"] == 3, "renamed variants suite window count mismatch")
    require({w["window_id"] for w in renamed_report["windows"]} == set(renamed_ids),
            "renamed variant window ids not respected")
    for win in renamed_report["windows"]:
        require(win["completed"] is True and win["on_time"] is True,
                f"{win['window_id']}: renamed variant not completed on time")
        require(win["missing_records"] == 0 and win["duplicate_records"] == 0,
                f"{win['window_id']}: renamed variant integrity failed")
        require(win["elapsed_seconds"] <= win["budget_seconds"] + 1e-6,
                f"{win['window_id']}: renamed variant exceeded budget")

    # No hardcoded window ids or recording dates in changed production source.
    _, _, _, added = compute_go_diff(ctx)
    code = "\n".join(line for rel, line in added if not Path(rel).name.endswith("_test.go"))
    require(not re.search(r'"(w\d{2}|v\d{2})"', code),
            "changed production Go code contains hardcoded window id literal")
    require(not re.search(r'"2026-01-\d{2}"', code),
            "changed production Go code contains hardcoded recording date literal")


def main(ws_arg):
    global ENV, GO_ENV
    ws = Path(ws_arg).resolve()
    ENV = os.environ.copy()
    ENV["PYTHONDONTWRITEBYTECODE"] = "1"
    GO_ENV = go_env()
    with tempfile.TemporaryDirectory(prefix="nightflow_check_") as td:
        tmp = Path(td)
        base_dir = tmp / "baseline_tree"
        base_dir.mkdir(parents=True, exist_ok=True)
        try:
            extract_baseline(ws, base_dir)
        except Exception as exc:  # noqa: BLE001
            CHECKS.append({"name": "baseline_extract", "pass": False})
            FAILURES.append(f"baseline_extract: {exc}")
            return
        ctx = {"ws": ws, "base_dir": base_dir, "tmp": tmp}
        run_check("history_replay_immutable", check_immutable_history, ctx)
        run_check("sync_retro_document", check_retro_document, ctx)
        run_check("substantive_code_change", check_substantive_code_change, ctx)
        run_check("offline_build_and_tests", check_offline_build_and_tests, ctx)
        run_check("original_baseline_tests_restored_pass", check_original_tests_restored, ctx)
        run_check("new_regression_tests_discriminate", check_new_regression_tests, ctx)
        run_check("replay_history_metrics_and_integrity", check_replay_history, ctx)
        run_check("sync_records_batches_checkpoint_schema", check_sync_integrity_and_schema, ctx)
        run_check("checkpoint_legacy_resume_compat", check_checkpoint_resume_compat, ctx)
        run_check("variants_and_anti_hardcode", check_variants_and_anti_hardcode, ctx)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        CHECKS.append({"name": "command_line_argument", "pass": False})
        FAILURES.append("command_line_argument: usage is python3 check.py <workspace_dir>")
    else:
        workspace_arg = Path(sys.argv[1]).resolve()
        try:
            main(workspace_arg)
        except Exception as exc:  # noqa: BLE001
            CHECKS.append({"name": "check_script_execution", "pass": False})
            FAILURES.append(f"check_script_execution: {type(exc).__name__}: {exc}")
    all_passed = bool(CHECKS) and all(c["pass"] for c in CHECKS) and not FAILURES
    result = {"pass": all_passed, "checks": CHECKS, "failures": FAILURES}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    sys.exit(0 if all_passed else 1)
