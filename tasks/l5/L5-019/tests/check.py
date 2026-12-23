import sys
import os
import io
import json
import time
import tempfile
import importlib


REAL_STDOUT = sys.stdout
REAL_STDERR = sys.stderr

sys.stdout = io.StringIO()
sys.stderr = io.StringIO()


def main():
    checks = []
    failures = []

    def require(condition, message):
        if not condition:
            raise AssertionError(message)

    def run_check(name, fn):
        try:
            fn()
        except BaseException as exc:
            checks.append({"name": name, "pass": False})
            failures.append(f"{name}: {type(exc).__name__}: {exc}")
        else:
            checks.append({"name": name, "pass": True})

    if len(sys.argv) != 2:
        checks.append({"name": "argument_validation", "pass": False})
        failures.append("argument_validation: usage: python3 check.py <workspace_dir>")
        result = {
            "pass": False,
            "checks": checks,
            "failures": failures,
        }
        REAL_STDOUT.write(json.dumps(result) + "\n")
        REAL_STDOUT.flush()
        return 1

    workspace = os.path.abspath(sys.argv[1])
    module = None
    WorkflowError = None
    Engine = None

    try:
        require(os.path.isdir(workspace), f"workspace_dir does not exist: {workspace}")

        sys.dont_write_bytecode = True
        sys.path.insert(0, workspace)
        os.chdir(workspace)

        if "workflow_engine" in sys.modules:
            del sys.modules["workflow_engine"]

        module = importlib.import_module("workflow_engine")
        WorkflowError = getattr(module, "WorkflowError", None)
        Engine = getattr(module, "Engine", None)

        require(WorkflowError is not None, "workflow_engine.WorkflowError is missing")
        require(
            isinstance(WorkflowError, type) and issubclass(WorkflowError, Exception),
            "workflow_engine.WorkflowError must be an Exception subclass",
        )
        require(Engine is not None, "workflow_engine.Engine is missing")
        require(isinstance(Engine, type), "workflow_engine.Engine must be a class")
    except BaseException as exc:
        checks.append({"name": "api_exports_and_import", "pass": False})
        failures.append(f"api_exports_and_import: {type(exc).__name__}: {exc}")
        result = {
            "pass": False,
            "checks": checks,
            "failures": failures,
        }
        REAL_STDOUT.write(json.dumps(result) + "\n")
        REAL_STDOUT.flush()
        return 1

    checks.append({"name": "api_exports_and_import", "pass": True})

    def expect_workflow_error(call, label):
        try:
            call()
        except WorkflowError:
            return
        except BaseException as exc:
            raise AssertionError(
                f"{label}: expected WorkflowError, got "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        raise AssertionError(f"{label}: expected WorkflowError, but returned normally")

    def check_plan_waves_and_sorting():
        calls = []
        engine = Engine(max_parallel=2)
        engine.add_task("b", lambda ctx: calls.append("b") or 2)
        engine.add_task("a", lambda ctx: calls.append("a") or 1)
        engine.add_task(
            "c",
            lambda ctx: calls.append("c") or 3,
            depends_on=["a", "b"],
        )
        plan = engine.plan()
        require(plan == [["a", "b"], ["c"]], f"unexpected plan: {plan!r}")
        require(calls == [], f"plan() must not execute tasks, calls={calls!r}")

    def check_unknown_dependency():
        count = {"n": 0}

        def fn(ctx):
            count["n"] += 1
            return 1

        engine = Engine()
        engine.add_task("a", fn)
        engine.add_task("b", fn, depends_on=["missing"])
        expect_workflow_error(engine.plan, "unknown dependency plan()")
        expect_workflow_error(engine.run, "unknown dependency run()")
        require(count["n"] == 0, f"tasks executed on unknown dependency: {count['n']}")

    def check_cycle():
        count = {"n": 0}

        def fn(ctx):
            count["n"] += 1
            return 1

        engine = Engine()
        engine.add_task("a", fn, depends_on=["b"])
        engine.add_task("b", fn, depends_on=["a"])
        expect_workflow_error(engine.plan, "cycle plan()")
        expect_workflow_error(engine.run, "cycle run()")
        require(count["n"] == 0, f"tasks executed on cycle: {count['n']}")

    def check_duplicate_name():
        count = {"n": 0}

        def fn1(ctx):
            count["n"] += 1
            return 1

        def fn2(ctx):
            count["n"] += 1
            return 2

        engine = Engine()
        engine.add_task("a", fn1)
        engine.add_task("a", fn2)
        expect_workflow_error(engine.plan, "duplicate name plan()")
        expect_workflow_error(engine.run, "duplicate name run()")
        require(count["n"] == 0, f"tasks executed on duplicate name: {count['n']}")

    def check_parallel_execution():
        engine = Engine(max_parallel=2)

        def slow(ctx):
            time.sleep(0.3)
            return ctx["task"]

        engine.add_task("a", slow)
        engine.add_task("b", slow)

        started = time.perf_counter()
        report = engine.run()
        elapsed = time.perf_counter() - started
        require(report.get("status") == "success", f"parallel run failed: {report!r}")
        require(elapsed < 0.55, f"parallel run took too long: {elapsed:.4f}s")

    def check_serial_execution():
        engine = Engine(max_parallel=1)

        def slow(ctx):
            time.sleep(0.3)
            return ctx["task"]

        engine.add_task("a", slow)
        engine.add_task("b", slow)

        started = time.perf_counter()
        report = engine.run()
        elapsed = time.perf_counter() - started
        require(report.get("status") == "success", f"serial run failed: {report!r}")
        require(elapsed >= 0.6, f"serial run was not strictly serial: {elapsed:.4f}s")

    def check_context_and_verify_arguments():
        seen_contexts = []
        verify_calls = []

        def c_fn(ctx):
            seen_contexts.append(
                {
                    "task": ctx.get("task"),
                    "result_keys": sorted(ctx.get("results", {}).keys()),
                    "a_value": ctx["results"]["a"]["v"],
                    "b_value": ctx["results"]["b"][1],
                }
            )
            return ctx["results"]["a"]["v"] + ctx["results"]["b"][1]

        def c_verify(result, ctx):
            verify_calls.append(
                {
                    "result": result,
                    "task": ctx.get("task"),
                    "result_keys": sorted(ctx.get("results", {}).keys()),
                }
            )
            return result == 12

        engine = Engine(max_parallel=2)
        engine.add_task("a", lambda ctx: {"v": 10})
        engine.add_task("b", lambda ctx: [1, 2])
        engine.add_task(
            "c",
            c_fn,
            depends_on=["a", "b"],
            verify=c_verify,
        )

        report = engine.run()
        require(report.get("status") == "success", f"context run failed: {report!r}")
        require(report["tasks"]["c"]["result"] == 12, "c result was not propagated correctly")
        require(len(seen_contexts) == 1, f"c should run exactly once, got {len(seen_contexts)}")
        require(seen_contexts[0]["task"] == "c", "context['task'] must equal current task name")
        require(
            seen_contexts[0]["result_keys"] == ["a", "b"],
            f"unexpected results in c context: {seen_contexts[0]['result_keys']!r}",
        )
        require(len(verify_calls) == 1, f"verify should be called once, got {len(verify_calls)}")
        require(verify_calls[0]["result"] == 12, "verify did not receive fn result")
        require(verify_calls[0]["task"] == "c", "verify did not receive correct context")

    def check_verify_false_branch():
        calls = {"c": 0, "d": 0, "e": 0}

        def c_fn(ctx):
            calls["c"] += 1
            return "c-result"

        def d_fn(ctx):
            calls["d"] += 1
            return "d-result"

        def e_fn(ctx):
            calls["e"] += 1
            return "e-result"

        engine = Engine(max_parallel=2)
        engine.add_task("c", c_fn, verify=lambda result, ctx: False)
        engine.add_task("d", d_fn, depends_on=["c"])
        engine.add_task("e", e_fn)

        report = engine.run()
        require(report.get("status") == "failed", f"status should be failed: {report!r}")
        require(report.get("waves") == [["c", "e"], ["d"]], f"unexpected waves: {report.get('waves')!r}")
        require(list(report["tasks"].keys()) == ["c", "d", "e"], "task keys are not sorted")

        require(report["tasks"]["c"]["status"] == "failed", "c must be failed")
        require(report["tasks"]["d"]["status"] == "skipped", "d must be skipped")
        require(report["tasks"]["e"]["status"] == "success", "e must be success")
        require(
            isinstance(report["tasks"]["c"]["error"], str)
            and len(report["tasks"]["c"]["error"]) > 0,
            "failed task must record a non-empty error string",
        )
        require(report["tasks"]["e"]["result"] == "e-result", "e result mismatch")
        require(calls["c"] == 1, f"c fn call count mismatch: {calls['c']}")
        require(calls["d"] == 0, f"skipped d must not execute: {calls['d']}")
        require(calls["e"] == 1, f"independent e must execute: {calls['e']}")

    def check_fn_exception_semantics():
        calls = {"a": 0, "b": 0, "c": 0}

        def a_fn(ctx):
            calls["a"] += 1
            raise RuntimeError("fn-boom")

        def b_fn(ctx):
            calls["b"] += 1
            return 2

        def c_fn(ctx):
            calls["c"] += 1
            return 3

        engine = Engine(max_parallel=2)
        engine.add_task("a", a_fn)
        engine.add_task("b", b_fn, depends_on=["a"])
        engine.add_task("c", c_fn)

        report = engine.run()
        require(report.get("status") == "failed", "fn exception must make run failed")
        require(report["tasks"]["a"]["status"] == "failed", "a must be failed")
        require(report["tasks"]["b"]["status"] == "skipped", "b must be skipped")
        require(report["tasks"]["c"]["status"] == "success", "independent c must succeed")
        require(
            isinstance(report["tasks"]["a"]["error"], str)
            and len(report["tasks"]["a"]["error"]) > 0,
            "fn exception must be recorded as non-empty string",
        )
        require(calls == {"a": 1, "b": 0, "c": 1}, f"unexpected calls: {calls!r}")

    def check_verify_exception_semantics():
        calls = {"fn": 0, "verify": 0}

        def fn(ctx):
            calls["fn"] += 1
            return 5

        def verify(result, ctx):
            calls["verify"] += 1
            raise ValueError("verify-boom")

        engine = Engine()
        engine.add_task("v", fn, verify=verify)
        report = engine.run()

        require(report.get("status") == "failed", "verify exception must fail the run")
        require(report["tasks"]["v"]["status"] == "failed", "v must be failed")
        require(
            isinstance(report["tasks"]["v"]["error"], str)
            and len(report["tasks"]["v"]["error"]) > 0,
            "verify exception must be recorded as non-empty string",
        )
        require(calls == {"fn": 1, "verify": 1}, f"unexpected calls: {calls!r}")

    def check_checkpoint_recovery():
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = os.path.join(temp_dir, "workflow_state.json")
            flag = {"allow_b": False}
            calls = {"a": 0, "b": 0, "c": 0}
            c_seen = []

            def a_fn(ctx):
                calls["a"] += 1
                return {"value": 1}

            def b_fn(ctx):
                calls["b"] += 1
                return 2

            def b_verify(result, ctx):
                return flag["allow_b"]

            def c_fn(ctx):
                calls["c"] += 1
                results = ctx["results"]
                c_seen.append(
                    {
                        "a": results.get("a"),
                        "b": results.get("b"),
                    }
                )
                return results["a"]["value"] + results["b"]

            def register(engine):
                engine.add_task("a", a_fn)
                engine.add_task("b", b_fn, verify=b_verify)
                engine.add_task("c", c_fn, depends_on=["a", "b"])

            def assert_valid_json_file(path):
                require(os.path.isfile(path), f"state file does not exist: {path}")
                with open(path, "r", encoding="utf-8") as handle:
                    json.load(handle)

            first_engine = Engine(max_parallel=2, state_path=state_path)
            register(first_engine)
            first_report = first_engine.run()

            require(first_report.get("status") == "failed", "first recovery run must fail")
            require(first_report["tasks"]["a"]["status"] == "success", "a must succeed first run")
            require(first_report["tasks"]["b"]["status"] == "failed", "b must fail first run")
            require(first_report["tasks"]["c"]["status"] == "skipped", "c must be skipped first run")
            require(calls == {"a": 1, "b": 1, "c": 0}, f"first-run calls mismatch: {calls!r}")
            assert_valid_json_file(state_path)

            flag["allow_b"] = True

            second_engine = Engine(max_parallel=2, state_path=state_path)
            register(second_engine)
            second_report = second_engine.run()

            require(second_report.get("status") == "success", "second recovery run must succeed")
            require(calls["a"] == 1, f"successful checkpointed a was rerun: {calls['a']}")
            require(calls["b"] == 2, f"failed b must rerun exactly once more: {calls['b']}")
            require(calls["c"] == 1, f"skipped c must run once on recovery: {calls['c']}")
            require(second_report["tasks"]["a"]["result"] == {"value": 1}, "a result not reused")
            require(second_report["tasks"]["c"]["result"] == 3, "c did not receive recovered results")
            require(len(c_seen) == 1, f"c execution count mismatch: {len(c_seen)}")
            require(c_seen[0]["a"] == {"value": 1}, "reused a result not injected into context")
            require(c_seen[0]["b"] == 2, "rerun b result not injected into context")
            assert_valid_json_file(state_path)

    def check_corrupted_state():
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = os.path.join(temp_dir, "corrupt.json")
            with open(state_path, "w", encoding="utf-8") as handle:
                handle.write("{ this is not valid json")

            count = {"n": 0}

            def fn(ctx):
                count["n"] += 1
                return 1

            raised = False
            other_error = None
            try:
                engine = Engine(state_path=state_path)
                engine.add_task("a", fn)
                engine.run()
            except WorkflowError:
                raised = True
            except BaseException as exc:
                other_error = exc

            require(
                raised and other_error is None,
                "corrupted state must raise WorkflowError"
                + (f", got {type(other_error).__name__}: {other_error}" if other_error else ""),
            )
            require(count["n"] == 0, "no task may execute with corrupted state")

    def check_report_schema_and_json():
        def make_report():
            engine = Engine(max_parallel=2)
            engine.add_task("z", lambda ctx: "unicode-\u00fc")
            engine.add_task("a", lambda ctx: {"k": [1, 2]})
            engine.add_task("m", lambda ctx: 42)
            return engine.run()

        report = make_report()
        require(isinstance(report, dict), "run() must return a dict")
        require(report.get("status") == "success", f"status mismatch: {report.get('status')!r}")
        require(report.get("waves") == [["a", "m", "z"]], f"waves mismatch: {report.get('waves')!r}")
        require(isinstance(report.get("tasks"), dict), "report['tasks'] must be a dict")
        require(
            list(report["tasks"].keys()) == ["a", "m", "z"],
            f"tasks keys must be sorted: {list(report['tasks'].keys())!r}",
        )

        expected_results = {
            "a": {"k": [1, 2]},
            "m": 42,
            "z": "unicode-\u00fc",
        }

        for name in ["a", "m", "z"]:
            entry = report["tasks"][name]
            require(isinstance(entry, dict), f"task entry {name} must be a dict")
            require("status" in entry and "result" in entry and "error" in entry, f"missing fields in {name}")
            require(entry["status"] == "success", f"{name} status must be success")
            require(entry["result"] == expected_results[name], f"{name} result mismatch")
            require(entry["error"] is None, f"{name} success error should be null")

        encoded = json.dumps(report, ensure_ascii=False)
        decoded = json.loads(encoded)
        require(decoded == report, "report is not JSON round-trip compatible")

        second_report = make_report()
        canonical_first = json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        canonical_second = json.dumps(second_report, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        require(canonical_first == canonical_second, "repeated runs produced different reports")

    run_check("plan_waves_and_sorting", check_plan_waves_and_sorting)
    run_check("unknown_dependency_no_execution", check_unknown_dependency)
    run_check("cycle_no_execution", check_cycle)
    run_check("duplicate_name_no_execution", check_duplicate_name)
    run_check("parallel_execution_timing", check_parallel_execution)
    run_check("serial_execution_timing", check_serial_execution)
    run_check("context_and_verify_arguments", check_context_and_verify_arguments)
    run_check("verify_false_branch_semantics", check_verify_false_branch)
    run_check("fn_exception_semantics", check_fn_exception_semantics)
    run_check("verify_exception_semantics", check_verify_exception_semantics)
    run_check("checkpoint_recovery_reuse_and_rerun", check_checkpoint_recovery)
    run_check("corrupted_checkpoint", check_corrupted_state)
    run_check("report_schema_sorting_and_json", check_report_schema_and_json)

    result = {
        "pass": len(failures) == 0,
        "checks": checks,
        "failures": failures,
    }
    REAL_STDOUT.write(json.dumps(result) + "\n")
    REAL_STDOUT.flush()
    return 0 if len(failures) == 0 else 1


if __name__ == "__main__":
    try:
        exit_code = main()
    except BaseException as exc:
        fallback = {
            "pass": False,
            "checks": [{"name": "checker_internal", "pass": False}],
            "failures": [f"checker_internal: {type(exc).__name__}: {exc}"],
        }
        REAL_STDOUT.write(json.dumps(fallback) + "\n")
        REAL_STDOUT.flush()
        exit_code = 1
    sys.exit(exit_code)
