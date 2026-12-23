import json
import math
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

CHECKS = []
FAILURES = []
WORKSPACE = None
TMP_ROOT = None
SCENARIO_MODE = None
SCENARIO_SAMPLE = None
V1_FORMAT = None


def record(name, ok, detail=""):
    ok = bool(ok)
    CHECKS.append({"name": name, "pass": ok})
    if not ok:
        FAILURES.append(name + (": " + detail if detail else ""))


def norm(s):
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


def json_safe(obj):
    try:
        return json.loads(json.dumps(obj))
    except Exception:
        return str(obj)


def run_cli(args, timeout=240, stdin_text=None, cwd=None, kill_after=None):
    env = os.environ.copy()
    old_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(WORKSPACE) + (os.pathsep + old_pp if old_pp else "")
    cmd = [sys.executable, "-m", "edgebuf"] + [str(a) for a in args]
    if kill_after is None:
        try:
            cp = subprocess.run(
                cmd,
                cwd=str(cwd or WORKSPACE),
                env=env,
                input=stdin_text,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout,
            )
            return cp.returncode, cp.stdout or "", cp.stderr or ""
        except subprocess.TimeoutExpired as e:
            return 124, (e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")), \
                   "TIMEOUT " + (e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or ""))
        except Exception as e:
            return 125, "", repr(e)
    else:
        try:
            p = subprocess.Popen(
                cmd,
                cwd=str(cwd or WORKSPACE),
                env=env,
                stdin=subprocess.PIPE if stdin_text is not None else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
            )
            if stdin_text is not None:
                try:
                    p.stdin.write(stdin_text)
                    p.stdin.close()
                except Exception:
                    pass
            time.sleep(kill_after)
            killed = False
            if p.poll() is None:
                try:
                    p.kill()
                    killed = True
                except Exception:
                    pass
            out, err = p.communicate(timeout=20)
            return (p.returncode if p.returncode is not None else -9), out or "", (err or "") + (" [KILLED]" if killed else "")
        except Exception as e:
            return 125, "", repr(e)


def safe_json_loads(text):
    if text is None:
        return None
    text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        pass
    starts = [i for i, c in enumerate(text) if c in "{["]
    for i in starts[:20]:
        for j in range(len(text), i, -1):
            if text[j - 1] not in "}]":
                continue
            try:
                return json.loads(text[i:j])
            except Exception:
                continue
    return None


def read_json_file(path, max_bytes=10 * 1024 * 1024):
    try:
        if path.stat().st_size > max_bytes:
            return None
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None


def walk_files(root, max_depth=8):
    root = Path(root)
    base_len = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root):
        p = Path(dirpath)
        try:
            depth = len(p.parts) - base_len
        except Exception:
            depth = 0
        if depth >= max_depth:
            dirnames[:] = []
        dirnames[:] = [d for d in dirnames if d not in {".git", "__pycache__", ".mypy_cache", ".pytest_cache"}]
        for fn in filenames:
            yield p / fn


def find_file_by_name(root, filename):
    direct = Path(root) / filename
    if direct.is_file():
        return direct
    for f in walk_files(root, max_depth=5):
        if f.name == filename:
            return f
    return None


def deep_pairs(obj, suffix=""):
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            nk = norm(k)
            out.append((nk, v, suffix + "/" + str(k)))
            out.extend(deep_pairs(v, suffix + "/" + str(k)))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out.extend(deep_pairs(v, suffix + f"[{i}]"))
    return out


def deep_get_alias(obj, aliases, default=None):
    wanted = {norm(a) for a in aliases}
    pairs = deep_pairs(obj)
    for k, v, _ in pairs:
        if k in wanted:
            return v
    return default


def deep_find_numeric(obj, aliases, default=None):
    v = deep_get_alias(obj, aliases, None)
    if isinstance(v, bool):
        return default
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, str):
        try:
            return float(v)
        except Exception:
            return default
    return default


def deep_find_numeric_fuzzy(obj, include_all=(), include_any=(), exclude=()):
    vals = []
    for k, v, _ in deep_pairs(obj):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        if include_all and not all(x in k for x in include_all):
            continue
        if include_any and not any(x in k for x in include_any):
            continue
        if any(x in k for x in exclude):
            continue
        vals.append(float(v))
    return vals


def as_int_count(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and math.isfinite(v):
        return int(v)
    if isinstance(v, list):
        return len(v)
    return None


def as_number(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)) and math.isfinite(float(v)):
        return float(v)
    return None


def collect_json_objects(root, exclude_names=("summary.json",), max_files=400):
    objects = []
    count = 0
    for f in walk_files(root, max_depth=7):
        if count >= max_files:
            break
        lname = f.name.lower()
        if lname in {x.lower() for x in exclude_names}:
            continue
        if f.name == "check.py":
            continue
        suffix = f.suffix.lower()
        try:
            if suffix in {".json", ".jsonl", ".ndjson"} or lname.endswith(".metrics"):
                if f.stat().st_size > 8 * 1024 * 1024:
                    continue
                text = f.read_text(encoding="utf-8", errors="replace")
                count += 1
                if suffix == ".json":
                    obj = safe_json_loads(text)
                    if obj is not None:
                        objects.append({"source": str(f), "obj": obj})
                else:
                    for line in text.splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        obj = safe_json_loads(line)
                        if obj is not None:
                            objects.append({"source": str(f), "obj": obj})
            elif suffix in {".sqlite", ".db"} or "sqlite" in lname:
                if f.stat().st_size > 16 * 1024 * 1024:
                    continue
                count += 1
                try:
                    con = sqlite3.connect("file:" + str(f) + "?mode=ro", uri=True)
                    cur = con.cursor()
                    tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                    for t in tables:
                        try:
                            cur.execute(f'SELECT * FROM "{t}" LIMIT 20000')
                            cols = [d[0] for d in cur.description] if cur.description else []
                            for row in cur.fetchall():
                                objects.append({"source": str(f) + ":" + t, "obj": dict(zip(cols, row))})
                        except Exception:
                            pass
                    con.close()
                except Exception:
                    pass
        except Exception:
            continue
    return objects


def flatten_record_dicts(obj, out):
    if isinstance(obj, dict):
        keys = {norm(k) for k in obj.keys()}
        id_like = None
        for cand in ("eventid", "id", "event", "messageid", "msgid"):
            if cand in keys:
                for k, v in obj.items():
                    if norm(k) == cand and isinstance(v, (str, int, float)):
                        id_like = str(v)
                        break
            if id_like is not None:
                break
        has_value = any(norm(k) in {"value", "val", "reading", "temperature", "measurement"} for k in obj.keys())
        has_agg = all(any(norm(k) == x for k in obj.keys()) for x in ("count",)) and \
                  any(any(norm(k) == x for k in obj.keys()) for x in ("sum", "total"))
        if (id_like is not None and has_value) or has_agg:
            out.append(obj)
        for v in obj.values():
            if isinstance(v, (dict, list)):
                flatten_record_dicts(v, out)
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, (dict, list)):
                flatten_record_dicts(v, out)


def find_receiver_objects(workdir):
    root = Path(workdir)
    receiver_roots = []
    for d in [root] + [p for p in root.rglob("*") if p.is_dir()]:
        n = d.name.lower()
        if any(x in n for x in ("receiver", "receiv", "sink", "delivered", "ackstore")):
            receiver_roots.append(d)
    roots = receiver_roots[:3] if receiver_roots else [root]
    objects = []
    for r in roots:
        for item in collect_json_objects(r, exclude_names=("summary.json",), max_files=200):
            objects.append(item)
    recs = []
    for item in objects:
        flatten_record_dicts(item["obj"], recs)
    return recs, objects


