import copy
import json
import threading
import time
from pathlib import Path
from .model import flatten_document, unflatten_document
from .util import atomic_write_json, canonical_json, sha256_bytes


class V1Coordinator:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.manifest_path = self.root / "manifest.json"
        self.lock = threading.RLock()
        self.manifest = {"schema": 1, "version": 1, "revision": 0, "docs": {}}
        if self.manifest_path.exists():
            try:
                self.manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            except Exception:
                pass

    def _save(self):
        atomic_write_json(self.manifest_path, self.manifest)

    def update_document(self, doc_id, snapshot, expected_revision=None):
        with self.lock:
            cur = self.manifest["docs"].get(doc_id, {"revision": 0, "snapshot": {}})
            if expected_revision is not None and expected_revision != cur.get("revision", 0):
                return {"ok": False, "revision": cur.get("revision", 0), "snapshot": copy.deepcopy(cur.get("snapshot", {}))}
            rev = int(self.manifest.get("revision", 0)) + 1
            self.manifest["revision"] = rev
            self.manifest["docs"][doc_id] = {"revision": rev, "snapshot": copy.deepcopy(snapshot), "updated": time.time()}
            self._save()
            return {"ok": True, "revision": rev, "snapshot": copy.deepcopy(snapshot)}

    def get_document(self, doc_id):
        with self.lock:
            d = self.manifest["docs"].get(doc_id)
            if not d:
                return {"revision": 0, "snapshot": {}}
            return copy.deepcopy(d)


class V1Client:
    def __init__(self, client_id, coordinator):
        self.client_id = client_id
        self.coordinator = coordinator
        self.revisions = {}
        self.local = {}

    def edit(self, doc_id, path, value=None, deleted=False):
        cur = flatten_document(self.local.get(doc_id, {}))
        if deleted:
            cur.pop(path, None)
        else:
            cur[path] = copy.deepcopy(value)
        self.local[doc_id] = unflatten_document(cur)

    def sync(self, transfer_cb=None, doc_ids=None):
        docs = doc_ids or list(self.local.keys()) or ["main"]
        payload = {d: copy.deepcopy(self.local.get(d, {})) for d in docs}
        raw = canonical_json(payload)
        if transfer_cb:
            transfer_cb(len(raw))
        out = {}
        for d in docs:
            snap = payload[d]
            r = self.coordinator.update_document(d, snap, self.revisions.get(d))
            if r.get("ok"):
                self.revisions[d] = r["revision"]
                self.local[d] = copy.deepcopy(r["snapshot"])
            else:
                self.revisions[d] = r["revision"]
                self.local[d] = copy.deepcopy(r.get("snapshot", snap))
            out[d] = r
        return out
