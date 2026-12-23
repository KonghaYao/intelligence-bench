#!/usr/bin/env python3
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
from collections import Counter


CHECKS = []
FAILURES = []


class Abort(Exception):
    pass


def record(name, ok, detail=""):
    ok = bool(ok)
    CHECKS.append({"name": name, "pass": ok})
    if not ok:
        msg = name
        if detail:
            msg += ": " + str(detail)
        FAILURES.append(msg)
    return ok


def must(name, ok, detail=""):
    if not record(name, ok, detail):
        raise Abort()


def normalize_key(key):
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def ro_conn(path):
    abspath = os.path.abspath(path)
    uri = "file:" + urllib.parse.quote(abspath, safe="/") + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=10)


def quote_ident(name):
    return '"' + str(name).replace('"', '""') + '"'


def is_sqlite_file(path):
    try:
        if not os.path.isfile(path):
            return False
        with open(path, "rb") as f:
            return f.read(16) == b"SQLite format 3\x00"
    except Exception:
        return False


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def norm_value(v):
    if isinstance(v, bytes):
        return ("blob", v.hex())
    if v is None or isinstance(v, (int, float, str)):
        return v
    return repr(v)


def table_names_from_conn(con):
    return [
        r[0]
        for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
    ]


def db_full_state(path):
    if not os.path.exists(path):
        return None
    con = ro_conn(path)
    try:
        user_version = con.execute("PRAGMA user_version").fetchone()[0]
        application_id = con.execute("PRAGMA application_id").fetchone()[0]
        objects = [
            (r[0], r[1], r[2], r[3] or "")
            for r in con.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master "
                "ORDER BY type, name"
            ).fetchall()
        ]
        tables = table_names_from_conn(con)
        data = {}
        for t in tables:
            cols = [c[1] for c in con.execute(
                "PRAGMA table_info(" + quote_ident(t) + ")"
            ).fetchall()]
            rows_raw = con.execute(
                "SELECT * FROM " + quote_ident(t)
            ).fetchall()
            rows = []
            for row in rows_raw:
                rows.append(tuple(norm_value(v) for v in row))
            rows.sort(key=lambda x: repr(x))
            data[t] = (tuple(cols), tuple(rows))
        return {
            "user_version": user_version,
            "application_id": application_id,
            "objects": tuple(objects),
            "data": data,
        }
    finally:
        con.close()


def specific_db_state(path, table_names):
    st = db_full_state(path)
    if st is None:
        return None
    names = set(table_names)
    objs = tuple(
        o for o in st["objects"]
        if o[1] in names or o[2] in names
    )
    data = {n: st["data"].get(n) for n in table_names}
    return {"objects": objs, "data": data}


def db_table_exists(path, table):
    try:
        con = ro_conn(path)
        try:
            row = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            return row is not None
        finally:
            con.close()
    except Exception:
        return False


def db_table_columns(path, table):
    con = ro_conn(path)
    try:
        return [
            r[1] for r in con.execute(
                "PRAGMA table_info(" + quote_ident(table) + ")"
            ).fetchall()
        ]
    finally:
        con.close()


def db_rows(path, query, params=()):
    con = ro_conn(path)
    try:
        return con.execute(query, params).fetchall()
    finally:
        con.close()


def copy_sqlite(src, dst):
    if os.path.exists(dst):
        os.remove(dst)
    s = ro_conn(src)
    d = sqlite3.connect(dst)
    try:
        s.backup(d)
        d.commit()
    finally:
        d.close()
        s.close()


def make_seed_db(path):
    con = sqlite3.connect(path)
    try:
        con.execute(
            "CREATE TABLE seed_items ("
            "id INTEGER PRIMARY KEY, name TEXT NOT NULL, qty INTEGER NOT NULL)"
        )
        con.executemany(
            "INSERT INTO seed_items(id, name, qty) VALUES (?, ?, ?)",
            [(1, "alpha", 10), (2, "beta", 20)],
        )
        con.commit()
    finally:
        con.close()


def write_migration(directory, filename, sql):
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, filename)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(sql)
    return path


def migration_version(filename):
    m = re.match(r"^0*(\d+)", os.path.basename(filename))
    if not m:
        return None
    try:
        return int(m.group(1))
    except Exception:
        return None


def create_base_migrations(md):
    os.makedirs(md, exist_ok=True)
    write_migration(
        md,
        "001_create_items.sql",
        "CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL);\n"
        "INSERT INTO items(id, name) VALUES (1, 'item_one'), (2, 'item_two');\n",
    )
    write_migration(
        md,
        "002_create_orders.sql",
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, item_id INTEGER, note TEXT);\n"
        "INSERT INTO orders(id, item_id, note) VALUES (1, 1, 'first'), (2, 2, 'second');\n",
    )


def cli_env(workspace, extra=None):
    env = os.environ.copy()
    env.pop("SCHEMAGUARD_FAULT", None)
    old_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = workspace + ((os.pathsep + old_pp) if old_pp else "")
    if extra:
        env.update(extra)
    return env


def run_cli(workspace, args, extra_env=None, timeout=90):
    cmd = [sys.executable, "-m", "schemaguard"] + [str(a) for a in args]
    return subprocess.run(
        cmd,
        cwd=workspace,
        env=cli_env(workspace, extra_env),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        timeout=timeout,
    )


def popen_cli(workspace, args, extra_env=None):
    cmd = [sys.executable, "-m", "schemaguard"] + [str(a) for a in args]
    return subprocess.Popen(
        cmd,
        cwd=workspace,
        env=cli_env(workspace, extra_env),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
    )


def parse_json_output(text):
    if not text:
        return None
    s = text.strip()
    try:
        return json.loads(s)
    except Exception:
        pass
    dec = json.JSONDecoder()
    best = None
    for i, ch in enumerate(s):
        if ch not in "[{":
            continue
        try:
            obj, end = dec.raw_decode(s[i:])
        except Exception:
            continue
        if best is None or end > best[0]:
            best = (end, obj)
    return best[1] if best else None


def get_check_json(result):
    obj = parse_json_output(result.stdout)
    if obj is None:
        obj = parse_json_output(result.stderr)
    return obj


def find_field(obj, aliases):
    norm_aliases = [normalize_key(a) for a in aliases]

    def walk(x):
        if isinstance(x, dict):
            for k, v in x.items():
                if normalize_key(k) in norm_aliases:
                    return v, True
            for v in x.values():
                got, ok = walk(v)
                if ok:
                    return got, True
        elif isinstance(x, (list, tuple)):
            for v in x:
                got, ok = walk(v)
                if ok:
                    return got, True
        return None, False

    val, ok = walk(obj)
    if ok:
        return val, True

    # Lenient suffix/substring match for slightly different field names.
    def walk2(x):
        if isinstance(x, dict):
            for k, v in x.items():
                nk = normalize_key(k)
                if any(nk.endswith(a) or a.endswith(nk) for a in norm_aliases if a):
                    return v, True
            for v in x.values():
                got, ok2 = walk2(v)
                if ok2:
                    return got, True
        elif isinstance(x, (list, tuple)):
            for v in x:
                got, ok2 = walk2(v)
                if ok2:
                    return got, True
        return None, False

    return walk2(obj)


