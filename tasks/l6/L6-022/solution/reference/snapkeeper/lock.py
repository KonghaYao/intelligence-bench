import errno
import json
import os
import threading
import uuid

from . import util
from .errors import LockError


class RepoLock:
    def __init__(self, repo, stale_after_ms=5000):
        self.repo = repo
        self.stale_after_ms = stale_after_ms
        self.path = os.path.join(repo, 'repo.lock')
        self.token = None
        self._stop = threading.Event()
        self._thread = None

    def _pid_alive(self, pid):
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError as exc:
            if exc.errno == errno.ESRCH:
                return False
            return True

    def _is_stale(self, path):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                raw = json.load(f)
        except Exception:
            try:
                age = util.now_ms() - int(os.path.getmtime(path) * 1000)
            except OSError:
                return True
            return age > self.stale_after_ms
        now = util.now_ms()
        heartbeat = raw.get('heartbeat_at_ms')
        if not isinstance(heartbeat, (int, float)) or isinstance(heartbeat, bool):
            return True
        if now - int(heartbeat) > self.stale_after_ms:
            return True
        pid = raw.get('pid')
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return True
        return not self._pid_alive(pid)

    def acquire(self):
        os.makedirs(self.repo, exist_ok=True)
        for _ in range(8):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                self.token = uuid.uuid4().hex
                payload = {
                    'pid': os.getpid(),
                    'heartbeat_at_ms': util.now_ms(),
                    'acquired_at_ms': util.now_ms(),
                    'token': self.token,
                }
                try:
                    os.write(fd, util.json_text(payload).encode('utf-8'))
                    os.fsync(fd)
                finally:
                    os.close(fd)
                self._start_heartbeat()
                return self
            except FileExistsError:
                if not self._is_stale(self.path):
                    info = None
                    try:
                        with open(self.path, 'r', encoding='utf-8') as f:
                            info = json.load(f)
                    except Exception:
                        info = None
                    raise LockError('repository lock is held by a live process: %s' % info)
                try:
                    os.unlink(self.path)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    raise LockError('cannot remove stale repository lock: %s' % exc)
        raise LockError('could not acquire repository lock')

    def _start_heartbeat(self):
        self._stop.clear()

        def beat():
            while not self._stop.wait(1.0):
                try:
                    with open(self.path, 'r', encoding='utf-8') as f:
                        info = json.load(f)
                    if info.get('token') != self.token:
                        return
                    info['heartbeat_at_ms'] = util.now_ms()
                    data = util.json_text(info).encode('utf-8')
                    with open(self.path, 'r+b') as f:
                        f.seek(0)
                        f.write(data)
                        f.truncate()
                        f.flush()
                        os.fsync(f.fileno())
                except FileNotFoundError:
                    return
                except Exception:
                    pass

        self._thread = threading.Thread(target=beat, daemon=True)
        self._thread.start()

    def release(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        try:
            with open(self.path, 'r', encoding='utf-8') as f:
                info = json.load(f)
            if info.get('token') == self.token:
                os.unlink(self.path)
        except FileNotFoundError:
            pass
        except Exception:
            pass

    def __enter__(self):
        return self.acquire()

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False
