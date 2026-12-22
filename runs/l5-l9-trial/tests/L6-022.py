#!/usr/bin/env python3
import sys
import os
import json
import time
import shutil
import hashlib
import tempfile
import subprocess
from collections import Counter

try:
    import tomllib
except Exception:
    tomllib = None


CHECKS = []
FAILURES = []


def short_text(text, limit=600):
    if text is None:
        return ""
    text = str(text).replace("\r", " ").replace("\n", " ")
    if len(text) > limit:
        return text[:limit] + "..."
    return text


def check(name, cond, msg=""):
    ok = bool(cond)
    CHECKS.append({"name": name, "pass": ok})
    if not ok:
        detail = name
        if msg:
            detail += ": " + short_text(msg)
        FAILURES.append(detail)
    return ok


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


def write_bytes(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def tree_profile(root):
    dirs = set()
    files = {}
    if not os.path.isdir(root):
        return (sorted(dirs), files)
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        if rel_dir != ".":
            dirs.add(rel_dir.replace(os.sep, "/"))
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            try:
                st = os.stat(full)
                files[rel] = (st.st_size, sha256_file(full))
            except Exception:
                files[rel] = (-1, "MISSING")
    return (sorted(dirs), files)


def profiles_equal(a, b):
    return a[0] == b[0] and a[1] == b[1]


def read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def parse_json_output(text):
    if not text:
        return None
    s = text.strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except Exception:
        pass

    decoder = json.JSONDecoder()
    found = []
    for i, ch in enumerate(s):
        if ch not in "{[":
            continue
        try:
            obj, end = decoder.raw_decode(s[i:])
            found.append(obj)
        except Exception:
            pass
    if not found:
        return None
    try:
        return max(found, key=lambda x: len(json.dumps(x, ensure_ascii=False)))
    except Exception:
        return found[-1]


def norm_status(value):
    if value is None:
        return None
    s = str(value).strip().lower()
    if not s:
        return None
    if any(x in s for x in ("quarant", "isolat", "corrupt", "bad", "invalid")):
        return "quarantined"
    if any(x in s for x in ("pending", "unverified", "staging", "temporary", "temp")):
        return "pending"
    if any(x in s for x in ("verified", "valid", "good", "complete", "ok")):
        return "verified"
    return None


def extract_snapshots(payload):
    status_sets = {}

    def add(snapshot_id, status):
        if snapshot_id is None:
            return
        sid = str(snapshot_id).strip()
        if not sid or len(sid) > 512:
            return
        if sid.lower() in (
            "snapshots", "verified", "quarantined", "quarantine", "status",
            "count", "items", "records", "results", "data", "jobs", "job"
        ):
            return
        if status is None:
            status = "unknown"
        status_sets.setdefault(sid, set()).add(status)

    def get_direct_id(d):
        for key in ("snapshot_id", "snapshotId", "sid", "id"):
            if key in d:
                v = d[key]
                if isinstance(v, (str, int)) and not isinstance(v, bool):
                    return str(v)
        if "snapshot" in d:
            v = d["snapshot"]
            if isinstance(v, (str, int)) and not isinstance(v, bool):
                return str(v)
        return None

    def get_direct_status(d):
        for key in ("status", "state", "verification", "verified_state"):
            if key in d:
                ns = norm_status(d[key])
                if ns:
                    return ns
        if d.get("quarantined") is True or d.get("isolated") is True:
            return "quarantined"
        if d.get("verified") is True:
            return "verified"
        if d.get("pending") is True:
            return "pending"
        return None

    def looks_snapshot_dict(d):
        keys = set(str(k).lower() for k in d.keys())
        marker = {
            "status", "state", "created", "created_at", "created_at_ms",
            "timestamp", "time", "files", "entries", "manifest", "snapshot_id",
            "snapshotid", "sid", "quarantined", "verified", "reason", "path",
            "size", "sha256", "hash", "type", "kind"
        }
        return bool(keys & marker)

    def looks_like_id_key(k):
        s = str(k).strip().lower()
        if not s or len(s) > 256:
            return False
        if s in {
            "snapshots", "verified", "quarantined", "quarantine", "count",
            "items", "records", "results", "data", "job", "jobs", "status",
            "state", "created", "created_at", "created_at_ms", "timestamp",
            "time", "reason", "path", "type", "size", "sha256", "hash",
            "verified_count", "quarantined_count", "total", "success"
        }:
            return False
        if " " in s:
            return False
        return len(s) >= 3

    def child_context(key, current):
        lk = str(key).lower()
        if "quarantin" in lk or lk in ("isolated", "corrupt", "bad"):
            return "quarantined"
        if "verified" in lk or lk in ("valid", "good", "ok"):
            return "verified"
        if "pending" in lk or "unverified" in lk:
            return "pending"
        return current

    def walk(node, ctx=None, parent_key=""):
        if isinstance(node, dict):
            direct_id = get_direct_id(node)
            direct_status = get_direct_status(node)
            if direct_status is None and ctx is not None:
                direct_status = ctx
            if direct_id is not None and (
                direct_status is not None or ctx is not None or looks_snapshot_dict(node)
            ):
                add(direct_id, direct_status)

            for k, v in node.items():
                lk = str(k).lower()
                cctx = child_context(k, ctx)

                if isinstance(v, dict):
                    child_has_id = get_direct_id(v) is not None
                    if (
                        not child_has_id
                        and lk not in (
                            "snapshots", "data", "result", "results", "content",
                            "summary", "meta", "metadata", "job", "jobs"
                        )
                        and looks_like_id_key(k)
                        and (looks_snapshot_dict(v) or cctx is not None)
                    ):
                        st = get_direct_status(v)
                        if st is None:
                            st = cctx
                        add(k, st)
                    walk(v, cctx, lk)

                elif isinstance(v, list):
                    walk(v, cctx, lk)

                elif isinstance(v, str):
                    ns = norm_status(v)
                    if ns is not None and looks_like_id_key(k):
                        add(k, ns)
                    elif cctx in ("verified", "quarantined", "pending") and looks_like_id_key(k) and v == "":
                        add(k, cctx)

                elif isinstance(v, bool) and v is True:
                    if looks_like_id_key(k) and parent_key in ("verified", "quarantined"):
                        add(k, ctx or parent_key)

                elif isinstance(v, (int, float)) and not isinstance(v, bool):
                    if (
                        cctx in ("verified", "quarantined")
                        and looks_like_id_key(k)
                        and get_direct_id(node) is None
                        and not looks_snapshot_dict(node)
                    ):
                        add(k, cctx)

        elif isinstance(node, list):
            for item in node:
                if isinstance(item, str):
                    if ctx in ("verified", "quarantined", "pending"):
                        if len(item) >= 2 and norm_status(item) is None:
                            add(item, ctx)
                    elif parent_key in ("snapshots", "ids", "items", "records", "results"):
                        if len(item) >= 2 and norm_status(item) is None:
                            add(item, None)
                else:
                    walk(item, ctx, parent_key)

    walk(payload)

    records = []
    for sid, sts in status_sets.items():
        if "verified" in sts and "quarantined" in sts:
            status = "conflict"
        elif "quarantined" in sts:
            status = "quarantined"
        elif "verified" in sts:
            status = "verified"
        elif "pending" in sts:
            status = "pending"
        else:
            status = "unknown"
        records.append({"id": sid, "status": status})
    records.sort(key=lambda x: x["id"])
    return records


class Runner:
    def __init__(self, workspace, module):
        self.workspace = workspace
        self.module = module
        extra_paths = [workspace]
        src_path = os.path.join(workspace, "src")
        if os.path.isdir(src_path):
            extra_paths.append(src_path)
        old_pp = os.environ.get("PYTHONPATH", "")
        if old_pp:
            extra_paths.append(old_pp)
        self.base_pythonpath = os.pathsep.join(extra_paths)

    def run(self, args, fault=None, timeout=60):
        env = os.environ.copy()
        env["PYTHONPATH"] = self.base_pythonpath
        env.pop("SNAPKEEPER_FAULT", None)
        if fault is not None:
            env["SNAPKEEPER_FAULT"] = fault
        try:
            proc = subprocess.run(
                [sys.executable, "-m", self.module] + list(args),
                cwd=self.workspace,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
            )
            return proc
        except subprocess.TimeoutExpired as e:
            out = e.stdout.decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
            err = e.stderr.decode("utf-8", "replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
            class TimeoutResult:
                returncode = 124
                stdout = out
                stderr = err + " [timeout]"
            return TimeoutResult()
        except Exception as e:
            class ErrorResult:
                returncode = 127
                stdout = ""
                stderr = str(e)
            return ErrorResult()


def combined_output(proc):
    return (proc.stdout or "") + "\n" + (proc.stderr or "")


def find_module(workspace):
    candidates = []

    roots = [workspace]
    src_root = os.path.join(workspace, "src")
    if os.path.isdir(src_root):
        roots.append(src_root)

    for root in roots:
        try:
            for name in os.listdir(root):
                full = os.path.join(root, name)
                if os.path.isdir(full) and os.path.isfile(os.path.join(full, "__init__.py")):
                    if os.path.isfile(os.path.join(full, "__main__.py")):
                        candidates.append(name)
                    cli_py = os.path.join(full, "cli.py")
                    if os.path.isfile(cli_py):
                        candidates.append(name + ".cli")
                elif os.path.isfile(full) and name.endswith(".py"):
                    stem = name[:-3]
                    if stem not in ("setup", "conftest") and not stem.startswith("test"):
                        candidates.append(stem)
        except Exception:
            pass

    pyproject = os.path.join(workspace, "pyproject.toml")
    if tomllib is not None and os.path.isfile(pyproject):
        try:
            with open(pyproject, "rb") as f:
                data = tomllib.load(f)
            scripts = data.get("project", {}).get("scripts", {})
            for _, target in scripts.items():
                if isinstance(target, str) and ":" in target:
                    mod = target.split(":", 1)[0].strip()
                    if mod:
                        candidates.append(mod)
                    parts = mod.split(".")
                    if len(parts) > 1:
                        candidates.append(parts[0])
        except Exception:
            pass

    preferred = []
    for c in ("snapkeeper", "snapkeeper.cli"):
        if c in candidates:
            preferred.append(c)
    for c in candidates:
        if c != "check" and c not in preferred:
            preferred.append(c)

    seen = set()
    for cand in preferred:
        if cand in seen:
            continue
        seen.add(cand)
        env = os.environ.copy()
        pp = [workspace]
        if os.path.isdir(src_root):
            pp.append(src_root)
        if env.get("PYTHONPATH"):
            pp.append(env["PYTHONPATH"])
        env["PYTHONPATH"] = os.pathsep.join(pp)
        env.pop("SNAPKEEPER_FAULT", None)
        try:
            proc = subprocess.run(
                [sys.executable, "-m", cand, "--help"],
                cwd=workspace,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15,
            )
            text = ((proc.stdout or "") + "\n" + (proc.stderr or "")).lower()
            if "no module named" in text or "cannot find '__main__'" in text or "can't find '__main__'" in text:
                continue
            if proc.returncode == 0 or ("usage" in text and "backup" in text):
                return cand
        except Exception:
            continue
    return None


def write_config_file(path_base, ext, content):
    path = path_base + ext
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


def build_candidate_builders():
    builders = []

    def add_json(name, fn):
        builders.append((name, ".json", lambda job, repo, src, f=fn: json.dumps(f(job, repo, src), ensure_ascii=False)))

    source_variants = [
        ("source", lambda src: {"source": src}),
        ("path", lambda src: {"path": src}),
        ("source_dir", lambda src: {"source_dir": src}),
        ("source_path", lambda src: {"source_path": src}),
        ("src", lambda src: {"src": src}),
        ("dir", lambda src: {"dir": src}),
        ("root", lambda src: {"root": src}),
        ("sources_list", lambda src: {"sources": [src]}),
        ("roots_list", lambda src: {"roots": [src]}),
        ("source_list", lambda src: {"source": [src]}),
    ]

    for repo_key in ("repo", "repository", "repo_path", "repo_dir"):
        for vname, vfn in source_variants:
            def make(job, repo, src, rk=repo_key, vf=vfn):
                return {rk: repo, "jobs": {job: vf(src)}}
            add_json("jobs_map_%s_%s" % (repo_key, vname), make)

        def make_string(job, repo, src, rk=repo_key):
            return {rk: repo, "jobs": {job: src}}
        add_json("jobs_map_%s_string" % repo_key, make_string)

        def make_list(job, repo, src, rk=repo_key):
            return {rk: repo, "jobs": [{"name": job, "source": src}]}
        add_json("jobs_list_%s" % repo_key, make_list)

        for vname, vfn in source_variants[:6]:
            def make_sources_map(job, repo, src, rk=repo_key, vf=vfn):
                return {rk: repo, "sources": {job: vf(src)}}
            add_json("sources_map_%s_%s" % (repo_key, vname), make_sources_map)

        def make_top_sources_string(job, repo, src, rk=repo_key):
            return {rk: repo, "sources": {job: src}}
        add_json("sources_map_%s_string" % repo_key, make_top_sources_string)

        def make_top_source_single(job, repo, src, rk=repo_key):
            return {rk: repo, "source": src}
        add_json("top_source_%s" % repo_key, make_top_source_single)

        def make_job_container(job, repo, src, rk=repo_key):
            return {rk: repo, "job": {job: {"source": src}}}
        add_json("job_container_%s" % repo_key, make_job_container)

        def make_named_job(job, repo, src, rk=repo_key):
            return {rk: repo, "name": job, "source": src}
        add_json("named_single_%s" % repo_key, make_named_job)

        def make_job_own_repo(job, repo, src, rk=repo_key):
            return {"jobs": {job: {rk: repo, "source": src}}}
        add_json("job_own_%s" % repo_key, make_job_own_repo)

    def nested_repo_source(job, repo, src):
        return {"repository": {"path": repo}, "jobs": {job: {"source": src}}}

    add_json("nested_repository_path", nested_repo_source)

    def nested_repo_jobs_path(job, repo, src):
        return {"repository": {"path": repo}, "jobs": {job: {"path": src}}}

    add_json("nested_repository_jobs_path", nested_repo_jobs_path)

    def backup_container(job, repo, src):
        return {"repo": repo, "backup_jobs": {job: {"source": src}}}

    add_json("backup_jobs", backup_container)

    def job_sources(job, repo, src):
        return {"repo": repo, "job_sources": {job: src}}

    add_json("job_sources", job_sources)

    def toml_source(job, repo, src, key="source"):
        return 'repo = %s\n\n[jobs.%s]\n%s = %s\n' % (
            json.dumps(repo), job, key, json.dumps(src)
        )

    for key, label in (
        ("source", "source"),
        ("path", "path"),
        ("source_dir", "source_dir"),
        ("source_path", "source_path"),
    ):
        builders.append((
            "toml_repo_jobs_" + label,
            ".toml",
            lambda job, repo, src, k=key: toml_source(job, repo, src, k)
        ))

    def toml_sources_list(job, repo, src):
        return 'repo = %s\n\n[jobs.%s]\nsources = [%s]\n' % (
            json.dumps(repo), job, json.dumps(src)
        )

    builders.append(("toml_sources_list", ".toml", toml_sources_list))

    def yaml_source(job, repo, src):
        return "repo: %s\njobs:\n  %s:\n    source: %s\n" % (
            json.dumps(repo), job, json.dumps(src)
        )

    builders.append(("yaml_repo_jobs_source", ".yaml", yaml_source))

    def yaml_path(job, repo, src):
        return "repo: %s\njobs:\n  %s:\n    path: %s\n" % (
            json.dumps(repo), job, json.dumps(src)
        )

    builders.append(("yaml_repo_jobs_path", ".yaml", yaml_path))

    def ini_source(job, repo, src):
        return "[repo]\npath = %s\n\n[jobs.%s]\nsource = %s\n" % (repo, job, src)

    builders.append(("ini_repo_jobs_source", ".ini", ini_source))

    def ini_repository(job, repo, src):
        return "[repository]\npath = %s\n\n[job.%s]\nsource = %s\n" % (repo, job, src)

    builders.append(("ini_repository_job", ".ini", ini_repository))

    return builders


def replace_source_template(value, job, src, under_job=False):
    if isinstance(value, str):
        if under_job:
            return src
        return value
    if isinstance(value, list):
        if under_job:
            return [src]
        return [replace_source_template(x, job, src, under_job) for x in value]
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            lk = str(k).lower()
            if lk in ("name", "job", "job_name") and isinstance(v, str):
                out[k] = job
            elif lk in ("source", "source_dir", "source_path", "root", "root_dir", "src", "src_dir", "path", "dir"):
                if isinstance(v, (str, list)):
                    out[k] = [src] if isinstance(v, list) else src
                else:
                    out[k] = replace_source_template(v, job, src, True)
            elif lk in ("sources", "roots", "source_dirs"):
                out[k] = [src]
            else:
                out[k] = replace_source_template(v, job, src, under_job)
        return out
    return value


def harvest_workspace_config_builders(workspace):
    results = []
    skip_dirs = {".git", ".venv", "venv", "__pycache__", "node_modules", "dist", "build"}
    count = 0
    for dirpath, dirnames, filenames in os.walk(workspace):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        for fn in filenames:
            if not fn.lower().endswith(".json"):
                continue
            full = os.path.join(dirpath, fn)
            try:
                if os.path.getsize(full) > 100000:
                    continue
            except Exception:
                continue
            count += 1
            if count > 300:
                break
            obj = read_json(full)
            if not isinstance(obj, dict):
                continue
            low_keys = [str(k).lower() for k in obj.keys()]
            repo_key = None
            jobs_key = None
            for k in obj.keys():
                lk = str(k).lower()
                if repo_key is None and ("repo" in lk or "repository" in lk):
                    repo_key = k
                if jobs_key is None and lk in ("jobs", "sources", "backup_jobs", "job_sources", "backups"):
                    jobs_key = k
            if repo_key is None or jobs_key is None:
                continue

            def make_builder(rk=repo_key, jk=jobs_key, template=obj):
                def builder_value(job, repo, src):
                    out = {}
                    for k, v in template.items():
                        lk = str(k).lower()
                        if k == rk:
                            if isinstance(v, dict):
                                nv = replace_source_template(v, job, repo, False)
                                for nk, nval in list(nv.items()):
                                    if any(x in str(nk).lower() for x in ("path", "dir", "root", "location")):
                                        nv[nk] = repo
                                out[k] = nv
                            else:
                                out[k] = repo
                        elif k == jk:
                            if isinstance(v, dict):
                                if not v:
                                    out[k] = {job: {"source": src}}
                                else:
                                    first_key = next(iter(v.keys()))
                                    first_val = v[first_key]
                                    if isinstance(first_val, str):
                                        out[k] = {job: src}
                                    else:
                                        out[k] = {job: replace_source_template(first_val, job, src, True)}
                            elif isinstance(v, list):
                                if v:
                                    first = v[0]
                                    if isinstance(first, dict):
                                        item = replace_source_template(first, job, src, True)
                                        for nk in list(item.keys()):
                                            if str(nk).lower() in ("name", "job", "job_name", "id"):
                                                item[nk] = job
                                        out[k] = [item]
                                    else:
                                        out[k] = [{"name": job, "source": src}]
                                else:
                                    out[k] = [{"name": job, "source": src}]
                            else:
                                out[k] = {job: src}
                        else:
                            out[k] = v
                    if rk not in out:
                        out[rk] = repo
                    return out
                return builder_value

            fn_builder = make_builder()
            results.append((
                "harvested_" + str(len(results)) + "_" + os.path.basename(full),
                ".json",
                lambda job, repo, src, b=fn_builder: json.dumps(b(job, repo, src), ensure_ascii=False)
            ))
        if count > 300:
            break
    return results


def select_config_builder(runner, tmp_root, workspace):
    builders = build_candidate_builders()
    harvested = harvest_workspace_config_builders(workspace)
    builders = harvested + builders

    for idx, (name, ext, content_fn) in enumerate(builders):
        probe_dir = os.path.join(tmp_root, "config_probe_%03d" % idx)
        repo = os.path.join(probe_dir, "repo")
        src = os.path.join(probe_dir, "src")
        os.makedirs(repo, exist_ok=True)
        os.makedirs(src, exist_ok=True)
        write_bytes(os.path.join(src, "probe.txt"), b"probe\n")
        try:
            content = content_fn("probe_job", repo, src)
        except Exception:
            continue
        cfg = write_config_file(os.path.join(probe_dir, "config"), ext, content)
        proc = runner.run(["backup", "--config", cfg, "--job", "probe_job", "--now", "1700000000000"])
        if proc.returncode != 0:
            continue
        snap_dir = os.path.join(repo, "jobs", "probe_job", "snapshots")
        try:
            has_manifest = os.path.isdir(snap_dir) and any(
                fn.endswith(".json") for fn in os.listdir(snap_dir)
            )
        except Exception:
            has_manifest = False
        if not has_manifest:
            continue
        list_proc = runner.run(["list", "--repo", repo, "--job", "probe_job", "--json"])
        if list_proc.returncode == 0:
            return (name, ext, content_fn)
    return None


def write_config(builder, path_base, job, repo, src):
    name, ext, content_fn = builder
    content = content_fn(job, repo, src)
    return write_config_file(path_base, ext, content)


def snapshot_manifest_dir(repo, job):
    return os.path.join(repo, "jobs", job, "snapshots")


def snapshot_manifest_stems(repo, job):
    d = snapshot_manifest_dir(repo, job)
    result = set()
    if os.path.isdir(d):
        for fn in os.listdir(d):
            if fn.endswith(".json"):
                result.add(fn[:-5])
    return result


def list_snapshots(runner, repo, job):
    proc = runner.run(["list", "--repo", repo, "--job", job, "--json"])
    if proc.returncode != 0:
        return {
            "ok": False,
            "proc": proc,
            "records": [],
            "verified": set(),
            "quarantined": set(),
            "pending": set(),
            "unknown": set(),
            "all": set(),
            "error": "list exit %d: %s" % (proc.returncode, combined_output(proc)),
        }
    payload = parse_json_output(proc.stdout)
    if payload is None:
        payload = parse_json_output(combined_output(proc))
    if payload is None:
        return {
            "ok": False,
            "proc": proc,
            "records": [],
            "verified": set(),
            "quarantined": set(),
            "pending": set(),
            "unknown": set(),
            "all": set(),
            "error": "list did not output valid JSON: %s" % combined_output(proc),
        }

    records = extract_snapshots(payload)
    verified = set()
    quarantined = set()
    pending = set()
    unknown = set()
    manifest_stems = snapshot_manifest_stems(repo, job)

    for rec in records:
        sid = rec["id"]
        st = rec["status"]
        if st == "verified":
            verified.add(sid)
        elif st == "quarantined":
            quarantined.add(sid)
        elif st == "pending":
            pending.add(sid)
        elif st == "unknown":
            if sid in manifest_stems:
                verified.add(sid)
            else:
                unknown.add(sid)
        elif st == "conflict":
            quarantined.add(sid)
            verified.add(sid)

    all_ids = verified | quarantined | pending | unknown
    return {
        "ok": True,
        "proc": proc,
        "payload": payload,
        "records": records,
        "verified": verified,
        "quarantined": quarantined,
        "pending": pending,
        "unknown": unknown,
        "all": all_ids,
        "error": "",
    }


def create_initial_source(root):
    if os.path.exists(root):
        shutil.rmtree(root)
    os.makedirs(root, exist_ok=True)
    write_bytes(os.path.join(root, "note.txt"), b"alpha\n")
    write_bytes(os.path.join(root, "nested", "data.bin"), bytes(range(256)) * 2)
    write_bytes(os.path.join(root, "nested", "empty.txt"), b"")
    write_bytes(os.path.join(root, "nested", "deep", "blob.dat"), b"\x00\xff\x10binary-data\x01")
    os.makedirs(os.path.join(root, "empty_root"), exist_ok=True)
    os.makedirs(os.path.join(root, "nested", "empty_nested"), exist_ok=True)


def modify_source(root):
    write_bytes(os.path.join(root, "note.txt"), b"alpha changed\n")
    write_bytes(os.path.join(root, "nested", "data.bin"), b"\x01\x02\x03changed-binary\x00\xff" * 3)
    old = os.path.join(root, "nested", "deep", "blob.dat")
    if os.path.exists(old):
        os.remove(old)
    os.makedirs(os.path.join(root, "new_empty_dir"), exist_ok=True)
    write_bytes(os.path.join(root, "newdir", "new.bin"), b"\x00\x01\x02\x03")
    os.makedirs(os.path.join(root, "empty_root"), exist_ok=True)


def write_version_source(root, version):
    if os.path.exists(root):
        shutil.rmtree(root)
    os.makedirs(os.path.join(root, "dir", "nested"), exist_ok=True)
    os.makedirs(os.path.join(root, "empty_%d" % version), exist_ok=True)
    write_bytes(
        os.path.join(root, "unique_%d.bin" % version),
        ("unique-content-version-%d-" % version).encode() + bytes([version % 256]) * (version * 7 + 1)
    )
    write_bytes(
        os.path.join(root, "dir", "nested", "common_%d.txt" % version),
        ("version %d text" % version).encode()
    )
    write_bytes(os.path.join(root, "empty.txt"), b"")


def validate_manifest_semantics(manifest_path, sid, job, profile):
    if not os.path.isfile(manifest_path):
        return False, "manifest missing: " + manifest_path
    obj = read_json(manifest_path)
    if obj is None:
        return False, "manifest is not valid JSON"
    text = json.dumps(obj, ensure_ascii=False, sort_keys=True)
    lower = text.lower()

    if sid not in text:
        return False, "manifest does not contain snapshot id"
    if job not in text:
        return False, "manifest does not contain job name"

    if not any(tok in lower for tok in ("created", "time", "timestamp", "now")):
        return False, "manifest does not record creation time"

    if "file" not in lower:
        return False, "manifest does not represent file type"
    if "dir" not in lower and "directory" not in lower:
        return False, "manifest does not represent directory type"

    for rel in list(profile[0]) + list(profile[1].keys()):
        if rel not in text:
            return False, "manifest missing path " + rel

    for rel, (size, digest) in profile[1].items():
        if digest not in text:
            return False, "manifest missing sha256 for " + rel

    def collect_scalars(node, out):
        if isinstance(node, dict):
            for v in node.values():
                collect_scalars(v, out)
        elif isinstance(node, list):
            for v in node:
                collect_scalars(v, out)
        elif isinstance(node, (str, int, float)) and not isinstance(node, bool):
            out.add(str(node))
            if isinstance(node, (int, float)):
                out.add(str(int(node)))

    scalars = set()
    collect_scalars(obj, scalars)
    for rel, (size, digest) in profile[1].items():
        if str(size) not in scalars:
            return False, "manifest missing size %d for %s" % (size, rel)
    return True, ""


def restore_to_target(runner, repo, job, sid, target, expected_profile, check_name):
    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    if os.path.exists(target):
        shutil.rmtree(target)
    before_entries = set(os.listdir(parent)) if os.path.isdir(parent) else set()
    proc = runner.run([
        "restore", "--repo", repo, "--job", job,
        "--snapshot", sid, "--target", target
    ])
    if proc.returncode != 0:
        check(check_name, False, "restore failed rc=%d %s" % (proc.returncode, combined_output(proc)))
        return False
    if not os.path.isdir(target):
        check(check_name, False, "restore did not create target directory")
        return False
    actual = tree_profile(target)
    if not profiles_equal(actual, expected_profile):
        check(check_name, False, "restored tree differs from expected")
        return False
    after_entries = set(os.listdir(parent))
    expected_entries = before_entries | {os.path.basename(target)}
    if after_entries != expected_entries:
        check(check_name, False, "staging residue next to target: %s" % sorted(after_entries - expected_entries))
        return False
    check(check_name, True)
    return True


def artifact_map(repo):
    result = {}
    for sub in ("jobs", "blobs", "quarantine"):
        base = os.path.join(repo, sub)
        if not os.path.isdir(base):
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            for fn in filenames:
                full = os.path.join(dirpath, fn)
                rel = os.path.relpath(full, repo).replace(os.sep, "/")
                try:
                    result[rel] = sha256_file(full)
                except Exception:
                    result[rel] = "MISSING"
    return result


def find_quarantine_evidence(repo, sid):
    qdir = os.path.join(repo, "quarantine")
    if not os.path.isdir(qdir):
        return False
    for dirpath, dirnames, filenames in os.walk(qdir):
        rel_dir = os.path.relpath(dirpath, qdir)
        if sid in rel_dir:
            return True
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, qdir)
            if sid in rel:
                return True
            try:
                if os.path.getsize(full) <= 2 * 1024 * 1024:
                    with open(full, "rb") as f:
                        data = f.read()
                    if sid.encode("utf-8") in data:
                        return True
            except Exception:
                pass
    return False


def find_temp_artifacts(repo):
    bad = []
    qroot = os.path.abspath(os.path.join(repo, "quarantine"))
    for dirpath, dirnames, filenames in os.walk(repo):
        abs_dir = os.path.abspath(dirpath)
        if abs_dir == qroot or abs_dir.startswith(qroot + os.sep):
            dirnames[:] = []
            continue
        for name in list(dirnames) + list(filenames):
            low = name.lower()
            full = os.path.join(dirpath, name)
            if (
                ".tmp" in low
                or low.startswith("tmp")
                or low in (".staging", "staging")
                or "staging" in low
                or low.endswith(".part")
                or low.endswith(".partial")
            ):
                if os.path.isdir(full) and not os.listdir(full):
                    continue
                bad.append(os.path.relpath(full, repo))
    return bad


def snapshot_dir_entries_exact(repo, job, verified_ids):
    d = snapshot_manifest_dir(repo, job)
    if not os.path.isdir(d):
        return False, "snapshot directory missing"
    expected = set(sid + ".json" for sid in verified_ids)
    actual = set(os.listdir(d))
    if actual != expected:
        return False, "snapshot directory entries %s != expected %s" % (sorted(actual), sorted(expected))
    return True, ""


def collect_job_names(repo):
    jobs_dir = os.path.join(repo, "jobs")
    result = []
    if not os.path.isdir(jobs_dir):
        return result
    for name in os.listdir(jobs_dir):
        snap_dir = os.path.join(jobs_dir, name, "snapshots")
        if os.path.isdir(snap_dir):
            result.append(name)
    return sorted(result)


def manifest_digest_map(repo):
    result = {}
    base = os.path.join(repo, "jobs")
    if not os.path.isdir(base):
        return result
    for dirpath, dirnames, filenames in os.walk(base):
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, repo).replace(os.sep, "/")
            try:
                result[rel] = sha256_file(full)
            except Exception:
                result[rel] = "MISSING"
    return result


