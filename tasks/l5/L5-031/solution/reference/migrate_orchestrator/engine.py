import json
import os
import tempfile
from collections import defaultdict, deque


RETRYABLE_OUTCOMES = {"transient", "timeout", "ack_lost"}
FAULT_KINDS = {"transient", "timeout", "ack_lost", "permanent"}


class InputError(ValueError):
    """Raised when a plan or simulation input is structurally invalid."""


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_positive_int(value):
    return _is_int(value) and value > 0


def load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, UnicodeError, ValueError) as exc:
        raise InputError(f"cannot read JSON file {path!r}: {exc}") from exc


def validate_inputs(plan, simulation):
    if not isinstance(plan, dict):
        raise InputError("plan must be a JSON object")
    if not isinstance(simulation, dict):
        raise InputError("simulation must be a JSON object")

    if "job_id" not in plan or not isinstance(plan["job_id"], str):
        raise InputError("plan.job_id must be a string")

    if "max_attempts" not in plan or not _is_positive_int(plan["max_attempts"]):
        raise InputError("plan.max_attempts must be a positive integer")

    workers = plan.get("workers")
    if not isinstance(workers, list) or not workers:
        raise InputError("plan.workers must be a non-empty list")
    if any(not isinstance(worker, str) for worker in workers):
        raise InputError("plan.workers entries must be strings")
    if len(set(workers)) != len(workers):
        raise InputError("plan.workers must not contain duplicates")

    if "shards" not in plan or not isinstance(plan["shards"], list) or not plan["shards"]:
        raise InputError("plan.shards must be a non-empty list")

    seen_shards = set()
    for shard in plan["shards"]:
        if not isinstance(shard, dict):
            raise InputError("each shard must be an object")
        shard_id = shard.get("shard_id")
        if not isinstance(shard_id, str):
            raise InputError("shard.shard_id must be a string")
        if shard_id in seen_shards:
            raise InputError(f"duplicate shard_id: {shard_id}")
        seen_shards.add(shard_id)

        records = shard.get("records")
        if not isinstance(records, list):
            raise InputError(f"shard {shard_id!r} records must be a list")
        for record in records:
            if not isinstance(record, dict):
                raise InputError(f"shard {shard_id!r} contains a non-object record")
            if "key" not in record or not isinstance(record["key"], str):
                raise InputError(f"shard {shard_id!r} record key must be a string")
            if "value" not in record:
                raise InputError(f"shard {shard_id!r} record missing value")
            if "version" not in record or not _is_int(record["version"]):
                raise InputError(f"shard {shard_id!r} record version must be an integer")

    faults = simulation.get("faults")
    if not isinstance(faults, list):
        raise InputError("simulation.faults must be a list")
    for index, fault in enumerate(faults):
        if not isinstance(fault, dict):
            raise InputError(f"faults[{index}] must be an object")
        if not isinstance(fault.get("shard_id"), str):
            raise InputError(f"faults[{index}].shard_id must be a string")
        if not isinstance(fault.get("worker"), str):
            raise InputError(f"faults[{index}].worker must be a string")
        if not _is_positive_int(fault.get("attempt")):
            raise InputError(f"faults[{index}].attempt must be a positive integer")
        if fault.get("kind") not in FAULT_KINDS:
            raise InputError(f"faults[{index}].kind is invalid")


