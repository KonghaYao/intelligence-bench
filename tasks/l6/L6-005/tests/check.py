import sys
import os
import json
import re
import time
import copy
import stat
import shutil
import signal
import socket
import tempfile
import threading
import subprocess
from pathlib import Path

TEMP_ROOT = tempfile.mkdtemp(prefix="telemetry_accept_")
EXPECTED_COUNT = 12
TEMP_STATE = {"counter": 0}


def new_temp(name):
    TEMP_STATE["counter"] += 1
    p = Path(TEMP_ROOT) / ("%s_%d" % (name, TEMP_STATE["counter"]))
    p.mkdir(parents=True, exist_ok=True)
    return p


def make_records(payload_size=0):
    records = []
    blob = "x" * payload_size if payload_size else ""
    for i in range(1, EXPECTED_COUNT + 1):
        mid = "msg-%04d" % i
        rec = {
            "id": mid,
            "record_id": mid,
            "message_id": mid,
            "msg_id": mid,
            "timestamp": 1700000000 + i,
            "ts": 1700000000 + i,
            "value": i,
            "seq": i,
            "message": "acceptance-" + mid,
            "payload": {"seq": i, "blob": blob},
            "data": {"value": i},
        }
        records.append(rec)
    return records


def write_input(path, records, fmt="jsonl"):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if fmt in ("json", "array", "json_array"):
        path.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        with path.open("w", encoding="utf-8") as f:
            for rec in records:
                f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    return path


def copy_workspace(src, dest):
    src = Path(src)
    dest = Path(dest)

    def ignore(dirname, names):
        ignored = set()
        for n in names:
            if n in (".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
                     ".venv", "venv", "node_modules"):
                ignored.add(n)
            elif n.endswith(".pyc") or n.endswith(".pyo"):
                ignored.add(n)
        return ignored

    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(src, dest, ignore=ignore, symlinks=True)
    return dest


