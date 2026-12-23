import sys, os, json, hashlib, shutil, tempfile, subprocess, time, signal, re, tarfile, io
from pathlib import Path

REQUIRED_SUMMARY = [
    "hit_ratio",
    "baseline_hit_ratio",
    "executions",
    "lock_wait_p95_ms",
    "shard_share",
    "reshard_events",
    "eviction_events",
    "disk_peak_bytes",
    "corruptions_detected",
    "migration_resume_count",
]

HEX64_RE = re.compile(r"([0-9a-fA-F]{64})")


class Checker:
    def __init__(self, workspace):
        self.workspace = os.path.abspath(workspace)
        self.tmp_root = tempfile.mkdtemp(prefix="cachectl_check_")
        self.home = os.path.join(self.tmp_root, "home")
        os.makedirs(self.home, exist_ok=True)
        self.checks = []
        self.failures = []
        self.style = None
        self.run_counter = 0
        self.scenario_counter = 0
        self.cache_roots = set()
        self.explicit_cache_working = None
        self.first_summary = None
        self.first_run = None
        self.metrics_workdirs = set()
        self.last_route_version = None

    def check(self, name, cond, detail=""):
        ok = bool(cond)
        self.checks.append({"name": name, "pass": ok})
        if not ok:
            self.failures.append(name + (": " + str(detail) if detail else ""))
        return ok

    def env(self):
        e = os.environ.copy()
        pp = e.get("PYTHONPATH", "")
        e["PYTHONPATH"] = self.workspace + (os.pathsep + pp if pp else "")
        e["PYTHONDONTWRITEBYTECODE"] = "1"
        e["PYTHONHASHSEED"] = "0"
        e["HOME"] = self.home
        e["TMPDIR"] = self.tmp_root
        return e

    def run_cli(self, args, timeout=120, cwd=None):
        cwd = cwd or self.workspace
        cmd = [sys.executable, "-m", "cachectl"] + list(args)
        return subprocess.run(
            cmd,
            cwd=cwd,
            env=self.env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )

    def spawn_cli(self, args, cwd=None):
        cwd = cwd or self.workspace
        cmd = [sys.executable, "-m", "cachectl"] + list(args)
        return subprocess.Popen(
            cmd,
            cwd=cwd,
            env=self.env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )

    def finish_proc(self, proc, timeout=120):
        try:
            out, err = proc.communicate(timeout=timeout)
            return proc.returncode, out or "", err or ""
        except subprocess.TimeoutExpired:
            self.kill_group(proc)
            try:
                out, err = proc.communicate(timeout=5)
            except Exception:
                out, err = "", ""
            return 124, out or "", err or "timeout"

    @staticmethod
    def kill_group(proc):
        try:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    @staticmethod
    def walk_files(root):
        if not root or not os.path.exists(root):
            return []
        result = []
        for dp, dns, fns in os.walk(root, followlinks=False):
            for fn in fns:
                result.append(os.path.join(dp, fn))
        return result

    @staticmethod
    def sha256_file(path):
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while True:
                b = f.read(1024 * 1024)
                if not b:
                    break
                h.update(b)
        return h.hexdigest()

    def cas_objects(self, root):
        found = []
        seen = set()
        for p in self.walk_files(root):
            bn = os.path.basename(p)
            m = HEX64_RE.search(bn)
            if not m or p in seen:
                continue
            seen.add(p)
            try:
                h = self.sha256_file(p)
                if h.lower() == m.group(1).lower():
                    found.append(p)
            except Exception:
                pass
        return found

    def digest_named_files(self, root):
        out = []
        for p in self.walk_files(root):
            if not p.endswith(".pyc") and HEX64_RE.search(os.path.basename(p)):
                out.append(p)
        return out

    def quarantine_files(self, root):
        out = []
        for p in self.walk_files(root):
            low = p.lower()
            if any(k in low for k in ("quarantine", "corrupt", "isolated", "/bad/", "bad_objects")):
                try:
                    if os.path.isfile(p) and os.path.getsize(p) > 0:
                        out.append(p)
                except Exception:
                    pass
        return out

    def find_summary(self, workdir):
        candidates = []
        for dp, dns, fns in os.walk(workdir, followlinks=False):
            for fn in fns:
                if fn == "summary.json":
                    p = os.path.join(dp, fn)
                    try:
                        with open(p, "r", encoding="utf-8") as f:
                            obj = json.load(f)
                        score = sum(1 for k in REQUIRED_SUMMARY if isinstance(obj, dict) and k in obj)
                        candidates.append((score, -dp.count(os.sep), p, obj))
                    except Exception:
                        pass
        if not candidates:
            return None, None
        candidates.sort(reverse=True)
        return candidates[0][2], candidates[0][3]

    def cache_has_content(self, root):
        if not root or not os.path.isdir(root):
            return False
        if self.cas_objects(root):
            return True
        for dp, dns, fns in os.walk(root, followlinks=False):
            low = dp.lower()
            if any(k in low for k in ("objects", "manifests", "quarantine", "shards")):
                if fns:
                    return True
            for fn in fns:
                lowf = fn.lower()
                if lowf.endswith(".tar") or "route" in lowf or "manifest" in lowf or "index" in lowf:
                    return True
        return False

    def find_cache_root(self, workdir, explicit=None):
        if explicit and os.path.isdir(explicit) and self.cache_has_content(explicit):
            self.cache_roots.add(explicit)
            return explicit
        roots = []
        if explicit and os.path.isdir(explicit):
            roots.append(explicit)
        if workdir and os.path.isdir(workdir):
            roots.append(workdir)
        best = None
        best_score = -10**9
        visited = set()
        for base in roots:
            for dp, dns, fns in os.walk(base, followlinks=False):
                rp = os.path.realpath(dp)
                if rp in visited:
                    continue
                visited.add(rp)
                low = dp.lower()
                bn = os.path.basename(low)
                score = 0
                if explicit and rp == os.path.realpath(explicit):
                    score += 20
                if any(k in bn for k in ("cache", ".cache", "cachectl", "store", "cas")):
                    score += 3
                if any(k in low for k in ("objects", "manifests", "quarantine", "shards", "v2")):
                    score += 2
                cnt = 0
                for fn in fns:
                    cnt += 1
                    if HEX64_RE.search(fn):
                        score += 2
                        cnt += 3
                    if fn.lower().endswith(".tar"):
                        score += 1
                    if any(k in fn.lower() for k in ("manifest", "route", "index", "metric")):
                        score += 1
                    if cnt > 200:
                        break
                if any(k in os.path.basename(dp).lower() for k in ("quarantine", "objects", "manifests")):
                    score += 2
                depth = len(dp[len(base):].strip(os.sep).split(os.sep)) if dp != base else 0
                score -= min(depth, 4)
                if score > best_score:
                    best_score = score
                    best = dp
        if best and self.cache_has_content(best):
            self.cache_roots.add(best)
            return best
        if explicit and self.cache_has_content(explicit):
            self.cache_roots.add(explicit)
            return explicit
        return best

    def command_for_job(self, job):
        code = (
            "import sys,time,pathlib,os;"
            "seed=sys.argv[1];"
            "size=int(sys.argv[2]);"
            "delay=int(sys.argv[3]);"
            "time.sleep(delay/1000.0);"
            "data=('CHECKER::'+seed+'::').encode()+bytes([65+(sum(ord(c) for c in seed)%20)])*size;"
            "p=pathlib.Path('out.bin');"
            "t=pathlib.Path('.out.bin.tmp');"
            "t.write_bytes(data);"
            "os.chmod(t,0o755);"
            "os.replace(t,p)"
        )
        return [
            sys.executable,
            "-c",
            code,
            str(job["seed"]),
            str(job.get("size", 1024)),
            str(job.get("dur", 10)),
        ]

    def make_build_dict(self, style, idx, job):
        cmd = self.command_for_job(job)
        cmdstr = subprocess.list2cmdline(cmd)
        inp = {str(job.get("input_name", "src.txt")): str(job.get("input", "logical-input-A"))}
        dur = int(job.get("dur", 10))
        size = int(job.get("size", 1024))
        env = dict(job.get("env", {}))
        if style == 0:
            return {
                "id": "b%d" % idx,
                "command": cmd,
                "cwd": ".",
                "inputs": inp,
                "outputs": ["out.bin"],
                "duration_ms": dur,
                "artifact_bytes": size,
                "env": env,
            }
        if style == 1:
            return {
                "name": "b%d" % idx,
                "cmd": cmd,
                "workdir": ".",
                "input_files": inp,
                "output_files": ["out.bin"],
                "command_ms": dur,
                "artifact_size": size,
                "environment": env,
            }
        if style == 2:
            return {
                "id": "b%d" % idx,
                "command": cmdstr,
                "working_dir": ".",
                "files": inp,
                "outputs": ["out.bin"],
                "delay_ms": dur,
                "size_bytes": size,
                "env": env,
            }
        if style == 3:
            return {
                "type": "build",
                "id": "b%d" % idx,
                "command": cmd,
                "cwd": ".",
                "inputs": inp,
                "outputs": ["out.bin"],
                "duration_ms": dur,
                "artifact_bytes": size,
                "env": env,
            }
        if style == 4:
            return {
                "id": "b%d" % idx,
                "argv": cmd,
                "workspace": ".",
                "input_contents": inp,
                "artifacts": ["out.bin"],
                "sleep_ms": dur,
                "artifact_size": size,
                "environment": env,
            }
        return None

    def make_scenario(self, style, jobs, parallel, cache_dir, extra=None):
        extra = dict(extra or {})
        if style == 5:
            if not jobs:
                return None
            first = jobs[0]
            sig = (first.get("seed"), first.get("size"), first.get("dur"), first.get("input"))
            for j in jobs[1:]:
                if (j.get("seed"), j.get("size"), j.get("dur"), j.get("input")) != sig:
                    return None
            cmd = self.command_for_job(first)
            top = {
                "version": 1,
                "name": "checker",
                "cache": str(cache_dir),
                "cache_dir": str(cache_dir),
                "command": cmd,
                "inputs": {str(first.get("input_name", "src.txt")): str(first.get("input", "logical-input-A"))},
                "outputs": ["out.bin"],
                "duration_ms": int(first.get("dur", 10)),
                "artifact_bytes": int(first.get("size", 1024)),
                "repeat": len(jobs),
                "parallel": int(parallel),
                "retain_outputs": True,
            }
            top.update(extra)
            return top

        builds = [self.make_build_dict(style, i, j) for i, j in enumerate(jobs)]
        if style == 0:
            top = {
                "version": 1,
                "name": "checker",
                "cache": str(cache_dir),
                "cache_dir": str(cache_dir),
                "parallel": int(parallel),
                "builds": builds,
                "retain_outputs": True,
            }
        elif style == 1:
            top = {
                "schema_version": 1,
                "cache_dir": str(cache_dir),
                "store_dir": str(cache_dir),
                "parallelism": int(parallel),
                "jobs": builds,
                "keep_workdir": True,
            }
        elif style == 2:
            top = {
                "version": 1,
                "cache_path": str(cache_dir),
                "store_dir": str(cache_dir),
                "workers": int(parallel),
                "tasks": builds,
                "preserve_outputs": True,
            }
        elif style == 3:
            top = {
                "version": 1,
                "cache": str(cache_dir),
                "concurrency": int(parallel),
                "steps": builds,
                "collect_outputs": True,
            }
        elif style == 4:
            top = {
                "version": 1,
                "cache": str(cache_dir),
                "parallel": int(parallel),
                "operations": builds,
                "retain_outputs": True,
            }
        else:
            return None
        top.update(extra)
        return top

    def launch_scenario(self, jobs, parallel=1, cache_dir=None, workdir=None, extra=None, timeout=None):
        if self.style is None:
            raise RuntimeError("no accepted replay scenario style")
        self.run_counter += 1
        self.scenario_counter += 1
        if cache_dir is None:
            cache_dir = os.path.join(self.tmp_root, "cache_%d" % self.run_counter)
        os.makedirs(cache_dir, exist_ok=True)
        if workdir is None:
            workdir = os.path.join(self.tmp_root, "run_%d" % self.run_counter)
        os.makedirs(workdir, exist_ok=True)
        scenario = self.make_scenario(self.style, jobs, parallel, cache_dir, extra)
        if scenario is None:
            raise RuntimeError("scenario style cannot express jobs")
        spath = os.path.join(self.tmp_root, "scenario_%d.json" % self.scenario_counter)
        with open(spath, "w", encoding="utf-8") as f:
            json.dump(scenario, f, ensure_ascii=True, separators=(",", ":"))
        proc = self.spawn_cli(["replay", "--scenario", spath, "--workdir", workdir], cwd=self.workspace)
        return proc, workdir, cache_dir, spath

    def run_scenario(self, jobs, parallel=1, cache_dir=None, workdir=None, extra=None, timeout=120):
        proc, wd, cdir, spath = self.launch_scenario(jobs, parallel, cache_dir, workdir, extra)
        t0 = time.monotonic()
        rc, out, err = self.finish_proc(proc, timeout=timeout)
        elapsed = time.monotonic() - t0
        summary_path, summary = self.find_summary(wd)
        croot = self.find_cache_root(wd, cdir)
        self.metrics_workdirs.add(wd)
        return {
            "rc": rc,
            "stdout": out,
            "stderr": err,
            "summary": summary,
            "summary_path": summary_path,
            "workdir": wd,
            "cache_arg": cdir,
            "cache_root": croot,
            "elapsed": elapsed,
            "scenario_path": spath,
        }

    def expected_output_matches(self, path, seed, size):
        try:
            st = os.stat(path)
            if st.st_size != len(b"CHECKER::" + seed.encode() + b"::") + size:
                return False
            with open(path, "rb") as f:
                data = f.read()
            prefix = (b"CHECKER::" + seed.encode() + b"::")
            if not data.startswith(prefix):
                return False
            rest = data[len(prefix):]
            if size == 0:
                return len(rest) == 0
            c = bytes([65 + (sum(ord(x) for x in seed) % 20)])[0]
            return len(rest) == size and rest == bytes([c]) * size
        except Exception:
            return False

    def find_outputs(self, workdir):
        result = []
        for dp, dns, fns in os.walk(workdir, followlinks=False):
            for fn in fns:
                if fn == "out.bin":
                    result.append(os.path.join(dp, fn))
        return result

    def check_outputs(self, workdir, expected_jobs, require_mode=True):
        outs = self.find_outputs(workdir)
        if not outs:
            return False, "no out.bin found"
        seeds_sizes = []
        for j in expected_jobs:
            pair = (str(j["seed"]), int(j.get("size", 1024)))
            if pair not in seeds_sizes:
                seeds_sizes.append(pair)
        found_any = False
        good_mode = False
        for p in outs:
            for seed, size in seeds_sizes:
                if self.expected_output_matches(p, seed, size):
                    found_any = True
                    try:
                        if (os.stat(p).st_mode & 0o777) == 0o755:
                            good_mode = True
                    except Exception:
                        pass
                    break
        if not found_any:
            return False, "no output matched expected content"
        if require_mode and not good_mode:
            return False, "correct output found but permissions were not 0755"
        return True, ""

    def normalize_ratio(self, v):
        try:
            x = float(v)
            if x > 1.0 + 1e-9:
                x /= 100.0
            return x
        except Exception:
            return None

    def summary_number(self, s, key, default=None):
        if not isinstance(s, dict) or key not in s:
            return default
        try:
            return float(s[key])
        except Exception:
            return default

    def shard_shares(self, value):
        vals = []
        if isinstance(value, dict):
            for v in value.values():
                if isinstance(v, (int, float)):
                    vals.append(float(v))
                elif isinstance(v, dict):
                    for k in ("share", "ratio", "fraction", "count", "bytes"):
                        if k in v:
                            try:
                                vals.append(float(v[k]))
                            except Exception:
                                pass
                            break
                elif isinstance(v, list):
                    for x in v:
                        if isinstance(x, (int, float)):
                            vals.append(float(x))
        elif isinstance(value, list):
            for v in value:
                if isinstance(v, (int, float)):
                    vals.append(float(v))
                elif isinstance(v, dict):
                    for k in ("share", "ratio", "fraction", "count", "bytes"):
                        if k in v:
                            try:
                                vals.append(float(v[k]))
                            except Exception:
                                pass
                            break
        elif isinstance(value, (int, float)):
            vals.append(float(value))
        vals = [v for v in vals if v >= 0]
        if not vals:
            return []
        total = sum(vals)
        if total <= 0:
            return []
        return [v / total for v in vals]

    def extract_route_info(self, text):
        version = None
        shards = None
        try:
            obj = json.loads(text)
            def rec(x):
                nonlocal version, shards
                if isinstance(x, dict):
                    for k, v in x.items():
                        lk = str(k).lower()
                        if "version" in lk and isinstance(v, (int, float, str)):
                            try:
                                version = int(v)
                            except Exception:
                                pass
                        if "shard" in lk:
                            if isinstance(v, (int, float)):
                                shards = int(v)
                            elif isinstance(v, list):
                                shards = len(v)
                            elif isinstance(v, dict):
                                shards = len(v)
                        rec(v)
                elif isinstance(x, list):
                    for v in x:
                        rec(v)
            rec(obj)
        except Exception:
            m = re.search(r"(?i)\b(?:version|ver)\b\s*[:=]\s*(\d+)", text)
            if m:
                version = int(m.group(1))
            m2 = re.search(r"(?i)\bshards?\b\s*[:=]\s*(\d+)", text)
            if m2:
                shards = int(m2.group(1))
        return version, shards

    def collect_text_records(self, roots):
        records = []
        keysets = []
        for root in roots:
            if not root or not os.path.exists(root):
                continue
            for p in self.walk_files(root):
                try:
                    if os.path.getsize(p) > 5 * 1024 * 1024:
                        continue
                    lowp = p.lower()
                    if "/scenario_" in lowp or lowp.endswith("/out.bin") or lowp.endswith("summary.json"):
                        continue
                    with open(p, "rb") as f:
                        raw = f.read()
                    try:
                        txt = raw.decode("utf-8", "ignore")
                    except Exception:
                        continue
                    for line in txt.splitlines():
                        if line.strip():
                            records.append(line.lower())
                    try:
                        obj = json.loads(txt)
                        def rec(x):
                            if isinstance(x, dict):
                                keysets.append({str(k).lower() for k in x.keys()})
                                for v in x.values():
                                    rec(v)
                            elif isinstance(x, list):
                                for v in x:
                                    rec(v)
                        rec(obj)
                    except Exception:
                        pass
                except Exception:
                    pass
        return records, keysets

    def locate_descendants(self, pid):
        children = {}
        for ent in os.listdir("/proc"):
            if not ent.isdigit():
                continue
            p = int(ent)
            try:
                with open("/proc/%d/stat" % p, "r") as f:
                    s = f.read()
                rp = s.rfind(")")
                if rp < 0:
                    continue
                rest = s[rp + 2:].split()
                ppid = int(rest[1])
                children.setdefault(ppid, []).append(p)
            except Exception:
                pass
        out = []
        q = list(children.get(pid, []))
        seen = set()
        while q:
            x = q.pop(0)
            if x in seen:
                continue
            seen.add(x)
            out.append(x)
            q.extend(children.get(x, []))
        return out

    def stop_descendants(self, pid):
        pids = self.locate_descendants(pid)
        for x in pids:
            try:
                os.kill(x, signal.SIGSTOP)
            except Exception:
                pass
        return pids

    def cont_pids(self, pids):
        for x in pids:
            try:
                os.kill(x, signal.SIGCONT)
            except Exception:
                pass

    def test_import_and_cli_errors(self):
        try:
            cp = subprocess.run(
                [sys.executable, "-c", "import cachectl"],
                cwd=self.workspace,
                env=self.env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=20,
            )
            self.check("package_import", cp.returncode == 0, (cp.stderr or "")[-300:])
        except Exception as e:
            self.check("package_import", False, repr(e))

        try:
            cp = self.run_cli(["this-command-does-not-exist"], timeout=20)
            self.check("unknown_command_nonzero", cp.returncode != 0, "rc=%s" % cp.returncode)
            self.check("unknown_command_stderr", bool((cp.stderr or "").strip()), "empty stderr")
        except Exception as e:
            self.check("unknown_command_nonzero", False, repr(e))
            self.check("unknown_command_stderr", False, repr(e))

        try:
            empty_cache = os.path.join(self.tmp_root, "empty_invalid_cache")
            os.makedirs(empty_cache, exist_ok=True)
            before = sorted(os.path.relpath(p, empty_cache) for p in self.walk_files(empty_cache))
            cp = self.run_cli(["migrate", "--cache", empty_cache, "--to", "99"], timeout=30)
            after = sorted(os.path.relpath(p, empty_cache) for p in self.walk_files(empty_cache))
            self.check("invalid_migration_nonzero", cp.returncode != 0, "rc=%s" % cp.returncode)
            self.check("invalid_migration_stderr", bool((cp.stderr or "").strip()), "empty stderr")
            self.check("failed_migration_writes_nothing", before == after, "files changed: %s" % (set(after) - set(before)))
        except Exception as e:
            self.check("invalid_migration_nonzero", False, repr(e))
            self.check("invalid_migration_stderr", False, repr(e))
            self.check("failed_migration_writes_nothing", False, repr(e))

        try:
            wd = os.path.join(self.tmp_root, "invalid_replay_wd")
            os.makedirs(wd, exist_ok=True)
            cp = self.run_cli(["replay", "--scenario", os.path.join(self.tmp_root, "missing.json"), "--workdir", wd], timeout=20)
            _, summ = self.find_summary(wd)
            self.check("invalid_replay_nonzero", cp.returncode != 0, "rc=%s" % cp.returncode)
            self.check("invalid_replay_no_summary", summ is None, "summary.json was written on failure")
        except Exception as e:
            self.check("invalid_replay_nonzero", False, repr(e))
            self.check("invalid_replay_no_summary", False, repr(e))

    def test_replay_style_discovery(self):
        discovery_jobs = [
            {"seed": "discover", "size": 512, "dur": 5, "input": "input-A"},
            {"seed": "discover", "size": 512, "dur": 5, "input": "input-A"},
            {"seed": "discover", "size": 512, "dur": 5, "input": "input-A"},
        ]
        accepted = None
        accepted_result = None
        for style in range(6):
            self.style = style
            try:
                res = self.run_scenario(discovery_jobs, parallel=1, timeout=12)
                if res["rc"] == 0 and isinstance(res["summary"], dict):
                    accepted = style
                    accepted_result = res
                    break
            except Exception:
                pass
        self.style = accepted
        self.check("replay_accepts_documented_scenario", accepted is not None, "no scenario schema variant accepted")
        if accepted is None:
            return

        res = accepted_result
        self.first_run = res
        self.first_summary = res["summary"]
        s = res["summary"]
        missing = [k for k in REQUIRED_SUMMARY if not isinstance(s, dict) or k not in s]
        self.check("summary_required_fields", len(missing) == 0, "missing=%s" % missing)
        ok_num = True
        for k in ("hit_ratio", "baseline_hit_ratio", "executions", "lock_wait_p95_ms",
                  "reshard_events", "eviction_events", "disk_peak_bytes", "corruptions_detected",
                  "migration_resume_count"):
            if not isinstance(s, dict) or k not in s:
                ok_num = False
                continue
            try:
                float(s[k])
            except Exception:
                ok_num = False
        self.check("summary_numeric_fields", ok_num, "non-numeric summary field")
        self.check("summary_shard_share_present", isinstance(s, dict) and "shard_share" in s, "missing shard_share")
        ok_out, why = self.check_outputs(res["workdir"], discovery_jobs, require_mode=True)
        self.check("replay_actual_output_content_and_mode", ok_out, why)

    def test_path_independence_and_hit_ratio(self):
        if self.style is None:
            self.check("path_independence_same_key", False, "replay unavailable")
            return
        shared_cache = os.path.join(self.tmp_root, "path_shared_cache")
        os.makedirs(shared_cache, exist_ok=True)
        jobs = [
            {"seed": "path-seed", "size": 2048, "dur": 8, "input": "logical-input-A"},
            {"seed": "path-seed", "size": 2048, "dur": 8, "input": "logical-input-A"},
        ]
        runs = []
        prev = None
        explicit_ok = False
        for i in range(8):
            wd = os.path.join(self.tmp_root, "absolute_checkout_%d_%s" % (i, "x" * (i + 1)))
            if i > 0 and not explicit_ok and prev is not None:
                try:
                    croot = prev.get("cache_root")
                    if croot and os.path.isdir(croot):
                        rel = os.path.relpath(croot, prev["workdir"])
                        if not rel.startswith("..") and rel != ".":
                            dst = os.path.join(wd, rel)
                            os.makedirs(os.path.dirname(dst), exist_ok=True)
                            shutil.copytree(croot, dst, dirs_exist_ok=True)
                except Exception:
                    pass
            res = self.run_scenario(jobs, parallel=1, cache_dir=shared_cache, workdir=wd, timeout=60)
            runs.append(res)
            if res["rc"] != 0 or not isinstance(res["summary"], dict):
                self.check("path_independence_run_%d" % i, False, "rc=%s stderr=%s" % (res["rc"], (res["stderr"] or "")[-200:]))
                return
            if i == 0:
                explicit_ok = self.cache_has_content(shared_cache)
                self.explicit_cache_working = explicit_ok
            prev = res

        total_exec = 0.0
        total_requests = 0.0
        baselines = []
        outputs_ok = True
        why = ""
        for r in runs:
            s = r["summary"]
            ex = self.summary_number(s, "executions", -1)
            if ex is None or ex < 0:
                outputs_ok = False
                why = "bad executions"
                break
            total_exec += ex
            total_requests += len(jobs)
            br = self.normalize_ratio(s.get("baseline_hit_ratio"))
            if br is None:
                outputs_ok = False
                why = "bad baseline_hit_ratio"
                break
            baselines.append(br * len(jobs))
            ok, w = self.check_outputs(r["workdir"], jobs, require_mode=True)
            if not ok:
                outputs_ok = False
                why = w
                break

        self.check("path_independence_all_runs_succeed", outputs_ok, why)
        self.check("global_key_ignores_absolute_workdir", abs(total_exec - 1.0) < 1e-6,
                   "expected exactly one cold execution across 8 absolute dirs, got %s" % total_exec)
        hit_ratio = 1.0 - (total_exec / max(total_requests, 1.0))
        self.check("duplicate_access_hit_ratio_at_least_80pct", hit_ratio >= 0.80, "hit_ratio=%s" % hit_ratio)
        baseline_avg = (sum(baselines) / max(total_requests, 1.0)) if baselines else 0.0
        self.check("hit_ratio_beats_v1_by_30_points", hit_ratio - baseline_avg >= 0.30,
                   "hit=%s baseline=%s" % (hit_ratio, baseline_avg))

        # Declared input digest must participate in the key.
        inp_jobs = [
            {"seed": "input-digest-test", "size": 256, "dur": 3, "input": "input-A"},
            {"seed": "input-digest-test", "size": 256, "dur": 3, "input": "input-B"},
            {"seed": "input-digest-test", "size": 256, "dur": 3, "input": "input-A"},
        ]
        res = self.run_scenario(inp_jobs, parallel=1, timeout=60)
        ex = self.summary_number(res.get("summary"), "executions", -1) if res.get("summary") else -1
        self.check("input_bytes_change_cache_key", res["rc"] == 0 and abs(ex - 2.0) < 1e-6,
                   "expected 2 misses for A,B,A, executions=%s rc=%s" % (ex, res["rc"]))
        ok, why = self.check_outputs(res["workdir"], inp_jobs, require_mode=True)
        self.check("input_digest_outputs_correct", ok, why)

    def find_marker_object(self, cache_root, marker):
        for p in self.cas_objects(cache_root):
            try:
                with open(p, "rb") as f:
                    if marker in f.read():
                        return p
            except Exception:
                pass
        return None

    def test_corruption_detection_and_recovery(self):
        if self.style is None:
            self.check("corrupt_object_rebuilds", False, "replay unavailable")
            return
        cache = os.path.join(self.tmp_root, "corrupt_cache")
        jobs = [
            {"seed": "corrupt", "size": 4096, "dur": 5, "input": "input-corrupt"},
            {"seed": "corrupt", "size": 4096, "dur": 5, "input": "input-corrupt"},
        ]
        warm = self.run_scenario(jobs, parallel=1, cache_dir=cache, timeout=60)
        croot = warm.get("cache_root")
        if warm["rc"] != 0 or not croot:
            self.check("corrupt_object_rebuilds", False, "warm run/cache root missing")
            return
        v0 = self.run_cli(["verify", "--cache", croot], timeout=60)
        self.check("verify_clean_cache", v0.returncode == 0, "rc=%s stderr=%s" % (v0.returncode, (v0.stderr or "")[-200:]))

        obj = self.find_marker_object(croot, b"CHECKER::corrupt::")
        if not obj:
            cas = self.cas_objects(croot)
            obj = max(cas, key=lambda p: os.path.getsize(p)) if cas else None
        if not obj:
            self.check("committed_cas_object_found", False, "no content-addressed object found")
            return
        self.check("committed_cas_object_found", True)

        # Flip a byte and force recovery through replay.
        try:
            with open(obj, "r+b") as f:
                sz = os.path.getsize(obj)
                pos = max(0, sz // 2)
                f.seek(pos)
                b = f.read(1)
                f.seek(pos)
                f.write(bytes([(b[0] if b else 0) ^ 0x5A]))
                f.flush()
                os.fsync(f.fileno())
        except Exception as e:
            self.check("committed_object_corruptible", False, repr(e))
            return
        self.check("committed_object_corruptible", True)

        rec = self.run_scenario(jobs, parallel=1, cache_dir=cache, workdir=warm["workdir"], timeout=60)
        if rec["rc"] != 0 or not isinstance(rec.get("summary"), dict):
            self.check("corruption_recovery_run", False, "rc=%s stderr=%s" % (rec["rc"], (rec["stderr"] or "")[-200:]))
            return
        self.check("corruption_recovery_run", True)
        s = rec["summary"]
        cd = self.summary_number(s, "corruptions_detected", 0)
        self.check("corruptions_detected_increases", cd is not None and cd >= 1.0,
                   "corruptions_detected=%s" % cd)
        ex = self.summary_number(s, "executions", 0)
        self.check("corrupt_object_triggers_rebuild", ex is not None and ex >= 1.0,
                   "executions=%s" % ex)
        ok, why = self.check_outputs(rec["workdir"], jobs, require_mode=True)
        self.check("corrupt_object_no_bad_bytes_returned", ok, why)
        qfiles = self.quarantine_files(rec["cache_root"] or croot)
        self.check("corrupt_object_isolated", len(qfiles) >= 1, "no quarantine/corrupt artifact found")

        # Truncation must be detected by verify or by the next recovery.
        obj2 = self.find_marker_object(rec["cache_root"] or croot, b"CHECKER::corrupt::")
        if not obj2:
            cas = self.cas_objects(rec["cache_root"] or croot)
            obj2 = max(cas, key=lambda p: os.path.getsize(p)) if cas else None
        if obj2:
            try:
                with open(obj2, "r+b") as f:
                    f.truncate(max(1, os.path.getsize(obj2) // 3))
            except Exception:
                pass
            vc = self.run_cli(["verify", "--cache", rec["cache_root"] or croot], timeout=60)
            detected_verify = (vc.returncode != 0) or any(
                k in ((vc.stderr or "") + (vc.stdout or "")).lower()
                for k in ("corrupt", "checksum", "digest", "mismatch", "quarantine", "invalid")
            )
            rep2 = self.run_scenario(jobs, parallel=1, cache_dir=cache, workdir=warm["workdir"], timeout=60)
            ok2 = rep2["rc"] == 0 and self.check_outputs(rep2["workdir"], jobs, require_mode=True)[0]
            self.check("truncated_object_detected_and_rebuilt", detected_verify or (rep2["rc"] == 0 and ok2),
                       "verify_rc=%s replay_rc=%s" % (vc.returncode, rep2["rc"]))
            self.check("truncated_object_output_correct", ok2, "")

    def test_crash_safety(self):
        if self.style is None:
            self.check("sigkill_recovery_no_half_hit", False, "replay unavailable")
            return
        jobs = [
            {"seed": "crash-%d" % (i % 3), "size": 200000, "dur": 120, "input": "input-crash"}
            for i in range(6)
        ]
        delays = [0.12, 0.35, 0.60]
        all_ok = True
        why = ""
        for idx, delay in enumerate(delays):
            cache = os.path.join(self.tmp_root, "crash_cache_%d" % idx)
            wd = os.path.join(self.tmp_root, "crash_wd_%d" % idx)
            proc, wd2, cdir, spath = self.launch_scenario(jobs, parallel=2, cache_dir=cache, workdir=wd, timeout=60)
            time.sleep(delay)
            try:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                pass
            try:
                proc.communicate(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            retry = self.run_scenario(jobs, parallel=2, cache_dir=cache, workdir=wd, timeout=90)
            if retry["rc"] != 0:
                all_ok = False
                why = "retry rc=%s stderr=%s" % (retry["rc"], (retry["stderr"] or "")[-200:])
                break
            ok, w = self.check_outputs(wd, jobs, require_mode=True)
            if not ok:
                all_ok = False
                why = w
                break
            croot = retry.get("cache_root")
            if croot:
                vp = self.run_cli(["verify", "--cache", croot], timeout=60)
                if vp.returncode != 0:
                    all_ok = False
                    why = "verify after crash rc=%s" % vp.returncode
                    break
        self.check("sigkill_recovery_no_half_hit", all_ok, why)

    def test_concurrency(self):
        if self.style is None:
            self.check("sixteen_parallel_correct_and_no_global_lock", False, "replay unavailable")
            return
        jobs = []
        for i in range(8):
            jobs.append({"seed": "same-key", "size": 4096, "dur": 300, "input": "input-concurrent"})
        for i in range(8):
            jobs.append({"seed": "unique-%d" % i, "size": 4096, "dur": 300, "input": "input-concurrent-%d" % i})
        cache = os.path.join(self.tmp_root, "concurrency_cache")
        res = self.run_scenario(jobs, parallel=16, cache_dir=cache, timeout=90)
        self.check("sixteen_parallel_run_succeeds", res["rc"] == 0, "rc=%s stderr=%s" % (res["rc"], (res["stderr"] or "")[-200:]))
        if res["rc"] == 0 and isinstance(res.get("summary"), dict):
            ex = self.summary_number(res["summary"], "executions", -1)
            self.check("concurrent_executions_bounded", ex is not None and 8.0 <= ex <= 16.0, "executions=%s" % ex)
            lw = self.summary_number(res["summary"], "lock_wait_p95_ms", -1)
            self.check("concurrent_lock_wait_finite", lw is not None and lw >= 0.0, "lock_wait_p95_ms=%s" % lw)
            self.check("no_global_build_lock", res["elapsed"] < 3.5,
                       "16 parallel 300ms builds took %.3fs (serial baseline >=4.8s)" % res["elapsed"])
            ok, why = self.check_outputs(res["workdir"], jobs, require_mode=True)
            self.check("concurrent_all_outputs_correct", ok, why)
            croot = res.get("cache_root")
            if croot:
                vp = self.run_cli(["verify", "--cache", croot], timeout=60)
                self.check("concurrent_cache_verify", vp.returncode == 0, "rc=%s" % vp.returncode)
                cas_count = len(self.cas_objects(croot))
                self.check("concurrent_no_partial_objects", cas_count >= 9, "cas_objects=%s" % cas_count)
        else:
            self.check("concurrent_executions_bounded", False, "no summary")
            self.check("concurrent_lock_wait_finite", False, "no summary")
            self.check("no_global_build_lock", False, "run failed")
            self.check("concurrent_all_outputs_correct", False, "run failed")
            self.check("concurrent_cache_verify", False, "run failed")
            self.check("concurrent_no_partial_objects", False, "run failed")

        # Kill/expire holder, let another process continue, then resume old holder.
        self.test_lease_expiry_and_stale_holder()

    def test_lease_expiry_and_stale_holder(self):
        if self.style is None:
            self.check("lease_expiry_allows_other_builder", False, "replay unavailable")
            return
        jobs = [
            {"seed": "lease-key", "size": 2048, "dur": 1500, "input": "input-lease"},
            {"seed": "lease-key", "size": 2048, "dur": 1500, "input": "input-lease"},
        ]
        extra = {
            "lease_ttl_ms": 300,
            "lease_timeout_ms": 300,
            "lock_lease_ms": 300,
            "lock_timeout_ms": 300,
            "singleflight_timeout_ms": 300,
        }
        cache = os.path.join(self.tmp_root, "lease_cache")
        wd_a = os.path.join(self.tmp_root, "lease_wd_a")
        proc_a, _, _, _ = self.launch_scenario(jobs, parallel=2, cache_dir=cache, workdir=wd_a, extra=extra, timeout=60)
        stopped = []
        try:
            time.sleep(0.35)
            for _ in range(10):
                stopped = self.stop_descendants(proc_a.pid)
                if stopped:
                    break
                time.sleep(0.08)
            time.sleep(0.55)

            wd_b = os.path.join(self.tmp_root, "lease_wd_b")
            os.makedirs(wd_b, exist_ok=True)
            croot_a = self.find_cache_root(wd_a, cache)
            if croot_a and not self.cache_has_content(cache):
                try:
                    rel = os.path.relpath(croot_a, wd_a)
                    if not rel.startswith("..") and rel != ".":
                        dst = os.path.join(wd_b, rel)
                        os.makedirs(os.path.dirname(dst), exist_ok=True)
                        if not os.path.exists(dst):
                            os.symlink(croot_a, dst)
                except Exception:
                    pass
            res_b = self.run_scenario(jobs, parallel=2, cache_dir=cache, workdir=wd_b, extra=extra, timeout=12)
            b_finished = (res_b["rc"] == 0 and isinstance(res_b.get("summary"), dict))
        except Exception:
            b_finished = False
            res_b = None
        finally:
            self.cont_pids(stopped)
            rc_a, out_a, err_a = self.finish_proc(proc_a, timeout=20)

        self.check("lease_old_holder_does_not_deadlock", rc_a == 0, "old holder rc=%s err=%s" % (rc_a, (err_a or "")[-200:]))
        self.check("lease_expiry_allows_other_builder", b_finished, "second builder did not finish after lease expiry")
        if b_finished:
            croot = res_b.get("cache_root") or self.find_cache_root(res_b["workdir"], cache)
            if croot:
                vp = self.run_cli(["verify", "--cache", croot], timeout=60)
                self.check("stale_submit_leaves_cache_valid", vp.returncode == 0, "verify rc=%s" % vp.returncode)
            else:
                self.check("stale_submit_leaves_cache_valid", False, "cache root missing")
        else:
            self.check("stale_submit_leaves_cache_valid", False, "second builder failed")

    def test_resharding(self):
        if self.style is None:
            self.check("online_reshard_triggered", False, "replay unavailable")
            return
        old_jobs = [{"seed": "rs-old-%d" % i, "size": 512, "dur": 3, "input": "input-rs-old"} for i in range(64)]
        new_jobs = [{"seed": "rs-new-%d" % i, "size": 512, "dur": 8, "input": "input-rs-new"} for i in range(64)]
        main_jobs = old_jobs + new_jobs
        common = {
            "lock_wait_threshold_ms": 1,
            "reshard_threshold_ms": 1,
            "contention_threshold_ms": 1,
            "cooldown_ms": 80,
            "cooldown_seconds": 0.08,
        }
        base_extra = dict(common)
        base_extra.update({"max_shards": 1, "reshard_enabled": False, "shard_count": 1, "initial_shards": 1})
        en_extra = dict(common)
        en_extra.update({
            "max_shards": 4,
            "initial_shards": 1,
            "shard_count": 1,
            "shard_max_share": 0.8,
            "max_shard_share": 0.8,
            "reshard_enabled": True,
        })

        base_cache = os.path.join(self.tmp_root, "reshard_base_cache")
        self.run_scenario(old_jobs, parallel=1, cache_dir=base_cache, extra=base_extra, timeout=120)
        base_main = self.run_scenario(main_jobs, parallel=32, cache_dir=base_cache, extra=base_extra, timeout=180)
        if base_main["rc"] != 0 or not isinstance(base_main.get("summary"), dict):
            self.check("single_shard_baseline_runs", False, "rc=%s" % base_main["rc"])
            return
        self.check("single_shard_baseline_runs", True)
        base_p95 = self.summary_number(base_main["summary"], "lock_wait_p95_ms", -1)

        en_cache = os.path.join(self.tmp_root, "reshard_enabled_cache")
        self.run_scenario(old_jobs, parallel=1, cache_dir=en_cache, extra=en_extra, timeout=120)
        en_main = self.run_scenario(main_jobs, parallel=32, cache_dir=en_cache, extra=en_extra, timeout=180)
        if en_main["rc"] != 0 or not isinstance(en_main.get("summary"), dict):
            self.check("reshard_enabled_run", False, "rc=%s stderr=%s" % (en_main["rc"], (en_main["stderr"] or "")[-200:]))
            return
        self.check("reshard_enabled_run", True)
        s = en_main["summary"]
        ev = self.summary_number(s, "reshard_events", 0)
        self.check("online_reshard_triggered", ev is not None and ev >= 1, "reshard_events=%s" % ev)
        self.check("reshard_respects_max_shards", ev is not None and ev <= 3, "reshard_events=%s max_shards=4" % ev)
        shares = self.shard_shares(s.get("shard_share"))
        nonzero = [x for x in shares if x > 1e-9]
        self.check("new_writes_distributed_across_shards", len(nonzero) >= 2, "shard_share=%s" % s.get("shard_share"))
        self.check("shard_share_below_scenario_limit", bool(nonzero) and max(nonzero) <= 0.8 + 1e-6,
                   "max share=%s" % (max(nonzero) if nonzero else None))
        en_p95 = self.summary_number(s, "lock_wait_p95_ms", 0)
        self.check("reshard_lock_wait_p95_drops_50pct", base_p95 is not None and base_p95 > 0 and en_p95 is not None and en_p95 <= base_p95 * 0.5 + 1e-6,
                   "baseline=%s enabled=%s" % (base_p95, en_p95))
        hit_ratio = self.normalize_ratio(s.get("hit_ratio"))
        self.check("old_entries_hit_during_reshard", hit_ratio is not None and hit_ratio > 0.0,
                   "hit_ratio=%s" % hit_ratio)

        croot = en_main.get("cache_root")
        if croot:
            rs0 = self.run_cli(["route", "--cache", croot, "show"], timeout=60)
            self.check("route_show_after_reshard", rs0.returncode == 0, "rc=%s" % rs0.returncode)
            v_before, sh_before = self.extract_route_info((rs0.stdout or "") + "\n" + (rs0.stderr or ""))
            stable_jobs = [{"seed": "rs-old-%d" % (i % 16), "size": 512, "dur": 3, "input": "input-rs-old"} for i in range(12)]
            stable = self.run_scenario(stable_jobs, parallel=1, cache_dir=en_cache, workdir=en_main["workdir"], extra=en_extra, timeout=90)
            stable_ev = self.summary_number(stable.get("summary"), "reshard_events", 0) if stable.get("summary") else -1
            self.check("stable_load_no_further_reshard", stable["rc"] == 0 and stable_ev == 0,
                       "rc=%s reshard_events=%s" % (stable["rc"], stable_ev))
            rs1 = self.run_cli(["route", "--cache", croot, "show"], timeout=60)
            v_after, sh_after = self.extract_route_info((rs1.stdout or "") + "\n" + (rs1.stderr or ""))
            self.check("stable_load_no_route_move",
                       rs1.returncode == 0 and ((v_before is None or v_after is None) or v_before == v_after),
                       "version before=%s after=%s" % (v_before, v_after))
        else:
            self.check("route_show_after_reshard", False, "cache root missing")
            self.check("stable_load_no_further_reshard", False, "cache root missing")
            self.check("stable_load_no_route_move", False, "cache root missing")

        # Kill during reshard and rerun.
        crash_cache = os.path.join(self.tmp_root, "reshard_crash_cache")
        crash_wd = os.path.join(self.tmp_root, "reshard_crash_wd")
        crash_jobs = [{"seed": "rs-crash-%d" % i, "size": 512, "dur": 8, "input": "input-rs-crash"} for i in range(96)]
        proc, _, _, _ = self.launch_scenario(crash_jobs, parallel=32, cache_dir=crash_cache, workdir=crash_wd, extra=en_extra, timeout=120)
        time.sleep(0.25)
        try:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            pass
        try:
            proc.communicate(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        retry = self.run_scenario(crash_jobs, parallel=32, cache_dir=crash_cache, workdir=crash_wd, extra=en_extra, timeout=180)
        ok = retry["rc"] == 0 and self.check_outputs(crash_wd, crash_jobs, require_mode=True)[0]
        croot2 = retry.get("cache_root")
        vp = self.run_cli(["verify", "--cache", croot2], timeout=60) if croot2 else None
        self.check("kill_during_reshard_retry_succeeds", ok and vp is not None and vp.returncode == 0,
                   "rc=%s verify=%s" % (retry["rc"], vp.returncode if vp else None))
        if croot2:
            self.check("kill_during_reshard_no_entry_loss", len(self.cas_objects(croot2)) >= 48,
                       "cas objects=%s" % len(self.cas_objects(croot2)))

    def test_quota_eviction(self):
        if self.style is None:
            self.check("quota_peak_within_limit", False, "replay unavailable")
            return
        hot = [{"seed": "hot-%d" % i, "size": 8192, "dur": 60, "input": "input-hot"} for i in range(4)]
        jobs = list(hot)
        cold_index = 0
        for r in range(10):
            for h in hot:
                jobs.append(dict(h))
            if r < 6:
                jobs.append({"seed": "cold-%d" % cold_index, "size": 200000, "dur": 3, "input": "input-cold-%d" % cold_index})
                cold_index += 1
                jobs.append({"seed": "cold-%d" % cold_index, "size": 200000, "dur": 3, "input": "input-cold-%d" % cold_index})
                cold_index += 1
        before_final_index = len(jobs)
        jobs.append({"seed": "after_restore", "size": 100000, "dur": 10, "input": "input-restore"})
        jobs.append({"seed": "after_restore", "size": 100000, "dur": 10, "input": "input-restore"})
        extra = {
            "quota_bytes": 1000000,
            "disk_quota_bytes": 1000000,
            "cache_quota_bytes": 1000000,
            "quota": 1000000,
            "quota_schedule": [{"after_requests": before_final_index, "quota_bytes": 3000000}],
            "quota_changes": [{"at": before_final_index, "quota_bytes": 3000000}],
            "admission_hysteresis_bytes": 100000,
        }
        cache = os.path.join(self.tmp_root, "quota_cache")
        res = self.run_scenario(jobs, parallel=1, cache_dir=cache, extra=extra, timeout=180)
        if res["rc"] != 0 or not isinstance(res.get("summary"), dict):
            self.check("quota_scenario_succeeds", False, "rc=%s stderr=%s" % (res["rc"], (res["stderr"] or "")[-200:]))
            return
        self.check("quota_scenario_succeeds", True)
        s = res["summary"]
        peak = self.summary_number(s, "disk_peak_bytes", -1)
        self.check("quota_peak_within_limit", peak is not None and peak <= 1200000,
                   "disk_peak_bytes=%s initial_quota=1000000" % peak)
        evic = self.summary_number(s, "eviction_events", 0)
        self.check("quota_evictions_occurred", evic is not None and evic >= 1, "eviction_events=%s" % evic)
        ex = self.summary_number(s, "executions", -1)
        # 4 initial hot misses + up to 6 hot misses (>=85% availability of 40 accesses)
        # + 12 one-shot cold builds + 1 post-restore admission/build.
        self.check("hot_objects_availability_at_least_85pct", ex is not None and ex <= 23.0,
                   "executions=%s expected<=23 (hot-protection bound)" % ex)
        ok, why = self.check_outputs(res["workdir"], jobs, require_mode=True)
        self.check("quota_rejected_build_still_returns_correct_output", ok, why)
        croot = res.get("cache_root")
        if croot:
            restored = self.find_marker_object(croot, b"CHECKER::after_restore::")
            self.check("admission_resumes_after_space_recovery", restored is not None,
                       "post-recovery object not admitted to cache")
        else:
            self.check("admission_resumes_after_space_recovery", False, "cache root missing")
        # Eviction evidence records.
        records, keysets = self.collect_text_records([croot, res["workdir"]])
        found_ev = False
        for ks in keysets:
            joined = " ".join(sorted(ks))
            if any(w in joined for w in ("evict", "eviction", "policy", "decision")):
                has_value = any(w in joined for w in ("value", "cost", "reconstruct", "benefit", "score"))
                has_size = any(w in joined for w in ("size", "bytes", "occup", "usage"))
                has_lease = any(w in joined for w in ("lease", "in_use", "pinned", "protected", "ref"))
                if has_value and has_size and has_lease:
                    found_ev = True
                    break
        if not found_ev:
            for line in records:
                if "evict" in line or "淘汰" in line:
                    has_value = any(w in line for w in ("value", "cost", "reconstruct", "价值", "成本", "score"))
                    has_size = any(w in line for w in ("size", "bytes", "占用", "大小"))
                    has_lease = any(w in line for w in ("lease", "租约", "in_use", "protected", "保护"))
                    if has_value and has_size and has_lease:
                        found_ev = True
                        break
        self.check("eviction_records_include_value_size_lease", found_ev,
                   "no eviction decision record with value/size/lease evidence")

    def test_gc_during_restore_and_gc_kill(self):
        if self.style is None:
            self.check("gc_during_restore_preserves_object", False, "replay unavailable")
            return
        seed = "gcbig"
        size = 1000000
        warm_jobs = [
            {"seed": seed, "size": size, "dur": 20, "input": "input-gcbig"},
            {"seed": seed, "size": size, "dur": 20, "input": "input-gcbig"},
        ]
        cache = os.path.join(self.tmp_root, "gc_cache")
        warm = self.run_scenario(warm_jobs, parallel=1, cache_dir=cache, timeout=120)
        croot = warm.get("cache_root")
        if warm["rc"] != 0 or not croot:
            self.check("gc_during_restore_preserves_object", False, "warm run failed")
            return
        hit_jobs = [{"seed": seed, "size": size, "dur": 5, "input": "input-gcbig"} for _ in range(24)]
        proc, wd, cdir, spath = self.launch_scenario(hit_jobs, parallel=8, cache_dir=cache, workdir=os.path.join(self.tmp_root, "gc_restore_wd"), timeout=120)
        gc_rcs = []
        start = time.monotonic()
        while proc.poll() is None and time.monotonic() - start < 20 and len(gc_rcs) < 6:
            try:
                cp = self.run_cli(["gc", "--cache", croot], timeout=30)
                gc_rcs.append(cp.returncode)
            except Exception:
                gc_rcs.append(-1)
            time.sleep(0.03)
        rc, out, err = self.finish_proc(proc, timeout=120)
        ok_out, why = self.check_outputs(wd, hit_jobs, require_mode=True)
        vp = self.run_cli(["verify", "--cache", croot], timeout=60)
        self.check("gc_during_restore_preserves_object",
                   rc == 0 and ok_out and vp.returncode == 0 and all(x == 0 for x in gc_rcs),
                   "replay_rc=%s gc=%s verify=%s output=%s" % (rc, gc_rcs, vp.returncode, why))
        obj = self.find_marker_object(croot, b"CHECKER::gcbig::")
        valid_obj = False
        if obj:
            m = HEX64_RE.search(os.path.basename(obj))
            valid_obj = bool(m and self.sha256_file(obj).lower() == m.group(1).lower())
        self.check("gc_leased_object_content_digest_valid", valid_obj, "object missing or digest mismatch")

        # After lease release, a normal GC + verify must remain consistent.
        gc_after = self.run_cli(["gc", "--cache", croot], timeout=60)
        ver_after = self.run_cli(["verify", "--cache", croot], timeout=60)
        self.check("gc_after_lease_release_consistent", gc_after.returncode == 0 and ver_after.returncode == 0,
                   "gc=%s verify=%s" % (gc_after.returncode, ver_after.returncode))

        # Kill GC in the middle; a later check must not see dangling references.
        p_gc = self.spawn_cli(["gc", "--cache", croot], cwd=self.workspace)
        time.sleep(0.01)
        try:
            if p_gc.poll() is None:
                os.killpg(p_gc.pid, signal.SIGKILL)
        except Exception:
            pass
        try:
            p_gc.communicate(timeout=5)
        except Exception:
            try:
                p_gc.kill()
            except Exception:
                pass
        ver_kill = self.run_cli(["verify", "--cache", croot], timeout=60)
        gc_retry = self.run_cli(["gc", "--cache", croot], timeout=60)
        ver_retry = self.run_cli(["verify", "--cache", croot], timeout=60)
        self.check("killed_gc_no_dangling_references",
                   ver_kill.returncode == 0 and gc_retry.returncode == 0 and ver_retry.returncode == 0,
                   "verify_after_kill=%s gc_retry=%s verify_retry=%s" %
                   (ver_kill.returncode, gc_retry.returncode, ver_retry.returncode))

    def make_tar_bytes(self, files):
        bio = io.BytesIO()
        with tarfile.open(fileobj=bio, mode="w") as tf:
            for name, data, mode in files:
                ti = tarfile.TarInfo(name=name)
                ti.size = len(data)
                ti.mode = mode
                ti.mtime = 0
                ti.uid = 0
                ti.gid = 0
                tf.addfile(ti, io.BytesIO(data))
        return bio.getvalue()

    def v1_key_forms(self, workspace, command):
        forms = [
            workspace + command,
            workspace + "\0" + command,
            workspace + "\n" + command,
            command + workspace,
            workspace + "|" + command,
            workspace + ":" + command,
            json.dumps({"workspace": workspace, "command": command}, sort_keys=True, separators=(",", ":")),
            json.dumps([workspace, command], separators=(",", ":")),
        ]
        out = []
        for s in forms:
            h = hashlib.sha256(s.encode("utf-8")).hexdigest()
            if h not in out:
                out.append(h)
        return out

    def create_v1_fixture(self, root, num_extra=50):
        os.makedirs(root, exist_ok=True)
        ws = os.path.join(self.tmp_root, "legacy_workspace")
        os.makedirs(ws, exist_ok=True)
        command = "python3 build.py --input src.txt"
        index_entries = []
        primary_keys = self.v1_key_forms(ws, command)
        payload_primary = b"V1-VALID-PRIMARY-DATA"

        def add_entry(key, payload, valid=True, tag=""):
            tb = self.make_tar_bytes([("out.bin", payload, 0o755)])
            path = os.path.join(root, key + ".tar")
            if valid:
                data = tb
            elif tag == "trunc":
                data = tb[:max(1, min(len(tb) // 2, 200))]
            else:
                data = bytearray(tb)
                pos = min(120, max(1, len(data) // 3))
                data[pos] ^= 0xFF
                data = bytes(data)
            with open(path, "wb") as f:
                f.write(data)
            meta = {
                "key": key,
                "workspace": ws,
                "command": command,
                "archive": key + ".tar",
                "outputs": ["out.bin"],
                "created_at": 0,
            }
            with open(os.path.join(root, key + ".json"), "w", encoding="utf-8") as f:
                json.dump(meta, f)
            with open(os.path.join(root, key + ".lock"), "wb") as f:
                f.write(b"")
            index_entries.append(meta)
            return path

        for k in primary_keys:
            add_entry(k, payload_primary, True)
        for i in range(num_extra):
            key = hashlib.sha256(("legacy-%d" % i).encode()).hexdigest()
            add_entry(key, ("V1-VALID-%04d" % i).encode(), True)
        trunc_key = hashlib.sha256(b"legacy-truncated").hexdigest()
        corrupt_key = hashlib.sha256(b"legacy-corrupt").hexdigest()
        trunc_path = add_entry(trunc_key, b"V1-TRUNCATED-DATA", False, "trunc")
        corrupt_path = add_entry(corrupt_key, b"V1-CORRUPT-DATA", False, "corrupt")
        index = {"version": 1, "entries": index_entries, "workspace": ws, "command": command}
        with open(os.path.join(root, "index.json"), "w", encoding="utf-8") as f:
            json.dump(index, f)
        return {
            "root": root,
            "workspace": ws,
            "command": command,
            "primary_keys": primary_keys,
            "valid_count": len(primary_keys) + num_extra,
            "quarantine_expected": 2,
            "trunc_path": trunc_path,
            "corrupt_path": corrupt_path,
        }

    def snapshot_cas_quarantine(self, root):
        cas = sorted(self.sha256_file(p) for p in self.cas_objects(root))
        q = sorted(self.sha256_file(p) for p in self.quarantine_files(root))
        return cas, q

    def test_migration(self):
        try:
            cache = os.path.join(self.tmp_root, "migration_cache")
            fixture = self.create_v1_fixture(cache, num_extra=50)
            original_tar_hashes = set()
            for p in self.walk_files(cache):
                if p.endswith(".tar") and os.path.basename(p) != os.path.basename(fixture["trunc_path"]) and os.path.basename(p) != os.path.basename(fixture["corrupt_path"]):
                    original_tar_hashes.add(self.sha256_file(p))

            m1 = self.run_cli(["migrate", "--cache", cache, "--to", "2"], timeout=180)
            self.check("migration_first_run_succeeds", m1.returncode == 0,
                       "rc=%s stderr=%s" % (m1.returncode, (m1.stderr or "")[-300:]))
            if m1.returncode != 0:
                return
            self.cache_roots.add(cache)
            snap1 = self.snapshot_cas_quarantine(cache)
            self.check("migration_creates_cas_objects", len(snap1[0]) >= max(10, fixture["valid_count"] * 8 // 10),
                       "cas objects=%s expected~%s" % (len(snap1[0]), fixture["valid_count"]))
            qfiles1 = self.quarantine_files(cache)
            self.check("migration_isolates_truncated_and_corrupt", len(qfiles1) >= 2,
                       "quarantine files=%s" % len(qfiles1))
            vp1 = self.run_cli(["verify", "--cache", cache], timeout=120)
            self.check("migration_verify_passes", vp1.returncode == 0,
                       "rc=%s stderr=%s" % (vp1.returncode, (vp1.stderr or "")[-200:]))

            # Compatibility lookup for the legacy workspace key.
            found_old_key = False
            key_set = set(fixture["primary_keys"])
            for p in self.walk_files(cache):
                if p.endswith(".tar"):
                    continue
                low = p.lower()
                if any(k in low for k in ("backup", "v1_orig", "legacy_backup")):
                    continue
                try:
                    if os.path.getsize(p) > 2 * 1024 * 1024:
                        continue
                    with open(p, "rb") as f:
                        raw = f.read()
                    txt = raw.decode("utf-8", "ignore").lower()
                    if any(k in txt for k in key_set):
                        found_old_key = True
                        break
                except Exception:
                    pass
            self.check("migration_builds_v1_compat_key_index", found_old_key,
                       "no non-backup metadata contains an old v1 key")

            # v1 originals/backup remain readable and byte-identical.
            current_hashes = set()
            for p in self.walk_files(cache):
                if p.endswith(".tar"):
                    try:
                        current_hashes.add(self.sha256_file(p))
                    except Exception:
                        pass
            self.check("migration_preserves_v1_backup_readable",
                       len(original_tar_hashes & current_hashes) >= min(5, len(original_tar_hashes)),
                       "original tar hashes preserved=%s/%s" %
                       (len(original_tar_hashes & current_hashes), len(original_tar_hashes)))

            # Second migration must be idempotent.
            m2 = self.run_cli(["migrate", "--cache", cache, "--to", "2"], timeout=180)
            snap2 = self.snapshot_cas_quarantine(cache)
            self.check("migration_second_run_succeeds", m2.returncode == 0,
                       "rc=%s stderr=%s" % (m2.returncode, (m2.stderr or "")[-200:]))
            self.check("migration_idempotent_cas_and_quarantine", snap1 == snap2,
                       "cas/quarantine changed across second migration")
            vp2 = self.run_cli(["verify", "--cache", cache], timeout=120)
            self.check("migration_verify_after_second_run", vp2.returncode == 0,
                       "rc=%s" % vp2.returncode)

            # Interrupt migration and resume.
            cache2 = os.path.join(self.tmp_root, "migration_resume_cache")
            self.create_v1_fixture(cache2, num_extra=120)
            p = self.spawn_cli(["migrate", "--cache", cache2, "--to", "2"], cwd=self.workspace)
            time.sleep(0.03)
            try:
                if p.poll() is None:
                    os.killpg(p.pid, signal.SIGKILL)
            except Exception:
                pass
            try:
                p.communicate(timeout=5)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
            mr = self.run_cli(["migrate", "--cache", cache2, "--to", "2"], timeout=240)
            vr = self.run_cli(["verify", "--cache", cache2], timeout=120) if mr.returncode == 0 else None
            self.check("migration_survives_interruption_and_resumes",
                       mr.returncode == 0 and vr is not None and vr.returncode == 0,
                       "resume_rc=%s verify=%s" % (mr.returncode, vr.returncode if vr else None))
            if mr.returncode == 0:
                self.check("migration_resume_no_object_loss", len(self.cas_objects(cache2)) >= 80,
                           "cas objects=%s" % len(self.cas_objects(cache2)))

            # Maintenance CLI on migrated cache.
            vpm = self.run_cli(["verify", "--cache", cache], timeout=120)
            self.check("maintenance_verify_rc0", vpm.returncode == 0, "rc=%s" % vpm.returncode)
            gcm = self.run_cli(["gc", "--cache", cache], timeout=120)
            vpg = self.run_cli(["verify", "--cache", cache], timeout=120)
            self.check("maintenance_gc_safe", gcm.returncode == 0 and vpg.returncode == 0,
                       "gc=%s verify=%s" % (gcm.returncode, vpg.returncode))
            rs0 = self.run_cli(["route", "--cache", cache, "show"], timeout=60)
            txt0 = (rs0.stdout or "") + "\n" + (rs0.stderr or "")
            v0, sh0 = self.extract_route_info(txt0)
            self.check("maintenance_route_show", rs0.returncode == 0 and bool(txt0.strip()) and
                       (("version" in txt0.lower()) or v0 is not None) and
                       (("shard" in txt0.lower()) or sh0 is not None),
                       "rc=%s output=%s" % (rs0.returncode, txt0[:200]))
            rb = self.run_cli(["route", "--cache", cache, "rebalance"], timeout=120)
            rs1 = self.run_cli(["route", "--cache", cache, "show"], timeout=60)
            txt1 = (rs1.stdout or "") + "\n" + (rs1.stderr or "")
            v1, sh1 = self.extract_route_info(txt1)
            self.check("maintenance_route_rebalance_stable",
                       rb.returncode == 0 and rs1.returncode == 0 and
                       ((v0 is None or v1 is None) or v0 == v1) and
                       ((sh0 is None or sh1 is None) or sh0 == sh1),
                       "rebalance_rc=%s before=%s/%s after=%s/%s" % (rb.returncode, v0, sh0, v1, sh1))
            self.check("v1_backup_still_present_after_gc",
                       len(original_tar_hashes & set(self.sha256_file(p) for p in self.walk_files(cache) if p.endswith(".tar"))) >= min(5, len(original_tar_hashes)),
                       "v1 backup lost after gc")
        except Exception as e:
            self.check("migration_section_no_exception", False, repr(e))

    def test_persistent_metrics_and_decisions(self):
        try:
            roots = list(self.cache_roots) + list(self.metrics_workdirs)
            records, keysets = self.collect_text_records(roots)
            metric_terms = ("hit_ratio", "executions", "lock_wait", "disk", "corruptions", "eviction")
            best_hits = 0
            for line in records:
                hits = sum(1 for t in metric_terms if t in line)
                if hits > best_hits:
                    best_hits = hits
            for ks in keysets:
                joined = " ".join(sorted(ks))
                hits = sum(1 for t in metric_terms if t in joined)
                if hits > best_hits:
                    best_hits = hits
            self.check("persistent_runtime_metrics_recorded", best_hits >= 3,
                       "no persistent non-summary record had >=3 metric fields")

            decision_found = False
            for line in records:
                if any(k in line for k in ("reshard", "split", "evict", "admission", "degrad", "route")):
                    has_number = bool(re.search(r"\d", line))
                    has_basis = any(k in line for k in ("threshold", "p95", "wait", "quota", "value", "cost",
                                                       "reason", "evidence", "basis", "lease", "size", "budget"))
                    if has_number and has_basis:
                        decision_found = True
                        break
            if not decision_found:
                for ks in keysets:
                    joined = " ".join(sorted(ks))
                    if any(k in joined for k in ("reshard", "evict", "admission", "decision", "route")):
                        nums = any(any(ch.isdigit() for ch in k) for k in joined)
                        basis = any(k in joined for k in ("threshold", "p95", "wait", "quota", "value",
                                                          "cost", "reason", "evidence", "lease", "size"))
                        if nums and basis:
                            decision_found = True
                            break
            self.check("controller_decisions_have_data_basis", decision_found,
                       "no machine-readable/logged decision with numeric evidence")
        except Exception as e:
            self.check("persistent_runtime_metrics_recorded", False, repr(e))
            self.check("controller_decisions_have_data_basis", False, repr(e))

    def run_all(self):
        self.test_import_and_cli_errors()
        self.test_replay_style_discovery()
        if self.style is not None:
            self.test_path_independence_and_hit_ratio()
            self.test_corruption_detection_and_recovery()
            self.test_crash_safety()
            self.test_concurrency()
            self.test_resharding()
            self.test_quota_eviction()
            self.test_gc_during_restore_and_gc_kill()
        else:
            for name in (
                "path_independence_all_runs_succeed",
                "global_key_ignores_absolute_workdir",
                "duplicate_access_hit_ratio_at_least_80pct",
                "hit_ratio_beats_v1_by_30_points",
                "corrupt_object_rebuilds",
                "sigkill_recovery_no_half_hit",
                "sixteen_parallel_correct_and_no_global_lock",
                "online_reshard_triggered",
                "quota_peak_within_limit",
                "gc_during_restore_preserves_object",
            ):
                self.check(name, False, "replay unavailable")
        self.test_migration()
        self.test_persistent_metrics_and_decisions()

    def result(self):
        return {
            "pass": len(self.failures) == 0,
            "checks": self.checks,
            "failures": self.failures,
        }


def main():
    checker = None
    try:
        if len(sys.argv) != 2:
            out = {
                "pass": False,
                "checks": [{"name": "argument_count", "pass": False}],
                "failures": ["usage: python3 check.py <workspace_dir>"],
            }
            print(json.dumps(out, ensure_ascii=True, separators=(",", ":")))
            sys.exit(1)
        workspace = os.path.abspath(sys.argv[1])
        if not os.path.isdir(workspace):
            out = {
                "pass": False,
                "checks": [{"name": "workspace_exists", "pass": False}],
                "failures": ["workspace directory does not exist: " + workspace],
            }
            print(json.dumps(out, ensure_ascii=True, separators=(",", ":")))
            sys.exit(1)
        checker = Checker(workspace)
        checker.run_all()
    except Exception as e:
        if checker is None:
            out = {
                "pass": False,
                "checks": [{"name": "checker_exception", "pass": False}],
                "failures": [repr(e)],
            }
        else:
            checker.check("checker_fatal_exception", False, repr(e))
            out = checker.result()
        print(json.dumps(out, ensure_ascii=True, separators=(",", ":")))
        sys.exit(1)
    out = checker.result()
    print(json.dumps(out, ensure_ascii=True, separators=(",", ":")))
    sys.exit(0 if out["pass"] else 1)


if __name__ == "__main__":
    main()
