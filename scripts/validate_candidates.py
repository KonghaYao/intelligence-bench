#!/usr/bin/env python3
"""Validate the intelligence-bench candidate question index and manifest."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

LEVEL_ORDER = [f"L{i}" for i in range(1, 9)]
EXPECTED_TOTAL = 501

TASK_FORMS = {
    "L1": "信息理解",
    "L2": "规则执行",
    "L3": "编程实现",
    "L4": "算法编程",
    "L5": "编程项目",
    "L6": "长期编程项目",
    "L7": "自主运行的软件项目",
    "L8": "原创研究",
}

ANSWER_FORMATS = {
    "L1": {"exact", "choice", "integer", "boolean", "json", "sequence"},
    "L2": {"exact", "choice", "integer", "boolean", "json", "sequence"},
    "L3": {"code"},
    "L4": {"code"},
    "L5": {"project"},
    "L6": {"project"},
    "L7": {"project"},
    "L8": {"research"},
}

LEVEL_CAPABILITIES = {
    "L1": ["L1.1", "L1.2", "L1.3"],
    "L2": ["L2.1", "L2.2", "L2.3"],
    "L3": ["L3.1", "L3.2"],
    "L4": ["L4.1", "L4.2", "L4.3"],
    "L5": ["L5.1", "L5.2", "L5.3", "L5.4", "L5.5"],
    "L6": ["L6.1", "L6.2", "L6.3", "L6.4", "L6.5"],
    "L7": ["L7.1", "L7.2", "L7.3", "L7.4", "L7.5"],
    "L8": ["L8.1", "L8.2", "L8.3"],
}

LEVEL_COUNTS = {
    "L1": 100,
    "L2": 100,
    "L3": 100,
    "L4": 100,
    "L5": 50,
    "L6": 30,
    "L7": 20,
    "L8": 1,
}

EXPECTED_CAPABILITY_COUNTS = {
    "L1": {"L1.1": 34, "L1.2": 33, "L1.3": 33},
    "L2": {"L2.1": 34, "L2.2": 33, "L2.3": 33},
    "L3": {"L3.1": 50, "L3.2": 50},
    "L4": {"L4.1": 34, "L4.2": 33, "L4.3": 33},
    "L5": {"L5.1": 10, "L5.2": 10, "L5.3": 10, "L5.4": 10, "L5.5": 10},
    "L6": {"L6.1": 6, "L6.2": 6, "L6.3": 6, "L6.4": 6, "L6.5": 6},
    "L7": {"L7.1": 4, "L7.2": 4, "L7.3": 4, "L7.4": 4, "L7.5": 4},
    "L8": {"L8.1": 1, "L8.2": 1, "L8.3": 1},
}

REQUIRED_FIELDS = (
    "id",
    "level",
    "capabilities",
    "task_form",
    "domain",
    "title",
    "prompt",
    "answer_format",
    "answer",
    "acceptance",
    "scoring",
    "source",
    "status",
)

ID_PATTERN = re.compile(r"^(L[1-8])-(\d{3})$")


class ValidationError(Exception):
    """Raised when a candidate artifact violates the specification."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValidationError(message)


def is_nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", "", text).casefold()


def validate_answer(level: str, answer_format: str, answer: object, where: str) -> None:
    if level in ("L1", "L2"):
        require(
            answer_format in ANSWER_FORMATS[level],
            f"{where}: answer_format {answer_format!r} is not allowed for {level}",
        )
        require(answer is not None, f"{where}: answer must not be null")
        if isinstance(answer, str):
            require(answer.strip() != "", f"{where}: answer must not be empty")
        elif isinstance(answer, bool):
            pass
        elif isinstance(answer, (int, float)):
            pass
        elif isinstance(answer, list):
            require(len(answer) > 0, f"{where}: answer list must not be empty")
        elif isinstance(answer, dict):
            require(len(answer) > 0, f"{where}: answer object must not be empty")
        else:
            raise ValidationError(f"{where}: unsupported answer type {type(answer).__name__}")
    else:
        require(isinstance(answer, str), f"{where}: answer must be a string")
        require(answer.strip() != "", f"{where}: answer must not be empty")


