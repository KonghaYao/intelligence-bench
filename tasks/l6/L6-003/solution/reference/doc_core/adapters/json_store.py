import json
import os
from pathlib import Path
from urllib.parse import quote


class StorageError(RuntimeError):
    pass


def _atomic_write_bytes(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _json_bytes(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"


class JsonStorage:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _base(self, doc_id):
        return quote(str(doc_id), safe="")

    def _doc_path(self, doc_id):
        return self.root / (self._base(doc_id) + ".doc.json")

    def _log_path(self, doc_id):
        return self.root / (self._base(doc_id) + ".log.jsonl")

    def _snapshot_path(self, doc_id):
        return self.root / (self._base(doc_id) + ".snapshot.json")

    def create_document(self, doc_id, format_version=2):
        doc_path = self._doc_path(doc_id)
        if doc_path.exists():
            return False
        meta = {"doc_id": str(doc_id), "format_version": int(format_version)}
        _atomic_write_bytes(doc_path, _json_bytes(meta))
        _atomic_write_bytes(self._log_path(doc_id), b"")
        return True

    def document_exists(self, doc_id):
        return self._doc_path(doc_id).exists()

    def _read_meta(self, doc_id):
        path = self._doc_path(doc_id)
        if not path.exists():
            raise StorageError("document not found: %s" % doc_id)
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)

    def get_format_version(self, doc_id):
        return int(self._read_meta(doc_id).get("format_version", 1))

    def set_format_version(self, doc_id, version):
        meta = self._read_meta(doc_id)
        meta["format_version"] = int(version)
        _atomic_write_bytes(self._doc_path(doc_id), _json_bytes(meta))

    def read_log_bytes(self, doc_id):
        if not self.document_exists(doc_id):
            raise StorageError("document not found: %s" % doc_id)
        path = self._log_path(doc_id)
        if not path.exists():
            return b""
        with open(path, "rb") as handle:
            return handle.read()

    def append_log_bytes(self, doc_id, data):
        if not self.document_exists(doc_id):
            raise StorageError("document not found: %s" % doc_id)
        path = self._log_path(doc_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "ab") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())

    def replace_log_bytes(self, doc_id, data):
        if not self.document_exists(doc_id):
            raise StorageError("document not found: %s" % doc_id)
        _atomic_write_bytes(self._log_path(doc_id), data)

    def read_snapshot(self, doc_id):
        if not self.document_exists(doc_id):
            raise StorageError("document not found: %s" % doc_id)
        path = self._snapshot_path(doc_id)
        if not path.exists():
            return None
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)

    def write_snapshot(self, doc_id, snapshot):
        if not self.document_exists(doc_id):
            raise StorageError("document not found: %s" % doc_id)
        _atomic_write_bytes(self._snapshot_path(doc_id), _json_bytes(snapshot))

    def list_documents(self):
        docs = []
        for path in sorted(self.root.glob("*.doc.json")):
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    docs.append(json.load(handle)["doc_id"])
            except Exception:
                continue
        return docs
