#!/usr/bin/env python3
"""Build tasks/l{5,6,7,8}/manifest.json from formal task.toml files."""

from __future__ import annotations

import json
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib  # type: ignore

ROOT = Path(__file__).resolve().parent.parent
LEVELS = ("L5", "L6", "L7", "L8")


def load_meta(path: Path) -> dict:
    with path.open("rb") as fh:
        return tomllib.load(fh).get("metadata") or {}


def main() -> int:
    for level in LEVELS:
        level_dir = ROOT / "tasks" / level.lower()
        if not level_dir.is_dir():
            print(f"skip {level}: missing directory")
            continue
        tasks = []
        for task_dir in sorted(p for p in level_dir.iterdir() if p.is_dir()):
            meta_path = task_dir / "task.toml"
            if not meta_path.is_file():
                continue
            meta = load_meta(meta_path)
            tasks.append(
                {
                    "id": meta.get("id", task_dir.name),
                    "capabilities": meta.get("capabilities", []),
                    "title": meta.get("title", ""),
                    "path": f"tasks/{level.lower()}/{task_dir.name}",
                    "status": meta.get("status", "formal"),
                }
            )
        manifest = {
            "schema_version": "1.0",
            "benchmark": "intelligence-bench",
            "level": level,
            "status": "formal",
            "total": len(tasks),
            "tasks": tasks,
        }
        out = level_dir / "manifest.json"
        out.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"{level}: wrote {len(tasks)} tasks to {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
