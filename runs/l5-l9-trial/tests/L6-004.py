import ast
import hashlib
import json
import os
import random
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

PYTHON = sys.executable
TMP_ROOT = Path(tempfile.mkdtemp(prefix="buildplane-check-"))
CHECKS = []
FAILURES = []
ROOT = None
ENV_NAMES = set()
HELP_CACHE = {}
OPTION_CACHE = {}
BAD_AUTO_FLAGS = set()
TEMPLATES = {}

PAYLOAD = "__PAYLOAD__"
TASK = "__TASK__"
WORKER = "__WORKER__"
EPOCH = "__EPOCH__"
HASH = "__HASH__"
RESULT_FILE = "__RESULTFILE__"
TTL = "__TTL__"


def add_check(name, ok, msg=""):
    CHECKS.append({"name": name, "pass": bool(ok)})
    if not ok:
        FAILURES.append(f"{name}: {msg}" if msg else name)


def add_missing_checks(names, reason):
    for name in names:
        add_check(name, False, reason)


def safe_name(s):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(s))[:80]


def run_raw(argv, source_root=None, cwd=None, env=None, timeout=20):
    source_root = Path(source_root or ROOT)
    cwd = Path(cwd or source_root)
    full_env = os.environ.copy()
    full_env["PYTHONPATH"] = str(source_root)
    full_env["PYTHONDONTWRITEBYTECODE"] = "1"
    full_env["PYTHONUNBUFFERED"] = "1"
    if env:
        full_env.update(env)
    try:
        cp = subprocess.run(
            [PYTHON, "-m", "buildplane"] + [str(x) for x in argv],
            cwd=str(cwd),
            env=full_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        return {
            "rc": cp.returncode,
            "out": cp.stdout or "",
            "err": cp.stderr or "",
            "timeout": False,
        }
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        err = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
        return {"rc": 124, "out": out, "err": err + "\nTIMEOUT", "timeout": True}
    except Exception as e:
        return {"rc": 125, "out": "", "err": f"runner-exception: {e}", "timeout": False}


class State:
    def __init__(self, name):
        self.name = safe_name(name)
        self.base = TMP_ROOT / "states" / self.name
        if self.base.exists():
            shutil.rmtree(self.base, ignore_errors=True)
        self.home = self.base / "home"
        self.tmp = self.base / "tmp"
        self.data = self.base / "data"
        self.store = self.base / "store"
        self.work = self.base / "work"
        self.cache = self.base / "cache"
        self.configs = self.base / "configs"
        self.db = self.base / "state.sqlite3"
        self.config = None
        for d in (self.base, self.home, self.tmp, self.data, self.store,
                  self.work, self.cache, self.configs):
            d.mkdir(parents=True, exist_ok=True)


def state_env(state, source_root, now=None, now_iso=False, extra=None):
    env = {
        "HOME": str(state.home),
        "TMPDIR": str(state.tmp),
        "XDG_CACHE_HOME": str(state.cache),
        "XDG_CONFIG_HOME": str(state.configs),
        "XDG_DATA_HOME": str(state.data),
        "XDG_STATE_HOME": str(state.base),
        "PYTHONPATH": str(source_root),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
    }

    common = {
        "BUILDPLANE_DB": state.db,
        "BUILDPLANE_DB_PATH": state.db,
        "BUILDPLANE_DATABASE": state.db,
        "BUILDPLANE_DATABASE_PATH": state.db,
        "BUILDPLANE_STATE_DB": state.db,
        "BUILDPLANE_STATE_DIR": state.base,
        "BUILDPLANE_DATA_DIR": state.data,
        "BUILDPLANE_DATA_ROOT": state.data,
        "BUILDPLANE_STORE_DIR": state.store,
        "BUILDPLANE_OBJECT_DIR": state.store,
        "BUILDPLANE_OBJECT_STORE": state.store,
        "BUILDPLANE_WORK_DIR": state.work,
        "BUILDPLANE_CACHE_DIR": state.cache,
        "BUILDPLANE_HOME": state.base,
    }
    for k, v in common.items():
        env[k] = str(v)

    for name in sorted(ENV_NAMES):
        up = name.upper()
        if any(x in up for x in ("FAULT", "CRASH", "INJECT", "FAIL_AFTER", "EXIT_AFTER")):
            continue
        if any(x in up for x in ("POLICY", "STRATEGY", "EVICT", "PLUGIN_SELECT")):
            continue
        if any(x in up for x in ("SCHEMA", "MIGRAT", "TARGET_VERSION")):
            continue
        if "CONFIG" in up or up.endswith("_CONF"):
            if state.config is not None:
                env[name] = str(state.config)
            continue
        if any(x in up for x in ("NOW", "CLOCK", "FAKE_TIME", "CURRENT_TIME", "EPOCH_NOW")):
            if now is not None:
                if "MODE" in up:
                    env[name] = "fixed"
                else:
                    env[name] = iso_time(now) if now_iso else str(now)
            continue
        if "DB" in up or "SQLITE" in up:
            env[name] = str(state.db)
        elif "STORE" in up or "OBJECT" in up or "BLOB" in up:
            env[name] = str(state.store)
        elif "QUEUE" in up:
            env[name] = str(state.data)
        elif any(x in up for x in ("DATA", "ROOT", "HOME", "WORK", "CACHE")):
            env[name] = str(state.data if "CACHE" not in up else state.cache)
        elif up.endswith("_DIR"):
            env[name] = str(state.base)

    if extra:
        env.update({k: str(v) for k, v in extra.items()})
    return env


def iso_time(ts):
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ts)))
    except Exception:
        return "2033-05-18T03:33:20Z"


def parse_options(text):
    opts = {}
    for line in text.splitlines():
        m = re.match(r"^\s*(?:-[A-Za-z0-9],\s*)?(--[A-Za-z0-9][A-Za-z0-9_-]*)(.*)$", line)
        if not m:
            continue
        flag = m.group(1)
        rest = m.group(2).strip()
        token = ""
        if rest:
            token = rest.split(None, 1)[0]
        takes = False
        choices = []
        if token:
            if re.match(r"^(?:[A-Z][A-Z0-9_.-]*|<[^>]+>)$", token):
                takes = True
            elif token.startswith("{") and token.endswith("}"):
                takes = True
                choices = [x.strip() for x in token[1:-1].split(",") if x.strip()]
            elif token.startswith("{") and "}" in rest:
                tm = re.match(r"\{([^}]*)\}", rest)
                if tm:
                    takes = True
                    choices = [x.strip() for x in tm.group(1).split(",") if x.strip()]
        if flag not in opts:
            opts[flag] = {
                "name": flag,
                "takes": takes,
                "choices": choices,
                "desc": line.strip(),
            }
    return opts


def get_help(path, source_root=None, state=None):
    key = (str(source_root or ROOT), tuple(path))
    if key in HELP_CACHE:
        return HELP_CACHE[key]
    st = state or State("help_" + "_".join(path) + "_" + uuid.uuid4().hex[:6])
    env = state_env(st, source_root or ROOT)
    res = run_raw(list(path) + ["--help"], source_root=source_root or ROOT, env=env, timeout=10)
    text = (res["out"] or "") + "\n" + (res["err"] or "")
    HELP_CACHE[key] = text
    return text


def options_for_path(path, source_root=None):
    key = (str(source_root or ROOT), tuple(path))
    if key in OPTION_CACHE:
        return OPTION_CACHE[key]
    text = get_help([], source_root, None) + "\n"
    if path:
        for i in range(1, len(path) + 1):
            text += get_help(path[:i], source_root, None) + "\n"
    opts = parse_options(text)
    OPTION_CACHE[key] = opts
    return opts


def help_choices(path, source_root=None):
    text = get_help(path, source_root, None)
    out = []
    for m in re.finditer(r"\{([A-Za-z0-9_,.-]+)\}", text):
        for x in m.group(1).split(","):
            x = x.strip()
            if x and x not in out:
                out.append(x)
    return out


def option_by_keywords(opts, keywords, excludes=()):
    ranked = []
    for name, meta in opts.items():
        n = name.lstrip("-").lower().replace("_", "-")
        desc = (meta.get("desc") or "").lower()
        if any(ex in n for ex in excludes):
            continue
        score = 0
        for i, kw in enumerate(keywords):
            if n == kw or n.endswith("-" + kw) or kw in n:
                score = max(score, 100 - i * 3)
            elif kw in desc:
                score = max(score, 20 - i)
        if score:
            ranked.append((score, name, meta))
    ranked.sort(key=lambda x: (-x[0], x[1]))
    return ranked


def first_option(opts, keywords, excludes=()):
    r = option_by_keywords(opts, keywords, excludes)
    return (r[0][1], r[0][2]) if r else (None, None)


def state_flag_category(name, desc=""):
    raw = name.lower().replace("_", "-")
    n = raw.lstrip("-")
    d = (desc or "").lower()
    if any(x in n for x in ("database", "sqlite")) or n in ("db", "db-path", "state-db", "dbfile", "db-file"):
        return "db"
    if "config" in n or raw in ("--conf", "-c") or n == "conf" or n.endswith("-config"):
        return "config"
    if "path" in d and ("database" in d or "sqlite" in d) and "db" in n:
        return "db"
    if ("store" in n or "object" in n or "blob" in n) and any(x in n for x in ("dir", "root", "path", "file", "location")):
        return "store"
    if "queue" in n and any(x in n for x in ("dir", "path", "file", "root")):
        return "data"
    if "cache" in n and any(x in n for x in ("dir", "path", "root")):
        return "cache"
    if "work" in n and any(x in n for x in ("dir", "path", "root")):
        return "work"
    if "data" in n and any(x in n for x in ("dir", "path", "root")):
        return "data"
    if "state" in n and any(x in n for x in ("dir", "path", "root")):
        return "base"
    if n in ("root", "state-root", "workspace-root", "home") and (
        "state" in d or "data" in d or "directory" in d or "root" in d
    ):
        return "base"
    return None


def state_category_value(cat, state):
    if cat == "db":
        return state.db
    if cat == "config":
        return state.config
    if cat == "store":
        return state.store
    if cat == "cache":
        return state.cache
    if cat == "work":
        return state.work
    if cat == "data":
        return state.data
    if cat == "base":
        return state.base
    return None


def auto_state_args(path, state, source_root):
    root_opts = options_for_path([], source_root)
    sub_opts = options_for_path(path, source_root) if path else {}
    before = []
    after = []
    used = []
    seen = set()

    for opts, target in ((root_opts, before), (sub_opts, after)):
        for name, meta in opts.items():
            if name in seen or name in BAD_AUTO_FLAGS:
                continue
            cat = state_flag_category(name, meta.get("desc", ""))
            if not cat:
                continue
            val = state_category_value(cat, state)
            if val is None:
                continue
            if not meta.get("takes"):
                continue
            target.extend([name, str(val)])
            used.append(name)
            seen.add(name)
    return before, after, used


def auto_now_args(path, now, now_iso, source_root):
    opts = {}
    opts.update(options_for_path([], source_root))
    opts.update(options_for_path(path, source_root))
    args = []
    used = []
    for name, meta in opts.items():
        raw = name.lower().replace("_", "-")
        n = raw.lstrip("-")
        if not meta.get("takes"):
            continue
        if any(x in n for x in ("timeout", "wait", "sleep", "max-time", "ttl")):
            continue
        if raw in ("--now", "--at", "--time", "--current-time", "--clock-now") or n in (
            "now", "at", "time", "current-time", "clock-now"
        ) or "clock-now" in n:
            val = iso_time(now) if now_iso or "iso" in (meta.get("desc") or "").lower() else str(now)
            args.extend([name, val])
            used.append(name)
    return args, used


def invoke(path, args, state, source_root=None, now=None, now_iso=False,
           extra_env=None, timeout=20, add_state=True, include_now=True):
    source_root = Path(source_root or ROOT)
    for attempt in range(3):
        before, after, state_used = ([], [], []) if not add_state else auto_state_args(path, state, source_root)
        now_args, now_used = ([], []) if (now is None or not include_now) else auto_now_args(path, now, now_iso, source_root)
        explicit_flags = {x for x in args if isinstance(x, str) and x.startswith("--")}
        before = [x for i in range(0, len(before), 2)
                  if before[i] not in explicit_flags for x in before[i:i + 2]]
        after = [x for i in range(0, len(after), 2)
                 if after[i] not in explicit_flags for x in after[i:i + 2]]
        now_args = [x for i in range(0, len(now_args), 2)
                    if now_args[i] not in explicit_flags for x in now_args[i:i + 2]]
        argv = before + list(path) + now_args + after + list(args)
        env = state_env(state, source_root, now=now, now_iso=now_iso, extra=extra_env)
        res = run_raw(argv, source_root=source_root, cwd=source_root, env=env, timeout=timeout)
        if res["rc"] != 0:
            msg = res["err"]
            um = re.search(r"unrecognized arguments:\s*(.+)", msg)
            changed = False
            if um:
                bad_tokens = re.findall(r"--[A-Za-z0-9_-]+", um.group(1))
                for token in bad_tokens:
                    if token in state_used or token in now_used:
                        BAD_AUTO_FLAGS.add(token)
                        changed = True
            if "expected one argument" in msg:
                for token in state_used + now_used:
                    if token in msg:
                        BAD_AUTO_FLAGS.add(token)
                        changed = True
            if changed and attempt < 2:
                continue
        return res
    return {"rc": 125, "out": "", "err": "unable to construct CLI invocation", "timeout": False}


