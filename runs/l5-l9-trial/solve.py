#!/usr/bin/env python3
"""Run solver models on L5/L6 candidate prompts and materialize returned file maps."""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import threading
import time
from pathlib import Path

from common import (
    HERE, RequestFailure, call_deepseek, call_qwen, extract_json_object,
    load_candidates, normalize_file_map, now_iso, write_workspace,
)

SOL_DIR = HERE / "solutions"
META_DIR = HERE / "solutions_meta"
LOCK = threading.Lock()


def build_solver_prompt(task: dict) -> str:
    return f"""你是资深软件工程师。请在空工作区从零完成下面的软件项目任务。仅使用 Python 3 标准库，不访问网络。
只输出一个 JSON 对象，不要 Markdown 围栏或解释。JSON 结构为 {{"files": {{"相对路径": "文件内容"}}}}。
必须包含完整可运行项目（含 __main__.py 或模块入口），确保题面中 `python -m ...` 命令可执行。
代码尽量紧凑且满足题面所有约束；确保 JSON 字符串转义正确。

题目：
{task['prompt']}
"""


def solve_one(task: dict, model: str, force: bool = False, effort: str = "max", qwen_max_tokens: int = 12000) -> dict:
    tid = task["id"]
    model_dir = SOL_DIR / model
    ws = model_dir / tid
    meta_path = META_DIR / model / f"{tid}.json"
    raw_path = model_dir / f"{tid}.raw.txt"
    if ws.exists() and meta_path.exists() and not force:
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if meta.get("status") == "ok":
                return {"id": tid, "model": model, "status": "skipped", **{k: meta.get(k) for k in ("elapsed_ms", "usage")}}
        except Exception:
            pass
    started = time.time()
    result = {"id": tid, "level": task.get("level"), "model": model, "started_at": now_iso(), "effort": effort if model == "deepseek" else None}
    try:
        if model == "deepseek":
            resp = call_deepseek(build_solver_prompt(task), max_tokens=65536, effort=effort, timeout=1500.0)
        elif model == "qwen":
            resp = call_qwen(build_solver_prompt(task), max_tokens=qwen_max_tokens, timeout=1500.0)
        else:
            raise ValueError(model)
        result.update({
            "stop_reason": resp["stop_reason"],
            "usage": resp["usage"],
            "response_id": resp.get("response_id"),
            "response_chars": len(resp["content"]),
            "elapsed_ms": int((time.time() - started) * 1000),
        })
        model_dir.mkdir(parents=True, exist_ok=True)
        raw_path.write_text(resp["content"], encoding="utf-8")
        obj, err = extract_json_object(resp["content"])
        files = None
        if obj is not None:
            files, err = normalize_file_map(obj)
        if files is None:
            result.update({"status": "parse_error", "error": err})
        else:
            write_workspace(files, ws)
            result.update({"status": "ok", "files": len(files), "bytes": sum(len(v) for v in files.values())})
    except RequestFailure as exc:
        result.update({"status": "error", "error_type": exc.kind, "error": exc.detail, "elapsed_ms": int((time.time() - started) * 1000)})
    except Exception as exc:
        result.update({"status": "error", "error_type": "exception", "error": repr(exc), "elapsed_ms": int((time.time() - started) * 1000)})
    META_DIR.mkdir(parents=True, exist_ok=True)
    (META_DIR / model).mkdir(parents=True, exist_ok=True)
    result["finished_at"] = now_iso()
    meta_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", nargs="+", default=["deepseek", "qwen"])
    ap.add_argument("--levels", nargs="+", default=["L5", "L6"])
    ap.add_argument("--ids", nargs="*", default=None)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--qwen-workers", type=int, default=4)
    ap.add_argument("--effort", default="max")
    ap.add_argument("--qwen-max-tokens", type=int, default=12000)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    tasks = [t for t in load_candidates(tuple(args.levels)) if (not args.ids or t["id"] in args.ids)]
    for model in args.models:
        workers = args.workers if model == "deepseek" else args.qwen_workers
        print(f"solving {len(tasks)} tasks with {model} ({workers} workers, effort={args.effort if model=='deepseek' else '-'})", flush=True)
        done = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(solve_one, t, model, args.force, args.effort, args.qwen_max_tokens): t for t in tasks}
            for fut in concurrent.futures.as_completed(futs):
                t = futs[fut]
                try:
                    res = fut.result()
                except Exception as exc:
                    res = {"id": t["id"], "model": model, "status": "error", "error": repr(exc)}
                done += 1
                with LOCK:
                    print(f"[{model} {done}/{len(tasks)}] {res['id']} {res['status']} files={res.get('files','-')} ms={res.get('elapsed_ms','-')} {res.get('error','')[:120]}", flush=True)


if __name__ == "__main__":
    main()
