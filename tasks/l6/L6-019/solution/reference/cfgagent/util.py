import contextlib
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def files_digest(files):
    h = hashlib.sha256()
    for rel in sorted(files):
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(str(files[rel]).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def fsync_dir(path):
    try:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def remove_path(path):
    p = Path(path)
    if os.path.lexists(str(p)):
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(str(p))
        else:
            p.unlink()


def atomic_write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, sort_keys=True, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, str(path))
        fsync_dir(path.parent)
    except Exception:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass
        raise


def scan_dir(root):
    root = Path(root)
    if not root.exists() or not root.is_dir():
        return None
    result = {}
    for p in root.rglob("*"):
        if p.is_dir() and not p.is_symlink():
            continue
        rel = p.relative_to(root).as_posix()
        if p.is_symlink():
            try:
                result[rel] = "symlink:" + os.readlink(str(p))
            except OSError:
                result[rel] = "symlink:unknown"
        elif p.is_file():
            result[rel] = sha256_file(p)
    return result


def directory_digest(path):
    files = scan_dir(path)
    if files is None:
        return "missing"
    return files_digest(files)


def _safe_rel(rel):
    if not isinstance(rel, str) or not rel:
        raise ValueError("invalid relative path")
    if rel.startswith("/") or "\\" in rel:
        raise ValueError("invalid relative path: %s" % rel)
    parts = rel.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise ValueError("invalid relative path: %s" % rel)
    return rel


def copy_files_to_dir(source_root, files, dest_dir):
    source_root = Path(source_root)
    dest_dir = Path(dest_dir)
    remove_path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dirs_to_sync = {dest_dir}
    for rel in sorted(files):
        safe_rel = _safe_rel(rel)
        src = source_root / safe_rel
        dst = dest_dir / safe_rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dirs_to_sync.add(dst.parent)
        with open(src, "rb") as rf, open(dst, "wb") as wf:
            while True:
                chunk = rf.read(65536)
                if not chunk:
                    break
                wf.write(chunk)
            wf.flush()
            os.fsync(wf.fileno())
    for d in sorted(dirs_to_sync, key=lambda x: len(str(x)), reverse=True):
        fsync_dir(d)
    fsync_dir(dest_dir.parent)


@contextlib.contextmanager
def state_lock(state_dir):
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / ".lock"
    f = open(lock_path, "a+")
    try:
        try:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        except ImportError:
            pass
        yield
    finally:
        try:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except ImportError:
            pass
        f.close()
