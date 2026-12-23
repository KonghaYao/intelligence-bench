import json
import os
import re
import subprocess
import sys
import tempfile
import traceback


MARKER = "__SAGA_CHECK_RESULT__"
SAGA_ID = "saga-001"
VALID_STATUSES = {
    "completed",
    "compensated",
    "compensation_failed",
    "manual_review",
}
REQUIRED_REPORT_KEYS = {
    "saga_id",
    "status",
    "completed_steps",
    "attempts",
    "queries",
    "compensations",
    "manual_review",
}


HARNESS_SOURCE = r'''
import sys
import json
import traceback

MARKER = "__SAGA_CHECK_RESULT__"
SAGA = {"saga_id": "saga-001", "id": "saga-001", "order_id": "ORD-1"}
_ABSENT = object()
_DEFAULT = object()


def emit(obj):
    sys.stdout.write(MARKER + json.dumps(obj, sort_keys=True, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    scenario = sys.argv[1]

    try:
        import saga_coordinator
        execute_saga = saga_coordinator.execute_saga
    except BaseException as exc:
        emit({
            "kind": "import_error",
            "error": repr(exc),
            "traceback": traceback.format_exc(),
        })
        return

    logs = {
        "actions": [],
        "queries": [],
        "compensations": [],
    }
    counts = {}

    def make_action(name, responder):
        key = "a:" + name

        def action():
            logs["actions"].append({"step": name})
            n = counts.get(key, 0) + 1
            counts[key] = n
            return responder(n)

        return action

    def make_compensate(name, responder):
        key = "c:" + name

        def compensate(payload):
            logs["compensations"].append({"step": name, "payload": payload})
            n = counts.get(key, 0) + 1
            counts[key] = n
            return responder(n, payload)

        return compensate

    def make_query(name, responder):
        key = "q:" + name

        def query(token):
            logs["queries"].append({"step": name, "token": token})
            n = counts.get(key, 0) + 1
            counts[key] = n
            return responder(n, token)

        return query

    def make_step(name, action_responder, compensate_responder=None, query_responder=_ABSENT):
        if compensate_responder is None:
            compensate_responder = lambda n, p: {"status": "ok"}
        step = {
            "name": name,
            "action": make_action(name, action_responder),
            "compensate": make_compensate(name, compensate_responder),
        }
        if query_responder is not _ABSENT:
            step["query"] = make_query(name, query_responder)
        return step

    max_attempts = _DEFAULT
    positional_max = False
    steps = None

    try:
        if scenario == "all_success":
            steps = [
                make_step("reserve", lambda n: {"status": "ok", "payload": "reserve-payload"}),
                make_step("charge", lambda n: {"status": "ok", "payload": "charge-payload"}),
                make_step("ship", lambda n: {"status": "ok", "payload": "ship-payload"}),
            ]

        elif scenario == "transient_retry":
            steps = [
                make_step("reserve", lambda n: {"status": "ok", "payload": "reserve-payload"}),
                make_step(
                    "charge",
                    lambda n: (
                        {"status": "transient", "error": "try again"}
                        if n == 1
                        else {"status": "ok", "payload": "charge-payload"}
                    ),
                ),
                make_step("ship", lambda n: {"status": "ok", "payload": "ship-payload"}),
            ]

        elif scenario == "permanent_compensate":
            steps = [
                make_step("reserve", lambda n: {"status": "ok", "payload": "reserve-payload"}),
                make_step("charge", lambda n: {"status": "ok", "payload": "charge-payload"}),
                make_step("ship", lambda n: {"status": "permanent", "error": "rejected"}),
            ]

        elif scenario == "unknown_committed":
            steps = [
                make_step("reserve", lambda n: {"status": "ok", "payload": "reserve-payload"}),
                make_step(
                    "charge",
                    lambda n: {"status": "unknown", "token": "tok-B"},
                    query_responder=lambda n, t: {
                        "status": "ok",
                        "committed": True,
                        "payload": "B-committed",
                    },
                ),
                make_step("ship", lambda n: {"status": "ok", "payload": "ship-payload"}),
            ]

        elif scenario == "unknown_false_retry":
            steps = [
                make_step("reserve", lambda n: {"status": "ok", "payload": "reserve-payload"}),
                make_step(
                    "charge",
                    lambda n: (
                        {"status": "unknown", "token": "tok-1"}
                        if n == 1
                        else {"status": "ok", "payload": "B-ok"}
                    ),
                    query_responder=lambda n, t: {
                        "status": "ok",
                        "committed": False,
                    },
                ),
                make_step("ship", lambda n: {"status": "ok", "payload": "ship-payload"}),
            ]

        elif scenario == "unknown_no_query":
            steps = [
                make_step("reserve", lambda n: {"status": "ok", "payload": "reserve-payload"}),
                make_step("charge", lambda n: {"status": "unknown", "token": "tok-B"}),
                make_step("ship", lambda n: {"status": "ok", "payload": "ship-payload"}),
            ]

        elif scenario == "query_failed":
            steps = [
                make_step("reserve", lambda n: {"status": "ok", "payload": "reserve-payload"}),
                make_step(
                    "charge",
                    lambda n: {"status": "unknown", "token": "tok-B"},
                    query_responder=lambda n, t: {"status": "failed", "error": "lookup down"},
                ),
                make_step("ship", lambda n: {"status": "ok", "payload": "ship-payload"}),
            ]

        elif scenario == "unknown_exhausted":
            steps = [
                make_step("reserve", lambda n: {"status": "ok", "payload": "reserve-payload"}),
                make_step(
                    "charge",
                    lambda n: {"status": "unknown", "token": "tok-%d" % n},
                    query_responder=lambda n, t: {
                        "status": "ok",
                        "committed": False,
                    },
                ),
                make_step("ship", lambda n: {"status": "ok", "payload": "ship-payload"}),
            ]

        elif scenario == "query_exception":
            def bad_query(n, t):
                raise RuntimeError("query exploded")

            steps = [
                make_step("reserve", lambda n: {"status": "ok", "payload": "reserve-payload"}),
                make_step(
                    "charge",
                    lambda n: {"status": "unknown", "token": "tok-B"},
                    query_responder=bad_query,
                ),
                make_step("ship", lambda n: {"status": "ok", "payload": "ship-payload"}),
            ]

        elif scenario == "comp_retry_and_already":
            steps = [
                make_step(
                    "reserve",
                    lambda n: {"status": "ok", "payload": "reserve-payload"},
                    compensate_responder=lambda n, p: {"status": "already_compensated"},
                ),
                make_step(
                    "charge",
                    lambda n: {"status": "ok", "payload": "charge-payload"},
                    compensate_responder=lambda n, p: (
                        {"status": "transient", "error": "temporary"}
                        if n == 1
                        else {"status": "ok"}
                    ),
                ),
                make_step("ship", lambda n: {"status": "permanent", "error": "rejected"}),
            ]

        elif scenario == "comp_failure_continue":
            steps = [
                make_step(
                    "reserve",
                    lambda n: {"status": "ok", "payload": "reserve-payload"},
                    compensate_responder=lambda n, p: {"status": "ok"},
                ),
                make_step(
                    "charge",
                    lambda n: {"status": "ok", "payload": "charge-payload"},
                    compensate_responder=lambda n, p: {"status": "permanent", "error": "cannot undo"},
                ),
                make_step("ship", lambda n: {"status": "permanent", "error": "rejected"}),
            ]

        elif scenario == "action_exception_exhaust":
            def bad_action():
                raise RuntimeError("action exploded")

            steps = [
                {
                    "name": "reserve",
                    "action": make_action(
                        "reserve",
                        lambda n: (_ for _ in ()).throw(RuntimeError("action exploded")),
                    ),
                    "compensate": make_compensate("reserve", lambda n, p: {"status": "ok"}),
                }
            ]

        elif scenario == "compensate_exception_continue":
            def bad_comp(n, p):
                raise RuntimeError("compensate exploded")

            steps = [
                make_step(
                    "reserve",
                    lambda n: {"status": "ok", "payload": "reserve-payload"},
                    compensate_responder=lambda n, p: {"status": "ok"},
                ),
                make_step(
                    "charge",
                    lambda n: {"status": "ok", "payload": "charge-payload"},
                    compensate_responder=bad_comp,
                ),
                make_step("ship", lambda n: {"status": "permanent", "error": "rejected"}),
            ]

        elif scenario == "max_attempts_one":
            steps = [
                make_step("reserve", lambda n: {"status": "ok", "payload": "reserve-payload"}),
                make_step("charge", lambda n: {"status": "transient", "error": "always"}),
                make_step("ship", lambda n: {"status": "ok", "payload": "ship-payload"}),
            ]
            max_attempts = 1
            positional_max = True

        elif scenario == "max_attempts_three":
            steps = [
                make_step("reserve", lambda n: {"status": "ok", "payload": "reserve-payload"}),
                make_step(
                    "charge",
                    lambda n: (
                        {"status": "transient", "error": "again"}
                        if n < 3
                        else {"status": "ok", "payload": "charge-payload"}
                    ),
                ),
                make_step("ship", lambda n: {"status": "ok", "payload": "ship-payload"}),
            ]
            max_attempts = 3

        elif scenario == "unknown_committed_then_failure":
            steps = [
                make_step("reserve", lambda n: {"status": "ok", "payload": "reserve-payload"}),
                make_step(
                    "charge",
                    lambda n: {"status": "unknown", "token": "tok-B"},
                    query_responder=lambda n, t: {
                        "status": "ok",
                        "committed": True,
                        "payload": "Bq",
                    },
                ),
                make_step("ship", lambda n: {"status": "permanent", "error": "rejected"}),
            ]

        elif scenario == "unknown_false_then_failure":
            steps = [
                make_step("reserve", lambda n: {"status": "ok", "payload": "reserve-payload"}),
                make_step(
                    "charge",
                    lambda n: (
                        {"status": "unknown", "token": "tok-1"}
                        if n == 1
                        else {"status": "ok", "payload": "Bsecond"}
                    ),
                    query_responder=lambda n, t: {
                        "status": "ok",
                        "committed": False,
                    },
                ),
                make_step("ship", lambda n: {"status": "permanent", "error": "rejected"}),
            ]

        else:
            emit({"kind": "harness_error", "error": "unknown scenario: " + scenario})
            return

        if max_attempts is _DEFAULT:
            report = execute_saga(SAGA, steps)
        elif positional_max:
            report = execute_saga(SAGA, steps, max_attempts)
        else:
            report = execute_saga(SAGA, steps, max_attempts=max_attempts)

        emit({
            "kind": "ok",
            "report": report,
            "logs": logs,
        })
    except BaseException as exc:
        emit({
            "kind": "execute_exception",
            "error": repr(exc),
            "traceback": traceback.format_exc(),
        })


if __name__ == "__main__":
    main()
'''


