import json
import math
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

from .contracts import LeaseRejected, hash_fraction, normalize_status, now_ts
from . import sink as sink_mod

SCHEMA_VERSION = 2

V2_SCHEMA = [
    "CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS jobs (order_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending', payload TEXT, partition_id INTEGER NOT NULL, claimed_epoch INTEGER NOT NULL DEFAULT 0, claimed_by TEXT, attempts INTEGER NOT NULL DEFAULT 0, available_at REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL, started_at REAL, finished_at REAL, latency_ms REAL, last_error TEXT)",
    "CREATE TABLE IF NOT EXISTS partitions (id INTEGER PRIMARY KEY AUTOINCREMENT, parent_id INTEGER, hash_lo REAL NOT NULL, hash_hi REAL NOT NULL, status TEXT NOT NULL DEFAULT 'active', owner TEXT, lease_epoch INTEGER NOT NULL DEFAULT 0, lease_expires REAL NOT NULL DEFAULT 0, load_ewma REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS leases (id INTEGER PRIMARY KEY AUTOINCREMENT, partition_id INTEGER NOT NULL, owner TEXT NOT NULL, epoch INTEGER NOT NULL, acquired_at REAL NOT NULL, expires_at REAL NOT NULL, released_at REAL, reason TEXT)",
    "CREATE TABLE IF NOT EXISTS attempts (id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL, partition_id INTEGER, owner TEXT, epoch INTEGER, started_at REAL NOT NULL, ended_at REAL, outcome TEXT NOT NULL, latency_ms REAL, error TEXT)",
    "CREATE TABLE IF NOT EXISTS sink_receipts (order_id TEXT PRIMARY KEY, partition_id INTEGER, epoch INTEGER, sink_offset INTEGER, committed_at REAL, state TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS rebalance_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, action TEXT NOT NULL, partition_id INTEGER, details TEXT, evidence TEXT, before_metrics TEXT, after_metrics TEXT)",
    "CREATE TABLE IF NOT EXISTS tenant_sched (tenant_id TEXT PRIMARY KEY, last_served REAL NOT NULL DEFAULT 0, quota INTEGER, high_priority_threshold INTEGER NOT NULL DEFAULT 50)",
    "CREATE TABLE IF NOT EXISTS runtime_events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, type TEXT NOT NULL, data TEXT)",
    "CREATE TABLE IF NOT EXISTS runtime_stats (key TEXT PRIMARY KEY, value REAL NOT NULL, updated_at REAL NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status)",
    "CREATE INDEX IF NOT EXISTS idx_jobs_partition ON jobs(partition_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_attempts_ended ON attempts(ended_at)",
    "CREATE INDEX IF NOT EXISTS idx_events_type ON runtime_events(type, ts)"
]


