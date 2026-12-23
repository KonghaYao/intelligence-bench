import argparse
import json
import os
import sqlite3
import sys
import time
import uuid


class CliError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def _is_busy_error(exc):
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _sleep_retry(attempt):
    time.sleep(min(0.01 * (attempt + 1), 0.2))


def get_now():
    raw = os.environ.get("LEASEQ_NOW")
    if raw is None or raw == "":
        return int(time.time())
    try:
        return int(raw)
    except ValueError:
        raise CliError(2, "invalid LEASEQ_NOW")


def get_lease_seconds():
    raw = os.environ.get("LEASEQ_LEASE_SECONDS")
    if raw is None or raw == "":
        return 30
    try:
        return int(raw)
    except ValueError:
        raise CliError(2, "invalid LEASEQ_LEASE_SECONDS")


def connect_db(path, set_wal=False):
    conn = sqlite3.connect(path, timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    if set_wal:
        last_exc = None
        for attempt in range(20):
            try:
                conn.execute("PRAGMA journal_mode = WAL").fetchone()
                last_exc = None
                break
            except sqlite3.OperationalError as exc:
                last_exc = exc
                if _is_busy_error(exc) and attempt + 1 < 20:
                    _sleep_retry(attempt)
                    continue
                raise
        if last_exc is not None:
            raise last_exc
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def run_tx(conn, operation, retries=20):
    last_exc = None
    for attempt in range(retries):
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            last_exc = exc
            if _is_busy_error(exc) and attempt + 1 < retries:
                _sleep_retry(attempt)
                continue
            raise
        try:
            result = operation(conn)
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        try:
            conn.execute("COMMIT")
        except sqlite3.OperationalError as exc:
            last_exc = exc
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            if _is_busy_error(exc) and attempt + 1 < retries:
                _sleep_retry(attempt)
                continue
            raise
        return result
    if last_exc is not None:
        raise last_exc
    raise sqlite3.OperationalError("database is busy")


def ensure_schema(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, type TEXT NOT NULL, payload TEXT NOT NULL, idempotency_key TEXT NOT NULL UNIQUE, state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL, lease_owner TEXT, lease_until INTEGER, fencing_token INTEGER NOT NULL DEFAULT 0, result TEXT, last_error TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_state_order ON tasks(state, created_at, id)")


def claim_next(conn, worker_name, now, lease_seconds):
    def operation(c):
        c.execute("UPDATE tasks SET state='pending', lease_owner=NULL, lease_until=NULL, updated_at=? WHERE state='leased' AND lease_until IS NOT NULL AND lease_until <= ?", (now, now))
        c.execute("UPDATE tasks SET state='dead', lease_owner=NULL, lease_until=NULL, last_error='MAX_ATTEMPTS', updated_at=? WHERE state='pending' AND attempts >= max_attempts", (now,))
        row = c.execute("SELECT id FROM tasks WHERE state='pending' AND attempts < max_attempts ORDER BY created_at ASC, id ASC LIMIT 1").fetchone()
        if row is None:
            return None
        task_id = row["id"]
        cur = c.execute("UPDATE tasks SET state='leased', lease_owner=?, lease_until=?, fencing_token=fencing_token+1, attempts=attempts+1, updated_at=? WHERE id=? AND state='pending' AND attempts < max_attempts", (worker_name, now + lease_seconds, now, task_id))
        if cur.rowcount != 1:
            raise RuntimeError("claim update failed")
        claimed = c.execute("SELECT id, type, payload, attempts, max_attempts, fencing_token, lease_owner, lease_until FROM tasks WHERE id=?", (task_id,)).fetchone()
        return {key: claimed[key] for key in claimed.keys()}
    return run_tx(conn, operation)


def reap_expired(conn, now):
    def operation(c):
        cur = c.execute("UPDATE tasks SET state='pending', lease_owner=NULL, lease_until=NULL, updated_at=? WHERE state='leased' AND lease_until IS NOT NULL AND lease_until <= ?", (now, now))
        return cur.rowcount
    return run_tx(conn, operation)


def conditional_submit(conn, task_id, owner, token, result_raw, now):
    def operation(c):
        cur = c.execute("UPDATE tasks SET state='done', result=?, lease_owner=NULL, lease_until=NULL, updated_at=? WHERE id=? AND state='leased' AND lease_owner=? AND fencing_token=?", (result_raw, now, task_id, owner, token))
        return cur.rowcount == 1
    return run_tx(conn, operation)


def fail_claimed_task(conn, task, owner, error_text, now):
    attempts = int(task["attempts"])
    max_attempts = int(task["max_attempts"])
    new_state = "dead" if attempts >= max_attempts else "pending"
    task_id = task["id"]
    token = int(task["fencing_token"])

    def operation(c):
        cur = c.execute("UPDATE tasks SET state=?, last_error=?, lease_owner=NULL, lease_until=NULL, updated_at=? WHERE id=? AND state='leased' AND lease_owner=? AND fencing_token=?", (new_state, error_text, now, task_id, owner, token))
        return cur.rowcount
    return run_tx(conn, operation)


def execute_builtin(task):
    task_type = task["type"]
    attempt = int(task["attempts"])
    payload = json.loads(task["payload"])
    if task_type == "echo":
        return {"echo": payload}
    if task_type == "flaky":
        if attempt % 2 == 1:
            raise RuntimeError("flaky attempt failed")
        return {"attempts": attempt}
    if task_type == "fail":
        raise RuntimeError("fail task")
    if task_type == "crash_once":
        if attempt == 1:
            os._exit(17)
        return {"crash_once": payload}
    if task_type == "crash":
        os._exit(17)
    raise RuntimeError("unknown task type: " + str(task_type))


def decode_json_column(text):
    if text is None:
        return None
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return text


def cmd_init(args):
    if args.db != ":memory:":
        parent = os.path.dirname(os.path.abspath(args.db))
        if parent:
            os.makedirs(parent, exist_ok=True)
    conn = connect_db(args.db, set_wal=True)
    try:
        run_tx(conn, ensure_schema)
    finally:
        conn.close()
    return 0


def cmd_enqueue(args):
    if args.max_attempts < 1:
        raise CliError(2, "max_attempts must be >= 1")
    try:
        payload = json.loads(args.payload_json)
    except (ValueError, TypeError):
        raise CliError(2, "invalid payload JSON")
    payload_text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    now = get_now()
    new_id = uuid.uuid4().hex
    conn = connect_db(args.db)
    try:
        def operation(c):
            row = c.execute("SELECT id FROM tasks WHERE idempotency_key=?", (args.idempotency_key,)).fetchone()
            if row is not None:
                return row["id"]
            c.execute("INSERT INTO tasks (id, type, payload, idempotency_key, state, attempts, max_attempts, lease_owner, lease_until, fencing_token, result, last_error, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (new_id, args.task_type, payload_text, args.idempotency_key, "pending", 0, args.max_attempts, None, None, 0, None, None, now, now))
            return new_id
        task_id = run_tx(conn, operation)
        print(task_id)
    finally:
        conn.close()
    return 0


def cmd_worker(args):
    if args.loops is not None:
        if args.loops < 0:
            raise CliError(2, "loops must be >= 0")
        max_claims = args.loops
    else:
        max_claims = 1
    lease_seconds = get_lease_seconds()
    conn = connect_db(args.db)
    try:
        for _ in range(max_claims):
            claim_now = get_now()
            task = claim_next(conn, args.name, claim_now, lease_seconds)
            if task is None:
                break
            try:
                result_obj = execute_builtin(task)
            except Exception as exc:
                error_text = type(exc).__name__ + ": " + str(exc)
                fail_claimed_task(conn, task, args.name, error_text, get_now())
                continue
            result_raw = json.dumps(result_obj, ensure_ascii=False, separators=(",", ":"))
            conditional_submit(conn, task["id"], args.name, int(task["fencing_token"]), result_raw, get_now())
    finally:
        conn.close()
    return 0


def cmd_submit(args):
    now = get_now()
    conn = connect_db(args.db)
    try:
        ok = conditional_submit(conn, args.task_id, args.owner, args.token, args.result_json, now)
    finally:
        conn.close()
    if not ok:
        sys.stderr.write("STALE_LEASE: conditional submit failed\n")
        return 4
    return 0


def cmd_inspect(args):
    conn = connect_db(args.db)
    try:
        try:
            conn.execute("BEGIN")
            count_rows = conn.execute("SELECT state, COUNT(*) AS count_value FROM tasks GROUP BY state").fetchall()
            task_rows = conn.execute("SELECT id, type, state, attempts, max_attempts, lease_owner, lease_until, fencing_token, result, last_error FROM tasks ORDER BY id ASC").fetchall()
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()
    counts = {"pending": 0, "leased": 0, "done": 0, "dead": 0}
    for row in count_rows:
        state = row["state"]
        if state in counts:
            counts[state] = int(row["count_value"])
    tasks = []
    for row in task_rows:
        tasks.append({
            "id": row["id"],
            "type": row["type"],
            "state": row["state"],
            "attempts": row["attempts"],
            "max_attempts": row["max_attempts"],
            "lease_owner": row["lease_owner"],
            "lease_until": row["lease_until"],
            "fencing_token": row["fencing_token"],
            "result": decode_json_column(row["result"]),
            "last_error": row["last_error"]
        })
    print(json.dumps({"counts": counts, "tasks": tasks}, ensure_ascii=False, separators=(",", ":")))
    return 0


def cmd_requeue(args):
    now = get_now()
    conn = connect_db(args.db)
    try:
        def operation(c):
            cur = c.execute("UPDATE tasks SET state='pending', attempts=0, result=NULL, last_error=NULL, lease_owner=NULL, lease_until=NULL, updated_at=? WHERE id=? AND state='dead'", (now, args.task_id))
            return cur.rowcount
        changed = run_tx(conn, operation)
    finally:
        conn.close()
    if changed == 0:
        sys.stderr.write("ERROR: task is not dead or does not exist\n")
        return 2
    return 0


def cmd_reap(args):
    now = get_now()
    conn = connect_db(args.db)
    try:
        reap_expired(conn, now)
    finally:
        conn.close()
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="python -m leaseq")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init")
    p_init.add_argument("--db", required=True)

    p_enqueue = sub.add_parser("enqueue")
    p_enqueue.add_argument("--db", required=True)
    p_enqueue.add_argument("--type", dest="task_type", required=True)
    p_enqueue.add_argument("--payload-json", required=True)
    p_enqueue.add_argument("--idempotency-key", required=True)
    p_enqueue.add_argument("--max-attempts", type=int, default=3)

    p_worker = sub.add_parser("worker")
    p_worker.add_argument("--db", required=True)
    p_worker.add_argument("--name", required=True)
    worker_mode = p_worker.add_mutually_exclusive_group()
    worker_mode.add_argument("--once", action="store_true")
    worker_mode.add_argument("--loops", type=int)

    p_submit = sub.add_parser("submit")
    p_submit.add_argument("--db", required=True)
    p_submit.add_argument("--id", dest="task_id", required=True)
    p_submit.add_argument("--owner", required=True)
    p_submit.add_argument("--token", type=int, required=True)
    p_submit.add_argument("--result-json", required=True)

    p_inspect = sub.add_parser("inspect")
    p_inspect.add_argument("--db", required=True)
    p_inspect.add_argument("--json", dest="json_output", action="store_true")

    p_requeue = sub.add_parser("requeue")
    p_requeue.add_argument("--db", required=True)
    p_requeue.add_argument("--id", dest="task_id", required=True)

    p_reap = sub.add_parser("reap")
    p_reap.add_argument("--db", required=True)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "init": cmd_init,
        "enqueue": cmd_enqueue,
        "worker": cmd_worker,
        "submit": cmd_submit,
        "inspect": cmd_inspect,
        "requeue": cmd_requeue,
        "reap": cmd_reap
    }
    try:
        return handlers[args.command](args)
    except CliError as exc:
        sys.stderr.write(exc.message + "\n")
        return exc.code
    except sqlite3.Error as exc:
        sys.stderr.write("ERROR: " + str(exc) + "\n")
        return 1
    except Exception as exc:
        sys.stderr.write("ERROR: " + type(exc).__name__ + ": " + str(exc) + "\n")
        return 1