def _canonical_value(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _public_candidate(candidate):
    return {
        "value": candidate["value"],
        "version": candidate["version"],
        "source": candidate["source"],
    }


def execute_plan(plan, simulation):
    max_attempts = plan["max_attempts"]
    workers = list(plan["workers"])
    faults = simulation["faults"]
    consumed_faults = [False] * len(faults)

    ordered_shards = sorted(plan["shards"], key=lambda item: item["shard_id"])

    metrics = {
        "dispatches": 0,
        "retries": 0,
        "reassignments": 0,
        "commits": 0,
        "stale_results_ignored": 0,
    }

    histories = {}
    status_by_shard = {}
    staged_records = []
    confirmed_logical_keys = set()
    unconfirmed_write_keys = set()

    def consume_fault(shard_id, attempt, worker):
        for index, fault in enumerate(faults):
            if consumed_faults[index]:
                continue
            if (
                fault["shard_id"] == shard_id
                and fault["attempt"] == attempt
                and fault["worker"] == worker
            ):
                consumed_faults[index] = True
                return fault["kind"]
        return "success"

    for shard_index, shard in enumerate(ordered_shards):
        shard_id = shard["shard_id"]
        attempt = 1
        worker = workers[shard_index % len(workers)]
        history = []

        while True:
            metrics["dispatches"] += 1
            outcome = consume_fault(shard_id, attempt, worker)
            history.append(
                {
                    "attempt": attempt,
                    "worker": worker,
                    "outcome": outcome,
                }
            )

            if outcome == "success":
                seen_in_attempt = set()
                for record in shard["records"]:
                    logical_key = (shard_id, record["key"])
                    if logical_key in seen_in_attempt:
                        continue
                    seen_in_attempt.add(logical_key)
                    unconfirmed_write_keys.discard(logical_key)
                    if logical_key not in confirmed_logical_keys:
                        confirmed_logical_keys.add(logical_key)
                        staged_records.append(
                            {
                                "shard_id": shard_id,
                                "key": record["key"],
                                "value": record["value"],
                                "version": record["version"],
                            }
                        )
                status_by_shard[shard_id] = "committed"
                break

            if outcome == "permanent":
                status_by_shard[shard_id] = "dead_lettered"
                break

            if outcome == "ack_lost":
                for record in shard["records"]:
                    unconfirmed_write_keys.add((shard_id, record["key"]))

            if outcome == "timeout":
                metrics["stale_results_ignored"] += 1

            if attempt >= max_attempts:
                status_by_shard[shard_id] = "dead_lettered"
                break

            alternatives = [candidate for candidate in workers if candidate != worker]
            if alternatives:
                next_worker = min(alternatives)
            else:
                next_worker = worker

            metrics["retries"] += 1
            if next_worker != worker:
                metrics["reassignments"] += 1

            attempt += 1
            worker = next_worker

        histories[shard_id] = history

    grouped = defaultdict(list)
    for record in staged_records:
        grouped[record["key"]].append(record)

    committed = {}
    conflicts = []
    review_tasks = []
    auto_resolved = []

    for key in sorted(grouped):
        deduplicated = {}
        for record in grouped[key]:
            fingerprint = _canonical_value(record["value"])
            signature = (record["shard_id"], record["version"], fingerprint)
            if signature not in deduplicated:
                deduplicated[signature] = {
                    "value": record["value"],
                    "version": record["version"],
                    "source": record["shard_id"],
                    "_fingerprint": fingerprint,
                }

        candidates = list(deduplicated.values())
        candidates.sort(
            key=lambda item: (
                item["source"],
                item["version"],
                item["_fingerprint"],
            )
        )

        highest_version = max(item["version"] for item in candidates)
        top_candidates = [
            item for item in candidates if item["version"] == highest_version
        ]
        top_fingerprints = {item["_fingerprint"] for item in top_candidates}

        if len(top_fingerprints) > 1:
            public_candidates = [
                _public_candidate(item) for item in top_candidates
            ]
            conflicts.append(
                {
                    "key": key,
                    "candidates": public_candidates,
                }
            )
            review_tasks.append(
                {
                    "key": key,
                    "version": highest_version,
                    "reason": "same_version_different_values",
                    "candidates": public_candidates,
                }
            )
            for item in top_candidates:
                source = item["source"]
                if status_by_shard.get(source) == "committed":
                    status_by_shard[source] = "conflicted"
            continue

        top_candidates.sort(
            key=lambda item: (item["source"], item["_fingerprint"])
        )
        winner = top_candidates[0]
        committed_entry = {
            "value": winner["value"],
            "version": winner["version"],
            "source": winner["source"],
        }
        committed[key] = committed_entry

        versions = {item["version"] for item in candidates}
        if len(versions) > 1:
            discarded = [
                _public_candidate(item)
                for item in candidates
                if item["version"] < highest_version
            ]
            auto_resolved.append(
                {
                    "key": key,
                    "winner": committed_entry,
                    "discarded": discarded,
                }
            )

    shard_reports = []
    for shard in ordered_shards:
        shard_id = shard["shard_id"]
        history = histories[shard_id]
        shard_reports.append(
            {
                "shard_id": shard_id,
                "status": status_by_shard[shard_id],
                "attempts": len(history),
                "history": history,
            }
        )

    metrics["commits"] = len(committed)

    all_committed_shards = all(
        status == "committed" for status in status_by_shard.values()
    )
    all_dead_lettered = all(
        status == "dead_lettered" for status in status_by_shard.values()
    )

    if all_committed_shards and not conflicts:
        overall_status = "completed"
    elif not committed and all_dead_lettered:
        overall_status = "failed"
    else:
        overall_status = "partial"

    return {
        "job_id": plan["job_id"],
        "status": overall_status,
        "committed": committed,
        "shards": shard_reports,
        "conflicts": conflicts,
        "review_tasks": review_tasks,
        "auto_resolved": auto_resolved,
        "metrics": metrics,
    }


def write_report(report, path):
    payload = json.dumps(
        report,
        ensure_ascii=False,
        sort_keys=True,
        indent=2,
    ) + "\n"

    absolute_path = os.path.abspath(path)
    directory = os.path.dirname(absolute_path)
    if directory:
        os.makedirs(directory, exist_ok=True)

    file_descriptor, temporary_path = tempfile.mkstemp(
        prefix=".migrate-orchestrator-",
        suffix=".tmp",
        dir=directory,
    )
    try:
        with os.fdopen(file_descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
        os.replace(temporary_path, absolute_path)
    except Exception:
        try:
            os.unlink(temporary_path)
        except OSError:
            pass
        raise
