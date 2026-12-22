#!/usr/bin/env python3
"""Shared helpers for the L5-L9 candidate-stage trial."""

from __future__ import annotations

import datetime as dt
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
CANDIDATES = REPO / "candidates"
SETTINGS_PATH = os.path.expanduser("~/.peri/settings.json")
VLLM_URL = os.environ.get("VLLM_BASE_URL", "http://127.0.0.1:8000")
QWEN_MODEL = "qwen3.8-27b"
PYTHON311 = "/root/.local/bin/python3.11"
GRADER_PYTHON = PYTHON311 if os.path.exists(PYTHON311) else sys.executable


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def load_provider() -> tuple[str, str]:
    with open(SETTINGS_PATH, encoding="utf-8") as fh:
        settings = json.load(fh)
    for p in settings.get("config", {}).get("providers", []):
        if p.get("id") == "deepseek":
            key, base = p.get("apiKey"), p.get("baseUrl")
            if not key or not base:
                raise RuntimeError("deepseek provider missing apiKey/baseUrl")
            return str(key), str(base).rstrip("/")
    raise RuntimeError("deepseek provider not found in settings")


def load_candidates(levels: tuple[str, ...] = ("L5", "L6", "L7", "L8")) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for lvl in levels:
        path = CANDIDATES / f"{lvl.lower()}.jsonl"
        if not path.exists():
            continue
        with path.open(encoding="utf-8") as fh:
            rows.extend(json.loads(line) for line in fh if line.strip())
    return rows


class RequestFailure(RuntimeError):
    def __init__(self, kind: str, detail: str):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail


def _post_json(url: str, headers: dict[str, str], body: dict[str, Any], timeout: float) -> tuple[int, Any]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(raw)
            except Exception:
                return resp.status, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        return exc.code, raw
    except TimeoutError as exc:
        raise RequestFailure("timeout", str(exc)) from exc
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
            raise RequestFailure("timeout", str(reason)) from exc
        raise RequestFailure("platform_error", f"URLError: {reason}") from exc
    except OSError as exc:
        raise RequestFailure("platform_error", f"OSError: {exc}") from exc


def call_deepseek(prompt: str, max_tokens: int = 65536, effort: str = "high",
                  timeout: float = 1200.0, attempts: int = 6) -> dict[str, Any]:
    key, base = load_provider()
    body = {
        "model": "deepseek-flash",
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
        "output_config": {"effort": effort},
    }
    headers = {
        "x-api-key": key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
        "accept": "application/json",
    }
    last: RequestFailure | None = None
    for attempt in range(1, attempts + 1):
        try:
            status, resp = _post_json(base + "/v1/messages", headers, body, timeout)
        except RequestFailure as exc:
            last = exc
            if attempt < attempts:
                time.sleep(min(60.0, 2.0 * (2 ** (attempt - 1))) + random.uniform(0, 1.5))
                continue
            raise
        if status == 200 and isinstance(resp, dict):
            content = resp.get("content") or []
            text = "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
            thinking = "".join(b.get("thinking", "") or "" for b in content if isinstance(b, dict) and b.get("type") == "thinking")
            usage = resp.get("usage") or {}
            return {
                "content": text,
                "thinking": thinking,
                "stop_reason": resp.get("stop_reason"),
                "usage": {
                    "prompt_tokens": usage.get("input_tokens"),
                    "completion_tokens": usage.get("output_tokens"),
                    "thinking_tokens": (usage.get("output_tokens_details") or {}).get("thinking_tokens"),
                    "total_tokens": (usage.get("input_tokens") or 0) + (usage.get("output_tokens") or 0),
                },
                "response_id": resp.get("id"),
                "model": resp.get("model"),
            }
        detail = f"HTTP {status}: {str(resp)[:500]}"
        if status in (408, 409, 425, 429, 500, 502, 503, 504) and attempt < attempts:
            last = RequestFailure("rate_limited" if status == 429 else "platform_error", detail)
            time.sleep(min(60.0, 2.0 * (2 ** (attempt - 1))) + random.uniform(0, 1.5))
            continue
        raise RequestFailure("platform_error", detail)
    raise last or RequestFailure("platform_error", "unknown")


def call_qwen(prompt: str, max_tokens: int = 12000, timeout: float = 1200.0,
              attempts: int = 6) -> dict[str, Any]:
    body = {
        "model": QWEN_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "top_p": 1.0,
    }
    headers = {"content-type": "application/json", "accept": "application/json"}
    last: RequestFailure | None = None
    for attempt in range(1, attempts + 1):
        try:
            status, resp = _post_json(VLLM_URL + "/v1/chat/completions", headers, body, timeout)
        except RequestFailure as exc:
            last = exc
            if attempt < attempts:
                time.sleep(min(60.0, 2.0 * (2 ** (attempt - 1))) + random.uniform(0, 1.5))
                continue
            raise
        if status == 200 and isinstance(resp, dict):
            choices = resp.get("choices") or []
            if not choices:
                raise RequestFailure("platform_error", f"empty choices: {str(resp)[:300]}")
            msg = choices[0].get("message") or {}
            usage = resp.get("usage") or {}
            return {
                "content": msg.get("content") or "",
                "thinking": msg.get("reasoning_content") or "",
                "stop_reason": choices[0].get("finish_reason"),
                "usage": {
                    "prompt_tokens": usage.get("prompt_tokens"),
                    "completion_tokens": usage.get("completion_tokens"),
                    "thinking_tokens": None,
                    "total_tokens": usage.get("total_tokens"),
                },
                "response_id": resp.get("id"),
                "model": resp.get("model"),
            }
        detail = f"HTTP {status}: {str(resp)[:500]}"
        if status in (408, 409, 425, 429, 500, 502, 503, 504) and attempt < attempts:
            last = RequestFailure("rate_limited" if status == 429 else "platform_error", detail)
            time.sleep(min(60.0, 2.0 * (2 ** (attempt - 1))) + random.uniform(0, 1.5))
            continue
        raise RequestFailure("platform_error", detail)
    raise last or RequestFailure("platform_error", "unknown")


