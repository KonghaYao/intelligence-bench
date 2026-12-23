from __future__ import annotations

from decimal import Decimal, ROUND_CEILING
import math


RESOLUTION_LEVEL = {"720p": 1, "1080p": 2, "4k": 3}


def _is_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, float) and not math.isfinite(value):
        return False
    return True


def _require_number(mapping, key, context, minimum=None):
    if key not in mapping:
        raise ValueError(f"missing {key} in {context}")
    value = mapping[key]
    if not _is_number(value):
        raise ValueError(f"{key} in {context} must be a finite number")
    if minimum is not None and value < minimum:
        raise ValueError(f"{key} in {context} must be >= {minimum}")
    return value


def _require_int(mapping, key, context, minimum=None):
    if key not in mapping:
        raise ValueError(f"missing {key} in {context}")
    value = mapping[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{key} in {context} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{key} in {context} must be >= {minimum}")
    return value


def _require_bool(mapping, key, context):
    if key not in mapping:
        raise ValueError(f"missing {key} in {context}")
    value = mapping[key]
    if not isinstance(value, bool):
        raise ValueError(f"{key} in {context} must be a boolean")
    return value


def _require_str(mapping, key, context):
    if key not in mapping:
        raise ValueError(f"missing {key} in {context}")
    value = mapping[key]
    if not isinstance(value, str) or not value:
        raise ValueError(f"{key} in {context} must be a non-empty string")
    return value


def _require_string_list(mapping, key, context):
    if key not in mapping:
        raise ValueError(f"missing {key} in {context}")
    value = mapping[key]
    if not isinstance(value, list):
        raise ValueError(f"{key} in {context} must be a list")
    for item in value:
        if not isinstance(item, str) or not item:
            raise ValueError(f"{key} in {context} must contain non-empty strings")
    return value


def _validate_inputs(nodes, storages, jobs):
    if not isinstance(nodes, list):
        raise ValueError("nodes must be a list")
    if not isinstance(storages, list):
        raise ValueError("storages must be a list")
    if not isinstance(jobs, list):
        raise ValueError("jobs must be a list")

    seen_node_ids = set()
    for index, node in enumerate(nodes):
        context = f"nodes[{index}]"
        if not isinstance(node, dict):
            raise ValueError(f"{context} must be an object")
        node_id = _require_str(node, "id", context)
        if node_id in seen_node_ids:
            raise ValueError(f"duplicate node id: {node_id}")
        seen_node_ids.add(node_id)
        _require_str(node, "region", context)
        _require_string_list(node, "supported_codecs", context)
        max_resolution = _require_str(node, "max_resolution", context)
        if max_resolution not in RESOLUTION_LEVEL:
            raise ValueError(f"invalid max_resolution in {context}: {max_resolution}")
        _require_number(node, "gpu_count", context, minimum=0)
        _require_number(node, "cpu_cores", context, minimum=0)
        _require_number(node, "bandwidth_mbps", context, minimum=0)
        _require_number(node, "speed_factor", context, minimum=0.1)
        _require_int(node, "max_concurrent_jobs", context, minimum=1)
        _require_number(node, "price_cents_per_min", context, minimum=0)
        _require_bool(node, "online", context)

    seen_storage_ids = set()
    for index, storage in enumerate(storages):
        context = f"storages[{index}]"
        if not isinstance(storage, dict):
            raise ValueError(f"{context} must be an object")
        storage_id = _require_str(storage, "id", context)
        if storage_id in seen_storage_ids:
            raise ValueError(f"duplicate storage id: {storage_id}")
        seen_storage_ids.add(storage_id)
        _require_str(storage, "region", context)
        capacity = _require_number(storage, "capacity_gb", context, minimum=0)
        used = _require_number(storage, "used_gb", context, minimum=0)
        if used > capacity:
            raise ValueError(f"used_gb exceeds capacity_gb in {context}")
        _require_number(storage, "price_cents_per_gb", context, minimum=0)
        _require_bool(storage, "online", context)

    seen_job_ids = set()
    for index, job in enumerate(jobs):
        context = f"jobs[{index}]"
        if not isinstance(job, dict):
            raise ValueError(f"{context} must be an object")
        job_id = _require_str(job, "id", context)
        if job_id in seen_job_ids:
            raise ValueError(f"duplicate job id: {job_id}")
        seen_job_ids.add(job_id)
        _require_str(job, "codec", context)
        resolution = _require_str(job, "resolution", context)
        if resolution not in RESOLUTION_LEVEL:
            raise ValueError(f"invalid resolution in {context}: {resolution}")
        _require_bool(job, "gpu_required", context)
        _require_number(job, "min_bandwidth_mbps", context, minimum=0)
        _require_number(job, "cpu_cores", context, minimum=0)
        _require_number(job, "source_size_gb", context, minimum=0)
        _require_number(job, "output_size_gb", context, minimum=0)
        _require_number(job, "estimated_minutes", context, minimum=0)
        _require_int(job, "arrival_minute", context, minimum=0)
        _require_int(job, "deadline_minute", context, minimum=0)
        _require_number(job, "max_cost_cents", context, minimum=0)
        _require_int(job, "priority", context, minimum=1)
        _require_string_list(job, "allowed_regions", context)


def _canonical_number(value):
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _runtime_minutes(job, node):
    estimated = Decimal(str(job["estimated_minutes"]))
    speed = Decimal(str(node["speed_factor"]))
    quotient = estimated / speed
    runtime = int(quotient.to_integral_value(rounding=ROUND_CEILING))
    return max(1, runtime)


def _peak_overlap_in_window(start, end, intervals):
    events = []
    for interval_start, interval_end in intervals:
        clipped_start = max(interval_start, start)
        clipped_end = min(interval_end, end)
        if clipped_start < clipped_end:
            events.append((clipped_start, 1))
            events.append((clipped_end, -1))
    if not events:
        return 0
    events.sort()
    current = 0
    peak = 0
    for _, delta in events:
        current += delta
        if current > peak:
            peak = current
    return peak


def _peak_concurrency(intervals):
    events = []
    for start, end in intervals:
        events.append((start, 1))
        events.append((end, -1))
    events.sort()
    current = 0
    peak = 0
    for _, delta in events:
        current += delta
        if current > peak:
            peak = current
    return peak


def _earliest_start(runtime, arrival, deadline, max_concurrent, intervals):
    latest_start = deadline - runtime
    if latest_start < arrival:
        return None

    candidates = {arrival}
    for interval_start, interval_end in intervals:
        possible_times = (interval_end, interval_start, interval_start - runtime)
        for candidate in possible_times:
            if arrival <= candidate <= latest_start:
                candidates.add(candidate)

    for start in sorted(candidates):
        peak = _peak_overlap_in_window(start, start + runtime, intervals)
        if peak < max_concurrent:
            return start
    return None


def _matches_node_spec(node, job):
    if not node["online"]:
        return False
    if job["codec"] not in node["supported_codecs"]:
        return False
    if RESOLUTION_LEVEL[node["max_resolution"]] < RESOLUTION_LEVEL[job["resolution"]]:
        return False
    if job["gpu_required"] and node["gpu_count"] < 1:
        return False
    if node["cpu_cores"] < job["cpu_cores"]:
        return False
    if node["bandwidth_mbps"] < job["min_bandwidth_mbps"]:
        return False
    return True


def plan_transcode(nodes, storages, jobs) -> dict:
    _validate_inputs(nodes, storages, jobs)

    online_storages_by_region = {}
    storage_used = {}
    for storage in storages:
        storage_used[storage["id"]] = storage["used_gb"]
        if storage["online"]:
            online_storages_by_region.setdefault(storage["region"], []).append(storage)

    node_intervals = {}
    assignments = []
    unassigned = []

    ordered_jobs = sorted(
        enumerate(jobs),
        key=lambda item: (item[1]["priority"], item[1]["arrival_minute"], item[0]),
    )

    for _, job in ordered_jobs:
        job_id = job["id"]
        spec_nodes = [node for node in nodes if _matches_node_spec(node, job)]
        if not spec_nodes:
            unassigned.append({"job_id": job_id, "reason": "no_matching_node"})
            continue

        allowed_regions = set(job["allowed_regions"])
        paired_nodes = []
        for node in spec_nodes:
            region = node["region"]
            if region not in allowed_regions:
                continue
            matching_storages = online_storages_by_region.get(region, [])
            if matching_storages:
                paired_nodes.append((node, matching_storages))

        if not paired_nodes:
            unassigned.append({"job_id": job_id, "reason": "no_matching_storage"})
            continue

        runtime_by_node = {}
        start_by_node = {}
        for node, _ in paired_nodes:
            node_id = node["id"]
            runtime = _runtime_minutes(job, node)
            runtime_by_node[node_id] = runtime
            earliest = _earliest_start(
                runtime,
                job["arrival_minute"],
                job["deadline_minute"],
                node["max_concurrent_jobs"],
                node_intervals.get(node_id, []),
            )
            if earliest is not None:
                start_by_node[node_id] = earliest

        if not start_by_node:
            unassigned.append({"job_id": job_id, "reason": "sla_infeasible"})
            continue

        candidates = []
        has_capacity_pair = False

        for node, matching_storages in paired_nodes:
            node_id = node["id"]
            if node_id not in start_by_node:
                continue
            runtime = runtime_by_node[node_id]
            start_minute = start_by_node[node_id]
            transcode_cents = _canonical_number(
                runtime * node["price_cents_per_min"]
            )

            for storage in matching_storages:
                storage_id = storage["id"]
                projected_usage = storage_used[storage_id] + job["output_size_gb"]
                if projected_usage > storage["capacity_gb"]:
                    continue

                has_capacity_pair = True
                storage_cents = _canonical_number(
                    job["output_size_gb"] * storage["price_cents_per_gb"]
                )
                total_cost_cents = _canonical_number(
                    transcode_cents + storage_cents
                )
                if total_cost_cents > job["max_cost_cents"]:
                    continue

                candidates.append(
                    {
                        "node": node,
                        "storage": storage,
                        "runtime": runtime,
                        "start": start_minute,
                        "transcode_cents": transcode_cents,
                        "storage_cents": storage_cents,
                        "total_cost_cents": total_cost_cents,
                    }
                )

        if not has_capacity_pair:
            unassigned.append(
                {"job_id": job_id, "reason": "storage_capacity_exhausted"}
            )
            continue

        if not candidates:
            unassigned.append({"job_id": job_id, "reason": "cost_exceeded"})
            continue

        best = min(
            candidates,
            key=lambda candidate: (
                candidate["total_cost_cents"],
                candidate["start"],
                candidate["node"]["id"],
                candidate["storage"]["id"],
            ),
        )

        node = best["node"]
        storage = best["storage"]
        node_id = node["id"]
        storage_id = storage["id"]
        start_minute = best["start"]
        runtime = best["runtime"]
        end_minute = start_minute + runtime

        assignments.append(
            {
                "job_id": job_id,
                "node_id": node_id,
                "storage_id": storage_id,
                "region": node["region"],
                "runtime_minutes": runtime,
                "start_minute": start_minute,
                "end_minute": end_minute,
                "cost_breakdown": {
                    "transcode_cents": best["transcode_cents"],
                    "storage_cents": best["storage_cents"],
                },
                "total_cost_cents": best["total_cost_cents"],
            }
        )

        node_intervals.setdefault(node_id, []).append((start_minute, end_minute))
        storage_used[storage_id] = storage_used[storage_id] + job["output_size_gb"]

    total_cost_cents = 0
    for assignment in assignments:
        total_cost_cents += assignment["total_cost_cents"]
    total_cost_cents = _canonical_number(total_cost_cents)

    peak_concurrency_by_node = {}
    for node_id, intervals in node_intervals.items():
        if intervals:
            peak_concurrency_by_node[node_id] = _peak_concurrency(intervals)

    return {
        "assignments": assignments,
        "unassigned": unassigned,
        "summary": {
            "total_cost_cents": total_cost_cents,
            "peak_concurrency_by_node": peak_concurrency_by_node,
        },
    }
