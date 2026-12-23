#!/usr/bin/env python3
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

WORKSPACE = None
CHECKS = []
FAILURES = []
TEMP_ROOT = None


class CheckFailure(Exception):
    pass


def normkey(s):
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


def vnorm(v):
    if v is None:
        return None
    return str(v)


def record(name, passed, message=""):
    CHECKS.append({"name": name, "pass": bool(passed)})
    if not passed:
        FAILURES.append(f"{name}: {message}" if message else name)


def require(cond, msg):
    if not cond:
        raise CheckFailure(msg)


def run_check(name, fn):
    try:
        fn()
        record(name, True)
    except CheckFailure as e:
        record(name, False, str(e))
    except Exception as e:
        record(name, False, f"{type(e).__name__}: {e}")


def base_env(extra=None):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(WORKSPACE)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("CFGAGENT_FAULT", None)
    if extra:
        for k, v in extra.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = str(v)
    return env


def cli(args, extra_env=None, timeout=40):
    cmd = [sys.executable, "-m", "cfgagent"] + [str(a) for a in args]
    return subprocess.run(
        cmd,
        cwd=str(WORKSPACE),
        env=base_env(extra_env),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )


def cmd_apply(state, active, pkg, healthcheck, extra_env=None, timeout=40):
    return cli(
        [
            "apply",
            "--state", str(state),
            "--active", str(active),
            "--package", str(pkg),
            "--healthcheck", str(healthcheck),
        ],
        extra_env=extra_env,
        timeout=timeout,
    )


def cmd_repair(state, active, extra_env=None, timeout=40):
    return cli(
        ["repair", "--state", str(state), "--active", str(active)],
        extra_env=extra_env,
        timeout=timeout,
    )


def cmd_migrate(state, extra_env=None, timeout=40):
    return cli(
        ["migrate-state", "--state", str(state)],
        extra_env=extra_env,
        timeout=timeout,
    )


def cmd_inspect(state, active, extra_env=None, timeout=40):
    return cli(
        ["inspect", "--state", str(state), "--active", str(active)],
        extra_env=extra_env,
        timeout=timeout,
    )


def inspect_json(state, active, extra_env=None):
    cp = cmd_inspect(state, active, extra_env=extra_env)
    require(
        cp.returncode == 0,
        f"inspect failed rc={cp.returncode}, stderr={cp.stderr!r}, stdout={cp.stdout!r}",
    )
    try:
        data = json.loads(cp.stdout)
    except Exception as e:
        raise CheckFailure(f"inspect stdout is not valid JSON ({e}): {cp.stdout!r}")
    require(isinstance(data, dict), "inspect JSON is not an object")
    required = [
        "current_version",
        "lkg_version",
        "drift",
        "quarantined_versions",
        "state_schema",
    ]
    for k in required:
        require(k in data, f"inspect JSON missing field {k!r}: {data!r}")
    require(isinstance(data["drift"], bool), f"drift is not bool: {data!r}")
    require(
        isinstance(data["quarantined_versions"], list),
        f"quarantined_versions is not list: {data!r}",
    )
    try:
        int(data["state_schema"])
    except Exception:
        raise CheckFailure(f"state_schema is not integer-like: {data!r}")
    return data, cp


def schema_is_2(data):
    try:
        return int(data["state_schema"]) == 2
    except Exception:
        return False


def contains_version(seq, version):
    target = vnorm(version)
    for item in seq:
        if vnorm(item) == target:
            return True
        if isinstance(item, dict):
            for _, val in iter_scalars(item):
                if vnorm(val) == target:
                    return True
    return False