def base_env(ws):
    env = os.environ.copy()
    old_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(ws) + (os.pathsep + old_pp if old_pp else "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env["TMPDIR"] = TEMP_ROOT
    return env


class Result(object):
    def __init__(self, rc, out, err, timed_out=False):
        self.rc = rc
        self.out = out
        self.err = err
        self.timed_out = timed_out

    @property
    def text(self):
        return (self.out or "") + "\n" + (self.err or "")


def run_cli(ws, args, timeout=20, input_text=None, cwd=None):
    cmd = [sys.executable, "-m", "telemetry"] + list(args)
    try:
        p = subprocess.Popen(
            cmd,
            cwd=str(cwd or ws),
            env=base_env(ws),
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    except Exception as e:
        return Result(-999, "", "spawn failed: %s" % e)

    try:
        out, err = p.communicate(input=input_text, timeout=timeout)
        return Result(p.returncode, out or "", err or "")
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        try:
            out, err = p.communicate(timeout=2)
        except Exception:
            out, err = "", ""
        return Result(-998, out or "", err or "", timed_out=True)


def start_background(ws, args, log_prefix="proc", cwd=None):
    logdir = new_temp(log_prefix)
    out_path = logdir / "stdout.log"
    err_path = logdir / "stderr.log"
    out_f = out_path.open("w", encoding="utf-8")
    err_f = err_path.open("w", encoding="utf-8")
    cmd = [sys.executable, "-m", "telemetry"] + list(args)
    try:
        p = subprocess.Popen(
            cmd,
            cwd=str(cwd or ws),
            env=base_env(ws),
            stdin=subprocess.DEVNULL,
            stdout=out_f,
            stderr=err_f,
            start_new_session=True,
            text=True,
        )
    except Exception:
        out_f.close()
        err_f.close()
        raise
    return {
        "proc": p,
        "stdout": out_path,
        "stderr": err_path,
        "out_f": out_f,
        "err_f": err_f,
        "args": args,
        "ws": ws,
    }


def read_log_tail(path, limit=4000):
    try:
        data = Path(path).read_text(encoding="utf-8", errors="replace")
        return data[-limit:]
    except Exception:
        return ""


def stop_background(info, sig=signal.SIGTERM, wait=4.0, kill=True):
    if not info:
        return
    p = info.get("proc")
    if p is None:
        return
    if p.poll() is None:
        try:
            os.killpg(p.pid, sig)
        except Exception:
            try:
                p.send_signal(sig)
            except Exception:
                pass
        end = time.time() + wait
        while time.time() < end and p.poll() is None:
            time.sleep(0.05)
    if kill and p.poll() is None:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        try:
            p.wait(timeout=2)
        except Exception:
            pass
    for k in ("out_f", "err_f"):
        try:
            info[k].close()
        except Exception:
            pass


def background_tail(info):
    return (read_log_tail(info.get("stdout", "")) + "\n" +
            read_log_tail(info.get("stderr", "")))


def json_load_file(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None


def walk_json_files(root):
    root = Path(root)
    result = []
    for p in root.rglob("*"):
        try:
            if not p.is_file():
                continue
            if p.stat().st_size > 2 * 1024 * 1024:
                continue
            if p.suffix.lower() in (".json", ".jsonl", ".state", ".status", ".txt", ".log"):
                result.append(p)
        except Exception:
            pass
    return result


def find_manifests(ws):
    manifests = []
    ws = Path(ws)
    for p in ws.rglob("*.json"):
        try:
            if p.stat().st_size > 2 * 1024 * 1024:
                continue
            if any(part in (".git", "__pycache__", ".venv", "venv") for part in p.parts):
                continue
            obj = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(obj, dict):
                continue
            keys = {str(k).lower() for k in obj.keys()}
            if "name" in keys and "kind" in keys and (
                    "version" in keys or "config_schema" in keys or "capabilities" in keys or
                    "manifest" in str(p).lower()):
                name = str(obj.get("name", ""))
                kind = str(obj.get("kind", "")).lower()
                if name and kind:
                    manifests.append({
                        "path": p,
                        "dir": p.parent,
                        "data": obj,
                        "name": name,
                        "kind": kind,
                    })
        except Exception:
            continue
    # Deduplicate by path
    seen = set()
    uniq = []
    for m in manifests:
        key = str(m["path"].resolve())
        if key not in seen:
            seen.add(key)
            uniq.append(m)
    return uniq


def manifest_map(manifests):
    return {m["name"]: m for m in manifests}


def plugin_root(manifests):
    if not manifests:
        return None
    paths = [str(m["dir"]) for m in manifests]
    try:
        return Path(os.path.commonpath(paths))
    except Exception:
        return Path(manifests[0]["dir"])


def rewrite_prefix(obj, old, new):
    old = str(old).rstrip(os.sep)
    new = str(new).rstrip(os.sep)

    def rec(x):
        if isinstance(x, dict):
            return {k: rec(v) for k, v in x.items()}
        if isinstance(x, list):
            return [rec(v) for v in x]
        if isinstance(x, str):
            if x == old:
                return new
            if x.startswith(old + os.sep):
                return new + x[len(old):]
            return x
        return x

    return rec(obj)


REF_KEYS = {
    "plugin", "name", "type", "uses", "use", "ref", "implementation",
    "stage", "driver", "component"
}


def find_refs(root, manifests):
    mm = manifest_map(manifests)
    refs = []

    def rec(node, path):
        if isinstance(node, dict):
            chosen = None
            for k, v in node.items():
                if isinstance(v, str) and v in mm and str(k).lower() in REF_KEYS:
                    chosen = (k, v)
                    break
            if chosen is not None:
                k, v = chosen
                refs.append({
                    "stage": node,
                    "key": k,
                    "name": v,
                    "kind": mm[v]["kind"],
                    "path": path,
                })
            for k, v in node.items():
                rec(v, path + (k,))
        elif isinstance(node, list):
            for i, v in enumerate(node):
                rec(v, path + (i,))

    rec(root, ())
    return refs


def get_stage_config(stage, manifest=None):
    if not isinstance(stage, dict):
        return {}
    for k in ("config", "options", "settings", "params", "conf"):
        v = stage.get(k)
        if isinstance(v, dict):
            return v
    return stage


def schema_properties(manifest):
    if not manifest:
        return {}, []
    cs = manifest.get("data", {}).get("config_schema")
    props = {}
    required = []
    if isinstance(cs, dict):
        if isinstance(cs.get("properties"), dict):
            props = cs.get("properties") or {}
        else:
            # A loose map of property names is also accepted.
            maybe = {}
            for k, v in cs.items():
                if k not in ("type", "required", "additionalProperties", "title", "description"):
                    maybe[k] = v
            if maybe:
                props = maybe
        req = cs.get("required")
        if isinstance(req, list):
            required = [str(x) for x in req]
    elif isinstance(cs, list):
        for item in cs:
            if isinstance(item, str):
                required.append(item)
            elif isinstance(item, dict):
                nm = item.get("name") or item.get("key") or item.get("field")
                if nm:
                    props[str(nm)] = item
                    if item.get("required"):
                        required.append(str(nm))
    return props if isinstance(props, dict) else {}, required


def set_plugin_root_if_present(obj, root):
    root = str(root)
    keys = {
        "plugins_dir", "plugin_dir", "plugins_path", "plugin_path",
        "manifest_dir", "manifests_dir", "plugin_roots", "search_paths",
        "plugin_search_paths"
    }

    def rec(node):
        if isinstance(node, dict):
            for k, v in list(node.items()):
                lk = str(k).lower()
                if lk in keys:
                    if isinstance(v, list):
                        node[k] = [root]
                    else:
                        node[k] = root
                else:
                    rec(v)
        elif isinstance(node, list):
            for v in node:
                rec(v)

    rec(obj)


def set_io_path(stage, manifest, kind, path_value):
    cfg = get_stage_config(stage, manifest)
    path_value = str(path_value)
    props, _ = schema_properties(manifest)

    if kind == "exporter":
        preferred = [
            "output_path", "output_file", "file_path", "path", "file",
            "destination", "dest", "filename", "output", "out"
        ]
        path_tokens = ("path", "file", "output", "dest", "out", "filename")
    else:
        preferred = [
            "input_path", "source_path", "file_path", "path", "file",
            "input_file", "source_file", "filename", "input", "source"
        ]
        path_tokens = ("path", "file", "input", "source", "filename")

    excludes = (
        "id_field", "idfield", "format", "encoding", "charset", "schema",
        "state", "checkpoint", "offset", "name", "kind", "type", "field",
        "pattern", "mode"
    )

    changed = False
    for k, v in list(cfg.items()):
        lk = str(k).lower()
        if not isinstance(v, str):
            continue
        if any(x in lk for x in excludes):
            continue
        hit = any(tok in lk for tok in path_tokens)
        if not hit:
            continue
        if "dir" in lk or "folder" in lk:
            cfg[k] = str(Path(path_value).parent)
        else:
            cfg[k] = path_value
        changed = True

    # Schema-driven fallback.
    if not changed:
        schema_candidates = []
        for pn in list(props.keys()) + preferred:
            lpn = str(pn).lower()
            if any(x in lpn for x in excludes):
                continue
            if any(tok in lpn for tok in path_tokens):
                schema_candidates.append(str(pn))
        chosen = None
        for c in schema_candidates:
            if c in props:
                chosen = c
                break
        if chosen is None:
            if "path" in props:
                chosen = "path"
            elif "file" in props:
                chosen = "file"
            else:
                chosen = "path"
        cfg[chosen] = path_value
        changed = True

    return changed


def detect_source_format(cfg_obj, manifests):
    refs = find_refs(cfg_obj, manifests)
    for r in refs:
        if r["kind"] != "source":
            continue
        m = manifest_map(manifests).get(r["name"])
        cfg = get_stage_config(r["stage"], m)
        for k, v in cfg.items():
            if str(k).lower() in ("format", "file_format", "encoding_format") and isinstance(v, str):
                lv = v.lower()
                if "jsonl" in lv or "ndjson" in lv or "line" in lv:
                    return "jsonl"
                if lv in ("json", "array", "json_array"):
                    return "json"
        props, _ = schema_properties(m)
        spec = props.get("format") or props.get("file_format")
        if isinstance(spec, dict):
            dv = spec.get("default")
            if isinstance(dv, str):
                lv = dv.lower()
                if lv in ("json", "array", "json_array"):
                    return "json"
                return "jsonl"
            en = spec.get("enum")
            if isinstance(en, list) and en and "jsonl" not in [str(x).lower() for x in en]:
                if any(str(x).lower() in ("json", "array") for x in en):
                    return "json"
    return "jsonl"


def set_queue_limit(obj, limit):
    count = [0]

    def rec(node):
        if isinstance(node, dict):
            for k, v in list(node.items()):
                lk = str(k).lower()
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    if lk in ("queue_limit", "max_queue", "queue_max", "queue_capacity",
                              "max_queue_size", "max_queue_messages", "queue_size",
                              "max_messages"):
                        node[k] = int(limit)
                        count[0] += 1
                        continue
                    if "queue" in lk and any(tok in lk for tok in
                                            ("limit", "max", "cap", "size", "depth", "len")):
                        node[k] = int(limit)
                        count[0] += 1
                        continue
                    if lk in ("queue", "queued", "capacity"):
                        # A bare numeric queue value is treated as capacity.
                        if "dir" not in lk:
                            node[k] = int(limit)
                            count[0] += 1
                            continue
                rec(v)
        elif isinstance(node, list):
            for v in node:
                rec(v)

    rec(obj)
    return count[0] > 0


def add_queue_limit_fallback(obj, limit, variant):
    if variant == 0:
        obj["queue_limit"] = int(limit)
    elif variant == 1:
        obj["max_queue"] = int(limit)
    elif variant == 2:
        obj["queue_max"] = int(limit)
    elif variant == 3:
        obj["queue_capacity"] = int(limit)
    elif variant == 4:
        obj["queue"] = {"max_size": int(limit)}
    elif variant == 5:
        obj["limits"] = {"queue": int(limit)}
    else:
        obj["queue"] = {"limit": int(limit)}
    return obj


def detect_validate_style(ws):
    r = run_cli(ws, ["validate", "--help"], timeout=10)
    text = r.text
    style = {"cmd": ["validate"]}
    if "--config" in text:
        style["config_opt"] = "--config"
    elif "--file" in text:
        style["config_opt"] = "--file"
    elif "--path" in text:
        style["config_opt"] = "--path"
    else:
        style["config_opt"] = None
    for opt in ("--plugins-dir", "--plugin-dir", "--manifests-dir", "--manifest-dir"):
        if opt in text:
            style["plugins_opt"] = opt
            break
    return style


def validate_config(ws, cfg_path, style, plugin_root_override=None):
    args = list(style.get("cmd", ["validate"]))
    opt = style.get("config_opt")
    if opt:
        args += [opt, str(cfg_path)]
    else:
        args += [str(cfg_path)]
    popt = style.get("plugins_opt")
    if popt and plugin_root_override:
        args += [popt, str(plugin_root_override)]
    return run_cli(ws, args, timeout=15)


def detect_status_style(ws):
    r = run_cli(ws, ["status", "--help"], timeout=10)
    text = r.text
    if "--state-dir" in text:
        return "state-dir"
    if "--dir" in text:
        return "dir"
    if "--state" in text:
        return "state"
    return "state-dir"


def call_status(ws, state_dir, style):
    sd = str(state_dir)
    if style == "state-dir":
        candidates = [["status", "--state-dir", sd], ["status", sd]]
    elif style == "dir":
        candidates = [["status", "--dir", sd], ["status", "--state-dir", sd], ["status", sd]]
    elif style == "state":
        candidates = [["status", "--state", sd], ["status", "--state-dir", sd], ["status", sd]]
    else:
        candidates = [["status", "--state-dir", sd], ["status", sd]]
    last = None
    for args in candidates:
        r = run_cli(ws, args, timeout=10)
        last = r
        if r.rc == 0:
            return r
        if "unrecognized arguments" not in (r.err or "") and "usage:" not in (r.err or "").lower():
            # This looks like a real status failure rather than an option mismatch.
            if r.out.strip() or "no such option" not in (r.err or "").lower():
                return r
    return last


def read_state_documents(state_dir):
    docs = []
    texts = []
    sd = Path(state_dir)
    if not sd.exists():
        return docs, texts
    for p in walk_json_files(sd):
        try:
            data = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        texts.append(data)
        stripped = data.strip()
        if not stripped:
            continue
        try:
            docs.append(json.loads(stripped))
        except Exception:
            # JSON lines
            for line in stripped.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    docs.append(json.loads(line))
                except Exception:
                    pass
    return docs, texts


def status_snapshot(ws, state_dir, status_style):
    r = call_status(ws, state_dir, status_style)
    docs, state_texts = read_state_documents(state_dir)
    text = (r.out or "") + "\n" + (r.err or "") + "\n" + "\n".join(state_texts)
    out_obj = None
    stripped = (r.out or "").strip()
    if stripped:
        try:
            out_obj = json.loads(stripped)
        except Exception:
            m = re.search(r"\{.*\}", stripped, re.S)
            if m:
                try:
                    out_obj = json.loads(m.group(0))
                except Exception:
                    out_obj = None
    if out_obj is not None:
        docs.insert(0, out_obj)
    return {
        "result": r,
        "docs": docs,
        "text": text,
        "lower": text.lower(),
        "stdout": r.out or "",
        "stderr": r.err or "",
        "rc": r.rc,
    }


def walk_dict_items(obj, path=()):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield path + (str(k),), k, v
            for item in walk_dict_items(v, path + (str(k),)):
                yield item
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from walk_dict_items(v, path + (str(i),))


def extract_active_hash(snap):
    if not snap:
        return None
    docs = snap.get("docs") or []
    preferred = []
    others = []
    for doc in docs:
        for path, k, v in walk_dict_items(doc):
            if isinstance(v, (str, int)) and not isinstance(v, bool):
                lk = str(k).lower()
                lpath = "/".join(path).lower()
                sv = str(v)
                if not sv:
                    continue
                if lk in ("active_config_hash", "config_hash", "active_hash", "current_config_hash"):
                    preferred.append((0 if "active" in lk or "current" in lk else 1, sv))
                elif "hash" in lk and ("config" in lk or "active" in lpath or "config" in lpath):
                    others.append(sv)
    if preferred:
        preferred.sort(key=lambda x: x[0])
        return preferred[0][1]
    if others:
        return others[0]
    text = snap.get("text") or ""
    m = re.search(r"(?:active[_ -]?config[_ -]?hash|config[_ -]?hash|active[_ -]?hash)"
                  r"\s*[:=]\s*[\"']?([A-Za-z0-9._:-]{4,})", text, re.I)
    if m:
        return m.group(1)
    return None


def is_truthy_value(v):
    if v is True:
        return True
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v > 0
    if isinstance(v, str):
        lv = v.lower().strip()
        return lv not in ("", "0", "false", "none", "null", "off", "no", "ok", "normal")
    if isinstance(v, (list, dict)):
        return bool(v)
    return False


def has_backpressure(snap):
    if not snap:
        return False
    text = snap.get("lower") or ""
    docs = snap.get("docs") or []
    nested_signal_keys = {
        "active", "is_active", "enabled", "triggered", "engaged",
        "paused", "on", "had_backpressure", "is_backpressured",
    }
    for doc in docs:
        for path, k, v in walk_dict_items(doc):
            lk = str(k).lower()
            lpath = "/".join(str(x) for x in path).lower()
            # A container named "backpressure" describes fields; never treat the
            # container itself as an active signal.
            if isinstance(v, (dict, list)):
                continue
            if "backpress" in lk:
                if any(x in lk for x in ("limit", "max", "threshold", "capacity", "policy",
                                          "queue", "count", "size")):
                    continue
                if is_truthy_value(v):
                    return True
            if "backpress" in lpath and lk in nested_signal_keys:
                if v is True:
                    return True
                if isinstance(v, str) and v.strip().lower() not in (
                        "", "0", "false", "none", "null", "off", "no", "ok", "normal"):
                    return True
            if lk in ("paused", "queue_paused", "throttled", "accepting_paused", "receive_paused"):
                if v is True:
                    return True
            if isinstance(v, str) and "backpress" in v.lower():
                if not any(x in v.lower() for x in ("false", "none", "normal", "disabled", "0")):
                    return True
    if re.search(r"backpress[a-z_ -]*\s*[:=]\s*(true|yes|1|active|on)", text):
        return True
    if re.search(r"(state|queue[_ -]?state|status)\s*[:=]\s*[\"']?backpress", text):
        return True
    return False


def extract_queue_depth(snap):
    if not snap:
        return None
    candidates = []
    for doc in snap.get("docs") or []:
        for path, k, v in walk_dict_items(doc):
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                lk = str(k).lower()
                if "queue" in lk and any(tok in lk for tok in
                                         ("depth", "len", "length", "count", "size", "current", "queued")):
                    if not any(x in lk for x in ("max", "limit", "cap", "capacity", "total")):
                        candidates.append((lk, int(v)))
                elif lk in ("queued", "pending", "pending_count"):
                    candidates.append((lk, int(v)))
    if candidates:
        return max(v for _, v in candidates)
    text = snap.get("lower") or ""
    m = re.search(r"queue[_ -]?(?:depth|length|size|count|len)\s*[:=]\s*(\d+)", text)
    if m:
        return int(m.group(1))
    return None


def extract_queue_capacity(snap):
    if not snap:
        return None
    vals = []
    for doc in snap.get("docs") or []:
        for path, k, v in walk_dict_items(doc):
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                lk = str(k).lower()
                if "queue" in lk and any(tok in lk for tok in ("max", "limit", "cap", "capacity")):
                    vals.append(int(v))
    if vals:
        return vals[0]
    return None


def has_rejection_reason(snap):
    if not snap:
        return False
    for doc in snap.get("docs") or []:
        for path, k, v in walk_dict_items(doc):
            lk = str(k).lower()
            if any(tok in lk for tok in
                   ("reject", "last_error", "config_error", "validation_error", "reload_error", "error_reason", "reason")):
                if isinstance(v, str) and v.strip() and v.strip().lower() not in ("none", "null", "ok", "false"):
                    return True
                if isinstance(v, dict) and v:
                    return True
                if isinstance(v, list) and v:
                    return True
    txt = snap.get("lower") or ""
    if any(tok in txt for tok in ("rejected", "invalid config", "config validation", "reload failed",
                                   "validation failed", "invalid configuration")):
        return True
    return False


def has_plugin_fault(snap, plugin_name):
    if not snap:
        return False
    pn = plugin_name.lower()
    fault_words = ("degraded", "unhealthy", "failed", "failure", "crashed", "crash",
                   "timeout", "timed_out", "error", "restart")
    for doc in snap.get("docs") or []:
        for path, k, v in walk_dict_items(doc):
            ks = ("/".join(path) + "/" + str(k)).lower()
            if pn in ks:
                if isinstance(v, str) and any(w in v.lower() for w in fault_words):
                    return True
                if isinstance(v, bool) and v is False:
                    return True
                if isinstance(v, int) and v > 0 and any(w in ks for w in ("fail", "crash", "error", "restart", "timeout")):
                    return True
            if isinstance(v, dict):
                dumped = json.dumps(v, ensure_ascii=False).lower()
                if pn in dumped and any(w in dumped for w in fault_words):
                    return True
    lower = snap.get("lower") or ""
    if pn in lower and any(w in lower for w in ("degraded", "unhealthy", "crashed", "failed", "timeout")):
        return True
    return False


def parse_json_records_from_text(text):
    text = text.strip()
    if not text:
        return []
    # Whole JSON value(s)
    try:
        val = json.loads(text)
        if isinstance(val, list):
            return val
        if isinstance(val, dict):
            for k in ("records", "messages", "events", "items"):
                if isinstance(val.get(k), list):
                    return val[k]
            return [val]
        return [val]
    except Exception:
        pass
    # JSON lines
    items = []
    ok_lines = 0
    bad_lines = 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            items.append(json.loads(line))
            ok_lines += 1
        except Exception:
            bad_lines += 1
    if ok_lines > 0:
        return items
    # Concatenated JSON values
    decoder = json.JSONDecoder()
    idx = 0
    n = len(text)
    while idx < n:
        while idx < n and text[idx].isspace():
            idx += 1
        if idx >= n:
            break
        try:
            val, end = decoder.raw_decode(text, idx)
            items.append(val)
            idx = end
        except Exception:
            break
    return items


def top_id_of_record(rec):
    if isinstance(rec, dict):
        for k in ("id", "record_id", "message_id", "msg_id"):
            if k in rec and isinstance(rec[k], (str, int, float)):
                return str(rec[k])
        # Look one level (common payload envelope).
        for pk in ("payload", "data", "body", "message", "event"):
            v = rec.get(pk)
            if isinstance(v, dict):
                for k in ("id", "record_id", "message_id", "msg_id"):
                    if k in v and isinstance(v[k], (str, int, float)):
                        return str(v[k])
        # Last resort: any id-like scalar recursively, preferring shortest path.
        found = []
        for path, k, v in walk_dict_items(rec):
            if str(k).lower() in ("id", "record_id", "message_id", "msg_id") and isinstance(v, (str, int, float)):
                found.append(str(v))
                break
        if found:
            return found[0]
    elif isinstance(rec, (str, int, float)):
        return str(rec)
    return None


def parse_output_ids(path, raw_override=None):
    if raw_override is not None:
        text = raw_override
    else:
        p = Path(path)
        if not p.exists() or not p.is_file():
            return [], []
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return [], []
    records = parse_json_records_from_text(text)
    ids = []
    for r in records:
        mid = top_id_of_record(r)
        ids.append(mid)
    return ids, records


def output_is_exact(path, raw_override=None, expected_ids=None):
    ids, _ = parse_output_ids(path, raw_override)
    if expected_ids is None:
        expected_ids = {"msg-%04d" % i for i in range(1, EXPECTED_COUNT + 1)}
    actual_nonnull = [x for x in ids if x is not None]
    return (len(ids) == EXPECTED_COUNT and len(actual_nonnull) == EXPECTED_COUNT and
            len(set(actual_nonnull)) == EXPECTED_COUNT and set(actual_nonnull) == set(expected_ids)), ids


def count_existing_output(path):
    try:
        p = Path(path)
        if not p.exists() or not p.is_file():
            return 0
        if p.stat().st_size > 30 * 1024 * 1024:
            return 0
        ids, _ = parse_output_ids(p)
        return len([x for x in ids if x is not None])
    except Exception:
        return 0


def mutate_ref_name(cfg, refs, kind, new_name, choose_index=0):
    chosen = [r for r in refs if r["kind"] == kind]
    if not chosen:
        return False
    r = chosen[min(choose_index, len(chosen) - 1)]
    r["stage"][r["key"]] = new_name
    return True


def clone_plugin_config_maps(obj, old, new):
    def rec(node):
        if isinstance(node, dict):
            for k, v in list(node.items()):
                if str(k).lower() in ("plugins", "plugin_configs", "plugin_config", "configs") and isinstance(v, dict):
                    if old in v:
                        v[new] = copy.deepcopy(v[old])
                rec(v)
        elif isinstance(node, list):
            for v in node:
                rec(v)
    rec(obj)


def get_by_path(root, path):
    cur = root
    for p in path:
        cur = cur[p]
    return cur


def inject_stage(cfg, target_ws, kind, old_name, new_name):
    manifests = find_manifests(target_ws)
    refs = find_refs(cfg, manifests)
    cand = [r for r in refs if r["kind"] == kind and r["name"] == old_name]
    if not cand:
        cand = [r for r in refs if r["kind"] == kind]
    if not cand:
        return False
    ref = cand[0]
    old_stage = ref["stage"]
    clone = copy.deepcopy(old_stage)

    for k, v in list(clone.items()):
        if isinstance(v, str) and v == old_name and str(k).lower() in REF_KEYS:
            clone[k] = new_name
    for k in ("id", "stage_id", "instance", "instance_id"):
        if k in clone and isinstance(clone[k], str):
            if old_name in clone[k] or clone[k] in (old_name, old_name + "-1"):
                clone[k] = new_name + "-1"

    path = ref["path"]
    if not path:
        return False
    parent_path = path[:-1]
    parent = get_by_path(cfg, parent_path)
    key = path[-1]

    inserted = False
    if isinstance(parent, list) and isinstance(key, int):
        insert_at = key + 1
        parent.insert(insert_at, clone)
        inserted = True
    elif isinstance(parent, dict):
        # Prefer an existing plural list sibling.
        plural = None
        if kind == "processor":
            plural_candidates = ("processors", "processor_stages")
        else:
            plural_candidates = ("exporters", "exporter_stages")
        for pc in plural_candidates:
            if isinstance(parent.get(pc), list):
                plural = pc
                break
        if plural:
            parent[plural].append(clone)
            inserted = True
        else:
            # Convert singular stage key into a plural list.
            singular_key = path[-1]
            if isinstance(singular_key, str):
                pkey = singular_key + "s"
                existing = parent.get(singular_key)
                if existing is old_stage:
                    parent[pkey] = [existing, clone] if kind == "exporter" else [existing, clone]
                    del parent[singular_key]
                    inserted = True

    if not inserted:
        return False

    clone_plugin_config_maps(cfg, old_name, new_name)
    return True


def find_v1_candidates(ws, manifests):
    result = []
    ws = Path(ws)
    for p in ws.rglob("*.json"):
        try:
            if p.stat().st_size > 2 * 1024 * 1024:
                continue
            obj = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(obj, dict):
                continue
            if "name" in obj and "kind" in obj and "config_schema" in obj:
                continue
            version = None
            for k in ("version", "config_version", "schema_version"):
                if k in obj:
                    version = obj[k]
                    break
            if str(version).lower() in ("1", "v1"):
                refs = find_refs(obj, manifests)
                if any(r["kind"] == "source" for r in refs) or any(r["kind"] == "exporter" for r in refs):
                    result.append((p, obj))
        except Exception:
            continue
    return result


def candidate_configs(ws, manifests):
    out = []
    ws = Path(ws)
    mm_names = {m["name"] for m in manifests}
    for p in ws.rglob("*.json"):
        try:
            if p.stat().st_size > 2 * 1024 * 1024:
                continue
            if any(part in (".git", "__pycache__", ".venv", "venv") for part in p.parts):
                continue
            obj = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(obj, dict):
                continue
            if "name" in obj and "kind" in obj and "config_schema" in obj:
                continue
            refs = find_refs(obj, manifests)
            if not refs and not any(k in obj for k in ("pipeline", "stages", "source", "exporter", "exporters")):
                continue
            dumped = json.dumps(obj, ensure_ascii=False)
            score = 0
            version = obj.get("version", obj.get("config_version", obj.get("schema_version")))
            if str(version).lower() in ("2", "v2"):
                score += 10
            kinds = [r["kind"] for r in refs]
            if "source" in kinds:
                score += 5
            if "exporter" in kinds:
                score += 5
            if "processor" in kinds:
                score += 5
            exp_count = sum(1 for k in kinds if k == "exporter")
            if exp_count == 1:
                score += 3
            elif exp_count > 1:
                score -= 2
            if "config" in str(p).lower() or "example" in str(p).lower():
                score += 2
            if any(n in dumped for n in mm_names):
                score += 3
            out.append((score, p, obj))
        except Exception:
            continue
    out.sort(key=lambda x: x[0], reverse=True)
    return out


def schema_based_plugin_config(manifest, role, path_value=None):
    props, required = schema_properties(manifest)
    cfg = {}

    def value_for(name, spec):
        lname = str(name).lower()
        if isinstance(spec, dict):
            if "default" in spec:
                return copy.deepcopy(spec["default"])
            en = spec.get("enum")
            if isinstance(en, list) and en:
                return en[0]
            typ = spec.get("type")
            if isinstance(typ, list):
                typ = typ[0] if typ else None
        else:
            typ = None
        if path_value is not None and any(tok in lname for tok in ("path", "file", "input", "output", "source", "dest")) \
                and "id" not in lname and "format" not in lname:
            if "dir" in lname:
                return str(Path(path_value).parent)
            return str(path_value)
        if lname in ("id_field", "idfield", "id_key"):
            return "id"
        if lname in ("format", "file_format"):
            return "jsonl"
        if typ == "string":
            return ""
        if typ in ("integer", "number"):
            return 0
        if typ == "boolean":
            return False
        if typ == "array":
            return []
        if typ == "object":
            return {}
        return ""

    for name, spec in props.items():
        lname = str(name).lower()
        if path_value is not None and any(tok in lname for tok in ("path", "file", "input", "output", "source", "dest")) \
                and "id" not in lname:
            cfg[name] = str(Path(path_value).parent) if "dir" in lname else str(path_value)
            continue
        if lname in required or "default" in (spec if isinstance(spec, dict) else {}):
            cfg[name] = value_for(name, spec)
    for req in required:
        if req not in cfg:
            cfg[req] = value_for(req, props.get(req, {}))

    if role in ("source", "exporter") and not any(
            any(tok in str(k).lower() for tok in ("path", "file", "input", "output", "source", "dest"))
            for k in cfg.keys()):
        cfg["path"] = str(path_value)
    return cfg


def construct_config_candidates(target_ws, input_path, output_path, manifests, limit=None):
    by_kind = {}
    for m in manifests:
        by_kind.setdefault(m["kind"], []).append(m)

    def choose(kind):
        arr = by_kind.get(kind, [])
        if not arr:
            return None
        prefs = ("file", "local", "json", "passthrough", "echo", "identity", "record")
        for pref in prefs:
            for m in arr:
                if pref in m["name"].lower():
                    return m
        return arr[0]

    src = choose("source")
    exp = choose("exporter")
    proc = choose("processor")
    if src is None or exp is None or proc is None:
        return []

    root = plugin_root(manifests)
    src_conf = schema_based_plugin_config(src, "source", input_path)
    exp_conf = schema_based_plugin_config(exp, "exporter", output_path)
    proc_conf = schema_based_plugin_config(proc, "processor", None)

    candidates = []
    ref_keys = ("plugin", "name")
    version_keys = ("config_version", "version")
    for vk in version_keys:
        for rk in ref_keys:
            for shape in range(4):
                obj = {vk: 2}
                if root is not None:
                    obj["plugins_dir"] = str(root)
                source_stage = {"kind": "source", rk: src["name"], "config": copy.deepcopy(src_conf)}
                proc_stage = {"kind": "processor", rk: proc["name"], "config": copy.deepcopy(proc_conf)}
                exp_stage = {"kind": "exporter", rk: exp["name"], "config": copy.deepcopy(exp_conf)}
                if shape == 0:
                    obj["pipeline"] = [source_stage, proc_stage, exp_stage]
                elif shape == 1:
                    obj["stages"] = [source_stage, proc_stage, exp_stage]
                elif shape == 2:
                    obj["source"] = source_stage
                    obj["processors"] = [proc_stage]
                    obj["exporters"] = [exp_stage]
                else:
                    obj["source"] = source_stage
                    obj["processor"] = proc_stage
                    obj["exporter"] = exp_stage
                if limit is not None:
                    obj["queue_limit"] = int(limit)
                candidates.append(obj)
    return candidates


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
                    encoding="utf-8")
    return path


def atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (".tmp_" + path.name + "_" + str(os.getpid()) + "_" + str(time.time_ns()))
    tmp.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    os.replace(str(tmp), str(path))


def make_validated_config(target_ws, source_ws, base_obj, input_path, output_path,
                          validate_style, manifests, limit=None, validate=True,
                          config_filename="pipeline_config.json", config_dir=None):
    cfg_dir = Path(config_dir) if config_dir else new_temp("cfg")
    cfg_path = cfg_dir / config_filename
    base = copy.deepcopy(base_obj)
    if str(source_ws) != str(target_ws):
        base = rewrite_prefix(base, source_ws, target_ws)

    root = plugin_root(manifests)
    if root is not None:
        set_plugin_root_if_present(base, root)

    refs = find_refs(base, manifests)
    src_refs = [r for r in refs if r["kind"] == "source"]
    exp_refs = [r for r in refs if r["kind"] == "exporter"]
    if src_refs:
        set_io_path(src_refs[0]["stage"], manifest_map(manifests).get(src_refs[0]["name"]),
                    "source", input_path)
    if exp_refs:
        set_io_path(exp_refs[0]["stage"], manifest_map(manifests).get(exp_refs[0]["name"]),
                    "exporter", output_path)

    variants = [0]
    existing_queue = False
    if limit is not None:
        test_copy = copy.deepcopy(base)
        existing_queue = set_queue_limit(test_copy, limit)
        if existing_queue:
            base = test_copy
            variants = [None]
        else:
            variants = list(range(7))

    last_result = None
    last_obj = None
    for variant in variants:
        candidate = copy.deepcopy(base)
        if limit is not None and variant is not None:
            add_queue_limit_fallback(candidate, limit, variant)
        write_json(cfg_path, candidate)
        last_obj = candidate
        if not validate:
            return cfg_path, candidate
        r = validate_config(target_ws, cfg_path, validate_style, root)
        last_result = r
        if r.rc == 0:
            return cfg_path, candidate

    return cfg_path, last_obj


def pid_alive(pid):
    try:
        stat_path = Path("/proc") / str(pid) / "stat"
        if not stat_path.exists():
            return False
        data = stat_path.read_text(encoding="utf-8", errors="replace")
        # state is after the closing ')' of comm.
        idx = data.rfind(")")
        if idx == -1:
            return True
        fields = data[idx + 1:].strip().split()
        if not fields:
            return True
        return fields[0] != "Z"
    except Exception:
        return False


def proc_ppid_cmd(pid):
    ppid = None
    cmd = ""
    try:
        data = (Path("/proc") / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
        idx = data.rfind(")")
        if idx != -1:
            fields = data[idx + 1:].strip().split()
            if fields:
                ppid = int(fields[1])
    except Exception:
        pass
    try:
        raw = (Path("/proc") / str(pid) / "cmdline").read_bytes()
        cmd = raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
    except Exception:
        pass
    return ppid, cmd


def descendants_of(root_pid):
    pairs = {}
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            ppid, cmd = proc_ppid_cmd(pid)
            if ppid is not None:
                pairs[pid] = (ppid, cmd)
    except Exception:
        return {}
    result = {}
    changed = True
    known = {root_pid}
    while changed:
        changed = False
        for pid, (ppid, cmd) in pairs.items():
            if pid not in known and ppid in known:
                known.add(pid)
                result[pid] = cmd
                changed = True
    return result


def snapshot_plugin_children(root_pid, names, manifest_dirs=None):
    desc = descendants_of(root_pid)
    names_l = [n.lower() for n in names if n]
    dirs_l = [str(x).lower() for x in (manifest_dirs or [])]
    target = {}
    for pid, cmd in desc.items():
        lc = cmd.lower()
        if any(n in lc for n in names_l) or any(d in lc for d in dirs_l):
            target[pid] = cmd
    return desc, target


def wait_until(predicate, timeout=10.0, interval=0.1):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            last = predicate()
        except Exception:
            last = None
        if last:
            return last
        time.sleep(interval)
    return last


def make_symlink_to(old_target, link_path):
    link_path = Path(link_path)
    if link_path.exists() or link_path.is_symlink():
        try:
            link_path.unlink()
        except Exception:
            pass
    os.symlink(str(old_target), str(link_path))


def replace_symlink(link_path, target):
    link_path = Path(link_path)
    tmp = link_path.parent / (".symlink_tmp_" + str(time.time_ns()))
    try:
        if tmp.exists() or tmp.is_symlink():
            tmp.unlink()
    except Exception:
        pass
    os.symlink(str(target), str(tmp))
    os.replace(str(tmp), str(link_path))


def queue_file_evidence(state_dir):
    sd = Path(state_dir)
    if not sd.exists():
        return False
    for p in sd.rglob("*"):
        try:
            if p.is_file() and "queue" in str(p).lower() and p.stat().st_size > 0:
                return True
        except Exception:
            pass
    return False


def extract_json_from_stdout(text):
    if not text:
        return None
    stripped = text.strip()
    try:
        return json.loads(stripped)
    except Exception:
        pass
    m = re.search(r"\{.*\}", stripped, re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            return None
    return None


def discover_migrate_commands(ws):
    help_top = run_cli(ws, ["--help"], timeout=10)
    text = help_top.text
    cmds = set()
    for c in ("migrate", "migrate-config", "upgrade", "migrate-v1-to-v2", "migrate_v1_to_v2"):
        cmds.add(c)
    for line in text.splitlines():
        m = re.match(r"^\s{2,}([a-zA-Z][a-zA-Z0-9_-]+)\b", line)
        if m:
            c = m.group(1)
            if "migrat" in c.lower() or "upgrade" in c.lower():
                cmds.add(c)
    order = sorted(cmds, key=lambda x: (0 if "migrat" in x.lower() else 1, x))
    return order


def try_migrate_once(ws, in_path, out_path):
    in_path = Path(in_path)
    out_path = Path(out_path)
    commands = discover_migrate_commands(ws)
    cmd_specs = []
    for c in commands:
        cmd_specs.append([c])
    # Nested config migrate is also common.
    cmd_specs.append(["config", "migrate"])
    cmd_specs.append(["config", "upgrade"])

    for base_cmd in cmd_specs:
        h = run_cli(ws, base_cmd + ["--help"], timeout=8)
        ht = h.text or ""
        in_opts = []
        out_opts = []
        for opt in ("--input", "--in", "--from", "--source", "--config", "--file"):
            if opt in ht:
                in_opts.append(opt)
        for opt in ("--output", "--out", "--to", "--dest", "--destination"):
            if opt in ht:
                out_opts.append(opt)
        if not in_opts:
            in_opts = ["--input", "--config"]
        if not out_opts:
            out_opts = ["--output", "--out"]

        extra_flags = []
        if "--from-version" in ht:
            extra_flags += ["--from-version", "1"]
        if "--to-version" in ht:
            extra_flags += ["--to-version", "2"]

        invocations = []
        for io in in_opts:
            for oo in out_opts:
                invocations.append(base_cmd + [io, str(in_path), oo, str(out_path)] + extra_flags)
        for io in in_opts:
            invocations.append(base_cmd + [io, str(in_path)] + extra_flags)
        if out_opts:
            invocations.append(base_cmd + [str(in_path), out_opts[0], str(out_path)] + extra_flags)
        invocations.append(base_cmd + [str(in_path), str(out_path)] + extra_flags)
        invocations.append(base_cmd + [str(in_path)] + extra_flags)

        seen = set()
        for args in invocations:
            key = tuple(args)
            if key in seen:
                continue
            seen.add(key)
            try:
                if out_path.exists():
                    out_path.unlink()
            except Exception:
                pass
            before_in = in_path.read_bytes()
            r = run_cli(ws, args, timeout=15)
            if r.rc != 0:
                continue
            candidates = []
            if out_path.exists() and out_path.is_file() and out_path.stat().st_size > 0:
                candidates.append(out_path.read_text(encoding="utf-8", errors="replace"))
            stdout_obj = extract_json_from_stdout(r.out)
            if stdout_obj is not None:
                candidates.append(json.dumps(stdout_obj, ensure_ascii=False))
            try:
                after_in = in_path.read_bytes()
                if after_in != before_in:
                    candidates.append(after_in.decode("utf-8", errors="replace"))
            except Exception:
                pass
            for cand_text in candidates:
                try:
                    obj = json.loads(cand_text)
                    if isinstance(obj, dict):
                        return obj, cand_text, args, r
                except Exception:
                    continue
    return None, None, None, None


def migrate_config(ws, in_obj, tag="mig"):
    d = new_temp("migrate_" + tag)
    ip = write_json(d / "input.json", in_obj)
    op = d / "output.json"
    obj, text, args, r = try_migrate_once(ws, ip, op)
    return obj, text, args, r


def make_crash_plugin(target_ws, exporter_manifest, new_name):
    src_dir = Path(exporter_manifest["dir"])
    dst_dir = src_dir.parent / new_name
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    shutil.copytree(src_dir, dst_dir)
    manifest_path = dst_dir / exporter_manifest["path"].name
    if not manifest_path.exists():
        # Find the JSON manifest inside the clone.
        jsons = list(dst_dir.glob("*.json"))
        if jsons:
            manifest_path = jsons[0]
    data = json_load_file(manifest_path) or copy.deepcopy(exporter_manifest["data"])
    data["name"] = new_name
    # Replace exact old plugin name in metadata string values.
    old_name = exporter_manifest["name"]

    def replace_exact(x):
        if isinstance(x, dict):
            return {k: replace_exact(v) for k, v in x.items()}
        if isinstance(x, list):
            return [replace_exact(v) for v in x]
        if isinstance(x, str) and x == old_name:
            return new_name
        return x

    data = replace_exact(data)
    write_json(manifest_path, data)

    crash_code = (
        "#!/usr/bin/env python3\n"
        "import os, sys, time\n"
        "time.sleep(0.15)\n"
        "try:\n"
        "    sys.stdout.flush()\n"
        "    sys.stderr.flush()\n"
        "except Exception:\n"
        "    pass\n"
        "os._exit(17)\n"
    )
    # Replace all Python entrypoints in the cloned plugin. The core must discover
    # the plugin via manifest and launch it in a subprocess.
    py_files = list(dst_dir.rglob("*.py"))
    for p in py_files:
        try:
            p.write_text(crash_code, encoding="utf-8")
            p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        except Exception:
            pass
    for nm in ("plugin.py", "main.py", "__main__.py"):
        p = dst_dir / nm
        if not p.exists():
            p.write_text(crash_code, encoding="utf-8")
            p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    # If manifest names an explicit script, make sure that path is overwritten too.
    for path, k, v in walk_dict_items(data):
        if isinstance(v, str) and (v.endswith(".py") or v.endswith(".sh")):
            cand = dst_dir / v
            if cand.parent != dst_dir or not cand.is_absolute():
                try:
                    cand.parent.mkdir(parents=True, exist_ok=True)
                    if v.endswith(".py"):
                        cand.write_text(crash_code, encoding="utf-8")
                    else:
                        cand.write_text("#!/bin/sh\nexit 17\n", encoding="utf-8")
                    cand.chmod(cand.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                except Exception:
                    pass
    return dst_dir, manifest_path


def clone_processor_plugin(target_ws, processor_manifest, new_name):
    src_dir = Path(processor_manifest["dir"])
    dst_dir = src_dir.parent / new_name
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    shutil.copytree(src_dir, dst_dir)
    manifest_path = dst_dir / processor_manifest["path"].name
    if not manifest_path.exists():
        jsons = list(dst_dir.glob("*.json"))
        if jsons:
            manifest_path = jsons[0]
    data = json_load_file(manifest_path) or copy.deepcopy(processor_manifest["data"])
    old_name = processor_manifest["name"]
    data["name"] = new_name

    def replace_exact(x):
        if isinstance(x, dict):
            return {k: replace_exact(v) for k, v in x.items()}
        if isinstance(x, list):
            return [replace_exact(v) for v in x]
        if isinstance(x, str) and x == old_name:
            return new_name
        return x

    data = replace_exact(data)
    write_json(manifest_path, data)
    return dst_dir, manifest_path


def atomic_rewrite_json(path, obj):
    data = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    atomic_write(path, data)


def guess_manifest_for_ref(manifests, ref):
    for m in manifests:
        if m["name"] == ref["name"]:
            return m
    return None


def main():
    checks = []
    failures = []

    def record(name, ok, detail=""):
        ok = bool(ok)
        checks.append({"name": name, "pass": ok})
        if not ok:
            failures.append("%s: %s" % (name, detail or "failed"))

    if len(sys.argv) != 2:
        record("argument", False, "usage: python3 check.py <workspace_dir>")
        print(json.dumps({"pass": False, "checks": checks, "failures": failures},
                         ensure_ascii=False))
        return 1

    ws = Path(sys.argv[1]).resolve()
    if not ws.is_dir():
        record("workspace_exists", False, "workspace is not a directory: %s" % ws)
        print(json.dumps({"pass": False, "checks": checks, "failures": failures},
                         ensure_ascii=False))
        return 1

    # ------------------------------------------------------------------
    # Discovery (still through actual CLI behavior where possible).
    # ------------------------------------------------------------------
    manifests = []
    validate_style = {"cmd": ["validate"], "config_opt": "--config"}
    status_style = "state-dir"
    base_v2_path = None
    base_v2_obj = None
    base_v1_path = None
    base_v1_obj = None
    work = new_temp("work")
    input_jsonl = work / "input_12.jsonl"
    input_large_jsonl = work / "input_12_large.jsonl"
    input_big_records = make_records(0)
    large_records = make_records(110000)

    try:
        manifests = find_manifests(ws)
    except Exception:
        manifests = []

    try:
        validate_style = detect_validate_style(ws)
    except Exception:
        pass
    try:
        status_style = detect_status_style(ws)
    except Exception:
        pass

    # Discover and validate a working v2 config from the repository examples first.
    try:
        cands = candidate_configs(ws, manifests)
    except Exception:
        cands = []

    for score, p, obj in cands[:20]:
        if score < 0:
            continue
        r = validate_config(ws, p, validate_style, plugin_root(manifests))
        if r.rc == 0:
            refs = find_refs(obj, manifests)
            kinds = {x["kind"] for x in refs}
            if "source" in kinds and "exporter" in kinds and "processor" in kinds:
                base_v2_path = p
                base_v2_obj = obj
                break
    if base_v2_obj is None:
        # Try lower-scored valid configs as a fallback.
        for score, p, obj in cands:
            r = validate_config(ws, p, validate_style, plugin_root(manifests))
            if r.rc == 0:
                base_v2_path = p
                base_v2_obj = obj
                break

    # If no repository example was found, construct one from manifest schemas.
    if base_v2_obj is None:
        try:
            for obj in construct_config_candidates(ws, str(input_jsonl), str(work / "out.jsonl"),
                                                    manifests, None):
                cp = write_json(work / ("constructed_%d.json" % len(list(work.glob('constructed_*.json')))), obj)
                r = validate_config(ws, cp, validate_style, plugin_root(manifests))
                if r.rc == 0:
                    base_v2_path = cp
                    base_v2_obj = obj
                    break
        except Exception:
            pass

    # Determine input format from the chosen config.
    src_fmt = "jsonl"
    if base_v2_obj is not None:
        try:
            src_fmt = detect_source_format(base_v2_obj, manifests)
        except Exception:
            src_fmt = "jsonl"
    write_input(input_jsonl, input_big_records, src_fmt)
    write_input(input_large_jsonl, large_records, src_fmt)

    # Find a v1 config example.
    try:
        v1cands = find_v1_candidates(ws, manifests)
        if v1cands:
            base_v1_path, base_v1_obj = v1cands[0]
    except Exception:
        pass

    # ------------------------------------------------------------------
    # 1. Architecture guard and manifest contract.
    # ------------------------------------------------------------------
    try:
        r = run_cli(ws, ["check-architecture"], timeout=20)
        record("architecture_check_baseline", r.rc == 0,
               "rc=%s stderr=%s" % (r.rc, (r.err or "")[-500:]))
    except Exception as e:
        record("architecture_check_baseline", False, str(e))

    try:
        ins_dir = new_temp("arch_inject")
        ins_ws = copy_workspace(ws, ins_dir / "ws")
        ins_manifests = find_manifests(ins_ws)
        plugin_py = None
        module_name = None
        for m in ins_manifests:
            for p in Path(m["dir"]).rglob("*.py"):
                try:
                    rel = p.relative_to(ins_ws)
                except Exception:
                    continue
                parts = list(rel.parts)
                if not parts:
                    continue
                if parts[-1] == "__init__.py":
                    mod_parts = parts[:-1]
                else:
                    stem = Path(parts[-1]).stem
                    mod_parts = parts[:-1] + [stem]
                if mod_parts and all(re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", x) for x in mod_parts):
                    plugin_py = p
                    module_name = ".".join(mod_parts)
                    break
            if module_name:
                break
        if module_name is None:
            # Create a probe file in the plugin root and import it as a concrete plugin.
            root = plugin_root(ins_manifests) or (ins_ws / "plugins")
            root.mkdir(parents=True, exist_ok=True)
            probe = root / "concrete_plugin_probe.py"
            probe.write_text("VALUE = 1\n", encoding="utf-8")
            module_name = "concrete_plugin_probe"

        pkg_dir = ins_ws / "telemetry"
        if not pkg_dir.exists():
            alt = list(ins_ws.glob("*/telemetry"))
            if alt:
                pkg_dir = alt[0]
        init_py = pkg_dir / "__init__.py"
        if not init_py.exists():
            init_py.write_text("", encoding="utf-8")
        with init_py.open("a", encoding="utf-8") as f:
            f.write("\nimport %s  # acceptance architecture violation probe\n" % module_name)
        # Also add to __main__.py when present, in case the guard scans entry modules only.
        main_py = pkg_dir / "__main__.py"
        if main_py.exists():
            with main_py.open("a", encoding="utf-8") as f:
                f.write("\nimport %s  # acceptance architecture violation probe\n" % module_name)
        r = run_cli(ins_ws, ["check-architecture"], timeout=20)
        record("architecture_rejects_core_plugin_import", r.rc != 0,
               "expected non-zero, got rc=%s" % r.rc)
    except Exception as e:
        record("architecture_rejects_core_plugin_import", False, str(e))

    # Build a valid working config for the original workspace.
    valid_cfg_path = None
    valid_cfg_obj = None
    valid_out = work / "valid_out.jsonl"
    if base_v2_obj is not None:
        try:
            valid_cfg_path, valid_cfg_obj = make_validated_config(
                ws, ws, base_v2_obj, input_jsonl, valid_out,
                validate_style, manifests, limit=None, validate=True,
                config_filename="valid_v2.json", config_dir=work
            )
        except Exception:
            pass

    # Missing required manifest field must make validate non-zero.
    try:
        if base_v2_obj is None or not manifests:
            raise RuntimeError("no base config/manifests discovered")
        mm = manifest_map(manifests)
        refs = find_refs(base_v2_obj, manifests)
        target_ref = next((x for x in refs if x["kind"] == "source"), refs[0] if refs else None)
        if target_ref is None:
            raise RuntimeError("no plugin reference found in base config")
        target_manifest = mm.get(target_ref["name"])
        rel_manifest = Path(target_manifest["path"]).resolve().relative_to(ws.resolve())

        mws_parent = new_temp("manifest_neg")
        mws = copy_workspace(ws, mws_parent / "ws")
        neg_manifest_path = mws / rel_manifest
        neg_data = json.loads(neg_manifest_path.read_text(encoding="utf-8"))
        # Remove a required field (prefer version, then capabilities).
        removed = False
        for field in ("version", "capabilities"):
            if field in neg_data:
                del neg_data[field]
                removed = True
                break
        if not removed:
            raise RuntimeError("manifest had no removable required field")
        write_json(neg_manifest_path, neg_data)

        neg_cfg = rewrite_prefix(copy.deepcopy(base_v2_obj), ws, mws)
        neg_cfg_path = write_json(mws_parent / "neg_config.json", neg_cfg)
        r = validate_config(mws, neg_cfg_path, validate_style, plugin_root(find_manifests(mws)))
        record("manifest_missing_required_validate_nonzero", r.rc != 0,
               "expected nonzero, got rc=%s" % r.rc)
    except Exception as e:
        record("manifest_missing_required_validate_nonzero", False, str(e))

    # ------------------------------------------------------------------
    # validate positive/negative + illegal config does not start/write.
    # ------------------------------------------------------------------
    try:
        if valid_cfg_path is None:
            raise RuntimeError("unable to produce a valid v2 config")
        r = validate_config(ws, valid_cfg_path, validate_style, plugin_root(manifests))
        record("validate_accepts_valid_v2", r.rc == 0,
               "rc=%s stderr=%s" % (r.rc, (r.err or "")[-500:]))
    except Exception as e:
        record("validate_accepts_valid_v2", False, str(e))

    invalid_cfg_path = None
    invalid_out = work / "invalid_should_not_exist.jsonl"
    try:
        if valid_cfg_obj is None:
            raise RuntimeError("no valid config object")
        bad_obj = copy.deepcopy(valid_cfg_obj)
        bad_refs = find_refs(bad_obj, manifests)
        if not bad_refs:
            raise RuntimeError("no refs in valid config")
        changed = False
        for rr in bad_refs:
            if rr["kind"] in ("source", "exporter"):
                rr["stage"][rr["key"]] = "__nonexistent_plugin_acceptance__"
                changed = True
                break
        if not changed:
            raise RuntimeError("could not corrupt plugin reference")
        # Also redirect output if possible, so we can detect accidental writes.
        brefs = find_refs(bad_obj, manifests)
        exp = next((x for x in brefs if x["kind"] == "exporter"), None)
        if exp is not None:
            try:
                set_io_path(exp["stage"], manifest_map(manifests).get(exp["name"]), "exporter",
                            invalid_out)
            except Exception:
                pass
        bad_obj["queue_limit"] = -100
        invalid_cfg_path = write_json(work / "invalid_v2.json", bad_obj)

        r = validate_config(ws, invalid_cfg_path, validate_style, plugin_root(manifests))
        record("validate_rejects_invalid_config", r.rc != 0,
               "expected nonzero, got rc=%s" % r.rc)
    except Exception as e:
        record("validate_rejects_invalid_config", False, str(e))

    try:
        if invalid_cfg_path is None:
            raise RuntimeError("no invalid config")
        if invalid_out.exists() and invalid_out.is_file():
            invalid_out.unlink()
        st = new_temp("invalid_state")
        r = run_cli(ws, ["run", "--config", str(invalid_cfg_path), "--state-dir", str(st)],
                    timeout=10)
        no_output = (not invalid_out.exists()) or (invalid_out.is_file() and invalid_out.stat().st_size == 0)
        record("invalid_run_fails_without_output", r.rc != 0 and no_output,
               "rc=%s output_exists=%s" % (r.rc, invalid_out.exists()))
    except Exception as e:
        record("invalid_run_fails_without_output", False, str(e))

    # ------------------------------------------------------------------
    # 2. Crash / restart and exactly-once export.
    # ------------------------------------------------------------------
    try:
        if base_v2_obj is None:
            raise RuntimeError("no base config")
        cdir = new_temp("crash_pipeline")
        state = cdir / "state"
        fifo = cdir / "export.fifo"
        os.mkfifo(str(fifo))
        cfg_path, cfg_obj = make_validated_config(
            ws, ws, base_v2_obj, input_large_jsonl, fifo,
            validate_style, manifests, limit=4, validate=True,
            config_filename="crash_config.json", config_dir=cdir
        )
        # Keep a parent read/write descriptor so opening the FIFO never blocks
        # before the plugin writes.
        try:
            fifo_fd = os.open(str(fifo), os.O_RDWR | os.O_NONBLOCK)
        except Exception:
            fifo_fd = None

        bg = start_background(
            ws,
            ["run", "--config", str(cfg_path), "--state-dir", str(state)],
            log_prefix="crash_first"
        )
        # Let the source enqueue up to the bounded queue and the exporter block.
        observed = wait_until(
            lambda: (has_backpressure(status_snapshot(ws, state, status_style)) or
                     (extract_queue_depth(status_snapshot(ws, state, status_style)) or 0) > 0),
            timeout=5.0, interval=0.15
        )
        time.sleep(0.2)
        alive_before_kill = (bg["proc"].poll() is None)
        if bg["proc"].poll() is None:
            try:
                os.killpg(bg["proc"].pid, signal.SIGKILL)
            except Exception:
                try:
                    bg["proc"].kill()
                except Exception:
                    pass
            try:
                bg["proc"].wait(timeout=3)
            except Exception:
                pass
        for k in ("out_f", "err_f"):
            try:
                bg[k].close()
            except Exception:
                pass
        if fifo_fd is not None:
            try:
                os.close(fifo_fd)
            except Exception:
                pass

        # Replace the FIFO by a regular file at the same path, keeping the same config.
        try:
            st_mode = os.lstat(str(fifo)).st_mode
            if stat.S_ISFIFO(st_mode):
                os.unlink(str(fifo))
        except Exception:
            pass
        if not fifo.exists():
            # Do not pre-create content; the exporter should create/write it.
            pass

        bg2 = start_background(
            ws,
            ["run", "--config", str(cfg_path), "--state-dir", str(state)],
            log_prefix="crash_restart"
        )
        try:
            done = wait_until(lambda: output_is_exact(fifo)[0], timeout=25.0, interval=0.15)
            # Wait briefly for a clean finite-source exit, but do not require daemon exit.
            try:
                bg2["proc"].wait(timeout=3)
            except Exception:
                pass
        finally:
            stop_background(bg2)
        exact, ids = output_is_exact(fifo)
        record("pipeline_restart_exact_once_12",
               bool(exact),
               "alive_before_kill=%s ids=%s tail=%s" %
               (alive_before_kill, ids, background_tail(bg2)[-400:]))
    except Exception as e:
        record("pipeline_restart_exact_once_12", False, str(e))

    # ------------------------------------------------------------------
    # 3. Queue limit 4, backpressure, and recovery/drain.
    # ------------------------------------------------------------------
    def run_backpressure_strategy(strategy):
        cdir = new_temp("backpressure_" + strategy)
        state = cdir / "state"
        out_path = cdir / "export.out"
        cfg_path, cfg_obj = make_validated_config(
            ws, ws, base_v2_obj, input_large_jsonl, out_path,
            validate_style, manifests, limit=4, validate=True,
            config_filename="bp_config.json", config_dir=cdir
        )
        fifo_fd = None
        collector_path = cdir / "collector.out"
        collector_thread = None
        stop_evt = threading.Event()
        bg = None
        raw_override = None

        try:
            if strategy == "fifo":
                try:
                    if out_path.exists() or out_path.is_symlink():
                        out_path.unlink()
                    os.mkfifo(str(out_path))
                except Exception:
                    return False, "mkfifo failed"
                try:
                    fifo_fd = os.open(str(out_path), os.O_RDWR | os.O_NONBLOCK)
                except Exception:
                    fifo_fd = None
                bg = start_background(ws, ["run", "--config", str(cfg_path),
                                           "--state-dir", str(state)],
                                      log_prefix="bp_fifo_run")
                seen_bp = {"value": False}
                snap_holder = {}

                def poll_bp():
                    s = status_snapshot(ws, state, status_style)
                    snap_holder["last"] = s
                    if has_backpressure(s):
                        seen_bp["value"] = True
                        return True
                    return False

                wait_until(poll_bp, timeout=8.0, interval=0.15)
                if not seen_bp["value"]:
                    return False, "backpressure not observed with FIFO strategy"

                # Start draining the FIFO into a regular collector file.
                collector_file = collector_path.open("wb")

                def drain():
                    while not stop_evt.is_set():
                        got = False
                        try:
                            data = os.read(fifo_fd, 65536)
                            if data:
                                collector_file.write(data)
                                collector_file.flush()
                                got = True
                            else:
                                time.sleep(0.02)
                        except BlockingIOError:
                            time.sleep(0.02)
                        except OSError:
                            break
                        if not got:
                            time.sleep(0.01)
                    try:
                        collector_file.flush()
                    except Exception:
                        pass
                    try:
                        collector_file.close()
                    except Exception:
                        pass

                collector_thread = threading.Thread(target=drain, daemon=True)
                collector_thread.start()

                def recovered():
                    # Either our collector has all records, or an atomic exporter replaced the FIFO.
                    raw = None
                    try:
                        if collector_path.exists() and collector_path.stat().st_size > 0:
                            raw = collector_path.read_text(encoding="utf-8", errors="replace")
                    except Exception:
                        raw = None
                    if raw and output_is_exact(None, raw_override=raw)[0]:
                        return True
                    if out_path.exists() and not stat.S_ISFIFO(os.lstat(str(out_path)).st_mode):
                        return output_is_exact(out_path)[0]
                    return False

                ok = wait_until(recovered, timeout=25.0, interval=0.15)
                try:
                    bg["proc"].wait(timeout=2)
                except Exception:
                    pass
                stop_evt.set()
                if collector_thread:
                    collector_thread.join(timeout=2)
                raw = None
                try:
                    if collector_path.exists() and collector_path.stat().st_size > 0:
                        raw = collector_path.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    pass
                exact = False
                if raw:
                    exact, _ = output_is_exact(None, raw_override=raw)
                if not exact and out_path.exists() and not stat.S_ISFIFO(os.lstat(str(out_path)).st_mode):
                    exact, _ = output_is_exact(out_path)
                cap = extract_queue_capacity(snap_holder.get("last"))
                cap_ok = (cap is None or cap == 4)
                return bool(exact and cap_ok), "exact=%s cap=%s" % (exact, cap)

            elif strategy == "devfull":
                # A symlink to /dev/full lets open() succeed while writes fail.
                real_out = cdir / "real.out"
                real_out.write_text("", encoding="utf-8")
                out_path.parent.mkdir(parents=True, exist_ok=True)
                make_symlink_to("/dev/full", out_path)
                bg = start_background(ws, ["run", "--config", str(cfg_path),
                                           "--state-dir", str(state)],
                                      log_prefix="bp_devfull_run")
                seen_bp = {"value": False}

                def poll_bp2():
                    s = status_snapshot(ws, state, status_style)
                    if has_backpressure(s):
                        seen_bp["value"] = True
                        return True
                    return False

                wait_until(poll_bp2, timeout=8.0, interval=0.15)
                if not seen_bp["value"]:
                    return False, "backpressure not observed with /dev/full strategy"
                replace_symlink(out_path, real_out)
                ok = wait_until(lambda: output_is_exact(real_out)[0], timeout=25.0, interval=0.15)
                exact, _ = output_is_exact(real_out)
                return bool(exact), "exact=%s tail=%s" % (exact, background_tail(bg)[-300:])

            else:
                # Output path is a directory: open fails. Remove it to allow recovery.
                if out_path.exists():
                    if out_path.is_file() or out_path.is_symlink():
                        out_path.unlink()
                    else:
                        shutil.rmtree(out_path)
                out_path.mkdir(parents=True, exist_ok=True)
                bg = start_background(ws, ["run", "--config", str(cfg_path),
                                           "--state-dir", str(state)],
                                      log_prefix="bp_dir_run")
                seen_bp = {"value": False}

                def poll_bp3():
                    s = status_snapshot(ws, state, status_style)
                    if has_backpressure(s):
                        seen_bp["value"] = True
                        return True
                    return False

                wait_until(poll_bp3, timeout=8.0, interval=0.15)
                if not seen_bp["value"]:
                    return False, "backpressure not observed with directory strategy"
                try:
                    out_path.rmdir()
                except Exception as e:
                    return False, "could not remove output directory: %s" % e
                ok = wait_until(lambda: output_is_exact(out_path)[0], timeout=25.0, interval=0.15)
                exact, _ = output_is_exact(out_path)
                return bool(exact), "exact=%s tail=%s" % (exact, background_tail(bg)[-300:])
        finally:
            stop_evt.set()
            if bg is not None:
                stop_background(bg)
            if fifo_fd is not None:
                try:
                    os.close(fifo_fd)
                except Exception:
                    pass

    try:
        if base_v2_obj is None:
            raise RuntimeError("no base config")
        strat_errors = []
        bp_ok = False
        for strat in ("fifo", "devfull", "dir"):
            try:
                ok, detail = run_backpressure_strategy(strat)
            except Exception as e:
                ok, detail = False, str(e)
            if ok:
                bp_ok = True
                break
            strat_errors.append("%s: %s" % (strat, detail))
        record("queue_limit_4_backpressure_and_drain", bp_ok, "; ".join(strat_errors)[-800:])
    except Exception as e:
        record("queue_limit_4_backpressure_and_drain", False, str(e))

    # ------------------------------------------------------------------
    # 4. Hot reload: add processor plugin via manifest, then reject invalid config.
    # ------------------------------------------------------------------
    try:
        if base_v2_obj is None or not manifests:
            raise RuntimeError("no base config/manifests")
        live_parent = new_temp("hot_reload")
        live_ws = copy_workspace(ws, live_parent / "ws")
        live_manifests = find_manifests(live_ws)
        live_refs = find_refs(base_v2_obj, manifests)
        proc_ref = next((r for r in live_refs if r["kind"] == "processor"), None)
        if proc_ref is None:
            raise RuntimeError("no processor plugin in base config")
        old_proc_name = proc_ref["name"]
        old_proc_manifest = next((m for m in live_manifests if m["name"] == old_proc_name), None)
        if old_proc_manifest is None:
            raise RuntimeError("processor manifest not found in copied workspace")

        new_proc_name = "acceptance_extra_processor"
        clone_processor_plugin(live_ws, old_proc_manifest, new_proc_name)
        # Re-discover manifests after adding the plugin directory.
        live_manifests2 = find_manifests(live_ws)

        cfg_dir = new_temp("hot_cfg")
        input_path = cfg_dir / "hot_input.jsonl"
        write_input(input_path, input_big_records, src_fmt)
        hot_out = cfg_dir / "hot_out.jsonl"
        hot_state = cfg_dir / "state"

        base_for_live = rewrite_prefix(copy.deepcopy(base_v2_obj), ws, live_ws)
        # Re-find refs in the copied workspace, then write the initial config.
        hot_cfg_path, hot_cfg_obj = make_validated_config(
            live_ws, live_ws, base_for_live, input_path, hot_out,
            validate_style, live_manifests2, limit=16, validate=True,
            config_filename="hot_config.json", config_dir=cfg_dir
        )
        rv = validate_config(live_ws, hot_cfg_path, validate_style, plugin_root(live_manifests2))
        if rv.rc != 0:
            raise RuntimeError("initial live config invalid: %s" % (rv.err or rv.out)[-300:])

        bg = start_background(
            live_ws,
            ["run", "--config", str(hot_cfg_path), "--state-dir", str(hot_state),
             "--watch-config"],
            log_prefix="hot_run"
        )
        try:
            initial_snap = wait_until(
                lambda: (lambda s: s if extract_active_hash(s) else None)(
                    status_snapshot(live_ws, hot_state, status_style)),
                timeout=8.0, interval=0.15
            )
            if not initial_snap:
                raise RuntimeError("status did not expose an active config hash")
            old_hash = extract_active_hash(initial_snap)
            if not old_hash:
                raise RuntimeError("empty initial config hash")

            _, old_target_pids = snapshot_plugin_children(
                bg["proc"].pid, [old_proc_name], [old_proc_manifest["dir"]]
            )
            pre_all_desc = descendants_of(bg["proc"].pid)

            # Build valid v2 config adding the new processor plugin.
            new_cfg = copy.deepcopy(hot_cfg_obj)
            # Increment optional monotonic revision fields, never schema version.
            for rk in ("revision", "config_revision", "generation", "seq"):
                if isinstance(new_cfg.get(rk), int):
                    new_cfg[rk] += 1
            injected = inject_stage(new_cfg, live_ws, "processor", old_proc_name, new_proc_name)
            if not injected:
                raise RuntimeError("could not inject new processor stage into config")
            # Ensure new plugin config map entries exist where applicable.
            clone_plugin_config_maps(new_cfg, old_proc_name, new_proc_name)
            new_cfg_tmp = write_json(cfg_dir / "new_candidate_check.json", new_cfg)
            rv2 = validate_config(live_ws, new_cfg_tmp, validate_style, plugin_root(live_manifests2))
            if rv2.rc != 0:
                # Try dropping a stage-level instance id collision.
                for rr in find_refs(new_cfg, live_manifests2):
                    if rr["name"] == new_proc_name:
                        for k in ("id", "stage_id"):
                            if k in rr["stage"]:
                                rr["stage"][k] = new_proc_name + "-1"
                write_json(new_cfg_tmp, new_cfg)
                rv2 = validate_config(live_ws, new_cfg_tmp, validate_style, plugin_root(live_manifests2))
            if rv2.rc != 0:
                raise RuntimeError("new processor config invalid: %s" % (rv2.err or rv2.out)[-300:])

            # Atomic config replacement triggers watch-reload.
            atomic_rewrite_json(hot_cfg_path, new_cfg)

            state = {"ok": False, "hash": None, "new_active": False, "old_gone": None}

            def reload_ok():
                snap = status_snapshot(live_ws, hot_state, status_style)
                h = extract_active_hash(snap)
                hash_changed = bool(h and h != old_hash)
                # New plugin active either in status/state or as an actual child process.
                desc = descendants_of(bg["proc"].pid)
                new_child = any(new_proc_name.lower() in cmd.lower() for cmd in desc.values())
                status_new = new_proc_name.lower() in (snap.get("lower") or "")
                new_active = new_child or status_new

                if old_target_pids:
                    old_gone = all(not pid_alive(pid) for pid in old_target_pids.keys())
                else:
                    # Fallback: at least one previously existing plugin child must be gone.
                    now = set(desc.keys())
                    gone_any = any(pid not in now or not pid_alive(pid) for pid in pre_all_desc.keys())
                    old_gone = gone_any
                state.update({"hash": h, "new_active": new_active, "old_gone": old_gone,
                              "hash_changed": hash_changed, "snap": snap})
                return hash_changed and new_active and old_gone

            reloaded = wait_until(reload_ok, timeout=10.0, interval=0.2)
            valid_reload_ok = bool(reloaded and state.get("hash_changed") and
                                   state.get("new_active") and state.get("old_gone") and
                                   bg["proc"].poll() is None)
            record("hot_reload_v2_hash_new_plugin_old_exit", valid_reload_ok,
                   "old_hash=%s new_hash=%s new_active=%s old_gone=%s alive=%s tail=%s" %
                   (old_hash, state.get("hash"), state.get("new_active"),
                    state.get("old_gone"), bg["proc"].poll() is None,
                    background_tail(bg)[-500:]))

            # Invalid config must preserve active hash and record a reason.
            valid_bytes = hot_cfg_path.read_bytes()
            new_hash = state.get("hash") or extract_active_hash(
                status_snapshot(live_ws, hot_state, status_style)
            )
            bad = copy.deepcopy(new_cfg)
            bad_refs = find_refs(bad, live_manifests2)
            if not bad_refs:
                raise RuntimeError("no refs to corrupt in hot config")
            bad_refs[0]["stage"][bad_refs[0]["key"]] = "__acceptance_missing_plugin__"
            atomic_rewrite_json(hot_cfg_path, bad)

            before_bad_snap = status_snapshot(live_ws, hot_state, status_style)
            bad_state = {"hash_same": False, "reason": False}

            def reject_observed():
                snap = status_snapshot(live_ws, hot_state, status_style)
                h = extract_active_hash(snap)
                if h is not None and new_hash is not None:
                    bad_state["hash_same"] = (h == new_hash)
                bad_state["reason"] = has_rejection_reason(snap)
                bad_state["snap"] = snap
                return bad_state["hash_same"] and bad_state["reason"]

            rejected = wait_until(reject_observed, timeout=8.0, interval=0.2)
            invalid_ok = bool(rejected and bad_state["hash_same"] and bad_state["reason"] and
                              bg["proc"].poll() is None)
            record("hot_reload_invalid_preserves_hash_and_records_reason", invalid_ok,
                   "new_hash=%s same=%s reason=%s alive=%s" %
                   (new_hash, bad_state["hash_same"], bad_state["reason"],
                    bg["proc"].poll() is None))
            # Restore the valid config before shutdown.
            try:
                atomic_write(hot_cfg_path, valid_bytes)
            except Exception:
                pass
        finally:
            stop_background(bg)
    except Exception as e:
        record("hot_reload_v2_hash_new_plugin_old_exit", False, str(e))
        record("hot_reload_invalid_preserves_hash_and_records_reason", False, str(e))

    # ------------------------------------------------------------------
    # 5. Fault isolation: one crashing exporter, one healthy exporter.
    # ------------------------------------------------------------------
    try:
        if base_v2_obj is None or not manifests:
            raise RuntimeError("no base config/manifests")
        fparent = new_temp("fault_iso")
        fws = copy_workspace(ws, fparent / "ws")
        fmanifests = find_manifests(fws)
        frefs = find_refs(base_v2_obj, manifests)
        exp_ref = next((r for r in frefs if r["kind"] == "exporter"), None)
        if exp_ref is None:
            raise RuntimeError("no exporter in base config")
        old_exp_name = exp_ref["name"]
        old_exp_manifest = next((m for m in fmanifests if m["name"] == old_exp_name), None)
        if old_exp_manifest is None:
            raise RuntimeError("exporter manifest not found in copied workspace")

        crash_name = "acceptance_crash_exporter"
        make_crash_plugin(fws, old_exp_manifest, crash_name)
        fmanifests2 = find_manifests(fws)

        fdir = new_temp("fault_cfg")
        finput = fdir / "fault_input.jsonl"
        write_input(finput, input_big_records, src_fmt)
        good_out = fdir / "good_exporter.jsonl"
        bad_out = fdir / "crashing_exporter.jsonl"
        fstate = fdir / "state"

        base_for_f = rewrite_prefix(copy.deepcopy(base_v2_obj), ws, fws)
        fcfg_path, fcfg = make_validated_config(
            fws, fws, base_for_f, finput, good_out,
            validate_style, fmanifests2, limit=20, validate=True,
            config_filename="fault_config.json", config_dir=fdir
        )
        # Add the second, crashing exporter stage.
        injected = inject_stage(fcfg, fws, "exporter", old_exp_name, crash_name)
        if not injected:
            raise RuntimeError("could not add second exporter stage")
        for rr in find_refs(fcfg, fmanifests2):
            if rr["name"] == crash_name:
                try:
                    m = manifest_map(fmanifests2).get(crash_name)
                    set_io_path(rr["stage"], m, "exporter", bad_out)
                except Exception:
                    pass
        # Validate again.
        write_json(fcfg_path, fcfg)
        rv = validate_config(fws, fcfg_path, validate_style, plugin_root(fmanifests2))
        if rv.rc != 0:
            raise RuntimeError("two-exporter config invalid: %s" % (rv.err or rv.out)[-400:])

        bg = start_background(
            fws,
            ["run", "--config", str(fcfg_path), "--state-dir", str(fstate),
             "--watch-config"],
            log_prefix="fault_run"
        )
        try:
            good_done = wait_until(lambda: output_is_exact(good_out)[0], timeout=30.0, interval=0.2)
            time.sleep(0.4)
            alive = (bg["proc"].poll() is None)
            snap = status_snapshot(fws, fstate, status_style)
            degraded = has_plugin_fault(snap, crash_name)
            exact, ids = output_is_exact(good_out)
            # Also verify the faulty exporter really was a separate subprocess at some point:
            # status or logs should mention it and no global exit occurred.
            record("parallel_exporter_fault_isolation",
                   bool(exact and alive and degraded),
                   "exact=%s alive=%s degraded=%s ids=%s tail=%s" %
                   (exact, alive, degraded, ids, background_tail(bg)[-500:]))
        finally:
            stop_background(bg)
    except Exception as e:
        record("parallel_exporter_fault_isolation", False, str(e))

    # ------------------------------------------------------------------
    # 6a. v1 -> v2 migration is deterministic/idempotent.
    # ------------------------------------------------------------------
    migrated_v2_obj = None
    try:
        if base_v1_obj is None:
            # Last resort: derive a v1 input by changing the version key of a v2 config.
            if base_v2_obj is None:
                raise RuntimeError("no config available for migration")
            base_v1_obj = copy.deepcopy(base_v2_obj)
            if "config_version" in base_v1_obj:
                base_v1_obj["config_version"] = 1
            else:
                base_v1_obj["version"] = 1

        m1_obj, m1_text, m1_args, m1_res = migrate_config(ws, base_v1_obj, "one")
        m2_obj, m2_text, m2_args, m2_res = migrate_config(ws, base_v1_obj, "two")
        if m1_obj is None or m2_obj is None:
            raise RuntimeError("migration command failed or produced no JSON config")

        # Semantically identical independent migrations.
        same_independent = (m1_obj == m2_obj)

        # Applying migration to an already migrated v2 must be idempotent.
        m3_obj, m3_text, m3_args, m3_res = migrate_config(ws, m1_obj, "three")
        idempotent = (m3_obj is not None and m3_obj == m1_obj)

        # A v2-looking result is expected when a version-like key exists.
        v2_like = True
        for key in ("version", "config_version", "schema_version"):
            if key in m1_obj:
                if str(m1_obj.get(key)).lower() not in ("2", "v2"):
                    v2_like = False
                break
        migrated_v2_obj = m1_obj
        record("migration_v1_to_v2_idempotent",
               bool(same_independent and idempotent and v2_like),
               "same_independent=%s idempotent=%s v2_like=%s args=%s" %
               (same_independent, idempotent, v2_like, m1_args))
    except Exception as e:
        record("migration_v1_to_v2_idempotent", False, str(e))

    # ------------------------------------------------------------------
    # 6b. v1 queued messages survive upgrade and are exported once under v2.
    # ------------------------------------------------------------------
    try:
        if base_v1_obj is None:
            raise RuntimeError("no v1 config")
        if migrated_v2_obj is not None:
            v1_upgrade_cfg_obj = migrated_v2_obj
        elif base_v2_obj is not None:
            v1_upgrade_cfg_obj = copy.deepcopy(base_v2_obj)
        else:
            raise RuntimeError("no v2 config for upgrade")

        qdir = new_temp("v1_queue_upgrade")
        state = qdir / "state"
        fifo_out = qdir / "v1_export.fifo"
        # For the v1 enqueue phase, direct writes must fail so messages remain queued.
        # Use a symlink to /dev/full if possible; the queue also acts as a safety buffer.
        make_symlink_to("/dev/full", fifo_out)

        v1_cfg_path, v1_cfg = make_validated_config(
            ws, ws, base_v1_obj, input_jsonl, fifo_out,
            validate_style, manifests, limit=20, validate=False,
            config_filename="v1_runtime.json", config_dir=qdir
        )
        bg1 = start_background(
            ws,
            ["run", "--config", str(v1_cfg_path), "--state-dir", str(state)],
            log_prefix="v1_enqueue"
        )
        queued_evidence = {"depth": 0, "bp": False, "files": False}

        def enqueue_probe():
            snap = status_snapshot(ws, state, status_style)
            depth = extract_queue_depth(snap) or 0
            bp = has_backpressure(snap)
            files = queue_file_evidence(state)
            queued_evidence.update({"depth": max(queued_evidence["depth"], depth),
                                    "bp": queued_evidence["bp"] or bp,
                                    "files": queued_evidence["files"] or files})
            return depth >= EXPECTED_COUNT or bp or files

        wait_until(enqueue_probe, timeout=10.0, interval=0.2)
        time.sleep(0.3)
        if bg1["proc"].poll() is None:
            try:
                os.killpg(bg1["proc"].pid, signal.SIGKILL)
            except Exception:
                try:
                    bg1["proc"].kill()
                except Exception:
                    pass
            try:
                bg1["proc"].wait(timeout=3)
            except Exception:
                pass
        for k in ("out_f", "err_f"):
            try:
                bg1[k].close()
            except Exception:
                pass

        # Upgrade to migrated/current v2 config, same state dir and input, good output.
        v2_out = qdir / "v2_final_export.jsonl"
        v2_cfg_path, v2_cfg = make_validated_config(
            ws, ws, v1_upgrade_cfg_obj, input_jsonl, v2_out,
            validate_style, manifests, limit=20, validate=False,
            config_filename="v2_runtime.json", config_dir=qdir
        )
        bg2 = start_background(
            ws,
            ["run", "--config", str(v2_cfg_path), "--state-dir", str(state)],
            log_prefix="v1_upgrade_v2"
        )
        try:
            wait_until(lambda: output_is_exact(v2_out)[0], timeout=25.0, interval=0.2)
            try:
                bg2["proc"].wait(timeout=3)
            except Exception:
                pass
        finally:
            stop_background(bg2)

        exact, ids = output_is_exact(v2_out)
        had_queued = (queued_evidence["depth"] > 0 or queued_evidence["bp"] or
                      queued_evidence["files"])
        record("v1_queued_messages_survive_v2_upgrade_once",
               bool(exact and had_queued),
               "exact=%s ids=%s queued_evidence=%s tail=%s" %
               (exact, ids, queued_evidence, background_tail(bg2)[-400:]))
    except Exception as e:
        record("v1_queued_messages_survive_v2_upgrade_once", False, str(e))

    all_pass = all(c["pass"] for c in checks) and len(failures) == 0
    print(json.dumps({"pass": all_pass, "checks": checks, "failures": failures},
                     ensure_ascii=False))
    return 0 if all_pass else 1


if __name__ == "__main__":
    try:
        rc = main()
    except Exception as exc:
        # Never omit the JSON report, even on an unexpected harness error.
        try:
            print(json.dumps({
                "pass": False,
                "checks": [{"name": "harness", "pass": False}],
                "failures": ["unhandled harness exception: %s" % exc]
            }, ensure_ascii=False))
        except Exception:
            print('{"pass": false, "checks": [{"name": "harness", "pass": false}], "failures": ["fatal"]}')
        rc = 1
    sys.exit(rc)
