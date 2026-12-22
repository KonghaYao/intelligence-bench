import sys, os, json, re, shutil, tempfile, subprocess, hashlib, sqlite3, ast, csv, io, time
from pathlib import Path
from types import SimpleNamespace

CHECKS = []
FAILURES = []

def add_check(name, ok, detail=""):
    ok = bool(ok)
    CHECKS.append({"name": name, "pass": ok})
    if not ok:
        FAILURES.append(f"{name}: {detail}" if detail else name)

def fail_msg(r):
    if r is None:
        return "no result"
    out = ((getattr(r, "stdout", "") or "") + "\n" + (getattr(r, "stderr", "") or "")).strip()
    return f"rc={getattr(r, 'returncode', '?')}, output={out[:500]}"

def make_env(root):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    return env

def run_cli(root, args, timeout=20):
    try:
        p = subprocess.run(
            [sys.executable, "-m", "synccore"] + list(args),
            cwd=str(root),
            env=make_env(root),
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        return SimpleNamespace(returncode=p.returncode, stdout=p.stdout or "", stderr=p.stderr or "")
    except subprocess.TimeoutExpired as e:
        return SimpleNamespace(returncode=-9, stdout=(e.stdout or ""), stderr=(e.stderr or "") + "\nTIMEOUT")
    except Exception as e:
        return SimpleNamespace(returncode=-8, stdout="", stderr=str(e))

def popen_cli(root, args):
    return subprocess.Popen(
        [sys.executable, "-m", "synccore"] + list(args),
        cwd=str(root),
        env=make_env(root),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

def combined(r):
    return ((getattr(r, "stdout", "") or "") + "\n" + (getattr(r, "stderr", "") or "")).strip()

def read_text_safe(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(65536)
            if not b:
                break
            h.update(b)
    return h.hexdigest()

def copy_project(src, dst):
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", ".git", ".pytest_cache", ".mypy_cache")
    shutil.copytree(str(src), str(dst), ignore=ignore)
    return Path(dst)

def find_pkg_dir(root):
    p = Path(root) / "synccore"
    if p.is_dir():
        return p
    return None

def dotted_from_file(file_path, pkg_dir):
    rel = Path(file_path).relative_to(pkg_dir)
    parts = list(rel.parts)
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts[-1] = parts[-1][:-3]
    prefix = pkg_dir.name
    return ".".join([prefix] + parts)

def list_package_modules(pkg_dir):
    mods = set()
    try:
        for p in Path(pkg_dir).iterdir():
            if p.name.startswith("_"):
                continue
            if p.is_dir():
                if (p / "__init__.py").exists():
                    mods.add(p.name)
            elif p.suffix == ".py":
                mods.add(p.stem)
    except Exception:
        pass
    return mods

def discover_json_objects(root):
    objs = []
    seen = set()
    rootp = Path(root)
    candidates = []
    for p in rootp.rglob("*"):
        try:
            if not p.is_file():
                continue
            if any(x in p.parts for x in (".git", "__pycache__", ".pytest_cache")):
                continue
            if p.stat().st_size > 2_000_000:
                continue
            low = p.name.lower()
            if p.suffix.lower() == ".json" or low.startswith("readme") or low.endswith(".md"):
                candidates.append(p)
        except Exception:
            continue

    def add_obj(o):
        try:
            key = json.dumps(o, sort_keys=True, ensure_ascii=False)[:50000]
        except Exception:
            return
        if key not in seen:
            seen.add(key)
            objs.append(o)

    for p in candidates[:500]:
        txt = read_text_safe(p)
        if not txt:
            continue
        if p.suffix.lower() == ".json":
            try:
                add_obj(json.loads(txt))
            except Exception:
                pass
        if p.suffix.lower() in (".md",) or p.name.lower().startswith("readme"):
            for block in re.findall(r"```(?:json)?\s*\n(.*?)```", txt, re.S):
                block = block.strip()
                if not block:
                    continue
                try:
                    add_obj(json.loads(block))
                except Exception:
                    pass
    return objs

def get_version(obj):
    if not isinstance(obj, dict):
        return None
    for k in ("schema_version", "config_version", "schema", "version"):
        if k in obj:
            v = obj[k]
            if isinstance(v, int):
                return v
            if isinstance(v, str) and v.strip().isdigit():
                return int(v.strip())
    return None

def looks_like_path(s):
    if not isinstance(s, str) or not s:
        return False
    if "/" in s or "\\" in s:
        return True
    if s.startswith(".") or s.startswith("~"):
        return True
    return bool(re.search(r"\.[A-Za-z0-9]{1,10}$", s))

def guess_path_hint(obj, side):
    found = []
    def rec(x, cur_side=None):
        if isinstance(x, dict):
            for k, v in x.items():
                lk = str(k).lower()
                ns = cur_side
                if "source" in lk or lk.startswith("input") or "src" in lk:
                    ns = "source"
                elif "target" in lk or "dest" in lk or lk.startswith("output"):
                    ns = "target"
                if isinstance(v, str) and ns == side:
                    key_path = any(t in lk for t in ("path", "file", "filename", "dir")) or lk in (
                        "source", "target", "input", "output", "src", "dest", "destination"
                    )
                    if key_path and looks_like_path(v):
                        found.append(Path(v).suffix)
                else:
                    rec(v, ns)
        elif isinstance(x, list):
            for v in x:
                rec(v, cur_side)
    rec(obj, None)
    for s in found:
        if s:
            return s
    return ""

def adapt_config(obj, src_path, tgt_path, task_id, records=None,
                 source_plugin=None, target_plugin=None, known_plugins=None,
                 strip_fault=True):
    known_plugins = set(known_plugins or [])
    src_s = str(src_path)
    tgt_s = str(tgt_path)
    used_src = False
    used_tgt = False
    used_inline = False

    def walk(x, side=None, parts=(), this_is_task=False):
        nonlocal used_src, used_tgt, used_inline

        if isinstance(x, list):
            return [walk(v, side, parts, False) for v in x]
        if not isinstance(x, dict):
            return x

        out = {}
        for k, v in list(x.items()):
            lk = str(k).lower()

            if strip_fault and any(tok in lk for tok in ("fault", "inject", "crash")):
                continue

            if lk == "tasks":
                if isinstance(v, list) and v:
                    item = walk(v[0], None, parts + (k,), True)
                    out[k] = [item]
                    continue
                if isinstance(v, dict) and v:
                    first_key = next(iter(v))
                    item = walk(v[first_key], None, parts + (k,), True)
                    if isinstance(first_key, str) and first_key and not any(c in first_key for c in "/\\."):
                        out[k] = {task_id: item}
                    else:
                        out[k] = {first_key: item}
                    continue

            new_side = side
            if "source" in lk or lk.startswith("input") or "src" in lk:
                new_side = "source"
            elif "target" in lk or "dest" in lk or lk.startswith("output"):
                new_side = "target"

            if isinstance(v, dict):
                child_task = lk in ("task",) or this_is_task and lk in ("task",)
                out[k] = walk(v, new_side, parts + (k,), child_task)
                continue

            if isinstance(v, list):
                if (new_side == "source" or (len(parts) == 0 and lk in ("records", "items", "entries"))) \
                        and lk in ("records", "items", "entries", "rows", "data", "source", "input") \
                        and records is not None:
                    out[k] = json.loads(json.dumps(records, ensure_ascii=False))
                    used_inline = True
                    continue
                out[k] = walk(v, new_side, parts + (k,), False)
                continue

            if isinstance(v, str):
                is_task_ctx = this_is_task or len(parts) == 0
                if lk in ("task_id", "taskid") or (lk == "id" and is_task_ctx):
                    out[k] = task_id
                    continue

                plugin_key = any(t in lk for t in ("plugin", "adapter", "provider", "connector", "driver")) \
                             or lk in ("type", "kind")

                if lk in ("source", "target", "input", "output", "src", "dest", "destination"):
                    if v in known_plugins:
                        if new_side == "source" and source_plugin:
                            out[k] = source_plugin
                        elif new_side == "target" and target_plugin:
                            out[k] = target_plugin
                        else:
                            out[k] = v
                        continue
                    if new_side in ("source", "target"):
                        if new_side == "source":
                            out[k] = src_s
                            used_src = True
                        else:
                            out[k] = tgt_s
                            used_tgt = True
                        continue

                if plugin_key and new_side in ("source", "target"):
                    if new_side == "source" and source_plugin:
                        out[k] = source_plugin
                        continue
                    if new_side == "target" and target_plugin:
                        out[k] = target_plugin
                        continue

                if new_side in ("source", "target") and any(
                        t in lk for t in ("path", "file", "filename", "directory", "dir")):
                    if new_side == "source":
                        out[k] = src_s
                        used_src = True
                    else:
                        out[k] = tgt_s
                        used_tgt = True
                    continue

                out[k] = v
                continue

            out[k] = v
        return out

    adapted = walk(obj, None, (), False)
    if not adapted or not used_tgt or not (used_src or used_inline):
        return None
    return adapted, used_src, used_inline, used_tgt

def clone_config(base_cfg, replacement_map):
    def rec(x):
        if isinstance(x, dict):
            out = {}
            for k, v in x.items():
                nk = replacement_map.get(k, k) if isinstance(k, str) else k
                out[nk] = rec(v)
            return out
        if isinstance(x, list):
            return [rec(v) for v in x]
        if isinstance(x, str):
            return replacement_map.get(x, x)
        return x
    return rec(json.loads(json.dumps(base_cfg, ensure_ascii=False)))

def markers_for(n, prefix="ACCVAL"):
    return [f"{prefix}{i:04d}" for i in range(1, n + 1)]

def record_object(shape, idx, marker):
    rid = f"rec-{idx:04d}"
    if shape == "rich":
        return {
            "id": rid, "key": rid, "pk": rid, "record_id": rid, "name": rid,
            "value": marker, "data": marker, "payload": marker,
            "content": marker, "text": marker,
        }
    if shape == "id_value":
        return {"id": rid, "value": marker}
    if shape == "id_data":
        return {"id": rid, "data": marker}
    if shape == "key_value":
        return {"key": rid, "value": marker}
    if shape == "primary_payload":
        return {"primary_key": rid, "payload": marker}
    return {"id": rid, "value": marker}

def objects_for_format(fmt, n):
    prefix = "ACCVAL"
    mks = markers_for(n, prefix)
    shape = fmt.get("shape", "id_value")
    if fmt["kind"] in ("txt_marker",):
        return mks
    if fmt["kind"] in ("txt_kv",):
        return [f"rec-{i+1:04d}\t{m}" for i, m in enumerate(mks)]
    if fmt["kind"] == "csv":
        return [record_object("id_value", i + 1, m) for i, m in enumerate(mks)]
    if shape == "string":
        return mks
    return [record_object(shape, i + 1, m) for i, m in enumerate(mks)]

def write_source_file(path, fmt, n=5):
    objs = objects_for_format(fmt, n)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    kind = fmt["kind"]
    if kind == "jsonl":
        with open(path, "w", encoding="utf-8") as f:
            for o in objs:
                f.write(json.dumps(o, ensure_ascii=False) + "\n")
    elif kind == "json_array":
        with open(path, "w", encoding="utf-8") as f:
            json.dump(objs, f, ensure_ascii=False)
    elif kind == "json_records_wrapper":
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"records": objs}, f, ensure_ascii=False)
    elif kind == "csv":
        with open(path, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["id", "value", "data", "payload"])
            for i, m in enumerate(markers_for(n), 1):
                w.writerow([f"rec-{i:04d}", m, m, m])
    elif kind == "txt_kv":
        with open(path, "w", encoding="utf-8") as f:
            for i, m in enumerate(markers_for(n), 1):
                f.write(f"rec-{i:04d}\t{m}\n")
    else:
        with open(path, "w", encoding="utf-8") as f:
            for m in markers_for(n):
                f.write(m + "\n")
    return markers_for(n)

FORMATS = [
    {"name": "jsonl_rich", "ext": ".jsonl", "kind": "jsonl", "shape": "rich"},
    {"name": "jsonl_id_value", "ext": ".jsonl", "kind": "jsonl", "shape": "id_value"},
    {"name": "jsonl_id_data", "ext": ".jsonl", "kind": "jsonl", "shape": "id_data"},
    {"name": "json_array_rich", "ext": ".json", "kind": "json_array", "shape": "rich"},
    {"name": "json_array_simple", "ext": ".json", "kind": "json_array", "shape": "id_value"},
    {"name": "json_records_wrapper", "ext": ".json", "kind": "json_records_wrapper", "shape": "id_value"},
    {"name": "json_strings", "ext": ".json", "kind": "json_array", "shape": "string"},
    {"name": "csv", "ext": ".csv", "kind": "csv", "shape": "id_value"},
    {"name": "txt_marker", "ext": ".txt", "kind": "txt_marker", "shape": "string"},
    {"name": "txt_kv", "ext": ".txt", "kind": "txt_kv", "shape": "string"},
]

def flatten_json_records(x):
    if isinstance(x, list):
        return x
    if isinstance(x, dict):
        for k in ("records", "items", "rows", "entries", "results", "data"):
            if k in x:
                v = x[k]
                if isinstance(v, list):
                    return v
                if isinstance(v, dict) and len(v) > 0:
                    return list(v.values())
        for v in x.values():
            if isinstance(v, list) and len(v) > 0:
                return v
        return [x]
    return [x]

def read_records_from_text(text):
    s = text.strip()
    if not s:
        return []
    try:
        return flatten_json_records(json.loads(s))
    except Exception:
        pass
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    parsed = []
    all_json = True
    for ln in lines:
        try:
            parsed.extend(flatten_json_records(json.loads(ln)))
        except Exception:
            all_json = False
            break
    if all_json and parsed:
        return parsed
    return lines

def inspect_target(target_path, expected_markers):
    target_path = Path(target_path)
    if not target_path.exists():
        return {"exists": False, "count": 0, "ok": False, "duplicated": False, "missing": expected_markers[:]}
    records = []
    try:
        if target_path.is_dir():
            for p in sorted(target_path.rglob("*")):
                if p.is_file():
                    txt = read_text_safe(p)
                    if txt.strip():
                        records.extend(read_records_from_text(txt))
        else:
            txt = read_text_safe(target_path)
            records = read_records_from_text(txt)
    except Exception:
        records = []

    marker_hits = {}
    data_count = 0
    for idx, rec in enumerate(records):
        if isinstance(rec, str):
            s = rec
        else:
            try:
                s = json.dumps(rec, ensure_ascii=False)
            except Exception:
                s = str(rec)
        found = []
        for m in expected_markers:
            if m in s:
                found.append(m)
        if found:
            data_count += 1
            for m in found:
                marker_hits.setdefault(m, []).append(idx)

    duplicated = any(len(v) > 1 for v in marker_hits.values())
    missing = [m for m in expected_markers if m not in marker_hits]
    ok = data_count == len(expected_markers) and not missing and not duplicated
    return {
        "exists": True,
        "count": data_count,
        "ok": ok,
        "duplicated": duplicated,
        "missing": missing,
    }

def scan_registry_names(pkg_dir):
    mapping = {}
    module_stems = []
    common_words = {"register", "register_plugin", "plugin", "adapter", "source", "target", "file"}
    pending_regs = []
    class_owner = {}
    for py in sorted(Path(pkg_dir).rglob("*.py")):
        if "__pycache__" in py.parts:
            continue
        rel = py.relative_to(pkg_dir)
        module_stems.append(py.stem)
        txt = read_text_safe(py)
        if not txt:
            continue
        try:
            tree = ast.parse(txt)
        except Exception:
            continue

        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                class_owner.setdefault(node.name, py)

        local_names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fname = ""
                if isinstance(node.func, ast.Name):
                    fname = node.func.id
                elif isinstance(node.func, ast.Attribute):
                    fname = node.func.attr
                low = fname.lower()
                if "register" in low or "plugin" in low or "adapter" in low:
                    str_args = []
                    class_arg = None
                    for arg in node.args:
                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                            str_args.append(arg.value)
                        elif isinstance(arg, ast.Name):
                            class_arg = arg.id
                        elif isinstance(arg, ast.Attribute):
                            class_arg = arg.attr
                    for arg in node.args:
                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                            v = arg.value
                            if re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", v) and v.lower() not in common_words:
                                local_names.add(v)
                    if str_args and class_arg:
                        for v in str_args:
                            if re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", v) and v.lower() not in common_words:
                                pending_regs.append((v, class_arg))
                    for kw in node.keywords:
                        if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                            v = kw.value.value
                            if re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", v) and v.lower() not in common_words:
                                local_names.add(v)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                val = node.value
                if isinstance(val, ast.Constant) and isinstance(val.value, str):
                    for t in targets:
                        nm = ""
                        if isinstance(t, ast.Name):
                            nm = t.id.lower()
                        elif isinstance(t, ast.Attribute):
                            nm = t.attr.lower()
                        if any(x in nm for x in ("plugin", "adapter", "kind", "name", "type", "id")):
                            v = val.value
                            if re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", v) and v.lower() not in common_words:
                                local_names.add(v)
            elif isinstance(node, ast.Dict):
                for k, v in zip(node.keys, node.values):
                    if isinstance(k, ast.Constant) and isinstance(k.value, str) and \
                            isinstance(v, (ast.Name, ast.Attribute, ast.Constant)):
                        vv = k.value
                        if re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", vv) and vv.lower() not in common_words:
                            local_names.add(vv)

        for nm in local_names:
            mapping.setdefault(nm, set()).add(py)
    for nm, cname in pending_regs:
        owner = class_owner.get(cname)
        if owner is not None:
            mapping.setdefault(nm, set()).add(owner)
    return mapping, sorted(set(module_stems))

def get_known_plugins(registry_map, module_stems):
    names = set(registry_map.keys())
    for s in module_stems:
        if re.fullmatch(r"[A-Za-z0-9_.-]{2,40}", s) and not s.startswith("_"):
            names.add(s)
    names.update({
        "local_file", "local", "file", "filesystem", "fs", "jsonl", "json",
        "mock", "memory", "in_memory", "local_source", "local_target",
        "file_source", "file_target", "jsonl_file", "json_file"
    })
    return names

def plugin_pairs(registry_map, module_stems):
    names = []
    for n in sorted(set(list(registry_map.keys()) + module_stems)):
        low = n.lower()
        if low in ("__init__", "__main__", "base", "contracts", "registry", "errors", "models"):
            continue
        if re.fullmatch(r"[A-Za-z0-9_.-]{2,50}", n):
            names.append(n)

    def source_rank(n):
        l = n.lower()
        score = 0
        if "source" in l or "read" in l or "input" in l:
            score -= 5
        if "local" in l or "file" in l or "json" in l:
            score -= 2
        if "target" in l or "write" in l or "sink" in l:
            score += 5
        if "error" in l or "fail" in l:
            score += 8
        return score

    def target_rank(n):
        l = n.lower()
        score = 0
        if "target" in l or "write" in l or "sink" in l or "output" in l:
            score -= 5
        if "local" in l or "file" in l or "json" in l:
            score -= 2
        if "source" in l or "read" in l or "input" in l:
            score += 5
        if "error" in l or "fail" in l:
            score += 8
        return score

    srcs = sorted(names, key=source_rank)[:4] + ["local_file", "file", "local", "jsonl"]
    tgts = sorted(names, key=target_rank)[:4] + ["local_file", "file", "local", "jsonl"]
    pairs = []
    seen = set()
    for s in srcs:
        for t in tgts[:3]:
            if (s, t) not in seen:
                seen.add((s, t))
                pairs.append((s, t))
            if len(pairs) >= 6:
                break
        if len(pairs) >= 6:
            break
    if not pairs:
        pairs = [("local_file", "local_file"), ("file", "file")]
    return pairs

def build_generated_config(gen_id, sp, tp, src, tgt, tid, records):
    if gen_id == "v1_paths_schema":
        return {"schema_version": 1, "task_id": tid, "source_path": str(src), "target_path": str(tgt)}
    if gen_id == "v1_src_tgt_schema":
        return {"schema_version": 1, "task_id": tid, "source": str(src), "target": str(tgt)}
    if gen_id == "v1_paths_version":
        return {"version": 1, "task_id": tid, "source_file": str(src), "target_file": str(tgt)}
    if gen_id == "v1_type_string":
        return {"schema_version": 1, "task_id": tid, "source_type": sp, "source": str(src),
                "target_type": tp, "target": str(tgt)}
    if gen_id == "v1_plugin_flat":
        return {"schema_version": 1, "task_id": tid, "source_plugin": sp, "source_path": str(src),
                "target_plugin": tp, "target_path": str(tgt)}
    if gen_id == "v1_adapter_flat":
        return {"schema_version": 1, "task_id": tid, "source_adapter": sp, "source_path": str(src),
                "target_adapter": tp, "target_path": str(tgt)}
    if gen_id == "v1_inline_records":
        return {"schema_version": 1, "task_id": tid, "source_plugin": sp, "source_records": records,
                "target_plugin": tp, "target_path": str(tgt)}
    if gen_id == "v2_tasks_plugin":
        return {"schema_version": 2, "tasks": [
            {"id": tid, "source": {"plugin": sp, "path": str(src)},
             "target": {"plugin": tp, "path": str(tgt)}}]}
    if gen_id == "v2_tasks_adapter":
        return {"schema_version": 2, "tasks": [
            {"id": tid, "source": {"adapter": sp, "path": str(src)},
             "target": {"adapter": tp, "path": str(tgt)}}]}
    if gen_id == "v2_tasks_type":
        return {"schema_version": 2, "tasks": [
            {"id": tid, "source": {"type": sp, "path": str(src)},
             "target": {"type": tp, "path": str(tgt)}}]}
    if gen_id == "v2_tasks_inline":
        return {"schema_version": 2, "tasks": [
            {"id": tid, "source": {"plugin": sp, "records": records},
             "target": {"plugin": tp, "path": str(tgt)}}]}
    if gen_id == "v2_tasks_dict":
        return {"schema_version": 2, "tasks": {
            tid: {"source": {"plugin": sp, "path": str(src)},
                  "target": {"plugin": tp, "path": str(tgt)}}}}
    if gen_id == "v2_single_nested":
        return {"schema_version": 2, "task_id": tid,
                "source": {"type": sp, "path": str(src)},
                "target": {"type": tp, "path": str(tgt)}}
    if gen_id == "v2_no_plugin":
        return {"schema_version": 2, "tasks": [
            {"id": tid, "source": {"path": str(src)}, "target": {"path": str(tgt)}}]}
    return None

def build_spec_config(spec, src, tgt, tid, records, known_plugins):
    if spec["type"] == "template":
        adapted = adapt_config(
            spec["obj"], src, tgt, tid, records=records,
            source_plugin=None, target_plugin=None,
            known_plugins=known_plugins, strip_fault=True
        )
        return adapted[0] if adapted else None
    if spec["type"] == "gen":
        return build_generated_config(spec["id"], spec.get("sp"), spec.get("tp"),
                                      src, tgt, tid, records)
    return None

def write_json_file(path, obj):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, sort_keys=True)

