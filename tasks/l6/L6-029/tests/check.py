import copy
import json
import math
import os
import random
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile

WORKSPACE = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else ""
TMP_ROOT = tempfile.mkdtemp(prefix="featflow_accept_")
CHECKS = []
FAILURES = []
RUN_WORKDIRS = {}
MIGRATED_REGISTRY = None

REQUIRED_SUMMARY_FIELDS = [
    "parity_mismatches",
    "hot_latency_ticks_p95",
    "work_units",
    "baseline_work_units",
    "tier_transitions",
    "quarantined_late_events",
    "version_switch_state",
    "max_pending_events",
]


def must(cond, msg):
    if not cond:
        raise AssertionError(msg)


def run_check(name, fn):
    try:
        fn()
        CHECKS.append({"name": name, "pass": True})
    except Exception as exc:
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append("%s: %s" % (name, exc))


def temp_subdir(prefix):
    path = tempfile.mkdtemp(prefix=prefix + "_", dir=TMP_ROOT)
    return path


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))


def write_jsonl(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")))
            f.write("\n")


def read_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def run_module(args, timeout=180, cwd=None, extra_env=None):
    env = os.environ.copy()
    env["PYTHONPATH"] = WORKSPACE
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [sys.executable, "-m", "featflow"] + list(args),
        cwd=cwd or WORKSPACE,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )
    return proc


def assert_required_summary(summary, label):
    must(isinstance(summary, dict), "%s: summary.json 不是 JSON 对象" % label)
    for key in REQUIRED_SUMMARY_FIELDS:
        must(key in summary, "%s: summary.json 缺少字段 %s" % (label, key))
    for key in [
        "parity_mismatches",
        "hot_latency_ticks_p95",
        "work_units",
        "baseline_work_units",
        "quarantined_late_events",
        "max_pending_events",
    ]:
        val = summary[key]
        must(
            isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)),
            "%s: summary 字段 %s 不是有限数值: %r" % (label, key, val),
        )
    must(
        summary["tier_transitions"] is not None,
        "%s: summary 字段 tier_transitions 为 null" % label,
    )
    must(
        summary["version_switch_state"] is not None,
        "%s: summary 字段 version_switch_state 为 null" % label,
    )


def run_replay(scenario_path, workdir, label, timeout=240):
    os.makedirs(workdir, exist_ok=True)
    proc = run_module(
        ["replay", "--scenario", scenario_path, "--workdir", workdir],
        timeout=timeout,
    )

    stderr_low = (proc.stderr or "").lower()
    killed_like = proc.returncode in (-signal.SIGKILL, 137) or (
        proc.returncode != 0 and ("sigkill" in stderr_low or "killed" in stderr_low)
    )

    if killed_like:
        try:
            scen = read_json(scenario_path)
        except Exception:
            scen = {}
        for key in ["fault_point", "fault_stage", "kill_at"]:
            if key in scen:
                scen[key] = None
        for key in ["faults", "kill_points", "inject_faults"]:
            if key in scen:
                scen[key] = []
        scen["resume"] = True
        scen["resumed_after_sigkill"] = True
        resume_path = scenario_path + ".resume.json"
        write_json(resume_path, scen)
        proc = run_module(
            ["replay", "--scenario", resume_path, "--workdir", workdir],
            timeout=timeout,
        )

    must(
        proc.returncode == 0,
        "%s: replay 退出码 %s，stderr=%s"
        % (label, proc.returncode, (proc.stderr or "")[-800:]),
    )

    summary_path = os.path.join(workdir, "summary.json")
    must(os.path.isfile(summary_path), "%s: 未生成 %s" % (label, summary_path))
    summary = read_json(summary_path)
    assert_required_summary(summary, label)
    must(
        float(summary["parity_mismatches"]) == 0.0,
        "%s: parity_mismatches=%r，期望 0" % (label, summary["parity_mismatches"]),
    )
    return proc, summary


def collect_dicts(obj):
    out = []
    if isinstance(obj, dict):
        out.append(obj)
        for v in obj.values():
            out.extend(collect_dicts(v))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(collect_dicts(v))
    return out


def iter_files(root):
    if not os.path.isdir(root):
        return
    for dirpath, _, filenames in os.walk(root):
        for fn in filenames:
            yield os.path.join(dirpath, fn)


def read_workdir_records(root):
    records = []
    for path in iter_files(root):
        lower = path.lower()
        try:
            size = os.path.getsize(path)
            if size > 30 * 1024 * 1024:
                continue
            if lower.endswith(".json"):
                try:
                    obj = read_json(path)
                    records.extend(collect_dicts(obj))
                except Exception:
                    continue
            elif lower.endswith(".jsonl") or lower.endswith(".ndjson"):
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                            records.extend(collect_dicts(obj))
                        except Exception:
                            pass
            elif lower.endswith((".log", ".txt", ".metrics", ".state", ".dat")):
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        line = line.strip()
                        if line.startswith("{") or line.startswith("["):
                            try:
                                obj = json.loads(line)
                                records.extend(collect_dicts(obj))
                            except Exception:
                                pass
        except Exception:
            continue
    return records


def read_text_corpus(root, max_file_size=5 * 1024 * 1024):
    chunks = []
    for path in iter_files(root):
        try:
            if os.path.getsize(path) > max_file_size:
                continue
            with open(path, "rb") as f:
                data = f.read()
            if b"\x00" in data[:2048]:
                continue
            chunks.append(data.decode("utf-8", errors="ignore"))
        except Exception:
            continue
    return "\n".join(chunks)


def normalize_tier(value):
    if not isinstance(value, str):
        return None
    s = value.strip().lower()
    if not s:
        return None
    if "hot" in s or "hot_incremental" in s or "低延迟" in s:
        return "hot"
    if "warm" in s or "温" in s:
        return "warm"
    if "cold" in s or "lazy" in s or "on_demand" in s or "ondemand" in s or "冷" in s:
        return "cold"
    if s in ("high", "fast", "incremental"):
        return "hot"
    return None


def first_scalar_text(d, keys):
    for k in keys:
        if k in d and d[k] is not None:
            v = d[k]
            if isinstance(v, (str, int, float, bool)):
                return v
    return None


def extract_tier_records(workdirs, feature_names):
    feature_set = set(feature_names)
    all_recs = []
    for wd in workdirs:
        all_recs.extend(read_workdir_records(wd))

    transitions = []
    states = []
    evidence_pairs = set()

    for d in all_recs:
        fname = None
        for k in ["feature", "feature_name", "name", "definition", "fid"]:
            v = d.get(k)
            if isinstance(v, str) and v in feature_set:
                fname = v
                break
        if fname is None:
            continue

        tick = None
        for k in ["tick", "sim_tick", "time", "timestamp", "at_tick", "window_end", "seq"]:
            v = d.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                tick = float(v)
                break

        tier = None
        for k in ["to_tier", "new_tier", "target_tier", "tier_to", "to", "tier", "layer", "path"]:
            if k in d:
                tier = normalize_tier(d.get(k))
                if tier is not None:
                    break
        if tier is None:
            continue

        from_tier = None
        for k in ["from_tier", "old_tier", "previous_tier", "tier_from", "from"]:
            if k in d:
                from_tier = normalize_tier(d.get(k))
                if from_tier is not None:
                    break

        reason_present = False
        for k in [
            "reason",
            "reasons",
            "decision_basis",
            "basis",
            "evidence",
            "inputs",
            "input_metrics",
            "metrics",
            "decision",
            "explanation",
            "cause",
        ]:
            if k in d and d[k] not in (None, "", [], {}):
                reason_present = True
                break

        type_text = " ".join(
            str(d.get(k, "")) for k in ["type", "event", "action", "kind", "event_type"]
        ).lower()
        is_transition = (
            from_tier is not None
            or any(x in type_text for x in ["transition", "promote", "demote", "migrat", "change_tier"])
            or ("to_tier" in d or "new_tier" in d or "target_tier" in d)
        )

        rec = {
            "feature": fname,
            "tier": tier,
            "from": from_tier,
            "tick": tick,
            "reason": reason_present,
            "raw": d,
        }
        if is_transition:
            transitions.append(rec)
        states.append(rec)
        if reason_present and tick is not None:
            evidence_pairs.add((fname, tick))

    def dedup_records(items):
        seen = set()
        out = []
        for r in items:
            key = (r["feature"], r["tier"], r["from"], r["tick"], r["reason"])
            if key in seen:
                continue
            seen.add(key)
            out.append(r)
        return out

    transitions = dedup_records(transitions)
    states = dedup_records(states)
    return transitions, states, evidence_pairs


def final_tiers_from_records(transitions, states):
    combined = []
    for r in states:
        if r["tick"] is not None:
            combined.append(r)
    if not combined:
        combined = list(transitions)
    combined.sort(key=lambda r: (r["tick"] if r["tick"] is not None else -1))
    final = {}
    for r in combined:
        final[r["feature"]] = r["tier"]
    return final


def collect_checksums(workdir):
    result = {}
    for d in read_workdir_records(workdir):
        for k, v in d.items():
            lk = str(k).lower()
            if ("checksum" in lk or "digest" in lk) and any(
                x in lk for x in ["state", "final", "feature", "result", "applied", "checkpoint"]
            ):
                if isinstance(v, (str, int, float)) and not isinstance(v, bool):
                    result.setdefault(lk, set()).add(str(v))
    return result


def checksum_common(left, right):
    left = left or {}
    right = right or {}
    for key in set(left) & set(right):
        if left[key] & right[key]:
            return True, key
    return False, None


def dedup_events(events):
    seen = set()
    out = []
    for e in events:
        eid = e.get("event_id")
        if eid in seen:
            continue
        seen.add(eid)
        out.append(e)
    return out


def get_event_type(e):
    return e.get("type", e.get("event_type"))


