import copy
import json
from pathlib import Path

from doc_core.log.codec import encode_records, make_op_record, read_valid_prefix, record_to_operation
from doc_core.model.document import project_operations, state_hash
from doc_core.model.operations import canonical_bytes, dedupe_operations, normalize_operation


class MigrationError(ValueError):
    pass


def migrate_payload(payload):
    if not isinstance(payload, dict):
        raise MigrationError("document payload must be an object")
    try:
        version = int(payload.get("format_version", 1))
    except (TypeError, ValueError):
        raise MigrationError("invalid document format version")
    if version not in (1, 2):
        raise MigrationError("unsupported document format version: %s" % version)
    doc_id = payload.get("doc_id") or payload.get("id")
    if not doc_id:
        raise MigrationError("document doc_id is required")
    raw_ops = payload.get("operations", payload.get("ops", []))
    if raw_ops is None:
        raw_ops = []
    if not isinstance(raw_ops, list):
        raise MigrationError("document operations must be a list")
    operations = []
    for index, raw in enumerate(raw_ops):
        op = normalize_operation(
            raw,
            default_doc_id=doc_id,
            default_clock=index + 1,
            default_replica="legacy",
        )
        operations.append(op)
    operations = dedupe_operations(operations)
    state = project_operations(doc_id, operations)
    return {
        "format_version": 2,
        "doc_id": str(doc_id),
        "operations": operations,
        "state": state,
        "state_hash": state_hash(state),
    }


def migrate_file(input_path, output_path=None):
    with open(input_path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    migrated = migrate_payload(payload)
    data = canonical_bytes(migrated) + b"\n"
    if output_path is not None:
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(data)
    return migrated, data


def migrate_storage(storage, log, doc_id):
    if not storage.document_exists(doc_id):
        raise MigrationError("document not found: %s" % doc_id)
    current_version = storage.get_format_version(doc_id)
    if current_version == 2:
        ops = log.load_operations(storage, doc_id)
        state = project_operations(doc_id, ops)
        return {
            "doc_id": doc_id,
            "from_version": 2,
            "to_version": 2,
            "changed": False,
            "operation_count": len(ops),
            "state_hash": state_hash(state),
        }
    if current_version != 1:
        raise MigrationError("unsupported stored format version: %s" % current_version)
    data = storage.read_log_bytes(doc_id)
    records, _, _, _ = read_valid_prefix(data)
    operations = []
    for index, record in enumerate(records):
        op = record_to_operation(record, default_doc_id=doc_id, default_clock=index + 1)
        if op["doc_id"] != doc_id:
            raise MigrationError("operation belongs to another document")
        operations.append(op)
    operations = dedupe_operations(operations)
    storage.replace_log_bytes(doc_id, encode_records([make_op_record(op) for op in operations]))
    state = project_operations(doc_id, operations)
    log.write_snapshot(storage, doc_id, state, operations)
    storage.set_format_version(doc_id, 2)
    return {
        "doc_id": doc_id,
        "from_version": 1,
        "to_version": 2,
        "changed": True,
        "operation_count": len(operations),
        "state_hash": state_hash(state),
    }