def run_template(tpl, state, replacements=None, now=None, now_iso=False,
                 source_root=None, timeout=20, extra_env=None):
    replacements = replacements or {}

    def repl_value(v):
        if not isinstance(v, str):
            return v
        out = v
        for k, val in replacements.items():
            out = out.replace(k, str(val))
        return out

    path = [repl_value(x) for x in tpl["path"]]
    args = [repl_value(x) for x in tpl.get("args", [])]
    env_extra = dict(tpl.get("env", {}))
    for k, v in env_extra.items():
        env_extra[k] = repl_value(v)
    if extra_env:
        env_extra.update(extra_env)
    return invoke(
        path, args, state, source_root=source_root, now=now, now_iso=now_iso,
        extra_env=env_extra, timeout=timeout, add_state=True,
        include_now=(now is not None),
    )


def run_template_success(tpl, state, replacements=None, now=None,
                         source_root=None, timeout=20, extra_env=None):
    res = run_template(tpl, state, replacements, now=now, now_iso=False,
                       source_root=source_root, timeout=timeout, extra_env=extra_env)
    if res["rc"] != 0 and now is not None:
        msg = (res["err"] + "\n" + res["out"]).lower()
        if any(x in msg for x in ("date", "time", "iso", "format", "expected str", "timestamp")):
            res2 = run_template(tpl, state, replacements, now=now, now_iso=True,
                                source_root=source_root, timeout=timeout, extra_env=extra_env)
            if res2["rc"] == 0:
                return res2
    return res


def parse_json_objects(text):
    objs = []
    text = text.strip()
    if not text:
        return objs
    try:
        objs.append(json.loads(text))
        return objs
    except Exception:
        pass
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                objs.append(json.loads(line))
            except Exception:
                pass
    for i, ch in enumerate(text):
        if ch != "{":
            continue
        depth = 0
        quote = None
        esc = False
        for j in range(i, len(text)):
            c = text[j]
            if quote:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == quote:
                    quote = None
            else:
                if c in "\"'":
                    quote = c
                elif c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        try:
                            objs.append(json.loads(text[i:j + 1]))
                        except Exception:
                            pass
                        break
    return objs


def walk_json(obj, prefix=""):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield prefix + str(k), v
            yield from walk_json(v, prefix + str(k) + ".")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield f"{prefix}{i}", v
            yield from walk_json(v, f"{prefix}{i}.")


def extract_task_id(text):
    for obj in parse_json_objects(text):
        for k, v in walk_json(obj):
            kl = k.lower()
            if isinstance(v, (str, int)):
                if any(x in kl for x in ("worker_id", "lease_id", "epoch", "owner")):
                    continue
                if kl.endswith("task_id") or kl.endswith(".task_id") or kl in ("taskid", "task.id", "id"):
                    s = str(v).strip()
                    if s and s.lower() not in ("none", "null"):
                        return s
    patterns = [
        r"(?i)\btask[_\s-]?id\b\s*[:=#]?\s*[\"']?([A-Za-z0-9][A-Za-z0-9_.:-]{2,})",
        r"(?i)\btask\b[^\n]{0,20}\b(?:id|submitted|created|queued)\b[^\n]{0,10}[:=#]?\s*[\"']?([A-Za-z0-9][A-Za-z0-9_.:-]{2,})",
        r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b",
    ]
    for p in patterns:
        m = re.search(p, text)
        if m:
            return m.group(1) if m.groups() else m.group(0)
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    for line in lines:
        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9_.:-]{3,})$", line)
        if m:
            return m.group(1)
    return None


def extract_state(text):
    for obj in parse_json_objects(text):
        for k, v in walk_json(obj):
            kl = k.lower()
            if isinstance(v, str):
                if kl.endswith("state") or kl.endswith("status") or kl.endswith("phase"):
                    vl = v.strip().lower()
                    if vl in ("queued", "leased", "running", "succeeded", "failed", "released"):
                        return vl
                    if vl in ("success", "completed", "done", "ok"):
                        return "succeeded"
                    if vl in ("error", "failure"):
                        return "failed"
    m = re.search(r"(?i)\b(queued|leased|running|succeeded|failed|released)\b", text)
    return m.group(1).lower() if m else None


def extract_epoch(text):
    for obj in parse_json_objects(text):
        for k, v in walk_json(obj):
            kl = k.lower()
            if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()):
                if any(x in kl for x in ("epoch", "fencing_token", "fencing_epoch", "fence")):
                    try:
                        return int(v)
                    except Exception:
                        pass
    for p in (
        r"(?i)\bepoch\b\s*[:=#]?\s*(-?\d+)",
        r"(?i)\bfencing(?:[_\s-]?token)?\b\s*[:=#]?\s*(-?\d+)",
    ):
        m = re.search(p, text)
        if m:
            return int(m.group(1))
    return None


HEX_RE = re.compile(r"\b(?:sha(?:1|224|256|384|512)[:_-]?)?([0-9a-fA-F]{32,128})\b")


def extract_hashes(text):
    out = []
    for m in HEX_RE.finditer(text or ""):
        h = m.group(1).lower()
        if len(h) in (32, 40, 48, 56, 64, 96, 128) and h not in out:
            out.append(h)
    return out


def extract_result_hash(text):
    for obj in parse_json_objects(text):
        for k, v in walk_json(obj):
            kl = k.lower()
            if isinstance(v, str) and any(x in kl for x in ("result", "artifact", "output", "object", "digest")):
                hs = extract_hashes(v)
                if hs:
                    return hs[0]
    hs = extract_hashes(text)
    return hs[0] if hs else None


def sqlite_files(state):
    files = []
    if not state.base.exists():
        return files
    for p in state.base.rglob("*"):
        if not p.is_file():
            continue
        if p.suffix.lower() in (".db", ".sqlite", ".sqlite3") or p.name == "state.sqlite3":
            files.append(p)
            continue
        if p.stat().st_size >= 16:
            try:
                with open(p, "rb") as f:
                    if f.read(16) == b"SQLite format 3\x00":
                        files.append(p)
            except Exception:
                pass
    seen = set()
    out = []
    for p in files:
        s = str(p.resolve())
        if s not in seen:
            seen.add(s)
            out.append(p)
    return out


def connect_ro(path):
    try:
        return sqlite3.connect(str(path), timeout=2.0)
    except Exception:
        return None


def table_names(conn):
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
        return [r[0] for r in rows]
    except Exception:
        return []


def table_columns(conn, table):
    try:
        return [(r[1], (r[2] or "").upper(), r[3], r[4]) for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()]
    except Exception:
        return []


def table_rows(conn, table):
    try:
        return conn.execute(f'SELECT * FROM "{table}"').fetchall()
    except Exception:
        return []


def task_table_info(conn):
    tables = table_names(conn)
    preferred = []
    for t in tables:
        tl = t.lower()
        cols = table_columns(conn, t)
        names = [c[0] for c in cols]
        low = [n.lower() for n in names]
        id_col = None
        for cand in ("task_id", "id", "job_id", "uuid"):
            if cand in low:
                id_col = names[low.index(cand)]
                break
        state_col = None
        for cand in ("state", "status", "phase"):
            if cand in low:
                state_col = names[low.index(cand)]
                break
        if id_col and (tl in ("tasks", "task", "jobs", "job") or ("task" in tl and state_col)):
            score = 100 if tl in ("tasks", "task") else 50
            if tl == "queue":
                score -= 20
            preferred.append((score, t, id_col, state_col, names))
    preferred.sort(key=lambda x: -x[0])
    return preferred


def all_task_id_sets(state):
    ids = set()
    for db in sqlite_files(state):
        conn = connect_ro(db)
        if conn is None:
            continue
        try:
            for _, table, id_col, _, _ in task_table_info(conn):
                for row in table_rows(conn, table):
                    cols = [c[0] for c in table_columns(conn, table)]
                    if id_col in cols:
                        v = row[cols.index(id_col)]
                        if v is not None:
                            ids.add(str(v))
        finally:
            conn.close()
    return ids


def db_task_info(state, task_id):
    tid = str(task_id)
    info = {}
    for db in sqlite_files(state):
        conn = connect_ro(db)
        if conn is None:
            continue
        try:
            for _, table, id_col, state_col, names in task_table_info(conn):
                cols = [c[0] for c in table_columns(conn, table)]
                for row in table_rows(conn, table):
                    if id_col not in cols:
                        continue
                    if str(row[cols.index(id_col)]) != tid:
                        continue
                    rec = {cols[i]: row[i] for i in range(min(len(cols), len(row)))}
                    if state_col:
                        info["state"] = str(rec.get(state_col, "")).lower()
                    for col, val in rec.items():
                        cl = col.lower()
                        if val is not None and any(x in cl for x in ("epoch", "fencing")):
                            try:
                                info["epoch"] = int(val)
                            except Exception:
                                pass
                        if val is not None and any(x in cl for x in ("result", "artifact", "output")):
                            if isinstance(val, str):
                                hs = extract_hashes(val)
                                if hs:
                                    info["result"] = hs[0]
                    info["table"] = table
                    info["db"] = str(db)
                    return info
        finally:
            conn.close()
    return info


def db_epoch(state, task_id):
    info = db_task_info(state, task_id)
    if "epoch" in info:
        return info["epoch"]
    tid = str(task_id)
    for db in sqlite_files(state):
        conn = connect_ro(db)
        if conn is None:
            continue
        try:
            for table in table_names(conn):
                cols = [c[0] for c in table_columns(conn, table)]
                low = [c.lower() for c in cols]
                task_col = None
                for cand in ("task_id", "job_id"):
                    if cand in low:
                        task_col = cols[low.index(cand)]
                        break
                if not task_col:
                    continue
                epoch_col = None
                for c in cols:
                    cl = c.lower()
                    if "epoch" in cl or "fencing" in cl:
                        epoch_col = c
                        break
                if not epoch_col:
                    continue
                for row in table_rows(conn, table):
                    if str(row[cols.index(task_col)]) == tid:
                        try:
                            return int(row[cols.index(epoch_col)])
                        except Exception:
                            pass
        finally:
            conn.close()
    return None


def get_task_state_from_cli_or_db(state, task_id, now=None):
    if TEMPLATES.get("status"):
        res = run_template_success(TEMPLATES["status"], state, {TASK: task_id}, now=now, timeout=10)
        st = extract_state(res["out"] + "\n" + res["err"])
        if res["rc"] == 0 and st:
            return st, res
    st = db_task_info(state, task_id).get("state")
    return st, None


def get_epoch_from_cli_or_db(state, task_id, claim_output="", now=None):
    ep = extract_epoch(claim_output or "")
    if ep is not None:
        return ep
    ep = db_epoch(state, task_id)
    if ep is not None:
        return ep
    if TEMPLATES.get("status"):
        res = run_template_success(TEMPLATES["status"], state, {TASK: task_id}, now=now, timeout=10)
        ep = extract_epoch(res["out"] + "\n" + res["err"])
        if ep is not None:
            return ep
    return None


def get_result_hash_cli_or_db(state, task_id, now=None):
    info = db_task_info(state, task_id)
    if info.get("result"):
        return info["result"]
    tid = str(task_id)
    for db in sqlite_files(state):
        conn = connect_ro(db)
        if conn is None:
            continue
        try:
            for table in table_names(conn):
                cols = [c[0] for c in table_columns(conn, table)]
                low = [c.lower() for c in cols]
                task_col = None
                for cand in ("task_id", "job_id"):
                    if cand in low:
                        task_col = cols[low.index(cand)]
                        break
                if not task_col:
                    continue
                for row in table_rows(conn, table):
                    if str(row[cols.index(task_col)]) != tid:
                        continue
                    for i, c in enumerate(cols):
                        cl = c.lower()
                        if any(x in cl for x in ("result", "artifact", "output", "object")):
                            v = row[i]
                            if isinstance(v, str):
                                hs = extract_hashes(v)
                                if hs:
                                    return hs[0]
        finally:
            conn.close()
    if TEMPLATES.get("status"):
        res = run_template_success(TEMPLATES["status"], state, {TASK: task_id}, now=now, timeout=10)
        h = extract_result_hash(res["out"] + "\n" + res["err"])
        if h:
            return h
    return None


def count_success_records(state, task_id):
    tid = str(task_id)
    external = 0
    task_success = 0
    for db in sqlite_files(state):
        conn = connect_ro(db)
        if conn is None:
            continue
        try:
            for table in table_names(conn):
                tl = table.lower()
                cols = [c[0] for c in table_columns(conn, table)]
                for row in table_rows(conn, table):
                    vals = [str(x) if x is not None else "" for x in row]
                    if tid not in vals:
                        continue
                    rec = {cols[i]: row[i] for i in range(min(len(cols), len(row)))}
                    is_success = False
                    for c, v in rec.items():
                        cl = c.lower()
                        sv = str(v).lower() if v is not None else ""
                        if cl in ("state", "status", "phase") and sv in (
                            "succeeded", "success", "completed", "confirmed", "acked", "done"
                        ):
                            is_success = True
                        if cl in ("success", "succeeded", "confirmed", "acked", "is_success") and sv in ("1", "true", "yes"):
                            is_success = True
                    if tl in ("tasks", "task", "jobs", "job"):
                        if is_success:
                            task_success += 1
                    elif any(x in tl for x in ("result", "confirm", "completion", "ack", "success", "attempt")):
                        if is_success or any(
                            isinstance(rec.get(c), str) and extract_hashes(rec.get(c))
                            for c in rec if any(x in c.lower() for x in ("result", "artifact", "output", "hash"))
                        ):
                            external += 1
        finally:
            conn.close()
    if external > 0:
        return external, task_success
    if task_success > 0:
        return task_success, task_success
    return 0, task_success