def effectively_empty(val):
    if val is None or val is False:
        return True
    if isinstance(val, str):
        s = val.strip().lower()
        return s == "" or s in (
            "ok", "clean", "none", "no_drift", "no drift", "empty",
            "normal", "matched"
        )
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return val == 0
    if isinstance(val, (list, tuple, set)):
        return len(val) == 0
    if isinstance(val, dict):
        if not val:
            return True
        norm = {normalize_key(k): v for k, v in val.items()}
        if any(norm.get(f) is True for f in ("detected", "drift", "hasdrift", "isdrift", "mismatch")):
            return False
        if any(norm.get(f) is False for f in ("detected", "drift", "hasdrift", "isdrift")):
            return True
        if any(
            k in norm and effectively_empty(norm[k])
            for k in ("differences", "mismatches", "drifts", "items", "details")
        ):
            return True
        for k, v in val.items():
            nk = normalize_key(k)
            if nk in ("count", "total", "number") and isinstance(v, (int, float)) and v == 0:
                continue
            if nk in ("detected", "drift", "hasdrift", "ok") and v is False:
                continue
            if not effectively_empty(v):
                return False
        return True
    return False


def version_value_matches(v, version):
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return v == version
    if isinstance(v, float):
        return int(v) == version and v == int(v)
    if isinstance(v, str):
        s = v.strip().lower()
        m = re.match(r"^0*(\d+)(?:[_\-. ].*)?$", s)
        if m and int(m.group(1)) == version:
            return True
        m2 = re.search(r"(?:^|[/\\])0*(\d+)(?:[_\-. ].*)?$", s)
        if m2 and int(m2.group(1)) == version:
            return True
        if s in (f"v{version}", f"version{version}", f"version_{version}"):
            return True
    return False


def contains_version(obj, version):
    if isinstance(obj, (list, tuple, set)):
        return any(contains_version(v, version) for v in obj)
    if isinstance(obj, dict):
        for k, v in obj.items():
            if version_value_matches(k, version):
                return True
            nk = normalize_key(k)
            if nk in (
                "version", "versionnum", "versionid", "id",
                "filename", "file", "name", "migration", "migrationversion"
            ):
                if contains_version(v, version):
                    return True
        return any(contains_version(v, version) for v in obj.values())
    return version_value_matches(obj, version)


def collect_hex_strings(obj):
    found = set()
    if isinstance(obj, str):
        for m in re.findall(r"[0-9a-fA-F]{64}", obj):
            found.add(m.lower())
    elif isinstance(obj, dict):
        for k, v in obj.items():
            found |= collect_hex_strings(k)
            found |= collect_hex_strings(v)
    elif isinstance(obj, (list, tuple, set)):
        for v in obj:
            found |= collect_hex_strings(v)
    return found


def make_verifier(root):
    path = os.path.join(root, "sg_verifier.py")
    code = r'''
import os
import sqlite3
import sys
import time

mode = sys.argv[1] if len(sys.argv) > 1 else "ok"
db = os.environ.get("SCHEMAGUARD_DB")
if not db:
    sys.stderr.write("SCHEMAGUARD_DB missing\n")
    sys.exit(2)
if not os.path.exists(db):
    sys.stderr.write("database missing\n")
    sys.exit(2)
try:
    con = sqlite3.connect(db, timeout=10)
except Exception as exc:
    sys.stderr.write("open failed: %r\n" % (exc,))
    sys.exit(2)

def table_exists(name):
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone()
    return row is not None

try:
    con.execute("SELECT 1").fetchone()
    if mode == "ok":
        con.close()
        sys.exit(0)
    if mode == "sleep":
        time.sleep(float(sys.argv[2]))
        con.close()
        sys.exit(0)
    if mode == "reject_table":
        name = sys.argv[2]
        con.close()
        sys.exit(1 if table_exists(name) else 0)
    con.close()
    sys.exit(2)
except SystemExit:
    raise
except Exception as exc:
    sys.stderr.write("verifier error: %r\n" % (exc,))
    try:
        con.close()
    except Exception:
        pass
    sys.exit(2)
'''
    with open(path, "w", encoding="utf-8") as f:
        f.write(code)
    return path


def verify_cmd(verifier, *args):
    parts = [sys.executable, verifier] + [str(a) for a in args]
    return " ".join(shlex.quote(p) for p in parts)


def lock_path_for(db):
    return db + ".schemaguard.lock"


def write_lock(db, pid, heartbeat_ms):
    lp = lock_path_for(db)
    with open(lp, "w", encoding="utf-8") as f:
        json.dump({"pid": int(pid), "heartbeat_at_ms": int(heartbeat_ms)}, f)
    return lp


def dead_pid():
    candidates = [2147483647, 2147483646, 2000000000, 999999, 424242]
    for p in candidates:
        try:
            os.kill(p, 0)
        except ProcessLookupError:
            return p
        except Exception:
            return p
    return 2147483647


def tree_file_paths(root):
    result = set()
    if not os.path.isdir(root):
        return result
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git")]
        for fn in files:
            p = os.path.join(base, fn)
            rel = os.path.relpath(p, root)
            result.add(rel)
    return result


def scan_all_table_rows(path):
    con = ro_conn(path)
    try:
        tables = table_names_from_conn(con)
        result = []
        for t in tables:
            cols = [c[1] for c in con.execute(
                "PRAGMA table_info(" + quote_ident(t) + ")"
            ).fetchall()]
            rows = con.execute(
                "SELECT * FROM " + quote_ident(t)
            ).fetchall()
            result.append((t, cols, rows))
        return result
    finally:
        con.close()


def has_rejected_marker(db, version):
    try:
        for table, cols, rows in scan_all_table_rows(db):
            for row in rows:
                version_match = False
                texts = []
                for v in row:
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        if int(v) == version:
                            version_match = True
                    if isinstance(v, str):
                        texts.append(v.lower())
                        if version_value_matches(v, version):
                            version_match = True
                        if re.search(r"(?:^|[_\-/])0*%d(?:[_\-.]|$)" % version, v):
                            version_match = True
                    elif v is not None:
                        texts.append(str(v).lower())
                joined = (table + " " + " ".join(texts)).lower()
                if version_match and re.search(
                    r"reject|denied|rollback|rolled.?back|failed|abort|discard",
                    joined,
                ):
                    return True
        return False
    except Exception:
        return False


