"""Job execution and worker loops with lease, retry and drain hardening."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import uuid
from pathlib import Path

from .logging_utils import append_job_log
from .retry import classify_failure, compute_backoff
from .store import (
    active_count,
    claim_next,
    complete_job_with_effect,
    connect,
    finish_job,
    refresh_lease,
    requeue_job,
)

DEFAULT_POLL_INTERVAL = 0.05
DEFAULT_DRAIN_TIMEOUT = 8.0
MAX_STORED_ERROR = 2000


class WorkerControl:
    def __init__(self, stop_event):
        self.stop_event = stop_event
        self.drain_deadline: float | None = None

    def should_abort(self) -> bool:
        if self.drain_deadline is None or not self.stop_event.is_set():
            return False
        return time.monotonic() >= self.drain_deadline


def _truncate_error(text: str) -> str:
    if len(text) <= MAX_STORED_ERROR:
        return text
    return text[:MAX_STORED_ERROR] + "... [truncated]"


def execute_job(
    conn,
    job,
    log_dir,
    retry_base=0.2,
    retry_max=30.0,
    worker_id="worker",
    lease_seconds=30.0,
    control=None,
):
    job_id = job["id"]
    command = job["command"]
    cwd = job.get("cwd")
    timeout = float(job.get("timeout_sec") or 30.0)
    started = time.monotonic()
    last_lease = started
    timed_out = False
    aborted = False
    stdout = ""
    stderr = ""
    returncode = None

    try:
        proc = subprocess.Popen(
            command,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except Exception as exc:  # noqa: BLE001
        returncode = 127
        stderr = f"execution error: {exc}"
    else:
        while True:
            try:
                stdout, stderr = proc.communicate(timeout=0.1)
                returncode = proc.returncode
                break
            except subprocess.TimeoutExpired:
                now = time.monotonic()
                if lease_seconds and now - last_lease >= max(0.05, lease_seconds / 3.0):
                    refresh_lease(conn, job_id, worker_id, lease_seconds)
                    last_lease = now
                if control is not None and control.should_abort():
                    proc.kill()
                    stdout, stderr = proc.communicate()
                    returncode = proc.returncode
                    aborted = True
                    break
                if now - started >= timeout:
                    proc.kill()
                    stdout, stderr = proc.communicate()
                    returncode = proc.returncode
                    timed_out = True
                    stderr = (stderr or "") + "\ntimeout"
                    break

    stdout = stdout or ""
    stderr = stderr or ""
    log_text = stdout
    if stderr:
        log_text = (log_text + "\n" + stderr).strip()
    append_job_log(log_dir, job_id, log_text)

    if returncode == 0 and not timed_out and not aborted:
        try:
            complete_job_with_effect(
                conn, job_id, job.get("side_effect"), result={"exit_code": 0}
            )
        except Exception as exc:  # noqa: BLE001
            finish_job(
                conn,
                job_id,
                "failed",
                error=_truncate_error(f"effect error: {exc}"),
                dead_letter=True,
                failure_kind="permanent",
            )
        return

    error = _truncate_error((stderr or "").strip() or f"exit code {returncode}")
    if aborted:
        requeue_job(conn, job_id, "drained on shutdown", failure_kind="interrupted")
        return
    if timed_out:
        error = "timeout: " + error
    kind = classify_failure(returncode, stderr, timed_out=timed_out)
    attempts = int(job.get("attempts") or 0)
    max_attempts = int(job.get("max_attempts") or 1)
    if kind == "permanent" or attempts >= max_attempts:
        finish_job(
            conn,
            job_id,
            "failed",
            error=error,
            dead_letter=True,
            failure_kind="permanent" if kind == "permanent" else "max_attempts",
        )
        return
    delay = compute_backoff(attempts, retry_base, retry_max)
    requeue_job(
        conn,
        job_id,
        error,
        next_run_at=time.time() + delay,
        failure_kind=kind,
    )


def run_one(conn, worker_id, log_dir, lease_seconds, retry_base, retry_max, control=None):
    job = claim_next(conn, worker_id, lease_seconds=lease_seconds)
    if job is None:
        return False
    execute_job(
        conn,
        job,
        log_dir,
        retry_base=retry_base,
        retry_max=retry_max,
        worker_id=worker_id,
        lease_seconds=lease_seconds,
        control=control,
    )
    return True


def worker_loop(
    conn,
    worker_id,
    log_dir,
    lease_seconds,
    retry_base,
    retry_max,
    stop_event,
    control=None,
    poll_interval=0.05,
):
    if control is None:
        control = WorkerControl(stop_event)
    while not stop_event.is_set():
        did_work = run_one(
            conn, worker_id, log_dir, lease_seconds, retry_base, retry_max, control=control
        )
        if not did_work:
            stop_event.wait(poll_interval)


def run_until_empty(
    db_path,
    workers,
    log_dir,
    lease_seconds,
    retry_base,
    retry_max,
    stop_event=None,
    drain_timeout=DEFAULT_DRAIN_TIMEOUT,
):
    if stop_event is None:
        stop_event = threading.Event()
    control = WorkerControl(stop_event)
    threads = []

    def target(index):
        conn = connect(db_path)
        try:
            worker_loop(
                conn,
                f"worker-{os.getpid()}-{index}-{uuid.uuid4().hex[:6]}",
                log_dir,
                lease_seconds,
                retry_base,
                retry_max,
                stop_event,
                control=control,
            )
        finally:
            conn.close()

    for index in range(max(1, int(workers))):
        thread = threading.Thread(target=target, args=(index,), daemon=True)
        thread.start()
        threads.append(thread)

    monitor = connect(db_path)
    try:
        while not stop_event.is_set():
            if active_count(monitor) == 0:
                break
            time.sleep(0.05)
        stop_event.set()
        control.drain_deadline = time.monotonic() + float(drain_timeout)
    finally:
        deadline = time.monotonic() + float(drain_timeout) + 0.5
        for thread in threads:
            remaining = max(0.0, deadline - time.monotonic())
            thread.join(timeout=remaining)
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
    control = WorkerControl(stop_event)
    threads = []

    def target(index):
        conn = connect(db_path)
        try:
            worker_loop(
                conn,
                f"worker-{os.getpid()}-{index}-{uuid.uuid4().hex[:6]}",
                log_dir,
                lease_seconds,
                retry_base,
                retry_max,
                stop_event,
                control=control,
                poll_interval=poll_interval,
            )
        finally:
            conn.close()

    for index in range(max(1, int(workers))):
        thread = threading.Thread(target=target, args=(index,), daemon=True)
        thread.start()
        threads.append(thread)

    while not stop_event.is_set():
        stop_event.wait(0.05)
    control.drain_deadline = time.monotonic() + float(drain_timeout)
    deadline = control.drain_deadline + 0.5
    for thread in threads:
        remaining = max(0.0, deadline - time.monotonic())
        thread.join(timeout=remaining)
    return 0
