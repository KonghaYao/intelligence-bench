"""Concurrent block-document edit merging utilities."""

import copy

__all__ = ["merge_edits"]


def _replace_lines(lines, start, end, replacement):
    """Return a replaced copy and the normalized half-open range used."""
    old = list(lines)
    new_part = list(replacement)
    n = len(old)

    try:
        s = int(start)
    except (TypeError, ValueError):
        s = 0
    try:
        e = int(end)
    except (TypeError, ValueError):
        e = s

    s = max(0, min(s, n))
    e = max(0, min(e, n))
    if e < s:
        e = s

    return old[:s] + new_part + old[e:], s, e


def _diff_span(old_lines, new_lines):
    """Find one replacement span transforming old_lines into new_lines."""
    old = list(old_lines)
    new = list(new_lines)
    if old == new:
        return None

    limit = min(len(old), len(new))
    prefix = 0
    while prefix < limit and old[prefix] == new[prefix]:
        prefix += 1

    suffix = 0
    while (
        suffix < limit - prefix
        and old[len(old) - 1 - suffix] == new[len(new) - 1 - suffix]
    ):
        suffix += 1

    return prefix, len(old) - suffix


def _commit_lines(block, new_lines, change_span, edit_id):
    """Advance a block version and optionally record its coordinate change."""
    old_version = block["version"]
    old_lines = block["lines"]
    copied_new = list(new_lines)
    new_version = old_version + 1

    if change_span is not None:
        change_start, change_end = change_span
        block["changes"].append(
            {
                "from_version": old_version,
                "to_version": new_version,
                "start": change_start,
                "end": change_end,
                "delta": len(copied_new) - len(old_lines),
                "edit_id": edit_id,
            }
        )

    block["lines"] = copied_new
    block["version"] = new_version
    block["snapshots"][new_version] = list(copied_new)
    return old_version, new_version


def _map_disjoint_range(start, end, changes, base_version):
    """Translate a base-version range through accepted later modifications.

    Returns None when any later accepted modification overlaps the mapped
    range. Insertions strictly inside a non-empty target range are treated as
    overlapping that range.
    """
    mapped_start = start
    mapped_end = end

    for change in changes:
        if change["to_version"] <= base_version:
            continue

        change_start = change["start"]
        change_end = change["end"]
        delta = change["delta"]

        if change_start == change_end:
            point = change_start
            if mapped_start < point < mapped_end:
                return None
            if point <= mapped_start:
                mapped_start += delta
                mapped_end += delta
            continue

        if change_end <= mapped_start:
            mapped_start += delta
            mapped_end += delta
        elif change_start >= mapped_end:
            continue
        else:
            return None

    return mapped_start, mapped_end


def _invoke_resolver(resolver, conflict):
    """Invoke a scripted resolver at most twice."""
    attempts = 0
    last_error = "resolver failed"

    for _ in range(2):
        attempts += 1
        try:
            response = resolver(copy.deepcopy(conflict))
        except Exception as exc:  # Resolver exceptions are ordinary failures.
            last_error = "%s: %s" % (type(exc).__name__, exc)
            continue

        if not isinstance(response, dict):
            last_error = "invalid resolver response"
            continue

        if response.get("status") == "failed":
            last_error = str(response.get("error", "resolver failed"))
            continue

        decision = response.get("decision")
        if decision == "accept_current":
            return {
                "ok": True,
                "decision": decision,
                "lines": copy.deepcopy(conflict["current_lines"]),
                "attempts": attempts,
                "error": None,
            }

        if decision == "accept_candidate":
            return {
                "ok": True,
                "decision": decision,
                "lines": copy.deepcopy(conflict["candidate_lines"]),
                "attempts": attempts,
                "error": None,
            }

        if decision == "merge":
            merged_lines = response.get("lines")
            if not isinstance(merged_lines, list):
                last_error = "merge decision requires a lines list"
                continue
            return {
                "ok": True,
                "decision": decision,
                "lines": copy.deepcopy(merged_lines),
                "attempts": attempts,
                "error": None,
            }

        last_error = "invalid resolver decision"

    return {
        "ok": False,
        "decision": None,
        "lines": None,
        "attempts": attempts,
        "error": last_error,
    }


def _sort_records(records):
    return sorted(
        records,
        key=lambda item: (
            str(item.get("block_id", "")),
            str(item.get("edit_id", "")),
            str(item.get("from_version", "")),
            str(item.get("to_version", "")),
        ),
    )