def validate_registry(registry_path: Path) -> None:
    require(registry_path.is_file(), "registry.json is missing")
    try:
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValidationError(f"registry.json is not valid JSON: {exc}") from exc
    require(isinstance(registry, dict), "registry.json must contain an object")

    capabilities = registry.get("capabilities", [])
    require(isinstance(capabilities, list), "registry.json capabilities must be a list")
    cap_levels: dict[str, str] = {}
    for cap in capabilities:
        require(isinstance(cap, dict), "registry.json capability entries must be objects")
        cap_id = cap.get("id")
        cap_level = cap.get("level")
        require(is_nonempty_str(cap_id), "registry.json capability id must be a non-empty string")
        require(cap_id not in cap_levels, f"registry.json duplicate capability id {cap_id}")
        require(isinstance(cap_level, str), f"registry.json capability {cap_id} has invalid level")
        cap_levels[cap_id] = cap_level

    datasets = registry.get("datasets", [])
    require(isinstance(datasets, list) and len(datasets) == 8, "registry.json must define 8 active datasets")
    ds_by_level = {ds.get("level"): ds for ds in datasets if isinstance(ds, dict)}
    require(set(ds_by_level) == set(LEVEL_ORDER), "registry.json datasets must cover L1..L8 exactly")

    for level in LEVEL_ORDER:
        ds = ds_by_level[level]
        require(ds.get("count") == LEVEL_COUNTS[level], f"registry.json {level} count mismatch")
        require(ds.get("task_form") == TASK_FORMS[level], f"registry.json {level} task_form mismatch")
        require(
            ds.get("capabilities") == LEVEL_CAPABILITIES[level],
            f"registry.json {level} capabilities mismatch",
        )
        for cap_id in LEVEL_CAPABILITIES[level]:
            require(
                cap_levels.get(cap_id) == level,
                f"registry.json capability definition missing or at wrong level: {cap_id}",
            )

    active_caps = {
        cap_id
        for level in LEVEL_ORDER
        for cap_id in LEVEL_CAPABILITIES[level]
    }
    require(len(active_caps) == 29, "expected 29 active capabilities")


