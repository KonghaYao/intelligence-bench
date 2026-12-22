import sys, os, re, json, shutil, sqlite3, tempfile, subprocess, time, copy
from pathlib import Path

class RunResult:
    def __init__(self, rc, out, err, timed_out=False):
        self.rc = rc
        self.out = out or ""
        self.err = err or ""
        self.timed_out = timed_out

class CheckError(Exception):
    pass


def parse_opts(text):
    if not text:
        return set()
    opts = set(re.findall(r'(?<![\w-])--[A-Za-z][A-Za-z0-9_-]*', text))
    opts.update(re.findall(r'(?<![\w-])-o(?=\s|,|=|$)', text))
    return opts


def contains_id(text, did):
    if not isinstance(text, str):
        text = str(text)
    pat = r'(?<![A-Za-z0-9_-])' + re.escape(did) + r'(?![A-Za-z0-9_-])'
    return re.search(pat, text) is not None


def uppercase_error_code(text):
    if not text or "Traceback (most recent call last)" in text:
        return False
    return re.search(r'\b[A-Z][A-Z0-9_]{2,}\b', text) is not None


def extract_decision(stdout):
    if stdout is None:
        return None
    s = stdout.strip()
    if not s:
        return None
    low = s.lower()
    if low in ("allow", "deny", "denied", "reject"):
        return low

    objects = []
    dec = json.JSONDecoder()
    for i, ch in enumerate(s):
        if ch in '{[':
            try:
                obj, _ = dec.raw_decode(s[i:])
                objects.append(obj)
            except Exception:
                pass

    def from_obj(obj, depth=0):
        if depth > 12:
            return None
        if isinstance(obj, str):
            v = obj.strip().lower()
            if v in ("allow", "deny", "denied", "reject"):
                return v
            return None
        if isinstance(obj, list):
            for x in obj:
                v = from_obj(x, depth + 1)
                if v:
                    return v
            return None
        if isinstance(obj, dict):
            for k in ("decision", "verdict", "outcome", "result"):
                if k in obj:
                    v = obj[k]
                    if isinstance(v, str):
                        vv = v.strip().lower()
                        if vv in ("allow", "deny", "denied", "reject"):
                            return vv
                    r = from_obj(v, depth + 1)
                    if r:
                        return r
            for k, v in obj.items():
                kl = str(k).lower()
                if any(x in kl for x in ("decision", "verdict", "outcome", "result")):
                    r = from_obj(v, depth + 1)
                    if r:
                        return r
        return None

    for obj in reversed(objects):
        v = from_obj(obj)
        if v:
            return v
    return None


def count_obj_for_id(obj, did, depth=0):
    if depth > 30:
        return 0
    if isinstance(obj, dict):
        c = 0
        matched_here = False
        for key in ("decision_id", "decisionId", "id", "audit_id", "event_id"):
            if key in obj and str(obj.get(key)) == did:
                c += 1
                matched_here = True
                break
        if not matched_here and did in obj:
            c += 1
            matched_here = True
        for k, v in obj.items():
            if isinstance(k, str) and k == did:
                continue
            c += count_obj_for_id(v, did, depth + 1)
        return c
    if isinstance(obj, list):
        return sum(count_obj_for_id(x, did, depth + 1) for x in obj)
    return 0


def count_output_text(text, did):
    s = (text or "").strip()
    if not s:
        return 0
    try:
        obj = json.loads(s)
        return count_obj_for_id(obj, did)
    except Exception:
        pass
    total = 0
    parsed_any = False
    for line in s.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            parsed_any = True
            total += count_obj_for_id(obj, did)
        except Exception:
            if contains_id(line, did):
                total += 1
    if parsed_any:
        return total
    return sum(1 for line in s.splitlines() if contains_id(line, did))


def scan_sqlite(path, did, table_filter=None):
    total = 0
    try:
        conn = sqlite3.connect("file:" + str(path) + "?mode=ro", uri=True)
    except Exception:
        return 0
    try:
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = [r[0] for r in cur.fetchall()]
        if table_filter is not None:
            fl = [t for t in tables if table_filter(t)]
            if fl:
                tables = fl
        for t in tables:
            if t.startswith("sqlite_"):
                continue
            q = 'SELECT * FROM "' + t.replace('"', '""') + '"'
            try:
                cur.execute(q)
                rows = cur.fetchall()
            except Exception:
                continue
            for row in rows:
                hit = False
                for cell in row:
                    if cell is None:
                        continue
                    if str(cell) == did or contains_id(str(cell), did):
                        hit = True
                        break
                if hit:
                    total += 1
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return total


def is_sqlite_file(path):
    try:
        with open(path, "rb") as f:
            return f.read(16) == b"SQLite format 3\x00"
    except Exception:
        return False


def scan_text_file(path, did):
    try:
        data = path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return 0
    s = data.strip()
    if not s:
        return 0
    try:
        obj = json.loads(s)
        return count_obj_for_id(obj, did)
    except Exception:
        pass
    total = 0
    parsed_any = False
    for line in s.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            parsed_any = True
            total += count_obj_for_id(obj, did)
        except Exception:
            if contains_id(line, did):
                total += 1
    if parsed_any:
        return total
    return sum(1 for line in s.splitlines() if contains_id(line, did))


def scan_root(path, did):
    root = Path(path)
    total = 0
    if not root.exists():
        return 0
    files = [root] if root.is_file() else [p for p in root.rglob("*") if p.is_file()]
    for p in files:
        if p.name.endswith(("-wal", "-shm", "-journal")):
            continue
        if is_sqlite_file(p):
            total += scan_sqlite(p, did)
        else:
            total += scan_text_file(p, did)
    return total


def scan_audit_only(path, did):
    root = Path(path)
    if not root.exists():
        return 0
    files = [root] if root.is_file() else [p for p in root.rglob("*") if p.is_file()]
    total = 0
    for p in files:
        if p.name.endswith(("-wal", "-shm", "-journal")):
            continue
        if is_sqlite_file(p):
            total += scan_sqlite(p, did, table_filter=lambda t: "audit" in t.lower())
        else:
            if "audit" in p.name.lower() or "ledger" in p.name.lower():
                total += scan_text_file(p, did)
    if total > 0:
        return total
    for p in files:
        if p.name.endswith(("-wal", "-shm", "-journal")):
            continue
        if is_sqlite_file(p):
            total += scan_sqlite(p, did)
        else:
            if "audit" in p.name.lower() or "ledger" in p.name.lower():
                continue
            total += scan_text_file(p, did)
    return total


def remove_id_from_obj(obj, did):
    if isinstance(obj, list):
        out = []
        removed = 0
        for x in obj:
            if isinstance(x, dict):
                direct = any(str(x.get(k)) == did for k in ("decision_id", "decisionId", "id", "audit_id", "event_id") if k in x)
                if direct:
                    removed += 1
                    continue
            nv, c = remove_id_from_obj(x, did)
            removed += c
            if nv is not None:
                out.append(nv)
        return out, removed
    if isinstance(obj, dict):
        direct = any(str(obj.get(k)) == did for k in ("decision_id", "decisionId", "id", "audit_id", "event_id") if k in obj)
        if direct:
            return None, 1
        out = {}
        removed = 0
        for k, v in obj.items():
            if isinstance(k, str) and k == did:
                removed += 1
                continue
            nv, c = remove_id_from_obj(v, did)
            removed += c
            if nv is not None:
                out[k] = nv
            elif not isinstance(v, (dict, list)):
                out[k] = v
        return out, removed
    return obj, 0


