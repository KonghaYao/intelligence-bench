import hashlib
import json

from ...domain.models import (
    Rule,
    UsageEvent,
    canonical_quantity,
    format_datetime,
    parse_datetime,
    utc_now,
)


def _canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class SQLiteRepository:
    def __init__(self, database):
        self.db = database

    # ---- rules ----
    def add_rule(self, tenant_id, rule):
        payload = _canonical(rule.raw)
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO rules(
                    tenant_id, version, effective_from, effective_to, currency,
                    unit_price_cents, base_cents, raw_json, rule_hash, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(tenant_id),
                    rule.version,
                    format_datetime(rule.effective_from),
                    format_datetime(rule.effective_to) if rule.effective_to else None,
                    rule.currency,
                    int(rule.unit_price_cents),
                    int(rule.base_cents),
                    payload,
                    rule.rule_hash,
                    utc_now(),
                ),
            )
            return cur.rowcount > 0

    def list_rules(self, tenant_id):
        conn = self.db.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM rules WHERE tenant_id=? ORDER BY effective_from, version",
                (str(tenant_id),),
            ).fetchall()
        finally:
            conn.close()
        rules = []
        for row in rows:
            try:
                raw = json.loads(row["raw_json"])
            except Exception:
                raw = {}
            rules.append(
                Rule(
                    tenant_id=row["tenant_id"],
                    version=row["version"],
                    effective_from=parse_datetime(row["effective_from"]),
                    effective_to=parse_datetime(row["effective_to"])
                    if row["effective_to"]
                    else None,
                    currency=row["currency"],
                    unit_price_cents=int(row["unit_price_cents"]),
                    base_cents=int(row["base_cents"] or 0),
                    raw=raw,
                    rule_hash=row["rule_hash"],
                )
            )
        return rules

    # ---- events ----
    def insert_event(self, event):
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO usage_events(
                    tenant_id, event_id, occurred_at, quantity, payload_json,
                    batch_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(event.tenant_id),
                    str(event.event_id),
                    format_datetime(event.occurred_at),
                    str(event.quantity),
                    _canonical(event.payload),
                    str(event.batch_id) if event.batch_id is not None else None,
                    utc_now(),
                ),
            )
            return cur.rowcount > 0

    def list_pending_events(self, tenant_id, batch_id=None):
        conn = self.db.connect()
        try:
            sql = (
                "SELECT e.* FROM usage_events e "
                "LEFT JOIN ledger_entries l "
                "ON l.tenant_id=e.tenant_id AND l.event_id=e.event_id "
                "WHERE e.tenant_id=? AND l.id IS NULL"
            )
            params = [str(tenant_id)]
            if batch_id is not None:
                sql += " AND e.batch_id=?"
                params.append(str(batch_id))
            sql += " ORDER BY e.occurred_at ASC, e.event_id ASC"
            rows = conn.execute(sql, tuple(params)).fetchall()
        finally:
            conn.close()
        events = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"])
            except Exception:
                payload = {}
            events.append(
                UsageEvent(
                    tenant_id=row["tenant_id"],
                    event_id=row["event_id"],
                    occurred_at=parse_datetime(row["occurred_at"]),
                    quantity=canonical_quantity(row["quantity"]),
                    payload=payload,
                    batch_id=row["batch_id"],
                )
            )
        return events

    def mark_batches_rated(self, tenant_id, batch_ids):
        return 0

    # ---- ledger + audit ----
    def record_ledger_entry(self, tenant_id, entry):
        now = utc_now()
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO ledger_entries(
                    entry_id, tenant_id, event_id, kind, rule_version,
                    amount_cents, currency, billing_period, reference_period,
                    occurred_at, quantity, unit_price_cents, base_cents,
                    entry_hash, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(entry["entry_id"]),
                    str(tenant_id),
                    str(entry["event_id"]),
                    str(entry["kind"]),
                    str(entry["rule_version"]),
                    int(entry["amount_cents"]),
                    str(entry["currency"]),
                    entry.get("billing_period"),
                    entry.get("reference_period"),
                    str(entry["occurred_at"]),
                    str(entry["quantity"]),
                    int(entry["unit_price_cents"]),
                    int(entry["base_cents"]),
                    str(entry["entry_hash"]),
                    now,
                ),
            )
            if cur.rowcount <= 0:
                return False
            audit_id = "audit:%s:%s" % (tenant_id, entry["entry_id"])
            conn.execute(
                """
                INSERT OR IGNORE INTO audit_log(
                    audit_id, tenant_id, entry_id, event_id, action,
                    amount_cents, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    audit_id,
                    str(tenant_id),
                    str(entry["entry_id"]),
                    str(entry["event_id"]),
                    "ledger_entry_" + str(entry["kind"]),
                    int(entry["amount_cents"]),
                    now,
                ),
            )
            return True

    def list_entries(self, tenant_id):
        conn = self.db.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM ledger_entries WHERE tenant_id=? ORDER BY id ASC",
                (str(tenant_id),),
            ).fetchall()
        finally:
            conn.close()
        entries = []
        for row in rows:
            entries.append(
                {
                    "entry_id": row["entry_id"],
                    "tenant_id": row["tenant_id"],
                    "event_id": row["event_id"],
                    "kind": row["kind"],
                    "rule_version": row["rule_version"],
                    "amount_cents": int(row["amount_cents"]),
                    "currency": row["currency"],
                    "billing_period": row["billing_period"],
                    "reference_period": row["reference_period"],
                    "occurred_at": row["occurred_at"],
                    "quantity": row["quantity"],
                    "unit_price_cents": int(row["unit_price_cents"]),
                    "base_cents": int(row["base_cents"]),
                    "entry_hash": row["entry_hash"],
                    "created_at": row["created_at"],
                }
            )
        return entries

    def get_balance(self, tenant_id):
        conn = self.db.connect()
        try:
            row = conn.execute(
                "SELECT COALESCE(SUM(amount_cents), 0) AS total, "
                "COALESCE(MAX(currency), 'USD') AS currency "
                "FROM ledger_entries WHERE tenant_id=?",
                (str(tenant_id),),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return 0, "USD"
        return int(row["total"] or 0), row["currency"] or "USD"

    def list_audit(self, tenant_id):
        conn = self.db.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM audit_log WHERE tenant_id=? ORDER BY audit_id ASC",
                (str(tenant_id),),
            ).fetchall()
        finally:
            conn.close()
        return [dict(row) for row in rows]

    # ---- periods ----
    def settle_period(self, tenant_id, period):
        with self.db.transaction() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO settled_periods(tenant_id, period, settled_at) "
                "VALUES (?, ?, ?)",
                (str(tenant_id), str(period), utc_now()),
            )
            return cur.rowcount > 0

    def is_period_settled(self, tenant_id, period):
        conn = self.db.connect()
        try:
            row = conn.execute(
                "SELECT 1 FROM settled_periods WHERE tenant_id=? AND period=?",
                (str(tenant_id), str(period)),
            ).fetchone()
        finally:
            conn.close()
        return row is not None

    # ---- migrations ----
    def list_tenants(self):
        conn = self.db.connect()
        try:
            rows = conn.execute(
                "SELECT DISTINCT tenant_id FROM rules "
                "UNION SELECT DISTINCT tenant_id FROM usage_events "
                "UNION SELECT DISTINCT tenant_id FROM ledger_entries "
                "ORDER BY tenant_id"
            ).fetchall()
        finally:
            conn.close()
        return [row[0] for row in rows]

    def apply_migration(self, tenant_id, from_version, target):
        tenant_id = str(tenant_id)
        target_version = str(target.version)
        with self.db.transaction() as conn:
            source = conn.execute(
                "SELECT rule_hash FROM rules WHERE tenant_id=? AND version=?",
                (tenant_id, str(from_version)),
            ).fetchone()
            source_hash = source["rule_hash"] if source is not None else ""
            target_row = conn.execute(
                "SELECT rule_hash FROM rules WHERE tenant_id=? AND version=?",
                (tenant_id, target_version),
            ).fetchone()
            if target_row is None:
                conn.execute(
                    """
                    INSERT INTO rules(
                        tenant_id, version, effective_from, effective_to, currency,
                        unit_price_cents, base_cents, raw_json, rule_hash, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tenant_id,
                        target_version,
                        format_datetime(target.effective_from),
                        format_datetime(target.effective_to)
                        if target.effective_to
                        else None,
                        target.currency,
                        int(target.unit_price_cents),
                        int(target.base_cents),
                        _canonical(target.raw),
                        target.rule_hash,
                        utc_now(),
                    ),
                )
            migration_payload = {
                "tenant_id": tenant_id,
                "from_version": str(from_version),
                "to_version": target_version,
                "source_hash": source_hash,
                "target_hash": target.rule_hash,
            }
            migration_id = hashlib.sha256(
                _canonical(migration_payload).encode("utf-8")
            ).hexdigest()
            conn.execute(
                """
                INSERT OR IGNORE INTO rule_migrations(
                    migration_id, tenant_id, from_version, to_version,
                    source_hash, target_hash, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    migration_id,
                    tenant_id,
                    str(from_version),
                    target_version,
                    source_hash,
                    target.rule_hash,
                    utc_now(),
                ),
            )
        return {
            "migration_id": migration_id,
            "from_version": str(from_version),
            "to_version": target_version,
            "source_hash": source_hash,
            "target_hash": target.rule_hash,
        }