def order_formats(formats, hint_ext):
    if not hint_ext:
        return list(formats)
    return sorted(formats, key=lambda f: 0 if f["ext"] == hint_ext else 1)

def discover_valid_config(root, specs, known_plugins, tid, state_suffixes,
                          formats=None, target_n=5, timeout=12):
    formats = formats or FORMATS
    marker_list = markers_for(target_n)
    for suffix in state_suffixes:
        for si, spec in enumerate(specs):
            hint = spec.get("hint_ext", "")
            for fmt in order_formats(formats, hint):
                try:
                    attempt = Path(tempfile.mkdtemp(prefix="cfg_try_"))
                    src = attempt / ("source" + fmt["ext"])
                    tgt_ext = spec.get("hint_tgt_ext") if spec.get("hint_tgt_ext") else fmt["ext"]
                    tgt = attempt / ("target" + tgt_ext)
                    write_source_file(src, fmt, target_n)
                    records = objects_for_format(fmt, target_n)
                    cfg = build_spec_config(spec, src, tgt, tid, records, known_plugins)
                    if not isinstance(cfg, dict):
                        continue
                    cfg_path = attempt / "config.json"
                    write_json_file(cfg_path, cfg)
                    state_path = attempt / ("state" + suffix)
                    r = run_cli(root, ["run", "--config", str(cfg_path), "--state", str(state_path), "--once"],
                                timeout=timeout)
                    if r.returncode != 0:
                        continue
                    insp = inspect_target(tgt, marker_list)
                    if not insp["ok"]:
                        continue
                    return {
                        "cfg": cfg,
                        "cfg_path": cfg_path,
                        "src": src,
                        "tgt": tgt,
                        "state": state_path,
                        "state_suffix": suffix,
                        "spec": spec,
                        "fmt": fmt,
                        "tid": tid,
                        "attempt_dir": attempt,
                        "run_result": r,
                    }
                except Exception:
                    continue
    return None

