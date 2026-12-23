import sys
import os
import re
import json
import time
import shutil
import signal
import hashlib
import random
import tempfile
import subprocess
from pathlib import Path

WORKSPACE = None
CHECKS = []
FAILURES = []


class Res:
    def __init__(self, rc, out, err):
        self.rc = rc
        self.out = out
        self.err = err


def check(name, cond, detail=""):
    ok = bool(cond)
    CHECKS.append({"name": name, "pass": ok})
    if not ok:
        msg = name
        if detail:
            msg += ": " + str(detail)[:800]
        FAILURES.append(msg)
    return ok


def canonical_sha256(obj):
    data = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def cli_env(extra=None):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(WORKSPACE)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra:
        for k, v in extra.items():
            env[str(k)] = str(v)
    return env


def cli_cmd(args):
    return [sys.executable, "-m", "simrun"] + [str(a) for a in args]


def run_cli(args, extra_env=None, timeout=30):
    try:
        cp = subprocess.run(
            cli_cmd(args),
            cwd=str(WORKSPACE),
            env=cli_env(extra_env),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return Res(cp.returncode, cp.stdout, cp.stderr)
    except subprocess.TimeoutExpired as e:
        out = e.stdout if isinstance(e.stdout, str) else ""
        err = e.stderr if isinstance(e.stderr, str) else ""
        return Res(None, out, err + "\nTIMEOUT")
    except Exception as e:
        return Res(None, "", "EXCEPTION: %r" % (e,))


def write_config(path, seed, steps_total, checkpoint_every, width="default"):
    obj = {
        "seed": int(seed),
        "steps_total": int(steps_total),
        "checkpoint_every": int(checkpoint_every),
    }
    if width != "default":
        obj["width"] = int(width)
    path.write_text(json.dumps(obj), encoding="utf-8")
    return obj


def start_new_run(tmp, name, seed=7, width=32, steps_total=300, checkpoint_every=25):
    run_dir = tmp / name
    if run_dir.exists():
        shutil.rmtree(run_dir)
    cfg_path = tmp / (name + "-config.json")
    cfg_obj = write_config(cfg_path, seed, steps_total, checkpoint_every, width)
    res = run_cli(
        ["start", "--config", str(cfg_path), "--run-dir", str(run_dir)],
        timeout=60,
    )
    return run_dir, cfg_path, cfg_obj, res


def read_latest(run_dir):
    p = Path(run_dir) / "checkpoints" / "LATEST"
    if not p.exists():
        return None
    return p.read_text(encoding="utf-8", errors="replace").strip()


def load_json_file(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def read_audit(run_dir):
    p = Path(run_dir) / "audit.log"
    if not p.exists():
        return [], 0
    objs = []
    bad = 0
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                objs.append(obj)
            else:
                bad += 1
        except Exception:
            bad += 1
    return objs, bad


def audit_has(objs, action, step=None, require_int_step=False):
    for o in objs:
        if o.get("action") != action:
            continue
        if step is not None and o.get("step") != step:
            continue
        if require_int_step and not isinstance(o.get("step"), int):
            continue
        return True
    return False


def audit_count(objs, action):
    return sum(1 for o in objs if o.get("action") == action)


def parse_json_stdout(res):
    try:
        obj = json.loads(res.out.strip())
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def truncate_run(run_dir, cutoff):
    run_dir = Path(run_dir)
    cpdir = run_dir / "checkpoints"
    if not cpdir.is_dir():
        raise RuntimeError("checkpoints directory missing")

    target = None
    for p in list(cpdir.iterdir()):
        if not p.is_file():
            continue
        m = re.fullmatch(r"step-(\d{6})\.json", p.name)
        if not m:
            continue
        step = int(m.group(1))
        if step > cutoff:
            p.unlink()
        elif step == cutoff:
            target = p
    if target is None:
        raise RuntimeError("checkpoint at cutoff %d not found" % cutoff)

    latest = cpdir / "LATEST"
    latest.write_text(target.name + "\n", encoding="utf-8")

    state_dir = run_dir / "state"
    if state_dir.exists():
        shutil.rmtree(state_dir)

    audit = run_dir / "audit.log"
    if audit.exists():
        keep = []
        for line in audit.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except Exception as e:
                raise RuntimeError("malformed audit line during fixture truncation: %r" % (e,))
            action = obj.get("action")
            step = obj.get("step")
            if action == "complete":
                continue
            if action in ("recovery", "checkpoint_migrated"):
                continue
            if action == "start":
                keep.append(line)
            elif isinstance(step, int):
                if step <= cutoff:
                    keep.append(line)
            elif step is None:
                keep.append(line)
        audit.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")


def check_chain_v2(run_dir, strict_all=True):
    run_dir = Path(run_dir)
    cpdir = run_dir / "checkpoints"
    latest_name = read_latest(run_dir)
    if not latest_name:
        return False, "LATEST missing or empty", None

    latest_path = cpdir / latest_name
    if not latest_path.is_file():
        return False, "LATEST points to missing file %r" % latest_name, None

    active = []
    try:
        for p in cpdir.iterdir():
            if p.is_file() and re.fullmatch(r"step-\d{6}\.json", p.name):
                active.append(p)
    except Exception as e:
        return False, "cannot list checkpoints: %r" % (e,), None

    parsed = {}
    by_sha = {}
    for p in active:
        try:
            o = json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:
            return False, "cannot parse %s: %r" % (p.name, e), None
        if not isinstance(o, dict):
            return False, "%s is not a JSON object" % p.name, None
        st = o.get("step")
        if not isinstance(st, int) or isinstance(st, bool):
            return False, "%s has invalid step" % p.name, None
        if p.name != "step-%06d.json" % st:
            return False, "%s filename/step mismatch" % p.name, None
        if o.get("version") != 2:
            return False, "%s is not version 2" % p.name, None
        if not isinstance(o.get("cells"), list):
            return False, "%s has invalid cells" % p.name, None
        if not isinstance(o.get("total_ones"), int) or isinstance(o.get("total_ones"), bool):
            return False, "%s has invalid total_ones" % p.name, None
        if not isinstance(o.get("state_sha256"), str):
            return False, "%s has invalid state_sha256" % p.name, None
        if not isinstance(o.get("prev_sha256"), str):
            return False, "%s has invalid prev_sha256" % p.name, None
        expect_hash = canonical_sha256({
            "step": st,
            "cells": o["cells"],
            "total_ones": o["total_ones"],
        })
        if o["state_sha256"] != expect_hash:
            return False, "%s state_sha256 mismatch" % p.name, None
        if o["state_sha256"] in by_sha:
            return False, "duplicate state_sha256 in %s and %s" % (
                by_sha[o["state_sha256"]], p.name
            ), None
        parsed[p.name] = o
        by_sha[o["state_sha256"]] = p.name

    if latest_name not in parsed:
        return False, "LATEST target not in parsed checkpoint set", None

    chain = []
    seen = set()
    cur = latest_name
    while True:
        if cur in seen:
            return False, "cycle in checkpoint chain", None
        if cur not in parsed:
            return False, "missing predecessor %r" % cur, None
        seen.add(cur)
        chain.append(cur)
        o = parsed[cur]
        st = o["step"]
        if st == 0:
            if o["prev_sha256"] != "0" * 64:
                return False, "step 0 prev_sha256 is not 64 zeroes", None
            break
        prev = o["prev_sha256"]
        pred = by_sha.get(prev)
        if pred is None:
            return False, "no predecessor with state_sha256=%s for %s" % (prev, cur), None
        if parsed[pred]["step"] >= st:
            return False, "predecessor step is not smaller for %s" % cur, None
        cur = pred

    if strict_all and set(parsed.keys()) != set(chain):
        extra = sorted(set(parsed.keys()) - set(chain))
        return False, "active checkpoint files outside committed chain: %r" % extra, None

    return True, "ok", parsed[latest_name]


def reference_run(seed, width, steps_total, snapshot_steps=None):
    rng = random.Random(seed)
    cells = [rng.randint(0, 1) for _ in range(width)]
    total_ones = 0
    snapshots = {}
    snapshot_steps = set(snapshot_steps or [])
    if 0 in snapshot_steps:
        snapshots[0] = {"cells": list(cells), "total_ones": 0}

    rule = [0, 1, 1, 1, 0, 1, 1, 0]
    n = width
    for step in range(1, steps_total + 1):
        old = cells
        cells = [
            rule[(old[(i - 1) % n] << 2) | (old[i] << 1) | old[(i + 1) % n]]
            for i in range(n)
        ]
        total_ones += sum(cells)
        if step in snapshot_steps:
            snapshots[step] = {"cells": list(cells), "total_ones": total_ones}

    final_hash = canonical_sha256({
        "step": steps_total,
        "cells": cells,
        "total_ones": total_ones,
    })
    return final_hash, snapshots


def array_mentions(arr, token):
    if not isinstance(arr, list):
        return False
    token = str(token)
    return any(token in str(x) for x in arr)


def phase1_normal_completion(tmp, ref_hash, ref_snapshots):
    run_dir, cfg_path, cfg_obj, res = start_new_run(
        tmp, "phase1-run", seed=7, width=32, steps_total=300, checkpoint_every=25
    )
    check("phase1.start_exit0", res.rc == 0, "rc=%r stderr=%r" % (res.rc, res.err))
    if res.rc != 0:
        return

    st_res = run_cli(["status", "--run-dir", str(run_dir), "--json"])
    check("phase1.status_exit0", st_res.rc == 0, "rc=%r stderr=%r" % (st_res.rc, st_res.err))
    sj = parse_json_stdout(st_res)
    check("phase1.status_json", sj is not None, "stdout=%r" % st_res.out)
    if sj is None:
        sj = {}
    check("phase1.status_completed_true", sj.get("completed") is True, sj)
    check("phase1.status_step_300", sj.get("step") == 300, sj)
    check("phase1.status_steps_total_300", sj.get("steps_total") == 300, sj)
    check("phase1.status_final_hash", sj.get("final_state_hash") == ref_hash, sj)
    check(
        "phase1.status_latest_checkpoint",
        sj.get("latest_checkpoint") == "step-000300.json",
        sj.get("latest_checkpoint"),
    )

    vr = run_cli(["verify", "--run-dir", str(run_dir)])
    check("phase1.verify_exit0", vr.rc == 0, "rc=%r stderr=%r" % (vr.rc, vr.err))
    vj = parse_json_stdout(vr)
    check("phase1.verify_json", vj is not None, "stdout=%r" % vr.out)
    if vj is None:
        vj = {}
    check("phase1.verify_valid", vj.get("valid") is True, vj)
    check("phase1.verify_chain_ok", vj.get("chain_ok") is True, vj)
    check("phase1.verify_completed", vj.get("completed") is True, vj)
    check("phase1.verify_final_hash", vj.get("final_state_hash") == ref_hash, vj)

    # Run directory contract.
    check("phase1.run_json_copy_exists", (run_dir / "run.json").is_file())
    if (run_dir / "run.json").is_file():
        try:
            copied_cfg = load_json_file(run_dir / "run.json")
            check("phase1.run_json_copy_matches", copied_cfg == cfg_obj, copied_cfg)
        except Exception as e:
            check("phase1.run_json_copy_parse", False, repr(e))
    check("phase1.checkpoints_dir_exists", (run_dir / "checkpoints").is_dir())
    check("phase1.audit_log_exists", (run_dir / "audit.log").is_file())
    check("phase1.lock_file_exists", (run_dir / "LOCK").is_file())
    check("phase1.final_json_exists", (run_dir / "state" / "final.json").is_file())

    cpdir = run_dir / "checkpoints"
    expected_files = {"step-%06d.json" % s for s in range(0, 301, 25)}
    actual_files = set()
    try:
        actual_files = {
            p.name for p in cpdir.iterdir()
            if p.is_file() and re.fullmatch(r"step-\d{6}\.json", p.name)
        }
    except Exception:
        pass
    check(
        "phase1.expected_checkpoints_present",
        expected_files.issubset(actual_files),
        "missing=%r" % sorted(expected_files - actual_files),
    )
    check(
        "phase1.latest_is_step_300",
        read_latest(run_dir) == "step-000300.json",
        read_latest(run_dir),
    )

    # Checkpoint states must match independent simulation.
    mismatches = []
    for step, snap in sorted(ref_snapshots.items()):
        p = cpdir / ("step-%06d.json" % step)
        if not p.is_file():
            mismatches.append("missing step %d" % step)
            continue
        try:
            o = load_json_file(p)
            if o.get("cells") != snap["cells"]:
                mismatches.append("cells mismatch at %d" % step)
            if o.get("total_ones") != snap["total_ones"]:
                mismatches.append("total_ones mismatch at %d" % step)
        except Exception as e:
            mismatches.append("parse error at %d: %r" % (step, e))
    check("phase1.checkpoint_states_match_reference", not mismatches, mismatches[:8])

    if (cpdir / "step-000000.json").is_file():
        try:
            o0 = load_json_file(cpdir / "step-000000.json")
            check(
                "phase1.step0_prev_zeros",
                o0.get("prev_sha256") == "0" * 64,
                o0.get("prev_sha256"),
            )
        except Exception as e:
            check("phase1.step0_parse", False, repr(e))

    chain_ok, chain_msg, latest_obj = check_chain_v2(run_dir, strict_all=True)
    check("phase1.checkpoint_chain_valid", chain_ok, chain_msg)
    if latest_obj is not None:
        check("phase1.final_checkpoint_hash", latest_obj.get("state_sha256") == ref_hash)
        check("phase1.final_checkpoint_step", latest_obj.get("step") == 300)

    objs, bad = read_audit(run_dir)
    check("phase1.audit_all_json_lines", bad == 0, "bad_lines=%d" % bad)
    check("phase1.audit_start_event", audit_has(objs, "start"), objs[:5])
    check("phase1.audit_checkpoint_event", audit_has(objs, "checkpoint"), objs[:10])
    check(
        "phase1.audit_complete_event_step300",
        audit_has(objs, "complete", step=300),
        [o for o in objs if o.get("action") == "complete"],
    )
    missing_step_actions = [
        o for o in objs
        if o.get("action") in ("start", "checkpoint", "complete")
        and not isinstance(o.get("step"), int)
    ]
    check("phase1.audit_required_events_have_steps", not missing_step_actions, missing_step_actions[:5])


def phase2_slicing(tmp, ref_hash):
    run_dir, cfg_path, cfg_obj, res = start_new_run(
        tmp, "phase2-run", seed=7, width=32, steps_total=300, checkpoint_every=25
    )
    check("phase2.fresh_start_exit0", res.rc == 0, "rc=%r stderr=%r" % (res.rc, res.err))
    if res.rc != 0:
        return
    try:
        truncate_run(run_dir, 0)
    except Exception as e:
        check("phase2.truncate_fixture", False, repr(e))
        return

    st0_res = run_cli(["status", "--run-dir", str(run_dir), "--json"])
    st0 = parse_json_stdout(st0_res)
    check("phase2.initial_status_exit0", st0_res.rc == 0, st0_res.err)
    check("phase2.initial_status_json", st0 is not None, st0_res.out)
    if st0 is None:
        st0 = {}
    check("phase2.initial_step0", st0.get("step") == 0, st0)
    check("phase2.initial_not_completed", st0.get("completed") is False, st0)

    # verify on an incomplete but valid chain.
    viv = run_cli(["verify", "--run-dir", str(run_dir)])
    vij = parse_json_stdout(viv)
    check("phase2.incomplete_verify_exit0", viv.rc == 0, viv.err)
    check("phase2.incomplete_verify_json", vij is not None, viv.out)
    if vij is not None:
        check("phase2.incomplete_verify_valid", vij.get("valid") is True, vij)
        check("phase2.incomplete_verify_chain_ok", vij.get("chain_ok") is True, vij)
        check("phase2.incomplete_verify_not_completed", vij.get("completed") is False, vij)

    sessions = 0
    completed = False
    last_step = 0
    for i in range(1, 9):
        rr = run_cli(
            ["resume", "--run-dir", str(run_dir), "--max-steps", "50"],
            timeout=60,
        )
        check(
            "phase2.resume_session_%d_exit0" % i,
            rr.rc == 0,
            "rc=%r stderr=%r" % (rr.rc, rr.err),
        )
        if rr.rc != 0:
            break
        sessions += 1

        sr = run_cli(["status", "--run-dir", str(run_dir), "--json"])
        sj = parse_json_stdout(sr)
        check("phase2.status_after_session_%d_json" % i, sj is not None, sr.out)
        if sj is None:
            break

        expected_step = min(last_step + 50, 300)
        check(
            "phase2.session_%d_step" % i,
            sj.get("step") == expected_step,
            "expected=%d got=%r" % (expected_step, sj.get("step")),
        )
        last_step = sj.get("step") if isinstance(sj.get("step"), int) else last_step
        if sj.get("completed") is True:
            completed = True
            break

    check("phase2.at_least_three_resume_sessions", sessions >= 3, "sessions=%d" % sessions)
    check("phase2.reached_completion", completed, "last_step=%r sessions=%d" % (last_step, sessions))

    final_status_res = run_cli(["status", "--run-dir", str(run_dir), "--json"])
    fsj = parse_json_stdout(final_status_res)
    check("phase2.final_status_json", fsj is not None, final_status_res.out)
    if fsj is None:
        fsj = {}
    check("phase2.final_completed_true", fsj.get("completed") is True, fsj)
    check("phase2.final_step_300", fsj.get("step") == 300, fsj)
    check("phase2.final_hash_matches_phase1", fsj.get("final_state_hash") == ref_hash, fsj)

    vr = run_cli(["verify", "--run-dir", str(run_dir)])
    vj = parse_json_stdout(vr)
    check("phase2.final_verify_exit0", vr.rc == 0, vr.err)
    check("phase2.final_verify_json", vj is not None, vr.out)
    if vj is not None:
        check("phase2.final_verify_valid", vj.get("valid") is True, vj)
        check("phase2.final_verify_chain_ok", vj.get("chain_ok") is True, vj)
        check("phase2.final_verify_completed", vj.get("completed") is True, vj)
        check("phase2.final_verify_hash", vj.get("final_state_hash") == ref_hash, vj)

    objs, bad = read_audit(run_dir)
    check("phase2.audit_json_lines", bad == 0, "bad=%d" % bad)
    check("phase2.audit_resume_count", audit_count(objs, "resume") >= 3,
          "resume_count=%d" % audit_count(objs, "resume"))
    check(
        "phase2.audit_complete_event",
        audit_has(objs, "complete", step=300),
        [o for o in objs if o.get("action") == "complete"],
    )

    chain_ok, chain_msg, latest_obj = check_chain_v2(run_dir, strict_all=True)
    check("phase2.final_chain_valid", chain_ok, chain_msg)
    if latest_obj is not None:
        check("phase2.final_checkpoint_hash", latest_obj.get("state_sha256") == ref_hash)


def phase2_external_kill(tmp, ref_hash):
    run_dir, cfg_path, cfg_obj, res = start_new_run(
        tmp, "phase2-kill-run", seed=7, width=32, steps_total=300, checkpoint_every=25
    )
    check("phase2kill.start_exit0", res.rc == 0, res.err)
    if res.rc != 0:
        return
    try:
        truncate_run(run_dir, 0)
    except Exception as e:
        check("phase2kill.truncate_fixture", False, repr(e))
        return

    env = cli_env({"SIMRUN_LOCK_HOLD_MS": "5000"})
    try:
        proc = subprocess.Popen(
            cli_cmd(["resume", "--run-dir", str(run_dir)]),
            cwd=str(WORKSPACE),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except Exception as e:
        check("phase2kill.launch_resume", False, repr(e))
        return

    time.sleep(0.25)
    alive = proc.poll() is None
    if alive:
        proc.kill()
    try:
        out, err = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate(timeout=5)
    check("phase2kill.process_was_killed", alive and proc.returncode == -signal.SIGKILL,
          "alive=%r rc=%r stderr=%r" % (alive, proc.returncode, err))

    rr = run_cli(["resume", "--run-dir", str(run_dir)], timeout=60)
    check("phase2kill.resume_after_kill_exit0", rr.rc == 0,
          "rc=%r stderr=%r" % (rr.rc, rr.err))
    if rr.rc == 0:
        sr = run_cli(["status", "--run-dir", str(run_dir), "--json"])
        sj = parse_json_stdout(sr)
        check("phase2kill.status_after_recovery", sj is not None, sr.out)
        if sj is not None:
            check("phase2kill.completed", sj.get("completed") is True, sj)
            check("phase2kill.final_hash", sj.get("final_state_hash") == ref_hash, sj)
        ok, msg, _ = check_chain_v2(run_dir, strict_all=True)
        check("phase2kill.chain_valid", ok, msg)


def phase3_corruption_and_recovery(tmp, ref_hash):
    run_dir, cfg_path, cfg_obj, res = start_new_run(
        tmp, "phase3-corrupt-run", seed=7, width=32, steps_total=300, checkpoint_every=25
    )
    check("phase3corrupt.start_exit0", res.rc == 0, res.err)
    if res.rc != 0:
        return
    try:
        truncate_run(run_dir, 150)
    except Exception as e:
        check("phase3corrupt.truncate_fixture", False, repr(e))
        return

    cpdir = run_dir / "checkpoints"
    latest_before = read_latest(run_dir)
    check("phase3corrupt.latest_at_150", latest_before == "step-000150.json", latest_before)
    target = cpdir / (latest_before or "step-000150.json")
    if not target.is_file():
        check("phase3corrupt.latest_file_exists", False, str(target))
        return

    try:
        obj = load_json_file(target)
        cells = obj.get("cells")
        if not isinstance(cells, list) or not cells:
            raise RuntimeError("invalid cells in checkpoint")
        cells[0] = 1 - int(cells[0])
        obj["cells"] = cells
        # Deliberately do not update state_sha256.
        target.write_text(json.dumps(obj), encoding="utf-8")
    except Exception as e:
        check("phase3corrupt.tamper_checkpoint", False, repr(e))
        return

    rr = run_cli(["resume", "--run-dir", str(run_dir)], timeout=60)
    check("phase3corrupt.resume_exit0", rr.rc == 0, "rc=%r stderr=%r" % (rr.rc, rr.err))
    if rr.rc != 0:
        return

    sr = run_cli(["status", "--run-dir", str(run_dir), "--json"])
    sj = parse_json_stdout(sr)
    check("phase3corrupt.final_status_json", sj is not None, sr.out)
    if sj is None:
        sj = {}
    check("phase3corrupt.completed", sj.get("completed") is True, sj)
    check("phase3corrupt.step300", sj.get("step") == 300, sj)
    check("phase3corrupt.final_hash_matches_phase1", sj.get("final_state_hash") == ref_hash, sj)

    vr = run_cli(["verify", "--run-dir", str(run_dir)])
    vj = parse_json_stdout(vr)
    check("phase3corrupt.verify_json", vj is not None, vr.out)
    if vj is not None:
        check("phase3corrupt.verify_valid", vj.get("valid") is True, vj)
        check("phase3corrupt.verify_chain_ok", vj.get("chain_ok") is True, vj)
        check("phase3corrupt.verify_completed", vj.get("completed") is True, vj)
        check("phase3corrupt.verify_hash", vj.get("final_state_hash") == ref_hash, vj)

    objs, bad = read_audit(run_dir)
    check("phase3corrupt.audit_json", bad == 0, "bad=%d" % bad)
    check("phase3corrupt.audit_recovery", audit_has(objs, "recovery"), objs)
    check(
        "phase3corrupt.audit_recovery_has_step",
        any(o.get("action") == "recovery" and isinstance(o.get("step"), int) for o in objs),
        [o for o in objs if o.get("action") == "recovery"],
    )

    qdir = cpdir / "quarantine"
    qfiles = []
    if qdir.is_dir():
        qfiles = [p for p in qdir.rglob("*") if p.is_file()]
    check("phase3corrupt.corrupt_file_quarantined", len(qfiles) > 0,
          "quarantine files=%r" % [p.name for p in qfiles])

    chain_ok, chain_msg, latest_obj = check_chain_v2(run_dir, strict_all=True)
    check("phase3corrupt.final_chain_valid", chain_ok, chain_msg)
    if latest_obj is not None:
        check("phase3corrupt.final_checkpoint_hash", latest_obj.get("state_sha256") == ref_hash)


def phase3_fsck(tmp, ref_hash):
    run_dir, cfg_path, cfg_obj, res = start_new_run(
        tmp, "phase3-fsck-run", seed=7, width=32, steps_total=300, checkpoint_every=25
    )
    check("phase3fsck.start_exit0", res.rc == 0, res.err)
    if res.rc != 0:
        return
    try:
        truncate_run(run_dir, 150)
    except Exception as e:
        check("phase3fsck.truncate_fixture", False, repr(e))
        return

    cpdir = run_dir / "checkpoints"
    expected_latest = "step-000150.json"
    orphan_name = "step-000175.json"
    tmp_name = "step-000200.json.tmp"

    latest_path = cpdir / "LATEST"
    if latest_path.exists():
        latest_path.unlink()

    orphan_obj = {
        "version": 2,
        "step": 175,
        "cells": [0] * 32,
        "total_ones": 0,
        "state_sha256": "0" * 64,
        "prev_sha256": "f" * 64,
    }
    (cpdir / orphan_name).write_text(json.dumps(orphan_obj), encoding="utf-8")
    (cpdir / tmp_name).write_text('{"partial":', encoding="utf-8")

    fr = run_cli(["fsck", "--run-dir", str(run_dir)], timeout=30)
    check("phase3fsck.fsck_exit0", fr.rc == 0, "rc=%r stderr=%r" % (fr.rc, fr.err))
    fj = parse_json_stdout(fr)
    check("phase3fsck.fsck_json", fj is not None, "stdout=%r" % fr.out)
    if fj is None:
        fj = {}

    check(
        "phase3fsck.latest_valid_is_150",
        fj.get("latest_valid") == expected_latest,
        "latest_valid=%r" % fj.get("latest_valid"),
    )
    check(
        "phase3fsck.corrupted_is_array",
        isinstance(fj.get("corrupted"), list),
        type(fj.get("corrupted")).__name__,
    )
    check(
        "phase3fsck.quarantined_is_array",
        isinstance(fj.get("quarantined"), list),
        type(fj.get("quarantined")).__name__,
    )
    mentioned = (
        array_mentions(fj.get("corrupted"), orphan_name)
        or array_mentions(fj.get("quarantined"), orphan_name)
    )
    check("phase3fsck.orphan_reported_corrupted_or_quarantined", mentioned, fj)
    check("phase3fsck.chain_ok_true_after_repair", fj.get("chain_ok") is True, fj)

    check("phase3fsck.latest_restored", read_latest(run_dir) == expected_latest,
          read_latest(run_dir))
    active_tmp = [p.name for p in cpdir.glob("*.tmp") if p.is_file()]
    check("phase3fsck.no_active_tmp_files", not active_tmp, active_tmp)
    check("phase3fsck.orphan_removed_from_active", not (cpdir / orphan_name).exists())

    qdir = cpdir / "quarantine"
    qnames = []
    if qdir.is_dir():
        qnames = [p.name for p in qdir.rglob("*") if p.is_file()]
    check(
        "phase3fsck.orphan_in_quarantine",
        any(orphan_name in n or n == orphan_name for n in qnames),
        qnames,
    )
    check(
        "phase3fsck.tmp_in_quarantine",
        any(tmp_name in n or n == tmp_name for n in qnames),
        qnames,
    )

    chain_ok, chain_msg, _ = check_chain_v2(run_dir, strict_all=True)
    check("phase3fsck.repaired_chain_valid", chain_ok, chain_msg)

    rr = run_cli(["resume", "--run-dir", str(run_dir)], timeout=60)
    check("phase3fsck.resume_after_fsck_exit0", rr.rc == 0,
          "rc=%r stderr=%r" % (rr.rc, rr.err))
    if rr.rc != 0:
        return

    sr = run_cli(["status", "--run-dir", str(run_dir), "--json"])
    sj = parse_json_stdout(sr)
    check("phase3fsck.final_status_json", sj is not None, sr.out)
    if sj is None:
        sj = {}
    check("phase3fsck.final_completed", sj.get("completed") is True, sj)
    check("phase3fsck.final_hash_matches_phase1", sj.get("final_state_hash") == ref_hash, sj)

    vr = run_cli(["verify", "--run-dir", str(run_dir)])
    vj = parse_json_stdout(vr)
    check("phase3fsck.final_verify_json", vj is not None, vr.out)
    if vj is not None:
        check("phase3fsck.final_verify_valid", vj.get("valid") is True, vj)
        check("phase3fsck.final_verify_chain_ok", vj.get("chain_ok") is True, vj)
        check("phase3fsck.final_verify_completed", vj.get("completed") is True, vj)
        check("phase3fsck.final_verify_hash", vj.get("final_state_hash") == ref_hash, vj)


def phase4_v1_migration(tmp, ref_hash):
    run_dir, cfg_path, cfg_obj, res = start_new_run(
        tmp, "phase4-v1-run", seed=7, width=32, steps_total=300, checkpoint_every=25
    )
    check("phase4.start_exit0", res.rc == 0, res.err)
    if res.rc != 0:
        return
    try:
        truncate_run(run_dir, 125)
    except Exception as e:
        check("phase4.truncate_fixture", False, repr(e))
        return

    cpdir = run_dir / "checkpoints"
    p125 = cpdir / "step-000125.json"
    try:
        o = load_json_file(p125)
        energy = o["total_ones"]
        cells = o["cells"]
        step = o["step"]
        prev = o["prev_sha256"]
        v1 = {
            "version": 1,
            "step": step,
            "cells": cells,
            "energy": energy,
            "state_sha256": canonical_sha256({
                "step": step,
                "cells": cells,
                "energy": energy,
            }),
            "prev_sha256": prev,
        }
        p125.write_text(json.dumps(v1), encoding="utf-8")
    except Exception as e:
        check("phase4.rewrite_latest_as_v1", False, repr(e))
        return

    rr = run_cli(["resume", "--run-dir", str(run_dir)], timeout=60)
    check("phase4.resume_exit0", rr.rc == 0, "rc=%r stderr=%r" % (rr.rc, rr.err))
    if rr.rc != 0:
        return

    objs, bad = read_audit(run_dir)
    check("phase4.audit_json", bad == 0, "bad=%d" % bad)
    check("phase4.audit_checkpoint_migrated", audit_has(objs, "checkpoint_migrated"), objs)
    check(
        "phase4.audit_migrated_has_step",
        any(
            o.get("action") == "checkpoint_migrated" and isinstance(o.get("step"), int)
            for o in objs
        ),
        [o for o in objs if o.get("action") == "checkpoint_migrated"],
    )

    try:
        migrated = load_json_file(p125)
        migrated_ok = (
            migrated.get("version") == 2
            and migrated.get("total_ones") == energy
            and "energy" not in migrated
            and migrated.get("state_sha256") == canonical_sha256({
                "step": step,
                "cells": cells,
                "total_ones": energy,
            })
        )
        check("phase4.latest_checkpoint_migrated_to_v2", migrated_ok, migrated)
    except Exception as e:
        check("phase4.read_migrated_checkpoint", False, repr(e))

    sr = run_cli(["status", "--run-dir", str(run_dir), "--json"])
    sj = parse_json_stdout(sr)
    check("phase4.final_status_json", sj is not None, sr.out)
    if sj is None:
        sj = {}
    check("phase4.completed", sj.get("completed") is True, sj)
    check("phase4.final_hash_matches_phase1", sj.get("final_state_hash") == ref_hash, sj)

    vr = run_cli(["verify", "--run-dir", str(run_dir)])
    vj = parse_json_stdout(vr)
    check("phase4.verify_json", vj is not None, vr.out)
    if vj is not None:
        check("phase4.verify_valid", vj.get("valid") is True, vj)
        check("phase4.verify_chain_ok", vj.get("chain_ok") is True, vj)
        check("phase4.verify_completed", vj.get("completed") is True, vj)
        check("phase4.verify_hash", vj.get("final_state_hash") == ref_hash, vj)

    chain_ok, chain_msg, _ = check_chain_v2(run_dir, strict_all=True)
    check("phase4.final_chain_valid", chain_ok, chain_msg)


def phase4_successor_prev_repair(tmp, ref_hash):
    run_dir, cfg_path, cfg_obj, res = start_new_run(
        tmp, "phase4-successor-run", seed=7, width=32, steps_total=300, checkpoint_every=25
    )
    check("phase4succ.start_exit0", res.rc == 0, res.err)
    if res.rc != 0:
        return
    try:
        truncate_run(run_dir, 125)
    except Exception as e:
        check("phase4succ.truncate_fixture", False, repr(e))
        return

    cpdir = run_dir / "checkpoints"
    p100 = cpdir / "step-000100.json"
    p125 = cpdir / "step-000125.json"
    try:
        o100 = load_json_file(p100)
        energy = o100["total_ones"]
        cells = o100["cells"]
        step100 = o100["step"]
        v1_sha = canonical_sha256({
            "step": step100,
            "cells": cells,
            "energy": energy,
        })
        v1 = {
            "version": 1,
            "step": step100,
            "cells": cells,
            "energy": energy,
            "state_sha256": v1_sha,
            "prev_sha256": o100["prev_sha256"],
        }
        p100.write_text(json.dumps(v1), encoding="utf-8")

        # Keep the old chain valid under v1 semantics.
        o125 = load_json_file(p125)
        o125["prev_sha256"] = v1_sha
        p125.write_text(json.dumps(o125), encoding="utf-8")
    except Exception as e:
        check("phase4succ.prepare_v1_chain", False, repr(e))
        return

    rr = run_cli(["resume", "--run-dir", str(run_dir)], timeout=60)
    check("phase4succ.resume_exit0", rr.rc == 0, "rc=%r stderr=%r" % (rr.rc, rr.err))
    if rr.rc != 0:
        return

    try:
        m100 = load_json_file(p100)
        m125 = load_json_file(p125)
        new100_sha = canonical_sha256({
            "step": 100,
            "cells": m100.get("cells"),
            "total_ones": m100.get("total_ones"),
        })
        check(
            "phase4succ.v1_migrated_to_v2",
            m100.get("version") == 2 and "energy" not in m100,
            m100,
        )
        check(
            "phase4succ.successor_prev_repaired",
            m100.get("state_sha256") == new100_sha
            and m125.get("prev_sha256") == new100_sha,
            "step100_sha=%r step125_prev=%r expected=%r"
            % (m100.get("state_sha256"), m125.get("prev_sha256"), new100_sha),
        )
    except Exception as e:
        check("phase4succ.inspect_migrated_chain", False, repr(e))

    objs, bad = read_audit(run_dir)
    check("phase4succ.audit_json", bad == 0, "bad=%d" % bad)
    check("phase4succ.audit_migration", audit_has(objs, "checkpoint_migrated"), objs)

    sr = run_cli(["status", "--run-dir", str(run_dir), "--json"])
    sj = parse_json_stdout(sr)
    check("phase4succ.final_status_json", sj is not None, sr.out)
    if sj is not None:
        check("phase4succ.completed", sj.get("completed") is True, sj)
        check("phase4succ.final_hash", sj.get("final_state_hash") == ref_hash, sj)

    ok, msg, _ = check_chain_v2(run_dir, strict_all=True)
    check("phase4succ.final_chain_valid", ok, msg)


def phase5_lock_and_validation(tmp, ref_hash):
    run_dir, cfg_path, cfg_obj, res = start_new_run(
        tmp, "phase5-lock-run", seed=7, width=32, steps_total=300, checkpoint_every=25
    )
    check("phase5.start_exit0", res.rc == 0, res.err)
    if res.rc != 0:
        return
    try:
        truncate_run(run_dir, 100)
    except Exception as e:
        check("phase5.truncate_fixture", False, repr(e))
        return

    env = cli_env({"SIMRUN_LOCK_HOLD_MS": "3000"})
    try:
        p1 = subprocess.Popen(
            cli_cmd(["resume", "--run-dir", str(run_dir), "--max-steps", "25"]),
            cwd=str(WORKSPACE),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except Exception as e:
        check("phase5.launch_first_process", False, repr(e))
        return

    time.sleep(0.18)
    r2 = run_cli(
        ["resume", "--run-dir", str(run_dir), "--max-steps", "25"],
        timeout=10,
    )
    check("phase5.second_exit_code_3", r2.rc == 3, "rc=%r stderr=%r" % (r2.rc, r2.err))
    second_lines = r2.err.splitlines()
    first_line = second_lines[0] if second_lines else ""
    check("phase5.second_stderr_locked_prefix", first_line.startswith("LOCKED:"),
          "stderr=%r" % r2.err)

    try:
        out1, err1 = p1.communicate(timeout=15)
        rc1 = p1.returncode
    except subprocess.TimeoutExpired:
        p1.kill()
        out1, err1 = p1.communicate(timeout=5)
        rc1 = None
    check("phase5.first_exit0", rc1 == 0, "rc=%r stderr=%r" % (rc1, err1))

    # Lock must be released after first process exits; resume should finish.
    rr = run_cli(["resume", "--run-dir", str(run_dir)], timeout=60)
    check("phase5.resume_after_lock_release_exit0", rr.rc == 0,
          "rc=%r stderr=%r" % (rr.rc, rr.err))

    sr = run_cli(["status", "--run-dir", str(run_dir), "--json"])
    sj = parse_json_stdout(sr)
    check("phase5.final_status_json", sj is not None, sr.out)
    if sj is not None:
        check("phase5.final_completed", sj.get("completed") is True, sj)
        check("phase5.final_hash", sj.get("final_state_hash") == ref_hash, sj)

    # Parameter validation: max-steps <= 0 gives exit code 2 and no state mutation.
    invalid_dir, cfg2, cfg_obj2, res2 = start_new_run(
        tmp, "phase5-invalid-run", seed=7, width=32, steps_total=300, checkpoint_every=25
    )
    check("phase5.invalid_fixture_start_exit0", res2.rc == 0, res2.err)
    if res2.rc != 0:
        return
    try:
        truncate_run(invalid_dir, 100)
    except Exception as e:
        check("phase5.invalid_truncate_fixture", False, repr(e))
        return

    cpdir = invalid_dir / "checkpoints"
    before_names = sorted(
        p.name for p in cpdir.iterdir()
        if p.is_file() and re.fullmatch(r"step-\d{6}\.json", p.name)
    )
    before_latest = read_latest(invalid_dir)
    before_sr = run_cli(["status", "--run-dir", str(invalid_dir), "--json"])
    before_sj = parse_json_stdout(before_sr)
    check("phase5.invalid_before_status_json", before_sj is not None, before_sr.out)
    before_step = before_sj.get("step") if before_sj else None

    r0 = run_cli(
        ["resume", "--run-dir", str(invalid_dir), "--max-steps", "0"],
        timeout=10,
    )
    rneg = run_cli(
        ["resume", "--run-dir", str(invalid_dir), "--max-steps", "-5"],
        timeout=10,
    )
    check("phase5.max_steps_zero_exit2", r0.rc == 2, "rc=%r stderr=%r" % (r0.rc, r0.err))
    check("phase5.max_steps_negative_exit2", rneg.rc == 2,
          "rc=%r stderr=%r" % (rneg.rc, rneg.err))

    after_names = sorted(
        p.name for p in cpdir.iterdir()
        if p.is_file() and re.fullmatch(r"step-\d{6}\.json", p.name)
    )
    after_latest = read_latest(invalid_dir)
    after_sr = run_cli(["status", "--run-dir", str(invalid_dir), "--json"])
    after_sj = parse_json_stdout(after_sr)
    after_step = after_sj.get("step") if after_sj else None

    check("phase5.invalid_no_checkpoint_written", before_names == after_names,
          "before=%r after=%r" % (before_names, after_names))
    check("phase5.invalid_latest_unchanged", before_latest == after_latest,
          "before=%r after=%r" % (before_latest, after_latest))
    check("phase5.invalid_status_unchanged", before_step == after_step == 100,
          "before=%r after=%r" % (before_step, after_step))


def extra_default_width_and_unaligned(tmp):
    # Default width=64 when width is omitted.
    run_dir, cfg_path, cfg_obj, res = start_new_run(
        tmp, "default-width-run", seed=11, width="default",
        steps_total=30, checkpoint_every=7
    )
    check("extra.default_width_start_exit0", res.rc == 0, res.err)
    if res.rc == 0:
        ref_hash, _ = reference_run(11, 64, 30)
        sr = run_cli(["status", "--run-dir", str(run_dir), "--json"])
        sj = parse_json_stdout(sr)
        check("extra.default_width_status_json", sj is not None, sr.out)
        if sj is not None:
            check("extra.default_width_completed", sj.get("completed") is True, sj)
            check("extra.default_width_hash", sj.get("final_state_hash") == ref_hash, sj)
        ok, msg, _ = check_chain_v2(run_dir, strict_all=True)
        check("extra.default_width_chain", ok, msg)

    # Resume must persist a checkpoint at an unaligned max-steps boundary.
    run2, cfg2, cfg_obj2, res2 = start_new_run(
        tmp, "unaligned-resume-run", seed=7, width=32,
        steps_total=300, checkpoint_every=25
    )
    check("extra.unaligned_start_exit0", res2.rc == 0, res2.err)
    if res2.rc == 0:
        try:
            truncate_run(run2, 0)
            rr1 = run_cli(["resume", "--run-dir", str(run2), "--max-steps", "7"])
            check("extra.unaligned_resume1_exit0", rr1.rc == 0,
                  "rc=%r stderr=%r" % (rr1.rc, rr1.err))
            s1 = parse_json_stdout(run_cli(["status", "--run-dir", str(run2), "--json"]))
            check("extra.unaligned_step7", s1 is not None and s1.get("step") == 7, s1)

            rr2 = run_cli(["resume", "--run-dir", str(run2), "--max-steps", "8"])
            check("extra.unaligned_resume2_exit0", rr2.rc == 0,
                  "rc=%r stderr=%r" % (rr2.rc, rr2.err))
            s2 = parse_json_stdout(run_cli(["status", "--run-dir", str(run2), "--json"]))
            check("extra.unaligned_step15", s2 is not None and s2.get("step") == 15, s2)
        except Exception as e:
            check("extra.unaligned_fixture", False, repr(e))


def main():
    global WORKSPACE
    if len(sys.argv) != 2:
        check("cli.argument_count", False, "usage: python3 check.py <workspace_dir>")
        print(json.dumps({"pass": False, "checks": CHECKS, "failures": FAILURES},
                         ensure_ascii=False, separators=(",", ":")))
        return 1

    WORKSPACE = Path(sys.argv[1]).resolve()
    if not WORKSPACE.is_dir():
        check("workspace.exists", False, str(WORKSPACE))
        print(json.dumps({"pass": False, "checks": CHECKS, "failures": FAILURES},
                         ensure_ascii=False, separators=(",", ":")))
        return 1

    try:
        ref_hash, ref_snapshots = reference_run(
            7, 32, 300, snapshot_steps=set(range(0, 301, 25))
        )
    except Exception as e:
        ref_hash = None
        ref_snapshots = {}
        check("reference.implementation", False, repr(e))

    with tempfile.TemporaryDirectory(prefix="simrun-check-") as td:
        tmp = Path(td)
        phases = [
            ("phase1", lambda: phase1_normal_completion(tmp, ref_hash, ref_snapshots)),
            ("phase2", lambda: phase2_slicing(tmp, ref_hash)),
            ("phase2kill", lambda: phase2_external_kill(tmp, ref_hash)),
            ("phase3corrupt", lambda: phase3_corruption_and_recovery(tmp, ref_hash)),
            ("phase3fsck", lambda: phase3_fsck(tmp, ref_hash)),
            ("phase4", lambda: phase4_v1_migration(tmp, ref_hash)),
            ("phase4succ", lambda: phase4_successor_prev_repair(tmp, ref_hash)),
            ("phase5", lambda: phase5_lock_and_validation(tmp, ref_hash)),
            ("extra", lambda: extra_default_width_and_unaligned(tmp)),
        ]
        for name, fn in phases:
            try:
                fn()
            except Exception as e:
                check(name + ".uncaught_exception", False, repr(e))

    ok = len(FAILURES) == 0 and all(c["pass"] for c in CHECKS)
    result = {"pass": ok, "checks": CHECKS, "failures": FAILURES}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        rc = main()
    except Exception as e:
        check("checker.fatal_exception", False, repr(e))
        print(json.dumps({"pass": False, "checks": CHECKS, "failures": FAILURES},
                         ensure_ascii=False, separators=(",", ":")))
        rc = 1
    sys.exit(rc)