def merge_edits(document, edits, resolver):
    """Merge a sequence of edits into a block document.

    The input document and edit dictionaries are never modified.
    """
    blocks = {}
    for raw_block in document.get("blocks", []):
        block_id = raw_block["id"]
        version = raw_block["version"]
        lines = list(raw_block["lines"])
        blocks[block_id] = {
            "id": block_id,
            "version": version,
            "lines": lines,
            "snapshots": {version: list(lines)},
            "changes": [],
        }

    seen_edits = {}
    applied = []
    auto_rebased = []
    duplicates_ignored = []
    rejected_conflicts = []
    resolved_conflicts = []
    unresolved_conflicts = []
    manual_resolution_tasks = []

    for edit in edits:
        edit_id = edit.get("edit_id")
        block_id = edit.get("block_id")

        if edit_id in seen_edits:
            if seen_edits[edit_id] == edit:
                duplicates_ignored.append(
                    {
                        "edit_id": edit_id,
                        "block_id": block_id,
                        "reason": "identical_payload",
                    }
                )
            else:
                rejected_conflicts.append(
                    {
                        "edit_id": edit_id,
                        "block_id": block_id,
                        "reason": "payload_mismatch",
                    }
                )
            continue

        seen_edits[edit_id] = copy.deepcopy(edit)

        block = blocks.get(block_id)
        if block is None:
            rejected_conflicts.append(
                {
                    "edit_id": edit_id,
                    "block_id": block_id,
                    "reason": "block_not_found",
                }
            )
            continue

        base_version = edit.get("base_version")
        start = edit.get("start", 0)
        end = edit.get("end", start)
        replacement_lines = list(edit.get("lines", []))
        current_version = block["version"]

        # Direct application against the current version.
        if base_version == current_version:
            new_lines, used_start, used_end = _replace_lines(
                block["lines"], start, end, replacement_lines
            )
            old_version, new_version = _commit_lines(
                block,
                new_lines,
                (used_start, used_end),
                edit_id,
            )
            applied.append(
                {
                    "edit_id": edit_id,
                    "block_id": block_id,
                    "from_version": old_version,
                    "to_version": new_version,
                }
            )
            continue

        conflict_reason = None
        mapped_range = None

        # Historical baseline: attempt an automatic rebase when possible.
        if (
            isinstance(base_version, int)
            and base_version < current_version
            and base_version in block["snapshots"]
        ):
            mapped_range = _map_disjoint_range(
                start,
                end,
                block["changes"],
                base_version,
            )
            if mapped_range is None:
                conflict_reason = "rebase_overlap"
        else:
            conflict_reason = "base_version_unavailable"

        if mapped_range is not None:
            mapped_start, mapped_end = mapped_range
            new_lines, used_start, used_end = _replace_lines(
                block["lines"], mapped_start, mapped_end, replacement_lines
            )
            old_version, new_version = _commit_lines(
                block,
                new_lines,
                (used_start, used_end),
                edit_id,
            )
            applied.append(
                {
                    "edit_id": edit_id,
                    "block_id": block_id,
                    "from_version": old_version,
                    "to_version": new_version,
                }
            )
            auto_rebased.append(
                {
                    "edit_id": edit_id,
                    "block_id": block_id,
                    "base_version": base_version,
                    "from_version": old_version,
                    "to_version": new_version,
                    "rebased_start": used_start,
                    "rebased_end": used_end,
                }
            )
            continue

        # Conflict: build the candidate against its base snapshot when present.
        base_lines = block["snapshots"].get(base_version)
        if base_lines is None:
            # A missing history still needs a well-formed candidate for the
            # resolver/manual task. Best effort is to apply against current.
            base_lines = block["lines"]

        candidate_lines, _, _ = _replace_lines(
            base_lines, start, end, replacement_lines
        )
        current_lines = list(block["lines"])

        conflict = {
            "block_id": block_id,
            "edit_id": edit_id,
            "current_lines": copy.deepcopy(current_lines),
            "candidate_lines": copy.deepcopy(candidate_lines),
        }

        resolution = _invoke_resolver(resolver, conflict)
        if resolution["ok"]:
            resolved_lines = list(resolution["lines"])
            decision = resolution["decision"]
            attempts = resolution["attempts"]

            if decision == "accept_current":
                change_span = None
                resolved_lines = list(block["lines"])
            else:
                change_span = _diff_span(block["lines"], resolved_lines)

            old_version, new_version = _commit_lines(
                block,
                resolved_lines,
                change_span,
                edit_id,
            )
            resolved_conflicts.append(
                {
                    "edit_id": edit_id,
                    "block_id": block_id,
                    "decision": decision,
                    "resolver_attempts": attempts,
                    "from_version": old_version,
                    "to_version": new_version,
                }
            )
        else:
            attempts = resolution["attempts"]
            error_text = resolution["error"]

            unresolved_conflicts.append(
                {
                    "edit_id": edit_id,
                    "block_id": block_id,
                    "base_version": base_version,
                    "reason": conflict_reason,
                    "resolver_attempts": attempts,
                    "error": error_text,
                }
            )
            manual_resolution_tasks.append(
                {
                    "task_id": "%s:%s" % (block_id, edit_id),
                    "edit_id": edit_id,
                    "block_id": block_id,
                    "base_version": base_version,
                    "editor": edit.get("editor"),
                    "start": start,
                    "end": end,
                    "replacement_lines": copy.deepcopy(replacement_lines),
                    "current_lines": current_lines,
                    "candidate_lines": candidate_lines,
                    "reason": conflict_reason,
                    "resolver_attempts": attempts,
                    "error": error_text,
                }
            )

    final_blocks = sorted(
        [
            {
                "id": block["id"],
                "version": block["version"],
                "lines": list(block["lines"]),
            }
            for block in blocks.values()
        ],
        key=lambda item: str(item["id"]),
    )

    return {
        "doc_id": copy.deepcopy(document.get("doc_id")),
        "final_blocks": final_blocks,
        "applied": _sort_records(applied),
        "auto_rebased": _sort_records(auto_rebased),
        "duplicates_ignored": _sort_records(duplicates_ignored),
        "rejected_conflicts": _sort_records(rejected_conflicts),
        "resolved_conflicts": _sort_records(resolved_conflicts),
        "unresolved_conflicts": _sort_records(unresolved_conflicts),
        "manual_resolution_tasks": _sort_records(manual_resolution_tasks),
    }