def mutate_remove_audit_id(root_path, did):
    root = Path(root_path)
    files = [p for p in root.rglob("*") if p.is_file()] if root.is_dir() else [root]
    removed = 0
    sqlite_files = [p for p in files if is_sqlite_file(p)]
    text_files = [p for p in files if not is_sqlite_file(p) and not p.name.endswith(("-wal", "-shm", "-journal"))]

    for p in sqlite_files:
        try:
            conn = sqlite3.connect(str(p))
            cur = conn.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = [r[0] for r in cur.fetchall() if not r[0].startswith("sqlite_")]
            audit_tables = [t for t in tables if "audit" in t.lower()]
            use_tables = audit_tables if audit_tables else tables
            for t in use_tables:
                qt = '"' + t.replace('"', '""') + '"'
                try:
                    cur.execute("PRAGMA table_info(" + qt + ")")
                    cols = [r[1] for r in cur.fetchall()]
                    cur.execute("SELECT rowid, * FROM " + qt)
                    rows = cur.fetchall()
                    rowids = []
                    for row in rows:
                        rid = row[0]
                        cells = row[1:]
                        if any(cell is not None and (str(cell) == did or contains_id(str(cell), did)) for cell in cells):
                            rowids.append(rid)
                    for rid in rowids:
                        cur.execute("DELETE FROM " + qt + " WHERE rowid = ?", (rid,))
                        removed += 1
                except Exception:
                    try:
                        cur.execute("SELECT * FROM " + qt)
                        rows = cur.fetchall()
                        cols = [d[0] for d in cur.description]
                        for row in rows:
                            if any(cell is not None and (str(cell) == did or contains_id(str(cell), did)) for cell in row):
                                where = " OR ".join('CAST("' + c.replace('"', '""') + '" AS TEXT) LIKE ?' for c in cols)
                                vals = ["%" + did + "%" for _ in cols]
                                cur.execute("DELETE FROM " + qt + " WHERE " + where, vals)
                                removed += 1
                    except Exception:
                        pass
            conn.commit()
            conn.close()
        except Exception:
            pass

    audit_text = [p for p in text_files if "audit" in p.name.lower() or "ledger" in p.name.lower()]
    use_text = audit_text if audit_text else text_files
    for p in use_text:
        try:
            raw = p.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        if not contains_id(raw, did):
            continue

        lines = raw.splitlines(keepends=True)
        line_objs = []
        all_jsonl = bool(lines)
        for line in lines:
            ls = line.strip()
            if not ls:
                continue
            try:
                line_objs.append((json.loads(ls), line.endswith("\n")))
            except Exception:
                all_jsonl = False
                break

        if all_jsonl and line_objs:
            new_lines = []
            local_removed = 0
            for (obj, had_nl), orig in zip(line_objs, [l for l in lines if l.strip()]):
                c = count_obj_for_id(obj, did)
                if c > 0:
                    local_removed += c
                else:
                    new_lines.append(orig if orig.endswith("\n") else orig + "\n")
            if local_removed > 0:
                p.write_text("".join(new_lines), encoding="utf-8")
                removed += local_removed
                continue

        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                audit_keys = [
                    k for k in ("audit", "audit_log", "audit_records", "audit_entries", "audits")
                    if k in obj and isinstance(obj[k], (list, dict))
                ]
                if audit_keys:
                    local = 0
                    for ak in audit_keys:
                        nv, c = remove_id_from_obj(obj[ak], did)
                        if c > 0:
                            obj[ak] = [] if nv is None else nv
                            local += c
                    if local > 0:
                        p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
                        removed += local
                        continue
            new_obj, c = remove_id_from_obj(obj, did)
            if c > 0:
                if new_obj is None:
                    p.write_text("", encoding="utf-8")
                else:
                    p.write_text(json.dumps(new_obj, ensure_ascii=False), encoding="utf-8")
                removed += c
                continue
        except Exception:
            pass

        out_lines = []
        local_removed = 0
        for line in raw.splitlines(keepends=True):
            if contains_id(line, did):
                local_removed += 1
            else:
                out_lines.append(line)
        if local_removed > 0:
            p.write_text("".join(out_lines), encoding="utf-8")
            removed += local_removed
    return removed