def sqlite_files_with_table_column(root, table, column=None):
    found = []
    if not os.path.isdir(root):
        return found
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git")]
        for fn in files:
            if fn.endswith(("-wal", "-shm", "-journal")):
                continue
            p = os.path.join(base, fn)
            if not is_sqlite_file(p):
                continue
            try:
                con = ro_conn(p)
                try:
                    exists = con.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (table,),
                    ).fetchone()
                    if not exists:
                        continue
                    cols = [r[1] for r in con.execute(
                        "PRAGMA table_info(" + quote_ident(table) + ")"
                    ).fetchall()]
                    if column is None or column in cols:
                        found.append(p)
                finally:
                    con.close()
            except Exception:
                continue
    return found


def has_rollback_snapshot_evidence(root, main_db):
    main_real = os.path.realpath(main_db)
    for p in sqlite_files_with_table_column(root, "seed_items"):
        if os.path.realpath(p) == main_real:
            continue
        if db_table_exists(p, "items") and not db_table_exists(p, "forbidden"):
            return True
    return False


def find_forensic_copy(root, main_db):
    main_real = os.path.realpath(main_db)
    for p in sqlite_files_with_table_column(root, "items", "rogue_col"):
        if os.path.realpath(p) != main_real:
            return p
    return None


def get_http_check_field(obj, aliases):
    return find_field(obj, aliases)


def run_check_json(workspace, db, md, name_prefix, expect_zero=None):
    r = run_cli(workspace, ["check", "--db", db, "--migrations", md, "--json"])
    obj = get_check_json(r)
    if expect_zero is True:
        must(name_prefix + "_exit_zero", r.returncode == 0,
             "rc=%s stderr=%s" % (r.returncode, r.stderr[-500:]))
    elif expect_zero is False:
        must(name_prefix + "_exit_nonzero", r.returncode != 0,
             "rc=0 stdout=%s" % r.stdout[-500:])
    must(name_prefix + "_json_object", isinstance(obj, dict),
         "stdout=%r stderr=%r" % (r.stdout[-500:], r.stderr[-500:]))
    return r, obj


def scenario_1_normal_apply_and_rejected(workspace, root, verifier):
    base = os.path.join(root, "s1")
    os.makedirs(base)
    db = os.path.join(base, "app.db")
    md = os.path.join(base, "migrations")
    make_seed_db(db)
    create_base_migrations(md)
    ok_cmd = verify_cmd(verifier, "ok")

    r = run_cli(workspace, [
        "apply", "--db", db, "--migrations", md, "--verify-cmd", ok_cmd
    ])
    must("s1_apply_two_migrations_exit_zero", r.returncode == 0,
         "rc=%s stderr=%s" % (r.returncode, r.stderr[-800:]))
    must("s1_seed_rows_intact",
         db_rows(db, "SELECT id, name, qty FROM seed_items ORDER BY id") ==
         [(1, "alpha", 10), (2, "beta", 20)])
    must("s1_items_object_and_rows",
         db_table_exists(db, "items") and
         db_rows(db, "SELECT id, name FROM items ORDER BY id") ==
         [(1, "item_one"), (2, "item_two")])
    must("s1_orders_object_and_rows",
         db_table_exists(db, "orders") and
         db_rows(db, "SELECT id, item_id, note FROM orders ORDER BY id") ==
         [(1, 1, "first"), (2, 2, "second")])
    must("s1_lock_released_after_apply", not os.path.exists(lock_path_for(db)))

    _, obj = run_check_json(workspace, db, md, "s1_positive_check", True)
    applied, aok = find_field(obj, [
        "applied", "applied_versions", "applied_migrations", "appliedMigrations"
    ])
    pending, pok = find_field(obj, [
        "pending", "pending_versions", "pending_migrations", "pendingMigrations"
    ])
    drift, dok = find_field(obj, [
        "checksum_drift", "checksum_drifts", "checksum_mismatches",
        "checksum_errors", "hash_drift"
    ])
    sdrift, sdok = find_field(obj, [
        "schema_drift", "schemaDiff", "schema_diff"
    ])
    must("s1_check_reports_applied_1_2",
         aok and contains_version(applied, 1) and contains_version(applied, 2),
         "applied=%r" % (applied,))
    must("s1_check_reports_no_pending", pok and effectively_empty(pending),
         "pending=%r" % (pending,))
    must("s1_check_reports_empty_checksum_drift", dok and effectively_empty(drift),
         "checksum_drift=%r" % (drift,))
    must("s1_check_reports_empty_schema_drift", sdok and effectively_empty(sdrift),
         "schema_drift=%r" % (sdrift,))

    write_migration(
        md,
        "003_create_forbidden.sql",
        "CREATE TABLE forbidden (id INTEGER PRIMARY KEY, note TEXT);\n"
        "INSERT INTO forbidden(id, note) VALUES (1, 'must-not-remain');\n",
    )
    reject_cmd = verify_cmd(verifier, "reject_table", "forbidden")
    before = specific_db_state(db, ["seed_items", "items", "orders"])
    r = run_cli(workspace, [
        "apply", "--db", db, "--migrations", md, "--verify-cmd", reject_cmd
    ])
    must("s1_rejected_apply_nonzero", r.returncode != 0,
         "rc=0 stdout=%s" % r.stdout[-500:])
    after = specific_db_state(db, ["seed_items", "items", "orders"])
    must("s1_failed_apply_schema_and_data_restored", before == after,
         "application state changed")
    must("s1_forbidden_table_absent", not db_table_exists(db, "forbidden"))
    must("s1_lock_released_after_rejection",
         not os.path.exists(lock_path_for(db)))

    rr, obj2 = run_check_json(workspace, db, md, "s1_post_rejection_check", True)
    p2, p2ok = find_field(obj2, [
        "pending", "pending_versions", "pending_migrations", "pendingMigrations"
    ])
    a2, a2ok = find_field(obj2, [
        "applied", "applied_versions", "applied_migrations", "appliedMigrations"
    ])
    must("s1_rejected_version_not_applied",
         a2ok and not contains_version(a2, 3), "applied=%r" % (a2,))
    must("s1_rejected_version_remains_pending",
         p2ok and contains_version(p2, 3), "pending=%r" % (p2,))
    rejected_ok = has_rejected_marker(db, 3)
    if not rejected_ok and isinstance(obj2, dict):
        text = json.dumps(obj2, ensure_ascii=False).lower()
        rejected_ok = bool(re.search(
            r"reject|denied|rollback|discard", text
        )) and contains_version(obj2, 3)
    must("s1_rejected_version_marked", rejected_ok)
    must("s1_rollback_evidence_present",
         rejected_ok or has_rollback_snapshot_evidence(base, db))


