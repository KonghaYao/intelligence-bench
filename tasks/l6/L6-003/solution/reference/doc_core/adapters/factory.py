from pathlib import Path

from doc_core.adapters.json_store import JsonStorage
from doc_core.adapters.sqlite_store import SQLiteStorage


def make_storage(backend, data_dir):
    root = Path(data_dir)
    root.mkdir(parents=True, exist_ok=True)
    name = str(backend or "json").lower()
    if name == "json":
        return JsonStorage(root)
    if name == "sqlite":
        return SQLiteStorage(root / "doc_core.sqlite3")
    raise ValueError("unsupported storage backend: %s" % backend)
