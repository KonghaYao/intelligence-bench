import json
import os
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from .util import json_compact, lock_path, now_ms

STALE_AFTER_MS = 5000
HEARTBEAT_INTERVAL_SECONDS = 1.0


class LockBusy(Exception):
    def __init__(self, message: str, status: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.status = status or {}


def _pid_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    except ValueError:
        return False


def read_lock_status(path: Path) -> Dict[str, Any]:
    status: Dict[str, Any] = {
        'path': str(path),
        'exists': False,
        'live': False,
        'stale': False,
        'pid_alive': False,
        'heartbeat_age_ms': None,
        'data': None,
        'error': None,
    }
    if not path.exists():
        return status

    status['exists'] = True
    try:
        raw = path.read_text(encoding='utf-8')
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError('lock JSON is not an object')
        status['data'] = data
        pid = int(data.get('pid', -1))
        heartbeat = int(data.get('heartbeat_at_ms', 0))
        pid_alive = _pid_exists(pid)
        age = now_ms() - heartbeat
        status['pid_alive'] = pid_alive
        status['heartbeat_age_ms'] = age
        stale = (not pid_alive) or age > STALE_AFTER_MS
        status['stale'] = stale
        status['live'] = not stale
    except Exception as exc:
        status['error'] = str(exc)
        try:
            age_seconds = time.time() - path.stat().st_mtime
        except OSError:
            age_seconds = 0.0
        stale = age_seconds > (STALE_AFTER_MS / 1000.0)
        status['stale'] = stale
        status['live'] = not stale
    return status


class FileLock:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self.path = lock_path(db_path)
        self.token = uuid.uuid4().hex
        self.pid = os.getpid()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._acquired = False

    def _payload(self) -> Dict[str, Any]:
        return {
            'pid': self.pid,
            'heartbeat_at_ms': now_ms(),
            'token': self.token,
            'host': socket.gethostname(),
        }

    def _create_exclusive(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        try:
            fd = os.open(str(self.path), flags, 0o644)
        except FileExistsError:
            return False
        try:
            os.write(fd, json_compact(self._payload()).encode('utf-8'))
        finally:
            os.close(fd)
        return True

    def _beat(self) -> None:
        if not self._acquired:
            return
        tmp = Path(str(self.path) + '.hb.' + self.token + '.tmp')
        try:
            tmp.write_text(json_compact(self._payload()), encoding='utf-8')
            os.replace(tmp, self.path)
        except OSError:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(HEARTBEAT_INTERVAL_SECONDS):
            self._beat()

    def acquire(self) -> None:
        while True:
            if self._create_exclusive():
                self._acquired = True
                self._thread = threading.Thread(target=self._heartbeat_loop, daemon=True)
                self._thread.start()
                return

            status = read_lock_status(self.path)
            if not status.get('stale'):
                raise LockBusy('SchemaGuard lock is held by a live process', status)

            # Stale lock: remove and retry with O_EXCL to avoid clobbering a
            # lock acquired by another process in the meantime.
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                time.sleep(0.05)

    def release(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        if not self._acquired:
            return
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding='utf-8'))
                if isinstance(data, dict) and data.get('token') == self.token:
                    self.path.unlink()
        except (OSError, ValueError):
            pass
        finally:
            self._acquired = False

    def __enter__(self) -> 'FileLock':
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