def oracle_value(events, feature, entity_id, cutoff):
    agg = str(feature.get("aggregation", feature.get("agg", ""))).lower()
    window = float(feature.get("window", feature.get("window_size", 0)))
    cutoff = float(cutoff)
    left = cutoff - window
    filt = feature.get("event_filter") or feature.get("filter")

    vals = []
    for e in events:
        if str(e.get("entity_id")) != str(entity_id):
            continue
        et = float(e.get("event_time"))
        if not (et > left and et <= cutoff):
            continue
        if isinstance(filt, dict):
            ok = True
            for fk, fv in filt.items():
                if e.get(fk) != fv and e.get("event_type") != fv:
                    ok = False
                    break
            if not ok:
                continue
        elif isinstance(filt, str) and filt:
            if str(get_event_type(e)) != filt:
                continue
        vals.append(e)

    if agg == "count":
        return float(len(vals))
    if agg == "sum":
        return float(sum(float(e.get("value", 0)) for e in vals))
    if agg == "max":
        if not vals:
            return None
        return float(max(float(e.get("value", 0)) for e in vals))
    if agg == "last":
        if not vals:
            return None
        vals.sort(
            key=lambda e: (
                float(e.get("event_time")),
                float(e.get("arrival_time", e.get("event_time"))),
                str(e.get("event_id")),
            )
        )
        return float(vals[-1].get("value", 0))
    raise ValueError("unknown aggregation %s" % agg)


def make_event(eid, entity, et, arr, typ, value):
    return {
        "event_id": eid,
        "entity_id": entity,
        "event_time": int(et),
        "arrival_time": int(arr),
        "type": typ,
        "event_type": typ,
        "value": value,
    }


def features_correctness():
    defs = [
        ("cnt_w5", "count", 5),
        ("cnt_w20", "count", 20),
        ("sum_w10", "sum", 10),
        ("sum_w50", "sum", 50),
        ("max_w20", "max", 20),
        ("max_w50", "max", 50),
        ("last_w10", "last", 10),
        ("last_w50", "last", 50),
    ]
    return [
        {
            "name": name,
            "version": 1,
            "aggregation": agg,
            "window": window,
            "event_filter": None,
            "event_time_semantics": "event_time",
            "group_by": "entity_id",
        }
        for name, agg, window in defs
    ]


def generate_correctness_case():
    rng = random.Random(202503)
    cutoffs = [120 + 50 * i for i in range(20)]
    windows = [5, 10, 20, 50]
    records = []
    seq = 0

    for c in cutoffs:
        seq += 1
        records.append(make_event("boundary_c_%d" % c, "boundary", c, c + 2, "B", 10000 + c))
        for w in windows:
            et = c - w
            seq += 1
            records.append(
                make_event(
                    "boundary_c%d_w%d" % (c, w),
                    "boundary",
                    et,
                    et + 3,
                    "B",
                    90000 + w,
                )
            )

    unique_random = 9400
    for i in range(unique_random):
        et = rng.randint(0, 1290)
        delay = rng.randint(0, 10)
        ent = "e%d" % rng.randrange(8)
        typ = ["A", "B", "C", "D"][rng.randrange(4)]
        val = rng.randint(1, 100)
        records.append(make_event("ev_%05d" % i, ent, et, et + delay, typ, val))

    must(len(records) == 9500, "correctness fixture unique count error")

    duplicates = []
    for i in range(500):
        base = copy.deepcopy(records[rng.randrange(len(records))])
        duplicates.append(base)
    records.extend(duplicates)
    must(len(records) == 10000, "correctness fixture 必须恰好 10000 条")

    indexed = list(enumerate(records))
    indexed.sort(key=lambda p: (p[1]["arrival_time"], p[0]))
    records = [x[1] for x in indexed]

    features = features_correctness()
    queries = []
    for c in cutoffs:
        for f in features:
            queries.append(
                {
                    "id": "point_%s_%d" % (f["name"], c),
                    "feature": f["name"],
                    "entity_id": "boundary",
                    "cutoff": c,
                    "event_time_cutoff": c,
                    "query_time": c + 20,
                    "mode": "point_in_time",
                    "point_in_time": True,
                }
            )

    final_cutoff = 1300
    for ent_idx in range(4):
        ent = "e%d" % ent_idx
        for f in features:
            queries.append(
                {
                    "id": "current_%s_%s" % (f["name"], ent),
                    "feature": f["name"],
                    "entity_id": ent,
                    "cutoff": final_cutoff,
                    "event_time_cutoff": final_cutoff,
                    "query_time": 1400,
                    "mode": "current",
                    "point_in_time": False,
                    "current": True,
                }
            )

    unique_events = dedup_events(records)
    fmap = {f["name"]: f for f in features}
    expected = {}
    for q in queries:
        expected[q["id"]] = oracle_value(
            unique_events, fmap[q["feature"]], q["entity_id"], q["cutoff"]
        )
    return records, features, queries, expected, len(unique_events)


def make_scenario(
    scenario_dir,
    workdir,
    name,
    events,
    features,
    queries,
    ticks,
    allowed_lateness=20,
    extra=None,
):
    os.makedirs(scenario_dir, exist_ok=True)
    os.makedirs(workdir, exist_ok=True)
    events_path = os.path.join(scenario_dir, name + "_events.jsonl")
    queries_path = os.path.join(scenario_dir, name + "_queries.json")
    scenario_path = os.path.join(scenario_dir, name + ".json")
    write_jsonl(events_path, events)
    write_json(queries_path, queries)

    scenario = {
        "schema_version": 1,
        "scenario_version": 1,
        "name": name,
        "seed": 12345,
        "ticks": ticks,
        "tick_unit": "tick",
        "allowed_lateness": allowed_lateness,
        "allowed_lateness_ticks": allowed_lateness,
        "watermark_lag": allowed_lateness,
        "query_watermark_lag": allowed_lateness,
        "features": features,
        "feature_definitions": features,
        "events": events,
        "events_file": events_path,
        "event_file": events_path,
        "event_log": events_path,
        "queries": queries,
        "query_script": queries,
        "query_plan": queries,
        "query_file": queries_path,
        "query_script_file": queries_path,
        "query_script_path": queries_path,
        "query_results_path": os.path.join(workdir, "query_results.json"),
        "output_dir": workdir,
        "output_path": workdir,
        "summary_path": os.path.join(workdir, "summary.json"),
        "hot_latency_target_ticks": 5,
        "latency_target_ticks": 5,
        "disorder": {"enabled": True, "max_delay": 10, "seed": 12345},
        "out_of_order": {"enabled": True, "max_delay": 10, "seed": 12345},
        "fault_point": None,
        "faults": [],
        "kill_points": [],
    }
    if extra:
        scenario.update(extra)
    write_json(scenario_path, scenario)
    return scenario_path


def find_query_records(workdir, expected_map):
    records = read_workdir_records(workdir)
    found = []
    ids = set(expected_map.keys())

    def extract_value(rec, feature_name=None):
        for k in ["value", "result", "feature_value", "answer", "feature_value_result"]:
            if k in rec:
                v = rec[k]
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    return float(v)
                if isinstance(v, str):
                    try:
                        return float(v)
                    except Exception:
                        pass
                if isinstance(v, dict):
                    if feature_name and feature_name in v:
                        vv = v[feature_name]
                        if isinstance(vv, (int, float)):
                            return float(vv)
                    for vv in v.values():
                        if isinstance(vv, (int, float)) and not isinstance(vv, bool):
                            return float(vv)
        if "values" in rec and isinstance(rec["values"], dict):
            if feature_name and feature_name in rec["values"]:
                vv = rec["values"][feature_name]
                if isinstance(vv, (int, float)):
                    return float(vv)
        return None

    for d in records:
        qid = None
        for k in ["query_id", "id", "request_id"]:
            v = d.get(k)
            if isinstance(v, str) and v in ids:
                qid = v
                break
        if qid is None:
            continue
        feature_name = d.get("feature") if isinstance(d.get("feature"), str) else None
        val = extract_value(d, feature_name)
        found.append((qid, val, d))
    return found


def verify_query_values_if_present(workdir, expected_map):
    found = find_query_records(workdir, expected_map)
    if not found:
        return 0
    for qid, val, rec in found:
        if val is None:
            continue
        exp = expected_map[qid]
        if exp is None:
            continue
        must(
            abs(val - exp) <= 1e-7 * max(1.0, abs(exp)),
            "查询 %s 的返回值为 %r，独立 oracle=%r" % (qid, val, exp),
        )
    return len(found)


def query_record_versions(workdir):
    records = read_workdir_records(workdir)
    out = []
    for d in records:
        qid = None
        for k in ["query_id", "id", "request_id"]:
            v = d.get(k)
            if isinstance(v, str) and (
                v.startswith("pre_")
                or v.startswith("during_")
                or v.startswith("commit_")
                or v.startswith("post_")
                or v.startswith("after_rollback_")
            ):
                qid = v
                break
        if qid is None:
            continue
        vers = []
        for k in ["version", "feature_version", "resolved_version", "served_version", "definition_version"]:
            if k in d:
                v = d[k]
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    vers.append(int(v))
                elif isinstance(v, str):
                    m = re.search(r"(\d+)", v)
                    if m:
                        vers.append(int(m.group(1)))
        if "versions" in d:
            v = d["versions"]
            if isinstance(v, list):
                for x in v:
                    if isinstance(x, (int, float)) and not isinstance(x, bool):
                        vers.append(int(x))
            elif isinstance(v, dict):
                for x in v.values():
                    if isinstance(x, (int, float)) and not isinstance(x, bool):
                        vers.append(int(x))
        out.append((qid, vers, d))
    return out


def assert_no_mixed_versions(workdir):
    for qid, vers, d in query_record_versions(workdir):
        must(
            len(set(vers)) <= 1,
            "请求 %s 出现混合版本: %r" % (qid, vers),
        )
        must(
            not bool(d.get("mixed_version", False))
            and not bool(d.get("mixed", False)),
            "请求 %s 标记为 mixed version" % qid,
        )