def collect_state_versions_and_statuses(state_path):
    versions = set()
    statuses = []

    def rec(obj, depth=0, inherited_tid=None):
        if isinstance(obj, dict):
            tid = inherited_tid
            for k in ("task_id", "taskid", "id", "name"):
                if k in obj and isinstance(obj[k], str) and obj[k] in ("A", "B"):
                    tid = obj[k]
            status = None
            for k in ("status", "state"):
                if k in obj and isinstance(obj[k], str):
                    status = obj[k].lower()
            if tid in ("A", "B") and status:
                statuses.append((tid, status))
            for k, v in obj.items():
                kl = str(k).lower()
                if ("schema" in kl) or (kl == "version" and depth <= 1):
                    if isinstance(v, int):
                        versions.add(v)
                    elif isinstance(v, str) and v.strip().isdigit():
                        versions.add(int(v.strip()))
                child_tid = k if k in ("A", "B") else tid
                rec(v, depth + 1, child_tid)
        elif isinstance(obj, list):
            for v in obj:
                rec(v, depth + 1, inherited_tid)

    p = Path(state_path)
    if not p.exists():
        return versions, statuses

    files = []
    if p.is_dir():
        files = [q for q in p.rglob("*") if q.is_file() and not q.name.endswith(("-wal", "-shm"))]
    else:
        files = [p]

    for f in files:
        try:
            raw = f.read_bytes()
        except Exception:
            continue
        if raw.startswith(b"SQLite format 3\x00"):
            try:
                con = sqlite3.connect(f"file:{f}?mode=ro", uri=True)
                cur = con.cursor()
                tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
                for t in tables:
                    try:
                        cols = [r[1] for r in cur.execute(f"PRAGMA table_info('{t}')").fetchall()]
                        rows = cur.execute(f"SELECT * FROM '{t}'").fetchall()
                    except Exception:
                        continue
                    for row in rows:
                        d = {cols[i]: row[i] for i in range(min(len(cols), len(row)))}
                        rec(d, 1, None)
                        vals = [str(x) for x in row if x is not None]
                        for target_id in ("A", "B"):
                            if any(x == target_id for x in vals):
                                for v in vals:
                                    vl = v.lower()
                                    if vl in ("failed", "done", "running", "pending"):
                                        statuses.append((target_id, vl))
                con.close()
            except Exception:
                pass
        else:
            txt = raw.decode("utf-8", errors="replace").strip()
            if not txt:
                continue
            try:
                obj = json.loads(txt)
                rec(obj, 0, None)
            except Exception:
                for ln in txt.splitlines():
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        rec(json.loads(ln), 0, None)
                    except Exception:
                        pass

    return versions, statuses

def declared_state_version(pkg_dir):
    found = set()
    if not pkg_dir:
        return found
    pat = re.compile(r"(?:STATE_SCHEMA_VERSION|state_schema_version|STATE_STORE_VERSION|STATE_VERSION)\s*[:=]\s*(\d+)")
    for py in Path(pkg_dir).rglob("*.py"):
        txt = read_text_safe(py)
        for m in pat.finditer(txt):
            try:
                found.add(int(m.group(1)))
            except Exception:
                pass
    return found

def get_side_plugin(cfg, known_plugins, side):
    result = [None]
    def rec(x, cur_side=None):
        if result[0]:
            return
        if isinstance(x, dict):
            for k, v in x.items():
                lk = str(k).lower()
                ns = cur_side
                if "source" in lk or lk.startswith("input") or "src" in lk:
                    ns = "source"
                elif "target" in lk or "dest" in lk or lk.startswith("output"):
                    ns = "target"
                if isinstance(v, str) and ns == side:
                    plugin_key = any(t in lk for t in ("plugin", "adapter", "provider", "connector", "driver")) \
                                 or lk in ("type", "kind")
                    if plugin_key or (lk in ("source", "target", "input", "output") and v in known_plugins):
                        if v in known_plugins or not known_plugins:
                            result[0] = v
                            return
                elif isinstance(v, (dict, list)):
                    rec(v, ns)
        elif isinstance(x, list):
            for v in x:
                rec(v, cur_side)
    rec(cfg, None)
    return result[0]

def replace_plugin_value(cfg, old, new, side):
    count = [0]
    def rec(x, cur_side=None):
        if isinstance(x, dict):
            out = {}
            for k, v in x.items():
                lk = str(k).lower()
                ns = cur_side
                if "source" in lk or lk.startswith("input") or "src" in lk:
                    ns = "source"
                elif "target" in lk or "dest" in lk or lk.startswith("output"):
                    ns = "target"
                if isinstance(v, str) and ns == side and v == old:
                    plugin_key = any(t in lk for t in ("plugin", "adapter", "provider", "connector", "driver")) \
                                 or lk in ("type", "kind", "source", "target", "input", "output")
                    if plugin_key:
                        out[k] = new
                        count[0] += 1
                        continue
                out[k] = rec(v, ns)
            return out
        if isinstance(x, list):
            return [rec(v, cur_side) for v in x]
        return x
    new_cfg = rec(cfg, None)
    return new_cfg, count[0]

def replace_source_records(cfg, records):
    count = [0]
    def rec(x, side=None):
        if isinstance(x, dict):
            out = {}
            for k, v in x.items():
                lk = str(k).lower()
                ns = side
                if "source" in lk or lk.startswith("input") or "src" in lk:
                    ns = "source"
                elif "target" in lk or "dest" in lk or lk.startswith("output"):
                    ns = "target"
                if ns == "source" and lk in ("records", "items", "entries", "rows") and isinstance(v, list):
                    out[k] = json.loads(json.dumps(records, ensure_ascii=False))
                    count[0] += 1
                else:
                    out[k] = rec(v, ns)
            return out
        if isinstance(x, list):
            return [rec(v, side) for v in x]
        return x
    return rec(cfg, None), count[0]