def receiver_semantics(workdir):
    recs, objs = find_receiver_objects(workdir)
    alarm_ids = set()
    seen_events = set()
    seen_batches = set()
    total_count = 0.0
    total_sum = 0.0
    mins = []
    maxs = []
    last_candidates = []
    routine_count = 0
    alarm_records = 0

    for r in recs:
        low = json.dumps(r, default=str).lower()
        is_alarm = any(x in low for x in ("alarm", "priorityhigh", "\"priority\": 1", "\"priority\":1", "critical"))
        # Aggregate records.
        c = None
        for k, v in r.items():
            if norm(k) in {"count", "samplecount", "samples"}:
                c = as_number(v)
                break
        s = None
        for k, v in r.items():
            if norm(k) in {"sum", "total", "valuesum"}:
                s = as_number(v)
                break
        if c is not None and s is not None:
            batch = None
            for k in ("batch_id", "batchid", "window_id", "event_id", "id"):
                for kk, vv in r.items():
                    if norm(kk) == norm(k) and isinstance(vv, (str, int)):
                        batch = str(vv)
                        break
                if batch:
                    break
            window_key = None
            for k, v in r.items():
                if any(x in norm(k) for x in ("start", "windowstart", "end", "windowend", "time")):
                    window_key = (norm(k), str(v))
                    break
            dedup = batch or (window_key[1] if window_key else None)
            if dedup and dedup in seen_batches:
                continue
            if dedup:
                seen_batches.add(dedup)
            if is_alarm:
                alarm_records += int(c)
            else:
                total_count += c
                total_sum += s
                routine_count += int(c)
                for k, v in r.items():
                    nk = norm(k)
                    num = as_number(v)
                    if num is None:
                        continue
                    if nk in {"min", "minimum", "minvalue"}:
                        mins.append(num)
                    elif nk in {"max", "maximum", "maxvalue"}:
                        maxs.append(num)
                    elif nk in {"last", "lastvalue", "final", "latest"}:
                        ts = 0.0
                        for tk, tv in r.items():
                            if any(x in norm(tk) for x in ("time", "ts", "end", "second")):
                                z = as_number(tv)
                                if z is not None:
                                    ts = max(ts, z)
                        last_candidates.append((ts, num))
            continue

        # Raw event records.
        eid = None
        for k, v in r.items():
            if norm(k) in {"eventid", "id", "messageid", "msgid"} and isinstance(v, (str, int, float)):
                eid = str(v)
                break
        if eid is not None:
            if eid in seen_events:
                continue
            seen_events.add(eid)
        val = None
        for k, v in r.items():
            if norm(k) in {"value", "val", "reading", "temperature", "measurement"}:
                val = as_number(v)
                break
        if is_alarm:
            alarm_records += 1
            if eid is not None:
                alarm_ids.add(eid)
        if val is not None:
            total_count += 1
            total_sum += val
            routine_count += 1
            mins.append(val)
            maxs.append(val)
            ts = 0.0
            for k, v in r.items():
                if any(x in norm(k) for x in ("time", "ts", "second")) and as_number(v) is not None:
                    ts = max(ts, float(as_number(v)))
            last_candidates.append((ts, val))

    last_val = None
    if last_candidates:
        last_candidates.sort(key=lambda x: x[0])
        last_val = last_candidates[-1][1]

    return {
        "records": recs,
        "objects": objs,
        "alarm_ids": alarm_ids,
        "alarm_records": alarm_records,
        "count": total_count,
        "sum": total_sum,
        "min": min(mins) if mins else None,
        "max": max(maxs) if maxs else None,
        "last": last_val,
        "routine_count": routine_count,
    }


def compare_stats(a, b, tol=1e-6):
    if a["count"] != b["count"]:
        return False, f"count {a['count']} != {b['count']}"
    if abs(a["sum"] - b["sum"]) > tol * max(1.0, abs(a["sum"]), abs(b["sum"])):
        return False, f"sum {a['sum']} != {b['sum']}"
    for k in ("min", "max", "last"):
        av, bv = a[k], b[k]
        if av is None or bv is None:
            if av != bv:
                return False, f"{k} {av} != {bv}"
        elif abs(av - bv) > tol * max(1.0, abs(av), abs(bv)):
            return False, f"{k} {av} != {bv}"
    return True, ""


def make_alarm(proto, idx, t, value):
    eid = f"alarm-{idx:03d}"
    if isinstance(proto, dict):
        d = json.loads(json.dumps(proto))
        # event id field
        found = False
        for k in list(d.keys()):
            if norm(k) in {"eventid", "id", "messageid"}:
                d[k] = eid
                found = True
                break
        if not found:
            d["event_id"] = eid
        found = False
        for k in list(d.keys()):
            if norm(k) in {"times", "time", "ats", "at", "timestamp", "eventtime", "ts", "second"}:
                d[k] = t
                found = True
                break
        if not found:
            d["time_s"] = t
        found = False
        for k in list(d.keys()):
            if norm(k) in {"value", "val", "reading", "temperature"}:
                d[k] = value
                found = True
                break
        if not found:
            d["value"] = value
        for k in list(d.keys()):
            nk = norm(k)
            if nk in {"type", "kind", "eventtype", "category"}:
                d[k] = "alarm"
            elif nk in {"priority", "prio", "level"}:
                d[k] = "high"
        return d
    return {"event_id": eid, "type": "alarm", "priority": "high", "time_s": t, "value": value}


def make_outage(proto, start, dur):
    if isinstance(proto, dict):
        d = json.loads(json.dumps(proto))
        has_start = has_dur = has_end = False
        for k in list(d.keys()):
            nk = norm(k)
            if nk in {"starts", "start", "ats", "at", "times", "time", "ts"}:
                d[k] = start
                has_start = True
            elif nk in {"durations", "duration", "seconds", "lengths", "length"}:
                d[k] = dur
                has_dur = True
            elif nk in {"ends", "end", "until", "tos"}:
                d[k] = start + dur
                has_end = True
        if not has_start:
            d["start_s"] = start
        if not has_dur and not has_end:
            d["duration_s"] = dur
        return d
    return {"start_s": start, "duration_s": dur}


def make_battery(proto, t, pct):
    if isinstance(proto, dict):
        d = json.loads(json.dumps(proto))
        has_t = has_p = False
        for k in list(d.keys()):
            nk = norm(k)
            if nk in {"times", "time", "ats", "at", "ts", "seconds", "second"}:
                d[k] = t
                has_t = True
            elif nk in {"percent", "percentage", "level", "battery", "value", "pct"}:
                d[k] = pct
                has_p = True
        if not has_t:
            d["time_s"] = t
        if not has_p:
            d["percent"] = pct
        return d
    return {"time_s": t, "percent": pct}


def find_first_list_key(obj, aliases):
    wanted = {norm(x) for x in aliases}
    if isinstance(obj, dict):
        for k, v in obj.items():
            if norm(k) in wanted and isinstance(v, list):
                return obj, k, v
        for v in obj.values():
            r = find_first_list_key(v, aliases)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_first_list_key(v, aliases)
            if r:
                return r
    return None


def find_first_dict_key(obj, aliases):
    wanted = {norm(x) for x in aliases}
    if isinstance(obj, dict):
        for k, v in obj.items():
            if norm(k) in wanted and isinstance(v, dict):
                return obj, k, v
        for v in obj.values():
            r = find_first_dict_key(v, aliases)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_first_dict_key(v, aliases)
            if r:
                return r
    return None


def set_numeric_alias(obj, aliases, value):
    wanted = {norm(x) for x in aliases}
    changed = False
    if isinstance(obj, dict):
        for k in list(obj.keys()):
            if norm(k) in wanted and isinstance(obj[k], (int, float)) and not isinstance(obj[k], bool):
                obj[k] = value
                changed = True
            else:
                changed = set_numeric_alias(obj[k], aliases, value) or changed
    elif isinstance(obj, list):
        for v in obj:
            changed = set_numeric_alias(v, aliases, value) or changed
    return changed


def build_from_template(spec, name):
    tpl = json.loads(json.dumps(SCENARIO_SAMPLE))
    set_numeric_alias(tpl, ["names", "scenarioname", "id"], name)  # only numeric won't touch
    set_numeric_alias(tpl, ["durations", "duration", "seconds", "durationseconds"], spec["duration"])
    set_numeric_alias(tpl, ["sensorcount", "sensors", "numsensors"], spec.get("sensors", 10))
    # rate/interval
    set_numeric_alias(tpl, ["sampleratehz", "samplerate", "ratehz"], 1.0)
    set_numeric_alias(tpl, ["sampleintervals", "sampleinterval", "intervals", "interval", "intervals"], spec.get("interval", 1.0))

    out_specs = spec.get("outages", [])
    found = find_first_list_key(tpl, ["outages", "networkoutages", "disconnects", "offlinewindows", "networkfaults"])
    proto_o = found[2][0] if found and found[2] else None
    olist = [make_outage(proto_o, s, d) for s, d in out_specs]
    if found:
        found[0][found[1]] = olist
    elif olist:
        tpl["outages"] = olist

    al_specs = spec.get("alarms", [])
    found = find_first_list_key(tpl, ["alarms", "alarmevents", "events"])
    proto_a = found[2][0] if found and found[2] else None
    alist = [make_alarm(proto_a, i + 1, t, v) for i, (t, v) in enumerate(al_specs)]
    if found:
        found[0][found[1]] = alist
    elif alist:
        tpl["alarms"] = alist

    bat = spec.get("battery", [])
    found = find_first_list_key(tpl, ["battery", "batterycurve", "batteryprofile", "powercurve"])
    proto_b = found[2][0] if found and found[2] else None
    blist = [make_battery(proto_b, t, p) for t, p in bat]
    if found:
        found[0][found[1]] = blist
    elif blist:
        tpl["battery_curve"] = blist

    limits = spec.get("limits")
    if limits:
        mem, disk, retention = limits
        fdict = find_first_dict_key(tpl, ["limits", "resources", "resource", "quota", "quotas"])
        target = fdict[2] if fdict else tpl
        set_numeric_alias(target, ["maxmemorybytes", "memorybytes", "memorylimitbytes", "memorylimit"], mem)
        set_numeric_alias(target, ["maxdiskbytes", "diskbytes", "disklimitbytes", "disklimit", "quotabytes"], disk)
        set_numeric_alias(target, ["retentionbytes", "retentionbudgetbytes", "maxretentionbytes"], retention)

    faults = spec.get("faults")
    if faults:
        found = find_first_list_key(tpl, ["faults", "faultinjections", "injections", "killpoints"])
        if found:
            found[0][found[1]] = json.loads(json.dumps(faults))
        else:
            tpl["faults"] = json.loads(json.dumps(faults))
    return tpl


