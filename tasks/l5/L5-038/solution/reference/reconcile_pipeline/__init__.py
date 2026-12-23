"""Deterministic multi-source reconciliation pipeline.

Only Python standard library functionality is used.
"""

from __future__ import annotations

import json
from collections import defaultdict

__all__ = ["reconcile"]

_COMPARE_FIELDS = ("account", "amount_minor", "currency", "status")


def _fetch_one(fetcher, max_attempts):
    """Fetch one source, respecting retry semantics.

    Exceptions are treated as retryable failures. A successful snapshot is
    returned only after all previous attempts have failed or been discarded.
    """
    if not callable(fetcher):
        return False, 0, None

    attempts = 0
    for _ in range(max_attempts):
        attempts += 1
        try:
            response = fetcher()
        except Exception:
            # Exceptions are retryable by contract.
            continue

        if not isinstance(response, dict):
            # Unknown responses are treated as non-retryable failures.
            break

        status = response.get("status")
        if status == "ok":
            return True, attempts, response

        if status == "error":
            if not bool(response.get("retryable", False)):
                break
            # Retryable error: continue until attempts are exhausted.
            continue

        # Unknown status is non-retryable.
        break

    return False, attempts, None


def _record_sort_key(record):
    return json.dumps(record, sort_keys=True, separators=(",", ":"), default=str)


def _id_sort_key(value):
    return "" if value is None else str(value)


def _candidate(source, record):
    result = dict(record)
    result["source"] = source
    return result


