import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

WORKSPACE = None
MODULE = None
PYTHONPATH = None
TMPROOT = None
BASE_TS = None


def norm_key(s):
    return str(s).lower().replace("-", "_").replace(" ", "_")


def require(cond, msg):
    if not cond:
        raise AssertionError(msg)


def run_cli(args, fault=None, timeout=90):
    env = os.environ.copy()
    env["PYTHONPATH"] = PYTHONPATH
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["TMPDIR"] = TMPROOT
    env.pop("LEDGERFIX_FAULT", None)
    if fault:
        env["LEDGERFIX_FAULT"] = fault
    return subprocess.run(
        [sys.executable, "-m", MODULE] + list(args),
        cwd=WORKSPACE,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )


def parse_json_output(text):
    text = (text or "").strip()
    if not text:
        raise ValueError("empty JSON output")
    try:
        return json.loads(text)
    except Exception:
        pass
    dec = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch in "[{":
            try:
                obj, _ = dec.raw_decode(text[i:])
                return obj
            except Exception:
                continue
    raise ValueError("cannot parse JSON output: " + text[:300])


def cmd_status_obj(db):
    p = run_cli(["status", "--db", db, "--json"])
    require(p.returncode == 0, "status failed rc=%s stdout=%r stderr=%r" % (
        p.returncode, p.stdout[-500:], p.stderr[-500:]))
    return parse_json_output(p.stdout), p


def _coerce_count(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, list):
        return len(v)
    if isinstance(v, dict):
        for k in ("count", "total", "n", "length"):
            if k in v:
                return _coerce_count(v[k])
    return None


def get_count(obj, logical_name):
    aliases = {
        "matched": {"matched", "matched_count", "matched_orders"},
        "underpaid": {"underpaid", "underpaid_count", "underpaid_orders"},
        "overpaid": {"overpaid", "overpaid_count", "overpaid_orders"},
        "orphan": {"orphan", "orphans", "orphan_count", "orphan_orders"},
        "missing_payment": {
            "missing_payment", "missing_payments", "missing_payment_count",
            "missing", "unpaid"
        },
        "quarantine": {
            "quarantine", "quarantined", "quarantine_count",
            "quarantined_count", "quarantine_total"
        },
        "conflicts": {
            "conflicts", "conflict", "conflicts_count", "conflict_count",
            "conflict_anomalies", "conflict_total"
        },
    }[logical_name]
    found = []

    def walk(x):
        if isinstance(x, dict):
            for k, v in x.items():
                nk = norm_key(k)
                if nk in aliases:
                    c = _coerce_count(v)
                    if c is not None:
                        found.append(c)
                walk(v)
        elif isinstance(x, list):
            for it in x:
                walk(it)

    walk(obj)
    if found:
        return found[0]

    target_aliases = {
        "matched": {"matched"},
        "underpaid": {"underpaid"},
        "overpaid": {"overpaid"},
        "orphan": {"orphan", "orphaned"},
        "missing_payment": {"missing_payment", "missing"},
        "quarantine": {"quarantine", "quarantined"},
        "conflicts": {"conflict", "conflicts", "conflicting"},
    }[logical_name]

    def derive_lists(x):
        if isinstance(x, dict):
            for k, v in x.items():
                nk = norm_key(k)
                if isinstance(v, list):
                    cnt = 0
                    ok = True
                    for it in v:
                        if not isinstance(it, dict):
                            ok = False
                            break
                        st = None
                        for sk in ("status", "state", "case_status", "result"):
                            if sk in it:
                                st = norm_key(it[sk])
                                break
                        if st is None:
                            ok = False
                            break
                        if st in target_aliases:
                            cnt += 1
                    if ok and (nk in {"cases", "orders", "items", "results", "entries", "case_list"}):
                        return cnt
                r = derive_lists(v)
                if r is not None:
                    return r
        elif isinstance(x, list):
            for it in x:
                r = derive_lists(it)
                if r is not None:
                    return r
        return None

    derived = derive_lists(obj)
    if derived is not None:
        return derived
    return None


def status_counts(db):
    obj, _ = cmd_status_obj(db)
    names = [
        "matched", "underpaid", "overpaid", "orphan",
        "missing_payment", "quarantine", "conflicts"
    ]
    out = {}
    for n in names:
        c = get_count(obj, n)
        if c is None:
            if n == "conflicts":
                c = 0
            elif n == "quarantine" and isinstance(obj, dict) and "quarantine" not in obj:
                c = 0
            else:
                raise AssertionError("status JSON lacks count %r: %s" % (n, json.dumps(obj, ensure_ascii=False)[:500]))
        out[n] = c
    out["_raw"] = obj
    return out