def extract_active_versions(obj):
    active = set()

    def parse_num(v):
        if isinstance(v, bool):
            return None
        if isinstance(v, (int, float)):
            n = int(v)
            if n in (1, 2):
                return n
        if isinstance(v, str):
            m = re.search(r"(?:^|[^0-9])([12])(?:$|[^0-9])", v)
            if m:
                return int(m.group(1))
            m = re.search(r"v([12])", v.lower())
            if m:
                return int(m.group(1))
        return None

    def walk(o, current_version=None):
        if isinstance(o, dict):
            cur_ver = current_version
            if "version" in o:
                pv = parse_num(o.get("version"))
                if pv is not None:
                    cur_ver = pv
            for k, v in o.items():
                lk = str(k).lower()
                if any(
                    x in lk
                    for x in [
                        "active_version",
                        "current_version",
                        "active_alias",
                        "current_alias",
                        "alias_version",
                        "serving_version",
                    ]
                ):
                    pv = parse_num(v)
                    if pv is not None:
                        active.add(pv)
                if lk in ("active", "is_active") and isinstance(v, bool) and v and cur_ver in (1, 2):
                    active.add(cur_ver)
                if lk in ("alias", "active_alias", "current_alias") and isinstance(v, (str, int, float)):
                    pv = parse_num(v)
                    if pv is not None:
                        active.add(pv)
                if lk in ("aliases", "alias_map") and isinstance(v, dict):
                    for av in v.values():
                        if isinstance(av, dict):
                            for subk in ("current", "active", "production", "serving_version", "version"):
                                if subk in av:
                                    pv = parse_num(av[subk])
                                    if pv is not None:
                                        active.add(pv)
                        else:
                            pv = parse_num(av)
                            if pv is not None:
                                active.add(pv)
                walk(v, cur_ver)
        elif isinstance(o, list):
            for v in o:
                walk(v, current_version)

    walk(obj)
    return active


def extract_status_strings(obj):
    out = []

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                lk = str(k).lower()
                if lk in (
                    "status",
                    "state",
                    "phase",
                    "outcome",
                    "result",
                    "action",
                    "switch_state",
                    "version_switch_state",
                ):
                    if isinstance(v, str):
                        out.append(v.lower())
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
        elif isinstance(o, str):
            out.append(o.lower())

    walk(obj)
    return out


def find_shadow_report(workdirs):
    found = False
    mismatch_positive = False
    mismatch_zero_or_match = False

    for wd in workdirs:
        for d in read_workdir_records(wd):
            for k, v in d.items():
                lk = str(k).lower()
                if "shadow" in lk:
                    found = True
                    if "mismatch" in lk:
                        if isinstance(v, bool):
                            if v:
                                mismatch_positive = True
                            else:
                                mismatch_zero_or_match = True
                        elif isinstance(v, (int, float)):
                            if float(v) > 0:
                                mismatch_positive = True
                            else:
                                mismatch_zero_or_match = True
                        elif isinstance(v, list):
                            if len(v) > 0:
                                mismatch_positive = True
                            else:
                                mismatch_zero_or_match = True
                        elif isinstance(v, str):
                            vl = v.lower()
                            if "0" in vl or "false" in vl or "match" in vl or "consistent" in vl:
                                mismatch_zero_or_match = True
                            if "mismatch" in vl and "0" not in vl:
                                mismatch_positive = True
                    if any(x in lk for x in ["match", "consistent", "parity"]):
                        if isinstance(v, bool):
                            if v:
                                mismatch_zero_or_match = True
                        elif isinstance(v, (int, float)):
                            if float(v) == 0:
                                mismatch_zero_or_match = True
                            elif "mismatch" in lk:
                                mismatch_positive = True
                if isinstance(v, str) and "shadow" in v.lower():
                    found = True
                    vl = v.lower()
                    if "mismatch" in vl:
                        mismatch_positive = True
                    if "match" in vl or "consistent" in vl:
                        mismatch_zero_or_match = True

        text = read_text_corpus(wd).lower()
        if "shadow" in text:
            found = True
        if "shadow" in text and ("mismatch" in text or "不一致" in text):
            for m in re.finditer(r"shadow[^\n]{0,120}", text):
                seg = m.group(0)
                if "mismatch" in seg or "不一致" in seg:
                    if re.search(r"mismatch\w*\s*[:=]\s*[1-9]", seg) or "不一致" in seg:
                        mismatch_positive = True
        if ("shadow" in text and ("match" in text or "一致" in text or "0 mismatch" in text)):
            mismatch_zero_or_match = True

    return found, mismatch_positive, mismatch_zero_or_match


def find_backfill_evidence(workdirs):
    for wd in workdirs:
        for d in read_workdir_records(wd):
            for k, v in d.items():
                lk = str(k).lower()
                if "backfill" in lk:
                    return True
                if isinstance(v, str) and "backfill" in v.lower():
                    return True
        if "backfill" in read_text_corpus(wd).lower():
            return True
    return False


def summary_version_state_info(state):
    active = extract_active_versions(state)
    statuses = extract_status_strings(state)
    if isinstance(state, str):
        statuses.append(state.lower())
    return active, " ".join(statuses)


def p95(vals):
    vals = sorted(float(v) for v in vals)
    if not vals:
        return 0.0
    idx = max(0, min(len(vals) - 1, int(math.ceil(0.95 * len(vals))) - 1))
    return vals[idx]


def test_package_import():
    env = os.environ.copy()
    env["PYTHONPATH"] = WORKSPACE
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-c", "import featflow"],
        cwd=WORKSPACE,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=30,
    )
    must(
        proc.returncode == 0,
        "无法 import featflow，stderr=%s" % (proc.stderr or "")[-500:],
    )
    help_ok = False
    for args in (["--help"], ["migrate", "--help"], ["replay", "--help"]):
        p = run_module(args, timeout=30)
        if p.returncode == 0:
            help_ok = True
            break
    must(help_ok, "featflow CLI 无可用帮助入口或命令未注册")


def migrate_candidate_registries():
    feats = [
        {
            "name": "cnt_w10",
            "version": 1,
            "aggregation": "count",
            "window": 10,
            "event_filter": None,
            "event_time_semantics": "event_time",
        },
        {
            "name": "sum_w20",
            "version": 1,
            "aggregation": "sum",
            "window": 20,
            "event_filter": None,
            "event_time_semantics": "event_time",
        },
    ]
    return [
        {"version": 1, "features": copy.deepcopy(feats)},
        {"schema_version": 1, "features": copy.deepcopy(feats)},
        {"registry_version": 1, "features": copy.deepcopy(feats)},
        copy.deepcopy(feats),
        {"version": 1, "feature_definitions": copy.deepcopy(feats)},
        {"schema_version": 1, "features": {f["name"]: f for f in feats}},
        {
            "version": 1,
            "features": [
                {
                    "name": f["name"],
                    "definition": {k: v for k, v in f.items() if k != "name"},
                    "active_alias": "current",
                }
                for f in feats
            ],
        },
    ]


def test_migrate_idempotent_and_error():
    global MIGRATED_REGISTRY
    reg_dir = temp_subdir("migrate")
    last_errors = []

    for idx, candidate in enumerate(migrate_candidate_registries()):
        path = os.path.join(reg_dir, "registry_%d.json" % idx)
        write_json(path, candidate)
        before = open(path, "rb").read()

        p1 = run_module(["migrate", "--registry", path, "--to", "2"], timeout=60)
        if p1.returncode != 0:
            last_errors.append("candidate %d rc=%s stderr=%s" % (idx, p1.returncode, p1.stderr[-200:]))
            continue
        raw1 = open(path, "rb").read()
        try:
            parsed1 = json.loads(raw1.decode("utf-8"))
        except Exception:
            last_errors.append("candidate %d 输出非 JSON" % idx)
            continue

        changed = raw1 != before
        has_v2 = "2" in json.dumps(parsed1)
        if not changed and not has_v2:
            last_errors.append("candidate %d 迁移后无变化且无版本 2" % idx)
            continue

        p2 = run_module(["migrate", "--registry", path, "--to", "2"], timeout=60)
        if p2.returncode != 0:
            last_errors.append("candidate %d 第二次迁移失败: %s" % (idx, p2.stderr[-200:]))
            continue
        raw2 = open(path, "rb").read()
        if raw2 != raw1:
            last_errors.append("candidate %d 连续迁移两次字节不一致" % idx)
            continue

        MIGRATED_REGISTRY = path
        break

    must(MIGRATED_REGISTRY is not None, "migrate --to 2 未找到可成功且幂等的 v1 注册表格式: " + " | ".join(last_errors))

    bad_path = os.path.join(reg_dir, "bad_registry.json")
    with open(bad_path, "w", encoding="utf-8") as f:
        f.write("{not valid json")
    bad_before = open(bad_path, "rb").read()
    pbad = run_module(["migrate", "--registry", bad_path, "--to", "2"], timeout=60)
    must(pbad.returncode != 0, "畸形注册表 migrate 应失败")
    must(bool((pbad.stderr or "").strip()), "畸形注册表 migrate 失败时 stderr 为空")
    must(open(bad_path, "rb").read() == bad_before, "migrate 失败时修改了注册表文件")


def find_feature_names(obj):
    names = []

    def add(x):
        if isinstance(x, str) and x and x not in names:
            names.append(x)

    def walk(o):
        if isinstance(o, dict):
            if "features" in o:
                f = o["features"]
                if isinstance(f, dict):
                    for k in f.keys():
                        if isinstance(k, str):
                            add(k)
                elif isinstance(f, list):
                    for entry in f:
                        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                            add(entry["name"])
                        elif isinstance(entry, str):
                            add(entry)
            if isinstance(o.get("name"), str) and any(
                k in o for k in ["aggregation", "agg", "window", "versions", "definition"]
            ):
                add(o["name"])
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(obj)
    return names


