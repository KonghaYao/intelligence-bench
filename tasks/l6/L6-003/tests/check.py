import os
import sys
import json
import ast
import re
import copy
import time
import shutil
import hashlib
import tempfile
import subprocess
from pathlib import Path

WORKSPACE = None
BASE_TMP = None
CHECKS = []
FAILURES = []
HELP_CACHE = {}
OP_TEMPLATES = []
WORKING_APPLY_STYLE = None
WORKING_OP_TEMPLATE = None


def add_check(name, ok, detail=""):
    ok = bool(ok)
    CHECKS.append({"name": name, "pass": ok})
    if not ok:
        msg = name
        if detail:
            msg += ": " + str(detail).replace("\n", " ")[:800]
        FAILURES.append(msg)
    return ok


def run_guarded(name, fn):
    try:
        fn()
    except Exception as exc:
        add_check(name, False, "unexpected exception: %r" % (exc,))


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def safe_copy_workspace(src, dst):
    ignore_names = {
        ".git", "__pycache__", ".pytest_cache", ".mypy_cache",
        ".venv", "venv", "node_modules", ".idea", ".vscode"
    }

    def ignore(directory, names):
        return [n for n in names if n in ignore_names]

    shutil.copytree(src, dst, ignore=ignore, symlinks=False)


def find_package_dir(root):
    root = Path(root)
    direct = root / "doc_core"
    if direct.is_dir():
        return direct
    for p in root.rglob("doc_core"):
        if p.is_dir() and (p / "__init__.py").exists():
            return p
    return None


