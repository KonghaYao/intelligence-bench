import sys
import os
import io
import json
import copy
import tempfile
import importlib
import contextlib

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

CHECKS = []
FAILURES = []


def record_check(name, ok, failure=None):
    CHECKS.append({"name": name, "pass": bool(ok)})
    if not ok and failure:
        FAILURES.append(failure)


def run_check(name, fn, *args):
    out = io.StringIO()
    err = io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            fn(*args)
        record_check(name, True)
    except Exception as exc:
        msg = str(exc)
        if not msg:
            msg = repr(exc)
        record_check(name, False, "%s: %s: %s" % (name, type(exc).__name__, msg))


def mk_record(event_id, **overrides):
    rec = {
        "event_id": event_id,
        "account": "acct-1",
        "amount_minor": 100,
        "currency": "USD",
        "status": "posted",
        "source_ts": 100,
    }
    rec.update(overrides)
    return rec


def ok_response(records, generated_at=100):
    return {
        "status": "ok",
        "records": copy.deepcopy(records),
        "generated_at": generated_at,
    }


def err_response(retryable, message="source error"):
    return {
        "status": "error",
        "retryable": bool(retryable),
        "error": message,
    }


def make_fetcher(name, responses, trace=None):
    calls = []

    def fetcher():
        calls.append(1)
        if trace is not None:
            trace.append(name)
        idx = len(calls) - 1
        if idx >= len(responses):
            response = responses[-1]
        else:
            response = responses[idx]
        if isinstance(response, BaseException):
            raise response
        return copy.deepcopy(response)

    return fetcher, calls


def ensure_report(report):
    assert isinstance(report, dict), "reconcile() must return a dict"
    required = [
        "status",
        "sources",
        "matched",
        "auto_resolved",
        "unresolved_conflicts",
        "only_in",
        "quarantined",
        "repair_tasks",
    ]
    for key in required:
        assert key in report, "missing report key: %s" % key
    assert report["status"] in ("complete", "partial"), (
        "invalid overall status: %r" % (report["status"],)
    )


def source_entries(report):
    raw = report.get("sources")
    result = {}
    if isinstance(raw, dict):
        for name, value in raw.items():
            if not isinstance(name, str):
                raise AssertionError("source name must be a string")
            if isinstance(value, dict):
                entry = value
            else:
                entry = {"status": value}
            result[name] = entry
    elif isinstance(raw, list):
        for item in raw:
            assert isinstance(item, dict), "source list entry must be a dict"
            name = item.get("name", item.get("source"))
            assert isinstance(name, str) and name, (
                "source entry must contain name/source"
            )
            result[name] = item
    else:
        raise AssertionError("sources must be a dict or list")
    return result


def get_source_entry(report, name):
    entries = source_entries(report)
    assert name in entries, "missing source entry for %s" % name
    entry = entries[name]
    assert isinstance(entry, dict), "source entry must be an object"
    assert "status" in entry, "source %s missing status" % name
    assert "attempts" in entry, "source %s missing attempts" % name
    assert "fallback_for" in entry, "source %s missing fallback_for" % name
    return entry


def is_empty(value):
    if value is None:
        return True
    if isinstance(value, (list, dict, tuple, set)):
        return len(value) == 0
    return False


def _is_primitive_id(value):
    return isinstance(value, (str, int)) and not isinstance(value, bool)


def _find_event_id_recursive(obj):
    if isinstance(obj, dict):
        for key in ("event_id", "eventId", "id"):
            if key in obj and _is_primitive_id(obj[key]):
                return obj[key]
        for value in obj.values():
            found = _find_event_id_recursive(value)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = _find_event_id_recursive(value)
            if found is not None:
                return found
    return None


def extract_entry_event_id(entry):
    if _is_primitive_id(entry):
        return entry
    if isinstance(entry, dict):
        for key in ("event_id", "eventId", "id"):
            if key in entry and _is_primitive_id(entry[key]):
                return entry[key]
        return _find_event_id_recursive(entry)
    if isinstance(entry, list):
        return _find_event_id_recursive(entry)
    return None


