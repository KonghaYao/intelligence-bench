import hashlib
import json
from urllib.parse import quote

from doc_core.model.document import project_operations, state_hash
from doc_core.model.operations import canonical_bytes, dedupe_operations, normalize_operation, sha256_hex


class BatchError(ValueError):
    pass


class BatchService:
    def __init__(self, storage, log):
        self.storage = storage
        self.log = log

    def export_bytes(self, doc_id, source="local"):
        ops = dedupe_operations(self.log.load_operations(self.storage, doc_id))
        body = {
            "batch_version": 2,
            "format_version": 2,
            "doc_id": doc_id,
            "source": str(source),
            "operations": ops,
        }
        body["checksum"] = sha256_hex(canonical_bytes(body))
        return canonical_bytes(body) + b"\n"

    def parse_bytes(self, data):
        try:
            obj = json.loads(data.decode("utf-8"))
        except Exception as exc:
            raise BatchError("invalid batch encoding: %s" % exc)
        if not isinstance(obj, dict):
            raise BatchError("batch must be an object")
        if obj.get("batch_version") != 2:
            raise BatchError("unsupported batch version")
        given = obj.get("checksum")
        body = dict(obj)
        body.pop("checksum", None)
        expected = sha256_hex(canonical_bytes(body))
        if not given or given != expected:
            raise BatchError("batch checksum mismatch")
        if not obj.get("doc_id"):
            raise BatchError("batch doc_id is required")
        ops = obj.get("operations")
        if not isinstance(ops, list):
            raise BatchError("batch operations must be a list")
        normalized = []
        for index, raw in enumerate(ops):
            op = normalize_operation(
                raw,
                default_doc_id=obj["doc_id"],
                default_clock=index + 1,
                default_replica="remote",
            )
            normalized.append(op)
        return {
            "batch_version": 2,
            "format_version": obj.get("format_version", 2),
            "doc_id": obj["doc_id"],
            "source": obj.get("source", ""),
            "operations": dedupe_operations(normalized),
            "checksum": given,
        }

    def import_bytes(self, doc_id, data):
        batch = self.parse_bytes(data)
        if batch["doc_id"] != doc_id:
            raise BatchError("batch belongs to document %s, not %s" % (batch["doc_id"], doc_id))
        merged = self.log.merge_operations(self.storage, doc_id, batch["operations"])
        ops = self.log.load_operations(self.storage, doc_id)
        state = project_operations(doc_id, ops)
        return {
            "doc_id": doc_id,
            "source": batch.get("source", ""),
            "added": merged["added"],
            "operation_count": len(ops),
            "state_hash": state_hash(state),
        }

    def export_to_transport(self, transport, doc_id, source="local", filename=None):
        data = self.export_bytes(doc_id, source)
        if filename is None:
            safe_source = quote(str(source), safe="") or "source"
            safe_doc = quote(str(doc_id), safe="") or "doc"
            digest = hashlib.sha256(data).hexdigest()[:10]
            filename = "batch-%s-%s-%s.json" % (safe_source, safe_doc, digest)
        path = transport.write_batch(filename, data)
        return {"filename": filename, "path": path, "bytes": len(data), "checksum": hashlib.sha256(data).hexdigest()}

    def import_from_transport(self, transport, doc_id, filename=None):
        names = [filename] if filename else transport.list_batches()
        results = []
        skipped = []
        for name in names:
            data = transport.read_batch(name)
            try:
                batch = self.parse_bytes(data)
            except BatchError as exc:
                if filename:
                    raise
                skipped.append({"filename": name, "reason": str(exc)})
                continue
            if batch["doc_id"] != doc_id:
                if filename:
                    raise BatchError("batch belongs to document %s, not %s" % (batch["doc_id"], doc_id))
                skipped.append({"filename": name, "reason": "different document"})
                continue
            result = self.import_bytes(doc_id, data)
            result["filename"] = name
            results.append(result)
        return {"doc_id": doc_id, "imported": results, "skipped": skipped}
