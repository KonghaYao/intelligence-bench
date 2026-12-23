import hashlib
import json
import os
import shutil
import tempfile
import time


def now_ms():
    return int(time.time() * 1000)


def json_text(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + '\n'


def atomic_write_text(path, text):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.tmp-', dir=parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path, obj):
    atomic_write_text(path, json_text(obj))


def write_json_if_changed(path, obj):
    text = json_text(obj)
    old = None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            old = f.read()
    except OSError:
        old = None
    if old == text:
        return False
    atomic_write_text(path, text)
    return True


def read_json(path):
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)


def sha256_file(path):
    h = hashlib.sha256()
    size = 0
    with open(path, 'rb') as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def is_sha256(value):
    if not isinstance(value, str) or len(value) != 64:
        return False
    return all(c in '0123456789abcdef' for c in value.lower())


def validate_job_name(job):
    if not isinstance(job, str) or not job:
        raise ValueError('job name must be a non-empty string')
    if job in ('.', '..') or '/' in job or '\\' in job or '\x00' in job:
        raise ValueError('invalid job name: %s' % job)
    return job


def is_safe_relpath(path):
    if not isinstance(path, str) or not path:
        return False
    if path.startswith('/'):
        return False
    parts = path.split('/')
    for part in parts:
        if part in ('', '.', '..'):
            return False
    return True


def cleanup_repo_tmp(repo):
    tmp = os.path.join(repo, 'tmp')
    if not os.path.isdir(tmp):
        return
    for name in os.listdir(tmp):
        full = os.path.join(tmp, name)
        try:
            if os.path.isdir(full) and not os.path.islink(full):
                shutil.rmtree(full)
            else:
                os.unlink(full)
        except FileNotFoundError:
            pass


def ensure_repo(repo):
    os.makedirs(os.path.join(repo, 'blobs'), exist_ok=True)
    os.makedirs(os.path.join(repo, 'jobs'), exist_ok=True)
    os.makedirs(os.path.join(repo, 'quarantine'), exist_ok=True)
    os.makedirs(os.path.join(repo, 'tmp'), exist_ok=True)
    version_path = os.path.join(repo, 'repo.json')
    if not os.path.exists(version_path):
        atomic_write_json(version_path, {'schema_version': 2})
