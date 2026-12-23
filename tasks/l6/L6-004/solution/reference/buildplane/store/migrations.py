from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional


CURRENT_SCHEMA = 2
SCHEMA_DIR = Path(__file__).resolve().parent.parent / "schema"


def _script(name: str) -> str:
    return (SCHEMA_DIR / name).read_text(encoding="utf-8")


def _table_names(db: Any) -> List[str]:
    rows = db.conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [row[0] for row in rows]


def _execute_script(db: Any, sql: str) -> None:
    script = "BEGIN IMMEDIATE;" + chr(10) + sql + chr(10) + "COMMIT;"
    try:
        db.conn.executescript(script)
    except Exception:
        try:
            db.conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


def get_version(db: Any) -> Optional[int]:
    if "schema_meta" not in _table_names(db):
        return None
    row = db.conn.execute("SELECT version FROM schema_meta WHERE id=1").fetchone()
    return int(row[0]) if row else None


def create_version(db: Any, version: int) -> int:
    existing = _table_names(db)
    if existing:
        raise RuntimeError("database is not empty: " + ", ".join(existing))
    if version not in (1, 2):
        raise ValueError("supported schema versions are 1 and 2")
    _execute_script(db, _script("v1.sql"))
    if version == 2:
        _execute_script(db, _script("v2.sql"))
    return version


def migrate_database(db: Any) -> Dict[str, Any]:
    version = get_version(db)
    if version is None:
        existing = _table_names(db)
        if existing:
            raise RuntimeError("database has tables but no schema_meta: " + ", ".join(existing))
        create_version(db, 1)
        version = 1
        applied = ["v1"]
    else:
        applied = []

    start_version = version
    if version == 1:
        _execute_script(db, _script("v2.sql"))
        version = 2
        applied.append("v2")
    elif version != 2:
        raise RuntimeError(f"unsupported schema version {version}")

    return {
        "from_version": start_version,
        "to_version": version,
        "applied": applied,
    }


def ensure_runtime_schema(db: Any) -> int:
    version = get_version(db)
    if version is None:
        existing = _table_names(db)
        if existing:
            raise RuntimeError("database has tables but no schema_meta: " + ", ".join(existing))
        create_version(db, 2)
        return 2
    if version < CURRENT_SCHEMA:
        migrate_database(db)
        version = get_version(db)
    if version != CURRENT_SCHEMA:
        raise RuntimeError(f"unsupported schema version {version}")
    return version