def dir_file_hash_map(base):
    result = {}
    if not os.path.isdir(base):
        return result
    for dirpath, dirnames, filenames in os.walk(base):
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, base).replace(os.sep, "/")
            try:
                result[rel] = sha256_file(full)
            except Exception:
                result[rel] = "MISSING"
    return result


def metadata_numeric_and_string_signature(obj):
    strings = set()
    numbers = Counter()

    def walk(node, parent_key=""):
        if isinstance(node, dict):
            for k, v in node.items():
                lk = str(k).lower()
                if any(x in lk for x in ("version", "schema", "format")):
                    continue
                walk(v, lk)
        elif isinstance(node, list):
            for v in node:
                walk(v, parent_key)
        elif isinstance(node, bool):
            return
        elif isinstance(node, (int, float)):
            numbers[str(node)] += 1
        elif isinstance(node, str):
            s = node
            if any(x in parent_key for x in ("version", "schema", "format")):
                return
            if len(s) == 64 and all(c in "0123456789abcdefABCDEF" for c in s):
                strings.add(s.lower())
            elif "/" in s or "\\" in s:
                strings.add(s)
            elif len(s) >= 3 and s.lower() not in (
                "verified", "quarantined", "pending", "file", "dir", "directory",
                "regular", "snapshot", "manifest", "ok", "good"
            ):
                strings.add(s)
    walk(obj)
    return strings, numbers


