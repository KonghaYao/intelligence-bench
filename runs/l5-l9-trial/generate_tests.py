#!/usr/bin/env python3
"""Generate executable acceptance check scripts for L5/L6 candidate tasks using DeepSeek."""
from __future__ import annotations

import argparse
import ast
import concurrent.futures
import json
import re
import threading
import time
from pathlib import Path

from common import HERE, RequestFailure, call_deepseek, load_candidates, now_iso

TESTS_DIR = HERE / "tests"
META_DIR = HERE / "tests_meta"
LOCK = threading.Lock()
_FENCE_RE = re.compile(r"```(?:json|python|py)?\s*\n?(.*?)```", re.S)


def extract_python_code(text: str) -> str:
    """Pick the largest fenced block (or raw text) that parses as Python."""
    blocks = [m.group(1).strip() for m in _FENCE_RE.finditer(text or "")]
    blocks.sort(key=len, reverse=True)
    raw = (text or "").strip()
    candidates = blocks + ([raw] if raw else [])
    for cand in candidates:
        if not cand:
            continue
        try:
            ast.parse(cand)
            return cand
        except SyntaxError:
            continue
    return blocks[0] if blocks else raw


def build_prompt(task: dict) -> str:
    return f"""你是严格的基准评测工程师。请根据下面的题目和验收条件，为一个待测项目编写独立自动验收脚本 `check.py`（Python 3 标准库）。

要求：
- 脚本用法：`python3 check.py <workspace_dir>`；
- check.py 必须通过命令行参数接收工作区目录；
- 使用 tempfile 在临时目录创建测试输入和输出，不修改工作区（可以在临时目录中建 fixture 文件，但绝不能在 workspace_dir 下写测试产物）；
- 在 workspace_dir 下以 `sys.executable -m <包名/模块名>` 运行被测项目（设置 `PYTHONPATH=workspace_dir`、`cwd=workspace_dir`），也可以 import 包；找不到包或命令失败要判失败，不能跳过；
- 检查题目和验收条件中全部可自动验证的断言：正例的字段/依赖/拓扑/摘要/退出码，重复运行字节一致，错误输入的退出码与 stderr 错误码前缀，失败时不写输出，validate 正反例，以及验收条件里逐条列出的具体数字/边界/持久化/幂等/并发/恢复/迁移/门禁等行为；
- 不要只检查文件存在或只做静态文本匹配；要真正执行 CLI/API 并检查行为语义；
- 题目未规定内部实现结构时，不要假设具体文件/函数名，只测试题面承诺的 CLI/API/输出契约；题面未约定的内部格式不要过度约束；
- 验收条件中的数字/名称/示例是硬性要求，逐个覆盖；
- 只输出 Python 代码，不要 Markdown 围栏，不要解释；
- 脚本最后打印单行 JSON：`{{"pass": true/false, "checks": [{{"name": "...", "pass": true/false}}], "failures": ["..."]}}`，全部通过 exit 0，否则 exit 1；
- 任何测试异常都要被捕获并记录到 failures，脚本不得因单个测试抛异常而不输出 JSON。

题目：
{task['prompt']}

验收条件：
{task.get('acceptance', '')}

参考语义（实现细节可自由，能通过验收即可）：
{task.get('answer', '')}
"""


def generate_one(task: dict, force: bool = False, effort: str = "high", max_tokens: int = 65536) -> dict:
    tid = task["id"]
    out_path = TESTS_DIR / f"{tid}.py"
    meta_path = META_DIR / f"{tid}.json"
    if out_path.exists() and meta_path.exists() and not force:
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if meta.get("status") == "ok" and out_path.stat().st_size > 200:
                return {"id": tid, "status": "skipped", **{k: meta.get(k) for k in ("elapsed_ms", "usage")}}
        except Exception:
            pass
    started = time.time()
    result = {"id": tid, "model": "deepseek-flash", "effort": effort, "generated_at": now_iso()}
    try:
        resp = call_deepseek(build_prompt(task), max_tokens=max_tokens, effort=effort, timeout=1500.0)
        code = extract_python_code(resp["content"]).strip() + "\n"
        syntax_ok = bool(code.strip())
        syntax_error = None
        if syntax_ok:
            try:
                ast.parse(code)
            except SyntaxError as exc:
                syntax_ok = False
                syntax_error = str(exc)
        status = "ok" if syntax_ok else ("empty" if not code.strip() else "invalid_python")
        result.update({
            "status": status,
            "stop_reason": resp["stop_reason"],
            "usage": resp["usage"],
            "response_id": resp.get("response_id"),
            "chars": len(code),
            "elapsed_ms": int((time.time() - started) * 1000),
        })
        if syntax_error:
            result["error"] = f"syntax error: {syntax_error}"
        if status == "ok":
            TESTS_DIR.mkdir(exist_ok=True)
            META_DIR.mkdir(exist_ok=True)
            out_path.write_text(code, encoding="utf-8")
            meta_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        elif status == "empty":
            result["error"] = "empty content"
    except RequestFailure as exc:
        result.update({"status": "error", "error_type": exc.kind, "error": exc.detail, "elapsed_ms": int((time.time() - started) * 1000)})
    except Exception as exc:
        result.update({"status": "error", "error_type": "exception", "error": repr(exc), "elapsed_ms": int((time.time() - started) * 1000)})
    if result["status"] != "ok":
        META_DIR.mkdir(exist_ok=True)
        meta_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--levels", nargs="+", default=["L5", "L6"])
    ap.add_argument("--ids", nargs="*", default=None)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--effort", default="high")
    ap.add_argument("--max-tokens", type=int, default=65536)
    args = ap.parse_args()
    tasks = [t for t in load_candidates(tuple(args.levels)) if (not args.ids or t["id"] in args.ids)]
    print(f"generating {len(tasks)} check scripts with {args.workers} workers", flush=True)
    TESTS_DIR.mkdir(exist_ok=True)
    META_DIR.mkdir(exist_ok=True)
    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {pool.submit(generate_one, t, args.force, args.effort, args.max_tokens): t for t in tasks}
        for fut in concurrent.futures.as_completed(futs):
            t = futs[fut]
            try:
                res = fut.result()
            except Exception as exc:
                res = {"id": t["id"], "status": "error", "error": repr(exc)}
            done += 1
            with LOCK:
                print(f"[{done}/{len(tasks)}] {res['id']} {res['status']} chars={res.get('chars','-')} ms={res.get('elapsed_ms','-')}", flush=True)


if __name__ == "__main__":
    main()
