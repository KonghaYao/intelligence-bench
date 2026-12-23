import json
import os
import tempfile

from .errors import LedgerfixError

SCHEMA_VERSION = 2
COUNT_KEYS = (
    "matched",
    "underpaid",
    "overpaid",
    "orphan",
    "missing_payment",
    "pending",
    "quarantine",
    "conflicts",
)


def default_counts():
    return {key: 0 for key in COUNT_KEYS}


def default_state():
    return {
        "schema_version": SCHEMA_VERSION,
        "events": {},
        "quarantine": {},
        "cases": {},
        "counts": default_counts(),
        "conflicts": [],
        "action_ledger": {},
        "now_ms": None,
    }


def fsync_dir(path):
    directory = os.path.dirname(os.path.abspath(path)) or "."
    try:
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def atomic_write_json(path, value):
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".ledgerfix-tmp-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        fsync_dir(path)
    finally:
        if os.path.exists(temp_path):
            try:
                os.unlink(temp_path)
            except OSError:
                pass


def read_json_file(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError) as exc:
        raise LedgerfixError("cannot read JSON file %s: %s" % (path, exc))


def _items_to_map(items, id_key):
    result = {}
    if isinstance(items, dict):
        for key, value in items.items():
            if isinstance(value, dict):
                record = dict(value)
                record.setdefault(id_key, key)
                result[key] = record
        return result
    if isinstance(items, list):
        for value in items:
            if isinstance(value, dict) and value.get(id_key):
                result[str(value[id_key])] = dict(value)
    return result


def upgrade_v1(raw):
    if not isinstance(raw, dict):
        raise LedgerfixError("database root must be an object")
    state = dict(raw)
    state["events"] = _items_to_map(raw.get("events", []), "event_id")
    quarantine_items = raw.get("quarantine", raw.get("quarantined", []))
    state["quarantine"] = _items_to_map(quarantine_items, "quarantine_id")
    actions = raw.get("action_ledger", raw.get("actions", []))
    state["action_ledger"] = _items_to_map(actions, "action_id")
    state.setdefault("cases", {})
    state.setdefault("conflicts", [])
    state.setdefault("counts", default_counts())
    state.setdefault("now_ms", None)
    state["schema_version"] = SCHEMA_VERSION
    return state


def normalize_state(raw):
    if not isinstance(raw, dict):
        raise LedgerfixError("database root must be an object")
    version = raw.get("schema_version", 1)
    if version == 1:
        raw = upgrade_v1(raw)
    state = dict(raw)
    state["schema_version"] = SCHEMA_VERSION
    state["events"] = _items_to_map(state.get("events", {}), "event_id")
    state["quarantine"] = _items_to_map(state.get("quarantine", {}), "quarantine_id")
    action_ledger = state.get("action_ledger", state.get("actions", {}))
    state["action_ledger"] = _items_to_map(action_ledger, "action_id")
    if not isinstance(state.get("cases"), dict):
        state["cases"] = {}
    if not isinstance(state.get("conflicts"), list):
        state["conflicts"] = []
    counts = default_counts()
    if isinstance(state.get("counts"), dict):
        for key in COUNT_KEYS:
            if key in state["counts"]:
                counts[key] = state["counts"][key]
    state["counts"] = counts
    state.setdefault("now_ms", None)
    return state


def load_state(path, init_if_missing=False):
    if not os.path.exists(path):
        if init_if_missing:
            return default_state()
        raise LedgerfixError("database does not exist: %s" % path)
    return normalize_state(read_json_file(path))


def save_state(path, state):
    state["schema_version"] = SCHEMA_VERSION
    atomic_write_json(path, state)