def reconcile(fetchers: dict, policy: dict, max_attempts: int = 2) -> dict:
    """Fetch, clean, compare and report reconciliation results."""
    try:
        attempt_limit = max(1, int(max_attempts))
    except (TypeError, ValueError):
        attempt_limit = 2

    fetchers = fetchers if isinstance(fetchers, dict) else {}
    policy = policy if isinstance(policy, dict) else {}
    source_configs = policy.get("sources") or []

    source_meta = {}
    source_records = {}
    source_priority = {}
    fallback_cache = {}
    fallback_users = defaultdict(list)

    # ------------------------------------------------------------------
    # Fetch phase
    # ------------------------------------------------------------------
    for config in source_configs:
        if not isinstance(config, dict):
            continue

        name = config.get("name")
        if name is None:
            continue

        source_priority[name] = config.get("priority")
        ok, attempts, response = _fetch_one(
            fetchers.get(name), attempt_limit
        )

        if ok:
            meta = {
                "status": "ok",
                "attempts": attempts,
                "fallback_for": None,
            }
            if response.get("generated_at") is not None:
                meta["generated_at"] = response.get("generated_at")
            source_meta[name] = meta
            source_records[name] = list(response.get("records") or [])
            continue

        fallback_name = config.get("fallback")
        if fallback_name:
            if fallback_name not in fallback_cache:
                fb_ok, fb_attempts, fb_response = _fetch_one(
                    fetchers.get(fallback_name), attempt_limit
                )
                fallback_cache[fallback_name] = (
                    fb_ok,
                    fb_attempts,
                    fb_response,
                )

                fb_meta = {
                    "status": "fallback_used" if fb_ok else "unavailable",
                    "attempts": fb_attempts,
                    "fallback_for": None,
                }
                if fb_ok and fb_response.get("generated_at") is not None:
                    fb_meta["generated_at"] = fb_response.get("generated_at")
                source_meta[fallback_name] = fb_meta

                if fb_ok:
                    source_records[fallback_name] = list(
                        fb_response.get("records") or []
                    )

            fb_ok, _fb_attempts, _fb_response = fallback_cache[fallback_name]
            fallback_users[fallback_name].append(name)

            source_meta[name] = {
                "status": "degraded" if fb_ok else "unavailable",
                "attempts": attempts,
                "fallback_for": None,
            }
        else:
            source_meta[name] = {
                "status": "unavailable",
                "attempts": attempts,
                "fallback_for": None,
            }

    # A fallback source inherits the best (smallest) priority among the
    # primary sources it successfully replaces. This makes it comparable
    # during conflict resolution without requiring a priority in policy.
    for fallback_name, users in fallback_users.items():
        unique_users = sorted(set(users), key=_id_sort_key)
        meta = source_meta.get(fallback_name)
        if meta is not None:
            if len(unique_users) == 1:
                meta["fallback_for"] = unique_users[0]
            elif unique_users:
                meta["fallback_for"] = unique_users
            else:
                meta["fallback_for"] = None

        fb_ok = fallback_cache[fallback_name][0]
        if fb_ok:
            priorities = []
            for user in unique_users:
                priority = source_priority.get(user)
                if priority is not None:
                    priorities.append(priority)
            if priorities:
                source_priority[fallback_name] = min(priorities)

    # ------------------------------------------------------------------
    # Cleaning phase
    # ------------------------------------------------------------------
    quarantined = []
    repair_tasks = []
    clean_by_source = {}

    for source in sorted(source_records, key=_id_sort_key):
        grouped = defaultdict(list)
        for record in source_records[source]:
            if not isinstance(record, dict):
                continue
            grouped[record.get("event_id")].append(record)

        clean_records = {}
        for event_id in sorted(grouped, key=_id_sort_key):
            records = grouped[event_id]
            first = records[0]

            if all(record == first for record in records[1:]):
                # Exact duplicate deliveries collapse to one record.
                clean_records[event_id] = dict(first)
                continue

            # Conflicting duplicate deliveries quarantine every value from
            # this source/event pair.
            sorted_records = sorted(records, key=_record_sort_key)
            quarantined.append(
                {
                    "event_id": event_id,
                    "source": source,
                    "reason": "duplicate_conflict",
                    "records": [dict(record) for record in sorted_records],
                }
            )
            repair_tasks.append(
                {
                    "event_id": event_id,
                    "source": source,
                    "type": "duplicate_conflict",
                    "reason": "duplicate_conflict",
                }
            )

        clean_by_source[source] = clean_records

    # ------------------------------------------------------------------
    # Cross-source reconciliation phase
    # ------------------------------------------------------------------
    events = defaultdict(dict)
    for source, records_by_event in clean_by_source.items():
        for event_id, record in records_by_event.items():
            events[event_id][source] = record

    matched = []
    auto_resolved = []
    unresolved_conflicts = []
    only_in = []

    def authority_key(source):
        priority = source_priority.get(source)
        if priority is None:
            return (1, 0, _id_sort_key(source))
        return (0, priority, _id_sort_key(source))

    for event_id in sorted(events, key=_id_sort_key):
        by_source = events[event_id]
        source_names = list(by_source.keys())

        if len(source_names) == 1:
            source = source_names[0]
            only_in.append(_candidate(source, by_source[source]))
            continue

        authority_source = min(source_names, key=authority_key)
        authority_record = by_source[authority_source]

        signatures = {
            tuple(by_source[source].get(field) for field in _COMPARE_FIELDS)
            for source in source_names
        }

        if len(signatures) == 1:
            item = _candidate(authority_source, authority_record)
            item["sources"] = sorted(source_names, key=_id_sort_key)
            matched.append(item)
            continue

        candidates = [
            _candidate(source, by_source[source])
            for source in sorted(source_names, key=_id_sort_key)
        ]

        authority_ts = authority_record.get("source_ts")
        latest_ts = max(
            by_source[source].get("source_ts") for source in source_names
        )

        if authority_ts is not None and authority_ts >= latest_ts:
            item = _candidate(authority_source, authority_record)
            item["winner_source"] = authority_source
            item["sources"] = sorted(source_names, key=_id_sort_key)
            item["candidates"] = candidates
            auto_resolved.append(item)
        else:
            unresolved_conflicts.append(
                {
                    "event_id": event_id,
                    "source": authority_source,
                    "authoritative_source": authority_source,
                    "candidates": candidates,
                }
            )
            repair_tasks.append(
                {
                    "event_id": event_id,
                    "source": authority_source,
                    "type": "stale_authoritative_source",
                    "reason": "stale_authoritative_source",
                }
            )

    # ------------------------------------------------------------------
    # Stable ordering and report construction
    # ------------------------------------------------------------------
    matched.sort(key=lambda item: _id_sort_key(item.get("event_id")))
    auto_resolved.sort(key=lambda item: _id_sort_key(item.get("event_id")))
    unresolved_conflicts.sort(
        key=lambda item: _id_sort_key(item.get("event_id"))
    )
    only_in.sort(
        key=lambda item: (
            _id_sort_key(item.get("event_id")),
            _id_sort_key(item.get("source")),
        )
    )
    quarantined.sort(
        key=lambda item: (
            _id_sort_key(item.get("event_id")),
            _id_sort_key(item.get("source")),
        )
    )
    repair_tasks.sort(
        key=lambda task: (
            _id_sort_key(task.get("event_id")),
            _id_sort_key(task.get("source")),
            _id_sort_key(task.get("reason")),
        )
    )

    sources_report = {}
    for source in sorted(source_meta, key=_id_sort_key):
        meta = source_meta[source]
        entry = {
            "status": meta.get("status", "unavailable"),
            "attempts": meta.get("attempts", 0),
        }
        if "generated_at" in meta:
            entry["generated_at"] = meta["generated_at"]
        entry["fallback_for"] = meta.get("fallback_for")
        sources_report[source] = entry

    has_unavailable = any(
        entry.get("status") == "unavailable"
        for entry in sources_report.values()
    )
    partial = bool(
        has_unavailable
        or quarantined
        or unresolved_conflicts
        or repair_tasks
    )

    return {
        "status": "partial" if partial else "complete",
        "sources": sources_report,
        "matched": matched,
        "auto_resolved": auto_resolved,
        "unresolved_conflicts": unresolved_conflicts,
        "only_in": only_in,
        "quarantined": quarantined,
        "repair_tasks": repair_tasks,
    }