def validate_level_file(level: str, candidates_dir: Path) -> tuple[dict, Counter, Counter]:
    level_no = level[1:]
    path = candidates_dir / f"l{level_no}.jsonl"
    rel = path.relative_to(ROOT).as_posix()
    require(path.is_file(), f"missing candidate file {rel}")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValidationError(f"cannot read {rel}: {exc}") from exc

    records: list[dict] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        where = f"{rel}:{lineno}"
        require(line.strip() != "", f"{where}: blank line in JSONL")
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValidationError(f"{where}: invalid JSON: {exc}") from exc
        require(isinstance(obj, dict) and bool(obj), f"{where}: record must be a non-empty object")
        records.append(obj)

    expected_count = LEVEL_COUNTS[level]
    require(
        len(records) == expected_count,
        f"{level}: expected {expected_count} records, got {len(records)}",
    )

    seen_ids: set[str] = set()
    previous_num = 0
    cap_counter: Counter = Counter()
    source_counter: Counter = Counter()

    for index, obj in enumerate(records):
        where = f"{rel}:{index + 1}"
        oid = obj.get("id")
        where = f"{rel}:{index + 1} ({oid})"

        for field in REQUIRED_FIELDS:
            require(field in obj, f"{where}: missing required field {field}")

        require(is_nonempty_str(oid), f"{where}: id must be a non-empty string")
        match = ID_PATTERN.fullmatch(oid)
        require(match is not None, f"{where}: malformed id {oid!r}")
        require(match.group(1) == level, f"{where}: id {oid} does not belong to {level}")
        require(oid not in seen_ids, f"{where}: duplicate id {oid}")
        seen_ids.add(oid)
        num = int(match.group(2))
        require(1 <= num <= expected_count, f"{where}: id {oid} out of range for {level}")
        require(num > previous_num, f"{where}: ids in {rel} must be sorted by numeric id")
        previous_num = num

        require(obj.get("level") == level, f"{where}: level must be {level}")

        capabilities = obj.get("capabilities")
        require(isinstance(capabilities, list), f"{where}: capabilities must be a list")
        require(
            all(is_nonempty_str(cap) for cap in capabilities),
            f"{where}: capabilities entries must be non-empty strings",
        )
        if level == "L8":
            require(
                capabilities == ["L8.1", "L8.2", "L8.3"],
                f"{where}: L8 capabilities must be ['L8.1', 'L8.2', 'L8.3']",
            )
        else:
            require(len(capabilities) == 1, f"{where}: capabilities must contain exactly one entry")
            require(
                capabilities[0] in LEVEL_CAPABILITIES[level],
                f"{where}: capability {capabilities[0]!r} is not valid for {level}",
            )
        for cap in capabilities:
            cap_counter[cap] += 1

        require(
            obj.get("task_form") == TASK_FORMS[level],
            f"{where}: task_form must be {TASK_FORMS[level]!r}",
        )
        require(is_nonempty_str(obj.get("domain")), f"{where}: domain must be a non-empty string")
        require(is_nonempty_str(obj.get("title")), f"{where}: title must be a non-empty string")
        require(is_nonempty_str(obj.get("prompt")), f"{where}: prompt must be a non-empty string")

        answer_format = obj.get("answer_format")
        require(is_nonempty_str(answer_format), f"{where}: answer_format must be a non-empty string")
        require(
            answer_format in ANSWER_FORMATS[level],
            f"{where}: answer_format {answer_format!r} is not allowed for {level}",
        )
        validate_answer(level, answer_format, obj.get("answer"), where)

        require(is_nonempty_str(obj.get("acceptance")), f"{where}: acceptance must be a non-empty string")
        require(is_nonempty_str(obj.get("scoring")), f"{where}: scoring must be a non-empty string")

        source = obj.get("source")
        require(isinstance(source, dict) and bool(source), f"{where}: source must be a non-empty object")
        source_type = source.get("type")
        require(source_type in ("original", "upstream"), f"{where}: invalid source.type {source_type!r}")
        if source_type == "upstream":
            for key in ("name", "url", "item_id", "license"):
                require(is_nonempty_str(source.get(key)), f"{where}: upstream source missing {key}")
            url = source["url"]
            require(
                url.startswith("http://") or url.startswith("https://"),
                f"{where}: upstream source url must start with http(s)://",
            )
        elif "basis" in source:
            require(is_nonempty_str(source["basis"]), f"{where}: source.basis must be a non-empty string")
        source_counter[source_type] += 1

        require(obj.get("status") == "candidate", f"{where}: status must be candidate")

    expected_caps = EXPECTED_CAPABILITY_COUNTS[level]
    require(
        dict(cap_counter) == expected_caps,
        f"{level}: capability distribution mismatch: expected {expected_caps}, got {dict(cap_counter)}",
    )
    return {obj["id"]: obj for obj in records}, cap_counter, source_counter


