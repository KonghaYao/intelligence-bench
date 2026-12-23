import json
import os
from pathlib import Path

from .audit import record_audit
from .handlers import HandlerError, plan_write
from .materializer import materialize_payload, validate_target
from .storage import (
    SCHEMA_VERSION,
    connect_raw,
    get_meta,
    get_schema_version,
    json_dumps,
    migrate_database,
    now_ms,
    transaction,
)


def _row_value(row, name, default=None):
    try:
        keys = row.keys()
    except AttributeError:
        return default
    if name in keys:
        return row[name]
    return default


def _job_to_dict(row):
    raw_args = _row_value(row, "args_json", "{}")
    try:
        parsed_args = json.loads(raw_args or "{}")
    except ValueError:
        parsed_args = None
    return {
        "id": _row_value(row, "id"),
        "handler": _row_value(row, "handler"),
        "args": parsed_args,
        "args_json": raw_args,
        "status": _row_value(row, "status"),
        "attempts": _row_value(row, "attempts", 0),
        "max_attempts": _row_value(row, "max_attempts", 0),
        "next_run_at_ms": _row_value(row, "next_run_at_ms", 0),
        "lease_expires_at_ms": _row_value(row, "lease_expires_at_ms"),
        "lease_owner": _row_value(row, "lease_owner"),
        "last_error": _row_value(row, "last_error"),
        "created_at_ms": _row_value(row, "created_at_ms"),
        "updated_at_ms": _row_value(row, "updated_at_ms"),
        "finished_at_ms": _row_value(row, "finished_at_ms"),
    }


def list_state(db_path):
    conn = connect_raw(db_path, readonly=True)
    try:
        jobs = []
        counts = {"ready": 0, "leased": 0, "done": 0, "dead": 0}
        try:
            rows = conn.execute("SELECT * FROM jobs ORDER BY id").fetchall()
        except Exception:
            rows = []
        for row in rows:
            job = _job_to_dict(row)
            jobs.append(job)
            status = job.get("status")
            if status in counts:
                counts[status] += 1

        effects = []
        try:
            effect_rows = conn.execute(
                "SELECT * FROM effects ORDER BY id"
            ).fetchall()
        except Exception:
            effect_rows = []
        for row in effect_rows:
            payload_raw = _row_value(row, "payload_json", "{}")
            try:
                payload = json.loads(payload_raw or "{}")
            except ValueError:
                payload = None
            effects.append(
                {
                    "id": _row_value(row, "id"),
                    "job_id": _row_value(row, "job_id"),
                    "target": _row_value(row, "target"),
                    "payload": payload,
                    "payload_json": payload_raw,
                    "materialized": bool(_row_value(row, "materialized", 0)),
                    "created_at_ms": _row_value(row, "created_at_ms"),
                    "materialized_at_ms": _row_value(
                        row, "materialized_at_ms"
                    ),
                    "sink_dir": _row_value(row, "sink_dir"),
                }
            )

        return {
            "schema_version": get_schema_version(conn),
            "sink_dir": get_meta(conn, "sink_dir", None),
            "counts": counts,
            "job_count": len(jobs),
            "effect_count": len(effects),
            "jobs": jobs,
            "tasks": jobs,
            "effects": effects,
        }
    finally:
        conn.close()


def _table_names(conn):
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()
    return {row[0] for row in rows}


def _collect_issues(conn, sink_override=None):
    tables = _table_names(conn)
    meta_sink = get_meta(conn, "sink_dir", None)
    effects_by_job = {}
    if "effects" in tables:
        try:
            effect_rows = conn.execute(
                "SELECT * FROM effects ORDER BY id"
            ).fetchall()
        except Exception:
            effect_rows = []
        for row in effect_rows:
            job_id = _row_value(row, "job_id")
            effects_by_job.setdefault(job_id, []).append(dict(row))

    missing = []
    corrupt = []
    total_jobs = 0
    done_jobs = 0
    dead_jobs = 0
    stale_leases = 0

    if "jobs" in tables:
        try:
            all_rows = conn.execute("SELECT * FROM jobs").fetchall()
        except Exception:
            all_rows = []
        total_jobs = len(all_rows)
        for row in all_rows:
            if row["status"] == "done":
                done_jobs += 1
            if row["status"] == "dead":
                dead_jobs += 1
        try:
            stale_leases = conn.execute(
                """
                SELECT COUNT(*) FROM jobs
                WHERE status='leased'
                  AND lease_expires_at_ms IS NOT NULL
                  AND lease_expires_at_ms <= ?
                """,
                (now_ms(),),
            ).fetchone()[0]
        except Exception:
            stale_leases = 0

        try:
            done_rows = conn.execute(
                "SELECT * FROM jobs WHERE status='done' ORDER BY id"
            ).fetchall()
        except Exception:
            done_rows = []

        for row in done_rows:
            if row["handler"] != "write":
                continue
            try:
                args = json.loads(row["args_json"] or "{}")
                planned = plan_write(args)
            except (ValueError, HandlerError):
                continue

            job_effects = effects_by_job.get(row["id"], [])
            if job_effects:
                candidates = []
                for eff in job_effects:
                    candidates.append(
                        {
                            "effect_id": eff.get("id"),
                            "job_id": row["id"],
                            "target": eff.get("target")
                            or planned["target"],
                            "payload_json": eff.get("payload_json")
                            or json_dumps(planned["payload"]),
                            "stored_sink": eff.get("sink_dir"),
                        }
                    )
            else:
                candidates = [
                    {
                        "effect_id": None,
                        "job_id": row["id"],
                        "target": planned["target"],
                        "payload_json": json_dumps(planned["payload"]),
                        "stored_sink": None,
                    }
                ]

            for candidate in candidates:
                target = candidate["target"]
                payload_json = candidate["payload_json"]
                sink = (
                    sink_override
                    or candidate.get("stored_sink")
                    or meta_sink
                )
                item = {
                    "effect_id": candidate["effect_id"],
                    "job_id": candidate["job_id"],
                    "target": target,
                    "payload_json": payload_json,
                    "sink_dir": sink,
                }
                try:
                    validate_target(target)
                except ValueError as exc:
                    corrupt.append(
                        {
                            **item,
                            "reason": "invalid target: " + str(exc),
                        }
                    )
                    continue
                if not sink:
                    continue
                file_path = Path(sink) / target
                if not file_path.is_file():
                    missing.append({**item, "reason": "file missing"})
                    continue
                try:
                    actual = json.loads(file_path.read_text(encoding="utf-8"))
                    expected = json.loads(payload_json or "{}")
                except (OSError, ValueError):
                    corrupt.append({**item, "reason": "invalid json"})
                    continue
                if actual != expected:
                    corrupt.append({**item, "reason": "content mismatch"})

    return {
        "missing": missing,
        "corrupt": corrupt,
        "total_jobs": total_jobs,
        "done_jobs": done_jobs,
        "dead_jobs": dead_jobs,
        "stale_leases": stale_leases,
        "sink_dir": sink_override or meta_sink,
    }


