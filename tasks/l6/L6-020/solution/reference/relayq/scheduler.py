import json
import os
import time

from .audit import record_audit
from .handlers import HandlerError, resolve_handler
from .lock import acquire_worker_lock
from .materializer import materialize_payload
from .storage import (
    connect_raw,
    get_meta,
    json_dumps,
    migrate_database,
    now_ms,
    set_meta,
    transaction,
)


class FaultInjected(RuntimeError):
    pass


def _fault_value():
    return os.environ.get("RELAYQ_FAULT", "")


def recover_expired(conn, now):
    recovered = 0
    with transaction(conn):
        rows = conn.execute(
            """
            SELECT * FROM jobs
            WHERE status='leased'
              AND lease_expires_at_ms IS NOT NULL
              AND lease_expires_at_ms <= ?
            ORDER BY id
            """,
            (now,),
        ).fetchall()
        for row in rows:
            attempts = int(row["attempts"] or 0)
            max_attempts = int(row["max_attempts"] or 1)
            if attempts >= max_attempts:
                conn.execute(
                    """
                    UPDATE jobs
                    SET status='dead', lease_expires_at_ms=NULL,
                        lease_owner=NULL, next_run_at_ms=0,
                        finished_at_ms=?, updated_at_ms=?, last_error=?
                    WHERE id=? AND status='leased'
                    """,
                    (now, now, "lease expired after max attempts", row["id"]),
                )
                record_audit(
                    conn,
                    "lease_expired_dead",
                    row["id"],
                    now,
                    {"attempts": attempts},
                )
            else:
                conn.execute(
                    """
                    UPDATE jobs
                    SET status='ready', lease_expires_at_ms=NULL,
                        lease_owner=NULL, next_run_at_ms=?, finished_at_ms=NULL,
                        updated_at_ms=?, last_error=?
                    WHERE id=? AND status='leased'
                    """,
                    (now, now, "lease expired", row["id"]),
                )
                record_audit(
                    conn,
                    "lease_recovered",
                    row["id"],
                    now,
                    {"attempts": attempts},
                )
            recovered += 1
    return recovered


def claim_next(conn, now, lease_ms, owner):
    with transaction(conn):
        row = conn.execute(
            """
            SELECT * FROM jobs
            WHERE status='ready' AND next_run_at_ms <= ?
            ORDER BY next_run_at_ms ASC, id ASC
            LIMIT 1
            """,
            (now,),
        ).fetchone()
        if row is None:
            return None
        new_attempts = int(row["attempts"] or 0) + 1
        expires = now + lease_ms
        cur = conn.execute(
            """
            UPDATE jobs
            SET status='leased', attempts=?, lease_expires_at_ms=?,
                lease_owner=?, updated_at_ms=?
            WHERE id=? AND status='ready'
            """,
            (new_attempts, expires, owner, now, row["id"]),
        )
        if cur.rowcount != 1:
            raise RuntimeError("failed to claim ready job")
        record_audit(
            conn,
            "lease_acquired",
            row["id"],
            now,
            {"attempt": new_attempts, "lease_expires_at_ms": expires},
        )
        job = dict(row)
        job["status"] = "leased"
        job["attempts"] = new_attempts
        job["lease_expires_at_ms"] = expires
        job["lease_owner"] = owner
        return job


def _prepare_effect(conn, job, plan, sink_abs, now):
    payload_json = json_dumps(plan["payload"])
    with transaction(conn):
        row = conn.execute(
            """
            SELECT * FROM effects
            WHERE job_id=? AND target=?
            ORDER BY id LIMIT 1
            """,
            (job["id"], plan["target"]),
        ).fetchone()
        if row is None:
            conn.execute(
                """
                INSERT INTO effects(
                    job_id, target, payload_json, materialized,
                    created_at_ms, materialized_at_ms, sink_dir
                ) VALUES(?, ?, ?, 0, ?, NULL, ?)
                """,
                (job["id"], plan["target"], payload_json, now, sink_abs),
            )
            row = conn.execute(
                """
                SELECT * FROM effects
                WHERE job_id=? AND target=?
                ORDER BY id LIMIT 1
                """,
                (job["id"], plan["target"]),
            ).fetchone()
            record_audit(
                conn,
                "effect_intent_persisted",
                job["id"],
                now,
                {"target": plan["target"]},
            )
        return dict(row)


def _mark_effect_materialized(conn, effect_id, job_id, sink_abs, now):
    with transaction(conn):
        conn.execute(
            """
            UPDATE effects
            SET materialized=1, materialized_at_ms=?, sink_dir=?
            WHERE id=?
            """,
            (now, sink_abs, effect_id),
        )
        record_audit(
            conn,
            "effect_materialized",
            job_id,
            now,
            {"effect_id": effect_id},
        )