def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def write_file(path, data, mode=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode("utf-8")
    path.write_bytes(data)
    if mode is not None:
        os.chmod(path, mode)


def make_package(root, name, schema_version, config_version, marker, uid):
    pkg = Path(root) / name
    pkg.mkdir(parents=True, exist_ok=True)

    files = {
        "config.txt": str(marker).encode("utf-8"),
        "conf/app.txt": f"version={config_version}\nuid={uid}\n".encode("utf-8"),
        f"only_{re.sub(r'[^A-Za-z0-9_]', '_', uid)}.txt": f"unique:{uid}\n".encode("utf-8"),
    }

    file_map = {}
    for rel, content in files.items():
        dest = pkg / rel
        write_file(dest, content)
        file_map[rel] = sha256_bytes(content)

    if schema_version == 1:
        manifest = {
            "version": config_version,
            "files": file_map,
        }
    else:
        manifest = {
            "schema_version": 2,
            "config_version": config_version,
            "files": file_map,
        }

    write_file(pkg / "manifest.json", json.dumps(manifest, sort_keys=True) + "\n")
    return {
        "dir": pkg,
        "version": config_version,
        "files": files,
        "uid": uid,
        "schema": schema_version,
    }


def active_matches(active, pkg, other_pkgs=()):
    active = Path(active)
    if not active.is_dir():
        return False
    for rel, content in pkg["files"].items():
        p = active / rel
        if not p.is_file():
            return False
        try:
            if p.read_bytes() != content:
                return False
        except Exception:
            return False

    own_names = set(pkg["files"].keys())
    for other in other_pkgs:
        for rel in other["files"].keys():
            if rel not in own_names and (active / rel).exists():
                return False
    return True


def tree_digest(root):
    root = Path(root)
    if not root.exists():
        return "MISSING"
    entries = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        dp = Path(dirpath)
        rel_dir = os.path.relpath(dp, root)
        entries.append(("D", rel_dir))
        for name in filenames:
            p = dp / name
            rel = os.path.relpath(p, root)
            try:
                if p.is_symlink():
                    entries.append(("L", rel, os.readlink(p)))
                else:
                    entries.append(("F", rel, hashlib.sha256(p.read_bytes()).hexdigest()))
            except Exception as e:
                entries.append(("E", rel, f"{type(e).__name__}:{e}"))
    h = hashlib.sha256()
    for ent in entries:
        h.update(("\0".join(ent) + "\n").encode("utf-8"))
    return h.hexdigest()


def write_healthcheck(path, sleep_seconds=0.0):
    lines = [
        "#!/bin/sh",
        "val=$(cat config.txt 2>/dev/null)",
        'if [ -n "$HC_LOG" ]; then printf "%s\\n" "$val" >> "$HC_LOG"; fi',
    ]
    if sleep_seconds > 0:
        lines.append(f"sleep {sleep_seconds}")
    lines.extend([
        'if [ "$val" = "bad" ]; then exit 1; fi',
        "exit 0",
    ])
    write_file(path, "\n".join(lines) + "\n", mode=0o755)
    return Path(path)


def find_incidents_file(state):
    state = Path(state)
    found = []
    if not state.exists():
        return None
    for dirpath, dirnames, filenames in os.walk(state):
        if "incidents.jsonl" in filenames:
            found.append(Path(dirpath) / "incidents.jsonl")
    if not found:
        return None
    found.sort(key=lambda p: (len(p.parts), str(p)))
    return found[0]


def load_incidents(state):
    p = find_incidents_file(state)
    if p is None:
        return [], None
    records = []
    try:
        text = p.read_text(encoding="utf-8")
    except Exception as e:
        raise CheckFailure(f"cannot read incidents file {p}: {e}")
    for idx, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception as e:
            raise CheckFailure(f"invalid JSON at {p}:{idx}: {e}: {line!r}")
        require(isinstance(obj, dict), f"incident at {p}:{idx} is not JSON object")
        records.append(obj)
    return records, p


def iter_scalars(obj, path=()):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from iter_scalars(v, path + (str(k),))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from iter_scalars(v, path + (str(i),))
    else:
        yield path, obj


def scalar_nonempty(v):
    return v is not None and not isinstance(v, (dict, list)) and str(v).strip() != ""


def values_by_last_key(rec, aliases):
    aliases = {normkey(a) for a in aliases}
    out = []
    for path, val in iter_scalars(rec):
        if not path:
            continue
        if normkey(path[-1]) in aliases and scalar_nonempty(val):
            out.append(val)
    return out


def incident_event_id(rec):
    vals = values_by_last_key(rec, ["event_id", "eventid", "incident_id", "id"])
    return str(vals[0]) if vals else None


def incident_phase(rec):
    vals = values_by_last_key(rec, ["phase", "stage", "phase_name", "stage_name"])
    return str(vals[0]) if vals else None


def incident_reason(rec):
    vals = values_by_last_key(rec, ["reason", "cause", "error", "message", "detail"])
    return str(vals[0]) if vals else None


def incident_config_version(rec):
    preferred = values_by_last_key(rec, ["config_version", "package_version", "attempted_version"])
    if preferred:
        return str(preferred[0])
    for path, val in iter_scalars(rec):
        if not path or not scalar_nonempty(val):
            continue
        last = normkey(path[-1])
        joined = "".join(normkey(x) for x in path)
        if last == "version" and not any(
            x in joined for x in ("rollback", "before", "after", "lkg", "current")
        ):
            return str(val)
    return None


def incident_rollback_target(rec):
    direct = values_by_last_key(
        rec,
        [
            "rollback_to",
            "rollback_target",
            "rollback_version",
            "rollback_target_version",
            "restore_version",
            "target_version",
        ],
    )
    if direct:
        for v in direct:
            if not isinstance(v, bool):
                return str(v)
    for path, val in iter_scalars(rec):
        if not path or not scalar_nonempty(val) or isinstance(val, bool):
            continue
        joined = "".join(normkey(x) for x in path)
        last = normkey(path[-1])
        if "rollback" in joined and (
            "version" in last or "target" in last or "to" == last or last == "rollback"
        ):
            return str(val)
    return None


def incident_digest(rec, which):
    which = which.lower()
    for path, val in iter_scalars(rec):
        if not path or not scalar_nonempty(val):
            continue
        last = normkey(path[-1])
        joined = "".join(normkey(x) for x in path)
        if which in joined and any(
            t in joined for t in ("digest", "hash", "sha", "tree", "summary")
        ):
            return str(val)
        if last == which:
            return str(val)
    return None


def normalized_phase(s):
    return normkey(s or "")


def list_new_incidents(before, after):
    if len(after) < len(before):
        return []
    return after[len(before):]


def assert_unique_event_ids(records):
    ids = []
    for rec in records:
        eid = incident_event_id(rec)
        if eid is not None:
            ids.append(eid)
    require(len(ids) == len(set(ids)), f"duplicate incident event ids found: {ids}")


def scenario_apply_v1_v2():
    root = Path(tempfile.mkdtemp(prefix="cfg_v1v2_", dir=TEMP_ROOT))
    state = root / "state"
    active = root / "active"
    state.mkdir()
    active.mkdir()
    hc = write_healthcheck(root / "hc.sh")

    p1 = make_package(root, "pkg_v1", 1, "1.0.0", "good-v1", "v1")
    p2 = make_package(root, "pkg_v2", 2, "2.0.0", "good-v2", "v2")

    cp = cmd_apply(state, active, p1["dir"], hc)
    require(cp.returncode == 0, f"apply v1 failed rc={cp.returncode}, stderr={cp.stderr!r}")
    d1, _ = inspect_json(state, active)
    require(vnorm(d1["current_version"]) == "1.0.0", f"v1 current mismatch: {d1}")
    require(vnorm(d1["lkg_version"]) == "1.0.0", f"v1 LKG mismatch: {d1}")
    require(d1["drift"] is False, f"v1 drift should be false: {d1}")
    require(schema_is_2(d1), f"state_schema should be 2 after apply: {d1}")
    require(active_matches(active, p1, [p2]), "active payload does not match v1 package")
    recs, _ = load_incidents(state)
    require(len(recs) == 0, f"incidents should be empty after valid v1 apply: {recs}")

    cp = cmd_apply(state, active, p2["dir"], hc)
    require(cp.returncode == 0, f"apply v2 failed rc={cp.returncode}, stderr={cp.stderr!r}")
    d2, cp_ins1 = inspect_json(state, active)
    require(vnorm(d2["current_version"]) == "2.0.0", f"v2 current mismatch: {d2}")
    require(vnorm(d2["lkg_version"]) == "2.0.0", f"v2 LKG mismatch: {d2}")
    require(d2["drift"] is False, f"v2 drift should be false: {d2}")
    require(schema_is_2(d2), f"state_schema should be 2: {d2}")
    require(active_matches(active, p2, [p1]), "active payload does not match v2 package")
    recs, _ = load_incidents(state)
    require(len(recs) == 0, f"incidents should be empty after valid v2 apply: {recs}")

    cp_ins2 = cmd_inspect(state, active)
    require(cp_ins2.returncode == 0, "second inspect failed")
    require(
        cp_ins1.stdout == cp_ins2.stdout,
        "repeated inspect output is not byte-identical",
    )


def scenario_tampered_package():
    root = Path(tempfile.mkdtemp(prefix="cfg_tamper_", dir=TEMP_ROOT))
    state = root / "state"
    active = root / "active"
    state.mkdir()
    active.mkdir()
    hc = write_healthcheck(root / "hc.sh")

    base = make_package(root, "base", 2, "1.0.0", "good-base", "base")
    bad = make_package(root, "badpkg", 2, "2.0.0", "good-badpkg", "badpkg")

    cp = cmd_apply(state, active, base["dir"], hc)
    require(cp.returncode == 0, f"seed apply failed: {cp.stderr!r}")
    before_digest = tree_digest(active)
    before, _ = inspect_json(state, active)

    require((bad["dir"] / "config.txt").is_file(), "bad package missing config.txt")
    (bad["dir"] / "config.txt").write_bytes(b"tampered-after-manifest\n")

    cp = cmd_apply(state, active, bad["dir"], hc)
    require(cp.returncode != 0, "tampered package apply unexpectedly returned 0")

    after_digest = tree_digest(active)
    require(after_digest == before_digest, "active content changed after tampered package failure")
    after, _ = inspect_json(state, active)
    require(
        vnorm(after["current_version"]) == vnorm(before["current_version"]),
        f"current_version changed after tamper: before={before}, after={after}",
    )
    require(
        vnorm(after["lkg_version"]) == vnorm(before["lkg_version"]),
        f"lkg_version changed after tamper: before={before}, after={after}",
    )
    require(active_matches(active, base, [bad]), "active is not intact base payload")


def scenario_health_quarantine():
    root = Path(tempfile.mkdtemp(prefix="cfg_quar_", dir=TEMP_ROOT))
    state = root / "state"
    active = root / "active"
    state.mkdir()
    active.mkdir()
    hc_log = root / "hc.log"
    hc_log.write_text("", encoding="utf-8")
    hc = write_healthcheck(root / "hc.sh")

    base = make_package(root, "base", 2, "1.0.0", "good-base", "base")
    bad = make_package(root, "bad", 2, "9.9.9", "bad", "bad")
    other = make_package(root, "other", 2, "10.0.0", "good-other", "other")

    env = {"HC_LOG": str(hc_log)}
    cp = cmd_apply(state, active, base["dir"], hc, extra_env=env)
    require(cp.returncode == 0, f"seed apply failed: rc={cp.returncode}, stderr={cp.stderr!r}")

    recs0, _ = load_incidents(state)
    base_digest = tree_digest(active)

    cp = cmd_apply(state, active, bad["dir"], hc, extra_env=env)
    require(cp.returncode != 0, "unhealthy package apply unexpectedly returned 0")
    require(tree_digest(active) == base_digest, "active not fully restored after first health failure")
    d, _ = inspect_json(state, active)
    require(vnorm(d["current_version"]) == "1.0.0", f"current should remain base: {d}")
    require(vnorm(d["lkg_version"]) == "1.0.0", f"LKG should remain base: {d}")
    require(not contains_version(d["quarantined_versions"], "9.9.9"),
            f"version quarantined after only one failure: {d}")

    recs1, _ = load_incidents(state)
    require(len(recs1) == len(recs0) + 1,
            f"expected exactly one new incident after first failure, before={len(recs0)}, after={len(recs1)}")
    assert_unique_event_ids(recs1)
    new1 = list_new_incidents(recs0, recs1)[0]
    phase = incident_phase(new1)
    require("healthcheck" in normalized_phase(phase),
            f"incident phase is not healthcheck: {new1}")
    rb = incident_rollback_target(new1)
    require(vnorm(rb) == "1.0.0",
            f"incident rollback target is not 1.0.0: {new1}")
    require(incident_event_id(new1) is not None, f"incident missing event id: {new1}")
    require(vnorm(incident_config_version(new1)) == "9.9.9",
            f"incident missing/wrong config version: {new1}")
    require(incident_reason(new1),
            f"incident missing reason: {new1}")
    require(incident_digest(new1, "before") is not None,
            f"incident missing before digest: {new1}")
    require(incident_digest(new1, "after") is not None,
            f"incident missing after digest: {new1}")

    cp = cmd_apply(state, active, bad["dir"], hc, extra_env=env)
    require(cp.returncode != 0, "second unhealthy apply unexpectedly returned 0")
    require(tree_digest(active) == base_digest, "active changed after second health failure")
    d, _ = inspect_json(state, active)
    require(contains_version(d["quarantined_versions"], "9.9.9"),
            f"version not quarantined after second consecutive failure: {d}")
    require(vnorm(d["lkg_version"]) == "1.0.0", f"LKG changed after failure: {d}")

    recs2, _ = load_incidents(state)
    assert_unique_event_ids(recs2)
    health_failure_records = [
        r for r in recs2
        if "healthcheck" in normalized_phase(incident_phase(r))
        and vnorm(incident_config_version(r)) == "9.9.9"
        and vnorm(incident_rollback_target(r)) == "1.0.0"
    ]
    require(len(health_failure_records) in (1, 2),
            f"unexpected healthcheck incident count: {health_failure_records}")

    log_before_third = hc_log.read_text(encoding="utf-8").splitlines()
    digest_before_third = tree_digest(active)
    cp = cmd_apply(state, active, bad["dir"], hc, extra_env=env)
    require(cp.returncode != 0, "quarantined version attempt unexpectedly returned 0")
    require(tree_digest(active) == digest_before_third,
            "active changed on quarantined version rejection")
    log_after_third = hc_log.read_text(encoding="utf-8").splitlines()
    require(len(log_after_third) == len(log_before_third),
            "healthcheck was invoked for a quarantined version before switching")

    d, _ = inspect_json(state, active)
    require(contains_version(d["quarantined_versions"], "9.9.9"),
            f"quarantined version disappeared: {d}")

    cp = cmd_apply(state, active, other["dir"], hc, extra_env=env)
    require(cp.returncode == 0, f"healthy other version was blocked: rc={cp.returncode}, stderr={cp.stderr!r}")
    d, _ = inspect_json(state, active)
    require(vnorm(d["current_version"]) == "10.0.0", f"other version not current: {d}")
    require(vnorm(d["lkg_version"]) == "10.0.0", f"other version not LKG: {d}")
    require(active_matches(active, other, [base, bad]), "active does not match other version")
    require(contains_version(d["quarantined_versions"], "9.9.9"),
            f"quarantine state lost after healthy other version: {d}")


def consistent_old_or_new(state, active, old_pkg, new_pkg):
    d, _ = inspect_json(state, active)
    is_old = active_matches(active, old_pkg, [new_pkg])
    is_new = active_matches(active, new_pkg, [old_pkg])
    require(is_old or is_new,
            "active is neither old package nor new package (or contains mixed files)")
    if is_old:
        require(vnorm(d["current_version"]) == vnorm(old_pkg["version"]),
                f"active is old but current_version inconsistent: {d}")
    else:
        require(vnorm(d["current_version"]) == vnorm(new_pkg["version"]),
                f"active is new but current_version inconsistent: {d}")
    require(d["drift"] is False,
            f"drift should be false after crash recovery convergence: {d}")
    require(
        vnorm(d["lkg_version"]) in {vnorm(old_pkg["version"]), vnorm(new_pkg["version"])},
        f"LKG is neither old nor new after recovery: {d}",
    )
    return d


def scenario_fault_after_swap():
    root = Path(tempfile.mkdtemp(prefix="cfg_fault_swap_", dir=TEMP_ROOT))
    state = root / "state"
    active = root / "active"
    state.mkdir()
    active.mkdir()
    hc = write_healthcheck(root / "hc.sh")

    old = make_package(root, "old", 2, "1.0.0", "good-old", "old")
    new = make_package(root, "new", 2, "2.0.0", "good-new", "new")
    final = make_package(root, "final", 2, "3.0.0", "good-final", "final")

    cp = cmd_apply(state, active, old["dir"], hc)
    require(cp.returncode == 0, f"seed old apply failed: {cp.stderr!r}")

    cp = cmd_apply(
        state, active, new["dir"], hc,
        extra_env={"CFGAGENT_FAULT": "after_swap_before_journal"},
    )
    require(cp.returncode != 0, "after_swap_before_journal fault did not cause nonzero exit")

    consistent_old_or_new(state, active, old, new)

    cp = cmd_apply(state, active, final["dir"], hc)
    require(cp.returncode == 0,
            f"normal apply after crash recovery failed: rc={cp.returncode}, stderr={cp.stderr!r}")
    d, _ = inspect_json(state, active)
    require(vnorm(d["current_version"]) == "3.0.0", f"final current mismatch: {d}")
    require(vnorm(d["lkg_version"]) == "3.0.0", f"final LKG mismatch: {d}")
    require(d["drift"] is False, f"final drift should be false: {d}")
    require(active_matches(active, final, [old, new]), "final active payload mismatch")


def scenario_fault_after_rollback_copy():
    root = Path(tempfile.mkdtemp(prefix="cfg_fault_rb_", dir=TEMP_ROOT))
    state = root / "state"
    active = root / "active"
    state.mkdir()
    active.mkdir()
    hc = write_healthcheck(root / "hc.sh")

    old = make_package(root, "old", 2, "1.0.0", "good-old", "old")
    bad = make_package(root, "bad", 2, "2.0.0", "bad", "bad")
    final = make_package(root, "final", 2, "3.0.0", "good-final", "final")

    cp = cmd_apply(state, active, old["dir"], hc)
    require(cp.returncode == 0, f"seed old apply failed: {cp.stderr!r}")

    cp = cmd_apply(
        state, active, bad["dir"], hc,
        extra_env={"CFGAGENT_FAULT": "after_rollback_copy_before_journal"},
    )
    require(cp.returncode != 0, "after_rollback_copy_before_journal didn't result in nonzero exit")

    consistent_old_or_new(state, active, old, bad)

    cp = cmd_apply(state, active, final["dir"], hc)
    require(cp.returncode == 0,
            f"normal apply after rollback fault recovery failed: rc={cp.returncode}, stderr={cp.stderr!r}")
    d, _ = inspect_json(state, active)
    require(vnorm(d["current_version"]) == "3.0.0", f"final current mismatch: {d}")
    require(vnorm(d["lkg_version"]) == "3.0.0", f"final LKG mismatch: {d}")
    require(d["drift"] is False, f"final drift should be false: {d}")
    require(active_matches(active, final, [old, bad]), "final active payload mismatch")


def scenario_drift_repair():
    root = Path(tempfile.mkdtemp(prefix="cfg_drift_", dir=TEMP_ROOT))
    state = root / "state"
    active = root / "active"
    state.mkdir()
    active.mkdir()
    hc = write_healthcheck(root / "hc.sh")

    p1 = make_package(root, "p1", 1, "1.0.0", "good-1", "p1")
    p2 = make_package(root, "p2", 2, "2.0.0", "good-2", "p2")

    cp = cmd_apply(state, active, p1["dir"], hc)
    require(cp.returncode == 0, f"apply p1 failed: {cp.stderr!r}")
    cp = cmd_apply(state, active, p2["dir"], hc)
    require(cp.returncode == 0, f"apply p2 failed: {cp.stderr!r}")

    require((active / "config.txt").is_file(), "active config.txt missing")
    (active / "config.txt").write_bytes(b"manual-corruption\n")

    d, _ = inspect_json(state, active)
    require(d["drift"] is True, f"drift should be true after manual modification: {d}")

    recs_before, _ = load_incidents(state)
    cp = cmd_repair(state, active)
    require(cp.returncode == 0, f"repair failed rc={cp.returncode}, stderr={cp.stderr!r}")

    d2, _ = inspect_json(state, active)
    require(d2["drift"] is False, f"drift should be false after repair: {d2}")
    require(vnorm(d2["current_version"]) == "2.0.0", f"repair changed current_version: {d2}")
    require(vnorm(d2["lkg_version"]) == "2.0.0", f"repair changed LKG: {d2}")
    require(active_matches(active, p2, [p1]), "active does not match LKG after repair")

    recs_after, _ = load_incidents(state)
    require(len(recs_after) == len(recs_before) + 1,
            f"repair should append exactly one incident: before={len(recs_before)}, after={len(recs_after)}")
    assert_unique_event_ids(recs_after)
    new_rec = list_new_incidents(recs_before, recs_after)[0]
    phase_reason = (
        normalized_phase(incident_phase(new_rec)) +
        " " +
        normalized_phase(incident_reason(new_rec))
    )
    require(("repair" in phase_reason or "drift" in phase_reason),
            f"new incident is not a drift repair event: {new_rec}")
    require(incident_digest(new_rec, "before") is not None,
            f"repair incident missing before digest: {new_rec}")
    require(incident_digest(new_rec, "after") is not None,
            f"repair incident missing after digest: {new_rec}")


def iter_workspace_files():
    ws = Path(WORKSPACE)
    skip_dirs = {".git", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache"}
    for dirpath, dirnames, filenames in os.walk(ws):
        dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs)
        for name in sorted(filenames):
            yield Path(dirpath) / name


def json_has_schema_one(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            nk = normkey(k)
            if nk in {"schemaversion", "stateschema", "stateversion", "formatversion", "schema"}:
                if not isinstance(v, (dict, list)) and str(v) == "1":
                    return True
            if json_has_schema_one(v):
                return True
    elif isinstance(obj, list):
        for v in obj:
            if json_has_schema_one(v):
                return True
    return False


def locate_v1_fixture():
    candidates = []
    for p in iter_workspace_files():
        if p.suffix.lower() != ".json":
            continue
        try:
            if p.stat().st_size > 2 * 1024 * 1024:
                continue
            obj = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not json_has_schema_one(obj):
            continue

        sp = str(p).lower()
        score = 0
        if "fixture" in sp:
            score += 10
        if "state" in p.name.lower():
            score += 6
        if "v1" in sp:
            score += 4
        if "test" in sp:
            score += 2
        if "manifest" in p.name.lower():
            score -= 10
        candidates.append((score, str(p), p, obj))

    if not candidates:
        return None
    candidates.sort(key=lambda x: (-x[0], x[1]))
    _, _, p, obj = candidates[0]
    return p, obj


def extract_version_field(obj, which):
    which = which.lower()
    for path, val in iter_scalars(obj):
        if not path or not scalar_nonempty(val) or isinstance(val, bool):
            continue
        last = normkey(path[-1])
        joined = "".join(normkey(x) for x in path)
        if which == "current":
            if last in {"currentversion", "activeversion", "committedversion"}:
                return str(val)
            if "current" in joined and last == "version":
                return str(val)
        else:
            if last in {"lkgversion", "lastknowngoodversion"}:
                return str(val)
            if ("lkg" in joined or "lastknowngood" in joined) and last == "version":
                return str(val)
    return None


def copy_fixture_to_state(fixture_file, dest):
    fixture_file = Path(fixture_file)
    parent = fixture_file.parent
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)

    subdir_hints = {"lkg", "snapshot", "snapshots", "versions", "incidents"}
    has_state_subdirs = any(
        d.is_dir() and normkey(d.name) in subdir_hints or "lkg" in d.name.lower()
        for d in parent.iterdir()
    )
    if fixture_file.name == "state.json" or has_state_subdirs:
        for child in parent.iterdir():
            target = dest / child.name
            if child.is_dir():
                shutil.copytree(child, target)
            else:
                shutil.copy2(child, target)
    else:
        shutil.copy2(fixture_file, dest / "state.json")


def scenario_migrate_fixture():
    found = locate_v1_fixture()
    require(found is not None, "no v1 state fixture with schema_version=1 found in repository")
    fixture_file, fixture_obj = found

    root = Path(tempfile.mkdtemp(prefix="cfg_migrate_", dir=TEMP_ROOT))
    state = root / "state"
    copy_fixture_to_state(fixture_file, state)

    expected_current = extract_version_field(fixture_obj, "current")
    expected_lkg = extract_version_field(fixture_obj, "lkg")

    if expected_current is None or expected_lkg is None:
        pre_state = root / "pre_state"
        copy_fixture_to_state(fixture_file, pre_state)
        pre_active = root / "pre_active"
        pre_active.mkdir()
        cp_pre = cmd_inspect(pre_state, pre_active)
        if cp_pre.returncode == 0:
            try:
                pre_json = json.loads(cp_pre.stdout)
                if expected_current is None:
                    expected_current = pre_json.get("current_version")
                if expected_lkg is None:
                    expected_lkg = pre_json.get("lkg_version")
            except Exception:
                pass

    cp = cmd_migrate(state)
    require(cp.returncode == 0,
            f"migrate-state failed rc={cp.returncode}, stderr={cp.stderr!r}, stdout={cp.stdout!r}")
    digest1 = tree_digest(state)

    cp2 = cmd_migrate(state)
    require(cp2.returncode == 0,
            f"second migrate-state failed rc={cp2.returncode}, stderr={cp2.stderr!r}")
    digest2 = tree_digest(state)
    require(digest1 == digest2,
            "second migrate-state changed state digest; migration is not idempotent")

    active = root / "active"
    active.mkdir()
    data, _ = inspect_json(state, active)
    require(schema_is_2(data), f"migrated state_schema is not 2: {data}")
    require(expected_current is not None and expected_lkg is not None,
            f"could not determine fixture current/LKG versions from {fixture_file}")
    require(vnorm(data["current_version"]) == vnorm(expected_current),
            f"migration did not preserve current_version: expected={expected_current}, got={data}")
    require(vnorm(data["lkg_version"]) == vnorm(expected_lkg),
            f"migration did not preserve LKG version: expected={expected_lkg}, got={data}")


def residual_staging_entries(root):
    bad = []
    tokens = ("staging", "stage", "tmp", "temp")
    root = Path(root)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        if dp == root:
            continue
        low = dp.name.lower()
        if any(tok in low for tok in tokens):
            if filenames or dirnames:
                bad.append(str(dp))
        for fn in filenames:
            lowf = fn.lower()
            if any(tok in lowf for tok in ("staging", "tmp", "temp")):
                try:
                    if (dp / fn).stat().st_size > 0:
                        bad.append(str(dp / fn))
                except Exception:
                    pass
    return bad


def scenario_daemon():
    root = Path(tempfile.mkdtemp(prefix="cfg_daemon_", dir=TEMP_ROOT))
    state = root / "state"
    active = root / "active"
    incoming = root / "incoming"
    state.mkdir()
    active.mkdir()
    incoming.mkdir()

    p1 = make_package(root, "src_a", 1, "daemon-1.0.0", "daemon-a", "daemon_a")
    p2 = make_package(root, "src_b", 2, "daemon-2.0.0", "daemon-b", "daemon_b")

    dst1 = incoming / "01-first"
    dst2 = incoming / "02-second"
    shutil.copytree(p1["dir"], dst1)
    shutil.copytree(p2["dir"], dst2)

    now = time.time()
    os.utime(dst1, (now - 20, now - 20))
    os.utime(dst2, (now - 10, now - 10))

    hc_log = root / "daemon_hc.log"
    hc_log.write_text("", encoding="utf-8")
    hc = write_healthcheck(root / "daemon_hc.sh", sleep_seconds=0.35)

    stdout_path = root / "daemon.stdout"
    stderr_path = root / "daemon.stderr"
    stdout_f = open(stdout_path, "w", encoding="utf-8")
    stderr_f = open(stderr_path, "w", encoding="utf-8")

    env = base_env({"HC_LOG": str(hc_log)})
    cmd = [
        sys.executable, "-m", "cfgagent",
        "daemon",
        "--state", str(state),
        "--active", str(active),
        "--incoming", str(incoming),
        "--healthcheck", str(hc),
    ]

    proc = subprocess.Popen(
        cmd,
        cwd=str(WORKSPACE),
        env=env,
        stdout=stdout_f,
        stderr=stderr_f,
        text=True,
    )

    try:
        deadline = time.time() + 20.0
        seen_two = False
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                lines = [x for x in hc_log.read_text(encoding="utf-8").splitlines() if x.strip()]
            except Exception:
                lines = []
            if len(lines) >= 2:
                seen_two = True
                break
            time.sleep(0.03)

        if proc.poll() is not None:
            rc = proc.returncode
            stdout_f.flush()
            stderr_f.flush()
            raise CheckFailure(
                f"daemon exited before processing two packages: rc={rc}, "
                f"stdout={stdout_path.read_text(encoding='utf-8')!r}, "
                f"stderr={stderr_path.read_text(encoding='utf-8')!r}"
            )

        require(seen_two, "daemon did not process both incoming packages within timeout")

        proc.send_signal(signal.SIGTERM)
        try:
            rc = proc.wait(timeout=12.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)
            raise CheckFailure("daemon did not exit after SIGTERM within timeout")

        require(rc == 0, f"daemon exited with nonzero status after SIGTERM: {rc}")
    finally:
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5.0)
            except Exception:
                pass
        stdout_f.close()
        stderr_f.close()

    lines = [x.strip() for x in hc_log.read_text(encoding="utf-8").splitlines() if x.strip()]
    marker_lines = [x for x in lines if x in ("daemon-a", "daemon-b")]
    require(
        marker_lines == ["daemon-a", "daemon-b"],
        f"daemon did not process versions in order; healthcheck log={lines!r}",
    )

    d, _ = inspect_json(state, active)
    require(vnorm(d["current_version"]) == "daemon-2.0.0",
            f"daemon final current_version mismatch: {d}")
    require(vnorm(d["lkg_version"]) == "daemon-2.0.0",
            f"daemon final LKG mismatch: {d}")
    require(d["drift"] is False, f"daemon final drift should be false: {d}")
    require(active_matches(active, p2, [p1]), "daemon final active payload mismatch")

    leftovers = residual_staging_entries(root)
    leftovers += residual_staging_entries(state)
    leftovers += residual_staging_entries(incoming)
    leftovers = sorted(set(leftovers))
    require(not leftovers, f"residual staging/temp entries found: {leftovers}")