def digest_candidates(data):
    out = {}
    try:
        out["sha256"] = hashlib.sha256(data).hexdigest()
        out["sha1"] = hashlib.sha1(data).hexdigest()
        out["md5"] = hashlib.md5(data).hexdigest()
        out["blake2b"] = hashlib.blake2b(data, digest_size=32).hexdigest()
    except Exception:
        pass
    return out


def object_files(state, only_addressed=True):
    result = []
    if not state.base.exists():
        return result
    skip_suffix = (".db", ".sqlite", ".sqlite3", ".json", ".toml", ".ini", ".cfg",
                   ".yaml", ".yml", ".log", ".lock", ".pid", ".tmp")
    for p in state.base.rglob("*"):
        if not p.is_file():
            continue
        rel = str(p.relative_to(state.base))
        if rel.startswith("configs/") or "__pycache__" in rel:
            continue
        if any(p.name.endswith(s) for s in skip_suffix) or any(p.name.endswith(s) for s in ("-wal", "-shm", "-journal")):
            continue
        try:
            size = p.stat().st_size
            if size <= 0 or size > 20 * 1024 * 1024:
                continue
            data = p.read_bytes()
            if data.startswith(b"SQLite format 3\x00"):
                continue
        except Exception:
            continue
        digests = digest_candidates(data)
        compact = re.sub(r"[^0-9a-fA-F]", "", rel).lower()
        addressed = any(d.lower() in compact for d in digests.values())
        if only_addressed and not addressed:
            continue
        result.append({
            "path": p,
            "rel": rel,
            "digests": digests,
            "address": addressed,
            "size": size,
        })
    return result


def hash_in_state(state, h):
    h = h.lower()
    if not h:
        return False
    for of in object_files(state, only_addressed=False):
        if any(h == d.lower() for d in of["digests"].values()):
            return True
        compact = re.sub(r"[^0-9a-fA-F]", "", of["rel"]).lower()
        if h in compact:
            return True
    return False


def find_object_by_hash(state, h):
    h = h.lower()
    if not h:
        return []
    out = []
    for of in object_files(state, only_addressed=False):
        digests = {d.lower() for d in of["digests"].values()}
        compact = re.sub(r"[^0-9a-fA-F]", "", of["rel"]).lower()
        if h in digests or h in compact:
            out.append(of)
    return out


def db_hash_columns(state, table_filter=None, col_keywords=None):
    found = []
    for db in sqlite_files(state):
        conn = connect_ro(db)
        if conn is None:
            continue
        try:
            for table in table_names(conn):
                tl = table.lower()
                if table_filter and not table_filter(tl):
                    continue
                cols = table_columns(conn, table)
                names = [c[0] for c in cols]
                colidx = []
                for i, c in enumerate(cols):
                    cl = c[0].lower()
                    if col_keywords is None or any(k in cl for k in col_keywords):
                        colidx.append(i)
                if not colidx:
                    continue
                for row in table_rows(conn, table):
                    rec = {names[i]: row[i] for i in range(min(len(names), len(row)))}
                    deleted = False
                    for k, v in rec.items():
                        kl = k.lower()
                        if kl in ("deleted", "is_deleted", "tombstone") and str(v).lower() in ("1", "true", "yes"):
                            deleted = True
                        if kl in ("state", "status") and str(v).lower() in ("deleted", "removed", "tombstone", "gc_deleted"):
                            deleted = True
                    if deleted:
                        continue
                    for i in colidx:
                        if i >= len(row):
                            continue
                        v = row[i]
                        if v is None:
                            continue
                        if isinstance(v, (bytes, bytearray)):
                            try:
                                v = bytes(v).decode(errors="ignore")
                            except Exception:
                                continue
                        if not isinstance(v, str):
                            continue
                        for h in extract_hashes(v):
                            found.append((table, names[i], h))
        finally:
            conn.close()
    return found


def object_metadata_hashes(state):
    refs = db_hash_columns(
        state,
        table_filter=lambda tl: any(x in tl for x in ("object", "blob", "content", "cache", "artifact", "store")),
        col_keywords=("hash", "digest", "key", "oid", "sha", "blake", "md5"),
    )
    return {h for _, _, h in refs}


def object_reference_hashes(state):
    refs = db_hash_columns(
        state,
        table_filter=lambda tl: not any(x in tl for x in ("migration", "schema")),
        col_keywords=("result", "artifact", "output", "object_hash", "object_id", "blob", "content_hash", "digest"),
    )
    return {h for _, _, h in refs}


def metadata_file_consistent(state):
    meta = object_metadata_hashes(state)
    ofs = object_files(state, only_addressed=False)
    addr_hashes = set()
    for of in ofs:
        if of["address"]:
            for d in of["digests"].values():
                addr_hashes.add(d.lower())
            compact = re.sub(r"[^0-9a-fA-F]", "", of["rel"]).lower()
            for d in of["digests"].values():
                if d.lower() in compact:
                    addr_hashes.add(d.lower())
    if meta:
        for h in meta:
            if not hash_in_state(state, h):
                return False, f"metadata hash {h} has no object file"
    if meta and addr_hashes:
        for h in addr_hashes:
            if h not in meta and h not in object_reference_hashes(state):
                return False, f"object file {h} has no metadata/ref"
    for h in object_reference_hashes(state):
        if not hash_in_state(state, h):
            return False, f"reference {h} points to missing object"
    return True, ""


def extract_documented_commands(keyword):
    cmds = []
    exts = {".md", ".rst", ".txt", ".example", ".sh"}
    for p in ROOT.rglob("*"):
        if not p.is_file() or p.stat().st_size > 500000:
            continue
        if p.suffix.lower() not in exts and "example" not in p.name.lower():
            continue
        try:
            text = p.read_text(errors="ignore")
        except Exception:
            continue
        for line in text.splitlines():
            if keyword not in line or "buildplane" not in line:
                continue
            line = line.strip().strip("`$ ")
            try:
                parts = shlex.split(line)
            except Exception:
                continue
            for i, tok in enumerate(parts):
                if tok == "buildplane" or tok.endswith("/buildplane") or tok.endswith("buildplane"):
                    tail = parts[i + 1:]
                    if tail and tail[0] == keyword:
                        cmds.append(tail[1:])
                        break
                if tok == "-m" and i + 1 < len(parts) and parts[i + 1] == "buildplane":
                    tail = parts[i + 2:]
                    if tail and tail[0] == keyword:
                        cmds.append(tail[1:])
                        break
    return cmds[:5]


def fill_required_args(path, base_args, state, payload_value, source_root, now=None):
    args = list(base_args)
    res = invoke(path, args, state, source_root=source_root, now=now, timeout=12)
    for _ in range(3):
        if res["rc"] == 0:
            return args, res
        msg = res["err"] + "\n" + res["out"]
        req = re.search(r"required:\s*(.+)", msg, re.I)
        if not req:
            break
        tokens = [x.strip() for x in req.group(1).split(",")]
        added = False
        for token in tokens:
            token = token.strip()
            if token.startswith("--"):
                flag = token.split()[0]
                opts = options_for_path(path, source_root)
                meta = opts.get(flag, {"takes": True})
                if flag in args:
                    continue
                if not meta.get("takes"):
                    args.append(flag)
                else:
                    val = default_for_flag(flag, payload_value)
                    args.extend([flag, val])
                added = True
            else:
                args.append(payload_value)
                added = True
        if not added:
            break
        res = invoke(path, args, state, source_root=source_root, now=now, timeout=12)
    return args, res


def default_for_flag(flag, payload_value):
    n = flag.lstrip("-").lower()
    if any(x in n for x in ("payload", "input", "data", "body", "spec", "request", "value", "message")):
        return payload_value
    if any(x in n for x in ("kind", "type", "task", "command", "cmd", "name")):
        return "echo"
    if "priority" in n:
        return "1"
    if "attempt" in n or "retry" in n:
        return "3"
    if "ttl" in n or "lease" in n or "duration" in n:
        return "600"
    if "epoch" in n or "fence" in n:
        return "1"
    if any(x in n for x in ("result", "hash", "artifact", "object", "output")):
        return HASH
    if "worker" in n:
        return WORKER
    if "task" in n or n == "id":
        return TASK
    if "count" in n or "limit" in n or "max" in n:
        return "1"
    return "check"


def discover_submit(source_root):
    opts = options_for_path(["submit"], source_root)
    payload_flags_ranked = option_by_keywords(
        opts,
        ["payload", "input", "spec", "body", "data", "command", "cmd", "message", "value", "request"],
        excludes=("id", "file", "path", "config", "db", "timeout", "ttl"),
    )
    kind_flag, _ = first_option(opts, ["kind", "task-type", "type"], excludes=("mime",))

    candidates = []
    for doc_args in extract_documented_commands("submit"):
        cleaned = []
        skip = False
        for tok in doc_args:
            if skip:
                skip = False
                continue
            if tok.startswith("--") and state_flag_category(tok):
                opts_meta = opts.get(tok, {"takes": True})
                skip = opts_meta.get("takes", True)
                continue
            if tok.startswith("<") or tok.upper() in ("TASK_ID", "ID"):
                cleaned.append(PAYLOAD)
            else:
                cleaned.append(tok)
        if cleaned:
            candidates.append(cleaned)

    for _, pf, meta in payload_flags_ranked[:6]:
        c = [pf, PAYLOAD] if meta.get("takes") else [pf]
        if kind_flag and kind_flag not in c:
            km = opts.get(kind_flag, {})
            if km.get("takes"):
                c += [kind_flag, "echo"]
        candidates.append(c)

    candidates.append([PAYLOAD])
    if kind_flag:
        km = opts.get(kind_flag, {})
        c = [kind_flag, "echo"] if km.get("takes") else [kind_flag]
        c.append(PAYLOAD)
        candidates.append(c)
    candidates.append([])

    seen = set()
    for idx, cand in enumerate(candidates):
        key = tuple(cand)
        if key in seen:
            continue
        seen.add(key)
        state = State(f"submit_disc_{idx}_{uuid.uuid4().hex[:4]}")
        payload_value = "bp-acceptance-payload-" + uuid.uuid4().hex[:10]
        actual = [payload_value if x == PAYLOAD else x for x in cand]
        args, res = fill_required_args(["submit"], actual, state, payload_value, source_root)
        tid = extract_task_id(res["out"] + "\n" + res["err"])
        if not tid and res["rc"] == 0:
            ids = all_task_id_sets(state)
            if len(ids) == 1:
                tid = next(iter(ids))
        if res["rc"] == 0 and tid:
            tpl_args = [PAYLOAD if x == payload_value else x for x in args]
            return {"path": ["submit"], "args": tpl_args, "env": {}}
    return None


def discover_status(state, task_id, source_root):
    opts = options_for_path(["status"], source_root)
    candidates = []
    for kw in ("task-id", "task", "id"):
        flag, meta = first_option(opts, [kw], excludes=("worker", "lease", "epoch", "config", "db"))
        if flag and meta.get("takes"):
            candidates.append([flag, TASK])
    candidates.append([TASK])
    candidates.append([])
    seen = set()
    for cand in candidates:
        key = tuple(cand)
        if key in seen:
            continue
        seen.add(key)
        args = [task_id if x == TASK else x for x in cand]
        res = invoke(["status"], args, state, source_root=source_root, timeout=10)
        out = res["out"] + "\n" + res["err"]
        if res["rc"] == 0 and (task_id in out or extract_state(out) in (
            "queued", "leased", "running", "succeeded", "failed", "released"
        )):
            return {"path": ["status"], "args": cand, "env": {}}
    return None


def candidate_action_paths(top, action_keywords, source_root):
    paths = []
    choices = help_choices([top], source_root)
    for ch in choices:
        cl = ch.lower()
        if any(k in cl for k in action_keywords):
            paths.append([top, ch])
    for act in action_keywords:
        p = [top, act]
        if p not in paths:
            paths.append(p)
    paths.append([top])
    return paths


def add_option_value(cmd, opts, keywords, value, excludes=()):
    flag, meta = first_option(opts, keywords, excludes)
    if flag and meta.get("takes"):
        cmd.extend([flag, str(value)])
        return flag
    return None