def find_v1_fixture(workspace):
    skip_dirs = {".git", ".venv", "venv", "__pycache__", "node_modules", "dist", "build"}
    candidates = []

    for dirpath, dirnames, filenames in os.walk(workspace):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        depth = dirpath[len(workspace):].count(os.sep)
        if depth > 9:
            dirnames[:] = []
            continue

        lower_path = dirpath.lower()
        jobs_dir = os.path.join(dirpath, "jobs")
        blobs_dir = os.path.join(dirpath, "blobs")
        has_jobs = os.path.isdir(jobs_dir)
        has_blobs = os.path.isdir(blobs_dir)
        has_snapshots = False
        if has_jobs:
            try:
                for dp, dn, fns in os.walk(jobs_dir):
                    if os.path.basename(dp) == "snapshots" and any(f.endswith(".json") for f in fns):
                        has_snapshots = True
                        break
            except Exception:
                pass

        score = 0
        if has_jobs:
            score += 4
        if has_blobs:
            score += 4
        if has_snapshots:
            score += 4
        if "v1" in lower_path or "version1" in lower_path or "version_1" in lower_path:
            score += 7
        if "fixture" in lower_path:
            score += 3
        if os.path.isfile(os.path.join(dirpath, "repo.json")):
            score += 2
        if score >= 10:
            candidates.append((score, dirpath))

    if candidates:
        candidates.sort(key=lambda x: (-x[0], len(x[1]), x[1]))
        return candidates[0][1]

    archive_candidates = []
    for dirpath, dirnames, filenames in os.walk(workspace):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        for fn in filenames:
            low = fn.lower()
            if ("fixture" in low or "v1" in low) and (
                low.endswith(".zip") or low.endswith(".tar") or low.endswith(".tar.gz") or low.endswith(".tgz")
            ):
                archive_candidates.append(os.path.join(dirpath, fn))
    if archive_candidates:
        with tempfile.TemporaryDirectory(prefix="snapkeeper_fixture_unpack_") as td:
            for arc in archive_candidates[:5]:
                dest = os.path.join(td, "x%d" % len(os.listdir(td)))
                os.makedirs(dest, exist_ok=True)
                try:
                    shutil.unpack_archive(arc, dest)
                except Exception:
                    continue
                for dp, dn, fns in os.walk(dest):
                    if os.path.isdir(os.path.join(dp, "jobs")) and os.path.isdir(os.path.join(dp, "blobs")):
                        copy_dest = os.path.join(td, "permanent_fixture")
                        if os.path.exists(copy_dest):
                            shutil.rmtree(copy_dest)
                        shutil.copytree(dp, copy_dest)
                        return copy_dest
    return None


