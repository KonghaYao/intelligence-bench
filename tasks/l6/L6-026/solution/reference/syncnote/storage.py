import copy
import json
import os
import shutil
import threading
import time
import urllib.parse
from pathlib import Path
from .util import atomic_write, atomic_write_json, canonical_json, fsync_dir, read_frames, repair_log_tail, sha256_obj


class NeedsMigration(Exception):
    pass


class ManifestStore:
    def __init__(self, root, create=True):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        for name in ["docs", "snapshots", "attachments", "manifests", "tmp", "quarantine", "telemetry"]:
            (self.root / name).mkdir(parents=True, exist_ok=True)
        self.manifest_path = self.root / "manifest.json"
        self.backup_path = self.root / "manifest.bak.json"
        self._lock = threading.RLock()
        self.recovered_from_backup = False
        self.manifest = None
        self._load(create)

    def _load(self, create):
        obj = None
        raw_error = None
        if self.manifest_path.exists():
            try:
                obj = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            except Exception as e:
                raw_error = e
                q = self.root / "quarantine" / ("manifest-%d.json" % time.time_ns())
                try:
                    os.replace(self.manifest_path, q)
                except OSError:
                    pass
        if obj is None and self.backup_path.exists():
            try:
                obj = json.loads(self.backup_path.read_text(encoding="utf-8"))
                self.recovered_from_backup = True
            except Exception:
                obj = None
        if obj is None:
            if create:
                obj = self._new_manifest()
            else:
                raise FileNotFoundError("manifest not found")
        schema = obj.get("schema", obj.get("version"))
        if schema == 1:
            raise NeedsMigration("v1 store requires migration")
        if schema != 2:
            raise ValueError("unsupported manifest schema: %r" % schema)
        obj.setdefault("schema", 2)
        obj.setdefault("version", 2)
        obj.setdefault("generation", 0)
        obj.setdefault("docs", {})
        self.manifest = obj
        if self.recovered_from_backup:
            try:
                atomic_write_json(self.manifest_path, self.manifest)
            except Exception:
                pass

    def _new_manifest(self):
        return {"schema": 2, "version": 2, "generation": 0, "docs": {}, "created": time.time()}

    def encode_doc(self, doc_id):
        enc = urllib.parse.quote(doc_id, safe="")
        if len(enc) > 120:
            enc = "doc-" + sha256_obj(doc_id)[:32]
        return enc

    def doc_dir(self, doc_id):
        return self.root / "docs" / self.encode_doc(doc_id)

    def ensure_doc(self, doc_id):
        with self._lock:
            if doc_id in self.manifest["docs"]:
                return self.manifest["docs"][doc_id]
            enc = self.encode_doc(doc_id)
            ddir = self.root / "docs" / enc
            ddir.mkdir(parents=True, exist_ok=True)
            entry = {
                "doc_id": doc_id,
                "log": str(Path("docs") / enc / "log-000001.wal"),
                "log_gen": 1,
                "gc_floor": 0,
                "snapshot": None,
                "previous_snapshot": None,
                "compaction_count": 0,
                "last_compaction": None,
                "gc_removed_total": 0,
                "cursors": {},
                "created": time.time()
            }
            self.manifest["docs"][doc_id] = entry
            self.save_manifest()
            return entry

    def resolve(self, rel):
        return self.root / rel

    def save_manifest(self, fault=None):
        with self._lock:
            old = self.manifest
            old_bytes = canonical_json(old)
            try:
                atomic_write(self.backup_path, old_bytes)
            except Exception:
                pass
            old["generation"] = int(old.get("generation", 0)) + 1
            data = canonical_json(old)
            tmp = self.root / "tmp" / ("manifest.%d.%d.tmp" % (os.getpid(), threading.get_ident()))
            with open(tmp, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            if fault:
                fault("manifest_before_replace")
            os.replace(tmp, self.manifest_path)
            fsync_dir(self.root)
            if fault:
                fault("manifest_after_replace")

    def quarantine_path(self, src, label="item"):
        src = Path(src)
        dst = self.root / "quarantine" / ("%s-%s-%d" % (label, src.name, time.time_ns()))
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(src, dst)
        except OSError:
            try:
                shutil.copy2(src, dst)
                os.unlink(src)
            except OSError:
                pass
        return dst

    def attachment_path(self, digest):
        return self.root / "attachments" / digest[:2] / digest


def create_v2_manifest(root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    mp = root / "manifest.json"
    if mp.exists():
        try:
            cur = json.loads(mp.read_text(encoding="utf-8"))
            if cur.get("schema") == 2 or cur.get("version") == 2:
                return cur
        except Exception:
            pass
    obj = {"schema": 2, "version": 2, "generation": 0, "docs": {}, "created": time.time()}
    atomic_write_json(mp, obj)
    return obj
