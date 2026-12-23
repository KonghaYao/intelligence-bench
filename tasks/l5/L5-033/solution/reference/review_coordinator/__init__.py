import json

_SEVERITIES = {"block", "warn", "info"}


def _canonical(value):
    try:
        return json.dumps(
            value,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
    except Exception:
        return repr(value)


def _safe_dispatch(dispatch, task, reviewer_id):
    try:
        result = dispatch(dict(task), reviewer_id)
    except Exception as exc:
        return {"status": "failed", "error": str(exc)}
    if not isinstance(result, dict):
        return {"status": "failed", "error": "dispatch result is not a dict"}
    return result


def _classify_result(raw_result, base_revision):
    if raw_result.get("status") == "ok":
        if raw_result.get("revision") == base_revision:
            return "ok"
        return "stale"
    return "failed"


def _validate_finding(raw_finding):
    if not isinstance(raw_finding, dict):
        return None, ["not_an_object"]

    reasons = []

    if "rule" not in raw_finding or raw_finding.get("rule") in (None, ""):
        reasons.append("missing_rule")
    elif not isinstance(raw_finding.get("rule"), str):
        reasons.append("invalid_rule")

    line = raw_finding.get("line")
    if (
        not isinstance(line, int)
        or isinstance(line, bool)
        or line <= 0
    ):
        reasons.append("invalid_line")

    severity = raw_finding.get("severity")
    if severity not in _SEVERITIES:
        reasons.append("invalid_severity")

    if reasons:
        return None, reasons

    return {
        "rule": raw_finding["rule"],
        "line": line,
        "severity": severity,
        "evidence": raw_finding.get("evidence"),
    }, []


def _record_invalid(state, task_id, reviewer_id, attempt, raw_finding, reasons):
    if isinstance(raw_finding, dict):
        entry = dict(raw_finding)
    else:
        entry = {"value": raw_finding}

    entry.update(
        {
            "task_id": task_id,
            "reviewer": reviewer_id,
            "attempt": attempt,
            "finding": raw_finding,
            "reasons": list(reasons),
            "reason": ",".join(reasons),
        }
    )
    state["invalid_findings"].append(entry)


def _extract_valid_findings(raw_result, task_id, reviewer_id, attempt, state):
    findings = raw_result.get("findings", [])
    if findings is None:
        findings = []

    if not isinstance(findings, list):
        _record_invalid(
            state,
            task_id,
            reviewer_id,
            attempt,
            findings,
            ["findings_not_a_list"],
        )
        return []

    valid = []
    for raw_finding in findings:
        normalized, reasons = _validate_finding(raw_finding)
        if reasons:
            _record_invalid(
                state,
                task_id,
                reviewer_id,
                attempt,
                raw_finding,
                reasons,
            )
        else:
            valid.append(normalized)

    valid.sort(
        key=lambda f: (
            str(f["rule"]),
            int(f["line"]),
            str(f["severity"]),
            _canonical(f.get("evidence")),
        )
    )
    return valid


def _add_finding(dedup, file_name, finding, reviewer_id, required_role, priority):
    evidence = finding.get("evidence")
    evidence_key = _canonical(evidence)
    key = (
        file_name,
        finding["rule"],
        finding["line"],
        finding["severity"],
        evidence_key,
    )

    entry = dedup.get(key)
    if entry is None:
        entry = {
            "file": file_name,
            "rule": finding["rule"],
            "line": finding["line"],
            "severity": finding["severity"],
            "evidence": evidence,
            "supporters": set(),
            "roles": set(),
            "priorities": [],
        }
        dedup[key] = entry

    entry["supporters"].add(reviewer_id)
    if required_role is not None:
        entry["roles"].add(required_role)
    if priority is not None:
        entry["priorities"].append(priority)


def _process_valid_result(raw_result, file_name, reviewer_id, required_role, priority, task_id, attempt, state, dedup):
    valid_findings = _extract_valid_findings(
        raw_result,
        task_id,
        reviewer_id,
        attempt,
        state,
    )
    for finding in valid_findings:
        _add_finding(
            dedup,
            file_name,
            finding,
            reviewer_id,
            required_role,
            priority,
        )


def _do_dispatch(dispatch, task, reviewer_id, attempt, base_revision, state, counts):
    counts[reviewer_id] = counts.get(reviewer_id, 0) + 1
    raw_result = _safe_dispatch(dispatch, task, reviewer_id)
    outcome = _classify_result(raw_result, base_revision)

    task_id = task.get("id")
    state["dispatches"].append(
        {
            "task_id": task_id,
            "reviewer": reviewer_id,
            "attempt": attempt,
            "outcome": outcome,
        }
    )

    if outcome == "stale":
        state["stale_results"].append(
            {
                "task_id": task_id,
                "reviewer": reviewer_id,
                "attempt": attempt,
                "revision": raw_result.get("revision"),
            }
        )

    return raw_result, outcome


def _choose_by_load(eligible_reviewers, counts):
    return min(
        eligible_reviewers,
        key=lambda reviewer_id: (counts.get(reviewer_id, 0), reviewer_id),
    )


def coordinate(case, dispatch):
    change = case.get("change", {}) or {}
    base_revision = change.get("base_revision")

    state = {
        "dispatches": [],
        "stale_results": [],
        "invalid_findings": [],
    }

    reviewer_roles = {}
    for reviewer in case.get("reviewers", []) or []:
        if not isinstance(reviewer, dict):
            continue
        reviewer_id = reviewer.get("id")
        if reviewer_id is None:
            continue
        roles = reviewer.get("roles", [])
        if isinstance(roles, str):
            roles = [roles]
        reviewer_roles.setdefault(reviewer_id, set()).update(roles or [])

    reviewer_ids = sorted(reviewer_roles.keys(), key=lambda value: str(value))
    counts = {reviewer_id: 0 for reviewer_id in reviewer_ids}

    def task_sort_key(task):
        return (task.get("priority", 0), str(task.get("id", "")))

    tasks = sorted(list(case.get("tasks", []) or []), key=task_sort_key)

    unresolved_tasks = []
    dedup = {}

    for task in tasks:
        task_id = task.get("id")
        file_name = task.get("file")
        required_role = task.get("required_role")
        priority = task.get("priority")

        eligible = [
            reviewer_id
            for reviewer_id in reviewer_ids
            if required_role in reviewer_roles.get(reviewer_id, set())
        ]

        if not eligible:
            unresolved_tasks.append(task_id)
            continue

        first_reviewer = _choose_by_load(eligible, counts)
        raw_result, outcome = _do_dispatch(
            dispatch,
            task,
            first_reviewer,
            1,
            base_revision,
            state,
            counts,
        )

        if outcome == "ok":
            _process_valid_result(
                raw_result,
                file_name,
                first_reviewer,
                required_role,
                priority,
                task_id,
                1,
                state,
                dedup,
            )
            continue

        retry_eligible = [
            reviewer_id for reviewer_id in eligible if reviewer_id != first_reviewer
        ]

        if not retry_eligible:
            unresolved_tasks.append(task_id)
            continue

        second_reviewer = _choose_by_load(retry_eligible, counts)
        raw_result, outcome = _do_dispatch(
            dispatch,
            task,
            second_reviewer,
            2,
            base_revision,
            state,
            counts,
        )

        if outcome == "ok":
            _process_valid_result(
                raw_result,
                file_name,
                second_reviewer,
                required_role,
                priority,
                task_id,
                2,
                state,
                dedup,
            )
            continue

        unresolved_tasks.append(task_id)

    grouped = {}
    for entry in dedup.values():
        location = (entry["file"], entry["rule"], entry["line"])
        grouped.setdefault(location, []).append(entry)

    locations = sorted(
        grouped.keys(),
        key=lambda loc: (str(loc[0]), str(loc[1]), int(loc[2])),
    )

    conflicts = []
    unresolved_conflicts = []

    for location in locations:
        file_name, rule, line = location
        entries = grouped[location]
        candidates = sorted({entry["severity"] for entry in entries})

        if len(candidates) <= 1:
            continue

        side_reviewers = set()
        required_roles = set()
        priorities = []

        for entry in entries:
            side_reviewers.update(entry["supporters"])
            required_roles.update(entry["roles"])
            priorities.extend(entry["priorities"])

        conflict_role = sorted(required_roles, key=str)[0] if required_roles else None

        eligible_arbiters = []
        if conflict_role is not None:
            eligible_arbiters = [
                reviewer_id
                for reviewer_id in reviewer_ids
                if conflict_role in reviewer_roles.get(reviewer_id, set())
                and reviewer_id not in side_reviewers
            ]

        resolved_by = None
        winner = None

        if eligible_arbiters:
            arbiter = eligible_arbiters[0]
            if priorities:
                try:
                    tie_priority = min(priorities)
                except TypeError:
                    tie_priority = 0
            else:
                tie_priority = 0

            tie_task_id = "tie:{}:{}:{}".format(file_name, rule, line)
            tie_task = {
                "id": tie_task_id,
                "file": file_name,
                "required_role": conflict_role,
                "priority": tie_priority,
            }

            raw_result, outcome = _do_dispatch(
                dispatch,
                tie_task,
                arbiter,
                1,
                base_revision,
                state,
                counts,
            )

            if outcome == "ok":
                valid_findings = _extract_valid_findings(
                    raw_result,
                    tie_task_id,
                    arbiter,
                    1,
                    state,
                )

                target_findings = [
                    finding
                    for finding in valid_findings
                    if finding["rule"] == rule and finding["line"] == line
                ]
                target_severities = sorted(
                    {finding["severity"] for finding in target_findings}
                )

                if len(target_severities) == 1:
                    winner = target_severities[0]
                    resolved_by = arbiter

                    keys_to_remove = []
                    for key, entry in list(dedup.items()):
                        entry_location = (
                            entry["file"],
                            entry["rule"],
                            entry["line"],
                        )
                        if entry_location == location and entry["severity"] != winner:
                            keys_to_remove.append(key)

                    for key in keys_to_remove:
                        del dedup[key]

                    for finding in target_findings:
                        _add_finding(
                            dedup,
                            file_name,
                            finding,
                            arbiter,
                            None,
                            None,
                        )

        resolved = resolved_by is not None and winner is not None
        conflict_record = {
            "file": file_name,
            "rule": rule,
            "line": line,
            "candidates": candidates,
            "resolved_by": resolved_by,
            "winner": winner,
            "resolved": resolved,
        }
        conflicts.append(conflict_record)

        if not resolved:
            unresolved_conflicts.append(
                {
                    "file": file_name,
                    "rule": rule,
                    "line": line,
                    "candidates": list(candidates),
                    "resolved_by": None,
                    "winner": None,
                    "resolved": False,
                }
            )

    merged_findings = []
    for entry in dedup.values():
        merged_findings.append(
            {
                "file": entry["file"],
                "rule": entry["rule"],
                "line": entry["line"],
                "severity": entry["severity"],
                "supporters": sorted(entry["supporters"], key=str),
                "evidence": entry["evidence"],
            }
        )

    merged_findings.sort(
        key=lambda finding: (
            str(finding["file"]),
            str(finding["rule"]),
            int(finding["line"]),
            str(finding["severity"]),
            _canonical(finding.get("evidence")),
        )
    )

    conflicts.sort(
        key=lambda item: (
            str(item["file"]),
            str(item["rule"]),
            int(item["line"]),
        )
    )

    unresolved_conflicts.sort(
        key=lambda item: (
            str(item["file"]),
            str(item["rule"]),
            int(item["line"]),
        )
    )

    state["dispatches"].sort(
        key=lambda item: (
            str(item["task_id"]),
            int(item["attempt"]),
            str(item["reviewer"]),
            str(item["outcome"]),
        )
    )

    state["stale_results"].sort(
        key=lambda item: (
            str(item["task_id"]),
            str(item["reviewer"]),
            int(item["attempt"]),
            _canonical(item.get("revision")),
        )
    )

    state["invalid_findings"].sort(
        key=lambda item: (
            str(item.get("task_id")),
            str(item.get("reviewer")),
            int(item.get("attempt", 0)),
            _canonical(item.get("reasons")),
            _canonical(item.get("finding")),
        )
    )

    unresolved_tasks_sorted = sorted(unresolved_tasks, key=str)

    if unresolved_tasks_sorted or unresolved_conflicts:
        gate_status = "blocked"
    elif any(finding["severity"] == "block" for finding in merged_findings):
        gate_status = "changes_requested"
    else:
        gate_status = "approved"

    return {
        "change_id": change.get("id"),
        "base_revision": base_revision,
        "dispatches": state["dispatches"],
        "merged_findings": merged_findings,
        "conflicts": conflicts,
        "unresolved_conflicts": unresolved_conflicts,
        "unresolved_tasks": unresolved_tasks_sorted,
        "stale_results": state["stale_results"],
        "invalid_findings": state["invalid_findings"],
        "gate_status": gate_status,
    }


__all__ = ["coordinate"]