def connect(path, readonly=False):
    if readonly:
        target = Path(path).resolve()
        uri = "file:" + quote(str(target), safe="/") + "?mode=ro"
        conn = sqlite3.connect(uri, timeout=30, isolation_level=None, uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        try:
            conn.execute("PRAGMA query_only=ON")
        except Exception:
            pass
        return conn
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def with_tx(conn, fn, retries=20, immediate=True):
    last = None
    for index in range(max(1, retries)):
        try:
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            result = fn(conn)
            conn.execute("COMMIT")
            return result
        except sqlite3.OperationalError as exc:
            last = exc
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            text = str(exc).lower()
            if ("locked" in text or "busy" in text) and index + 1 < retries:
                time.sleep(0.02 + 0.01 * min(index, 8))
                continue
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
    if last:
        raise last


def get_schema_version(conn):
    try:
        row = conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
        if row is not None:
            return int(row[0])
    except Exception:
        pass
    try:
        row = conn.execute("PRAGMA user_version").fetchone()
        if row is not None and int(row[0]) > 0:
            return int(row[0])
    except Exception:
        pass
    tables = set()
    try:
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            tables.add(row[0])
    except Exception:
        pass
    if "partitions" in tables and "schema_meta" in tables:
        return 2
    if "jobs" in tables:
        return 1
    return 0


def _create_v2_tables(conn):
    for statement in V2_SCHEMA:
        conn.execute(statement)


def create_initial_partitions(conn, count=None):
    if count is None:
        count = 4
    count = max(1, int(count))
    existing = conn.execute("SELECT COUNT(*) FROM partitions").fetchone()[0]
    if existing:
        return
    now = now_ts()
    for index in range(count):
        lo = index / float(count)
        hi = (index + 1) / float(count)
        conn.execute(
            "INSERT INTO partitions(parent_id, hash_lo, hash_hi, status, owner, lease_epoch, lease_expires, load_ewma, created_at, updated_at) VALUES (NULL, ?, ?, 'active', NULL, 0, 0, 0, ?, ?)",
            (lo, hi, now, now)
        )


def _quota_value(config, default=4):
    if config is None:
        return default
    if isinstance(config, (int, float)):
        return int(config)
    if isinstance(config, dict):
        raw = config.get("quota", config.get("max_inflight", config.get("concurrency")))
        if raw is None:
            latency = config.get("latency_ms", config.get("delay_ms", config.get("block_ms", 0)))
            if float(latency or 0) > 1000:
                return 1
            return default
        return int(raw)
    return default


def ensure_tenant(conn, tenant_id, quota=4, high_threshold=50):
    conn.execute(
        "INSERT OR IGNORE INTO tenant_sched(tenant_id, last_served, quota, high_priority_threshold) VALUES (?, 0, ?, ?)",
        (str(tenant_id), int(quota), int(high_threshold))
    )


def find_active_partition(conn, order_hash):
    row = conn.execute(
        "SELECT id FROM partitions WHERE status='active' AND hash_lo <= ? AND ? < hash_hi ORDER BY (hash_hi - hash_lo) ASC LIMIT 1",
        (order_hash, order_hash)
    ).fetchone()
    if row is not None:
        return int(row[0])
    row = conn.execute("SELECT id FROM partitions WHERE status='active' ORDER BY id LIMIT 1").fetchone()
    if row is None:
        raise RuntimeError("no active partition")
    return int(row[0])


def _job_order_id(job):
    value = job.get("order_id", job.get("id", job.get("job_id")))
    if value is None:
        raise ValueError("job lacks order_id")
    return str(value)


def _insert_job_tx(conn, job, now, default_tenant_quota=4, high_threshold=50):
    order_id = _job_order_id(job)
    tenant = str(job.get("tenant_id", job.get("tenant", "default")))
    priority = int(job.get("priority", 0) or 0)
    payload = job.get("payload")
    if payload is None:
        payload = json.dumps(job, ensure_ascii=False, separators=(",", ":"))
    elif not isinstance(payload, str):
        payload = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    status = normalize_status(job.get("status", "pending")) if job.get("status") is not None else "pending"
    attempts = int(job.get("attempts", 0) or 0)
    created_at = job.get("created_at")
    try:
        created_at = float(created_at) if created_at is not None else now
    except Exception:
        created_at = now
    available_at = job.get("available_at")
    try:
        available_at = float(available_at) if available_at is not None else now
    except Exception:
        available_at = now
    ensure_tenant(conn, tenant, default_tenant_quota, high_threshold)
    partition_id = find_active_partition(conn, hash_fraction(order_id))
    cur = conn.execute(
        "INSERT OR IGNORE INTO jobs(order_id, tenant_id, priority, status, payload, partition_id, claimed_epoch, claimed_by, attempts, available_at, created_at, updated_at, started_at, finished_at, latency_ms, last_error) VALUES (?, ?, ?, ?, ?, ?, 0, NULL, ?, ?, ?, ?, NULL, NULL, NULL, ?)",
        (order_id, tenant, priority, status, payload, partition_id, attempts, available_at, created_at, now, job.get("last_error"))
    )
    if cur.rowcount and status == "done":
        conn.execute(
            "INSERT OR IGNORE INTO sink_receipts(order_id, partition_id, epoch, sink_offset, committed_at, state) VALUES (?, ?, 0, NULL, ?, 'legacy_done')",
            (order_id, partition_id, now)
        )
    return cur.rowcount


def init_v2_state(path, jobs=None, partitions=4, tenants=None, high_threshold=50):
    conn = connect(path)
    try:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        except Exception:
            pass
        now = now_ts()

        def tx(c):
            _create_v2_tables(c)
            c.execute("INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', '2')")
            create_initial_partitions(c, partitions)
            if tenants:
                for tenant, cfg in tenants.items():
                    ensure_tenant(c, tenant, _quota_value(cfg, 4), high_threshold)
            count = 0
            for job in jobs or []:
                count += _insert_job_tx(c, job, now, 4, high_threshold)
            return count

        inserted = with_tx(conn, tx)
        try:
            conn.execute("PRAGMA user_version=2")
        except Exception:
            pass
        return inserted
    finally:
        conn.close()


def insert_jobs(path, jobs, default_tenant_quota=4, high_threshold=50):
    if not jobs:
        return 0
    conn = connect(path)
    try:
        now = now_ts()

        def tx(c):
            total = 0
            for job in jobs:
                total += _insert_job_tx(c, job, now, default_tenant_quota, high_threshold)
            return total

        return with_tx(conn, tx)
    finally:
        conn.close()


def ensure_tenants(path, mapping, high_threshold=50):
    if not mapping:
        return
    conn = connect(path)
    try:
        def tx(c):
            for tenant, cfg in mapping.items():
                ensure_tenant(c, tenant, _quota_value(cfg, 4), high_threshold)
        with_tx(conn, tx)
    finally:
        conn.close()


def claim_partitions(state_path, worker_id, ttl_ms=800.0, worker_count=1):
    conn = connect(state_path)
    try:
        now = now_ts()
        ttl = max(0.05, float(ttl_ms) / 1000.0)

        def tx(c):
            total_active = c.execute("SELECT COUNT(*) FROM partitions WHERE status='active'").fetchone()[0]
            desired = max(1, int(math.ceil(float(total_active) / max(1, int(worker_count)))))
            owned = c.execute("SELECT COUNT(*) FROM partitions WHERE owner=? AND status IN ('active','draining')", (worker_id,)).fetchone()[0]
            rows = c.execute(
                "SELECT * FROM partitions WHERE status IN ('active','draining') AND (owner IS NULL OR lease_expires <= ?) ORDER BY CASE WHEN owner IS NULL THEN 1 ELSE 0 END, id",
                (now,)
            ).fetchall()
            result = []
            for row in rows:
                expired = row["owner"] is not None and float(row["lease_expires"] or 0) <= now
                unowned = row["owner"] is None
                if not expired:
                    if not unowned:
                        continue
                    if row["status"] != "active" or owned >= desired:
                        continue
                old_owner = row["owner"]
                old_epoch = int(row["lease_epoch"] or 0)
                old_expires = float(row["lease_expires"] or 0)
                new_epoch = old_epoch + 1
                cur = c.execute(
                    "UPDATE partitions SET owner=?, lease_epoch=?, lease_expires=?, updated_at=? WHERE id=? AND (owner IS NULL OR lease_expires <= ?)",
                    (worker_id, new_epoch, now + ttl, now, row["id"], now)
                )
                if not cur.rowcount:
                    continue
                c.execute("UPDATE leases SET released_at=?, reason='superseded' WHERE partition_id=? AND released_at IS NULL", (now, row["id"]))
                c.execute(
                    "INSERT INTO leases(partition_id, owner, epoch, acquired_at, expires_at, released_at, reason) VALUES (?, ?, ?, ?, ?, NULL, ?)",
                    (row["id"], worker_id, new_epoch, now, now + ttl, "takeover" if old_owner and old_expires <= now else "claim")
                )
                if old_owner and old_expires <= now:
                    c.execute(
                        "INSERT INTO runtime_events(ts, type, data) VALUES (?, 'lease_timeout', ?)",
                        (now, json.dumps({"partition_id": row["id"], "old_owner": old_owner, "new_owner": worker_id, "new_epoch": new_epoch}))
                    )
                result.append({"id": int(row["id"]), "epoch": new_epoch, "status": row["status"]})
                if unowned:
                    owned += 1
            return result

        return with_tx(conn, tx)
    finally:
        conn.close()


def renew_all_owned(state_path, worker_id, ttl_ms=800.0):
    conn = connect(state_path)
    try:
        now = now_ts()
        ttl = max(0.05, float(ttl_ms) / 1000.0)

        def tx(c):
            c.execute(
                "UPDATE partitions SET lease_expires=?, updated_at=? WHERE owner=? AND lease_expires > ? AND status IN ('active','draining')",
                (now + ttl, now, worker_id, now)
            )
            c.execute(
                "UPDATE leases SET expires_at=? WHERE owner=? AND released_at IS NULL",
                (now + ttl, worker_id)
            )
        with_tx(conn, tx)
    finally:
        conn.close()


def _live_running_count(conn, now, tenant_id=None):
    if tenant_id is None:
        row = conn.execute(
            "SELECT COUNT(*) FROM jobs j JOIN partitions p ON j.partition_id=p.id WHERE j.status='running' AND j.claimed_epoch=p.lease_epoch AND p.owner IS NOT NULL AND p.lease_expires > ?",
            (now,)
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) FROM jobs j JOIN partitions p ON j.partition_id=p.id WHERE j.tenant_id=? AND j.status='running' AND j.claimed_epoch=p.lease_epoch AND p.owner IS NOT NULL AND p.lease_expires > ?",
            (tenant_id, now)
        ).fetchone()
    return int(row[0] if row else 0)


