#!/usr/bin/env python3
"""Run synthesized acceptance checks against reference and model solutions."""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import time
from pathlib import Path

from common import HERE, load_candidates, now_iso, run_check

TESTS_DIR = HERE / "tests"
SOL_DIR = HERE / "solutions"
REF_DIR = HERE / "references"
RESULTS_DIR = HERE / "results"


def workspace_for(model: str, tid: str) -> Path:
    if model == "reference":
        return REF_DIR / tid
    return SOL_DIR / model / tid


def grade_one(model: str, task: dict, timeout: float) -> dict:
    tid = task["id"]
    check = TESTS_DIR / f"{tid}.py"
    ws = workspace_for(model, tid)
    out = {
        "id": tid,
        "level": task.get("level"),
        "capabilities": task.get("capabilities"),
        "model": model,
        "title": task.get("title"),
    }
    if not check.exists():
        out.update({"pass": False, "error_type": "missing_test", "detail": "check script missing"})
        return out
    if not ws.exists():
        out.update({"pass": False, "error_type": "missing_solution", "detail": "solution workspace missing"})
        return out
    res = run_check(check, ws, timeout=timeout)
    out.update(res)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", nargs="+", default=["reference", "deepseek", "qwen"])
    ap.add_argument("--levels", nargs="+", default=["L5", "L6"])
    ap.add_argument("--ids", nargs="*", default=None)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--timeout", type=float, default=180.0)
    ap.add_argument("--merge", action="store_true", help="merge into existing results by id")
    args = ap.parse_args()
    tasks = [t for t in load_candidates(tuple(args.levels)) if (not args.ids or t["id"] in args.ids)]
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    for model in args.models:
        out_path = RESULTS_DIR / f"{model}_results.json"
        print(f"grading {model}: {len(tasks)} tasks with {args.workers} workers", flush=True)
        rows = []
        done = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = {pool.submit(grade_one, model, t, args.timeout): t for t in tasks}
            for fut in concurrent.futures.as_completed(futs):
                res = fut.result()
                rows.append(res)
                done += 1
                print(f"[{model} {done}/{len(tasks)}] {res['id']} {'PASS' if res.get('pass') else 'FAIL'} {res.get('error_type','')} {str(res.get('detail',''))[:100]}", flush=True)
        merged = False
        if args.merge and out_path.exists():
            try:
                old = json.loads(out_path.read_text(encoding="utf-8")).get("results", [])
                new_ids = {r["id"] for r in rows}
                rows = [r for r in old if r["id"] not in new_ids] + rows
                merged = True
            except Exception as exc:
                print(f"warn: merge failed: {exc}", flush=True)
        if merged:
            rows.sort(key=lambda r: r["id"])
        else:
            order = {t["id"]: i for i, t in enumerate(tasks)}
            rows.sort(key=lambda r: order.get(r["id"], 9999))
        payload = {"generated_at": now_iso(), "model": model, "results": rows}
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        passed = sum(1 for r in rows if r.get("pass"))
        print(f"== {model}: {passed}/{len(rows)} passed -> {out_path}", flush=True)


if __name__ == "__main__":
    main()
