from __future__ import annotations

import heapq
from typing import Any, Dict, List, Sequence

ALLOWED_ACTIONS = frozenset({"delete", "redact", "anonymize"})
TOP_LEVEL_FIELDS = frozenset({"request_id", "subject_ref", "deadline_days", "stores"})
STORE_FIELDS = frozenset(
    {
        "id",
        "service",
        "owner",
        "matched",
        "action",
        "legal_hold",
        "retention_remaining_days",
        "backup_retention_days",
    }
)
TERMINAL_KINDS = frozenset({"verify", "verify-exception", "backup"})


class PlanError(Exception):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail

    def __str__(self) -> str:
        return self.code + ": " + self.detail


def _invalid(detail: str) -> None:
    raise PlanError("INVALID_REQUEST", detail)


def _has_control_character(value: str) -> bool:
    for character in value:
        code = ord(character)
        if code < 32 or code == 127:
            return True
    return False


def _validate_request_id(value: Any) -> str:
    if not isinstance(value, str):
        _invalid("request_id must be a string")
    if not value.strip():
        _invalid("request_id must be non-empty")
    if len(value) > 256:
        _invalid("request_id is too long")
    if _has_control_character(value):
        _invalid("request_id contains control characters")
    if "@" in value:
        _invalid("request_id must not contain raw personal data")
    return value


def _validate_subject_ref(value: Any) -> str:
    if not isinstance(value, str):
        _invalid("subject_ref must be a string")
    if not value.strip():
        _invalid("subject_ref must be non-empty")
    if len(value) > 1024:
        _invalid("subject_ref is too long")
    if _has_control_character(value):
        _invalid("subject_ref contains control characters")
    if "@" in value:
        _invalid("subject_ref must be an opaque identifier")
    return value


def _is_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_nonempty_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _invalid(field_name + " must be a non-empty string")
    if _has_control_character(value):
        _invalid(field_name + " contains control characters")
    return value


def validate_request(data: Any) -> Dict[str, Any]:
    if not isinstance(data, dict):
        _invalid("top-level request must be a JSON object")

    keys = set(data.keys())
    missing = sorted(TOP_LEVEL_FIELDS - keys)
    extra = sorted(keys - TOP_LEVEL_FIELDS)
    if missing:
        _invalid("missing top-level fields: " + ", ".join(missing))
    if extra:
        _invalid("unknown top-level fields: " + ", ".join(extra))

    request_id = _validate_request_id(data["request_id"])
    subject_ref = _validate_subject_ref(data["subject_ref"])

    deadline_days = data["deadline_days"]
    if not _is_integer(deadline_days) or deadline_days <= 0:
        _invalid("deadline_days must be a positive integer")

    raw_stores = data["stores"]
    if not isinstance(raw_stores, list) or not raw_stores:
        _invalid("stores must be a non-empty array")

    normalized_stores: List[Dict[str, Any]] = []
    seen_ids = set()

    for index, raw_store in enumerate(raw_stores):
        prefix = "stores[" + str(index) + "]"
        if not isinstance(raw_store, dict):
            _invalid(prefix + " must be an object")

        store_keys = set(raw_store.keys())
        missing_store = sorted(STORE_FIELDS - store_keys)
        extra_store = sorted(store_keys - STORE_FIELDS)
        if missing_store:
            _invalid(prefix + " missing fields: " + ", ".join(missing_store))
        if extra_store:
            _invalid(prefix + " has unknown fields: " + ", ".join(extra_store))

        store_id = raw_store["id"]
        if not isinstance(store_id, str) or not store_id.strip():
            _invalid(prefix + ".id must be a non-empty string")
        if len(store_id) > 512:
            _invalid(prefix + ".id is too long")
        if _has_control_character(store_id):
            _invalid(prefix + ".id contains control characters")

        if store_id in seen_ids:
            raise PlanError("DUPLICATE_STORE", "duplicate store id: " + store_id)
        seen_ids.add(store_id)

        service = _validate_nonempty_text(raw_store["service"], prefix + ".service")
        owner = _validate_nonempty_text(raw_store["owner"], prefix + ".owner")

        matched = raw_store["matched"]
        if not isinstance(matched, bool):
            _invalid(prefix + ".matched must be a boolean")

        action = raw_store["action"]
        if not isinstance(action, str) or action not in ALLOWED_ACTIONS:
            _invalid(prefix + ".action is unknown; allowed actions are delete, redact, anonymize")

        legal_hold = raw_store["legal_hold"]
        if not isinstance(legal_hold, bool):
            _invalid(prefix + ".legal_hold must be a boolean")

        retention_remaining_days = raw_store["retention_remaining_days"]
        if not _is_integer(retention_remaining_days) or retention_remaining_days < 0:
            _invalid(prefix + ".retention_remaining_days must be a non-negative integer")

        backup_retention_days = raw_store["backup_retention_days"]
        if not _is_integer(backup_retention_days) or backup_retention_days < 0:
            _invalid(prefix + ".backup_retention_days must be a non-negative integer")

        normalized_stores.append(
            {
                "id": store_id,
                "service": service,
                "owner": owner,
                "matched": matched,
                "action": action,
                "legal_hold": legal_hold,
                "retention_remaining_days": retention_remaining_days,
                "backup_retention_days": backup_retention_days,
            }
        )

    if not any(store["matched"] for store in normalized_stores):
        raise PlanError("NO_MATCHES", "no store is marked as matched")

    return {
        "request_id": request_id,
        "subject_ref": subject_ref,
        "deadline_days": deadline_days,
        "stores": normalized_stores,
    }