def mark_done(conn, job, now):
    with transaction(conn):
        cur = conn.execute(
            """
            UPDATE jobs
            SET status='done', lease_expires_at_ms=NULL, lease_owner=NULL,
                next_run_at_ms=0, last_error=NULL,
                finished_at_ms=?, updated_at_ms=?
            WHERE id=? AND status='leased' AND lease_owner=?
            """,
            (now, now, job["id"], job["lease_owner"]),
        )
        if cur.rowcount != 1:
            raise RuntimeError("lease lost before acknowledgement")
        record_audit(
            conn,
            "job_done",
            job["id"],
            now,
            {"attempts": job["attempts"]},
        )


def fail_job(conn, job, now, error_text):
    attempts = int(job["attempts"])
    max_attempts = int(job["max_attempts"])
    if len(error_text) > 2000:
        error_text = error_text[:2000]
    with transaction(conn):
        if attempts >= max_attempts:
            cur = conn.execute(
                """
                UPDATE jobs
                SET status='dead', lease_expires_at_ms=NULL, lease_owner=NULL,
                    next_run_at_ms=0, last_error=?, finished_at_ms=?,
                    updated_at_ms=?
                WHERE id=? AND status='leased' AND lease_owner=?
                """,
                (
                    error_text,
                    now,
                    now,
                    job["id"],
                    job["lease_owner"],
                ),
            )
            event = "job_dead"
        else:
            exponent = min(max(attempts - 1, 0), 6)
            delay = 1000 * (2 ** exponent)
            next_run = now + delay
            cur = conn.execute(
                """
                UPDATE jobs
                SET status='ready', lease_expires_at_ms=NULL,
                    lease_owner=NULL, next_run_at_ms=?, last_error=?,
                    updated_at_ms=?
                WHERE id=? AND status='leased' AND lease_owner=?
                """,
                (
                    next_run,
                    error_text,
                    now,
                    job["id"],
                    job["lease_owner"],
                ),
            )
            event = "job_retry_scheduled"
        if cur.rowcount == 1:
            record_audit(
                conn,
                event,
                job["id"],
                now,
                {"attempts": attempts, "error": error_text},
            )


def _remember_sink(conn, sink_abs):
    current = get_meta(conn, "sink_dir", None)
    if current == sink_abs:
        return
    with transaction(conn):
        set_meta(conn, "sink_dir", sink_abs)
        record_audit(
            conn,
            "sink_configured",
            None,
            now_ms(),
            {"sink": sink_abs},
        )


def process_one(conn, sink_abs, now, lease_ms, owner):
    job = claim_next(conn, now, lease_ms, owner)
    if job is None:
        return False

    if _fault_value() == "after_lease_before_run":
        raise FaultInjected("after_lease_before_run")

    try:
        args = json.loads(job.get("args_json") or "{}")
    except ValueError:
        args = None

    try:
        plan = resolve_handler(job["handler"], args)
    except HandlerError as exc:
        fail_job(conn, job, now, str(exc))
        return True

    effect = _prepare_effect(conn, job, plan, sink_abs, now)

    if _fault_value() == "after_ack_before_sink":
        mark_done(conn, job, now)
        raise FaultInjected("after_ack_before_sink")

    try:
        materialize_payload(
            sink_abs,
            effect["target"],
            effect["payload_json"],
        )
    except (OSError, ValueError) as exc:
        fail_job(conn, job, now, "materialize failed: " + str(exc))
        return True

    _mark_effect_materialized(
        conn, effect["id"], job["id"], sink_abs, now
    )

    if _fault_value() == "after_write_before_ack":
        raise FaultInjected("after_write_before_ack")

    mark_done(conn, job, now)
    return True


def run_worker(db_path, sink_dir, once, now_arg, lease_ms):
    lock = acquire_worker_lock(db_path, now_arg)
    conn = None
    try:
        sink_abs = os.path.abspath(str(sink_dir))
        os.makedirs(sink_abs, exist_ok=True)
        migrate_database(db_path)
        conn = connect_raw(db_path, readonly=False)
        _remember_sink(conn, sink_abs)
        owner = "pid:%s:%s" % (os.getpid(), lock.token)
        total = 0

        while True:
            now = now_arg if now_arg is not None else now_ms()
            recover_expired(conn, now)
            while True:
                processed = process_one(
                    conn, sink_abs, now, lease_ms, owner
                )
                if not processed:
                    break
                total += 1
                lock.update()
            lock.update()
            if once:
                break
            time.sleep(0.2)

        return {"ok": True, "processed": total}
    finally:
        if conn is not None:
            conn.close()
        lock.release()
