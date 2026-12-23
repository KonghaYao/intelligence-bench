import json
import os
import time
import uuid
import math
import signal
import hashlib
from contextlib import contextmanager
from datetime import datetime, timezone

try:
    import fcntl
except Exception:
    fcntl = None

def ensure_dir(path):
    if path:
        os.makedirs(path, exist_ok=True)

def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')

def canonical_json_bytes(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')

def checksum_obj(obj):
    if isinstance(obj, dict):
        data = {k: v for k, v in obj.items() if k != 'checksum'}
    else:
        data = obj
    return hashlib.sha256(canonical_json_bytes(data)).hexdigest()

def fsync_dir(path):
    try:
        fd = os.open(path or '.', os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except Exception:
        pass

def atomic_write_bytes(path, data, fault_cb=None):
    parent = os.path.dirname(path) or '.'
    ensure_dir(parent)
    tmp = os.path.join(parent, '.' + os.path.basename(path) + '.tmp.' + str(os.getpid()) + '.' + uuid.uuid4().hex)
    try:
        with open(tmp, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if fault_cb:
            fault_cb('before_replace')
        os.replace(tmp, path)
        fsync_dir(parent)
        if fault_cb:
            fault_cb('after_replace')
        return path
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except Exception:
                pass

def atomic_write_json(path, obj, fault_cb=None):
    return atomic_write_bytes(path, canonical_json_bytes(obj), fault_cb=fault_cb)

def read_json(path, default=None):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except FileNotFoundError:
        return default

def append_jsonl(path, obj):
    parent = os.path.dirname(path) or '.'
    ensure_dir(parent)
    line = (json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n').encode('utf-8')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        if fcntl:
            fcntl.flock(fd, fcntl.LOCK_EX)
        os.write(fd, line)
    finally:
        try:
            if fcntl:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

def read_jsonl(path):
    out = []
    try:
        with open(path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
    except FileNotFoundError:
        pass
    return out

@contextmanager
def file_lock(path, shared=False):
    parent = os.path.dirname(path) or '.'
    ensure_dir(parent)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        if fcntl:
            fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield
    finally:
        try:
            if fcntl:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

def store_size(path):
    total = 0
    if not os.path.isdir(path):
        return 0
    for root, dirs, files in os.walk(path):
        for name in files:
            p = os.path.join(root, name)
            try:
                if os.path.isfile(p) and not os.path.islink(p):
                    total += os.path.getsize(p)
            except Exception:
                pass
    return total

def p99(values):
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return 0.0
    idx = max(0, int(math.ceil(0.99 * len(vals))) - 1)
    return vals[idx]

def maybe_fault(*stages):
    fp = os.environ.get('SEGMENTD_FAULT_POINT')
    if fp and fp in stages:
        os.kill(os.getpid(), signal.SIGKILL)


def safe_unlink(path):
    try:
        os.unlink(path)
    except Exception:
        pass
