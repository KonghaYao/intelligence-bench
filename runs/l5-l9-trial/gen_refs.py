#!/usr/bin/env python3
"""Generate reference implementations for L5/L6 tasks to validate synthesized acceptance tests."""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import threading
import time
from pathlib import Path

from common import (
    HERE, RequestFailure, call_deepseek, extract_json_object, load_candidates,
    normalize_file_map, now_iso, write_workspace,
)

REF_DIR = HERE / "references"
META_DIR = HERE / "references_meta"
LOCK = threading.Lock()


def build_prompt(task: dict) -> str:
    return f"""你是资深软件工程师。请完成下面的软件项目任务，并尽量满足全部验收条件。仅使用 Python 3 标准库，不访问网络。
只输出一个 JSON 对象，不要 Markdown 围栏或解释。JSON 结构为 {{"files": {{"相对路径": "文件内容"}}}}。
必须包含完整可运行项目（含 __main__.py 或模块入口），确保题面中 `python -m ...` 命令可执行。

题目：
{task['prompt']}

验收条件：
{task.get('acceptance', '')}

参考语义：
{task.get('answer', '')}
"""


def ref_one(task: dict, force: bool = False, effort: str = "high", max_tokens: int = 65536) -> dict:
    tid = task["id"]
    ws = REF_DIR / tid
    meta_path = META_DIR / f"{tid}.json"
    raw_path = REF_DIR / f"{tid}.raw.txt"
    if ws.exists() and meta_path.exists() and not force:
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if meta.get("status") == "ok":
                return {"id": tid, "status": "skipped", **{k: meta.get(k) for k in ("elapsed_ms", "usage")}}
        except Exception:
            pass
    started = time.time()
    result = {"id": tid, "level": task.get("level"), "model": "deepseek-flash", "effort": effort, "started_at": now_iso()}
    try:
        resp = call_deepseek(build_prompt(task), max_tokens=max_tokens, effort=effort, timeout=1500.0)
        result.update({
            "stop_reason": resp["stop_reason"],
            "usage": resp["usage"],
            "response_id": resp.get("response_id"),
            "response_chars": len(resp["content"]),
            "elapsed_ms": int((time.time() - started) * 1000),
        })
        REF_DIR.mkdir(parents=True, exist_ok=True)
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
    result["finished_at"] = now_iso()
    meta_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--levels", nargs="+", default=["L5", "L6"])
    ap.add_argument("--ids", nargs="*", default=None)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--effort", default="high")
    ap.add_argument("--max-tokens", type=int, default=65536)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    tasks = [t for t in load_candidates(tuple(args.levels)) if (not args.ids or t["id"] in args.ids)]
    print(f"generating {len(tasks)} reference solutions with {args.workers} workers effort={args.effort} max_tokens={args.max_tokens}", flush=True)
    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {pool.submit(ref_one, t, args.force, args.effort, args.max_tokens): t for t in tasks}
        for fut in concurrent.futures.as_completed(futs):
            t = futs[fut]
            try:
                res = fut.result()
            except Exception as exc:
                res = {"id": t["id"], "status": "error", "error": repr(exc)}
            done += 1
            with LOCK:
                print(f"[{done}/{len(tasks)}] {res['id']} {res['status']} files={res.get('files','-')} ms={res.get('elapsed_ms','-')} {res.get('error','')[:120]}", flush=True)


if __name__ == "__main__":
    main()