def find_action_id(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if norm_key(k) in {"action_id", "actionid"} and isinstance(v, (str, int)):
                return str(v)
        for v in obj.values():
            r = find_action_id(v)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for it in obj:
            r = find_action_id(it)
            if r is not None:
                return r
    return None


def read_outbox(path):
    if not os.path.exists(path):
        return [], [], b""
    raw = open(path, "rb").read()
    text = raw.decode("utf-8", errors="replace")
    records = []
    ids = []
    for idx, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception as e:
            raise AssertionError("outbox line %d is not JSON: %s" % (idx, e))
        aid = find_action_id(obj)
        require(aid is not None, "outbox line %d has no action_id: %s" % (idx, line[:300]))
        records.append(obj)
        ids.append(aid)
    return records, ids, raw


def require_unique_ids(ids, where):
    require(len(ids) == len(set(ids)), "duplicate action_id in %s" % where)


def record_contains_token(rec, token):
    try:
        s = json.dumps(rec, ensure_ascii=False, sort_keys=True)
    except Exception:
        s = str(rec)
    return re.search(r"(?<![A-Za-z0-9_])" + re.escape(token) + r"(?![A-Za-z0-9_])", s) is not None


def verify_rc(db, events, outbox, expect_zero=True):
    p = run_cli(["verify", "--db", db, "--events", events, "--outbox", outbox, "--json"])
    if expect_zero:
        require(p.returncode == 0, "verify failed rc=%s stdout=%r stderr=%r" % (
            p.returncode, p.stdout[-800:], p.stderr[-800:]))
    return p


def append_lines(path, lines):
    first_line = 0
    if os.path.exists(path):
        first_line = len(open(path, "r", encoding="utf-8", errors="replace").read().splitlines())
    with open(path, "a", encoding="utf-8") as f:
        for line in lines:
            f.write(line + "\n")
    return [first_line + i + 1 for i in range(len(lines))]


def order_event(eid, oid, amount, ts):
    return json.dumps({
        "event_id": eid,
        "kind": "order_created",
        "order_id": oid,
        "occurred_at": ts,
        "amount_cents": amount,
    }, separators=(",", ":"), sort_keys=True)


def payment_event(eid, oid, pid, amount, ts):
    return json.dumps({
        "event_id": eid,
        "kind": "payment_succeeded",
        "order_id": oid,
        "payment_id": pid,
        "occurred_at": ts,
        "amount_cents": amount,
    }, separators=(",", ":"), sort_keys=True)


def is_sqlite_file(path):
    try:
        with open(path, "rb") as f:
            return f.read(16) == b"SQLite format 3\x00"
    except Exception:
        return False


def load_json_state(path):
    if is_sqlite_file(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    keys = {norm_key(k) for k in obj}
    state_keys = {
        "schema_version", "version", "events", "quarantine", "quarantined",
        "cases", "counts", "actions", "action_ledger",
    }
    if not (keys & state_keys):
        return None
    return obj


def json_state_is_v1(obj):
    version = obj.get("schema_version", obj.get("version"))
    return version in (1, "1", "v1", "V1")


def json_scalar_strings(obj, out):
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.append(str(k))
            json_scalar_strings(v, out)
    elif isinstance(obj, list):
        for v in obj:
            json_scalar_strings(v, out)
    elif obj is not None:
        out.append(str(obj))


def json_state_event_items(obj):
    events = obj.get("events")
    items = []
    if isinstance(events, dict):
        for k, v in events.items():
            if isinstance(v, dict):
                item = dict(v)
                item.setdefault("event_id", k)
                items.append(item)
            else:
                items.append({"event_id": k})
    elif isinstance(events, list):
        for v in events:
            if isinstance(v, dict):
                items.append(v)
    return items


def json_state_quarantine_items(obj):
    quarantine = obj.get("quarantine", obj.get("quarantined"))
    if isinstance(quarantine, dict):
        items = []
        for k, v in quarantine.items():
            if isinstance(v, dict):
                item = dict(v)
                item.setdefault("quarantine_id", k)
                items.append(item)
        return items
    if isinstance(quarantine, list):
        return [v for v in quarantine if isinstance(v, dict)]
    return []


def sqlite_rows(path):
    if not is_sqlite_file(path):
        return []
    conn = sqlite3.connect("file:" + os.path.abspath(path) + "?mode=ro", uri=True)
    out = []
    try:
        cur = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
        tables = [r[0] for r in cur.fetchall()]
        for tbl in tables:
            q = '"' + tbl.replace('"', '""') + '"'
            cols = [r[1] for r in conn.execute("PRAGMA table_info(%s)" % q).fetchall()]
            rows = conn.execute("SELECT * FROM %s" % q).fetchall()
            out.append((tbl, cols, rows))
    finally:
        conn.close()
    return out


def db_all_text(path):
    parts = []
    state = load_json_state(path)
    if state is not None:
        json_scalar_strings(state, parts)
        return "\n".join(parts)
    for tbl, cols, rows in sqlite_rows(path):
        parts.append(tbl)
        parts.extend(cols)
        for row in rows:
            for v in row:
                if isinstance(v, bytes):
                    parts.append(v.hex())
                elif v is not None:
                    parts.append(str(v))
    return "\n".join(parts)


def collect_db_facts(path):
    facts = {
        "event_ids": set(),
        "event_count": 0,
        "quarantine_count": 0,
        "quarantine_values": [],
        "all_rows": [],
    }
    state = load_json_state(path)
    if state is not None:
        event_items = json_state_event_items(state)
        for item in event_items:
            eid = item.get("event_id")
            if eid is not None:
                facts["event_ids"].add(str(eid))
        facts["event_count"] = len(event_items)
        q_items = json_state_quarantine_items(state)
        facts["quarantine_count"] = len(q_items)
        q_fields = (
            "quarantine_id", "source_file", "file", "line_no", "line",
            "digest", "content_digest", "raw_digest", "hash", "raw",
            "content_preview", "content", "reason",
        )
        for item in q_items:
            relevant = []
            for k in q_fields:
                if k in item and item[k] is not None:
                    relevant.append(str(item[k]))
            if relevant:
                facts["quarantine_values"].append(relevant)
        return facts
    for tbl, cols, rows in sqlite_rows(path):
        lc = [norm_key(c) for c in cols]
        tbl_n = norm_key(tbl)
        all_rows = []
        for row in rows:
            vals = []
            for v in row:
                if isinstance(v, bytes):
                    vals.append(v.hex())
                elif v is None:
                    vals.append("")
                else:
                    vals.append(str(v))
            all_rows.append(vals)
            facts["all_rows"].append(vals)

        eid_idx = None
        for i, c in enumerate(lc):
            if c == "event_id" or c.endswith("event_id"):
                eid_idx = i
                break
        if eid_idx is not None:
            for row in rows:
                v = row[eid_idx]
                if v is not None:
                    facts["event_ids"].add(str(v))
            facts["event_count"] += len(rows)
        else:
            payload_idx = None
            for i, c in enumerate(lc):
                if c in {"payload", "raw_event", "event_json", "json", "body"}:
                    payload_idx = i
                    break
            if payload_idx is not None:
                for row in rows:
                    v = row[payload_idx]
                    if isinstance(v, bytes):
                        v = v.decode("utf-8", errors="replace")
                    if isinstance(v, str):
                        try:
                            obj = json.loads(v)
                            if isinstance(obj, dict) and "event_id" in obj:
                                facts["event_ids"].add(str(obj["event_id"]))
                                facts["event_count"] += 1
                        except Exception:
                            pass

        q_cols = {"source_file", "source_line", "line_no", "line", "digest", "content_digest", "raw_digest", "hash", "raw", "raw_line", "content"}
        if ("quarantine" in tbl_n or any(c in q_cols for c in lc)):
            is_q = "quarantine" in tbl_n or any(c in q_cols for c in lc)
            if is_q and eid_idx is None:
                facts["quarantine_count"] += len(rows)
                for row in rows:
                    relevant = []
                    for i, c in enumerate(lc):
                        if any(tok in c for tok in ("source", "file", "line", "digest", "hash", "raw", "content", "reason")):
                            v = row[i]
                            if v is not None:
                                if isinstance(v, bytes):
                                    v = v.decode("utf-8", errors="replace")
                                relevant.append(str(v))
                    if relevant:
                        facts["quarantine_values"].append(relevant)
    return facts


def all_cell_strings(path):
    state = load_json_state(path)
    if state is not None:
        vals = []
        json_scalar_strings(state, vals)
        return vals
    vals = []
    for _, _, rows in sqlite_rows(path):
        for row in rows:
            for v in row:
                if isinstance(v, bytes):
                    vals.append(v.hex())
                elif v is not None:
                    vals.append(str(v))
    return vals


def schema_version_evidence(db, status_obj=None):
    vals = set()
    if is_sqlite_file(db):
        conn = sqlite3.connect("file:" + os.path.abspath(db) + "?mode=ro", uri=True)
        try:
            uv = conn.execute("PRAGMA user_version").fetchone()[0]
            vals.add(str(uv))
            cur = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
            for (tbl,) in cur.fetchall():
                tn = norm_key(tbl)
                if any(x in tn for x in ("schema", "version", "meta", "migration")):
                    q = '"' + tbl.replace('"', '""') + '"'
                    for row in conn.execute("SELECT * FROM %s" % q).fetchall():
                        for v in row:
                            if v is not None:
                                vals.add(str(v).strip().lower())
        finally:
            conn.close()

    def walk(x):
        if isinstance(x, dict):
            for k, v in x.items():
                nk = norm_key(k)
                if "schema" in nk or "version" in nk:
                    if isinstance(v, (str, int, float)):
                        vals.add(str(v).strip().lower())
                walk(v)
        elif isinstance(x, list):
            for it in x:
                walk(it)

    state = load_json_state(db)
    if state is not None:
        def walk_state(x):
            if isinstance(x, dict):
                for k, v in x.items():
                    nk = norm_key(k)
                    if "schema" in nk or "version" in nk:
                        if isinstance(v, (str, int, float)):
                            vals.add(str(v).strip().lower())
                    walk_state(v)
            elif isinstance(x, list):
                for it in x:
                    walk_state(it)

        walk_state(state)

    if status_obj is not None:
        walk(status_obj)
    return vals


def has_v2(vals):
    for v in vals:
        s = str(v).strip().lower()
        if s in {"2", "v2", "version_2", "schema_v2", "2.0"}:
            return True
        if re.fullmatch(r"v?2(\.0+)?", s):
            return True
    return False


def extract_events_from_db(db, events_dir):
    os.makedirs(events_dir, exist_ok=True)
    orders = []
    payments = []
    state = load_json_state(db)
    if state is not None:
        for obj in json_state_event_items(state):
            kind = str(obj.get("kind", ""))
            line = json.dumps(obj, separators=(",", ":"), sort_keys=True)
            if kind == "order_created":
                orders.append(line)
            elif kind == "payment_succeeded":
                payments.append(line)
        if not orders and not payments:
            return False
        with open(os.path.join(events_dir, "orders.jsonl"), "w", encoding="utf-8") as f:
            for l in orders:
                f.write(l + "\n")
        with open(os.path.join(events_dir, "payments.jsonl"), "w", encoding="utf-8") as f:
            for l in payments:
                f.write(l + "\n")
        return True
    for tbl, cols, rows in sqlite_rows(db):
        lc = [norm_key(c) for c in cols]
        colmap = {c: i for i, c in enumerate(lc)}

        def idx(*names):
            for n in names:
                if n in colmap:
                    return colmap[n]
            return None

        eid_i = idx("event_id", "eventid", "id")
        kind_i = idx("kind", "event_kind", "type")
        oid_i = idx("order_id", "orderid")
        ts_i = idx("occurred_at", "occurredat", "event_time", "ts")
        amt_i = idx("amount_cents", "amount", "amount_cents_int")
        pid_i = idx("payment_id", "paymentid")
        payload_i = idx("payload", "raw_event", "event_json", "json", "body")

        if eid_i is None and payload_i is None:
            continue

        for row in rows:
            obj = None
            if eid_i is not None and oid_i is not None and kind_i is not None and amt_i is not None:
                obj = {
                    "event_id": row[eid_i],
                    "kind": row[kind_i],
                    "order_id": row[oid_i],
                    "occurred_at": row[ts_i] if ts_i is not None else BASE_TS,
                    "amount_cents": row[amt_i],
                }
                if pid_i is not None and row[pid_i] is not None:
                    obj["payment_id"] = row[pid_i]
            elif payload_i is not None:
                v = row[payload_i]
                if isinstance(v, bytes):
                    v = v.decode("utf-8", errors="replace")
                if isinstance(v, str):
                    try:
                        parsed = json.loads(v)
                        if isinstance(parsed, dict) and "event_id" in parsed and "kind" in parsed:
                            obj = parsed
                    except Exception:
                        pass
            if not isinstance(obj, dict):
                continue
            kind = str(obj.get("kind", ""))
            line = json.dumps(obj, separators=(",", ":"), sort_keys=True)
            if kind == "order_created":
                orders.append(line)
            elif kind == "payment_succeeded":
                payments.append(line)

    if not orders and not payments:
        return False
    with open(os.path.join(events_dir, "orders.jsonl"), "w", encoding="utf-8") as f:
        for l in orders:
            f.write(l + "\n")
    with open(os.path.join(events_dir, "payments.jsonl"), "w", encoding="utf-8") as f:
        for l in payments:
            f.write(l + "\n")
    return True


def discover_fixture_dbs(workspace):
    candidates = []
    skip = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}
    for root, dirs, files in os.walk(workspace):
        dirs[:] = [d for d in dirs if d not in skip]
        for f in files:
            p = os.path.join(root, f)
            low = p.lower()
            is_sql = is_sqlite_file(p)
            state = None if is_sql else load_json_state(p)
            if not is_sql and state is None:
                continue
            if state is not None and not (
                json_state_is_v1(state) or "v1" in low or "fixture" in low
            ):
                continue
            score = 0
            if "v1" in low:
                score += 100
            if state is not None and json_state_is_v1(state):
                score += 100
            if "fixture" in low:
                score += 50
            if "migration" in low or "migrate" in low:
                score += 20
            if "test" in low:
                score += 5
            if f.lower() in {"ledger.db", "state.db", "ledgerfix.db", "v1_ledgerfix.db"}:
                score += 10
            candidates.append((score, p))
    candidates.sort(reverse=True)
    return [p for _, p in candidates]


def find_events_near(fixture_path, workspace):
    base = os.path.dirname(os.path.abspath(fixture_path))
    candidates = []
    seen = set()

    def check_dir(d, dist):
        if d in seen or not os.path.isdir(d):
            return
        seen.add(d)
        if os.path.isfile(os.path.join(d, "orders.jsonl")) and os.path.isfile(os.path.join(d, "payments.jsonl")):
            low = d.lower()
            score = 100 - dist * 10
            if "v1" in low:
                score += 40
            if "event" in low:
                score += 20
            if "fixture" in low:
                score += 10
            candidates.append((score, d))

    cur = base
    for dist in range(4):
        check_dir(cur, dist)
        check_dir(os.path.join(cur, "events"), dist + 1)
        cur = os.path.dirname(cur)

    if candidates:
        candidates.sort(reverse=True)
        return candidates[0][1]

    skip = {".git", ".venv", "venv", "node_modules", "__pycache__"}
    for root, dirs, files in os.walk(workspace):
        dirs[:] = [d for d in dirs if d not in skip]
        if "orders.jsonl" in files and "payments.jsonl" in files:
            low = root.lower()
            score = 0
            if "v1" in low:
                score += 40
            if "fixture" in low:
                score += 20
            if "event" in low:
                score += 10
            candidates.append((score, root))
    if candidates:
        candidates.sort(reverse=True)
        return candidates[0][1]
    return None


def find_outbox_near(fixture_path, events_dir):
    dirs = []
    base = os.path.dirname(os.path.abspath(fixture_path))
    dirs.extend([base, os.path.join(base, "outbox"), os.path.join(base, "events")])
    if events_dir:
        dirs.extend([events_dir, os.path.dirname(events_dir), os.path.join(os.path.dirname(events_dir), "outbox")])

    cands = []
    seen = set()
    for d in dirs:
        if d in seen or not os.path.isdir(d):
            continue
        seen.add(d)
        for f in os.listdir(d):
            p = os.path.join(d, f)
            if not os.path.isfile(p):
                continue
            low = f.lower()
            if low.endswith(".jsonl") and ("outbox" in low or "action" in low or "compens" in low):
                score = 0
                if "outbox" in low:
                    score += 10
                if "v1" in p.lower():
                    score += 5
                cands.append((score, p))
    if cands:
        cands.sort(reverse=True)
        return cands[0][1]
    return None


def sqlite_conflict_localized(db, status_obj, payment_id, conflict_event_id, amount):
    if status_obj is not None:
        s = json.dumps(status_obj, ensure_ascii=False)
        if "conflict" in s.lower() and (payment_id in s or conflict_event_id in s or str(amount) in s):
            return True
    for tbl, cols, rows in sqlite_rows(db):
        tbl_l = tbl.lower()
        col_l = [str(c).lower() for c in cols]
        for row in rows:
            vals = ["" if v is None else (v.hex() if isinstance(v, bytes) else str(v)) for v in row]
            combined = " ".join(vals)
            marker = (
                "conflict" in tbl_l
                or any("conflict" in c for c in col_l)
                or "conflict" in combined.lower()
            )
            if not marker:
                continue
            if payment_id in combined or conflict_event_id in combined or str(amount) in combined:
                return True
    return False


def sqlite_quarantine_localized(db, status_obj, source_file, line_no):
    def good_obj_serialized(s):
        low = s.lower()
        if source_file.lower() not in low:
            return False
        if str(line_no) not in s:
            return False
        hashish = re.search(r"\b[0-9a-fA-F]{12,}\b", s) or re.search(r"[A-Za-z0-9+/]{24,}={0,2}", s)
        return hashish is not None

    if status_obj is not None:
        s = json.dumps(status_obj, ensure_ascii=False)
        if good_obj_serialized(s):
            return True

    for tbl, cols, rows in sqlite_rows(db):
        col_l = [str(c).lower() for c in cols]
        if "quarantine" not in tbl.lower() and not any(
            any(x in c for x in ("source", "file", "line", "digest", "hash", "raw")) for c in col_l
        ):
            continue
        for row in rows:
            vals = []
            for v in row:
                if isinstance(v, bytes):
                    vals.append(v.hex())
                elif v is not None:
                    vals.append(str(v))
            combined = " ".join(vals)
            has_file = source_file.lower() in combined.lower()
            has_line = any(str(v) == str(line_no) for v in vals) or re.search(
                r"(?<![0-9])" + str(line_no) + r"(?![0-9])", combined) is not None
            has_digest = (
                re.search(r"\b[0-9a-fA-F]{12,}\b", combined) is not None
                or re.search(r"[A-Za-z0-9+/]{24,}={0,2}", combined) is not None
            )
            if has_file and has_line and has_digest:
                return True
    return False


def main():
    global WORKSPACE, MODULE, PYTHONPATH, TMPROOT, BASE_TS

    checks = []
    failures = []

    def record(name, fn):
        try:
            fn()
            checks.append({"name": name, "pass": True})
            return True
        except Exception as e:
            checks.append({"name": name, "pass": False})
            failures.append("%s: %s" % (name, e))
            return False

    if len(sys.argv) < 2:
        print(json.dumps({
            "pass": False,
            "checks": [],
            "failures": ["usage: python3 check.py <workspace_dir>"]
        }, ensure_ascii=False))
        return 1

    WORKSPACE = os.path.abspath(sys.argv[1])
    BASE_TS = int(time.time() * 1000) - 24 * 3600 * 1000

    with tempfile.TemporaryDirectory(prefix="ledgerfix-check-") as td:
        TMPROOT = td

        def resolve_module():
            extra_paths = [WORKSPACE]
            if os.path.isdir(os.path.join(WORKSPACE, "src")):
                extra_paths.append(os.path.join(WORKSPACE, "src"))
            pp = os.pathsep.join(extra_paths)

            cands = ["ledgerfix"]
            try:
                for name in os.listdir(WORKSPACE):
                    p = os.path.join(WORKSPACE, name)
                    if name in {"check.py", "__pycache__"}:
                        continue
                    if os.path.isdir(p) and os.path.isfile(os.path.join(p, "__main__.py")):
                        if name.isidentifier() and name not in cands:
                            cands.append(name)
                    elif name.endswith(".py") and os.path.isfile(p):
                        stem = name[:-3]
                        if stem.isidentifier() and stem not in {"check", "setup", "conftest"}:
                            try:
                                txt = open(p, "r", encoding="utf-8", errors="ignore").read()
                                if "__main__" in txt and stem not in cands:
                                    cands.append(stem)
                            except Exception:
                                pass
                src = os.path.join(WORKSPACE, "src")
                if os.path.isdir(src):
                    for name in os.listdir(src):
                        p = os.path.join(src, name)
                        if os.path.isdir(p) and os.path.isfile(os.path.join(p, "__main__.py")):
                            if name.isidentifier() and name not in cands:
                                cands.append(name)
            except Exception:
                pass

            env = os.environ.copy()
            env["PYTHONPATH"] = pp
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env.pop("LEDGERFIX_FAULT", None)
            for cand in cands:
                code = (
                    "import importlib.util,sys;"
                    "sys.exit(0 if importlib.util.find_spec(sys.argv[1]) else 2)"
                )
                p = subprocess.run(
                    [sys.executable, "-c", code, cand],
                    cwd=WORKSPACE, env=env, text=True,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30
                )
                if p.returncode == 0:
                    return cand, pp
            raise AssertionError("no runnable Python package/module 'ledgerfix' found in workspace")

        if not record("cli.module_discovery", lambda: globals().update(
            zip(("MODULE", "PYTHONPATH"), resolve_module()))
        ):
            print(json.dumps({"pass": False, "checks": checks, "failures": failures}, ensure_ascii=False))
            return 1

        main_dir = os.path.join(TMPROOT, "main")
        os.makedirs(main_dir, exist_ok=True)
        events_dir = os.path.join(main_dir, "events")
        os.makedirs(events_dir, exist_ok=True)
        orders_path = os.path.join(events_dir, "orders.jsonl")
        payments_path = os.path.join(events_dir, "payments.jsonl")
        open(orders_path, "a").close()
        open(payments_path, "a").close()
        db_path = os.path.join(main_dir, "ledger.db")
        outbox_path = os.path.join(main_dir, "outbox.jsonl")
        projection_path = db_path + ".projection.json"
        checkpoint_path = db_path + ".checkpoint.json"

        state = {"batches": []}

        def append_batch(order_lines, payment_lines):
            append_lines(orders_path, order_lines)
            append_lines(payments_path, payment_lines)
            state["batches"].append((list(order_lines), list(payment_lines)))

        # Test 1, batch 1
        def batch1():
            ts = BASE_TS
            o_lines = [
                order_event("evt_o1", "O1", 1000, ts + 1),
                order_event("evt_o2", "O2", 800, ts + 2),
                order_event("evt_o3", "O3", 500, ts + 3),
            ]
            p2 = payment_event("evt_p2", "O2", "P2", 300, ts + 11)
            p_lines = [
                payment_event("evt_p1", "O1", "P1", 1000, ts + 10),
                p2,
                payment_event("evt_p3", "O2", "P3", 300, ts + 12),
                p2,
                payment_event("evt_p4", "O4", "P4", 400, ts + 13),
                "{this is not valid json",
            ]
            append_batch(o_lines, p_lines)
            p = run_cli(["run", "--db", db_path, "--events", events_dir, "--outbox", outbox_path])
            require(p.returncode == 0, "batch1 run failed rc=%s stdout=%r stderr=%r" % (
                p.returncode, p.stdout[-500:], p.stderr[-500:]))
            verify_rc(db_path, events_dir, outbox_path, expect_zero=True)
            c = status_counts(db_path)
            require(c["matched"] == 1, "batch1 matched expected 1 got %s" % c["matched"])
            require(c["underpaid"] == 1, "batch1 underpaid expected 1 got %s" % c["underpaid"])
            require(c["orphan"] == 1, "batch1 orphan expected 1 got %s" % c["orphan"])
            require(c["quarantine"] == 1, "batch1 quarantine expected 1 got %s" % c["quarantine"])
            require(c["missing_payment"] == 1, "batch1 missing_payment expected 1 got %s" % c["missing_payment"])
            require(c["overpaid"] == 0, "batch1 overpaid expected 0 got %s" % c["overpaid"])
            _, ids, _ = read_outbox(outbox_path)
            require_unique_ids(ids, "batch1 outbox")
            state["batch1_ids"] = set(ids)
            state["batch1_counts"] = c
            require(os.path.exists(projection_path), "projection file missing after run")
            require(os.path.exists(checkpoint_path), "checkpoint file missing after run")
            json.loads(open(projection_path, "r", encoding="utf-8").read())
            json.loads(open(checkpoint_path, "r", encoding="utf-8").read())

        ok1 = record("batch1.counts_verify_outbox", batch1)

        # Test 1, batch 2
        def batch2():
            require(ok1, "batch1 prerequisite failed")
            ts = BASE_TS + 100
            o_lines = [order_event("evt_o4", "O4", 400, ts + 1)]
            # P6 carries the same payment_id/amount as P4, so it is business-deduped
            # and O4 resolves to exactly 400 rather than becoming overpaid.
            p_lines = [
                payment_event("evt_p5", "O2", "P5", 200, ts + 2),
                payment_event("evt_p6", "O4", "P4", 400, ts + 3),
                payment_event("evt_p3", "O2", "P3", 300, BASE_TS + 12),
            ]
            append_batch(o_lines, p_lines)
            before_records, before_ids, _ = read_outbox(outbox_path)
            before_set = set(before_ids)
            p = run_cli(["run", "--db", db_path, "--events", events_dir, "--outbox", outbox_path])
            require(p.returncode == 0, "batch2 run failed rc=%s stdout=%r stderr=%r" % (
                p.returncode, p.stdout[-500:], p.stderr[-500:]))
            verify_rc(db_path, events_dir, outbox_path, expect_zero=True)
            c = status_counts(db_path)
            require(c["matched"] == 3, "batch2 matched expected 3 got %s" % c["matched"])
            require(c["underpaid"] == 0, "batch2 underpaid expected 0 got %s" % c["underpaid"])
            require(c["orphan"] == 0, "batch2 orphan expected 0 got %s" % c["orphan"])
            require(c["quarantine"] == 1, "batch2 quarantine expected 1 got %s" % c["quarantine"])
            require(c["overpaid"] == 0, "batch2 overpaid expected 0 got %s" % c["overpaid"])
            after_records, after_ids, _ = read_outbox(outbox_path)
            require_unique_ids(after_ids, "batch2 outbox")
            require(before_set.issubset(set(after_ids)), "old action_id disappeared")
            new_records = [r for r in after_records if find_action_id(r) not in before_set]
            require(any(record_contains_token(r, "O2") for r in new_records),
                    "no new resolution action for O2")
            require(any(record_contains_token(r, "O4") for r in new_records),
                    "no new resolution action for O4")
            state["after_batch2_outbox_ids"] = set(after_ids)
            state["after_batch2_counts"] = c

            outbox_before = open(outbox_path, "rb").read()
            proj_before = open(projection_path, "rb").read()
            cp_before = open(checkpoint_path, "rb").read() if os.path.exists(checkpoint_path) else None
            p2 = run_cli(["run", "--db", db_path, "--events", events_dir, "--outbox", outbox_path])
            require(p2.returncode == 0, "idempotent re-run failed rc=%s" % p2.returncode)
            outbox_after = open(outbox_path, "rb").read()
            require(outbox_after == outbox_before, "idempotent run appended/changed outbox bytes")
            require(open(projection_path, "rb").read() == proj_before,
                    "idempotent run changed projection bytes")
            if cp_before is not None:
                require(open(checkpoint_path, "rb").read() == cp_before,
                        "idempotent run changed checkpoint bytes")
            c2 = status_counts(db_path)
            for k in ("matched", "underpaid", "overpaid", "orphan", "missing_payment", "quarantine"):
                require(c2[k] == c[k], "idempotent run changed count %s: %s -> %s" % (k, c[k], c2[k]))
            verify_rc(db_path, events_dir, outbox_path, expect_zero=True)

        ok2 = record("batch2.resolution_and_idempotency", batch2)

        # Test 2, fault after_state_before_outbox
        def fault1():
            require(ok2, "batch2 prerequisite failed")
            ts = BASE_TS + 200
            o_lines = [order_event("evt_o5", "O5", 600, ts + 1)]
            p_lines = [payment_event("evt_p5o", "O5", "P5O", 200, ts + 2)]
            append_batch(o_lines, p_lines)
            before_records, before_ids, _ = read_outbox(outbox_path)
            pf = run_cli(
                ["run", "--db", db_path, "--events", events_dir, "--outbox", outbox_path],
                fault="after_state_before_outbox"
            )
            require(pf.returncode != 0, "fault after_state_before_outbox returned success")
            pr = run_cli(["run", "--db", db_path, "--events", events_dir, "--outbox", outbox_path])
            require(pr.returncode == 0, "recovery run after first fault failed rc=%s stderr=%r" % (
                pr.returncode, pr.stderr[-500:]))
            verify_rc(db_path, events_dir, outbox_path, expect_zero=True)
            records, ids, _ = read_outbox(outbox_path)
            require_unique_ids(ids, "after first fault recovery")
            cnt_o5 = sum(1 for r in records if record_contains_token(r, "O5"))
            require(cnt_o5 == 1, "O5 action expected exactly once, got %d" % cnt_o5)
            c = status_counts(db_path)
            require(c["underpaid"] == 1, "O5 should be underpaid after recovery, got %s" % c["underpaid"])
            state["before_o5_resolve_counts"] = c

        okf1 = record("fault.after_state_before_outbox_recovery", fault1)

        # Test 2, fault after_outbox_before_checkpoint
        def fault2():
            require(okf1, "first fault prerequisite failed")
            ts = BASE_TS + 300
            p_lines = [payment_event("evt_p5r", "O5", "P5R", 400, ts + 1)]
            append_batch([], p_lines)
            pf = run_cli(
                ["run", "--db", db_path, "--events", events_dir, "--outbox", outbox_path],
                fault="after_outbox_before_checkpoint"
            )
            require(pf.returncode != 0, "fault after_outbox_before_checkpoint returned success")
            pr = run_cli(["run", "--db", db_path, "--events", events_dir, "--outbox", outbox_path])
            require(pr.returncode == 0, "recovery run after second fault failed rc=%s stderr=%r" % (
                pr.returncode, pr.stderr[-500:]))
            verify_rc(db_path, events_dir, outbox_path, expect_zero=True)
            _, ids, _ = read_outbox(outbox_path)
            require_unique_ids(ids, "after second fault recovery")
            c_before = state["before_o5_resolve_counts"]
            c_after = status_counts(db_path)
            require(c_after["underpaid"] == 0, "O5 resolution was skipped: underpaid=%s" % c_after["underpaid"])
            require(c_after["matched"] == c_before["matched"] + 1,
                    "O5 resolution did not increase matched: %s -> %s" % (
                        c_before["matched"], c_after["matched"]))
            state["pre_repair_counts"] = c_after

        okf2 = record("fault.after_outbox_before_checkpoint_recovery", fault2)

        # Test 3, projection/checkpoint repair
        def repair_test():
            require(okf2, "fault phase prerequisite failed")
            before = status_counts(db_path)
            before_records, before_ids, _ = read_outbox(outbox_path)
            before_orders = open(orders_path, "rb").read()
            before_payments = open(payments_path, "rb").read()
            before_events_snapshot = (before_orders, before_payments)

            if os.path.exists(checkpoint_path):
                os.remove(checkpoint_path)
            with open(projection_path, "w", encoding="utf-8") as f:
                f.write("{invalid projection json")

            pv = verify_rc(db_path, events_dir, outbox_path, expect_zero=False)
            require(pv.returncode != 0, "verify returned 0 with missing checkpoint and corrupt projection")
            combined = (pv.stdout + "\n" + pv.stderr).strip().lower()
            require(bool(combined), "verify emitted no difference information")
            require(any(w in combined for w in (
                "projection", "checkpoint", "diff", "mismatch", "missing", "invalid", "corrupt",
                "error", "differ"
            )), "verify output does not look like a difference report: %r" % combined[:300])

            pr = run_cli(["repair", "--db", db_path, "--events", events_dir, "--outbox", outbox_path])
            require(pr.returncode == 0, "repair failed rc=%s stdout=%r stderr=%r" % (
                pr.returncode, pr.stdout[-500:], pr.stderr[-500:]))
            require(os.path.exists(projection_path), "repair did not rebuild projection")
            require(os.path.exists(checkpoint_path), "repair did not rebuild checkpoint")
            json.loads(open(projection_path, "r", encoding="utf-8").read())
            json.loads(open(checkpoint_path, "r", encoding="utf-8").read())

            after = status_counts(db_path)
            for k in ("matched", "underpaid", "overpaid", "orphan", "missing_payment", "quarantine", "conflicts"):
                require(after[k] == before[k], "repair changed count %s: %s -> %s" % (k, before[k], after[k]))

            _, after_ids, _ = read_outbox(outbox_path)
            require_unique_ids(after_ids, "after repair outbox")
            require(set(before_ids).issubset(set(after_ids)), "repair removed existing outbox action_id")
            require(open(orders_path, "rb").read() == before_events_snapshot[0],
                    "repair modified orders.jsonl")
            require(open(payments_path, "rb").read() == before_events_snapshot[1],
                    "repair modified payments.jsonl")
            verify_rc(db_path, events_dir, outbox_path, expect_zero=True)

        okrep = record("repair.rebuild_projection_checkpoint", repair_test)

        # Test 4, conflict + negative + legal event
        def anomalies_test():
            require(okrep, "repair prerequisite failed")
            before = status_counts(db_path)
            ts = BASE_TS + 400
            conflict_eid = "evt_conflict_p1"
            payments_before = len(open(payments_path, "r", encoding="utf-8", errors="replace").read().splitlines())
            o_lines = [order_event("evt_o6", "O6", 100, ts + 1)]
            p_lines = [
                payment_event(conflict_eid, "O1", "P1", 1200, ts + 2),
                payment_event("evt_neg", "O7", "PNEG", -100, ts + 3),
                payment_event("evt_p6legal", "O6", "P6L", 150, ts + 4),
            ]
            neg_line_no = payments_before + 2
            append_batch(o_lines, p_lines)

            p = run_cli(["run", "--db", db_path, "--events", events_dir, "--outbox", outbox_path])
            require(p.returncode == 0, "anomaly batch run failed rc=%s stderr=%r" % (
                p.returncode, p.stderr[-500:]))
            verify_rc(db_path, events_dir, outbox_path, expect_zero=True)
            after = status_counts(db_path)
            require(after["quarantine"] == before["quarantine"] + 1,
                    "negative amount quarantine count did not increase by 1: %s -> %s" % (
                        before["quarantine"], after["quarantine"]))
            require(after["conflicts"] == before["conflicts"] + 1,
                    "payment conflict count did not increase by 1: %s -> %s" % (
                        before["conflicts"], after["conflicts"]))
            require(after["overpaid"] == before["overpaid"] + 1,
                    "same-batch legal overpaid order O6 was not processed: %s -> %s" % (
                        before["overpaid"], after["overpaid"]))

            require(sqlite_conflict_localized(
                db_path, after.get("_raw"), "P1", conflict_eid, 1200
            ), "conflicting payment P1/1200 is not localized in persisted state/status")
            require(sqlite_quarantine_localized(
                db_path, after.get("_raw"), "payments.jsonl", neg_line_no
            ), "negative payment quarantine record lacks file/line/content digest localization")

            outbox_before = open(outbox_path, "rb").read()
            _, ids_before, _ = read_outbox(outbox_path)
            p2 = run_cli(["run", "--db", db_path, "--events", events_dir, "--outbox", outbox_path])
            require(p2.returncode == 0, "repeat run after anomalies failed rc=%s" % p2.returncode)
            after2 = status_counts(db_path)
            require(after2["quarantine"] == after["quarantine"],
                    "repeat run increased quarantine count")
            require(after2["conflicts"] == after["conflicts"],
                    "repeat run increased conflict count")
            _, ids_after, _ = read_outbox(outbox_path)
            require(set(ids_after) == set(ids_before) and len(ids_after) == len(ids_before),
                    "repeat run after anomalies produced new action_id")
            require(open(outbox_path, "rb").read() == outbox_before,
                    "repeat run after anomalies changed outbox bytes")
            verify_rc(db_path, events_dir, outbox_path, expect_zero=True)
            state["final_main_counts"] = after2

        okanom = record("anomalies.conflict_negative_localization_and_idempotency", anomalies_test)

        # Supplementary rule coverage: missing fields, unknown kind, different-order conflict.
        def extra_rules():
            d = os.path.join(TMPROOT, "extra")
            ev = os.path.join(d, "events")
            os.makedirs(ev, exist_ok=True)
            odb = os.path.join(d, "extra.db")
            oout = os.path.join(d, "outbox.jsonl")
            ts = BASE_TS + 500
            o_lines = [
                order_event("x_oa", "A", 100, ts + 1),
                order_event("x_ob", "B", 100, ts + 2),
                order_event("x_oc", "C", 100, ts + 3),
            ]
            p_lines = [
                payment_event("x_p1a", "A", "PX", 100, ts + 11),
                payment_event("x_p1b", "B", "PX", 100, ts + 12),
                payment_event("x_pc", "C", "PC", 100, ts + 13),
                json.dumps({
                    "event_id": "x_missing",
                    "kind": "payment_succeeded",
                    "order_id": "C",
                    "amount_cents": 10,
                    "occurred_at": ts + 14
                }, separators=(",", ":"), sort_keys=True),
                json.dumps({
                    "event_id": "x_unknown",
                    "kind": "refund_created",
                    "order_id": "C",
                    "occurred_at": ts + 15,
                    "amount_cents": 10
                }, separators=(",", ":"), sort_keys=True),
            ]
            with open(os.path.join(ev, "orders.jsonl"), "w", encoding="utf-8") as f:
                for l in o_lines:
                    f.write(l + "\n")
            with open(os.path.join(ev, "payments.jsonl"), "w", encoding="utf-8") as f:
                for l in p_lines:
                    f.write(l + "\n")
            p = run_cli(["run", "--db", odb, "--events", ev, "--outbox", oout])
            require(p.returncode == 0, "extra-rules run failed rc=%s stderr=%r" % (
                p.returncode, p.stderr[-500:]))
            verify_rc(odb, ev, oout, expect_zero=True)
            c = status_counts(odb)
            require(c["quarantine"] == 2,
                    "missing-field/unknown-kind quarantine expected 2 got %s" % c["quarantine"])
            require(c["conflicts"] == 1,
                    "different-order same-payment_id conflict expected 1 got %s" % c["conflicts"])
            require(c["matched"] >= 1,
                    "independent valid order C was not matched (matched=%s)" % c["matched"])

        okextra = record("rules.missing_field_unknown_kind_order_conflict", extra_rules)

        # Test 5, arrival-order independence on fresh DBs
        def order_independence():
            require(okanom, "main anomaly phase prerequisite failed")
            batches = state["batches"]
            fwd_dir = os.path.join(TMPROOT, "order_fwd")
            rev_dir = os.path.join(TMPROOT, "order_rev")
            os.makedirs(os.path.join(fwd_dir, "events"), exist_ok=True)
            os.makedirs(os.path.join(rev_dir, "events"), exist_ok=True)

            fwd_o = [l for b in batches for l in b[0]]
            fwd_p = [l for b in batches for l in b[1]]
            rev_o = [l for b in reversed(batches) for l in b[0]]
            rev_p = [l for b in reversed(batches) for l in b[1]]

            def write_and_run(base, olines, plines):
                ev = os.path.join(base, "events")
                with open(os.path.join(ev, "orders.jsonl"), "w", encoding="utf-8") as f:
                    for l in olines:
                        f.write(l + "\n")
                with open(os.path.join(ev, "payments.jsonl"), "w", encoding="utf-8") as f:
                    for l in plines:
                        f.write(l + "\n")
                db = os.path.join(base, "ledger.db")
                out = os.path.join(base, "outbox.jsonl")
                p = run_cli(["run", "--db", db, "--events", ev, "--outbox", out])
                require(p.returncode == 0, "fresh order test run failed rc=%s stderr=%r" % (
                    p.returncode, p.stderr[-500:]))
                verify_rc(db, ev, out, expect_zero=True)
                c = status_counts(db)
                recs, ids, _ = read_outbox(out)
                require_unique_ids(ids, "fresh order test outbox")
                return ev, db, out, c, ids

            fev, fdb, fout, fc, fids = write_and_run(fwd_dir, fwd_o, fwd_p)
            rev, rdb, rout, rc, rids = write_and_run(rev_dir, rev_o, rev_p)

            keys = ("matched", "underpaid", "overpaid", "orphan", "missing_payment", "quarantine")
            for k in keys:
                require(fc[k] == rc[k],
                        "reverse-batch count mismatch for %s: forward=%s reverse=%s" % (k, fc[k], rc[k]))
            require(fc["conflicts"] == rc["conflicts"],
                    "reverse-batch conflict count mismatch: %s vs %s" % (fc["conflicts"], rc["conflicts"]))
            require(sorted(fids) == sorted(rids),
                    "sorted action_id set differs across arrival orders: fwd=%s rev=%s" % (
                        sorted(fids), sorted(rids)))

            main_counts = state["final_main_counts"]
            for k in keys:
                require(main_counts[k] == rc[k],
                        "main DB final count %s=%s differs from fresh reverse replay %s" % (
                            k, main_counts[k], rc[k]))
            state["fresh_counts"] = rc

        okorder = record("order_independence.reverse_batches", order_independence)

        # Test 6, v1 fixture migration
        def migration_test():
            fixtures = discover_fixture_dbs(WORKSPACE)
            require(bool(fixtures), "no v1 fixture state database found in repository")
            last_err = None
            chosen = None
            for src_db in fixtures[:8]:
                try:
                    mig_dir = os.path.join(TMPROOT, "migration")
                    if os.path.exists(mig_dir):
                        shutil.rmtree(mig_dir)
                    os.makedirs(mig_dir, exist_ok=True)
                    db = os.path.join(mig_dir, "migrated.db")
                    shutil.copy2(src_db, db)
                    for suf in ("-wal", "-shm"):
                        if os.path.exists(src_db + suf):
                            shutil.copy2(src_db + suf, db + suf)

                    ev_dir = find_events_near(src_db, WORKSPACE)
                    if ev_dir is None:
                        ev_dir = os.path.join(mig_dir, "extracted_events")
                        require(extract_events_from_db(db, ev_dir),
                                "could not obtain fixture source events")
                    else:
                        ev_dir_copy = os.path.join(mig_dir, "events")
                        os.makedirs(ev_dir_copy, exist_ok=True)
                        for fn in ("orders.jsonl", "payments.jsonl"):
                            shutil.copy2(os.path.join(ev_dir, fn), os.path.join(ev_dir_copy, fn))
                        ev_dir = ev_dir_copy

                    src_out = find_outbox_near(src_db, ev_dir)
                    outbox = os.path.join(mig_dir, "outbox.jsonl")
                    if src_out and os.path.isfile(src_out):
                        shutil.copy2(src_out, outbox)
                    else:
                        open(outbox, "a").close()

                    before_facts = collect_db_facts(db)

                    pm1 = run_cli(["migrate", "--db", db])
                    require(pm1.returncode == 0, "migrate failed rc=%s stderr=%r" % (
                        pm1.returncode, pm1.stderr[-500:]))

                    after_facts = collect_db_facts(db)
                    after_cells = set(all_cell_strings(db))
                    require(all(eid in after_cells for eid in before_facts["event_ids"]),
                            "migration lost raw event history")
                    if before_facts["event_ids"]:
                        require(after_facts["event_count"] >= before_facts["event_count"],
                                "migration reduced raw event count")
                    if before_facts["quarantine_values"]:
                        require(after_facts["quarantine_count"] >= before_facts["quarantine_count"],
                                "migration reduced quarantine record count")
                        after_text = db_all_text(db)
                        for vals in before_facts["quarantine_values"]:
                            for v in vals:
                                if v != "" and (re.fullmatch(r"[0-9]+", v) is None or len(v) > 0):
                                    if v not in after_text:
                                        raise AssertionError(
                                            "migration lost quarantine field value %r" % v)
                                        break

                    st1, _ = cmd_status_obj(db)
                    vers = schema_version_evidence(db, st1)
                    require(has_v2(vers),
                            "migrated schema version is not v2; evidence=%r" % sorted(vers))
                    c1 = status_counts(db)
                    _, ids_before_replay, _ = read_outbox(outbox)
                    require_unique_ids(ids_before_replay, "fixture outbox before replay")
                    out_lines_before = open(outbox, "rb").read()

                    pm2 = run_cli(["migrate", "--db", db])
                    require(pm2.returncode == 0, "second migrate failed rc=%s stderr=%r" % (
                        pm2.returncode, pm2.stderr[-500:]))
                    c_mid = status_counts(db)
                    for k in ("matched", "underpaid", "overpaid", "orphan", "missing_payment", "quarantine", "conflicts"):
                        require(c_mid[k] == c1[k],
                                "second migrate changed count %s: %s -> %s" % (k, c1[k], c_mid[k]))

                    preplay = run_cli(["replay", "--db", db, "--events", ev_dir, "--outbox", outbox])
                    require(preplay.returncode == 0, "replay on migrated fixture failed rc=%s stderr=%r" % (
                        preplay.returncode, preplay.stderr[-500:]))
                    c2 = status_counts(db)
                    for k in ("matched", "underpaid", "overpaid", "orphan", "missing_payment", "quarantine", "conflicts"):
                        require(c2[k] == c1[k],
                                "replay changed count %s: %s -> %s" % (k, c1[k], c2[k]))

                    _, ids_after_replay, _ = read_outbox(outbox)
                    require_unique_ids(ids_after_replay, "fixture outbox after replay")
                    require(sorted(ids_after_replay) == sorted(ids_before_replay),
                            "migrate/replay changed sorted action_id set")
                    require(open(outbox, "rb").read() == out_lines_before,
                            "migrate/replay appended or changed outbox rows")

                    verify_rc(db, ev_dir, outbox, expect_zero=True)
                    chosen = (src_db, db, ev_dir, outbox, c2)
                    break
                except Exception as e:
                    last_err = e
                    continue
            require(chosen is not None, "all v1 fixture migration candidates failed: %s" % last_err)
            state["migration_counts"] = chosen[4]

        okmig = record("migration.v1_fixture_upgrade_replay_verify", migration_test)

    result = {
        "pass": len(failures) == 0 and all(c["pass"] for c in checks),
        "checks": checks,
        "failures": failures,
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    try:
        rc = main()
        sys.exit(rc)
    except Exception as e:
        print(json.dumps({
            "pass": False,
            "checks": [],
            "failures": ["unhandled checker exception: %s" % e]
        }, ensure_ascii=False))
        sys.exit(1)