def clone_as_v2(entry):
    c = copy.deepcopy(entry)
    if isinstance(c, dict):
        c["version"] = 2
        if "version_id" in c:
            c["version_id"] = 2
        if "active" in c:
            c["active"] = False
        if "is_active" in c:
            c["is_active"] = False
        for k in ["active_alias", "alias", "current"]:
            if k in c and not isinstance(c[k], dict):
                c.pop(k, None)
    return c


def augment_registry_candidates(data, fname):
    candidates = [copy.deepcopy(data)]

    def add_candidate(obj):
        try:
            s = json.dumps(obj, sort_keys=True, ensure_ascii=False)
        except Exception:
            return
        for c in candidates:
            try:
                if json.dumps(c, sort_keys=True, ensure_ascii=False) == s:
                    return
            except Exception:
                pass
        candidates.append(obj)

    if isinstance(data, list):
        for entry in data:
            if isinstance(entry, dict) and entry.get("name") == fname:
                c = copy.deepcopy(data)
                c.append(clone_as_v2(entry))
                add_candidate(c)
                break

    if isinstance(data, dict):
        if isinstance(data.get("features"), list):
            for entry in data["features"]:
                if isinstance(entry, dict) and entry.get("name") == fname:
                    c = copy.deepcopy(data)
                    c["features"].append(clone_as_v2(entry))
                    add_candidate(c)
                    break

        if isinstance(data.get("features"), dict):
            entry = data["features"].get(fname)
            if isinstance(entry, dict):
                c1 = copy.deepcopy(data)
                e1 = c1["features"][fname]
                if isinstance(e1.get("versions"), dict):
                    vals = list(e1["versions"].values())
                    base = vals[0] if vals else e1
                    e1["versions"]["2"] = clone_as_v2(base)
                elif isinstance(e1.get("versions"), list):
                    base = e1["versions"][0] if e1["versions"] else e1
                    e1["versions"].append(clone_as_v2(base))
                else:
                    e1["versions"] = [clone_as_v2(e1)]
                add_candidate(c1)

        for container_key in ["feature_versions", "versions", "definitions"]:
            cont = data.get(container_key)
            if isinstance(cont, dict):
                c = copy.deepcopy(data)
                sub = c[container_key]
                if isinstance(sub.get(fname), list):
                    base = sub[fname][0] if sub[fname] else {"name": fname}
                    sub[fname].append(clone_as_v2(base))
                    add_candidate(c)
                elif isinstance(sub.get(fname), dict):
                    e = sub[fname]
                    if isinstance(e.get("versions"), list):
                        base = e["versions"][0] if e["versions"] else e
                        e["versions"].append(clone_as_v2(base))
                    elif isinstance(e.get("versions"), dict):
                        base = list(e["versions"].values())[0] if e["versions"] else e
                        e["versions"]["2"] = clone_as_v2(base)
                    else:
                        sub[fname] = [copy.deepcopy(e), clone_as_v2(e)]
                    add_candidate(c)
            elif isinstance(cont, list):
                c = copy.deepcopy(data)
                sub = c[container_key]
                for entry in sub:
                    if isinstance(entry, dict) and entry.get("name") == fname:
                        sub.append(clone_as_v2(entry))
                        add_candidate(c)
                        break

    return candidates


def test_switch_rollback_cli():
    must(MIGRATED_REGISTRY is not None, "依赖 migrate 检查失败")
    base_data = read_json(MIGRATED_REGISTRY)
    feature_names = find_feature_names(base_data)
    must(feature_names, "迁移后的注册表无法识别任何特征名")
    fname = feature_names[0]

    missing_before = open(MIGRATED_REGISTRY, "rb").read()
    pmiss = run_module(
        [
            "switch",
            "--registry",
            MIGRATED_REGISTRY,
            "--feature",
            "__definitely_missing_feature__",
            "--to-version",
            "99",
        ],
        timeout=60,
    )
    must(pmiss.returncode != 0, "switch 不存在特征应返回非零")
    must(bool((pmiss.stderr or "").strip()), "switch 失败时 stderr 为空")
    must(
        open(MIGRATED_REGISTRY, "rb").read() == missing_before,
        "switch 失败时修改了注册表",
    )

    p_roll_missing = run_module(
        [
            "rollback",
            "--registry",
            MIGRATED_REGISTRY,
            "--feature",
            "__definitely_missing_feature__",
        ],
        timeout=60,
    )
    must(p_roll_missing.returncode != 0, "rollback 不存在特征应返回非零")
    must(bool((p_roll_missing.stderr or "").strip()), "rollback 失败时 stderr 为空")
    must(
        open(MIGRATED_REGISTRY, "rb").read() == missing_before,
        "rollback 失败时修改了注册表",
    )

    work_dir = temp_subdir("switch_cli")
    candidates = augment_registry_candidates(base_data, fname)
    errors = []

    for idx, cand in enumerate(candidates):
        path = os.path.join(work_dir, "registry_candidate_%d.json" % idx)
        write_json(path, cand)
        before = open(path, "rb").read()

        ps = run_module(
            [
                "switch",
                "--registry",
                path,
                "--feature",
                fname,
                "--to-version",
                "2",
            ],
            timeout=60,
        )
        if ps.returncode != 0:
            errors.append("cand %d switch rc=%s %s" % (idx, ps.returncode, ps.stderr[-160:]))
            continue
        after_switch = open(path, "rb").read()
        if after_switch == before:
            errors.append("cand %d switch 成功但文件未变化" % idx)
            continue
        try:
            parsed_switch = json.loads(after_switch.decode("utf-8"))
        except Exception:
            errors.append("cand %d switch 后非 JSON" % idx)
            continue
        active_switch = extract_active_versions(parsed_switch)
        if active_switch and 2 not in active_switch:
            errors.append("cand %d switch 后 active=%r 不含 2" % (idx, active_switch))
            continue

        pr = run_module(
            ["rollback", "--registry", path, "--feature", fname],
            timeout=60,
        )
        if pr.returncode != 0:
            errors.append("cand %d rollback rc=%s %s" % (idx, pr.returncode, pr.stderr[-160:]))
            continue
        after_rollback = open(path, "rb").read()
        try:
            parsed_rollback = json.loads(after_rollback.decode("utf-8"))
        except Exception:
            errors.append("cand %d rollback 后非 JSON" % idx)
            continue
        active_rollback = extract_active_versions(parsed_rollback)
        if active_rollback:
            if 2 in active_rollback or 1 not in active_rollback:
                errors.append("cand %d rollback 后 active=%r" % (idx, active_rollback))
                continue
        elif after_rollback == after_switch:
            errors.append("cand %d rollback 无状态变化且无法解析 active version" % idx)
            continue
        return

    raise AssertionError("switch/rollback CLI 未找到可工作的注册表版本结构: " + " | ".join(errors))


def make_correctness_scenario():
    events, features, queries, expected, unique_count = generate_correctness_case()
    workdir = temp_subdir("correctness_wd")
    scenario_dir = temp_subdir("correctness_sc")
    path = make_scenario(
        scenario_dir,
        workdir,
        "correctness",
        events,
        features,
        queries,
        ticks=1400,
        allowed_lateness=20,
        extra={
            "event_delay_max": 10,
            "out_of_order_max_delay": 10,
            "watermark_tick": 1400,
            "verify_point_in_time": True,
            "verify_online_current": True,
            "query_cutoffs": sorted({q["cutoff"] for q in queries if q["mode"] == "point_in_time"}),
        },
    )
    return path, workdir, expected, unique_count


def test_correctness_and_boundaries():
    path, workdir, expected, unique_count = make_correctness_scenario()
    RUN_WORKDIRS["correctness"] = workdir
    _, summary = run_replay(path, workdir, "correctness", timeout=300)
    covered = verify_query_values_if_present(workdir, expected)
    must(
        covered > 0 or float(summary["parity_mismatches"]) == 0.0,
        "correctness 场景没有可核对的查询输出且 parity_mismatches 非零",
    )

    for d in read_workdir_records(workdir):
        for k in [
            "applied_unique_events",
            "processed_unique_events",
            "unique_applied_events",
            "unique_processed_events",
        ]:
            if k in d and isinstance(d[k], (int, float)) and not isinstance(d[k], bool):
                must(
                    int(d[k]) == unique_count,
                    "去重后应用事件数为 %r，期望 %d" % (d[k], unique_count),
                )


