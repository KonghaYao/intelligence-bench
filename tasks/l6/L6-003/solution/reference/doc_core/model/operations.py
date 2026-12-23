import copy
import hashlib
import json


class OperationValidationError(ValueError):
    pass


ALLOWED_KINDS = {
    "set_title",
    "put_block",
    "set_block",
    "append_text",
    "delete_block",
    "noop",
}


def canonical_json(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def canonical_bytes(obj):
    return canonical_json(obj).encode("utf-8")


def sha256_hex(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def normalize_operation(raw, default_doc_id=None, default_clock=None, default_replica="legacy"):
    if not isinstance(raw, dict):
        raise OperationValidationError("operation must be a JSON object")
    source = dict(raw)
    op_id = source.get("id")
    if op_id is None:
        op_id = source.get("op_id")
    if op_id is None or str(op_id) == "":
        raise OperationValidationError("operation id is required")

    kind = source.get("kind")
    if kind is None:
        kind = source.get("type")
    if kind is None or str(kind) == "":
        raise OperationValidationError("operation kind is required")
    kind = str(kind)
    if kind not in ALLOWED_KINDS:
        raise OperationValidationError("unsupported operation kind: %s" % kind)

    payload = source.get("payload")
    if payload is None:
        payload = source.get("data", {})
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise OperationValidationError("operation payload must be an object")
    payload = copy.deepcopy(payload)

    doc_id = source.get("doc_id") or default_doc_id
    if not doc_id:
        raise OperationValidationError("operation doc_id is required")

    clock = source.get("clock")
    if clock is None:
        clock = source.get("logical_time")
    if clock is None:
        clock = source.get("seq")
    if clock is None:
        clock = default_clock if default_clock is not None else 0
    try:
        clock = int(clock)
    except (TypeError, ValueError):
        raise OperationValidationError("operation clock must be an integer")
    if clock < 0:
        raise OperationValidationError("operation clock must be non-negative")

    replica = source.get("replica") or source.get("author") or default_replica
    replica = str(replica)

    version_value = source.get("format_version", source.get("op_version", 2))
    try:
        version = int(version_value)
    except (TypeError, ValueError):
        raise OperationValidationError("invalid operation format version")
    if version not in (1, 2):
        raise OperationValidationError("unsupported operation format version: %s" % version)

    if kind == "set_title":
        if "title" not in payload:
            raise OperationValidationError("set_title payload requires title")
    elif kind in ("put_block", "set_block", "append_text"):
        if "block_id" not in payload:
            raise OperationValidationError("%s payload requires block_id" % kind)
        if kind != "append_text" and "text" not in payload:
            raise OperationValidationError("%s payload requires text" % kind)
        if kind == "append_text" and "text" not in payload:
            payload["text"] = ""
    elif kind == "delete_block":
        if "block_id" not in payload:
            raise OperationValidationError("delete_block payload requires block_id")

    return {
        "format_version": 2,
        "id": str(op_id),
        "doc_id": str(doc_id),
        "replica": replica,
        "clock": clock,
        "kind": kind,
        "payload": payload,
    }


def operation_order_key(op):
    return (int(op.get("clock", 0)), str(op.get("id", "")))


def dedupe_operations(ops):
    groups = {}
    for op in ops:
        if not isinstance(op, dict) or "id" not in op:
            raise OperationValidationError("invalid operation in operation list")
        groups.setdefault(str(op["id"]), []).append(op)
    winners = []
    for op_id in groups:
        candidates = groups[op_id]
        winner = min(candidates, key=lambda item: canonical_json(item))
        winners.append(copy.deepcopy(winner))
    winners.sort(key=operation_order_key)
    return winners
