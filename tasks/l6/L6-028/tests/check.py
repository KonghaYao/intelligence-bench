#!/usr/bin/env python3
import sys
import os
import re
import json
import time
import signal
import hashlib
import tempfile
import subprocess
import threading
import unicodedata
from pathlib import Path

WORKSPACE = None
TEMP_ROOT = None
MODULE = "segmentd"

MAIN_HELP = ""
SUB_HELP = {}
MAIN_OPTS = set()
SUB_OPTS = {}

BUILD_CFG = None
SEARCH_CFG = None
INGEST_CFG = None
FILTER_CFG = None
V1_BUILD_ARGS = None

CHECKS = []
FAILURES = []


def record(name, passed, detail=None):
    CHECKS.append({"name": name, "pass": bool(passed)})
    if not passed:
        FAILURES.append(f"{name}: {detail or 'failed'}")


def run_check(name, fn):
    try:
        fn()
        record(name, True)
    except Exception as e:
        record(name, False, str(e))


def assert_true(cond, msg):
    if not cond:
        raise AssertionError(msg)


def norm_key(k):
    return re.sub(r"[^a-z0-9]+", "_", str(k).lower()).strip("_")


def opts_from_help(text):
    return set(re.findall(r"--[A-Za-z][A-Za-z0-9_-]*", text or ""))