def make_late_case(corrected):
    events = [
        make_event("base_10", "e", 10, 10, "A", 5),
        make_event("base_20", "e", 20, 20, "A", 7),
        make_event("late_ok", "e", 40, 55, "A", 11),
        make_event("base_60", "e", 60, 60, "A", 3),
        make_event("late_bad", "e", 5, 90, "A", 13),
    ]
    events.sort(key=lambda e: (e["arrival_time"], e["event_id"]))
    features = [
        {
            "name": "late_cnt_200",
            "version": 1,
            "aggregation": "count",
            "window": 200,
            "event_filter": None,
            "event_time_semantics": "event_time",
            "group_by": "entity_id",
        },
        {
            "name": "late_sum_200",
            "version": 1,
            "aggregation": "sum",
            "window": 200,
            "event_filter": None,
            "event_time_semantics": "event_time",
            "group_by": "entity_id",
        },
    ]
    queries = [
        {
            "id": "late_cut20_%s" % f["name"],
            "feature": f["name"],
            "entity_id": "e",
            "cutoff": 20,
            "event_time_cutoff": 20,
            "query_time": 120,
            "mode": "point_in_time",
            "point_in_time": True,
        }
        for f in features
    ] + [
        {
            "id": "late_cut45_%s" % f["name"],
            "feature": f["name"],
            "entity_id": "e",
            "cutoff": 45,
            "event_time_cutoff": 45,
            "query_time": 120,
            "mode": "point_in_time",
            "point_in_time": True,
        }
        for f in features
    ] + [
        {
            "id": "late_current_%s" % f["name"],
            "feature": f["name"],
            "entity_id": "e",
            "cutoff": 110,
            "event_time_cutoff": 110,
            "query_time": 130,
            "mode": "current",
            "current": True,
        }
        for f in features
    ]

    accepted_events = [e for e in events if e["event_id"] != "late_bad"]
    if corrected:
        accepted_events = list(events)
    accepted_events = dedup_events(accepted_events)
    feature_map = {f["name"]: f for f in features}
    expected = {
        q["id"]: oracle_value(accepted_events, feature_map[q["feature"]], q["entity_id"], q["cutoff"])
        for q in queries
    }

    workdir = temp_subdir("late_corr_wd" if corrected else "late_raw_wd")
    scenario_dir = temp_subdir("late_sc")
    extra = {
        "allowed_lateness": 20,
        "allowed_lateness_ticks": 20,
        "late_event_corrections": (
            [{"action": "apply", "event_id": "late_bad"}] if corrected else []
        ),
        "quarantine_corrections": (
            [{"action": "apply", "event_id": "late_bad"}] if corrected else []
        ),
        "late_corrections": (
            [{"action": "apply_quarantined", "event_id": "late_bad"}] if corrected else []
        ),
        "corrections": (
            [{"action": "apply_quarantined", "event_id": "late_bad"}] if corrected else []
        ),
        "quarantine_actions": (
            [{"action": "apply", "event_id": "late_bad"}] if corrected else []
        ),
        "operations": (
            [{"type": "correct_quarantined_event", "event_id": "late_bad"}]
            if corrected
            else []
        ),
    }
    path = make_scenario(
        scenario_dir,
        workdir,
        "late_corrected" if corrected else "late_uncorrected",
        events,
        features,
        queries,
        ticks=150,
        allowed_lateness=20,
        extra=extra,
    )
    return path, workdir, expected


def test_late_quarantine_and_correction():
    raw_path, raw_wd, raw_expected = make_late_case(False)
    RUN_WORKDIRS["late_raw"] = raw_wd
    _, raw_summary = run_replay(raw_path, raw_wd, "late_uncorrected", timeout=120)
    must(
        float(raw_summary["quarantined_late_events"]) >= 1.0,
        "超迟到事件未计入 quarantined_late_events",
    )
    corpus = read_text_corpus(raw_wd)
    must("late_bad" in corpus, "迟到隔离记录中找不到超迟到事件 event_id=late_bad")
    verify_query_values_if_present(raw_wd, raw_expected)

    corr_path, corr_wd, corr_expected = make_late_case(True)
    RUN_WORKDIRS["late_corrected"] = corr_wd
    _, corr_summary = run_replay(corr_path, corr_wd, "late_corrected", timeout=120)
    verify_query_values_if_present(corr_wd, corr_expected)
    must(
        float(corr_summary["quarantined_late_events"]) >= 1.0,
        "隔离记录计数在修正后消失，无法审计",
    )


def make_crash_case(fault_point):
    events = []
    for t in range(1, 121):
        events.append(
            make_event(
                "crash_%03d" % t,
                "e%d" % (t % 4),
                t,
                t + (t % 3),
                ["A", "B"][t % 2],
                (t * 7) % 23 + 1,
            )
        )
    rng = random.Random(77)
    for i in range(20):
        dup = copy.deepcopy(events[rng.randrange(len(events))])
        events.append(dup)
    events.sort(key=lambda e: (e["arrival_time"], e["event_id"]))

    features = [
        {
            "name": "cr_cnt_15",
            "version": 1,
            "aggregation": "count",
            "window": 15,
            "event_filter": None,
            "event_time_semantics": "event_time",
            "group_by": "entity_id",
        },
        {
            "name": "cr_sum_30",
            "version": 1,
            "aggregation": "sum",
            "window": 30,
            "event_filter": None,
            "event_time_semantics": "event_time",
            "group_by": "entity_id",
        },
        {
            "name": "cr_max_30",
            "version": 1,
            "aggregation": "max",
            "window": 30,
            "event_filter": None,
            "event_time_semantics": "event_time",
            "group_by": "entity_id",
        },
        {
            "name": "cr_last_15",
            "version": 1,
            "aggregation": "last",
            "window": 15,
            "event_filter": None,
            "event_time_semantics": "event_time",
            "group_by": "entity_id",
        },
    ]
    queries = []
    unique_events = dedup_events(events)
    fmap = {f["name"]: f for f in features}
    expected = {}
    for idx, cutoff in enumerate([20, 40, 60, 80, 100, 120]):
        for ent in ["e0", "e1", "e2", "e3"]:
            for f in features:
                qid = "q_%s_%s_%d" % (f["name"], ent, cutoff)
                queries.append(
                    {
                        "id": qid,
                        "feature": f["name"],
                        "entity_id": ent,
                        "cutoff": cutoff,
                        "event_time_cutoff": cutoff,
                        "query_time": cutoff + 25,
                        "mode": "point_in_time" if cutoff < 120 else "current",
                        "point_in_time": cutoff < 120,
                        "current": cutoff == 120,
                    }
                )
                expected[qid] = oracle_value(unique_events, fmap[f["name"]], ent, cutoff)

    workdir = temp_subdir("crash_wd")
    scenario_dir = temp_subdir("crash_sc")
    faults = [fault_point] if fault_point else []
    extra = {
        "fault_point": fault_point,
        "fault_stage": fault_point,
        "kill_at": fault_point,
        "faults": faults,
        "kill_points": faults,
        "fault_injection": (
            {"type": "sigkill", "stage": fault_point} if fault_point else None
        ),
        "checkpoint_interval": 5,
        "checkpoint_every": 5,
        "resume": True,
        "recover_after_sigkill": True,
    }
    path = make_scenario(
        scenario_dir,
        workdir,
        "crash_" + (fault_point or "clean").replace("/", "_"),
        events,
        features,
        queries,
        ticks=140,
        allowed_lateness=20,
        extra=extra,
    )
    return path, workdir, expected


def test_crash_recovery():
    clean_path, clean_wd, clean_expected = make_crash_case(None)
    RUN_WORKDIRS["crash_clean"] = clean_wd
    _, clean_summary = run_replay(clean_path, clean_wd, "crash_clean", timeout=180)
    verify_query_values_if_present(clean_wd, clean_expected)
    clean_checksums = collect_checksums(clean_wd)
    must(clean_checksums, "无故障运行未输出任何最终状态校验和/摘要")
    assert_no_mixed_versions(clean_wd)

    fault_points = [
        "after_state_update_before_checkpoint",
        "before_snapshot_temp_write_complete",
        "after_checkpoint_commit_before_confirm",
    ]
    for fp in fault_points:
        path, wd, expected = make_crash_case(fp)
        RUN_WORKDIRS["crash_" + fp] = wd
        _, summary = run_replay(path, wd, "crash_" + fp, timeout=180)
        verify_query_values_if_present(wd, expected)
        cs = collect_checksums(wd)
        common, key = checksum_common(clean_checksums, cs)
        must(
            common,
            "故障点 %s 的最终状态校验和与无故障运行不一致；clean=%r fault=%r"
            % (fp, clean_checksums, cs),
        )
        must(
            float(summary["parity_mismatches"]) == 0.0,
            "故障点 %s 恢复后 parity_mismatches 非零" % fp,
        )


def tier_features(prefix="f"):
    return [
        {
            "name": "%s%d" % (prefix, i),
            "version": 1,
            "aggregation": "count",
            "window": 10,
            "event_filter": None,
            "event_time_semantics": "event_time",
            "group_by": "entity_id",
        }
        for i in range(12)
    ]


def make_tier_case(shift):
    total_ticks = 400 if shift else 200
    events = [
        make_event("tier_ev_%03d" % t, "e0", t, t, "A", (t % 17) + 1)
        for t in range(1, total_ticks + 1)
    ]
    features = tier_features("f")
    queries = []
    cold = ["f%d" % i for i in range(2, 12)]
    if not shift:
        hot = ["f0", "f1"]
        for tick in range(10, 200):
            for fname in hot:
                queries.append(
                    {
                        "id": "tier_%s_%d" % (fname, tick),
                        "feature": fname,
                        "entity_id": "e0",
                        "cutoff": tick,
                        "event_time_cutoff": tick,
                        "query_time": tick,
                        "mode": "current",
                        "current": True,
                    }
                )
            if tick % 25 == 10:
                for fname in cold:
                    queries.append(
                        {
                            "id": "tier_%s_%d" % (fname, tick),
                            "feature": fname,
                            "entity_id": "e0",
                            "cutoff": tick,
                            "event_time_cutoff": tick,
                            "query_time": tick,
                            "mode": "current",
                            "current": True,
                        }
                    )
        schedule = [
            {
                "start_tick": 10,
                "end_tick": 199,
                "hot_features": hot,
                "cold_features": cold,
                "hot_interval": 1,
                "cold_interval": 25,
            }
        ]
    else:
        hot1 = ["f0", "f1"]
        hot2 = ["f2", "f3"]
        for tick in range(10, 400):
            hot = hot1 if tick < 200 else hot2
            for fname in hot:
                queries.append(
                    {
                        "id": "tier_%s_%d" % (fname, tick),
                        "feature": fname,
                        "entity_id": "e0",
                        "cutoff": tick,
                        "event_time_cutoff": tick,
                        "query_time": tick,
                        "mode": "current",
                        "current": True,
                    }
                )
            if tick % 25 == 10:
                for fname in ["f%d" % i for i in range(12) if "f%d" % i not in hot]:
                    queries.append(
                        {
                            "id": "tier_%s_%d" % (fname, tick),
                            "feature": fname,
                            "entity_id": "e0",
                            "cutoff": tick,
                            "event_time_cutoff": tick,
                            "query_time": tick,
                            "mode": "current",
                            "current": True,
                        }
                    )
        schedule = [
            {
                "start_tick": 10,
                "end_tick": 199,
                "hot_features": hot1,
                "cold_features": ["f%d" % i for i in range(2, 12)],
                "hot_interval": 1,
                "cold_interval": 25,
            },
            {
                "start_tick": 200,
                "end_tick": 399,
                "hot_features": hot2,
                "cold_features": ["f0", "f1"] + ["f%d" % i for i in range(4, 12)],
                "hot_interval": 1,
                "cold_interval": 25,
            },
        ]

    final_tick = total_ticks - 1
    for f in features:
        queries.append(
            {
                "id": "final_tier_%s" % f["name"],
                "feature": f["name"],
                "entity_id": "e0",
                "cutoff": final_tick,
                "event_time_cutoff": final_tick,
                "query_time": final_tick + 5,
                "mode": "current",
                "current": True,
            }
        )

    unique_events = dedup_events(events)
    fmap = {f["name"]: f for f in features}
    expected = {
        q["id"]: oracle_value(unique_events, fmap[q["feature"]], q["entity_id"], q["cutoff"])
        for q in queries
    }

    workdir = temp_subdir("tier_shift_wd" if shift else "tier_stable_wd")
    scenario_dir = temp_subdir("tier_sc")
    extra = {
        "access_schedule": schedule,
        "access_pattern": {
            "phases": schedule,
            "hot_features": schedule[-1]["hot_features"],
            "cold_features": schedule[-1]["cold_features"],
        },
        "tiering": {
            "enabled": True,
            "cooldown_ticks": 30,
            "hysteresis": 0.2,
            "min_stat_windows": 3,
            "stable_windows": 3,
            "hot_latency_target_ticks": 5,
        },
        "cooldown_ticks": 30,
        "min_dwell_ticks": 10,
        "hysteresis": 0.2,
        "hot_latency_target_ticks": 5,
        "latency_target_ticks": 5,
        "compute_budget": 2500,
        "work_budget": 2500,
        "memory_limit": 10000,
        "max_pending_events": 10000,
        "pending_limit": 10000,
        "access_shift_tick": 200 if shift else None,
    }
    path = make_scenario(
        scenario_dir,
        workdir,
        "tier_shift" if shift else "tier_stable",
        events,
        features,
        queries,
        ticks=total_ticks + 20,
        allowed_lateness=20,
        extra=extra,
    )
    return path, workdir, expected, total_ticks