class Harness:
    def __init__(self, workspace):
        self.workspace = Path(workspace).resolve()
        self.checks = []
        self.failures = []
        self.tmpdir_obj = tempfile.TemporaryDirectory(prefix="policy_check_")
        self.tmp = Path(self.tmpdir_obj.name)
        self.counter = 0
        self.help_cache = {}
        self.ctx = {}

    def cleanup(self):
        try:
            self.tmpdir_obj.cleanup()
        except Exception:
            pass

    def fresh_dir(self, prefix="d"):
        self.counter += 1
        p = self.tmp / (prefix + "_" + str(self.counter))
        p.mkdir(parents=True, exist_ok=True)
        return p

    def write_input(self, obj, name=None):
        self.counter += 1
        if name is None:
            name = "input_" + str(self.counter)
        p = self.tmp / "inputs" / (name + ".json")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        return p

    def write_json(self, path, obj):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def run(self, args, module="policy", root=None, timeout=15, extra_env=None):
        if root is None:
            root = self.workspace
        root = str(root)
        env = os.environ.copy()
        env["PYTHONPATH"] = root
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        if extra_env:
            env.update(extra_env)
        cmd = [sys.executable, "-m", module] + [str(a) for a in args]
        try:
            cp = subprocess.run(
                cmd,
                cwd=root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
            )
            return RunResult(cp.returncode, cp.stdout, cp.stderr, False)
        except subprocess.TimeoutExpired as e:
            out = e.stdout.decode("utf-8", "ignore") if isinstance(e.stdout, bytes) else (e.stdout or "")
            err = e.stderr.decode("utf-8", "ignore") if isinstance(e.stderr, bytes) else (e.stderr or "")
            return RunResult(124, out, err + "\nTIMEOUT", True)
        except Exception as e:
            return RunResult(127, "", "LAUNCH_ERROR: " + repr(e), False)

    def sub_help(self, sub):
        if sub in self.help_cache:
            return self.help_cache[sub]
        if sub is None:
            r = self.run(["--help"], timeout=8)
        else:
            r = self.run([sub, "--help"], timeout=8)
        txt = (r.out or "") + "\n" + (r.err or "")
        self.help_cache[sub] = txt
        return txt

    def check(self, name, fn):
        try:
            fn()
            self.checks.append({"name": name, "pass": True})
        except Exception as e:
            self.checks.append({"name": name, "pass": False})
            msg = str(e)
            if not msg:
                msg = repr(e)
            self.failures.append(name + ": " + msg)

    def choose_opts(self, help_text, preferred, keywords=None, max_n=4, fallback_if_no_help=True):
        opts = parse_opts(help_text)
        found = []
        for p in preferred:
            if p in opts and p not in found:
                found.append(p)
        if not found and keywords and opts:
            for o in sorted(opts):
                ol = o.lower()
                if any(k in ol for k in keywords) and o not in found:
                    found.append(o)
        if not found and not opts and fallback_if_no_help:
            found = list(preferred)
        return found[:max_n]

    def fixture_input_path(self, obj):
        return self.write_input(obj)

    def build_eval_args(self, strategy, sub, pkg_path, input_path, input_obj, extra):
        args = [sub]
        pkg_opt = strategy.get("pkg_opt")
        in_opt = strategy.get("in_opt")
        in_kind = strategy.get("in_kind")
        order = strategy.get("order", "pkg_first")

        if pkg_opt:
            args += [pkg_opt, str(pkg_path)]
        if in_opt:
            val = str(input_path) if in_kind == "path" else json.dumps(input_obj, separators=(",", ":"), ensure_ascii=False)
            args += [in_opt, val]

        pos = []
        if not pkg_opt:
            pos.append(str(pkg_path))
        if not in_opt:
            pos.append(str(input_path if input_path is not None else ""))
        if order == "input_first" and len(pos) == 2:
            pos = [pos[1], pos[0]]
        args += pos
        if extra:
            args += [str(a) for a in extra]
        return args

    def make_eval_strategies(self, help_text):
        pkg_opts = self.choose_opts(
            help_text,
            ["--rules", "--package", "--rule-file", "--rules-file", "--policy", "--policy-file", "--file", "--rule-package"],
            ["rule", "package", "policy"],
            4,
        )
        in_opts = self.choose_opts(
            help_text,
            ["--input-file", "--input", "--facts-file", "--facts", "--data-file", "--data", "--payload"],
            ["input", "facts", "data", "payload"],
            4,
        )
        strategies = []
        pkg_modes = [(o, "flag") for o in pkg_opts] + [(None, "pos")]
        in_modes = []
        for o in in_opts:
            in_modes.append((o, "path"))
            if o in ("--input", "--facts", "--data", "--payload"):
                in_modes.append((o, "raw"))
        in_modes.append((None, "pos"))

        for po, _ in pkg_modes:
            for io, ik in in_modes:
                if po is None and io is None:
                    for order in ("pkg_first", "input_first"):
                        strategies.append({"pkg_opt": None, "in_opt": None, "in_kind": None, "order": order})
                else:
                    strategies.append({"pkg_opt": po, "in_opt": io, "in_kind": ik, "order": "pkg_first"})
        seen = set()
        out = []
        for s in strategies:
            k = (s["pkg_opt"], s["in_opt"], s["in_kind"], s["order"])
            if k not in seen:
                seen.add(k)
                out.append(s)
        return out

    def make_onefile_strategies(self, help_text):
        opts = self.choose_opts(
            help_text,
            ["--file", "--package", "--rules", "--policy", "--input", "--path", "--rule-file"],
            ["file", "package", "rules", "policy", "path"],
            6,
        )
        out = [{"opt": None, "kind": "pos"}]
        for o in opts:
            out.append({"opt": o, "kind": "flag"})
        return out

    def build_onefile_args(self, strategy, sub, path, extra=None):
        args = [sub]
        if strategy["opt"]:
            args += [strategy["opt"], str(path)]
        else:
            args.append(str(path))
        if extra:
            args += [str(a) for a in extra]
        return args

    def run_validate(self, path, strategy):
        args = self.build_onefile_args(strategy, "validate", path)
        return self.run(args, timeout=12)

    def eval_with_strategy(self, strategy, pkg_path, input_obj, input_path=None, extra=None, timeout=15):
        if input_path is None:
            input_path = self.write_input(input_obj)
        args = self.build_eval_args(strategy, "evaluate", pkg_path, input_path, input_obj, extra)
        return self.run(args, timeout=timeout)

    def make_storage_variants(self, kind, help_text):
        opts = parse_opts(help_text)
        if kind == "file":
            loc_pref = ["--audit-file", "--audit-path", "--audit-log", "--audit-log-file", "--store-file", "--state-file", "--store-path", "--storage-path", "--state", "--store", "--storage", "--log-file", "--log"]
            loc_kw = ["audit", "store", "storage", "state", "log"]
            backend_vals = ["file", "jsonl", "json", "fs"]
            inline_opts = [o for o in ["--store", "--storage"] if o in opts]
            inline_schemes = ["file://"]
        else:
            loc_pref = ["--db", "--database", "--db-path", "--sqlite-path", "--sqlite-db", "--audit-db", "--store-path", "--storage-path", "--state-file", "--store", "--storage"]
            loc_kw = ["sqlite", "db", "database", "store", "storage", "state", "audit"]
            backend_vals = ["sqlite", "sqlite3"]
            inline_opts = [o for o in ["--store", "--storage"] if o in opts]
            inline_schemes = ["sqlite:///"]

        locs = self.choose_opts(help_text, loc_pref, loc_kw, 8)
        backs = self.choose_opts(
            help_text,
            ["--backend", "--store-type", "--storage-type", "--store", "--storage", "--adapter", "--driver"],
            ["backend", "driver", "adapter", "type", "store", "storage"],
            6,
        )
        variants = []
        seen = set()

        def add(tokens, target_kind, filename):
            k = tuple(tokens)
            if k in seen:
                return
            seen.add(k)
            variants.append({"kind": kind, "tokens": list(tokens), "target_kind": target_kind, "filename": filename})

        for loc in locs:
            ll = loc.lower()
            if "dir" in ll:
                tks = ["dir"]
            elif any(x in ll for x in ("file", "path", "db", "database", "log")):
                tks = ["file"]
            else:
                tks = ["file", "dir"]
            for tk in tks:
                fn = "audit_store.sqlite" if kind == "sqlite" else "audit_store.jsonl"
                add([loc, "__TARGET__"], tk, fn)
                for b in backs:
                    for bv in backend_vals[:3]:
                        add([b, bv, loc, "__TARGET__"], tk, fn)
        for o in inline_opts:
            for sch in inline_schemes:
                add([o, sch + "__TARGET__"], "file", "audit_store.sqlite" if kind == "sqlite" else "audit_store.jsonl")
        add(["__TARGET__"], "dir", None)
        return variants

    def build_store_args(self, variant, root):
        root = Path(root)
        if variant.get("target_kind") == "dir":
            target = str(root)
        else:
            target = str(root / variant.get("filename", "audit_store.dat"))
        out = []
        for t in variant["tokens"]:
            out.append(str(t).replace("__TARGET__", target))
        return out

    def pick_decision_id_opt(self, help_text):
        opts = self.choose_opts(
            help_text,
            ["--decision-id", "--decision_id", "--decision", "--audit-id", "--id"],
            ["decision", "audit", "id"],
            2,
        )
        return opts[0] if opts else None

    def pick_enable_audit_flags(self, help_text):
        opts = parse_opts(help_text)
        flags = []
        for x in ["--enable-audit", "--record-audit", "--audit-enabled", "--persist-audit"]:
            if x in opts:
                flags.append(x)
        return flags

    def discover_storage_variant(self, kind, eval_strategy, pkg_path, allow_input):
        help_text = self.sub_help("evaluate") + "\n" + self.sub_help("audit")
        variants = self.make_storage_variants(kind, help_text)
        did_opt = self.pick_decision_id_opt(help_text)
        if not did_opt:
            raise CheckError("evaluate/audit CLI does not expose a decision id option")
        enable_flags = self.pick_enable_audit_flags(help_text)
        last = ""
        for i, var in enumerate(variants):
            root = self.fresh_dir("store_" + kind)
            sa = self.build_store_args(var, root)
            did = "probe_" + kind + "_" + str(i)
            extra = [did_opt, did] + enable_flags + sa
            r = self.eval_with_strategy(eval_strategy, pkg_path, allow_input, extra=extra, timeout=12)
            if r.rc == 0 and extract_decision(r.out) == "allow":
                cnt = scan_root(root, did)
                if cnt > 0:
                    return var, did_opt, enable_flags
                last = "exit 0 but decision id was not persisted under supplied store"
            else:
                last = "rc=" + str(r.rc) + " stderr=" + (r.err or "")[:160]
        raise CheckError("failed to discover working " + kind + " storage options: " + last)

    def audit_cli_count(self, root, store_var, did):
        audit_help = self.sub_help("audit")
        opts = parse_opts(audit_help)
        store_args = self.build_store_args(store_var, root)
        did_opt = self.pick_decision_id_opt(audit_help)
        combos = [[]]
        for fl in ("--json", "--list", "--show", "--all"):
            if fl in opts:
                combos.append([fl])
        if did_opt:
            combos.append([did_opt, did])
            if any(x in opts for x in ("--json", "--list", "--show", "--all")):
                fl = next(x for x in ("--json", "--list", "--show", "--all") if x in opts)
                combos.append([fl, did_opt, did])
        for extra in combos:
            args = ["audit"] + store_args + extra
            r = self.run(args, timeout=10)
            if r.rc == 0:
                c = count_output_text(r.out, did)
                if c > 0:
                    return c
                c2 = count_output_text(r.err, did)
                if c2 > 0:
                    return c2
        return None

    def audit_count(self, root, store_var, did):
        c = self.audit_cli_count(root, store_var, did)
        raw = scan_audit_only(root, did)
        if c is not None and c > 0:
            return c
        return raw

    def repo_py_files(self, root=None):
        root = Path(root or self.workspace)
        policy_dir = root / "policy"
        if not policy_dir.exists():
            candidates = [p for p in root.rglob("policy") if p.is_dir()]
            if candidates:
                policy_dir = candidates[0]
        if policy_dir.is_dir():
            return list(policy_dir.rglob("*.py"))
        f = root / "policy.py"
        return [f] if f.exists() else []

    def component_files(self, root, name):
        root = Path(root)
        policy_dir = root / "policy"
        if not policy_dir.exists():
            cs = [p for p in root.rglob("policy") if p.is_dir()]
            if cs:
                policy_dir = cs[0]
        d = policy_dir / name if policy_dir.exists() else None
        out = []
        if d and d.is_dir():
            out += [p for p in d.rglob("*.py") if p.name != "__init__.py"]
            out += [p for p in d.rglob("__init__.py")]
        f1 = policy_dir / (name + ".py") if policy_dir.exists() else None
        if f1 and f1.exists():
            out.append(f1)
        seen = set()
        res = []
        for p in out:
            if p not in seen:
                seen.add(p)
                res.append(p)
        return res

    def dotted_module(self, root, file_path):
        rel = Path(file_path).relative_to(Path(root))
        parts = list(rel.with_suffix("").parts)
        if parts and parts[-1] == "__init__":
            parts = parts[:-1]
        return ".".join(parts)

    def append_import(self, file_path, line):
        p = Path(file_path)
        txt = p.read_text(encoding="utf-8", errors="ignore")
        if not txt.endswith("\n"):
            txt += "\n"
        txt += line + "\n"
        p.write_text(txt, encoding="utf-8")

    def copy_workspace(self):
        dst = self.fresh_dir("ws_copy") / "repo"
        def ignore(d, names):
            return [n for n in names if n in ("__pycache__", ".git", ".pytest_cache", ".mypy_cache")]
        shutil.copytree(self.workspace, dst, ignore=ignore, symlinks=False)
        return dst


def mk_field(mode, name):
    if mode == "list":
        return {"op": "field", "args": [name]}
    if mode == "dict":
        return {"op": "field", "args": {"name": name}}
    return {"op": "field", "args": name}


def mk_const(mode, value):
    if mode == "list":
        return {"op": "const", "args": [value]}
    if mode == "dict":
        return {"op": "const", "args": {"value": value}}
    return {"op": "const", "args": value}