def scenario_2_faults_and_recover(workspace, root, verifier):
    base = os.path.join(root, "s2")
    os.makedirs(base)
    db = os.path.join(base, "fault.db")
    md = os.path.join(base, "migrations")
    make_seed_db(db)
    write_migration(
        md,
        "001_fault_ok.sql",
        "CREATE TABLE fault_items (id INTEGER PRIMARY KEY, note TEXT);\n"
        "INSERT INTO fault_items(id, note) VALUES (1, 'committed-before-mark');\n",
    )
    ok_cmd = verify_cmd(verifier, "ok")

    r = run_cli(
        workspace,
        ["apply", "--db", db, "--migrations", md, "--verify-cmd", ok_cmd],
        extra_env={"SCHEMAGUARD_FAULT": "after_sql_before_mark"},
    )
    must("s2_after_sql_fault_nonzero", r.returncode != 0,
         "rc=0 stdout=%s" % r.stdout[-500:])

    pre_recover_check = run_cli(
        workspace,
        ["check", "--db", db, "--migrations", md, "--json"],
    )
    must("s2_check_detects_unfinished_state", pre_recover_check.returncode != 0,
         "rc=0 stdout=%s" % pre_recover_check.stdout[-500:])

    r = run_cli(
        workspace,
        ["recover", "--db", db, "--migrations", md, "--verify-cmd", ok_cmd],
    )
    must("s2_after_sql_recover_zero", r.returncode == 0,
         "rc=%s stderr=%s" % (r.returncode, r.stderr[-800:]))
    must("s2_after_sql_fault_table_committed",
         db_table_exists(db, "fault_items") and
         db_rows(db, "SELECT id, note FROM fault_items ORDER BY id") ==
         [(1, "committed-before-mark")])
    _, obj = run_check_json(workspace, db, md, "s2_after_sql_check", True)
    av, avok = find_field(obj, [
        "applied", "applied_versions", "applied_migrations", "appliedMigrations"
    ])
    must("s2_after_sql_recover_marks_applied",
         avok and contains_version(av, 1), "applied=%r" % (av,))
    must("s2_lock_released_after_recover", not os.path.exists(lock_path_for(db)))

    state_once = db_full_state(db)
    r = run_cli(
        workspace,
        ["recover", "--db", db, "--migrations", md, "--verify-cmd", ok_cmd],
    )
    must("s2_recover_second_run_zero", r.returncode == 0,
         "rc=%s stderr=%s" % (r.returncode, r.stderr[-800:]))
    must("s2_recover_idempotent", db_full_state(db) == state_once)

    r = run_cli(
        workspace,
        ["apply", "--db", db, "--migrations", md, "--verify-cmd", ok_cmd],
    )
    must("s2_reapply_after_recover_zero", r.returncode == 0,
         "rc=%s stderr=%s" % (r.returncode, r.stderr[-800:]))
    must("s2_reapply_did_not_duplicate",
         db_rows(db, "SELECT COUNT(*) FROM fault_items")[0][0] == 1)

    write_migration(
        md,
        "002_rejected_after_mark.sql",
        "CREATE TABLE bad_table (id INTEGER PRIMARY KEY);\n"
        "INSERT INTO bad_table(id) VALUES (1);\n",
    )
    reject_bad = verify_cmd(verifier, "reject_table", "bad_table")
    before = specific_db_state(db, ["seed_items", "fault_items"])
    r = run_cli(
        workspace,
        ["apply", "--db", db, "--migrations", md, "--verify-cmd", reject_bad],
        extra_env={"SCHEMAGUARD_FAULT": "after_mark_before_verify"},
    )
    must("s2_after_mark_fault_nonzero", r.returncode != 0,
         "rc=0 stdout=%s" % r.stdout[-500:])

    r = run_cli(
        workspace,
        ["recover", "--db", db, "--migrations", md, "--verify-cmd", reject_bad],
    )
    must("s2_after_mark_recover_zero", r.returncode == 0,
         "rc=%s stderr=%s" % (r.returncode, r.stderr[-800:]))
    must("s2_rejected_after_mark_table_removed",
         not db_table_exists(db, "bad_table"))
    must("s2_rejected_after_mark_seed_and_prior_data_preserved",
         specific_db_state(db, ["seed_items", "fault_items"]) == before)
    must("s2_seed_rows_complete_after_recover",
         db_rows(db, "SELECT id, name, qty FROM seed_items ORDER BY id") ==
         [(1, "alpha", 10), (2, "beta", 20)])
    _, obj2 = run_check_json(workspace, db, md, "s2_after_mark_check", True)
    av2, av2ok = find_field(obj2, [
        "applied", "applied_versions", "applied_migrations", "appliedMigrations"
    ])
    pv2, pv2ok = find_field(obj2, [
        "pending", "pending_versions", "pending_migrations", "pendingMigrations"
    ])
    must("s2_rejected_after_mark_not_applied",
         av2ok and not contains_version(av2, 2), "applied=%r" % (av2,))
    must("s2_rejected_after_mark_pending",
         pv2ok and contains_version(pv2, 2), "pending=%r" % (pv2,))
    must("s2_lock_released_after_mark_recover",
         not os.path.exists(lock_path_for(db)))


def scenario_3_checksum_tamper_and_repair(workspace, root, verifier):
    base = os.path.join(root, "s3")
    os.makedirs(base)
    db = os.path.join(base, "tamper.db")
    md = os.path.join(base, "migrations")
    make_seed_db(db)
    create_base_migrations(md)
    ok_cmd = verify_cmd(verifier, "ok")
    r = run_cli(workspace, [
        "apply", "--db", db, "--migrations", md, "--verify-cmd", ok_cmd
    ])
    must("s3_initial_apply_zero", r.returncode == 0,
         "rc=%s stderr=%s" % (r.returncode, r.stderr[-800:]))

    write_migration(
        md,
        "003_pending_after_tamper.sql",
        "CREATE TABLE pending_after_tamper (id INTEGER PRIMARY KEY);\n",
    )
    m1 = os.path.join(md, "001_create_items.sql")
    with open(m1, "rb") as f:
        original = f.read()
    expected_sha = sha256_bytes(original)
    with open(m1, "ab") as f:
        f.write(b"\n-- tampered by acceptance test\n")
    with open(m1, "rb") as f:
        actual_sha = sha256_bytes(f.read())

    _, obj = run_check_json(workspace, db, md, "s3_tampered_check", False)
    drift, dok = find_field(obj, [
        "checksum_drift", "checksum_drifts", "checksum_mismatches",
        "checksum_errors", "hash_drift"
    ])
    must("s3_checksum_drift_field_present", dok, "json=%r" % (obj,))
    must("s3_checksum_drift_not_empty", dok and not effectively_empty(drift),
         "drift=%r" % (drift,))
    drift_text = json.dumps(drift, ensure_ascii=False).lower() if dok else ""
    must("s3_checksum_drift_has_expected_digest",
         expected_sha in drift_text, "expected=%s drift=%s" % (expected_sha, drift_text))
    must("s3_checksum_drift_has_actual_digest",
         actual_sha in drift_text, "actual=%s drift=%s" % (actual_sha, drift_text))
    must("s3_checksum_drift_identifies_version_1",
         contains_version(drift, 1) or "001_create_items.sql" in drift_text,
         "drift=%s" % drift_text)

    files_before = tree_file_paths(base)
    db_before = db_full_state(db)
    r = run_cli(workspace, ["apply", "--db", db, "--migrations", md])
    must("s3_apply_refuses_checksum_drift", r.returncode != 0,
         "rc=0 stdout=%s" % r.stdout[-500:])
    must("s3_apply_does_not_modify_db_before_snapshot",
         db_full_state(db) == db_before)
    must("s3_apply_creates_no_snapshot_or_residual_file",
         tree_file_paths(base) == files_before,
         "new files=%r removed=%r" % (
             tree_file_paths(base) - files_before,
             files_before - tree_file_paths(base),
         ))
    must("s3_pending_not_applied_during_rejection",
         not db_table_exists(db, "pending_after_tamper"))

    r = run_cli(workspace, [
        "doctor", "--db", db, "--migrations", md, "--repair"
    ])
    must("s3_doctor_repair_checksum_zero", r.returncode == 0,
         "rc=%s stderr=%s" % (r.returncode, r.stderr[-800:]))
    with open(m1, "rb") as f:
        repaired = f.read()
    must("s3_doctor_restored_archived_sql_bytes", repaired == original)
    _, _ = run_check_json(workspace, db, md, "s3_post_repair_check", True)


