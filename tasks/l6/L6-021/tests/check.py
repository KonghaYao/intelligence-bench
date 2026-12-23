import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback

WORKSPACE = None
PYTHON = sys.executable
MODULE = "segstore"

BASE_N = 200
BASE_RECORDS = {}
NEW_RECORDS = {}


class CheckFailure(Exception):
    pass


def fail(msg):
    raise CheckFailure(msg)


def ensure(cond, msg):
    if not cond:
        fail(msg)


def short_text(s, limit=500):
    s = str(s)
    if len(s) > limit:
        return s[:limit] + "...<truncated>"
    return s


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def run_cli(args, fault=None, timeout=120):
    env = os.environ.copy()
    env["PYTHONPATH"] = WORKSPACE
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    if fault is None:
        env.pop("SEGSTORE_FAULT", None)
    else:
        env["SEGSTORE_FAULT"] = fault
    cmd = [PYTHON, "-m", MODULE] + list(args)
    try:
        return subprocess.run(
            cmd,
            cwd=WORKSPACE,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        out = e.stdout if isinstance(e.stdout, str) else ""
        err = e.stderr if isinstance(e.stderr, str) else ""
        fail("command timed out: %s stdout=%s stderr=%s" % (
            " ".join(cmd), short_text(out, 200), short_text(err, 200)))
    except Exception as e:
        fail("failed to invoke command %s: %s" % (" ".join(cmd), e))


def parse_json_output(text):
    if text is None:
        return None
    s = text.strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except Exception:
        pass
    for line in reversed(s.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            return json.loads(line)
        except Exception:
            pass
    dec = json.JSONDecoder()
    i = 0
    last = None
    n = len(s)
    while i < n:
        j1 = s.find("{", i)
        j2 = s.find("[", i)
        if j1 == -1 and j2 == -1:
            break
        if j1 == -1:
            j = j2
        elif j2 == -1:
            j = j1
        else:
            j = min(j1, j2)
        try:
            obj, end = dec.raw_decode(s[j:])
            last = obj
            i = j + end
        except Exception:
            i = j + 1
    return last


def command_error(res, prefix):
    fail("%s: rc=%s stdout=%s stderr=%s" % (
        prefix, res.returncode,
        short_text(res.stdout, 300),
        short_text(res.stderr, 300)))


def put_record(data_dir, key, value, fault=None, timeout=120):
    return run_cli(
        ["put", "--dir", data_dir, "--key", key, "--value", value],
        fault=fault,
        timeout=timeout,
    )


def get_canonical(data_dir, key, fault=None, timeout=60):
    res = run_cli(
        ["get", "--dir", data_dir, "--key", key],
        fault=fault,
        timeout=timeout,
    )
    if res.returncode != 0:
        command_error(res, "get key=%s failed" % key)

    obj = parse_json_output(res.stdout)
    sentinel = object()

    def find_value(x):
        if isinstance(x, dict):
            if "value" in x:
                return x["value"]
            for k in ("result", "record", "data"):
                if k in x and isinstance(x[k], (dict, list)):
                    v = find_value(x[k])
                    if v is not sentinel:
                        return v
            for v in x.values():
                if isinstance(v, (dict, list)):
                    z = find_value(v)
                    if z is not sentinel:
                        return z
        elif isinstance(x, list):
            for v in x:
                z = find_value(v)
                if z is not sentinel:
                    return z
        return sentinel

    if obj is not None:
        v = find_value(obj)
        if v is not sentinel:
            if v is None:
                return ""
            return str(v)
    return res.stdout.rstrip("\r\n")


def stats_raw(data_dir, timeout=60):
    res = run_cli(["stats", "--dir", data_dir, "--json"], timeout=timeout)
    if res.returncode != 0:
        command_error(res, "stats failed")
    obj = parse_json_output(res.stdout)
    if obj is None:
        obj = parse_json_output(res.stderr)
    if obj is None:
        fail("stats did not return JSON: stdout=%s stderr=%s" % (
            short_text(res.stdout, 300), short_text(res.stderr, 300)))
    return obj


def verify_raw(data_dir, timeout=120):
    res = run_cli(["verify", "--dir", data_dir, "--json"], timeout=timeout)
    obj = parse_json_output(res.stdout)
    if obj is None:
        obj = parse_json_output(res.stderr)
    return res, obj


def as_int(x):
    if isinstance(x, bool):
        return None
    if isinstance(x, int):
        return x
    if isinstance(x, float) and int(x) == x:
        return int(x)
    if isinstance(x, str) and re.fullmatch(r"-?\d+", x.strip()):
        try:
            return int(x.strip())
        except Exception:
            return None
    return None


def pair_from_value(v):
    if isinstance(v, (list, tuple)) and len(v) == 2:
        a = as_int(v[0])
        b = as_int(v[1])
        if a is not None and b is not None:
            return (a, b)
    if isinstance(v, dict):
        start = None
        end = None
        for k, val in v.items():
            kl = k.lower()
            iv = as_int(val)
            if iv is None:
                continue
            if any(t in kl for t in ("start", "first", "from", "begin", "low", "min")):
                if start is None:
                    start = iv
            if any(t in kl for t in ("end", "last", "to", "finish", "high", "max")):
                if end is None:
                    end = iv
        if start is not None and end is not None:
            return (start, end)
    if isinstance(v, str):
        nums = re.findall(r"-?\d+", v)
        if len(nums) >= 2:
            return (int(nums[0]), int(nums[1]))
    return None


def extract_seq_range(obj):
    if not isinstance(obj, dict):
        return (None, None)
    for k, v in obj.items():
        kl = k.lower()
        if ("seq" in kl or "range" in kl or kl in ("sequence",)) and not isinstance(v, int):
            p = pair_from_value(v)
            if p is not None:
                return p
    starts = []
    ends = []
    for k, v in obj.items():
        kl = k.lower()
        iv = as_int(v)
        if iv is None:
            continue
        if ("seq" in kl) or any(t in kl for t in (
                "start", "first", "from", "begin", "end", "last", "to", "finish", "min", "max")):
            if any(t in kl for t in ("start", "first", "from", "begin", "min")):
                starts.append(iv)
            if any(t in kl for t in ("end", "last", "to", "finish", "max")):
                ends.append(iv)
    if starts and ends:
        return (starts[0], ends[0])
    return (None, None)


def find_by_basename(data_dir, basename):
    for root, dirs, files in os.walk(data_dir):
        for f in files:
            if f == basename:
                return os.path.join(root, f)
    return None


def resolve_data_path(data_dir, p):
    if not isinstance(p, str) or not p:
        return None
    if os.path.isabs(p):
        if os.path.exists(p):
            return p
        return find_by_basename(data_dir, os.path.basename(p))
    cand = os.path.join(data_dir, p)
    if os.path.exists(cand):
        return cand
    cand2 = os.path.abspath(p)
    if os.path.exists(cand2):
        return cand2
    return find_by_basename(data_dir, os.path.basename(p))


def segment_path_segment(seg, data_dir):
    if not isinstance(seg, dict):
        return None
    for k in ("path", "file", "filename", "name"):
        if k in seg and isinstance(seg[k], str):
            return resolve_data_path(data_dir, seg[k])
    return None


def segment_is_sealed(seg):
    if not isinstance(seg, dict):
        return None
    if "sealed" in seg:
        return bool(seg["sealed"])
    if "is_sealed" in seg:
        return bool(seg["is_sealed"])
    return None


def active_segment_path(st, data_dir):
    a = st.get("active_segment")
    if isinstance(a, dict):
        for k in ("path", "file", "filename", "name"):
            if isinstance(a.get(k), str):
                return resolve_data_path(data_dir, a[k])
        return None
    if isinstance(a, str):
        return resolve_data_path(data_dir, a)
    return None


def validate_stats_shape(st, data_dir, require_ranges=False, expected_count=None):
    ensure(isinstance(st, dict), "stats JSON is not an object")
    ensure("record_count" in st, "stats missing record_count")
    rc = as_int(st.get("record_count"))
    ensure(rc is not None and rc >= 0, "stats record_count is not a nonnegative integer")
    if expected_count is not None:
        ensure(rc == expected_count, "stats record_count=%s expected=%s" % (rc, expected_count))
    ensure("schema_version" in st, "stats missing schema_version")
    ensure("segments" in st and isinstance(st.get("segments"), list) and len(st["segments"]) > 0,
           "stats missing nonempty segments list")
    ap = active_segment_path(st, data_dir)
    ensure(ap is not None and os.path.isfile(ap),
           "stats active_segment is missing or does not point to an existing file: %r" % st.get("active_segment"))
    seen_paths = set()
    for i, seg in enumerate(st["segments"]):
        ensure(isinstance(seg, dict), "stats segment %d is not an object" % i)
        sp = segment_path_segment(seg, data_dir)
        ensure(sp is not None and os.path.isfile(sp),
               "stats segment %d path is missing/nonexistent: %r" % (i, seg))
        real = os.path.realpath(sp)
        ensure(real not in seen_paths, "duplicate segment path in stats: %s" % sp)
        seen_paths.add(real)
        sealed = segment_is_sealed(seg)
        ensure(sealed is not None, "stats segment %d missing sealed flag" % i)
        a, b = extract_seq_range(seg)
        if require_ranges:
            ensure(a is not None and b is not None,
                   "stats segment %d missing usable sequence range: %s" % (i, short_text(seg, 200)))
        if a is not None and b is not None:
            ensure(a <= b, "stats segment range reversed: %s..%s" % (a, b))
    return True


def segments_with_ranges(st, data_dir):
    out = []
    for seg in st.get("segments", []):
        sp = segment_path_segment(seg, data_dir)
        a, b = extract_seq_range(seg)
        sealed = segment_is_sealed(seg)
        out.append({
            "raw": seg,
            "path": sp,
            "sealed": sealed,
            "start": a,
            "end": b,
        })
    return out


def assert_seq_ranges_disjoint(st, data_dir):
    ranges = []
    for s in segments_with_ranges(st, data_dir):
        if s["start"] is not None and s["end"] is not None:
            ranges.append((s["start"], s["end"], s["path"]))
    ranges.sort(key=lambda x: (x[0], x[1]))
    prev_end = None
    prev_path = None
    for a, b, p in ranges:
        ensure(a <= b, "invalid segment sequence range %s..%s at %s" % (a, b, p))
        if prev_end is not None:
            ensure(a > prev_end,
                   "overlapping/duplicate sequence ranges: previous %s ended %s, next %s starts %s" % (
                       prev_path, prev_end, p, a))
        prev_end = b
        prev_path = p


def choose_sealed_segment(st, data_dir):
    candidates = []
    for s in segments_with_ranges(st, data_dir):
        if s["sealed"]:
            ensure(s["path"] is not None, "sealed segment has no path")
            candidates.append(s)
    ensure(len(candidates) > 0, "no sealed segment found in stats")
    candidates.sort(key=lambda x: (
        x["start"] if x["start"] is not None else 10**18,
        x["path"],
    ))
    return candidates[0]


def corrupt_middle_byte(path):
    with open(path, "rb") as f:
        data = bytearray(f.read())
    ensure(len(data) >= 8, "segment file too small to corrupt middle byte: %s" % path)
    pos = len(data) // 2
    data[pos] ^= 0x01
    with open(path, "wb") as f:
        f.write(data)
    return pos, sha256_bytes(bytes(data)), len(data)


def report_text(obj):
    if obj is None:
        return ""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def report_has_basename(report, basename):
    text = report_text(report)
    return basename.lower() in text.lower()


def report_has_bad_offset(report):
    found = False

    def walk(x):
        nonlocal found
        if found:
            return
        if isinstance(x, dict):
            for k, v in x.items():
                kl = str(k).lower()
                if "offset" in kl:
                    iv = as_int(v)
                    if iv is not None and iv >= 0:
                        found = True
                        return
                    if isinstance(v, dict):
                        walk(v)
                if isinstance(v, (dict, list)):
                    walk(v)
                elif isinstance(v, str):
                    if re.search(r"offset[^0-9]{0,20}\d+", v, re.I):
                        found = True
                        return
        elif isinstance(x, list):
            for v in x:
                walk(v)
        elif isinstance(x, str):
            if re.search(r"offset[^0-9]{0,20}\d+", x, re.I):
                found = True

    walk(report)
    return found


def text_has_number_token(text, n):
    return re.search(r"(?<!\d)" + re.escape(str(n)) + r"(?!\d)", text) is not None


def nearby_both(text, a, b, window=300):
    if a is None or b is None:
        return False
    if a == b:
        return text_has_number_token(text, a)
    pat_a = re.compile(r"(?<!\d)" + re.escape(str(a)) + r"(?!\d)")
    pat_b = re.compile(r"(?<!\d)" + re.escape(str(b)) + r"(?!\d)")
    pos_a = [m.start() for m in pat_a.finditer(text)]
    pos_b = [m.start() for m in pat_b.finditer(text)]
    for x in pos_a:
        for y in pos_b:
            if abs(x - y) <= window:
                return True
    return False


def report_has_seq_range(report_or_text, start, end):
    if isinstance(report_or_text, str):
        text = report_or_text
    else:
        text = report_text(report_or_text)
    if start is None or end is None:
        return False
    if nearby_both(text, start, end):
        return True
    if isinstance(report_or_text, (dict, list)):
        found = False

        def walk(x):
            nonlocal found
            if found:
                return
            if isinstance(x, dict):
                for k, v in x.items():
                    kl = str(k).lower()
                    if any(t in kl for t in ("seq", "range", "loss", "lost", "quarantine", "quarantin")):
                        if nearby_both(report_text(v), start, end):
                            found = True
                            return
                    walk(v)
            elif isinstance(x, list):
                if len(x) >= 2 and nearby_both(report_text(x), start, end):
                    found = True
                    return
                for v in x:
                    walk(v)
        walk(report_or_text)
        if found:
            return True
    return False


def report_indicates_quarantine_loss(report_or_text):
    if isinstance(report_or_text, str):
        t = report_or_text.lower()
    else:
        t = report_text(report_or_text).lower()
    keywords = [
        "quarantin", "data_loss", "data loss", "lost", "loss", "missing",
        "isolat", "隔离", "丢失", "损失",
    ]
    return any(k in t for k in keywords)


def assert_all_gets(data_dir, mapping, label):
    for k, expected in mapping.items():
        got = get_canonical(data_dir, k)
        ensure(got == expected,
               "%s: key %s value mismatch: got=%s expected=%s" % (
                   label, k, short_text(got, 120), short_text(expected, 120)))


def temp_artifacts(data_dir):
    bad = []
    for root, dirs, files in os.walk(data_dir):
        for f in files:
            low = f.lower()
            if (low.endswith(".tmp") or ".tmp." in low or low.startswith(".tmp") or
                    low.endswith(".temp") or ".temp." in low or low.startswith(".temp") or
                    low.endswith(".partial") or ".partial." in low or
                    low.endswith(".new") or ".new." in low or
                    low.endswith("~")):
                bad.append(os.path.join(root, f))
    return bad


def find_manifest_files(data_dir):
    out = []
    for root, dirs, files in os.walk(data_dir):
        for f in files:
            low = f.lower()
            if "manifest" in low and not low.endswith(".lock"):
                p = os.path.join(root, f)
                if os.path.isfile(p):
                    out.append(p)
    return out


def snapshot_files(paths):
    snap = {}
    for p in paths:
        try:
            with open(p, "rb") as f:
                snap[p] = f.read()
        except Exception:
            snap[p] = None
    return snap


def snapshot_dir_all_except(data_dir, excluded_names):
    snap = {}
    for root, dirs, files in os.walk(data_dir):
        for f in files:
            if f in excluded_names:
                continue
            p = os.path.join(root, f)
            rel = os.path.relpath(p, data_dir)
            try:
                with open(p, "rb") as fh:
                    snap[rel] = fh.read()
            except Exception:
                snap[rel] = None
    return snap


def collect_report_text(data_dir, res):
    parts = []
    if res is not None:
        if res.stdout:
            parts.append(res.stdout)
        if res.stderr:
            parts.append(res.stderr)
    for root, dirs, files in os.walk(data_dir):
        relroot = os.path.relpath(root, data_dir).lower()
        for f in files:
            lowf = f.lower()
            full_low = (relroot + "/" + lowf).lower()
            if ("quarantin" in full_low or "report" in lowf or "loss" in lowf):
                p = os.path.join(root, f)
                try:
                    if os.path.getsize(p) > 2 * 1024 * 1024:
                        continue
                    with open(p, "rb") as fh:
                        b = fh.read()
                    if b"\x00" in b:
                        continue
                    s = b.decode("utf-8")
                    parts.append(s)
                except Exception:
                    pass
    return "\n".join(parts)


def find_quarantined_file(data_dir, original_path, corrupted_digest):
    original_base = os.path.basename(original_path)
    for root, dirs, files in os.walk(data_dir):
        rel = os.path.relpath(root, data_dir)
        if "quarantin" not in rel.lower():
            continue
        for f in files:
            p = os.path.join(root, f)
            try:
                if sha256_file(p) == corrupted_digest:
                    return p
                if f == original_base:
                    return p
            except Exception:
                pass
    return None


def recover_repair_verify(data_dir, confirmed):
    r1 = run_cli(["recover", "--dir", data_dir], timeout=120)
    ensure(r1.returncode == 0,
           "recover failed rc=%s stdout=%s stderr=%s" % (
               r1.returncode, short_text(r1.stdout, 250), short_text(r1.stderr, 250)))
    r2 = run_cli(["repair", "--dir", data_dir], timeout=120)
    ensure(r2.returncode == 0,
           "repair failed rc=%s stdout=%s stderr=%s" % (
               r2.returncode, short_text(r2.stdout, 250), short_text(r2.stderr, 250)))
    vres, vrep = verify_raw(data_dir)
    ensure(vres.returncode == 0,
           "verify after recover/repair failed rc=%s report=%s stderr=%s" % (
               vres.returncode, short_text(report_text(vrep), 350), short_text(vres.stderr, 250)))
    st = stats_raw(data_dir)
    validate_stats_shape(st, data_dir, require_ranges=False)
    assert_seq_ranges_disjoint(st, data_dir)
    assert_all_gets(data_dir, confirmed, "post-recovery")
    bad = temp_artifacts(data_dir)
    ensure(not bad, "temporary artifacts left after recovery: %s" % bad[:10])
    return st


def setup_master(master_dir):
    os.makedirs(master_dir, exist_ok=True)
    for i in range(BASE_N):
        k = "k%03d" % i
        v = "val%03d_" % i + ("x" * 1000)
        res = put_record(master_dir, k, v)
        if res.returncode != 0:
            command_error(res, "initial put %s failed" % k)
        BASE_RECORDS[k] = v
    st = stats_raw(master_dir)
    validate_stats_shape(st, master_dir, require_ranges=False)
    ensure(as_int(st.get("record_count")) == BASE_N,
           "master setup record_count=%s expected=%s" % (st.get("record_count"), BASE_N))


def prepare_base220(master_dir, path):
    if os.path.exists(path):
        shutil.rmtree(path)
    shutil.copytree(master_dir, path)
    cres = run_cli(["compact", "--dir", path], timeout=180)
    ensure(cres.returncode == 0,
           "compact failed rc=%s stdout=%s stderr=%s" % (
               cres.returncode, short_text(cres.stdout, 250), short_text(cres.stderr, 250)))
    for i in range(20):
        k = "n%03d" % i
        v = "newval%03d" % i
        res = put_record(path, k, v)
        if res.returncode != 0:
            command_error(res, "put after compact %s failed" % k)
        NEW_RECORDS[k] = v
    st = stats_raw(path)
    validate_stats_shape(st, path, require_ranges=False, expected_count=220)
    vres, vrep = verify_raw(path)
    ensure(vres.returncode == 0,
           "verify after compact+20 failed rc=%s report=%s" % (
               vres.returncode, short_text(report_text(vrep), 300)))
    sealed = choose_sealed_segment(st, path)
    ensure(sealed["path"] is not None, "no usable sealed segment after compact+20")


def test_1(workspace_tmp, master_dir):
    d = os.path.join(workspace_tmp, "case1")
    shutil.copytree(master_dir, d)
    st = stats_raw(d)
    validate_stats_shape(st, d, require_ranges=True, expected_count=BASE_N)
    ap = active_segment_path(st, d)
    ensure(ap is not None and os.path.isfile(ap), "active segment file missing")
    index_path = os.path.join(d, "index.json")
    ensure(os.path.isfile(index_path), "derived index <dir>/index.json was not created")
    os.remove(index_path)

    vres, vrep = verify_raw(d)
    ensure(vres.returncode != 0,
           "verify returned 0 after deleting index.json; report=%s" % short_text(report_text(vrep), 300))

    rres = run_cli(["repair", "--dir", d], timeout=120)
    ensure(rres.returncode == 0,
           "repair after index deletion failed rc=%s stderr=%s" % (
               rres.returncode, short_text(rres.stderr, 300)))
    ensure(os.path.isfile(index_path), "repair did not rebuild <dir>/index.json")

    vres2, vrep2 = verify_raw(d)
    ensure(vres2.returncode == 0,
           "verify failed after index repair rc=%s report=%s" % (
               vres2.returncode, short_text(report_text(vrep2), 300)))

    assert_all_gets(d, BASE_RECORDS, "case1")
    st2 = stats_raw(d)
    validate_stats_shape(st2, d, require_ranges=True, expected_count=BASE_N)


def test_2(workspace_tmp, master_dir):
    d = os.path.join(workspace_tmp, "case2")
    shutil.copytree(master_dir, d)
    st = stats_raw(d)
    validate_stats_shape(st, d, require_ranges=False, expected_count=BASE_N)
    ap = active_segment_path(st, d)
    ensure(ap is not None and os.path.isfile(ap), "active segment missing before tail test")
    orig_size = os.path.getsize(ap)

    with open(ap, "ab") as f:
        f.write(b"\xde\xad\xbe\xef\x00\x7f\xff")

    rec = run_cli(["recover", "--dir", d], timeout=120)
    ensure(rec.returncode == 0,
           "recover failed on appended tail rc=%s stdout=%s stderr=%s" % (
               rec.returncode, short_text(rec.stdout, 250), short_text(rec.stderr, 250)))
    ensure(os.path.getsize(ap) == orig_size,
           "recover did not truncate 7-byte invalid tail: size=%s expected=%s" % (
               os.path.getsize(ap), orig_size))

    vres, vrep = verify_raw(d)
    ensure(vres.returncode == 0,
           "verify failed after tail recovery rc=%s report=%s" % (
               vres.returncode, short_text(report_text(vrep), 300)))

    assert_all_gets(d, BASE_RECORDS, "case2")

    new_key = "zz_tail_new"
    new_val = "tail_put_value"
    pres = put_record(d, new_key, new_val)
    ensure(pres.returncode == 0,
           "put after tail recovery failed rc=%s stderr=%s" % (
               pres.returncode, short_text(pres.stderr, 300)))
    got = get_canonical(d, new_key)
    ensure(got == new_val, "new key after tail recovery mismatch: got=%s" % short_text(got, 100))

    vres2, vrep2 = verify_raw(d)
    ensure(vres2.returncode == 0,
           "verify failed after post-recovery put rc=%s report=%s" % (
               vres2.returncode, short_text(report_text(vrep2), 300)))


def find_segment_for_comparison(data_dir, st_before, saved_rel, saved_start, saved_end):
    cand_same = os.path.join(data_dir, saved_rel)
    if os.path.isfile(cand_same):
        return cand_same
    try:
        st = stats_raw(data_dir)
    except Exception:
        return None
    for s in segments_with_ranges(st, data_dir):
        if s["start"] == saved_start and s["end"] == saved_end and s["path"] and os.path.isfile(s["path"]):
            return s["path"]
    return None


def test_3(workspace_tmp, base220_dir):
    d = os.path.join(workspace_tmp, "case3")
    replica = os.path.join(workspace_tmp, "case3_replica")
    shutil.copytree(base220_dir, d)
    shutil.copytree(base220_dir, replica)

    st0 = stats_raw(d)
    validate_stats_shape(st0, d, require_ranges=False, expected_count=220)
    chosen = choose_sealed_segment(st0, d)
    bad_path = chosen["path"]
    saved_start, saved_end = chosen["start"], chosen["end"]
    saved_rel = os.path.relpath(bad_path, d)
    ensure(os.path.isfile(bad_path), "chosen sealed segment does not exist")

    flip_pos, corrupted_digest, file_size = corrupt_middle_byte(bad_path)

    vres, vrep = verify_raw(d)
    ensure(vres.returncode != 0,
           "verify returned 0 on corrupted sealed segment")
    ensure(vrep is not None, "verify --json did not produce JSON on corruption")
    ensure(report_has_basename(vrep, os.path.basename(bad_path)),
           "verify report does not identify corrupted segment %s: %s" % (
               os.path.basename(bad_path), short_text(report_text(vrep), 400)))
    ensure(report_has_bad_offset(vrep),
           "verify report does not contain a usable bad offset: %s" % short_text(report_text(vrep), 400))
    if saved_start is not None and saved_end is not None:
        ensure(report_has_seq_range(vrep, saved_start, saved_end),
               "verify report does not contain affected sequence range %s..%s: %s" % (
                   saved_start, saved_end, short_text(report_text(vrep), 400)))

    healthy_key = "n019"
    healthy_expected = NEW_RECORDS[healthy_key]
    got_healthy = get_canonical(d, healthy_key)
    ensure(got_healthy == healthy_expected,
           "healthy active segment key unreadable before repair: got=%s" % short_text(got_healthy, 100))

    rres = run_cli(["repair", "--dir", d, "--replica", replica], timeout=180)
    ensure(rres.returncode == 0,
           "repair --replica failed rc=%s stdout=%s stderr=%s" % (
               rres.returncode, short_text(rres.stdout, 300), short_text(rres.stderr, 300)))

    vres2, vrep2 = verify_raw(d)
    ensure(vres2.returncode == 0,
           "verify failed after replica repair rc=%s report=%s" % (
               vres2.returncode, short_text(report_text(vrep2), 350)))

    all220 = dict(BASE_RECORDS)
    all220.update(NEW_RECORDS)
    assert_all_gets(d, all220, "case3")

    repaired_path = find_segment_for_comparison(d, st0, saved_rel, saved_start, saved_end)
    ensure(repaired_path is not None and os.path.isfile(repaired_path),
           "could not locate repaired segment by path or sequence range")

    replica_path = os.path.join(replica, os.path.relpath(repaired_path, d))
    if not os.path.isfile(replica_path):
        rst = stats_raw(replica)
        replica_path = None
        for s in segments_with_ranges(rst, replica):
            if s["start"] == saved_start and s["end"] == saved_end and s["path"]:
                replica_path = s["path"]
                break
    ensure(replica_path is not None and os.path.isfile(replica_path),
           "could not locate corresponding replica segment")
    ensure(sha256_file(repaired_path) == sha256_file(replica_path),
           "repaired segment digest differs from replica segment digest")

    st_after = stats_raw(d)
    validate_stats_shape(st_after, d, require_ranges=False, expected_count=220)
    assert_seq_ranges_disjoint(st_after, d)


def test_4(workspace_tmp, base220_dir):
    d = os.path.join(workspace_tmp, "case4")
    shutil.copytree(base220_dir, d)

    st0 = stats_raw(d)
    validate_stats_shape(st0, d, require_ranges=False, expected_count=220)
    chosen = choose_sealed_segment(st0, d)
    bad_path = chosen["path"]
    saved_start, saved_end = chosen["start"], chosen["end"]
    ensure(os.path.isfile(bad_path), "chosen sealed segment missing in case4")

    flip_pos, corrupted_digest, _ = corrupt_middle_byte(bad_path)

    rres = run_cli(["repair", "--dir", d], timeout=180)
    ensure(rres.returncode is not None, "repair did not run")

    ensure(not os.path.exists(bad_path),
           "bad segment was not moved out of its original path: %s" % bad_path)
    quarantined = find_quarantined_file(d, bad_path, corrupted_digest)
    ensure(quarantined is not None,
           "corrupted segment was not found in a quarantine directory")

    rtext = collect_report_text(d, rres)
    ensure(report_indicates_quarantine_loss(rtext),
           "repair/quarantine report does not mention quarantine/loss: %s" % short_text(rtext, 350))
    if saved_start is not None and saved_end is not None:
        ensure(report_has_seq_range(rtext, saved_start, saved_end),
               "quarantine report does not contain affected sequence range %s..%s: %s" % (
                   saved_start, saved_end, short_text(rtext, 350)))

    for k, v in NEW_RECORDS.items():
        got = get_canonical(d, k)
        ensure(got == v,
               "healthy segment key %s unreadable after quarantine: got=%s" % (
                   k, short_text(got, 100)))

    vres, vrep = verify_raw(d)
    ensure(vrep is not None, "verify after quarantine did not produce JSON")
    combined_verify = report_text(vrep) + "\n" + (vres.stdout or "") + "\n" + (vres.stderr or "")
    ensure(report_indicates_quarantine_loss(combined_verify),
           "verify does not report quarantine/loss after repair: %s" % short_text(combined_verify, 400))
    if saved_start is not None and saved_end is not None:
        ensure(report_has_seq_range(combined_verify, saved_start, saved_end),
               "verify quarantine report lacks lost sequence range %s..%s: %s" % (
                   saved_start, saved_end, short_text(combined_verify, 400)))

    post_key = "zz_after_quarantine"
    post_val = "still_writable"
    pres = put_record(d, post_key, post_val)
    ensure(pres.returncode == 0,
           "put after quarantine failed rc=%s stderr=%s" % (
               pres.returncode, short_text(pres.stderr, 300)))
    got_post = get_canonical(d, post_key)
    ensure(got_post == post_val,
           "get after quarantine put mismatch: got=%s" % short_text(got_post, 100))


def ensure_sealed_count(data_dir, wanted, confirmed, prefix):
    st = stats_raw(data_dir)
    segs = segments_with_ranges(st, data_dir)
    sealed = [s for s in segs if s["sealed"]]
    i = 0
    while len(sealed) < wanted and i < 300:
        k = "%s_%03d" % (prefix, i)
        v = ("Z%03d" % i) + ("q" * 32760)
        res = put_record(data_dir, k, v)
        if res.returncode != 0:
            command_error(res, "put while preparing sealed segments failed")
        confirmed[k] = v
        i += 1
        st = stats_raw(data_dir)
        segs = segments_with_ranges(st, data_dir)
        sealed = [s for s in segs if s["sealed"]]
    ensure(len(sealed) >= wanted,
           "could not obtain %d sealed segments, got %d" % (wanted, len(sealed)))


def test_5a(workspace_tmp, master_dir):
    d = os.path.join(workspace_tmp, "case5_rollover")
    shutil.copytree(master_dir, d)
    confirmed = dict(BASE_RECORDS)
    hit = False
    for i in range(300):
        k = "rf_%04d" % i
        v = ("R%04d" % i) + ("r" * 32760)
        res = put_record(d, k, v, fault="after_rollover_before_manifest")
        if res.returncode != 0:
            hit = True
            break
        confirmed[k] = v
    ensure(hit, "SEGSTORE_FAULT=after_rollover_before_manifest never caused nonzero exit")
    recover_repair_verify(d, confirmed)


def test_5b(workspace_tmp, master_dir):
    d = os.path.join(workspace_tmp, "case5_compact")
    shutil.copytree(master_dir, d)
    confirmed = dict(BASE_RECORDS)
    ensure_sealed_count(d, 2, confirmed, "precompact")
    res = run_cli(["compact", "--dir", d],
                  fault="after_compact_segment_before_manifest",
                  timeout=180)
    ensure(res.returncode != 0,
           "SEGSTORE_FAULT=after_compact_segment_before_manifest did not cause nonzero exit: stdout=%s stderr=%s" % (
               short_text(res.stdout, 250), short_text(res.stderr, 250)))
    recover_repair_verify(d, confirmed)


def test_5c(workspace_tmp, master_dir):
    d = os.path.join(workspace_tmp, "case5_manifest_index")
    shutil.copytree(master_dir, d)
    confirmed = dict(BASE_RECORDS)
    hit = False

    k = "mi_first"
    v = "M" + ("m" * 4096)
    res = put_record(d, k, v, fault="after_manifest_before_index")
    if res.returncode != 0:
        hit = True
    else:
        confirmed[k] = v

    if not hit:
        ensure_sealed_count(d, 2, confirmed, "premi")
        cres = run_cli(["compact", "--dir", d],
                       fault="after_manifest_before_index",
                       timeout=180)
        if cres.returncode != 0:
            hit = True

    ensure(hit, "SEGSTORE_FAULT=after_manifest_before_index never caused nonzero exit")
    recover_repair_verify(d, confirmed)


def quick_dir_size(path):
    count = 0
    total = 0
    for root, dirs, files in os.walk(path):
        dirs[:] = [x for x in dirs if x not in (".git", "__pycache__", ".venv", "venv", "node_modules")]
        for f in files:
            count += 1
            try:
                total += os.path.getsize(os.path.join(root, f))
            except Exception:
                pass
            if count > 300 or total > 50 * 1024 * 1024:
                return count, total
    return count, total


def find_v1_candidates(workspace):
    dir_candidates = {}
    file_candidates = {}
    pruned = {".git", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache", ".mypy_cache"}
    source_exts = {".py", ".pyc", ".md", ".rst", ".toml", ".cfg", ".ini", ".lock"}
    for root, dirs, files in os.walk(workspace):
        dirs[:] = [d for d in dirs if d not in pruned]
        relroot = os.path.relpath(root, workspace)
        lowrel = relroot.lower()
        base = os.path.basename(root).lower()
        if "v1" in lowrel and ("fixture" in lowrel or "v1" in base):
            cnt, total = quick_dir_size(root)
            if 0 < cnt <= 300 and total <= 50 * 1024 * 1024:
                score = 0
                if "fixture" in lowrel:
                    score += 100
                if "v1" in base:
                    score += 60
                if any(x.lower().find("manifest") != -1 for x in files):
                    score += 30
                dir_candidates[os.path.abspath(root)] = score
        for f in files:
            lowf = f.lower()
            full = os.path.join(root, f)
            ext = os.path.splitext(f)[1].lower()
            if "v1" in lowf and (ext not in source_exts or "fixture" in lowf or "segment" in lowf or "sample" in lowf):
                try:
                    sz = os.path.getsize(full)
                except Exception:
                    sz = 0
                if 0 < sz <= 20 * 1024 * 1024:
                    score = 50
                    if "fixture" in lowf:
                        score += 40
                    if "segment" in lowf or ext in (".bin", ".seg", ".dat", ".log", ".kv", ""):
                        score += 20
                    file_candidates[os.path.abspath(full)] = score
                    parent = os.path.abspath(root)
                    cnt, total = quick_dir_size(parent)
                    if cnt <= 300 and total <= 50 * 1024 * 1024:
                        dir_candidates.setdefault(parent, 30)
    candidates = []
    for p, sc in sorted(dir_candidates.items(), key=lambda kv: -kv[1])[:25]:
        candidates.append({"kind": "dir", "path": p, "variant": "root", "score": sc})
    for p, sc in sorted(file_candidates.items(), key=lambda kv: -kv[1])[:20]:
        candidates.append({"kind": "file", "path": p, "variant": "root", "score": sc})
        candidates.append({"kind": "file", "path": p, "variant": "segments_subdir", "score": sc - 5})
    candidates.sort(key=lambda c: -c["score"])
    return candidates


def instantiate_candidate(cand, target):
    kind = cand["kind"]
    src = cand["path"]
    variant = cand.get("variant", "root")
    if kind == "dir":
        shutil.copytree(src, target)
    elif kind == "file":
        os.makedirs(target, exist_ok=True)
        if variant == "segments_subdir":
            sub = os.path.join(target, "segments")
            os.makedirs(sub, exist_ok=True)
            shutil.copy2(src, os.path.join(sub, os.path.basename(src)))
        else:
            shutil.copy2(src, os.path.join(target, os.path.basename(src)))
    else:
        fail("unknown fixture candidate kind")


def select_v1_fixture(workspace, workspace_tmp):
    candidates = find_v1_candidates(workspace)
    ensure(len(candidates) > 0, "could not locate any v1 fixture candidate in workspace")
    tested = 0
    for cand in candidates:
        if tested >= 16:
            break
        tested += 1
        trial_root = os.path.join(workspace_tmp, "fixture_probe_%d" % tested)
        try:
            instantiate_candidate(cand, trial_root)
        except Exception:
            continue

        pre_st = None
        try:
            pre_st = stats_raw(trial_root)
            sv = str(pre_st.get("schema_version"))
            if sv == "2":
                continue
        except Exception:
            pre_st = None

        mres = run_cli(["migrate", "--dir", trial_root], timeout=180)
        if mres.returncode != 0:
            continue
        try:
            post_st = stats_raw(trial_root)
        except Exception:
            continue
        if str(post_st.get("schema_version")) != "2":
            continue
        rc = as_int(post_st.get("record_count"))
        if rc is None or rc <= 0:
            continue
        vres, _ = verify_raw(trial_root)
        if vres.returncode != 0:
            continue
        return cand
    fail("no v1 fixture candidate could be migrated to a valid v2 store")


def add_key_candidate(lst, seen, s):
    if not isinstance(s, str):
        return
    s = s.strip("\r\n\x00")
    if not s or len(s) > 128 or s.startswith("-"):
        return
    if any(ord(ch) < 9 or ord(ch) == 127 for ch in s):
        return
    if s not in seen:
        seen.add(s)
        lst.append(s)


def parse_json_strings_recursive(obj, add):
    if isinstance(obj, dict):
        for k, v in obj.items():
            add(str(k))
            parse_json_strings_recursive(v, add)
    elif isinstance(obj, list):
        for v in obj:
            parse_json_strings_recursive(v, add)
    elif isinstance(obj, str):
        add(obj)


def discover_fixture_keys(data_dir, expected_count):
    priority = []
    seen = set()

    def add_priority(s):
        add_key_candidate(priority, seen, s)

    common = [
        "a", "b", "c", "foo", "bar", "baz", "key", "key1", "key2", "k1", "k2",
        "alpha", "beta", "hello", "world", "one", "two", "user", "name",
    ]
    for s in common:
        add_priority(s)

    all_bytes_parts = []
    for root, dirs, files in os.walk(data_dir):
        for f in files:
            p = os.path.join(root, f)
            try:
                sz = os.path.getsize(p)
            except Exception:
                continue
            if sz <= 0 or sz > 8 * 1024 * 1024:
                continue
            try:
                with open(p, "rb") as fh:
                    b = fh.read()
            except Exception:
                continue
            if f.lower().endswith(".json") and len(b) < 2 * 1024 * 1024:
                try:
                    obj = json.loads(b.decode("utf-8"))
                    parse_json_strings_recursive(obj, add_priority)
                except Exception:
                    pass
            all_bytes_parts.append(b)

    token_candidates = []
    token_seen = set()
    for b in all_bytes_parts:
        for m in re.finditer(rb"[ -~]{1,160}", b):
            run = m.group(0).decode("latin-1")
            add_key_candidate(token_candidates, token_seen, run)
            for tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9_.:@/\-]{0,63}", run):
                add_key_candidate(token_candidates, token_seen, tok)

    candidate_list = []
    used = set()
    for s in priority + token_candidates:
        if len(s) <= 128 and s not in used:
            used.add(s)
            candidate_list.append(s)
        if len(candidate_list) >= 1200:
            break

    found = {}
    limit = expected_count if expected_count is not None and expected_count > 0 else None
    for key in candidate_list:
        if limit is not None and len(found) >= limit:
            break
        try:
            val = get_canonical(data_dir, key)
            if key not in found:
                found[key] = val
        except Exception:
            pass
    return found


def test_6(workspace, workspace_tmp):
    cand = select_v1_fixture(workspace, workspace_tmp)
    d = os.path.join(workspace_tmp, "case6_migrate")
    instantiate_candidate(cand, d)

    pre_st = None
    try:
        pre_st = stats_raw(d)
    except Exception:
        pre_st = None
    pre_count = None
    if isinstance(pre_st, dict):
        pre_count = as_int(pre_st.get("record_count"))

    original_records = discover_fixture_keys(d, pre_count)
    if pre_count is not None:
        ensure(len(original_records) >= pre_count,
               "could only read %d of %d original v1 records before migration" % (
                   len(original_records), pre_count))
        if len(original_records) > pre_count:
            keys = list(original_records.keys())[:pre_count]
            original_records = {k: original_records[k] for k in keys}

    mig1 = run_cli(["migrate", "--dir", d], timeout=180)
    ensure(mig1.returncode == 0,
           "first migrate failed rc=%s stdout=%s stderr=%s" % (
               mig1.returncode, short_text(mig1.stdout, 300), short_text(mig1.stderr, 300)))

    st1 = stats_raw(d)
    ensure(str(st1.get("schema_version")) == "2",
           "stats schema_version after migrate is %r, expected 2" % st1.get("schema_version"))
    count1 = as_int(st1.get("record_count"))
    ensure(count1 is not None and count1 > 0, "record_count invalid after migrate")
    if pre_count is not None:
        ensure(count1 == pre_count,
               "record_count changed during migrate: before=%d after=%d" % (pre_count, count1))
    ensure(len(original_records) == count1,
           "could only identify %d of %d migrated records for get validation" % (
               len(original_records), count1))

    v1, rp1 = verify_raw(d)
    ensure(v1.returncode == 0,
           "verify failed after first migrate rc=%s report=%s" % (
               v1.returncode, short_text(report_text(rp1), 350)))
    assert_all_gets(d, original_records, "after first migrate")

    manifests = find_manifest_files(d)
    manifest_hashes_before = {}
    for p in manifests:
        manifest_hashes_before[os.path.relpath(p, d)] = sha256_file(p)
    if manifests:
        snap_mode = "manifest"
        manifest_snapshot = snapshot_files(manifests)
    else:
        snap_mode = "all"
        manifest_snapshot = snapshot_dir_all_except(d, {"index.json"})

    seg_paths = []
    for s in segments_with_ranges(st1, d):
        if s["path"] and os.path.isfile(s["path"]):
            seg_paths.append(s["path"])
    seg_snapshot = {os.path.relpath(p, d): sha256_file(p) for p in seg_paths}

    mig2 = run_cli(["migrate", "--dir", d], timeout=180)
    ensure(mig2.returncode == 0,
           "second migrate failed rc=%s stdout=%s stderr=%s" % (
               mig2.returncode, short_text(mig2.stdout, 300), short_text(mig2.stderr, 300)))

    st2 = stats_raw(d)
    ensure(str(st2.get("schema_version")) == "2", "schema_version changed after second migrate")
    ensure(as_int(st2.get("record_count")) == count1, "record_count changed after second migrate")
    assert_all_gets(d, original_records, "after second migrate")

    if snap_mode == "manifest":
        manifests_after = find_manifest_files(d)
        ensure(set(manifests_after) == set(manifests),
               "manifest file set changed on second migrate")
        snap_after = snapshot_files(manifests_after)
        ensure(snap_after == manifest_snapshot,
               "manifest content changed on second migrate")
    else:
        snap_after = snapshot_dir_all_except(d, {"index.json"})
        ensure(snap_after == manifest_snapshot,
               "non-index store files changed on second migrate")

    for rel, digest in seg_snapshot.items():
        p = os.path.join(d, rel)
        ensure(os.path.isfile(p) and sha256_file(p) == digest,
               "segment changed on second migrate: %s" % rel)

    cres = run_cli(["compact", "--dir", d], timeout=180)
    ensure(cres.returncode == 0,
           "compact after migrate failed rc=%s stdout=%s stderr=%s" % (
               cres.returncode, short_text(cres.stdout, 300), short_text(cres.stderr, 300)))

    v2, rp2 = verify_raw(d)
    ensure(v2.returncode == 0,
           "verify failed after migrate+compact rc=%s report=%s" % (
               v2.returncode, short_text(report_text(rp2), 350)))
    assert_all_gets(d, original_records, "after migrate+compact")

    new_key = "zz_migrate_new"
    new_val = "migrate_new_value"
    pres = put_record(d, new_key, new_val)
    ensure(pres.returncode == 0,
           "new put after migrate+compact failed rc=%s stderr=%s" % (
               pres.returncode, short_text(pres.stderr, 300)))
    got_new = get_canonical(d, new_key)
    ensure(got_new == new_val,
           "new key after migrate+compact mismatch: got=%s expected=%s" % (
               short_text(got_new, 100), new_val))

    if original_records:
        overwrite_key = next(iter(original_records.keys()))
        overwrite_val = "latest_overwritten_value"
        pres2 = put_record(d, overwrite_key, overwrite_val)
        ensure(pres2.returncode == 0,
               "overwrite after migrate+compact failed rc=%s stderr=%s" % (
                   pres2.returncode, short_text(pres2.stderr, 300)))
        got_ow = get_canonical(d, overwrite_key)
        ensure(got_ow == overwrite_val,
               "latest value after overwrite incorrect: got=%s expected=%s" % (
                   short_text(got_ow, 100), overwrite_val))

    v3, rp3 = verify_raw(d)
    ensure(v3.returncode == 0,
           "final verify failed after migrate/compact/new writes rc=%s report=%s" % (
               v3.returncode, short_text(report_text(rp3), 350)))


def main():
    global WORKSPACE, BASE_RECORDS, NEW_RECORDS
    checks = []
    failures = []

    if len(sys.argv) != 2:
        out = {
            "pass": False,
            "checks": [{"name": "argument_check", "pass": False}],
            "failures": ["usage: python3 check.py <workspace_dir>"],
        }
        print(json.dumps(out, ensure_ascii=False))
        return 1

    WORKSPACE = os.path.abspath(sys.argv[1])
    if not os.path.isdir(WORKSPACE):
        out = {
            "pass": False,
            "checks": [{"name": "workspace_exists", "pass": False}],
            "failures": ["workspace directory does not exist: %s" % WORKSPACE],
        }
        print(json.dumps(out, ensure_ascii=False))
        return 1

    BASE_RECORDS = {}
    NEW_RECORDS = {}
    tmp_root = tempfile.mkdtemp(prefix="segstore_accept_")

    def add_result(name, ok, msg=None):
        checks.append({"name": name, "pass": bool(ok)})
        if not ok:
            failures.append("%s: %s" % (name, short_text(msg or "failed", 700)))

    def execute(name, fn):
        try:
            fn()
            add_result(name, True)
        except Exception as e:
            add_result(name, False, "%s: %s" % (type(e).__name__, e))

    try:
        master_dir = os.path.join(tmp_root, "master")
        master_ready = False
        master_error = None
        try:
            setup_master(master_dir)
            master_ready = True
        except Exception as e:
            master_error = "%s: %s" % (type(e).__name__, e)

        if not master_ready:
            add_result("1_index_delete_repair_200", False, "master setup failed: " + master_error)
            add_result("2_tail_recover_200", False, "master setup failed: " + master_error)
        else:
            execute("1_index_delete_repair_200",
                    lambda: test_1(tmp_root, master_dir))
            execute("2_tail_recover_200",
                    lambda: test_2(tmp_root, master_dir))

        base220_dir = os.path.join(tmp_root, "base220")
        base220_ready = False
        base220_error = None
        if master_ready:
            try:
                prepare_base220(master_dir, base220_dir)
                base220_ready = True
            except Exception as e:
                base220_error = "%s: %s" % (type(e).__name__, e)

        if not base220_ready:
            reason = "base220 preparation failed: " + (base220_error or master_error or "unknown")
            add_result("3_replica_repair_220", False, reason)
            add_result("4_quarantine_no_replica", False, reason)
        else:
            execute("3_replica_repair_220",
                    lambda: test_3(tmp_root, base220_dir))
            execute("4_quarantine_no_replica",
                    lambda: test_4(tmp_root, base220_dir))

        if not master_ready:
            for nm in (
                "5a_rollover_fault_recovery",
                "5b_compact_fault_recovery",
                "5c_manifest_index_fault_recovery",
            ):
                add_result(nm, False, "master setup failed: " + master_error)
        else:
            execute("5a_rollover_fault_recovery",
                    lambda: test_5a(tmp_root, master_dir))
            execute("5b_compact_fault_recovery",
                    lambda: test_5b(tmp_root, master_dir))
            execute("5c_manifest_index_fault_recovery",
                    lambda: test_5c(tmp_root, master_dir))

        execute("6_v1_migrate_compact_idempotent",
                lambda: test_6(WORKSPACE, tmp_root))

    except Exception as e:
        add_result("unexpected_harness_error", False, "%s: %s" % (type(e).__name__, e))
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)

    all_pass = len(failures) == 0 and all(c.get("pass") for c in checks)
    out = {
        "pass": bool(all_pass),
        "checks": checks,
        "failures": failures,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if all_pass else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        result = {
            "pass": False,
            "checks": [{"name": "fatal_script_error", "pass": False}],
            "failures": ["%s: %s" % (type(e).__name__, short_text(e, 700))],
        }
        print(json.dumps(result, ensure_ascii=False))
        sys.exit(1)