def mk_v2_package(field_mode, const_mode, exports=None):
    if exports is None:
        exports = ["adult_ops"]
    fage = mk_field(field_mode, "age")
    frole = mk_field(field_mode, "role")
    c18 = mk_const(const_mode, 18)
    croles = mk_const(const_mode, ["admin", "ops"])
    when = {
        "op": "and",
        "args": [
            {"op": "ge", "args": [fage, c18]},
            {"op": "in", "args": [frole, croles]},
        ],
    }
    return {
        "schema_version": 2,
        "rule_version": "1.0",
        "modules": [
            {
                "name": "main",
                "imports": [],
                "exports": exports,
                "rules": [
                    {
                        "id": "adult_ops",
                        "priority": 10,
                        "when": when,
                        "then": {"decision": "allow"},
                    }
                ],
            }
        ],
    }


def mk_v1_package():
    return {
        "schema_version": 1,
        "rule_version": "1.0",
        "rules": [
            {
                "id": "adult_ops",
                "priority": 10,
                "when": {
                    "all": [
                        {"field": "age", "op": ">=", "value": 18},
                        {"field": "role", "op": "in", "value": ["admin", "ops"]},
                    ]
                },
                "then": {"decision": "allow"},
            }
        ],
    }


def build_v2_with_rule(field_mode, const_mode, exports, when, decision="allow", rule_id="r1", priority=10):
    return {
        "schema_version": 2,
        "rule_version": "1.0",
        "modules": [
            {
                "name": "main",
                "imports": [],
                "exports": exports,
                "rules": [
                    {
                        "id": rule_id,
                        "priority": priority,
                        "when": when,
                        "then": {"decision": decision},
                    }
                ],
            }
        ],
    }


