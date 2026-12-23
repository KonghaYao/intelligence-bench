import os
import sys
import json
import time
import hashlib
import tempfile
import fcntl
import shutil
import signal
import stat


def now():
    return time.time()


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        while True:
            b = f.read(1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def fsync_dir(path):
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def random_suffix():
    return os.urandom(6).hex()


def atomic_write_bytes(path, data, mode=0o644):
    parent = os.path.dirname(path) or '.'
    os.makedirs(parent, exist_ok=True)
    tmp = os.path.join(parent, '.tmp.' + str(os.getpid()) + '.' + random_suffix())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, 'wb', closefd=True) as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        fsync_dir(parent)
    except BaseException:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path, obj, mode=0o644):
    atomic_write_bytes(path, canonical(obj).encode('utf-8'), mode=mode)


def atomic_copy(src, dst, mode=None):
    parent = os.path.dirname(dst) or '.'
    os.makedirs(parent, exist_ok=True)
    tmp = os.path.join(parent, '.copy.' + str(os.getpid()) + '.' + random_suffix())
    try:
        h = hashlib.sha256()
        with open(src, 'rb') as inp, open(tmp, 'wb') as out:
            while True:
                b = inp.read(1024 * 1024)
                if not b:
                    break
                h.update(b)
                out.write(b)
            out.flush()
            os.fsync(out.fileno())
        if mode is None:
            try:
                mode = stat.S_IMODE(os.stat(src).st_mode)
            except OSError:
                mode = 0o644
        os.chmod(tmp, mode)
        os.replace(tmp, dst)
        fsync_dir(parent)
        return h.hexdigest()
    except BaseException:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path, default=None):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError, UnicodeError):
        return default


def read_bytes(path, default=None):
    try:
        with open(path, 'rb') as f:
            return f.read()
    except OSError:
        return default


def dir_size(root):
    total = 0
    if not os.path.exists(root):
        return 0
    for base, dirs, files in os.walk(root):
        dirs.sort()
        files.sort()
        for name in files:
            p = os.path.join(base, name)
            try:
                st = os.lstat(p)
                if stat.S_ISREG(st.st_mode):
                    total += st.st_size
            except OSError:
                pass
    return total


class FileLock:
    def __init__(self, path, shared=False, timeout=None):
        self.path = path
        self.shared = shared
        self.timeout = timeout
        self.fd = None
        self.wait_ms = 0.0

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
        self.fd = open(self.path, 'a+', encoding='utf-8')
        op = fcntl.LOCK_SH if self.shared else fcntl.LOCK_EX
        start = time.perf_counter()
        while True:
            try:
                fcntl.flock(self.fd.fileno(), op | fcntl.LOCK_NB)
                self.wait_ms = (time.perf_counter() - start) * 1000.0
                return self
            except (BlockingIOError, OSError):
                if self.timeout is not None and (time.perf_counter() - start) >= self.timeout:
                    try:
                        self.fd.close()
                    finally:
                        self.fd = None
                    raise TimeoutError('lock timeout: ' + self.path)
                time.sleep(0.002)

    def __exit__(self, exc_type, exc, tb):
        if self.fd is not None:
            try:
                fcntl.flock(self.fd.fileno(), fcntl.LOCK_UN)
            finally:
                self.fd.close()
                self.fd = None
        return False


def append_jsonl(path, obj):
    parent = os.path.dirname(path) or '.'
    os.makedirs(parent, exist_ok=True)
    lock_path = path + '.lock'
    lock = open(lock_path, 'a+', encoding='utf-8')
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        line = (canonical(obj) + chr(10)).encode('utf-8')
        with open(path, 'ab') as f:
            f.write(line)
            f.flush()
    finally:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        finally:
            lock.close()


def read_jsonl(path, tail_bytes=None):
    if not os.path.exists(path):
        return []
    try:
        if tail_bytes is not None:
            size = os.path.getsize(path)
            with open(path, 'rb') as f:
                if size > tail_bytes:
                    f.seek(size - tail_bytes)
                    data = f.read()
                    lines = data.splitlines()[1:]
                else:
                    data = f.read()
                    lines = data.splitlines()
        else:
            with open(path, 'rb') as f:
                lines = f.read().splitlines()
    except OSError:
        return []
    result = []
    for line in lines:
        if not line.strip():
            continue
        try:
            result.append(json.loads(line.decode('utf-8')))
        except Exception:
            pass
    return result


_FAULT_ALIASES = {
    'object': 'object_temp_ready',
    'object_temp': 'object_temp_ready',
    'temp_object': 'object_temp_ready',
    'before_object_rename': 'object_temp_ready',
    'manifest': 'manifest_temp_ready',
    'manifest_temp': 'manifest_temp_ready',
    'pointer': 'manifest_temp_ready',
    'commit': 'manifest_temp_ready',
    'restore': 'restore_staged',
    'restore_stage': 'restore_staged',
    'restore_before_replace': 'restore_staged',
    'restore_mid': 'restore_mid',
    'reshard': 'reshard_before_switch',
    'reshard_copy': 'reshard_before_switch',
    'reshard_switch': 'reshard_after_switch',
    'gc': 'gc_mid',
    'migrate': 'migrate_mid'
}


def maybe_crash(point):
    raw = os.environ.get('CACHECTL_KILL_AT', '')
    if not raw:
        return
    points = set()
    for item in raw.split(','):
        item = item.strip()
        if not item:
            continue
        points.add(item)
        if item in _FAULT_ALIASES:
            points.add(_FAULT_ALIASES[item])
    if point in points:
        try:
            os.kill(os.getpid(), signal.SIGKILL)
        except Exception:
            os._exit(137)


def safe_rel(path):
    s = str(path).replace(chr(92), '/')
    if not s or s.startswith('/'):
        raise ValueError('unsafe relative path')
    parts = []
    for part in s.split('/'):
        if part == '' or part == '.':
            continue
        if part == '..':
            raise ValueError('path traversal')
        if not parts and ':' in part:
            raise ValueError('drive path')
        parts.append(part)
    if not parts:
        raise ValueError('empty relative path')
    return '/'.join(parts)


def safe_join(root, rel):
    rel2 = safe_rel(rel)
    full = os.path.abspath(os.path.join(root, *rel2.split('/')))
    base = os.path.abspath(root)
    if full != base and not full.startswith(base + os.sep):
        raise ValueError('path escapes root')
    return full


def pid_alive(pid):
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def quarantine_file(cache_root, kind, src, name=None):
    if not os.path.exists(src):
        return None
    qdir = os.path.join(cache_root, 'quarantine', kind)
    os.makedirs(qdir, exist_ok=True)
    base = name or os.path.basename(src)
    dst = os.path.join(qdir, str(int(time.time() * 1000)) + '-' + str(os.getpid()) + '-' + random_suffix() + '-' + base)
    try:
        os.replace(src, dst)
    except OSError:
        try:
            shutil.copy2(src, dst)
            os.unlink(src)
        except OSError:
            return None
    fsync_dir(qdir)
    return dst
