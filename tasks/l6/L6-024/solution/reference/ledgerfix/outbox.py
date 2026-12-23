import json
import os

from .errors import LedgerfixError


def read_outbox(path):
    records = []
    errors = []
    if not os.path.exists(path):
        return records, errors
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line_no, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    value = json.loads(line)
                except ValueError as exc:
                    errors.append("outbox line %d is invalid JSON: %s" % (line_no, exc))
                    continue
                if not isinstance(value, dict) or not isinstance(value.get("action_id"), str):
                    errors.append("outbox line %d has no string action_id" % line_no)
                    continue
                records.append(value)
    except OSError as exc:
        errors.append("cannot read outbox: %s" % exc)
    return records, errors


def append_actions(path, actions):
    if not actions:
        return
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    if os.path.exists(path) and os.path.getsize(path) > 0:
        with open(path, "rb") as handle:
            handle.seek(-1, os.SEEK_END)
            last = handle.read(1)
        if last != b"\n":
            with open(path, "ab") as handle:
                handle.write(b"\n")
                handle.flush()
                os.fsync(handle.fileno())
    with open(path, "a", encoding="utf-8") as handle:
        for record in actions:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
            handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    try:
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def reconcile_outbox(path, expected_actions):
    records, errors = read_outbox(path)
    if errors:
        raise LedgerfixError("; ".join(errors))
    existing_ids = set(record["action_id"] for record in records)
    missing = [
        expected_actions[action_id]
        for action_id in sorted(expected_actions)
        if action_id not in existing_ids
    ]
    if missing:
        append_actions(path, missing)
        records.extend(missing)
    elif not os.path.exists(path):
        directory = os.path.dirname(os.path.abspath(path)) or "."
        os.makedirs(directory, exist_ok=True)
        with open(path, "a", encoding="utf-8"):
            pass
    ledger = {}
    for record in records:
        ledger[record["action_id"]] = record
    return ledger, [record["action_id"] for record in missing]
