-- v1 billing schema (applied idempotently by billing.adapters.sqlite.database)
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
);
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
);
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
);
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
);
CREATE TABLE IF NOT EXISTS audit_log (
    audit_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    entry_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    action TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settled_periods (
    tenant_id TEXT NOT NULL,
    period TEXT NOT NULL,
    settled_at TEXT NOT NULL,
    PRIMARY KEY(tenant_id, period)
);
CREATE TABLE IF NOT EXISTS rule_migrations (
    migration_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    from_version TEXT NOT NULL,
    to_version TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    target_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);