def validate_manifest(
    candidates_dir: Path,
    level_cap_counts: dict[str, dict[str, int]],
    source_counts: Counter,
    file_hashes: dict[str, str],
) -> None:
    manifest_path = candidates_dir / "manifest.json"
    rel = manifest_path.relative_to(ROOT).as_posix()
    require(manifest_path.is_file(), f"missing {rel}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValidationError(f"{rel} is not valid JSON: {exc}") from exc
    require(isinstance(manifest, dict) and bool(manifest), f"{rel} must contain a non-empty object")

    require(manifest.get("schema_version") == "1.0", f"{rel}: schema_version must be 1.0")
    require(manifest.get("benchmark") == "intelligence-bench", f"{rel}: benchmark mismatch")
    require(
        manifest.get("candidate_index_version") == "v0.1.0",
        f"{rel}: candidate_index_version must be v0.1.0",
    )
    require(manifest.get("status") == "candidate", f"{rel}: status must be candidate")
    require(manifest.get("total") == EXPECTED_TOTAL, f"{rel}: total must be {EXPECTED_TOTAL}")
    require(manifest.get("generated_on") == "2026-12-22", f"{rel}: generated_on must be 2026-12-22")
    require(is_nonempty_str(manifest.get("notes")), f"{rel}: notes must be a non-empty string")

    levels = manifest.get("levels")
    require(isinstance(levels, dict) and bool(levels), f"{rel}: levels must be a non-empty object")
    require(set(levels) == set(LEVEL_ORDER), f"{rel}: levels must cover L1..L8 exactly")

    for level in LEVEL_ORDER:
        entry = levels[level]
        require(isinstance(entry, dict), f"{rel}: levels.{level} must be an object")
        expected_file = f"candidates/l{level[1:]}.jsonl"
        require(entry.get("count") == LEVEL_COUNTS[level], f"{rel}: levels.{level}.count mismatch")
        require(entry.get("file") == expected_file, f"{rel}: levels.{level}.file must be {expected_file}")
        require(
            entry.get("sha256") == file_hashes[expected_file],
            f"{rel}: levels.{level}.sha256 does not match {expected_file}",
        )
        require(
            entry.get("capability_counts") == level_cap_counts[level],
            f"{rel}: levels.{level}.capability_counts mismatch",
        )

    manifest_source_counts = manifest.get("source_counts")
    expected_sources = {"original": source_counts["original"], "upstream": source_counts["upstream"]}
    require(
        manifest_source_counts == expected_sources,
        f"{rel}: source_counts must be {expected_sources}",
    )

    files_sha256 = manifest.get("files_sha256")
    require(isinstance(files_sha256, dict), f"{rel}: files_sha256 must be an object")
    expected_files = {f"candidates/l{level[1:]}.jsonl" for level in LEVEL_ORDER}
    require(set(files_sha256) == expected_files, f"{rel}: files_sha256 must cover the 8 level files exactly")
    for file_name in sorted(expected_files):
        require(
            files_sha256[file_name] == file_hashes[file_name],
            f"{rel}: files_sha256 for {file_name} is incorrect",
        )


def validate_all() -> int:
    candidates_dir = ROOT / "candidates"
    require(candidates_dir.is_dir(), "candidates directory is missing")
    validate_registry(ROOT / "registry.json")

    all_ids: set[str] = set()
    title_groups: dict[str, list[str]] = defaultdict(list)
    prompt_groups: dict[str, list[str]] = defaultdict(list)
    level_cap_counts: dict[str, dict[str, int]] = {}
    source_counts: Counter = Counter()
    file_hashes: dict[str, str] = {}

    for level in LEVEL_ORDER:
        records_by_id, cap_counter, level_sources = validate_level_file(level, candidates_dir)
        for oid, obj in records_by_id.items():
            require(oid not in all_ids, f"duplicate id across levels: {oid}")
            all_ids.add(oid)
            title_groups[normalize_text(obj["title"])].append(oid)
            prompt_groups[normalize_text(obj["prompt"])].append(oid)
        level_cap_counts[level] = dict(cap_counter)
        source_counts.update(level_sources)
        file_name = f"candidates/l{level[1:]}.jsonl"
        file_hashes[file_name] = file_sha256(ROOT / file_name)

    require(len(all_ids) == EXPECTED_TOTAL, f"expected {EXPECTED_TOTAL} total candidates, got {len(all_ids)}")
    require(sum(LEVEL_COUNTS.values()) == EXPECTED_TOTAL, "level count table must sum to 501")

    duplicate_titles = {key: ids for key, ids in title_groups.items() if len(ids) > 1}
    require(not duplicate_titles, f"duplicate normalized titles: {list(duplicate_titles.values())[:5]}")
    duplicate_prompts = {key: ids for key, ids in prompt_groups.items() if len(ids) > 1}
    require(not duplicate_prompts, f"duplicate normalized prompts: {list(duplicate_prompts.values())[:5]}")

    covered = set()
    for counts in level_cap_counts.values():
        covered.update(counts)
    require(len(covered) == 29, f"expected capability coverage 29, got {len(covered)}")

    validate_manifest(candidates_dir, level_cap_counts, source_counts, file_hashes)

    counts_text = ", ".join(f"{level}={LEVEL_COUNTS[level]}" for level in LEVEL_ORDER)
    print(
        f"OK: {EXPECTED_TOTAL} candidates, {counts_text}, "
        f"capability coverage={len(covered)}, "
        f"source counts=original={source_counts['original']} upstream={source_counts['upstream']}"
    )
    return 0


def main() -> int:
    try:
        return validate_all()
    except ValidationError as exc:
        print(f"INVALID: {exc}")
        return 1
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"INVALID: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
