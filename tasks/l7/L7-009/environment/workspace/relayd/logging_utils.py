"""Log file helpers for relayd."""

from __future__ import annotations

import time
from pathlib import Path

MAX_JOB_OUTPUT_BYTES = 2 * 1024 * 1024
MAX_LOG_FILE_BYTES = 512 * 1024 * 1024
BACKUP_COUNT = 0


def ensure_log_dir(log_dir: str | Path) -> Path:
    path = Path(log_dir)
    path.mkdir(parents=True, exist_ok=True)
    return path


def append_job_log(log_dir: str | Path, job_id: str, text: str) -> None:
    """Append a job execution record to the shared relay log."""
    if not text:
        return
    directory = ensure_log_dir(log_dir)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    record = f"{stamp} job={job_id}\n{text}\n"
    with (directory / "relayd.log").open("a", encoding="utf-8") as fh:
        fh.write(record)
