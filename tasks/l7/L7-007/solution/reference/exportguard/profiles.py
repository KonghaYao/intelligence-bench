"""Profile loading with path safety validation for exportguard."""

from __future__ import annotations

import json
import re
from pathlib import Path

_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class ProfileError(ValueError):
    pass


def _resolve_profile_path(profiles_dir: str, name: str) -> Path:
    if not isinstance(name, str) or not _PROFILE_NAME_RE.match(name):
        raise ProfileError(f"invalid profile name: {name!r}")
    base = Path(profiles_dir).resolve()
    candidate = (base / f"{name}.json").resolve()
    try:
        candidate.relative_to(base)
    except ValueError as exc:
        raise ProfileError(f"profile path escapes profiles directory: {name!r}") from exc
    if candidate.is_file():
        return candidate
    alt = (base / name).resolve()
    try:
        alt.relative_to(base)
    except ValueError as exc:
        raise ProfileError(f"profile path escapes profiles directory: {name!r}") from exc
    if alt.is_file():
        return alt
    raise ProfileError(f"profile not found: {name}")


def load_profile(profiles_dir: str, name: str) -> dict:
    candidate = _resolve_profile_path(profiles_dir, name)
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
        if path.is_file() and path.suffix == ".json" and _PROFILE_NAME_RE.match(path.stem):
            names.append(path.stem)
    return names