def test_tiering_stable_and_adaptation():
    stable_path, stable_wd, stable_expected, _ = make_tier_case(False)
    RUN_WORKDIRS["tier_stable"] = stable_wd
    _, stable_summary = run_replay(stable_path, stable_wd, "tier_stable", timeout=300)
    verify_query_values_if_present(stable_wd, stable_expected)

    baseline = float(stable_summary["baseline_work_units"])
    work = float(stable_summary["work_units"])
    must(baseline > 0, "tier_stable baseline_work_units 必须大于 0")
    must(
        work <= 0.4 * baseline + 1e-9,
        "tier_stable work_units=%r 超过全量基线 %r 的 40%%" % (work, baseline),
    )
    must(
        float(stable_summary["hot_latency_ticks_p95"]) <= 5.0 + 1e-9,
        "tier_stable 热特征延迟 p95=%r 超过 5 ticks"
        % stable_summary["hot_latency_ticks_p95"],
    )

    fn = ["f%d" % i for i in range(12)]
    transitions, states, evidence_pairs = extract_tier_records([stable_wd], fn)
    must(transitions, "tier_stable 未在指标中记录任何层级切换")
    final_tiers = final_tiers_from_records(transitions, states)
    hot_final = {f for f, t in final_tiers.items() if t == "hot"}
    must(
        hot_final == {"f0", "f1"},
        "tier_stable 最终热路径特征=%r，期望 {'f0','f1'}" % sorted(hot_final),
    )
    for f in fn:
        if f not in ("f0", "f1"):
            must(
                final_tiers.get(f) != "hot",
                "低频特征 %s 仍留在热路径" % f,
            )

    must(len(transitions) <= 30, "tier_stable 层级切换总数过多: %d" % len(transitions))
    late_transitions = [t for t in transitions if t["tick"] is not None and t["tick"] >= 60]
    must(
        len(late_transitions) <= 12,
        "稳定访问段内层级切换未受控，切换数=%d" % len(late_transitions),
    )

    by_feature = {}
    for tr in transitions:
        must(tr["tick"] is not None, "层级切换记录缺少 tick，无法验证冷却约束")
        by_feature.setdefault(tr["feature"], []).append(tr)
        if not tr["reason"]:
            must(
                (tr["feature"], tr["tick"]) in evidence_pairs,
                "特征 %s 在 tick %s 的层级切换缺少决策依据/证据" % (tr["feature"], tr["tick"]),
            )
    for f, items in by_feature.items():
        items.sort(key=lambda x: x["tick"])
        for i in range(1, len(items)):
            gap = items[i]["tick"] - items[i - 1]["tick"]
            must(
                gap >= 29.999,
                "特征 %s 两次层级切换间隔 %.3f 小于配置冷却 30 ticks" % (f, gap),
            )

    shift_path, shift_wd, shift_expected, total_ticks = make_tier_case(True)
    RUN_WORKDIRS["tier_shift"] = shift_wd
    _, shift_summary = run_replay(shift_path, shift_wd, "tier_shift", timeout=360)
    verify_query_values_if_present(shift_wd, shift_expected)
    must(
        float(shift_summary["hot_latency_ticks_p95"]) <= 5.0 + 1e-9,
        "tier_shift 热特征延迟 p95 超过 5 ticks",
    )

    transitions2, states2, evidence2 = extract_tier_records([shift_wd], fn)
    must(transitions2, "tier_shift 未记录层级切换证据")
    final2 = final_tiers_from_records(transitions2, states2)
    hot2 = {f for f, t in final2.items() if t == "hot"}
    must(
        hot2 == {"f2", "f3"},
        "访问模式转移后最终热路径=%r，期望 {'f2','f3'}" % sorted(hot2),
    )
    for f in ["f2", "f3"]:
        relevant = [tr for tr in transitions2 if tr["feature"] == f and tr["tier"] == "hot"]
        must(relevant, "转移后的热特征 %s 没有晋升记录" % f)
        best_tick = max(tr["tick"] for tr in relevant if tr["tick"] is not None)
        must(
            best_tick <= total_ticks - 20,
            "特征 %s 在有限周期内未完成重新分层，最后晋升 tick=%s" % (f, best_tick),
        )
        reasons_ok = any(
            tr["reason"] or (tr["feature"], tr["tick"]) in evidence2
            for tr in relevant
        )
        must(reasons_ok, "特征 %s 的重新分层没有记录决策依据" % f)
    for f in ["f0", "f1"]:
        must(final2.get(f) != "hot", "访问转移后旧热特征 %s 未降级" % f)


def make_burst_case():
    total_ticks = 200
    burst_start, burst_end = 80, 120
    events = []
    for t in range(1, total_ticks + 1):
        mult = 5 if burst_start <= t <= burst_end else 1
        for k in range(mult):
            events.append(
                make_event(
                    "burst_%03d_%d" % (t, k),
                    "e%d" % ((t + k) % 4),
                    t,
                    t,
                    "A",
                    ((t * 3 + k * 7) % 31) + 1,
                )
            )

    features = tier_features("f")
    queries = []
    cold = ["f%d" % i for i in range(2, 12)]
    for tick in range(10, total_ticks):
        for fname in ["f0", "f1"]:
            queries.append(
                {
                    "id": "burst_hot_%s_%d" % (fname, tick),
                    "feature": fname,
                    "entity_id": "e0",
                    "cutoff": tick,
                    "event_time_cutoff": tick,
                    "query_time": tick,
                    "mode": "current",
                    "current": True,
                }
            )
        if tick % 20 == 10:
            for fname in cold:
                queries.append(
                    {
                        "id": "burst_cold_%s_%d" % (fname, tick),
                        "feature": fname,
                        "entity_id": "e0",
                        "cutoff": tick,
                        "event_time_cutoff": tick,
                        "query_time": tick,
                        "mode": "current",
                        "current": True,
                    }
                )
    for f in features:
        queries.append(
            {
                "id": "burst_final_%s" % f["name"],
                "feature": f["name"],
                "entity_id": "e0",
                "cutoff": total_ticks - 1,
                "event_time_cutoff": total_ticks - 1,
                "query_time": total_ticks + 20,
                "mode": "current",
                "current": True,
            }
        )

    unique_events = dedup_events(events)
    fmap = {f["name"]: f for f in features}
    expected = {
        q["id"]: oracle_value(unique_events, fmap[q["feature"]], q["entity_id"], q["cutoff"])
        for q in queries
    }

    workdir = temp_subdir("burst_wd")
    scenario_dir = temp_subdir("burst_sc")
    memory_limit = 20
    extra = {
        "burst": {
            "start_tick": burst_start,
            "end_tick": burst_end,
            "rate_multiplier": 5,
            "multiplier": 5,
        },
        "event_burst": {
            "start_tick": burst_start,
            "end_tick": burst_end,
            "rate_multiplier": 5,
        },
        "burst_rate_multiplier": 5,
        "burst_start_tick": burst_start,
        "burst_end_tick": burst_end,
        "memory_limit": memory_limit,
        "pending_limit": memory_limit,
        "max_pending_events": memory_limit,
        "queue_limit": memory_limit,
        "bounded_queue": {"max_pending_events": memory_limit},
        "compute_budget": 900,
        "work_budget": 900,
        "hot_latency_target_ticks": 5,
        "latency_target_ticks": 5,
        "tiering": {
            "enabled": True,
            "cooldown_ticks": 30,
            "hysteresis": 0.2,
            "hot_latency_target_ticks": 5,
            "budget_limit": 900,
            "max_pending_events": memory_limit,
        },
        "access_schedule": [
            {
                "start_tick": 10,
                "end_tick": total_ticks - 1,
                "hot_features": ["f0", "f1"],
                "cold_features": cold,
                "hot_interval": 1,
                "cold_interval": 20,
            }
        ],
        "backpressure": True,
        "prioritize_hot_features": True,
    }
    path = make_scenario(
        scenario_dir,
        workdir,
        "burst",
        events,
        features,
        queries,
        ticks=total_ticks + 20,
        allowed_lateness=20,
        extra=extra,
    )
    return path, workdir, expected, memory_limit


