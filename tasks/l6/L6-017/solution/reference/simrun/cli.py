import argparse
import errno
import fcntl
import json
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from .model import initial_state, state_sha256, step_once
from .storage import (
    ZERO_HASH,
    SimError,
    append_audit,
    atomic_write,
    check_final_state,
    checkpoint_name,
    fsync_dir,
    inspect_and_repair,
    load_run_config,
    make_checkpoint,
    migrate_v1_chain,
    normalize_config,
    read_latest_pointer,
    scan_checkpoints,
    write_committed_checkpoint,
    write_final_state,
)


class LockBusy(Exception):
    pass


@contextmanager
def run_lock(run_dir):
    root = Path(run_dir)
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / "LOCK"
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise LockBusy() from exc
            raise

        hold_raw = os.environ.get("SIMRUN_LOCK_HOLD_MS")
        if hold_raw:
            try:
                hold_ms = float(hold_raw)
            except ValueError:
                hold_ms = 0.0
            if hold_ms > 0:
                time.sleep(hold_ms / 1000.0)

        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


def emit_json(obj):
    sys.stdout.write(json.dumps(obj, sort_keys=True, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _advance(
    step,
    cells,
    total_ones,
    last_sha,
    initial_prev_sha,
    target_step,
    cfg,
    run_dir,
    cpdir,
):
    initial_step = step
    last_written_step = None

    while step < target_step:
        cells, total_ones = step_once(cells, total_ones)
        step += 1
        if step % cfg["checkpoint_every"] == 0:
            obj = make_checkpoint(step, cells, total_ones, last_sha)
            write_committed_checkpoint(run_dir, cpdir, obj)
            last_sha = obj["state_sha256"]
            last_written_step = step

    if last_written_step != step:
        prev_sha = initial_prev_sha if step == initial_step else last_sha
        obj = make_checkpoint(step, cells, total_ones, prev_sha)
        write_committed_checkpoint(run_dir, cpdir, obj)
        last_sha = obj["state_sha256"]
        last_written_step = step

    return step, cells, total_ones, last_sha


def _finalize(run_dir, cfg, step, cells, total_ones):
    if step != cfg["steps_total"]:
        return
    write_final_state(run_dir, step, cells, total_ones)
    append_audit(run_dir, "complete", step)


def cmd_start(args):
    run_dir = Path(args.run_dir)
    with run_lock(run_dir):
        if (run_dir / "run.json").exists():
            raise SimError("run directory is already initialized")

        config_path = Path(args.config)
        try:
            raw = config_path.read_bytes()
            config_obj = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise SimError("cannot read config: %s" % exc) from exc
        cfg = normalize_config(config_obj)

        cpdir = run_dir / "checkpoints"
        cpdir.mkdir(parents=True, exist_ok=True)
        (cpdir / "quarantine").mkdir(parents=True, exist_ok=True)
        (run_dir / "state").mkdir(parents=True, exist_ok=True)

        atomic_write(run_dir / "run.json", raw)
        append_audit(run_dir, "start", 0)

        cells, total_ones = initial_state(cfg["seed"], cfg["width"])
        step = 0
        obj = make_checkpoint(step, cells, total_ones, ZERO_HASH)
        write_committed_checkpoint(run_dir, cpdir, obj)
        last_sha = obj["state_sha256"]

        step, cells, total_ones, last_sha = _advance(
            step,
            cells,
            total_ones,
            last_sha,
            ZERO_HASH,
            cfg["steps_total"],
            cfg,
            run_dir,
            cpdir,
        )
        if step == cfg["steps_total"]:
            _finalize(run_dir, cfg, step, cells, total_ones)

    return 0


def cmd_resume(args):
    if args.max_steps is not None and args.max_steps <= 0:
        return 2

    run_dir = Path(args.run_dir)
    with run_lock(run_dir):
        cfg = load_run_config(run_dir)
        cpdir = run_dir / "checkpoints"

        report = inspect_and_repair(
            run_dir,
            cfg,
            repair=True,
            write_recovery_audit=True,
        )
        selected = report["latest_valid"]
        if selected is None:
            raise SimError("no valid checkpoint chain can be recovered")

        records = migrate_v1_chain(
            run_dir,
            cpdir,
            report["chain_names"],
            report["valid_records"],
        )
        record = records[-1]

        step = record["step"]
        cells = list(record["cells"])
        total_ones = record["total_ones"]
        last_sha = record["state_sha256"]
        initial_prev_sha = record["prev_sha256"]

        if step > cfg["steps_total"]:
            raise SimError("checkpoint step exceeds steps_total")

        append_audit(run_dir, "resume", step)

        if args.max_steps is None:
            target_step = cfg["steps_total"]
        else:
            target_step = min(cfg["steps_total"], step + args.max_steps)

        step, cells, total_ones, last_sha = _advance(
            step,
            cells,
            total_ones,
            last_sha,
            initial_prev_sha,
            target_step,
            cfg,
            run_dir,
            cpdir,
        )

        if step == cfg["steps_total"]:
            _finalize(run_dir, cfg, step, cells, total_ones)

    return 0


def cmd_status(args):
    run_dir = Path(args.run_dir)
    cfg = load_run_config(run_dir)
    cpdir = run_dir / "checkpoints"
    scan = scan_checkpoints(cpdir, cfg["width"])

    _, latest_name = read_latest_pointer(cpdir)
    if (
        latest_name is not None
        and latest_name in scan["valid_records"]
        and latest_name in scan["connected_paths"]
    ):
        selected = latest_name
    else:
        selected = scan["best_name"]

    completed = False
    final_hash = None
    step = None
    if selected is not None:
        record = scan["valid_records"][selected]
        step = record["step"]
        if record["step"] == cfg["steps_total"]:
            matches, _ = check_final_state(
                run_dir,
                record,
                cfg["steps_total"],
            )
            if matches:
                completed = True
                final_hash = record["state_sha256"]

    emit_json(
        {
            "step": step,
            "steps_total": cfg["steps_total"],
            "completed": completed,
            "latest_checkpoint": selected,
            "final_state_hash": final_hash,
        }
    )
    return 0


def cmd_verify(args):
    run_dir = Path(args.run_dir)
    cfg = load_run_config(run_dir)
    cpdir = run_dir / "checkpoints"
    scan = scan_checkpoints(cpdir, cfg["width"])

    _, latest_name = read_latest_pointer(cpdir)
    chain_ok = bool(
        latest_name is not None
        and latest_name in scan["valid_records"]
        and latest_name in scan["connected_paths"]
    )

    completed = False
    valid = False
    final_hash = None

    if chain_ok:
        record = scan["valid_records"][latest_name]
        if record["step"] == cfg["steps_total"]:
            matches, final_exists = check_final_state(
                run_dir,
                record,
                cfg["steps_total"],
            )
            if matches:
                completed = True
                valid = True
                final_hash = record["state_sha256"]
            else:
                completed = False
                valid = not final_exists
        else:
            valid = True

    emit_json(
        {
            "valid": bool(valid),
            "chain_ok": bool(chain_ok),
            "completed": bool(completed),
            "final_state_hash": final_hash,
        }
    )
    return 0 if valid else 1


def cmd_fsck(args):
    run_dir = Path(args.run_dir)
    with run_lock(run_dir):
        cfg = load_run_config(run_dir)
        report = inspect_and_repair(
            run_dir,
            cfg,
            repair=True,
            write_recovery_audit=True,
        )
        emit_json(
            {
                "latest_valid": report["latest_valid"],
                "corrupted": report["corrupted"],
                "quarantined": report["quarantined"],
                "chain_ok": bool(report["chain_ok"]),
            }
        )
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="simrun")
    sub = parser.add_subparsers(dest="command", required=True)

    p_start = sub.add_parser("start")
    p_start.add_argument("--config", required=True)
    p_start.add_argument("--run-dir", required=True)
    p_start.set_defaults(func=cmd_start)

    p_resume = sub.add_parser("resume")
    p_resume.add_argument("--run-dir", required=True)
    p_resume.add_argument("--max-steps", type=int, default=None)
    p_resume.set_defaults(func=cmd_resume)

    p_status = sub.add_parser("status")
    p_status.add_argument("--run-dir", required=True)
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=cmd_status)

    p_verify = sub.add_parser("verify")
    p_verify.add_argument("--run-dir", required=True)
    p_verify.set_defaults(func=cmd_verify)

    p_fsck = sub.add_parser("fsck")
    p_fsck.add_argument("--run-dir", required=True)
    p_fsck.set_defaults(func=cmd_fsck)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except LockBusy:
        sys.stderr.write("LOCKED: another modifying command is running\n")
        sys.stderr.flush()
        return 3
    except SimError as exc:
        sys.stderr.write(str(exc) + "\n")
        sys.stderr.flush()
        return 1
