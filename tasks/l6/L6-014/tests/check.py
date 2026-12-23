import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time

WORKSPACE = None
BASE_ENV = None

REQUIRED_TASK_FIELDS = (
    "id",
    "type",
    "state",
    "attempts",
    "max_attempts",
    "lease_owner",
    "lease_until",
    "fencing_token",
    "result",
    "last_error",
)


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def make_env(now=None, lease_seconds=None):
    env = BASE_ENV.copy()
    env["PYTHONPATH"] = WORKSPACE + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("LEASEQ_NOW", None)
    env.pop("LEASEQ_LEASE_SECONDS", None)
    if now is not None:
        env["LEASEQ_NOW"] = str(int(now))
    if lease_seconds is not None:
        env["LEASEQ_LEASE_SECONDS"] = str(int(lease_seconds))
    return env


def cli_argv(args):
    return [sys.executable, "-m", "leaseq"] + [str(x) for x in args]


def run_cli(args, now=None, lease_seconds=None, timeout=20):
    return subprocess.run(
        cli_argv(args),
        cwd=WORKSPACE,
        env=make_env(now, lease_seconds),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def popen_cli(args, now=None, lease_seconds=None):
    return subprocess.Popen(
        cli_argv(args),
        cwd=WORKSPACE,
        env=make_env(now, lease_seconds),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def compact(res):
    return (
        f"exit={res.returncode}, "
        f"stdout={res.stdout!r}, stderr={res.stderr!r}"
    )


def stdout_represents_id(stdout, task_id):
    text = (stdout or "").strip()
    expected = str(task_id)
    if not text:
        return False
    if text == expected:
        return True

    try:
        value = json.loads(text)
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            return str(value) == expected
        if isinstance(value, dict):
            for key in ("id", "task_id"):
                if key in value and str(value[key]) == expected:
                    return True
    except Exception:
        pass

    pattern = r"(?<![A-Za-z0-9_])" + re.escape(expected) + r"(?![A-Za-z0-9_])"
    return re.search(pattern, text) is not None


def task_core(task):
    return {k: task.get(k) for k in REQUIRED_TASK_FIELDS}


def inspect_db(db, now=None, lease_seconds=None):
    res = run_cli(
        ["inspect", "--db", db, "--json"],
        now=now,
        lease_seconds=lease_seconds,
        timeout=25,
    )
    require(res.returncode == 0, f"inspect failed: {compact(res)}")
    try:
        data = json.loads(res.stdout)
    except Exception as exc:
        raise AssertionError(
            f"inspect stdout is not valid JSON: {exc}; stdout={res.stdout!r}"
        )

    require(isinstance(data, dict), f"inspect output must be an object: {data!r}")
    require("counts" in data and isinstance(data["counts"], dict),
            f"inspect missing counts object: {data!r}")
    require("tasks" in data and isinstance(data["tasks"], list),
            f"inspect missing tasks list: {data!r}")

    counts = data["counts"]
    for state in ("pending", "leased", "done", "dead"):
        require(state in counts, f"inspect counts missing {state!r}: {counts!r}")
        require(isinstance(counts[state], int) and counts[state] >= 0,
                f"counts.{state} must be nonnegative integer: {counts!r}")

    tasks = data["tasks"]
    for task in tasks:
        require(isinstance(task, dict), f"task entry is not an object: {task!r}")
        for field in REQUIRED_TASK_FIELDS:
            require(field in task, f"task missing field {field!r}: {task!r}")
        require(task["state"] in ("pending", "leased", "done", "dead"),
                f"invalid task state: {task!r}")
        require(isinstance(task["attempts"], int) and task["attempts"] >= 0,
                f"invalid attempts: {task!r}")
        require(isinstance(task["max_attempts"], int) and task["max_attempts"] >= 1,
                f"invalid max_attempts: {task!r}")
        require(isinstance(task["fencing_token"], int) and task["fencing_token"] >= 0,
                f"invalid fencing_token: {task!r}")

    actual_counts = {s: 0 for s in ("pending", "leased", "done", "dead")}
    for task in tasks:
        actual_counts[task["state"]] += 1
    require(counts["pending"] == actual_counts["pending"] and
            counts["leased"] == actual_counts["leased"] and
            counts["done"] == actual_counts["done"] and
            counts["dead"] == actual_counts["dead"],
            f"counts do not match task states: counts={counts!r}, actual={actual_counts!r}")

    ids = [task["id"] for task in tasks]
    if all(isinstance(x, int) and not isinstance(x, bool) for x in ids):
        expected_order = sorted(ids)
    elif all(isinstance(x, str) for x in ids):
        expected_order = sorted(ids)
    else:
        expected_order = sorted(ids, key=lambda x: str(x))
    require(ids == expected_order, f"tasks are not sorted by id ascending: {ids!r}")

    return data


def find_task(data, task_id):
    matches = [t for t in data["tasks"] if t["id"] == task_id]
    require(len(matches) == 1,
            f"expected exactly one task with id {task_id!r}, got {len(matches)}; data={data!r}")
    return matches[0]


def run_init(db):
    res = run_cli(["init", "--db", db])
    require(res.returncode == 0, f"init failed: {compact(res)}")
    require(os.path.exists(db), f"init did not create db file: {db}")


def fresh_db(base_dir, name):
    db = os.path.join(base_dir, name + ".db")
    run_init(db)
    data = inspect_db(db)
    require(len(data["tasks"]) == 0, f"fresh db has tasks: {data!r}")
    require(data["counts"] == {"pending": 0, "leased": 0, "done": 0, "dead": 0},
            f"fresh db counts not all zero: {data['counts']!r}")
    return db


def enqueue_new(db, task_type, payload, key, known_ids,
                max_attempts=None, now=None):
    args = [
        "enqueue",
        "--db", db,
        "--type", task_type,
        "--payload-json", json.dumps(payload, separators=(",", ":")),
        "--idempotency-key", key,
    ]
    if max_attempts is not None:
        args += ["--max-attempts", str(max_attempts)]

    res = run_cli(args, now=now)
    require(res.returncode == 0, f"enqueue failed: {compact(res)}")

    data = inspect_db(db)
    new_tasks = [t for t in data["tasks"] if t["id"] not in known_ids]
    require(len(new_tasks) == 1,
            f"enqueue must create exactly one task, new={len(new_tasks)}; data={data!r}")
    task_id = new_tasks[0]["id"]
    require(stdout_represents_id(res.stdout, task_id),
            f"enqueue stdout must identify new task id {task_id!r}: {res.stdout!r}")
    return task_id, data


def enqueue_existing(db, task_type, payload, key, expected_id, before_data,
                     max_attempts=None, now=None):
    args = [
        "enqueue",
        "--db", db,
        "--type", task_type,
        "--payload-json", json.dumps(payload, separators=(",", ":")),
        "--idempotency-key", key,
    ]
    if max_attempts is not None:
        args += ["--max-attempts", str(max_attempts)]

    res = run_cli(args, now=now)
    require(res.returncode == 0, f"idempotent enqueue failed: {compact(res)}")
    require(stdout_represents_id(res.stdout, expected_id),
            f"idempotent enqueue stdout must identify existing id {expected_id!r}: "
            f"{res.stdout!r}")

    after = inspect_db(db)
    require(len(after["tasks"]) == len(before_data["tasks"]),
            f"idempotent enqueue changed task count: before={len(before_data['tasks'])}, "
            f"after={len(after['tasks'])}")
    require(after["counts"] == before_data["counts"],
            f"idempotent enqueue changed counts: before={before_data['counts']!r}, "
            f"after={after['counts']!r}")
    before_task = find_task(before_data, expected_id)
    after_task = find_task(after, expected_id)
    require(task_core(after_task) == task_core(before_task),
            f"idempotent enqueue modified existing task: before={before_task!r}, "
            f"after={after_task!r}")
    return after


def assert_stale_result(res, context="submit"):
    require(res.returncode == 4,
            f"{context} stale submission must exit 4: {compact(res)}")
    lines = res.stderr.splitlines()
    require(len(lines) >= 1 and lines[0].startswith("STALE_LEASE:"),
            f"{context} stderr first line must start with STALE_LEASE:: {res.stderr!r}")


def run_worker_once(db, name, now=None, lease_seconds=None, timeout=20):
    return run_cli(
        ["worker", "--db", db, "--name", name, "--once"],
        now=now,
        lease_seconds=lease_seconds,
        timeout=timeout,
    )


def run_worker_loops(db, name, loops, now=None, lease_seconds=None, timeout=30):
    return run_cli(
        ["worker", "--db", db, "--name", name, "--loops", str(loops)],
        now=now,
        lease_seconds=lease_seconds,
        timeout=timeout,
    )


def phase_1(base_dir):
    db = fresh_db(base_dir, "phase1")
    known = set()

    id1, data1 = enqueue_new(
        db, "echo", {"n": 1}, "idem-key-1", known, now=10
    )
    known.add(id1)
    task1 = find_task(data1, id1)

    require(task1["state"] == "pending",
            f"new task must be pending: {task1!r}")
    require(task1["attempts"] == 0,
            f"new task attempts must be 0: {task1!r}")
    require(task1["fencing_token"] == 0,
            f"new task fencing_token must be 0: {task1!r}")
    require(task1["max_attempts"] == 3,
            f"default max_attempts must be 3: {task1!r}")
    require(task1["lease_owner"] is None and task1["lease_until"] is None,
            f"new task lease fields must be null: {task1!r}")
    require(task1["result"] is None and task1["last_error"] is None,
            f"new task result/last_error must be null: {task1!r}")

    snapshot = data1
    snapshot = enqueue_existing(
        db, "echo", {"n": 2}, "idem-key-1", id1, snapshot, now=11
    )
    snapshot = enqueue_existing(
        db, "echo", {"n": 3}, "idem-key-1", id1, snapshot, now=12
    )

    require(snapshot["counts"]["pending"] == 1,
            f"idempotent enqueue must keep pending=1: {snapshot['counts']!r}")
    require(len(snapshot["tasks"]) == 1,
            f"idempotent enqueue must keep one task: {snapshot!r}")


def phase_2(base_dir):
    db = fresh_db(base_dir, "phase2")
    known = set()

    flaky_id, _ = enqueue_new(
        db, "flaky", {"case": "flaky"}, "flaky-key", known,
        max_attempts=3, now=100
    )
    known.add(flaky_id)

    echo_payload = {"hello": "world", "n": 7}
    echo_id, _ = enqueue_new(
        db, "echo", echo_payload, "echo-key", known,
        max_attempts=3, now=100
    )
    known.add(echo_id)

    res = run_worker_loops(db, "w1", 3, now=100)
    require(res.returncode == 0,
            f"worker loops=3 must exit 0: {compact(res)}")

    data = inspect_db(db)
    flaky = find_task(data, flaky_id)
    echo = find_task(data, echo_id)

    require(flaky["state"] == "done",
            f"flaky task must be done: {flaky!r}")
    require(flaky["attempts"] == 2,
            f"flaky task attempts must be 2: {flaky!r}")
    require(flaky["result"] == {"attempts": 2},
            f"flaky result must be only attempts=2 object: {flaky!r}")

    require(echo["state"] == "done",
            f"echo task must be done: {echo!r}")
    require(echo["attempts"] == 1,
            f"echo task attempts must be 1: {echo!r}")
    require(echo["result"] == {"echo": echo_payload},
            f"echo result mismatch: {echo!r}")

    before = data
    enqueue_existing(
        db, "echo", {"changed": True}, "flaky-key", flaky_id,
        before, max_attempts=3, now=100
    )


def phase_3(base_dir):
    db = fresh_db(base_dir, "phase3")
    known = set()

    task_id, _ = enqueue_new(
        db, "crash_once", {"crash": 1}, "crash-once-key", known,
        max_attempts=3, now=1000
    )

    res = run_worker_once(db, "w1", now=1000)
    require(res.returncode == 17,
            f"crash_once first attempt must exit 17: {compact(res)}")

    data = inspect_db(db)
    task = find_task(data, task_id)
    require(task["state"] == "leased",
            f"crashed task must remain leased: {task!r}")
    require(task["lease_owner"] == "w1",
            f"crashed task lease_owner must be w1: {task!r}")
    require(task["fencing_token"] == 1,
            f"crashed task fencing_token must be 1: {task!r}")
    require(task["attempts"] == 1,
            f"crashed task attempts must be 1: {task!r}")
    require(task["lease_until"] == 1030,
            f"default lease must expire at 1030: {task!r}")


def phase_4(base_dir):
    db = fresh_db(base_dir, "phase4")
    known = set()

    task_id, _ = enqueue_new(
        db, "crash_once", {"phase": 4}, "phase4-key", known,
        max_attempts=3, now=1000
    )

    res = run_worker_once(db, "w1", now=1000)
    require(res.returncode == 17,
            f"phase4 initial crash_once must exit 17: {compact(res)}")

    before_no_takeover = inspect_db(db)
    before_task = find_task(before_no_takeover, task_id)

    res = run_worker_once(db, "w2", now=1029)
    require(res.returncode == 0,
            f"worker at now=1029 must exit 0: {compact(res)}")

    at_1029 = inspect_db(db)
    task_1029 = find_task(at_1029, task_id)
    require(task_1029["state"] == "leased" and
            task_1029["lease_owner"] == "w1",
            f"lease must not be reclaimed at now=1029: {task_1029!r}")
    require(task_core(task_1029) == task_core(before_task),
            f"no-op worker at now=1029 must not modify the task: "
            f"before={before_task!r}, after={task_1029!r}")

    res = run_worker_once(db, "w2", now=1031)
    require(res.returncode == 0,
            f"worker at now=1031 must exit 0: {compact(res)}")

    after_takeover = inspect_db(db)
    task_done = find_task(after_takeover, task_id)
    require(task_done["state"] == "done",
            f"reclaimed crash_once should succeed on attempt 2: {task_done!r}")
    require(task_done["attempts"] == 2,
            f"reclaimed task attempts must be 2: {task_done['attempts']!r}")
    require(task_done["fencing_token"] == 2,
            f"reclaimed task fencing_token must be 2: {task_done['fencing_token']!r}")

    result_before_stale = task_done["result"]
    snapshot = after_takeover

    stale = run_cli(
        [
            "submit",
            "--db", db,
            "--id", task_id,
            "--owner", "w1",
            "--token", "1",
            "--result-json", '{"ok":1}',
        ],
        now=1031,
    )
    assert_stale_result(stale, "phase4 old-owner submit")

    final_data = inspect_db(db)
    final_task = find_task(final_data, task_id)
    require(final_task["state"] == "done",
            f"stale submit changed state: {final_task!r}")
    require(final_task["result"] == result_before_stale,
            f"stale submit changed result: before={result_before_stale!r}, "
            f"after={final_task['result']!r}")
    require(task_core(final_task) == task_core(find_task(snapshot, task_id)),
            f"stale submit must not modify task: "
            f"before={find_task(snapshot, task_id)!r}, after={final_task!r}")


def phase_5(base_dir):
    db = fresh_db(base_dir, "phase5")
    known = set()

    fail_id, _ = enqueue_new(
        db, "fail", {"kind": "will-fail"}, "fail-key", known,
        max_attempts=2, now=2000
    )
    known.add(fail_id)

    # Enqueue the echo task one second later so created_at ordering
    # deterministically selects the failing task first.
    echo_payload = {"done": True}
    echo_id, _ = enqueue_new(
        db, "echo", echo_payload, "phase5-echo-key", known,
        max_attempts=3, now=2001
    )
    known.add(echo_id)

    res1 = run_worker_once(db, "w1", now=2010)
    require(res1.returncode == 0,
            f"first fail-attempt worker must exit 0: {compact(res1)}")

    mid = inspect_db(db)
    fail_mid = find_task(mid, fail_id)
    require(fail_mid["state"] == "pending",
            f"fail task after first attempt must be pending: {fail_mid!r}")
    require(fail_mid["attempts"] == 1,
            f"fail task after first attempt must have attempts=1: {fail_mid!r}")
    require(fail_mid["lease_owner"] is None and fail_mid["lease_until"] is None,
            f"failed task must release lease: {fail_mid!r}")
    require(fail_mid["last_error"],
            f"failed task must record last_error: {fail_mid!r}")

    res2 = run_worker_once(db, "w1", now=2010)
    require(res2.returncode == 0,
            f"second fail-attempt worker must exit 0: {compact(res2)}")

    after_dead = inspect_db(db)
    fail_dead = find_task(after_dead, fail_id)
    require(fail_dead["state"] == "dead",
            f"fail task must become dead after max attempts: {fail_dead!r}")
    require(fail_dead["attempts"] == 2,
            f"dead task attempts must be 2: {fail_dead!r}")
    require(fail_dead["last_error"],
            f"dead task must have nonempty last_error: {fail_dead!r}")

    # 生成一个 done 任务，用于验证 requeue 对非 dead 状态返回 2。
    res3 = run_worker_once(db, "w1", now=2010)
    require(res3.returncode == 0,
            f"echo worker must exit 0: {compact(res3)}")

    with_done = inspect_db(db)
    echo_done = find_task(with_done, echo_id)
    require(echo_done["state"] == "done",
            f"echo task must be done before requeue check: {echo_done!r}")
    require(echo_done["result"] == {"echo": echo_payload},
            f"echo result mismatch: {echo_done!r}")

    requeue = run_cli(
        ["requeue", "--db", db, "--id", fail_id], now=2010
    )
    require(requeue.returncode == 0,
            f"requeue dead task must exit 0: {compact(requeue)}")

    after_requeue = inspect_db(db)
    requeued = find_task(after_requeue, fail_id)
    require(requeued["state"] == "pending",
            f"requeued task must be pending: {requeued!r}")
    require(requeued["attempts"] == 0,
            f"requeued task attempts must reset to 0: {requeued!r}")
    require(requeued["result"] is None,
            f"requeued task result must be cleared: {requeued!r}")
    require(requeued["last_error"] is None,
            f"requeued task last_error must be cleared: {requeued!r}")
    require(requeued["lease_owner"] is None and requeued["lease_until"] is None,
            f"requeued task lease fields must be cleared: {requeued!r}")
    require(requeued["fencing_token"] == fail_dead["fencing_token"],
            f"requeue must not reset fencing_token: before={fail_dead['fencing_token']}, "
            f"after={requeued['fencing_token']}")

    echo_before_bad_requeue = find_task(after_requeue, echo_id)
    bad = run_cli(
        ["requeue", "--db", db, "--id", echo_id], now=2010
    )
    require(bad.returncode == 2,
            f"requeue done task must exit 2: {compact(bad)}")

    after_bad = inspect_db(db)
    echo_after_bad = find_task(after_bad, echo_id)
    require(task_core(echo_after_bad) == task_core(echo_before_bad_requeue),
            f"failed requeue must not modify done task: before={echo_before_bad_requeue!r}, "
            f"after={echo_after_bad!r}")


def phase_6(base_dir):
    db = fresh_db(base_dir, "phase6")
    known = set()
    expected_by_id = {}

    for index in range(80):
        payload = {"index": index, "marker": f"payload-{index}"}
        task_id, _ = enqueue_new(
            db, "echo", payload, f"concurrent-key-{index}", known,
            max_attempts=3, now=5000
        )
        known.add(task_id)
        expected_by_id[task_id] = payload

    timeout_deadline = time.time() + 40
    processes = [
        popen_cli(
            [
                "worker",
                "--db", db,
                "--name", f"w{n}",
                "--loops", "100",
            ],
            now=5000,
        )
        for n in range(1, 5)
    ]

    completed = []
    try:
        for proc in processes:
            remaining = max(0.1, timeout_deadline - time.time())
            try:
                out, err = proc.communicate(timeout=remaining)
            except subprocess.TimeoutExpired:
                for p in processes:
                    if p.poll() is None:
                        p.kill()
                for p in processes:
                    try:
                        p.communicate(timeout=5)
                    except Exception:
                        pass
                raise AssertionError("concurrent workers timed out")
            completed.append((proc.returncode, out, err))
    finally:
        for proc in processes:
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.communicate(timeout=5)
                except Exception:
                    pass

    for index, (returncode, stdout, stderr) in enumerate(completed, start=1):
        require(returncode == 0,
                f"concurrent worker w{index} exited {returncode}: "
                f"stdout={stdout!r}, stderr={stderr!r}")
        require("Traceback" not in stderr,
                f"concurrent worker w{index} stderr contains Traceback: {stderr!r}")
        require("database is locked" not in stderr.lower(),
                f"concurrent worker w{index} hit database lock: {stderr!r}")

    data = inspect_db(db)
    require(data["counts"]["done"] == 80,
            f"expected done=80 after concurrency, got {data['counts']!r}")
    require(data["counts"]["pending"] == 0 and
            data["counts"]["leased"] == 0 and
            data["counts"]["dead"] == 0,
            f"unexpected non-done counts after concurrency: {data['counts']!r}")
    require(len(data["tasks"]) == 80,
            f"expected 80 tasks, got {len(data['tasks'])}")

    ids = [task["id"] for task in data["tasks"]]
    require(len(ids) == len(set(ids)),
            f"duplicate task ids found: {ids!r}")

    for task in data["tasks"]:
        require(task["id"] in expected_by_id,
                f"unexpected task in inspect: {task!r}")
        require(task["state"] == "done",
                f"concurrent task not done: {task!r}")
        require(task["attempts"] == 1,
                f"each concurrent echo task must be attempted once: {task!r}")
        require(task["fencing_token"] == 1,
                f"each concurrent echo task must have fencing_token=1: {task!r}")
        require(task["lease_owner"] is None and task["lease_until"] is None,
                f"done task must have cleared lease fields: {task!r}")
        expected_payload = expected_by_id[task["id"]]
        require(task["result"] == {"echo": expected_payload},
                f"echo result mismatch for id {task['id']!r}: "
                f"expected={{'echo': {expected_payload!r}}}, got={task['result']!r}")

    # 稳定数据库上重复 inspect 输出字节应一致。
    inspect1 = run_cli(["inspect", "--db", db, "--json"], now=5000)
    inspect2 = run_cli(["inspect", "--db", db, "--json"], now=5000)
    require(inspect1.returncode == 0 and inspect2.returncode == 0,
            f"repeated inspect failed: {compact(inspect1)} / {compact(inspect2)}")
    require(inspect1.stdout == inspect2.stdout,
            "repeated inspect output is not byte-identical")


def phase_7(base_dir):
    db = fresh_db(base_dir, "phase7")
    known = set()

    task_id, _ = enqueue_new(
        db, "crash_once", {"phase": 7}, "phase7-key", known,
        max_attempts=3, now=3000
    )

    crash = run_worker_once(db, "w1", now=3000)
    require(crash.returncode == 17,
            f"phase7 crash_once must exit 17: {compact(crash)}")

    before_reap = inspect_db(db)
    before_task = find_task(before_reap, task_id)
    require(before_task["state"] == "leased" and
            before_task["lease_owner"] == "w1",
            f"task must be leased by w1 before reap: {before_task!r}")

    reap = run_cli(["reap", "--db", db], now=3031)
    require(reap.returncode == 0,
            f"reap must exit 0: {compact(reap)}")

    after_reap = inspect_db(db)
    reaped = find_task(after_reap, task_id)
    require(reaped["state"] == "pending",
            f"reap must set expired task pending: {reaped!r}")
    require(reaped["lease_owner"] is None and reaped["lease_until"] is None,
            f"reap must clear lease owner/until: {reaped!r}")
    require(reaped["fencing_token"] == 1,
            f"reap must preserve fencing_token=1: {reaped!r}")
    require(reaped["attempts"] == 1,
            f"reap must preserve attempts=1: {reaped!r}")

    takeover = run_worker_once(db, "w2", now=3031)
    require(takeover.returncode == 0,
            f"w2 takeover after reap must exit 0: {compact(takeover)}")

    final = inspect_db(db)
    done = find_task(final, task_id)
    require(done["state"] == "done",
            f"reclaimed crash_once must be done on second attempt: {done!r}")
    require(done["attempts"] == 2,
            f"reclaimed crash_once attempts must be 2: {done!r}")
    require(done["fencing_token"] == 2,
            f"reclaimed crash_once fencing_token must be 2: {done!r}")


def extra_configuration_and_busy_timeout(base_dir):
    db = fresh_db(base_dir, "config")

    conn = sqlite3.connect(db)
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        conn.close()
    require(str(mode).lower() == "wal",
            f"database journal_mode must be WAL, got {mode!r}")

    # 持有写锁约 4.6 秒；busy_timeout 少于 5000ms 的实现会提前失败。
    locker = sqlite3.connect(db, isolation_level=None)
    proc = None
    try:
        locker.execute("BEGIN IMMEDIATE")
        proc = popen_cli(
            [
                "enqueue",
                "--db", db,
                "--type", "echo",
                "--payload-json", '{"lock":"wait"}',
                "--idempotency-key", "busy-timeout-key",
            ],
            now=50,
        )

        deadline = time.time() + 4.6
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            time.sleep(0.05)

        exited_before_release = proc.poll() is not None
        locker.execute("ROLLBACK")
        locker.close()
        locker = None

        out, err = proc.communicate(timeout=15)
        returncode = proc.returncode
        proc = None

        require(not exited_before_release,
                f"enqueue exited before a 4.6s write lock was released; "
                f"busy_timeout is too small or write did not wait: "
                f"exit={returncode}, stdout={out!r}, stderr={err!r}")
        require(returncode == 0,
                f"enqueue under held lock failed after release: "
                f"exit={returncode}, stdout={out!r}, stderr={err!r}")
    finally:
        if locker is not None:
            try:
                locker.execute("ROLLBACK")
            except Exception:
                pass
            try:
                locker.close()
            except Exception:
                pass
        if proc is not None and proc.poll() is None:
            proc.kill()
            try:
                proc.communicate(timeout=5)
            except Exception:
                pass

    data = inspect_db(db)
    require(len(data["tasks"]) == 1 and data["counts"]["pending"] == 1,
            f"enqueue after lock wait did not persist exactly one pending task: {data!r}")


def extra_validation(base_dir):
    db = fresh_db(base_dir, "validation")

    bad = run_cli(
        [
            "enqueue",
            "--db", db,
            "--type", "echo",
            "--payload-json", '{"x":1}',
            "--idempotency-key", "bad-max",
            "--max-attempts", "0",
        ]
    )
    require(bad.returncode == 2,
            f"max-attempts=0 must exit 2: {compact(bad)}")

    after_bad = inspect_db(db)
    require(len(after_bad["tasks"]) == 0 and
            after_bad["counts"]["pending"] == 0,
            f"invalid enqueue must not create a task: {after_bad!r}")

    known = set()
    task_id, data = enqueue_new(
        db, "echo", {"x": 1}, "min-max-key", known,
        max_attempts=1, now=40
    )
    task = find_task(data, task_id)
    require(task["max_attempts"] == 1,
            f"max_attempts=1 must be accepted and stored: {task!r}")


def extra_submit_conditions(base_dir):
    db = fresh_db(base_dir, "submit-conditions")
    known = set()

    task_id, _ = enqueue_new(
        db, "crash", {"submit": "manual"}, "manual-submit-key", known,
        max_attempts=3, now=9000
    )

    crash = run_worker_once(db, "w1", now=9000)
    require(crash.returncode == 17,
            f"crash task must exit 17: {compact(crash)}")

    leased = inspect_db(db)
    leased_task = find_task(leased, task_id)
    require(leased_task["state"] == "leased" and
            leased_task["lease_owner"] == "w1" and
            leased_task["fencing_token"] == 1,
            f"unexpected leased state before submit: {leased_task!r}")

    wrong_owner = run_cli(
        [
            "submit",
            "--db", db,
            "--id", task_id,
            "--owner", "other",
            "--token", "1",
            "--result-json", '{"attempt":"wrong-owner"}',
        ],
        now=9001,
    )
    assert_stale_result(wrong_owner, "wrong-owner submit")

    after_wrong_owner = inspect_db(db)
    require(task_core(find_task(after_wrong_owner, task_id)) == task_core(leased_task),
            f"wrong-owner submit modified task: "
            f"before={leased_task!r}, after={find_task(after_wrong_owner, task_id)!r}")

    wrong_token = run_cli(
        [
            "submit",
            "--db", db,
            "--id", task_id,
            "--owner", "w1",
            "--token", "2",
            "--result-json", '{"attempt":"wrong-token"}',
        ],
        now=9001,
    )
    assert_stale_result(wrong_token, "wrong-token submit")

    after_wrong_token = inspect_db(db)
    require(task_core(find_task(after_wrong_token, task_id)) == task_core(leased_task),
            f"wrong-token submit modified task: "
            f"before={leased_task!r}, after={find_task(after_wrong_token, task_id)!r}")

    correct_result = {"manual": True, "value": 42}
    success = run_cli(
        [
            "submit",
            "--db", db,
            "--id", task_id,
            "--owner", "w1",
            "--token", "1",
            "--result-json", json.dumps(correct_result, separators=(",", ":")),
        ],
        now=9002,
    )
    require(success.returncode == 0,
            f"valid conditional submit must exit 0: {compact(success)}")

    done_data = inspect_db(db)
    done_task = find_task(done_data, task_id)
    require(done_task["state"] == "done",
            f"valid submit must set done: {done_task!r}")
    require(done_task["result"] == correct_result,
            f"valid submit result mismatch: {done_task!r}")
    require(done_task["lease_owner"] is None and done_task["lease_until"] is None,
            f"valid submit must clear lease fields: {done_task!r}")
    require(done_task["attempts"] == 1 and done_task["fencing_token"] == 1,
            f"valid submit changed attempts/token unexpectedly: {done_task!r}")

    done_snapshot = done_task
    late = run_cli(
        [
            "submit",
            "--db", db,
            "--id", task_id,
            "--owner", "w1",
            "--token", "1",
            "--result-json", '{"overwrite":true}',
        ],
        now=9003,
    )
    assert_stale_result(late, "post-done submit")

    final = inspect_db(db)
    final_task = find_task(final, task_id)
    require(task_core(final_task) == task_core(done_snapshot),
            f"post-done stale submit modified task: "
            f"before={done_snapshot!r}, after={final_task!r}")


def extra_lease_override(base_dir):
    db = fresh_db(base_dir, "lease-override")
    known = set()

    task_id, _ = enqueue_new(
        db, "crash", {"lease": "override"}, "lease-override-key", known,
        max_attempts=3, now=7000
    )

    crash = run_worker_once(db, "w1", now=7000, lease_seconds=5)
    require(crash.returncode == 17,
            f"crash task under lease override must exit 17: {compact(crash)}")

    data = inspect_db(db)
    task = find_task(data, task_id)
    require(task["lease_until"] == 7005,
            f"LEASEQ_LEASE_SECONDS=5 must set lease_until=7005: {task!r}")


def extra_max_attempts_reclaim_dead(base_dir):
    db = fresh_db(base_dir, "max-attempts-dead")
    known = set()

    task_id, _ = enqueue_new(
        db, "crash", {"max": 1}, "max-one-key", known,
        max_attempts=1, now=8000
    )

    crash = run_worker_once(db, "w1", now=8000)
    require(crash.returncode == 17,
            f"max_attempts=1 crash must exit 17: {compact(crash)}")

    # 租约在 8030 到期；领取事务先回收，再发现 attempts >= max_attempts，转为 dead。
    worker_after_expiry = run_worker_once(db, "w2", now=8031)
    require(worker_after_expiry.returncode == 0,
            f"worker converting exhausted task to dead must exit 0: "
            f"{compact(worker_after_expiry)}")

    data = inspect_db(db)
    task = find_task(data, task_id)
    require(task["state"] == "dead",
            f"exhausted reclaimed task must become dead: {task!r}")
    require(task["attempts"] == 1,
            f"exhausted task attempts must remain 1: {task!r}")
    require(task["lease_owner"] is None and task["lease_until"] is None,
            f"dead task must not retain lease: {task!r}")
    require(task["last_error"] and "MAX_ATTEMPTS" in str(task["last_error"]),
            f"exhausted task last_error must record MAX_ATTEMPTS: {task!r}")


def extra_reap_boundary(base_dir):
    db = fresh_db(base_dir, "reap-boundary")
    known = set()

    task_id, _ = enqueue_new(
        db, "crash_once", {"boundary": True}, "reap-boundary-key", known,
        max_attempts=3, now=4000
    )

    crash = run_worker_once(db, "w1", now=4000)
    require(crash.returncode == 17,
            f"boundary crash_once must exit 17: {compact(crash)}")

    before = inspect_db(db)
    require(find_task(before, task_id)["lease_until"] == 4030,
            f"expected lease_until=4030: {find_task(before, task_id)!r}")

    reap_early = run_cli(["reap", "--db", db], now=4029)
    require(reap_early.returncode == 0,
            f"early reap must exit 0: {compact(reap_early)}")
    still = inspect_db(db)
    still_task = find_task(still, task_id)
    require(still_task["state"] == "leased",
            f"reap at now=4029 must not reclaim lease expiring at 4030: {still_task!r}")

    reap_exact = run_cli(["reap", "--db", db], now=4030)
    require(reap_exact.returncode == 0,
            f"reap at exact expiry must exit 0: {compact(reap_exact)}")
    exact = inspect_db(db)
    exact_task = find_task(exact, task_id)
    require(exact_task["state"] == "pending",
            f"lease_until <= now must reclaim at equality: {exact_task!r}")
    require(exact_task["lease_owner"] is None and
            exact_task["lease_until"] is None,
            f"boundary reap must clear lease fields: {exact_task!r}")


def extra_concurrent_idempotent_enqueue(base_dir):
    db = fresh_db(base_dir, "concurrent-idempotent")

    processes = []
    for index in range(6):
        processes.append(
            popen_cli(
                [
                    "enqueue",
                    "--db", db,
                    "--type", "echo",
                    "--payload-json", json.dumps({"worker": index}),
                    "--idempotency-key", "same-concurrent-key",
                ],
                now=12000,
            )
        )

    results = []
    deadline = time.time() + 30
    try:
        for proc in processes:
            remaining = max(0.1, deadline - time.time())
            try:
                out, err = proc.communicate(timeout=remaining)
            except subprocess.TimeoutExpired:
                for p in processes:
                    if p.poll() is None:
                        p.kill()
                for p in processes:
                    try:
                        p.communicate(timeout=5)
                    except Exception:
                        pass
                raise AssertionError("concurrent idempotent enqueue timed out")
            results.append((proc.returncode, out, err))
    finally:
        for proc in processes:
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.communicate(timeout=5)
                except Exception:
                    pass

    for index, (returncode, out, err) in enumerate(results):
        require(returncode == 0,
                f"concurrent enqueue #{index} exited {returncode}: "
                f"stdout={out!r}, stderr={err!r}")
        require("Traceback" not in err,
                f"concurrent enqueue #{index} stderr contains Traceback: {err!r}")
        require("database is locked" not in err.lower(),
                f"concurrent enqueue #{index} hit database lock: {err!r}")

    data = inspect_db(db)
    require(len(data["tasks"]) == 1 and data["counts"]["pending"] == 1,
            f"concurrent same-key enqueue must create exactly one task: {data!r}")

    task_id = data["tasks"][0]["id"]
    for index, (_, out, _) in enumerate(results):
        require(stdout_represents_id(out, task_id),
                f"concurrent enqueue #{index} stdout does not identify id {task_id!r}: "
                f"{out!r}")


def main():
    global WORKSPACE, BASE_ENV

    checks = []
    failures = []

    def run_check(name, fn):
        try:
            fn()
            checks.append({"name": name, "pass": True})
        except Exception as exc:
            checks.append({"name": name, "pass": False})
            failures.append(f"{name}: {type(exc).__name__}: {exc}")

    if len(sys.argv) != 2:
        checks.append({"name": "command-line argument", "pass": False})
        failures.append(f"usage: {sys.argv[0]} <workspace_dir>")
    else:
        WORKSPACE = os.path.abspath(sys.argv[1])
        if not os.path.isdir(WORKSPACE):
            checks.append({"name": "workspace directory", "pass": False})
            failures.append(f"workspace_dir is not a directory: {WORKSPACE!r}")
        else:
            BASE_ENV = os.environ.copy()

            with tempfile.TemporaryDirectory(prefix="leaseq-acceptance-") as tmp_dir:
                stages = [
                    ("阶段1：幂等入队", lambda: phase_1(tmp_dir)),
                    ("阶段2：重试与成功", lambda: phase_2(tmp_dir)),
                    ("阶段3：崩溃与租约", lambda: phase_3(tmp_dir)),
                    ("阶段4：过期接管与 fencing", lambda: phase_4(tmp_dir)),
                    ("阶段5：死信与 requeue", lambda: phase_5(tmp_dir)),
                    ("阶段6：多 worker 并发", lambda: phase_6(tmp_dir)),
                    ("阶段7：显式 reap", lambda: phase_7(tmp_dir)),
                    ("补充：非法 max_attempts 校验", lambda: extra_validation(tmp_dir)),
                    ("补充：submit 条件提交与拒绝", lambda: extra_submit_conditions(tmp_dir)),
                    ("补充：LEASEQ_LEASE_SECONDS 覆盖", lambda: extra_lease_override(tmp_dir)),
                    ("补充：MAX_ATTEMPTS 回收转 dead",
                     lambda: extra_max_attempts_reclaim_dead(tmp_dir)),
                    ("补充：reap 到期边界 <=", lambda: extra_reap_boundary(tmp_dir)),
                    ("补充：WAL 与 busy_timeout", lambda: extra_configuration_and_busy_timeout(tmp_dir)),
                    ("补充：并发同 key 幂等入队",
                     lambda: extra_concurrent_idempotent_enqueue(tmp_dir)),
                ]
                for name, fn in stages:
                    run_check(name, fn)

    ok = len(failures) == 0 and all(item["pass"] for item in checks)
    print(json.dumps({
        "pass": ok,
        "checks": checks,
        "failures": failures,
    }, ensure_ascii=False, separators=(",", ":")))
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        # 最后一道保护：任何未捕获异常也必须输出合法 JSON。
        result = {
            "pass": False,
            "checks": [{"name": "uncaught harness exception", "pass": False}],
            "failures": [f"{type(exc).__name__}: {exc}"],
        }
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        sys.exit(1)