def _record_event_tx(conn, event_type, data=None, ts=None):
    conn.execute(
        "INSERT INTO runtime_events(ts, type, data) VALUES (?, ?, ?)",
        (ts if ts is not None else now_ts(), event_type, json.dumps(data or {}, ensure_ascii=False))
    )


def _backpressure_tx(conn, now, reason, tenant=None):
    row = conn.execute("SELECT value FROM runtime_stats WHERE key='last_backpressure_ts'").fetchone()
    last = float(row[0]) if row else 0.0
    if now - last < 0.5:
        return
    _record_event_tx(conn, "backpressure", {"reason": reason, "tenant": tenant}, now)
    conn.execute(
        "INSERT INTO runtime_stats(key, value, updated_at) VALUES ('last_backpressure_ts', ?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (now, now)
    )


def _update_stat_max_tx(conn, key, value, now):
    row = conn.execute("SELECT value FROM runtime_stats WHERE key=?", (key,)).fetchone()
    new_value = float(value)
    if row is not None:
        new_value = max(new_value, float(row[0]))
        conn.execute("UPDATE runtime_stats SET value=?, updated_at=? WHERE key=?", (new_value, now, key))
    else:
        conn.execute("INSERT INTO runtime_stats(key, value, updated_at) VALUES (?, ?, ?)", (key, new_value, now))


