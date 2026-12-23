"""Atomic status/checkpoint persistence and file logging."""

import hashlib
import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional


class FileLogger:
    def __init__(self, state_dir: str) -> None:
        self.log_path = Path(state_dir) / "logs" / "telemetryd.log"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def _write(self, level: str, message: str, fields: Dict[str, Any]) -> None:
        record = {
            "time": datetime.now(timezone.utc).isoformat(),
            "level": level,
            "message": message,
        }
        record.update(fields)
        try:
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
                handle.flush()
        except OSError:
            pass

    def info(self, message: str, **fields: Any) -> None:
        self._write("info", message, fields)

    def warn(self, message: str, **fields: Any) -> None:
        self._write("warn", message, fields)

    def error(self, message: str, **fields: Any) -> None:
        self._write("error", message, fields)


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            try:
                os.unlink(temp_name)
            except OSError:
                pass


def _read_json(path: Path, default: Dict[str, Any]) -> Dict[str, Any]:
    if not path.exists():
        return dict(default)
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return dict(default)


class StatusStore:
    def __init__(self, state_dir: str) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.status_path = self.state_dir / "status.json"
        self.checkpoint_path = self.state_dir / "checkpoint.json"
        self.marker_dir = self.state_dir / "fault_markers"
        self.marker_dir.mkdir(parents=True, exist_ok=True)

    def load_status(self) -> Dict[str, Any]:
        return _read_json(self.status_path, {})

    def update(self, **fields: Any) -> Dict[str, Any]:
        status = self.load_status()
        status.update(fields)
        status["updated_at"] = datetime.now(timezone.utc).isoformat()
        _atomic_write_json(self.status_path, status)
        return status

    def record_backpressure(self, active: bool, size: int, limit: int) -> None:
        status = self.load_status()
        bp = status.get("backpressure")
        if not isinstance(bp, dict):
            bp = {"active": False, "blocked_count": 0, "count": 0}
        if active:
            bp["blocked_count"] = int(bp.get("blocked_count", 0)) + 1
            bp["count"] = int(bp.get("count", 0)) + 1
            bp["last_blocked_at"] = datetime.now(timezone.utc).isoformat()
        bp["active"] = bool(active)
        bp["queue_size"] = size
        bp["queue_limit"] = limit
        bp["had_backpressure"] = bool(bp.get("blocked_count", 0) > 0 or bp.get("count", 0) > 0)
        status["backpressure"] = bp
        status["queue_size"] = size
        status["queue_limit"] = limit
        status["updated_at"] = datetime.now(timezone.utc).isoformat()
        _atomic_write_json(self.status_path, status)

    def record_rejection(self, reason: str, source: str = "config") -> None:
        status = self.load_status()
        now = datetime.now(timezone.utc).isoformat()
        status["rejected_config"] = {"reason": reason, "at": now, "source": source}
        status["config_error"] = reason
        status["updated_at"] = now
        _atomic_write_json(self.status_path, status)

    def load_checkpoint(self) -> Dict[str, Any]:
        default = {
            "completed_count": 0,
            "completed_ids": [],
            "last_id": None,
            "last_export_batch": None,
        }
        cp = _read_json(self.checkpoint_path, default)
        if not isinstance(cp.get("completed_ids"), list):
            cp["completed_ids"] = []
        if not isinstance(cp.get("completed_count"), int):
            cp["completed_count"] = len(cp["completed_ids"])
        return cp

    def write_checkpoint(self, message_id: str, exporters: Any) -> Dict[str, Any]:
        cp = self.load_checkpoint()
        ids = [str(item) for item in cp.get("completed_ids", [])]
        item_id = str(message_id)
        if item_id not in ids:
            ids.append(item_id)
        cp["completed_ids"] = ids
        cp["completed_count"] = len(ids)
        cp["last_id"] = item_id
        cp["last_export_batch"] = {
            "message_id": item_id,
            "exporters": list(exporters) if isinstance(exporters, (list, tuple)) else [exporters],
            "at": datetime.now(timezone.utc).isoformat(),
        }
        cp["updated_at"] = datetime.now(timezone.utc).isoformat()
        _atomic_write_json(self.checkpoint_path, cp)
        return cp

    def _marker_path(self, key: str) -> Path:
        digest = hashlib.sha256(str(key).encode("utf-8")).hexdigest()
        return self.marker_dir / digest

    def fault_marker_exists(self, key: str) -> bool:
        return self._marker_path(key).exists()

    def mark_fault_marker(self, key: str) -> None:
        path = self._marker_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as handle:
            handle.write(str(time.time()))
            handle.flush()
            os.fsync(handle.fileno())
