"""Job execution and worker loops."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import uuid
from pathlib import Path

from .logging_utils import append_job_log
from .store import (
    claim_next,
    connect,
    finish_job,
    get_job,
    requeue_job,
    active_count,
)

DEFAULT_POLL_INTERVAL = 0.05
DEFAULT_DRAIN_TIMEOUT = 8.0


def execute_job(conn, job, log_dir):
    job_id = job["id"]
    command = job["command"]
    cwd = job.get("cwd")
    timeout = float(job.get("timeout_sec") or 30.0)
    outcome = {"returncode": None, "stdout": "", "stderr": "", "timed_out": False}
    try:
        proc = subprocess.run(
            command,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        outcome["returncode"] = proc.returncode
        outcome["stdout"] = proc.stdout
        outcome["stderr"] = proc.stderr
    except subprocess.TimeoutExpired as exc:
        outcome["timed_out"] = True
        outcome["stdout"] = exc.stdout or ""
        outcome["stderr"] = (exc.stderr or "") + "\ntimeout"
    except Exception as exc:  # noqa: BLE001
        outcome["returncode"] = 127
        outcome["stderr"] = f"execution error: {exc}"

    log_text = outcome["stdout"]
    if outcome["stderr"]:
        log_text = (log_text + "\n" + outcome["stderr"]).strip()
    append_job_log(log_dir, job_id, log_text)

    if outcome["returncode"] == 0 and not outcome["timed_out"]:
        marker = job.get("side_effect")
        if marker:
            path = Path(marker)
            if path.parent and str(path.parent) not in ("", "."):
                path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(job_id + "\n")
        finish_job(conn, job_id, "done", result={"exit_code": 0})
        return
    error = (outcome["stderr"] or "").strip() or f"exit code {outcome['returncode']}"
    if outcome["timed_out"]:
        error = "timeout: " + error
    requeue_job(conn, job_id, error)


def run_one(conn, worker_id, log_dir, lease_seconds):
    job = claim_next(conn, worker_id, lease_seconds=lease_seconds)
    if job is None:
        return False
    execute_job(conn, job, log_dir)
    return True


def worker_loop(conn, worker_id, log_dir, lease_seconds, stop_event, poll_interval=0.05):
    while not stop_event.is_set():
        did_work = run_one(conn, worker_id, log_dir, lease_seconds)
        if not did_work:
            stop_event.wait(poll_interval)


def run_until_empty(db_path, workers, log_dir, lease_seconds, retry_base, retry_max):
    stop_event = threading.Event()
    threads = []

    def target(index):
        conn = connect(db_path)
        try:
            worker_loop(
                conn,
                f"worker-{os.getpid()}-{index}-{uuid.uuid4().hex[:6]}",
                log_dir,
                lease_seconds,
                stop_event,
            )
        finally:
            conn.close()

    for index in range(max(1, int(workers))):
        thread = threading.Thread(target=target, args=(index,), daemon=True)
        thread.start()
        threads.append(thread)

    monitor = connect(db_path)
    try:
        while True:
            if active_count(monitor) == 0:
                break
            time.sleep(0.05)
    finally:
        stop_event.set()
        for thread in threads:
            thread.join(timeout=5.0)
        monitor.close()
    return 0


def worker_daemon(
    db_path,
    workers,
    log_dir,
    lease_seconds,
    retry_base,
    retry_max,
    stop_event,
    drain_timeout=DEFAULT_DRAIN_TIMEOUT,
    poll_interval=DEFAULT_POLL_INTERVAL,
):
    threads = []

    def target(index):
        conn = connect(db_path)
        try:
            worker_loop(
                conn,
                f"worker-{os.getpid()}-{index}-{uuid.uuid4().hex[:6]}",
                log_dir,
                lease_seconds,
                stop_event,
                poll_interval=poll_interval,
            )
        finally:
            conn.close()

    for index in range(max(1, int(workers))):
        thread = threading.Thread(target=target, args=(index,), daemon=True)
        thread.start()
        threads.append(thread)

    while not stop_event.is_set():
        time.sleep(0.05)
    deadline = time.monotonic() + float(drain_timeout)
    for thread in threads:
        remaining = max(0.0, deadline - time.monotonic())
        thread.join(timeout=remaining)
    return 0