def extract_event_ids(collection):
    if collection is None:
        return []
    if _is_primitive_id(collection):
        return [collection]
    if isinstance(collection, list):
        ids = []
        for item in collection:
            eid = extract_entry_event_id(item)
            if eid is not None:
                ids.append(eid)
        return ids
    if isinstance(collection, dict):
        for key in ("event_id", "eventId", "id"):
            if key in collection and _is_primitive_id(collection[key]):
                return [collection[key]]
        structural_keys = {
            "source",
            "sources",
            "winner",
            "record",
            "records",
            "conflicts",
            "candidates",
            "reason",
            "type",
            "task",
            "account",
            "amount_minor",
            "currency",
            "status",
            "source_ts",
        }
        if structural_keys.intersection(collection.keys()):
            eid = _find_event_id_recursive(collection)
            return [] if eid is None else [eid]
        ids = []
        for key, value in collection.items():
            eid = extract_entry_event_id(value)
            if eid is not None:
                ids.append(eid)
            elif _is_primitive_id(key):
                ids.append(key)
        return ids
    return []


def event_id_set(collection):
    return set(extract_event_ids(collection))


def find_entry_for_event(collection, event_id):
    if collection is None:
        return None
    if isinstance(collection, list):
        for item in collection:
            if extract_entry_event_id(item) == event_id:
                return item
        return None
    if isinstance(collection, dict):
        if event_id in collection:
            return collection[event_id]
        if extract_entry_event_id(collection) == event_id:
            return collection
        for value in collection.values():
            if extract_entry_event_id(value) == event_id:
                return value
    return None


def deep_contains(obj, token):
    if obj is None:
        return False
    if isinstance(obj, str):
        return token in obj
    if isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(key, str) and token in key:
                return True
            if deep_contains(value, token):
                return True
        return False
    if isinstance(obj, (list, tuple, set)):
        for value in obj:
            if deep_contains(value, token):
                return True
    return False


def has_reason_value(obj, expected):
    if isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(key, str) and key.lower() == "reason":
                if isinstance(value, str) and value == expected:
                    return True
            if has_reason_value(value, expected):
                return True
    elif isinstance(obj, (list, tuple, set)):
        for value in obj:
            if has_reason_value(value, expected):
                return True
    return False


def fallback_targets(entry):
    value = entry.get("fallback_for")
    if value is None:
        return set()
    if isinstance(value, str):
        return {value}
    if isinstance(value, (list, tuple, set)):
        return {item for item in value if isinstance(item, str)}
    if isinstance(value, dict):
        return {
            key for key in value.keys()
            if isinstance(key, str)
        } | {
            item for item in value.values()
            if isinstance(item, str)
        }
    return set()


def _add_winner_value(value, valid_names, result):
    if isinstance(value, str):
        if value in valid_names:
            result.add(value)
    elif isinstance(value, dict):
        for key in ("source", "name", "source_name", "winner"):
            v = value.get(key)
            if isinstance(v, str) and v in valid_names:
                result.add(v)
        for key in value.keys():
            if isinstance(key, str) and key in valid_names:
                result.add(key)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            _add_winner_value(item, valid_names, result)


def extract_winner_sources(entry, valid_names):
    wins = set()

    def scan(obj):
        if isinstance(obj, dict):
            for key, value in obj.items():
                lk = key.lower() if isinstance(key, str) else ""
                winner_like = (
                    "winner" in lk
                    or "winning" in lk
                    or "chosen" in lk
                    or "selected" in lk
                    or ("resolv" in lk and "unresolv" not in lk)
                )
                if winner_like:
                    _add_winner_value(value, valid_names, wins)
                if isinstance(value, (dict, list, tuple)):
                    scan(value)
        elif isinstance(obj, (list, tuple)):
            for value in obj:
                scan(value)

    if isinstance(entry, dict):
        scan(entry)
        if not wins:
            for key in ("source", "source_name"):
                value = entry.get(key)
                if isinstance(value, str) and value in valid_names:
                    wins.add(value)
        if not wins:
            for key in ("winning_record", "winner_record", "winner"):
                value = entry.get(key)
                _add_winner_value(value, valid_names, wins)
    else:
        _add_winner_value(entry, valid_names, wins)
    return wins