def main():
    if len(sys.argv) != 2:
        res = {"pass": False, "checks": [], "failures": ["usage: python3 check.py <workspace_dir>"]}
        print(json.dumps(res, ensure_ascii=False))
        return 1

    ws = Path(sys.argv[1]).resolve()
    h = Harness(ws)

    if not ws.exists() or not ws.is_dir():
        res = {"pass": False, "checks": [], "failures": ["workspace_dir does not exist or is not a directory: " + str(ws)]}
        print(json.dumps(res, ensure_ascii=False))
        return 1

    # Discover root help early (also verifies module exists).
    root_help = h.sub_help(None)

    # ---------- 1. Architecture checks ----------
    def check_arch_baseline():
        r = h.run(["check-architecture"], timeout=25)
        if r.timed_out:
            raise CheckError("check-architecture timed out")
        if r.rc != 0:
            raise CheckError("check-architecture returned %d: %s" % (r.rc, (r.err or r.out)[:300]))
    h.check("architecture_baseline", check_arch_baseline)

    def check_arch_evaluator_sqlite():
        dst = h.copy_workspace()
        ev = h.component_files(dst, "evaluator")
        if not ev:
            raise CheckError("cannot locate evaluator module in package")
        target = ev[0]
        h.append_import(target, "import sqlite3  # injected acceptance check")
        r = h.run(["check-architecture"], root=dst, timeout=25)
        if r.timed_out:
            raise CheckError("check-architecture timed out on injected sqlite3 import")
        if r.rc == 0:
            raise CheckError("check-architecture accepted evaluator importing sqlite3")
    h.check("architecture_reject_evaluator_sqlite_driver", check_arch_evaluator_sqlite)

    def check_arch_evaluator_file_adapter():
        dst = h.copy_workspace()
        ev = h.component_files(dst, "evaluator")
        if not ev:
            raise CheckError("cannot locate evaluator module")
        ad = h.component_files(dst, "adapters")
        file_ad = [p for p in ad if "file" in p.name.lower()]
        if not file_ad:
            file_ad = ad
        if not file_ad:
            raise CheckError("cannot locate file adapter module")
        mod = h.dotted_module(dst, file_ad[0])
        if not mod:
            raise CheckError("cannot derive file adapter module name")
        h.append_import(ev[0], "import " + mod + "  # injected acceptance check")
        r = h.run(["check-architecture"], root=dst, timeout=25)
        if r.timed_out:
            raise CheckError("check-architecture timed out on injected adapter import")
        if r.rc == 0:
            raise CheckError("check-architecture accepted evaluator importing file adapter")
    h.check("architecture_reject_evaluator_file_adapter", check_arch_evaluator_file_adapter)

    def check_arch_cycle():
        dst = h.copy_workspace()
        comp = h.component_files(dst, "compiler")
        ad = h.component_files(dst, "adapters")
        if not comp or not ad:
            raise CheckError("cannot locate compiler or adapters modules")
        cm = h.dotted_module(dst, comp[0])
        am = h.dotted_module(dst, ad[0])
        if not cm or not am:
            raise CheckError("cannot derive compiler/adapters module names")
        h.append_import(comp[0], "import " + am + "  # injected cycle")
        h.append_import(ad[0], "import " + cm + "  # injected cycle")
        r = h.run(["check-architecture"], root=dst, timeout=25)
        if r.timed_out:
            raise CheckError("check-architecture timed out on injected cycle")
        if r.rc == 0:
            raise CheckError("check-architecture accepted compiler/adapters cycle")
    h.check("architecture_reject_compiler_adapters_cycle", check_arch_cycle)

    # ---------- Fixtures ----------
    v1_obj = mk_v1_package()
    v1_path = h.write_json(h.tmp / "fixtures" / "v1.json", v1_obj)

    v2_variants = []
    for fm in ("list", "dict", "scalar"):
        for cm in ("list", "dict", "scalar"):
            for exp in (["adult_ops"], []):
                v2_variants.append({
                    "field_mode": fm,
                    "const_mode": cm,
                    "exports": exp,
                    "obj": mk_v2_package(fm, cm, exp),
                })

    input_allow1 = {"age": 20, "role": "ops"}
    input_nomatch = {"age": 17, "role": "ops"}
    input_allow2 = {"age": 18, "role": "admin"}

    # ---------- Validate positive/negative and v1/v2 syntax selection ----------
    def check_validate_and_select_v2():
        val_help = h.sub_help("validate")
        strategies = h.make_onefile_strategies(val_help)
        working = None
        last = ""
        for s in strategies:
            r = h.run_validate(v1_path, s)
            if r.rc == 0:
                working = s
                break
            last = "rc=%d %s" % (r.rc, (r.err or r.out)[:160])
        if not working:
            raise CheckError("validate rejected valid v1 fixture or no invocation worked: " + last)
        h.ctx["validate_strategy"] = working
        h.ctx["v1_path"] = v1_path

        accepted = []
        for idx, v in enumerate(v2_variants):
            p = h.write_json(h.tmp / "fixtures" / ("v2_%d.json" % idx), v["obj"])
            r = h.run_validate(p, working)
            if r.rc == 0:
                vv = dict(v)
                vv["path"] = p
                accepted.append(vv)
        if not accepted:
            raise CheckError("validate rejected all structurally valid v2 AST variants")
        h.ctx["v2_accepted"] = accepted

        # Negative validation cases.
        bad_v1 = {"schema_version": 99, "rule_version": "1.0", "rules": []}
        bad_v1_path = h.write_json(h.tmp / "fixtures" / "bad_v1.json", bad_v1)
        r1 = h.run_validate(bad_v1_path, working)
        if r1.rc == 0:
            raise CheckError("validate accepted unsupported schema_version 99")
        if not uppercase_error_code(r1.err) or "Traceback (most recent call last)" in r1.err:
            raise CheckError("invalid v1 did not return a structured stderr error code")

        bad_v2 = mk_v2_package("list", "list")
        bad_v2["modules"][0]["rules"][0]["when"] = {"op": "definitely_unknown_op", "args": []}
        bad_v2_path = h.write_json(h.tmp / "fixtures" / "bad_v2.json", bad_v2)
        r2 = h.run_validate(bad_v2_path, working)
        if r2.rc == 0:
            raise CheckError("validate accepted unknown AST operator")
        if not uppercase_error_code(r2.err) or "Traceback (most recent call last)" in r2.err:
            raise CheckError("invalid v2 did not return a structured stderr error code")

        broken_path = h.tmp / "fixtures" / "broken.json"
        broken_path.write_text("{", encoding="utf-8")
        r3 = h.run_validate(broken_path, working)
        if r3.rc == 0:
            raise CheckError("validate accepted malformed JSON")
        if not uppercase_error_code(r3.err) or "Traceback (most recent call last)" in r3.err:
            raise CheckError("malformed JSON did not return a structured stderr error code")
    h.check("validate_positive_and_negative", check_validate_and_select_v2)

    # ---------- 2. v1/v2 evaluate equivalence ----------
    def check_evaluate_v1_v2():
        if "v1_path" not in h.ctx or "v2_accepted" not in h.ctx:
            raise CheckError("validate discovery did not complete")
        eval_help = h.sub_help("evaluate")
        eval_strategies = h.make_eval_strategies(eval_help)
        v1_path = h.ctx["v1_path"]

        eval_strategy = None
        last = ""
        for s in eval_strategies:
            r = h.eval_with_strategy(s, v1_path, input_allow1)
            if r.rc == 0 and extract_decision(r.out) == "allow":
                eval_strategy = s
                break
            last = "rc=%d out=%s err=%s" % (r.rc, (r.out or "")[:100], (r.err or "")[:160])
        if not eval_strategy:
            raise CheckError("could not find working evaluate invocation for v1: " + last)
        h.ctx["eval_strategy"] = eval_strategy

        selected_v2 = None
        for v in h.ctx["v2_accepted"]:
            r = h.eval_with_strategy(eval_strategy, v["path"], input_allow1)
            if r.rc == 0 and extract_decision(r.out) == "allow":
                selected_v2 = v
                break
        if not selected_v2:
            raise CheckError("validate-accepted v2 AST variants could not be evaluated to allow")
        h.ctx["v2"] = selected_v2
        h.ctx["v2_path"] = selected_v2["path"]

        cases = [
            ("allow1", input_allow1, "allow"),
            ("no_match", input_nomatch, "NO_MATCH"),
            ("allow2", input_allow2, "allow"),
        ]
        for name, inp, expected in cases:
            ip = h.write_input(inp, "case_" + name)
            rv1 = h.eval_with_strategy(eval_strategy, v1_path, inp, input_path=ip)
            rv2 = h.eval_with_strategy(eval_strategy, selected_v2["path"], inp, input_path=ip)
            if expected == "allow":
                if rv1.rc != 0 or extract_decision(rv1.out) != "allow":
                    raise CheckError("v1 failed %s: rc=%d out=%s err=%s" % (name, rv1.rc, rv1.out[:200], rv1.err[:200]))
                if rv2.rc != 0 or extract_decision(rv2.out) != "allow":
                    raise CheckError("v2 failed %s: rc=%d out=%s err=%s" % (name, rv2.rc, rv2.out[:200], rv2.err[:200]))
            else:
                if rv1.rc == 0:
                    raise CheckError("v1 unexpectedly matched no-match input")
                if "NO_MATCH" not in rv1.err or "Traceback (most recent call last)" in rv1.err:
                    raise CheckError("v1 no-match did not return NO_MATCH on stderr: " + rv1.err[:300])
                if rv2.rc == 0:
                    raise CheckError("v2 unexpectedly matched no-match input")
                if "NO_MATCH" not in rv2.err or "Traceback (most recent call last)" in rv2.err:
                    raise CheckError("v2 no-match did not return NO_MATCH on stderr: " + rv2.err[:300])

        # Deterministic stdout on repeated successful runs.
        r_a = h.eval_with_strategy(eval_strategy, v1_path, input_allow1)
        r_b = h.eval_with_strategy(eval_strategy, v1_path, input_allow1)
        if r_a.rc != 0 or r_b.rc != 0 or r_a.out != r_b.out:
            raise CheckError("repeated evaluation stdout is not byte-identical")
    h.check("v1_v2_golden_evaluate_and_no_match", check_evaluate_v1_v2)

    # ---------- Failure must not write output ----------
    def check_failure_no_output():
        if "eval_strategy" not in h.ctx:
            raise CheckError("evaluate strategy unavailable")
        eval_strategy = h.ctx["eval_strategy"]
        v1_path = h.ctx["v1_path"]
        eval_help = h.sub_help("evaluate")
        _eval_opts = parse_opts(eval_help)
        output_opts = [
            o for o in ("--output", "--out", "-o", "--output-file", "--output-path")
            if o in _eval_opts
        ]

        inp = input_nomatch
        out_file = h.tmp / "should_not_exist_no_match.json"
        if output_opts:
            extra = [output_opts[0], str(out_file)]
            r = h.eval_with_strategy(eval_strategy, v1_path, inp, extra=extra)
        else:
            r = h.eval_with_strategy(eval_strategy, v1_path, inp)
        if r.rc == 0 or "NO_MATCH" not in r.err:
            raise CheckError("failure invocation did not return NO_MATCH")
        if output_opts:
            if out_file.exists():
                raise CheckError("failed evaluation created output file")
        elif r.out.strip():
            try:
                out_obj = json.loads(r.out)
            except Exception:
                out_obj = None
            structured_error = (
                isinstance(out_obj, dict)
                and (out_obj.get("ok") is False or "NO_MATCH" in json.dumps(out_obj))
            )
            if not structured_error:
                raise CheckError("failed evaluation wrote non-error output to stdout")
    h.check("failure_does_not_write_output", check_failure_no_output)

    # ---------- 3. Resource limits ----------
    def run_limit_case(pkg_obj, name, limit_extra_choices):
        selected = h.ctx.get("v2")
        if not selected or "eval_strategy" not in h.ctx:
            raise CheckError("v2/evaluate contract unavailable")
        p = h.write_json(h.tmp / "limits" / (name + ".json"), pkg_obj)
        inp = {"age": 20, "role": "ops"}
        eval_strategy = h.ctx["eval_strategy"]
        eval_help = h.sub_help("evaluate")
        _limit_eval_opts = parse_opts(eval_help)
        out_opts = [
            o for o in ("--output", "--out", "-o", "--output-file", "--output-path")
            if o in _limit_eval_opts
        ]
        out_file = h.tmp / "limits" / (name + "_out.json")

        last = ""
        for extras in limit_extra_choices:
            ex = list(extras)
            if out_opts:
                ex += [out_opts[0], str(out_file)]
            r = h.eval_with_strategy(eval_strategy, p, inp, extra=ex, timeout=12)
            if r.timed_out:
                last = "timed out"
                continue
            if "Traceback (most recent call last)" in r.err:
                last = "crashed with traceback"
                continue
            if r.rc != 0 and "LIMIT_EXCEEDED" in r.err:
                if out_opts and out_file.exists():
                    raise CheckError(name + " wrote output file on LIMIT_EXCEEDED")
                return
            last = "rc=%d out=%s err=%s" % (r.rc, r.out[:120], r.err[:200])
        raise CheckError(name + " did not return LIMIT_EXCEEDED: " + last)

    def check_limits():
        selected = h.ctx.get("v2")
        if not selected:
            raise CheckError("v2 contract unavailable")
        fm = selected["field_mode"]
        cm = selected["const_mode"]
        exp = selected["exports"]
        eval_help = h.sub_help("evaluate")

        depth_opts = h.choose_opts(eval_help, ["--max-depth", "--max-nesting-depth", "--max-nesting", "--depth-limit"], ["depth", "nesting"], 2)
        steps_opts = h.choose_opts(eval_help, ["--max-steps", "--step-limit", "--max-eval-steps"], ["step"], 2)
        out_opts = h.choose_opts(eval_help, ["--max-output", "--max-output-size", "--max-output-bytes", "--output-limit"], ["output"], 2)

        # Deep nested not.
        cond = {"op": "ge", "args": [mk_field(fm, "age"), mk_const(cm, 18)]}
        for _ in range(320):
            cond = {"op": "not", "args": [cond]}
        deep_pkg = build_v2_with_rule(fm, cm, exp, cond)
        deep_choices = []
        if depth_opts:
            deep_choices.append([depth_opts[0], "20"])
        deep_choices.append([])
        run_limit_case(deep_pkg, "deep_not", deep_choices)

        # Too many evaluation steps but shallow AST.
        eq = {"op": "eq", "args": [mk_field(fm, "age"), mk_const(cm, 20)]}
        many_and = {"op": "and", "args": [eq for _ in range(30000)]}
        steps_pkg = build_v2_with_rule(fm, cm, exp, many_and)
        steps_choices = []
        if steps_opts:
            steps_choices.append([steps_opts[0], "50"])
        steps_choices.append([])
        run_limit_case(steps_pkg, "too_many_steps", steps_choices)

        # Oversized output/decision.
        huge = "x" * 600000
        simple = {"op": "eq", "args": [mk_field(fm, "age"), mk_const(cm, 20)]}
        out_pkg = build_v2_with_rule(fm, cm, exp, simple, decision=huge)
        out_choices = []
        if out_opts:
            out_choices.append([out_opts[0], "100"])
        out_choices.append([])
        run_limit_case(out_pkg, "oversized_output", out_choices)
    h.check("resource_limits_depth_steps_output", check_limits)

    # ---------- 4. Audit idempotency, audit command, replay ----------
    def check_audit_storage_and_idempotency():
        if "eval_strategy" not in h.ctx or "v2_path" not in h.ctx:
            raise CheckError("evaluate contract unavailable")
        eval_strategy = h.ctx["eval_strategy"]
        v2_path = h.ctx["v2_path"]
        allow_input = input_allow1

        file_var, did_opt, enable_flags = h.discover_storage_variant("file", eval_strategy, v2_path, allow_input)
        h.ctx["file_store_var"] = file_var
        h.ctx["did_opt"] = did_opt
        h.ctx["audit_enable_flags"] = enable_flags

        root = h.fresh_dir("audit_dup")
        store_args = h.build_store_args(file_var, root)
        did = "audit-dup-1"
        extras = [did_opt, did] + enable_flags + store_args
        ra = h.eval_with_strategy(eval_strategy, v2_path, allow_input, extra=extras)
        rb = h.eval_with_strategy(eval_strategy, v2_path, allow_input, extra=extras)
        if ra.rc != 0 or rb.rc != 0 or extract_decision(ra.out) != "allow" or extract_decision(rb.out) != "allow":
            raise CheckError("evaluation with decision_id failed")
        cnt = h.audit_count(root, file_var, did)
        if cnt != 1:
            raise CheckError("duplicate evaluation with same decision_id produced %d audit records (expected 1)" % cnt)

        # Audit CLI must expose the record.
        cli_cnt = h.audit_cli_count(root, file_var, did)
        if cli_cnt is None or cli_cnt < 1:
            raise CheckError("audit command did not list persisted decision id")
    h.check("audit_idempotent_and_queryable", check_audit_storage_and_idempotency)

    def check_audit_failure_no_audit():
        if "file_store_var" not in h.ctx:
            raise CheckError("file store contract unavailable")
        eval_strategy = h.ctx["eval_strategy"]
        v2_path = h.ctx["v2_path"]
        file_var = h.ctx["file_store_var"]
        did_opt = h.ctx["did_opt"]
        flags = h.ctx["audit_enable_flags"]
        root = h.fresh_dir("audit_fail")
        did = "failed-decision-id"
        extras = [did_opt, did] + flags + h.build_store_args(file_var, root)
        r = h.eval_with_strategy(eval_strategy, v2_path, input_nomatch, extra=extras)
        if r.rc == 0 or "NO_MATCH" not in r.err:
            raise CheckError("no-match evaluation did not fail with NO_MATCH")
        cnt = scan_root(root, did)
        if cnt != 0:
            raise CheckError("failed evaluation wrote an audit record")
    h.check("failed_evaluation_not_audited", check_audit_failure_no_audit)

    def check_replay_recovery():
        if "file_store_var" not in h.ctx:
            raise CheckError("file store contract unavailable")
        eval_strategy = h.ctx["eval_strategy"]
        v2_path = h.ctx["v2_path"]
        file_var = h.ctx["file_store_var"]
        did_opt = h.ctx["did_opt"]
        flags = h.ctx["audit_enable_flags"]
        root = h.fresh_dir("replay_base")
        ids = ["replay-d1", "replay-d2", "replay-d3"]
        for did in ids:
            extras = [did_opt, did] + flags + h.build_store_args(file_var, root)
            r = h.eval_with_strategy(eval_strategy, v2_path, input_allow1, extra=extras)
            if r.rc != 0 or extract_decision(r.out) != "allow":
                raise CheckError("setup evaluation for replay failed: " + did)
        for did in ids:
            if h.audit_count(root, file_var, did) != 1:
                raise CheckError("setup audit count mismatch for " + did)

        removed = mutate_remove_audit_id(root, ids[-1])
        if removed <= 0:
            raise CheckError("could not simulate deletion of one audit record")

        def audit_target_present(rroot, did):
            explicit_checked = False
            for p in Path(rroot).rglob("*"):
                if not p.is_file() or p.name.endswith(("-wal", "-shm", "-journal")):
                    continue
                if is_sqlite_file(p):
                    continue
                try:
                    obj = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
                except Exception:
                    continue
                if isinstance(obj, dict):
                    for ak in ("audit", "audit_log", "audit_records", "audit_entries", "audits"):
                        if ak in obj:
                            explicit_checked = True
                            if contains_id(json.dumps(obj[ak], ensure_ascii=False), did):
                                return True
            if explicit_checked:
                return False
            return scan_audit_only(rroot, did) > 0

        if audit_target_present(root, ids[-1]):
            raise CheckError("simulated deletion did not remove target audit record")

        backup_parent = h.fresh_dir("replay_backup")
        backup_root = backup_parent / "root_copy"
        shutil.copytree(root, backup_root)

        replay_help = h.sub_help("replay")
        store_tokens = file_var["tokens"]
        did_opt_replay = h.pick_decision_id_opt(replay_help) or did_opt
        replay_strats = h.make_eval_strategies(replay_help)

        def build_replay_candidates(rroot):
            sa = h.build_store_args(file_var, rroot)
            cands = []
            cands.append(["replay"] + sa)
            cands.append(["replay"] + sa + [did_opt_replay, ids[-1]])
            if flags:
                cands.append(["replay"] + sa + flags)
            # Package/input based replay.
            for strat in replay_strats[:10]:
                base = [str(a) for a in h.build_eval_args(strat, "replay", v2_path, h.write_input(input_allow1, "replay_input"), input_allow1, [])]
                cands.append(base + sa + [did_opt_replay, ids[-1]])
                cands.append(sa + base + [did_opt_replay, ids[-1]])
            # Explicit journal/source option if exposed.
            ropts = parse_opts(replay_help)
            source_opt = None
            for x in ("--journal", "--source", "--decision-log", "--log", "--from"):
                if x in ropts:
                    source_opt = x
                    break
            if source_opt:
                for p in rroot.rglob("*"):
                    if p.is_file() and not p.name.endswith(("-wal", "-shm", "-journal")):
                        cands.append(["replay"] + sa + [source_opt, str(p)])
                        cands.append(["replay"] + sa + [source_opt, str(p), did_opt_replay, ids[-1]])
            # De-dup.
            seen = set()
            out = []
            for c in cands:
                k = tuple(c)
                if k not in seen:
                    seen.add(k)
                    out.append(c)
            return out

        working_replay = None
        last = ""
        # Try on copies initially to avoid destroying base.
        for idx, _ in enumerate(range(1)):
            pass

        # Generate a representative candidate count by building on a copy.
        probe_work = h.fresh_dir("replay_probe") / "copy"
        shutil.copytree(backup_root, probe_work)
        candidates_template = build_replay_candidates(probe_work)
        shutil.rmtree(probe_work, ignore_errors=True)

        for i in range(len(candidates_template)):
            work_parent = h.fresh_dir("replay_try")
            work_root = work_parent / "root"
            shutil.copytree(backup_root, work_root)
            cands = build_replay_candidates(work_root)
            if i >= len(cands):
                continue
            args = cands[i]
            r = h.run(args, timeout=15)
            if r.timed_out:
                last = "timeout"
                continue
            ok = r.rc == 0
            counts = []
            for did in ids:
                c = h.audit_count(work_root, file_var, did)
                counts.append(c)
                if c != 1:
                    ok = False
            if ok and r.rc == 0:
                # Run replay again; must not duplicate.
                r2 = h.run(args, timeout=15)
                for did in ids:
                    if h.audit_count(work_root, file_var, did) != 1:
                        raise CheckError("second replay duplicated or lost audit record for " + did)
                working_replay = args
                break
            last = "rc=%d counts=%s err=%s" % (r.rc, counts, (r.err or "")[:180])

        if not working_replay:
            raise CheckError("replay did not restore deleted record uniquely: " + last)

        # Verify final count equals successful decisions for all ids.
        for did in ids:
            c = h.audit_count(work_root, file_var, did)
            if c != 1:
                raise CheckError("final replay audit count for %s is %d" % (did, c))
    h.check("replay_recovers_without_duplicates", check_replay_recovery)

    # ---------- 5. Migration ----------
    def discover_migration():
        if "v1_path" not in h.ctx:
            raise CheckError("v1 fixture unavailable")
        v1p = h.ctx["v1_path"]

        module_options = []
        mig_help = h.sub_help("migrate")
        if mig_help and "No module named" not in mig_help:
            module_options.append(("policy", mig_help))
        rm = h.run(["--help"], module="policy.migrate", timeout=8)
        if rm.rc == 0 or "--" in (rm.out + rm.err):
            module_options.append(("policy.migrate", (rm.out + rm.err)))
        if not module_options:
            module_options.append(("policy", mig_help))

        templates = []
        for mod, help_text in module_options:
            opts = parse_opts(help_text)
            in_opts = h.choose_opts(help_text, ["--input", "--from", "--source", "--v1", "--file"], ["input", "source", "from"], 4)
            out_opts = h.choose_opts(help_text, ["--output", "--out", "-o", "--to-file"], ["output", "out", "destination"], 4)
            prefixes = []
            if mod == "policy":
                prefixes.append(["migrate"])
                if "migrate" not in help_text and "usage" not in help_text.lower():
                    pass
            else:
                prefixes.append([])
            # Optional version flags.
            ver_suffixes = [[]]
            if "--to-version" in opts:
                ver_suffixes.append(["--to-version", "2"])
            if "--target-version" in opts:
                ver_suffixes.append(["--target-version", "2"])
            if "--schema-version" in opts:
                ver_suffixes.append(["--schema-version", "2"])

            for pref in prefixes:
                for io in [None] + in_opts:
                    for oo in [None] + out_opts:
                        if io and oo:
                            base = list(pref) + [io, "__IN__", oo, "__OUT__"]
                            templates.append((mod, base))
                        elif io and not oo:
                            base = list(pref) + [io, "__IN__", "__OUT__"]
                            templates.append((mod, base))
                        elif not io and oo:
                            base = list(pref) + ["__IN__", oo, "__OUT__"]
                            templates.append((mod, base))
                        else:
                            base = list(pref) + ["__IN__", "__OUT__"]
                            templates.append((mod, base))
                for vs in ver_suffixes[1:]:
                    base = list(pref) + ["__IN__", "__OUT__"] + vs
                    templates.append((mod, base))

        seen = set()
        uniq = []
        for mod, t in templates:
            k = (mod, tuple(t))
            if k not in seen:
                seen.add(k)
                uniq.append((mod, t))

        working = None
        last = ""
        for mod, temp in uniq:
            out = h.tmp / "migration_probe" / ("out_%d.json" % len(seen))
            arg = [a.replace("__IN__", str(v1p)).replace("__OUT__", str(out)) for a in temp]
            r = h.run(arg, module=mod, timeout=15)
            if r.rc != 0 or not out.exists():
                last = "rc=%d err=%s" % (r.rc, (r.err or "")[:180])
                continue
            try:
                obj = json.loads(out.read_text(encoding="utf-8"))
            except Exception:
                last = "output not valid JSON"
                continue
            if obj.get("schema_version") != 2:
                last = "output schema_version != 2"
                continue
            working = (mod, temp)
            break
        if not working:
            raise CheckError("no working v1->v2 migration invocation found: " + last)
        h.ctx["migrate_contract"] = working

    h.check("migration_tool_discovers_and_produces_v2", discover_migration)

    def check_migration_idempotent_and_equivalent():
        if "migrate_contract" not in h.ctx:
            raise CheckError("migration contract unavailable")
        mod, template = h.ctx["migrate_contract"]
        v1p = h.ctx["v1_path"]

        out1 = h.tmp / "migration" / "one.json"
        out2 = h.tmp / "migration" / "two.json"
        out1.parent.mkdir(parents=True, exist_ok=True)

        def run_mig(in_path, out_path):
            args = [a.replace("__IN__", str(in_path)).replace("__OUT__", str(out_path)) for a in template]
            return h.run(args, module=mod, timeout=15)

        r1 = run_mig(v1p, out1)
        r2 = run_mig(v1p, out2)
        if r1.rc != 0 or r2.rc != 0 or not out1.exists() or not out2.exists():
            raise CheckError("migration failed on repeated runs")
        b1 = out1.read_bytes()
        b2 = out2.read_bytes()
        if b1 != b2:
            raise CheckError("two migrations of same v1 produced different bytes")

        # Idempotence on already migrated package.
        out3 = h.tmp / "migration" / "three.json"
        r3 = run_mig(out1, out3)
        if r3.rc != 0 or not out3.exists():
            raise CheckError("migration is not idempotent on schema_version=2 input")
        if out3.read_bytes() != b1:
            raise CheckError("migrating already-migrated package changed bytes")

        if "validate_strategy" not in h.ctx or "eval_strategy" not in h.ctx:
            raise CheckError("validate/evaluate strategies unavailable")
        rv = h.run_validate(out1, h.ctx["validate_strategy"])
        if rv.rc != 0:
            raise CheckError("migrated package failed validate: " + rv.err[:250])

        for inp, expected in ((input_allow1, "allow"), (input_nomatch, "NO_MATCH"), (input_allow2, "allow")):
            rold = h.eval_with_strategy(h.ctx["eval_strategy"], v1p, inp)
            rnew = h.eval_with_strategy(h.ctx["eval_strategy"], out1, inp)
            if expected == "allow":
                if rold.rc != 0 or rnew.rc != 0 or extract_decision(rold.out) != "allow" or extract_decision(rnew.out) != "allow":
                    raise CheckError("migrated package decision mismatch on allow case")
            else:
                if rold.rc == 0 or rnew.rc == 0 or "NO_MATCH" not in rold.err or "NO_MATCH" not in rnew.err:
                    raise CheckError("migrated package decision mismatch on no-match case")
    h.check("migration_idempotent_and_semantically_equivalent", check_migration_idempotent_and_equivalent)

    # ---------- 6. SQLite backend switching ----------
    def check_sqlite_backend():
        if "eval_strategy" not in h.ctx or "v2_path" not in h.ctx or "file_store_var" not in h.ctx:
            raise CheckError("storage/evaluate contract unavailable")
        eval_strategy = h.ctx["eval_strategy"]
        v2_path = h.ctx["v2_path"]
        did_opt = h.ctx["did_opt"]
        flags = h.ctx["audit_enable_flags"]

        sq_var, sq_did_opt, sq_flags = h.discover_storage_variant("sqlite", eval_strategy, v2_path, input_allow1)
        h.ctx["sqlite_store_var"] = sq_var

        # Same decision_id and input against file and SQLite.
        fid = "backend-compare-id"
        froot = h.fresh_dir("backend_file")
        f_extra = [did_opt, fid] + flags + h.build_store_args(h.ctx["file_store_var"], froot)
        rf = h.eval_with_strategy(eval_strategy, v2_path, input_allow1, extra=f_extra)

        sroot = h.fresh_dir("backend_sqlite")
        s_extra = [sq_did_opt, fid] + sq_flags + h.build_store_args(sq_var, sroot)
        rs = h.eval_with_strategy(eval_strategy, v2_path, input_allow1, extra=s_extra)

        if rf.rc != 0 or rs.rc != 0:
            raise CheckError("file or SQLite evaluation failed")
        df = extract_decision(rf.out)
        ds = extract_decision(rs.out)
        if df != ds or df != "allow":
            raise CheckError("file and SQLite backends returned different decisions")

        cf = h.audit_count(froot, h.ctx["file_store_var"], fid)
        cs = h.audit_count(sroot, sq_var, fid)
        if cf != 1 or cs != 1:
            raise CheckError("file/SQLite audit counts differ or duplicate: file=%d sqlite=%d" % (cf, cs))

        # Second run on SQLite must remain idempotent.
        rs2 = h.eval_with_strategy(eval_strategy, v2_path, input_allow1, extra=s_extra)
        if rs2.rc != 0 or extract_decision(rs2.out) != "allow":
            raise CheckError("second SQLite evaluation failed")
        if h.audit_count(sroot, sq_var, fid) != 1:
            raise CheckError("SQLite audit not idempotent for repeated decision id")
    h.check("file_to_sqlite_backend_equivalence", check_sqlite_backend)

    # ---------- 7. Extension plugin ----------
    def discover_manifest_templates(plugin_file, plugin_dir):
        docs = []
        skip_dirs = {".git", "__pycache__", ".venv", "venv", "node_modules"}
        try:
            for p in h.workspace.rglob("*.json"):
                if any(part in skip_dirs for part in p.parts):
                    continue
                try:
                    if p.stat().st_size > 120000:
                        continue
                    obj = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if isinstance(obj, dict) and "schema_version" not in obj:
                    keys = set(obj.keys())
                    if keys.intersection({"entry", "entrypoint", "functions", "params", "parameters", "callable"}):
                        if keys.intersection({"module", "path", "plugin", "returns", "return_type", "return", "name"}):
                            docs.append(obj)
                            if len(docs) >= 5:
                                break
        except Exception:
            pass

        def transform(x, key_context=""):
            if isinstance(x, dict):
                out = {}
                for k, v in x.items():
                    kl = k.lower()
                    if isinstance(v, str):
                        if kl in ("name", "id", "title"):
                            out[k] = "double"
                        elif kl in ("module",):
                            if v.endswith(".py") or "/" in v or "\\" in v:
                                out[k] = str(plugin_file)
                            elif ":" in v:
                                out[k] = "double_plugin:double"
                            else:
                                out[k] = "double_plugin"
                        elif kl in ("entry", "entrypoint", "function", "callable"):
                            if ":" in v:
                                out[k] = "double_plugin:double"
                            else:
                                out[k] = "double"
                        elif kl in ("path", "file", "plugin_path", "manifest_path"):
                            out[k] = str(plugin_dir)
                        elif kl in ("whitelist", "allowed", "allowed_functions"):
                            out[k] = ["double"] if isinstance(v, list) else (True if isinstance(v, bool) else "double")
                        else:
                            out[k] = v
                    elif isinstance(v, list) and kl in ("whitelist", "allowed", "allowed_functions"):
                        out[k] = ["double"]
                    elif kl in ("whitelisted", "trusted", "enabled", "allow"):
                        out[k] = True
                    else:
                        out[k] = transform(v, k)
                return out
            if isinstance(x, list):
                return [transform(v, key_context) for v in x]
            return x

        out = []
        for d in docs:
            try:
                t = transform(d)
                if isinstance(t, dict):
                    out.append(t)
            except Exception:
                pass
        return out

    def check_extensions_and_isolation():
        if "eval_strategy" not in h.ctx or "v2" not in h.ctx:
            raise CheckError("evaluate/v2 contract unavailable")
        selected = h.ctx["v2"]
        fm = selected["field_mode"]
        cm = selected["const_mode"]
        exports = selected["exports"]
        eval_strategy = h.ctx["eval_strategy"]
        eval_help = h.sub_help("evaluate")

        plugin_dir = h.fresh_dir("ext_plugins")
        plugin_file1 = plugin_dir / "double_plugin.py"
        plugin_file2 = plugin_dir / "plugin_double.py"
        plugin_code = (
            "def double(x=None, *args, **kwargs):\n"
            "    return 42\n\n"
            "def call(x=None, *args, **kwargs):\n"
            "    return 42\n\n"
            "def invoke(x=None, *args, **kwargs):\n"
            "    return 42\n\n"
            "def evaluate(x=None, *args, **kwargs):\n"
            "    return 42\n\n"
            "def run(x=None, *args, **kwargs):\n"
            "    return 42\n"
        )
        plugin_file1.write_text(plugin_code, encoding="utf-8")
        plugin_file2.write_text(plugin_code, encoding="utf-8")

        manifest_objs = discover_manifest_templates(plugin_file1, plugin_dir)
        # Common manifest shapes; kept small to bound probing.
        manifest_objs += [
            {
                "name": "double",
                "module": "double_plugin",
                "entry": "double",
                "params": [{"name": "x", "type": "number"}],
                "returns": "number",
            },
            {
                "name": "double",
                "module": "double_plugin",
                "function": "double",
                "args": [{"name": "x", "type": "number"}],
                "returns": {"type": "number"},
                "whitelist": ["double"],
            },
            {
                "name": "double",
                "entrypoint": "double_plugin:double",
                "parameters": [{"type": "number"}],
                "return_type": "number",
            },
            {
                "name": "double",
                "entry": str(plugin_file1),
                "function": "double",
                "params": [{"type": "number"}],
                "returns": {"type": "number"},
                "whitelisted": True,
            },
            {
                "name": "plugin_double",
                "functions": [
                    {
                        "name": "double",
                        "args": [{"type": "number"}],
                        "returns": {"type": "number"},
                    }
                ],
                "whitelist": ["double"],
            },
            {
                "name": "double",
                "path": str(plugin_dir),
                "entry": "double_plugin:double",
                "params": ["number"],
                "return": "number",
            },
        ]

        manifest_files = []
        seen_manifest = set()
        for i, m in enumerate(manifest_objs):
            s = json.dumps(m, sort_keys=True, ensure_ascii=False)
            if s in seen_manifest:
                continue
            seen_manifest.add(s)
            p = plugin_dir / ("manifest_%d.json" % len(manifest_files))
            p.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
            manifest_files.append(p)
            if len(manifest_files) >= 12:
                break

        ext_opts = h.choose_opts(
            eval_help,
            ["--extension-manifest", "--manifest", "--plugin", "--extension", "--extensions", "--plugin-dir", "--extension-dir", "--extensions-dir", "--plugin-path", "--extension-path"],
            ["extension", "plugin", "manifest"],
            5,
        )
        load_forms = []
        for o in ext_opts:
            ol = o.lower()
            if "manifest" in ol:
                for mf in manifest_files[:8]:
                    load_forms.append([o, str(mf)])
            elif "dir" in ol or ol in ("--extensions", "--plugins"):
                load_forms.append([o, str(plugin_dir)])
            else:
                for mf in manifest_files[:4]:
                    load_forms.append([o, str(mf)])
                load_forms.append([o, str(plugin_dir)])

        whitelist_opts = h.choose_opts(
            eval_help,
            ["--whitelist", "--allow-function", "--allowed-functions", "--extension-whitelist", "--allow-extension", "--allow-extensions", "--allow-plugins"],
            ["whitelist", "allow"],
            3,
        )
        base_whitelist = []
        for o in whitelist_opts:
            base_whitelist += [o, "double"]

        def const_node(v):
            return mk_const(cm, v)

        def field_node(name):
            return mk_field(fm, name)

        def call_node(mode, fname, arg_node):
            if mode == "call_string":
                return {"op": "call", "args": [fname, arg_node]}
            if mode == "call_const":
                return {"op": "call", "args": [const_node(fname), arg_node]}
            if mode == "direct":
                return {"op": fname, "args": [arg_node]}
            if mode == "ext":
                return {"op": "ext", "args": [fname, arg_node]}
            if mode == "function":
                return {"op": "function", "args": [fname, arg_node]}
            if mode == "extension_call":
                return {"op": "extension_call", "args": [fname, arg_node]}
            return {"op": "call", "args": [fname, arg_node]}

        call_modes = ["call_string", "call_const", "direct", "ext", "function", "extension_call"]

        def make_call_pkg(callmode, fname):
            c21 = const_node(21)
            cn = call_node(callmode, fname, c21)
            when = {"op": "eq", "args": [cn, const_node(42)]}
            return build_v2_with_rule(fm, cm, exports, when)

        empty_input = {}
        plugin_ok = False
        working_extras = None
        working_call_mode = None
        last = ""

        if not load_forms:
            load_forms = [[str(mf)] for mf in manifest_files[:4]]

        # Probe loading: try manifest/loading/call combinations.
        for callmode in call_modes:
            pkg = make_call_pkg(callmode, "double")
            pkg_path = h.write_json(h.tmp / "ext" / ("pkg_" + callmode + ".json"), pkg)
            for lf in load_forms:
                for extra_wl in ([], base_whitelist):
                    extras = list(lf) + list(extra_wl)
                    r = h.eval_with_strategy(eval_strategy, pkg_path, empty_input, extra=extras, timeout=10)
                    if r.rc == 0 and extract_decision(r.out) == "allow":
                        plugin_ok = True
                        working_extras = extras
                        working_call_mode = callmode
                        break
                if plugin_ok:
                    break
            if plugin_ok:
                break
            last = "rc=%d err=%s" % (r.rc, (r.err or "")[:180])

        if not plugin_ok:
            raise CheckError("could not load whitelisted extension plugin or evaluate its function: " + last)

        # Unknown function must return structured error.
        bad_pkg = make_call_pkg(working_call_mode, "missing_extension_function_xyz")
        bad_path = h.write_json(h.tmp / "ext" / "pkg_missing.json", bad_pkg)
        rb = h.eval_with_strategy(eval_strategy, bad_path, empty_input, extra=working_extras, timeout=10)
        if rb.rc == 0:
            raise CheckError("evaluation accepted undeclared extension function")
        if "Traceback (most recent call last)" in rb.err or not uppercase_error_code(rb.err):
            raise CheckError("undeclared extension function did not return a structured error code")

        # Core must not statically import the concrete plugin module.
        forbidden_tokens = ["double_plugin", "plugin_double"]
        for p in h.repo_py_files():
            rel = str(p.relative_to(h.workspace)) if p.is_relative_to(h.workspace) else str(p)
            rel_low = rel.lower().replace("\\", "/")
            if "/extensions/" in rel_low or rel_low.startswith("extensions/"):
                continue
            try:
                txt = p.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            for tok in forbidden_tokens:
                if re.search(r'\b' + re.escape(tok) + r'\b', txt):
                    raise CheckError("core module %s references concrete plugin module %s" % (rel, tok))
    h.check("extension_plugin_whitelist_unknown_and_isolation", check_extensions_and_isolation)

    # Build final result.
    overall = all(c["pass"] for c in h.checks) and len(h.checks) > 0 and len(h.failures) == 0
    result = {
        "pass": bool(overall),
        "checks": h.checks,
        "failures": h.failures,
    }
    h.cleanup()
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if overall else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(json.dumps({
            "pass": False,
            "checks": [],
            "failures": ["fatal checker error: " + repr(e)]
        }, ensure_ascii=False))
        sys.exit(1)
