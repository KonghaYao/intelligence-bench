from doc_core.log.codec import (
    build_snapshot,
    encode_records,
    make_op_record,
    read_valid_prefix,
    record_to_operation,
    validate_snapshot_against_ops,
)
from doc_core.model.document import project_operations
from doc_core.model.operations import dedupe_operations, normalize_operation


class OperationLog:
    def append_operation(self, storage, doc_id, op):
        normalized = normalize_operation(op, default_doc_id=doc_id, default_clock=1)
        if normalized["doc_id"] != doc_id:
            raise ValueError("operation doc_id mismatch")
        record = make_op_record(normalized)
        storage.append_log_bytes(doc_id, encode_records([record]))
        return record

    def _decode_records(self, records, doc_id):
        operations = []
        for index, record in enumerate(records):
            op = record_to_operation(record, default_doc_id=doc_id, default_clock=index + 1)
            if op["doc_id"] != doc_id:
                raise ValueError("operation in log belongs to another document")
            operations.append(op)
        return operations

    def load_operations(self, storage, doc_id):
        data = storage.read_log_bytes(doc_id)
        records, _, _, _ = read_valid_prefix(data)
        return dedupe_operations(self._decode_records(records, doc_id))

    def merge_operations(self, storage, doc_id, incoming_ops):
        existing = self.load_operations(storage, doc_id)
        existing_ids = {op["id"] for op in existing}
        normalized_incoming = []
        observed_max = max([int(op.get("clock", 0)) for op in existing] or [0])
        for index, raw in enumerate(incoming_ops):
            op = normalize_operation(
                raw,
                default_doc_id=doc_id,
                default_clock=observed_max + index + 1,
                default_replica="remote",
            )
            if op["doc_id"] != doc_id:
                raise ValueError("incoming operation belongs to another document")
            normalized_incoming.append(op)
        merged = dedupe_operations(existing + normalized_incoming)
        incoming_ids = {op["id"] for op in normalized_incoming}
        added = len(incoming_ids - existing_ids)
        records = [make_op_record(op) for op in merged]
        storage.replace_log_bytes(doc_id, encode_records(records))
        return {
            "doc_id": doc_id,
            "added": added,
            "operation_count": len(merged),
            "operations": merged,
        }

    def write_snapshot(self, storage, doc_id, state, ops):
        snapshot = build_snapshot(doc_id, state, ops)
        storage.write_snapshot(doc_id, snapshot)
        return snapshot

    def load_snapshot(self, storage, doc_id):
        return storage.read_snapshot(doc_id)

    def validate_snapshot(self, snapshot, ops):
        return validate_snapshot_against_ops(snapshot, ops)

    def compact(self, storage, doc_id):
        ops = self.load_operations(storage, doc_id)
        state = project_operations(doc_id, ops)
        snapshot = self.write_snapshot(storage, doc_id, state, ops)
        records = [make_op_record(op) for op in ops]
        before = len(storage.read_log_bytes(doc_id))
        storage.replace_log_bytes(doc_id, encode_records(records))
        after = len(storage.read_log_bytes(doc_id))
        return {
            "doc_id": doc_id,
            "operation_count": len(ops),
            "snapshot_state_hash": snapshot["state_hash"],
            "log_bytes_before": before,
            "log_bytes_after": after,
        }

    def recover(self, storage, doc_id):
        data = storage.read_log_bytes(doc_id)
        records, valid_bytes, discarded, error = read_valid_prefix(data)
        operations = self._decode_records(records, doc_id)
        if discarded > 0:
            if valid_bytes and not valid_bytes.endswith(b"\n"):
                valid_bytes = valid_bytes + b"\n"
            storage.replace_log_bytes(doc_id, valid_bytes)
        return {
            "doc_id": doc_id,
            "discarded_bytes": discarded,
            "operation_count": len(dedupe_operations(operations)),
            "valid_record_count": len(records),
            "recovered": discarded > 0,
            "error": error,
        }