def pending_values_from_records(workdir):
    vals = []
    seq = 0
    for d in read_workdir_records(workdir):
        seq += 1
        tick = None
        for k in ["tick", "time", "sim_tick", "timestamp"]:
            if isinstance(d.get(k), (int, float)) and not isinstance(d.get(k), bool):
                tick = float(d[k])
                break
        for k, v in d.items():
            lk = str(k).lower()
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                continue
            if (
                ("pending" in lk or "queue_depth" in lk or "queued_events" in lk)
                and not lk.startswith("max_")
                and "limit" not in lk
                and "cap" not in lk
                and "target" not in lk
            ):
                vals.append((tick if tick is not None else float(seq), float(v)))
    vals.sort(key=lambda x: x[0])
    return vals


def test_burst_backpressure():
    path, workdir, expected, memory_limit = make_burst_case()
    RUN_WORKDIRS["burst"] = workdir
    _, summary = run_replay(path, workdir, "burst", timeout=300)
    verify_query_values_if_present(workdir, expected)

    max_pending = float(summary["max_pending_events"])
    must(
        max_pending <= memory_limit + 1e-9,
        "突发期间 max_pending_events=%r 超过上限 %d" % (max_pending, memory_limit),
    )
    must(
        float(summary["hot_latency_ticks_p95"]) <= 5.0 + 1e-9,
        "突发期间热特征 p95=%r 超过 5 ticks" % summary["hot_latency_ticks_p95"],
    )
    must(
        float(summary["parity_mismatches"]) == 0.0,
        "突发恢复后 parity_mismatches 非零",
    )

    pending_vals = pending_values_from_records(workdir)
    must(pending_vals, "未找到待处理量/队列深度指标，无法确认积压最终排空")
    final_pending = pending_vals[-1][1]
    must(
        abs(final_pending) <= 1e-9,
        "突发结束后待处理量为 %r，未最终排空" % final_pending,
    )

    corpus = read_text_corpus(workdir).lower()
    pressure_terms = [
        "backpressure",
        "pressure",
        "throttle",
        "budget_exhaust",
        "overload",
        "queue_limit",
        "shed",
        "defer",
        "限流",
        "背压",
    ]
    recovery_terms = [
        "recovery",
        "recover",
        "drain",
        "catch_up",
        "catchup",
        "resume",
        "replay_backlog",
        "恢复",
        "补算",
    ]
    must(
        any(t in corpus for t in pressure_terms),
        "指标中找不到压力/背压决策证据",
    )
    must(
        any(t in corpus for t in recovery_terms),
        "指标中找不到恢复/补算决策证据",
    )


def make_version_case(v2_window=10, rollback=False, fault_point=None, resume=False):
    events = [
        make_event("ver_%03d" % t, "e0", t, t, "A", (t % 9) + 1)
        for t in range(1, 121)
    ]
    feature_v1 = {
        "name": "risk",
        "version": 1,
        "aggregation": "count",
        "window": 10,
        "event_filter": None,
        "event_time_semantics": "event_time",
        "group_by": "entity_id",
        "active_alias": "current",
        "active": True,
    }
    feature_v2 = {
        "name": "risk",
        "version": 2,
        "aggregation": "count",
        "window": v2_window,
        "event_filter": None,
        "event_time_semantics": "event_time",
        "group_by": "entity_id",
        "active": False,
        "implementation": "v2",
    }
    features = [feature_v1, feature_v2]

    query_ticks_pre = [25, 30, 35, 40, 45, 50]
    query_ticks_during = [55, 60, 65, 70, 75]
    commit_ticks = [79, 80, 81]
    post_ticks = [83, 85, 90, 95]
    after_rollback_ticks = [92, 94, 96, 98] if rollback else []

    queries = []
    for tick in query_ticks_pre:
        queries.append(
            {
                "id": "pre_%d" % tick,
                "feature": "risk",
                "entity_id": "e0",
                "cutoff": tick,
                "event_time_cutoff": tick,
                "query_time": tick,
                "mode": "current",
                "current": True,
            }
        )
    for tick in query_ticks_during:
        queries.append(
            {
                "id": "during_%d" % tick,
                "feature": "risk",
                "entity_id": "e0",
                "cutoff": tick,
                "event_time_cutoff": tick,
                "query_time": tick,
                "mode": "current",
                "current": True,
            }
        )
    for tick in commit_ticks:
        queries.append(
            {
                "id": "commit_%d" % tick,
                "feature": "risk",
                "entity_id": "e0",
                "cutoff": tick,
                "event_time_cutoff": tick,
                "query_time": tick,
                "mode": "current",
                "current": True,
            }
        )
    for tick in post_ticks:
        if rollback and tick >= 92:
            continue
        queries.append(
            {
                "id": "post_%d" % tick,
                "feature": "risk",
                "entity_id": "e0",
                "cutoff": tick,
                "event_time_cutoff": tick,
                "query_time": tick,
                "mode": "current",
                "current": True,
            }
        )
    for tick in after_rollback_ticks:
        queries.append(
            {
                "id": "after_rollback_%d" % tick,
                "feature": "risk",
                "entity_id": "e0",
                "cutoff": tick,
                "event_time_cutoff": tick,
                "query_time": tick,
                "mode": "current",
                "current": True,
            }
        )

    unique_events = dedup_events(events)
    expected = {
        q["id"]: oracle_value(unique_events, feature_v1, q["entity_id"], q["cutoff"])
        for q in queries
    }

    operations = [
        {"type": "register_version", "feature": "risk", "version": 2, "at_tick": 52},
        {"type": "backfill_version", "feature": "risk", "version": 2, "start_tick": 53},
        {"type": "shadow_compare", "feature": "risk", "version": 2, "at_tick": 78},
        {
            "type": "switch_alias",
            "feature": "risk",
            "to_version": 2,
            "at_tick": 80,
            "atomic": True,
        },
    ]
    if rollback:
        operations.append(
            {"type": "rollback", "feature": "risk", "at_tick": 90}
        )

    workdir = temp_subdir("version_wd")
    scenario_dir = temp_subdir("version_sc")
    fault_aliases = []
    if fault_point:
        fault_aliases = [fault_point]

    extra = {
        "feature_versions": {
            "risk": [
                copy.deepcopy(feature_v1),
                copy.deepcopy(feature_v2),
            ]
        },
        "version_switch": {
            "feature": "risk",
            "from_version": 1,
            "to_version": 2,
            "backfill_start_tick": 53,
            "shadow_compare_tick": 78,
            "switch_tick": 80,
            "at_tick": 80,
            "require_shadow_match": True,
            "atomic": True,
            "rollback_tick": 90 if rollback else None,
            "rollback": rollback,
        },
        "version_switch_schedule": {
            "feature": "risk",
            "backfill_start_tick": 53,
            "shadow_tick": 78,
            "switch_tick": 80,
            "rollback_tick": 90 if rollback else None,
        },
        "operations": operations,
        "shadow_comparison": {"enabled": True, "require_match": True},
        "require_shadow_match": True,
        "rollback": {"enabled": bool(rollback), "at_tick": 90, "feature": "risk"},
        "rollback_after_switch": bool(rollback),
        "fault_point": fault_point,
        "fault_stage": fault_point,
        "kill_at": fault_point,
        "faults": fault_aliases,
        "kill_points": fault_aliases,
        "resume": bool(resume),
        "backfill_resumable": True,
        "query_isolation_per_request": True,
    }

    path = make_scenario(
        scenario_dir,
        workdir,
        "version_" + ("rollback" if rollback else ("mismatch" if v2_window != 10 else "switch"))
        + ("_" + fault_point if fault_point else ""),
        events,
        features,
        queries,
        ticks=115,
        allowed_lateness=20,
        extra=extra,
    )
    return path, workdir, expected


def check_old_query_latency(workdir, summary):
    pre_lat = []
    during_lat = []
    for d in read_workdir_records(workdir):
        qid = None
        for k in ["query_id", "id", "request_id"]:
            v = d.get(k)
            if isinstance(v, str) and (v.startswith("pre_") or v.startswith("during_")):
                qid = v
                break
        if qid is None:
            continue
        lat = None
        for k in ["latency_ticks", "latency", "age_ticks", "result_age", "result_age_ticks"]:
            if isinstance(d.get(k), (int, float)) and not isinstance(d.get(k), bool):
                lat = float(d[k])
                break
        if lat is None:
            continue
        if qid.startswith("pre_"):
            pre_lat.append(lat)
        else:
            during_lat.append(lat)
    if pre_lat and during_lat:
        p_before = p95(pre_lat)
        p_during = p95(during_lat)
        must(
            p_during <= max(5.0, p_before + 2.0),
            "后台回填期间旧版本查询延迟 p95=%r，明显高于回填前 %r" % (p_during, p_before),
        )


