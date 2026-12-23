#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

STAGE_SPECS = (
    ("scan", False),
    ("parse", True),
    ("merge", False),
    ("aggregate", True),
    ("verify", False),
)


def list_shards(input_dir: str) -> list[str] | None:
    path = Path(input_dir)
    try:
        if not path.is_dir():
            return None
        with os.scandir(path) as entries:
            names = sorted(
                entry.name
                for entry in entries
                if entry.is_file() and entry.name.endswith(".jsonl")
            )
    except OSError:
        return None
    return names


def _split_physical_lines(data: bytes) -> list[bytes]:
    if not data:
        return []
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    return lines


def _reject_constant(_value: str) -> None:
    raise ValueError("non-standard JSON constant")


def _validate_record(obj: Any) -> str | None:
    if not isinstance(obj, dict):
        return "record must be a JSON object"
    for field in ("id", "group", "value", "source"):
        if field not in obj:
            return f"missing field: {field}"

    id_value = obj["id"]
    if isinstance(id_value, bool) or not isinstance(id_value, int):
        return "invalid field type: id"

    group_value = obj["group"]
    if not isinstance(group_value, str):
        return "invalid field type: group"

    number_value = obj["value"]
    if isinstance(number_value, bool) or not isinstance(number_value, (int, float)):
        return "invalid field type: value"
    if isinstance(number_value, float) and not math.isfinite(number_value):
        return "invalid field type: value"

    source_value = obj["source"]
    if not isinstance(source_value, str):
        return "invalid field type: source"

    return None


def parse_file(input_path: Path, filename: str) -> dict[str, Any]:
    data = (input_path / filename).read_bytes()
    lines = _split_physical_lines(data)
    records: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for line_number, raw_line in enumerate(lines, start=1):
        try:
            text = raw_line.decode("utf-8")
        except UnicodeDecodeError:
            errors.append(
                {"file": filename, "line": line_number, "message": "invalid UTF-8"}
            )
            continue

        try:
            obj = json.loads(text, parse_constant=_reject_constant)
        except (json.JSONDecodeError, ValueError, RecursionError):
            errors.append(
                {"file": filename, "line": line_number, "message": "invalid JSON"}
            )
            continue

        validation_error = _validate_record(obj)
        if validation_error is not None:
            errors.append(
                {
                    "file": filename,
                    "line": line_number,
                    "message": validation_error,
                }
            )
            continue

        records.append(
            {
                "file": filename,
                "line": line_number,
                "id": obj["id"],
                "group": obj["group"],
                "value": obj["value"],
                "source": obj["source"],
            }
        )

    return {
        "file": filename,
        "total_lines": len(lines),
        "records": records,
        "errors": errors,
    }


def parse_all(
    input_path: Path, filenames: list[str], workers: int
) -> list[dict[str, Any]]:
    if not filenames:
        return []
    max_workers = min(workers, len(filenames))
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [
            executor.submit(parse_file, input_path, filename)
            for filename in filenames
        ]
        return [future.result() for future in futures]