def build_scenario_variant(spec, name, idx):
    dur = spec["duration"]
    sensors = spec.get("sensors", 10)
    interval = spec.get("interval", 1.0)
    outages = spec.get("outages", [])
    alarms = spec.get("alarms", [])
    battery = spec.get("battery", [])
    limits = spec.get("limits")
    faults = spec.get("faults", [])

    if idx == 0:
        d = {
            "name": name,
            "seed": 12345,
            "duration_s": dur,
            "sensors": sensors,
            "sample_interval_s": interval,
        }
        if outages:
            d["outages"] = [{"start_s": s, "duration_s": x} for s, x in outages]
        if alarms:
            d["alarms"] = [{"event_id": f"alarm-{i+1:03d}", "type": "alarm", "priority": "high",
                            "time_s": t, "value": v} for i, (t, v) in enumerate(alarms)]
        if battery:
            d["battery_curve"] = [{"time_s": t, "percent": p} for t, p in battery]
        if limits:
            d["limits"] = {"max_memory_bytes": limits[0], "max_disk_bytes": limits[1],
                           "retention_bytes": limits[2]}
        if faults:
            d["faults"] = json.loads(json.dumps(faults))
        return d

    if idx == 1:
        d = {
            "scenario": name,
            "seed": 12345,
            "duration_seconds": dur,
            "sensor_count": sensors,
            "sample_rate_hz": 1.0 / interval,
        }
        if outages:
            d["network"] = {"outages": [{"start": s, "end": s + x} for s, x in outages]}
        if alarms:
            d["alarms"] = [{"id": f"alarm-{i+1:03d}", "kind": "alarm", "priority": "high",
                            "at_s": t, "value": v} for i, (t, v) in enumerate(alarms)]
        if battery:
            d["battery_profile"] = [{"at_s": t, "level": p} for t, p in battery]
        if limits:
            d["quota"] = {"memory_bytes": limits[0], "disk_bytes": limits[1],
                          "retention_bytes": limits[2]}
        if faults:
            d["faults"] = json.loads(json.dumps(faults))
        return d

    if idx == 2:
        d = {
            "scenario_name": name,
            "duration": dur,
            "sampling": {"sensors": sensors, "interval_s": interval},
        }
        if outages:
            d["network"] = {"outage_windows": [{"t": s, "seconds": x} for s, x in outages]}
        if alarms:
            d["alarm_events"] = [{"event_id": f"alarm-{i+1:03d}", "timestamp": t,
                                  "sensor_id": "s0", "value": v, "priority": "critical"} for i, (t, v) in enumerate(alarms)]
        if battery:
            d["battery"] = [{"t": t, "percent": p} for t, p in battery]
        if limits:
            d["resources"] = {"memory_limit": limits[0], "disk_limit": limits[1],
                              "retention_budget": limits[2]}
        if faults:
            d["faults"] = json.loads(json.dumps(faults))
        return d

    d = {
        "name": name,
        "duration": dur,
        "sensors": sensors,
        "interval": interval,
        "seed": 12345,
    }
    if outages:
        d["outage_windows"] = [{"start": s, "duration": x} for s, x in outages]
    if alarms:
        d["alarms"] = [{"event_id": f"alarm-{i+1:03d}", "event_time": t, "type": "alarm",
                        "value": v} for i, (t, v) in enumerate(alarms)]
    if battery:
        d["power_curve"] = [{"time": t, "battery": p} for t, p in battery]
    if limits:
        d["resource_limits"] = {"memory": limits[0], "disk": limits[1], "retention": limits[2]}
    if faults:
        d["fault_injections"] = json.loads(json.dumps(faults))
    return d


def find_scenario_sample():
    candidates = []
    for f in walk_files(WORKSPACE, max_depth=6):
        if f.suffix.lower() != ".json" or f.stat().st_size > 512 * 1024:
            continue
        obj = read_json_file(f)
        if not isinstance(obj, dict):
            continue
        keys = {norm(k) for k in obj.keys()}
        score = 0
        if any("duration" in k or k in {"seconds", "simulationtime"} for k in keys):
            score += 2
        if any("sensor" in k or "sampling" in k or "samplerate" in k for k in keys):
            score += 2
        if any("outage" in k or "fault" in k or "alarm" in k or "battery" in k for k in keys):
            score += 2
        if "scenario" in f.name.lower() or "example" in str(f).lower():
            score += 1
        if score >= 3:
            candidates.append((score, f, obj))
    if not candidates:
        return None
    candidates.sort(key=lambda x: (-x[0], str(x[1])))
    return candidates[0][2]


def run_scenario(spec, label):
    global SCENARIO_MODE
    name = label.replace(" ", "_")
    modes = []
    if SCENARIO_SAMPLE is not None:
        modes.append(("template", 0))
    for i in range(4):
        modes.append(("variant", i))
    if SCENARIO_MODE is not None:
        modes = [SCENARIO_MODE] + [m for m in modes if m != SCENARIO_MODE]

    last = None
    for kind, idx in modes[:5]:
        wd = Path(tempfile.mkdtemp(prefix=name + "_", dir=str(TMP_ROOT)))
        try:
            if kind == "template":
                scenario = build_from_template(spec, name)
            else:
                scenario = build_scenario_variant(spec, name, idx)
            sf = wd / "scenario.json"
            sf.write_text(json.dumps(scenario, ensure_ascii=False, indent=2), encoding="utf-8")
            rc, out, err = run_cli(["replay", "--scenario", str(sf), "--workdir", str(wd)], timeout=300)
            summary_path = find_file_by_name(wd, "summary.json")
            summary = read_json_file(summary_path) if summary_path else None
            if rc == 0 and isinstance(summary, dict):
                SCENARIO_MODE = (kind, idx)
                return True, wd, summary, (rc, out, err)
            last = (rc, out, err, summary, wd)
        except Exception as e:
            last = (125, "", repr(e), None, wd)
    if last:
        return False, last[4], last[3], (last[0], last[1], last[2])
    return False, None, None, (125, "", "no scenario mode")


def find_data_dirs(workdir):
    root = Path(workdir)
    candidates = []
    names = {"data", "agent", "node", "storage", "store", "state", "queue", "db", "edgebuf", "agentdata"}
    for p in [root] + [x for x in root.rglob("*") if x.is_dir()]:
        n = p.name.lower()
        if "receiver" in n or "receiv" in n or "sink" in n:
            continue
        if p == root or n in names or any(x in n for x in ("agentdata", "storedata", "datadir")):
            candidates.append(p)
    # Prefer directories containing manifest or segment files.
    scored = []
    for p in candidates:
        try:
            files = list(walk_files(p, max_depth=2))
        except Exception:
            files = []
        score = 0
        for f in files[:200]:
            n = f.name.lower()
            if "manifest" in n:
                score += 5
            if "segment" in n or f.suffix.lower() in {".seg", ".wal", ".log", ".dat"}:
                score += 2
        if p != root:
            score += 1
        scored.append((score, len(str(p)), p))
    scored.sort(key=lambda x: (-x[0], x[1]))
    seen = set()
    out = []
    for _, _, p in scored:
        rp = str(Path(p).resolve())
        if rp not in seen:
            seen.add(rp)
            out.append(Path(p))
    return out[:10]


def verify_success_dir(workdir):
    dirs = find_data_dirs(workdir)
    if not dirs:
        dirs = [Path(workdir)]
    for d in dirs:
        rc, out, err = run_cli(["verify", "--data", str(d)], timeout=120)
        if rc == 0:
            return d, (rc, out, err)
    return None, None


def find_segment_file(root):
    root = Path(root)
    best = None
    for f in walk_files(root, max_depth=5):
        if f.stat().st_size <= 0:
            continue
        n = f.name.lower()
        if any(x in n for x in ("segment", "manifest")) or f.suffix.lower() in {".seg", ".wal", ".dat", ".journal"}:
            if "receiver" in str(f).lower():
                continue
            if best is None or f.stat().st_size < best.stat().st_size:
                pass
            return f
    return best


def required_summary_check(summary):
    required = [
        "delivered_alarm_ids", "alarm_duplicates_after_receiver", "routine_aggregate_error",
        "upload_bytes", "baseline_upload_bytes", "mode_transitions",
        "queue_peak_memory_bytes", "disk_peak_bytes", "dropped_routine_count"
    ]
    missing = [k for k in required if k not in summary]
    return len(missing) == 0, "missing " + ",".join(missing)


def delivered_count(summary):
    v = summary.get("delivered_alarm_ids")
    if isinstance(v, list):
        return len(v), len(set(map(str, v)))
    n = as_int_count(v)
    return (n if n is not None else -1), (n if n is not None else -1)


