import json
import os
import time

try:
    import fcntl
except Exception:
    fcntl = None


class _Lock:
    def __init__(self, path, shared=False):
        self.path = str(path) + ".lock"
        self.shared = shared
        self.handle = None

    def __enter__(self):
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        self.handle = open(self.path, "a+")
        if fcntl is not None:
            mode = fcntl.LOCK_SH if self.shared else fcntl.LOCK_EX
            fcntl.flock(self.handle.fileno(), mode)
        return self.handle

    def __exit__(self, exc_type, exc, tb):
        try:
            if fcntl is not None and self.handle is not None:
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        finally:
            if self.handle is not None:
                self.handle.close()


def sink_lock(path, shared=False):
    return _Lock(path, shared=shared)


def _read_records_unlocked(path):
    if not os.path.exists(path):
        return []
    records = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        records.append(obj)
                except Exception:
                    continue
    except FileNotFoundError:
        return []
    return records


def read_sink_records(path):
    with sink_lock(path, shared=True):
        return _read_records_unlocked(path)


def read_sink_ids(path):
    result = []
    for record in read_sink_records(path):
        if record.get("status", "success") in ("success", "done", "committed"):
            oid = record.get("order_id")
            if oid is not None:
                result.append(str(oid))
    return result


def sink_contains(path, order_id):
    wanted = str(order_id)
    with sink_lock(path, shared=True):
        for record in _read_records_unlocked(path):
            if str(record.get("order_id")) == wanted:
                if record.get("status", "success") in ("success", "done", "committed"):
                    return True
    return False


def find_order_in_sink_unlocked(path, order_id):
    wanted = str(order_id)
    if not os.path.exists(path):
        return None
    offset = 0
    try:
        with open(path, "rb") as handle:
            for raw in handle:
                line_offset = offset
                offset += len(raw)
                text = raw.decode("utf-8", "ignore").strip()
                if not text:
                    continue
                try:
                    record = json.loads(text)
                except Exception:
                    continue
                if str(record.get("order_id")) == wanted and record.get("status", "success") in ("success", "done", "committed"):
                    return line_offset
    except FileNotFoundError:
        return None
    return None


def append_success_unlocked(path, order_id, tenant_id=None, partition_id=None, epoch=None, extra=None):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    record = {
        "order_id": str(order_id),
        "tenant_id": str(tenant_id) if tenant_id is not None else None,
        "status": "success",
        "partition_id": partition_id,
        "epoch": epoch,
        "ts": time.time()
    }
    if extra:
        record.update(extra)
    payload = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        offset = os.fstat(fd).st_size
        os.write(fd, payload)
        return offset
    finally:
        os.close(fd)