def assert_collection_sorted_if_list(report, key):
    collection = report.get(key)
    if isinstance(collection, list):
        ids = []
        for entry in collection:
            eid = extract_entry_event_id(entry)
            if eid is not None:
                ids.append(eid)
        assert ids == sorted(ids), "%s is not sorted by event_id: %r" % (key, ids)


def assert_source_list_sorted_if_list(report):
    raw = report.get("sources")
    if isinstance(raw, list):
        names = []
        for item in raw:
            assert isinstance(item, dict), "source list entry must be dict"
            name = item.get("name", item.get("source"))
            assert isinstance(name, str), "source list entry missing name"
            names.append(name)
        assert names == sorted(names), "sources list is not sorted: %r" % names


def test_three_sources_consistent(reconcile):
    base_records = [
        mk_record("e1"),
        mk_record("e2", amount_minor=250, status="settled"),
    ]
    fetchers = {}
    calls = {}
    generated = {"ledger": 11, "bank": 12, "gateway": 13}
    for name in ("ledger", "bank", "gateway"):
        fetchers[name], calls[name] = make_fetcher(
            name, [ok_response(base_records, generated[name])]
        )
    policy = {
        "sources": [
            {"name": "ledger", "priority": 1},
            {"name": "bank", "priority": 2},
            {"name": "gateway", "priority": 3},
        ]
    }
    report = reconcile(fetchers, policy)
    ensure_report(report)
    assert report["status"] == "complete", report["status"]
    assert event_id_set(report["matched"]) == {"e1", "e2"}
    assert is_empty(report["only_in"])
    assert is_empty(report["auto_resolved"])
    assert is_empty(report["unresolved_conflicts"])
    assert is_empty(report["quarantined"])
    assert is_empty(report["repair_tasks"])
    for name in ("ledger", "bank", "gateway"):
        assert len(calls[name]) == 1, "%s called %d times" % (
            name,
            len(calls[name]),
        )
        entry = get_source_entry(report, name)
        assert entry["attempts"] == 1, "%s attempts=%r" % (
            name,
            entry["attempts"],
        )
        assert entry.get("generated_at") == generated[name], (
            "%s generated_at mismatch: %r" % (name, entry.get("generated_at"))
        )


def test_retryable_then_success_no_fallback(reconcile):
    desired = mk_record("r1")
    ledger, ledger_calls = make_fetcher(
        "ledger",
        [err_response(True), ok_response([desired], generated_at=50)],
    )
    backup, backup_calls = make_fetcher(
        "backup", [ok_response([mk_record("backup-only")], generated_at=60)]
    )
    fetchers = {"ledger": ledger, "backup": backup}
    policy = {"sources": [{"name": "ledger", "priority": 1, "fallback": "backup"}]}
    report = reconcile(fetchers, policy)
    ensure_report(report)
    assert len(ledger_calls) == 2, "ledger calls=%d" % len(ledger_calls)
    assert len(backup_calls) == 0, "fallback should not be called"
    entry = get_source_entry(report, "ledger")
    assert entry["attempts"] == 2, "attempts=%r" % (entry["attempts"],)
    assert entry["status"] != "degraded"
    assert entry["status"] != "unavailable"
    assert "r1" in event_id_set(report["only_in"])
    assert "backup-only" not in (
        event_id_set(report["matched"])
        | event_id_set(report["only_in"])
        | event_id_set(report["auto_resolved"])
        | event_id_set(report["unresolved_conflicts"])
    )
    assert report["status"] == "complete"