def build_fault_variants(pkg_dir):
    variants = []
    seen = set()

    def add(obj, loc="top"):
        key = loc + ":" + json.dumps(obj, sort_keys=True, ensure_ascii=False)
        if key not in seen:
            seen.add(key)
            variants.append({"cfg_patch": obj, "loc": loc})

    common_flat_keys = [
        "fault_after_record", "fault_after_records", "fault_after", "fault_at_record",
        "fail_after_record", "fail_after", "crash_after_record", "crash_after",
        "inject_fault_after", "fault_record"
    ]
    for k in common_flat_keys:
        add({k: 3}, "top")
        add({k: 3}, "task")

    common_nested_keys = ["fault_injection", "fault", "inject_fault", "crash_injection", "debug_fault"]
    common_objs = [
        {"point": "after_write_before_checkpoint", "after_records": 3},
        {"point": "after_write", "after_records": 3},
        {"at": "after_write", "record": 3},
        {"stage": "after_write_before_checkpoint", "record": 3},
        {"when": "after_write", "count": 3},
        {"type": "after_write_before_checkpoint", "after": 3},
        {"event": "write", "before": "checkpoint", "after_records": 3},
        {"after_write": 3, "before_checkpoint": True},
        {"after_records": 3, "before": "checkpoint"},
        {"after": 3, "point": "before_checkpoint"},
    ]
    for k in common_nested_keys:
        for obj in common_objs[:6]:
            add({k: obj}, "top")
            add({k: obj}, "task")

    fault_keys = set()
    point_values = set()
    if pkg_dir:
        for py in Path(pkg_dir).rglob("*.py"):
            txt = read_text_safe(py)
            if not txt:
                continue
            for m in re.finditer(r"[\"']([A-Za-z0-9_.-]*(?:fault|inject|crash)[A-Za-z0-9_.-]*)[\"']", txt):
                fault_keys.add(m.group(1))
            for m in re.finditer(r"\b([a-zA-Z_][a-zA-Z0-9_]*(?:fault|inject|crash)[a-zA-Z0-9_]*)\b", txt):
                fault_keys.add(m.group(1))
            for m in re.finditer(r"[\"']([A-Za-z0-9_.:-]*(?:after|before)[A-Za-z0-9_.:-]*(?:write|record|checkpoint|commit)[A-Za-z0-9_.:-]*)[\"']", txt, re.I):
                point_values.add(m.group(1))
    point_values.update(["after_write_before_checkpoint", "after_write", "before_checkpoint", "after_record_write"])

    for k in sorted(fault_keys)[:30]:
        lk = k.lower()
        if any(t in lk for t in ("after", "record", "count")) and "point" not in lk and "stage" not in lk:
            add({k: 3}, "top")
            add({k: 3}, "task")
        elif any(t in lk for t in ("fault", "inject", "crash")):
            for pv in sorted(point_values)[:3]:
                add({k: {"point": pv, "after_records": 3}}, "top")
                add({k: {"point": pv, "after": 3}}, "task")

    for pv in sorted(point_values)[:4]:
        for ptkey in ("point", "stage", "at", "when", "event", "type"):
            for ck in ("after_records", "record", "after", "count", "at_record", "index"):
                add({"fault_injection": {ptkey: pv, ck: 3}}, "top")
                if len(variants) > 70:
                    break
            if len(variants) > 70:
                break
        if len(variants) > 70:
            break

    return variants[:90]

def apply_fault_patch(cfg, patch, loc):
    new_cfg = json.loads(json.dumps(cfg, ensure_ascii=False))
    targets = []
    if loc == "task":
        if isinstance(new_cfg.get("tasks"), list):
            for t in new_cfg["tasks"]:
                if isinstance(t, dict):
                    targets.append(t)
        elif isinstance(new_cfg.get("tasks"), dict):
            for t in new_cfg["tasks"].values():
                if isinstance(t, dict):
                    targets.append(t)
        elif isinstance(new_cfg.get("task"), dict):
            targets.append(new_cfg["task"])
    if loc == "top" or not targets:
        targets = [new_cfg]
    for t in targets:
        for k, v in patch.items():
            t[k] = json.loads(json.dumps(v, ensure_ascii=False))
    return new_cfg

def transform_plugin_module(source_text, selected_name, new_selected, prefix, failing=False):
    try:
        tree = ast.parse(source_text)
    except Exception:
        return None

    names = set([selected_name])
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            v = node.value
            if re.fullmatch(r"[A-Za-z0-9_.-]{2,50}", v):
                names.add(v)

    mapping = {}
    for nm in names:
        if nm == selected_name:
            mapping[nm] = new_selected
        elif nm and nm != selected_name:
            safe = re.sub(r"[^A-Za-z0-9_]", "_", nm)
            mapping[nm] = f"{prefix}{safe}"

    selected_changed = [False]

    class Trans(ast.NodeTransformer):
        def visit_Call(self, node):
            fname = ""
            if isinstance(node.func, ast.Name):
                fname = node.func.id
            elif isinstance(node.func, ast.Attribute):
                fname = node.func.attr
            lf = fname.lower()
            if "register" in lf or "plugin" in lf or "adapter" in lf:
                for i, arg in enumerate(node.args):
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value in mapping:
                        old = arg.value
                        node.args[i] = ast.copy_location(ast.Constant(mapping[old]), arg)
                        if old == selected_name:
                            selected_changed[0] = True
                for kw in node.keywords:
                    if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str) \
                            and kw.value.value in mapping:
                        old = kw.value.value
                        kw.value = ast.copy_location(ast.Constant(mapping[old]), kw.value)
                        if old == selected_name:
                            selected_changed[0] = True
            return self.generic_visit(node)

        def visit_Assign(self, node):
            for t in node.targets:
                nm = ""
                if isinstance(t, ast.Name):
                    nm = t.id.lower()
                elif isinstance(t, ast.Attribute):
                    nm = t.attr.lower()
                if any(x in nm for x in ("plugin", "adapter", "kind", "name", "type", "id")):
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str) \
                            and node.value.value in mapping:
                        old = node.value.value
                        node.value = ast.copy_location(ast.Constant(mapping[old]), node.value)
                        if old == selected_name:
                            selected_changed[0] = True
            return self.generic_visit(node)

        def visit_AnnAssign(self, node):
            t = node.target
            nm = ""
            if isinstance(t, ast.Name):
                nm = t.id.lower()
            elif isinstance(t, ast.Attribute):
                nm = t.attr.lower()
            if any(x in nm for x in ("plugin", "adapter", "kind", "name", "type", "id")):
                if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str) \
                        and node.value.value in mapping:
                    old = node.value.value
                    node.value = ast.copy_location(ast.Constant(mapping[old]), node.value)
                    if old == selected_name:
                        selected_changed[0] = True
            return self.generic_visit(node)

        def visit_Dict(self, node):
            for i, (k, v) in enumerate(zip(node.keys, node.values)):
                if isinstance(k, ast.Constant) and isinstance(k.value, str) and k.value in mapping \
                        and isinstance(v, (ast.Name, ast.Attribute)):
                    old = k.value
                    node.keys[i] = ast.copy_location(ast.Constant(mapping[old]), k)
                    if old == selected_name:
                        selected_changed[0] = True
            return self.generic_visit(node)

    tree = Trans().visit(tree)
    ast.fix_missing_locations(tree)

    if not selected_changed[0]:
        new_text = source_text.replace(f'"{selected_name}"', f'"{new_selected}"').replace(
            f"'{selected_name}'", f"'{new_selected}'"
        )
        if new_text != source_text:
            selected_changed[0] = True
            try:
                tree = ast.parse(new_text)
            except Exception:
                return None

    if failing:
        method_names = [
            "read", "fetch", "pull", "load", "scan", "get_records", "read_records",
            "iter_records", "open", "execute", "__iter__"
        ]

        def mk_method(mname):
            args = ast.arguments(
                posonlyargs=[],
                args=[ast.arg(arg="self")],
                vararg=ast.arg(arg="args"),
                kwonlyargs=[],
                kw_defaults=[],
                kwarg=ast.arg(arg="kwargs"),
                defaults=[]
            )
            body = [
                ast.Raise(
                    exc=ast.Call(
                        func=ast.Name(id="RuntimeError", ctx=ast.Load()),
                        args=[ast.Constant(value="acceptance injected plugin failure")],
                        keywords=[]
                    ),
                    cause=None
                )
            ]
            return ast.FunctionDef(name=mname, args=args, body=body, decorator_list=[], returns=None)

        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                for mname in method_names:
                    fn = mk_method(mname)
                    ast.copy_location(fn, node)
                    ast.fix_missing_locations(fn)
                    node.body.append(fn)

    if not selected_changed[0]:
        has_class = any(isinstance(n, ast.ClassDef) for n in ast.walk(tree))
        if not has_class:
            return None
    try:
        return ast.unparse(tree)
    except Exception:
        return None

def build_plugin_copy(project_root, pkg_dir, selected_plugin, registry_map):
    def _pick(files):
        cands = sorted(files)
        for f in cands:
            try:
                t = ast.parse(read_text_safe(f) or "")
                if any(isinstance(n, ast.ClassDef) for n in t.body):
                    return f
            except Exception:
                continue
        return cands[0] if cands else None

    chosen_file = None
    if selected_plugin and selected_plugin in registry_map:
        files = sorted(registry_map[selected_plugin])
        if files:
            chosen_file = _pick(files)
    if chosen_file is None:
        for name, files in registry_map.items():
            if selected_plugin and name == selected_plugin:
                chosen_file = _pick(files)
                break
    if chosen_file is None:
        all_files = []
        for py in Path(pkg_dir).rglob("*.py"):
            rel = str(py).lower()
            if "plugin" in rel or "adapter" in rel:
                if py.name != "__init__.py":
                    all_files.append(py)
        if all_files:
            chosen_file = sorted(all_files)[0]
    if chosen_file is None:
        return None

    chosen_file = Path(chosen_file)
    pkg_dir = Path(pkg_dir)
    try:
        chosen_file.relative_to(pkg_dir)
    except ValueError:
        parts = chosen_file.parts
        if "synccore" in parts:
            idx = len(parts) - 1 - list(reversed(parts)).index("synccore")
            cand = pkg_dir.joinpath(*parts[idx + 1:])
            if cand.exists():
                chosen_file = cand
            elif (pkg_dir / chosen_file.name).exists():
                chosen_file = pkg_dir / chosen_file.name
        elif (pkg_dir / chosen_file.name).exists():
            chosen_file = pkg_dir / chosen_file.name

    source_text = read_text_safe(chosen_file)
    if not source_text:
        return None

    work_mod_name = "_accept_test_plugin"
    fail_mod_name = "_accept_test_fail_plugin"
    work_path = chosen_file.parent / (work_mod_name + ".py")
    fail_path = chosen_file.parent / (fail_mod_name + ".py")

    work_text = transform_plugin_module(
        source_text, selected_plugin, "test_source_plugin", "acceptw_", failing=False
    )
    fail_text = transform_plugin_module(
        source_text, selected_plugin, "test_failing_source_plugin", "acceptf_", failing=True
    )
    if work_text is None or fail_text is None:
        return None

    work_path.write_text(work_text + "\n", encoding="utf-8")
    fail_path.write_text(fail_text + "\n", encoding="utf-8")

    work_dotted = dotted_from_file(work_path, pkg_dir)
    fail_dotted = dotted_from_file(fail_path, pkg_dir)

    try:
        with open(chosen_file, "a", encoding="utf-8") as f:
            f.write(f"\nimport {work_dotted}\nimport {fail_dotted}\n")
    except Exception:
        return None

    class_name = None
    try:
        tree = ast.parse(source_text)
        classes = [n.name for n in tree.body if isinstance(n, ast.ClassDef)]
        for c in classes:
            if "source" in c.lower() or "plugin" in c.lower():
                class_name = c
                break
        if not class_name and classes:
            class_name = classes[0]
    except Exception:
        pass

    return {
        "original_plugin_module": chosen_file,
        "work_module": work_dotted,
        "fail_module": fail_dotted,
        "work_plugin_name": "test_source_plugin",
        "fail_plugin_name": "test_failing_source_plugin",
        "work_plugin_ref": (f"{work_dotted}:{class_name}" if class_name else None),
        "fail_plugin_ref": (f"{fail_dotted}:{class_name}" if class_name else None),
    }

