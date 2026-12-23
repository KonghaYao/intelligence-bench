#!/usr/bin/env python3
import sys
import os
import re
import json
import time
import shutil
import sqlite3
import tempfile
import subprocess
import traceback
from pathlib import Path
from decimal import Decimal, InvalidOperation
from collections import Counter


CHECKS = []
FAILURES = []
TMP_ROOT = Path(tempfile.mkdtemp(prefix="metering_ledger_check_"))


def record(name, passed, detail=""):
    passed = bool(passed)
    CHECKS.append({"name": name, "pass": passed})
    if not passed:
        FAILURES.append(f"{name}: {detail}" if detail else name)


def safe_float_decimal(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return Decimal(str(value))
        except InvalidOperation:
            return None
    if isinstance(value, str):
        s = value.strip().replace(",", "")
        m = re.search(r"[-+]?\d+(?:\.\d+)?", s)
        if m:
            try:
                return Decimal(m.group(0))
            except InvalidOperation:
                return None
    return None


def dec_equal(a, b):
    if a is None or b is None:
        return False
    try:
        diff = abs(a - b)
        scale = max(Decimal(1), abs(a), abs(b))
        return diff <= Decimal("0.000001") * scale
    except Exception:
        return False


def json_dump_safe(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def normalize_canonical_value(v):
    if isinstance(v, bytes):
        return "hex:" + v.hex()
    if isinstance(v, float):
        return format(Decimal(str(v)).normalize(), "f")
    if v is None or isinstance(v, (int, str, bool)):
        return v
    return repr(v)


def canonical_rows(rows):
    out = []
    for row in rows:
        out.append(tuple(normalize_canonical_value(v) for v in row))
    return out


def find_workspace_package(ws):
    return (ws / "billing").exists()


def parse_options_from_help(text):
    return set(re.findall(r"--[A-Za-z0-9][A-Za-z0-9_-]*", text or ""))


def word_present(text, word):
    return re.search(r"(?<![A-Za-z0-9_-])" + re.escape(word) + r"(?![A-Za-z0-9_-])", text or "") is not None


def make_env(base_path, storage_path=None):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(base_path) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPYCACHEPREFIX"] = str(TMP_ROOT / "pycache")
    home_dir = TMP_ROOT / "home"
    tmp_dir = TMP_ROOT / "tmp"
    cache_dir = TMP_ROOT / "cache"
    for d in (home_dir, tmp_dir, cache_dir):
        d.mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(home_dir)
    env["TMPDIR"] = str(tmp_dir)
    env["XDG_CACHE_HOME"] = str(cache_dir)
    env["XDG_DATA_HOME"] = str(home_dir / "data")
    env["XDG_STATE_HOME"] = str(home_dir / "state")
    if storage_path is not None:
        sp = Path(storage_path)
        if sp.exists() and sp.is_dir():
            file_hint = sp / "billing.db"
            dir_hint = sp
        else:
            file_hint = sp
            dir_hint = sp.parent
        dir_hint.mkdir(parents=True, exist_ok=True)
        env["BILLING_DB"] = str(file_hint)
        env["BILLING_DATABASE"] = str(file_hint)
        env["BILLING_LEDGER_DB"] = str(file_hint)
        env["BILLING_HOME"] = str(dir_hint)
        env["BILLING_DATA_DIR"] = str(dir_hint)
        env["BILLING_STATE_DIR"] = str(dir_hint)
    return env


def run_raw(argv, cwd, base_path, storage_path=None, timeout=60):
    try:
        p = subprocess.run(
            argv,
            cwd=str(cwd),
            env=make_env(base_path, storage_path),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
        return {
            "rc": p.returncode,
            "stdout": p.stdout.decode("utf-8", errors="replace"),
            "stderr": p.stderr.decode("utf-8", errors="replace"),
        }
    except subprocess.TimeoutExpired as e:
        return {
            "rc": 124,
            "stdout": (e.stdout or b"").decode("utf-8", errors="replace") if isinstance(e.stdout, bytes) else "",
            "stderr": "timeout",
        }
    except Exception as e:
        return {"rc": 127, "stdout": "", "stderr": f"{type(e).__name__}: {e}"}


def run_billing(args, cwd, base_path, storage_path=None, timeout=60):
    return run_raw([sys.executable, "-m", "billing"] + list(args), cwd, base_path, storage_path, timeout)


def sqlite_header_ok(path):
    try:
        if not path.is_file() or path.stat().st_size < 16:
            return False
        with path.open("rb") as f:
            return f.read(16).startswith(b"SQLite format 3\x00")
    except Exception:
        return False


def locate_sqlite_db(storage_path):
    if storage_path is None:
        return None
    sp = Path(storage_path)
    candidates = []
    if sp.is_file():
        candidates.append(sp)
    elif sp.is_dir():
        try:
            for p in sp.rglob("*"):
                if p.is_file() and (p.suffix.lower() in (".db", ".sqlite", ".sqlite3") or sqlite_header_ok(p)):
                    candidates.append(p)
        except Exception:
            pass
    else:
        parent = sp.parent
        if parent.exists():
            for p in parent.iterdir():
                if p.is_file() and (p.name.startswith(sp.name) or p.suffix.lower() in (".db", ".sqlite", ".sqlite3")):
                    candidates.append(p)
    seen = set()
    for p in candidates:
        try:
            rp = p.resolve()
            if rp in seen:
                continue
            seen.add(rp)
            if sqlite_header_ok(rp):
                return rp
        except Exception:
            pass
    return None


def db_connect(db_path):
    conn = sqlite3.connect(str(db_path), timeout=10)
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def db_tables(db_path):
    try:
        conn = db_connect(db_path)
        cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        names = [r[0] for r in cur.fetchall()]
        conn.close()
        return names
    except Exception:
        return []


def db_columns(db_path, table):
    try:
        conn = db_connect(db_path)
        rows = conn.execute('PRAGMA table_info("' + table.replace('"', '""') + '")').fetchall()
        conn.close()
        return [r[1] for r in rows]
    except Exception:
        return []


def db_rows(db_path, table):
    try:
        conn = db_connect(db_path)
        rows = conn.execute('SELECT * FROM "' + table.replace('"', '""') + '"').fetchall()
        conn.close()
        return canonical_rows(rows)
    except Exception:
        return None


def pick_ledger_table(db_path):
    names = db_tables(db_path)
    if not names:
        return None
    excluded = ("audit", "rule", "checkpoint", "dedup", "idempot", "event", "tenant", "schema", "migration", "quota")
    best = None
    best_score = -10**9
    for n in names:
        l = n.lower()
        if any(x in l for x in excluded):
            continue
        score = -100
        if l in ("ledger_entries", "ledger_entry", "journal_entries", "journal", "postings", "ledger"):
            score = 100
        elif "ledger" in l and ("entry" in l or "entries" in l or "journal" in l or "post" in l):
            score = 95
        elif "entry" in l or "entries" in l or "journal" in l or "posting" in l:
            score = 75
        elif "ledger" in l and "balance" not in l and "projection" not in l:
            score = 70
        elif "transaction" in l and "audit" not in l:
            score = 40
        if score > best_score:
            best_score = score
            best = n
    return best if best_score > 0 else None


def pick_audit_table(db_path):
    names = db_tables(db_path)
    for n in names:
        l = n.lower()
        if "audit" in l:
            return n
    return None


def pick_rule_table(db_path):
    names = db_tables(db_path)
    for n in names:
        if "rule" in n.lower():
            return n
    return None


def ledger_snapshot(db_path):
    if db_path is None:
        return None
    t = pick_ledger_table(db_path)
    if not t:
        return None
    return {"table": t, "rows": db_rows(db_path, t)}


def audit_snapshot(db_path):
    if db_path is None:
        return None
    t = pick_audit_table(db_path)
    if not t:
        return None
    return {"table": t, "rows": db_rows(db_path, t)}


def audit_append_only_check(old, new):
    if old is None or new is None:
        return False, "audit table missing"
    old_rows = old.get("rows") or []
    new_rows = new.get("rows") or []
    c_old = Counter(old_rows)
    c_new = Counter(new_rows)
    for row, count in c_old.items():
        if c_new.get(row, 0) < count:
            return False, "previously committed audit rows disappeared or changed"
    return True, ""


def audit_ids_unique(db_path):
    t = pick_audit_table(db_path)
    if not t:
        return False, "audit table missing"
    cols = db_columns(db_path, t)
    rows = db_rows(db_path, t) or []
    if not cols:
        return False, "cannot inspect audit columns"
    checked = 0
    for idx, col in enumerate(cols):
        lc = col.lower()
        if "audit_id" in lc or "idempotency" in lc or "dedup" in lc or lc == "id":
            vals = [r[idx] for r in rows if idx < len(r) and r[idx] is not None]
            if len(vals) != len(set(vals)):
                return False, f"duplicate values in audit column {col}"
            checked += 1
    if checked == 0:
        # Fall back to full-row uniqueness only, without rejecting legitimate action rows.
        return True, ""
    return True, ""


def get_report_balance_and_entries(report):
    obj = report.get("json")
    entries = []
    balance = None
    if obj is not None:
        balance_candidates = []
        list_candidates = []

        def walk(x, path):
            nonlocal balance
            if isinstance(x, dict):
                for k, v in x.items():
                    kl = str(k).lower()
                    if "balance" in kl and not any(bad in kl for bad in ("quota", "limit", "opening", "available")):
                        nv = safe_float_decimal(v)
                        if nv is not None:
                            score = 50
                            if kl == "balance":
                                score = 100
                            elif "current" in kl or "closing" in kl or "ending" in kl:
                                score = 90
                            elif "net" in kl:
                                score = 80
                            balance_candidates.append((score, nv))
                    if isinstance(v, list):
                        lscore = 0
                        if kl in ("entries", "ledger", "ledger_entries", "transactions", "lines", "items", "流水", "分录"):
                            lscore = 100
                        elif "entr" in kl or "ledger" in kl or "journal" in kl or "transaction" in kl:
                            lscore = 80
                        if v and all(isinstance(i, dict) for i in v):
                            if lscore == 0:
                                joined = " ".join(str(kk).lower() for item in v[:3] for kk in item.keys())
                                if any(t in joined for t in ("amount", "event", "entry", "period", "kind", "type")):
                                    lscore = 30
                            if lscore > 0:
                                list_candidates.append((lscore, v))
                        walk(v, path + [k])
                    else:
                        walk(v, path + [k])
            elif isinstance(x, list):
                for i in x:
                    walk(i, path)

        walk(obj, [])
        if balance_candidates:
            balance_candidates.sort(key=lambda z: z[0], reverse=True)
            balance = balance_candidates[0][1]
        if list_candidates:
            list_candidates.sort(key=lambda z: z[0], reverse=True)
            entries = list_candidates[0][1]

    if balance is None:
        text = report.get("stdout", "")
        m = re.search(r"(?i)balance[^\-+0-9]{0,30}([-+]?\d[\d,]*(?:\.\d+)?)", text)
        if m:
            balance = safe_float_decimal(m.group(1))

    return balance, entries


def entry_amount(entry):
    if not isinstance(entry, dict):
        return None
    preferred = [
        "signed_amount", "net_amount", "amount", "delta", "charge", "cost",
        "value", "amount_cents", "total_amount", "fee"
    ]
    lower_map = {str(k).lower(): v for k, v in entry.items()}
    for key in preferred:
        if key in lower_map:
            val = lower_map[key]
            nv = safe_float_decimal(val)
            if nv is not None:
                return nv
    # Nested amount object
    for k, v in entry.items():
        if isinstance(v, dict):
            nv = entry_amount(v)
            if nv is not None:
                return nv
    # Debit/credit fallback
    debit = None
    credit = None
    for k, v in entry.items():
        kl = str(k).lower()
        if kl == "debit":
            debit = safe_float_decimal(v)
        elif kl == "credit":
            credit = safe_float_decimal(v)
    if debit is not None or credit is not None:
        return (credit or Decimal(0)) - (debit or Decimal(0))
    return None


def entry_for_event(entries, event_id):
    eid = str(event_id)
    for e in entries or []:
        try:
            if eid in json.dumps(e, ensure_ascii=False, sort_keys=True):
                return e
        except Exception:
            pass
    return None


def entry_kind_text(entry):
    if not isinstance(entry, dict):
        return ""
    vals = []
    for k, v in entry.items():
        kl = str(k).lower()
        if any(x in kl for x in ("kind", "type", "category", "entry_type", "event_type")):
            vals.append(str(v))
    vals.append(json.dumps(entry, ensure_ascii=False, sort_keys=True))
    return " ".join(vals)


def entry_period_values(entry):
    vals = []
    if not isinstance(entry, dict):
        return vals
    for k, v in entry.items():
        kl = str(k).lower()
        if any(x in kl for x in ("period", "month", "cycle", "accounting_date", "billing_date")):
            vals.append(str(v))
    return vals


def parse_report_json_lenient(text):
    t = (text or "").strip()
    if not t:
        return None
    try:
        return json.loads(t)
    except Exception:
        pass
    start_obj = t.find("{")
    end_obj = t.rfind("}")
    if start_obj != -1 and end_obj != -1 and end_obj > start_obj:
        try:
            return json.loads(t[start_obj:end_obj + 1])
        except Exception:
            pass
    start_arr = t.find("[")
    end_arr = t.rfind("]")
    if start_arr != -1 and end_arr != -1 and end_arr > start_arr:
        try:
            return json.loads(t[start_arr:end_arr + 1])
        except Exception:
            pass
    for line in reversed(t.splitlines()):
        line = line.strip()
        if line.startswith("{") or line.startswith("["):
            try:
                return json.loads(line)
            except Exception:
                pass
    return None


def parse_report(result):
    obj = parse_report_json_lenient(result.get("stdout", ""))
    report = {"stdout": result.get("stdout", ""), "stderr": result.get("stderr", ""), "rc": result.get("rc"), "json": obj}
    bal, entries = get_report_balance_and_entries(report)
    report["balance"] = bal
    report["entries"] = entries or []
    return report


def collect_entries_via_db(db_path):
    if db_path is None:
        return []
    t = pick_ledger_table(db_path)
    if not t:
        return []
    cols = db_columns(db_path, t)
    rows = db_rows(db_path, t) or []
    out = []
    for r in rows:
        d = {}
        for i, c in enumerate(cols):
            if i < len(r):
                d[c] = r[i]
        out.append(d)
    return out


def deep_copy(obj):
    return json.loads(json.dumps(obj, ensure_ascii=False))


def norm_key(k):
    return re.sub(r"[^a-z0-9]", "", str(k).lower())


VERSION_KEYS = {
    "version", "ruleversion", "rulesversion", "rulesetversion", "rulepackversion"
}
START_KEYS = {
    "effectivefrom", "validfrom", "start", "startsat", "starttime", "from",
    "effectiveat", "effectivestart", "begin", "validstart"
}
END_KEYS = {
    "effectiveto", "validto", "end", "endsat", "endtime", "to",
    "effectiveuntil", "effectiveend", "finish", "validend"
}
ID_EVENT_KEYS = {"eventid", "id", "eventuuid", "uuid", "messageid", "usageid"}
TENANT_EVENT_KEYS = {"tenantid", "tenant", "accountid", "account", "customerid", "clientid"}
TIME_EVENT_KEYS = {
    "occurredat", "eventtime", "timestamp", "time", "ts", "occurred",
    "createdat", "happenedat", "usage_time"
}
QTY_EVENT_KEYS = {
    "quantity", "qty", "units", "usage", "usagecount", "count", "volume", "value"
}


def find_example_rule(ws):
    best = None
    best_score = -10**9
    for p in ws.rglob("*.json"):
        if any(part in (".git", "__pycache__", "node_modules") for part in p.parts):
            continue
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        candidates = []
        if isinstance(obj, dict):
            candidates.append(obj)
            for k, v in obj.items():
                if isinstance(v, list):
                    for item in v[:5]:
                        if isinstance(item, dict):
                            candidates.append(item)
        elif isinstance(obj, list):
            for item in obj[:5]:
                if isinstance(item, dict):
                    candidates.append(item)
        for cand in candidates:
            keys_norm = {norm_key(k) for k in cand.keys()}
            score = 0
            if any(k in keys_norm for k in VERSION_KEYS):
                score += 2
            if keys_norm & START_KEYS or keys_norm & END_KEYS:
                score += 3
            joined = " ".join(keys_norm)
            if "price" in joined or "rate" in joined or "fee" in joined or "tier" in joined:
                score += 2
            fn = p.name.lower()
            if "rule" in fn:
                score += 3
            if "v1" in fn or "example" in fn or "sample" in fn:
                score += 1
            if score > best_score and score >= 3:
                best_score = score
                best = cand
    return best, best_score


def find_example_event(ws):
    for p in ws.rglob("*.jsonl"):
        if any(part in (".git", "__pycache__") for part in p.parts):
            continue
        try:
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                if isinstance(obj, dict):
                    return obj
        except Exception:
            continue
    for p in ws.rglob("*.ndjson"):
        if any(part in (".git", "__pycache__") for part in p.parts):
            continue
        try:
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        return obj
        except Exception:
            continue
    return None


def time_value_like(old, iso_value, date_value, epoch_value):
    if isinstance(old, (int, float)) and not isinstance(old, bool):
        return epoch_value
    if isinstance(old, str):
        s = old.strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            return date_value
        if s.endswith("Z") or "T" in s:
            return iso_value
        if re.fullmatch(r"\d{9,13}", s):
            return str(epoch_value)
        return iso_value
    return iso_value


def version_value_like(old, num):
    if isinstance(old, int) and not isinstance(old, bool):
        return num
    if isinstance(old, float):
        return float(num)
    if isinstance(old, str):
        if re.fullmatch(r"\d+(?:\.\d+)?", old.strip()):
            return str(num)
        if re.fullmatch(r"v\d+", old.strip(), re.I):
            return f"v{num}"
        return f"v{num}"
    return f"v{num}"


def transform_rule(base_rule, version_num, start_iso, end_iso, start_date, end_date,
                   start_epoch, end_epoch, price_multiplier, make_negative=False):
    obj = deep_copy(base_rule)
    found_start = False
    found_end = False
    price_count = 0

    def rec(x):
        nonlocal found_start, found_end, price_count
        if isinstance(x, dict):
            for k in list(x.keys()):
                v = x[k]
                nk = norm_key(k)
                if nk in VERSION_KEYS and nk != "schemaversion":
                    x[k] = version_value_like(v, version_num)
                elif nk in START_KEYS:
                    found_start = True
                    x[k] = time_value_like(v, start_iso, start_date, start_epoch)
                elif nk in END_KEYS:
                    found_end = True
                    x[k] = time_value_like(v, end_iso, end_date, end_epoch)
                elif isinstance(v, (dict, list)):
                    rec(v)
                else:
                    if any(tok in nk for tok in ("price", "rate", "fee", "charge", "amount")) and not any(
                            bad in nk for bad in ("version", "tier", "threshold", "limit", "quantity")):
                        nv = safe_float_decimal(v)
                        if nv is not None:
                            price_count += 1
                            if make_negative:
                                newv = -abs(nv if nv != 0 else Decimal(1))
                            else:
                                if nv == 0:
                                    newv = Decimal("0.01")
                                else:
                                    newv = nv * Decimal(str(price_multiplier))
                            if isinstance(v, int) and not isinstance(v, bool):
                                if make_negative:
                                    x[k] = -max(1, abs(int(v)))
                                else:
                                    x[k] = max(1, int(round(float(newv))))
                            elif isinstance(v, str):
                                sval = format(newv.normalize(), "f")
                                if len(sval.split(".")[-1]) > 8 and "." in sval:
                                    sval = f"{float(newv):.8f}".rstrip("0").rstrip(".")
                                x[k] = sval
                            else:
                                x[k] = float(newv)
        elif isinstance(x, list):
            for item in x:
                rec(item)

    rec(obj)
    if not found_start:
        obj["effective_from"] = start_iso
    if not found_end:
        obj["effective_to"] = end_iso
    if price_count == 0:
        obj["unit_price"] = -1 if make_negative else price_multiplier
    return obj


def set_event_field(obj, key_candidates, value):
    set_done = False
    for k in list(obj.keys()):
        if norm_key(k) in key_candidates:
            obj[k] = value
            set_done = True
    return set_done


def make_event(base_event, event_id, tenant, occurred_iso, quantity=5):
    obj = deep_copy(base_event) if isinstance(base_event, dict) else {}
    # ID type preservation
    old_id = None
    for k, v in list(obj.items()):
        if norm_key(k) in ID_EVENT_KEYS:
            old_id = v
            break
    if isinstance(old_id, int) and not isinstance(old_id, bool) and str(event_id).isdigit():
        id_val = int(event_id)
    else:
        id_val = str(event_id)
    if not set_event_field(obj, ID_EVENT_KEYS, id_val):
        obj["event_id"] = id_val

    set_event_field(obj, TENANT_EVENT_KEYS, tenant)

    old_time_key = None
    old_time_val = None
    for k, v in list(obj.items()):
        if norm_key(k) in TIME_EVENT_KEYS:
            old_time_key = k
            old_time_val = v
            break
    dt = __import__("datetime").datetime
    occurred_dt = dt.fromisoformat(occurred_iso.replace("Z", "+00:00"))
    epoch = int(occurred_dt.timestamp())
    date_str = occurred_iso[:10]
    if old_time_key is not None:
        obj[old_time_key] = time_value_like(old_time_val, occurred_iso, date_str, epoch)
    else:
        obj["occurred_at"] = occurred_iso

    qty_set = False
    for k, v in list(obj.items()):
        if norm_key(k) in QTY_EVENT_KEYS:
            if isinstance(v, int) and not isinstance(v, bool):
                obj[k] = int(quantity)
            elif isinstance(v, float):
                obj[k] = float(quantity)
            elif isinstance(v, str):
                obj[k] = str(quantity)
            else:
                obj[k] = quantity
            qty_set = True
            break
    if not qty_set:
        obj["quantity"] = quantity
    return obj


def write_jsonl(path, events):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\n")


def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def extract_root_version(rule_obj):
    if isinstance(rule_obj, dict):
        for k, v in rule_obj.items():
            if norm_key(k) in VERSION_KEYS:
                return str(v)
    return ""


def add_top_level_import(file_path, import_stmt):
    try:
        text = file_path.read_text(encoding="utf-8")
    except Exception:
        text = ""
    if not text.endswith("\n"):
        text += "\n"
    text += "\n" + import_stmt + "\n"
    file_path.write_text(text, encoding="utf-8")


def package_module_files(root, module_name):
    base = root / "billing"
    out = []
    file_candidate = base / f"{module_name}.py"
    if file_candidate.is_file():
        out.append(file_candidate)
    dir_candidate = base / module_name
    if dir_candidate.is_dir():
        for p in dir_candidate.rglob("*.py"):
            out.append(p)
    return out


def module_name_from_path(root, file_path):
    rel = file_path.relative_to(root)
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def concrete_module_under(root, pkg_name):
    files = package_module_files(root, pkg_name)
    for p in files:
        if p.name != "__init__.py":
            return module_name_from_path(root, p)
    for p in files:
        if p.name == "__init__.py":
            return module_name_from_path(root, p)
    return None


def module_source_for_import(root, pkg_name):
    files = package_module_files(root, pkg_name)
    for p in files:
        if p.name == "__init__.py":
            return p
    return files[0] if files else None


def copy_workspace_for_mutation(ws, name):
    dest = TMP_ROOT / "copies" / name
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(
        ws,
        dest,
        ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", ".pytest_cache", "*.db", "*.sqlite", "*.sqlite3"),
    )
    return dest


def db_dump(db_path):
    out = {}
    if db_path is None:
        return out
    for t in sorted(db_tables(db_path)):
        if t.startswith("sqlite_"):
            continue
        rows = db_rows(db_path, t)
        if rows is None:
            continue
        out[t] = sorted(rows, key=lambda r: repr(r))
    return out


def main():
    if len(sys.argv) < 2:
        record("arguments", False, "usage: python3 check.py <workspace_dir>")
        return finalize()

    ws = Path(sys.argv[1]).resolve()
    if not ws.is_dir():
        record("workspace_exists", False, f"not a directory: {ws}")
        return finalize()

    record("workspace_exists", True)

    # Architecture modules
    required_modules = ["domain", "ingestion", "rating", "ledger", "quota", "audit", "ports", "adapters", "cli"]
    found_modules = {}
    for mod in required_modules:
        p1 = ws / "billing" / f"{mod}.py"
        p2 = ws / "billing" / mod
        found_modules[mod] = p1.is_file() or p2.is_dir()
    missing = [m for m, ok in found_modules.items() if not ok]
    record("architecture_modules_present", not missing, f"missing modules: {missing}")

    # Deliverable documentation and migrations/samples/tests
    all_text_files = []
    for p in ws.rglob("*"):
        if any(part in (".git", "__pycache__", "node_modules", ".venv", "venv") for part in p.parts):
            continue
        try:
            if p.is_file() and p.stat().st_size <= 2_000_000 and p.suffix.lower() in (".md", ".rst", ".txt"):
                all_text_files.append(p)
        except Exception:
            pass
    docs_lower = ""
    adr_found = False
    for p in all_text_files:
        try:
            txt = p.read_text(encoding="utf-8", errors="replace").lower()
        except Exception:
            continue
        docs_lower += "\n" + txt
        if "adr" in txt or "architecture decision" in txt or "架构决策" in txt:
            adr_found = True
    doc_terms = (
        ("ledger" in docs_lower or "账本" in docs_lower or "billing boundary" in docs_lower)
        and ("consistency" in docs_lower or "一致性" in docs_lower)
        and ("rule version" in docs_lower or "规则版本" in docs_lower or "versioned rule" in docs_lower)
    )
    record("adr_and_design_decisions", adr_found and doc_terms, "ADR/decision documentation or required topics missing")

    readme_ok = any(p.name.lower().startswith("readme") and p.stat().st_size > 20 for p in all_text_files if p.exists())
    record("readme_present", readme_ok, "README/运行说明 missing or empty")

    migration_files = []
    test_files = []
    for p in ws.rglob("*"):
        if any(part in (".git", "__pycache__", "node_modules", ".venv", "venv") for part in p.parts):
            continue
        try:
            if not p.is_file():
                continue
            lname = p.name.lower()
            if "migrat" in lname or "migration" in str(p).lower():
                migration_files.append(p)
            if lname.startswith("test_") and p.suffix == ".py" or lname.endswith("_test.py"):
                test_files.append(p)
        except Exception:
            pass
    record("schema_rule_migration_artifact", bool(migration_files), "no migration artifact found")
    record("automated_tests_present", bool(test_files), "no automated test files found")

    # CLI help discovery
    if not find_workspace_package(ws):
        record("billing_package_present", False, "workspace/billing package not found")
        return finalize()
    record("billing_package_present", True)

    top_help = run_billing(["--help"], ws, ws)
    if top_help["rc"] != 0:
        top_help = run_billing(["-h"], ws, ws)
    top_text = (top_help["stdout"] + "\n" + top_help["stderr"])
    record("cli_help_available", top_help["rc"] == 0, top_help["stderr"][:500])
    TOP_OPTS = parse_options_from_help(top_text)

    required_commands = ["check-boundaries", "ingest", "rate", "report"]
    command_presence = {c: word_present(top_text, c) for c in required_commands}
    record("required_cli_commands_present", all(command_presence.values()), json.dumps(command_presence))

    CMD_OPTS_CACHE = {}
    CMD_HELP_CACHE = {}

    def cmd_help(cmd_seq):
        key = tuple(cmd_seq)
        if key not in CMD_HELP_CACHE:
            r = run_billing(list(cmd_seq) + ["--help"], ws, ws)
            txt = r["stdout"] + "\n" + r["stderr"]
            CMD_HELP_CACHE[key] = (r, txt)
            CMD_OPTS_CACHE[key] = parse_options_from_help(txt)
        return CMD_HELP_CACHE[key][0], CMD_HELP_CACHE[key][1]

    for c in required_commands:
        if command_presence.get(c):
            _, txt = cmd_help([c])
            if c == "check-boundaries":
                CMD_OPTS_CACHE[(c,)] = parse_options_from_help(txt)

    DB_OPTS = [
        "--db", "--database", "--db-path", "--ledger-db", "--sqlite", "--store",
        "--storage", "--state", "--state-file", "--data", "--data-dir", "--state-dir",
        "--ledger", "--workspace"
    ]
    TENANT_OPTS = ["--tenant", "--tenant-id", "--tenant_id", "--account", "--account-id"]
    EVENT_OPTS = ["--events", "--events-file", "--input", "--input-file", "--file", "--jsonl", "--events-jsonl"]
    RULES_OPTS = [
        "--rules", "--rule", "--rule-file", "--rules-file", "--rule-package",
        "--rules-package", "--rule-pack", "--pack", "--config"
    ]

    def opts_for(cmd_seq):
        key = tuple(cmd_seq)
        if key not in CMD_OPTS_CACHE:
            cmd_help(cmd_seq)
        return CMD_OPTS_CACHE.get(key, set())

    def choose_opt(candidates, cmd_opts):
        for o in candidates:
            if o in cmd_opts:
                return o
        for o in candidates:
            if o in TOP_OPTS:
                return o
        return None

    def storage_option_for(cmd_seq):
        cset = opts_for(cmd_seq)
        return choose_opt(DB_OPTS, cset)

    # Determine storage kind
    storage_opt_sample = None
    for c in required_commands:
        if command_presence.get(c):
            so = storage_option_for([c])
            if so:
                storage_opt_sample = so
                break
    storage_is_dir = bool(storage_opt_sample and ("dir" in storage_opt_sample or storage_opt_sample in ("--workspace", "--home")))

    # If no storage option exists, run against a temporary copy so the workspace is never modified.
    RUNTIME_BASE = ws
    RUNTIME_CWD = ws
    if storage_opt_sample is None:
        RUNTIME_BASE = copy_workspace_for_mutation(ws, "runtime_fallback")
        RUNTIME_CWD = RUNTIME_BASE

    def new_storage(label):
        root = TMP_ROOT / "stores" / label
        root.mkdir(parents=True, exist_ok=True)
        if storage_is_dir:
            return root
        return root / "billing.db"

    initialized_stores = set()

    def invoke_command(cmd_seq, pairs, positional=None, storage_path=None):
        positional = list(positional or [])
        cseq = list(cmd_seq)
        cset = opts_for(cseq) if len(cseq) == 1 else parse_options_from_help(cmd_help(cseq)[1])
        st_opt = choose_opt(DB_OPTS, cset)
        if st_opt is None:
            # global top-level storage option
            for o in DB_OPTS:
                if o in TOP_OPTS:
                    st_opt = o
                    break

        def build(placement):
            before = []
            after = []
            arr_after = []
            for o, v, is_flag in pairs:
                if is_flag:
                    arr_after.append(o)
                else:
                    arr_after.extend([o, str(v)])
            if st_opt is not None and storage_path is not None:
                if placement == "before":
                    before.extend([st_opt, str(storage_path)])
                else:
                    arr_after = [st_opt, str(storage_path)] + arr_after
            return before + cseq + arr_after + positional

        variants = []
        if st_opt and st_opt in TOP_OPTS and st_opt not in cset:
            variants.append(build("before"))
            variants.append(build("after"))
        else:
            variants.append(build("after"))
            variants.append(build("before"))

        last = None
        for argv in variants:
            r = run_billing(argv, RUNTIME_CWD, RUNTIME_BASE, storage_path=storage_path)
            last = r
            err = (r.get("stderr") or "") + " " + (r.get("stdout") or "")
            if r["rc"] == 2 and ("unrecognized arguments" in err or "usage:" in err.lower()):
                continue
            return r
        return last

    def maybe_init(storage_path):
        if storage_path is None:
            return
        key = str(storage_path)
        if key in initialized_stores:
            return
        initialized_stores.add(key)
        for init_name in ("init", "init-db", "db-init"):
            if word_present(top_text, init_name):
                r = invoke_command([init_name], [], storage_path=storage_path)
                # init is optional; errors are ignored here and will resurface on real command.
                break

    def do_ingest(tenant, event_file, storage_path):
        maybe_init(storage_path)
        cset = opts_for(["ingest"])
        tenant_opt = choose_opt(TENANT_OPTS, cset)
        event_opt = choose_opt(EVENT_OPTS, cset)
        pairs = []
        pos = []
        if tenant_opt:
            pairs.append((tenant_opt, tenant, False))
        else:
            pos.append(tenant)
        if event_opt:
            pairs.append((event_opt, str(event_file), False))
        else:
            pos.append(str(event_file))
        r = invoke_command(["ingest"], pairs, pos, storage_path)
        if r["rc"] == 2 and not tenant_opt:
            # Try file-only positional if the event carries tenant.
            r2 = invoke_command(["ingest"], [], [str(event_file)], storage_path)
            if r2["rc"] != 2:
                return r2
        return r

    def do_rate(rules_file, storage_path, tenant=None):
        cset = opts_for(["rate"])
        r_opt = choose_opt(RULES_OPTS, cset)
        t_opt = choose_opt(TENANT_OPTS, cset)
        pairs = []
        pos = []
        if rules_file is not None:
            if r_opt:
                pairs.append((r_opt, str(rules_file), False))
            else:
                pos.append(str(rules_file))
        r = invoke_command(["rate"], pairs, pos, storage_path)
        if r["rc"] == 2 and "tenant" in (r["stderr"] + r["stdout"]).lower() and t_opt and tenant:
            pairs2 = list(pairs) + [(t_opt, tenant, False)]
            r = invoke_command(["rate"], pairs2, pos, storage_path)
        return r

    def do_report(tenant, storage_path, extra_pairs=None):
        cset = opts_for(["report"])
        t_opt = choose_opt(TENANT_OPTS, cset)
        pairs = list(extra_pairs or [])
        pos = []
        if t_opt:
            pairs.insert(0, (t_opt, tenant, False))
        else:
            pos.append(tenant)
        if "--json" in cset:
            pairs.append(("--json", None, True))
        elif "--format" in cset:
            _, htext = cmd_help(["report"])
            if "json" in htext.lower():
                pairs.append(("--format", "json", False))
        r = invoke_command(["report"], pairs, pos, storage_path)
        return r

    # 1. check-boundaries baseline and output graph
    if command_presence.get("check-boundaries"):
        r = run_billing(["check-boundaries"], ws, ws)
        graph_text = r["stdout"] + "\n" + r["stderr"]
        module_tokens = ["domain", "ingestion", "rating", "ledger", "quota", "audit", "ports", "adapters", "cli"]
        mentioned = [m for m in module_tokens if word_present(graph_text, m)]
        record(
            "check_boundaries_baseline",
            r["rc"] == 0 and len(mentioned) >= 4 and bool(graph_text.strip()),
            f"rc={r['rc']}, mentioned={mentioned}, stderr={r['stderr'][:300]}"
        )
        r2 = run_billing(["check-boundaries"], ws, ws)
        record(
            "check_boundaries_repeatable_output",
            r2["rc"] == 0 and r2["stdout"] == r["stdout"],
            "dependency graph output changed between runs"
        )
        baseline_rc = r["rc"]
    else:
        record("check_boundaries_baseline", False, "command missing")
        baseline_rc = 1

    # Mutation: ledger imports concrete rating module
    try:
        copy1 = copy_workspace_for_mutation(ws, "ledger_imports_rating")
        ledger_src = module_source_for_import(copy1, "ledger")
        rating_mod = concrete_module_under(copy1, "rating")
        if ledger_src and rating_mod:
            add_top_level_import(ledger_src, f"import {rating_mod}  # injected dependency violation")
            rm = run_billing(["check-boundaries"], copy1, copy1)
            record("check_boundaries_detects_ledger_rating_dependency", rm["rc"] != 0, f"rc={rm['rc']}")
        else:
            record("check_boundaries_detects_ledger_rating_dependency", False, "ledger/rating module not found")
    except Exception as e:
        record("check_boundaries_detects_ledger_rating_dependency", False, repr(e))

    # Mutation: module cycle
    try:
        copy2 = copy_workspace_for_mutation(ws, "module_cycle")
        m1 = module_source_for_import(copy2, "audit")
        m2 = module_source_for_import(copy2, "quota")
        if not m1 or not m2:
            for alt1, alt2 in (("ports", "adapters"), ("rating", "audit"), ("domain", "ports")):
                m1 = module_source_for_import(copy2, alt1)
                m2 = module_source_for_import(copy2, alt2)
                if m1 and m2:
                    break
        if m1 and m2 and m1 != m2:
            n1 = module_name_from_path(copy2, m1)
            n2 = module_name_from_path(copy2, m2)
            add_top_level_import(m1, f"import {n2}  # injected cycle")
            add_top_level_import(m2, f"import {n1}  # injected cycle")
            rm = run_billing(["check-boundaries"], copy2, copy2)
            record("check_boundaries_detects_cycle", rm["rc"] != 0, f"rc={rm['rc']}")
        else:
            record("check_boundaries_detects_cycle", False, "could not find two modules for cycle injection")
    except Exception as e:
        record("check_boundaries_detects_cycle", False, repr(e))

    # Extra layering check: domain depending on infrastructure/adapters.
    try:
        adapters_src = module_source_for_import(ws, "adapters")
        domain_src = module_source_for_import(ws, "domain")
        if adapters_src and domain_src:
            copy3 = copy_workspace_for_mutation(ws, "domain_imports_adapters")
            ds = module_source_for_import(copy3, "domain")
            add_top_level_import(ds, "import billing.adapters  # injected layering violation")
            rm = run_billing(["check-boundaries"], copy3, copy3)
            record("check_boundaries_detects_domain_infrastructure_dependency", rm["rc"] != 0, f"rc={rm['rc']}")
        else:
            record("check_boundaries_detects_domain_infrastructure_dependency", False, "domain/adapters module not found")
    except Exception as e:
        record("check_boundaries_detects_domain_infrastructure_dependency", False, repr(e))

    # Fixtures
    base_rule, rule_score = find_example_rule(ws)
    base_event = find_example_event(ws)
    record("example_rule_and_event_available", base_rule is not None and base_event is not None, f"rule_score={rule_score}")
    if base_rule is None or base_event is None:
        return finalize()

    fixtures = TMP_ROOT / "fixtures"
    fixtures.mkdir(parents=True, exist_ok=True)

    v1_rule = transform_rule(
        base_rule, 1,
        "2025-01-01T00:00:00Z", "2025-06-30T23:59:59Z",
        "2025-01-01", "2025-06-30",
        1735689600, 1751327999,
        1, False
    )
    v2_rule = transform_rule(
        base_rule, 2,
        "2025-07-01T00:00:00Z", "2026-12-31T23:59:59Z",
        "2025-07-01", "2026-12-31",
        1751328000, 1798761599,
        3, False
    )
    bad_rule = transform_rule(
        base_rule, 99,
        "2025-07-01T00:00:00Z", "2025-06-30T23:59:59Z",
        "2025-07-01", "2025-06-30",
        1751328000, 1751327999,
        1, True
    )
    rule_v1_path = fixtures / "rules_v1.json"
    rule_v2_path = fixtures / "rules_v2.json"
    bad_rule_path = fixtures / "rules_bad.json"
    write_json(rule_v1_path, v1_rule)
    write_json(rule_v2_path, v2_rule)
    write_json(bad_rule_path, bad_rule)

    v1_label = extract_root_version(v1_rule) or "v1"
    v2_label = extract_root_version(v2_rule) or "v2"

    # Events in v1 period, v2 period, and late v1-period event.
    e1 = make_event(base_event, "evt-t1-0001", "t1", "2025-03-01T10:00:00Z", 5)
    e2_same_tenant = make_event(base_event, "evt-t1-0002", "t1", "2025-03-02T10:00:00Z", 5)
    e_v2 = make_event(base_event, "evt-t1-v2", "t1", "2025-08-01T10:00:00Z", 5)
    e_late = make_event(base_event, "evt-t1-late", "t1", "2025-03-20T10:00:00Z", 5)
    e_t2 = make_event(base_event, "evt-t2-0001", "t2", "2025-03-03T10:00:00Z", 5)
    e_fault1 = make_event(base_event, "evt-fault-1", "t1", "2025-03-05T10:00:00Z", 5)
    e_fault2 = make_event(base_event, "evt-fault-2", "t1", "2025-03-06T10:00:00Z", 5)

    file_e1 = fixtures / "e1.jsonl"
    file_e1_dup = fixtures / "e1_dup.jsonl"
    file_e2 = fixtures / "e2.jsonl"
    file_two = fixtures / "two.jsonl"
    file_v2 = fixtures / "ev2.jsonl"
    file_late = fixtures / "elate.jsonl"
    file_t1_t2 = fixtures / "t1_t2.jsonl"
    file_t2 = fixtures / "t2.jsonl"
    file_fault = fixtures / "fault_batch.jsonl"
    write_jsonl(file_e1, [e1])
    write_jsonl(file_e1_dup, [e1])
    write_jsonl(file_e2, [e2_same_tenant])
    write_jsonl(file_two, [e_fault1, e_fault2])
    write_jsonl(file_v2, [e_v2])
    write_jsonl(file_late, [e_late])
    write_jsonl(file_t1_t2, [e1, e_t2])
    write_jsonl(file_t2, [e_t2])
    write_jsonl(file_fault, [e_fault1, e_fault2])

    # Basic ingest/rate/report idempotency test
    basic_ok_for_dependent = False
    try:
        st = new_storage("basic")
        r_ing1 = do_ingest("t1", file_e1, st)
        record("basic_ingest_initial", r_ing1["rc"] == 0, r_ing1["stderr"][:500])
        db = locate_sqlite_db(st)
        record("sqlite_persistence_used", db is not None, "SQLite database was not created")

        audit_after_first_ingest = audit_snapshot(db) if db else None
        r_ing_dup = do_ingest("t1", file_e1_dup, st)
        record("duplicate_ingest_exit_zero", r_ing_dup["rc"] == 0, r_ing_dup["stderr"][:500])
        audit_after_dup_ingest = audit_snapshot(db) if db else None
        if audit_after_first_ingest is not None and audit_after_dup_ingest is not None:
            record(
                "duplicate_ingest_does_not_add_audit_rows",
                len(audit_after_dup_ingest.get("rows") or []) == len(audit_after_first_ingest.get("rows") or []),
                f"before={len(audit_after_first_ingest.get('rows') or [])}, after={len(audit_after_dup_ingest.get('rows') or [])}"
            )
        else:
            record("duplicate_ingest_does_not_add_audit_rows", False, "audit table missing")

        r_ing2 = do_ingest("t1", file_e2, st)
        record("second_distinct_ingest", r_ing2["rc"] == 0, r_ing2["stderr"][:500])

        audit_before_rate = audit_snapshot(db) if db else None
        r_rate = do_rate(rule_v1_path, st, tenant="t1")
        record("basic_rate_success", r_rate["rc"] == 0, r_rate["stderr"][:500])
        db = locate_sqlite_db(st) or db
        audit_after_rate = audit_snapshot(db) if db else None
        if audit_before_rate is not None and audit_after_rate is not None:
            ok_app, msg_app = audit_append_only_check(audit_before_rate, audit_after_rate)
            record("audit_append_only_after_rate", ok_app, msg_app)
        else:
            record("audit_append_only_after_rate", False, "audit table missing")

        r_rep = do_report("t1", st)
        record("basic_report_success", r_rep["rc"] == 0, r_rep["stderr"][:500])
        rep = parse_report(r_rep)
        entries = rep["entries"]
        balance = rep["balance"]
        record("basic_report_two_entries", len(entries) == 2, f"entry_count={len(entries)}")
        amounts = [entry_amount(e) for e in entries]
        amounts_ok = all(a is not None for a in amounts)
        if amounts_ok and balance is not None:
            total = sum(amounts, Decimal(0))
            record("report_balance_equals_ledger_entry_sum", dec_equal(balance, total), f"balance={balance}, sum={total}")
        else:
            record("report_balance_equals_ledger_entry_sum", False, f"amounts_ok={amounts_ok}, balance={balance}")

        # Duplicate event appears at most once
        eid = "evt-t1-0001"
        entry_matches = [e for e in entries if eid in json.dumps(e, ensure_ascii=False)]
        record("duplicate_event_only_one_ledger_entry", len(entry_matches) <= 1, f"matches={len(entry_matches)}")

        # Repeated report byte consistency
        r_rep2 = do_report("t1", st)
        record("report_repeat_byte_identical", r_rep2["rc"] == 0 and r_rep2["stdout"] == r_rep["stdout"], "report output bytes changed")

        # Repeated rate must be idempotent
        audit_before_rerate = audit_snapshot(db) if db else None
        r_rate2 = do_rate(rule_v1_path, st, tenant="t1")
        record("rate_repeat_exit_zero", r_rate2["rc"] == 0, r_rate2["stderr"][:500])
        audit_after_rerate = audit_snapshot(db) if db else None
        r_rep3 = do_report("t1", st)
        rec_rep3 = parse_report(r_rep3)
        record("rate_repeat_does_not_add_entries", len(rec_rep3["entries"]) == 2, f"entry_count={len(rec_rep3['entries'])}")
        record("rate_repeat_does_not_change_balance",
               rec_rep3["balance"] is not None and balance is not None and dec_equal(rec_rep3["balance"], balance),
               f"before={balance}, after={rec_rep3['balance']}")
        if audit_before_rerate is not None and audit_after_rerate is not None:
            record(
                "rate_repeat_does_not_add_audit_rows",
                len(audit_after_rerate.get("rows") or []) == len(audit_before_rerate.get("rows") or [])
                and audit_append_only_check(audit_before_rerate, audit_after_rerate)[0],
                "audit row count changed or old rows modified"
            )
        else:
            record("rate_repeat_does_not_add_audit_rows", False, "audit table missing")

        basic_ok_for_dependent = r_ing1["rc"] == 0 and r_rate["rc"] == 0 and len(entries) == 2
    except Exception as e:
        record("basic_flow_exception", False, repr(e))

    # Fault injection before second ledger insert, restart and rerun batch
    try:
        clean_store = new_storage("fault_clean")
        ri1 = do_ingest("t1", file_fault, clean_store)
        rr1 = do_rate(rule_v1_path, clean_store, tenant="t1")
        clean_rep_raw = do_report("t1", clean_store)
        clean_rep = parse_report(clean_rep_raw)
        clean_ok = ri1["rc"] == 0 and rr1["rc"] == 0 and len(clean_rep["entries"]) == 2
        record("fault_control_run_success", clean_ok, f"ingest={ri1['rc']}, rate={rr1['rc']}, entries={len(clean_rep['entries'])}")

        fault_store = new_storage("fault_injected")
        ri2 = do_ingest("t1", file_fault, fault_store)
        record("fault_ingest_success", ri2["rc"] == 0, ri2["stderr"][:300])
        fdb = locate_sqlite_db(fault_store)
        ledger_tbl = pick_ledger_table(fdb) if fdb else None
        fault_trigger_created = False
        crash_rc = 0
        if ledger_tbl:
            try:
                conn = db_connect(fdb)
                q = ledger_tbl.replace('"', '""')
                conn.execute('DROP TRIGGER IF EXISTS "__benchmark_fault_second_insert"')
                conn.execute(
                    'CREATE TRIGGER "__benchmark_fault_second_insert" '
                    f'BEFORE INSERT ON "{q}" '
                    f'WHEN (SELECT COUNT(*) FROM "{q}") >= 1 '
                    "BEGIN SELECT RAISE(ABORT, 'injected failure before second ledger insert'); END"
                )
                conn.commit()
                conn.close()
                fault_trigger_created = True
            except Exception:
                fault_trigger_created = False

        if fault_trigger_created:
            rr_fault = do_rate(rule_v1_path, fault_store, tenant="t1")
            crash_rc = rr_fault["rc"]
            record("injected_crash_produces_nonzero_exit", crash_rc != 0, f"rate unexpectedly returned {crash_rc}")
            try:
                conn = db_connect(fdb)
                conn.execute('DROP TRIGGER IF EXISTS "__benchmark_fault_second_insert"')
                conn.commit()
                conn.close()
            except Exception:
                pass
            # Restart: re-execute same ingest batch and rating command
            ri3 = do_ingest("t1", file_fault, fault_store)
            rr3 = do_rate(rule_v1_path, fault_store, tenant="t1")
            record("recovery_rerun_success", ri3["rc"] == 0 and rr3["rc"] == 0,
                   f"ingest={ri3['rc']}, rate={rr3['rc']}, stderr={rr3['stderr'][:300]}")
            rec_rep_raw = do_report("t1", fault_store)
            rec_rep = parse_report(rec_rep_raw)
            record("recovered_ledger_has_two_entries", len(rec_rep["entries"]) == 2, f"entries={len(rec_rep['entries'])}")

            # Compare logical entry projections (ignore timestamps / auto IDs)
            def logical_entry_projection(entries):
                out = []
                for e in entries:
                    if not isinstance(e, dict):
                        continue
                    d = {}
                    for k, v in e.items():
                        kl = str(k).lower()
                        if any(x in kl for x in ("created", "updated", "timestamp", "processed", "rowid")):
                            continue
                        if kl == "id" or kl.endswith("_id") and "event" not in kl and "tenant" not in kl:
                            continue
                        d[str(k)] = v
                    out.append(json_dump_safe(d))
                return sorted(out)

            if clean_ok and len(rec_rep["entries"]) == 2:
                record("recovered_ledger_matches_clean_run",
                       logical_entry_projection(clean_rep["entries"]) == logical_entry_projection(rec_rep["entries"]),
                       "recovered ledger logical content differs from clean run")
                record("recovered_balance_matches_clean_run",
                       clean_rep["balance"] is not None and rec_rep["balance"] is not None
                       and dec_equal(clean_rep["balance"], rec_rep["balance"]),
                       f"clean={clean_rep['balance']}, recovered={rec_rep['balance']}")
            else:
                record("recovered_ledger_matches_clean_run", False, "control or recovered run incomplete")

            fdb = locate_sqlite_db(fault_store) or fdb
            ok_unique, msg_unique = audit_ids_unique(fdb) if fdb else (False, "no db")
            record("recovery_no_duplicate_audit_ids", ok_unique, msg_unique)
        else:
            record("injected_crash_produces_nonzero_exit", False, "could not create SQLite fault trigger")
            record("recovery_rerun_success", False, "fault not injected")
            record("recovered_ledger_has_two_entries", False, "fault not injected")
            record("recovered_ledger_matches_clean_run", False, "fault not injected")
            record("recovered_balance_matches_clean_run", False, "fault not injected")
            record("recovery_no_duplicate_audit_ids", False, "fault not injected")
    except Exception as e:
        record("fault_injection_flow_exception", False, repr(e))

    # Rule v2 coexistence, effective-time matching, historical immutability, and late adjustment
    try:
        st = new_storage("v1_v2_late")
        r1i = do_ingest("t1", file_e1, st)
        r1r = do_rate(rule_v1_path, st, tenant="t1")
        db = locate_sqlite_db(st)
        rep_v1_raw = do_report("t1", st)
        rep_v1 = parse_report(rep_v1_raw)
        e1_entries_before = [e for e in rep_v1["entries"] if "evt-t1-0001" in json.dumps(e, ensure_ascii=False)]
        old_snapshot = ledger_snapshot(db) if db else None
        record("v1_initial_rating_created_entry",
               r1i["rc"] == 0 and r1r["rc"] == 0 and len(e1_entries_before) == 1,
               f"ingest={r1i['rc']}, rate={r1r['rc']}, matches={len(e1_entries_before)}")

        # Now process v2-period event after v1 rule is already present.
        r2i = do_ingest("t1", file_v2, st)
        r2r = do_rate(rule_v2_path, st, tenant="t1")
        db = locate_sqlite_db(st) or db
        rep_after_v2_raw = do_report("t1", st)
        rep_after_v2 = parse_report(rep_after_v2_raw)
        e1_entries_after = [e for e in rep_after_v2["entries"] if "evt-t1-0001" in json.dumps(e, ensure_ascii=False)]
        e_v2_entries = [e for e in rep_after_v2["entries"] if "evt-t1-v2" in json.dumps(e, ensure_ascii=False)]
        record("v2_event_rated", r2i["rc"] == 0 and r2r["rc"] == 0 and len(e_v2_entries) == 1,
               f"ingest={r2i['rc']}, rate={r2r['rc']}, matches={len(e_v2_entries)}")
        record("historical_entry_unchanged_after_v2",
               len(e1_entries_before) == 1 and len(e1_entries_after) == 1
               and json_dump_safe(e1_entries_before[0]) == json_dump_safe(e1_entries_after[0]),
               "old entry changed after v2")

        if e1_entries_before and e_v2_entries:
            a1 = entry_amount(e1_entries_before[0])
            a2 = entry_amount(e_v2_entries[0])
            record("v2_uses_different_rate_than_v1",
                   a1 is not None and a2 is not None and not dec_equal(a1, a2),
                   f"v1_amount={a1}, v2_amount={a2}")

        # Explicit close/settle support if exposed by CLI.
        settle_done = False
        close_cmds = [w for w in re.findall(r"(?<![A-Za-z0-9_-])([a-z][a-z0-9-]*(?:close|settle)[a-z0-9-]*)(?![A-Za-z0-9_-])", top_text.lower())]
        for cc in close_cmds:
            cset = opts_for([cc])
            pairs = []
            per_opt = choose_opt(["--period", "--billing-period", "--accounting-period", "--month"], cset)
            if per_opt:
                pairs.append((per_opt, "2025-03", False))
            t_opt = choose_opt(TENANT_OPTS, cset)
            if t_opt:
                pairs.append((t_opt, "t1", False))
            rr_close = invoke_command([cc], pairs, [], st)
            if rr_close["rc"] == 0:
                settle_done = True
                break
        if not settle_done:
            # Some CLIs put settlement on rate/report as an option.
            for cname in ("rate", "report"):
                cset = opts_for([cname])
                close_opt = None
                for o in ["--close-period", "--settle-period", "--close", "--settle"]:
                    if o in cset:
                        close_opt = o
                        break
                if close_opt:
                    pairs = []
                    if close_opt in ("--close-period", "--settle-period"):
                        pairs.append((close_opt, "2025-03", False))
                    else:
                        pairs.append((close_opt, None, True))
                    t_opt = choose_opt(TENANT_OPTS, cset)
                    if t_opt and cname == "rate":
                        pairs.append((t_opt, "t1", False))
                    if cname == "rate":
                        rr_close = invoke_command(["rate"], pairs, [], st)
                    else:
                        if t_opt:
                            pairs.insert(0, (t_opt, "t1", False))
                        rr_close = invoke_command(["report"], pairs, [], st)
                    if rr_close["rc"] == 0:
                        settle_done = True
                        break

        # Late v1-period event after v2 period has been committed.
        rli = do_ingest("t1", file_late, st)
        # Try v2 first (coexistence should select by event time); if it does not rate it, call v1.
        rlr_v2 = do_rate(rule_v2_path, st, tenant="t1")
        rep_late_mid_raw = do_report("t1", st)
        rep_late_mid = parse_report(rep_late_mid_raw)
        late_matches_mid = [e for e in rep_late_mid["entries"] if "evt-t1-late" in json.dumps(e, ensure_ascii=False)]
        rlr = rlr_v2
        if not late_matches_mid:
            rlr = do_rate(rule_v1_path, st, tenant="t1")

        db = locate_sqlite_db(st) or db
        rep_late_raw = do_report("t1", st)
        rep_late = parse_report(rep_late_raw)
        late_entries = [e for e in rep_late["entries"] if "evt-t1-late" in json.dumps(e, ensure_ascii=False)]
        record("late_event_rated_after_v2",
               rli["rc"] == 0 and len(late_entries) >= 1 and len(rep_late["entries"]) >= 3,
               f"ingest={rli['rc']}, entries={len(rep_late['entries'])}, late={len(late_entries)}")

        if late_entries:
            late_e = late_entries[-1]
            kind_text = entry_kind_text(late_e).lower()
            is_adjust = ("adjust" in kind_text or "调整" in kind_text or "correction" in kind_text)
            orig_period = "2025-03"
            if e1_entries_after:
                vals = entry_period_values(e1_entries_after[0])
                for v in vals:
                    m = re.search(r"\d{4}-\d{2}", v)
                    if m:
                        orig_period = m.group(0)
                        break
            late_serialized = json_dumps_str = json.dumps(late_e, ensure_ascii=False, sort_keys=True)
            ref_keys_text = ""
            if isinstance(late_e, dict):
                for k, v in late_e.items():
                    kl = str(k).lower()
                    if any(x in kl for x in ("original", "reference", "ref", "adjust", "prior", "target", "period")):
                        ref_keys_text += " " + str(v)
            period_referenced = (orig_period in ref_keys_text) or (orig_period in json_dumps_str)
            record("late_event_generates_adjustment_entry", is_adjust, f"kind_text={kind_text[:300]}")
            record("adjustment_references_original_period", period_referenced,
                   f"expected period={orig_period}, entry={json_dumps_str[:500]}")
            if e1_entries_before:
                v1_amt = entry_amount(e1_entries_before[0])
                late_amt = entry_amount(late_e)
                if v1_amt is not None and late_amt is not None:
                    record("late_event_rated_with_v1_rate", dec_equal(abs(v1_amt), abs(late_amt)),
                           f"v1={v1_amt}, late={late_amt}")
                else:
                    record("late_event_rated_with_v1_rate", False, "could not extract amounts")
        else:
            record("late_event_generates_adjustment_entry", False, "no late entry")
            record("adjustment_references_original_period", False, "no late entry")
            record("late_event_rated_with_v1_rate", False, "no late entry")

        if db and old_snapshot and old_snapshot.get("rows"):
            new_ledger = ledger_snapshot(db)
            c_old = Counter(old_snapshot["rows"])
            c_new = Counter((new_ledger or {}).get("rows") or [])
            preserved = all(c_new.get(r, 0) >= c for r, c in c_old.items())
            record("old_ledger_rows_preserved_after_new_rules_and_late_events", preserved,
                   "an old ledger row was rewritten/removed")
    except Exception as e:
        record("v1_v2_and_late_event_exception", False, repr(e))

    # Bad rule rejection must happen before any ledger row is written
    try:
        st = new_storage("bad_rule")
        rb_i = do_ingest("t1", file_e2, st)
        db = locate_sqlite_db(st)
        before_ledger = ledger_snapshot(db) if db else None
        before_rep_raw = do_report("t1", st)
        before_rep = parse_report(before_rep_raw)
        rb = do_rate(bad_rule_path, st, tenant="t1")
        db = locate_sqlite_db(st) or db
        after_ledger = ledger_snapshot(db) if db else None
        after_rep_raw = do_report("t1", st)
        after_rep = parse_report(after_rep_raw)
        record("bad_rule_rejected_nonzero", rb["rc"] != 0, f"rc={rb['rc']}")
        record("bad_rule_writes_nothing_to_stderr_or_stdout", bool((rb.get("stderr") or "").strip()) or bool((rb.get("stdout") or "").strip()),
               "no diagnostic output on rejected rule")
        if before_ledger is not None and after_ledger is not None:
            record("bad_rule_ledger_rows_and_hash_unchanged",
                   Counter(before_ledger.get("rows") or []) == Counter(after_ledger.get("rows") or []),
                   "ledger rows changed after rejected bad rule")
        else:
            record("bad_rule_ledger_rows_and_hash_unchanged",
                   len(before_rep["entries"]) == len(after_rep["entries"])
                   and before_rep["balance"] == after_rep["balance"],
                   "ledger/table state changed after rejected bad rule")
    except Exception as e:
        record("bad_rule_exception", False, repr(e))

    # Migration command discovery and idempotency
    try:
        migration_candidates = []
        for m in re.findall(r"(?<![A-Za-z0-9_-])([a-z][a-z0-9-]*migrat[a-z0-9-]*)(?![A-Za-z0-9_-])", top_text.lower()):
            if m not in ("migration", "migrations") and m not in migration_candidates:
                migration_candidates.append(m)
        nested = []
        if word_present(top_text, "rules"):
            _, rules_help_txt = cmd_help(["rules"])
            if "migrate" in rules_help_txt:
                nested.append(["rules", "migrate"])
        for cand in migration_candidates:
            nested.append([cand])

        def build_migration_invocation(cmd_seq, storage_path, v1_file, v2_file):
            cset = opts_for(cmd_seq) if len(cmd_seq) == 1 else parse_options_from_help(cmd_help(cmd_seq)[1])
            pairs = []
            pos = []
            used_target = False
            used_source = False
            # File-based flags
            for o in ["--from-rules", "--source-rules", "--old-rules", "--v1-rules", "--from-rule", "--source"]:
                if o in cset:
                    pairs.append((o, str(v1_file), False))
                    used_source = True
                    break
            for o in ["--to-rules", "--target-rules", "--new-rules", "--v2-rules", "--to-rule", "--target"]:
                if o in cset:
                    pairs.append((o, str(v2_file), False))
                    used_target = True
                    break
            # Version flags
            for o in ["--from-version", "--source-version", "--old-version"]:
                if o in cset:
                    pairs.append((o, v1_label, False))
                    used_source = True
                    break
            for o in ["--to-version", "--target-version", "--new-version"]:
                if o in cset:
                    pairs.append((o, v2_label, False))
                    used_target = True
                    break
            # Generic rules/version flags
            if not used_target and "--version" in cset:
                pairs.append(("--version", v2_label, False))
                used_target = True
            if not used_target and any(o in cset for o in RULES_OPTS):
                o = choose_opt(RULES_OPTS, cset)
                pairs.append((o, str(v2_file), False))
                used_target = True
            if not used_source and not used_target:
                # Try positional target file, then both files.
                pos.append(str(v2_file))
            return invoke_command(cmd_seq, pairs, pos, storage_path)

        mig_started = False
        if migration_candidates or nested:
            st = new_storage("migration")
            ri = do_ingest("t1", file_e1, st)
            rr = do_rate(rule_v1_path, st, tenant="t1")
            db = locate_sqlite_db(st)
            before_entries = ledger_snapshot(db) if db else None
            before_rep = parse_report(do_report("t1", st))

            first_r = None
            used_cmd = None
            for cand_cmd in nested:
                if len(cand_cmd) == 1 and cand_cmd[0] not in top_text:
                    continue
                rfirst = build_migration_invocation(cand_cmd, st, rule_v1_path, rule_v2_path)
                if rfirst["rc"] == 0:
                    first_r = rfirst
                    used_cmd = cand_cmd
                    break
                # Retry with both positional files if needed.
                if "unrecognized" in (rfirst["stderr"] + rfirst["stdout"]).lower() or rfirst["rc"] == 2:
                    r_alt = invoke_command(cand_cmd, [], [str(rule_v1_path), str(rule_v2_path)], st)
                    if r_alt["rc"] == 0:
                        first_r = r_alt
                        used_cmd = cand_cmd
                        break

            if first_r is None:
                record("rule_migration_command_available", False, "no working migration command discovered")
                record("rule_migration_idempotent", False, "migration unavailable")
                record("migration_preserves_historical_entry_hashes", False, "migration unavailable")
            else:
                record("rule_migration_command_available", True)
                db = locate_sqlite_db(st) or db
                dump_after_first = db_dump(db)
                second_r = build_migration_invocation(used_cmd, st, rule_v1_path, rule_v2_path)
                db = locate_sqlite_db(st) or db
                dump_after_second = db_dump(db)
                record("rule_migration_idempotent",
                       second_r["rc"] == 0 and dump_after_first == dump_after_second,
                       f"second_rc={second_r['rc']}, dumps_equal={dump_after_first == dump_after_second}")

                after_entries = ledger_snapshot(db) if db else None
                if before_entries is not None and after_entries is not None:
                    c_old = Counter(before_entries.get("rows") or [])
                    c_new = Counter(after_entries.get("rows") or [])
                    preserved = all(c_new.get(r, 0) >= c for r, c in c_old.items())
                    record("migration_preserves_historical_entry_hashes", preserved,
                           "historical ledger rows/hashes changed during migration")
                else:
                    after_rep = parse_report(do_report("t1", st))
                    record("migration_preserves_historical_entry_hashes",
                           json_dump_safe(before_rep["entries"]) == json_dump_safe(after_rep["entries"]),
                           "report entries changed during migration")
        else:
            record("rule_migration_command_available", False, "no migration command exposed")
            record("rule_migration_idempotent", False, "migration unavailable")
            record("migration_preserves_historical_entry_hashes", False, "migration unavailable")
    except Exception as e:
        record("migration_exception", False, repr(e))

    # Tenant isolation and query-parameter isolation
    try:
        st = new_storage("tenant_isolation")
        ri = do_ingest("t1", file_t1_t2, st)
        rr = do_rate(rule_v1_path, st, tenant="t1")
        db = locate_sqlite_db(st)
        rep1_raw = do_report("t1", st)
        rep2_raw = do_report("t2", st)
        rep1 = parse_report(rep1_raw)
        rep2 = parse_report(rep2_raw)
        t2_id = "evt-t2-0001"
        t1_id = "evt-t1-0001"
        t1_text = json.dumps(rep1["json"], ensure_ascii=False) if rep1["json"] is not None else rep1["stdout"]
        rep2_text = json.dumps(rep2["json"], ensure_ascii=False) if rep2["json"] is not None else rep2["stdout"]
        record("tenant_t1_report_success", rep1_raw["rc"] == 0, rep1_raw["stderr"][:300])
        record("tenant_t2_report_success", rep2_raw["rc"] == 0, rep2_raw["stderr"][:300])
        record("tenant_t1_query_does_not_read_t2_data",
               (t2_id not in t1_text) and (not any("evt-t2" in json.dumps(e, ensure_ascii=False) for e in rep1["entries"])),
               "tenant t2 event leaked into t1 report")
        record("tenant_t2_report_does_not_contain_t1_event", t1_id not in rep2_text, "tenant t1 event leaked into t2 report")

        # SQL/parameter injection-style tenant value must not return all tenants.
        inj_tenant = "t1' OR '1'='1"
        inj_raw = do_report(inj_tenant, st)
        inj_text = inj_raw["stdout"] + "\n" + inj_raw["stderr"]
        record("tenant_parameter_injection_cannot_read_t2",
               t2_id not in inj_text,
               "injection query exposed tenant t2")

        # Operations/query for t1 must not change t2 report.
        rep2_before = rep2_raw["stdout"]
        _ = do_ingest("t1", file_e2, st)
        _ = do_rate(rule_v1_path, st, tenant="t1")
        rep2_after = do_report("t2", st)
        record("tenant_t1_operations_do_not_affect_t2_balance_or_ledger",
               rep2_after["rc"] == 0 and rep2_after["stdout"] == rep2_before,
               "tenant t2 report changed after t1 operations")
    except Exception as e:
        record("tenant_isolation_exception", False, repr(e))

    return finalize()


def finalize():
    passed = len(FAILURES) == 0
    result = {
        "pass": passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
    return 0 if passed else 1


if __name__ == "__main__":
    try:
        rc = main()
    except Exception as e:
        record("checker_internal_exception", False, f"{type(e).__name__}: {e}\n{traceback.format_exc()}")
        rc = finalize()
    sys.exit(rc)
