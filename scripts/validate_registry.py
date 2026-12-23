#!/usr/bin/env python3
"""Validate intelligence-bench registry quotas and capability coverage."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Expected active dataset quotas from RFC-0002.
EXPECTED_QUOTAS: dict[str, tuple[int, int, int]] = {
    "L1": (100, 90, 10),
    "L2": (100, 90, 10),
    "L3": (100, 90, 10),
    "L4": (100, 90, 10),
    "L5": (50, 45, 5),
    "L6": (30, 27, 3),
    "L7": (20, 18, 2),
    "L8": (1, 1, 0),
}

EXPECTED_CAPABILITY_COUNTS: dict[str, int] = {
    "L1": 3,
    "L2": 3,
    "L3": 2,
    "L4": 3,
    "L5": 5,
    "L6": 5,
    "L7": 5,
    "L8": 3,
    "L9": 3,
}

FORMAL_LEVELS = ("L5", "L6", "L7", "L8")
CANDIDATE_ONLY_LEVELS = ("L1", "L2", "L3", "L4")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(f"INVALID: {message}")


def main() -> int:
    registry_path = ROOT / "registry.json"
    require(registry_path.is_file(), "registry.json is missing")
    registry = json.loads(registry_path.read_text(encoding="utf-8"))

    require(
        registry.get("registry_version") == "v0.1.1-formal-l5-l8",
        "registry_version must be v0.1.1-formal-l5-l8",
    )
    require(registry.get("status") == "formal_l5_l8_ready", "status must be formal_l5_l8_ready")
    require(
        registry.get("candidate_index") == "candidates/manifest.json",
        "candidate_index must be candidates/manifest.json",
    )
    require(registry.get("highest_awardable_level") == "L8", "highest_awardable_level must be L8")
    require(registry.get("reserved_levels") == ["L9"], "reserved_levels must be ['L9']")

    rules = registry.get("rules", {})
    require(rules.get("single_attempt") is True, "single_attempt must be true")
    require(rules.get("retake_allowed") is False, "retake_allowed must be false")
    require(rules.get("pass_ratio") == 0.9, "pass_ratio must be 0.9")
    require(rules.get("strict_cumulative") is True, "strict_cumulative must be true")
    require(rules.get("pending_state") is False, "pending_state must be false")
    require(rules.get("question_score") == "binary_equal_weight", "question_score must be binary_equal_weight")

    capabilities = registry.get("capabilities", [])
    require(len(capabilities) == 32, f"expected 32 capability definitions, got {len(capabilities)}")
    cap_by_id: dict[str, dict] = {}
    level_caps: dict[str, list[str]] = {f"L{i}": [] for i in range(1, 10)}
    for cap in capabilities:
        cap_id = cap.get("id")
        level = cap.get("level")
        require(isinstance(cap_id, str) and cap_id not in cap_by_id, f"duplicate or invalid capability id {cap_id!r}")
        require(level in level_caps, f"capability {cap_id} has invalid level {level!r}")
        cap_by_id[cap_id] = cap
        level_caps[level].append(cap_id)

    for level, expected in EXPECTED_CAPABILITY_COUNTS.items():
        require(
            len(level_caps[level]) == expected,
            f"{level} capability count must be {expected}, got {len(level_caps[level])}",
        )
    require(sum(EXPECTED_CAPABILITY_COUNTS.values()) == 32, "capability quota table must sum to 32")

    datasets = registry.get("datasets", [])
    require(len(datasets) == 8, f"expected 8 active datasets, got {len(datasets)}")
    seen_levels: list[str] = []
    active_caps: list[str] = []
    required_caps: list[str] = []
    substitutable_caps: list[str] = []
    total_questions = 0

    for ds in datasets:
        level = ds.get("level")
        require(level in EXPECTED_QUOTAS, f"unexpected dataset level {level!r}")
        require(level not in seen_levels, f"duplicate dataset for {level}")
        seen_levels.append(level)

        count, pass_count, allowed_errors = EXPECTED_QUOTAS[level]
        require(ds.get("id") == f"intelligence-{level.lower()}", f"{level} dataset id mismatch")
        require(ds.get("count") == count, f"{level} count must be {count}")
        require(ds.get("pass_count") == pass_count, f"{level} pass_count must be {pass_count}")
        require(ds.get("allowed_errors") == allowed_errors, f"{level} allowed_errors must be {allowed_errors}")
        require((9 * count + 9) // 10 == pass_count, f"{level} pass_count is not ceil(90% of count)")
        expected_status = "formal_ready" if level in FORMAL_LEVELS else "candidates_ready"
        require(ds.get("status") == expected_status, f"{level} status must be {expected_status}")
        if level in FORMAL_LEVELS:
            require(
                ds.get("formal_manifest") == f"tasks/{level.lower()}/manifest.json",
                f"{level} formal_manifest must be tasks/{level.lower()}/manifest.json",
            )
            require(ds.get("formal_status") == "formal", f"{level} formal_status must be formal")
        else:
            require("formal_manifest" not in ds, f"{level} must not declare formal_manifest")
            require("formal_status" not in ds, f"{level} must not declare formal_status")

        ds_caps = ds.get("capabilities", [])
        require(ds_caps == level_caps[level], f"{level} capabilities must match registry definitions")
        active_caps.extend(ds_caps)

        required = ds.get("required_capabilities", [])
        groups = ds.get("substitutable_groups", [])
        if level == "L8":
            require(required == [], "L8 must have no mandatory capabilities")
            require(groups == [level_caps["L8"]], "L8 substitutable group must contain all L8 capabilities")
            substitutable_caps.extend(level_caps["L8"])
        else:
            require(required == level_caps[level], f"{level} required_capabilities must cover all {level} capabilities")
            require(groups == [], f"{level} must not have substitutable groups")
            required_caps.extend(required)
        total_questions += count

    require(seen_levels == [f"L{i}" for i in range(1, 9)], "datasets must be ordered L1..L8")
    require(total_questions == 501, f"total questions must be 501, got {total_questions}")
    require(len(required_caps) == 26, f"expected 26 mandatory capabilities (L1-L7), got {len(required_caps)}")
    require(len(substitutable_caps) == 3, f"expected 3 substitutable capabilities (L8), got {len(substitutable_caps)}")
    require(len(required_caps) + len(substitutable_caps) == 29, "active capability count must be 29")

    reserved = registry.get("reserved", [])
    require(len(reserved) == 1 and reserved[0].get("level") == "L9", "L9 must be listed as reserved")
    require(reserved[0].get("capabilities") == level_caps["L9"], "L9 reserved capabilities must match definitions")
    require(reserved[0].get("status") == "reserved_no_dataset", "L9 status must be reserved_no_dataset")

    all_covered = set(required_caps) | set(substitutable_caps) | set(level_caps["L9"])
    require(all_covered == set(cap_by_id), "not all capability definitions are assigned")
    require(len(active_caps) == 29, "active datasets must cover 29 capability slots")

    formal = registry.get("formal_tasks", {})
    require(formal.get("status") == "formal_packages_ready", "formal_tasks.status must be formal_packages_ready")
    require(formal.get("spec") == "tasks/README.md", "formal_tasks.spec must be tasks/README.md")
    require(formal.get("validator") == "scripts/validate_tasks.py", "formal_tasks.validator mismatch")
    require(formal.get("local_verifier") == "scripts/verify_formal_tasks.py", "formal_tasks.local_verifier mismatch")
    require(formal.get("levels") == list(FORMAL_LEVELS), "formal_tasks.levels must be L5..L8")
    manifests = formal.get("manifests", {})
    require(isinstance(manifests, dict), "formal_tasks.manifests must be an object")
    formal_total = 0
    for level in FORMAL_LEVELS:
        rel = f"tasks/{level.lower()}/manifest.json"
        require(manifests.get(level) == rel, f"formal_tasks.manifests.{level} must be {rel}")
        manifest_path = ROOT / rel
        require(manifest_path.is_file(), f"missing formal manifest {rel}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        require(manifest.get("level") == level, f"{rel}: level mismatch")
        require(manifest.get("status") == "formal", f"{rel}: status must be formal")
        tasks = manifest.get("tasks", [])
        require(isinstance(tasks, list), f"{rel}: tasks must be a list")
        expected_count = EXPECTED_QUOTAS[level][0]
        require(manifest.get("total") == expected_count, f"{rel}: total must be {expected_count}")
        require(len(tasks) == expected_count, f"{rel}: task count must be {expected_count}")
        ids = [t.get("id") for t in tasks]
        require(len(set(ids)) == len(ids), f"{rel}: duplicate task ids")
        for tid in ids:
            require(
                isinstance(tid, str) and tid.startswith(f"{level}-"),
                f"{rel}: invalid task id {tid!r}",
            )
            task_dir = ROOT / "tasks" / level.lower() / tid
            require(task_dir.is_dir(), f"missing formal task directory {task_dir.relative_to(ROOT)}")
        formal_total += expected_count
    require(formal.get("total") == formal_total == 101, "formal_tasks.total must be 101")

    for i in range(1, 10):
        task_dir = ROOT / "tasks" / f"l{i}"
        require(task_dir.is_dir(), f"missing task skeleton directory {task_dir.relative_to(ROOT)}")

    l9_dir = ROOT / "tasks/l9"
    require(
        not any(p.is_dir() for p in l9_dir.iterdir()),
        "tasks/l9 reserved level must not contain task directories",
    )
    require(not (ROOT / "candidates/l9.jsonl").exists(), "candidates/l9.jsonl must not exist")

    print(
        "OK: 8 datasets, 501 questions, 29 active capabilities, 32 capability definitions; "
        "formal tasks L5=50 L6=30 L7=20 L8=1 (101); highest awardable L8, L9 reserved"
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SystemExit(f"INVALID: {exc}")