def test_exception_is_retryable(reconcile):
    desired = mk_record("exc1")
    fetcher, calls = make_fetcher(
        "ledger",
        [RuntimeError("transient"), ok_response([desired], generated_at=77)],
    )
    report = reconcile({"ledger": fetcher}, {"sources": [{"name": "ledger", "priority": 1}]})
    ensure_report(report)
    assert len(calls) == 2, "exception was not retried correctly: %d calls" % len(calls)
    entry = get_source_entry(report, "ledger")
    assert entry["attempts"] == 2
    assert "exc1" in event_id_set(report["only_in"])
    assert entry.get("generated_at") == 77
    assert report["status"] == "complete"


def test_permanent_error_triggers_fallback_success(reconcile):
    ledger, ledger_calls = make_fetcher(
        "ledger", [err_response(False, "permanent")]
    )
    backup, backup_calls = make_fetcher(
        "backup", [ok_response([mk_record("fallback-e1")], generated_at=222)]
    )
    trace = []
    # Keep separate trace by wrapping tracked calls.
    def traced_ledger():
        trace.append("ledger")
        return ledger()

    def traced_backup():
        trace.append("backup")
        return backup()

    fetchers = {"ledger": traced_ledger, "backup": traced_backup}
    policy = {"sources": [{"name": "ledger", "priority": 1, "fallback": "backup"}]}
    report = reconcile(fetchers, policy)
    ensure_report(report)
    assert len(ledger_calls) == 1, "permanent error must not retry"
    assert len(backup_calls) == 1, "fallback must be attempted once"
    ledger_entry = get_source_entry(report, "ledger")
    assert ledger_entry["status"] == "degraded", ledger_entry["status"]
    assert ledger_entry["attempts"] == 1
    backup_entry = get_source_entry(report, "backup")
    assert backup_entry["status"] == "fallback_used", backup_entry["status"]
    assert backup_entry["attempts"] == 1
    assert backup_entry.get("generated_at") == 222
    assert "ledger" in fallback_targets(backup_entry)
    assert "fallback-e1" in event_id_set(report["only_in"])
    assert report["status"] == "complete"
    assert is_empty(report["repair_tasks"])


def test_retry_exhaust_then_fallback_retry_bounds(reconcile):
    ledger, ledger_calls = make_fetcher(
        "ledger", [err_response(True), err_response(True), err_response(True)]
    )
    backup, backup_calls = make_fetcher(
        "backup",
        [err_response(True), ok_response([mk_record("fb-retry")], generated_at=333)],
    )
    policy = {"sources": [{"name": "ledger", "priority": 1, "fallback": "backup"}]}
    report = reconcile(
        {"ledger": ledger, "backup": backup},
        policy,
        max_attempts=3,
    )
    ensure_report(report)
    assert len(ledger_calls) == 3, "ledger calls=%d" % len(ledger_calls)
    assert len(backup_calls) == 2, "backup calls=%d" % len(backup_calls)
    ledger_entry = get_source_entry(report, "ledger")
    backup_entry = get_source_entry(report, "backup")
    assert ledger_entry["attempts"] == 3
    assert ledger_entry["status"] == "degraded"
    assert backup_entry["attempts"] == 2
    assert backup_entry["status"] == "fallback_used"
    assert backup_entry.get("generated_at") == 333
    assert "fb-retry" in event_id_set(report["only_in"])
    assert report["status"] == "complete"


def test_max_attempts_one_boundary(reconcile):
    fetcher, calls = make_fetcher("ledger", [err_response(True)])
    policy = {"sources": [{"name": "ledger", "priority": 1}]}
    report = reconcile({"ledger": fetcher}, policy, max_attempts=1)
    ensure_report(report)
    assert len(calls) == 1, "max_attempts=1 allowed %d calls" % len(calls)
    entry = get_source_entry(report, "ledger")
    assert entry["attempts"] == 1
    assert entry["status"] == "unavailable", entry["status"]
    assert report["status"] == "partial"


