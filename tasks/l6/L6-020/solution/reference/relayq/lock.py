import json
import os
import time
from pathlib import Path

from .storage import now_ms

LOCK_STALE_MS = 5000


class WorkerLockError(RuntimeError):
    pass


def _pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _heartbeat_fresh(hb, queue_now_ms):
    if not isinstance(hb, (int, float)):
        return False
    if hb <= 0:
        return True
    wall = now_ms()
    if hb >= wall - LOCK_STALE_MS:
        return True
    if queue_now_ms is not None and hb >= queue_now_ms - LOCK_STALE_MS:
        return True
    return False


def _lock_is_stale(data, queue_now_ms):
    if not isinstance(data, dict):
        return True
    pid = data.get("pid")
    if not _pid_alive(pid):
        return True
    hb = data.get("heartbeat_at_ms")
    if hb is None:
        return False
    if isinstance(hb, (int, float)) and hb <= 0:
        return False
    return not _heartbeat_fresh(hb, queue_now_ms)


def _read_lock_file(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError, TypeError):
        return None


class WorkerLock:
    def __init__(self, path, token):
        self.path = str(path)
        self.token = token

    def update(self):
        data = _read_lock_file(self.path)
        if data is None:
            raise WorkerLockError("worker lock disappeared")
        if data.get("token") != self.token:
            raise WorkerLockError("worker lock ownership changed")
        updated = dict(data)
        updated["heartbeat_at_ms"] = now_ms()
        tmp = "%s.%s.%s.tmp" % (self.path, os.getpid(), self.token)
        try:
            with open(tmp, "wb") as handle:
                handle.write(
                    json.dumps(updated, ensure_ascii=False, separators=(",", ":")).encode(
                        "utf-8"
                    )
                )
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass

    def release(self):
        data = _read_lock_file(self.path)
        if data is not None and data.get("token") == self.token:
            try:
                os.unlink(self.path)
            except FileNotFoundError:
                pass


def acquire_worker_lock(db_path, queue_now_ms=None):
    db_abs = os.path.abspath(str(db_path))
    parent = os.path.dirname(db_abs)
    Path(parent).mkdir(parents=True, exist_ok=True)
    lock_path = os.path.join(parent, "worker.lock")
    token = "%s-%s" % (os.getpid(), int(time.time() * 1000000))

    for _ in range(20):
        try:
            fd = os.open(
                lock_path,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                0o600,
            )
            payload = {
                "pid": os.getpid(),
                "heartbeat_at_ms": now_ms(),
                "token": token,
                "started_at_ms": now_ms(),
            }
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(
                        json.dumps(
                            payload, ensure_ascii=False, separators=(",", ":")
                        ).encode("utf-8")
                    )
                    handle.flush()
                    os.fsync(handle.fileno())
            except BaseException:
                try:
                    os.unlink(lock_path)
                except FileNotFoundError:
                    pass
                raise
            return WorkerLock(lock_path, token)
        except FileExistsError:
            data = None
            for _ in range(5):
                data = _read_lock_file(lock_path)
                if data is not None:
                    break
                time.sleep(0.02)
            if data is None or _lock_is_stale(data, queue_now_ms):
                try:
                    os.unlink(lock_path)
                except FileNotFoundError:
                    pass
                continue
            raise WorkerLockError(
                "worker lock is held by live pid %s" % data.get("pid")
            )

    raise WorkerLockError("unable to acquire worker lock")