def summary_alarm_dups(summary):
    v = summary.get("alarm_duplicates_after_receiver")
    n = as_number(v)
    if n is not None:
        return n
    if isinstance(v, list):
        return float(len(v))
    return None


def summary_core_equal(a, b):
    fields = [
        "alarm_duplicates_after_receiver", "routine_aggregate_error",
        "upload_bytes", "baseline_upload_bytes", "queue_peak_memory_bytes",
        "disk_peak_bytes", "dropped_routine_count"
    ]
    for k in fields:
        if a.get(k) != b.get(k):
            return False, f"{k}: {a.get(k)} != {b.get(k)}"
    ma = as_int_count(a.get("mode_transitions"))
    mb = as_int_count(b.get("mode_transitions"))
    if ma != mb:
        return False, f"mode_transitions {ma} != {mb}"
    da = sorted(map(str, a.get("delivered_alarm_ids", []))) if isinstance(a.get("delivered_alarm_ids"), list) else a.get("delivered_alarm_ids")
    db = sorted(map(str, b.get("delivered_alarm_ids", []))) if isinstance(b.get("delivered_alarm_ids"), list) else b.get("delivered_alarm_ids")
    if da != db:
        return False, "delivered_alarm_ids differ"
    return True, ""


def collect_all_objects(root):
    return collect_json_objects(root, exclude_names=(), max_files=400)


def find_dropped_interval_evidence(workdir, summary):
    objs = [summary] + [x["obj"] for x in collect_all_objects(workdir)]
    for obj in objs:
        for k, v, _ in deep_pairs(obj):
            if "drop" in k and any(x in k for x in ("interval", "range", "window", "span")):
                if isinstance(v, list) and len(v) > 0:
                    return True, v
                if isinstance(v, dict) and len(v) > 0:
                    return True, v
    return False, None


def find_attempt_metric(workdir, summary):
    vals = []
    for obj in [summary] + [x["obj"] for x in collect_all_objects(workdir)]:
        for k, v, _ in deep_pairs(obj):
            if "attempt" in k and isinstance(v, (int, float)) and not isinstance(v, bool):
                vals.append(float(v))
    if vals:
        return min(vals) if len(vals) > 1 else vals[0]
    return None


def find_alarm_latency(workdir, summary):
    vals = []
    for obj in [summary] + [x["obj"] for x in collect_all_objects(workdir)]:
        for k, v, _ in deep_pairs(obj):
            if ("alarm" in k) and ("latenc" in k or "delay" in k):
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    vals.append(float(v))
                elif isinstance(v, list):
                    for z in v:
                        n = as_number(z)
                        if n is not None:
                            vals.append(n)
                        elif isinstance(z, dict):
                            for kk, vv in z.items():
                                if "latenc" in norm(kk) or "delay" in norm(kk):
                                    n = as_number(vv)
                                    if n is not None:
                                        vals.append(n)
    if vals:
        return max(vals)
    return None


def find_mode_transition_evidence(workdir, summary):
    entries = []
    objs = [summary] + [x["obj"] for x in collect_all_objects(workdir)]
    for obj in objs:
        for k, v, _ in deep_pairs(obj):
            if "transition" in k:
                if isinstance(v, list):
                    for item in v:
                        if isinstance(item, dict):
                            entries.append(item)
                elif isinstance(v, dict):
                    entries.append(v)
        if isinstance(obj, dict):
            keys = {norm(k) for k in obj.keys()}
            has_mode = any(("mode" in k) for k in keys)
            has_trigger = any(any(t in k for t in ("reason", "cause", "battery", "percent", "evidence", "trigger", "failure", "backlog", "disk")) for k in keys)
            if has_mode and has_trigger:
                entries.append(obj)
    # Deduplicate identical JSON.
    uniq = []
    seen = set()
    for e in entries:
        s = json.dumps(e, sort_keys=True, default=str)
        if s not in seen:
            seen.add(s)
            uniq.append(e)
    valid = []
    for e in uniq:
        pairs = deep_pairs(e)
        has_trigger = False
        for k, v, _ in pairs:
            if any(x in k for x in ("reason", "cause", "battery", "percent", "evidence", "trigger", "failure", "backlog", "disk")):
                if v not in (None, "", [], {}):
                    has_trigger = True
                    break
        if has_trigger:
            valid.append(e)
    return valid


def extract_policy_json_text(text):
    obj = safe_json_loads(text)
    if isinstance(obj, dict):
        return obj
    return None


def find_policy_template(datadir, root):
    rc, out, err = run_cli(["policy", "--data", str(datadir), "show"], timeout=60)
    if rc == 0:
        obj = extract_policy_json_text(out)
        if isinstance(obj, dict):
            return json.loads(json.dumps(obj)), "show"
    # Look for config-like JSON files in data directory.
    for item in collect_json_objects(datadir, exclude_names=(), max_files=200):
        obj = item["obj"]
        if not isinstance(obj, dict):
            continue
        ks = {norm(k) for k in obj.keys()}
        score = 0
        if "version" in ks or "policyversion" in ks:
            score += 2
        if any(any(x in k for x in ("batch", "window", "retry", "backoff", "cooldown", "memory", "disk", "battery", "threshold")) for k in ks):
            score += 2
        if score >= 2:
            return json.loads(json.dumps(obj)), "file"
    # Look in workspace examples.
    for f in walk_files(WORKSPACE, max_depth=5):
        if f.suffix.lower() != ".json" or f.stat().st_size > 512 * 1024:
            continue
        obj = read_json_file(f)
        if isinstance(obj, dict):
            joined = " ".join(norm(k) for k in obj.keys())
            if ("batch" in joined or "retry" in joined or "cooldown" in joined) and \
               ("version" in joined or "alarm" in joined or "battery" in joined):
                return json.loads(json.dumps(obj)), "workspace"
    return None, None


def policy_apply(datadir, policy_path, policy_obj, root, tag):
    variants = [
        (["policy", "--data", str(datadir), "apply", "--file", str(policy_path)], None),
        (["policy", "--data", str(datadir), "apply", str(policy_path)], None),
        (["policy", "--data", str(datadir), "apply", "--config", str(policy_path)], None),
        (["policy", "--data", str(datadir), "apply", "--policy", str(policy_path)], None),
        (["policy", "--data", str(datadir), "apply", "--policy-file", str(policy_path)], None),
        (["policy", "--data", str(datadir), "apply"], json.dumps(policy_obj)),
        (["policy", "--data", str(datadir), "--file", str(policy_path), "apply"], None),
    ]
    last = None
    for args, stdin_text in variants:
        rc, out, err = run_cli(args, stdin_text=stdin_text, timeout=90)
        if rc == 0:
            return True, args, (rc, out, err)
        last = (rc, out, err)
    return False, None, last


def strip_policy_meta(obj):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            nk = norm(k)
            if any(x in nk for x in ("updatedat", "timestamp", "modifiedat", "createdat", "checksum", "hash")):
                continue
            out[k] = strip_policy_meta(v)
        return out
    if isinstance(obj, list):
        return [strip_policy_meta(x) for x in obj]
    return obj


def mutate_policy_valid(obj, delta=1):
    d = json.loads(json.dumps(obj))
    changed = False

    def rec(x):
        nonlocal changed
        if isinstance(x, dict):
            for k in list(x.keys()):
                nk = norm(k)
                v = x[k]
                if isinstance(v, bool):
                    continue
                if nk in {"version", "policyversion", "configversion", "schema"} and isinstance(v, int):
                    x[k] = v + delta
                    changed = True
                elif isinstance(v, (int, float)) and any(t in nk for t in (
                        "batchwindow", "windowseconds", "window_s", "retryinterval", "probeinterval",
                        "cooldown", "backoff", "maxbatch", "batchsize", "threshold", "seconds")):
                    if v > 1:
                        x[k] = v + delta
                    else:
                        x[k] = v + 0.5
                    changed = True
                else:
                    rec(v)
        elif isinstance(x, list):
            for i, v in enumerate(x):
                if isinstance(v, (dict, list)):
                    rec(v)
    rec(d)
    if not changed:
        d["version"] = int(d.get("version", 1)) + delta if isinstance(d.get("version"), int) else 1 + delta
        if "batch_window_s" not in d and "batch_window" not in d:
            d["batch_window_s"] = 2 + max(0, delta)
    return d


def invalid_policy_variant(obj):
    d = json.loads(json.dumps(obj))

    def rec(x):
        if isinstance(x, dict):
            for k in list(x.keys()):
                nk = norm(k)
                v = x[k]
                if isinstance(v, bool):
                    continue
                if isinstance(v, (int, float)) and any(t in nk for t in ("memory", "disk", "window", "interval", "cooldown", "batch", "threshold")):
                    x[k] = -1
                    return True
                if isinstance(v, (dict, list)):
                    if rec(v):
                        return True
        elif isinstance(x, list):
            for v in x:
                if isinstance(v, (dict, list)) and rec(v):
                    return True
        return False
    rec(d)
    return d