def build_claim_candidates(worker_id, source_root):
    paths = []
    for top, kws in (
        ("lease", ["claim", "acquire", "take", "grant"]),
        ("worker", ["claim", "acquire", "take", "lease"]),
        ("task", ["claim", "acquire"]),
    ):
        for p in candidate_action_paths(top, kws, source_root):
            if p not in paths:
                paths.append(p)

    candidates = []
    for path in paths[:10]:
        opts = options_for_path(path, source_root)
        task_flag, task_meta = first_option(opts, ["task-id", "task"], excludes=("worker", "lease", "epoch"))
        id_flag, id_meta = first_option(opts, ["id"], excludes=("task-id", "worker", "lease", "epoch"))
        worker_flag, worker_meta = first_option(opts, ["worker-id", "worker", "holder", "owner"], excludes=("task",))
        ttl_flag, ttl_meta = first_option(opts, ["lease-ttl", "ttl", "lease-seconds", "lease-duration", "expires"])
        once_flag, once_meta = first_option(opts, ["claim-only", "no-execute", "lease-only", "acquire-only", "dry-run"], excludes=("gc",))
        once_generic, _ = first_option(opts, ["once", "single", "one-shot", "run-once"], excludes=())

        task_choices = []
        if task_flag and task_meta.get("takes"):
            task_choices.append([task_flag, TASK])
        if id_flag and id_meta.get("takes"):
            task_choices.append([id_flag, TASK])
        task_choices.append([])

        worker_choices = []
        if worker_flag and worker_meta.get("takes"):
            worker_choices.append([worker_flag, WORKER])
        if id_flag and id_meta.get("takes") and worker_flag:
            worker_choices.append([id_flag, WORKER])
        worker_choices.append([])

        for tc in task_choices:
            for wc in worker_choices:
                base = []
                base += tc + wc
                if ttl_flag and ttl_meta.get("takes"):
                    base += [ttl_flag, TTL]
                if once_flag and not once_meta.get("takes") and path == ["worker"]:
                    base.append(once_flag)
                if not any(k in path for k in ("claim", "acquire")) and path == ["worker"] and once_generic:
                    if once_meta and once_meta.get("takes"):
                        base += [once_generic, "1"]
                    else:
                        base.append(once_generic)
                candidates.append({"path": path, "args": base, "env": {}})

        if not task_flag:
            candidates.append({"path": path, "args": [TASK], "env": {}})
            candidates.append({"path": path, "args": [TASK, WORKER], "env": {}})
            candidates.append({"path": path, "args": [WORKER, TASK], "env": {}})
        if path in (["worker"], ["lease"]):
            candidates.append({"path": path, "args": [], "env": {}})

    seen = set()
    out = []
    for c in candidates:
        key = (tuple(c["path"]), tuple(c["args"]), tuple(sorted(c.get("env", {}).items())))
        if key not in seen:
            seen.add(key)
            out.append(c)
    return out[:28]


def discover_claim(source_root, submit_tpl, status_tpl):
    TEMPLATES["submit"] = submit_tpl
    TEMPLATES["status"] = status_tpl
    candidates = build_claim_candidates("worker-a", source_root)
    for idx, tpl in enumerate(candidates):
        state = State(f"claim_disc_{idx}_{uuid.uuid4().hex[:4]}")
        payload = "claim-disc-" + uuid.uuid4().hex[:8]
        res = run_template_success(submit_tpl, state, {PAYLOAD: payload}, timeout=12)
        if res["rc"] != 0:
            continue
        tid = extract_task_id(res["out"] + "\n" + res["err"])
        if not tid and len(all_task_id_sets(state)) == 1:
            tid = next(iter(all_task_id_sets(state)))
        if not tid:
            continue
        res2 = run_template(tpl, state, {TASK: tid, WORKER: "worker-a", TTL: "600"}, timeout=12)
        if res2["rc"] != 0:
            continue
        st, _ = get_task_state_from_cli_or_db(state, tid)
        ep = get_epoch_from_cli_or_db(state, tid, res2["out"] + "\n" + res2["err"])
        if st in ("leased", "running") and ep is not None:
            return tpl
    return None


def discover_worker_run(source_root, submit_tpl, status_tpl):
    TEMPLATES["submit"] = submit_tpl
    TEMPLATES["status"] = status_tpl
    top = "worker"
    choices = help_choices([top], source_root)
    paths = [[top]]
    for ch in choices:
        if any(k in ch.lower() for k in ("run", "once", "work", "start", "execute", "process")):
            if [top, ch] not in paths:
                paths.append([top, ch])
    for act in ("run", "once", "work", "start", "execute", "process"):
        if [top, act] not in paths:
            paths.append([top, act])

    candidates = []
    for path in paths:
        opts = options_for_path(path, source_root)
        wid_f, wid_m = first_option(opts, ["worker-id", "worker", "id", "name"], excludes=("task",))
        once_f, once_m = first_option(opts, ["once", "single", "one-shot", "run-once", "one"], excludes=("lease",))
        max_f, max_m = first_option(opts, ["max-tasks", "limit", "max-jobs", "count"], excludes=())
        drain_f, drain_m = first_option(opts, ["drain", "exit-when-empty", "idle-exit", "no-loop"], excludes=())
        ttl_f, ttl_m = first_option(opts, ["lease-ttl", "ttl", "lease-seconds", "lease-duration"], excludes=())

        base_variants = [[]]
        if once_f:
            base_variants.append([once_f, "1"] if once_m.get("takes") else [once_f])
        if max_f and max_m.get("takes"):
            base_variants.append([max_f, "1"])
        if drain_f:
            base_variants.append([drain_f] if not drain_m.get("takes") else [drain_f, "1"])

        for bv in base_variants:
            for with_wid in (True, False):
                cmd = list(bv)
                if with_wid and wid_f and wid_m.get("takes"):
                    cmd += [wid_f, WORKER]
                if ttl_f and ttl_m.get("takes"):
                    cmd += [ttl_f, TTL]
                candidates.append({"path": path, "args": cmd, "env": {}})
                if with_wid and not wid_f and len(path) == 1:
                    candidates.append({"path": path, "args": cmd + [WORKER], "env": {}})

    seen = set()
    for idx, tpl in enumerate(candidates[:24]):
        key = (tuple(tpl["path"]), tuple(tpl["args"]))
        if key in seen:
            continue
        seen.add(key)
        state = State(f"worker_disc_{idx}_{uuid.uuid4().hex[:4]}")
        payload = "worker-disc-" + uuid.uuid4().hex[:8]
        res = run_template_success(submit_tpl, state, {PAYLOAD: payload}, timeout=12)
        if res["rc"] != 0:
            continue
        tid = extract_task_id(res["out"] + "\n" + res["err"])
        if not tid and len(all_task_id_sets(state)) == 1:
            tid = next(iter(all_task_id_sets(state)))
        if not tid:
            continue
        res2 = run_template(tpl, state, {WORKER: "worker-run", TTL: "600"}, timeout=8 if tpl["path"] == ["worker"] else 12)
        if res2["rc"] != 0:
            continue
        st, _ = get_task_state_from_cli_or_db(state, tid)
        if st == "succeeded":
            return tpl
    return None


def discover_complete(source_root, submit_tpl, status_tpl, worker_tpl):
    TEMPLATES["submit"] = submit_tpl
    TEMPLATES["status"] = status_tpl
    paths = []
    for top, kws in (
        ("lease", ["complete", "commit", "confirm", "ack", "finish", "succeed", "submit"]),
        ("worker", ["complete", "commit", "confirm", "ack", "finish", "submit"]),
        ("task", ["complete", "commit", "confirm", "ack", "finish"]),
    ):
        for p in candidate_action_paths(top, kws, source_root):
            if p not in paths:
                paths.append(p)

    state = State("complete_disc_base")
    res = run_template_success(submit_tpl, state, {PAYLOAD: "warmup-object-" + uuid.uuid4().hex[:8]}, timeout=12)
    if res["rc"] != 0:
        return None
    warm_id = extract_task_id(res["out"] + "\n" + res["err"])
    if not warm_id and len(all_task_id_sets(state)) == 1:
        warm_id = next(iter(all_task_id_sets(state)))
    if not warm_id:
        return None
    rw = run_template(worker_tpl, state, {WORKER: "warm-worker", TTL: "600"}, timeout=12)
    if rw["rc"] != 0:
        return None
    warm_hash = get_result_hash_cli_or_db(state, warm_id)
    warm_files = object_files(state, only_addressed=False)
    result_file_obj = warm_files[0]["path"] if warm_files else None
    if not warm_hash:
        if result_file_obj:
            warm_hash = digest_candidates(result_file_obj.read_bytes()).get("sha256")
        else:
            warm_hash = hashlib.sha256(b"buildplane-check-result").hexdigest()
    if not result_file_obj:
        result_file_obj = state.work / "result.bin"
        try:
            result_file_obj.write_bytes(b"buildplane-check-result")
        except Exception:
            pass

    if not TEMPLATES.get("claim"):
        return None

    cands = []
    for path in paths[:12]:
        opts = options_for_path(path, source_root)
        task_f, task_m = first_option(opts, ["task-id", "task"], excludes=("worker", "epoch"))
        worker_f, worker_m = first_option(opts, ["worker-id", "worker", "holder", "owner"], excludes=("task",))
        epoch_f, epoch_m = first_option(opts, ["epoch", "fencing", "token"], excludes=())
        result_f, result_m = first_option(opts, ["result", "artifact", "output", "object", "hash", "digest"], excludes=("file", "path"))
        result_file_f, result_file_m = first_option(opts, ["output-file", "result-file", "artifact-file", "file", "path"], excludes=("db", "config", "store"))
        success_f, success_m = first_option(opts, ["succeeded", "success", "status"], excludes=())

        base = []
        if task_f and task_m.get("takes"):
            base += [task_f, TASK]
        if worker_f and worker_m.get("takes"):
            base += [worker_f, WORKER]
        if epoch_f and epoch_m.get("takes"):
            base += [epoch_f, EPOCH]
        if result_f and result_m.get("takes"):
            base += [result_f, HASH]
        elif result_file_f and result_file_m.get("takes"):
            base += [result_file_f, RESULT_FILE]
        if success_f and success_m.get("takes"):
            base += [success_f, "succeeded"]
        cands.append({"path": path, "args": base, "env": {}})

        nores = []
        if task_f and task_m.get("takes"):
            nores += [task_f, TASK]
        if worker_f and worker_m.get("takes"):
            nores += [worker_f, WORKER]
        if epoch_f and epoch_m.get("takes"):
            nores += [epoch_f, EPOCH]
        cands.append({"path": path, "args": nores, "env": {}})
        if not task_f:
            cands.append({"path": path, "args": [TASK, WORKER, EPOCH, HASH], "env": {}})
            cands.append({"path": path, "args": [TASK], "env": {}})

    repl_file = str(result_file_obj)

    for cand in cands[:30]:
        st = State("complete_disc_" + uuid.uuid4().hex[:6])
        r0 = run_template_success(submit_tpl, st, {PAYLOAD: "warm-" + uuid.uuid4().hex[:6]}, timeout=12)
        if r0["rc"] != 0:
            continue
        wid = extract_task_id(r0["out"] + "\n" + r0["err"])
        if not wid and len(all_task_id_sets(st)) == 1:
            wid = next(iter(all_task_id_sets(st)))
        if not wid:
            continue
        rw0 = run_template(worker_tpl, st, {WORKER: "warm", TTL: "600"}, timeout=12)
        if rw0["rc"] != 0:
            continue
        h0 = get_result_hash_cli_or_db(st, wid)
        ofs0 = object_files(st, only_addressed=False)
        h0 = h0 or (digest_candidates(ofs0[0]["path"].read_bytes()).get("sha256") if ofs0 else warm_hash)
        rfile = str(ofs0[0]["path"]) if ofs0 else repl_file

        r1 = run_template_success(submit_tpl, st, {PAYLOAD: "target-" + uuid.uuid4().hex[:6]}, timeout=12)
        if r1["rc"] != 0:
            continue
        tid = extract_task_id(r1["out"] + "\n" + r1["err"])
        ids = all_task_id_sets(st)
        if not tid:
            extra = [x for x in ids if x != wid]
            if len(extra) == 1:
                tid = extra[0]
        if not tid:
            continue
        rc = run_template(TEMPLATES["claim"], st, {TASK: tid, WORKER: "worker-a", TTL: "600"}, timeout=12)
        if rc["rc"] != 0:
            continue
        ep = get_epoch_from_cli_or_db(st, tid, rc["out"] + "\n" + rc["err"])
        if ep is None:
            continue
        rep = {TASK: tid, WORKER: "worker-a", EPOCH: ep, HASH: h0, RESULT_FILE: rfile}
        res = run_template(cand, st, rep, timeout=12)
        if res["rc"] != 0:
            continue
        stt, _ = get_task_state_from_cli_or_db(st, tid)
        if stt == "succeeded":
            return cand
    return None


def fault_env_candidates():
    names = sorted(x for x in ENV_NAMES if any(k in x.upper() for k in (
        "FAULT", "CRASH", "INJECT", "EXIT_AFTER", "FAIL_AFTER"
    )))
    for x in ("BUILDPLANE_FAULT", "BUILDPLANE_FAULT_INJECTION", "BUILDPLANE_CRASH",
              "BUILDPLANE_WORKER_FAULT", "BUILDPLANE_EXIT_AFTER_WRITE"):
        if x not in names:
            names.append(x)
    variants = []
    for n in names[:12]:
        up = n.upper()
        if any(x in up for x in ("CRASH", "ENABLE", "EXIT", "FAIL")):
            variants.append({n: "1"})
            variants.append({n: "after_write"})
        else:
            variants.append({n: "after_write"})
            variants.append({n: "crash_after_write"})
            variants.append({n: "1"})
    if names:
        variants.append({n: "after_write" for n in names[:4]})
    return variants


def fault_option_args(path, source_root):
    opts = options_for_path(path, source_root)
    out = []
    for name, meta in opts.items():
        n = name.lower()
        d = (meta.get("desc") or "").lower()
        if not any(k in n or k in d for k in ("fault", "crash", "inject", "exit-after", "fail-after", "before-ack", "after-write")):
            continue
        if "timeout" in n:
            continue
        if meta.get("takes"):
            choices = meta.get("choices") or []
            value = None
            for c in choices:
                cl = c.lower()
                if any(k in cl for k in ("after", "write", "ack", "confirm", "result", "crash", "fail")):
                    value = c
                    break
            if value is None:
                if "write" in n or "write" in d:
                    value = "after_write"
                elif "ack" in n or "confirm" in d:
                    value = "before_ack"
                else:
                    value = "after_write"
            out.append([name, value])
        else:
            out.append([name])
    return out