def base_env():
    env = os.environ.copy()
    old_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(WORKSPACE) + (os.pathsep + old_pp if old_pp else "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    if TEMP_ROOT is not None:
        env["TMPDIR"] = str(TEMP_ROOT)
        env["HOME"] = str(TEMP_ROOT)
    return env


def exec_py(args_after_module, timeout=90):
    cmd = [sys.executable, "-m", MODULE] + list(args_after_module)
    p = subprocess.run(
        cmd,
        cwd=str(WORKSPACE),
        env=base_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )
    return (
        p.returncode,
        p.stdout.decode("utf-8", "replace"),
        p.stderr.decode("utf-8", "replace"),
    )


def popen_py(args_after_module):
    cmd = [sys.executable, "-m", MODULE] + list(args_after_module)
    return subprocess.Popen(
        cmd,
        cwd=str(WORKSPACE),
        env=base_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )


def kill_process_group(p):
    try:
        os.killpg(os.getpgid(p.pid), signal.SIGKILL)
    except Exception:
        try:
            p.kill()
        except Exception:
            pass


def pick_opt(opt_set, candidates, fallback=None):
    for c in candidates:
        if c in opt_set:
            return c
    return fallback


def sub_store_opt(sub):
    opts = SUB_OPTS.get(sub, set()) | MAIN_OPTS
    return pick_opt(
        opts,
        [
            "--store",
            "--store-dir",
            "--data-dir",
            "--index-dir",
            "--index",
            "--db",
            "--dir",
        ],
        "--store",
    )


def discover_help():
    global MAIN_HELP, SUB_HELP, MAIN_OPTS, SUB_OPTS
    rc, out, err = exec_py(["--help"], timeout=30)
    MAIN_HELP = (out or "") + "\n" + (err or "")
    MAIN_OPTS = opts_from_help(MAIN_HELP)
    if rc != 0 and "usage" not in MAIN_HELP.lower():
        raise AssertionError(f"python -m {MODULE} --help failed: rc={rc}, stderr={err[:500]}")
    for sub in [
        "build",
        "ingest",
        "search",
        "maintain",
        "migrate",
        "rollback",
        "replay",
    ]:
        r, o, e = exec_py([sub, "--help"], timeout=30)
        text = (o or "") + "\n" + (e or "")
        SUB_HELP[sub] = text
        SUB_OPTS[sub] = opts_from_help(text)
        if r != 0 and "usage" not in text.lower():
            raise AssertionError(f"subcommand {sub} help failed: {e[:300]}")


def serializer_payload(name, docs):
    if name == "json_list":
        return json.dumps(docs, ensure_ascii=False), ".json"
    if name == "documents":
        return json.dumps({"documents": docs}, ensure_ascii=False), ".json"
    if name == "docs":
        return json.dumps({"docs": docs}, ensure_ascii=False), ".json"
    if name == "corpus":
        return json.dumps({"corpus": docs}, ensure_ascii=False), ".json"
    if name == "jsonl":
        return "\n".join(json.dumps(d, ensure_ascii=False) for d in docs) + "\n", ".jsonl"
    if name == "map":
        obj = {}
        for d in docs:
            dd = dict(d)
            ident = str(dd.pop("id", dd.pop("doc_id", "")))
            obj[ident] = dd
        return json.dumps(obj, ensure_ascii=False), ".json"
    raise ValueError(f"unknown serializer {name}")


def write_temp_file(text, suffix):
    fd, path = tempfile.mkstemp(dir=str(TEMP_ROOT), suffix=suffix)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    return Path(path)


def deep_extract_ids(obj):
    result = []

    def add_scalar(x):
        if isinstance(x, (str, int)):
            s = str(x)
            if s:
                result.append(s)

    def walk(x):
        if x is None:
            return
        if isinstance(x, (str, int)):
            add_scalar(x)
            return
        if isinstance(x, list):
            for item in x:
                walk(item)
            return
        if isinstance(x, dict):
            lower = {str(k).lower(): k for k in x.keys()}
            for keyname in [
                "results",
                "result",
                "hits",
                "documents",
                "docs",
                "matches",
                "items",
                "ids",
                "data",
            ]:
                if keyname in lower:
                    walk(x[lower[keyname]])
                    return
            for keyname in ["id", "doc_id", "document_id", "docid"]:
                if keyname in lower:
                    v = x[lower[keyname]]
                    if isinstance(v, (str, int)):
                        result.append(str(v))
                        return
            meta = {
                "total",
                "count",
                "query",
                "terms",
                "limit",
                "offset",
                "latency",
                "latency_ms",
                "elapsed_ms",
                "took_ms",
            }
            if x and not any(k in lower for k in meta):
                vals = list(x.values())
                if all(isinstance(v, (dict, list)) for v in vals):
                    for k in x.keys():
                        result.append(str(k))
                    return
            for v in x.values():
                if isinstance(v, (dict, list)):
                    walk(v)

    walk(obj)
    seen = set()
    out = []
    for s in result:
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


def parse_json_output(text):
    objs = []
    s = (text or "").strip()
    if not s:
        return objs
    try:
        return [json.loads(s)]
    except Exception:
        pass
    for line in s.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            objs.append(json.loads(line))
        except Exception:
            pass
    if objs:
        return objs
    try:
        i = min([p for p in [s.find("["), s.find("{")] if p >= 0] or [-1])
        if i >= 0:
            tail = s[i:]
            try:
                return [json.loads(tail)]
            except Exception:
                pass
    except Exception:
        pass
    return objs


def extract_ids_from_output(text):
    objs = parse_json_output(text)
    if objs:
        ids = []
        for o in objs:
            ids.extend(deep_extract_ids(o))
        seen = set()
        return [x for x in ids if not (x in seen or seen.add(x))]
    ids = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        line = re.sub(r"^(?:[-*•]|\d+[.)])\s*", "", line)
        if "\t" in line:
            tok = line.split("\t", 1)[0].strip()
        else:
            tok = re.split(r"\s+", line, maxsplit=1)[0].strip()
        if tok and not tok.lower().startswith(("total", "query", "count", "error")):
            ids.append(tok)
    seen = set()
    return [x for x in ids if not (x in seen or seen.add(x))]


def search_cmd_args(store, query, extra_args=None):
    assert_true(SEARCH_CFG is not None, "search command not discovered")
    args = [sub_store_opt("search"), str(store)]
    if SEARCH_CFG["qopt"]:
        args += [SEARCH_CFG["qopt"], query]
    else:
        args += [query]
    args += SEARCH_CFG.get("extra", [])
    lim = SEARCH_CFG.get("limit_opt")
    if lim:
        args += [lim, "1000000"]
    if extra_args:
        args += list(extra_args)
    return args


def search_ids(store, query, extra_args=None, timeout=45):
    args = ["search"] + search_cmd_args(store, query, extra_args)
    rc, out, err = exec_py(args, timeout=timeout)
    assert_true(rc == 0, f"search failed rc={rc}: {err[:500]}")
    ids = extract_ids_from_output(out)
    return ids, out


def find_search_config(store, query, expected_ids):
    opts = SUB_OPTS.get("search", set())
    qopt_candidates = []
    for c in ["--query", "--text", "--q", "--terms", "--query-text"]:
        if c in opts:
            qopt_candidates.append(c)
    qopt_candidates.append(None)

    extras = [[]]
    if "--json" in opts:
        extras.append(["--json"])
    if "--format" in opts:
        extras.append(["--format", "json"])
    if "--output-format" in opts:
        extras.append(["--output-format", "json"])

    limit_opt = pick_opt(opts, ["--limit", "--max-results", "--top-k", "--max-docs"])

    for qopt in qopt_candidates:
        for ex in extras:
            args = [sub_store_opt("search"), str(store)]
            if qopt:
                args += [qopt, query]
            else:
                args += [query]
            args += ex
            if limit_opt:
                args += [limit_opt, "1000000"]
            rc, out, err = exec_py(["search"] + args, timeout=30)
            if rc != 0:
                continue
            got = extract_ids_from_output(out)
            if set(got) == set(expected_ids):
                return {
                    "qopt": qopt,
                    "extra": ex,
                    "limit_opt": limit_opt,
                }
    raise AssertionError(f"could not discover working search invocation (stderr={err[:300]})")


def input_opt_candidates(sub):
    opts = SUB_OPTS.get(sub, set())
    found = []
    for c in [
        "--input",
        "--corpus",
        "--file",
        "--data",
        "--source",
        "--documents",
        "--batch",
        "--operations",
        "--ops",
        "--path",
    ]:
        if c in opts:
            found.append(c)
    found.append(None)
    return found


def discover_build_and_search():
    global BUILD_CFG, SEARCH_CFG
    probe_docs = [
        {"id": "p1", "text": "alpha βeta"},
        {"id": "p2", "text": "alpha beta"},
        {"id": "p3", "text": "gamma"},
    ]
    builders = [
        "json_list",
        "documents",
        "docs",
        "jsonl",
        "corpus",
        "map",
    ]
    candidate_count = 0
    last_err = ""
    for iser in builders:
        text, suffix = serializer_payload(iser, probe_docs)
        for inopt in input_opt_candidates("build"):
            for make_existing in [False, True]:
                candidate_count += 1
                store = TEMP_ROOT / "discover_build" / f"s{candidate_count}"
                store.parent.mkdir(parents=True, exist_ok=True)
                if make_existing:
                    store.mkdir(parents=True, exist_ok=True)
                f = write_temp_file(text, suffix)
                args = [sub_store_opt("build"), str(store)]
                if inopt:
                    args += [inopt, str(f)]
                else:
                    args += [str(f)]
                rc, out, err = exec_py(["build"] + args, timeout=60)
                try:
                    f.unlink()
                except Exception:
                    pass
                if rc != 0:
                    last_err = err[:400]
                    continue
                try:
                    cfg = find_search_config(store, "alpha beta", {"p2"})
                except Exception as e2:
                    last_err = str(e2)
                    continue
                SEARCH_CFG = cfg
                BUILD_CFG = {
                    "serializer": iser,
                    "input_opt": inopt,
                    "store_opt": sub_store_opt("build"),
                }
                return
    raise AssertionError(f"could not discover working build/search invocation: {last_err}")


def build_store(store, docs, timeout=120):
    assert_true(BUILD_CFG is not None, "build config unavailable")
    store = Path(store)
    store.parent.mkdir(parents=True, exist_ok=True)
    text, suffix = serializer_payload(BUILD_CFG["serializer"], docs)
    f = write_temp_file(text, suffix)
    args = [BUILD_CFG["store_opt"], str(store)]
    if BUILD_CFG["input_opt"]:
        args += [BUILD_CFG["input_opt"], str(f)]
    else:
        args += [str(f)]
    try:
        rc, out, err = exec_py(["build"] + args, timeout=timeout)
    finally:
        try:
            f.unlink()
        except Exception:
            pass
    assert_true(rc == 0, f"build failed rc={rc}: {err[:500]}")
    return out


def make_up_record(mode, doc):
    d = dict(doc)
    if mode == "plain":
        return d
    if mode == "op_upsert_flat":
        r = {"op": "upsert"}
        r.update(d)
        return r
    if mode == "op_put_flat":
        r = {"op": "put"}
        r.update(d)
        return r
    if mode == "op_upsert_doc":
        return {"op": "upsert", "doc": d}
    if mode == "op_put_doc":
        return {"op": "put", "doc": d}
    raise ValueError(mode)


def make_delete_entry(kind, ident):
    if kind == "delete_true":
        return {"id": ident, "delete": True}
    if kind == "deleted_true":
        return {"id": ident, "deleted": True}
    if kind == "tombstone_true":
        return {"id": ident, "tombstone": True}
    if kind == "_deleted_true":
        return {"id": ident, "_deleted": True}
    if kind == "op_delete_flat":
        return {"id": ident, "op": "delete"}
    if kind == "op_delete_first":
        return {"op": "delete", "id": ident}
    if kind == "op_remove":
        return {"op": "remove", "id": ident}
    if kind == "delete_null_text":
        return {"id": ident, "text": None, "delete": True}
    if kind == "ud_id_string":
        return ident
    if kind == "ud_id_dict":
        return {"id": ident}
    if kind == "ud_doc_id_dict":
        return {"doc_id": ident}
    raise ValueError(kind)


def serialize_records(wrap, records):
    if wrap == "list":
        return json.dumps(records, ensure_ascii=False), ".json"
    if wrap == "documents":
        return json.dumps({"documents": records}, ensure_ascii=False), ".json"
    if wrap == "docs":
        return json.dumps({"docs": records}, ensure_ascii=False), ".json"
    if wrap == "operations":
        return json.dumps({"operations": records}, ensure_ascii=False), ".json"
    if wrap == "ops":
        return json.dumps({"ops": records}, ensure_ascii=False), ".json"
    if wrap == "jsonl":
        return "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", ".jsonl"
    raise ValueError(wrap)


def serialize_ingest_payload(wrap, up_records, delete_entries):
    if wrap == "upserts_deletes":
        return json.dumps(
            {"upserts": up_records, "deletes": delete_entries}, ensure_ascii=False
        ), ".json"
    if wrap == "upsert_delete":
        return json.dumps(
            {"upsert": up_records, "delete": delete_entries}, ensure_ascii=False
        ), ".json"
    if wrap == "adds_deletes":
        return json.dumps(
            {"adds": up_records, "deletes": delete_entries}, ensure_ascii=False
        ), ".json"
    records = list(up_records) + list(delete_entries)
    return serialize_records(wrap, records)


def prepare_ingest(store, upserts, deletes):
    assert_true(INGEST_CFG is not None, "ingest command not discovered")
    up_records = [make_up_record(INGEST_CFG["upmode"], d) for d in upserts]
    del_entries = [make_delete_entry(INGEST_CFG["delkind"], x) for x in deletes]
    text, suffix = serialize_ingest_payload(INGEST_CFG["wrap"], up_records, del_entries)
    f = write_temp_file(text, suffix)
    args = [sub_store_opt("ingest"), str(store)]
    if INGEST_CFG["input_opt"]:
        args += [INGEST_CFG["input_opt"], str(f)]
    else:
        args += [str(f)]
    return ["ingest"] + args, f


def ingest_batch(store, upserts, deletes, timeout=90):
    args, f = prepare_ingest(store, upserts, deletes)
    try:
        rc, out, err = exec_py(args, timeout=timeout)
    finally:
        try:
            f.unlink()
        except Exception:
            pass
    return rc, out, err


def discover_ingest():
    global INGEST_CFG
    templates = [
        ("list", "plain"),
        ("documents", "plain"),
        ("docs", "plain"),
        ("jsonl", "plain"),
        ("operations", "plain"),
        ("ops", "plain"),
        ("list", "op_upsert_flat"),
        ("list", "op_put_flat"),
        ("operations", "op_upsert_flat"),
        ("operations", "op_upsert_doc"),
        ("list", "op_upsert_doc"),
        ("upserts_deletes", "plain"),
        ("upsert_delete", "plain"),
        ("adds_deletes", "plain"),
    ]
    inopts = input_opt_candidates("ingest")
    trial = 0
    possible_del = [
        "delete_true",
        "deleted_true",
        "tombstone_true",
        "_deleted_true",
        "op_delete_flat",
        "op_delete_first",
        "op_remove",
        "delete_null_text",
    ]
    possible_ud_del = ["ud_id_string", "ud_id_dict", "ud_doc_id_dict"]

    for wrap, upmode in templates:
        for inopt in inopts:
            trial += 1
            store = TEMP_ROOT / "discover_ingest" / f"s{trial}"
            store.parent.mkdir(parents=True, exist_ok=True)
            try:
                build_store(
                    store,
                    [
                        {"id": "ing1", "text": "keepword alpha"},
                        {"id": "ing2", "text": "otherword beta"},
                    ],
                )
            except Exception:
                continue

            up_record = make_up_record(upmode, {"id": "ing3", "text": "addedword alpha"})
            if wrap in ("upserts_deletes", "upsert_delete", "adds_deletes"):
                text, suffix = serialize_ingest_payload(wrap, [up_record], [])
            else:
                text, suffix = serialize_records(wrap, [up_record])
            f = write_temp_file(text, suffix)
            args = [sub_store_opt("ingest"), str(store)]
            if inopt:
                args += [inopt, str(f)]
            else:
                args += [str(f)]
            try:
                rc, out, err = exec_py(["ingest"] + args, timeout=45)
            finally:
                try:
                    f.unlink()
                except Exception:
                    pass
            if rc != 0:
                continue
            try:
                ids, _ = search_ids(store, "addedword")
            except Exception:
                continue
            if set(ids) != {"ing3"}:
                continue

            del_candidates = possible_ud_del if wrap in (
                "upserts_deletes",
                "upsert_delete",
                "adds_deletes",
            ) else possible_del
            if upmode != "plain":
                del_candidates = [
                    "op_delete_first",
                    "op_delete_flat",
                    "delete_true",
                    "deleted_true",
                ] + [x for x in del_candidates if x not in ("op_delete_first", "op_delete_flat", "delete_true", "deleted_true")]

            for delkind in del_candidates:
                # Reset because a failed request must not matter, but isolate each delete probe.
                st2 = TEMP_ROOT / "discover_ingest" / f"s{trial}_{delkind}"
                st2.parent.mkdir(parents=True, exist_ok=True)
                try:
                    build_store(
                        st2,
                        [
                            {"id": "ing1", "text": "keepword alpha"},
                            {"id": "ing2", "text": "otherword beta"},
                        ],
                    )
                except Exception:
                    continue
                INGEST_CFG = {
                    "wrap": wrap,
                    "upmode": upmode,
                    "delkind": delkind,
                    "input_opt": inopt,
                }
                rc2, out2, err2 = ingest_batch(st2, [], ["ing1"])
                if rc2 != 0:
                    continue
                try:
                    remains, _ = search_ids(st2, "keepword")
                except Exception:
                    continue
                if not remains:
                    return

    INGEST_CFG = None
    raise AssertionError("could not discover a working ingest batch/delete encoding")


def tokenize_text(s):
    s = unicodedata.normalize("NFKC", str(s)).casefold()
    tokens = []
    buf = []
    for ch in s:
        if ch.isalnum():
            buf.append(ch)
        else:
            if buf:
                tokens.append("".join(buf))
                buf = []
    if buf:
        tokens.append("".join(buf))
    return tokens


def reference_match(docs, query, field_filter=None):
    qterms = tokenize_text(query)
    out = []
    for ident, doc in docs.items():
        if field_filter:
            key, val = field_filter
            actual = doc.get(key, "uncategorized" if key == "category" else None)
            if actual != val:
                continue
        toks = set(tokenize_text(doc.get("text", "")))
        if all(t in toks for t in qterms):
            out.append(ident)
    return set(out)


def make_main_corpus():
    docs = []
    for i in range(100):
        docs.append({"id": f"a-{i:03d}", "text": "atomicbase batchold"})
    for i in range(900):
        words = []
        if i % 5 == 0:
            words.append("alpha")
        if i % 7 == 0:
            words.append("beta")
        if i % 11 == 0:
            words.append("gamma")
        if i == 0:
            words.append("ＡＬＰＨＡ ﬁle Straße Café")
        if i == 1:
            words.append("alphabet")
        if i == 2:
            words.append("alpha beta gamma")
        if i % 13 == 0:
            words.append("foo_bar")
        if not words:
            words = [f"word{i}"]
        docs.append({"id": f"doc-{i:04d}", "text": " ".join(words)})
    return docs


def check_basic_semantics():
    global MAIN_STORE, MAIN_DOCS
    MAIN_STORE = TEMP_ROOT / "main_store"
    corpus = make_main_corpus()
    assert_true(len(corpus) == 1000, "internal corpus count")
    build_store(MAIN_STORE, corpus)
    ref = {d["id"]: dict(d) for d in corpus}
    MAIN_DOCS = ref

    for q in ["alpha beta", "alpha-beta", "alphabet", "gamma"]:
        expected = reference_match(ref, q)
        got, _ = search_ids(MAIN_STORE, q)
        assert_true(set(got) == expected, f"query {q!r} mismatch: got={len(got)} expected={len(expected)}")
        assert_true(len(got) == len(set(got)), f"duplicate ids in result for {q!r}")

    got1, _ = search_ids(MAIN_STORE, "file strasse café")
    exp1 = reference_match(ref, "file strasse café")
    assert_true(exp1 == {"doc-0000"}, f"internal Unicode reference mismatch: {exp1}")
    assert_true(set(got1) == exp1, f"Unicode NFKC/casefold query mismatch: {got1}")

    ids_a, _ = search_ids(MAIN_STORE, "alpha beta")
    ids_b, _ = search_ids(MAIN_STORE, "alpha beta")
    assert_true(ids_a == ids_b, "repeated query on same snapshot is not stable")


def run_concurrent_search_worker(store, query, stop_event, results, errors):
    try:
        while not stop_event.is_set():
            try:
                ids, _ = search_ids(store, query, timeout=30)
                results.append((query, tuple(ids)))
            except Exception as e:
                errors.append(str(e))
    except Exception as e:
        errors.append(str(e))


def check_atomic_batch_visibility():
    global MAIN_DOCS
    assert_true(MAIN_STORE is not None and INGEST_CFG is not None, "main store/ingest unavailable")
    old_docs = dict(MAIN_DOCS)
    upserts = []
    deletes = []
    for i in range(30):
        upserts.append({"id": f"n-{i:03d}", "text": "atomicbase atomicnew newbatch"})
    for i in range(40):
        upserts.append({"id": f"a-{i:03d}", "text": "atomicbase atomicnew updated"})
    for i in range(40, 70):
        deletes.append(f"a-{i:03d}")
    assert_true(len(upserts) + len(deletes) == 100, "atomic batch is not 100 operations")

    old_new = set()
    old_batchold = {f"a-{i:03d}" for i in range(100)}
    new_new = {f"n-{i:03d}" for i in range(30)} | {f"a-{i:03d}" for i in range(40)}
    new_batchold = {f"a-{i:03d}" for i in range(70, 100)}

    got0, _ = search_ids(MAIN_STORE, "atomicnew")
    assert_true(set(got0) == old_new, f"atomicnew before commit should be empty, got {got0[:5]}")

    stop = threading.Event()
    results = []
    errors = []
    threads = []
    for q in ["atomicnew", "atomicnew", "batchold", "batchold"]:
        t = threading.Thread(
            target=run_concurrent_search_worker,
            args=(MAIN_STORE, q, stop, results, errors),
            daemon=True,
        )
        threads.append(t)
        t.start()

    time.sleep(0.03)
    args, fpath = prepare_ingest(MAIN_STORE, upserts, deletes)
    p = popen_py(args)
    try:
        out_b, err_b = p.communicate(timeout=90)
    except subprocess.TimeoutExpired:
        kill_process_group(p)
        out_b, err_b = p.communicate()
        stop.set()
        for t in threads:
            t.join(timeout=10)
        raise AssertionError("atomic ingest timed out")
    finally:
        try:
            fpath.unlink()
        except Exception:
            pass
    stop.set()
    for t in threads:
        t.join(timeout=15)

    assert_true(not errors, f"search errors during concurrent batch: {errors[:3]}")
    rc = p.returncode
    stderr = err_b.decode("utf-8", "replace")
    assert_true(rc == 0, f"atomic ingest failed rc={rc}: {stderr[:500]}")

    for q, ids in results:
        s = set(ids)
        if q == "atomicnew":
            assert_true(
                s == old_new or s == new_new,
                f"observed half/incorrect atomicnew snapshot: {len(s)} ids",
            )
        else:
            assert_true(
                s == old_batchold or s == new_batchold,
                f"observed half/incorrect batchold snapshot: {len(s)} ids",
            )

    new_docs = {k: dict(v) for k, v in old_docs.items()}
    for d in upserts:
        new_docs[d["id"]] = dict(d)
    for ident in deletes:
        new_docs.pop(ident, None)

    for q in ["atomicnew", "batchold", "atomicbase"]:
        expected = reference_match(new_docs, q)
        got, _ = search_ids(MAIN_STORE, q)
        assert_true(set(got) == expected, f"post-commit {q!r} mismatch: {len(got)} vs {len(expected)}")

    MAIN_DOCS = new_docs


def check_duplicates_unicode_and_order():
    global MAIN_DOCS
    assert_true(MAIN_STORE is not None and INGEST_CFG is not None, "main store/ingest unavailable")
    ref = dict(MAIN_DOCS)

    u_doc = {"id": "u-001", "text": "Straße ﬁle ＡＬＰＨＡ foo_bar Café"}
    rc, out, err = ingest_batch(MAIN_STORE, [u_doc], [])
    assert_true(rc == 0, f"Unicode insert failed: {err[:300]}")
    ref[u_doc["id"]] = u_doc
    expected = reference_match(ref, "strasse file alpha foo bar café")
    got, _ = search_ids(MAIN_STORE, "strasse file alpha foo bar café")
    assert_true(set(got) == expected and "u-001" in expected, f"Unicode insert query mismatch: {got}")

    seq = [
        ([{"id": "dup-001", "text": "firstterm"}], [], "firstterm", True, "secondterm", False),
        ([{"id": "dup-001", "text": "secondterm"}], [], "secondterm", True, "firstterm", False),
        ([], ["dup-001"], "secondterm", False, "thirdterm", None),
        ([{"id": "dup-001", "text": "thirdterm"}], [], "thirdterm", True, "secondterm", False),
    ]
    for ups, dels, qmust, must_present, qother, other_present in seq:
        rc, out, err = ingest_batch(MAIN_STORE, ups, dels)
        assert_true(rc == 0, f"sequential ingest failed: {err[:300]}")
        for d in ups:
            ref[d["id"]] = dict(d)
        for x in dels:
            ref.pop(x, None)
        ids1, _ = search_ids(MAIN_STORE, qmust)
        if must_present:
            assert_true("dup-001" in set(ids1), f"dup-001 missing for {qmust}")
        else:
            assert_true("dup-001" not in set(ids1), f"dup-001 should be absent for {qmust}")
        if qother is not None:
            ids2, _ = search_ids(MAIN_STORE, qother)
            if other_present:
                assert_true("dup-001" in set(ids2), f"dup-001 unexpectedly absent for {qother}")
            else:
                assert_true("dup-001" not in set(ids2), f"dup-001 unexpectedly present for {qother}")
    MAIN_DOCS = ref


def check_crash_recovery():
    assert_true(BUILD_CFG is not None and INGEST_CFG is not None and SEARCH_CFG is not None, "CLI unavailable")
    delays = [0.002, 0.012, 0.035, 0.07]
    killed_any = False

    for rnd, delay in enumerate(delays):
        store = TEMP_ROOT / "crash_store" / f"r{rnd}"
        base = [
            {"id": f"crash-{i:04d}", "text": f"allmarker initial token{i}"}
            for i in range(500)
        ]
        build_store(store, base)
        old_set = {d["id"] for d in base}

        upserts = []
        deletes = []
        for i in range(30):
            upserts.append(
                {
                    "id": f"crashadd-{rnd}-{i:03d}",
                    "text": f"allmarker roundnew{rnd} added",
                }
            )
        for i in range(40):
            upserts.append(
                {
                    "id": f"crash-{i:04d}",
                    "text": f"allmarker roundnew{rnd} updated token{i}",
                }
            )
        for i in range(40, 70):
            deletes.append(f"crash-{i:04d}")

        new_set = set(old_set)
        for d in upserts:
            new_set.add(d["id"])
        for x in deletes:
            new_set.discard(x)

        args, fpath = prepare_ingest(store, upserts, deletes)
        p = popen_py(args)
        time.sleep(delay)
        if p.poll() is None:
            kill_process_group(p)
            killed_any = True
        try:
            p.communicate(timeout=30)
        finally:
            try:
                fpath.unlink()
            except Exception:
                pass

        ids, _ = search_ids(store, "allmarker", timeout=45)
        assert_true(len(ids) == len(set(ids)), f"crash round {rnd}: duplicate document versions in results")
        s = set(ids)
        assert_true(
            s == old_set or s == new_set,
            f"crash round {rnd}: recovered set is neither old nor complete new (got {len(s)})",
        )

        marker_ids, _ = search_ids(store, f"roundnew{rnd}", timeout=45)
        if s == new_set:
            expected_marker = {
                d["id"] for d in upserts
            }
            assert_true(
                set(marker_ids) == expected_marker,
                f"crash round {rnd}: complete new set but marker query incomplete",
            )
        else:
            assert_true(
                not marker_ids,
                f"crash round {rnd}: old set retained but new marker visible",
            )

    assert_true(killed_any, "could not actually SIGKILL any ingest process for crash recovery test")

    # Also SIGKILL a maintenance/GC process and verify readability afterward.
    store = TEMP_ROOT / "crash_store" / "gc"
    docs = [{"id": f"gc-{i:03d}", "text": "gcterm common"} for i in range(120)]
    build_store(store, docs)
    for i in range(120, 150):
        rc, _, err = ingest_batch(store, [{"id": f"gc-{i:03d}", "text": "gcterm common"}], [])
        assert_true(rc == 0, f"gc fixture ingest failed: {err[:200]}")
    rc, _, err = ingest_batch(store, [], [f"gc-{i:03d}" for i in range(30)])
    assert_true(rc == 0, f"gc fixture delete failed: {err[:200]}")

    mopts = SUB_OPTS.get("maintain", set())
    margs = [sub_store_opt("maintain"), str(store)]
    p = popen_py(["maintain"] + margs)
    time.sleep(0.01)
    if p.poll() is None:
        kill_process_group(p)
    try:
        p.communicate(timeout=30)
    except Exception:
        kill_process_group(p)
    ids, _ = search_ids(store, "gcterm", timeout=45)
    assert_true(len(ids) == 120, f"after killed GC, expected 120 live docs, got {len(ids)}")


def metric_sources(store, extra_text=None):
    sources = []
    if extra_text:
        objs = parse_json_output(extra_text)
        if objs:
            sources.extend(objs)
    p = Path(store)
    if p.is_dir():
        files = []
        for root, dirs, names in os.walk(str(p)):
            dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git")]
            for n in names:
                q = Path(root) / n
                low = n.lower()
                if low.endswith(".json") or low.endswith(".jsonl"):
                    try:
                        files.append((q.stat().st_mtime, q))
                    except Exception:
                        pass
        files.sort(reverse=True)
        for _, q in files[:300]:
            try:
                if q.stat().st_size > 12 * 1024 * 1024:
                    continue
                text = q.read_text(encoding="utf-8", errors="replace")
                objs = parse_json_output(text)
                sources.extend(objs)
            except Exception:
                pass
    return sources


def deep_collect_keys_values(obj, out_pairs):
    if isinstance(obj, dict):
        for k, v in obj.items():
            out_pairs.append((norm_key(k), v))
            deep_collect_keys_values(v, out_pairs)
    elif isinstance(obj, list):
        for x in obj:
            deep_collect_keys_values(x, out_pairs)


def first_metric(store, aliases, extra_text=None, want_list=False):
    wanted = {norm_key(a) for a in aliases}
    for src in metric_sources(store, extra_text):
        pairs = []
        deep_collect_keys_values(src, pairs)
        for k, v in pairs:
            if k in wanted:
                if want_list and isinstance(v, list):
                    return v
                if not want_list and isinstance(v, list):
                    return v
                return v
    return None


def to_number(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v)
        except Exception:
            return None
    return None


def metric_segment_count(store, extra_text=None):
    v = first_metric(
        store,
        [
            "segments",
            "segment_count",
            "active_segments",
            "num_segments",
            "segments_after",
            "segments_before",
            "segment_num",
        ],
        extra_text,
    )
    if isinstance(v, list):
        return len(v)
    n = to_number(v)
    return int(n) if n is not None else None


def metric_tombstone_ratio(store, extra_text=None):
    for alias in [
        "tombstone_ratio",
        "deleted_ratio",
        "deletion_ratio",
        "tombstone_fraction",
        "tombstones_ratio",
    ]:
        v = first_metric(store, [alias], extra_text)
        n = to_number(v)
        if n is not None:
            return n
    tc = first_metric(store, ["tombstones", "tombstone_count", "deleted_count"], extra_text)
    ac = first_metric(store, ["live_docs", "documents", "live_count", "record_count"], extra_text)
    if isinstance(tc, list):
        tc = len(tc)
    if isinstance(ac, list):
        ac = len(ac)
    n1, n2 = to_number(tc), to_number(ac)
    if n1 is not None and n2 and n2 > 0:
        return n1 / (n1 + n2)
    return None


def metric_merge_events(store, extra_text=None):
    v = first_metric(store, ["merge_events", "merges", "merge_event_count"], extra_text)
    if isinstance(v, list):
        return len(v), v
    n = to_number(v)
    if n is not None:
        return int(n), []
    # Look for event records.
    evs = []
    for src in metric_sources(store, extra_text):
        stack = [src]
        while stack:
            x = stack.pop()
            if isinstance(x, dict):
                typ = " ".join(
                    str(x.get(k, "")) for k in ("type", "event", "kind", "name", "action")
                ).lower()
                if "merge" in typ and ("bytes" in {norm_key(k) for k in x.keys()} or "bytes_written" in {norm_key(k) for k in x.keys()}):
                    evs.append(x)
                stack.extend(x.values())
            elif isinstance(x, list):
                stack.extend(x)
    return len(evs), evs


def metric_merge_bytes(store, extra_text=None):
    v = first_metric(
        store,
        [
            "merge_bytes_written",
            "merged_bytes",
            "merge_bytes",
            "bytes_written",
            "total_merge_bytes",
        ],
        extra_text,
    )
    n = to_number(v)
    return n if n is not None else 0.0


def metric_budget_bytes(store, extra_text=None):
    v = first_metric(
        store,
        [
            "merge_budget_bytes",
            "max_merge_bytes",
            "budget_bytes",
            "merge_bytes_budget",
            "per_round_budget_bytes",
            "write_budget_bytes",
        ],
        extra_text,
    )
    n = to_number(v)
    return n if n is not None and n > 0 else None


def maintain_args(store, extra=None):
    opts = SUB_OPTS.get("maintain", set())
    args = [sub_store_opt("maintain"), str(store)]
    if "--json" in opts:
        args.append("--json")
    if extra:
        args += list(extra)
    return ["maintain"] + args


def run_maintain(store, extra=None, timeout=90):
    args = maintain_args(store, extra)
    rc, out, err = exec_py(args, timeout=timeout)
    return rc, out, err


def check_maintenance_compaction_and_budget():
    assert_true(BUILD_CFG is not None and INGEST_CFG is not None, "CLI unavailable")
    store = TEMP_ROOT / "maintenance_store"
    build_store(store, [{"id": "maint-0000", "text": "maintterm commonlive"}])
    for i in range(1, 80):
        rc, _, err = ingest_batch(store, [{"id": f"maint-{i:04d}", "text": "maintterm commonlive"}], [], timeout=45)
        assert_true(rc == 0, f"small segment ingest {i} failed: {err[:200]}")

    rc, _, err = ingest_batch(store, [], [f"maint-{i:04d}" for i in range(24)], timeout=45)
    assert_true(rc == 0, f"maintenance delete batch failed: {err[:300]}")

    before_segments = metric_segment_count(store)
    assert_true(before_segments is not None, "cannot observe segment count before maintenance")
    assert_true(before_segments >= 70, f"expected ~80 segments before maintenance, got {before_segments}")

    # Pass a bounded budget where an explicit bytes option exists.
    extra = []
    mopts = SUB_OPTS.get("maintain", set())
    budget_opt = pick_opt(
        mopts,
        [
            "--budget-bytes",
            "--merge-budget-bytes",
            "--max-merge-bytes",
            "--budget",
        ],
    )
    configured_budget = None
    if budget_opt:
        configured_budget = 2_000_000
        extra = [budget_opt, str(configured_budget)]

    rc, out, err = run_maintain(store, extra=extra, timeout=120)
    assert_true(rc == 0, f"maintain failed rc={rc}: {err[:500]}")

    after_segments = metric_segment_count(store, out)
    assert_true(after_segments is not None, "cannot observe segment count after maintenance")
    assert_true(
        after_segments < before_segments,
        f"segment count did not decrease: {before_segments} -> {after_segments}",
    )
    assert_true(
        after_segments <= max(before_segments - 10, int(before_segments * 0.75)),
        f"segment count decrease not significant enough: {before_segments} -> {after_segments}",
    )

    tr_before_probe = 0.30
    after_tr = metric_tombstone_ratio(store, out)
    if after_tr is not None:
        assert_true(
            after_tr < 0.20,
            f"tombstone ratio not significantly reduced: {after_tr:.3f}",
        )

    ev_count, evs = metric_merge_events(store, out)
    bytes_written = metric_merge_bytes(store, out)
    assert_true(ev_count > 0 or bytes_written > 0, "no merge work/events recorded")
    assert_true(bytes_written > 0, "merge_bytes_written not positive after compaction")

    if configured_budget is not None:
        # Allow the reported cumulative value to be the larger total if older runs are included.
        assert_true(bytes_written <= configured_budget * 4 + 1, f"merge bytes {bytes_written} exceeds bounded budget")
    else:
        b = metric_budget_bytes(store, out)
        if b is not None:
            assert_true(bytes_written <= b + 1, f"merge bytes {bytes_written} exceeds reported budget {b}")

    if evs:
        found_trigger = False
        for e in evs:
            keys = {norm_key(k) for k in e.keys()}
            if any(
                k in keys
                for k in [
                    "small_segments",
                    "small_segment_count",
                    "tombstone_ratio",
                    "deleted_ratio",
                    "query_p99_ms",
                    "p99_ms",
                    "latency_ms",
                    "write_amplification",
                    "trigger",
                    "trigger_metrics",
                    "reason",
                ]
            ):
                found_trigger = True
                break
        assert_true(found_trigger, "merge events do not record triggering metrics")

    # Stable-load immediate maintenance must not repeatedly rewrite everything.
    first_bytes = bytes_written
    cumulative = bytes_written
    round_bytes = []
    for _ in range(3):
        rc2, out2, err2 = run_maintain(store, extra=extra, timeout=90)
        assert_true(rc2 == 0, f"followup maintain failed: {err2[:300]}")
        now = metric_merge_bytes(store, out2)
        delta = max(0.0, now - cumulative)
        round_bytes.append(delta)
        cumulative = max(cumulative, now)

    # Immediate rounds should be mostly cooldown-suppressed; allow one bounded catch-up round.
    nonzero = [x for x in round_bytes if x > 1.0]
    assert_true(
        len(nonzero) <= 1,
        f"maintenance rewrote segments in multiple immediate rounds: {round_bytes}",
    )
    if nonzero:
        cap = configured_budget if configured_budget else (metric_budget_bytes(store) or 2_000_000)
        assert_true(max(nonzero) <= cap + 1, f"cooldown/catch-up round exceeded budget: {nonzero}, cap={cap}")

    assert_true(first_bytes > 0, "first maintenance round wrote no merge output")


def check_metrics_contract():
    assert_true(MAIN_STORE is not None, "no stores available for metrics check")
    stores = [MAIN_STORE, TEMP_ROOT / "maintenance_store"]
    keys = set()
    found_metric_file = False
    for st in stores:
        p = Path(st)
        if not p.exists():
            continue
        for root, dirs, names in os.walk(str(p)):
            dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git")]
            for n in names:
                low = n.lower()
                if not (low.endswith(".json") or low.endswith(".jsonl")):
                    continue
                if not any(w in low or w in root.lower() for w in ("metric", "telemetry", "stats")):
                    continue
                q = Path(root) / n
                try:
                    if q.stat().st_size > 8 * 1024 * 1024:
                        continue
                    objs = parse_json_output(q.read_text(encoding="utf-8", errors="replace"))
                except Exception:
                    continue
                if not objs:
                    continue
                found_metric_file = True
                pairs = []
                for o in objs:
                    deep_collect_keys_values(o, pairs)
                for k, _ in pairs:
                    keys.add(k)
    assert_true(found_metric_file, "no persistent metrics file found in stores")

    def has_any(substrings):
        for k in keys:
            for s in substrings:
                if s in k:
                    return True
        return False

    required = [
        ("segments", ["segment"]),
        ("tombstone/deletion ratio", ["tombstone", "deleted_ratio", "deletion_ratio"]),
        ("query latency", ["latency", "p99", "p95"]),
        ("merge work", ["merge"]),
        ("disk watermark", ["disk"]),
        ("commit latency", ["commit"]),
        ("manifest generation", ["generation", "manifest_gen"]),
    ]
    missing = [label for label, subs in required if not has_any(subs)]
    assert_true(not missing, f"metrics missing required categories: {missing}")


def check_rollback_and_migration():
    global FILTER_CFG
    assert_true(BUILD_CFG is not None and INGEST_CFG is not None and SEARCH_CFG is not None, "CLI unavailable")

    migrate_opts = SUB_OPTS.get("migrate", set()) | MAIN_OPTS
    store_opt = sub_store_opt("migrate")
    assert_true(store_opt in (migrate_opts | {"--store"}), "migrate --store option unavailable")

    docs = [
        {"id": f"mig-{i:04d}", "text": "migcommon legacyword"}
        for i in range(300)
    ]
    ref = {d["id"]: dict(d) for d in docs}

    def build_v1_at(path):
        assert_true(V1_BUILD_ARGS is not None, "no v1 build mode discovered")
        text, suffix = serializer_payload(BUILD_CFG["serializer"], docs)
        f = write_temp_file(text, suffix)
        args = [BUILD_CFG["store_opt"], str(path)]
        if BUILD_CFG["input_opt"]:
            args += [BUILD_CFG["input_opt"], str(f)]
        else:
            args += [str(f)]
        args += list(V1_BUILD_ARGS)
        try:
            rc, out, err = exec_py(["build"] + args, timeout=120)
        finally:
            try:
                f.unlink()
            except Exception:
                pass
        assert_true(rc == 0, f"v1 build failed rc={rc}: {err[:500]}")

    mv1 = TEMP_ROOT / "migration_v1_store"
    build_v1_at(mv1)

    index_files_before = []
    for root, _, names in os.walk(str(mv1)):
        for n in names:
            if n.lower() == "index.json":
                index_files_before.append(Path(root) / n)
    assert_true(index_files_before, "v1 store has no index.json as specified for v1 monolithic format")

    def sha256_file(p):
        h = hashlib.sha256()
        with open(p, "rb") as f:
            while True:
                b = f.read(65536)
                if not b:
                    break
                h.update(b)
        return h.hexdigest()

    v1_hashes = {sha256_file(p) for p in index_files_before}
    for p in index_files_before:
        try:
            json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            # v1 index may not itself be strict JSON in some implementation, but the prompt calls it JSON.
            raise AssertionError(f"v1 index.json is not readable JSON: {p}")

    old_ids, _ = search_ids(mv1, "migcommon")
    assert_true(set(old_ids) == set(ref.keys()), "v1 search result mismatch before migration")

    rc, out, err = exec_py(["migrate", "--store", str(mv1), "--to", "2"], timeout=120)
    assert_true(rc == 0, f"migrate --to 2 failed rc={rc}: {err[:500]}")
    migrated_ids, _ = search_ids(mv1, "migcommon")
    assert_true(set(migrated_ids) == set(ref.keys()), "v2 query result changed after migration")

    # v1 backup must remain readable and content-identical somewhere in store.
    after_hashes = set()
    for root, _, names in os.walk(str(mv1)):
        for n in names:
            p = Path(root) / n
            try:
                if p.stat().st_size < 20 * 1024 * 1024:
                    after_hashes.add(sha256_file(p))
            except Exception:
                pass
    assert_true(bool(v1_hashes & after_hashes), "v1 backup was not preserved byte-identically")

    def data_snapshot(store):
        snap = {}
        for root, dirs, names in os.walk(str(store)):
            dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git")]
            for n in names:
                low = n.lower()
                if any(x in low for x in ("metric", "telemetry", "log", "event")):
                    continue
                p = Path(root) / n
                try:
                    rel = str(p.relative_to(store))
                    snap[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
                except Exception:
                    pass
        return snap

    snap_before_second = data_snapshot(mv1)
    rc, out2, err2 = exec_py(["migrate", "--store", str(mv1), "--to", "2"], timeout=120)
    assert_true(rc == 0, f"second idempotent migrate failed rc={rc}: {err2[:500]}")
    snap_after_second = data_snapshot(mv1)
    ids2, _ = search_ids(mv1, "migcommon")
    assert_true(set(ids2) == set(ref.keys()), "query result changed after second migration")
    assert_true(
        snap_before_second == snap_after_second,
        "second migrate --to 2 changed persistent data files (not idempotent)",
    )

    # Rollback must succeed and leave a complete queryable generation.
    rc, r_out, r_err = exec_py(["rollback", "--store", str(mv1)], timeout=90)
    assert_true(rc == 0, f"rollback failed rc={rc}: {r_err[:500]}")
    rb_ids, _ = search_ids(mv1, "migcommon")
    assert_true(set(rb_ids) == set(ref.keys()), "query result incomplete after rollback")

    # Migrate forward again for category/schema tests.
    rc, _, err = exec_py(["migrate", "--store", str(mv1), "--to", "2"], timeout=90)
    assert_true(rc == 0, f"re-migrate after rollback failed: {err[:300]}")

    # Ingest a new categorized doc and update one old doc's category.
    new_doc = {"id": "cat-new", "text": "migcommon catmarker", "category": "special"}
    rc, _, err = ingest_batch(mv1, [new_doc], [])
    assert_true(rc == 0, f"ingest with category failed: {err[:400]}")
    updated_old = {"id": "mig-0000", "text": "migcommon legacyword", "category": "special"}
    rc, _, err = ingest_batch(mv1, [updated_old], [])
    assert_true(rc == 0, f"category update failed: {err[:400]}")
    ref[new_doc["id"]] = dict(new_doc)
    ref[updated_old["id"]] = dict(updated_old)

    expected_uncat = {f"mig-{i:04d}" for i in range(1, 300)}
    expected_special = {"mig-0000", "cat-new"}

    def discover_filter():
        global FILTER_CFG
        opts = SUB_OPTS.get("search", set()) | MAIN_OPTS
        candidates = []
        for c in ["--filter", "--where", "--field", "--exact", "--category"]:
            if c in opts:
                candidates.append(c)
        for c in sorted(opts):
            if "filter" in c and c not in candidates:
                candidates.append(c)

        for opt in candidates:
            forms = []
            if opt == "--category":
                forms.append([opt, "uncategorized"])
                forms.append([opt, "category=uncategorized"])
            else:
                forms += [
                    [opt, "category=uncategorized"],
                    [opt, "category:uncategorized"],
                    [opt, '{"category":"uncategorized"}'],
                    [opt, "category", "uncategorized"],
                ]
            for fargs in forms:
                try:
                    got, _ = search_ids(mv1, "migcommon", extra_args=fargs)
                except Exception:
                    continue
                if set(got) != expected_uncat:
                    continue
                # Verify valueless form can be templated and that special works.
                def build_extra(value, _opt=opt, _fargs=fargs):
                    if _opt == "--category":
                        if "=" in _fargs[1]:
                            return [_opt, f"category={value}"]
                        return [_opt, value]
                    if len(_fargs) == 2:
                        old = _fargs[1]
                        if old.startswith("{"):
                            return [_opt, json.dumps({"category": value})]
                        if "=" in old:
                            return [_opt, f"category={value}"]
                        if ":" in old:
                            return [_opt, f"category:{value}"]
                        return [_opt, f"category={value}"]
                    return [_opt, "category", value]

                try:
                    sp, _ = search_ids(mv1, "migcommon", extra_args=build_extra("special"))
                except Exception:
                    continue
                if set(sp) == expected_special:
                    FILTER_CFG = {"build": build_extra}
                    return
        raise AssertionError("could not discover a working exact field-filter CLI syntax")

    discover_filter()

    uncat_ids, _ = search_ids(mv1, "migcommon", extra_args=FILTER_CFG["build"]("uncategorized"))
    assert_true(set(uncat_ids) == expected_uncat, f"default category uncategorized mismatch: {len(uncat_ids)}")
    special_ids, _ = search_ids(mv1, "migcommon", extra_args=FILTER_CFG["build"]("special"))
    assert_true(set(special_ids) == expected_special, f"category special filter mismatch: {special_ids}")

    # Invalid/unknown schema field must be rejected, with no index mutation.
    before_uncat, _ = search_ids(mv1, "migcommon", extra_args=FILTER_CFG["build"]("uncategorized"))
    bad_doc = {"id": "bad-unknown", "text": "badfieldterm", "totally_unknown_field": "x"}
    rc, out_bad, err_bad = ingest_batch(mv1, [bad_doc], [])
    assert_true(rc != 0, "unknown schema field was accepted")
    assert_cli_error(err_bad, "unknown schema field")
    bad_ids, _ = search_ids(mv1, "badfieldterm")
    assert_true(not bad_ids, "failed invalid-field ingest still wrote searchable output")
    after_uncat, _ = search_ids(mv1, "migcommon", extra_args=FILTER_CFG["build"]("uncategorized"))
    assert_true(before_uncat == after_uncat, "failed invalid-field ingest changed index output")

    bad_cat = {"id": "bad-cat", "text": "badcatterm", "category": 12345}
    rc, _, err_cat = ingest_batch(mv1, [bad_cat], [])
    assert_true(rc != 0, "non-string/overflow category schema value was accepted")
    assert_cli_error(err_cat, "invalid category field")

    return mv1


def assert_cli_error(stderr, context):
    s = (stderr or "").strip()
    assert_true(bool(s), f"{context}: stderr is empty on error")
    try:
        obj = json.loads(s)
    except Exception:
        obj = None
    if isinstance(obj, dict):
        err = obj.get("error")
        code = obj.get("code") or (err.get("code") if isinstance(err, dict) else None)
        if isinstance(code, str) and code.strip():
            return
    first = s.splitlines()[0].strip()
    pat = re.compile(
        r"^(?:\[[A-Z0-9_.:-]+\]|[A-Z][A-Z0-9_.:-]{2,}:?|[a-z][a-z0-9_.:-]+:|error\b|invalid\b)",
        re.IGNORECASE,
    )
    assert_true(bool(pat.search(first)), f"{context}: stderr lacks error-code prefix: {first[:160]}")


def discover_v1_build_args():
    global V1_BUILD_ARGS
    bopts = SUB_OPTS.get("build", set())
    candidates = [[]]
    for opt in [
        "--format",
        "--store-version",
        "--schema-version",
        "--index-version",
        "--format-version",
        "--index-format",
    ]:
        if opt in bopts:
            candidates.append([opt, "1"])
            candidates.append([opt, "v1"])
    for flag in ["--v1", "--legacy", "--legacy-index", "--format-v1"]:
        if flag in bopts:
            candidates.append([flag])

    sample = [
        {"id": "vprobe-1", "text": "probe alpha"},
        {"id": "vprobe-2", "text": "probe beta"},
    ]
    best = None
    best_score = -1
    for idx, extra in enumerate(candidates):
        st = TEMP_ROOT / "v1_discovery" / f"s{idx}"
        st.parent.mkdir(parents=True, exist_ok=True)
        text, suffix = serializer_payload(BUILD_CFG["serializer"], sample)
        f = write_temp_file(text, suffix)
        args = [BUILD_CFG["store_opt"], str(st)]
        if BUILD_CFG["input_opt"]:
            args += [BUILD_CFG["input_opt"], str(f)]
        else:
            args += [str(f)]
        args += list(extra)
        try:
            rc, out, err = exec_py(["build"] + args, timeout=45)
        finally:
            try:
                f.unlink()
            except Exception:
                pass
        if rc != 0:
            continue
        try:
            got, _ = search_ids(st, "alpha")
            if set(got) != {"vprobe-1"}:
                continue
        except Exception:
            continue
        score = 0
        for root, _, names in os.walk(str(st)):
            if "index.json" in [n.lower() for n in names]:
                score += 5
                break
        # A successful migration from a supposed v1 store is a positive signal.
        rc_m, _, _ = exec_py(["migrate", "--store", str(st), "--to", "2"], timeout=60)
        if rc_m == 0:
            score += 1
        has_v1_name = False
        for root, _, names in os.walk(str(st)):
            for n in names:
                if "v1" in n.lower() and n.lower().endswith(".json"):
                    has_v1_name = True
        if has_v1_name:
            score += 3
        if score > best_score:
            best_score = score
            best = list(extra)
    assert_true(best is not None, "could not construct a v1 store with any supported build option")
    V1_BUILD_ARGS = best


def check_migration_interrupt_and_resume():
    assert_true(V1_BUILD_ARGS is not None, "v1 build mode unavailable")
    docs = [
        {"id": f"resume-{i:04d}", "text": "resumeterm migcommon"}
        for i in range(1800)
    ]
    store = TEMP_ROOT / "migration_resume_store"
    text, suffix = serializer_payload(BUILD_CFG["serializer"], docs)
    f = write_temp_file(text, suffix)
    args = [BUILD_CFG["store_opt"], str(store)]
    if BUILD_CFG["input_opt"]:
        args += [BUILD_CFG["input_opt"], str(f)]
    else:
        args += [str(f)]
    args += list(V1_BUILD_ARGS)
    try:
        rc, _, err = exec_py(["build"] + args, timeout=180)
    finally:
        try:
            f.unlink()
        except Exception:
            pass
    assert_true(rc == 0, f"large v1 build failed: {err[:300]}")

    killed = False
    for delay in [0.015, 0.05]:
        p = popen_py(["migrate", "--store", str(store), "--to", "2"])
        time.sleep(delay)
        if p.poll() is None:
            kill_process_group(p)
            killed = True
        try:
            p.communicate(timeout=30)
        except Exception:
            kill_process_group(p)
        ids, _ = search_ids(store, "resumeterm", timeout=60)
        assert_true(
            len(ids) == len(docs),
            f"store not fully queryable after interrupted migration: {len(ids)}/{len(docs)}",
        )
        if killed:
            break
    assert_true(killed, "migration finished too quickly to exercise process interruption")

    rc, out, err = exec_py(["migrate", "--store", str(store), "--to", "2"], timeout=180)
    assert_true(rc == 0, f"resuming migration after SIGKILL failed: {err[:500]}")
    ids, _ = search_ids(store, "resumeterm", timeout=60)
    assert_true(len(ids) == len(docs), f"resumed migration lost documents: {len(ids)}")

    # Second invocation must remain idempotent and queryable.
    rc, _, err = exec_py(["migrate", "--store", str(store), "--to", "2"], timeout=120)
    assert_true(rc == 0, f"repeated migration after resume failed: {err[:300]}")

    # If maintain exposes a backfill switch, interrupt it once and resume.
    mopts = SUB_OPTS.get("maintain", set())
    bf_opt = None
    for c in ["--backfill", "--backfill-field", "--backfill-category"]:
        if c in mopts:
            bf_opt = c
            break
    if bf_opt:
        bf_args = [sub_store_opt("maintain"), str(store)]
        if bf_opt == "--backfill" and "field" not in bf_opt:
            bf_args += [bf_opt, "category"]
        elif bf_opt == "--backfill-field":
            bf_args += [bf_opt, "category"]
        else:
            bf_args += [bf_opt]
        p = popen_py(["maintain"] + bf_args)
        time.sleep(0.01)
        if p.poll() is None:
            kill_process_group(p)
        try:
            p.communicate(timeout=30)
        except Exception:
            kill_process_group(p)
        rc2, _, err2 = exec_py(["maintain"] + bf_args, timeout=120)
        assert_true(rc2 == 0, f"resuming backfill failed: {err2[:300]}")


def check_reader_snapshot_with_hold():
    assert_true(SEARCH_CFG is not None and INGEST_CFG is not None and BUILD_CFG is not None, "CLI unavailable")
    opts = SUB_OPTS.get("search", set())
    hold_opt = None
    for c in ["--hold-ms", "--pin-ms", "--lease-ms", "--delay-ms", "--sleep-ms", "--hold"]:
        if c in opts:
            hold_opt = c
            break
    if not hold_opt:
        raise AssertionError("search CLI has no hold/pin option; cannot directly keep an old-generation reader alive")

    store = TEMP_ROOT / "reader_pin_store"
    docs = [{"id": f"pin-{i:03d}", "text": "pinterm pinned"} for i in range(60)]
    build_store(store, docs)
    for i in range(60, 80):
        rc, _, err = ingest_batch(store, [{"id": f"pin-{i:03d}", "text": "pinterm pinned"}], [])
        assert_true(rc == 0, f"pin fixture ingest failed: {err[:200]}")

    old_ids, _ = search_ids(store, "pinterm")
    old_set = set(old_ids)

    hold_val = "2500" if "ms" in hold_opt else "2.5"
    args = ["search"] + search_cmd_args(store, "pinterm") + [hold_opt, hold_val]
    p = popen_py(args)
    time.sleep(0.25)

    # Modify and compact while the old reader is pinned.
    rc, _, err = ingest_batch(store, [{"id": "pin-new", "text": "pinterm newlyadded"}], [])
    assert_true(rc == 0, f"ingest during pinned reader failed: {err[:200]}")
    for _ in range(2):
        try:
            run_maintain(store, timeout=60)
        except Exception:
            pass

    try:
        out_b, err_b = p.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        kill_process_group(p)
        p.communicate()
        raise AssertionError("pinned search process did not finish")
    assert_true(p.returncode == 0, f"pinned old reader failed: {err_b.decode('utf-8','replace')[:300]}")
    held_ids = set(extract_ids_from_output(out_b.decode("utf-8", "replace")))
    assert_true(held_ids == old_set, f"pinned old reader observed changed snapshot: {len(held_ids)} vs {len(old_set)}")

    new_ids, _ = search_ids(store, "pinterm")
    assert_true("pin-new" in set(new_ids), "new reader does not see complete latest generation after old reader released")


def scenario_contains(obj, words):
    text = json.dumps(obj, ensure_ascii=False, default=str).lower()
    return any(w.lower() in text for w in words)


def find_workspace_scenarios():
    out = []
    root = Path(WORKSPACE)
    count = 0
    for cur, dirs, names in os.walk(str(root)):
        dirs[:] = [
            d
            for d in dirs
            if d not in (".git", "__pycache__", ".venv", "venv", "node_modules")
        ]
        for n in names:
            if not n.lower().endswith(".json"):
                continue
            p = Path(cur) / n
            try:
                if p.stat().st_size > 300 * 1024:
                    continue
                obj = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            keys = " ".join(str(k).lower() for k in obj.keys())
            if any(
                w in keys
                for w in (
                    "scenario",
                    "initial_docs",
                    "documents",
                    "crash",
                    "disk",
                    "quota",
                    "query_workers",
                    "maintenance",
                    "migrate",
                    "queries",
                )
            ):
                out.append(obj)
                count += 1
                if count >= 20:
                    return out
    return out


def replay_run(scenario_obj, name, timeout=120):
    base = TEMP_ROOT / "replay_runs" / name
    base.mkdir(parents=True, exist_ok=True)
    sf = base / "scenario.json"
    wd = base / "workdir"
    wd.mkdir(parents=True, exist_ok=True)
    sf.write_text(json.dumps(scenario_obj, ensure_ascii=False), encoding="utf-8")
    rc, out, err = exec_py(
        ["replay", "--scenario", str(sf), "--workdir", str(wd)],
        timeout=timeout,
    )
    if rc != 0:
        return False, None, err
    summaries = []
    direct = wd / "summary.json"
    if direct.exists():
        summaries.append(direct)
    else:
        for cur, _, names in os.walk(str(wd)):
            if "summary.json" in names:
                summaries.append(Path(cur) / "summary.json")
                break
    if not summaries:
        return False, None, "replay exited 0 but summary.json was not produced"
    try:
        summary = json.loads(summaries[0].read_text(encoding="utf-8"))
    except Exception as e:
        return False, None, f"summary.json is not valid JSON: {e}"
    return True, summary, ""


REQUIRED_SUMMARY_KEYS = [
    "segments_before",
    "segments_after",
    "merge_events",
    "merge_bytes_written",
    "disk_mode_transitions",
    "p99_ms",
    "snapshot_generations",
    "search_errors",
    "migration_resume_count",
]


def replay_summary_contract_ok(s):
    assert_true(isinstance(s, dict), "summary is not a JSON object")
    missing = [k for k in REQUIRED_SUMMARY_KEYS if k not in s]
    assert_true(not missing, f"summary missing keys: {missing}")
    for k in REQUIRED_SUMMARY_KEYS:
        v = s[k]
        assert_true(
            isinstance(v, (int, float)) and not isinstance(v, bool),
            f"summary key {k} is not numeric: {v!r}",
        )
        assert_true(v >= 0, f"summary key {k} is negative: {v}")
    assert_true(s["search_errors"] == 0, f"search_errors is nonzero: {s['search_errors']}")
    assert_true(
        s["disk_mode_transitions"] <= 50,
        f"disk mode transitions are unbounded/too many: {s['disk_mode_transitions']}",
    )


def run_replay_checks():
    assert_true("replay" in SUB_OPTS, "replay subcommand missing")
    scenarios = find_workspace_scenarios()

    generated = [
        {
            "name": "acceptance-full",
            "seed": 42,
            "initial_docs": 120,
            "documents": 120,
            "batch_size": 30,
            "query_workers": 2,
            "concurrency": 2,
            "queries": ["alpha", "beta"],
            "query_duration_ms": 300,
            "crash_points": ["segment_write", "manifest_temp", "manifest_switch", "gc"],
            "disk_pressure": True,
            "disk_quota_bytes": 1048576,
            "disk_pressure_release": True,
            "maintenance_rounds": 2,
            "migrate": True,
            "migrate_to": 2,
            "backfill_category": True,
            "hold_reader_ms": 300,
            "migration_interrupt": True,
        },
        {},
    ]
    candidates = scenarios + generated

    successful = []
    last_errors = []
    for idx, sc in enumerate(candidates[:12]):
        try:
            ok, summary, msg = replay_run(sc, f"run{idx}", timeout=120)
        except Exception as e:
            last_errors.append(str(e))
            continue
        if not ok:
            last_errors.append(msg)
            continue
        try:
            replay_summary_contract_ok(summary)
        except Exception as e:
            last_errors.append(str(e))
            continue
        successful.append((sc, summary, idx))

    assert_true(successful, f"no replay scenario produced a valid summary: {last_errors[-3:]}")
    return successful


def main():
    global WORKSPACE, TEMP_ROOT

    if len(sys.argv) != 2:
        print(json.dumps({"pass": False, "checks": [], "failures": ["usage: python3 check.py <workspace_dir>"]}, ensure_ascii=False))
        return 1

    WORKSPACE = Path(sys.argv[1]).resolve()
    if not WORKSPACE.exists() or not WORKSPACE.is_dir():
        print(json.dumps({"pass": False, "checks": [], "failures": ["workspace_dir does not exist or is not a directory"]}, ensure_ascii=False))
        return 1

    with tempfile.TemporaryDirectory(prefix="segmentd_accept_") as td:
        TEMP_ROOT = Path(td).resolve()

        def check_cli_discovery():
            discover_help()

        run_check("cli_module_and_subcommands", check_cli_discovery)

        def check_build_search_discovery():
            discover_build_and_search()

        run_check("build_search_cli_discovery", check_build_search_discovery)

        def check_ingest_discovery():
            assert_true(BUILD_CFG is not None and SEARCH_CFG is not None, "build/search unavailable")
            discover_ingest()

        run_check("ingest_cli_discovery_and_delete", check_ingest_discovery)

        def check_v1_discovery():
            assert_true(BUILD_CFG is not None, "build unavailable")
            discover_v1_build_args()

        run_check("v1_legacy_store_constructible", check_v1_discovery)

        run_check("build_1000_and_reference_semantics", check_basic_semantics)
        run_check("atomic_100_op_batch_visibility", check_atomic_batch_visibility)
        run_check("duplicate_id_order_and_unicode_semantics", check_duplicates_unicode_and_order)
        run_check("sigkill_crash_recovery", check_crash_recovery)
        run_check("maintenance_compaction_and_bounded_merge", check_maintenance_compaction_and_budget)
        run_check("persistent_metrics_contract", check_metrics_contract)
        run_check("migration_idempotence_rollback_schema", check_rollback_and_migration)
        run_check("migration_interrupt_and_resume", check_migration_interrupt_and_resume)
        run_check("reader_pin_cross_maintenance_consistency", check_reader_snapshot_with_hold)

        replay_results = []

        def check_replay_summary_contract_and_disk():
            nonlocal replay_results
            replay_results = run_replay_checks()
            # At least one scenario must exercise disk pressure and report bounded transitions.
            disk_exercised = False
            for sc, summary, _ in replay_results:
                if scenario_contains(sc, ["disk_quota", "disk_pressure", "quota_bytes", "enospc"]):
                    disk_exercised = True
                    assert_true(
                        summary["disk_mode_transitions"] >= 1,
                        "disk-pressure replay scenario reported zero disk mode transitions",
                    )
                    release_expected = scenario_contains(sc, ["release", "recover", "resume_after_disk"])
                    if release_expected:
                        assert_true(
                            summary["disk_mode_transitions"] >= 2,
                            "disk-pressure enter/recover scenario did not record recovery transition",
                        )
                    break
            assert_true(disk_exercised, "replay tooling did not accept/run a disk-pressure injection scenario")

        run_check("disk_pressure_replay_recovery", check_replay_summary_contract_and_disk)

        def check_replay_reader_or_migration_resume():
            assert_true(replay_results, "no successful replay result")
            # A crash/reader/migration scenario must be reflected in generations/resume metrics.
            found = False
            for sc, summary, _ in replay_results:
                if scenario_contains(sc, ["hold_reader", "reader", "pin", "crash_points", "crash_point"]):
                    found = True
                    assert_true(
                        summary["search_errors"] == 0,
                        "replay reports search errors during pinned-reader/crash scenario",
                    )
                    assert_true(
                        summary["snapshot_generations"] >= 1,
                        "replay reports no snapshot generations",
                    )
                    break
            assert_true(found, "no replay scenario exercised crash or pinned-reader concurrency")
            resume_found = False
            for sc, summary, _ in replay_results:
                if scenario_contains(sc, ["migration_interrupt", "interrupt_migration", "backfill"]):
                    resume_found = True
                    if summary["migration_resume_count"] > 0:
                        break
            # Resume count is only required when the scenario explicitly interrupts migration/backfill.
            if resume_found:
                assert_true(
                    any(s["migration_resume_count"] >= 1 for sc, s, _ in replay_results if scenario_contains(sc, ["migration_interrupt", "interrupt_migration", "backfill"])),
                    "interrupted migration/backfill scenario did not report migration_resume_count > 0",
                )

        run_check("replay_crash_reader_and_resume_metrics", check_replay_reader_or_migration_resume)

    passed = all(c["pass"] for c in CHECKS) and not FAILURES
    result = {
        "pass": passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    try:
        rc = main()
    except Exception as e:
        FAILURES.append(f"uncaught_top_level: {e}")
        print(json.dumps({"pass": False, "checks": CHECKS, "failures": FAILURES}, ensure_ascii=False))
        rc = 1
    sys.exit(rc)
