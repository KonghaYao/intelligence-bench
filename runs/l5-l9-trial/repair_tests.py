#!/usr/bin/env python3
"""Validate generated check scripts (syntax + empty-workspace JSON output) and repair them with the model."""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from common import (
    HERE, GRADER_PYTHON, RequestFailure, call_deepseek, load_candidates,
    now_iso, run_check, strip_fences,
)

TESTS_DIR = HERE / "tests"
META_DIR = HERE / "tests_meta"
LOCK = threading.Lock()


def compile_check(path: Path) -> str | None:
    proc = subprocess.run([GRADER_PYTHON, "-m", "py_compile", str(path)],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        return (proc.stderr or proc.stdout)[-2000:]
    return None


def check_empty(path: Path) -> str | None:
    with tempfile.TemporaryDirectory(prefix="emptyws_") as td:
        res = run_check(path, Path(td), timeout=60.0)
    if res.get("error_type") in ("grader_unparseable", "grader_exception", "timeout"):
        return f"{res.get('error_type')}: {res.get('detail','')[:2000]}"
    return None


def repair_prompt(code: str, err: str) -> str:
    return f"""下面是一个 Python 自动验收脚本 check.py，但它目前无法正常运行：
{err[:4000]}

请修复这个脚本，使其满足：
- 仅使用 Python 3 标准库；
- 接受命令行参数 `<workspace_dir>`；
- 即使 workspace_dir 中没有任何项目文件，也能捕获所有异常、打印单行 JSON `{{"pass": false, "checks": [...], "failures": [...]}}` 并以非 0 退出，不能崩溃或只输出 traceback；
- 保持原有验收检查语义，不要删除测试点来规避错误；
- 只输出完整修复后的 Python 代码，不要 Markdown 围栏或解释。

原始代码：
{code}
"""


def repair_one(task: dict, max_rounds: int = 3) -> dict:
    tid = task["id"]
    path = TESTS_DIR / f"{tid}.py"
    meta_path = META_DIR / f"{tid}.json"
    if not path.exists():
        return {"id": tid, "status": "missing"}
    meta = {}
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
    history = []
    for rnd in range(1, max_rounds + 1):
        code = path.read_text(encoding="utf-8")
        err = compile_check(path)
        if err is None:
            err = check_empty(path)
        if err is None:
            res = {"id": tid, "status": "valid" if rnd == 1 else "repaired",
                   "rounds": rnd - 1, "history": history}
            meta["validation"] = res
            meta["validated_at"] = now_iso()
            META_DIR.mkdir(parents=True, exist_ok=True)
            meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            return res
        history.append({"round": rnd, "error": err[:1000]})
        try:
            resp = call_deepseek(repair_prompt(code, err), max_tokens=65536, effort="high", timeout=1500.0)
            fixed = strip_fences(resp["content"]).strip() + "\n"
            if fixed.strip():
                path.write_text(fixed, encoding="utf-8")
        except RequestFailure as exc:
            history.append({"round": rnd, "request_error": exc.detail[:500]})
            time.sleep(2)
    res = {"id": tid, "status": "unrepaired", "rounds": max_rounds, "history": history}
    meta["validation"] = res
    meta["validated_at"] = now_iso()
    META_DIR.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return res


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--levels", nargs="+", default=["L5", "L6"])
    ap.add_argument("--ids", nargs="*", default=None)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--max-rounds", type=int, default=3)
    args = ap.parse_args()
    tasks = [t for t in load_candidates(tuple(args.levels)) if (not args.ids or t["id"] in args.ids)]
    print(f"validating/repairing {len(tasks)} check scripts", flush=True)
    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {pool.submit(repair_one, t, args.max_rounds): t for t in tasks}
        for fut in concurrent.futures.as_completed(futs):
            t = futs[fut]
            try:
                res = fut.result()
            except Exception as exc:
                res = {"id": t["id"], "status": "error", "error": repr(exc)}
            done += 1
            with LOCK:
                print(f"[{done}/{len(tasks)}] {res['id']} {res['status']} {res.get('error','')[:120]}", flush=True)


if __name__ == "__main__":
    main()
