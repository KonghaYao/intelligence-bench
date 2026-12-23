import os

from .errors import LedgerfixError
from .ingest import scan_events_dir
from .ledger import compute_ledger
from .outbox import read_outbox, reconcile_outbox
from .storage import (
    COUNT_KEYS,
    atomic_write_json,
    default_counts,
    load_state,
    read_json_file,
    save_state,
    upgrade_v1,
)


def projection_path(db_path):
    return db_path + ".projection.json"


def checkpoint_path(db_path):
    return db_path + ".checkpoint.json"


def maybe_fault(point):
    if os.environ.get("LEDGERFIX_FAULT") == point:
        raise SystemExit(86)


def max_event_time(state):
    values = []
    for event in state.get("events", {}).values():
        occurred_at = event.get("occurred_at")
        if isinstance(occurred_at, int) and not isinstance(occurred_at, bool):
            values.append(occurred_at)
    return max(values) if values else 0


def merge_scan(state, scan):
    for event_id, event in scan["accepted"].items():
        if event_id not in state["events"]:
            state["events"][event_id] = event
    for qid, record in scan["bad"].items():
        if qid not in state["quarantine"]:
            state["quarantine"][qid] = record


def recompute_state(state, now_ms):
    result = compute_ledger(state, now_ms)
    state["now_ms"] = now_ms
    state["conflicts"] = result["conflicts"]
    state["cases"] = result["cases"]
    state["counts"] = result["counts"]
    return result["actions"]


def build_projection(state):
    return {
        "schema_version": 2,
        "counts": state["counts"],
        "cases": state["cases"],
        "conflicts": state["conflicts"],
        "quarantine_count": len(state["quarantine"]),
    }


def build_checkpoint(scan_stats):
    return {"schema_version": 2, "files": scan_stats}


def write_projection(db_path, state):
    atomic_write_json(projection_path(db_path), build_projection(state))


def write_checkpoint(db_path, scan_stats):
    atomic_write_json(checkpoint_path(db_path), build_checkpoint(scan_stats))


def _resolve_run_now(state, now_option):
    if now_option is not None:
        return int(now_option)
    return max_event_time(state)


def _resolve_preserved_now(state, now_option):
    if now_option is not None:
        return int(now_option)
    existing = state.get("now_ms")
    if isinstance(existing, int) and not isinstance(existing, bool):
        return existing
    return max_event_time(state)


def run_command(db_path, events_dir, outbox_path, now_option=None):
    state = load_state(db_path, init_if_missing=True)
    scan = scan_events_dir(events_dir)
    merge_scan(state, scan)
    now_ms = _resolve_run_now(state, now_option)
    expected_actions = recompute_state(state, now_ms)
    save_state(db_path, state)
    write_projection(db_path, state)
    maybe_fault("after_state_before_outbox")
    ledger, _ = reconcile_outbox(outbox_path, expected_actions)
    state["action_ledger"] = ledger
    save_state(db_path, state)
    maybe_fault("after_outbox_before_checkpoint")
    write_checkpoint(db_path, scan["stats"])
    return 0


def repair_command(db_path, events_dir, outbox_path, now_option=None):
    state = load_state(db_path, init_if_missing=True)
    scan = scan_events_dir(events_dir)
    merge_scan(state, scan)
    now_ms = _resolve_preserved_now(state, now_option)
    expected_actions = recompute_state(state, now_ms)
    save_state(db_path, state)
    write_projection(db_path, state)
    ledger, _ = reconcile_outbox(outbox_path, expected_actions)
    state["action_ledger"] = ledger
    save_state(db_path, state)
    write_checkpoint(db_path, scan["stats"])
    return 0


def replay_command(db_path, events_dir, outbox_path, now_option=None):
    state = load_state(db_path, init_if_missing=True)
    scan = scan_events_dir(events_dir)
    merge_scan(state, scan)
    now_ms = _resolve_preserved_now(state, now_option)
    state["cases"] = {}
    state["counts"] = default_counts()
    state["conflicts"] = []
    state["action_ledger"] = {}
    expected_actions = recompute_state(state, now_ms)
    save_state(db_path, state)
    write_projection(db_path, state)
    ledger, _ = reconcile_outbox(outbox_path, expected_actions)
    state["action_ledger"] = ledger
    save_state(db_path, state)
    write_checkpoint(db_path, scan["stats"])
    return 0


def migrate_command(db_path):
    raw = read_json_file(db_path)
    if not isinstance(raw, dict):
        raise LedgerfixError("database root must be an object")
    version = raw.get("schema_version", 1)
    if version >= 2:
        return 0
    state = upgrade_v1(raw)
    now_ms = state.get("now_ms")
    if not isinstance(now_ms, int) or isinstance(now_ms, bool):
        now_ms = max_event_time(state)
    recompute_state(state, now_ms)
    save_state(db_path, state)
    return 0