def _report(
    db_path,
    schema_version,
    collected,
    detected_missing=0,
    detected_corrupt=0,
    repaired=0,
    sink_override=None,
):
    missing_count = len(collected["missing"])
    corrupt_count = len(collected["corrupt"])
    ok = (
        missing_count == 0
        and corrupt_count == 0
        and schema_version >= SCHEMA_VERSION
    )
    return {
        "ok": ok,
        "db": os.path.abspath(str(db_path)),
        "sink": collected.get("sink_dir") or sink_override,
        "schema_version": schema_version,
        "total_jobs": collected.get("total_jobs", 0),
        "done_jobs": collected.get("done_jobs", 0),
        "dead_jobs": collected.get("dead_jobs", 0),
        "stale_leases": collected.get("stale_leases", 0),
        "missing_effects": missing_count,
        "missing_effect_count": missing_count,
        "detected_missing": detected_missing,
        "corrupt_effects": corrupt_count,
        "detected_corrupt": detected_corrupt,
        "repaired": repaired,
        "repaired_effects": repaired,
        "repaired_count": repaired,
        "missing_details": collected["missing"],
        "corrupt_details": collected["corrupt"],
    }


def doctor(db_path, sink_override=None, repair=False):
    if not repair:
        conn = connect_raw(db_path, readonly=True)
        try:
            schema_version = get_schema_version(conn)
            collected = _collect_issues(conn, sink_override)
        finally:
            conn.close()
        return _report(
            db_path,
            schema_version,
            collected,
            detected_missing=len(collected["missing"]),
            detected_corrupt=len(collected["corrupt"]),
            repaired=0,
            sink_override=sink_override,
        )

    migrate_database(db_path)
    conn = connect_raw(db_path, readonly=False)
    try:
        schema_version = get_schema_version(conn)
        collected = _collect_issues(conn, sink_override)
        detected_missing = len(collected["missing"])
        detected_corrupt = len(collected["corrupt"])
        repaired = 0
        for item in list(collected["missing"]) + list(collected["corrupt"]):
            sink = item.get("sink_dir") or sink_override
            target = item.get("target")
            if not sink:
                continue
            try:
                validate_target(target)
            except ValueError:
                continue
            sink_abs = os.path.abspath(str(sink))
            materialize_payload(
                sink_abs, target, item.get("payload_json") or "{}"
            )
            now = now_ms()
            with transaction(conn):
                effect_id = item.get("effect_id")
                row = None
                if effect_id is not None:
                    row = conn.execute(
                        "SELECT id FROM effects WHERE id=?", (effect_id,)
                    ).fetchone()
                if row is None:
                    row = conn.execute(
                        """
                        SELECT id FROM effects
                        WHERE job_id=? AND target=?
                        ORDER BY id LIMIT 1
                        """,
                        (item.get("job_id"), target),
                    ).fetchone()
                if row is None:
                    conn.execute(
                        """
                        INSERT INTO effects(
                            job_id, target, payload_json, materialized,
                            created_at_ms, materialized_at_ms, sink_dir
                        ) VALUES(?, ?, ?, 1, ?, ?, ?)
                        """,
                        (
                            item.get("job_id"),
                            target,
                            item.get("payload_json") or "{}",
                            now,
                            now,
                            sink_abs,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE effects
                        SET materialized=1, materialized_at_ms=?, sink_dir=?
                        WHERE id=?
                        """,
                        (now, sink_abs, row[0]),
                    )
                record_audit(
                    conn,
                    "doctor_repaired_effect",
                    item.get("job_id"),
                    now,
                    {"target": target},
                )
            repaired += 1

        after = _collect_issues(conn, sink_override)
        return _report(
            db_path,
            schema_version,
            after,
            detected_missing=detected_missing,
            detected_corrupt=detected_corrupt,
            repaired=repaired,
            sink_override=sink_override,
        )
    finally:
        conn.close()