def claim_next_job(state_path, worker_id, config):
    conn = connect(state_path)
    try:
        now = now_ts()
        budget = int(config.get("memory_budget", 64))
        aging_rate = float(config.get("aging_per_sec", 200.0))
        aging_cap = float(config.get("aging_cap", 200.0))
        high_threshold = int(config.get("high_priority_threshold", 50))
        max_wait_ms = float(config.get("max_wait_ms", 2000.0))
        default_quota = int(config.get("default_quota", 4))

        def candidate_for_tenant(c, tenant, high_only=False):
            sql = (
                "SELECT j.order_id, j.tenant_id, j.priority, j.created_at, j.attempts, j.partition_id, j.status, "
                "p.lease_epoch, p.status AS partition_status, "
                "CASE WHEN (? - j.created_at) * 1000.0 >= ? THEN 0 ELSE 1 END AS starved, "
                "(j.priority + MIN(?, MAX(0.0, (? - j.created_at) * ?))) AS eff "
                "FROM jobs j JOIN partitions p ON j.partition_id=p.id "
                "WHERE p.owner IS NOT NULL AND p.lease_expires>? AND p.lease_epoch>0 AND j.tenant_id=? "
                "AND ((p.status='active' AND j.status='pending' AND j.available_at<=?) OR (j.status='running' AND j.claimed_epoch < p.lease_epoch)) "
            )
            params = [now, max_wait_ms, aging_cap, now, aging_rate, now, tenant, now]
            if high_only:
                sql += "AND j.priority>=? "
                params.append(high_threshold)
            sql += "ORDER BY starved ASC, eff DESC, j.available_at ASC, j.created_at ASC, j.order_id ASC LIMIT 1"
            return c.execute(sql, tuple(params)).fetchone()

        def tx(c):
            live_total = _live_running_count(c, now)
            if live_total >= budget:
                _backpressure_tx(c, now, "memory_budget", None)
                return None
            tenants = c.execute(
                "SELECT DISTINCT j.tenant_id FROM jobs j JOIN partitions p ON j.partition_id=p.id "
                "WHERE p.owner IS NOT NULL AND p.lease_expires>? AND p.lease_epoch>0 "
                "AND ((p.status='active' AND j.status='pending' AND j.available_at<=?) OR (j.status='running' AND j.claimed_epoch < p.lease_epoch))",
                (now, now)
            ).fetchall()
            if not tenants:
                return None
            tenant_list = [row[0] for row in tenants]
            choices = []
            any_blocked = False
            for tenant in tenant_list:
                c.execute(
                    "INSERT OR IGNORE INTO tenant_sched(tenant_id, last_served, quota, high_priority_threshold) VALUES (?, 0, ?, ?)",
                    (tenant, default_quota, high_threshold)
                )
                sched = c.execute("SELECT * FROM tenant_sched WHERE tenant_id=?", (tenant,)).fetchone()
                quota = sched["quota"]
                if quota is None:
                    quota = default_quota
                live_tenant = _live_running_count(c, now, tenant)
                cand = None
                if live_tenant >= int(quota):
                    any_blocked = True
                    continue
                cand = candidate_for_tenant(c, tenant, False)
                if cand is None:
                    cand = candidate_for_tenant(c, tenant, True)
                if cand is None:
                    continue
                wait_ms = max(0.0, (now - float(cand["created_at"])) * 1000.0)
                base_eff = float(cand["eff"])
                if wait_ms >= max_wait_ms * 0.75:
                    base_eff += 1000000000.0
                choices.append((base_eff, -wait_ms, str(cand["order_id"]), cand, float(sched["last_served"])))
            if any_blocked:
                _backpressure_tx(c, now, "tenant_quota", None)
            if not choices:
                return None
            choices.sort(key=lambda item: (-item[0], item[1], item[4], item[2]))
            chosen = choices[0][3]
            epoch = int(chosen["lease_epoch"])
            order_id = str(chosen["order_id"])
            cur = c.execute(
                "UPDATE jobs SET status='running', claimed_epoch=?, claimed_by=?, attempts=attempts+1, updated_at=?, started_at=COALESCE(started_at, ?) "
                "WHERE order_id=? AND (status='pending' OR (status='running' AND claimed_epoch < ?))",
                (epoch, worker_id, now, now, order_id, epoch)
            )
            if not cur.rowcount:
                return None
            job = c.execute("SELECT * FROM jobs WHERE order_id=?", (order_id,)).fetchone()
            cur_attempt = c.execute(
                "INSERT INTO attempts(order_id, partition_id, owner, epoch, started_at, outcome) VALUES (?, ?, ?, ?, ?, 'running')",
                (order_id, job["partition_id"], worker_id, epoch, now)
            )
            attempt_id = cur_attempt.lastrowid
            c.execute("UPDATE tenant_sched SET last_served=? WHERE tenant_id=?", (now, job["tenant_id"]))
            live_after = _live_running_count(c, now)
            _update_stat_max_tx(c, "max_in_memory_ready", live_after, now)
            conn_row = c.execute("SELECT value FROM runtime_stats WHERE key='max_in_memory_ready'").fetchone()
            if conn_row is not None:
                import os as _os
                _ = _os
            return {
                "order_id": order_id,
                "tenant_id": job["tenant_id"],
                "priority": job["priority"],
                "partition_id": job["partition_id"],
                "epoch": epoch,
                "attempt_id": attempt_id,
                "attempt_no": int(job["attempts"]),
                "payload": job["payload"],
                "created_at": job["created_at"]
            }

        return with_tx(conn, tx)
    finally:
        conn.close()


