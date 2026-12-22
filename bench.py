"""Run a frozen text benchmark against a local OpenAI-compatible server, or rescore offline."""

import argparse
import collections
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


DATA = Path(__file__).resolve().parent / "data" / "items.jsonl"
PROTOCOL = "local-chat-v1"
HINTS = {
    "choice": "one option letter in parentheses",
    "boolean": "True or False",
    "yesno": "yes or no",
    "integer": "one signed or unsigned decimal integer without separators",
    "sequence": "only the missing closing brackets, separated by single spaces",
    "text": "the exact requested answer without explanation",
}


def normalize(value, fmt):
    """Only normalize variations that preserve the answer's meaning."""
    value = value.strip()
    if not value or "\n" in value or "\r" in value:
        return None
    if fmt == "choice":
        if not re.fullmatch(r"\([A-Za-z]\)|[A-Za-z]", value):
            return None
        return value.strip("()").upper()
    if fmt in ("boolean", "yesno"):
        choices = ("true", "false") if fmt == "boolean" else ("yes", "no")
        return value.lower() if value.lower() in choices else None
    if fmt == "integer":
        return str(int(value)) if re.fullmatch(r"[+-]?[0-9]{1,512}", value) else None
    if fmt == "sequence":
        compact = "".join(value.split())
        return compact if compact and set(compact) <= set(")]}>") else None
    if fmt == "text":
        return value
    raise ValueError(f"unknown answer format {fmt!r}")


def load_data(path):
    raw = path.read_bytes()
    items = {}
    for n, line in enumerate(raw.decode("utf-8").splitlines(), 1):
        item = json.loads(line)
        fields = ("id", "source", "tier", "prompt", "answer", "format")
        if (not isinstance(item, dict) or
                any(not isinstance(item.get(k), str) or not item[k].strip() for k in fields)
                or not isinstance(item.get("pilot"), bool)
                or item["id"] in items or item["format"] not in HINTS
                or normalize(item["answer"], item["format"]) is None):
            raise ValueError(f"{path}:{n}: invalid or duplicate item")
        items[item["id"]] = item
    if not items:
        raise ValueError("empty benchmark")
    return items, hashlib.sha256(raw).hexdigest()


def prompt(item):
    return (item["prompt"].rstrip() +
            "\n\nEnd your response with a separate line: FINAL: <answer>\n"
            "Replace <answer> with " + HINTS[item["format"]] + ".")


def final_answer(content):
    """Ignore hidden reasoning and never guess from a number inside an explanation."""
    if content.count("</think>") == 1:
        reasoning, content = content.split("</think>")
        if reasoning.count("<think>") > 1:
            return None
    if "<think>" in content or "</think>" in content:
        return None
    lines = content.strip().splitlines()
    if not lines:
        return None
    marker = re.compile(r"^\s*FINAL\s*:\s*(.*?)\s*$", re.I)
    if any(marker.match(line) for line in lines[:-1]):
        return None
    match = marker.match(lines[-1])
    if match:
        return match.group(1) or None
    return lines[0].strip() if len(lines) == 1 else None


def decode_completion(data, fmt):
    choice = data["choices"][0]
    reason = choice.get("finish_reason")
    message = choice["message"]
    result = {"finish_reason": reason, "served_model": data.get("model"),
              "usage": data.get("usage") or {}, "answer": None}
    if reason == "length":
        status = "truncated"
    elif reason == "content_filter" or message.get("refusal"):
        status = "refused"
    elif reason != "stop" or not isinstance(message.get("content"), str):
        status = "protocol_error"
    else:
        answer = final_answer(message["content"])
        result["answer"] = answer
        status = "ok" if normalize(answer or "", fmt) is not None else "format_error"
    return dict(result, status=status)


def complete(item, cfg, args, key):
    payload = {"model": cfg["model"], "messages": [{"role": "user", "content": prompt(item)}],
               "max_tokens": cfg["max_tokens"], "temperature": cfg["temperature"], "stream": False}
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(cfg["base_url"] + "/chat/completions",
                                 json.dumps(payload).encode(), headers)
    start = time.monotonic()
    for attempt in range(args.retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=args.timeout) as response:
                data = json.load(response)
            result = decode_completion(data, item["format"])
            break
        except urllib.error.HTTPError as exc:
            result = {"status": "transport_error", "error": f"HTTP {exc.code}"}
            if exc.code not in (408, 429) and not 500 <= exc.code < 600:
                break
        except (OSError, http.client.HTTPException) as exc:
            result = {"status": "transport_error", "error": type(exc).__name__}
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            result = {"status": "protocol_error", "error": type(exc).__name__}
            break
        if attempt < args.retries:
            time.sleep(min(2 ** attempt, 8))
    return dict(result, id=item["id"], config=cfg, attempts=attempt + 1,
                latency_ms=round(1000 * (time.monotonic() - start), 2))