def snapshot_tree(root, exclude_substrings=()):
    root = Path(root)
    snap = {}
    for f in walk_files(root, max_depth=8):
        rel = str(f.relative_to(root)) if str(f).startswith(str(root)) else f.name
        low = rel.lower()
        if any(x in low for x in exclude_substrings):
            continue
        try:
            if f.stat().st_size > 32 * 1024 * 1024:
                snap[rel] = ("large", f.stat().st_size)
            else:
                import hashlib
                h = hashlib.sha256(f.read_bytes()).hexdigest()
                snap[rel] = h
        except Exception:
            pass
    return snap


def snapshot_diff(a, b):
    keys_a = set(a)
    keys_b = set(b)
    if keys_a != keys_b:
        return "files differ: +" + str(sorted(keys_b - keys_a))[:200] + " -" + str(sorted(keys_a - keys_b))[:200]
    for k in sorted(keys_a):
        if a[k] != b[k]:
            return f"content differs: {k}"
    return ""


def make_v1_records(n=2, include_bad=True):
    lines = []
    lines.append(json.dumps({
        "id": "v1-alarm-1", "event_id": "v1-alarm-1", "type": "alarm", "kind": "alarm",
        "priority": "high", "event_time": 1000, "timestamp": 1000, "ts": 1000,
        "sensor_id": "s1", "value": 55.5
    }, separators=(",", ":")))
    for i in range(1, n + 1):
        lines.append(json.dumps({
            "id": f"v1-sample-{i}", "event_id": f"v1-sample-{i}", "type": "routine", "kind": "routine",
            "priority": "normal", "event_time": 1000 + i, "timestamp": 1000 + i, "ts": 1000 + i,
            "sensor_id": f"s{(i % 10) + 1}", "value": 20.0 + i
        }, separators=(",", ":")))
    if include_bad:
        lines.append('{"id":"BROKEN_RECORD_XYZ","type":"alarm",')
    return "\n".join(lines) + "\n"


