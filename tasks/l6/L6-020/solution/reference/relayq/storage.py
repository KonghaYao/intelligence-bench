import contextlib
import json
import sqlite3
import time
from pathlib import Path
from urllib.parse import quote

SCHEMA_VERSION = 2
DEFAULT_MAX_ATTEMPTS = 5


def now_ms():
    return int(time.time() * 1000)


def json_dumps(obj):
    return json.dumps(
        obj,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def connect_raw(path, readonly=False):
    p = Path(path)
    if readonly:
        if not p.exists():
            raise FileNotFoundError(str(p))
        uri = "file:" + quote(str(p.resolve()), safe="/") + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=30, isolation_level=None)
    else:
        p.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(p), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    if not readonly:
        conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextlib.contextmanager
def transaction(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    else:
        conn.execute("COMMIT")


def _table_names(conn):
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()
    return {row[0] for row in rows}


def _columns(conn, table):
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return []
    return [row[1] for row in rows]


JOB_ADDITIONS = [
    ("handler", "handler TEXT NOT NULL DEFAULT ''"),
    ("args_json", "args_json TEXT NOT NULL DEFAULT '{}'"),
    ("status", "status TEXT NOT NULL DEFAULT 'ready'"),
    ("attempts", "attempts INTEGER NOT NULL DEFAULT 0"),
    ("max_attempts", "max_attempts INTEGER NOT NULL DEFAULT 5"),
    ("next_run_at_ms", "next_run_at_ms INTEGER NOT NULL DEFAULT 0"),
    ("lease_expires_at_ms", "lease_expires_at_ms INTEGER"),
    ("lease_owner", "lease_owner TEXT"),
    ("last_error", "last_error TEXT"),
    ("created_at_ms", "created_at_ms INTEGER NOT NULL DEFAULT 0"),
    ("updated_at_ms", "updated_at_ms INTEGER NOT NULL DEFAULT 0"),
    ("finished_at_ms", "finished_at_ms INTEGER"),
]

EFFECT_ADDITIONS = [
    ("job_id", "job_id INTEGER NOT NULL DEFAULT 0"),
    ("target", "target TEXT NOT NULL DEFAULT ''"),
    ("payload_json", "payload_json TEXT NOT NULL DEFAULT '{}'"),
    ("materialized", "materialized INTEGER NOT NULL DEFAULT 0"),
    ("created_at_ms", "created_at_ms INTEGER NOT NULL DEFAULT 0"),
    ("materialized_at_ms", "materialized_at_ms INTEGER"),
    ("sink_dir", "sink_dir TEXT"),
]


def _ensure_schema_objects(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )

    job_cols = _columns(conn, "jobs")
    if not job_cols:
        conn.execute(
            """
            CREATE TABLE jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                handler TEXT NOT NULL,
                args_json TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'ready',
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 5,
                next_run_at_ms INTEGER NOT NULL DEFAULT 0,
                lease_expires_at_ms INTEGER,
                lease_owner TEXT,
                last_error TEXT,
                created_at_ms INTEGER NOT NULL DEFAULT 0,
                updated_at_ms INTEGER NOT NULL DEFAULT 0,
                finished_at_ms INTEGER
            )
            """
        )
    else:
        existing = set(job_cols)
        for name, ddl in JOB_ADDITIONS:
            if name not in existing:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {ddl}")

    effect_cols = _columns(conn, "effects")
    if not effect_cols:
        conn.execute(
            """
            CREATE TABLE effects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL,
                target TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                materialized INTEGER NOT NULL DEFAULT 0,
                created_at_ms INTEGER NOT NULL DEFAULT 0,
                materialized_at_ms INTEGER,
                sink_dir TEXT,
                UNIQUE(job_id, target)
            )
            """
        )
    else:
        existing_effect = set(effect_cols)
        for name, ddl in EFFECT_ADDITIONS:
            if name not in existing_effect:
                conn.execute(f"ALTER TABLE effects ADD COLUMN {ddl}")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_ms INTEGER NOT NULL,
            event TEXT NOT NULL,
            job_id INTEGER,
            detail_json TEXT NOT NULL DEFAULT '{}'
        )
        """
    )

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_due ON jobs(status, next_run_at_ms)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_lease ON jobs(status, lease_expires_at_ms)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_effects_job ON effects(job_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_audit_job ON audit_log(job_id)"
    )


def migrate_database(path):
    conn = connect_raw(path, readonly=False)
    before = 0
    try:
        before = get_schema_version(conn)
        conn.execute("BEGIN IMMEDIATE")
        _ensure_schema_objects(conn)
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        conn.execute("COMMIT")
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        return before, SCHEMA_VERSION
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def get_schema_version(conn):
    try:
        row = conn.execute("PRAGMA user_version").fetchone()
        value = int(row[0])
        if value:
            return value
    except (sqlite3.Error, TypeError, ValueError):
        pass
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
        if row is not None:
            return int(row[0])
    except (sqlite3.Error, TypeError, ValueError):
        pass
    return 0


def get_meta(conn, key, default=None):
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key=?", (key,)
        ).fetchone()
    except sqlite3.Error:
        return default
    if row is None:
        return default
    return row[0]


def set_meta(conn, key, value):
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
        (key, str(value)),
    )