def read_log(stream, items, digest, cfg):
    rows = {}
    pending = None
    stream.seek(0)
    while True:
        offset = stream.tell()
        line = stream.readline()
        if not line:
            break
        if not line.endswith(b"\n") or pending is not None:
            raise ValueError(f"unexpected log tail at byte {offset}; preserve and inspect the file")
        row = json.loads(line)
        key = row["id"]
        if key not in items or key in rows:
            raise ValueError(f"unknown or duplicate logged item {key}")
        if cfg is None:
            cfg = row["config"]
        if (cfg != row["config"] or cfg["dataset_sha256"] != digest
                or cfg["protocol"] != PROTOCOL):
            raise ValueError("dataset, endpoint, model or parameters changed; use another --out")
        if row["status"] == "transport_error":
            pending = (key, offset)
        rows[key] = row
    return rows, pending


def execute(stream, selected, rows, pending, cfg, args):
    key = os.environ[args.api_key_env] if args.api_key_env else None
    queue = [i for i in selected if i not in rows]
    if pending:
        failed, offset = pending
        if failed not in selected and queue:
            raise ValueError("resume the original split to retry its pending request first")
        if failed in selected:
            queue.insert(0, failed)
            stream.seek(offset)
    for uid in queue:
        row = complete(selected[uid], cfg, args, key)
        line = json.dumps(row, ensure_ascii=False, allow_nan=False).encode() + b"\n"
        stream.write(line)
        stream.truncate()
        stream.flush()
        os.fsync(stream.fileno())
        rows[uid] = row
        print(uid, row["status"], row.get("error", ""), file=sys.stderr, flush=True)
        if row["status"] == "transport_error":
            print("Stopped on transport failure. Repeat the command to resume.", file=sys.stderr)
            return 1
    return 0


def summarize(selected, rows):
    groups = collections.defaultdict(collections.Counter)
    groups[("overall", "all")]
    for uid, item in selected.items():
        row = rows.get(uid, {"status": "missing"})
        status = row["status"]
        if status == "ok":
            fmt = item["format"]
            got = normalize(row["answer"], fmt)
            if got is None:
                raise ValueError(f"{uid}: invalid answer marked ok")
            status = "correct" if got == normalize(item["answer"], fmt) else "wrong"
        for pair in (("overall", "all"), ("by_source", item["source"]), ("by_tier", item["tier"])):
            groups[pair][status] += 1
    result = {"by_source": {}, "by_tier": {}}
    for (group, name), counts in groups.items():
        total = sum(counts.values())
        ok = counts["correct"] + counts["wrong"]
        stats = {"total": total, "scored": ok, "correct": counts["correct"],
                 "accuracy": counts["correct"] / total if total else None,
                 "coverage": ok / total if total else None, "counts": dict(counts)}
        if group == "overall":
            result["overall"] = stats
        else:
            result[group][name] = stats
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="cmd", required=True)
    run = commands.add_parser("run")
    score = commands.add_parser("score")
    for sub in (run, score):
        sub.add_argument("--out", type=Path, required=True)
        sub.add_argument("--split", choices=["pilot", "full"], default="pilot")
        sub.add_argument("--limit", type=int, help="first N items of this split, including prior results")
    run.add_argument("--base-url", default="http://127.0.0.1:8000/v1")
    run.add_argument("--model", required=True)
    run.add_argument("--tag", default="", help="pin a local deployment revision or settings label")
    run.add_argument("--api-key-env", help="name of environment variable holding a bearer token")
    run.add_argument("--max-tokens", type=int, default=8192)
    run.add_argument("--timeout", type=int, default=300)
    run.add_argument("--retries", type=int, default=2)
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("limit must be positive")
    items, digest = load_data(DATA)
    subset = [x for x in items.values() if args.split == "full" or x["pilot"]][:args.limit]
    selected = {x["id"]: x for x in subset}
    if not selected:
        parser.error("empty split")
    cfg = None
    code = 0
    if args.cmd == "run":
        url = urllib.parse.urlsplit(args.base_url)
        if (url.scheme not in ("http", "https") or not url.hostname
                or url.username is not None or url.query or url.fragment):
            parser.error("pass an HTTP(S) API root without credentials, query or fragment")
        if args.timeout < 1 or args.retries < 0 or args.max_tokens < 1:
            parser.error("check --timeout, --retries and --max-tokens")
        cfg = {"protocol": PROTOCOL, "dataset_sha256": digest, "model": args.model,
               "base_url": args.base_url.rstrip("/"), "tag": args.tag,
               "max_tokens": args.max_tokens, "temperature": 0, "timeout": args.timeout}
        args.out.parent.mkdir(parents=True, exist_ok=True)
        if not args.out.exists():
            args.out.touch(exist_ok=False)
    with args.out.open("r+b" if cfg else "rb") as stream:
        if os.name == "posix":
            import fcntl
            fcntl.flock(stream, (fcntl.LOCK_EX if cfg else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        rows, pending = read_log(stream, items, digest, cfg)
        if cfg:
            code = execute(stream, selected, rows, pending, cfg, args)
    report = summarize(selected, rows)
    report["config"] = cfg or (next(iter(rows.values()))["config"] if rows else None)
    report["split"] = args.split
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError) as exc:
        sys.exit(f"bench: {exc}")