def scenario_4_schema_drift_doctor_and_restore(workspace, root, verifier):
    base = os.path.join(root, "s4")
    os.makedirs(base)
    db = os.path.join(base, "drift.db")
    md = os.path.join(base, "migrations")
    make_seed_db(db)
    create_base_migrations(md)
    ok_cmd = verify_cmd(verifier, "ok")
    r = run_cli(workspace, [
        "apply", "--db", db, "--migrations", md, "--verify-cmd", ok_cmd
    ])
    must("s4_initial_apply_zero", r.returncode == 0,
         "rc=%s stderr=%s" % (r.returncode, r.stderr[-800:]))

    write_migration(
        md,
        "003_should_wait.sql",
        "CREATE TABLE should_wait (id INTEGER PRIMARY KEY);\n",
    )

    con = sqlite3.connect(db)
    try:
        con.execute("ALTER TABLE items ADD COLUMN rogue_col TEXT")
        con.execute("UPDATE items SET rogue_col='forensic-data' WHERE id=1")
        con.commit()
    finally:
        con.close()
    must("s4_bypass_alter_created_column",
         "rogue_col" in db_table_columns(db, "items"))

    _, obj = run_check_json(workspace, db, md, "s4_schema_drift_check", False)
    sd, sdok = find_field(obj, ["schema_drift", "schemaDiff", "schema_diff"])
    must("s4_schema_drift_field_present", sdok, "json=%r" % (obj,))
    must("s4_schema_drift_nonempty", sdok and not effectively_empty(sd),
         "schema_drift=%r" % (sd,))
    full_text = json.dumps(obj, ensure_ascii=False).lower()
    must("s4_schema_drift_has_detail",
         "rogue_col" in full_text or
         ("items" in full_text and ("extra" in full_text or "column" in full_text or "add" in full_text)),
         "json=%s" % full_text[:1000])

    pre_apply_full = db_full_state(db)
    r = run_cli(workspace, ["apply", "--db", db, "--migrations", md])
    must("s4_apply_refuses_schema_drift", r.returncode != 0,
         "rc=0 stdout=%s" % r.stdout[-500:])
    must("s4_apply_does_not_change_db_under_drift",
         db_full_state(db) == pre_apply_full)
    must("s4_apply_does_not_add_pending_table",
         not db_table_exists(db, "should_wait"))
    must("s4_lock_released_after_drift_refusal",
         not os.path.exists(lock_path_for(db)))

    r = run_cli(workspace, [
        "doctor", "--db", db, "--migrations", md, "--repair"
    ])
    must("s4_doctor_repair_schema_drift_nonzero", r.returncode != 0,
         "rc=0 stdout=%s" % r.stdout[-500:])
    must("s4_doctor_does_not_destroy_drift_data",
         "rogue_col" in db_table_columns(db, "items") and
         db_rows(db, "SELECT rogue_col FROM items WHERE id=1")[0][0] ==
         "forensic-data")

    r = run_cli(workspace, [
        "restore", "--db", db, "--migrations", md, "--snapshot", "latest"
    ])
    must("s4_explicit_restore_zero", r.returncode == 0,
         "rc=%s stderr=%s" % (r.returncode, r.stderr[-800:]))
    must("s4_main_db_restored_no_rogue_col",
         "rogue_col" not in db_table_columns(db, "items"))
    must("s4_main_db_latest_verified_data_intact",
         db_rows(db, "SELECT id, name FROM items ORDER BY id") ==
         [(1, "item_one"), (2, "item_two")] and
         db_rows(db, "SELECT id, name, qty FROM seed_items ORDER BY id") ==
         [(1, "alpha", 10), (2, "beta", 20)])
    must("s4_main_db_did_not_include_pending_migration",
         not db_table_exists(db, "should_wait"))
    forensic = find_forensic_copy(base, db)
    must("s4_forensic_copy_with_drift_column_exists",
         forensic is not None)
    if forensic:
        must("s4_forensic_copy_contains_drift_data",
             db_rows(forensic, "SELECT rogue_col FROM items WHERE id=1")[0][0] ==
             "forensic-data")
    _, _ = run_check_json(workspace, db, md, "s4_post_restore_check", True)


