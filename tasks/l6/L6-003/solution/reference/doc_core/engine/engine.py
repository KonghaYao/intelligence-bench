import copy

from doc_core.model.document import copy_state, apply_operation, project_operations, state_hash
from doc_core.model.operations import dedupe_operations, normalize_operation


class DocEngine:
    def __init__(self, storage, log, clock, ids):
        self.storage = storage
        self.log = log
        self.clock = clock
        self.ids = ids

    def init_document(self, doc_id, format_version=2):
        created = self.storage.create_document(doc_id, int(format_version))
        return {"doc_id": doc_id, "created": bool(created), "format_version": int(format_version)}

    def _require_document(self, doc_id):
        if not self.storage.document_exists(doc_id):
            raise ValueError("document not found: %s" % doc_id)

    def list_operations(self, doc_id):
        self._require_document(doc_id)
        return self.log.load_operations(self.storage, doc_id)

    def _prepare_operation(self, doc_id, spec, existing_ops):
        raw = copy.deepcopy(spec)
        observed_max = max([int(op.get("clock", 0)) for op in existing_ops] or [0])
        if raw.get("clock") is None and raw.get("logical_time") is None and raw.get("seq") is None:
            raw["clock"] = self.clock.next_clock(doc_id, observed_max)
        if not raw.get("id") and not raw.get("op_id"):
            raw["id"] = self.ids.new_id()
        if not raw.get("doc_id"):
            raw["doc_id"] = doc_id
        if not raw.get("replica") and not raw.get("author"):
            raw["replica"] = "local"
        op = normalize_operation(raw, default_doc_id=doc_id, default_clock=observed_max + 1)
        if op["doc_id"] != doc_id:
            raise ValueError("operation doc_id does not match target document")
        return op

    def apply_operation(self, doc_id, spec):
        self._require_document(doc_id)
        existing = dedupe_operations(self.log.load_operations(self.storage, doc_id))
        op = self._prepare_operation(doc_id, spec, existing)
        existing_by_id = {item["id"]: item for item in existing}
        if op["id"] in existing_by_id:
            state = self.current_state(doc_id)
            return {
                "doc_id": doc_id,
                "applied": False,
                "duplicate": True,
                "operation": existing_by_id[op["id"]],
                "state_hash": state_hash(state),
                "operation_count": len(existing),
            }
        self.log.append_operation(self.storage, doc_id, op)
        new_ops = dedupe_operations(existing + [op])
        state = project_operations(doc_id, new_ops)
        return {
            "doc_id": doc_id,
            "applied": True,
            "duplicate": False,
            "operation": op,
            "state_hash": state_hash(state),
            "operation_count": len(new_ops),
        }

    def current_state(self, doc_id):
        self._require_document(doc_id)
        ops = dedupe_operations(self.log.load_operations(self.storage, doc_id))
        snapshot = self.log.load_snapshot(self.storage, doc_id)
        if snapshot is not None and self.log.validate_snapshot(snapshot, ops):
            through = list(snapshot.get("through_op_ids", []))
            state = copy_state(snapshot["state"])
            for op in ops[len(through):]:
                apply_operation(state, op)
            return state
        return project_operations(doc_id, ops)

    def status(self, doc_id):
        self._require_document(doc_id)
        ops = dedupe_operations(self.log.load_operations(self.storage, doc_id))
        snapshot = self.log.load_snapshot(self.storage, doc_id)
        snapshot_used = bool(snapshot is not None and self.log.validate_snapshot(snapshot, ops))
        state = self.current_state(doc_id)
        return {
            "doc_id": doc_id,
            "format_version": self.storage.get_format_version(doc_id),
            "operation_count": len(ops),
            "snapshot_present": snapshot is not None,
            "snapshot_valid": snapshot_used,
            "state": state,
            "state_hash": state_hash(state),
        }

    def snapshot(self, doc_id):
        self._require_document(doc_id)
        ops = dedupe_operations(self.log.load_operations(self.storage, doc_id))
        state = project_operations(doc_id, ops)
        return self.log.write_snapshot(self.storage, doc_id, state, ops)

    def compact(self, doc_id):
        self._require_document(doc_id)
        return self.log.compact(self.storage, doc_id)