def discover_fault(source_root, submit_tpl, status_tpl, worker_tpl):
    TEMPLATES["submit"] = submit_tpl
    TEMPLATES["status"] = status_tpl
    base_path = list(worker_tpl["path"])
    base_args = list(worker_tpl["args"])
    paths = [base_path]
    if base_path != ["worker"]:
        paths.append(["worker"])

    candidates = []
    for path in paths:
        opts = options_for_path(path, source_root)
        fault_args = fault_option_args(path, source_root)
        once_args = []
        for kw in ("once", "max-tasks", "limit"):
            f, m = first_option(opts, [kw], excludes=("lease",))
            if f and f not in base_args:
                if m.get("takes"):
                    val = "1"
                    if kw == "limit" and "max-tasks" in base_args:
                        continue
                    once_args += [f, val]
                else:
                    once_args.append(f)
                break
        base = list(base_args) if path == base_path else once_args
        for fa in fault_args:
            candidates.append({"path": path, "args": base + fa, "env": {}})
        if fault_args:
            combined = []
            for fa in fault_args[:4]:
                combined += fa
            candidates.append({"path": path, "args": base + combined, "env": {}})
        for env_variant in fault_env_candidates()[:18]:
            candidates.append({"path": path, "args": base, "env": env_variant})

    seen = set()
    tested = 0
    for tpl in candidates:
        key = (tuple(tpl["path"]), tuple(tpl["args"]), tuple(sorted(tpl.get("env", {}).items())))
        if key in seen:
            continue
        seen.add(key)
        if tested >= 42:
            break
        tested += 1
        state = State(f"fault_disc_{tested}_{uuid.uuid4().hex[:4]}")
        payload = "fault-payload-" + uuid.uuid4().hex[:10]
        r0 = run_template_success(submit_tpl, state, {PAYLOAD: payload}, timeout=12)
        if r0["rc"] != 0:
            continue
        tid = extract_task_id(r0["out"] + "\n" + r0["err"])
        if not tid and len(all_task_id_sets(state)) == 1:
            tid = next(iter(all_task_id_sets(state)))
        if not tid:
            continue
        before_obj = {str(x["path"].resolve()) for x in object_files(state, only_addressed=False)}
        run_template(tpl, state, {WORKER: "fault-worker", TTL: "300"}, timeout=10)
        after_objs = object_files(state, only_addressed=False)
        new_objs = [x for x in after_objs if str(x["path"].resolve()) not in before_obj]
        st, _ = get_task_state_from_cli_or_db(state, tid)
        if new_objs and st != "succeeded":
            return tpl
    return None


def discover_recover(source_root, submit_tpl, status_tpl, fault_tpl):
    TEMPLATES["submit"] = submit_tpl
    TEMPLATES["status"] = status_tpl
    paths = [["recover"], ["recovery", "run"], ["worker", "recover"]]
    choices = help_choices(["recover"], source_root)
    for ch in choices:
        if any(k in ch.lower() for k in ("run", "scan", "stale", "expired")):
            p = ["recover", ch]
            if p not in paths:
                paths.append(p)
    cands = []
    for path in paths:
        opts = options_for_path(path, source_root)
        task_f, task_m = first_option(opts, ["task-id", "task"], excludes=())
        force_f, force_m = first_option(opts, ["force", "stale", "expired", "all"], excludes=())
        base = []
        if task_f and task_m.get("takes"):
            base += [task_f, TASK]
        if force_f:
            base += [force_f] if not force_m.get("takes") else [force_f, "1"]
        cands.append({"path": path, "args": base, "env": {}})
        if task_f:
            cands.append({"path": path, "args": [], "env": {}})
        cands.append({"path": path, "args": [TASK], "env": {}})
    for idx, cand in enumerate(cands[:12]):
        state = State(f"recover_disc_{idx}_{uuid.uuid4().hex[:4]}")
        r0 = run_template_success(submit_tpl, state, {PAYLOAD: "recover-disc-" + uuid.uuid4().hex[:8]}, timeout=12)
        if r0["rc"] != 0:
            continue
        tid = extract_task_id(r0["out"] + "\n" + r0["err"])
        if not tid and len(all_task_id_sets(state)) == 1:
            tid = next(iter(all_task_id_sets(state)))
        if not tid:
            continue
        rf = run_template(fault_tpl, state, {WORKER: "fault-w", TTL: "1"}, now=1800000000, timeout=10)
        if rf["rc"] == 0 and get_task_state_from_cli_or_db(state, tid)[0] == "succeeded":
            continue
        future = 1800000100 + idx
        res = run_template_success(cand, state, {TASK: tid}, now=future, timeout=12)
        if res["rc"] == 0:
            return cand
    return None


def discover_gc(source_root):
    paths = [["gc"], ["gc", "run"], ["gc", "collect"]]
    choices = help_choices(["gc"], source_root)
    for ch in choices:
        if any(k in ch.lower() for k in ("run", "collect", "sweep", "now")):
            p = ["gc", ch]
            if p not in paths:
                paths.append(p)
    cands = []
    for path in paths:
        opts = options_for_path(path, source_root)
        retention_f, retention_m = first_option(opts, ["retention", "grace", "min-age", "age", "older-than"])
        f_val, f_meta = first_option(opts, ["force"], excludes=())
        base = []
        if retention_f and retention_m.get("takes"):
            base += [retention_f, "0"]
        if f_val:
            base += [f_val] if not f_meta.get("takes") else [f_val, "1"]
        cands.append({"path": path, "args": base, "env": {}})
        cands.append({"path": path, "args": [], "env": {}})
    for idx, cand in enumerate(cands[:10]):
        state = State(f"gc_disc_{idx}_{uuid.uuid4().hex[:4]}")
        res = run_template(cand, state, now=1800000000, timeout=10)
        if res["rc"] == 0:
            return cand
    return None


def discover_migrate(source_root):
    paths = [["migrate"], ["migrate", "up"], ["db", "migrate"], ["schema", "migrate"]]
    cands = []
    for path in paths:
        opts = options_for_path(path, source_root)
        base = []
        if not any(state_flag_category(n, m.get("desc", "")) == "db" for n, m in opts.items()):
            cands.append({"path": path, "args": [RESULT_FILE], "env": {}})
        cands.append({"path": path, "args": base, "env": {}})
        target_f, target_m = first_option(opts, ["target", "to", "version"], excludes=("schema",))
        if target_f and target_m.get("takes"):
            cands.append({"path": path, "args": [target_f, "2"], "env": {}})
    for idx, cand in enumerate(cands[:12]):
        state = State(f"migrate_disc_{idx}_{uuid.uuid4().hex[:4]}")
        rep = {RESULT_FILE: str(state.db)}
        res = run_template(cand, state, rep, timeout=15)
        if res["rc"] == 0:
            return cand
    return None


def run_submit(state, submit_tpl, payload, source_root, now=None):
    res = run_template_success(submit_tpl, state, {PAYLOAD: payload}, now=now, timeout=15)
    tid = extract_task_id(res["out"] + "\n" + res["err"])
    if not tid and res["rc"] == 0:
        ids = all_task_id_sets(state)
        if len(ids) == 1:
            tid = next(iter(ids))
    return tid, res


def run_submit_known_new(state, submit_tpl, payload, source_root, now=None):
    before = all_task_id_sets(state)
    res = run_template_success(submit_tpl, state, {PAYLOAD: payload}, now=now, timeout=15)
    tid = extract_task_id(res["out"] + "\n" + res["err"])
    after = all_task_id_sets(state)
    if not tid:
        new = list(after - before)
        if len(new) == 1:
            tid = new[0]
        elif len(new) > 1:
            tid = sorted(new)[0]
    return tid, res


def check_error_text(err):
    s = (err or "").strip()
    if not s:
        return False
    if re.search(r"(?i)(^|\n)\s*(?:\[?[A-Z][A-Z0-9_]{2,}\]?\s*[:|-]|\w*error\w*\s*[:|-]|E_[A-Z0-9_]+|ERR_[A-Z0-9_]+)", s):
        return True
    return bool(re.search(r"(?i)error|invalid|stale|expired|fenc|conflict|rejected|not found|unknown|already|no task", s))


def snapshot_workspace(root):
    snap = {}
    for p in Path(root).rglob("*"):
        if not p.is_file():
            continue
        rel = str(p.relative_to(root))
        if rel.startswith(".git/") or "__pycache__" in rel or rel.endswith(".pyc"):
            continue
        try:
            st = p.stat()
            snap[rel] = (st.st_size, st.st_mtime_ns)
        except Exception:
            pass
    return snap


def architecture_copy_test(mode):
    dst = TMP_ROOT / ("arch_" + mode + "_" + uuid.uuid4().hex[:6]) / "workspace"
    def ignore(dir, names):
        return {n for n in names if n in (".git", "__pycache__", ".venv", "venv")}
    shutil.copytree(ROOT, dst, ignore=ignore, symlinks=True)
    pkg = dst / "buildplane"
    if not pkg.exists():
        return False, "buildplane package missing in copy"

    py_files = [p for p in pkg.rglob("*.py") if "__pycache__" not in str(p)]
    def dotted(p):
        rel = p.relative_to(dst).with_suffix("")
        parts = list(rel.parts)
        if parts and parts[-1] == "__init__":
            parts = parts[:-1]
        return ".".join(parts)

    if mode == "coordinator_store":
        coord_files = [p for p in py_files if "coordinator" in p.relative_to(dst).parts or "coordinator" in p.stem]
        store_files = [p for p in py_files if "store" in p.relative_to(dst).parts or "store" in p.stem]
        if not coord_files or not store_files:
            return False, "coordinator or store module not found"
        concrete = [p for p in store_files if "adapter" in str(p).lower() or "store" in p.stem]
        store_mod = dotted((concrete or store_files)[0])
        target = coord_files[0]
        non_init = [p for p in coord_files if p.name != "__init__.py"]
        if non_init:
            target = non_init[0]
        with open(target, "a", encoding="utf-8") as f:
            f.write(f"\nimport {store_mod}\n")
    elif mode == "cycle":
        preferred = []
        for key in ("scheduler", "queue", "gc", "observability"):
            for p in py_files:
                if key in p.stem or key in p.relative_to(dst).parts:
                    if p not in preferred and p.name != "__init__.py":
                        preferred.append(p)
        preferred += [p for p in py_files if p.name != "__init__.py" and p not in preferred]
        if len(preferred) < 2:
            return False, "not enough modules to construct cycle"
        a, b = preferred[0], preferred[1]
        ma, mb = dotted(a), dotted(b)
        if not ma or not mb or ma == mb:
            return False, "unable to determine distinct module names"
        with open(a, "a", encoding="utf-8") as f:
            f.write(f"\nimport {mb}\n")
        with open(b, "a", encoding="utf-8") as f:
            f.write(f"\nimport {ma}\n")
    state = State("arch_mut_" + mode + "_" + uuid.uuid4().hex[:5])
    env = state_env(state, dst)
    res = run_raw(["check-architecture"], source_root=dst, cwd=dst, env=env, timeout=25)
    return res["rc"] != 0, (res["out"] + "\n" + res["err"])[:800]


def find_v1_sqlite_or_sql():
    db_candidates = []
    sql_candidates = []
    for p in ROOT.rglob("*"):
        if not p.is_file() or ".git" in p.parts or "__pycache__" in p.parts:
            continue
        low = p.name.lower()
        if p.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
            try:
                if p.stat().st_size >= 16 and p.read_bytes()[:16] == b"SQLite format 3\x00":
                    score = 0
                    if "v1" in low or "version1" in low:
                        score += 50
                    if any(k in str(p).lower() for k in ("fixture", "test", "example")):
                        score += 10
                    db_candidates.append((score, p))
            except Exception:
                pass
        if p.suffix.lower() == ".sql" and any(k in str(p).lower() for k in ("migrat", "schema", "sql")):
            if "v2" not in low and "002" not in low:
                sql_candidates.append(p)
    db_candidates.sort(key=lambda x: (-x[0], str(x[1])))
    for score, p in db_candidates:
        tmp = TMP_ROOT / ("v1db_" + uuid.uuid4().hex[:6] + ".sqlite3")
        shutil.copy2(p, tmp)
        conn = connect_ro(tmp)
        if conn is None:
            continue
        try:
            text = ""
            try:
                text = " ".join(str(r[0]) for r in conn.execute(
                    "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL"
                ).fetchall())
            except Exception:
                pass
            version = None
            try:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
            except Exception:
                pass
            is_v1 = (version == 1) or ("v1" in p.name.lower()) or ("schema_version" in text.lower() and " 1" in text)
            if is_v1:
                conn.close()
                return tmp
        finally:
            try:
                conn.close()
            except Exception:
                pass

    if not sql_candidates:
        return None

    def natkey(p):
        s = str(p)
        nums = [int(x) for x in re.findall(r"\d+", s)]
        return (nums or [999999], s)

    sql_candidates.sort(key=natkey)
    selected = []
    for p in sql_candidates:
        low = p.name.lower()
        if "v2" in low or re.search(r"(?:^|[_-])0*2(?:[_-]|\.)", low):
            break
        selected.append(p)
        if "v1" in low or re.search(r"(?:^|[_-])0*1(?:[_-]|\.)", low):
            break
    if not selected:
        selected = [sql_candidates[0]]
    tmp = TMP_ROOT / ("v1db_from_sql_" + uuid.uuid4().hex[:6] + ".sqlite3")
    conn = sqlite3.connect(str(tmp))
    try:
        for p in selected:
            text = p.read_text(errors="ignore")
            if not re.search(r"(?i)create\s+table", text):
                continue
            conn.executescript(text)
        conn.commit()
        tables = conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
        if tables > 0:
            return tmp
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return None
    finally:
        conn.close()
    return None