def test_fallback_also_fails_makes_main_unavailable(reconcile):
    ledger, ledger_calls = make_fetcher(
        "ledger", [err_response(True), err_response(True)]
    )
    backup, backup_calls = make_fetcher(
        "backup", [err_response(False, "fallback permanent")]
    )
    policy = {"sources": [{"name": "ledger", "priority": 1, "fallback": "backup"}]}
    report = reconcile({"ledger": ledger, "backup": backup}, policy)
    ensure_report(report)
    assert len(ledger_calls) == 2, "ledger calls=%d" % len(ledger_calls)
    assert len(backup_calls) == 1, "backup calls=%d" % len(backup_calls)
    ledger_entry = get_source_entry(report, "ledger")
    assert ledger_entry["status"] == "unavailable", ledger_entry["status"]
    assert ledger_entry["attempts"] == 2
    assert report["status"] == "partial"
    assert is_empty(report["only_in"])
    assert is_empty(report["matched"])


def test_shared_fallback_fetched_once_and_reused(reconcile):
    m1, m1_calls = make_fetcher("m1", [err_response(False)])
    m2, m2_calls = make_fetcher("m2", [err_response(False)])
    shared, shared_calls = make_fetcher(
        "shared", [ok_response([mk_record("shared-record")], generated_at=909)]
    )
    policy = {
        "sources": [
            {"name": "m1", "priority": 1, "fallback": "shared"},
            {"name": "m2", "priority": 2, "fallback": "shared"},
        ]
    }
    report = reconcile(
        {"m1": m1, "m2": m2, "shared": shared},
        policy,
    )
    ensure_report(report)
    assert len(m1_calls) == 1
    assert len(m2_calls) == 1
    assert len(shared_calls) == 1, "shared fallback called %d times" % len(shared_calls)
    e1 = get_source_entry(report, "m1")
    e2 = get_source_entry(report, "m2")
    es = get_source_entry(report, "shared")
    assert e1["status"] == "degraded", e1["status"]
    assert e2["status"] == "degraded", e2["status"]
    assert es["status"] == "fallback_used", es["status"]
    assert es["attempts"] == 1
    assert es.get("generated_at") == 909
    targets = fallback_targets(es)
    assert {"m1", "m2"}.issubset(targets), "fallback_for=%r" % (
        es.get("fallback_for"),
    )
    all_visible = (
        event_id_set(report["matched"])
        | event_id_set(report["only_in"])
        | event_id_set(report["auto_resolved"])
        | event_id_set(report["unresolved_conflicts"])
    )
    assert "shared-record" in all_visible
    assert report["status"] == "complete"


def test_sources_fetch_order_and_immediate_fallback(reconcile):
    trace = []
    first, first_calls = make_fetcher(
        "first", [err_response(False)], trace=trace
    )
    fb, fb_calls = make_fetcher(
        "fb", [ok_response([mk_record("fb-e")], generated_at=41)], trace=trace
    )
    second, second_calls = make_fetcher(
        "second", [ok_response([mk_record("second-e")], generated_at=42)], trace=trace
    )
    policy = {
        "sources": [
            {"name": "first", "priority": 1, "fallback": "fb"},
            {"name": "second", "priority": 2},
        ]
    }
    report = reconcile(
        {"first": first, "fb": fb, "second": second},
        policy,
    )
    ensure_report(report)
    assert trace == ["first", "fb", "second"], "fetch order was %r" % trace
    assert len(first_calls) == 1
    assert len(fb_calls) == 1
    assert len(second_calls) == 1


def test_exact_duplicates_collapse(reconcile):
    duplicate = mk_record("dup1")
    fetcher, calls = make_fetcher(
        "ledger",
        [ok_response([duplicate, copy.deepcopy(duplicate), copy.deepcopy(duplicate)])],
    )
    report = reconcile(
        {"ledger": fetcher},
        {"sources": [{"name": "ledger", "priority": 1}]},
    )
    ensure_report(report)
    assert len(calls) == 1
    only_ids = extract_event_ids(report["only_in"])
    assert only_ids.count("dup1") == 1, "duplicate was not collapsed: %r" % only_ids
    assert "dup1" not in event_id_set(report["matched"])
    assert "dup1" not in event_id_set(report["quarantined"])
    assert is_empty(report["repair_tasks"])
    assert report["status"] == "complete"


