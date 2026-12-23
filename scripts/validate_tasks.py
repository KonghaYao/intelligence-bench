#!/usr/bin/env python3
"""Validate formal Harbor task packages under tasks/l5 .. tasks/l8."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib  # type: ignore

ROOT = Path(__file__).resolve().parent.parent
CANDIDATE_FILES = {
    "L5": "candidates/l5.jsonl",
    "L6": "candidates/l6.jsonl",
    "L7": "candidates/l7.jsonl",
    "L8": "candidates/l8.jsonl",
}
OPTIONAL_SOLUTION_LEVELS = {"L8"}
FORBIDDEN_DIR_NAMES = {".git", "__pycache__", ".pytest_cache", ".mypy_cache"}
FORBIDDEN_SUBSTRINGS = ("/mnt/newdata", "/root/konghayao", "runs/l5-l9-trial")


def load_candidates(level: str) -> dict[str, dict]:
    path = ROOT / CANDIDATE_FILES[level]
    rows: dict[str, dict] = {}
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            row = json.loads(line)
            rows[row["id"]] = row
    return rows


def load_toml(path: Path) -> dict:
    with path.open("rb") as fh:
        return tomllib.load(fh)


def check_shell_file(path: Path, errors: list[str], label: str) -> None:
    if not path.is_file():
        errors.append(f"{label}: missing file")
        return
    if not path.stat().st_mode & 0o111:
        errors.append(f"{label}: not executable")
    text = path.read_text(encoding="utf-8", errors="replace")
    for bad in FORBIDDEN_SUBSTRINGS:
        if bad in text:
            errors.append(f"{label}: contains forbidden host path {bad!r}")


def validate_task(task_dir: Path, candidate: dict, level: str, errors: list[str]) -> None:
    prefix = task_dir.relative_to(ROOT).as_posix()
    required = [
        "instruction.md",
        "task.toml",
        "environment/Dockerfile",
        "tests/test.sh",
        "tests/check.py",
    ]
    for rel in required:
        if not (task_dir / rel).is_file():
            errors.append(f"{prefix}: missing {rel}")

    instruction = task_dir / "instruction.md"
    if instruction.is_file():
        if instruction.read_text(encoding="utf-8").strip() != candidate["prompt"].strip():
            errors.append(f"{prefix}: instruction.md differs from candidate prompt")

    task_toml = task_dir / "task.toml"
    meta: dict = {}
    if task_toml.is_file():
        try:
            cfg = load_toml(task_toml)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{prefix}: task.toml parse error: {exc}")
            cfg = {}
        if cfg.get("version") != "1.0":
            errors.append(f"{prefix}: task.toml version must be '1.0'")
        meta = cfg.get("metadata") or {}
        expected = {
            "id": candidate["id"],
            "level": candidate["level"],
            "capabilities": candidate["capabilities"],
            "task_form": candidate["task_form"],
            "answer_format": candidate["answer_format"],
            "domain": candidate["domain"],
            "title": candidate["title"],
        }
        for key, value in expected.items():
            if meta.get(key) != value:
                errors.append(
                    f"{prefix}: task.toml metadata.{key}={meta.get(key)!r}, expected {value!r}"
                )
        if meta.get("status") != "formal":
            errors.append(f"{prefix}: task.toml metadata.status must be 'formal'")
        for section, keys in {
            "verifier": ("timeout_sec",),
            "agent": ("timeout_sec",),
            "environment": ("build_timeout_sec", "cpus", "memory_mb", "storage_mb"),
        }.items():
            section_data = cfg.get(section) or {}
            for key in keys:
                if key not in section_data:
                    errors.append(f"{prefix}: task.toml missing [{section}].{key}")

    solution = task_dir / "solution/solve.sh"
    if meta.get("solution_available", True):
        check_shell_file(solution, errors, f"{prefix}/solution/solve.sh")
    else:
        if level not in OPTIONAL_SOLUTION_LEVELS:
            errors.append(f"{prefix}: solution_available=false only allowed for L8")
        if not (task_dir / "solution/README.md").is_file():
            errors.append(
                f"{prefix}: solution_available=false requires solution/README.md explaining the manual review protocol"
            )

    check_shell_file(task_dir / "tests/test.sh", errors, f"{prefix}/tests/test.sh")

    check_py = task_dir / "tests/check.py"
    if check_py.is_file():
        text = check_py.read_text(encoding="utf-8", errors="replace")
        for bad in FORBIDDEN_SUBSTRINGS:
            if bad in text:
                errors.append(f"{prefix}/tests/check.py: contains forbidden host path {bad!r}")
        if "pass" not in text:
            errors.append(f"{prefix}/tests/check.py: does not reference a pass result")
        if not re.search(r"__main__|sys\.exit|SystemExit", text):
            errors.append(f"{prefix}/tests/check.py: missing executable entrypoint")

    dockerfile = task_dir / "environment/Dockerfile"
    if dockerfile.is_file():
        text = dockerfile.read_text(encoding="utf-8", errors="replace")
        if not re.search(r"^\s*FROM\s+\S+", text, re.MULTILINE):
            errors.append(f"{prefix}/environment/Dockerfile: missing FROM")
        if not re.search(r"^\s*WORKDIR\s+\S+", text, re.MULTILINE):
            errors.append(f"{prefix}/environment/Dockerfile: missing WORKDIR")
        for bad in FORBIDDEN_SUBSTRINGS:
            if bad in text:
                errors.append(
                    f"{prefix}/environment/Dockerfile: contains forbidden host path {bad!r}"
                )
        env_ws = task_dir / "environment/workspace"
        if env_ws.is_dir() and any(p.is_file() for p in env_ws.rglob("*")):
            if "COPY " not in text and "ADD " not in text:
                errors.append(
                    f"{prefix}/environment/Dockerfile: environment/workspace exists but no COPY"
                )
        setup = task_dir / "environment/baseline_setup.sh"
        if setup.is_file():
            if "baseline_setup.sh" not in text:
                errors.append(
                    f"{prefix}/environment/Dockerfile: baseline_setup.sh exists but Dockerfile does not invoke it"
                )
        if meta.get("baseline_git"):
            if "git tag baseline" not in text:
                errors.append(
                    f"{prefix}/environment/Dockerfile: baseline_git=true but no 'git tag baseline'"
                )

    for path in task_dir.rglob("*"):
        if path.is_dir() and path.name in FORBIDDEN_DIR_NAMES:
            errors.append(f"{prefix}: contains forbidden directory {path.name}")


def validate(levels: list[str]) -> list[str]:
    errors: list[str] = []
    for level in levels:
        candidates = load_candidates(level)
        level_dir = ROOT / "tasks" / level.lower()
        if not level_dir.is_dir():
            errors.append(f"tasks/{level.lower()}: missing directory")
            continue
        task_dirs = {
            p.name: p
            for p in level_dir.iterdir()
            if p.is_dir() and not p.name.startswith(".")
        }
        for task_id in sorted(candidates):
            task_dir = task_dirs.pop(task_id, None)
            if task_dir is None:
                errors.append(
                    f"tasks/{level.lower()}/{task_id}: missing formal task package for candidate"
                )
                continue
            validate_task(task_dir, candidates[task_id], level, errors)
        for extra in sorted(task_dirs):
            errors.append(
                f"tasks/{level.lower()}/{extra}: directory does not correspond to a candidate"
            )
        manifest = level_dir / "manifest.json"
        if not manifest.is_file():
            errors.append(f"tasks/{level.lower()}/manifest.json: missing")
        else:
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
                listed = [item["id"] for item in data.get("tasks", [])]
                if sorted(listed) != sorted(candidates):
                    errors.append(
                        f"tasks/{level.lower()}/manifest.json: task list does not match candidates"
                    )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"tasks/{level.lower()}/manifest.json: invalid JSON: {exc}")

    l9_dir = ROOT / "tasks/l9"
    if l9_dir.is_dir():
        dirs = [p.name for p in l9_dir.iterdir() if p.is_dir()]
        if dirs:
            errors.append("tasks/l9: reserved level must not contain task directories")
    if (ROOT / "candidates/l9.jsonl").exists():
        errors.append("candidates/l9.jsonl: L9 must remain reserved without dataset")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--levels",
        default="L5,L6,L7,L8",
        help="comma-separated levels to validate (default: L5,L6,L7,L8)",
    )
    args = parser.parse_args()
    levels = [level.strip().upper() for level in args.levels.split(",") if level.strip()]
    unknown = [level for level in levels if level not in CANDIDATE_FILES]
    if unknown:
        print(f"unknown levels: {unknown}", file=sys.stderr)
        return 2
    errors = validate(levels)
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        print(f"FAILED: {len(errors)} error(s)", file=sys.stderr)
        return 1
    counts = ", ".join(
        f"{level}={len(load_candidates(level))}" for level in levels
    )
    print(f"OK: formal task packages valid: {counts}; L9 reserved")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