def write_v1_config(d):
    cfg = {
        "version": 1,
        "sample_rate_hz": 1,
        "sensors": 10,
        "retry_interval_s": 1,
        "batch_size": 1,
        "memory_limit_bytes": 8 * 1024 * 1024,
        "disk_limit_bytes": 32 * 1024 * 1024,
        "low_battery_threshold": 20,
    }
    (Path(d) / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def file_contains_outside(root, needle, exclude_substrings=("backup", "bak", "original", "quarantine", "bad", "reject", "log", "report")):
    root = Path(root)
    for f in walk_files(root, max_depth=8):
        low = str(f.relative_to(root)).lower() if str(f).startswith(str(root)) else str(f).lower()
        if any(x in low for x in exclude_substrings):
            continue
        try:
            if f.stat().st_size > 20 * 1024 * 1024:
                continue
            b = f.read_bytes()
            if needle.encode() in b:
                return True, f
        except Exception:
            continue
    return False, None


def quarantine_has_marker(root, marker="BROKEN_RECORD_XYZ"):
    root = Path(root)
    for f in walk_files(root, max_depth=8):
        low = str(f.relative_to(root)).lower() if str(f).startswith(str(root)) else str(f).lower()
        try:
            if f.stat().st_size > 20 * 1024 * 1024:
                continue
            b = f.read_bytes()
            if marker.encode() in b:
                if any(x in low for x in ("quarantine", "bad", "corrupt", "reject", "dead", "isolation", "isolate")):
                    return True, f
        except Exception:
            continue
    return False, None


def find_backup_entries(root):
    root = Path(root)
    out = []
    for f in walk_files(root, max_depth=8):
        low = str(f.relative_to(root)).lower() if str(f).startswith(str(root)) else str(f).lower()
        if any(x in low for x in ("backup", "/bak", "v1_backup", "legacy_backup")):
            out.append(f)
    return out


def migration_trial(root, filename, content, bad=True):
    d = Path(tempfile.mkdtemp(prefix="mig_trial_", dir=str(root)))
    (d / filename).write_text(content, encoding="utf-8")
    write_v1_config(d)
    before = snapshot_tree(d)
    rc1, out1, err1 = run_cli(["migrate", "--data", str(d), "--to", "2"], timeout=120)
    if rc1 != 0:
        return None
    rc_v, _, _ = run_cli(["verify", "--data", str(d)], timeout=60)
    if rc_v != 0:
        return None
    q_ok, q_file = quarantine_has_marker(d) if bad else (True, None)
    id_ok, id_file = file_contains_outside(d, "v1-alarm-1")
    if not (q_ok or id_ok):
        return None
    return {
        "dir": d, "filename": filename, "rc1": rc1, "out1": out1, "err1": err1,
        "quarantine_ok": q_ok, "quarantine_file": q_file, "migrated_id_ok": id_ok
    }


def main():
    global WORKSPACE, TMP_ROOT, SCENARIO_SAMPLE
    if len(sys.argv) != 2:
        print(json.dumps({"pass": False, "checks": [], "failures": ["usage: python3 check.py <workspace_dir>"]}, ensure_ascii=False))
        return 1
    WORKSPACE = Path(sys.argv[1]).resolve()
    if not WORKSPACE.is_dir():
        print(json.dumps({"pass": False, "checks": [], "failures": ["workspace_dir does not exist"]}, ensure_ascii=False))
        return 1

    temp_ctx = tempfile.TemporaryDirectory(prefix="edgebuf_accept_")
    TMP_ROOT = Path(temp_ctx.name)

    try:
        # 0. Package/CLI availability.
        rc, out, err = run_cli(["--help"], timeout=30)
        record("cli_available", rc == 0, f"rc={rc} stderr={err[:300]}")

        SCENARIO_SAMPLE = find_scenario_sample()

        # 1. Long outage, alarms, aggregate integrity + raw receiver.
        outage_alarms = [
            (50, 60.0), (300, 61.0), (600, 62.0), (900, 63.0),
            (1200, 64.0), (1500, 65.0), (1800, 66.0), (2100, 67.0)
        ]
        outage_spec = {
            "duration": 2400, "sensors": 10, "interval": 1.0,
            "outages": [(200, 1800)], "alarms": outage_alarms, "battery": [(0, 100.0)]
        }
        ok_out, wd_out, sum_out, cp_out = run_scenario(outage_spec, "outage30")
        record("replay_outage_runs", ok_out and isinstance(sum_out, dict),
               f"rc={cp_out[0]} stderr={cp_out[2][:400]}")
        sum_out = sum_out if isinstance(sum_out, dict) else {}

        if sum_out:
            ok_req, detail = required_summary_check(sum_out)
            record("summary_required_fields", ok_req, detail)
            n_alarms = len(outage_alarms)
            dc, du = delivered_count(sum_out)
            record("outage_all_alarms_delivered", dc == n_alarms and du == n_alarms,
                   f"delivered={dc} unique={du} expected={n_alarms}")
            dups = summary_alarm_dups(sum_out)
            record("outage_receiver_alarm_dedup", dups == 0, f"duplicates={dups}")
            rae = as_number(sum_out.get("routine_aggregate_error"))
            record("outage_routine_aggregate_error_zero", rae == 0, f"error={rae}")
            drc = as_int_count(sum_out.get("dropped_routine_count"))
            record("outage_no_routine_drop", drc == 0, f"dropped={drc}")

        # Baseline same load/no outage for raw aggregate comparison.
        base_spec = {
            "duration": 2400, "sensors": 10, "interval": 1.0,
            "outages": [], "alarms": outage_alarms, "battery": [(0, 100.0)]
        }
        ok_base, wd_base, sum_base, cp_base = run_scenario(base_spec, "base_no_fault")
        record("replay_baseline_runs", ok_base and isinstance(sum_base, dict),
               f"rc={cp_base[0]} stderr={cp_base[2][:300]}")

        if wd_out is not None and wd_base is not None:
            try:
                sem_out = receiver_semantics(wd_out)
                sem_base = receiver_semantics(wd_base)
                have_records = len(sem_out["records"]) > 0 and len(sem_base["records"]) > 0
                record("raw_receiver_records_observable", have_records,
                       f"out_records={len(sem_out['records'])} base_records={len(sem_base['records'])}")
                if have_records:
                    eq, why = compare_stats(sem_out, sem_base)
                    record("raw_receiver_aggregate_matches_baseline", eq, why)
                    summary_ids = set(map(str, sum_out.get("delivered_alarm_ids", []))) if isinstance(sum_out.get("delivered_alarm_ids"), list) else set()
                    if summary_ids:
                        record("raw_receiver_alarm_ids_match_summary",
                               summary_ids.issubset(sem_out["alarm_ids"]) and len(sem_out["alarm_ids"]) >= len(summary_ids),
                               f"summary={len(summary_ids)} receiver={len(sem_out['alarm_ids'])}")
                    else:
                        record("raw_receiver_alarm_ids_match_summary",
                               len(sem_out["alarm_ids"]) == len(outage_alarms),
                               f"receiver={len(sem_out['alarm_ids'])}")
                else:
                    record("raw_receiver_aggregate_matches_baseline", False, "no parseable receiver records")
            except Exception as e:
                record("raw_receiver_aggregate_matches_baseline", False, repr(e))

        # 2. SIGKILL at write/seal/ack-watermark points + verify + corrupt verify.
        fault_alarms = [(30, 50.0), (120, 51.0), (260, 52.0), (420, 53.0), (610, 54.0)]
        fault_spec = {
            "duration": 900, "sensors": 10, "interval": 1.0,
            "outages": [(150, 120)], "alarms": fault_alarms, "battery": [(0, 100.0)],
            "faults": [
                {"type": "sigkill", "at_s": 20, "phase": "segment_append", "when": "append"},
                {"type": "sigkill", "at_s": 210, "phase": "segment_seal", "when": "seal"},
                {"type": "sigkill", "at_s": 360, "phase": "after_ack_before_watermark", "when": "after_ack"}
            ]
        }
        ok_fault, wd_fault, sum_fault, cp_fault = run_scenario(fault_spec, "sigkill_recovery")
        record("replay_sigkill_scenario_runs", ok_fault and isinstance(sum_fault, dict),
               f"rc={cp_fault[0]} stderr={cp_fault[2][:400]}")
        sum_fault = sum_fault if isinstance(sum_fault, dict) else {}
        if sum_fault:
            dc, du = delivered_count(sum_fault)
            record("sigkill_all_alarms_final", dc == len(fault_alarms) and du == len(fault_alarms),
                   f"delivered={dc}/{len(fault_alarms)} unique={du}")
            record("sigkill_routine_no_duplicate_or_loss",
                   as_number(sum_fault.get("routine_aggregate_error")) == 0,
                   f"error={sum_fault.get('routine_aggregate_error')}")
            record("sigkill_retry_dedup_at_receiver",
                   summary_alarm_dups(sum_fault) == 0,
                   f"dups={sum_fault.get('alarm_duplicates_after_receiver')}")

        verify_dir = None
        if wd_fault is not None:
            verify_dir, vcp = verify_success_dir(wd_fault)
            record("verify_after_sigkill_returns_zero", verify_dir is not None,
                   "verify failed on all candidate data dirs" if verify_dir is None else "")
            if verify_dir is not None:
                corrupt_copy = Path(tempfile.mkdtemp(prefix="corrupt_verify_", dir=str(TMP_ROOT))) / "data"
                try:
                    shutil.copytree(str(verify_dir), str(corrupt_copy))
                    seg = find_segment_file(corrupt_copy)
                    if seg is None:
                        record("verify_rejects_corrupted_storage", False, "no segment/manifest file found")
                    else:
                        b = bytearray(seg.read_bytes())
                        if b:
                            pos = max(0, len(b) // 2)
                            b[pos] ^= 0xFF
                            seg.write_bytes(bytes(b))
                        else:
                            seg.write_bytes(b"corrupt")
                        rc_bad, out_bad, err_bad = run_cli(["verify", "--data", str(corrupt_copy)], timeout=90)
                        record("verify_rejects_corrupted_storage", rc_bad != 0,
                               f"verify returned {rc_bad} on corrupted storage")
                except Exception as e:
                    record("verify_rejects_corrupted_storage", False, repr(e))

        # 3. Memory/disk quotas, retaining alarms and explicit routine drops.
        quota_limits = (256 * 1024, 512 * 1024, 512 * 1024)
        quota_spec = {
            "duration": 1500, "sensors": 10, "interval": 1.0,
            "outages": [(100, 1200)], "alarms": [(80, 70.0), (600, 71.0), (1300, 72.0)],
            "battery": [(0, 100.0)], "limits": quota_limits
        }
        ok_q, wd_q, sum_q, cp_q = run_scenario(quota_spec, "quota")
        record("replay_quota_runs", ok_q and isinstance(sum_q, dict),
               f"rc={cp_q[0]} stderr={cp_q[2][:400]}")
        sum_q = sum_q if isinstance(sum_q, dict) else {}
        if sum_q:
            mem_peak = as_number(sum_q.get("queue_peak_memory_bytes"))
            disk_peak = as_number(sum_q.get("disk_peak_bytes"))
            record("quota_memory_peak_within_limit",
                   mem_peak is not None and mem_peak <= quota_limits[0],
                   f"peak={mem_peak} limit={quota_limits[0]}")
            record("quota_disk_peak_within_limit",
                   disk_peak is not None and disk_peak <= quota_limits[1],
                   f"peak={disk_peak} limit={quota_limits[1]}")
            dc, du = delivered_count(sum_q)
            record("quota_all_alarms_retained", dc == 3 and du == 3, f"delivered={dc} unique={du}")
            dropped = as_int_count(sum_q.get("dropped_routine_count"))
            record("quota_routine_drops_occur_and_accounted",
                   dropped is not None and dropped > 0, f"dropped={dropped}")
            interval_ok, _ = find_dropped_interval_evidence(wd_q, sum_q) if wd_q else (False, None)
            record("quota_dropped_intervals_in_report", interval_ok, "no dropped interval/range evidence")
            record("quota_retained_aggregate_exact",
                   as_number(sum_q.get("routine_aggregate_error")) == 0,
                   f"error={sum_q.get('routine_aggregate_error')}")

        # 4. Stable link optimization, jitter hysteresis, outage attempt cap and drain.
        stable_alarms = [(300, 80.0), (500, 81.0)]
        stable_spec = {
            "duration": 620, "sensors": 10, "interval": 1.0,
            "outages": [], "alarms": stable_alarms, "battery": [(0, 100.0)]
        }
        ok_st, wd_st, sum_st, cp_st = run_scenario(stable_spec, "stable600")
        record("replay_stable_600_runs", ok_st and isinstance(sum_st, dict),
               f"rc={cp_st[0]} stderr={cp_st[2][:300]}")
        sum_st = sum_st if isinstance(sum_st, dict) else {}
        if sum_st:
            up = as_number(sum_st.get("upload_bytes"))
            base = as_number(sum_st.get("baseline_upload_bytes"))
            record("stable_upload_le_40pct_baseline",
                   up is not None and base is not None and base > 0 and up <= 0.4 * base + 1e-9,
                   f"upload={up} baseline={base}")
            lat = find_alarm_latency(wd_st, sum_st)
            record("stable_alarm_latency_within_limit",
                   lat is not None and lat <= 30.0 + 1e-9,
                   f"latency={lat} limit=30")
            dc, du = delivered_count(sum_st)
            record("stable_alarms_delivered", dc == len(stable_alarms) and du == len(stable_alarms),
                   f"delivered={dc} unique={du}")
            record("stable_routine_aggregate_exact",
                   as_number(sum_st.get("routine_aggregate_error")) == 0,
                   f"error={sum_st.get('routine_aggregate_error')}")

        jitter_spec = {
            "duration": 620, "sensors": 10, "interval": 1.0,
            "outages": [(300, 5)], "alarms": [(310, 82.0)], "battery": [(0, 100.0)]
        }
        ok_j, wd_j, sum_j, cp_j = run_scenario(jitter_spec, "jitter5")
        record("replay_5s_jitter_runs", ok_j and isinstance(sum_j, dict),
               f"rc={cp_j[0]} stderr={cp_j[2][:300]}")
        sum_j = sum_j if isinstance(sum_j, dict) else {}
        if sum_j:
            mt = as_int_count(sum_j.get("mode_transitions"))
            record("jitter_mode_switches_le_2", mt is not None and mt <= 2, f"transitions={mt}")
            dc, du = delivered_count(sum_j)
            record("jitter_alarm_and_aggregate_intact",
                   dc == 1 and du == 1 and as_number(sum_j.get("routine_aggregate_error")) == 0,
                   f"delivered={dc} unique={du} error={sum_j.get('routine_aggregate_error')}")

        sustained_spec = {
            "duration": 900, "sensors": 10, "interval": 1.0,
            "outages": [(100, 500)], "alarms": [(150, 83.0), (550, 84.0)], "battery": [(0, 100.0)]
        }
        ok_sus, wd_sus, sum_sus, cp_sus = run_scenario(sustained_spec, "sustained_outage")
        record("replay_sustained_outage_runs", ok_sus and isinstance(sum_sus, dict),
               f"rc={cp_sus[0]} stderr={cp_sus[2][:300]}")
        sum_sus = sum_sus if isinstance(sum_sus, dict) else {}
        if sum_sus:
            attempts = find_attempt_metric(wd_sus, sum_sus)
            record("sustained_outage_send_attempts_capped",
                   attempts is not None and attempts <= 1000,
                   f"attempts={attempts} (cap check <=1000, samples in outage=5000)")
            dc, du = delivered_count(sum_sus)
            record("sustained_outage_backlog_drains",
                   dc == 2 and du == 2 and as_number(sum_sus.get("routine_aggregate_error")) == 0 and
                   as_int_count(sum_sus.get("dropped_routine_count")) == 0,
                   f"delivered={dc} unique={du} error={sum_sus.get('routine_aggregate_error')} dropped={sum_sus.get('dropped_routine_count')}")

        # 5. Battery restricted mode, byte reduction, latency, recovery and evidence.
        normal_spec = {
            "duration": 360, "sensors": 10, "interval": 1.0,
            "outages": [], "alarms": [], "battery": [(0, 100.0)]
        }
        low_spec = {
            "duration": 360, "sensors": 10, "interval": 1.0,
            "outages": [], "alarms": [], "battery": [(0, 10.0)]
        }
        ok_n, wd_n, sum_n, cp_n = run_scenario(normal_spec, "battery_normal")
        ok_l, wd_l, sum_l, cp_l = run_scenario(low_spec, "battery_low")
        record("replay_battery_normal_low_runs",
               ok_n and ok_l and isinstance(sum_n, dict) and isinstance(sum_l, dict),
               f"normal_rc={cp_n[0]} low_rc={cp_l[0]}")
        sum_n = sum_n if isinstance(sum_n, dict) else {}
        sum_l = sum_l if isinstance(sum_l, dict) else {}
        if sum_n and sum_l:
            bn = as_number(sum_n.get("upload_bytes"))
            bl = as_number(sum_l.get("upload_bytes"))
            record("low_battery_routine_upload_reduced_50pct",
                   bn is not None and bl is not None and bn > 0 and bl <= 0.5 * bn + 1e-9,
                   f"normal={bn} low={bl}")
            record("low_battery_aggregate_lossless",
                   as_number(sum_l.get("routine_aggregate_error")) == 0 and
                   as_int_count(sum_l.get("dropped_routine_count")) == 0,
                   f"error={sum_l.get('routine_aggregate_error')} dropped={sum_l.get('dropped_routine_count')}")

        low_alarm_spec = {
            "duration": 420, "sensors": 10, "interval": 1.0,
            "outages": [], "alarms": [(120, 90.0), (300, 91.0)], "battery": [(0, 10.0)]
        }
        ok_la, wd_la, sum_la, cp_la = run_scenario(low_alarm_spec, "battery_low_alarm")
        record("replay_low_battery_alarm_runs", ok_la and isinstance(sum_la, dict),
               f"rc={cp_la[0]} stderr={cp_la[2][:300]}")
        if isinstance(sum_la, dict):
            dc, du = delivered_count(sum_la)
            lat = find_alarm_latency(wd_la, sum_la)
            record("low_battery_alarm_latency_and_integrity",
                   dc == 2 and du == 2 and lat is not None and lat <= 30.0 and
                   as_number(sum_la.get("routine_aggregate_error")) == 0,
                   f"delivered={dc} unique={du} latency={lat} error={sum_la.get('routine_aggregate_error')}")

        recovery_spec = {
            "duration": 520, "sensors": 10, "interval": 1.0,
            "outages": [], "alarms": [(100, 92.0), (360, 93.0)],
            "battery": [(0, 100.0), (80, 10.0), (260, 100.0)]
        }
        ok_rec, wd_rec, sum_rec, cp_rec = run_scenario(recovery_spec, "battery_recovery")
        record("replay_battery_recovery_runs", ok_rec and isinstance(sum_rec, dict),
               f"rc={cp_rec[0]} stderr={cp_rec[2][:300]}")
        if isinstance(sum_rec, dict):
            mt = as_int_count(sum_rec.get("mode_transitions"))
            record("battery_recovery_transitions_bounded",
                   mt is not None and 2 <= mt <= 4, f"transitions={mt}")
            dc, du = delivered_count(sum_rec)
            record("battery_recovery_backlog_drained",
                   dc == 2 and du == 2 and as_number(sum_rec.get("routine_aggregate_error")) == 0 and
                   as_int_count(sum_rec.get("dropped_routine_count")) == 0,
                   f"delivered={dc} unique={du} error={sum_rec.get('routine_aggregate_error')} dropped={sum_rec.get('dropped_routine_count')}")
            evidence = find_mode_transition_evidence(wd_rec, sum_rec) if wd_rec else []
            record("mode_transitions_have_trigger_evidence",
                   len(evidence) >= 1 and (mt is None or len(evidence) >= 1),
                   f"evidence_entries={len(evidence)}")

        # 6. Deterministic replay.
        det_spec = {
            "duration": 90, "sensors": 10, "interval": 1.0,
            "outages": [(30, 10)], "alarms": [(45, 99.0)], "battery": [(0, 100.0)]
        }
        ok_d1, _, sum_d1, _ = run_scenario(det_spec, "determinism_a")
        ok_d2, _, sum_d2, _ = run_scenario(det_spec, "determinism_b")
        if ok_d1 and ok_d2 and isinstance(sum_d1, dict) and isinstance(sum_d2, dict):
            eq, why = summary_core_equal(sum_d1, sum_d2)
            record("replay_deterministic_repeat", eq, why)
        else:
            record("replay_deterministic_repeat", False, "determinism replay failed")

        # 7. v1 migration idempotence, quarantine, resume, backup.
        v1_content = make_v1_records(n=2, include_bad=True)
        mig_result = None
        if not SCENARIO_SAMPLE:
            filenames = ["pending.jsonl", "pending.log", "outbox.jsonl", "queue.jsonl", "pending.dat", "v1_pending.jsonl"]
        else:
            filenames = ["pending.jsonl", "pending.log", "outbox.jsonl", "queue.jsonl", "pending.dat", "v1_pending.jsonl"]
        for fn in filenames:
            r = migration_trial(TMP_ROOT, fn, v1_content, bad=True)
            if r is not None:
                mig_result = r
                V1_FORMAT = fn
                break
        record("v1_migration_recognized_and_runs", mig_result is not None,
               "no v1 fixture filename/format produced migration+quarantine/migrated output")

        mig_dir = mig_result["dir"] if mig_result else None
        if mig_dir is not None:
            record("v1_corrupt_record_quarantined", mig_result["quarantine_ok"],
                   "quarantine file with broken marker not found")
            # Idempotent second run: stable data files (exclude logs/reports).
            snap1 = snapshot_tree(mig_dir, exclude_substrings=("log", "report", "metrics"))
            rc2, out2, err2 = run_cli(["migrate", "--data", str(mig_dir), "--to", "2"], timeout=120)
            record("v1_migration_second_run_ok", rc2 == 0, f"rc={rc2} stderr={err2[:300]}")
            snap2 = snapshot_tree(mig_dir, exclude_substrings=("log", "report", "metrics"))
            diff = snapshot_diff(snap1, snap2)
            record("v1_migration_idempotent_snapshot", rc2 == 0 and diff == "", diff)

            rc_vm, _, err_vm = run_cli(["verify", "--data", str(mig_dir)], timeout=90)
            record("migrated_data_verify_zero", rc_vm == 0, f"rc={rc_vm} stderr={err_vm[:200]}")

            # Restart/readiness: try replay using migrated dir as workdir, allowing resume.
            resume_spec = {
                "duration": 40, "sensors": 10, "interval": 1.0,
                "outages": [], "alarms": [], "battery": [(0, 100.0)]
            }
            resume_wd = Path(tempfile.mkdtemp(prefix="resume_mig_", dir=str(TMP_ROOT)))
            try:
                shutil.copytree(str(mig_dir), str(resume_wd / "data"))
                # A small resume scenario is created by placing an existing-data hint and running replay in parent.
                sc = build_scenario_variant(resume_spec, "resume_migrated", 0)
                sc["existing_data"] = str(resume_wd / "data")
                sc["resume"] = True
                scf = resume_wd / "scenario.json"
                scf.write_text(json.dumps(sc), encoding="utf-8")
                rc_rr, out_rr, err_rr = run_cli(["replay", "--scenario", str(scf), "--workdir", str(resume_wd)], timeout=180)
                summary_rr = read_json_file(find_file_by_name(resume_wd, "summary.json")) if find_file_by_name(resume_wd, "summary.json") else None
                record("migrated_data_survives_restart_replay",
                       rc_rr == 0 and isinstance(summary_rr, dict) and
                       (as_number(summary_rr.get("routine_aggregate_error")) == 0),
                       f"rc={rc_rr} stderr={err_rr[:250]}")
            except Exception as e:
                record("migrated_data_survives_restart_replay", False, repr(e))

            # Interrupted migration then rerun.
            intr = Path(tempfile.mkdtemp(prefix="mig_interrupt_", dir=str(TMP_ROOT)))
            big = make_v1_records(n=20000, include_bad=True)
            (intr / (V1_FORMAT or "pending.jsonl")).write_text(big, encoding="utf-8")
            write_v1_config(intr)
            rc_k, out_k, err_k = run_cli(["migrate", "--data", str(intr), "--to", "2"],
                                         timeout=180, kill_after=0.02)
            rc_rerun, out_rerun, err_rerun = run_cli(["migrate", "--data", str(intr), "--to", "2"], timeout=240)
            rc_iv, _, err_iv = run_cli(["verify", "--data", str(intr)], timeout=120)
            q_intr, _ = quarantine_has_marker(intr)
            # Second uninterrupted rerun must not change core migrated files.
            snap_i1 = snapshot_tree(intr, exclude_substrings=("log", "report", "metrics"))
            rc_third, out_third, err_third = run_cli(["migrate", "--data", str(intr), "--to", "2"], timeout=240)
            snap_i2 = snapshot_tree(intr, exclude_substrings=("log", "report", "metrics"))
            diff_i = snapshot_diff(snap_i1, snap_i2)
            record("migration_interrupt_resume_idempotent",
                   rc_rerun == 0 and rc_iv == 0 and rc_third == 0 and diff_i == "" and q_intr,
                   f"rerun={rc_rerun} verify={rc_iv} third={rc_third} quarantine={q_intr} diff={diff_i}")

            # Backup existence/readability/immutability.
            backups = find_backup_entries(mig_dir)
            if not backups:
                record("v1_backup_readonly_preserved", False, "no v1 backup file/dir found")
            else:
                # Backups can be dirs or files.
                snap_before = {}
                readable = True
                for b in backups:
                    try:
                        if b.is_file():
                            import hashlib
                            snap_before[str(b)] = hashlib.sha256(b.read_bytes()).hexdigest()
                        elif b.is_dir():
                            for f in walk_files(b, max_depth=4):
                                if f.is_file():
                                    import hashlib
                                    snap_before[str(f)] = hashlib.sha256(f.read_bytes()).hexdigest()
                    except Exception:
                        readable = False
                run_cli(["verify", "--data", str(mig_dir)], timeout=90)
                run_cli(["policy", "--data", str(mig_dir), "show"], timeout=60)
                snap_after = {}
                for b in backups:
                    try:
                        if b.is_file():
                            import hashlib
                            snap_after[str(b)] = hashlib.sha256(b.read_bytes()).hexdigest()
                        elif b.is_dir():
                            for f in walk_files(b, max_depth=4):
                                if f.is_file():
                                    import hashlib
                                    snap_after[str(f)] = hashlib.sha256(f.read_bytes()).hexdigest()
                    except Exception:
                        readable = False
                record("v1_backup_readonly_preserved",
                       readable and len(snap_before) > 0 and snap_before == snap_after,
                       f"entries={len(snap_before)} before_eq_after={snap_before == snap_after}")

        # 8. Policy apply/persist/reject/rollback.
        policy_source = None
        if verify_dir is not None:
            policy_source = verify_dir
        elif mig_dir is not None:
            policy_source = mig_dir
        elif wd_out is not None:
            verify_dir2, _ = verify_success_dir(wd_out)
            policy_source = verify_dir2 or wd_out

        if policy_source is None:
            record("policy_cli_available", False, "no data directory available for policy test")
        else:
            pd = Path(tempfile.mkdtemp(prefix="policy_data_", dir=str(TMP_ROOT))) / "data"
            try:
                shutil.copytree(str(policy_source), str(pd))
            except Exception:
                pd.mkdir(parents=True, exist_ok=True)
            rc_show, out_show, err_show = run_cli(["policy", "--data", str(pd), "show"], timeout=60)
            record("policy_show_available", rc_show == 0, f"rc={rc_show} stderr={err_show[:200]}")

            template, tsrc = find_policy_template(pd, WORKSPACE)
            if template is None:
                template = {
                    "version": 1,
                    "batch_window_s": 5,
                    "retry_backoff_s": 2,
                    "probe_interval_s": 10,
                    "cooldown_s": 20,
                    "max_alarm_latency_s": 30,
                    "low_battery_threshold": 20,
                    "memory_limit_bytes": 4 * 1024 * 1024,
                    "disk_limit_bytes": 16 * 1024 * 1024
                }
            # Remove obvious metadata that apply might reject.
            doc1 = json.loads(json.dumps(template))
            p1 = TMP_ROOT / "policy_v1.json"
            p1.write_text(json.dumps(doc1, indent=2), encoding="utf-8")
            ok_a1, method1, cp_a1 = policy_apply(pd, p1, doc1, TMP_ROOT, "v1")
            record("policy_valid_apply", ok_a1, f"rc={cp_a1[0]} stderr={cp_a1[2][:250]}")
            rc_s1, out_s1, err_s1 = run_cli(["policy", "--data", str(pd), "show"], timeout=60)
            active1 = extract_policy_json_text(out_s1) if rc_s1 == 0 else None
            active1 = active1 if isinstance(active1, dict) else doc1

            # Persistence across processes was already implicit in fresh show; check again.
            rc_s1b, out_s1b, _ = run_cli(["policy", "--data", str(pd), "show"], timeout=60)
            active1b = extract_policy_json_text(out_s1b) if rc_s1b == 0 else None
            record("policy_persists_across_restart",
                   ok_a1 and rc_s1b == 0 and active1b is not None and
                   strip_policy_meta(active1) == strip_policy_meta(active1b),
                   f"show1={out_s1[:150]} show2={out_s1b[:150]}")

            # Apply second valid version.
            doc2 = mutate_policy_valid(doc1, 1)
            p2 = TMP_ROOT / "policy_v2.json"
            p2.write_text(json.dumps(doc2, indent=2), encoding="utf-8")
            ok_a2, method2, cp_a2 = policy_apply(pd, p2, doc2, TMP_ROOT, "v2")
            rc_s2, out_s2, err_s2 = run_cli(["policy", "--data", str(pd), "show"], timeout=60)
            active2 = extract_policy_json_text(out_s2) if rc_s2 == 0 else None
            active2 = active2 if isinstance(active2, dict) else doc2
            changed_12 = strip_policy_meta(active1) != strip_policy_meta(active2)
            record("policy_valid_update_effective", ok_a1 and ok_a2 and changed_12,
                   f"apply2_rc={cp_a2[0]} changed={changed_12}")

            # Invalid policy must be rejected and old policy remain active.
            inv_doc = invalid_policy_variant(doc2)
            p_inv = TMP_ROOT / "policy_invalid.json"
            p_inv.write_text(json.dumps(inv_doc, indent=2), encoding="utf-8")
            ok_inv, _, cp_inv = policy_apply(pd, p_inv, inv_doc, TMP_ROOT, "invalid")
            # Also test malformed JSON.
            p_mal = TMP_ROOT / "policy_malformed.json"
            p_mal.write_text("{ this is not valid json", encoding="utf-8")
            ok_mal, _, cp_mal = policy_apply(pd, p_mal, None, TMP_ROOT, "malformed")
            rc_si, out_si, _ = run_cli(["policy", "--data", str(pd), "show"], timeout=60)
            active_i = extract_policy_json_text(out_si) if rc_si == 0 else None
            active_i = active_i if isinstance(active_i, dict) else active2
            record("invalid_policy_rejected_without_breaking_old",
                   (not ok_inv or not ok_mal) and cp_mal[2].strip() != "" and
                   strip_policy_meta(active_i) == strip_policy_meta(active2),
                   f"invalid_ok={ok_inv} malformed_ok={ok_mal} stderr={cp_mal[2][:150]} active_same={strip_policy_meta(active_i) == strip_policy_meta(active2)}")

            # Rollback to previous valid policy.
            rc_rb, out_rb, err_rb = run_cli(["policy", "--data", str(pd), "rollback"], timeout=60)
            rc_sr, out_sr, _ = run_cli(["policy", "--data", str(pd), "show"], timeout=60)
            active_r = extract_policy_json_text(out_sr) if rc_sr == 0 else None
            active_r = active_r if isinstance(active_r, dict) else {}
            record("policy_rollback_restores_previous",
                   rc_rb == 0 and rc_sr == 0 and
                   strip_policy_meta(active_r) == strip_policy_meta(active1),
                   f"rollback_rc={rc_rb} restored_equal={strip_policy_meta(active_r) == strip_policy_meta(active1)} stderr={err_rb[:150]}")

        # 9. Failure modes: bad arguments/unsupported migration must fail loudly and not create output.
        bad_dir = Path(tempfile.mkdtemp(prefix="bad_migrate_", dir=str(TMP_ROOT)))
        before_bad = snapshot_tree(bad_dir)
        rc_um, out_um, err_um = run_cli(["migrate", "--data", str(bad_dir), "--to", "99"], timeout=60)
        after_bad = snapshot_tree(bad_dir)
        record("invalid_migration_target_fails_no_output",
               rc_um != 0 and err_um.strip() != "" and before_bad == after_bad,
               f"rc={rc_um} stderr={err_um[:150]} changed={before_bad != after_bad}")

        missing_dir = TMP_ROOT / "does_not_exist_data"
        rc_me, out_me, err_me = run_cli(["verify", "--data", str(missing_dir)], timeout=60)
        record("verify_missing_data_fails_with_stderr",
               rc_me != 0 and err_me.strip() != "" and not missing_dir.exists(),
               f"rc={rc_me} stderr={err_me[:150]} exists={missing_dir.exists()}")

    except Exception as e:
        record("unexpected_harness_exception", False, repr(e) + " | " + traceback.format_exc()[-700:])
    finally:
        try:
            temp_ctx.cleanup()
        except Exception:
            pass

    passed = len(FAILURES) == 0 and len(CHECKS) > 0 and all(c["pass"] for c in CHECKS)
    result = {
        "pass": bool(passed),
        "checks": CHECKS,
        "failures": FAILURES
    }
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