def _make_task(
    task_id: str,
    store_id: str,
    kind: str,
    action: str,
    owner: str,
    depends_on: Sequence[str],
    earliest_day: int,
    acceptance: str,
    evidence: str,
) -> Dict[str, Any]:
    return {
        "id": task_id,
        "store_id": store_id,
        "kind": kind,
        "action": action,
        "owner": owner,
        "depends_on": sorted(list(depends_on)),
        "earliest_day": earliest_day,
        "acceptance": acceptance,
        "evidence": evidence,
    }


def _evidence(request_id: str, store_id: str, intent: str) -> str:
    return "request=" + request_id + "; store=" + store_id + "; query_intent=" + intent


def _topological_order(tasks: List[Dict[str, Any]]) -> List[str]:
    by_id = {task["id"]: task for task in tasks}
    indegree = {task_id: 0 for task_id in by_id}
    dependents: Dict[str, List[str]] = {task_id: [] for task_id in by_id}

    for task in tasks:
        task_id = task["id"]
        dependencies = task["depends_on"]
        indegree[task_id] = len(dependencies)
        for dependency in dependencies:
            if dependency not in by_id:
                raise RuntimeError("unknown dependency: " + dependency)
            dependents[dependency].append(task_id)

    ready = [task_id for task_id in by_id if indegree[task_id] == 0]
    heapq.heapify(ready)
    order: List[str] = []

    while ready:
        current = heapq.heappop(ready)
        order.append(current)
        for successor in dependents[current]:
            indegree[successor] -= 1
            if indegree[successor] == 0:
                heapq.heappush(ready, successor)

    if len(order) != len(tasks):
        raise RuntimeError("task dependency graph contains a cycle")

    return order


