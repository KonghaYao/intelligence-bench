from __future__ import annotations

from typing import Optional

from ..domain.errors import PolicyError
from .file_store import FileStateStore
from .sqlite_store import SqliteStateStore


def _strip_uri_prefix(value: str) -> str:
    if value.startswith("///"):
        return value[2:]
    if value.startswith("//"):
        return value[2:]
    return value


def _infer_backend(path: str) -> str:
    lower = path.lower()
    if lower.endswith((".db", ".sqlite", ".sqlite3")):
        return "sqlite"
    return "file"


def create_store(
    spec: Optional[str] = None,
    backend: Optional[str] = None,
    path: Optional[str] = None,
):
    chosen_backend = backend
    spec_path = None
    if spec:
        raw = str(spec).strip()
        if raw in ("file", "sqlite", "sqlite3"):
            chosen_backend = raw
        elif raw.startswith("file:"):
            chosen_backend = "file"
            spec_path = _strip_uri_prefix(raw[len("file:"):])
        elif raw.startswith("sqlite3:"):
            chosen_backend = "sqlite"
            spec_path = _strip_uri_prefix(raw[len("sqlite3:"):])
        elif raw.startswith("sqlite:"):
            chosen_backend = "sqlite"
            spec_path = _strip_uri_prefix(raw[len("sqlite:"):])
        else:
            spec_path = raw

    final_path = path if path else spec_path
    if chosen_backend in ("sqlite", "sqlite3"):
        chosen_backend = "sqlite"
    elif chosen_backend == "file":
        chosen_backend = "file"
    elif chosen_backend is None:
        chosen_backend = _infer_backend(final_path) if final_path else "file"
    else:
        raise PolicyError("INVALID_STORAGE_BACKEND", f"unknown storage backend: {chosen_backend}")

    if not final_path:
        final_path = (
            ".policy-core-state.sqlite3"
            if chosen_backend == "sqlite"
            else ".policy-core-state.json"
        )

    if chosen_backend == "sqlite":
        return SqliteStateStore(str(final_path))
    return FileStateStore(str(final_path))