def ensure(condition, message):
    if not condition:
        raise AssertionError(message)


def main():
    checks = []
    failures = []

    def add_check(name, func):
        try:
            func()
            checks.append({"name": name, "pass": True})
        except BaseException as exc:
            checks.append({"name": name, "pass": False})
            failures.append(name + ": " + str(exc))

    if len(sys.argv) != 2:
        summary = {
            "pass": False,
            "checks": [],
            "failures": ["usage: python3 check.py <workspace_dir>"],
        }
        print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
        return 1

    workspace = os.path.abspath(sys.argv[1])
    if not os.path.isdir(workspace):
        summary = {
            "pass": False,
            "checks": [],
            "failures": ["workspace directory does not exist: " + workspace],
        }
        print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
        return 1

    with tempfile.TemporaryDirectory(prefix="saga_coordinator_check_") as temp_dir:
        harness_path = os.path.join(temp_dir, "harness.py")
        with open(harness_path, "w", encoding="utf-8") as fh:
            fh.write(HARNESS_SOURCE)

        env = os.environ.copy()
        env["PYTHONPATH"] = workspace
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        scenario_cache = {}

        def run_scenario(name, force=False, timeout=15):
            if not force and name in scenario_cache:
                return scenario_cache[name]
            try:
                proc = subprocess.run(
                    [sys.executable, "-B", harness_path, name],
                    cwd=workspace,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired:
                result = {
                    "kind": "runner_error",
                    "error": "scenario timed out: " + name,
                }
                if not force:
                    scenario_cache[name] = result
                return result
            except BaseException as exc:
                result = {
                    "kind": "runner_error",
                    "error": "failed to run scenario %s: %r" % (name, exc),
                }
                if not force:
                    scenario_cache[name] = result
                return result

            parsed = None
            for line in reversed(proc.stdout.splitlines()):
                if line.startswith(MARKER):
                    try:
                        parsed = json.loads(line[len(MARKER):])
                    except BaseException as exc:
                        parsed = {
                            "kind": "runner_error",
                            "error": "invalid harness JSON: %r" % exc,
                        }
                    break

            if proc.returncode != 0:
                details = (proc.stderr or proc.stdout or "")[-1000:]
                result = {
                    "kind": "runner_error",
                    "error": "child exit code %d for %s: %s"
                             % (proc.returncode, name, details),
                }
            elif parsed is None:
                details = (proc.stderr or proc.stdout or "")[-1000:]
                result = {
                    "kind": "runner_error",
                    "error": "no harness result for %s: %s" % (name, details),
                }
            else:
                result = parsed

            if not force:
                scenario_cache[name] = result
            return result

        def validate_common(result):
            ensure(isinstance(result, dict), "scenario result is not a dict")
            kind = result.get("kind")
            if kind == "import_error":
                raise AssertionError(
                    "cannot import saga_coordinator: %s"
                    % result.get("error", "unknown import error")
                )
            if kind == "execute_exception":
                raise AssertionError(
                    "execute_saga raised instead of returning a report: %s"
                    % result.get("error", "unknown exception")
                )
            if kind == "runner_error":
                raise AssertionError(result.get("error", "scenario runner failed"))
            if kind == "harness_error":
                raise AssertionError(result.get("error", "harness error"))
            ensure(kind == "ok", "unexpected scenario result kind: %r" % kind)

            report = result.get("report")
            logs = result.get("logs")
            ensure(isinstance(report, dict), "execute_saga result must be a dict")
            ensure(isinstance(logs, dict), "internal call log missing")

            missing = REQUIRED_REPORT_KEYS - set(report.keys())
            ensure(not missing, "report missing keys: %s" % sorted(missing))
            ensure(report["saga_id"] == SAGA_ID,
                   "saga_id mismatch: %r" % (report["saga_id"],))
            ensure(report["status"] in VALID_STATUSES,
                   "invalid status: %r" % (report["status"],))

            completed_steps = report["completed_steps"]
            ensure(isinstance(completed_steps, list),
                   "completed_steps must be a list")
            ensure(all(isinstance(x, str) for x in completed_steps),
                   "completed_steps must contain step names as strings")

            for list_name in ("attempts", "queries", "compensations"):
                ensure(isinstance(report[list_name], list),
                       "%s must be a list" % list_name)

            for idx, rec in enumerate(report["attempts"]):
                ensure(isinstance(rec, dict),
                       "attempts[%d] must be a dict" % idx)
                for key in ("step", "attempt", "outcome"):
                    ensure(key in rec,
                           "attempts[%d] missing key %s" % (idx, key))
                ensure(isinstance(rec["step"], str) and rec["step"],
                       "attempts[%d].step must be a nonempty string" % idx)
                ensure(isinstance(rec["attempt"], int)
                       and not isinstance(rec["attempt"], bool)
                       and rec["attempt"] >= 1,
                       "attempts[%d].attempt must be a positive integer" % idx)
                ensure(isinstance(rec["outcome"], str),
                       "attempts[%d].outcome must be a string" % idx)

            for idx, rec in enumerate(report["queries"]):
                ensure(isinstance(rec, dict),
                       "queries[%d] must be a dict" % idx)
                for key in ("step", "attempt", "outcome", "committed"):
                    ensure(key in rec,
                           "queries[%d] missing key %s" % (idx, key))
                ensure(isinstance(rec["step"], str) and rec["step"],
                       "queries[%d].step must be a nonempty string" % idx)
                ensure(isinstance(rec["attempt"], int)
                       and not isinstance(rec["attempt"], bool)
                       and rec["attempt"] >= 1,
                       "queries[%d].attempt must be a positive integer" % idx)
                ensure(isinstance(rec["outcome"], str),
                       "queries[%d].outcome must be a string" % idx)
                ensure(rec["committed"] is None
                       or isinstance(rec["committed"], bool),
                       "queries[%d].committed must be bool or null" % idx)

            for idx, rec in enumerate(report["compensations"]):
                ensure(isinstance(rec, dict),
                       "compensations[%d] must be a dict" % idx)
                for key in ("step", "attempt", "outcome"):
                    ensure(key in rec,
                           "compensations[%d] missing key %s" % (idx, key))
                ensure(isinstance(rec["step"], str) and rec["step"],
                       "compensations[%d].step must be a nonempty string" % idx)
                ensure(isinstance(rec["attempt"], int)
                       and not isinstance(rec["attempt"], bool)
                       and rec["attempt"] >= 1,
                       "compensations[%d].attempt must be a positive integer" % idx)
                ensure(isinstance(rec["outcome"], str),
                       "compensations[%d].outcome must be a string" % idx)

            return report, logs

        def action_names(result):
            logs = result.get("logs", {})
            return [x["step"] for x in logs.get("actions", [])]

        def compensation_names(result):
            logs = result.get("logs", {})
            return [x["step"] for x in logs.get("compensations", [])]

        def query_logs(result):
            logs = result.get("logs", {})
            return logs.get("queries", [])

        def compensation_logs(result):
            logs = result.get("logs", {})
            return logs.get("compensations", [])

        def pairs(report, field):
            return [(r["step"], r["outcome"]) for r in report[field]]

        def manual_review_entries(report):
            value = report.get("manual_review")
            if value is None:
                return []
            if isinstance(value, dict):
                step = value.get("step")
                if step in (None, ""):
                    return []
                return [value]
            if isinstance(value, list):
                return [x for x in value if x is not None]
            raise AssertionError(
                "manual_review must be an object or list or null, got %r"
                % type(value).__name__
            )

        def ensure_manual_review_for(report, step_name):
            entries = manual_review_entries(report)
            matches = [
                entry for entry in entries
                if isinstance(entry, dict) and entry.get("step") == step_name
            ]
            ensure(matches,
                   "manual_review does not contain step %r: %r"
                   % (step_name, report.get("manual_review")))
            for entry in matches:
                ensure("reason" in entry,
                       "manual_review entry missing reason")
                ensure("details" in entry,
                       "manual_review entry missing details")
                ensure(entry["reason"] is not None
                       and str(entry["reason"]).strip() != "",
                       "manual_review reason must be non-empty")

        def check_all_success():
            result = run_scenario("all_success")
            report, logs = validate_common(result)
            ensure(report["status"] == "completed",
                   "all_success status should be completed")
            ensure(action_names(result) == ["reserve", "charge", "ship"],
                   "all_success action order/count wrong: %r"
                   % action_names(result))
            ensure(report["completed_steps"] == ["reserve", "charge", "ship"],
                   "all_success completed_steps wrong: %r"
                   % report["completed_steps"])
            ensure(pairs(report, "attempts") == [
                ("reserve", "ok"),
                ("charge", "ok"),
                ("ship", "ok"),
            ], "all_success attempts records wrong: %r"
               % report["attempts"])
            ensure([r["attempt"] for r in report["attempts"]] == [1, 1, 1],
                   "each successful action should be attempt 1")
            ensure(report["queries"] == [] and logs["queries"] == [],
                   "all_success must not query")
            ensure(report["compensations"] == []
                   and logs["compensations"] == [],
                   "all_success must not compensate")

        def check_transient_retry():
            result = run_scenario("transient_retry")
            report, logs = validate_common(result)
            ensure(report["status"] == "completed",
                   "transient_retry should complete")
            ensure(action_names(result) == [
                "reserve", "charge", "charge", "ship"
            ], "transient_retry action calls wrong: %r"
               % action_names(result))
            ensure(pairs(report, "attempts") == [
                ("reserve", "ok"),
                ("charge", "transient"),
                ("charge", "ok"),
                ("ship", "ok"),
            ], "transient_retry attempts records wrong: %r"
               % report["attempts"])
            charge_attempts = [
                r["attempt"] for r in report["attempts"]
                if r["step"] == "charge"
            ]
            ensure(charge_attempts == [1, 2],
                   "charge attempt numbers should be [1, 2]")
            ensure(report["completed_steps"] == [
                "reserve", "charge", "ship"
            ], "transient_retry completed_steps wrong")
            ensure(report["compensations"] == []
                   and logs["compensations"] == [],
                   "successful retry must not compensate")

        def check_permanent_compensate():
            result = run_scenario("permanent_compensate")
            report, logs = validate_common(result)
            ensure(report["status"] == "compensated",
                   "permanent failure should result in compensated")
            ensure(action_names(result) == ["reserve", "charge", "ship"],
                   "permanent action must not retry")
            ensure(compensation_names(result) == ["charge", "reserve"],
                   "compensation reverse order wrong: %r"
                   % compensation_names(result))
            comp_logs = compensation_logs(result)
            ensure([x["payload"] for x in comp_logs] == [
                "charge-payload", "reserve-payload"
            ], "compensation received wrong payloads: %r" % comp_logs)
            ensure(pairs(report, "attempts") == [
                ("reserve", "ok"),
                ("charge", "ok"),
                ("ship", "permanent"),
            ], "permanent attempts records wrong")
            ensure(pairs(report, "compensations") == [
                ("charge", "ok"),
                ("reserve", "ok"),
            ], "compensation report wrong: %r"
               % report["compensations"])
            ensure(report["queries"] == [] and logs["queries"] == [],
                   "permanent scenario should not query")

        def check_unknown_committed():
            result = run_scenario("unknown_committed")
            report, logs = validate_common(result)
            ensure(report["status"] == "completed",
                   "committed unknown step should complete saga")
            ensure(action_names(result) == ["reserve", "charge", "ship"],
                   "committed unknown must not rerun action: %r"
                   % action_names(result))
            query_log = query_logs(result)
            ensure(query_log == [{"step": "charge", "token": "tok-B"}],
                   "query was not called with the unknown token: %r"
                   % query_log)
            ensure(len(report["queries"]) == 1,
                   "expected one query record, got %r" % report["queries"])
            q = report["queries"][0]
            ensure(q["step"] == "charge" and q["outcome"] == "ok"
                   and q["committed"] is True,
                   "query record wrong: %r" % q)
            charge_attempts = [
                r for r in report["attempts"] if r["step"] == "charge"
            ]
            ensure(len(charge_attempts) == 1
                   and charge_attempts[0]["outcome"] == "unknown",
                   "unknown action record wrong: %r" % charge_attempts)
            ensure(report["completed_steps"] == [
                "reserve", "charge", "ship"
            ], "committed unknown step missing from completed_steps")
            ensure(report["compensations"] == []
                   and logs["compensations"] == [],
                   "committed unknown must not compensate")

        def check_unknown_false_retry():
            result = run_scenario("unknown_false_retry")
            report, logs = validate_common(result)
            ensure(report["status"] == "completed",
                   "unknown + committed=false + retry success should complete")
            ensure(action_names(result) == [
                "reserve", "charge", "charge", "ship"
            ], "unknown committed=false retry call order wrong: %r"
               % action_names(result))
            query_log = query_logs(result)
            ensure(len(query_log) == 1 and query_log[0]["token"] == "tok-1",
                   "expected one query with token tok-1, got %r" % query_log)
            ensure(len(report["queries"]) == 1,
                   "expected one query record")
            ensure(report["queries"][0]["committed"] is False,
                   "query committed flag should be false")
            charge_attempts = [
                (r["attempt"], r["outcome"])
                for r in report["attempts"] if r["step"] == "charge"
            ]
            ensure(charge_attempts == [(1, "unknown"), (2, "ok")],
                   "charge action attempts wrong: %r" % charge_attempts)
            ensure(report["completed_steps"] == [
                "reserve", "charge", "ship"
            ], "completed_steps wrong after unknown retry")
            ensure(report["compensations"] == []
                   and logs["compensations"] == [],
                   "successful retry must not compensate")

        def check_unknown_no_query():
            result = run_scenario("unknown_no_query")
            report, logs = validate_common(result)
            ensure(report["status"] == "manual_review",
                   "unknown without query must go to manual_review")
            ensure(action_names(result) == ["reserve", "charge"],
                   "manual review must stop before later steps: %r"
                   % action_names(result))
            ensure(report["compensations"] == []
                   and logs["compensations"] == [],
                   "manual review must not trigger compensation")
            ensure(report["queries"] == [] and logs["queries"] == [],
                   "query absent so no query records expected")
            ensure_manual_review_for(report, "charge")
            charge_recs = [
                r for r in report["attempts"] if r["step"] == "charge"
            ]
            ensure(len(charge_recs) == 1
                   and charge_recs[0]["outcome"] == "unknown",
                   "unknown without query must not retry action")

        def check_query_failed():
            result = run_scenario("query_failed")
            report, logs = validate_common(result)
            ensure(report["status"] == "manual_review",
                   "failed query must go to manual_review")
            ensure(action_names(result) == ["reserve", "charge"],
                   "failed query must stop progression and not retry action: %r"
                   % action_names(result))
            qlog = query_logs(result)
            ensure(1 <= len(qlog) <= 2,
                   "failed query attempts must be between 1 and max_attempts=2: %r"
                   % qlog)
            ensure(all(x["step"] == "charge" for x in qlog),
                   "unexpected query step: %r" % qlog)
            ensure(report["compensations"] == []
                   and logs["compensations"] == [],
                   "failed query must not compensate")
            ensure_manual_review_for(report, "charge")

        def check_unknown_exhausted():
            result = run_scenario("unknown_exhausted")
            report, logs = validate_common(result)
            ensure(report["status"] == "manual_review",
                   "unknown retries exhausted must go to manual_review")
            ensure(action_names(result) == [
                "reserve", "charge", "charge"
            ], "unknown action attempts must stop at max_attempts=2: %r"
               % action_names(result))
            qlog = query_logs(result)
            ensure(1 <= len(qlog) <= 2,
                   "unknown exhausted query count out of bounds: %r" % qlog)
            ensure(all(q["committed"] is not True
                       for q in report["queries"]),
                   "query should never report committed=true in this scenario")
            ensure(report["compensations"] == []
                   and logs["compensations"] == [],
                   "exhausted unknown path must not compensate")
            ensure_manual_review_for(report, "charge")

        def check_query_exception():
            result = run_scenario("query_exception")
            report, logs = validate_common(result)
            ensure(report["status"] == "manual_review",
                   "query exception must be handled and lead to manual_review")
            ensure(action_names(result) == ["reserve", "charge"],
                   "query exception must not cause later steps or action retry")
            qlog = query_logs(result)
            ensure(1 <= len(qlog) <= 2,
                   "query exception attempts out of bounds: %r" % qlog)
            ensure(report["compensations"] == []
                   and logs["compensations"] == [],
                   "query exception must not compensate")
            ensure_manual_review_for(report, "charge")

        def check_comp_retry_and_already():
            result = run_scenario("comp_retry_and_already")
            report, logs = validate_common(result)
            ensure(report["status"] == "compensated",
                   "transient-then-ok and already_compensated should succeed")
            ensure(compensation_names(result) == [
                "charge", "charge", "reserve"
            ], "compensation call sequence wrong: %r"
               % compensation_names(result))
            ensure(pairs(report, "compensations") == [
                ("charge", "transient"),
                ("charge", "ok"),
                ("reserve", "already_compensated"),
            ], "compensation outcomes wrong: %r"
               % report["compensations"])
            charge_attempts = [
                r["attempt"] for r in report["compensations"]
                if r["step"] == "charge"
            ]
            ensure(charge_attempts == [1, 2],
                   "charge compensation attempt numbers wrong")
            reserve_recs = [
                r for r in report["compensations"]
                if r["step"] == "reserve"
            ]
            ensure(len(reserve_recs) == 1,
                   "already_compensated must not be retried")
            comp_logs = compensation_logs(result)
            ensure([x["payload"] for x in comp_logs] == [
                "charge-payload", "charge-payload", "reserve-payload"
            ], "compensation payloads wrong: %r" % comp_logs)

        def check_comp_failure_continue():
            result = run_scenario("comp_failure_continue")
            report, logs = validate_common(result)
            ensure(report["status"] == "compensation_failed",
                   "permanent compensation failure must yield compensation_failed")
            names = compensation_names(result)
            ensure(names and names[-1] == "reserve",
                   "must continue to compensate earlier step: %r" % names)
            charge_count = names.count("charge")
            reserve_count = names.count("reserve")
            ensure(1 <= charge_count <= 2,
                   "failed charge compensation attempts out of bounds: %r" % names)
            ensure(reserve_count == 1,
                   "reserve compensation must happen exactly once: %r" % names)
            ensure(names == ["charge"] * charge_count + ["reserve"],
                   "compensation order wrong: %r" % names)
            charge_recs = [
                r for r in report["compensations"]
                if r["step"] == "charge"
            ]
            ensure(charge_recs
                   and all(r["outcome"] == "permanent" for r in charge_recs),
                   "charge compensation outcomes wrong: %r" % charge_recs)
            reserve_recs = [
                r for r in report["compensations"]
                if r["step"] == "reserve"
            ]
            ensure(len(reserve_recs) == 1
                   and reserve_recs[0]["outcome"] == "ok",
                   "reserve compensation report wrong: %r" % reserve_recs)
            ensure_manual_review_for(report, "charge")

        def check_action_exception_exhaust():
            result = run_scenario("action_exception_exhaust")
            report, logs = validate_common(result)
            ensure(report["status"] == "compensated",
                   "action exception exhaustion with no prior steps should be compensated")
            ensure(action_names(result) == ["reserve", "reserve"],
                   "exception should be retried exactly max_attempts=2: %r"
                   % action_names(result))
            recs = report["attempts"]
            ensure([(r["attempt"], r["outcome"]) for r in recs] == [
                (1, "transient"), (2, "transient")
            ], "exception attempts must be recorded as transient: %r" % recs)
            ensure(report["compensations"] == []
                   and logs["compensations"] == [],
                   "no completed step means no compensation calls")

        def check_compensate_exception_continue():
            result = run_scenario("compensate_exception_continue")
            report, logs = validate_common(result)
            ensure(report["status"] == "compensation_failed",
                   "compensation exception exhaustion must yield compensation_failed")
            names = compensation_names(result)
            ensure(names and names[-1] == "reserve",
                   "must continue to earlier step after compensate exception: %r"
                   % names)
            charge_count = names.count("charge")
            ensure(1 <= charge_count <= 2,
                   "compensate exception retries exceeded max_attempts: %r" % names)
            ensure(names.count("reserve") == 1,
                   "reserve compensation must be called once")
            charge_recs = [
                r for r in report["compensations"]
                if r["step"] == "charge"
            ]
            ensure(charge_recs
                   and all(r["outcome"] == "transient" for r in charge_recs),
                   "compensate exceptions must be recorded as transient: %r"
                   % charge_recs)
            ensure_manual_review_for(report, "charge")

        def check_max_attempts_one():
            result = run_scenario("max_attempts_one")
            report, logs = validate_common(result)
            ensure(report["status"] == "compensated",
                   "transient exhaustion should compensate completed steps")
            ensure(action_names(result) == ["reserve", "charge"],
                   "max_attempts=1 must not retry charge: %r"
                   % action_names(result))
            ensure(compensation_names(result) == ["reserve"],
                   "must compensate reserve once: %r"
                   % compensation_names(result))
            charge_recs = [
                r for r in report["attempts"] if r["step"] == "charge"
            ]
            ensure(len(charge_recs) == 1
                   and charge_recs[0]["attempt"] == 1
                   and charge_recs[0]["outcome"] == "transient",
                   "charge attempt record wrong for max_attempts=1: %r"
                   % charge_recs)

        def check_max_attempts_three():
            result = run_scenario("max_attempts_three")
            report, logs = validate_common(result)
            ensure(report["status"] == "completed",
                   "third attempt should complete with max_attempts=3")
            ensure(action_names(result) == [
                "reserve", "charge", "charge", "charge", "ship"
            ], "max_attempts=3 action sequence wrong: %r"
               % action_names(result))
            charge_recs = [
                (r["attempt"], r["outcome"])
                for r in report["attempts"] if r["step"] == "charge"
            ]
            ensure(charge_recs == [
                (1, "transient"), (2, "transient"), (3, "ok")
            ], "charge attempt records wrong: %r" % charge_recs)
            ensure(report["compensations"] == []
                   and logs["compensations"] == [],
                   "successful third attempt must not compensate")

        def check_unknown_committed_then_failure():
            result = run_scenario("unknown_committed_then_failure")
            report, logs = validate_common(result)
            ensure(report["status"] == "compensated",
                   "later permanent failure should compensate committed unknown step")
            ensure(action_names(result) == ["reserve", "charge", "ship"],
                   "committed unknown action must only run once: %r"
                   % action_names(result))
            ensure(compensation_names(result) == ["charge", "reserve"],
                   "compensation order wrong: %r"
                   % compensation_names(result))
            comp_logs = compensation_logs(result)
            ensure([x["payload"] for x in comp_logs] == [
                "Bq", "reserve-payload"
            ], "query-confirmed payload was not preserved: %r" % comp_logs)
            ensure(len(report["queries"]) == 1
                   and report["queries"][0]["committed"] is True,
                   "query committed=true record missing")

        def check_unknown_false_then_failure():
            result = run_scenario("unknown_false_then_failure")
            report, logs = validate_common(result)
            ensure(report["status"] == "compensated",
                   "later permanent failure should compensate successful retry")
            ensure(action_names(result) == [
                "reserve", "charge", "charge", "ship"
            ], "action sequence wrong: %r" % action_names(result))
            ensure(compensation_names(result) == ["charge", "reserve"],
                   "only successful charge should be compensated exactly once: %r"
                   % compensation_names(result))
            comp_logs = compensation_logs(result)
            ensure([x["payload"] for x in comp_logs] == [
                "Bsecond", "reserve-payload"
            ], "compensation must use successful payload, not unknown result: %r"
               % comp_logs)

        def check_deterministic_repeat():
            first = run_scenario("permanent_compensate")
            second = run_scenario("permanent_compensate", force=True)
            validate_common(first)
            validate_common(second)
            first_bytes = json.dumps(
                first, sort_keys=True, ensure_ascii=False,
                separators=(",", ":")
            )
            second_bytes = json.dumps(
                second, sort_keys=True, ensure_ascii=False,
                separators=(",", ":")
            )
            ensure(first_bytes == second_bytes,
                   "repeated execution produced different serialized results")

        def check_project_unittests():
            tests_dir = os.path.join(workspace, "tests")
            ensure(os.path.isdir(tests_dir),
                   "project must provide a tests/ directory")
            try:
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "unittest",
                        "discover",
                        "-s",
                        "tests",
                        "-v",
                    ],
                    cwd=workspace,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=30,
                )
            except subprocess.TimeoutExpired:
                raise AssertionError("project unittest suite timed out")
            output = (proc.stdout or "") + "\n" + (proc.stderr or "")
            ensure(proc.returncode == 0,
                   "project unittest suite failed with exit code %d: %s"
                   % (proc.returncode, output[-1500:]))
            match = re.search(r"Ran\s+(\d+)\s+tests?", output)
            ensure(match is not None,
                   "could not find unittest test count in output")
            ensure(int(match.group(1)) > 0,
                   "project unittest discovery ran zero tests")

        add_check("all_success", check_all_success)
        add_check("transient_retry", check_transient_retry)
        add_check("permanent_compensate", check_permanent_compensate)
        add_check("unknown_committed", check_unknown_committed)
        add_check("unknown_false_retry", check_unknown_false_retry)
        add_check("unknown_no_query", check_unknown_no_query)
        add_check("query_failed", check_query_failed)
        add_check("unknown_exhausted", check_unknown_exhausted)
        add_check("query_exception", check_query_exception)
        add_check("comp_retry_and_already", check_comp_retry_and_already)
        add_check("comp_failure_continue", check_comp_failure_continue)
        add_check("action_exception_exhaust", check_action_exception_exhaust)
        add_check("compensate_exception_continue",
                  check_compensate_exception_continue)
        add_check("max_attempts_one", check_max_attempts_one)
        add_check("max_attempts_three", check_max_attempts_three)
        add_check("unknown_committed_then_failure",
                  check_unknown_committed_then_failure)
        add_check("unknown_false_then_failure",
                  check_unknown_false_then_failure)
        add_check("deterministic_repeat", check_deterministic_repeat)
        add_check("project_unittests", check_project_unittests)

    summary = {
        "pass": all(item["pass"] for item in checks) and bool(checks),
        "checks": checks,
        "failures": failures,
    }
    print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
    return 0 if summary["pass"] else 1


if __name__ == "__main__":
    try:
        exit_code = main()
    except BaseException as exc:
        summary = {
            "pass": False,
            "checks": [],
            "failures": [
                "unexpected checker failure: %s\n%s"
                % (repr(exc), traceback.format_exc())
            ],
        }
        print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
        exit_code = 1
    sys.exit(exit_code)