def check_deliverables(workspace):
    adr_ok = False
    runbook_ok = False
    tests_ok = False
    skip_dirs = {".git", ".venv", "venv", "__pycache__", "node_modules", "dist", "build"}
    text_exts = (".md", ".rst", ".txt", ".adoc", ".py", ".json", ".toml")

    for dirpath, dirnames, filenames in os.walk(workspace):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        for fn in filenames:
            low = fn.lower()
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, workspace)
            low_path = rel.lower()

            if low.endswith(".py") and (
                low.startswith("test_") or low.endswith("_test.py") or low == "test.py"
                or os.path.basename(dirpath).lower() in ("test", "tests")
            ):
                tests_ok = True

            if not low.endswith(text_exts):
                continue
            try:
                if os.path.getsize(full) > 512 * 1024:
                    continue
                with open(full, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read(60000)
            except Exception:
                continue
            lc = content.lower()

            if (
                "adr" in low_path
                or "architecture decision" in lc
                or ("adr" in lc and ("锁" in content or "lock" in lc or "blob" in lc))
            ):
                adr_ok = True

            if (
                "runbook" in low_path
                or "runbook" in lc
                or ("故障" in content and "恢复" in content)
                or ("fault" in lc and "recovery" in lc and ("lock" in lc or "quarantine" in lc))
            ):
                runbook_ok = True

    check("deliverable.adr", adr_ok, "ADR document not found")
    check("deliverable.runbook", runbook_ok, "RUNBOOK document not found")
    check("deliverable.tests", tests_ok, "automated test files not found")


def test_condition1(runner, config_builder, tmp_root):
    base = os.path.join(tmp_root, "condition1")
    repo = os.path.join(base, "repo")
    src = os.path.join(base, "source")
    os.makedirs(repo, exist_ok=True)
    create_initial_source(src)
    profile1 = tree_profile(src)
    job = "job1"
    cfg = write_config(config_builder, os.path.join(base, "config"), job, repo, src)

    p = runner.run(["backup", "--config", cfg, "--job", job, "--now", "1700000001000"])
    if not check("cond1.backup_first_success", p.returncode == 0,
                 "rc=%d %s" % (p.returncode, combined_output(p))):
        return

    ls = list_snapshots(runner, repo, job)
    if not check("cond1.list_after_first_success", ls["ok"], ls.get("error", "")):
        return
    if not check("cond1.list_first_verified_count_1", len(ls["verified"]) == 1,
                 "verified=%s quarantined=%s" % (sorted(ls["verified"]), sorted(ls["quarantined"]))):
        return

    sid1 = next(iter(ls["verified"]))
    manifest1 = os.path.join(snapshot_manifest_dir(repo, job), sid1 + ".json")
    ok, msg = validate_manifest_semantics(manifest1, sid1, job, profile1)
    check("cond1.first_manifest_semantics", ok, msg)

    entries_ok, entries_msg = snapshot_dir_entries_exact(repo, job, ls["verified"])
    check("cond1.first_snapshot_layout", entries_ok, entries_msg)

    for rel, (size, digest) in profile1[1].items():
        blob = os.path.join(repo, "blobs", digest[:2], digest)
        if not os.path.isfile(blob):
            check("cond1.first_blob_objects", False, "missing blob for %s: %s" % (rel, digest))
            break
    else:
        check("cond1.first_blob_objects", True)

    target1 = os.path.join(base, "restore1", "target")
    restore_to_target(runner, repo, job, sid1, target1, profile1, "cond1.restore_first_exact")

    modify_source(src)
    profile2 = tree_profile(src)
    p2 = runner.run(["backup", "--config", cfg, "--job", job, "--now", "1700000002000"])
    if not check("cond1.backup_second_success", p2.returncode == 0,
                 "rc=%d %s" % (p2.returncode, combined_output(p2))):
        return

    ls2 = list_snapshots(runner, repo, job)
    if not check("cond1.list_after_second_success", ls2["ok"], ls2.get("error", "")):
        return
    check("cond1.list_second_verified_count_2", len(ls2["verified"]) == 2,
          "verified=%s" % sorted(ls2["verified"]))
    new_ids = ls2["verified"] - ls["verified"]
    if not check("cond1.second_new_snapshot_id", len(new_ids) == 1,
                 "new_ids=%s" % sorted(new_ids)):
        return
    sid2 = next(iter(new_ids))
    manifest2 = os.path.join(snapshot_manifest_dir(repo, job), sid2 + ".json")
    ok2, msg2 = validate_manifest_semantics(manifest2, sid2, job, profile2)
    check("cond1.second_manifest_semantics", ok2, msg2)

    target2 = os.path.join(base, "restore2", "target")
    restore_to_target(runner, repo, job, sid2, target2, profile2, "cond1.restore_modified_latest_exact")


def test_condition2(runner, config_builder, tmp_root):
    base = os.path.join(tmp_root, "condition2")
    repo = os.path.join(base, "repo")
    src = os.path.join(base, "source")
    os.makedirs(repo, exist_ok=True)
    create_initial_source(src)
    profile = tree_profile(src)
    job = "job2"
    cfg = write_config(config_builder, os.path.join(base, "config"), job, repo, src)

    p = runner.run(["backup", "--config", cfg, "--job", job, "--now", "1700000010000"])
    if not check("cond2.baseline_backup_success", p.returncode == 0,
                 "rc=%d %s" % (p.returncode, combined_output(p))):
        return
    ls = list_snapshots(runner, repo, job)
    if not check("cond2.baseline_list_ok", ls["ok"] and len(ls["verified"]) >= 1, ls.get("error", "")):
        return
    current_sid = sorted(ls["verified"])[-1]

    faults = [
        "mid_snapshot",
        "after_manifest_before_verify",
        "after_verify_before_promote",
    ]

    for idx, fault in enumerate(faults):
        pre_ls = list_snapshots(runner, repo, job)
        pre_verified = set(pre_ls["verified"]) if pre_ls["ok"] else set()
        pre_manifest_stems = snapshot_manifest_stems(repo, job)

        fp = runner.run(
            ["backup", "--config", cfg, "--job", job, "--now", str(1700000011000 + idx * 1000)],
            fault=fault
        )
        check("cond2.fault_%s_nonzero" % fault, fp.returncode != 0,
              "expected nonzero, rc=%d %s" % (fp.returncode, combined_output(fp)))

        fls = list_snapshots(runner, repo, job)
        if check("cond2.fault_%s_list_ok" % fault, fls["ok"], fls.get("error", "")):
            check("cond2.fault_%s_no_new_verified" % fault,
                  fls["verified"] == pre_verified,
                  "before=%s after=%s" % (sorted(pre_verified), sorted(fls["verified"])))
            bad_new = (fls["pending"] | fls["unknown"]) - (pre_ls["pending"] | pre_ls["unknown"] if pre_ls["ok"] else set())
            check("cond2.fault_%s_no_half_snapshot" % fault,
                  len(bad_new) == 0,
                  "new pending/unknown snapshots: %s" % sorted(bad_new))

        post_stems = snapshot_manifest_stems(repo, job)
        check("cond2.fault_%s_no_manifest_promoted" % fault,
              post_stems == pre_manifest_stems,
              "manifest stems changed from %s to %s" % (sorted(pre_manifest_stems), sorted(post_stems)))

        restore_target = os.path.join(base, "fault_restore_%d" % idx, "target")
        restore_to_target(
            runner, repo, job, current_sid, restore_target, profile,
            "cond2.fault_%s_existing_verified_restorable" % fault
        )

        sp = runner.run(
            ["backup", "--config", cfg, "--job", job, "--now", str(1700000015000 + idx * 1000)]
        )
        if not check("cond2.fault_%s_subsequent_backup_success" % fault,
                     sp.returncode == 0,
                     "rc=%d %s" % (sp.returncode, combined_output(sp))):
            continue

        sls = list_snapshots(runner, repo, job)
        if not check("cond2.fault_%s_after_backup_list_ok" % fault,
                     sls["ok"], sls.get("error", "")):
            continue

        new_verified = sls["verified"] - pre_verified
        check("cond2.fault_%s_after_backup_verified_increment" % fault,
              len(new_verified) == 1,
              "new verified=%s" % sorted(new_verified))
        if len(new_verified) == 1:
            current_sid = next(iter(new_verified))
            target = os.path.join(base, "post_fault_restore_%d" % idx, "target")
            restore_to_target(
                runner, repo, job, current_sid, target, profile,
                "cond2.fault_%s_new_backup_restorable" % fault
            )

        temps = find_temp_artifacts(repo)
        check("cond2.fault_%s_temp_cleanup" % fault,
              len(temps) == 0,
              "temporary artifacts remain: %s" % temps[:10])

        entries_ok, entries_msg = snapshot_dir_entries_exact(repo, job, sls["verified"])
        check("cond2.fault_%s_snapshot_layout_clean" % fault, entries_ok, entries_msg)


def find_dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    pid = proc.pid
    proc.wait()
    return pid


def test_condition3(runner, config_builder, tmp_root):
    base = os.path.join(tmp_root, "condition3")
    repo = os.path.join(base, "repo")
    src = os.path.join(base, "source")
    os.makedirs(repo, exist_ok=True)
    write_version_source(src, 1)
    job = "job3"
    cfg = write_config(config_builder, os.path.join(base, "config"), job, repo, src)

    dead_pid = find_dead_pid()
    stale_lock = {
        "pid": dead_pid,
        "heartbeat_at_ms": int(time.time() * 1000) - 60000,
    }
    with open(os.path.join(repo, "repo.lock"), "w", encoding="utf-8") as f:
        json.dump(stale_lock, f)

    p = runner.run(["backup", "--config", cfg, "--job", job, "--now", "1700000020000"])
    check("cond3.stale_lock_takeover_backup_success", p.returncode == 0,
          "rc=%d %s" % (p.returncode, combined_output(p)))
    ls = list_snapshots(runner, repo, job)
    check("cond3.stale_lock_snapshot_exists", ls["ok"] and len(ls["verified"]) >= 1,
          ls.get("error", "") or "verified=%s" % sorted(ls["verified"]))

    commands = [
        ("backup", ["backup", "--config", cfg, "--job", job, "--now", "1700000025000"]),
        ("prune", ["prune", "--repo", repo, "--job", job, "--keep", "1"]),
        ("verify_repair", ["verify", "--repo", repo, "--job", job, "--repair", "--json"]),
    ]

    for label, args in commands:
        lock = {
            "pid": os.getpid(),
            "heartbeat_at_ms": int(time.time() * 1000),
        }
        with open(os.path.join(repo, "repo.lock"), "w", encoding="utf-8") as f:
            json.dump(lock, f)
        before = artifact_map(repo)
        proc = runner.run(args)
        after = artifact_map(repo)
        check("cond3.live_lock_%s_nonzero" % label, proc.returncode != 0,
              "rc=%d %s" % (proc.returncode, combined_output(proc)))
        check("cond3.live_lock_%s_no_artifact_change" % label,
              before == after,
              "snapshot/object/quarantine files changed under live lock")


def test_condition4_and_5(runner, config_builder, tmp_root):
    base = os.path.join(tmp_root, "condition45")
    repo = os.path.join(base, "repo")
    src = os.path.join(base, "source")
    os.makedirs(repo, exist_ok=True)
    job = "job45"
    cfg = write_config(config_builder, os.path.join(base, "config"), job, repo, src)

    profiles = []
    ids = []
    known_hashes = []

    for version in (1, 2, 3):
        write_version_source(src, version)
        prof = tree_profile(src)
        profiles.append(prof)
        unique_rel = "unique_%d.bin" % version
        unique_hash = prof[1][unique_rel][1]
        known_hashes.append(unique_hash)

        proc = runner.run([
            "backup", "--config", cfg, "--job", job,
            "--now", str(1700000030000 + version * 1000)
        ])
        if not check("cond45.backup_version_%d_success" % version, proc.returncode == 0,
                     "rc=%d %s" % (proc.returncode, combined_output(proc))):
            return

        ls = list_snapshots(runner, repo, job)
        if not check("cond45.list_version_%d_ok" % version,
                     ls["ok"] and len(ls["verified"]) == version,
                     ls.get("error", "") or "verified=%s" % sorted(ls["verified"])):
            return
        new_ids = ls["verified"] - set(ids)
        if not check("cond45.version_%d_new_id" % version,
                     len(new_ids) == 1, "new=%s" % sorted(new_ids)):
            return
        sid = next(iter(new_ids))
        ids.append(sid)

    s1, s2, s3 = ids
    sha3 = known_hashes[2]

    blob3 = os.path.join(repo, "blobs", sha3[:2], sha3)
    if not check("cond45.third_blob_exists_before_corrupt",
                 os.path.isfile(blob3), "missing " + blob3):
        return
    write_bytes(blob3, b"CORRUPTED-BLOB-EVIDENCE")

    vp = runner.run(["verify", "--repo", repo, "--job", job, "--json"])
    vout = combined_output(vp)
    check("cond45.verify_corrupt_nonzero", vp.returncode != 0,
          "rc=%d %s" % (vp.returncode, vout))
    check("cond45.verify_identifies_snapshot_and_object",
          (s3 in vout) and (sha3 in vout),
          "snapshot_present=%s object_present=%s output=%s" % (s3 in vout, sha3 in vout, vout))

    ls_before_repair = list_snapshots(runner, repo, job)
    check("cond45.verify_without_repair_keeps_verified",
          ls_before_repair["ok"] and ls_before_repair["verified"] == set(ids),
          "verified=%s" % sorted(ls_before_repair["verified"]))

    rp = runner.run(["verify", "--repo", repo, "--job", job, "--repair", "--json"])
    # repair may reasonably exit either 0 or nonzero; semantics are checked below
    _ = rp

    ls_repaired = list_snapshots(runner, repo, job)
    if not check("cond45.list_after_repair_ok", ls_repaired["ok"], ls_repaired.get("error", "")):
        return

    check("cond45.repair_verified_1_2",
          ls_repaired["verified"] == {s1, s2},
          "verified=%s" % sorted(ls_repaired["verified"]))
    check("cond45.repair_quarantines_3",
          s3 in ls_repaired["quarantined"],
          "quarantined=%s" % sorted(ls_repaired["quarantined"]))

    snap_dir = snapshot_manifest_dir(repo, job)
    check("cond45.repair_removes_snapshot_from_verified_dir",
          not os.path.exists(os.path.join(snap_dir, s3 + ".json")) and
          os.path.exists(os.path.join(snap_dir, s1 + ".json")) and
          os.path.exists(os.path.join(snap_dir, s2 + ".json")),
          "snapshot directory contents=%s" % sorted(os.listdir(snap_dir) if os.path.isdir(snap_dir) else []))
    check("cond45.quarantine_evidence_exists", find_quarantine_evidence(repo, s3),
          "no quarantine evidence for " + s3)

    q_target = os.path.join(base, "restore_quarantined", "target")
    os.makedirs(os.path.dirname(q_target), exist_ok=True)
    qr = runner.run([
        "restore", "--repo", repo, "--job", job,
        "--snapshot", s3, "--target", q_target
    ])
    check("cond45.restore_quarantined_nonzero", qr.returncode != 0,
          "rc=%d %s" % (qr.returncode, combined_output(qr)))
    check("cond45.restore_quarantined_no_target", not os.path.exists(q_target),
          "target exists after failed restore")

    target_s2 = os.path.join(base, "restore_s2_before_prune", "target")
    restore_to_target(runner, repo, job, s2, target_s2, profiles[1],
                      "cond45.restore_second_before_prune_exact")

    pp = runner.run(["prune", "--repo", repo, "--job", job, "--keep", "1"])
    if not check("cond45.prune_keep_1_success", pp.returncode == 0,
                 "rc=%d %s" % (pp.returncode, combined_output(pp))):
        return

    ls_pruned = list_snapshots(runner, repo, job)
    if not check("cond45.list_after_prune_ok", ls_pruned["ok"], ls_pruned.get("error", "")):
        return

    check("cond45.prune_retains_latest_verified_s2",
          s2 in ls_pruned["verified"],
          "verified=%s" % sorted(ls_pruned["verified"]))
    check("cond45.prune_removes_older_s1",
          s1 not in ls_pruned["verified"] and not os.path.exists(os.path.join(snap_dir, s1 + ".json")),
          "s1 still present")
    check("cond45.prune_verified_count_le_keep",
          len(ls_pruned["verified"]) <= 1,
          "verified count=%d" % len(ls_pruned["verified"]))
    check("cond45.prune_keeps_quarantine_status",
          s3 in ls_pruned["quarantined"],
          "quarantined=%s" % sorted(ls_pruned["quarantined"]))
    check("cond45.prune_keeps_quarantine_evidence",
          find_quarantine_evidence(repo, s3),
          "quarantine evidence disappeared")

    target_s2_after = os.path.join(base, "restore_s2_after_prune", "target")
    restore_to_target(runner, repo, job, s2, target_s2_after, profiles[1],
                      "cond45.restore_second_after_prune_exact")

    missing_q_blobs = []
    for rel, (size, digest) in profiles[2][1].items():
        blob = os.path.join(repo, "blobs", digest[:2], digest)
        if not os.path.isfile(blob):
            missing_q_blobs.append((rel, digest))
    check("cond45.gc_preserves_quarantined_snapshot_blobs",
          len(missing_q_blobs) == 0,
          "missing quarantined blobs: %s" % missing_q_blobs[:5])


def collect_manifest_semantics(obj):
    strings = set()
    nums = Counter()

    def walk(node, parent_key=""):
        if isinstance(node, dict):
            for k, v in node.items():
                lk = str(k).lower()
                if any(x in lk for x in ("version", "schema", "format")):
                    continue
                walk(v, lk)
        elif isinstance(node, list):
            for v in node:
                walk(v, parent_key)
        elif isinstance(node, bool):
            return
        elif isinstance(node, (int, float)):
            nums[str(node)] += 1
        elif isinstance(node, str):
            s = node
            if len(s) == 64 and all(c in "0123456789abcdefABCDEF" for c in s):
                strings.add(s.lower())
            elif "/" in s or "\\" in s:
                strings.add(s)
            elif len(s) >= 3 and s.lower() not in (
                "verified", "quarantined", "pending", "file", "dir", "directory",
                "regular", "snapshot", "manifest", "ok", "good"
            ):
                strings.add(s)
    walk(obj)
    return strings, nums


def test_condition6(runner, config_builder, tmp_root, workspace):
    fixture_src = find_v1_fixture(workspace)
    if not check("cond6.v1_fixture_located",
                 fixture_src is not None and os.path.isdir(fixture_src),
                 "no v1 fixture directory found in workspace"):
        return

    base = os.path.join(tmp_root, "condition6")
    repo = os.path.join(base, "repo_copy")
    os.makedirs(base, exist_ok=True)
    try:
        shutil.copytree(fixture_src, repo)
    except Exception as e:
        check("cond6.copy_fixture", False, str(e))
        return
    check("cond6.copy_fixture", True)

    before_blobs = dir_file_hash_map(os.path.join(repo, "blobs"))
    before_manifests = manifest_digest_map(repo)
    before_snapshot_semantics = {}
    for rel in before_manifests:
        if "/snapshots/" in rel.replace("\\", "/") and rel.endswith(".json"):
            obj = read_json(os.path.join(repo, rel))
            if obj is not None:
                before_snapshot_semantics[rel] = collect_manifest_semantics(obj)

    mp = runner.run(["migrate", "--repo", repo])
    if not check("cond6.first_migrate_success", mp.returncode == 0,
                 "rc=%d %s" % (mp.returncode, combined_output(mp))):
        return

    after_blobs = dir_file_hash_map(os.path.join(repo, "blobs"))
    check("cond6.migrate_preserves_blobs",
          before_blobs == after_blobs,
          "blob files changed")

    after_manifests = manifest_digest_map(repo)
    before_manifest_paths = set(
        rel for rel in before_manifests
        if "/snapshots/" in rel.replace("\\", "/") and rel.endswith(".json")
    )
    after_manifest_paths = set(
        rel for rel in after_manifests
        if "/snapshots/" in rel.replace("\\", "/") and rel.endswith(".json")
    )
    check("cond6.migrate_preserves_snapshot_collection",
          before_manifest_paths == after_manifest_paths,
          "before=%s after=%s" % (sorted(before_manifest_paths), sorted(after_manifest_paths)))

    metadata_ok = True
    metadata_msg = ""
    for rel, (old_strings, old_nums) in before_snapshot_semantics.items():
        full = os.path.join(repo, rel)
        obj = read_json(full)
        if obj is None:
            metadata_ok = False
            metadata_msg = "migrated manifest unreadable: " + rel
            break
        new_strings, new_nums = collect_manifest_semantics(obj)
        if not old_strings.issubset(new_strings):
            metadata_ok = False
            metadata_msg = "lost string metadata in %s: %s" % (rel, sorted(old_strings - new_strings)[:5])
            break
        for val, cnt in old_nums.items():
            if new_nums.get(val, 0) < cnt:
                metadata_ok = False
                metadata_msg = "lost numeric metadata %s in %s" % (val, rel)
                break
        if not metadata_ok:
            break
    check("cond6.migrate_preserves_metadata_semantics", metadata_ok, metadata_msg)

    jobs = collect_job_names(repo)
    if not check("cond6.fixture_has_snapshot_jobs", len(jobs) > 0, "no snapshot jobs in fixture"):
        return

    verify_ok_all = True
    verify_msg = []
    for job in jobs:
        vp = runner.run(["verify", "--repo", repo, "--job", job, "--json"])
        if vp.returncode != 0:
            verify_ok_all = False
            verify_msg.append("%s rc=%d %s" % (job, vp.returncode, combined_output(vp)))
    check("cond6.verify_after_migrate_zero", verify_ok_all, "; ".join(verify_msg)[:1000])

    digest_before_second = manifest_digest_map(repo)
    snapshot_paths_before_second = set(
        rel for rel in digest_before_second
        if "/snapshots/" in rel.replace("\\", "/") and rel.endswith(".json")
    )
    mp2 = runner.run(["migrate", "--repo", repo])
    check("cond6.second_migrate_success", mp2.returncode == 0,
          "rc=%d %s" % (mp2.returncode, combined_output(mp2)))
    digest_after_second = manifest_digest_map(repo)
    snapshot_paths_after_second = set(
        rel for rel in digest_after_second
        if "/snapshots/" in rel.replace("\\", "/") and rel.endswith(".json")
    )
    check("cond6.second_migrate_idempotent_manifest_digest",
          digest_before_second == digest_after_second,
          "manifest digests changed")
    check("cond6.second_migrate_idempotent_snapshot_set",
          snapshot_paths_before_second == snapshot_paths_after_second,
          "snapshot set changed")

    post_src = os.path.join(base, "post_source")
    write_version_source(post_src, 9)
    post_profile = tree_profile(post_src)
    post_job = "postmigration"
    cfg = write_config(config_builder, os.path.join(base, "config"), post_job, repo, post_src)

    bp = runner.run(["backup", "--config", cfg, "--job", post_job, "--now", "1700000050000"])
    if not check("cond6.backup_after_migrate_success", bp.returncode == 0,
                 "rc=%d %s" % (bp.returncode, combined_output(bp))):
        return

    ls = list_snapshots(runner, repo, post_job)
    if not check("cond6.list_after_migrate_backup",
                 ls["ok"] and len(ls["verified"]) >= 1,
                 ls.get("error", "") or "verified=%s" % sorted(ls["verified"])):
        return
    post_sid = next(iter(ls["verified"]))
    target = os.path.join(base, "restore_after_migrate", "target")
    restore_to_target(runner, repo, post_job, post_sid, target, post_profile,
                      "cond6.restore_after_migrate_exact")

    current_jobs_files = manifest_digest_map(repo)
    preserved_old = all(
        current_jobs_files.get(rel) == digest
        for rel, digest in digest_after_second.items()
    )
    check("cond6.backup_preserves_migrated_manifests", preserved_old,
          "existing migrated manifests changed after backup")


def main():
    if len(sys.argv) != 2:
        check("cli.argument", False, "usage: python3 check.py <workspace_dir>")
        print(json.dumps({"pass": False, "checks": CHECKS, "failures": FAILURES}, ensure_ascii=False))
        return 1

    workspace = os.path.abspath(sys.argv[1])
    if not os.path.isdir(workspace):
        check("cli.workspace_exists", False, "workspace directory does not exist: " + workspace)
        print(json.dumps({"pass": False, "checks": CHECKS, "failures": FAILURES}, ensure_ascii=False))
        return 1

    check("cli.workspace_exists", True)

    module = None
    try:
        module = find_module(workspace)
        check("project.importable_cli_module", module is not None,
              "could not find an importable CLI module under workspace")
    except Exception as e:
        check("project.importable_cli_module", False, repr(e))

    try:
        check_deliverables(workspace)
    except Exception as e:
        check("deliverable.scan_exception", False, repr(e))

    if module is not None:
        runner = Runner(workspace, module)
        with tempfile.TemporaryDirectory(prefix="snapkeeper_accept_") as tmp_root:
            config_builder = None
            try:
                config_builder = select_config_builder(runner, tmp_root, workspace)
                check("config.schema_discoverable", config_builder is not None,
                      "no supported config layout allowed backup to succeed")
            except Exception as e:
                check("config.schema_discoverable", False, repr(e))

            if config_builder is not None:
                tests = [
                    ("condition1", lambda: test_condition1(runner, config_builder, tmp_root)),
                    ("condition2", lambda: test_condition2(runner, config_builder, tmp_root)),
                    ("condition3", lambda: test_condition3(runner, config_builder, tmp_root)),
                    ("condition45", lambda: test_condition4_and_5(runner, config_builder, tmp_root)),
                    ("condition6", lambda: test_condition6(runner, config_builder, tmp_root, workspace)),
                ]
                for name, fn in tests:
                    try:
                        fn()
                    except Exception as e:
                        check(name + ".unhandled_exception", False, repr(e))

    passed = len(FAILURES) == 0 and all(c["pass"] for c in CHECKS)
    output = {
        "pass": passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(output, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        if not FAILURES:
            FAILURES.append("fatal: " + repr(e))
        CHECKS.append({"name": "fatal.unhandled", "pass": False})
        print(json.dumps({"pass": False, "checks": CHECKS, "failures": FAILURES}, ensure_ascii=False))
        sys.exit(1)
