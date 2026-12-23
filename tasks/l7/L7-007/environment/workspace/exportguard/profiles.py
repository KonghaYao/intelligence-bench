"""Profile loading for exportguard."""

from __future__ import annotations

import json
from pathlib import Path


class ProfileError(ValueError):
    pass


def load_profile(profiles_dir: str, name: str) -> dict:
    base = Path(profiles_dir)
    candidate = base / f"{name}.json"
    if not candidate.is_file():
        alt = base / name
        if alt.is_file():
            candidate = alt
        else:
            raise ProfileError(f"profile not found: {name}")
    try:
        data = json.loads(candidate.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ProfileError(f"invalid profile JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ProfileError("profile root must be an object")
    if not isinstance(data.get("table"), str) or not data["table"].strip():
        raise ProfileError("profile.table must be a non-empty string")
    columns = data.get("columns")
    if not isinstance(columns, list) or not columns:
        raise ProfileError("profile.columns must be a non-empty list")
    for col in columns:
        if not isinstance(col, dict) or not isinstance(col.get("name"), str) or not col["name"].strip():
            raise ProfileError("profile columns need a non-empty name")
        if "source" in col and (not isinstance(col["source"], str) or not col["source"].strip()):
            raise ProfileError("profile column source must be a non-empty string")
    if not isinstance(data.get("primary_key"), str) or not data["primary_key"].strip():
        raise ProfileError("profile.primary_key must be a non-empty string")
    data.setdefault("redaction", {})
    return data


def list_profiles(profiles_dir: str) -> list[str]:
    base = Path(profiles_dir)
    if not base.is_dir():
        raise ProfileError(f"profiles directory not found: {profiles_dir}")
    names = []
    for path in sorted(base.iterdir()):
        if path.is_file() and path.suffix == ".json":
            names.append(path.stem)
    return names