def run_python_module(module, args, root, cwd=None, timeout=40, env_extra=None):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if env_extra:
        env.update(env_extra)
    cmd = [sys.executable, "-m", module] + [str(a) for a in args]
    return subprocess.run(
        cmd,
        cwd=str(cwd or root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )


def run_doc(args, root=None, cwd=None, timeout=40, env_extra=None):
    return run_python_module(
        "doc_core", args, root or WORKSPACE, cwd=cwd or root or WORKSPACE,
        timeout=timeout, env_extra=env_extra
    )


def combined_output(proc):
    return (proc.stdout or "") + (proc.stderr or "")


def extract_opts(text):
    if not text:
        return set()
    return set(re.findall(r"--[A-Za-z][A-Za-z0-9_-]*", text))


def get_help(sub=None):
    if isinstance(sub, (list, tuple)):
        cache_key = ("cmd",) + tuple(sub)
    else:
        cache_key = sub or "__MAIN__"
    if cache_key in HELP_CACHE:
        return HELP_CACHE[cache_key]
    if not sub:
        args = ["--help"]
    elif isinstance(sub, (list, tuple)):
        args = list(sub) + ["--help"]
    else:
        args = [sub, "--help"]
    try:
        p = run_doc(args, timeout=20)
        text = combined_output(p)
    except Exception as exc:
        text = str(exc)
    HELP_CACHE[cache_key] = text
    return text


def find_first_option(text, candidates):
    opts = extract_opts(text)
    for c in candidates:
        if c in opts:
            return c
    return None


def try_json_load(text):
    if not text:
        return None
    text = text.strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    starts = [i for i, ch in enumerate(text) if ch in "{["]
    for i in starts[:8]:
        for j in range(len(text), i, -1):
            if text[j - 1] not in "}]":
                continue
            frag = text[i:j]
            try:
                return json.loads(frag)
            except Exception:
                continue
            break
    return None


def walk_json(obj, out):
    if isinstance(obj, dict):
        out.append(obj)
        for v in obj.values():
            walk_json(v, out)
    elif isinstance(obj, list):
        for v in obj:
            walk_json(v, out)


def normalize_hash(val):
    if val is None:
        return None
    s = str(val).strip()
    if s.startswith("sha256:"):
        s = s.split(":", 1)[1]
    if re.fullmatch(r"[0-9a-fA-F]{16,128}", s):
        return s.lower()
    return None


def parse_hash_from_output(text):
    if not text:
        return None
    obj = try_json_load(text)
    if obj is not None:
        dicts = []
        walk_json(obj, dicts)
        best = None
        best_score = -1
        for d in dicts:
            for k, v in d.items():
                lk = str(k).lower()
                if "hash" not in lk:
                    continue
                nh = normalize_hash(v)
                if not nh:
                    continue
                score = 1
                if "state" in lk or "doc" in lk or "projection" in lk:
                    score += 8
                if "snapshot" in lk:
                    score += 2
                if "log" in lk:
                    score -= 4
                if lk in ("hash", "digest", "state_hash", "doc_hash"):
                    score += 4
                if score > best_score:
                    best_score = score
                    best = nh
        if best:
            return best
    patterns = [
        r"(?:state[_-]?hash|doc(?:ument)?[_-]?hash|projection[_-]?hash|hash)\s*[:=]\s*(?:sha256:)?([0-9a-fA-F]{16,128})",
        r"(?:sha256:)([0-9a-fA-F]{16,128})",
        r"\b([0-9a-fA-F]{64})\b",
        r"\b([0-9a-fA-F]{40})\b",
    ]
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            return m.group(1).lower()
    return None


def parse_numeric_field(text, key_tokens):
    if not text:
        return None
    obj = try_json_load(text)
    if obj is not None:
        dicts = []
        walk_json(obj, dicts)
        best = None
        best_score = -1
        for d in dicts:
            for k, v in d.items():
                lk = re.sub(r"[^a-z0-9_]+", "_", str(k).lower())
                if not isinstance(v, int) or isinstance(v, bool):
                    continue
                score = 0
                for tok in key_tokens:
                    if tok in lk:
                        score += 4
                if score > 0 and score > best_score:
                    best_score = score
                    best = v
        if best is not None:
            return best
    for tok in key_tokens:
        pat = r"%s[a-z0-9_-]*\s*[:=]\s*(-?\d+)" % re.escape(tok)
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            return int(m.group(1))
    return None


def parse_count_from_output(text):
    return parse_numeric_field(
        text,
        [
            "operation_count", "op_count", "valid_ops", "valid_operations",
            "log_count", "record_count", "entries", "count"
        ]
    )


def parse_dropped_from_output(text):
    return parse_numeric_field(
        text,
        [
            "discarded_bytes", "dropped_bytes", "truncated_bytes",
            "removed_bytes", "bytes_discarded", "bytes_dropped"
        ]
    )


def tree_digest(path):
    path = Path(path)
    h = hashlib.sha256()
    if not path.exists():
        return "MISSING"
    if path.is_file():
        h.update(b"F")
        h.update(path.read_bytes())
        return h.hexdigest()
    for p in sorted(path.rglob("*")):
        if p.is_dir():
            continue
        rel = p.relative_to(path).as_posix().encode()
        h.update(b"R" + rel + b"\0")
        try:
            h.update(p.read_bytes())
        except Exception:
            h.update(b"<unreadable>")
    return h.hexdigest()


def copy_tree_bytes(path):
    path = Path(path)
    result = {}
    if path.is_file():
        result["."] = path.read_bytes()
        return result
    if not path.is_dir():
        return None
    for p in sorted(path.rglob("*")):
        if p.is_file():
            result[p.relative_to(path).as_posix()] = p.read_bytes()
    return result


def command_path_candidates(cmdlist, profile, help_text=None):
    cmdlist = list(cmdlist)
    h = help_text if help_text is not None else get_help(cmdlist)
    sub_opts = extract_opts(h)
    main_opts = extract_opts(get_help(None))
    store = profile.get("store")
    store_opt = profile.get("store_opt")
    placement = profile.get("store_placement", "local")
    forms = []

    if store_opt:
        if store_opt in sub_opts or not sub_opts:
            forms.append(cmdlist + [store_opt, store])
        if placement == "global" or store_opt in main_opts:
            forms.append([store_opt, store] + cmdlist)
            if len(cmdlist) > 1:
                forms.append([cmdlist[0], store_opt, store] + cmdlist[1:])
    else:
        forms.append(cmdlist + [store])

    path_opts = [
        "--store", "--storage", "--path", "--doc", "--doc-path", "--file",
        "--data-dir", "--dir", "--root", "--state", "--database", "--db"
    ]
    for po in path_opts:
        if po in sub_opts and po != store_opt:
            forms.append(cmdlist + [po, store])
    forms.append(cmdlist + [store])

    final = []
    seen = set()

    def augment(form):
        variants = [list(form)]
        backend_opt = profile.get("backend_opt")
        backend_val = profile.get("backend_val")
        if backend_opt and backend_val:
            variants = [v + [backend_opt, backend_val] for v in variants]
            if backend_opt in main_opts and backend_opt not in sub_opts:
                variants += [[backend_opt, backend_val] + v for v in variants[:1]]
        docid = profile.get("doc_id")
        docid_opt = profile.get("docid_opt")
        first = cmdlist[0] if cmdlist else ""
        if docid and docid_opt and (docid_opt in sub_opts or first in ("open", "show", "status", "state")):
            variants = [v + [docid_opt, docid] for v in variants]
        return variants

    for f in forms:
        for v in augment(f):
            key = tuple(v)
            if key not in seen:
                seen.add(key)
                final.append(v)
    return final


def find_init_style(root, backend=None, timeout=20):
    init_help = get_help("init")
    main_help = get_help(None)
    all_help = init_help + "\n" + main_help
    opts = extract_opts(all_help)

    path_opt_candidates = [
        "--store", "--data-dir", "--path", "--doc", "--file",
        "--dir", "--root", "--database", "--db"
    ]
    present_paths = [o for o in path_opt_candidates if o in opts]
    if not present_paths:
        present_paths = ["--store", "--data-dir", "--path"]

    docid_opt = None
    for c in ["--doc-id", "--document-id", "--id"]:
        if c in opts:
            docid_opt = c
            break

    backend_opt = None
    if backend:
        for c in [
            "--backend", "--store-backend", "--storage-backend",
            "--store-type", "--storage-type", "--adapter", "--driver"
        ]:
            if c in opts:
                backend_opt = c
                break

    if backend == "json":
        backend_values = ["json"] if backend_opt else [None]
    elif backend == "sqlite":
        backend_values = ["sqlite", "sqlite3"] if backend_opt else [None]
    else:
        backend_values = [None]

    def store_variants(opt, be):
        if opt in ("--data-dir", "--dir", "--root"):
            return [("store", "dir", False), ("store", "dir", True)]
        if opt in ("--database", "--db"):
            vals = [("store.db", "file", False)]
            if be in ("sqlite", "sqlite3"):
                vals.append(("store.sqlite3", "file", False))
            return vals
        if be in ("sqlite", "sqlite3"):
            return [("store.db", "file", False), ("store.sqlite", "file", False), ("store", "dir", False)]
        if be == "json":
            return [("store.json", "file", False), ("store", "dir", False)]
        return [("store.json", "file", False), ("store", "dir", False), ("store", "dir", True)]

    attempts = []
    for po in present_paths[:4]:
        for be in backend_values:
            for name, kind, pre in store_variants(po, be):
                base_local = ["init", po, "{store}"]
                if docid_opt:
                    base_local += [docid_opt, "{docid}"]
                if backend_opt and be:
                    base_local += [backend_opt, be]
                attempts.append({
                    "tokens": base_local,
                    "store_opt": po,
                    "store_name": name,
                    "store_kind": kind,
                    "precreate": pre,
                    "store_placement": "local",
                    "docid_opt": docid_opt,
                    "backend_opt": backend_opt if be else None,
                    "backend_val": be,
                })
                if po in opts:
                    global_tokens = [po, "{store}", "init"]
                    if docid_opt:
                        global_tokens += [docid_opt, "{docid}"]
                    if backend_opt and be:
                        global_tokens += [backend_opt, be]
                    attempts.append({
                        "tokens": global_tokens,
                        "store_opt": po,
                        "store_name": name,
                        "store_kind": kind,
                        "precreate": pre,
                        "store_placement": "global",
                        "docid_opt": docid_opt,
                        "backend_opt": backend_opt if be else None,
                        "backend_val": be,
                    })

    for be in backend_values:
        positional_variants = [
            ["init", "{store}", "{docid}"],
            ["init", "{docid}", "{store}"],
            ["init", "{store}"],
        ]
        for toks in positional_variants:
            t = list(toks)
            if backend_opt and be:
                t += [backend_opt, be]
            attempts.append({
                "tokens": t,
                "store_opt": None,
                "store_name": "store" if be != "sqlite" else "store.db",
                "store_kind": "file",
                "precreate": False,
                "store_placement": "positional",
                "docid_opt": docid_opt,
                "backend_opt": backend_opt if be else None,
                "backend_val": be,
            })
        if docid_opt:
            t = ["init", docid_opt, "{docid}", "{store}"]
            if backend_opt and be:
                t += [backend_opt, be]
            attempts.append({
                "tokens": t,
                "store_opt": None,
                "store_name": "store",
                "store_kind": "file",
                "precreate": False,
                "store_placement": "positional",
                "docid_opt": docid_opt,
                "backend_opt": backend_opt if be else None,
                "backend_val": be,
            })

    probe_root = Path(tempfile.mkdtemp(prefix="dc_init_probe_", dir=BASE_TMP))
    for idx, style in enumerate(attempts):
        case_dir = probe_root / ("case_%04d" % idx)
        try:
            case_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            continue
        store = case_dir / style["store_name"]
        if style["store_kind"] == "dir" and style["precreate"]:
            try:
                store.mkdir(parents=True, exist_ok=True)
            except Exception:
                pass
        docid = "doc-probe"
        args = []
        for tok in style["tokens"]:
            if tok == "{store}":
                args.append(str(store))
            elif tok == "{docid}":
                args.append(docid)
            else:
                args.append(tok)
        try:
            proc = run_doc(args, root=root, cwd=root, timeout=timeout)
        except Exception:
            continue
        if proc.returncode != 0:
            continue
        files = [p for p in case_dir.rglob("*") if p.is_file()]
        if not files:
            continue
        found = dict(style)
        found["store_name"] = style["store_name"]
        return found
    return None


def init_with_style(style, base_dir, doc_id, root=None):
    root = root or WORKSPACE
    base_dir = Path(base_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    store = base_dir / style["store_name"]
    if style.get("precreate") and style.get("store_kind") == "dir":
        store.mkdir(parents=True, exist_ok=True)
    args = []
    for tok in style["tokens"]:
        if tok == "{store}":
            args.append(str(store))
        elif tok == "{docid}":
            args.append(str(doc_id))
        else:
            args.append(tok)
    proc = run_doc(args, root=root, cwd=root, timeout=40)
    if proc.returncode != 0:
        return None, proc
    files = [p for p in base_dir.rglob("*") if p.is_file()]
    if not files:
        return None, proc
    profile = dict(style)
    profile["store"] = str(store)
    profile["doc_id"] = doc_id
    profile["doc_dir"] = str(base_dir)
    profile["store_rel"] = style["store_name"]
    return profile, proc


def clone_profile(profile, new_dir):
    new_dir = Path(new_dir)
    new_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(Path(profile["doc_dir"]), new_dir, dirs_exist_ok=True)
    newp = dict(profile)
    newp["doc_dir"] = str(new_dir)
    rel = profile.get("store_rel") or "store"
    if rel == ".":
        newp["store"] = str(new_dir)
    else:
        newp["store"] = str(new_dir / rel)
    return newp


def query_document(profile, root=None, sub="open"):
    root = root or WORKSPACE
    help_text = get_help(sub)
    bases = command_path_candidates([sub], profile, help_text)
    best = None
    for args in bases:
        try:
            proc = run_doc(args, root=root, cwd=root, timeout=40)
        except Exception as exc:
            best = (None, None, None, str(exc))
            continue
        text = (proc.stdout or "") + "\n" + (proc.stderr or "")
        if proc.returncode == 0:
            h = parse_hash_from_output(text)
            c = parse_count_from_output(text)
            if h is not None:
                return {
                    "ok": True, "hash": h, "count": c,
                    "stdout": proc.stdout, "stderr": proc.stderr,
                    "args": args
                }
            if best is None or best.get("ok") is not True:
                best = {"ok": True, "hash": None, "count": c,
                        "stdout": proc.stdout, "stderr": proc.stderr,
                        "args": args}
        else:
            if best is None:
                best = {"ok": False, "hash": None, "count": None,
                        "stdout": proc.stdout, "stderr": proc.stderr,
                        "args": args}
    return best or {"ok": False, "hash": None, "count": None,
                    "stdout": "", "stderr": "no candidates", "args": []}


def discover_dicts_from_json_file(path):
    found = []
    try:
        raw = Path(path).read_text(encoding="utf-8")
        obj = json.loads(raw)
    except Exception:
        return found
    dicts = []
    walk_json(obj, dicts)
    for d in dicts:
        keys = set(d.keys())
        if ({"op_id", "operation_id", "id"} & keys) and (
            {"type", "kind", "op_type", "action", "payload", "data", "operation"} & keys
        ):
            try:
                json.dumps(d)
                found.append(d)
            except Exception:
                pass
    return found


def literal_from_ast(node):
    try:
        return ast.literal_eval(node)
    except Exception:
        return None


def discover_dicts_from_py_file(path):
    found = []
    try:
        src = Path(path).read_text(encoding="utf-8", errors="ignore")
        if len(src) > 500000:
            return found
        tree = ast.parse(src)
    except Exception:
        return found
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        val = literal_from_ast(node)
        if not isinstance(val, dict):
            continue
        keys = set(val.keys())
        if ({"op_id", "operation_id", "id"} & keys) and (
            {"type", "kind", "op_type", "action", "payload", "data", "operation", "logical_version", "version"} & keys
        ):
            try:
                json.dumps(val)
                found.append(val)
            except Exception:
                pass
    return found


def discover_op_templates():
    candidates = []
    root = Path(WORKSPACE)
    ignore = {".git", "__pycache__", ".venv", "venv"}
    count = 0
    for p in root.rglob("*"):
        if count > 600:
            break
        if any(part in ignore for part in p.parts):
            continue
        if not p.is_file() or p.stat().st_size > 500000:
            continue
        count += 1
        if p.suffix == ".json":
            candidates.extend(discover_dicts_from_json_file(p))
        elif p.suffix == ".py":
            candidates.extend(discover_dicts_from_py_file(p))
        if len(candidates) > 50:
            break

    fallback = [
        {"op_id": "op-x", "logical_version": 1, "type": "set", "payload": {"key": "title", "value": "alpha"}},
        {"id": "op-x", "logical_version": 1, "type": "set", "payload": {"key": "title", "value": "alpha"}},
        {"op_id": "op-x", "version": 1, "kind": "set", "payload": {"key": "title", "value": "alpha"}},
        {"id": "op-x", "version": 1, "kind": "set", "data": {"key": "title", "value": "alpha"}},
        {"operation_id": "op-x", "logical_version": 1, "op_type": "set", "payload": {"value": "alpha"}},
        {"op_id": "op-x", "logical_version": 1, "type": "update", "data": {"content": "alpha"}},
        {"id": "op-x", "logical_version": 1, "action": "set", "payload": {"title": "alpha"}},
        {"op_id": "op-x", "logical_version": 1, "type": "insert_block",
         "payload": {"block_id": "b1", "text": "alpha", "position": 0}},
        {"op_id": "op-x", "logical_version": 1, "type": "insert",
         "payload": {"block_id": "b1", "content": "alpha", "index": 0}},
    ]

    def score(d):
        s = 0
        keys = set(d.keys())
        for k in ("op_id", "operation_id"):
            if k in keys:
                s += 8
        for k in ("logical_version", "lamport_version", "lamport"):
            if k in keys:
                s += 6
        for k in ("type", "kind", "op_type"):
            if k in keys:
                s += 3
        for k in ("payload", "data"):
            if k in keys:
                s += 3
        if "id" in keys:
            s += 2
        return s

    result = []
    seen = set()
    for d in sorted(candidates, key=score, reverse=True) + fallback:
        try:
            key = json.dumps(d, sort_keys=True)
        except Exception:
            continue
        if key not in seen:
            seen.add(key)
            result.append(copy.deepcopy(d))
    return result


def mutate_leaf_values(obj, marker):
    changed = False
    if isinstance(obj, dict):
        for k in list(obj.keys()):
            lk = str(k).lower()
            v = obj[k]
            if isinstance(v, str) and lk in (
                "text", "value", "content", "title", "body", "data", "message", "note"
            ):
                obj[k] = v + "-" + marker
                changed = True
            elif isinstance(v, (dict, list)):
                c = mutate_leaf_values(v, marker)
                changed = changed or c
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            if isinstance(v, str) and not v.startswith("op-"):
                obj[i] = v + "-" + marker
                changed = True
            elif isinstance(v, (dict, list)):
                c = mutate_leaf_values(v, marker)
                changed = changed or c
    return changed


def make_operation(template, seq, unique_id, replica="r0"):
    op = copy.deepcopy(template)
    node = op
    if isinstance(op.get("operation"), dict):
        node = op["operation"]

    id_keys = ["op_id", "operation_id", "id", "operationId"]
    for k in id_keys:
        if k in node:
            node[k] = unique_id
        if k in op:
            op[k] = unique_id

    has_logical = False
    for k in ("logical_version", "lamport_version", "lamport", "logical_clock", "clock"):
        if k in node:
            has_logical = True
            old = node[k]
            node[k] = str(seq) if isinstance(old, str) else seq
        if k in op:
            has_logical = True
            old = op[k]
            op[k] = str(seq) if isinstance(old, str) else seq
    if not has_logical:
        for k in ("version", "seq", "sequence", "logical"):
            if k in node:
                old = node[k]
                node[k] = str(seq) if isinstance(old, str) else seq
            if k in op:
                old = op[k]
                op[k] = str(seq) if isinstance(old, str) else seq

    for k in ("replica_id", "replica", "author", "actor", "site", "site_id"):
        if k in node:
            node[k] = replica
        if k in op:
            op[k] = replica

    payload_keys = ["payload", "data", "patch", "changes"]
    for container in (node, op):
        for pk in payload_keys:
            if pk in container:
                val = container[pk]
                if isinstance(val, str):
                    container[pk] = val + "-" + unique_id
                elif isinstance(val, (dict, list)):
                    if not mutate_leaf_values(val, unique_id):
                        if isinstance(val, dict):
                            val["test_value"] = unique_id
                break
    return op


def build_apply_styles(help_text):
    opts = extract_opts(help_text)
    styles = []

    for o in [
        "--op-file", "--operation-file", "--op-json-file",
        "--operation-json-file", "--input-file"
    ]:
        if o in opts:
            styles.append({"kind": "file_opt", "opt": o})

    for o in ["--op", "--operation", "--input", "--file"]:
        if o in opts:
            styles.append({"kind": "file_opt", "opt": o})
            styles.append({"kind": "inline_opt", "opt": o})

    for o in ["--op-json", "--operation-json", "--json", "--payload-json"]:
        if o in opts:
            styles.append({"kind": "inline_opt", "opt": o})

    if "--op-id" in opts or "--operation-id" in opts:
        styles.append({"kind": "flags"})

    styles.append({"kind": "positional_file"})
    styles.append({"kind": "positional_inline"})
    return styles


def op_type_of(op):
    for k in ("type", "kind", "op_type", "action"):
        if k in op:
            return str(op[k])
    if isinstance(op.get("operation"), dict):
        return op_type_of(op["operation"])
    return "set"


def op_id_of(op):
    for k in ("op_id", "operation_id", "id"):
        if k in op:
            return str(op[k])
    if isinstance(op.get("operation"), dict):
        return op_id_of(op["operation"])
    return "op"


def op_version_of(op):
    for k in ("logical_version", "version", "lamport", "seq"):
        if k in op:
            try:
                return int(op[k])
            except Exception:
                return 1
    if isinstance(op.get("operation"), dict):
        return op_version_of(op["operation"])
    return 1


def op_payload_of(op):
    for k in ("payload", "data", "patch", "changes"):
        if k in op:
            return op[k]
    if isinstance(op.get("operation"), dict):
        return op_payload_of(op["operation"])
    return {}


def augment_apply_style(base_args, style, op, opfile_path, raw_text=None):
    args = list(base_args)
    if style["kind"] == "file_opt":
        args += [style["opt"], str(opfile_path)]
    elif style["kind"] == "inline_opt":
        if raw_text is not None:
            args += [style["opt"], raw_text]
        else:
            args += [style["opt"], json.dumps(op, ensure_ascii=False)]
    elif style["kind"] == "positional_file":
        args += [str(opfile_path)]
    elif style["kind"] == "positional_inline":
        if raw_text is not None:
            args += [raw_text]
        else:
            args += [json.dumps(op, ensure_ascii=False)]
    elif style["kind"] == "flags":
        help_text = get_help("apply")
        opts = extract_opts(help_text)
        id_opt = None
        for o in ["--op-id", "--operation-id", "--id"]:
            if o in opts:
                id_opt = o
                break
        if id_opt:
            args += [id_opt, op_id_of(op)]
        ver_opt = None
        for o in ["--logical-version", "--version", "--lamport", "--seq"]:
            if o in opts:
                ver_opt = o
                break
        if ver_opt:
            args += [ver_opt, str(op_version_of(op))]
        type_opt = None
        for o in ["--type", "--kind", "--op-type", "--action"]:
            if o in opts:
                type_opt = o
                break
        if type_opt:
            args += [type_opt, op_type_of(op)]
        payload_opt = None
        for o in ["--payload", "--data", "--payload-json"]:
            if o in opts:
                payload_opt = o
                break
        if payload_opt:
            args += [payload_opt, json.dumps(op_payload_of(op), ensure_ascii=False)]
    return args


def apply_operation(profile, op, style=None, raw_text=None, root=None):
    root = root or WORKSPACE
    help_text = get_help("apply")
    bases = command_path_candidates(["apply"], profile, help_text)
    styles = [style] if style is not None else build_apply_styles(help_text)
    if not styles:
        styles = [{"kind": "positional_file"}]

    fd, opfile = tempfile.mkstemp(prefix="dc_op_", suffix=".json", dir=BASE_TMP)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if raw_text is not None:
                f.write(raw_text)
            else:
                json.dump(op, f, ensure_ascii=False)
    except Exception:
        pass

    last_proc = None
    for st in styles:
        for base in bases:
            try:
                args = augment_apply_style(base, st, op, opfile, raw_text=raw_text)
                proc = run_doc(args, root=root, cwd=root, timeout=40)
            except Exception as exc:
                last_proc = None
                continue
            last_proc = proc
            if proc.returncode == 0:
                try:
                    os.unlink(opfile)
                except Exception:
                    pass
                return True, st, proc
    try:
        os.unlink(opfile)
    except Exception:
        pass
    return False, None, last_proc


def apply_new_operation(profile, seq, unique_id, replica="r0", root=None):
    global WORKING_APPLY_STYLE, WORKING_OP_TEMPLATE
    if WORKING_OP_TEMPLATE is not None:
        op = make_operation(WORKING_OP_TEMPLATE, seq, unique_id, replica)
        ok, _, proc = apply_operation(profile, op, WORKING_APPLY_STYLE, root=root)
        if ok:
            return True, op, proc
    for tpl in OP_TEMPLATES:
        op = make_operation(tpl, seq, unique_id, replica)
        ok, st, proc = apply_operation(profile, op, None, root=root)
        if ok:
            WORKING_OP_TEMPLATE = copy.deepcopy(tpl)
            WORKING_APPLY_STYLE = st
            return True, op, proc
    return False, None, None


def apply_exact_operation(profile, op, root=None):
    ok, _, proc = apply_operation(
        profile, op, WORKING_APPLY_STYLE if WORKING_APPLY_STYLE else None, root=root
    )
    return ok, proc


def simple_subcommand(sub, profile, root=None, extra_option_candidates=None):
    root = root or WORKSPACE
    h = get_help(sub)
    bases = command_path_candidates([sub], profile, h)
    opts = extract_opts(h)
    extras = [[]]
    if extra_option_candidates:
        for cand in extra_option_candidates:
            for o in cand.get("opts", []):
                if o in opts:
                    extras.append([o, cand["value"]])
                    break
    last = None
    for base in bases:
        for extra in extras:
            try:
                proc = run_doc(base + extra, root=root, cwd=root, timeout=40)
            except Exception:
                continue
            last = proc
            if proc.returncode == 0:
                return proc
    return last


def find_log_file(doc_dir, known_ids=None):
    doc_dir = Path(doc_dir)
    known_ids = known_ids or []
    best = None
    best_score = -1
    for p in doc_dir.rglob("*"):
        if not p.is_file() or p.stat().st_size > 20 * 1024 * 1024:
            continue
        try:
            head = p.read_bytes()[:32]
        except Exception:
            continue
        if head.startswith(b"SQLite format 3\x00"):
            continue
        try:
            data = p.read_bytes()
        except Exception:
            continue
        score = 0
        nm = p.name.lower()
        if nm.endswith(".jsonl") or ".jsonl" in nm:
            score += 8
        if nm.endswith(".log") or "log" in nm:
            score += 4
        if nm.endswith(".json"):
            score += 1
        if b"\n" in data:
            score += 2
        for oid in known_ids:
            if str(oid).encode() in data:
                score += 6
        try:
            txt = data.decode("utf-8")
            lines = [x for x in txt.splitlines() if x.strip()]
            json_lines = 0
            for line in lines[:20]:
                try:
                    json.loads(line)
                    json_lines += 1
                except Exception:
                    pass
            score += min(json_lines, 5)
        except Exception:
            pass
        if score > best_score:
            best_score = score
            best = p
    return best


def parse_export_artifact(out_base, before_files):
    out_base = Path(out_base)
    if out_base.is_file() and out_base.stat().st_size > 0:
        return str(out_base)
    if out_base.is_dir():
        fs = [p for p in out_base.rglob("*") if p.is_file() and p.stat().st_size > 0]
        if fs:
            return str(out_base)
    for ext in (".json", ".jsonl", ".batch", ".bin"):
        p = Path(str(out_base) + ext)
        if p.is_file() and p.stat().st_size > 0:
            return str(p)
    if out_base.parent.exists():
        for p in out_base.parent.iterdir():
            if p not in before_files and p.is_file() and p.stat().st_size > 0:
                return str(p)
    return None


def export_batch(profile, exchange_dir, root=None):
    root = root or WORKSPACE
    exchange_dir = Path(exchange_dir)
    exchange_dir.mkdir(parents=True, exist_ok=True)
    command_lists = [
        ["batch-export"], ["export-batch"], ["sync", "export"],
        ["batch", "export"], ["sync-export"]
    ]
    out_opts_priority = [
        "--output", "--out", "--batch-out", "--batch-file",
        "--inbox", "--outbox", "--out-dir",
        "--dest", "--destination", "--file"
    ]
    counter = 0
    for cmdlist in command_lists:
        h = get_help(cmdlist)
        if "invalid choice" in h.lower() and "usage" not in h.lower():
            continue
        opts = extract_opts(h)
        bases = command_path_candidates(cmdlist, profile, h)
        out_opts = [o for o in out_opts_priority if o in opts]
        for base in bases[:4]:
            variants = []
            out_file = exchange_dir / ("batch_%03d.json" % counter)
            counter += 1
            if out_opts:
                opt = out_opts[0]
                if opt in ("--inbox", "--outbox", "--out-dir"):
                    variants.append((base + [opt, str(exchange_dir)], exchange_dir))
                else:
                    variants.append((base + [opt, str(out_file)], out_file))
            variants.append((base + [str(out_file)], out_file))
            variants.append((base, None))
            for args, target in variants:
                before = set(exchange_dir.iterdir()) if exchange_dir.exists() else set()
                try:
                    proc = run_doc(args, root=root, cwd=root, timeout=50)
                except Exception:
                    continue
                if proc.returncode != 0:
                    continue
                if target is not None:
                    art = parse_export_artifact(target, before)
                    if art:
                        return {"ok": True, "artifact": art, "args": args}
                stdout = (proc.stdout or "").strip()
                if stdout:
                    saved = exchange_dir / ("stdout_batch_%03d.json" % counter)
                    try:
                        saved.write_text(stdout, encoding="utf-8")
                        if saved.stat().st_size > 0:
                            return {"ok": True, "artifact": str(saved), "args": args}
                    except Exception:
                        pass
    return {"ok": False, "artifact": None, "args": None}


def import_batch(profile, artifact, root=None):
    root = root or WORKSPACE
    command_lists = [
        ["batch-import"], ["import-batch"], ["sync", "import"],
        ["batch", "import"], ["sync-import"]
    ]
    in_opts_priority = [
        "--input", "--in", "--batch-in", "--batch-file",
        "--source", "--file", "--inbox"
    ]
    paths = [str(artifact)]
    p = Path(artifact)
    if p.is_dir():
        fs = sorted([x for x in p.rglob("*") if x.is_file()], key=lambda x: str(x))
        for f in fs[:4]:
            paths.append(str(f))
    else:
        paths.append(str(p.parent))

    last = None
    for cmdlist in command_lists:
        h = get_help(cmdlist)
        if "invalid choice" in h.lower() and "usage" not in h.lower():
            continue
        opts = extract_opts(h)
        bases = command_path_candidates(cmdlist, profile, h)
        in_opts = [o for o in in_opts_priority if o in opts]
        for base in bases[:4]:
            for path in paths:
                variants = []
                for o in in_opts[:2]:
                    variants.append(base + [o, path])
                variants.append(base + [path])
                for args in variants:
                    try:
                        proc = run_doc(args, root=root, cwd=root, timeout=50)
                    except Exception:
                        continue
                    last = proc
                    if proc.returncode == 0:
                        return True, proc
    return False, last


def migrate_once(input_path, parent_dir, root=None):
    root = root or WORKSPACE
    parent_dir = Path(parent_dir)
    parent_dir.mkdir(parents=True, exist_ok=True)
    command_lists = [
        ["migrate"], ["upgrade"], ["convert"],
        ["migrate-v1-to-v2"], ["v1-to-v2"], ["migration"]
    ]
    in_opt_names = ["--input", "--in", "--source", "--src", "--from-file", "--file", "--store"]
    out_opt_names = ["--output", "--out", "--dest", "--destination", "--to-file", "--target"]
    last = None
    counter = 0

    for cmdlist in command_lists:
        h = get_help(cmdlist)
        if "invalid choice" in h.lower() and "usage" not in h.lower():
            continue
        opts = extract_opts(h)
        in_opt = next((o for o in in_opt_names if o in opts), None)
        out_opt = next((o for o in out_opt_names if o in opts), None)
        version_args = []
        if "--to-version" in opts:
            version_args.append(["--to-version", "2"])
        if "--target-version" in opts:
            version_args.append(["--target-version", "2"])
        if "--version" in opts:
            version_args.append(["--version", "2"])
        version_args.append([])

        for vargs in version_args:
            out = parent_dir / ("migrated_%03d" % counter)
            counter += 1
            variants = []
            if in_opt and out_opt:
                base = [cmdlist[0], in_opt, str(input_path), out_opt, str(out)]
                if len(cmdlist) > 1:
                    base = cmdlist + [in_opt, str(input_path), out_opt, str(out)]
                variants.append(base + vargs)
            if out_opt:
                variants.append([cmdlist[0], str(input_path), out_opt, str(out)] + vargs)
                if len(cmdlist) > 1:
                    variants.append(cmdlist + [str(input_path), out_opt, str(out)] + vargs)
            variants.append(cmdlist + [str(input_path), str(out)] + vargs)
            variants.append(cmdlist + ["--from-version", "1", "--to-version", "2",
                                       str(input_path), str(out)])
            for args in variants:
                try:
                    proc = run_doc(args, root=root, cwd=root, timeout=60)
                except Exception:
                    continue
                last = proc
                if proc.returncode != 0:
                    continue
                if out.exists():
                    if out.is_dir():
                        if any(x.is_file() for x in out.rglob("*")):
                            return {"ok": True, "output": str(out), "proc": proc}
                    elif out.stat().st_size > 0:
                        return {"ok": True, "output": str(out), "proc": proc}
                for cand in parent_dir.glob(out.name + ".*"):
                    if cand.is_file() and cand.stat().st_size > 0:
                        return {"ok": True, "output": str(cand), "proc": proc}

    script_candidates = []
    for p in Path(root).rglob("*.py"):
        n = p.name.lower()
        if "migrat" in n and ("v1" in n or "v2" in n or "format" in n):
            script_candidates.append(p)
    for sp in script_candidates[:6]:
        out = parent_dir / ("migrated_script_%03d" % counter)
        counter += 1
        variants = [[str(input_path), str(out)], ["--input", str(input_path), "--output", str(out)]]
        for var in variants:
            try:
                env = os.environ.copy()
                env["PYTHONPATH"] = str(root)
                env["PYTHONDONTWRITEBYTECODE"] = "1"
                proc = subprocess.run(
                    [sys.executable, str(sp)] + var,
                    cwd=str(root), env=env, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, timeout=60
                )
            except Exception:
                continue
            last = proc
            if proc.returncode == 0 and out.exists():
                return {"ok": True, "output": str(out), "proc": proc}
    return {"ok": False, "output": None, "proc": last}


def find_v1_example(root):
    root = Path(root)
    candidates = []
    ignore = {".git", "__pycache__", ".venv", "venv"}
    for p in root.rglob("*"):
        if any(part in ignore for part in p.parts):
            continue
        if not p.is_file() or p.stat().st_size > 2 * 1024 * 1024:
            continue
        name = p.name.lower()
        parts = [x.lower() for x in p.parts]
        score = 0
        if "v1" in name:
            score += 10
        if "example" in " ".join(parts) or "sample" in " ".join(parts):
            score += 4
        if p.suffix in (".json", ".jsonl", ".log", ".yaml", ".yml", ".txt"):
            try:
                txt = p.read_text(encoding="utf-8", errors="ignore")[:200000]
            except Exception:
                continue
            if '"format_version"' in txt and re.search(r'"format_version"\s*:\s*1\b', txt):
                score += 12
            if re.search(r'"version"\s*:\s*1\b', txt) and ("log" in name or "doc" in name or "v1" in name):
                score += 5
            if "v1" in txt.lower():
                score += 2
        else:
            continue
        if score >= 8:
            candidates.append((score, len(str(p)), p))
    if not candidates:
        return None
    candidates.sort(key=lambda x: (-x[0], x[1]))
    return str(candidates[0][2])


def check_layers_tests():
    pkg = find_package_dir(WORKSPACE)
    if not pkg:
        add_check("check_layers_positive", False, "doc_core package not found")
        add_check("check_layers_rejects_engine_import_adapter", False, "doc_core package not found")
        add_check("check_layers_rejects_cross_layer_cycle", False, "doc_core package not found")
        return

    try:
        proc = run_doc(["check-layers"], timeout=40)
        out = combined_output(proc)
        layer_names = ["model", "engine", "log", "sync", "ports", "adapters", "plugins"]
        mentioned = sum(1 for n in layer_names if n in out)
        has_edge_marker = bool(re.search(
            r"->|=>|→|-->|depends|dependencies|dependency|\"[^\"]+\"\s*:\s*\[|^\s*[\w.-]+\s*:\s*\S",
            out, re.MULTILINE | re.IGNORECASE
        ))
        graph_ok = bool(out.strip()) and mentioned >= 2 and has_edge_marker
        add_check(
            "check_layers_positive",
            proc.returncode == 0 and graph_ok,
            "rc=%s mentioned_layers=%s graph_marker=%s out=%r" %
            (proc.returncode, mentioned, has_edge_marker, out[:500])
        )
    except Exception as exc:
        add_check("check_layers_positive", False, repr(exc))

    # engine -> file inbox adapter violation
    try:
        tmp = Path(tempfile.mkdtemp(prefix="dc_layer_bad_", dir=BASE_TMP))
        copy_root = tmp / "ws"
        safe_copy_workspace(WORKSPACE, copy_root)
        cpkg = find_package_dir(copy_root)
        engine_dir = cpkg / "engine"
        adapters_dir = cpkg / "adapters"
        engine_dir.mkdir(parents=True, exist_ok=True)
        adapters_dir.mkdir(parents=True, exist_ok=True)
        inbox_mod = None
        for p in adapters_dir.glob("*.py"):
            if "inbox" in p.stem.lower():
                inbox_mod = "doc_core.adapters." + p.stem
                break
        if inbox_mod is None:
            f = adapters_dir / "file_inbox_adapter.py"
            f.write_text("class FileInboxAdapter:\n    pass\n", encoding="utf-8")
            inbox_mod = "doc_core.adapters.file_inbox_adapter"
        engine_init = engine_dir / "__init__.py"
        if not engine_init.exists():
            engine_init.write_text("", encoding="utf-8")
        with engine_init.open("a", encoding="utf-8") as f:
            f.write("\nimport %s as _forbidden_import_test\n" % inbox_mod)
        p = run_doc(["check-layers"], root=copy_root, cwd=copy_root, timeout=40)
        add_check(
            "check_layers_rejects_engine_import_adapter",
            p.returncode != 0,
            "expected nonzero, got %s, out=%r" % (p.returncode, combined_output(p)[:400])
        )
    except Exception as exc:
        add_check("check_layers_rejects_engine_import_adapter", False, repr(exc))

    # cross-layer cycle
    try:
        tmp = Path(tempfile.mkdtemp(prefix="dc_layer_cycle_", dir=BASE_TMP))
        copy_root = tmp / "ws"
        safe_copy_workspace(WORKSPACE, copy_root)
        cpkg = find_package_dir(copy_root)
        engine_dir = cpkg / "engine"
        adapters_dir = cpkg / "adapters"
        engine_dir.mkdir(parents=True, exist_ok=True)
        adapters_dir.mkdir(parents=True, exist_ok=True)
        (adapters_dir / "_zz_cycle_adapter.py").write_text(
            "from doc_core.engine._zz_cycle_engine import CYCLE_B\nA = 1\n",
            encoding="utf-8"
        )
        (engine_dir / "_zz_cycle_engine.py").write_text(
            "from doc_core.adapters._zz_cycle_adapter import A\nCYCLE_B = 2\n",
            encoding="utf-8"
        )
        p = run_doc(["check-layers"], root=copy_root, cwd=copy_root, timeout=40)
        add_check(
            "check_layers_rejects_cross_layer_cycle",
            p.returncode != 0,
            "expected nonzero, got %s, out=%r" % (p.returncode, combined_output(p)[:400])
        )
    except Exception as exc:
        add_check("check_layers_rejects_cross_layer_cycle", False, repr(exc))


def workflow_test(default_style):
    tmp = Path(tempfile.mkdtemp(prefix="dc_workflow_", dir=BASE_TMP))
    doc_dir = tmp / "doc1"
    profile, proc = init_with_style(default_style, doc_dir, "doc-workflow")
    if not profile:
        add_check("init_and_apply_three_operations", False,
                  "init failed: %s" % (combined_output(proc)[:400] if proc else "no proc"))
        add_check("snapshot_reopen_matches_full_log_replay", False, "blocked by init failure")
        add_check("duplicate_operation_id_is_idempotent", False, "blocked by init failure")
        add_check("compact_preserves_state", False, "blocked by init failure")
        return

    ops = []
    ok_all = True
    fail_detail = ""
    for i in range(1, 4):
        uid = "wf-op-%d" % i
        ok, op, proc = apply_new_operation(profile, i, uid, replica="wf")
        if not ok:
            ok_all = False
            fail_detail = "apply %s failed: %s" % (uid, combined_output(proc)[:400] if proc else "no proc")
            break
        ops.append(op)

    add_check("init_and_apply_three_operations", ok_all, fail_detail)
    if not ok_all:
        add_check("snapshot_reopen_matches_full_log_replay", False, "blocked by apply failure")
        add_check("duplicate_operation_id_is_idempotent", False, "blocked by apply failure")
        add_check("compact_preserves_state", False, "blocked by apply failure")
        return

    pre = query_document(profile)
    pre_hash = pre.get("hash") if pre else None

    snap_proc = simple_subcommand("snapshot", profile)
    snap_ok = snap_proc is not None and snap_proc.returncode == 0
    post = query_document(profile) if snap_ok else {"hash": None, "stderr": ""}

    # Fresh replay without snapshot, using exact same operation objects.
    replay_dir = tmp / "replay"
    replay_profile, replay_init_proc = init_with_style(default_style, replay_dir, "doc-workflow")
    replay_ok = replay_profile is not None
    replay_hash = None
    if replay_ok:
        for i, op in enumerate(ops, 1):
            ok, p = apply_exact_operation(replay_profile, op)
            if not ok:
                replay_ok = False
                break
        if replay_ok:
            rh = query_document(replay_profile)
            replay_hash = rh.get("hash") if rh else None

    snapshot_match = (
        snap_ok and pre_hash is not None and post.get("hash") is not None
        and replay_hash is not None and pre_hash == post.get("hash") == replay_hash
    )
    add_check(
        "snapshot_reopen_matches_full_log_replay",
        snapshot_match,
        "snap_ok=%s pre=%s post=%s replay=%s snap_out=%r" % (
            snap_ok, pre_hash, post.get("hash"), replay_hash,
            combined_output(snap_proc)[:300] if snap_proc else "no proc"
        )
    )

    # Duplicate operation id.
    before_dup = query_document(profile)
    dup_ok, dup_proc = apply_exact_operation(profile, ops[1])
    after_dup = query_document(profile)
    duplicate_ok = (
        dup_ok and before_dup.get("hash") is not None
        and before_dup.get("hash") == after_dup.get("hash")
    )
    add_check(
        "duplicate_operation_id_is_idempotent",
        duplicate_ok,
        "apply_ok=%s before=%s after=%s proc=%r" % (
            dup_ok, before_dup.get("hash"), after_dup.get("hash"),
            combined_output(dup_proc)[:300] if dup_proc else "no proc"
        )
    )

    # Compact and verify state remains reproducible.
    before_compact = query_document(profile)
    comp_proc = simple_subcommand("compact", profile)
    comp_ok = comp_proc is not None and comp_proc.returncode == 0
    after_compact = query_document(profile) if comp_ok else {"hash": None}
    compact_ok = (
        comp_ok and before_compact.get("hash") is not None
        and before_compact.get("hash") == after_compact.get("hash")
    )
    add_check(
        "compact_preserves_state",
        compact_ok,
        "compact_ok=%s before=%s after=%s out=%r" % (
            comp_ok, before_compact.get("hash"), after_compact.get("hash"),
            combined_output(comp_proc)[:300] if comp_proc else "no proc"
        )
    )


def recovery_test(default_style):
    tmp = Path(tempfile.mkdtemp(prefix="dc_recover_", dir=BASE_TMP))
    doc_dir = tmp / "doc"
    profile, proc = init_with_style(default_style, doc_dir, "doc-recover")
    if not profile:
        add_check("recover_truncated_tail_preserves_valid_prefix", False, "init failed")
        return

    op_ids = []
    for i in range(1, 4):
        uid = "rec-op-%d" % i
        ok, op, _ = apply_new_operation(profile, i, uid, replica="rec")
        if not ok:
            add_check("recover_truncated_tail_preserves_valid_prefix", False,
                      "could not apply operation %d" % i)
            return
        op_ids.append(uid)

    before_open = query_document(profile)
    before_count = before_open.get("count") if before_open else None
    log_file = find_log_file(profile["doc_dir"], op_ids)
    if log_file is None:
        add_check("recover_truncated_tail_preserves_valid_prefix", False,
                  "could not locate JSON/JSONL operation log for corruption test")
        return

    try:
        original = log_file.read_bytes()
        sep = b"" if original.endswith(b"\n") else b"\n"
        half = b'{"op_id":"__incomplete_half__","logical_version":9999,"type":"set","payload":'
        added = sep + half
        with log_file.open("ab") as f:
            f.write(added)
    except Exception as exc:
        add_check("recover_truncated_tail_preserves_valid_prefix", False,
                  "append corrupt tail failed: %r" % (exc,))
        return

    try:
        rec_proc = simple_subcommand("recover", profile)
    except Exception as exc:
        add_check("recover_truncated_tail_preserves_valid_prefix", False, repr(exc))
        return
    if rec_proc is None or rec_proc.returncode != 0:
        add_check("recover_truncated_tail_preserves_valid_prefix", False,
                  "recover failed: %r" % (combined_output(rec_proc)[:400] if rec_proc else "no proc"))
        return

    rec_text = combined_output(rec_proc)
    dropped = parse_dropped_from_output(rec_text)
    dropped_ok = dropped is not None and dropped in (len(half), len(added)) and dropped > 0

    reopen = query_document(profile)
    reopen_ok = bool(reopen and reopen.get("ok") and reopen.get("hash"))
    after_count = reopen.get("count") if reopen else None
    rec_count = parse_count_from_output(rec_text)

    count_ok = False
    if after_count is not None:
        count_ok = (after_count == 3)
    elif rec_count is not None:
        count_ok = (rec_count == 3)
    elif before_count is not None:
        count_ok = (before_count == 3)
    else:
        try:
            data = log_file.read_bytes()
            count_ok = all(oid.encode() in data for oid in op_ids) and b"__incomplete_half__" not in data
        except Exception:
            count_ok = False

    corrupt_removed = False
    try:
        corrupt_removed = b"__incomplete_half__" not in log_file.read_bytes()
    except Exception:
        pass

    ok = dropped_ok and reopen_ok and count_ok and corrupt_removed
    add_check(
        "recover_truncated_tail_preserves_valid_prefix",
        ok,
        "dropped=%s expected=%s/%s reopen=%s count=%s rec_count=%s corrupt_removed=%s out=%r" % (
            dropped, len(half), len(added), reopen_ok, after_count, rec_count,
            corrupt_removed, rec_text[:400]
        )
    )


def concurrent_sync_test(default_style):
    tmp = Path(tempfile.mkdtemp(prefix="dc_sync_", dir=BASE_TMP))
    dir_a = tmp / "a"
    profile_a, proc = init_with_style(default_style, dir_a, "doc-sync")
    if not profile_a:
        add_check("concurrent_offline_batches_converge", False, "init A failed")
        add_check("duplicate_batch_import_is_idempotent", False, "init A failed")
        return

    profile_b = clone_profile(profile_a, tmp / "b")

    ok_a, op_a, proc_a = apply_new_operation(
        profile_a, 1, "sync-a-op-1", replica="replica-A"
    )
    ok_b, op_b, proc_b = apply_new_operation(
        profile_b, 1, "sync-b-op-1", replica="replica-B"
    )
    if not ok_a or not ok_b:
        add_check("concurrent_offline_batches_converge", False,
                  "offline apply failed A=%s B=%s" % (ok_a, ok_b))
        add_check("duplicate_batch_import_is_idempotent", False, "blocked by apply failure")
        return

    exchange = tmp / "exchange"
    exp_a = export_batch(profile_a, exchange, root=WORKSPACE)
    exp_b = export_batch(profile_b, exchange, root=WORKSPACE)
    if not exp_a.get("ok") or not exp_b.get("ok"):
        add_check("concurrent_offline_batches_converge", False,
                  "batch export failed A=%r B=%r" % (exp_a, exp_b))
        add_check("duplicate_batch_import_is_idempotent", False, "blocked by export failure")
        return

    imp_to_b, proc_to_b = import_batch(profile_b, exp_a["artifact"], root=WORKSPACE)
    imp_to_a, proc_to_a = import_batch(profile_a, exp_b["artifact"], root=WORKSPACE)
    if not imp_to_b or not imp_to_a:
        add_check("concurrent_offline_batches_converge", False,
                  "batch import failed toB=%s toA=%s" % (imp_to_b, imp_to_a))
        add_check("duplicate_batch_import_is_idempotent", False, "blocked by import failure")
        return

    qa = query_document(profile_a)
    qb = query_document(profile_b)
    converge_ok = (
        qa and qb and qa.get("hash") and qb.get("hash")
        and qa.get("hash") == qb.get("hash")
    )
    add_check(
        "concurrent_offline_batches_converge",
        converge_ok,
        "A=%s B=%s" % (qa.get("hash") if qa else None, qb.get("hash") if qb else None)
    )

    before_dup = query_document(profile_b)
    again, proc_again = import_batch(profile_b, exp_a["artifact"], root=WORKSPACE)
    after_dup = query_document(profile_b)
    duplicate_ok = (
        again and before_dup.get("hash") and before_dup.get("hash") == after_dup.get("hash")
    )
    add_check(
        "duplicate_batch_import_is_idempotent",
        duplicate_ok,
        "import_ok=%s before=%s after=%s" % (
            again, before_dup.get("hash") if before_dup else None,
            after_dup.get("hash") if after_dup else None
        )
    )


def migration_tests(default_style):
    sample = find_v1_example(WORKSPACE)
    if not sample:
        add_check("migration_v1_to_v2_deterministic", False,
                  "no v1 example document found in workspace")
        add_check("migrated_v2_document_opens", False, "no v1 example")
        add_check("original_v1_compat_replay_or_clear_error", False, "no v1 example")
        return

    tmp = Path(tempfile.mkdtemp(prefix="dc_migrate_", dir=BASE_TMP))
    input_copy = tmp / ("input_v1" + (Path(sample).suffix if Path(sample).is_file() else ""))
    try:
        if Path(sample).is_dir():
            shutil.copytree(sample, input_copy, dirs_exist_ok=True)
        else:
            shutil.copy2(sample, input_copy)
    except Exception as exc:
        add_check("migration_v1_to_v2_deterministic", False, "copy sample failed: %r" % (exc,))
        add_check("migrated_v2_document_opens", False, "copy failed")
        add_check("original_v1_compat_replay_or_clear_error", False, "copy failed")
        return

    out1 = migrate_once(str(input_copy), tmp / "out1", root=WORKSPACE)
    out2 = migrate_once(str(input_copy), tmp / "out2", root=WORKSPACE)
    if not out1.get("ok") or not out2.get("ok"):
        add_check("migration_v1_to_v2_deterministic", False,
                  "migration failed out1=%r out2=%r" % (out1.get("proc"), out2.get("proc")))
        add_check("migrated_v2_document_opens", False, "blocked by migration failure")
        add_check("original_v1_compat_replay_or_clear_error", False, "blocked by migration failure")
        return

    b1 = copy_tree_bytes(out1["output"])
    b2 = copy_tree_bytes(out2["output"])
    deterministic = b1 is not None and b2 is not None and b1 == b2
    add_check("migration_v1_to_v2_deterministic", deterministic,
              "outputs differ or unreadable")

    fake_profile = dict(default_style)
    fake_profile = copy.deepcopy(fake_profile)
    fake_profile["store"] = out1["output"]
    fake_profile["doc_id"] = "doc-migrated"
    try:
        migrated_open = query_document(fake_profile)
    except Exception:
        migrated_open = {"ok": False, "hash": None}
    add_check(
        "migrated_v2_document_opens",
        bool(migrated_open and migrated_open.get("ok")),
        "open output=%r" % (migrated_open,)
    )

    # Original v1: either compatible replay succeeds or a clear non-crash compatibility error.
    orig_profile = copy.deepcopy(default_style)
    orig_profile["store"] = str(input_copy)
    orig_profile["doc_id"] = "doc-v1"
    try:
        orig = query_document(orig_profile)
    except Exception as exc:
        orig = {"ok": False, "stdout": "", "stderr": repr(exc), "rc": -1}
    if orig and orig.get("ok"):
        compat_ok = True
        detail = "v1 opened through compatibility path"
    else:
        err = (orig.get("stderr") or "") + (orig.get("stdout") or "")
        no_traceback = "Traceback (most recent call last)" not in err
        clear = bool(re.search(
            r"compat|legacy|unsupported|migrat|version|v1|format|兼容|旧格式|版本",
            err, re.IGNORECASE
        ))
        compat_ok = no_traceback and clear and bool(err.strip())
        detail = "v1 open error=%r" % (err[:400],)
    add_check("original_v1_compat_replay_or_clear_error", compat_ok, detail)


def subtree_contains_sqlite(path):
    p = Path(path)
    if not p.exists():
        return False
    files = [p] if p.is_file() else [x for x in p.rglob("*") if x.is_file()]
    for f in files:
        try:
            if f.read_bytes()[:16] == b"SQLite format 3\x00":
                return True
        except Exception:
            pass
    return False


def subtree_contains_json_text(path):
    p = Path(path)
    if not p.exists():
        return False
    files = [p] if p.is_file() else [x for x in p.rglob("*") if x.is_file()]
    for f in files:
        try:
            data = f.read_bytes()[:512]
        except Exception:
            continue
        stripped = data.lstrip()
        if stripped.startswith(b"{") or stripped.startswith(b"[") or b'"format_version"' in stripped:
            try:
                text = data.decode("utf-8", errors="ignore")
                if "{" in text or "[" in text:
                    return True
            except Exception:
                pass
    return False


def storage_parity_test(default_style):
    tmp_style = Path(tempfile.mkdtemp(prefix="dc_style_probe_", dir=BASE_TMP))
    copy_root = tmp_style / "ws"
    try:
        safe_copy_workspace(WORKSPACE, copy_root)
    except Exception:
        copy_root = None
    json_style = find_init_style(copy_root, backend="json") if copy_root else None
    sql_style = find_init_style(copy_root, backend="sqlite") if copy_root else None
    if not json_style or not sql_style:
        add_check("json_sqlite_storage_parity", False,
                  "could not initialize both backends (json=%s sqlite=%s)" %
                  (bool(json_style), bool(sql_style)))
        return

    tmp = Path(tempfile.mkdtemp(prefix="dc_storage_", dir=BASE_TMP))
    json_dir = tmp / "json_doc"
    sql_dir = tmp / "sqlite_doc"
    p_json, p1 = init_with_style(json_style, json_dir, "doc-storage")
    p_sql, p2 = init_with_style(sql_style, sql_dir, "doc-storage")
    if not p_json or not p_sql:
        add_check("json_sqlite_storage_parity", False,
                  "init failed json=%r sqlite=%r" % (
                      combined_output(p1)[:200] if p1 else None,
                      combined_output(p2)[:200] if p2 else None
                  ))
        return

    # Build the same three operations for both backends.
    if not OP_TEMPLATES:
        add_check("json_sqlite_storage_parity", False, "no operation templates")
        return
    base_tpl = WORKING_OP_TEMPLATE or OP_TEMPLATES[0]
    test_ops = [make_operation(base_tpl, i, "store-op-%d" % i, "storage") for i in range(1, 4)]

    ok_json = True
    ok_sql = True
    for op in test_ops:
        a, _ = apply_exact_operation(p_json, op)
        b, _ = apply_exact_operation(p_sql, op)
        ok_json = ok_json and a
        ok_sql = ok_sql and b
        if not a or not b:
            break

    hj = query_document(p_json)
    hs = query_document(p_sql)
    hash_ok = (
        ok_json and ok_sql and hj.get("hash") is not None
        and hs.get("hash") is not None and hj.get("hash") == hs.get("hash")
    )
    json_real = subtree_contains_json_text(p_json["doc_dir"]) and not subtree_contains_sqlite(p_json["doc_dir"])
    sqlite_real = subtree_contains_sqlite(p_sql["doc_dir"])

    add_check(
        "json_sqlite_storage_parity",
        hash_ok and json_real and sqlite_real,
        "json_ok=%s sqlite_ok=%s json_hash=%s sqlite_hash=%s json_real=%s sqlite_real=%s" % (
            ok_json, ok_sql, hj.get("hash"), hs.get("hash"), json_real, sqlite_real
        )
    )


PLUGIN_CODE = r'''
import os
import sys
import json

_Base = object
for _m in (
    "doc_core.ports.exporter", "doc_core.ports.export", "doc_core.ports",
    "doc_core.plugins.base", "doc_core.plugins"
):
    try:
        _mod = __import__(_m, fromlist=["*"])
        for _n in ("Exporter", "ExporterPort", "ExportPort", "BaseExporter", "ExporterPlugin"):
            _c = getattr(_mod, _n, None)
            if isinstance(_c, type):
                _Base = _c
                raise StopIteration
    except StopIteration:
        break
    except Exception:
        pass

def _render_snapshot(snapshot):
    try:
        payload = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        payload = repr(snapshot)
    return "__PLUGIN_TEST_EXPORTER__\n" + payload + "\n"

def _perform(args, kwargs):
    text = _render_snapshot(kwargs.get("snapshot", args[0] if args else None))
    candidates = []
    for v in list(kwargs.values()) + list(args):
        candidates.append(v)
    for v in candidates:
        if hasattr(v, "write"):
            try:
                v.write(text)
                return text
            except Exception:
                pass
        if isinstance(v, (str, bytes, os.PathLike)):
            try:
                s = os.fspath(v)
                if isinstance(s, bytes):
                    s = s.decode("utf-8", "ignore")
                if (os.path.isabs(s) and not s.endswith(".py")
                        and (os.path.isdir(os.path.dirname(s)) or "/" in s)):
                    with open(s, "w", encoding="utf-8") as fh:
                        fh.write(text)
                    return text
            except Exception:
                pass
    return text

class TestExporter(_Base):
    name = "test_exporter"
    format = "test_exporter"
    version = "1.0.0"
    def __init__(self, *args, **kwargs):
        pass
    def export(self, *args, **kwargs):
        return _perform(args, kwargs)
    def render(self, *args, **kwargs):
        return _perform(args, kwargs)
    def export_snapshot(self, *args, **kwargs):
        return _perform(args, kwargs)
    def run(self, *args, **kwargs):
        return _perform(args, kwargs)
    def __call__(self, *args, **kwargs):
        return _perform(args, kwargs)

def export(*args, **kwargs):
    return _perform(args, kwargs)

def render(*args, **kwargs):
    return _perform(args, kwargs)

def export_snapshot(*args, **kwargs):
    return _perform(args, kwargs)
'''


def plugin_entry_template():
    return {
        "name": "test_exporter",
        "id": "test_exporter",
        "type": "exporter",
        "kind": "exporter",
        "enabled": True,
        "entry": "test_exporter:TestExporter",
        "entrypoint": "test_exporter:TestExporter",
        "entry_point": "test_exporter:TestExporter",
        "module": "test_exporter",
        "class": "TestExporter",
        "version": "1.0.0",
        "capabilities": ["export", "snapshot"],
        "file": "plugins/test_exporter.py",
    }


def patch_manifest_entry(old):
    e = copy.deepcopy(old) if isinstance(old, dict) else {}
    e["name"] = "test_exporter"
    e["id"] = "test_exporter"
    e["type"] = "exporter"
    if "kind" in e or "type" not in e:
        e["kind"] = "exporter"
    e["enabled"] = True
    for k in ("entry", "entrypoint", "entry_point"):
        if k in e or k in ("entry", "entrypoint"):
            e[k] = "test_exporter:TestExporter"
    if "module" in e or "class" in e:
        e["module"] = "test_exporter"
        e["class"] = "TestExporter"
    if "version" in e:
        e["version"] = "1.0.0"
    if "path" in e:
        e["path"] = "plugins/test_exporter.py"
    if "file" in e:
        e["file"] = "plugins/test_exporter.py"
    return e


def append_plugin_to_manifest(data):
    entry = plugin_entry_template()
    if isinstance(data, list):
        if data:
            entry = patch_manifest_entry(data[0])
        data.append(entry)
        return data
    if isinstance(data, dict):
        for key in ("plugins", "exporters", "extensions"):
            if key in data:
                val = data[key]
                if isinstance(val, list):
                    e = patch_manifest_entry(val[0]) if val else entry
                    val.append(e)
                    return data
                if isinstance(val, dict):
                    e = patch_manifest_entry(next(iter(val.values())) if val else entry)
                    val["test_exporter"] = e
                    return data
        data["plugins"] = [entry]
        return data
    return {"plugins": [entry]}


def install_test_plugin(root):
    root = Path(root)
    manifest_paths = []
    for base in [root / "plugins", root / "doc_core" / "plugins"]:
        if base.is_dir():
            for name in ("manifest.json", "plugin_manifest.json", "manifest.yaml"):
                p = base / name
                if p.exists() and p.name.endswith(".json"):
                    manifest_paths.append(p)

    plugin_locations = [root / "plugins"]
    if (root / "doc_core" / "plugins").is_dir():
        plugin_locations.append(root / "doc_core" / "plugins")

    for loc in plugin_locations:
        loc.mkdir(parents=True, exist_ok=True)
        (loc / "test_exporter.py").write_text(PLUGIN_CODE, encoding="utf-8")
        sub = loc / "test_exporter"
        sub.mkdir(parents=True, exist_ok=True)
        (sub / "exporter.py").write_text(PLUGIN_CODE, encoding="utf-8")
        (sub / "__init__.py").write_text(
            "from .exporter import TestExporter, export, render, export_snapshot\n",
            encoding="utf-8"
        )

    metadata = plugin_entry_template()
    for loc in plugin_locations:
        sub = loc / "test_exporter"
        (sub / "manifest.json").write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (sub / "plugin.json").write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    ref_dir = root / "plugins_ref"
    ref_dir.mkdir(parents=True, exist_ok=True)
    (ref_dir / "test_exporter.py").write_text(PLUGIN_CODE, encoding="utf-8")
    (ref_dir / "manifest.json").write_text(
        json.dumps({
            "name": "test_exporter",
            "type": "exporter",
            "entry": "test_exporter.py:TestExporter",
            "enabled": True,
            "version": "1.0.0",
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    touched = set()
    for mp in manifest_paths:
        try:
            data = json.loads(mp.read_text(encoding="utf-8"))
            data = append_plugin_to_manifest(data)
            mp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            touched.add(mp)
        except Exception:
            pass

    if not touched:
        for loc in plugin_locations:
            mp = loc / "manifest.json"
            data = {"schema_version": 1, "plugins": [metadata]}
            mp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            touched.add(mp)

    configs = []
    cfg_variants = [
        {
            "plugins": {"test_exporter": {"enabled": True}},
            "enabled_plugins": ["test_exporter"],
            "exporter": "test_exporter",
            "exporter_plugin": "test_exporter",
            "plugin_manifest": "plugins/manifest.json",
        },
        {
            "plugins": ["test_exporter"],
            "enabled_plugins": ["test_exporter"],
            "exporters": ["test_exporter"],
            "plugin_manifest": "plugins/manifest.json",
        },
    ]
    for i, cfg in enumerate(cfg_variants):
        p = root / ("test_plugin_config_%d.json" % i)
        p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        configs.append(str(p))
    return configs


def exporter_plugin_test(default_style):
    tmp = Path(tempfile.mkdtemp(prefix="dc_plugin_", dir=BASE_TMP))
    copy_root = tmp / "ws"
    try:
        safe_copy_workspace(WORKSPACE, copy_root)
    except Exception as exc:
        add_check("exporter_plugin_discovered_and_exports_snapshot", False,
                  "workspace copy failed: %r" % (exc,))
        return

    cpkg = find_package_dir(copy_root)
    if cpkg:
        before_core = {}
        for p in cpkg.rglob("*.py"):
            try:
                before_core[str(p.relative_to(copy_root))] = p.read_bytes()
            except Exception:
                pass
    else:
        before_core = {}

    try:
        configs = install_test_plugin(copy_root)
    except Exception as exc:
        add_check("exporter_plugin_discovered_and_exports_snapshot", False,
                  "plugin installation failed: %r" % (exc,))
        return

    if cpkg:
        changed = []
        for rel, data in before_core.items():
            p = copy_root / rel
            if not p.exists() or p.read_bytes() != data:
                changed.append(rel)
        core_untouched = not changed
    else:
        core_untouched = False

    doc_dir = tmp / "export_doc"
    profile, init_proc = init_with_style(default_style, doc_dir, "doc-export", root=copy_root)
    if not profile:
        add_check("exporter_plugin_discovered_and_exports_snapshot", False,
                  "init in copied workspace failed: %s" %
                  (combined_output(init_proc)[:300] if init_proc else "no proc"))
        return

    ok_op, _, _ = apply_new_operation(profile, 1, "plugin-op-1", replica="plugin", root=copy_root)
    if not ok_op:
        add_check("exporter_plugin_discovered_and_exports_snapshot", False,
                  "apply before export failed")
        return
    snap = simple_subcommand("snapshot", profile, root=copy_root)
    if not snap or snap.returncode != 0:
        add_check("exporter_plugin_discovered_and_exports_snapshot", False,
                  "snapshot failed: %r" % (combined_output(snap)[:300] if snap else "no proc"))
        return

    marker = "__PLUGIN_TEST_EXPORTER__"
    out_count = 0
    success_detail = None
    command_lists = [
        ["export"], ["exporter"], ["plugin-export"],
        ["export-snapshot"], ["render"], ["export", "--plugin"]
    ]
    # Normalize accidental option in command list.
    command_lists = [c if c != ["export", "--plugin"] else ["export"] for c in command_lists]

    for cmdlist in command_lists:
        h = get_help(cmdlist)
        if "invalid choice" in h.lower() and "usage" not in h.lower():
            continue
        opts = extract_opts(h)
        bases = command_path_candidates(cmdlist, profile, h)
        plugin_opts = [o for o in [
            "--format", "--exporter", "--plugin", "--exporter-plugin",
            "--name", "--writer"
        ] if o in opts]
        out_opts = [o for o in [
            "--output", "--out", "--file", "--dest", "--destination", "--target"
        ] if o in opts]
        config_opts = [o for o in ["--config", "--plugin-config", "--plugins-config"] if o in opts]
        plugin_dir_opts = [o for o in ["--plugin-dir", "--plugin-path", "--plugin-root"] if o in opts]

        for base in bases[:3]:
            for cfg in ([None] + configs[:2]):
                out_count += 1
                out_file = tmp / ("plugin_out_%03d.txt" % out_count)
                parts_variants = []
                if plugin_opts and out_opts:
                    p = [plugin_opts[0], "test_exporter"]
                    o = [out_opts[0], str(out_file)]
                    parts_variants.append(p + o)
                    parts_variants.append(o + p)
                if plugin_opts:
                    parts_variants.append([plugin_opts[0], "test_exporter"])
                if out_opts:
                    parts_variants.append([out_opts[0], str(out_file)])
                parts_variants.append([])
                parts_variants.append(["test_exporter", str(out_file)])
                for parts in parts_variants:
                    args = list(base) + list(parts)
                    if cfg and config_opts:
                        args += [config_opts[0], cfg]
                    if plugin_dir_opts:
                        args += [plugin_dir_opts[0], str(copy_root / "plugins_ref")]
                    try:
                        proc = run_doc(
                            args, root=copy_root, cwd=copy_root, timeout=50,
                            env_extra={"DOC_CORE_PLUGINS": "test_exporter",
                                       "DOC_CORE_PLUGIN_PATH": str(copy_root / "plugins")}
                        )
                    except Exception:
                        continue
                    combined = combined_output(proc)
                    file_hit = False
                    if out_file.exists():
                        try:
                            file_hit = marker in out_file.read_text(encoding="utf-8", errors="ignore")
                        except Exception:
                            file_hit = False
                    if proc.returncode == 0 and (file_hit or marker in combined):
                        success_detail = "args=%r" % args
                        break
                if success_detail:
                    break
            if success_detail:
                break
        if success_detail:
            break

    add_check(
        "exporter_plugin_discovered_and_exports_snapshot",
        bool(success_detail and core_untouched),
        "success=%s core_untouched=%s" % (success_detail, core_untouched)
    )


def invalid_input_test(default_style):
    tmp = Path(tempfile.mkdtemp(prefix="dc_invalid_", dir=BASE_TMP))
    doc_dir = tmp / "doc"
    profile, proc = init_with_style(default_style, doc_dir, "doc-invalid")
    if not profile:
        add_check("invalid_input_nonzero_stderr_and_no_write", False, "init failed")
        return

    ok, _, _ = apply_new_operation(profile, 1, "invalid-base-op", replica="inv")
    if not ok:
        add_check("invalid_input_nonzero_stderr_and_no_write", False, "base apply failed")
        return

    before = tree_digest(profile["doc_dir"])
    style = WORKING_APPLY_STYLE or {"kind": "positional_file"}
    bad_proc = None
    if style.get("kind") in ("file_opt", "positional_file"):
        ok_bad, _, bad_proc = apply_operation(
            profile, {}, style=style, raw_text='{"id": "broken", "payload": ', root=WORKSPACE
        )
    elif style.get("kind") in ("inline_opt", "positional_inline"):
        ok_bad, _, bad_proc = apply_operation(
            profile, {}, style=style, raw_text='{"id": "broken", "payload": ', root=WORKSPACE
        )
    else:
        ok_bad, _, bad_proc = apply_operation(
            profile, {"payload": {"unterminated": True}}, style=style, root=WORKSPACE
        )
    after = tree_digest(profile["doc_dir"])

    if bad_proc is None:
        add_check("invalid_input_nonzero_stderr_and_no_write", False,
                  "no process result for invalid input")
        return
    err = bad_proc.stderr or ""
    ok = (
        bad_proc.returncode != 0
        and bool(err.strip())
        and "Traceback (most recent call last)" not in err
        and before == after
    )
    add_check(
        "invalid_input_nonzero_stderr_and_no_write",
        ok,
        "rc=%s stderr=%r store_unchanged=%s" %
        (bad_proc.returncode, err[:400], before == after)
    )


def main():
    global WORKSPACE, BASE_TMP, OP_TEMPLATES

    if len(sys.argv) != 2:
        print(json.dumps({
            "pass": False,
            "checks": [],
            "failures": ["usage: python3 check.py <workspace_dir>"]
        }, ensure_ascii=False))
        return 1

    WORKSPACE = Path(sys.argv[1]).resolve()
    if not WORKSPACE.is_dir():
        print(json.dumps({
            "pass": False,
            "checks": [{"name": "workspace_exists", "pass": False}],
            "failures": ["workspace directory does not exist: %s" % WORKSPACE]
        }, ensure_ascii=False))
        return 1

    BASE_TMP = tempfile.mkdtemp(prefix="doc_core_acceptance_")

    try:
        # check-layers positive and negative mutations
        run_guarded("check_layers_suite", check_layers_tests)

        # Basic CLI availability / operation templates
        main_help = get_help(None)
        add_check(
            "cli_module_entrypoint_available",
            bool(main_help.strip()) and "No module named" not in main_help,
            main_help[:300]
        )

        OP_TEMPLATES = discover_op_templates()

        # Discover init argument style in a disposable workspace copy, never touching workspace.
        discover_root = Path(tempfile.mkdtemp(prefix="dc_discover_ws_", dir=BASE_TMP)) / "ws"
        try:
            safe_copy_workspace(WORKSPACE, discover_root)
            default_style = find_init_style(discover_root, backend=None)
        except Exception:
            default_style = None

        add_check(
            "cli_init_supported",
            default_style is not None,
            "could not discover a successful init invocation"
        )

        if default_style is not None:
            run_guarded("workflow_test", lambda: workflow_test(default_style))
            run_guarded("recovery_test", lambda: recovery_test(default_style))
            run_guarded("concurrent_sync_test", lambda: concurrent_sync_test(default_style))
            run_guarded("migration_tests", lambda: migration_tests(default_style))
            run_guarded("storage_parity_test", lambda: storage_parity_test(default_style))
            run_guarded("invalid_input_test", lambda: invalid_input_test(default_style))
            run_guarded("exporter_plugin_test", lambda: exporter_plugin_test(default_style))
        else:
            for name in [
                "init_and_apply_three_operations",
                "snapshot_reopen_matches_full_log_replay",
                "duplicate_operation_id_is_idempotent",
                "compact_preserves_state",
                "recover_truncated_tail_preserves_valid_prefix",
                "concurrent_offline_batches_converge",
                "duplicate_batch_import_is_idempotent",
                "migration_v1_to_v2_deterministic",
                "migrated_v2_document_opens",
                "original_v1_compat_replay_or_clear_error",
                "json_sqlite_storage_parity",
                "invalid_input_nonzero_stderr_and_no_write",
                "exporter_plugin_discovered_and_exports_snapshot",
            ]:
                add_check(name, False, "blocked: init command unavailable")

    except Exception as exc:
        add_check("global_harness", False, repr(exc))
    finally:
        try:
            shutil.rmtree(BASE_TMP, ignore_errors=True)
        except Exception:
            pass

    passed = bool(CHECKS) and all(c.get("pass") for c in CHECKS) and not FAILURES
    result = {
        "pass": passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if passed else 1


if __name__ == "__main__":
    try:
        rc = main()
    except Exception as exc:
        print(json.dumps({
            "pass": False,
            "checks": [{"name": "uncaught_top_level", "pass": False}],
            "failures": ["uncaught top-level exception: %r" % (exc,)]
        }, ensure_ascii=False, separators=(",", ":")))
        rc = 1
    sys.exit(rc)