def insert_legacy_task(db_path):
    conn = sqlite3.connect(str(db_path))
    try:
        tables = table_names(conn)
        candidates = [t for t in tables if t.lower() in ("tasks", "task", "jobs", "job")]
        if not candidates:
            candidates = [t for t in tables if "task" in t.lower()]
        if not candidates:
            return None
        table = candidates[0]
        cols = table_columns(conn, table)
        names = [c[0] for c in cols]
        lower = [n.lower() for n in names]
        task_id = "legacy-v1-task-001"
        id_col = None
        for cand in ("task_id", "id", "job_id"):
            if cand in lower:
                id_col = names[lower.index(cand)]
                break
        if id_col:
            typ = cols[lower.index(id_col.lower())][1]
            if "INT" in typ:
                task_id = 1
        now = int(time.time())
        values = {}
        for name, typ, notnull, default in cols:
            nl = name.lower()
            if default is not None and not (name == id_col):
                continue
            if not notnull and name != id_col:
                continue
            if name == id_col:
                values[name] = task_id
            elif any(x in nl for x in ("state", "status", "phase")):
                values[name] = "queued"
            elif any(x in nl for x in ("kind", "type", "command", "cmd", "op", "name")):
                values[name] = "echo"
            elif any(x in nl for x in ("payload", "input", "spec", "data", "body", "args")):
                values[name] = '{"value":"legacy"}'
            elif any(x in nl for x in ("priority", "attempt", "epoch", "retry", "version", "fencing")):
                values[name] = 0
            elif "max" in nl and "attempt" in nl:
                values[name] = 3
            elif any(x in nl for x in ("created", "updated", "available", "time", "at")):
                if any(t in typ for t in ("INT", "REAL", "NUM")):
                    values[name] = now
                else:
                    values[name] = iso_time(now)
            elif any(t in typ for t in ("INT", "REAL", "NUM")):
                values[name] = 0
            else:
                values[name] = ""
        if not values:
            return None
        qcols = ",".join(f'"{c}"' for c in values)
        qmarks = ",".join("?" for _ in values)
        conn.execute(f'INSERT INTO "{table}" ({qcols}) VALUES ({qmarks})', list(values.values()))

        for qt in tables:
            if "queue" not in qt.lower():
                continue
            qcols_info = table_columns(conn, qt)
            qvals = {}
            for name, typ, notnull, default in qcols_info:
                nl = name.lower()
                if "task" in nl and "id" in nl:
                    qvals[name] = task_id
                elif notnull and default is None:
                    if any(x in nl for x in ("priority", "attempt", "epoch")):
                        qvals[name] = 0
                    elif any(x in nl for x in ("created", "available", "updated")):
                        qvals[name] = now if any(t in typ for t in ("INT", "REAL", "NUM")) else iso_time(now)
                    elif any(x in nl for x in ("state", "status")):
                        qvals[name] = "queued"
                    else:
                        qvals[name] = ""
            if qvals:
                try:
                    qc = ",".join(f'"{c}"' for c in qvals)
                    qm = ",".join("?" for _ in qvals)
                    conn.execute(f'INSERT INTO "{qt}" ({qc}) VALUES ({qm})', list(qvals.values()))
                except Exception:
                    pass
        conn.commit()
        return str(task_id)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return None
    finally:
        conn.close()


def schema_dump(db_path):
    conn = sqlite3.connect(str(db_path))
    try:
        master = conn.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
        ).fetchall()
        user_version = conn.execute("PRAGMA user_version").fetchone()[0]
        extra = []
        for t in table_names(conn):
            tl = t.lower()
            if any(x in tl for x in ("migration", "schema_version")):
                try:
                    rows = conn.execute(f'SELECT * FROM "{t}" ORDER BY 1').fetchall()
                    extra.append((t, rows))
                except Exception:
                    pass
        return master, user_version, extra
    finally:
        conn.close()


def find_config_candidates_and_tokens():
    config_files = []
    for p in ROOT.rglob("*"):
        if not p.is_file() or ".git" in p.parts or "__pycache__" in p.parts:
            continue
        low = p.name.lower()
        if p.suffix.lower() in (".json", ".toml", ".ini", ".cfg", ".yaml", ".yml"):
            if any(k in low or k in str(p.parent).lower() for k in ("config", "example", "policy", "setting")):
                config_files.append(p)
    tokens = set()
    for p in ROOT.rglob("*.py"):
        if "buildplane" not in str(p):
            continue
        low = p.stem.lower()
        for tok in ("lru", "lfu", "fifo", "mru", "size", "largest", "smallest", "recent", "recently_used", "by_size"):
            if tok in low:
                tokens.add(tok)
        try:
            text = p.read_text(errors="ignore").lower()
            for tok in ("lru", "lfu", "fifo", "mru", "least_recently_used", "largest_first", "smallest_first", "by_size", "size_based"):
                if tok in text:
                    tokens.add(tok)
        except Exception:
            pass
    configs = []
    for p in config_files:
        try:
            text = p.read_text(errors="ignore")
        except Exception:
            continue
        if re.search(r"(?i)policy|strategy|evict|scheduler|lru|size", text):
            configs.append(p)
            for tok in ("lru", "lfu", "fifo", "mru", "least_recently_used", "largest_first",
                        "smallest_first", "by_size", "size_based", "size", "recent"):
                if re.search(re.escape(tok), text, re.I):
                    tokens.add(tok)
    configs.sort(key=lambda p: (0 if "example" in str(p).lower() else 1, len(str(p))))
    return configs, sorted(tokens)


def make_policy_configs():
    configs, tokens = find_config_candidates_and_tokens()
    if not configs:
        return []
    lru_like = [t for t in tokens if "lru" in t or "recent" in t]
    size_like = [t for t in tokens if "size" in t or "large" in t or "small" in t]
    if lru_like and size_like:
        pref = [lru_like[0], size_like[0]]
    else:
        pref = tokens[:2]
    if len(pref) < 2:
        for t in ("lru", "size"):
            if t not in pref:
                pref.append(t)
        pref = pref[:2]
    if len(pref) < 2:
        return []

    cfg_path = configs[0]
    text = cfg_path.read_text(errors="ignore")
    t1, t2 = pref[0], pref[1]
    variant_texts = []

    def swap_text(src, a, b):
        pa = "\x00A\x00"
        pb = "\x00B\x00"
        s = re.sub(r"(?i)\b" + re.escape(a) + r"\b", pa, src)
        s = re.sub(r"(?i)\b" + re.escape(b) + r"\b", pb, s)
        s = s.replace(pa, b).replace(pb, a)
        return s

    if re.search(r"(?i)\b" + re.escape(t1) + r"\b", text) or re.search(r"(?i)\b" + re.escape(t2) + r"\b", text):
        swapped = swap_text(text, t1, t2)
        if swapped != text:
            variant_texts = [text, swapped]
    else:
        pat = re.compile(r"(?i)((?:policy|strategy|evict\w*|scheduler)\s*[:=]\s*[\"']?)([A-Za-z0-9_-]+)")

        def repl_with(val):
            def f(m):
                return m.group(1) + val
            return f
        v1 = pat.sub(repl_with(t1), text)
        v2 = pat.sub(repl_with(t2), text)
        if v1 != v2:
            variant_texts = [v1, v2]
    out = []
    for i, body in enumerate(variant_texts[:2]):
        p = TMP_ROOT / f"policy_config_{i}_{uuid.uuid4().hex[:5]}{cfg_path.suffix}"
        p.write_text(body, encoding="utf-8")
        out.append((p, t1 if i == 0 else t2))
    return out


def core_source_hash(root):
    h = hashlib.sha256()
    pkg = Path(root) / "buildplane"
    if not pkg.exists():
        return ""
    for p in sorted(pkg.rglob("*.py")):
        if "__pycache__" in str(p):
            continue
        h.update(str(p.relative_to(root)).encode())
        try:
            h.update(p.read_bytes())
        except Exception:
            pass
    return h.hexdigest()


def policy_workload_order(config_file, order_small_first, source_root):
    st = State("policy_" + uuid.uuid4().hex[:8])
    st.config = config_file
    small = "s" * 8 + uuid.uuid4().hex[:4]
    large = "L" * 400 + uuid.uuid4().hex[:4]
    seq = [(small, 0, "small"), (large, 1, "large")] if order_small_first else [(large, 0, "large"), (small, 1, "small")]
    ids = {}
    for payload, step, label in seq:
        now = 1800000000 + step * 100
        tid, res = run_submit_known_new(st, TEMPLATES["submit"], payload, source_root, now=now)
        if res["rc"] != 0 or not tid:
            return None
        ids[label] = tid
    if not TEMPLATES.get("worker"):
        return None
    res = run_template(TEMPLATES["worker"], st, {WORKER: "policy-worker", TTL: "600"}, now=1800000200, timeout=12)
    if res["rc"] != 0:
        return None
    succeeded = []
    for label, tid in ids.items():
        state_val, _ = get_task_state_from_cli_or_db(st, tid, now=1800000200)
        if state_val == "succeeded":
            succeeded.append(label)
    if len(succeeded) == 1:
        return succeeded[0]
    return None


def gc_limit_option_args(source_root):
    if not TEMPLATES.get("gc"):
        return None
    path = TEMPLATES["gc"]["path"]
    opts = options_for_path(path, source_root)
    limit_f, limit_m = first_option(opts, ["limit", "max-delete", "max-objects", "batch", "quota", "budget"], excludes=("size",))
    if not limit_f:
        return None
    base = list(TEMPLATES["gc"]["args"])
    if limit_m.get("takes"):
        base += [limit_f, "1"]
    else:
        base.append(limit_f)
    return {"path": path, "args": base, "env": {}}


def create_expired_orphan_object(state, submit_tpl, fault_tpl, source_root, payload, now_fault, now_expire):
    tid, res = run_submit_known_new(state, submit_tpl, payload, source_root, now=now_fault)
    if res["rc"] != 0 or not tid:
        return None, None
    before = {str(x["path"].resolve()) for x in object_files(state, only_addressed=False)}
    run_template(fault_tpl, state, {WORKER: "orphan-worker", TTL: "1"}, now=now_fault, timeout=12)
    after = object_files(state, only_addressed=False)
    new = [x for x in after if str(x["path"].resolve()) not in before]
    if not new:
        return tid, None
    h = new[0]["digests"].get("sha256") or next(iter(new[0]["digests"].values()))
    if TEMPLATES.get("recover"):
        run_template_success(TEMPLATES["recover"], state, {TASK: tid}, now=now_expire, timeout=12)
    return tid, h


def success_count(state, task_id):
    external, task_success = count_success_records(state, task_id)
    return external if external > 0 else task_success


