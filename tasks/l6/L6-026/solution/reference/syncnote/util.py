import json
import os
import struct
import threading
import time
import zlib
from pathlib import Path

MAX_FRAME = 128 * 1024 * 1024


def canonical_json(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def copy_json(obj):
    return json.loads(canonical_json(obj).decode("utf-8"))


def sha256_bytes(data):
    import hashlib
    return hashlib.sha256(data).hexdigest()


def sha256_obj(obj):
    return sha256_bytes(canonical_json(obj))


def fsync_dir(path):
    path = str(path)
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode("utf-8")
    tmp = path.parent / (path.name + ".tmp.%d.%d" % (os.getpid(), threading.get_ident()))
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fsync_dir(path.parent)


def atomic_write_json(path, obj):
    atomic_write(path, canonical_json(obj))


def _frame(obj):
    payload = canonical_json(obj)
    return struct.pack(">I", len(payload)) + payload + struct.pack(">I", zlib.crc32(payload) & 0xFFFFFFFF)


def append_frame(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _frame(obj)
    with open(path, "ab") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def write_frames_atomic(path, objs):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (path.name + ".tmp.%d.%d" % (os.getpid(), threading.get_ident()))
    with open(tmp, "wb") as f:
        for obj in objs:
            f.write(_frame(obj))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fsync_dir(path.parent)


def read_frames(path):
    '''Returns (objects, valid_bytes, status, corrupt_offset).
    status is ok, truncated, or corrupt. A truncated tail is crash-safe.
    '''
    path = Path(path)
    if not path.exists():
        return [], 0, "ok", None
    data = path.read_bytes()
    off = 0
    out = []
    n = len(data)
    while off < n:
        if n - off < 4:
            return out, off, "truncated", None
        ln = struct.unpack(">I", data[off:off + 4])[0]
        if ln > MAX_FRAME:
            return out, off, "corrupt", off
        total = 4 + ln + 4
        if n - off < total:
            return out, off, "truncated", None
        payload = data[off + 4:off + 4 + ln]
        want = struct.unpack(">I", data[off + 4 + ln:off + 8 + ln])[0]
        got = zlib.crc32(payload) & 0xFFFFFFFF
        if want != got:
            return out, off, "corrupt", off
        try:
            obj = json.loads(payload.decode("utf-8"))
        except Exception:
            return out, off, "corrupt", off
        out.append(obj)
        off += total
    return out, off, "ok", None


def repair_log_tail(path):
    objs, valid, status, corrupt = read_frames(path)
    if status == "truncated":
        with open(path, "r+b") as f:
            f.truncate(valid)
            f.flush()
            os.fsync(f.fileno())
        return objs, "truncated"
    if status == "corrupt":
        raise ValueError("corrupt frame at offset %s in %s" % (corrupt, path))
    return objs, "ok"


def append_jsonl(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = canonical_json(obj) + b"\n"
    with open(path, "ab") as f:
        f.write(line)
        f.flush()
        os.fsync(f.fileno())


class VirtualClock:
    def __init__(self, start=0.0):
        self._t = float(start)
        self._lock = threading.Lock()

    def __call__(self):
        with self._lock:
            return self._t

    def advance(self, delta):
        with self._lock:
            self._t += float(delta)
            return self._t

    def set(self, value):
        with self._lock:
            self._t = float(value)


def real_clock():
    return time.time()