def _validate_partition_job_tx(conn, worker_id, job, now):
    partition = conn.execute("SELECT * FROM partitions WHERE id=?", (job["partition_id"],)).fetchone()
    if partition is None:
        raise LeaseRejected("partition missing")
    if int(partition["lease_epoch"]) != int(job["epoch"]):
        raise LeaseRejected("fencing epoch mismatch")
    if float(partition["lease_expires"] or 0) <= now:
        raise LeaseRejected("lease expired")
    row = conn.execute("SELECT * FROM jobs WHERE order_id=?", (job["order_id"],)).fetchone()
    if row is None:
        raise LeaseRejected("job missing")
    if row["status"] == "running" and int(row["claimed_epoch"] or 0) == int(job["epoch"]):
        return partition, row
    if row["status"] == "done":
        return partition, row
    raise LeaseRejected("job claim invalid")


def get_receipt_state(state_path, order_id):
    conn = connect(state_path)
    try:
        row = conn.execute("SELECT state FROM sink_receipts WHERE order_id=?", (str(order_id),)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def commit_success(state_path, sink_path, job, worker_id, latency_ms, fault_cb=None):
    order_id = str(job["order_id"])
    epoch = int(job["epoch"])
    partition_id = int(job["partition_id"])
    attempt_id = job.get("attempt_id")
    conn = connect(state_path)
    try:
        now = now_ts()

        def ensure_intent_tx(c):
            partition, jrow = _validate_partition_job_tx(c, worker_id, job, now)
            if jrow["status"] == "done":
                return {"already_done": True, "created": False, "state": None}
            rec = c.execute("SELECT state FROM sink_receipts WHERE order_id=?", (order_id,)).fetchone()
            if rec is None:
                c.execute(
                    "INSERT INTO sink_receipts(order_id, partition_id, epoch, sink_offset, committed_at, state) VALUES (?, ?, ?, NULL, NULL, 'intent')",
                    (order_id, partition_id, epoch)
                )
                return {"already_done": False, "created": True, "state": "intent"}
            state = rec["state"]
            return {"already_done": False, "created": False, "state": state}

        pre = with_tx(conn, ensure_intent_tx)
        if pre.get("already_done"):
            return {"already_done": True, "appended": False}
        created_intent = bool(pre.get("created"))
        existing_state = pre.get("state")
        with sink_mod.sink_lock(sink_path, shared=False):
            def final_tx(c):
                current = now_ts()
                partition, jrow = _validate_partition_job_tx(c, worker_id, job, current)
                if jrow["status"] == "done":
                    return {"already_done": True, "appended": False}
                rec = c.execute("SELECT * FROM sink_receipts WHERE order_id=?", (order_id,)).fetchone()
                rec_state = rec["state"] if rec is not None else None
                appended = False
                sink_offset = rec["sink_offset"] if rec is not None else None
                need_append = True
                if rec_state in ("committed", "legacy_done", "legacy_sink"):
                    need_append = False
                elif rec_state == "intent" and not created_intent:
                    found = sink_mod.find_order_in_sink_unlocked(sink_path, order_id)
                    if found is not None:
                        need_append = False
                        sink_offset = found
                if need_append:
                    sink_offset = sink_mod.append_success_unlocked(
                        sink_path, order_id, tenant_id=job.get("tenant_id"),
                        partition_id=partition_id, epoch=epoch,
                        extra={"ts": round(float(current), 3)}
                    )
                    appended = True
                    if fault_cb is not None:
                        fault_cb("after_sink")
                cur = c.execute(
                    "UPDATE sink_receipts SET partition_id=?, epoch=?, sink_offset=?, committed_at=?, state='committed' WHERE order_id=?",
                    (partition_id, epoch, sink_offset, current, order_id)
                )
                if not cur.rowcount:
                    c.execute(
                        "INSERT INTO sink_receipts(order_id, partition_id, epoch, sink_offset, committed_at, state) VALUES (?, ?, ?, ?, ?, 'committed')",
                        (order_id, partition_id, epoch, sink_offset, current)
                    )
                c.execute(
                    "UPDATE jobs SET status='done', updated_at=?, finished_at=?, latency_ms=?, claimed_by=?, last_error=NULL WHERE order_id=? AND status='running' AND claimed_epoch=?",
                    (current, current, float(latency_ms or 0.0), worker_id, order_id, epoch)
                )
                if attempt_id is not None:
                    c.execute(
                        "UPDATE attempts SET ended_at=?, outcome='done', latency_ms=? WHERE id=?",
                        (current, float(latency_ms or 0.0), attempt_id)
                    )
                if fault_cb is not None:
                    fault_cb("before_commit")
                return {"already_done": False, "appended": appended, "sink_offset": sink_offset}

            result = with_tx(conn, final_tx, retries=1)
            return result
    finally:
        conn.close()


def fail_job(state_path, job, worker_id, error_text, max_attempts=5, backoff_ms=50.0):
    conn = connect(state_path)
    try:
        now = now_ts()

        def tx(c):
            partition, jrow = _validate_partition_job_tx(c, worker_id, job, now)
            if jrow["status"] == "done":
                return {"done": True}
            if jrow["status"] != "running" or int(jrow["claimed_epoch"] or 0) != int(job["epoch"]):
                raise LeaseRejected("claim changed")
            attempts = int(jrow["attempts"] or 0)
            if job.get("attempt_id") is not None:
                c.execute(
                    "UPDATE attempts SET ended_at=?, outcome='failed', error=? WHERE id=?",
                    (now, str(error_text), job.get("attempt_id"))
                )
            if attempts >= int(max_attempts):
                c.execute(
                    "UPDATE jobs SET status='failed', updated_at=?, finished_at=?, claimed_by=NULL, last_error=? WHERE order_id=?",
                    (now, now, str(error_text), job["order_id"])
                )
                return {"failed": True, "attempts": attempts}
            next_partition = int(jrow["partition_id"])
            if partition["status"] != "active":
                try:
                    next_partition = find_active_partition(c, hash_fraction(job["order_id"]))
                except Exception:
                    pass
            available = now + max(0.0, float(backoff_ms) / 1000.0)
            c.execute(
                "UPDATE jobs SET status='pending', partition_id=?, claimed_epoch=0, claimed_by=NULL, available_at=?, updated_at=?, last_error=? WHERE order_id=?",
                (next_partition, available, now, str(error_text), job["order_id"])
            )
            return {"retry": True, "attempts": attempts, "available_at": available}

        return with_tx(conn, tx)
    finally:
        conn.close()


def record_stale_rejection(state_path, job, worker_id, reason):
    conn = connect(state_path)
    try:
        now = now_ts()

        def tx(c):
            _record_event_tx(c, "stale_rejection", {"order_id": job.get("order_id"), "worker": worker_id, "epoch": job.get("epoch"), "reason": str(reason)}, now)
            if job.get("attempt_id") is not None:
                c.execute("UPDATE attempts SET ended_at=?, outcome='rejected', error=? WHERE id=?", (now, str(reason), job.get("attempt_id")))
        with_tx(conn, tx)
    finally:
        conn.close()


def update_tenant_quota(state_path, tenant_id, new_quota, evidence=None):
    conn = connect(state_path)
    try:
        now = now_ts()

        def tx(c):
            c.execute("INSERT OR IGNORE INTO tenant_sched(tenant_id, last_served, quota, high_priority_threshold) VALUES (?, 0, ?, 50)", (str(tenant_id), int(new_quota)))
            row = c.execute("SELECT quota FROM tenant_sched WHERE tenant_id=?", (str(tenant_id),)).fetchone()
            before = row["quota"] if row is not None else None
            c.execute("UPDATE tenant_sched SET quota=? WHERE tenant_id=?", (int(new_quota), str(tenant_id)))
            _record_event_tx(c, "config_change", {"tenant": str(tenant_id), "before": before, "after": int(new_quota), "evidence": evidence or {}}, now)
            return {"tenant": str(tenant_id), "before": before, "after": int(new_quota), "ts": now}

        return with_tx(conn, tx)
    finally:
        conn.close()


def sync_sink_receipts(state_path, sink_path):
    ids = []
    try:
        ids = sink_mod.read_sink_ids(sink_path)
    except Exception:
        ids = []
    if not ids:
        return 0
    conn = connect(state_path)
    try:
        now = now_ts()

        def tx(c):
            count = 0
            for order_id in ids:
                cur = c.execute(
                    "INSERT OR IGNORE INTO sink_receipts(order_id, partition_id, epoch, sink_offset, committed_at, state) VALUES (?, NULL, NULL, NULL, ?, 'legacy_sink')",
                    (str(order_id), now)
                )
                count += cur.rowcount
            return count

        return with_tx(conn, tx)
    finally:
        conn.close()