def scenario_5_locks(workspace, root, verifier):
    base = os.path.join(root, "s5")
    os.makedirs(base)

    # Stale lock takeover by apply.
    db1 = os.path.join(base, "stale_apply.db")
    md1 = os.path.join(base, "migrations_stale_apply")
    make_seed_db(db1)
    write_migration(
        md1,
        "001_stale_takeover.sql",
        "CREATE TABLE stale_takeover (id INTEGER PRIMARY KEY);\n"
        "INSERT INTO stale_takeover(id) VALUES (1);\n",
    )
    write_lock(db1, dead_pid(), int(time.time() * 1000) - 60_000)
    r = run_cli(workspace, ["apply", "--db", db1, "--migrations", md1])
    must("s5_stale_lock_apply_takeover_success", r.returncode == 0,
         "rc=%s stderr=%s" % (r.returncode, r.stderr[-800:]))
    must("s5_stale_lock_apply_table_created",
         db_table_exists(db1, "stale_takeover"))
    must("s5_stale_lock_released_after_apply",
         not os.path.exists(lock_path_for(db1)))

    # Stale lock takeover by recover.
    bb = os.path.join(base, "migrations_stale_recover")
    os.makedirs(bb, exist_ok=True)
    write_migration(
        bb,
        "001_base.sql",
        "CREATE TABLE base_recover (id INTEGER PRIMARY KEY);\n",
    )
    db2 = os.path.join(base, "stale_recover.db")
    make_seed_db(db2)
    write_lock(db2, dead_pid(), int(time.time() * 1000) - 60_000)
    r = run_cli(workspace, [
        "recover", "--db", db2, "--migrations", bb
    ])
    must("s5_stale_lock_recover_takeover_success", r.returncode == 0,
         "rc=%s stderr=%s" % (r.returncode, r.stderr[-800:]))
    must("s5_stale_lock_released_after_recover",
         not os.path.exists(lock_path_for(db2)))

    # Live fresh lock must block apply and recover without changing DB.
    db3 = os.path.join(base, "live_lock.db")
    md3 = os.path.join(base, "migrations_live")
    make_seed_db(db3)
    write_migration(
        md3,
        "001_live_blocked.sql",
        "CREATE TABLE live_blocked (id INTEGER PRIMARY KEY);\n",
    )
    heartbeat = int(time.time() * 1000)
    lock_file = write_lock(db3, os.getpid(), heartbeat)
    with open(lock_file, "rb") as f:
        lock_bytes_before = f.read()
    db_before = db_full_state(db3)

    r = run_cli(workspace, ["apply", "--db", db3, "--migrations", md3])
    must("s5_live_lock_blocks_apply", r.returncode != 0,
         "rc=0 stdout=%s" % r.stdout[-500:])
    must("s5_live_lock_apply_does_not_change_db",
         db_full_state(db3) == db_before)
    must("s5_live_lock_apply_not_applied",
         not db_table_exists(db3, "live_blocked"))

    r = run_cli(workspace, ["recover", "--db", db3, "--migrations", md3])
    must("s5_live_lock_blocks_recover", r.returncode != 0,
         "rc=0 stdout=%s" % r.stdout[-500:])
    must("s5_live_lock_recover_does_not_change_db",
         db_full_state(db3) == db_before)
    must("s5_live_lock_still_exists", os.path.exists(lock_file))
    if os.path.exists(lock_file):
        with open(lock_file, "rb") as f:
            lock_bytes_after = f.read()
        must("s5_live_lock_not_modified_or_stolen",
             lock_bytes_after == lock_bytes_before)
        try:
            lj = json.loads(lock_bytes_after.decode("utf-8"))
        except Exception:
            lj = {}
        must("s5_live_lock_still_owned_by_live_pid",
             lj.get("pid") == os.getpid())

    # Observe the tool's own lock JSON while a verification command is running.
    db4 = os.path.join(base, "concurrent.db")
    md4 = os.path.join(base, "migrations_concurrent")
    make_seed_db(db4)
    write_migration(
        md4,
        "001_concurrent.sql",
        "CREATE TABLE concurrent_table (id INTEGER PRIMARY KEY);\n",
    )
    sleep_cmd = verify_cmd(verifier, "sleep", "2.0")
    proc = popen_cli(workspace, [
        "apply", "--db", db4, "--migrations", md4, "--verify-cmd", sleep_cmd
    ])
    lp4 = lock_path_for(db4)
    observed = None
    deadline = time.time() + 8.0
    while time.time() < deadline:
        if os.path.exists(lp4):
            try:
                with open(lp4, "r", encoding="utf-8") as f:
                    txt = f.read().strip()
                if txt:
                    observed = json.loads(txt)
                    if isinstance(observed, dict):
                        break
            except Exception:
                pass
        if proc.poll() is not None:
            break
        time.sleep(0.02)

    try:
        lock_pid = int(observed.get("pid"))
        lock_hb = int(observed.get("heartbeat_at_ms"))
    except Exception:
        lock_pid = -1
        lock_hb = -10**18
    try:
        os.kill(lock_pid, 0)
        pid_alive = True
    except Exception:
        pid_alive = False

    second_rc = None
    if proc.poll() is None and observed is not None:
        r2 = run_cli(workspace, [
            "apply", "--db", db4, "--migrations", md4
        ], timeout=30)
        second_rc = r2.returncode
    try:
        out, err = proc.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
        record("s5_concurrent_apply_finished", False, "timeout")
    else:
        record("s5_concurrent_apply_finished", proc.returncode == 0,
               "rc=%s stderr=%s" % (proc.returncode, err[-800:]))

    must("s5_tool_lock_json_observed", isinstance(observed, dict),
         "lock was not observed while verifier ran")
    must("s5_tool_lock_has_pid", "pid" in observed,
         "lock=%r" % (observed,))
    must("s5_tool_lock_has_heartbeat_at_ms",
         "heartbeat_at_ms" in observed, "lock=%r" % (observed,))
    now_ms = int(time.time() * 1000)
    must("s5_tool_lock_pid_is_live", pid_alive and lock_pid > 0,
         "pid=%r" % lock_pid)
    must("s5_tool_lock_heartbeat_is_fresh",
         abs(now_ms - lock_hb) <= 5000, "heartbeat=%r now=%r" % (lock_hb, now_ms))
    if second_rc is not None:
        must("s5_tool_lock_mutually_excludes_second_writer",
             second_rc != 0, "second_rc=%r" % second_rc)
    must("s5_tool_lock_released_after_concurrent_apply",
         not os.path.exists(lock_path_for(db4)))


SKIP_DIRS = {
    ".git", "__pycache__", ".venv", "venv", "env", "node_modules",
    ".tox", ".mypy_cache", ".pytest_cache", "build", "dist", ".eggs"
}


def iter_workspace_files(workspace):
    for base, dirs, files in os.walk(workspace):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for fn in sorted(files):
            p = os.path.join(base, fn)
            if os.path.isfile(p):
                yield p


def sqlite_metadata_score(path):
    score = 0
    try:
        con = ro_conn(path)
        try:
            tables = table_names_from_conn(con)
            combined = " ".join(tables).lower()
            if "schemaguard" in combined:
                score += 6
            if "migration" in combined or "applied" in combined:
                score += 5
            if "meta" in combined or "schema" in combined or "state" in combined:
                score += 4
            if "checksum" in combined or "digest" in combined or "archive" in combined:
                score += 3
            for t in tables:
                try:
                    cols = [r[1] for r in con.execute(
                        "PRAGMA table_info(" + quote_ident(t) + ")"
                    ).fetchall()]
                    ccombined = " ".join(cols).lower()
                    if "checksum" in ccombined or "sha256" in ccombined or "digest" in ccombined:
                        score += 2
                    if "version" in ccombined:
                        score += 1
                    count = con.execute(
                        "SELECT COUNT(*) FROM " + quote_ident(t)
                    ).fetchone()[0]
                    if count and re.search("migration|applied|state|meta", t.lower()):
                        score += 1
                except Exception:
                    pass
            return score
        finally:
            con.close()
    except Exception:
        return -1