_FENCE_RE = re.compile(r"```(?:json|python|py)?\s*\n?(.*?)```", re.S)


def strip_fences(text: str) -> str:
    text = text.strip()
    if not text:
        return text
    matches = [m.group(1).strip() for m in _FENCE_RE.finditer(text)]
    if matches:
        return max(matches, key=len)
    return text


def sanitize_json_strings(text: str) -> str:
    """Best-effort repair of common escaped-newline / invalid-escape JSON errors."""
    out: list[str] = []
    in_string = False
    i = 0
    n = len(text)
    valid_esc = set('"\\/bfnrtu')
    while i < n:
        ch = text[i]
        if not in_string:
            out.append(ch)
            if ch == '"':
                in_string = True
            i += 1
            continue
        if ch == '"':
            out.append(ch)
            in_string = False
            i += 1
            continue
        if ch == '\\':
            if i + 1 >= n:
                out.append('\\\\')
                i += 1
                continue
            nxt = text[i + 1]
            if nxt in valid_esc:
                out.append(ch)
                out.append(nxt)
            elif nxt == '\n':
                out.append('\\n')
            elif nxt == '\r':
                out.append('\\r')
                if i + 2 < n and text[i + 2] == '\n':
                    i += 1
            else:
                # preserve a literal backslash in the decoded string
                out.append('\\\\')
                out.append(nxt)
            i += 2
            continue
        if ch == '\n':
            out.append('\\n')
            i += 1
            continue
        if ch == '\r':
            out.append('\\r')
            i += 1
            continue
        if ch == '\t':
            out.append('\\t')
            i += 1
            continue
        out.append(ch)
        i += 1
    return ''.join(out)


def extract_json_object(text: str) -> tuple[dict[str, Any] | None, str | None]:
    """Extract a JSON object from model output; returns (obj, error)."""
    if not text:
        return None, "empty response"
    candidates = [text.strip()]
    fenced = strip_fences(text)
    if fenced != candidates[0]:
        candidates.insert(0, fenced)
    # Also try a substring starting at the first brace.
    first = text.find("{")
    if first > 0:
        candidates.append(text[first:])
    # Add leniently sanitized variants as a last resort.
    for base in list(candidates):
        fixed = sanitize_json_strings(base)
        if fixed != base:
            candidates.append(fixed)
    last_err = None
    for cand in candidates:
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict):
                return obj, None
        except Exception as exc:
            last_err = str(exc)
        # raw_decode from first brace
        try:
            obj, _ = json.JSONDecoder().raw_decode(cand[cand.find("{"):])
            if isinstance(obj, dict):
                return obj, None
        except Exception as exc:
            last_err = str(exc)
    return None, f"json parse error: {last_err}"


def normalize_file_map(obj: dict[str, Any]) -> tuple[dict[str, str] | None, str | None]:
    if isinstance(obj.get("files"), dict):
        files = obj["files"]
    else:
        files = obj
    if not isinstance(files, dict) or not files:
        return None, "object has no files mapping"
    out: dict[str, str] = {}
    for path, content in files.items():
        if not isinstance(path, str) or not isinstance(content, str):
            return None, f"invalid file entry for {path!r}"
        rel = path.replace("\\", "/").lstrip("./")
        if not rel or rel.startswith("/") or ".." in Path(rel).parts:
            return None, f"unsafe path {path!r}"
        out[rel] = content
    return out, None


def write_workspace(files: dict[str, str], dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        fp = dest / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")


def run_check(check_path: Path, workspace: Path, timeout: float = 150.0) -> dict[str, Any]:
    check_path = Path(check_path).resolve()
    started = time.time()
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    import tempfile
    try:
        with tempfile.TemporaryDirectory(prefix="l5l9_ws_") as td:
            ws_copy = Path(td) / "workspace"
            shutil.copytree(workspace, ws_copy)
            proc = subprocess.run(
                [GRADER_PYTHON, str(check_path), str(ws_copy)],
                cwd=str(ws_copy),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
    except subprocess.TimeoutExpired:
        return {
            "pass": False,
            "error_type": "timeout",
            "detail": f"check timed out after {timeout}s",
            "elapsed_ms": int((time.time() - started) * 1000),
        }
    except Exception as exc:
        return {
            "pass": False,
            "error_type": "grader_exception",
            "detail": repr(exc),
            "elapsed_ms": int((time.time() - started) * 1000),
        }
    out = (proc.stdout or "").strip().splitlines()
    parsed = None
    for line in reversed(out):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
                break
            except Exception:
                continue
    elapsed = int((time.time() - started) * 1000)
    if isinstance(parsed, dict) and "pass" in parsed:
        passed = bool(parsed.get("pass")) and proc.returncode == 0
        failures = parsed.get("failures") or []
        return {
            "pass": passed,
            "error_type": None if passed else "test_failure",
            "detail": "" if passed else " | ".join(str(x) for x in failures[:8])[:1200],
            "checks_total": len(parsed.get("checks") or []),
            "checks_failed": sum(1 for c in (parsed.get("checks") or []) if not c.get("pass")),
            "exit_code": proc.returncode,
            "elapsed_ms": elapsed,
            "raw_tail": (proc.stdout or "")[-500:],
        }
    return {
        "pass": False,
        "error_type": "grader_unparseable",
        "detail": f"rc={proc.returncode} stderr={proc.stderr[-500:]} stdout={proc.stdout[-500:]}",
        "elapsed_ms": elapsed,
    }
