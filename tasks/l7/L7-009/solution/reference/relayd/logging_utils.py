"""Bounded rotating job log helpers."""

from __future__ import annotations

import threading
import time
from pathlib import Path

MAX_JOB_OUTPUT_BYTES = 2048
MAX_LOG_FILE_BYTES = 512 * 1024
BACKUP_COUNT = 2
_LOCK = threading.Lock()


def ensure_log_dir(log_dir: str | Path) -> Path:
    path = Path(log_dir)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _truncate_text(text: str) -> str:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= MAX_JOB_OUTPUT_BYTES:
        return text
    clipped = encoded[:MAX_JOB_OUTPUT_BYTES].decode("utf-8", errors="ignore")
    return clipped + "\n... [truncated]"


def _rotate(log_path: Path) -> None:
    if BACKUP_COUNT <= 0:
        try:
            log_path.unlink()
        except FileNotFoundError:
            pass
        return
    oldest = log_path.with_name(log_path.name + f".{BACKUP_COUNT}")
    if oldest.exists():
        oldest.unlink()
    for index in range(BACKUP_COUNT - 1, 0, -1):
        src = log_path.with_name(log_path.name + f".{index}")
        dst = log_path.with_name(log_path.name + f".{index + 1}")
        if src.exists():
            src.replace(dst)
    if log_path.exists():
        log_path.replace(log_path.with_name(log_path.name + ".1"))


def append_job_log(log_dir: str | Path, job_id: str, text: str) -> None:
    """Append a truncated execution record, rotating the shared relay log."""
    if not text:
        return
    directory = ensure_log_dir(log_dir)
    log_path = directory / "relayd.log"
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    record = f"{stamp} job={job_id}\n{_truncate_text(text)}\n"
    payload = record.encode("utf-8", errors="replace")
    with _LOCK:
        try:
            current_size = log_path.stat().st_size if log_path.exists() else 0
        except OSError:
            current_size = 0
        if current_size + len(payload) > MAX_LOG_FILE_BYTES:
            _rotate(log_path)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(record)
