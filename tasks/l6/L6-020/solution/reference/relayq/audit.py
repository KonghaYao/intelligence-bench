from .storage import json_dumps, now_ms


def record_audit(conn, event, job_id=None, ts_ms=None, detail=None):
    if ts_ms is None:
        ts_ms = now_ms()
    payload = detail if detail is not None else {}
    conn.execute(
        "INSERT INTO audit_log(ts_ms, event, job_id, detail_json) VALUES(?, ?, ?, ?)",
        (int(ts_ms), event, job_id, json_dumps(payload)),
    )
