import copy
import json

from doc_core.model.document import state_hash
from doc_core.model.operations import canonical_bytes, canonical_json, dedupe_operations, normalize_operation, sha256_hex


class CorruptRecord(ValueError):
    pass


class SnapshotError(ValueError):
    pass


def _record_checksum(record):
    body = dict(record)
    body.pop("checksum", None)
    return sha256_hex(canonical_bytes(body))


def attach_checksum(record):
    result = copy.deepcopy(record)
    result.pop("checksum", None)
    result["checksum"] = _record_checksum(result)
    return result


def verify_checksum(record):
    if not isinstance(record, dict):
        raise CorruptRecord("record must be an object")
    given = record.get("checksum")
    if not given:
        raise CorruptRecord("record checksum is missing")
    expected = _record_checksum(record)
    if given != expected:
        raise CorruptRecord("record checksum mismatch")


def make_op_record(op):
    record = {"record_type": "op", "record_version": 2, "op": copy.deepcopy(op)}
    return attach_checksum(record)


def encode_record(record):
    return canonical_bytes(record) + b"\n"


def encode_records(records):
    return b"".join(encode_record(record) for record in records)


def decode_record_line(line):
    stripped = line.rstrip(b"\r\n")
    if not stripped:
        return None
    try:
        text = stripped.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CorruptRecord("invalid utf-8: %s" % exc)
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CorruptRecord("invalid json: %s" % exc)
    if not isinstance(obj, dict):
        raise CorruptRecord("record must be a JSON object")
    if obj.get("format_version") == 1 or obj.get("record_version") == 1:
        return obj
    if "checksum" in obj:
        verify_checksum(obj)
        return obj
    if obj.get("record_type") == "op" and obj.get("record_version") in (None, 1):
        wrapped = obj.get("op")
        if isinstance(wrapped, dict) and wrapped.get("format_version") == 1:
            return obj
    raise CorruptRecord("record checksum is missing")


def read_valid_prefix(data):
    records = []
    offset = 0
    error = None
    for line in data.splitlines(keepends=True):
        if not line.strip():
            offset += len(line)
            continue
        try:
            record = decode_record_line(line)
        except CorruptRecord as exc:
            error = str(exc)
            break
        if record is not None:
            records.append(record)
        offset += len(line)
    valid_bytes = data[:offset]
    discarded = len(data) - offset
    return records, valid_bytes, discarded, error


def record_to_operation(record, default_doc_id=None, default_clock=None):
    if not isinstance(record, dict):
        raise CorruptRecord("invalid record")
    if record.get("record_type") == "op":
        raw = record.get("op")
        if not isinstance(raw, dict):
            raise CorruptRecord("op record has no operation object")
    else:
        raw = record
    if not isinstance(raw, dict):
        raise CorruptRecord("invalid operation payload")
    effective_doc_id = raw.get("doc_id") or record.get("doc_id") or default_doc_id
    return normalize_operation(
        raw,
        default_doc_id=effective_doc_id,
        default_clock=default_clock,
        default_replica="legacy",
    )


def build_snapshot(doc_id, state, ops):
    canonical_ops = dedupe_operations(ops)
    snapshot = {
        "snapshot_version": 2,
        "format_version": 2,
        "doc_id": doc_id,
        "through_op_ids": [op["id"] for op in canonical_ops],
        "through_count": len(canonical_ops),
        "state": copy.deepcopy(state),
        "state_hash": state_hash(state),
        "log_hash": sha256_hex(canonical_bytes(canonical_ops)),
    }
    return attach_checksum(snapshot)


def verify_snapshot(snapshot):
    if not isinstance(snapshot, dict):
        raise SnapshotError("snapshot must be an object")
    verify_checksum(snapshot)
    version = snapshot.get("snapshot_version", 1)
    if version not in (1, 2):
        raise SnapshotError("unsupported snapshot version: %s" % version)
    if not isinstance(snapshot.get("state"), dict):
        raise SnapshotError("snapshot state is invalid")
    if snapshot.get("state_hash") != state_hash(snapshot["state"]):
        raise SnapshotError("snapshot state hash mismatch")
    return True


def validate_snapshot_against_ops(snapshot, ops):
    try:
        verify_snapshot(snapshot)
    except (SnapshotError, CorruptRecord):
        return False
    canonical_ops = dedupe_operations(ops)
    ids = [op["id"] for op in canonical_ops]
    through = snapshot.get("through_op_ids")
    if not isinstance(through, list):
        return False
    if len(through) > len(ids):
        return False
    if ids[:len(through)] != through:
        return False
    if snapshot.get("through_count") != len(through):
        return False
    prefix = canonical_ops[:len(through)]
    expected_log_hash = sha256_hex(canonical_bytes(prefix))
    if snapshot.get("log_hash") != expected_log_hash:
        return False
    return True