def merge_records(
    records: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    ordered = sorted(records, key=lambda rec: (rec["file"], rec["line"]))
    by_id: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for record in ordered:
        by_id[record["id"]].append(record)

    merged: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []

    for record_id in sorted(by_id):
        candidates = by_id[record_id]
        payloads = {
            (candidate["group"], candidate["value"]) for candidate in candidates
        }
        if len(payloads) == 1:
            merged.append(candidates[0])
        else:
            sources = sorted({candidate["source"] for candidate in candidates})
            conflicts.append({"id": record_id, "sources": sources})

    return merged, conflicts


def aggregate_groups(
    records: list[dict[str, Any]], workers: int
) -> dict[str, dict[str, Any]]:
    by_group: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        by_group[record["group"]].append(record)

    group_names = sorted(by_group)
    if not group_names:
        return {}

    def aggregate_one(group_name: str) -> tuple[str, dict[str, Any]]:
        group_records = sorted(
            by_group[group_name], key=lambda rec: rec["id"]
        )
        total = 0.0
        for record in group_records:
            total += float(record["value"])
        values = [record["value"] for record in group_records]
        return group_name, {
            "count": len(group_records),
            "sum": total,
            "min": min(values),
            "max": max(values),
        }

    max_workers = min(workers, len(group_names))
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [
            executor.submit(aggregate_one, group_name)
            for group_name in group_names
        ]
        computed = [future.result() for future in futures]

    return {name: stats for name, stats in sorted(computed)}


def verify_invariants(
    total_lines: int,
    errors: list[dict[str, Any]],
    raw_records: list[dict[str, Any]],
    merged_records: list[dict[str, Any]],
    conflicts: list[dict[str, Any]],
    groups: dict[str, dict[str, Any]],
) -> bool:
    if len(raw_records) + len(errors) != total_lines:
        return False

    merged_ids = [record["id"] for record in merged_records]
    if merged_ids != sorted(merged_ids):
        return False
    if len(set(merged_ids)) != len(merged_ids):
        return False

    counts = Counter(record["group"] for record in merged_records)
    if set(groups.keys()) != set(counts.keys()):
        return False
    for group_name, count in counts.items():
        stats = groups.get(group_name)
        if not isinstance(stats, dict) or stats.get("count") != count:
            return False

    if sum(stats.get("count", -1) for stats in groups.values()) != len(
        merged_records
    ):
        return False

    by_id: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for record in raw_records:
        by_id[record["id"]].append(record)

    expected_merged_ids: list[int] = []
    expected_conflicts: list[dict[str, Any]] = []
    for record_id in sorted(by_id):
        candidates = by_id[record_id]
        payloads = {
            (candidate["group"], candidate["value"]) for candidate in candidates
        }
        if len(payloads) > 1:
            expected_conflicts.append(
                {
                    "id": record_id,
                    "sources": sorted(
                        {candidate["source"] for candidate in candidates}
                    ),
                }
            )
        else:
            expected_merged_ids.append(record_id)

    if merged_ids != expected_merged_ids:
        return False
    if conflicts != expected_conflicts:
        return False

    return True


def _json_text(obj: Any) -> str:
    return json.dumps(
        obj,
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
    )


def build_plan(filenames: list[str]) -> dict[str, Any]:
    tasks_by_stage = {
        "scan": list(filenames),
        "parse": list(filenames),
        "merge": ["merge"],
        "aggregate": ["aggregate"],
        "verify": ["verify"],
    }
    stages = [
        {
            "name": stage_name,
            "parallel": is_parallel,
            "tasks": sorted(tasks_by_stage[stage_name]),
        }
        for stage_name, is_parallel in STAGE_SPECS
    ]
    return {"stages": stages}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mergeflow.py")
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan_parser = subparsers.add_parser("plan")
    plan_parser.add_argument("--input", required=True)

    run_parser = subparsers.add_parser("run")
    run_parser.add_argument("--input", required=True)
    run_parser.add_argument("--out", required=True)
    run_parser.add_argument("--workers", type=int, default=4)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    filenames = list_shards(args.input)
    if filenames is None:
        return 2

    if args.command == "plan":
        sys.stdout.write(_json_text(build_plan(filenames)) + "\n")
        return 0

    if args.command != "run":
        return 2

    if args.workers < 1:
        return 2

    input_path = Path(args.input)
    try:
        parse_results = parse_all(input_path, filenames, args.workers)
    except OSError:
        return 2

    total_lines = 0
    raw_records: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for result in parse_results:
        total_lines += result["total_lines"]
        raw_records.extend(result["records"])
        errors.extend(result["errors"])

    raw_records.sort(key=lambda rec: (rec["file"], rec["line"]))
    errors.sort(key=lambda err: (err["file"], err["line"], err["message"]))

    merged_records, conflicts = merge_records(raw_records)
    conflicts.sort(key=lambda conflict: conflict["id"])

    try:
        groups = aggregate_groups(merged_records, args.workers)
    except (OSError, OverflowError, ValueError):
        return 2

    invariants_ok = verify_invariants(
        total_lines=total_lines,
        errors=errors,
        raw_records=raw_records,
        merged_records=merged_records,
        conflicts=conflicts,
        groups=groups,
    )

    parse_status = "failed" if errors else "passed"
    merge_status = "failed" if conflicts else "passed"
    verify_status = "passed" if invariants_ok else "failed"

    stage_statuses = {
        "scan": "passed",
        "parse": parse_status,
        "merge": merge_status,
        "aggregate": "passed",
        "verify": verify_status,
    }
    stages = [
        {
            "name": stage_name,
            "parallel": is_parallel,
            "status": stage_statuses[stage_name],
        }
        for stage_name, is_parallel in STAGE_SPECS
    ]

    ok = (not errors) and (not conflicts) and invariants_ok
    result = {
        "ok": ok,
        "total_lines": total_lines,
        "valid_records": len(merged_records),
        "groups": groups,
        "errors": errors,
        "conflicts": conflicts,
        "stages": stages,
    }

    try:
        with open(args.out, "w", encoding="utf-8", newline="\n") as output_file:
            output_file.write(_json_text(result) + "\n")
    except OSError:
        return 2

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