def test_same_source_conflict_quarantines_group(reconcile):
    records = [
        mk_record("bad1", amount_minor=100),
        mk_record("bad1", amount_minor=200),
        mk_record("good1"),
    ]
    fetcher, _ = make_fetcher("ledger", [ok_response(records, generated_at=55)])
    report = reconcile(
        {"ledger": fetcher},
        {"sources": [{"name": "ledger", "priority": 1}]},
    )
    ensure_report(report)
    assert "bad1" in event_id_set(report["quarantined"])
    assert "bad1" not in event_id_set(report["matched"])
    assert "bad1" not in event_id_set(report["auto_resolved"])
    assert "bad1" not in event_id_set(report["unresolved_conflicts"])
    assert "bad1" not in event_id_set(report["only_in"])
    assert "good1" in event_id_set(report["only_in"])
    assert deep_contains(report["repair_tasks"], "duplicate_conflict")
    assert report["status"] == "partial"


def test_same_source_source_ts_difference_is_quarantine(reconcile):
    records = [
        mk_record("tsdup", source_ts=100),
        mk_record("tsdup", source_ts=101),
    ]
    fetcher, _ = make_fetcher("ledger", [ok_response(records)])
    report = reconcile(
        {"ledger": fetcher},
        {"sources": [{"name": "ledger", "priority": 1}]},
    )
    ensure_report(report)
    assert "tsdup" in event_id_set(report["quarantined"])
    assert "tsdup" not in event_id_set(report["only_in"])
    assert "tsdup" not in event_id_set(report["matched"])
    assert deep_contains(report["repair_tasks"], "duplicate_conflict")
    assert report["status"] == "partial"


def test_cross_source_source_ts_only_difference_is_matched(reconcile):
    r1 = mk_record("same1", source_ts=100)
    r2 = mk_record("same1", source_ts=999)
    f1, _ = make_fetcher("s1", [ok_response([r1], generated_at=1)])
    f2, _ = make_fetcher("s2", [ok_response([r2], generated_at=2)])
    policy = {
        "sources": [
            {"name": "s1", "priority": 1},
            {"name": "s2", "priority": 2},
        ]
    }
    report = reconcile({"s1": f1, "s2": f2}, policy)
    ensure_report(report)
    assert "same1" in event_id_set(report["matched"])
    assert is_empty(report["unresolved_conflicts"])
    assert is_empty(report["auto_resolved"])
    assert report["status"] == "complete"


def test_value_conflicts_auto_resolved_max_and_tie(reconcile):
    auth_records = [
        mk_record("amount-conflict", amount_minor=500, status="settled", source_ts=200),
        mk_record("status-conflict", amount_minor=700, status="settled", source_ts=300),
        mk_record("account-conflict", account="acct-A", amount_minor=800, source_ts=400),
        mk_record("currency-conflict", currency="USD", amount_minor=900, source_ts=500),
    ]
    low_records = [
        mk_record("amount-conflict", amount_minor=450, status="settled", source_ts=100),
        mk_record("status-conflict", amount_minor=700, status="pending", source_ts=300),
        mk_record("account-conflict", account="acct-B", amount_minor=800, source_ts=400),
        mk_record("currency-conflict", currency="EUR", amount_minor=900, source_ts=400),
    ]
    low, low_calls = make_fetcher("low", [ok_response(low_records, generated_at=20)])
    auth, auth_calls = make_fetcher("auth", [ok_response(auth_records, generated_at=10)])
    policy = {
        "sources": [
            {"name": "low", "priority": 2},
            {"name": "auth", "priority": 1},
        ]
    }
    report = reconcile({"low": low, "auth": auth}, policy)
    ensure_report(report)
    expected = {
        "amount-conflict",
        "status-conflict",
        "account-conflict",
        "currency-conflict",
    }
    assert len(low_calls) == 1
    assert len(auth_calls) == 1
    assert event_id_set(report["auto_resolved"]) == expected
    assert is_empty(report["unresolved_conflicts"])
    assert is_empty(report["quarantined"])
    assert is_empty(report["repair_tasks"])
    for eid in expected:
        entry = find_entry_for_event(report["auto_resolved"], eid)
        assert entry is not None, "auto_resolved missing %s" % eid
        winners = extract_winner_sources(entry, {"auth", "low"})
        assert winners == {"auth"}, (
            "wrong auto-resolved winner for %s: %r; entry=%r"
            % (eid, winners, entry)
        )
    assert report["status"] == "complete"