def build_plan(data: Any) -> Dict[str, Any]:
    validated = validate_request(data)

    request_id = validated["request_id"]
    subject_ref = validated["subject_ref"]
    deadline_days = validated["deadline_days"]
    stores = validated["stores"]

    matched_stores = sorted(
        [store for store in stores if store["matched"]],
        key=lambda store: store["id"],
    )
    excluded_store_ids = sorted(
        [store["id"] for store in stores if not store["matched"]]
    )

    tasks: List[Dict[str, Any]] = []

    for store in matched_stores:
        store_id = store["id"]
        requested_action = store["action"]

        if store["legal_hold"]:
            exception_id = "exception:" + store_id
            tasks.append(
                _make_task(
                    task_id=exception_id,
                    store_id=store_id,
                    kind="exception",
                    action="retain",
                    owner="legal",
                    depends_on=[],
                    earliest_day=1,
                    acceptance="Record the legal-hold basis and retain the store without deletion.",
                    evidence=_evidence(
                        request_id,
                        store_id,
                        "record and reference the legal-hold basis for a retention exception",
                    ),
                )
            )

            verify_exception_id = "verify-exception:" + store_id
            tasks.append(
                _make_task(
                    task_id=verify_exception_id,
                    store_id=store_id,
                    kind="verify-exception",
                    action="verify",
                    owner="privacy-qa",
                    depends_on=[exception_id],
                    earliest_day=2,
                    acceptance="Confirm that no unauthorized deletion occurred while the legal hold applies.",
                    evidence=_evidence(
                        request_id,
                        store_id,
                        "confirm that no deletion occurred while the legal hold applies",
                    ),
                )
            )
            continue

        retention_days = store["retention_remaining_days"]
        if retention_days > 0:
            wait_id = "wait-retention:" + store_id
            tasks.append(
                _make_task(
                    task_id=wait_id,
                    store_id=store_id,
                    kind="wait",
                    action="wait",
                    owner="privacy-ops",
                    depends_on=[],
                    earliest_day=retention_days,
                    acceptance="Recheck the retention expiry before applying the requested action.",
                    evidence=_evidence(
                        request_id,
                        store_id,
                        "confirm retention expiry before applying the requested action",
                    ),
                )
            )
            erase_day = retention_days + 1
            erase_dependencies = [wait_id]
        else:
            erase_day = 1
            erase_dependencies = []

        erase_id = "erase:" + store_id
        tasks.append(
            _make_task(
                task_id=erase_id,
                store_id=store_id,
                kind="erase",
                action=requested_action,
                owner=store["owner"],
                depends_on=erase_dependencies,
                earliest_day=erase_day,
                acceptance="Apply the requested " + requested_action + " action to the matched store and record completion.",
                evidence=_evidence(
                    request_id,
                    store_id,
                    "execute the requested action and preserve this audit reference",
                ),
            )
        )

        verify_id = "verify:" + store_id
        tasks.append(
            _make_task(
                task_id=verify_id,
                store_id=store_id,
                kind="verify",
                action="verify",
                owner="privacy-qa",
                depends_on=[erase_id],
                earliest_day=erase_day + 1,
                acceptance="Confirm that live storage no longer retrieves the subject reference, or that target fields reflect the requested action.",
                evidence=_evidence(
                    request_id,
                    store_id,
                    "search live storage for absence of the subject reference or the requested field state",
                ),
            )
        )

        backup_id = "backup-expiry:" + store_id
        backup_offset = max(1, store["backup_retention_days"])
        tasks.append(
            _make_task(
                task_id=backup_id,
                store_id=store_id,
                kind="backup",
                action="expire",
                owner="backup-ops",
                depends_on=[erase_id],
                earliest_day=erase_day + backup_offset,
                acceptance="Once the backup retention period is reached, clear backup copies or record their natural expiry.",
                evidence=_evidence(
                    request_id,
                    store_id,
                    "inspect backup retention metadata and clear copies or record natural expiry",
                ),
            )
        )

    depended_upon = set()
    for task in tasks:
        for dependency in task["depends_on"]:
            depended_upon.add(dependency)

    terminal_ids = sorted(
        task["id"]
        for task in tasks
        if task["kind"] in TERMINAL_KINDS and task["id"] not in depended_upon
    )

    if not terminal_ids:
        raise RuntimeError("no terminal tasks were generated")

    task_by_id = {task["id"]: task for task in tasks}
    audit_day = max(task_by_id[task_id]["earliest_day"] for task_id in terminal_ids) + 1
    audit_id = "audit:" + request_id

    tasks.append(
        _make_task(
            task_id=audit_id,
            store_id="",
            kind="audit",
            action="audit",
            owner="privacy-officer",
            depends_on=terminal_ids,
            earliest_day=audit_day,
            acceptance="Review all task evidence and legal-hold exceptions for completeness and consistency.",
            evidence="request=" + request_id + "; query_intent=review all task evidence and legal-hold exceptions",
        )
    )

    ordered_tasks = sorted(tasks, key=lambda task: task["id"])
    topological_order = _topological_order(ordered_tasks)

    erase_store_count = sum(1 for store in matched_stores if not store["legal_hold"])
    exception_store_count = sum(1 for store in matched_stores if store["legal_hold"])
    deferred_store_count = sum(
        1
        for store in matched_stores
        if not store["legal_hold"] and store["retention_remaining_days"] > 0
    )
    requires_manual_review = any(store["legal_hold"] for store in matched_stores)

    summary = {
        "matched_store_count": len(matched_stores),
        "erase_store_count": erase_store_count,
        "exception_store_count": exception_store_count,
        "deferred_store_count": deferred_store_count,
        "estimated_closure_day": audit_day,
        "deadline_met": audit_day <= deadline_days,
        "requires_manual_review": requires_manual_review,
    }

    return {
        "request_id": request_id,
        "subject_ref": subject_ref,
        "deadline_days": deadline_days,
        "tasks": ordered_tasks,
        "topological_order": topological_order,
        "excluded_store_ids": excluded_store_ids,
        "summary": summary,
    }