def find_v1_fixture(workspace):
    candidates = []
    for p in iter_workspace_files(workspace):
        low = os.path.relpath(p, workspace).lower()
        if p.endswith(("-wal", "-shm", "-journal")):
            continue
        if not is_sqlite_file(p):
            continue
        s = sqlite_metadata_score(p)
        score = s
        if "v1" in low:
            score += 20
        if "fixture" in low:
            score += 5
        if "schemaguard" in low or "schema" in low or "state" in low:
            score += 4
        if score >= 8:
            candidates.append((score, p))
    if candidates:
        candidates.sort(key=lambda x: (-x[0], x[1]))
        return candidates[0][1]

    # Fallback: a v1 SQL dump that reconstructs the fixture.
    sql_candidates = []
    for p in iter_workspace_files(workspace):
        low = os.path.relpath(p, workspace).lower()
        if not low.endswith(".sql"):
            continue
        if "v1" not in low:
            continue
        if "fixture" not in low and "state" not in low and "seed" not in low:
            continue
        sql_candidates.append(p)
    for p in sql_candidates:
        fd, tmp = tempfile.mkstemp(suffix=".sqlite", prefix="sg-v1sql-")
        os.close(fd)
        try:
            os.remove(tmp)
            con = sqlite3.connect(tmp)
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    con.executescript(f.read())
                con.commit()
            finally:
                con.close()
            if sqlite_metadata_score(tmp) >= 8:
                return tmp
            os.remove(tmp)
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass
    return None


def find_migration_dir(workspace, fixture_db):
    digests = set()
    try:
        for table, cols, rows in scan_all_table_rows(fixture_db):
            relevant_table = re.search(
                r"migration|applied|history|archive|schema|schemaguard|state",
                table, re.I,
            )
            relevant_cols = [
                i for i, c in enumerate(cols)
                if re.search(r"sha|checksum|digest|hash|archive|sql", c, re.I)
            ]
            for row in rows:
                if relevant_table and relevant_cols:
                    vals = [row[i] for i in relevant_cols if i < len(row)]
                else:
                    vals = list(row)
                for v in vals:
                    if isinstance(v, bytes):
                        try:
                            v = v.decode("utf-8", "ignore")
                        except Exception:
                            continue
                    if isinstance(v, str):
                        for h in re.findall(r"[0-9a-fA-F]{64}", v):
                            digests.add(h.lower())
    except Exception:
        pass

    sql_files = []
    for p in iter_workspace_files(workspace):
        if p.lower().endswith(".sql"):
            try:
                if os.path.getsize(p) <= 10 * 1024 * 1024:
                    sql_files.append(p)
            except Exception:
                pass

    dir_matches = Counter()
    dir_sql_counts = Counter()
    for p in sql_files:
        d = os.path.dirname(p)
        fn = os.path.basename(p)
        if migration_version(fn) is not None:
            dir_sql_counts[d] += 1
        try:
            h = sha256_file(p)
            if h.lower() in digests:
                dir_matches[d] += 1
        except Exception:
            pass

    if dir_matches:
        def score_dir(d):
            low = d.lower()
            s = dir_matches[d] * 50 + dir_sql_counts[d] * 2
            if "migration" in low:
                s += 10
            if "fixture" in low or "test" in low:
                s += 3
            return s
        return sorted(dir_matches.keys(), key=lambda d: (-score_dir(d), d))[0]

    candidates = [
        d for d, cnt in dir_sql_counts.items()
        if cnt > 0
    ]
    if not candidates:
        return None

    def score_plain_dir(d):
        low = d.lower()
        s = dir_sql_counts[d]
        if "migration" in low:
            s += 20
        if "fixture" in low:
            s += 8
        if "test" in low:
            s += 3
        return s

    candidates.sort(key=lambda d: (-score_plain_dir(d), d))
    return candidates[0]


def copy_migrations(src, dst):
    if os.path.exists(dst):
        shutil.rmtree(dst)
    shutil.copytree(src, dst)


def collect_migration_digests(db):
    out = set()
    try:
        for table, cols, rows in scan_all_table_rows(db):
            tmatch = re.search(r"migration|applied|archive|history|schemaguard|state", table, re.I)
            cidx = [
                i for i, c in enumerate(cols)
                if re.search(r"sha|checksum|digest|hash|archive", c, re.I)
            ]
            for row in rows:
                vals = []
                if cidx:
                    vals = [row[i] for i in cidx if i < len(row)]
                elif tmatch:
                    vals = list(row)
                for v in vals:
                    if isinstance(v, bytes):
                        v = v.decode("utf-8", "ignore")
                    if isinstance(v, str):
                        for h in re.findall(r"[0-9a-fA-F]{64}", v):
                            out.add(h.lower())
    except Exception:
        pass
    if not out:
        try:
            for _, _, rows in scan_all_table_rows(db):
                for row in rows:
                    for v in row:
                        if isinstance(v, bytes):
                            v = v.decode("utf-8", "ignore")
                        if isinstance(v, str):
                            for h in re.findall(r"[0-9a-fA-F]{64}", v):
                                out.add(h.lower())
        except Exception:
            pass
    return out