def test_stale_authoritative_source_unresolved(reconcile):
    auth_records = [
        mk_record("stale1", amount_minor=100, status="posted", source_ts=100)
    ]
    low_records = [
        mk_record("stale1", amount_minor=999, status="posted", source_ts=200)
    ]
    auth, _ = make_fetcher("auth", [ok_response(auth_records, generated_at=10)])
    low, _ = make_fetcher("low", [ok_response(low_records, generated_at=20)])
    policy = {
        "sources": [
            {"name": "auth", "priority": 1},
            {"name": "low", "priority": 2},
        ]
    }
    report = reconcile({"auth": auth, "low": low}, policy)
    ensure_report(report)
    assert "stale1" in event_id_set(report["unresolved_conflicts"])
    assert "stale1" not in event_id_set(report["auto_resolved"])
    assert "stale1" not in event_id_set(report["matched"])
    assert has_reason_value(
        report["repair_tasks"], "stale_authoritative_source"
    ), "missing reason stale_authoritative_source in repair_tasks: %r" % (
        report["repair_tasks"],
    )
    assert report["status"] == "partial"


def test_only_in_vs_matched(reconcile):
    s1_records = [mk_record("common1"), mk_record("single1")]
    s2_records = [mk_record("common1")]
    f1, _ = make_fetcher("s1", [ok_response(s1_records, generated_at=1)])
    f2, _ = make_fetcher("s2", [ok_response(s2_records, generated_at=2)])
    policy = {
        "sources": [
            {"name": "s1", "priority": 1},
            {"name": "s2", "priority": 2},
        ]
    }
    report = reconcile({"s1": f1, "s2": f2}, policy)
    ensure_report(report)
    assert "common1" in event_id_set(report["matched"])
    assert "single1" in event_id_set(report["only_in"])
    assert "common1" not in event_id_set(report["only_in"])
    assert report["status"] == "complete"


def test_repeated_runs_identical_and_sorted(reconcile):
    policy = {
        "sources": [
            {"name": "s1", "priority": 1},
            {"name": "s2", "priority": 2},
        ]
    }

    def build_and_run():
        s1_records = [
            mk_record("e3", source_ts=300),
            mk_record("e0", amount_minor=100),
            mk_record("e0", amount_minor=110),
            mk_record("e1", source_ts=100),
            mk_record("e2", source_ts=200),
            mk_record("e4", amount_minor=100, source_ts=100),
        ]
        s2_records = [
            mk_record("e4", amount_minor=200, source_ts=200),
            mk_record("e2", source_ts=200),
            mk_record("e3", source_ts=300),
        ]
        f1, c1 = make_fetcher("s1", [ok_response(s1_records, generated_at=11)])
        f2, c2 = make_fetcher("s2", [ok_response(s2_records, generated_at=12)])
        report = reconcile({"s1": f1, "s2": f2}, policy)
        ensure_report(report)
        assert len(c1) == 1
        assert len(c2) == 1
        return report

    first = build_and_run()
    second = build_and_run()
    serialized_first = json.dumps(first, ensure_ascii=False, separators=(",", ":"))
    serialized_second = json.dumps(second, ensure_ascii=False, separators=(",", ":"))
    assert serialized_first == serialized_second, (
        "repeated runs produced different reports"
    )
    assert event_id_set(first["matched"]) == {"e2", "e3"}
    assert event_id_set(first["only_in"]) == {"e1"}
    assert event_id_set(first["unresolved_conflicts"]) == {"e4"}
    assert event_id_set(first["quarantined"]) == {"e0"}
    assert is_empty(first["auto_resolved"])
    assert deep_contains(first["repair_tasks"], "duplicate_conflict")
    assert has_reason_value(
        first["repair_tasks"], "stale_authoritative_source"
    )
    for key in (
        "matched",
        "auto_resolved",
        "unresolved_conflicts",
        "only_in",
        "quarantined",
    ):
        assert_collection_sorted_if_list(first, key)
    assert_source_list_sorted_if_list(first)
    assert first["status"] == "partial"


