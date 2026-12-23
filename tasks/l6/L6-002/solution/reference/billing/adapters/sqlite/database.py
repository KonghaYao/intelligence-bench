import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path


SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        applied_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tenant_id TEXT NOT NULL,
        version TEXT NOT NULL,
        effective_from TEXT NOT NULL,
        effective_to TEXT,
        currency TEXT NOT NULL,
        unit_price_cents INTEGER NOT NULL,
        base_cents INTEGER NOT NULL DEFAULT 0,
        raw_json TEXT NOT NULL,
        rule_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE(tenant_id, version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS usage_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tenant_id TEXT NOT NULL,
        event_id TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        quantity TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        batch_id TEXT,
        created_at TEXT NOT NULL,
        UNIQUE(tenant_id, event_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ledger_entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        entry_id TEXT NOT NULL,
        tenant_id TEXT NOT NULL,
        event_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        rule_version TEXT NOT NULL,
        amount_cents INTEGER NOT NULL,
        currency TEXT NOT NULL,
        billing_period TEXT,
        reference_period TEXT,
        occurred_at TEXT NOT NULL,
        quantity TEXT NOT NULL,
        unit_price_cents INTEGER NOT NULL,
        base_cents INTEGER NOT NULL DEFAULT 0,
        entry_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE(tenant_id, event_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_log (
        audit_id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        entry_id TEXT NOT NULL,
        event_id TEXT NOT NULL,
        action TEXT NOT NULL,
        amount_cents INTEGER NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS settled_periods (
        tenant_id TEXT NOT NULL,
        period TEXT NOT NULL,
        settled_at TEXT NOT NULL,
        PRIMARY KEY(tenant_id, period)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rule_migrations (
        migration_id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        from_version TEXT NOT NULL,
        to_version TEXT NOT NULL,
        source_hash TEXT NOT NULL,
        target_hash TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_events_tenant ON usage_events(tenant_id, event_id)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_tenant ON ledger_entries(tenant_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_rules_tenant ON rules(tenant_id, version)",
]


class Database:
    def __init__(self, path):
        self.path = str(path)
        self._initialized = False

    def connect(self):
        if self.path != ":memory:":
            parent = os.path.dirname(os.path.abspath(self.path))
            if parent:
                os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def initialize(self):
        if self._initialized:
            return
        conn = self.connect()
        try:
            for statement in SCHEMA_STATEMENTS:
                conn.execute(statement)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, name, applied_at) "
                "VALUES (1, '001_init.sql', '1970-01-01T00:00:00Z')"
            )
            conn.commit()
        finally:
            conn.close()
        self._initialized = True

    def close(self):
        self._initialized = False

    @contextmanager
    def transaction(self):
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()