def normalize_ident_value(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return ("n", str(v))
    if isinstance(v, str):
        s = v.strip()
        if not s or len(s) > 300:
            return None
        if re.fullmatch(r"0*\d+", s):
            try:
                return ("n", str(int(s)))
            except Exception:
                pass
        return ("s", s.lower())
    return None


def collect_history_identifiers(db):
    out = set()
    try:
        for table, cols, rows in scan_all_table_rows(db):
            if not re.search(r"migration|applied|history|archive|schema_state|schemaguard", table, re.I):
                continue
            idxs = [
                i for i, c in enumerate(cols)
                if re.search(r"(^|_)version($|_)|version_num|version_id|filename|file_name", c, re.I)
            ]
            for row in rows:
                for i in idxs:
                    if i < len(row):
                        nv = normalize_ident_value(row[i])
                        if nv is not None:
                            out.add(nv)
    except Exception:
        pass
    return out


def db_user_version(path):
    con = ro_conn(path)
    try:
        return con.execute("PRAGMA user_version").fetchone()[0]
    finally:
        con.close()


def detect_v2_marker(db):
    try:
        if db_user_version(db) == 2:
            return True
    except Exception:
        pass
    version_col_names = {
        "schema_version", "schemaversion", "state_version", "stateversion",
        "meta_version", "metaversion", "format_version", "formatversion",
        "metadata_version", "metadataversion"
    }
    try:
        for table, cols, rows in scan_all_table_rows(db):
            tl = table.lower()
            col_l = [c.lower() for c in cols]
            for i, c in enumerate(col_l):
                if c in version_col_names:
                    for row in rows:
                        if i < len(row) and str(row[i]).strip().lower() in ("2", "v2"):
                            return True
            if any(x in tl for x in ("meta", "state", "version", "schemaguard")):
                for row in rows:
                    cells = [str(v).strip().lower() if v is not None else "" for v in row]
                    for j, c in enumerate(cells):
                        if c in (
                            "schema_version", "state_version", "meta_version",
                            "format_version", "metadata_version", "version"
                        ):
                            if any(x in ("2", "v2") for x in cells[j + 1:j + 3]):
                                return True
                        if ("version" in c) and any(x in ("2", "v2") for x in cells[j + 1:j + 3]):
                            return True
            if "v2" in tl:
                return True
    except Exception:
        pass
    return False


def scenario_6_migrate_state_fixture(workspace, root, verifier):
    fixture_src = find_v1_fixture(workspace)
    must("s6_v1_fixture_found", fixture_src is not None,
         "no SQLite v1 fixture with tool metadata found in workspace")
    mig_src = find_migration_dir(workspace, fixture_src)
    must("s6_fixture_migration_dir_found", mig_src is not None,
         "could not locate migration directory matching fixture")

    base = os.path.join(root, "s6")
    os.makedirs(base, exist_ok=True)
    db = os.path.join(base, "state.db")
    copy_sqlite(fixture_src, db)
    md = os.path.join(base, "migrations")
    copy_migrations(mig_src, md)

    before_state = db_full_state(db)
    before_schema_sig = (
        before_state["user_version"],
        before_state["objects"],
    )
    before_v2 = detect_v2_marker(db)
    before_digests = collect_migration_digests(db)
    before_identifiers = collect_history_identifiers(db)
    must("s6_fixture_has_applied_history_or_digest",
         bool(before_digests or before_identifiers),
         "digests=%r identifiers=%r" % (before_digests, before_identifiers))

    r = run_cli(workspace, ["migrate-state", "--db", db])
    must("s6_migrate_state_first_exit_zero", r.returncode == 0,
         "rc=%s stderr=%s" % (r.returncode, r.stderr[-800:]))

    after_state = db_full_state(db)
    after_schema_sig = (
        after_state["user_version"],
        after_state["objects"],
    )
    after_v2 = detect_v2_marker(db)
    must("s6_schema_changed_to_v2_state",
         (not before_v2) and after_v2 and after_schema_sig != before_schema_sig,
         "before_v2=%r after_v2=%r schema_changed=%r" % (
             before_v2, after_v2, after_schema_sig != before_schema_sig
         ))

    after_digests = collect_migration_digests(db)
    must("s6_applied_history_digests_preserved",
         before_digests.issubset(after_digests),
         "missing=%r" % (before_digests - after_digests))
    after_identifiers = collect_history_identifiers(db)
    missing_ids = before_identifiers - after_identifiers
    must("s6_applied_history_versions_preserved",
         not missing_ids, "missing=%r" % (missing_ids,))

    _, _ = run_check_json(workspace, db, md, "s6_check_after_migrate_state", True)

    state_after_first = db_full_state(db)
    r = run_cli(workspace, ["migrate-state", "--db", db])
    must("s6_migrate_state_second_exit_zero", r.returncode == 0,
         "rc=%s stderr=%s" % (r.returncode, r.stderr[-800:]))
    must("s6_migrate_state_idempotent",
         db_full_state(db) == state_after_first)

    versions = []
    for fn in os.listdir(md):
        if fn.lower().endswith(".sql"):
            v = migration_version(fn)
            if v is not None:
                versions.append(v)
    next_ver = (max(versions) if versions else 0) + 1
    next_name = "%03d_acceptance_after_state_upgrade.sql" % next_ver
    write_migration(
        md,
        next_name,
        "CREATE TABLE acceptance_after_state_upgrade ("
        "id INTEGER PRIMARY KEY, label TEXT NOT NULL);\n"
        "INSERT INTO acceptance_after_state_upgrade(id, label) VALUES (1, 'ok');\n",
    )

    r = run_cli(workspace, ["apply", "--db", db, "--migrations", md])
    must("s6_apply_pending_after_migrate_state_zero", r.returncode == 0,
         "rc=%s stderr=%s" % (r.returncode, r.stderr[-1000:]))
    must("s6_pending_migration_created_object",
         db_table_exists(db, "acceptance_after_state_upgrade") and
         db_rows(db, "SELECT id, label FROM acceptance_after_state_upgrade") ==
         [(1, "ok")])
    must("s6_lock_released_after_pending_apply",
         not os.path.exists(lock_path_for(db)))


def main():
    args = sys.argv[1:]
    if len(args) != 1:
        record("command_line_usage", False, "usage: python3 check.py <workspace_dir>")
        return

    workspace = os.path.abspath(args[0])
    if not os.path.isdir(workspace):
        record("workspace_directory_exists", False, workspace)
        return

    # Verify importability and CLI module presence first.
    imp = subprocess.run(
        [sys.executable, "-c", "import schemaguard"],
        cwd=workspace,
        env=cli_env(workspace),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        timeout=60,
    )
    record("project_package_importable", imp.returncode == 0,
           "stderr=%s" % imp.stderr[-800:])

    hp = subprocess.run(
        [sys.executable, "-m", "schemaguard", "--help"],
        cwd=workspace,
        env=cli_env(workspace),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        timeout=60,
    )
    record("cli_module_runnable", hp.returncode == 0,
           "rc=%s stderr=%s" % (hp.returncode, hp.stderr[-800:]))
    if imp.returncode != 0 or hp.returncode != 0:
        return

    root = tempfile.mkdtemp(prefix="schemaguard-acceptance-")
    try:
        verifier = make_verifier(root)
        scenarios = [
            ("scenario_1", lambda: scenario_1_normal_apply_and_rejected(
                workspace, root, verifier)),
            ("scenario_2", lambda: scenario_2_faults_and_recover(
                workspace, root, verifier)),
            ("scenario_3", lambda: scenario_3_checksum_tamper_and_repair(
                workspace, root, verifier)),
            ("scenario_4", lambda: scenario_4_schema_drift_doctor_and_restore(
                workspace, root, verifier)),
            ("scenario_5", lambda: scenario_5_locks(
                workspace, root, verifier)),
            ("scenario_6", lambda: scenario_6_migrate_state_fixture(
                workspace, root, verifier)),
        ]
        for label, fn in scenarios:
            try:
                fn()
            except Abort:
                pass
            except Exception as exc:
                record(label + "_unexpected_exception", False, repr(exc))
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        record("check_script_unhandled_exception", False, repr(exc))
    result = {
        "pass": len(FAILURES) == 0,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(result, ensure_ascii=False))
    sys.exit(0 if result["pass"] else 1)