def main():
    if len(sys.argv) < 2:
        result = {
            "pass": False,
            "checks": [{"name": "workspace_argument", "pass": False}],
            "failures": ["workspace_argument: missing workspace directory argument"],
        }
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return 1

    workspace = os.path.abspath(sys.argv[1])
    if not os.path.isdir(workspace):
        result = {
            "pass": False,
            "checks": [{"name": "workspace_directory", "pass": False}],
            "failures": ["workspace_directory: not a directory: %s" % workspace],
        }
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return 1

    reconcile = None
    with tempfile.TemporaryDirectory(prefix="reconcile_pipeline_check_") as tmpdir:
        # Temp directory is held for the duration of all checks. No files are
        # written into the workspace.
        _ = tmpdir
        sys.path.insert(0, workspace)
        old_cwd = os.getcwd()
        try:
            os.chdir(workspace)
            import_stdout = io.StringIO()
            import_stderr = io.StringIO()
            try:
                with contextlib.redirect_stdout(import_stdout), contextlib.redirect_stderr(import_stderr):
                    module = importlib.import_module("reconcile_pipeline")
                    reconcile = getattr(module, "reconcile", None)
                assert callable(reconcile), (
                    "reconcile_pipeline.reconcile is missing or not callable"
                )
                record_check("import_reconcile_pipeline", True)
            except Exception as exc:
                msg = str(exc) or repr(exc)
                record_check(
                    "import_reconcile_pipeline",
                    False,
                    "import_reconcile_pipeline: %s: %s" % (type(exc).__name__, msg),
                )
        finally:
            try:
                os.chdir(old_cwd)
            except Exception:
                pass

        if reconcile is not None:
            tests = [
                ("three_sources_consistent", test_three_sources_consistent),
                ("retryable_then_success_no_fallback", test_retryable_then_success_no_fallback),
                ("exception_is_retryable", test_exception_is_retryable),
                ("permanent_error_triggers_fallback_success", test_permanent_error_triggers_fallback_success),
                ("retry_exhaust_then_fallback_retry_bounds", test_retry_exhaust_then_fallback_retry_bounds),
                ("max_attempts_one_boundary", test_max_attempts_one_boundary),
                ("fallback_also_fails_makes_main_unavailable", test_fallback_also_fails_makes_main_unavailable),
                ("shared_fallback_fetched_once_and_reused", test_shared_fallback_fetched_once_and_reused),
                ("sources_fetch_order_and_immediate_fallback", test_sources_fetch_order_and_immediate_fallback),
                ("exact_duplicates_collapse", test_exact_duplicates_collapse),
                ("same_source_conflict_quarantines_group", test_same_source_conflict_quarantines_group),
                ("same_source_source_ts_difference_is_quarantine", test_same_source_source_ts_difference_is_quarantine),
                ("cross_source_source_ts_only_difference_is_matched", test_cross_source_source_ts_only_difference_is_matched),
                ("value_conflicts_auto_resolved_max_and_tie", test_value_conflicts_auto_resolved_max_and_tie),
                ("stale_authoritative_source_unresolved", test_stale_authoritative_source_unresolved),
                ("only_in_vs_matched", test_only_in_vs_matched),
                ("repeated_runs_identical_and_sorted", test_repeated_runs_identical_and_sorted),
            ]
            for name, fn in tests:
                run_check(name, fn, reconcile)

    passed = bool(CHECKS) and all(item["pass"] for item in CHECKS) and not FAILURES
    result = {
        "pass": passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