def parse_json_maybe(text):
    if not isinstance(text, str):
        return None
    s = text.strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except Exception:
        pass
    i = s.find("{")
    j = s.rfind("}")
    if i >= 0 and j > i:
        try:
            return json.loads(s[i:j + 1])
        except Exception:
            pass
    return None

def is_v2_config(obj):
    if not isinstance(obj, dict):
        return False
    v = get_version(obj)
    if v is not None and v != 2:
        return False
    if v == 2:
        return True
    return "tasks" in obj or (
        isinstance(obj.get("source"), dict) and isinstance(obj.get("target"), dict)
    )

def migration_commands(root):
    r = run_cli(root, ["--help"], timeout=12)
    text = combined(r)
    commands = []
    for m in re.finditer(r"\b([A-Za-z][A-Za-z0-9_-]*)\b", text):
        tok = m.group(1)
        if "migrat" in tok.lower():
            commands.append(tok)
    commands = list(dict.fromkeys(commands))[:3]

    if not commands:
        for top in ("config", "cfg"):
            rr = run_cli(root, [top, "--help"], timeout=10)
            tt = combined(rr)
            for m in re.finditer(r"\b([A-Za-z][A-Za-z0-9_-]*)\b", tt):
                tok = m.group(1)
                if "migrat" in tok.lower():
                    commands.append((top, tok))
    return commands

def get_help_flags(root, prefix):
    r = run_cli(root, list(prefix) + ["--help"], timeout=12)
    text = combined(r)
    flags = re.findall(r"--[A-Za-z0-9][A-Za-z0-9-]*", text)
    return list(dict.fromkeys(flags))

