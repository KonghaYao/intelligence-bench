#!/usr/bin/env python3
"""Re-attempt parsing of saved raw model outputs that previously failed JSON parsing."""
from __future__ import annotations

import json
from pathlib import Path

from common import HERE, extract_json_object, normalize_file_map, write_workspace

SOL_DIR = HERE / "solutions"
META_DIR = HERE / "solutions_meta"


def main() -> None:
    changed = 0
    checked = 0
    for model_dir in sorted(META_DIR.glob("*")):
        if not model_dir.is_dir():
            continue
        for meta_path in sorted(model_dir.glob("*.json")):
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            tid = meta.get("id") or meta_path.stem
            raw_path = SOL_DIR / model_dir.name / f"{tid}.raw.txt"
            if not raw_path.exists():
                continue
            if meta.get("status") == "ok":
                continue
            checked += 1
            obj, err = extract_json_object(raw_path.read_text(encoding="utf-8"))
            files = None
            if obj is not None:
                files, err = normalize_file_map(obj)
            if files is not None:
                ws = SOL_DIR / model_dir.name / tid
                write_workspace(files, ws)
                meta["previous_status"] = meta.get("status")
                meta["previous_error"] = meta.get("error")
                meta["status"] = "ok"
                meta.pop("error", None)
                meta["reparsed"] = True
                meta["files"] = len(files)
                meta["bytes"] = sum(len(v) for v in files.values())
                meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
                changed += 1
                print(f"reparsed {model_dir.name}/{tid} files={len(files)}")
    print(f"checked={checked} reparsed={changed}")


if __name__ == "__main__":
    main()