def status_command(db_path):
    state = load_state(db_path)
    counts = state.get("counts", default_counts())
    data = {
        "schema_version": state.get("schema_version", 2),
        "event_count": len(state.get("events", {})),
        "action_count": len(state.get("action_ledger", {})),
        "conflict_details": state.get("conflicts", []),
        "quarantine_details": sorted(
            state.get("quarantine", {}).values(),
            key=lambda item: (
                item.get("source_file", ""),
                item.get("line_no", 0),
                item.get("quarantine_id", ""),
            ),
        ),
        "counts": dict(counts),
    }
    for key in COUNT_KEYS:
        data[key] = counts.get(key, 0)
    return data


def _same(left, right):
    return left == right


def verify_command(db_path, events_dir, outbox_path):
    differences = []
    try:
        state = load_state(db_path)
    except LedgerfixError as exc:
        return 1, {"ok": False, "differences": ["database: %s" % exc]}

    if state.get("schema_version") != 2:
        differences.append("database schema_version is not 2")

    try:
        scan = scan_events_dir(events_dir)
    except Exception as exc:
        differences.append("cannot scan events: %s" % exc)
        scan = None

    if scan is not None:
        for event_id, event in scan["accepted"].items():
            if event_id not in state["events"]:
                differences.append("raw event missing from database: %s" % event_id)
            elif not _same(state["events"][event_id], event):
                differences.append("raw event differs from input: %s" % event_id)
        for qid, record in scan["bad"].items():
            if qid not in state["quarantine"]:
                differences.append("quarantine record missing: %s" % qid)
            else:
                stored = state["quarantine"][qid]
                for field in ("source_file", "line_no", "digest"):
                    if stored.get(field) != record.get(field):
                        differences.append("quarantine record differs (%s): %s" % (field, qid))

    for qid, record in state.get("quarantine", {}).items():
        if not isinstance(record, dict):
            differences.append("malformed quarantine record: %s" % qid)
            continue
        if record.get("quarantine_id") != qid:
            differences.append("quarantine id mismatch: %s" % qid)
        for field in ("source_file", "line_no", "digest", "reason"):
            if field not in record:
                differences.append("quarantine record lacks %s: %s" % (field, qid))

    now_ms = state.get("now_ms")
    if not isinstance(now_ms, int) or isinstance(now_ms, bool):
        differences.append("stored now_ms is invalid")
        now_ms = max_event_time(state)

    try:
        recomputed = compute_ledger(state, now_ms)
    except Exception as exc:
        differences.append("cannot recompute ledger: %s" % exc)
        recomputed = {"conflicts": [], "cases": {}, "counts": default_counts(), "actions": {}}

    if not _same(state.get("conflicts"), recomputed["conflicts"]):
        differences.append("persisted conflicts differ from recomputation")
    if not _same(state.get("cases"), recomputed["cases"]):
        differences.append("persisted cases differ from recomputation")
    if not _same(state.get("counts"), recomputed["counts"]):
        differences.append("persisted counts differ from recomputation")

    out_records, out_errors = read_outbox(outbox_path)
    for error in out_errors:
        differences.append(error)
    out_ids = set()
    for record in out_records:
        action_id = record.get("action_id")
        if action_id in out_ids:
            differences.append("duplicate outbox action_id: %s" % action_id)
        out_ids.add(action_id)
        for field in ("order_id", "before", "after", "effective_payments"):
            if field not in record:
                differences.append("outbox action %s lacks %s" % (action_id, field))

    expected_ids = set(recomputed["actions"].keys())
    for action_id in sorted(expected_ids - out_ids):
        differences.append("missing outbox action: %s" % action_id)
    for action_id in sorted(out_ids - expected_ids):
        differences.append("unexpected outbox action: %s" % action_id)

    ledger_ids = set(state.get("action_ledger", {}).keys())
    if ledger_ids != out_ids:
        missing = sorted(ledger_ids - out_ids)
        extra = sorted(out_ids - ledger_ids)
        if missing:
            differences.append("action ledger not in outbox: %s" % ",".join(missing))
        if extra:
            differences.append("outbox not in action ledger: %s" % ",".join(extra))

    try:
        projection = read_json_file(projection_path(db_path))
        if not _same(projection, build_projection(state)):
            differences.append("projection differs from database state")
    except LedgerfixError as exc:
        differences.append("projection: %s" % exc)

    if scan is not None:
        try:
            checkpoint = read_json_file(checkpoint_path(db_path))
            if not _same(checkpoint, build_checkpoint(scan["stats"])):
                differences.append("checkpoint differs from current input offsets")
        except LedgerfixError as exc:
            differences.append("checkpoint: %s" % exc)

    return (0 if not differences else 1), {
        "ok": not differences,
        "differences": differences,
    }