def discover_migration_runner(root, v1_bytes):
    commands = migration_commands(root)
    for cmd in commands[:4]:
        prefix = list(cmd) if isinstance(cmd, tuple) else [cmd]
        flags = get_help_flags(root, prefix)
        in_flags = [f for f in flags if any(x in f.lower() for x in ("input", "config", "source", "from"))]
        out_flags = [f for f in flags if any(x in f.lower() for x in ("output", "out", "dest", "target", "to"))]
        in_flags += ["--config", "--input", "-i"]
        out_flags += ["--output", "--out", "-o"]
        in_flags = list(dict.fromkeys(in_flags))
        out_flags = list(dict.fromkeys(out_flags))

        attempts = []
        for inf in in_flags[:5]:
            for outf in out_flags[:5]:
                attempts.append(("output", prefix + [inf, "{IN}", outf, "{OUT}"]))
        attempts.append(("positional2", prefix + ["{IN}", "{OUT}"]))
        for inf in in_flags[:4]:
            attempts.append(("positional_out_flag", prefix + [inf, "{IN}", "{OUT}"]))
            attempts.append(("inplace", prefix + [inf, "{IN}"]))
        attempts.append(("positional1", prefix + ["{IN}"]))

        for mode, arg_template in attempts[:80]:
            tmp = Path(tempfile.mkdtemp(prefix="mig_probe_"))
            inp = tmp / "config.json"
            outp = tmp / "migrated.json"
            inp.write_bytes(v1_bytes)
            args = []
            for a in arg_template:
                if a == "{IN}":
                    args.append(str(outp if mode == "inplace" else inp))
                elif a == "{OUT}":
                    args.append(str(outp))
                else:
                    args.append(a)
            r = run_cli(root, args, timeout=15)
            if r.returncode != 0:
                continue

            artifact_path = None
            artifact_bytes = None
            obj = None

            candidates = [outp, inp] + [p for p in tmp.iterdir() if p.is_file() and p not in (inp, outp)]
            for p in candidates:
                if not p.exists() or not p.is_file():
                    continue
                try:
                    b = p.read_bytes()
                    o = json.loads(b.decode("utf-8"))
                except Exception:
                    continue
                if is_v2_config(o):
                    artifact_path = p
                    artifact_bytes = b
                    obj = o
                    break
            if obj is None:
                o = parse_json_maybe(r.stdout)
                if is_v2_config(o):
                    artifact_bytes = (json.dumps(o, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
                    obj = o
                    artifact_path = None
            if obj is not None:
                return {
                    "prefix": prefix,
                    "mode": mode,
                    "arg_template": arg_template,
                    "artifact_path_used": artifact_path is not None,
                    "sample_obj": obj,
                }
    return None

def invoke_migration(root, runner, input_bytes, workdir):
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    inp = workdir / "config.json"
    outp = workdir / "migrated.json"
    inp.write_bytes(input_bytes)
    if outp.exists():
        try:
            outp.unlink()
        except Exception:
            pass
    args = []
    for a in runner["arg_template"]:
        if a == "{IN}":
            args.append(str(outp if runner["mode"] == "inplace" else inp))
        elif a == "{OUT}":
            args.append(str(outp))
        else:
            args.append(a)
    r = run_cli(root, args, timeout=15)
    if r.returncode != 0:
        return r, None, None
    candidates = [outp, inp] + [p for p in workdir.iterdir() if p.is_file() and p not in (inp, outp)]
    for p in candidates:
        if not p.exists() or not p.is_file():
            continue
        try:
            b = p.read_bytes()
            o = json.loads(b.decode("utf-8"))
        except Exception:
            continue
        if is_v2_config(o):
            return r, b, o
    o = parse_json_maybe(r.stdout)
    if is_v2_config(o):
        b = (json.dumps(o, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        return r, b, o
    return r, None, None

def scan_stdlib_only(pkg_dir):
    std = set(getattr(sys, "stdlib_module_names", set()))
    std.update({"__future__", "synccore", "builtins"})
    bad = set()
    for py in Path(pkg_dir).rglob("*.py"):
        if "__pycache__" in py.parts:
            continue
        txt = read_text_safe(py)
        if not txt:
            continue
        try:
            tree = ast.parse(txt)
        except Exception:
            bad.add(f"syntax:{py.name}")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    top = a.name.split(".")[0]
                    if top and top not in std and not top.startswith("_"):
                        bad.add(top)
            elif isinstance(node, ast.ImportFrom):
                if node.level and node.level > 0:
                    continue
                if node.module:
                    top = node.module.split(".")[0]
                    if top and top not in std and not top.startswith("_"):
                        bad.add(top)
    return bad

def find_docs_and_tests(root):
    root = Path(root)
    readme = None
    for p in root.iterdir():
        if p.is_file() and p.name.lower().startswith("readme"):
            readme = p
            break
    adr_files = []
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        low = str(p).lower()
        if any(x in p.parts for x in (".git", "__pycache__")):
            continue
        if ("adr" in p.name.lower() or "adr" in low or "decision" in p.name.lower()) and p.suffix.lower() in (".md", ".txt", ".rst"):
            adr_files.append(p)
    test_files = []
    for p in root.rglob("*.py"):
        if any(x in p.parts for x in (".git", "__pycache__")):
            continue
        if p.name.startswith("test_") or p.name.endswith("_test.py"):
            test_files.append(p)
    return readme, adr_files, test_files

def architecture_checks(root, pkg_dir):
    mods = list_package_modules(pkg_dir)
    r = run_cli(root, ["check-architecture"], timeout=20)
    add_check("architecture_check_returns_zero", r.returncode == 0, fail_msg(r))
    out = combined(r)
    low = out.lower()
    found_mods = [m for m in mods if len(m) >= 2 and m.lower() in low]
    direction_marker = bool(re.search(r"->|<-|→|←|depends|requires|依赖|导入|:\s*\[", out, re.I)) or \
                       bool(re.search(r"[\"'][A-Za-z0-9_.-]+[\"']\s*:\s*\[", out))
    add_check(
        "architecture_outputs_dependency_direction",
        bool(out) and direction_marker and len(found_mods) >= 2 or (bool(out) and direction_marker and len(mods) < 2),
        f"output={out[:500]}, found_modules={found_mods}, package_modules={sorted(mods)}"
    )

    # Violation injection
    violation_ok = False
    violation_detail = ""
    try:
        tmp = Path(tempfile.mkdtemp(prefix="arch_violation_"))
        proj = copy_project(root, tmp / "project")
        pkg2 = proj / "synccore"
        all_py = [p for p in pkg2.rglob("*.py") if "__pycache__" not in p.parts]
        core_files = [p for p in all_py if any("core" in x.lower() for x in p.relative_to(pkg2).parts)]
        core_files_non_init = [p for p in core_files if p.name != "__init__.py"]
        core_file = (core_files_non_init or core_files or [None])[0]

        plugin_files = [p for p in all_py if any("plugin" in x.lower() for x in p.relative_to(pkg2).parts)]
        if not plugin_files:
            plugin_files = [p for p in all_py if any("adapter" in x.lower() for x in p.relative_to(pkg2).parts)]
        plugin_files = [p for p in plugin_files if p != core_file]
        plugin_non_init = [p for p in plugin_files if p.name != "__init__.py"]
        plugin_file = (plugin_non_init or plugin_files or [None])[0]

        if core_file and plugin_file:
            plugin_dotted = dotted_from_file(plugin_file, pkg2)
            with open(core_file, "a", encoding="utf-8") as f:
                f.write(f"\nimport {plugin_dotted}\n")
            rv = run_cli(proj, ["check-architecture"], timeout=20)
            outv = combined(rv)
            lowv = outv.lower()
            core_tokens = {core_file.stem.lower(), "core"}
            plugin_tokens = {plugin_file.stem.lower(), "plugin", "plugins", "adapter", "adapters"}
            has_core = any(t and t in lowv for t in core_tokens)
            has_plugin = any(t and t in lowv for t in plugin_tokens)
            edge_word = any(w in lowv for w in ("->", "→", "violation", "违规", "forbidden", "越界", "import", "dependency", "依赖"))
            violation_ok = rv.returncode != 0 and has_core and has_plugin and edge_word
            violation_detail = f"path={plugin_dotted}, {fail_msg(rv)}, output={outv[:500]}"
        else:
            violation_detail = f"core_file={core_file}, plugin_file={plugin_file}"
    except Exception as e:
        violation_detail = str(e)
    add_check("architecture_detects_core_import_of_concrete_implementation", violation_ok, violation_detail)

    # Cycle injection
    cycle_ok = False
    cycle_detail = ""
    try:
        tmp = Path(tempfile.mkdtemp(prefix="arch_cycle_"))
        proj = copy_project(root, tmp / "project")
        pkg2 = proj / "synccore"
        groups = {}
        for p in pkg2.rglob("*.py"):
            if "__pycache__" in p.parts or p.name in ("__init__.py", "__main__.py"):
                continue
            groups.setdefault(p.parent, []).append(p)
        pair = None
        for parent, files in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            if len(files) >= 2:
                pair = sorted(files)[:2]
                break
        if pair is None:
            layer_dirs = [d for d in pkg2.rglob("*") if d.is_dir() and d.name != "__pycache__"]
            chosen_dir = sorted(layer_dirs)[0] if layer_dirs else pkg2
            a = chosen_dir / "_cycle_a.py"
            b = chosen_dir / "_cycle_b.py"
            a.write_text("pass\n", encoding="utf-8")
            b.write_text("pass\n", encoding="utf-8")
            pair = [a, b]
        a, b = pair
        da = dotted_from_file(a, pkg2)
        db = dotted_from_file(b, pkg2)
        with open(a, "a", encoding="utf-8") as f:
            f.write(f"\nimport {db}\n")
        with open(b, "a", encoding="utf-8") as f:
            f.write(f"\nimport {da}\n")
        rc = run_cli(proj, ["check-architecture"], timeout=20)
        outc = combined(rc)
        lowc = outc.lower()
        stems_present = (a.stem.lower() in lowc) and (b.stem.lower() in lowc)
        cycle_word = any(w in lowc for w in ("cycle", "循环", "ring", "circular"))
        edge_word = any(w in lowc for w in ("->", "→", "import", "edge", "边", "dependency", "依赖"))
        cycle_ok = rc.returncode != 0 and ((stems_present and (cycle_word or edge_word)) or
                                         (cycle_word and (a.stem.lower() in lowc or b.stem.lower() in lowc)))
        cycle_detail = f"{da} <-> {db}, {fail_msg(rc)}, output={outc[:500]}"
    except Exception as e:
        cycle_detail = str(e)
    add_check("architecture_detects_mutual_import_cycle", cycle_ok, cycle_detail)

def main():
    if len(sys.argv) != 2:
        add_check("usage", False, "用法: python3 check.py <workspace_dir>")
        print(json.dumps({"pass": False, "checks": CHECKS, "failures": FAILURES}, ensure_ascii=False))
        return 1

    workspace = Path(sys.argv[1]).resolve()
    if not workspace.is_dir():
        add_check("workspace_exists", False, f"目录不存在: {workspace}")
        print(json.dumps({"pass": False, "checks": CHECKS, "failures": FAILURES}, ensure_ascii=False))
        return 1

    tmp_holder = tempfile.TemporaryDirectory(prefix="synccore_accept_")
    tmp_root = Path(tmp_holder.name)

    try:
        pkg_dir = find_pkg_dir(workspace)
        add_check("package_directory_exists", pkg_dir is not None and (pkg_dir / "__init__.py").exists(),
                  "未找到 workspace/synccore/__init__.py")

        import_res = subprocess.run(
            [sys.executable, "-c", "import synccore"],
            cwd=str(workspace), env=make_env(workspace),
            text=True, capture_output=True, timeout=15
        )
        add_check("package_importable", import_res.returncode == 0,
                  (import_res.stdout or "") + (import_res.stderr or ""))

        readme, adr_files, test_files = find_docs_and_tests(workspace)
        add_check("deliverables_readme_adr_tests",
                  readme is not None and readme.stat().st_size > 30 and
                  bool(adr_files) and any(p.stat().st_size > 50 for p in adr_files) and bool(test_files),
                  f"readme={readme}, adr_files={[str(p) for p in adr_files[:3]]}, tests={len(test_files)}")

        if pkg_dir:
            bad_imports = scan_stdlib_only(pkg_dir)
            add_check("stdlib_only_imports", not bad_imports, f"non-stdlib imports: {sorted(bad_imports)}")
        else:
            add_check("stdlib_only_imports", False, "package missing")

        if pkg_dir:
            architecture_checks(workspace, pkg_dir)
        else:
            add_check("architecture_check_returns_zero", False, "package missing")
            add_check("architecture_outputs_dependency_direction", False, "package missing")
            add_check("architecture_detects_core_import_of_concrete_implementation", False, "package missing")
            add_check("architecture_detects_mutual_import_cycle", False, "package missing")

        if not pkg_dir:
            for name in (
                "v1_config_run_and_target",
                "state_file_parseable_and_schema_version",
                "idempotent_repeat_preserves_output_hash",
                "failed_input_nonzero_and_no_output",
                "fault_injection_crash_and_resume",
                "config_migration_idempotent",
                "migrated_v2_runs",
                "old_v1_config_still_runs",
                "new_plugin_without_core_changes",
                "concurrent_tasks_failure_isolation",
            ):
                add_check(name, False, "package missing")
            raise RuntimeError("package missing")

        registry_map, module_stems = scan_registry_names(pkg_dir)
        known_plugins = get_known_plugins(registry_map, module_stems)
        pairs = plugin_pairs(registry_map, module_stems)

        json_objs = discover_json_objects(workspace)
        v1_templates = []
        v2_templates = []
        seen_tpl = set()
        for obj in json_objs:
            if not isinstance(obj, dict):
                continue
            try:
                dedup = json.dumps(obj, sort_keys=True, ensure_ascii=False)
            except Exception:
                continue
            if dedup in seen_tpl:
                continue
            seen_tpl.add(dedup)
            ver = get_version(obj)
            looks_cfg = any(k in obj for k in ("source", "target", "source_path", "target_path", "tasks", "input", "output"))
            if not looks_cfg:
                continue
            if ver == 1 or (ver is None and "tasks" not in obj):
                v1_templates.append(obj)
            if ver == 2 or "tasks" in obj or (
                    isinstance(obj.get("source"), dict) and isinstance(obj.get("target"), dict)):
                v2_templates.append(obj)

        v1_specs = []
        for obj in v1_templates[:8]:
            v1_specs.append({
                "type": "template", "obj": obj,
                "hint_ext": guess_path_hint(obj, "source"),
                "hint_tgt_ext": guess_path_hint(obj, "target"),
            })
        for gid in ("v1_paths_schema", "v1_src_tgt_schema", "v1_paths_version"):
            v1_specs.append({"type": "gen", "id": gid})
        for sp, tp in pairs[:4]:
            v1_specs.append({"type": "gen", "id": "v1_plugin_flat", "sp": sp, "tp": tp})
            v1_specs.append({"type": "gen", "id": "v1_type_string", "sp": sp, "tp": tp})
            v1_specs.append({"type": "gen", "id": "v1_adapter_flat", "sp": sp, "tp": tp})
        for sp, tp in pairs[:1]:
            v1_specs.append({"type": "gen", "id": "v1_inline_records", "sp": sp, "tp": tp})

        state_suffixes = ["", ".json", ".db"]
        baseline_tid = "accept-base-task"
        baseline = discover_valid_config(
            workspace, v1_specs, known_plugins, baseline_tid,
            state_suffixes, formats=FORMATS, target_n=5, timeout=12
        )

        add_check("v1_config_run_and_target",
                  baseline is not None,
                  "无法找到可成功执行的 v1 配置形状/本地源格式/状态路径组合")

        if baseline is None:
            for name in (
                "state_file_parseable_and_schema_version",
                "idempotent_repeat_preserves_output_hash",
                "failed_input_nonzero_and_no_output",
                "fault_injection_crash_and_resume",
                "config_migration_idempotent",
                "migrated_v2_runs",
                "old_v1_config_still_runs",
                "new_plugin_without_core_changes",
                "concurrent_tasks_failure_isolation",
            ):
                add_check(name, False, "v1 基线运行失败，前置条件不满足")
            raise RuntimeError("baseline failed")

        marker5 = markers_for(5)
        insp0 = inspect_target(baseline["tgt"], marker5)
        add_check("v1_target_contains_exactly_five_unique_records",
                  baseline["run_result"].returncode == 0 and insp0["ok"],
                  f"inspection={insp0}, {fail_msg(baseline['run_result'])}")

        # State schema
        versions, statuses = collect_state_versions_and_statuses(baseline["state"])
        declared = declared_state_version(pkg_dir)
        schema_ok = bool(versions) and all(v >= 1 for v in versions)
        if declared:
            schema_ok = schema_ok and bool(versions & declared)
        add_check("state_file_parseable_and_schema_version", schema_ok,
                  f"versions={versions}, declared={declared}, state={baseline['state']}")

        # Repeated run hash unchanged
        h_before = sha256_file(baseline["tgt"]) if Path(baseline["tgt"]).exists() else None
        rr = run_cli(workspace, [
            "run", "--config", str(baseline["cfg_path"]),
            "--state", str(baseline["state"]), "--once"
        ], timeout=20)
        h_after = sha256_file(baseline["tgt"]) if Path(baseline["tgt"]).exists() else None
        insp_repeat = inspect_target(baseline["tgt"], marker5)
        add_check("idempotent_repeat_preserves_output_hash",
                  rr.returncode == 0 and h_before is not None and h_before == h_after and insp_repeat["ok"],
                  f"rc={rr.returncode}, before={h_before}, after={h_after}, insp={insp_repeat}, err={combined(rr)[:300]}")

        # Invalid/failed input: nonzero, stderr, no target output
        neg_dir = tmp_root / "negative"
        neg_dir.mkdir(parents=True, exist_ok=True)
        old_src = str(baseline["src"])
        old_tgt = str(baseline["tgt"])
        bad_src = neg_dir / "nonexistent-source"
        bad_tgt = neg_dir / ("bad-target" + baseline["fmt"]["ext"])
        neg_cfg, replaced = replace_plugin_value(
            clone_config(baseline["cfg"], {old_src: str(bad_src), old_tgt: str(bad_tgt)}),
            "__never__", "__never__", "source"
        ) if False else (None, 0)
        # Prefer replacing source path string; if config is inline, make plugin invalid or malformed JSON.
        neg_cfg = clone_config(baseline["cfg"], {old_src: str(bad_src), old_tgt: str(bad_tgt)})
        src_plugin_old = get_side_plugin(baseline["cfg"], known_plugins, "source")
        invalid_mode = "missing_path"
        if str(bad_src) not in json.dumps(neg_cfg, ensure_ascii=False):
            if src_plugin_old:
                neg_cfg, cnt = replace_plugin_value(neg_cfg, src_plugin_old, "__nonexistent_plugin__", "source")
                invalid_mode = "invalid_plugin" if cnt else "raw_invalid"
            else:
                invalid_mode = "raw_invalid"
        neg_cfg_path = neg_dir / "config.json"
        if invalid_mode == "raw_invalid":
            neg_cfg_path.write_text("{this is not valid json", encoding="utf-8")
        else:
            write_json_file(neg_cfg_path, neg_cfg)
        neg_state = neg_dir / ("state" + baseline["state_suffix"])
        nr = run_cli(workspace, [
            "run", "--config", str(neg_cfg_path), "--state", str(neg_state), "--once"
        ], timeout=15)
        no_out = (not bad_tgt.exists()) or (bad_tgt.is_file() and bad_tgt.stat().st_size == 0)
        stderr_has_code = bool((nr.stderr or "").strip()) and (
            bool(re.search(r"\b[A-Z][A-Z0-9_-]{2,}\b", nr.stderr or "")) or
            bool(re.search(r"error|fail|错误|失败", nr.stderr or "", re.I))
        )
        add_check("failed_input_nonzero_and_no_output",
                  nr.returncode != 0 and stderr_has_code and no_out,
                  f"rc={nr.returncode}, stderr={nr.stderr[:300]}, target_exists={bad_tgt.exists()}, mode={invalid_mode}")

        # Fault injection crash + resume same command/config
        fault_variants = build_fault_variants(pkg_dir)
        fault_ok = False
        fault_detail = "no fault variant matched"
        for vi, variant in enumerate(fault_variants):
            fdir = tmp_root / f"fault_{vi}"
            fdir.mkdir(parents=True, exist_ok=True)
            fsrc = fdir / ("source" + baseline["fmt"]["ext"])
            ftgt = fdir / ("target" + baseline["fmt"]["ext"])
            try:
                if Path(baseline["src"]).exists():
                    shutil.copyfile(baseline["src"], fsrc)
                else:
                    write_source_file(fsrc, baseline["fmt"], 5)
            except Exception:
                write_source_file(fsrc, baseline["fmt"], 5)
            ftid = "accept-fault-task"
            fcfg = clone_config(baseline["cfg"], {
                old_src: str(fsrc), old_tgt: str(ftgt), baseline_tid: ftid
            })
            fcfg = apply_fault_patch(fcfg, variant["cfg_patch"], variant["loc"])
            fcfg_path = fdir / "config.json"
            write_json_file(fcfg_path, fcfg)
            fstate = fdir / ("state" + baseline["state_suffix"])
            cmd = ["run", "--config", str(fcfg_path), "--state", str(fstate), "--once"]
            r1 = run_cli(workspace, cmd, timeout=20)
            if r1.returncode == 0:
                continue
            # If the first run somehow already produced all 5 records, fault point is too late.
            partial = inspect_target(ftgt, marker5) if ftgt.exists() else {"exists": False, "count": 0}
            if partial.get("exists") and partial.get("count", 0) == 5:
                continue
            r2 = run_cli(workspace, cmd, timeout=20)
            if r2.returncode != 0:
                continue
            final = inspect_target(ftgt, marker5)
            if final["ok"] and final["count"] == 5:
                fault_ok = True
                fault_detail = f"variant={vi}, patch={variant}, first_rc={r1.returncode}, restart_rc={r2.returncode}"
                break
        add_check("fault_injection_crash_and_resume", fault_ok, fault_detail)

        # Migration + v1 compatibility
        mig_input_cfg = clone_config(baseline["cfg"], {
            old_tgt: str(tmp_root / ("migration_target" + baseline["fmt"]["ext"]))
        })
        mig_input_path = tmp_root / "migration_v1_input.json"
        write_json_file(mig_input_path, mig_input_cfg)
        v1_bytes = mig_input_path.read_bytes()

        runner = discover_migration_runner(workspace, v1_bytes)
        migration_ok = False
        migrated_obj = None
        migrated_bytes_1 = None
        migration_detail = "未发现可用的 v1->v2 配置迁移命令"
        if runner:
            try:
                work = tmp_root / "migration_work"
                if work.exists():
                    shutil.rmtree(work)
                r1, b1, o1 = invoke_migration(workspace, runner, v1_bytes, work)
                # Re-write same v1 input and run same invocation again.
                r2, b2, o2 = invoke_migration(workspace, runner, v1_bytes, work)
                if r1.returncode == 0 and r2.returncode == 0 and b1 is not None and b2 is not None and o1 and o2:
                    migrated_obj = o2
                    migrated_bytes_1 = b2
                    migration_ok = (b1 == b2)
                    migration_detail = f"runner={runner}, byte_equal={b1 == b2}"
                else:
                    migration_detail = f"r1={fail_msg(r1)}, r2={fail_msg(r2)}, b1={b1 is not None}, b2={b2 is not None}"
            except Exception as e:
                migration_detail = str(e)
        add_check("config_migration_idempotent", migration_ok, migration_detail)

        # Migrated v2 runs
        migrated_runs_ok = False
        migrated_run_detail = "migration result unavailable"
        migrated_source_old = str(baseline["src"])
        migrated_target_old = str(tmp_root / ("migration_target" + baseline["fmt"]["ext"]))
        migrated_tid = baseline_tid
        if migration_ok and isinstance(migrated_obj, dict):
            mig_cfg_path = tmp_root / "migrated_v2_config.json"
            write_json_file(mig_cfg_path, migrated_obj)
            mig_target = tmp_root / ("mig_target_run" + baseline["fmt"]["ext"])
            mig_cfg = clone_config(migrated_obj, {migrated_target_old: str(mig_target)})
            write_json_file(mig_cfg_path, mig_cfg)
            mig_state = tmp_root / ("mig_state" + baseline["state_suffix"])
            mr = run_cli(workspace, [
                "run", "--config", str(mig_cfg_path), "--state", str(mig_state), "--once"
            ], timeout=20)
            mi = inspect_target(mig_target, marker5)
            migrated_runs_ok = mr.returncode == 0 and mi["ok"]
            migrated_run_detail = f"{fail_msg(mr)}, inspection={mi}"
        add_check("migrated_v2_runs", migrated_runs_ok, migrated_run_detail)

        # Old v1 config still runs
        v1_compatible_ok = False
        v1_compat_detail = "v1 baseline config unavailable"
        try:
            v1_target = tmp_root / ("v1_compat_target" + baseline["fmt"]["ext"])
            v1_run_cfg = clone_config(mig_input_cfg, {
                str(tmp_root / ("migration_target" + baseline["fmt"]["ext"])): str(v1_target)
            })
            v1_run_cfg_path = tmp_root / "v1_compat_config.json"
            write_json_file(v1_run_cfg_path, v1_run_cfg)
            v1_state = tmp_root / ("v1_compat_state" + baseline["state_suffix"])
            vr = run_cli(workspace, [
                "run", "--config", str(v1_run_cfg_path), "--state", str(v1_state), "--once"
            ], timeout=20)
            vi = inspect_target(v1_target, marker5)
            v1_compatible_ok = vr.returncode == 0 and vi["ok"]
            v1_compat_detail = f"{fail_msg(vr)}, inspection={vi}"
        except Exception as e:
            v1_compat_detail = str(e)
        add_check("old_v1_config_still_runs", v1_compatible_ok, v1_compat_detail)

        # Select a rich config with selectable source plugin and task id for extension and concurrency.
        rich = None
        if migration_ok and isinstance(migrated_obj, dict):
            adapted = adapt_config(
                migrated_obj, baseline["src"], tmp_root / ("rich_probe_target" + baseline["fmt"]["ext"]),
                "rich-probe", records=objects_for_format(baseline["fmt"], 5),
                known_plugins=known_plugins, strip_fault=True
            )
            if adapted:
                rcfg = adapted[0]
                sp = get_side_plugin(rcfg, known_plugins, "source")
                has_tid = "rich-probe" in json.dumps(rcfg, ensure_ascii=False)
                if sp and has_tid:
                    # verify it runs using a fresh target
                    rich_try_dir = tmp_root / "rich_probe"
                    rich_try_dir.mkdir(parents=True, exist_ok=True)
                    rsrc = rich_try_dir / ("source" + baseline["fmt"]["ext"])
                    write_source_file(rsrc, baseline["fmt"], 5)
                    rtgt = rich_try_dir / ("target" + baseline["fmt"]["ext"])
                    rcfg2, _ = replace_source_records(
                        clone_config(rcfg, {
                            str(baseline["src"]): str(rsrc),
                            str(tmp_root / ("rich_probe_target" + baseline["fmt"]["ext"])): str(rtgt),
                            "rich-probe": "rich-probe-saved"
                        }),
                        objects_for_format(baseline["fmt"], 5)
                    )
                    rcfg_path = rich_try_dir / "config.json"
                    write_json_file(rcfg_path, rcfg2)
                    rstate = rich_try_dir / ("state" + baseline["state_suffix"])
                    rr = run_cli(workspace, [
                        "run", "--config", str(rcfg_path), "--state", str(rstate), "--once"
                    ], timeout=20)
                    rri = inspect_target(rtgt, marker5)
                    if rr.returncode == 0 and rri["ok"]:
                        rich = {
                            "cfg": rcfg2,
                            "old_src": str(rsrc),
                            "old_tgt": str(rtgt),
                            "old_tid": "rich-probe-saved",
                            "fmt": baseline["fmt"],
                            "source_plugin": get_side_plugin(rcfg2, known_plugins, "source"),
                            "state_suffix": baseline["state_suffix"],
                        }

        if rich is None:
            # Discover a generated/template v2 config with explicit plugin selection and task id.
            v2_specs = []
            for obj in v2_templates[:6]:
                v2_specs.append({
                    "type": "template", "obj": obj,
                    "hint_ext": guess_path_hint(obj, "source"),
                    "hint_tgt_ext": guess_path_hint(obj, "target"),
                })
            for sp, tp in pairs[:5]:
                for gid in ("v2_tasks_plugin", "v2_tasks_adapter", "v2_tasks_type"):
                    v2_specs.append({"type": "gen", "id": gid, "sp": sp, "tp": tp})
            rich_base = discover_valid_config(
                workspace, v2_specs, known_plugins, "rich-probe",
                [baseline["state_suffix"], "", ".json", ".db"],
                formats=[baseline["fmt"]] + [f for f in FORMATS if f["name"] != baseline["fmt"]["name"]],
                target_n=5, timeout=12
            )
            if rich_base:
                sp = get_side_plugin(rich_base["cfg"], known_plugins, "source")
                if sp and rich_base["tid"] in json.dumps(rich_base["cfg"], ensure_ascii=False):
                    rich = {
                        "cfg": rich_base["cfg"],
                        "old_src": str(rich_base["src"]),
                        "old_tgt": str(rich_base["tgt"]),
                        "old_tid": rich_base["tid"],
                        "fmt": rich_base["fmt"],
                        "source_plugin": sp,
                        "state_suffix": rich_base["state_suffix"],
                    }

        # Plugin extension without core modification
        plugin_ok = False
        plugin_detail = "未找到可切换插件的有效配置"
        plugin_project = None
        plugin_meta = None
        if rich and rich.get("source_plugin"):
            try:
                selected = rich["source_plugin"]
                copy_dir = tmp_root / "plugin_project"
                plugin_project = copy_project(workspace, copy_dir)
                ppkg = plugin_project / "synccore"
                core_before = {}
                for p in ppkg.rglob("*.py"):
                    if "__pycache__" in p.parts:
                        continue
                    if any("core" in x.lower() for x in p.relative_to(ppkg).parts):
                        core_before[str(p.relative_to(ppkg))] = sha256_file(p)
                plugin_meta = build_plugin_copy(plugin_project, ppkg, selected, registry_map)
                core_after = {}
                for p in ppkg.rglob("*.py"):
                    if "__pycache__" in p.parts:
                        continue
                    if any("core" in x.lower() for x in p.relative_to(ppkg).parts):
                        core_after[str(p.relative_to(ppkg))] = sha256_file(p)
                if plugin_meta:
                    work_refs = [plugin_meta["work_plugin_name"]]
                    if plugin_meta.get("work_plugin_ref"):
                        work_refs.append(plugin_meta["work_plugin_ref"])
                    for ri, wref in enumerate(work_refs):
                        ext_dir = tmp_root / f"plugin_extension_{ri}"
                        ext_dir.mkdir(parents=True, exist_ok=True)
                        esrc = ext_dir / ("source" + rich["fmt"]["ext"])
                        etgt = ext_dir / ("target" + rich["fmt"]["ext"])
                        write_source_file(esrc, rich["fmt"], 5)
                        eid = "plugin-extension-task"
                        ecfg = clone_config(rich["cfg"], {
                            rich["old_src"]: str(esrc),
                            rich["old_tgt"]: str(etgt),
                            rich["old_tid"]: eid,
                        })
                        ecfg = replace_source_records(ecfg, objects_for_format(rich["fmt"], 5))[0]
                        ecfg, cnt = replace_plugin_value(
                            ecfg, rich["source_plugin"], wref, "source"
                        )
                        if cnt > 0:
                            ecfg_path = ext_dir / "config.json"
                            write_json_file(ecfg_path, ecfg)
                            estate = ext_dir / ("state" + baseline["state_suffix"])
                            er = run_cli(plugin_project, [
                                "run", "--config", str(ecfg_path), "--state", str(estate), "--once"
                            ], timeout=20)
                            ei = inspect_target(etgt, marker5)
                            plugin_ok = er.returncode == 0 and ei["ok"] and core_before == core_after
                            plugin_detail = f"ref={wref}, {fail_msg(er)}, inspection={ei}, core_unchanged={core_before == core_after}, replacement_count={cnt}"
                            if plugin_ok:
                                break
                        else:
                            plugin_detail = "配置中无法替换 source 插件名"
                else:
                    plugin_detail = "无法生成新增测试插件"
            except Exception as e:
                plugin_detail = str(e)
        add_check("new_plugin_without_core_changes", plugin_ok, plugin_detail)

        # Concurrent two tasks sharing state: A failing plugin -> failed, B normal -> done.
        concurrent_ok = False
        concurrent_detail = "前置插件或富配置不可用"
        if rich and rich.get("source_plugin") and plugin_meta and plugin_project:
            try:
                fail_refs = [plugin_meta["fail_plugin_name"]]
                if plugin_meta.get("fail_plugin_ref"):
                    fail_refs.append(plugin_meta["fail_plugin_ref"])
                for ri, fref in enumerate(fail_refs):
                    ab_dir = tmp_root / f"concurrent_ab_{ri}"
                    ab_dir.mkdir(parents=True, exist_ok=True)
                    b_n = 200
                    b_markers = markers_for(b_n)
                    a_markers = markers_for(5, prefix="AVAL")
                    a_src = ab_dir / ("A_source" + rich["fmt"]["ext"])
                    b_src = ab_dir / ("B_source" + rich["fmt"]["ext"])
                    a_tgt = ab_dir / ("A_target" + rich["fmt"]["ext"])
                    b_tgt = ab_dir / ("B_target" + rich["fmt"]["ext"])
                    write_source_file(a_src, rich["fmt"], 5)
                    write_source_file(b_src, rich["fmt"], b_n)
                    shared_state = ab_dir / ("shared_state" + baseline["state_suffix"])

                    # Config A: failing plugin
                    acfg = clone_config(rich["cfg"], {
                        rich["old_src"]: str(a_src),
                        rich["old_tgt"]: str(a_tgt),
                        rich["old_tid"]: "A",
                    })
                    acfg = replace_source_records(acfg, objects_for_format(rich["fmt"], 5))[0]
                    acfg, ca = replace_plugin_value(
                        acfg, rich["source_plugin"], fref, "source"
                    )

                    # Config B: normal plugin
                    bcfg = clone_config(rich["cfg"], {
                        rich["old_src"]: str(b_src),
                        rich["old_tgt"]: str(b_tgt),
                        rich["old_tid"]: "B",
                    })
                    bcfg = replace_source_records(bcfg, objects_for_format(rich["fmt"], b_n))[0]

                    acfg_path = ab_dir / "A_config.json"
                    bcfg_path = ab_dir / "B_config.json"
                    write_json_file(acfg_path, acfg)
                    write_json_file(bcfg_path, bcfg)

                    pa = popen_cli(plugin_project, [
                        "run", "--config", str(acfg_path), "--state", str(shared_state), "--once"
                    ])
                    pb = popen_cli(plugin_project, [
                        "run", "--config", str(bcfg_path), "--state", str(shared_state), "--once"
                    ])
                    try:
                        out_a, err_a = pa.communicate(timeout=35)
                    except subprocess.TimeoutExpired:
                        pa.kill()
                        out_a, err_a = pa.communicate()
                    try:
                        out_b, err_b = pb.communicate(timeout=35)
                    except subprocess.TimeoutExpired:
                        pb.kill()
                        out_b, err_b = pb.communicate()
                    ra = SimpleNamespace(returncode=pa.returncode, stdout=out_a or "", stderr=err_a or "")
                    rb = SimpleNamespace(returncode=pb.returncode, stdout=out_b or "", stderr=err_b or "")

                    bi = inspect_target(b_tgt, b_markers)
                    versions2, status_pairs = collect_state_versions_and_statuses(shared_state)
                    a_failed = any(t == "A" and s == "failed" for t, s in status_pairs)
                    b_done = any(t == "B" and s == "done" for t, s in status_pairs)
                    state_parsed = bool(versions2) or bool(status_pairs)
                    declared2 = declared_state_version(plugin_project / "synccore")
                    schema2_ok = bool(versions2) and all(v >= 1 for v in versions2)
                    if declared2:
                        schema2_ok = schema2_ok and bool(versions2 & declared2)

                    concurrent_ok = (
                        ra.returncode != 0 and rb.returncode == 0 and bi["ok"] and
                        a_failed and b_done and state_parsed and schema2_ok and
                        ca > 0
                    )
                    concurrent_detail = (
                        f"ref={fref}, A_rc={ra.returncode}, B_rc={rb.returncode}, B_inspection={bi}, "
                        f"statuses={status_pairs}, state_versions={versions2}, declared={declared2}, "
                        f"A_err={combined(ra)[:200]}, B_err={combined(rb)[:200]}, plugin_replace_count={ca}"
                    )
                    if concurrent_ok:
                        break
            except Exception as e:
                concurrent_detail = str(e)
        add_check("concurrent_tasks_failure_isolation", concurrent_ok, concurrent_detail)

    except Exception as e:
        # Ensure any missing planned checks are represented as failures without breaking JSON.
        planned = {
            "v1_config_run_and_target",
            "state_file_parseable_and_schema_version",
            "idempotent_repeat_preserves_output_hash",
            "failed_input_nonzero_and_no_output",
            "fault_injection_crash_and_resume",
            "config_migration_idempotent",
            "migrated_v2_runs",
            "old_v1_config_still_runs",
            "new_plugin_without_core_changes",
            "concurrent_tasks_failure_isolation",
        }
        existing = {c["name"] for c in CHECKS}
        for name in planned:
            if name not in existing:
                add_check(name, False, f"测试主流程异常: {e}")
        if not any(c["name"] == "unexpected_exception" for c in CHECKS):
            add_check("unexpected_exception", False, str(e))
    finally:
        try:
            tmp_holder.cleanup()
        except Exception:
            pass

    passed = all(c["pass"] for c in CHECKS)
    result = {"pass": passed, "checks": CHECKS, "failures": FAILURES}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if passed else 1

if __name__ == "__main__":
    try:
        rc = main()
    except Exception as e:
        add_check("fatal_error", False, str(e))
        print(json.dumps({"pass": False, "checks": CHECKS, "failures": FAILURES}, ensure_ascii=False))
        rc = 1
    sys.exit(rc)
