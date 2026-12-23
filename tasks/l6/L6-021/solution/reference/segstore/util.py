import hashlib
import json
import os
import sys
import uuid
from contextlib import contextmanager


try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None


class StoreError(Exception):
    pass


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fsync_file(path, mode="rb"):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def json_bytes(obj):
    return json.dumps(
        obj, ensure_ascii=False, sort_keys=True, indent=2, separators=(",", ": ")
    ).encode("utf-8")


def atomic_write_bytes(path, data):
    parent = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(parent, exist_ok=True)
    base = os.path.basename(path)
    tmp = os.path.join(
        parent, ".%s.%d.%s.tmp" % (base, os.getpid(), uuid.uuid4().hex)
    )
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        view = memoryview(data)
        total = 0
        while total < len(view):
            n = os.write(fd, view[total:])
            if n <= 0:
                raise StoreError("short write while writing %s" % path)
            total += n
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    fsync_dir(parent)


def atomic_write_json(path, obj):
    atomic_write_bytes(path, json_bytes(obj))


def read_json(path):
    with open(path, "rb") as fh:
        return json.loads(fh.read().decode("utf-8"))


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


@contextmanager
def store_lock(directory):
    os.makedirs(directory, exist_ok=True)
    lock_path = os.path.join(directory, ".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def fault_point(name):
    if os.environ.get("SEGSTORE_FAULT") == name:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        finally:
            os._exit(70)


def remove_if_exists(path):
    try:
        os.remove(path)
        return True
    except FileNotFoundError:
        return False