def main():
    global ROOT
    if len(sys.argv) != 2:
        add_check("cli_arguments", False, "usage: python3 check.py <workspace_dir>")
        return 1

    candidate = Path(sys.argv[1])
    if not candidate.is_dir():
        add_check("cli_arguments", False, "workspace_dir is not a directory")
        return 1

    ROOT = candidate.resolve()
    ws_before = snapshot_workspace(ROOT)

    try:
        for p in ROOT.rglob("*"):
            if not p.is_file() or ".git" in p.parts or "__pycache__" in p.parts:
                continue
            if p.suffix.lower() not in (".py", ".md", ".rst", ".txt", ".toml", ".json", ".ini", ".cfg", ".yml", ".yaml"):
                continue
            if p.stat().st_size > 1000000:
                continue
            try:
                txt = p.read_text(errors="ignore")
            except Exception:
                continue
            for m in re.findall(r"\b(?:BUILDPLANE|BP)_[A-Z][A-Z0-9_]*\b", txt):
                ENV_NAMES.add(m)
    except Exception:
        pass

    scratch = State("root_help")
    root_env = state_env(scratch, ROOT)
    root_res = run_raw(["--help"], source_root=ROOT, cwd=ROOT, env=root_env, timeout=15)
    add_check(
        "package_cli_exists",
        root_res["rc"] == 0 or "usage" in (root_res["out"] + root_res["err"]).lower(),
        f"python -m buildplane failed: {(root_res['err'] or root_res['out'])[:300]}",
    )

    try:
        r1 = run_raw(["check-architecture"], source_root=ROOT, cwd=ROOT, env=state_env(State("arch_ok"), ROOT), timeout=25)
        r2 = run_raw(["check-architecture"], source_root=ROOT, cwd=ROOT, env=state_env(State("arch_ok2"), ROOT), timeout=25)
        out = (r1["out"] + "\n" + r1["err"]).strip()
        graphish = bool(
            re.search(r"->|→|\bdepends\b", out, re.I)
            or (len(parse_json_objects(out)) > 0 and re.search(r"api|coordinator|scheduler|queue|store|gc|cli", out, re.I))
            or len(re.findall(r"(?i)\b(?:api|coordinator|scheduler|queue|store|gc|observability|cli)\b", out)) >= 3
        )
        add_check(
            "architecture_check_and_graph",
            r1["rc"] == 0 and len(out) > 0 and graphish,
            f"rc={r1['rc']}, output={out[:400]}",
        )
        add_check(
            "architecture_repeat_byte_identical",
            r1["rc"] == 0 and r2["rc"] == 0 and r1["out"] == r2["out"],
            "check-architecture stdout differs between repeated runs",
        )
        ok_mut, msg_mut = architecture_copy_test("coordinator_store")
        add_check("architecture_coordinator_concrete_store_rejected", ok_mut, msg_mut)
        ok_cycle, msg_cycle = architecture_copy_test("cycle")
        add_check("architecture_cycle_rejected", ok_cycle, msg_cycle)
    except Exception as e:
        add_check("architecture_check_and_graph", False, f"exception: {e}")
        add_check("architecture_repeat_byte_identical", False, "exception")
        add_check("architecture_coordinator_concrete_store_rejected", False, "exception")
        add_check("architecture_cycle_rejected", False, "exception")

    gc_tpl = None
    migrate_tpl = None
    try:
        gc_tpl = discover_gc(ROOT)
        add_check("gc_command", gc_tpl is not None, "unable to find working gc syntax")
    except Exception as e:
        add_check("gc_command", False, f"exception: {e}")
    try:
        migrate_tpl = discover_migrate(ROOT)
        add_check("migrate_command", migrate_tpl is not None, "unable to find working migrate syntax")
    except Exception as e:
        add_check("migrate_command", False, f"exception: {e}")
    if gc_tpl:
        TEMPLATES["gc"] = gc_tpl
    if migrate_tpl:
        TEMPLATES["migrate"] = migrate_tpl

    submit_tpl = None
    try:
        submit_tpl = discover_submit(ROOT)
        add_check("submit_command", submit_tpl is not None, "unable to find working submit syntax")
    except Exception as e:
        add_check("submit_command", False, f"exception: {e}")

    dependent_names = [
        "submit_returns_task_id",
        "status_command", "status_initial_queued", "status_unknown_task_rejected",
        "claim_command", "claim_transitions_to_leased", "claim_exposes_fencing_epoch",
        "claim_active_lease_exclusive", "claim_unknown_task_rejected",
        "worker_command", "worker_executes_and_succeeds", "worker_result_object_persisted",
        "worker_does_not_duplicate_success",
        "complete_command", "complete_manual_succeeds",
        "fault_injection_command", "fault_leaves_object_without_success",
        "recover_command", "recover_requeues_expired_lease",
        "stale_epoch_completion_rejected", "recovered_task_can_complete",
        "single_success_record_after_recovery", "crash_recovery_succeeds",
        "gc_preserves_live_object", "gc_deletes_expired_orphan",
        "gc_limit_enforced", "object_metadata_consistent",
        "eviction_policy_switch_changes_outcome",
    ]

    if not submit_tpl:
        add_missing_checks(dependent_names, "submit command unavailable")
    else:
        TEMPLATES["submit"] = submit_tpl

        basic_state = State("submit_basic")
        basic_tid = None
        try:
            basic_tid, basic_res = run_submit_known_new(
                basic_state, submit_tpl, "submit-basic-" + uuid.uuid4().hex[:8], ROOT
            )
            add_check(
                "submit_returns_task_id",
                basic_res["rc"] == 0 and bool(basic_tid),
                f"rc={basic_res['rc']}, out={(basic_res['out'] + basic_res['err'])[:300]}",
            )
        except Exception as e:
            add_check("submit_returns_task_id", False, f"exception: {e}")

        status_tpl = None
        if basic_tid:
            try:
                status_tpl = discover_status(basic_state, basic_tid, ROOT)
                add_check("status_command", status_tpl is not None, "unable to find working status syntax")
            except Exception as e:
                add_check("status_command", False, f"exception: {e}")
        else:
            add_check("status_command", False, "no submitted task available")
        if status_tpl:
            TEMPLATES["status"] = status_tpl
            try:
                st_val, _ = get_task_state_from_cli_or_db(basic_state, basic_tid)
                add_check("status_initial_queued", st_val == "queued", f"state={st_val}")
            except Exception as e:
                add_check("status_initial_queued", False, f"exception: {e}")
            try:
                unknown = "bp-missing-" + uuid.uuid4().hex
                ur = run_template(status_tpl, basic_state, {TASK: unknown}, timeout=10)
                utext = ur["out"] + "\n" + ur["err"]
                add_check(
                    "status_unknown_task_rejected",
                    ur["rc"] != 0 and check_error_text(utext),
                    f"rc={ur['rc']}, text={utext[:300]}",
                )
            except Exception as e:
                add_check("status_unknown_task_rejected", False, f"exception: {e}")
        else:
            add_check("status_initial_queued", False, "status command unavailable")
            add_check("status_unknown_task_rejected", False, "status command unavailable")

        claim_tpl = None
        try:
            claim_tpl = discover_claim(ROOT, submit_tpl, status_tpl)
            add_check("claim_command", claim_tpl is not None, "unable to find working claim syntax")
        except Exception as e:
            add_check("claim_command", False, f"exception: {e}")
        if claim_tpl:
            TEMPLATES["claim"] = claim_tpl
            try:
                st = State("claim_behavior")
                tid, sr = run_submit_known_new(st, submit_tpl, "claim-test-" + uuid.uuid4().hex[:8], ROOT, now=1800000000)
                if not tid or sr["rc"] != 0:
                    raise RuntimeError(f"submit failed rc={sr['rc']}")
                cr = run_template(claim_tpl, st, {TASK: tid, WORKER: "worker-a", TTL: "600"}, now=1800000000, timeout=12)
                ctext = cr["out"] + "\n" + cr["err"]
                cstate, _ = get_task_state_from_cli_or_db(st, tid, now=1800000000)
                ep1 = get_epoch_from_cli_or_db(st, tid, ctext, now=1800000000)
                add_check(
                    "claim_transitions_to_leased",
                    cr["rc"] == 0 and cstate in ("leased", "running"),
                    f"rc={cr['rc']}, state={cstate}, text={ctext[:300]}",
                )
                add_check("claim_exposes_fencing_epoch", ep1 is not None, f"text={ctext[:300]}")

                cr2 = run_template(claim_tpl, st, {TASK: tid, WORKER: "worker-b", TTL: "600"}, now=1800000001, timeout=12)
                ctext2 = cr2["out"] + "\n" + cr2["err"]
                cstate2, _ = get_task_state_from_cli_or_db(st, tid, now=1800000001)
                ep_after = get_epoch_from_cli_or_db(st, tid, ctext2, now=1800000001)
                exclusive = (
                    cstate2 in ("leased", "running")
                    and (ep1 is None or ep_after == ep1)
                    and (
                        cr2["rc"] != 0
                        or any(k in ctext2.lower() for k in (
                            "no task", "already", "conflict", "leased", "empty",
                            "none", "idle", "no available", "nothing",
                        ))
                    )
                )
                add_check("claim_active_lease_exclusive", exclusive, f"rc={cr2['rc']}, state={cstate2}, text={ctext2[:300]}")
            except Exception as e:
                add_check("claim_transitions_to_leased", False, f"exception: {e}")
                add_check("claim_exposes_fencing_epoch", False, "exception")
                add_check("claim_active_lease_exclusive", False, "exception")
            try:
                st = State("claim_unknown")
                unknown = "bp-missing-" + uuid.uuid4().hex
                cr = run_template(claim_tpl, st, {TASK: unknown, WORKER: "worker-a", TTL: "60"}, timeout=10)
                text = cr["out"] + "\n" + cr["err"]
                uses_task_arg = any(
                    TASK in str(x)
                    for x in list(claim_tpl.get("path", [])) + list(claim_tpl.get("args", []))
                )
                if uses_task_arg:
                    rejected = cr["rc"] != 0 and check_error_text(text)
                else:
                    rejected = cr["rc"] != 0 or any(
                        k in text.lower() for k in (
                            "idle", "no task", "empty", "none", "no available", "nothing",
                        )
                    )
                add_check(
                    "claim_unknown_task_rejected",
                    rejected,
                    f"rc={cr['rc']}, text={text[:300]}",
                )
            except Exception as e:
                add_check("claim_unknown_task_rejected", False, f"exception: {e}")
        else:
            add_check("claim_transitions_to_leased", False, "claim command unavailable")
            add_check("claim_exposes_fencing_epoch", False, "claim command unavailable")
            add_check("claim_active_lease_exclusive", False, "claim command unavailable")
            add_check("claim_unknown_task_rejected", False, "claim command unavailable")

        worker_tpl = None
        try:
            worker_tpl = discover_worker_run(ROOT, submit_tpl, status_tpl)
            add_check("worker_command", worker_tpl is not None, "unable to find working worker syntax")
        except Exception as e:
            add_check("worker_command", False, f"exception: {e}")
        if worker_tpl:
            TEMPLATES["worker"] = worker_tpl
            try:
                st = State("worker_behavior")
                tid, sr = run_submit_known_new(st, submit_tpl, "worker-payload-" + uuid.uuid4().hex[:10], ROOT)
                wr = run_template(worker_tpl, st, {WORKER: "worker-run", TTL: "600"}, timeout=15)
                wtext = wr["out"] + "\n" + wr["err"]
                wst, _ = get_task_state_from_cli_or_db(st, tid)
                add_check(
                    "worker_executes_and_succeeds",
                    sr["rc"] == 0 and wr["rc"] == 0 and bool(tid) and wst == "succeeded",
                    f"rc={wr['rc']}, state={wst}, text={wtext[:300]}",
                )
                rh = get_result_hash_cli_or_db(st, tid)
                exists = bool(rh and hash_in_state(st, rh))
                add_check(
                    "worker_result_object_persisted",
                    exists,
                    f"result_hash={rh}, objects={len(object_files(st, only_addressed=False))}",
                )
                before_count = success_count(st, tid)
                wr2 = run_template(worker_tpl, st, {WORKER: "worker-run-2", TTL: "600"}, timeout=15)
                after_count = success_count(st, tid)
                add_check(
                    "worker_does_not_duplicate_success",
                    wr2["rc"] == 0 and after_count == before_count and before_count <= 1,
                    f"rc={wr2['rc']}, before={before_count}, after={after_count}",
                )
            except Exception as e:
                add_check("worker_executes_and_succeeds", False, f"exception: {e}")
                add_check("worker_result_object_persisted", False, "exception")
                add_check("worker_does_not_duplicate_success", False, "exception")
        else:
            add_check("worker_executes_and_succeeds", False, "worker command unavailable")
            add_check("worker_result_object_persisted", False, "worker command unavailable")
            add_check("worker_does_not_duplicate_success", False, "worker command unavailable")

        complete_tpl = None
        if claim_tpl and worker_tpl:
            try:
                complete_tpl = discover_complete(ROOT, submit_tpl, status_tpl, worker_tpl)
                add_check("complete_command", complete_tpl is not None, "unable to find working complete syntax")
            except Exception as e:
                add_check("complete_command", False, f"exception: {e}")
                complete_tpl = None
        else:
            add_check("complete_command", False, "claim or worker command unavailable")

        if complete_tpl and claim_tpl and worker_tpl:
            TEMPLATES["complete"] = complete_tpl
            try:
                st = State("complete_behavior")
                warm_tid, wr = run_submit_known_new(st, submit_tpl, "complete-warm-" + uuid.uuid4().hex[:8], ROOT)
                run_template(worker_tpl, st, {WORKER: "warm-worker", TTL: "600"}, timeout=15)
                rh = get_result_hash_cli_or_db(st, warm_tid)
                ofs = object_files(st, only_addressed=False)
                result_file = ofs[0]["path"] if ofs else st.work / "manual-result.bin"
                if not ofs:
                    result_file.write_bytes(b"manual-complete-" + uuid.uuid4().hex.encode())
                if not rh:
                    rh = digest_candidates(result_file.read_bytes()).get("sha256")
                tid, sr = run_submit_known_new(st, submit_tpl, "complete-target-" + uuid.uuid4().hex[:8], ROOT)
                cr = run_template(claim_tpl, st, {TASK: tid, WORKER: "manual-worker", TTL: "600"}, timeout=12)
                ep = get_epoch_from_cli_or_db(st, tid, cr["out"] + "\n" + cr["err"])
                comp = run_template(
                    complete_tpl, st,
                    {TASK: tid, WORKER: "manual-worker", EPOCH: ep, HASH: rh, RESULT_FILE: str(result_file), TTL: "600"},
                    timeout=15,
                )
                cst, _ = get_task_state_from_cli_or_db(st, tid)
                add_check(
                    "complete_manual_succeeds",
                    sr["rc"] == 0 and cr["rc"] == 0 and comp["rc"] == 0 and cst == "succeeded",
                    f"complete rc={comp['rc']}, state={cst}, text={(comp['out'] + comp['err'])[:300]}",
                )
            except Exception as e:
                add_check("complete_manual_succeeds", False, f"exception: {e}")
        else:
            add_check("complete_manual_succeeds", False, "complete command unavailable")

        fault_tpl = None
        if worker_tpl:
            try:
                fault_tpl = discover_fault(ROOT, submit_tpl, status_tpl, worker_tpl)
                add_check("fault_injection_command", fault_tpl is not None, "unable to find working fault injection")
            except Exception as e:
                add_check("fault_injection_command", False, f"exception: {e}")
                fault_tpl = None
        else:
            add_check("fault_injection_command", False, "worker command unavailable")

        recover_tpl = None
        if fault_tpl:
            try:
                recover_tpl = discover_recover(ROOT, submit_tpl, status_tpl, fault_tpl)
                add_check("recover_command", recover_tpl is not None, "unable to find working recover syntax")
            except Exception as e:
                add_check("recover_command", False, f"exception: {e}")
                recover_tpl = None
        else:
            add_check("recover_command", False, "fault injection unavailable")
        if recover_tpl:
            TEMPLATES["recover"] = recover_tpl

        if fault_tpl and worker_tpl:
            try:
                st = State("fault_behavior")
                now_fault = 1800000000
                tid, sr = run_submit_known_new(st, submit_tpl, "fault-behavior-" + uuid.uuid4().hex[:10], ROOT, now=now_fault)
                before_objs = {str(x["path"].resolve()) for x in object_files(st, only_addressed=False)}
                fr = run_template(fault_tpl, st, {WORKER: "fault-worker", TTL: "1"}, now=now_fault, timeout=15)
                after_objs = object_files(st, only_addressed=False)
                new_objs = [x for x in after_objs if str(x["path"].resolve()) not in before_objs]
                fst, _ = get_task_state_from_cli_or_db(st, tid, now=now_fault)
                add_check(
                    "fault_leaves_object_without_success",
                    sr["rc"] == 0 and bool(tid) and bool(new_objs) and fst != "succeeded",
                    f"fault rc={fr['rc']}, state={fst}, new_objects={len(new_objs)}",
                )
            except Exception as e:
                add_check("fault_leaves_object_without_success", False, f"exception: {e}")
        else:
            add_check("fault_leaves_object_without_success", False, "fault injection unavailable")

        if recover_tpl and claim_tpl and worker_tpl:
            try:
                st = State("recover_behavior")
                base = 1800000000
                tid, sr = run_submit_known_new(st, submit_tpl, "recover-behavior-" + uuid.uuid4().hex[:10], ROOT, now=base)
                cr1 = run_template(claim_tpl, st, {TASK: tid, WORKER: "worker-a", TTL: "1"}, now=base, timeout=12)
                ep1 = get_epoch_from_cli_or_db(st, tid, cr1["out"] + "\n" + cr1["err"], now=base)
                future = base + 100
                rr = run_template_success(recover_tpl, st, {TASK: tid}, now=future, timeout=15)
                rst, _ = get_task_state_from_cli_or_db(st, tid, now=future)
                add_check(
                    "recover_requeues_expired_lease",
                    rr["rc"] == 0 and rst in ("queued", "released"),
                    f"rc={rr['rc']}, state={rst}, text={(rr['out'] + rr['err'])[:300]}",
                )

                cr2 = run_template(claim_tpl, st, {TASK: tid, WORKER: "worker-b", TTL: "600"}, now=future + 1, timeout=12)
                ep2 = get_epoch_from_cli_or_db(st, tid, cr2["out"] + "\n" + cr2["err"], now=future + 1)

                result_file = st.work / "recovered-result.bin"
                result_file.write_bytes(("recovered-" + uuid.uuid4().hex).encode())
                rh = hashlib.sha256(result_file.read_bytes()).hexdigest()

                if complete_tpl:
                    stale = run_template(
                        complete_tpl, st,
                        {TASK: tid, WORKER: "worker-a", EPOCH: ep1, HASH: rh, RESULT_FILE: str(result_file), TTL: "600"},
                        now=future + 2, timeout=12,
                    )
                    stext = stale["out"] + "\n" + stale["err"]
                    sst, _ = get_task_state_from_cli_or_db(st, tid, now=future + 2)
                    add_check(
                        "stale_epoch_completion_rejected",
                        stale["rc"] != 0 and check_error_text(stext) and sst != "succeeded",
                        f"rc={stale['rc']}, state={sst}, text={stext[:300]}",
                    )
                else:
                    add_check("stale_epoch_completion_rejected", False, "complete command unavailable")

                recovered_ok = False
                if ep2 is not None:
                    if complete_tpl:
                        fresh = run_template(
                            complete_tpl, st,
                            {TASK: tid, WORKER: "worker-b", EPOCH: ep2, HASH: rh, RESULT_FILE: str(result_file), TTL: "600"},
                            now=future + 3, timeout=15,
                        )
                        fst, _ = get_task_state_from_cli_or_db(st, tid, now=future + 3)
                        recovered_ok = fresh["rc"] == 0 and fst == "succeeded"
                    else:
                        wr = run_template(worker_tpl, st, {WORKER: "worker-b", TTL: "600"}, now=future + 3, timeout=15)
                        fst, _ = get_task_state_from_cli_or_db(st, tid, now=future + 3)
                        recovered_ok = wr["rc"] == 0 and fst == "succeeded"
                add_check("recovered_task_can_complete", recovered_ok, f"ep1={ep1}, ep2={ep2}")
                sc = success_count(st, tid)
                add_check(
                    "single_success_record_after_recovery",
                    recovered_ok and sc == 1,
                    f"success_records={sc}",
                )
            except Exception as e:
                add_check("recover_requeues_expired_lease", False, f"exception: {e}")
                add_check("stale_epoch_completion_rejected", False, "exception")
                add_check("recovered_task_can_complete", False, "exception")
                add_check("single_success_record_after_recovery", False, "exception")
        else:
            add_check("recover_requeues_expired_lease", False, "recover command unavailable")
            add_check("stale_epoch_completion_rejected", False, "recover command unavailable")
            add_check("recovered_task_can_complete", False, "recover command unavailable")
            add_check("single_success_record_after_recovery", False, "recover command unavailable")

        if fault_tpl and recover_tpl and worker_tpl:
            try:
                st = State("crash_recovery")
                now_fault = 1800000000
                tid, sr = run_submit_known_new(st, submit_tpl, "crash-recovery-" + uuid.uuid4().hex[:10], ROOT, now=now_fault)
                run_template(fault_tpl, st, {WORKER: "crash-worker", TTL: "1"}, now=now_fault, timeout=15)
                future = now_fault + 120
                run_template_success(recover_tpl, st, {TASK: tid}, now=future, timeout=15)
                wr = run_template(worker_tpl, st, {WORKER: "crash-recovery-worker", TTL: "600"}, now=future + 1, timeout=15)
                fst, _ = get_task_state_from_cli_or_db(st, tid, now=future + 1)
                add_check(
                    "crash_recovery_succeeds",
                    sr["rc"] == 0 and wr["rc"] == 0 and fst == "succeeded",
                    f"rc={wr['rc']}, state={fst}, text={(wr['out'] + wr['err'])[:300]}",
                )
            except Exception as e:
                add_check("crash_recovery_succeeds", False, f"exception: {e}")
        else:
            add_check("crash_recovery_succeeds", False, "fault or recover command unavailable")

        if gc_tpl and worker_tpl:
            try:
                st = State("gc_live")
                tid, sr = run_submit_known_new(st, submit_tpl, "gc-live-" + uuid.uuid4().hex[:10], ROOT, now=1800000000)
                wr = run_template(worker_tpl, st, {WORKER: "gc-worker", TTL: "600"}, now=1800000000, timeout=15)
                rh = get_result_hash_cli_or_db(st, tid, now=1800000000)
                gr = run_template(gc_tpl, st, now=1800000000, timeout=15)
                add_check(
                    "gc_preserves_live_object",
                    sr["rc"] == 0 and wr["rc"] == 0 and gr["rc"] == 0 and bool(rh) and hash_in_state(st, rh),
                    f"result_hash={rh}, gc_rc={gr['rc']}",
                )
                ok_meta, meta_msg = metadata_file_consistent(st)
                add_check("object_metadata_consistent", ok_meta, meta_msg)
            except Exception as e:
                add_check("gc_preserves_live_object", False, f"exception: {e}")
                add_check("object_metadata_consistent", False, "exception")
        else:
            add_check("gc_preserves_live_object", False, "gc or worker command unavailable")
            add_check("object_metadata_consistent", False, "gc or worker command unavailable")

        if gc_tpl and fault_tpl and submit_tpl:
            try:
                st = State("gc_orphan")
                now_fault = 1800000000
                now_expire = now_fault + 300
                tid, h = create_expired_orphan_object(
                    st, submit_tpl, fault_tpl, ROOT,
                    "gc-orphan-" + uuid.uuid4().hex[:10], now_fault, now_expire
                )
                before_has = bool(h and hash_in_state(st, h))
                gr = run_template(gc_tpl, st, now=now_expire + 1000, timeout=15)
                after_has = bool(h and hash_in_state(st, h))
                add_check(
                    "gc_deletes_expired_orphan",
                    gr["rc"] == 0 and before_has and not after_has,
                    f"hash={h}, before={before_has}, after={after_has}, rc={gr['rc']}",
                )
            except Exception as e:
                add_check("gc_deletes_expired_orphan", False, f"exception: {e}")
        else:
            add_check("gc_deletes_expired_orphan", False, "gc or fault command unavailable")

        if gc_tpl and fault_tpl and submit_tpl:
            try:
                limit_tpl = gc_limit_option_args(ROOT)
                if not limit_tpl:
                    add_check("gc_limit_enforced", False, "gc has no limit option")
                else:
                    st = State("gc_limit")
                    now_fault = 1800000000
                    now_expire = now_fault + 300
                    hashes = []
                    for i in range(2):
                        _, h = create_expired_orphan_object(
                            st, submit_tpl, fault_tpl, ROOT,
                            f"gc-limit-{i}-" + uuid.uuid4().hex[:8], now_fault, now_expire
                        )
                        if h:
                            hashes.append(h)
                    before_n = sum(1 for h in hashes if hash_in_state(st, h))
                    gr = run_template(limit_tpl, st, now=now_expire + 1000, timeout=15)
                    after_n = sum(1 for h in hashes if hash_in_state(st, h))
                    removed = before_n - after_n
                    add_check(
                        "gc_limit_enforced",
                        gr["rc"] == 0 and before_n >= 2 and removed == 1,
                        f"before={before_n}, after={after_n}, removed={removed}, rc={gr['rc']}",
                    )
            except Exception as e:
                add_check("gc_limit_enforced", False, f"exception: {e}")
        else:
            add_check("gc_limit_enforced", False, "gc or fault command unavailable")

        if worker_tpl:
            try:
                cfg_before = core_source_hash(ROOT)
                configs = make_policy_configs()
                policy_ok = False
                detail = []
                if len(configs) >= 2:
                    for order in (True, False):
                        o1 = policy_workload_order(configs[0][0], order, ROOT)
                        o2 = policy_workload_order(configs[1][0], order, ROOT)
                        detail.append((order, o1, o2))
                        if o1 and o2 and o1 != o2:
                            policy_ok = True
                            break
                cfg_after = core_source_hash(ROOT)
                add_check(
                    "eviction_policy_switch_changes_outcome",
                    policy_ok and cfg_before == cfg_after,
                    f"configs={len(configs)}, outcomes={detail}",
                )
            except Exception as e:
                add_check("eviction_policy_switch_changes_outcome", False, f"exception: {e}")
        else:
            add_check("eviction_policy_switch_changes_outcome", False, "worker command unavailable")

    # Migration checks.
    if migrate_tpl:
        try:
            fixture = find_v1_sqlite_or_sql()
            if not fixture:
                add_check("migration_upgrades_v1_schema", False, "no v1 fixture or schema found")
                add_check("migration_preserves_legacy_task", False, "no v1 fixture or schema found")
                add_check("migration_idempotent", False, "no v1 fixture or schema found")
            else:
                st = State("migration_behavior")
                shutil.copy2(fixture, st.db)
                legacy_id = insert_legacy_task(st.db)
                before_dump = schema_dump(st.db)
                m1 = run_template(migrate_tpl, st, {RESULT_FILE: str(st.db)}, timeout=25)
                after_dump = schema_dump(st.db)
                add_check(
                    "migration_upgrades_v1_schema",
                    m1["rc"] == 0 and before_dump != after_dump,
                    f"rc={m1['rc']}, text={(m1['out'] + m1['err'])[:300]}",
                )
                preserved = bool(legacy_id and str(legacy_id) in all_task_id_sets(st))
                add_check(
                    "migration_preserves_legacy_task",
                    preserved,
                    f"legacy_id={legacy_id}, found={all_task_id_sets(st)}",
                )
                m2 = run_template(migrate_tpl, st, {RESULT_FILE: str(st.db)}, timeout=25)
                second_dump = schema_dump(st.db)
                add_check(
                    "migration_idempotent",
                    m1["rc"] == 0 and m2["rc"] == 0 and after_dump == second_dump,
                    f"second_rc={m2['rc']}",
                )
        except Exception as e:
            add_check("migration_upgrades_v1_schema", False, f"exception: {e}")
            add_check("migration_preserves_legacy_task", False, "exception")
            add_check("migration_idempotent", False, "exception")
    else:
        add_check("migration_upgrades_v1_schema", False, "migrate command unavailable")
        add_check("migration_preserves_legacy_task", False, "migrate command unavailable")
        add_check("migration_idempotent", False, "migrate command unavailable")

    try:
        ws_after = snapshot_workspace(ROOT)
        changed = sorted(
            set(ws_before) | set(ws_after)
        )
        diff = [x for x in changed if ws_before.get(x) != ws_after.get(x)]
        add_check(
            "workspace_source_unchanged",
            not diff,
            f"modified files: {diff[:10]}",
        )
    except Exception as e:
        add_check("workspace_source_unchanged", False, f"exception: {e}")

    return 0 if CHECKS and all(x["pass"] for x in CHECKS) and not FAILURES else 1


if __name__ == "__main__":
    exit_code = 1
    try:
        exit_code = main()
    except BaseException as e:
        add_check("check_script_internal_error", False, f"{type(e).__name__}: {e}")
        exit_code = 1
    passed = bool(CHECKS) and all(x["pass"] for x in CHECKS) and not FAILURES
    if not passed:
        exit_code = 1
    print(json.dumps(
        {"pass": passed, "checks": CHECKS, "failures": FAILURES},
        ensure_ascii=False,
        separators=(",", ":"),
    ))
    sys.exit(0 if passed else 1)