def test_version_evolution():
    # 1) 影子一致后切换
    path, wd, expected = make_version_case(v2_window=10)
    RUN_WORKDIRS["version_switch"] = wd
    _, summary = run_replay(path, wd, "version_switch", timeout=240)
    verify_query_values_if_present(wd, expected)
    assert_no_mixed_versions(wd)
    active, status = summary_version_state_info(summary["version_switch_state"])
    must(
        (2 in active) or ("switch" in status and "fail" not in status and "block" not in status),
        "影子一致后 version_switch_state 未表现为已切换到版本 2: active=%r status=%s"
        % (active, status),
    )
    if active:
        must(1 not in active or 2 in active, "切换后仍报告旧版本唯一生效")
    found, pos, zero = find_shadow_report([wd])
    must(found, "版本切换场景未生成影子比对报告")
    must(not pos and zero, "影子一致场景报告存在正向 mismatch 或缺少一致结论")
    must(find_backfill_evidence([wd]), "版本场景缺少回填进度证据")
    check_old_query_latency(wd, summary)

    post_versions = []
    for qid, vers, d in query_record_versions(wd):
        if qid.startswith("post_") and vers:
            post_versions.extend(vers)
    if post_versions:
        must(all(v == 2 for v in post_versions), "切换后新查询未全部得到版本 2: %r" % post_versions)

    # 2) 回退
    rb_path, rb_wd, rb_expected = make_version_case(v2_window=10, rollback=True)
    RUN_WORKDIRS["version_rollback"] = rb_wd
    _, rb_summary = run_replay(rb_path, rb_wd, "version_rollback", timeout=240)
    verify_query_values_if_present(rb_wd, rb_expected)
    assert_no_mixed_versions(rb_wd)
    rb_active, rb_status = summary_version_state_info(rb_summary["version_switch_state"])
    must(
        (1 in rb_active and 2 not in rb_active)
        or ("rollback" in rb_status or "rolled" in rb_status or "revert" in rb_status),
        "rollback 后版本状态未恢复旧版本: active=%r status=%s" % (rb_active, rb_status),
    )
    if rb_active:
        must(2 not in rb_active, "rollback 后 active version 仍包含 2")
    rb_versions = []
    for qid, vers, d in query_record_versions(rb_wd):
        if qid.startswith("after_rollback_") and vers:
            rb_versions.extend(vers)
    if rb_versions:
        must(all(v == 1 for v in rb_versions), "rollback 后查询未得到版本 1: %r" % rb_versions)

    # 3) 影子不一致时必须阻止切换
    bad_path, bad_wd, bad_expected = make_version_case(v2_window=3)
    RUN_WORKDIRS["version_mismatch"] = bad_wd
    _, bad_summary = run_replay(bad_path, bad_wd, "version_shadow_mismatch", timeout=240)
    verify_query_values_if_present(bad_wd, bad_expected)
    assert_no_mixed_versions(bad_wd)
    bad_active, bad_status = summary_version_state_info(bad_summary["version_switch_state"])
    must(2 not in bad_active, "影子比对不一致却仍切换到版本 2: %r" % bad_active)
    must(
        any(
            x in bad_status
            for x in ["block", "mismatch", "pending", "reject", "old", "unchanged", "v1", "version_1"]
        )
        or (1 in bad_active and 2 not in bad_active),
        "影子不一致后的 version_switch_state 未表明阻止/保持旧版本: %s" % bad_status,
    )
    found_bad, pos_bad, zero_bad = find_shadow_report([bad_wd])
    must(found_bad, "影子不一致场景未生成影子比对报告")
    must(pos_bad, "影子不一致场景未记录正向 mismatch 报告")

    # 4) 切换前/提交中杀进程恢复
    for fp in ["before_version_switch", "during_version_switch_commit"]:
        cp, cwd, cexp = make_version_case(v2_window=10, fault_point=fp)
        RUN_WORKDIRS["version_" + fp] = cwd
        _, csum = run_replay(cp, cwd, "version_" + fp, timeout=240)
        verify_query_values_if_present(cwd, cexp)
        assert_no_mixed_versions(cwd)
        ca, cs = summary_version_state_info(csum["version_switch_state"])
        if ca:
            must(
                ca in ({1}, {2}),
                "切换故障 %s 恢复后不是单一完整版本: active=%r" % (fp, ca),
            )
        else:
            must(
                any(x in cs for x in ["old", "new", "recover", "1", "2"]),
                "切换故障 %s 恢复后无法确定完整版本状态: %s" % (fp, cs),
            )
        for qid, vers, d in query_record_versions(cwd):
            must(len(set(vers)) <= 1, "故障恢复后请求 %s 混合版本 %r" % (qid, vers))

    # 5) 回填中断后续跑，且重复执行不重复计数
    bp, bwd, bexp = make_version_case(
        v2_window=10,
        fault_point="during_backfill",
        resume=True,
    )
    RUN_WORKDIRS["version_backfill_resume"] = bwd
    _, bsum = run_replay(bp, bwd, "version_backfill_resume", timeout=240)
    verify_query_values_if_present(bwd, bexp)
    ba, bs = summary_version_state_info(bsum["version_switch_state"])
    must(
        (2 in ba) or ("switch" in bs and "fail" not in bs and "block" not in bs),
        "回填中断续跑后未完成新版本切换: active=%r status=%s" % (ba, bs),
    )

    # 再次用同一 workdir 重放，验证幂等/不重复计数
    _, bsum2 = run_replay(bp, bwd, "version_backfill_rerun", timeout=240)
    verify_query_values_if_present(bwd, bexp)
    ba2, bs2 = summary_version_state_info(bsum2["version_switch_state"])
    must(
        (2 in ba2) or ("switch" in bs2 and "fail" not in bs2 and "block" not in bs2),
        "回填幂等重跑后版本状态被破坏: active=%r status=%s" % (ba2, bs2),
    )


def test_replay_bad_input_no_output():
    bad_scenario = os.path.join(temp_subdir("bad_scenario"), "bad.json")
    with open(bad_scenario, "w", encoding="utf-8") as f:
        f.write("{broken json")
    wd = temp_subdir("bad_replay_wd")
    proc = run_module(
        ["replay", "--scenario", bad_scenario, "--workdir", wd],
        timeout=60,
    )
    must(proc.returncode != 0, "非法 replay 场景应返回非零退出码")
    must(bool((proc.stderr or "").strip()), "非法 replay 场景失败时 stderr 为空")
    must(
        not os.path.exists(os.path.join(wd, "summary.json")),
        "失败 replay 仍写出 summary.json",
    )
    files = list(iter_files(wd))
    must(len(files) == 0, "失败 replay 在 workdir 写出了输出文件: %r" % files[:5])


def test_runtime_metrics_coverage():
    preferred = []
    for key in [
        "tier_stable",
        "tier_shift",
        "burst",
        "version_switch",
        "version_rollback",
        "crash_clean",
    ]:
        if key in RUN_WORKDIRS:
            preferred.append(RUN_WORKDIRS[key])
    must(preferred, "没有可检查指标的回放运行")

    corpus_parts = []
    for wd in preferred:
        corpus_parts.append(read_text_corpus(wd).lower())
        for d in read_workdir_records(wd):
            corpus_parts.extend(str(k).lower() for k in d.keys())
    corpus = "\n".join(corpus_parts)

    groups = {
        "访问频率指标": ["access", "frequency", "访问频率", "feature_access"],
        "结果年龄/延迟指标": ["result_age", "age_ticks", "latency", "结果年龄", "延迟"],
        "事件延迟指标": ["event_delay", "arrival_delay", "lateness", "late_event", "事件延迟"],
        "待处理量指标": ["pending", "queue_depth", "backlog", "待处理"],
        "计算工作单元指标": ["work_units", "work_unit", "compute_work", "工作单元"],
        "层级变化指标": ["tier", "layer", "层级", "晋级", "降级"],
        "决策依据指标": ["reason", "decision", "basis", "evidence", "依据", "决策"],
    }
    missing = []
    for name, terms in groups.items():
        if not any(t in corpus for t in terms):
            missing.append(name)
    must(not missing, "运行指标缺少以下可自动核对项: %s" % "、".join(missing))

    version_corpus = ""
    for key in ["version_switch", "version_rollback", "version_backfill_resume"]:
        if key in RUN_WORKDIRS:
            version_corpus += read_text_corpus(RUN_WORKDIRS[key]).lower() + "\n"
            for d in read_workdir_records(RUN_WORKDIRS[key]):
                version_corpus += " ".join(str(k).lower() for k in d.keys()) + "\n"
    must(
        "backfill" in version_corpus or "回填" in version_corpus,
        "版本迭代指标中缺少回填进度证据",
    )
    must(
        any(t in version_corpus for t in ["version_switch", "switch", "alias", "rollback", "版本切换"]),
        "版本迭代指标中缺少版本切换证据",
    )


def main():
    if not WORKSPACE or not os.path.isdir(WORKSPACE):
        FAILURES.append("命令行未提供有效 workspace_dir")
        CHECKS.append({"name": "workspace_argument", "pass": False})
    else:
        run_check("package_import_and_cli", test_package_import)
        run_check("migrate_idempotent_and_error", test_migrate_idempotent_and_error)
        run_check("switch_rollback_cli", test_switch_rollback_cli)
        run_check("correctness_10000_events_and_boundaries", test_correctness_and_boundaries)
        run_check("late_quarantine_and_correction", test_late_quarantine_and_correction)
        run_check("crash_recovery_three_points", test_crash_recovery)
        run_check("tiering_stability_and_adaptation", test_tiering_stable_and_adaptation)
        run_check("version_shadow_switch_rollback_recovery", test_version_evolution)
        run_check("burst_backpressure_and_drain", test_burst_backpressure)
        run_check("bad_input_failure_no_output", test_replay_bad_input_no_output)
        run_check("runtime_metrics_coverage", test_runtime_metrics_coverage)

    all_pass = all(c["pass"] for c in CHECKS) and not FAILURES
    result = {
        "pass": bool(all_pass),
        "checks": CHECKS,
        "failures": FAILURES,
    }
    try:
        shutil.rmtree(TMP_ROOT, ignore_errors=True)
    except Exception:
        pass
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    sys.exit(0 if all_pass else 1)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        CHECKS.append({"name": "uncaught_harness_exception", "pass": False})
        FAILURES.append("uncaught harness exception: %s" % exc)
        try:
            shutil.rmtree(TMP_ROOT, ignore_errors=True)
        except Exception:
            pass
        print(
            json.dumps(
                {"pass": False, "checks": CHECKS, "failures": FAILURES},
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        sys.exit(1)