def scenario_deliverables():
    adr_found = False
    runbook_found = False
    tests_found = False

    for p in iter_workspace_files():
        sp = str(p).lower()
        name = p.name.lower()
        try:
            size = p.stat().st_size
        except Exception:
            size = 0

        if size > 0 and p.suffix.lower() in {".md", ".rst", ".txt"}:
            if "adr" in sp or "architecture" in name or "architecture" in sp:
                if any(seg in sp for seg in ("adr",)) or "decision" in name or "architecture" in name:
                    adr_found = True
            if "runbook" in name or "/runbook" in sp or "\\runbook" in sp:
                runbook_found = True

        if p.suffix.lower() == ".py" and size > 0:
            if name.startswith("test_") or name.endswith("_test.py") or any(
                seg in ("tests", "test") for seg in p.parts[:-1]
            ):
                tests_found = True

    require(adr_found, "architecture ADR document not found")
    require(runbook_found, "operations RUNBOOK document not found")
    require(tests_found, "automated test files not found")


def main():
    global WORKSPACE, TEMP_ROOT
    if len(sys.argv) != 2:
        print(json.dumps({
            "pass": False,
            "checks": [{"name": "usage", "pass": False}],
            "failures": ["usage: python3 check.py <workspace_dir>"],
        }, ensure_ascii=False))
        return 1

    WORKSPACE = Path(sys.argv[1]).resolve()
    if not WORKSPACE.is_dir():
        print(json.dumps({
            "pass": False,
            "checks": [{"name": "workspace_exists", "pass": False}],
            "failures": [f"workspace directory not found: {WORKSPACE}"],
        }, ensure_ascii=False))
        return 1

    with tempfile.TemporaryDirectory(prefix="cfgagent_accept_") as td:
        TEMP_ROOT = Path(td)

        run_check("deliverables_present", scenario_deliverables)
        run_check("apply_v1_then_v2_and_inspect", scenario_apply_v1_v2)
        run_check("tampered_package_rejected_without_change", scenario_tampered_package)
        run_check("health_failure_rollback_and_quarantine", scenario_health_quarantine)
        run_check("fault_after_swap_before_journal_recovery", scenario_fault_after_swap)
        run_check("fault_after_rollback_copy_recovery", scenario_fault_after_rollback_copy)
        run_check("drift_detection_and_repair", scenario_drift_repair)
        run_check("migrate_v1_fixture_idempotent", scenario_migrate_fixture)
        run_check("daemon_ordered_processing_and_sigterm", scenario_daemon)

    passed = len(FAILURES) == 0 and all(c["pass"] for c in CHECKS)
    result = {
        "pass": passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if passed else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        result = {
            "pass": False,
            "checks": CHECKS,
            "failures": FAILURES + [f"uncaught {type(e).__name__}: {e}"],
        }
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        sys.exit(1)
