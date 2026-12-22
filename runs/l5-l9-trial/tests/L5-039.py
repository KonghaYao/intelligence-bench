import json
import os
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path


DRIVER = r"""
import contextlib
import copy
import io
import json
import sys
import traceback

REAL_STDOUT = sys.stdout
install_plugins = None


def ver(version, depends=None, conflicts=None, provides=None, mirrors=None):
    item = {
        "version": version,
        "depends": depends if depends is not None else {},
        "conflicts_with": conflicts if conflicts is not None else [],
        "provides": provides if provides is not None else [],
    }
    if mirrors is not None:
        item["mirrors"] = mirrors
    return item


def make_installer(handler, events=None):
    calls = []

    def callback(req):
        rq = req if isinstance(req, dict) else {}
        keys = list(rq.keys()) if isinstance(rq, dict) else []
        try:
            out = handler(rq)
        except BaseException:
            rec = {
                "name": rq.get("name"),
                "version": rq.get("version"),
                "mirror": rq.get("mirror"),
                "attempt": rq.get("attempt"),
                "outcome": "transient",
                "_keys": keys,
            }
            calls.append(rec)
            if events is not None:
                events.append({
                    "kind": "install",
                    "name": rec["name"],
                    "version": rec["version"],
                    "mirror": rec["mirror"],
                    "attempt": rec["attempt"],
                    "outcome": rec["outcome"],
                })
            raise
        outcome = out.get("status") if isinstance(out, dict) else None
        rec = {
            "name": rq.get("name"),
            "version": rq.get("version"),
            "mirror": rq.get("mirror"),
            "attempt": rq.get("attempt"),
            "outcome": outcome,
            "_keys": keys,
        }
        calls.append(rec)
        if events is not None:
            events.append({
                "kind": "install",
                "name": rec["name"],
                "version": rec["version"],
                "mirror": rec["mirror"],
                "attempt": rec["attempt"],
                "outcome": rec["outcome"],
            })
        return out

    return callback, calls


def make_uninstaller(handler, events=None):
    calls = []

    def callback(req):
        rq = req if isinstance(req, dict) else {}
        keys = list(rq.keys()) if isinstance(rq, dict) else []
        try:
            out = handler(rq)
        except BaseException:
            rec = {
                "name": rq.get("name"),
                "version": rq.get("version"),
                "attempt": rq.get("attempt"),
                "outcome": "transient",
                "_keys": keys,
            }
            calls.append(rec)
            if events is not None:
                events.append({
                    "kind": "uninstall",
                    "name": rec["name"],
                    "version": rec["version"],
                    "attempt": rec["attempt"],
                    "outcome": rec["outcome"],
                })
            raise
        outcome = out.get("status") if isinstance(out, dict) else None
        rec = {
            "name": rq.get("name"),
            "version": rq.get("version"),
            "attempt": rq.get("attempt"),
            "outcome": outcome,
            "_keys": keys,
        }
        calls.append(rec)
        if events is not None:
            events.append({
                "kind": "uninstall",
                "name": rec["name"],
                "version": rec["version"],
                "attempt": rec["attempt"],
                "outcome": rec["outcome"],
            })
        return out

    return callback, calls


def run_call(req, catalog, installer, uninstaller, max_attempts=None):
    sink = io.StringIO()
    with contextlib.redirect_stdout(sink):
        if max_attempts is None:
            report = install_plugins(
                copy.deepcopy(req), copy.deepcopy(catalog),
                installer, uninstaller
            )
        else:
            report = install_plugins(
                copy.deepcopy(req), copy.deepcopy(catalog),
                installer, uninstaller, max_attempts=max_attempts
            )
    raw = json.dumps(report, ensure_ascii=False, separators=(",", ":"))
    return report, raw


def ok_handler(_req):
    return {"status": "ok"}


def scenario_basic_dependency():
    catalog = {
        "app": [
            ver("1.0.0", depends={
                "lib": {"min": "1.0.0", "max_exclusive": "2.0.0"}
            })
        ],
        "lib": [ver("2.0.0"), ver("1.0.0"), ver("1.5.0")],
    }
    req = {"plugins": [{"name": "app"}]}
    events = []
    ins, calls = make_installer(ok_handler, events)
    unins, ucalls = make_uninstaller(ok_handler, events)
    report, raw = run_call(req, catalog, ins, unins)
    return {
        "report": report, "raw": raw,
        "install_calls": calls, "uninstall_calls": ucalls,
        "events": events,
    }


def scenario_constraints():
    catalog1 = {
        "lib": [
            ver("1.10"), ver("1.9.10"), ver("1.9.2"),
            ver("1.8.99"), ver("2.0"),
        ]
    }
    req1 = {"plugins": [{
        "name": "lib", "min": "1.9", "max_exclusive": "1.10"
    }]}
    ins1, calls1 = make_installer(ok_handler)
    unins1, ucalls1 = make_uninstaller(ok_handler)
    report1, raw1 = run_call(req1, catalog1, ins1, unins1)

    catalog2 = {"solo": [ver("1.9"), ver("1.9.2")]}
    req2 = {"plugins": [{
        "name": "solo", "min": "1.9", "max_exclusive": "1.9.1"
    }]}
    ins2, calls2 = make_installer(ok_handler)
    unins2, ucalls2 = make_uninstaller(ok_handler)
    report2, raw2 = run_call(req2, catalog2, ins2, unins2)

    return {
        "main": {
            "report": report1, "raw": raw1,
            "install_calls": calls1, "uninstall_calls": ucalls1,
        },
        "equal_min": {
            "report": report2, "raw": raw2,
            "install_calls": calls2, "uninstall_calls": ucalls2,
        },
    }


def scenario_conflicts():
    result = {}

    cat1 = {
        "p": [ver("2.0", conflicts=["q"]), ver("1.0")],
        "q": [ver("2.0"), ver("1.0")],
    }
    req1 = {"plugins": [{"name": "p"}, {"name": "q"}]}
    ins1, c1 = make_installer(ok_handler)
    un1, u1 = make_uninstaller(ok_handler)
    r1, raw1 = run_call(req1, cat1, ins1, un1)
    result["lower_conflict"] = {
        "report": r1, "raw": raw1,
        "install_calls": c1, "uninstall_calls": u1,
    }

    cat2 = {
        "c": [ver("2.0", provides=["cap"]), ver("1.0")],
        "d": [ver("1.0", provides=["cap"])],
    }
    req2 = {"plugins": [{"name": "c"}, {"name": "d"}]}
    ins2, c2 = make_installer(ok_handler)
    un2, u2 = make_uninstaller(ok_handler)
    r2, raw2 = run_call(req2, cat2, ins2, un2)
    result["lower_provides"] = {
        "report": r2, "raw": raw2,
        "install_calls": c2, "uninstall_calls": u2,
    }

    cat3 = {
        "a": [ver("1.0", conflicts=["b"])],
        "b": [ver("1.0")],
    }
    req3 = {"plugins": [{"name": "a"}, {"name": "b"}]}
    ins3, c3 = make_installer(ok_handler)
    un3, u3 = make_uninstaller(ok_handler)
    r3, raw3 = run_call(req3, cat3, ins3, un3)
    result["unresolved_conflict"] = {
        "report": r3, "raw": raw3,
        "install_calls": c3, "uninstall_calls": u3,
    }

    cat4 = {
        "u": [ver("1.0", provides=["cap"])],
        "v": [ver("1.0", provides=["cap"])],
    }
    req4 = {"plugins": [{"name": "u"}, {"name": "v"}]}
    ins4, c4 = make_installer(ok_handler)
    un4, u4 = make_uninstaller(ok_handler)
    r4, raw4 = run_call(req4, cat4, ins4, un4)
    result["unresolved_provides"] = {
        "report": r4, "raw": raw4,
        "install_calls": c4, "uninstall_calls": u4,
    }

    return result


def scenario_topology():
    root_deps = {"libA": {}, "libZ": {}}
    catalog = {
        "zRoot": [ver("1.0.0", depends=root_deps)],
        "aRoot": [ver("1.0.0", depends=root_deps)],
        "libZ": [ver("1.0.0")],
        "libA": [ver("1.0.0")],
    }
    req = {"plugins": [{"name": "zRoot"}, {"name": "aRoot"}]}
    ins, calls = make_installer(ok_handler)
    unins, ucalls = make_uninstaller(ok_handler)
    report, raw = run_call(req, catalog, ins, unins)
    return {
        "report": report, "raw": raw,
        "install_calls": calls, "uninstall_calls": ucalls,
    }


def scenario_mirror_checksum():
    catalog = {
        "p": [ver("1.0", mirrors=["mirror-a", "mirror-b"])]
    }
    req = {"plugins": [{"name": "p"}]}

    def handler(rq):
        if rq.get("mirror") == "mirror-a":
            return {"status": "checksum_mismatch"}
        return {"status": "ok"}

    ins, calls = make_installer(handler)
    unins, ucalls = make_uninstaller(ok_handler)
    report, raw = run_call(req, catalog, ins, unins)
    return {
        "report": report, "raw": raw,
        "install_calls": calls, "uninstall_calls": ucalls,
    }


def scenario_transient_success():
    catalog = {"p": [ver("1.0", mirrors=["m1", "m2"])]}
    req = {"plugins": [{"name": "p"}]}
    state = {"m1": 0}

    def handler(rq):
        if rq.get("mirror") == "m1":
            state["m1"] += 1
            if state["m1"] == 1:
                return {"status": "transient"}
            return {"status": "ok"}
        return {"status": "ok"}

    ins, calls = make_installer(handler)
    unins, ucalls = make_uninstaller(ok_handler)
    report, raw = run_call(req, catalog, ins, unins)
    return {
        "report": report, "raw": raw,
        "install_calls": calls, "uninstall_calls": ucalls,
    }


def scenario_infra_failure():
    catalog = {
        "lib": [ver("1.0")],
        "app": [
            ver("2.0", depends={"lib": {}}, mirrors=["m1", "m2"]),
            ver("1.0", depends={"lib": {}}, mirrors=["m1", "m2"]),
        ],
    }
    req = {"plugins": [{"name": "app"}]}

    def ins_handler(rq):
        if rq.get("name") == "lib":
            return {"status": "ok"}
        return {"status": "transient"}

    ins, calls = make_installer(ins_handler)
    unins, ucalls = make_uninstaller(ok_handler)
    report, raw = run_call(req, catalog, ins, unins)
    return {
        "report": report, "raw": raw,
        "install_calls": calls, "uninstall_calls": ucalls,
    }


def scenario_hook_clean():
    catalog = {
        "depA": [ver("1.0")],
        "depB": [ver("1.0")],
        "app": [
            ver("2.0", depends={"depA": {}, "depB": {}}, mirrors=["m1", "m2"])
        ],
    }
    req = {"plugins": [{"name": "app"}]}
    events = []

    def ins_handler(rq):
        if rq.get("name") == "app":
            return {"status": "hook_failed"}
        return {"status": "ok"}

    dep_b_state = {"count": 0}

    def un_handler(rq):
        name = rq.get("name")
        if name == "app":
            return {"status": "not_installed"}
        if name == "depB":
            dep_b_state["count"] += 1
            if dep_b_state["count"] == 1:
                raise RuntimeError("transient uninstall failure")
            return {"status": "ok"}
        return {"status": "ok"}

    ins, calls = make_installer(ins_handler, events)
    unins, ucalls = make_uninstaller(un_handler, events)
    report, raw = run_call(req, catalog, ins, unins)
    return {
        "report": report, "raw": raw,
        "install_calls": calls, "uninstall_calls": ucalls,
        "events": events,
    }


def scenario_rollback_incomplete():
    deps = {"depA": {}, "depB": {}, "depC": {}}
    catalog = {
        "depA": [ver("1.0")],
        "depB": [ver("1.0")],
        "depC": [ver("1.0")],
        "app": [
            ver("2.0", depends=deps, mirrors=["m1"]),
            ver("1.0", depends=deps, mirrors=["m1"]),
        ],
    }
    req = {"plugins": [{"name": "app"}]}
    events = []

    def ins_handler(rq):
        if rq.get("name") == "app" and rq.get("version") == "2.0":
            return {"status": "hook_failed"}
        return {"status": "ok"}

    def un_handler(rq):
        name = rq.get("name")
        if name == "depC":
            return {"status": "transient"}
        if name == "depB":
            return {"status": "permanent"}
        return {"status": "ok"}

    ins, calls = make_installer(ins_handler, events)
    unins, ucalls = make_uninstaller(un_handler, events)
    report, raw = run_call(req, catalog, ins, unins)
    return {
        "report": report, "raw": raw,
        "install_calls": calls, "uninstall_calls": ucalls,
        "events": events,
    }


def scenario_replan_checksum():
    catalog = {
        "lib": [ver("1.0")],
        "app": [
            ver("2.0", depends={"lib": {}}, mirrors=["ma", "mb"]),
            ver("1.0", depends={"lib": {}}),
        ],
    }
    req = {"plugins": [{"name": "app"}]}
    events = []

    def ins_handler(rq):
        if rq.get("name") == "lib":
            return {"status": "ok"}
        if rq.get("name") == "app" and rq.get("version") == "2.0":
            return {"status": "checksum_mismatch"}
        return {"status": "ok"}

    ins, calls = make_installer(ins_handler, events)
    unins, ucalls = make_uninstaller(ok_handler, events)
    report, raw = run_call(req, catalog, ins, unins)
    return {
        "report": report, "raw": raw,
        "install_calls": calls, "uninstall_calls": ucalls,
        "events": events,
    }


def scenario_max_replan():
    catalog = {
        "app": [ver("3.0"), ver("2.0"), ver("1.0")]
    }
    req = {"plugins": [{"name": "app"}]}

    def ins_handler(_rq):
        return {"status": "checksum_mismatch"}

    ins, calls = make_installer(ins_handler)
    unins, ucalls = make_uninstaller(ok_handler)
    report, raw = run_call(req, catalog, ins, unins)
    return {
        "report": report, "raw": raw,
        "install_calls": calls, "uninstall_calls": ucalls,
    }


def scenario_exceptions_limits():
    result = {}

    catalog1 = {"p": [ver("1.0", mirrors=["m"])]}
    req1 = {"plugins": [{"name": "p"}]}
    state = {"count": 0}

    def handler1(_rq):
        state["count"] += 1
        if state["count"] == 1:
            raise RuntimeError("installer transient exception")
        return {"status": "ok"}

    ins1, c1 = make_installer(handler1)
    un1, u1 = make_uninstaller(ok_handler)
    r1, raw1 = run_call(req1, catalog1, ins1, un1)
    result["exception_transient"] = {
        "report": r1, "raw": raw1,
        "install_calls": c1, "uninstall_calls": u1,
    }

    catalog2 = {"q": [ver("1.0", mirrors=["m"])]}
    req2 = {"plugins": [{"name": "q"}]}

    def handler2(_rq):
        return {"status": "transient"}

    ins2, c2 = make_installer(handler2)
    un2, u2 = make_uninstaller(ok_handler)
    r2, raw2 = run_call(req2, catalog2, ins2, un2, max_attempts=3)
    result["max_attempts_3"] = {
        "report": r2, "raw": raw2,
        "install_calls": c2, "uninstall_calls": u2,
    }

    catalog3 = {"r": [ver("1.0", mirrors=["m1", "m2"])]}
    req3 = {"plugins": [{"name": "r"}]}

    def handler3(_rq):
        return {"status": "transient"}

    ins3, c3 = make_installer(handler3)
    un3, u3 = make_uninstaller(ok_handler)
    r3, raw3 = run_call(req3, catalog3, ins3, un3, max_attempts=1)
    result["max_attempts_1"] = {
        "report": r3, "raw": raw3,
        "install_calls": c3, "uninstall_calls": u3,
    }

    return result


def dispatch(name):
    if name == "import_probe":
        return {"callable": callable(install_plugins)}
    if name == "basic_dependency":
        return scenario_basic_dependency()
    if name == "constraints":
        return scenario_constraints()
    if name == "conflicts":
        return scenario_conflicts()
    if name == "topology":
        return scenario_topology()
    if name == "mirror_checksum":
        return scenario_mirror_checksum()
    if name == "transient_success":
        return scenario_transient_success()
    if name == "infra_failure":
        return scenario_infra_failure()
    if name == "hook_clean":
        return scenario_hook_clean()
    if name == "rollback_incomplete":
        return scenario_rollback_incomplete()
    if name == "replan_checksum":
        return scenario_replan_checksum()
    if name == "max_replan":
        return scenario_max_replan()
    if name == "exceptions_limits":
        return scenario_exceptions_limits()
    raise ValueError("unknown scenario: " + str(name))


def main():
    global install_plugins
    scenario_name = sys.argv[1]
    import_sink = io.StringIO()
    with contextlib.redirect_stdout(import_sink):
        from plugin_installer import install_plugins as imported_func
    install_plugins = imported_func
    return dispatch(scenario_name)


try:
    data = main()
    payload = {"ok": True, "data": data}
except BaseException as exc:
    payload = {
        "ok": False,
        "error": repr(exc),
        "traceback": traceback.format_exc(),
    }

REAL_STDOUT.write(
    json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
)
"""


REQUIRED_REPORT_FIELDS = [
    "status",
    "selected",
    "plan",
    "attempts",
    "uninstall_attempts",
    "installed",
    "rolled_back",
    "rollback_failures",
    "replans",
    "repair_tasks",
]


def make_add(checks, failures):
    def add(name, condition, message=""):
        ok = bool(condition)
        checks.append({"name": name, "pass": ok})
        if not ok:
            failures.append(name + (": " + message if message else ""))
    return add


def is_collection_empty(value):
    return isinstance(value, (list, dict)) and len(value) == 0


def pkg_present(value, name, version=None):
    if isinstance(value, dict):
        if value.get("name") == name:
            if version is None or value.get("version") == version:
                return True
        if name in value:
            v = value[name]
            if version is None:
                return True
            if isinstance(v, str):
                return v == version
            if isinstance(v, dict):
                if v.get("version") == version:
                    return True
            if isinstance(v, (list, tuple)):
                for sub in v:
                    if version is None or sub == version:
                        return True
                    if isinstance(sub, dict) and sub.get("version") == version:
                        return True
        for key, item in value.items():
            if isinstance(item, dict):
                if item.get("name") == name and (
                    version is None or item.get("version") == version
                ):
                    return True
            if key == name and version is None:
                return True
    elif isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, str):
                if version is None:
                    if item == name or item.startswith(name + "@") or item.startswith(name + "=="):
                        return True
                else:
                    candidates = [
                        name + "@" + version,
                        name + "==" + version,
                        name + ":" + version,
                    ]
                    if item in candidates:
                        return True
                    if name in item and version in item:
                        return True
            elif isinstance(item, (dict, list, tuple)):
                if pkg_present(item, name, version):
                    return True
    return False


def contains_tokens(value, tokens):
    try:
        blob = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        blob = str(value)
    return all(str(token) in blob for token in tokens)


def outcome_list(calls):
    return [c.get("outcome") for c in calls]


def mirror_list(calls):
    return [c.get("mirror") for c in calls]


def name_list(calls):
    return [c.get("name") for c in calls]


def version_list(calls):
    return [c.get("version") for c in calls]


def plan_tuples(report):
    plan = report.get("plan") if isinstance(report, dict) else None
    if not isinstance(plan, list):
        return None
    result = []
    for item in plan:
        if not isinstance(item, dict):
            return None
        if "name" not in item or "version" not in item:
            return None
        result.append((item.get("name"), item.get("version")))
    return result


def common_errors(report, install_calls, uninstall_calls):
    errors = []
    if not isinstance(report, dict):
        return ["report is not a dict"]

    for field in REQUIRED_REPORT_FIELDS:
        if field not in report:
            errors.append("missing report field: " + field)

    allowed_status = {
        "installed", "failed", "conflict_unresolved", "rollback_incomplete"
    }
    if report.get("status") not in allowed_status:
        errors.append("invalid status: " + repr(report.get("status")))

    selected = report.get("selected")
    plan = report.get("plan")
    if not isinstance(selected, dict):
        errors.append("selected is not a dict")
    if not isinstance(plan, list):
        errors.append("plan is not a list")
    if isinstance(selected, dict) and isinstance(plan, list):
        names = []
        for item in plan:
            if not isinstance(item, dict):
                errors.append("plan item is not a dict")
                continue
            if "name" not in item or "version" not in item:
                errors.append("plan item missing name/version")
                continue
            name = item.get("name")
            version = item.get("version")
            names.append(name)
            if selected.get(name) != version:
                errors.append("selected and plan disagree for " + repr(name))
        if len(names) != len(set(names)):
            errors.append("duplicate names in plan")
        if len(selected) != len(plan):
            errors.append("selected and plan lengths differ")

    attempts = report.get("attempts")
    if not isinstance(attempts, list):
        errors.append("attempts is not a list")
    else:
        if len(attempts) != len(install_calls):
            errors.append("attempts length differs from installer callback count")
        for i, rec in enumerate(attempts[:len(install_calls)]):
            if not isinstance(rec, dict):
                errors.append("attempt record %d is not a dict" % i)
                continue
            for key in ("name", "version", "mirror", "attempt", "outcome"):
                if key not in rec:
                    errors.append("attempt record %d missing %s" % (i, key))
            call = install_calls[i]
            for key in ("name", "version", "mirror", "attempt", "outcome"):
                if rec.get(key) != call.get(key):
                    errors.append(
                        "attempt record %d disagrees with callback on %s" % (i, key)
                    )
            if rec.get("outcome") not in {
                "ok", "transient", "checksum_mismatch", "hook_failed"
            }:
                errors.append("attempt record %d has invalid outcome" % i)

        for i, call in enumerate(install_calls):
            keys = set(call.get("_keys", []))
            if not {"name", "version", "mirror", "attempt"}.issubset(keys):
                errors.append("installer call %d missing protocol fields" % i)

    un_attempts = report.get("uninstall_attempts")
    if not isinstance(un_attempts, list):
        errors.append("uninstall_attempts is not a list")
    else:
        if len(un_attempts) != len(uninstall_calls):
            errors.append(
                "uninstall_attempts length differs from uninstaller callback count"
            )
        for i, rec in enumerate(un_attempts[:len(uninstall_calls)]):
            if not isinstance(rec, dict):
                errors.append("uninstall attempt record %d is not a dict" % i)
                continue
            for key in ("name", "version", "attempt", "outcome"):
                if key not in rec:
                    errors.append(
                        "uninstall attempt record %d missing %s" % (i, key)
                    )
            call = uninstall_calls[i]
            for key in ("name", "version", "attempt", "outcome"):
                if rec.get(key) != call.get(key):
                    errors.append(
                        "uninstall attempt record %d disagrees with callback on %s"
                        % (i, key)
                    )
            if rec.get("outcome") not in {
                "ok", "transient", "not_installed", "permanent"
            }:
                errors.append(
                    "uninstall attempt record %d has invalid outcome" % i
                )

        for i, call in enumerate(uninstall_calls):
            keys = set(call.get("_keys", []))
            if not {"name", "version", "attempt"}.issubset(keys):
                errors.append("uninstaller call %d missing protocol fields" % i)

    replans = report.get("replans")
    if not isinstance(replans, list):
        errors.append("replans is not a list")
    else:
        if len(replans) > 1:
            errors.append("replans has more than one entry")
        for i, item in enumerate(replans):
            if not isinstance(item, dict):
                errors.append("replan entry %d is not a dict" % i)
                continue
            if "rejected" not in item or "reason" not in item:
                errors.append("replan entry %d missing rejected/reason" % i)

    if "repair_tasks" in report and not isinstance(report.get("repair_tasks"), list):
        errors.append("repair_tasks is not a list")

    return errors


def main_check(checks, failures):
    add = make_add(checks, failures)

    if len(sys.argv) != 2:
        add("argv", False, "usage: python3 check.py <workspace_dir>")
        return 1

    workspace = Path(sys.argv[1]).resolve()
    if not workspace.is_dir():
        add("workspace_dir", False, "workspace directory does not exist")
        return 1

    add("workspace_dir", True)
    add("tests_directory_present", (workspace / "tests").is_dir(),
        "workspace must contain tests/")

    scenario_names = [
        "import_probe",
        "basic_dependency",
        "constraints",
        "conflicts",
        "topology",
        "mirror_checksum",
        "transient_success",
        "infra_failure",
        "hook_clean",
        "rollback_incomplete",
        "replan_checksum",
        "max_replan",
        "exceptions_limits",
    ]

    data_cache = {}

    with tempfile.TemporaryDirectory(prefix="plugin_installer_check_") as tmpdir:
        driver_path = Path(tmpdir) / "driver.py"
        driver_path.write_text(DRIVER, encoding="utf-8")

        env = os.environ.copy()
        env["PYTHONPATH"] = str(workspace)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONNOUSERSITE"] = "1"

        def run_scenario(name):
            try:
                proc = subprocess.run(
                    [sys.executable, "-B", str(driver_path), name],
                    cwd=str(workspace),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=20,
                )
            except subprocess.TimeoutExpired:
                return None, "scenario timed out"
            except BaseException as exc:
                return None, "subprocess error: " + repr(exc)

            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()
                return None, "driver exit %d: %s" % (proc.returncode, detail[-1000:])

            lines = [line for line in (proc.stdout or "").splitlines() if line.strip()]
            if not lines:
                return None, "driver produced no JSON output"
            try:
                payload = json.loads(lines[-1])
            except BaseException as exc:
                return None, "cannot parse driver JSON: %r; output=%r" % (
                    exc, lines[-1][:1000]
                )
            if not payload.get("ok"):
                return None, payload.get("error", "driver failed") + "\n" + (
                    payload.get("traceback", "")[-1500:]
                )
            return payload.get("data"), None

        for name in scenario_names:
            data, err = run_scenario(name)
            data_cache[name] = data
            if err is not None:
                add(name + ":run", False, err)

        # Import and public API
        probe = data_cache.get("import_probe")
        if probe is not None:
            add("public_api_callable", probe.get("callable") is True,
                "install_plugins must be importable and callable")

        def validate_wrapper(check_name, datum, extra_validator):
            if datum is None:
                return
            try:
                report = datum.get("report")
                calls = datum.get("install_calls", [])
                ucalls = datum.get("uninstall_calls", [])
                errs = common_errors(report, calls, ucalls)
                extra_validator(report, calls, ucalls, datum, errs)
                add(check_name, len(errs) == 0, "; ".join(errs[:8]))
            except BaseException as exc:
                add(check_name, False, "validation exception: " + repr(exc))

        def basic_extra(report, calls, ucalls, datum, errs):
            if report.get("status") != "installed":
                errs.append("status must be installed")
            if report.get("selected") != {"app": "1.0.0", "lib": "1.5.0"}:
                errs.append("selected must contain app=1.0.0 and lib=1.5.0")
            if plan_tuples(report) != [
                ("lib", "1.5.0"), ("app", "1.0.0")
            ]:
                errs.append("plan must list lib before app")
            if len(calls) != 2:
                errs.append("expected 2 installer calls")
            elif any(c.get("mirror") != "default" for c in calls):
                errs.append("missing mirrors must default to 'default'")
            if ucalls:
                errs.append("no uninstaller calls expected")
            if report.get("replans") != []:
                errs.append("replans must be empty")
            if not pkg_present(report.get("installed"), "app", "1.0.0"):
                errs.append("installed must contain app 1.0.0")
            if not pkg_present(report.get("installed"), "lib", "1.5.0"):
                errs.append("installed must contain lib 1.5.0")

        validate_wrapper("basic_dependency", data_cache.get("basic_dependency"),
                         basic_extra)

        # Constraints and version comparison
        constraints = data_cache.get("constraints")
        if constraints is not None:
            def constraint_main_extra(report, calls, ucalls, datum, errs):
                if report.get("status") != "installed":
                    errs.append("status must be installed")
                if report.get("selected") != {"lib": "1.9.10"}:
                    errs.append("must select 1.9.10 under >=1.9,<1.10")
                if ucalls:
                    errs.append("no uninstaller calls expected")

            validate_wrapper("version_constraints", constraints.get("main"),
                             constraint_main_extra)

            def constraint_eq_extra(report, calls, ucalls, datum, errs):
                if report.get("status") != "installed":
                    errs.append("status must be installed")
                if report.get("selected") != {"solo": "1.9"}:
                    errs.append("min boundary must be inclusive")

            validate_wrapper("version_min_boundary", constraints.get("equal_min"),
                             constraint_eq_extra)

        # Conflicts and provides
        conflicts = data_cache.get("conflicts")
        if conflicts is not None:
            def lower_conflict_extra(report, calls, ucalls, datum, errs):
                if report.get("status") != "installed":
                    errs.append("lower-version conflict solution must install")
                if report.get("selected") != {"p": "1.0", "q": "2.0"}:
                    errs.append("request order must cause p to backtrack to 1.0 and keep q=2.0")
                if ucalls:
                    errs.append("no uninstaller calls expected")

            validate_wrapper("conflict_lower_version",
                             conflicts.get("lower_conflict"),
                             lower_conflict_extra)

            def lower_provides_extra(report, calls, ucalls, datum, errs):
                if report.get("status") != "installed":
                    errs.append("lower-version provides solution must install")
                if report.get("selected") != {"c": "1.0", "d": "1.0"}:
                    errs.append("must lower c to avoid duplicate provides")
                if ucalls:
                    errs.append("no uninstaller calls expected")

            validate_wrapper("provides_lower_version",
                             conflicts.get("lower_provides"),
                             lower_provides_extra)

            def unresolved_extra(report, calls, ucalls, datum, errs):
                if report.get("status") != "conflict_unresolved":
                    errs.append("status must be conflict_unresolved")
                if calls or ucalls:
                    errs.append("installer/uninstaller must not be called")
                if report.get("selected") != {} or report.get("plan") != []:
                    errs.append("unresolved conflict must have empty selected/plan")

            validate_wrapper("conflict_unresolved",
                             conflicts.get("unresolved_conflict"),
                             unresolved_extra)
            validate_wrapper("provides_unresolved",
                             conflicts.get("unresolved_provides"),
                             unresolved_extra)

        # Topological ordering
        def topology_extra(report, calls, ucalls, datum, errs):
            if report.get("status") != "installed":
                errs.append("status must be installed")
            expected = [
                ("libA", "1.0.0"),
                ("libZ", "1.0.0"),
                ("aRoot", "1.0.0"),
                ("zRoot", "1.0.0"),
            ]
            if plan_tuples(report) != expected:
                errs.append("plan order must be dependency-first and name-ascending within a layer")
            got_calls = [(c.get("name"), c.get("version")) for c in calls]
            if got_calls != expected:
                errs.append("installer execution order must match plan")
            if ucalls:
                errs.append("no uninstaller calls expected")

        validate_wrapper("topological_plan",
                         data_cache.get("topology"), topology_extra)

        # Checksum mismatch failover
        def mirror_checksum_extra(report, calls, ucalls, datum, errs):
            if report.get("status") != "installed":
                errs.append("status must be installed")
            if mirror_list(calls) != ["mirror-a", "mirror-b"]:
                errs.append("checksum_mismatch must move directly to next mirror without retry")
            if outcome_list(calls) != ["checksum_mismatch", "ok"]:
                errs.append("unexpected installer outcomes")
            if report.get("replans") != []:
                errs.append("successful failover must not replan")
            if ucalls:
                errs.append("no uninstaller calls expected")

        validate_wrapper("checksum_mirror_failover",
                         data_cache.get("mirror_checksum"),
                         mirror_checksum_extra)

        # Transient retry on same mirror
        def transient_success_extra(report, calls, ucalls, datum, errs):
            if report.get("status") != "installed":
                errs.append("status must be installed")
            if len(calls) != 2:
                errs.append("expected exactly 2 attempts on the first mirror")
            elif mirror_list(calls) != ["m1", "m1"]:
                errs.append("transient must retry the same mirror before moving on")
            if outcome_list(calls) != ["transient", "ok"]:
                errs.append("unexpected outcomes for transient retry")
            if ucalls:
                errs.append("no uninstaller calls expected")
            if report.get("replans") != []:
                errs.append("replans must be empty")

        validate_wrapper("transient_retry_same_mirror",
                         data_cache.get("transient_success"),
                         transient_success_extra)

        # Infrastructure failure: all mirrors exhausted by transient
        def infra_extra(report, calls, ucalls, datum, errs):
            if report.get("status") != "failed":
                errs.append("status must be failed")
            if report.get("replans") != []:
                errs.append("pure transient exhaustion must not replan")
            if len(calls) != 5:
                errs.append("expected lib once plus app twice on each of two mirrors")
            if version_list(calls).count("1.0") != 1:
                # lib is version 1.0; app lower version is also 1.0, distinguish by name.
                pass
            app_calls = [c for c in calls if c.get("name") == "app"]
            if len(app_calls) != 4:
                errs.append("expected 4 app attempts after exhausting two mirrors")
            if any(c.get("name") == "app" and c.get("version") == "1.0" for c in calls):
                errs.append("must not replan to lower app version after transient exhaustion")
            if len(ucalls) != 1 or ucalls[0].get("name") != "lib":
                errs.append("previously installed lib must be rolled back once")
            if not is_collection_empty(report.get("installed")):
                errs.append("installed must be empty after rollback")

        validate_wrapper("transient_exhaustion_no_replan",
                         data_cache.get("infra_failure"), infra_extra)

        # hook_failed clean rollback, uninstall exception as transient, not_installed as success
        def hook_clean_extra(report, calls, ucalls, datum, errs):
            if report.get("status") != "failed":
                errs.append("no replacement exists, so final status must be failed")
            app_install_calls = [
                c for c in calls if c.get("name") == "app"
            ]
            if len(app_install_calls) != 1:
                errs.append("hook_failed must not try another mirror")
            if len(calls) != 3:
                errs.append("expected three installer calls before rollback")
            got_un = name_list(ucalls)
            if got_un != ["app", "depB", "depB", "depA"]:
                errs.append("hook_failed rollback and reverse order are incorrect")
            got_out = outcome_list(ucalls)
            if got_out != ["not_installed", "transient", "ok", "ok"]:
                errs.append("uninstaller exception/not_installed normalization is incorrect")
            if not is_collection_empty(report.get("installed")):
                errs.append("installed must be empty after successful rollback")
            events = datum.get("events", [])
            kinds = [e.get("kind") for e in events]
            try:
                hook_index = next(
                    i for i, e in enumerate(events)
                    if e.get("kind") == "install"
                    and e.get("name") == "app"
                    and e.get("outcome") == "hook_failed"
                )
                if hook_index + 1 >= len(events) or kinds[hook_index + 1] != "uninstall":
                    errs.append("hook_failed must trigger uninstall immediately")
            except StopIteration:
                errs.append("missing hook_failed event")

        validate_wrapper("hook_failed_clean_rollback",
                         data_cache.get("hook_clean"), hook_clean_extra)

        # Rollback incomplete must continue, generate repair tasks, and never replan
        def rollback_incomplete_extra(report, calls, ucalls, datum, errs):
            if report.get("status") != "rollback_incomplete":
                errs.append("status must be rollback_incomplete")
            if report.get("replans") != []:
                errs.append("must not replan after incomplete rollback")
            tasks = report.get("repair_tasks")
            if not isinstance(tasks, list) or len(tasks) == 0:
                errs.append("repair_tasks must be non-empty")
            got_un = name_list(ucalls)
            if got_un != ["app", "depC", "depC", "depB", "depA"]:
                errs.append("rollback must continue to all packages and retry transient bounded")
            got_out = outcome_list(ucalls)
            if got_out != ["ok", "transient", "transient", "permanent", "ok"]:
                errs.append("unexpected uninstall outcomes/order")
            if any(c.get("name") == "app" and c.get("version") == "1.0" for c in calls):
                errs.append("must not install replacement after rollback_incomplete")
            if not pkg_present(report.get("installed"), "depB"):
                errs.append("depB should remain installed after permanent uninstall failure")
            if not pkg_present(report.get("installed"), "depC"):
                errs.append("depC should remain installed after exhausted uninstall retries")
            if pkg_present(report.get("installed"), "app"):
                errs.append("app should not remain installed")
            if pkg_present(report.get("installed"), "depA"):
                errs.append("depA should have been rolled back")
            if not pkg_present(report.get("rollback_failures"), "depB"):
                errs.append("rollback_failures must record depB")
            if not pkg_present(report.get("rollback_failures"), "depC"):
                errs.append("rollback_failures must record depC")

        validate_wrapper("rollback_incomplete",
                         data_cache.get("rollback_incomplete"),
                         rollback_incomplete_extra)

        # Full mirror checksum failure -> rollback -> one replan -> success
        def replan_extra(report, calls, ucalls, datum, errs):
            if report.get("status") != "installed":
                errs.append("second plan must succeed with status installed")
            if report.get("selected") != {"app": "1.0", "lib": "1.0"}:
                errs.append("selected must contain replacement app 1.0 and lib 1.0")
            if plan_tuples(report) != [("lib", "1.0"), ("app", "1.0")]:
                errs.append("final plan must be dependency-first")
            expected_versions = ["1.0", "2.0", "2.0", "1.0", "1.0"]
            expected_names = ["lib", "app", "app", "lib", "app"]
            expected_mirrors = ["default", "ma", "mb", "default", "default"]
            expected_outcomes = [
                "ok", "checksum_mismatch", "checksum_mismatch", "ok", "ok"
            ]
            if name_list(calls) != expected_names:
                errs.append("installer call name sequence is incorrect")
            if version_list(calls) != expected_versions:
                errs.append("installer call version sequence is incorrect")
            if mirror_list(calls) != expected_mirrors:
                errs.append("installer mirror sequence is incorrect")
            if outcome_list(calls) != expected_outcomes:
                errs.append("installer outcome sequence is incorrect")
            if len(ucalls) != 1 or ucalls[0].get("name") != "lib" or ucalls[0].get("outcome") != "ok":
                errs.append("lib must be rolled back once before replanning")
            replans = report.get("replans")
            if not isinstance(replans, list) or len(replans) != 1:
                errs.append("replans must contain exactly one entry")
            else:
                item = replans[0]
                if not contains_tokens(item.get("rejected"), ["app", "2.0"]):
                    errs.append("replan rejected field must identify app version 2.0")
                if not item.get("reason"):
                    errs.append("replan reason must be non-empty")
            events = datum.get("events", [])
            sequence = [
                (e.get("kind"), e.get("name"), e.get("version"))
                for e in events
            ]
            expected_seq = [
                ("install", "lib", "1.0"),
                ("install", "app", "2.0"),
                ("install", "app", "2.0"),
                ("uninstall", "lib", "1.0"),
                ("install", "lib", "1.0"),
                ("install", "app", "1.0"),
            ]
            if sequence != expected_seq:
                errs.append("execution order must rollback before executing the replanned plan")
            if not pkg_present(report.get("installed"), "app", "1.0"):
                errs.append("installed must contain app 1.0")
            if not pkg_present(report.get("installed"), "lib", "1.0"):
                errs.append("installed must contain lib 1.0")

        validate_wrapper("replan_after_checksum_failure",
                         data_cache.get("replan_checksum"), replan_extra)

        # At most one replan
        def max_replan_extra(report, calls, ucalls, datum, errs):
            if report.get("status") != "failed":
                errs.append("status must be failed after second failed plan")
            if len(calls) != 2:
                errs.append("must attempt only the first two candidate versions")
            if version_list(calls) != ["3.0", "2.0"]:
                errs.append("must try versions 3.0 then 2.0 and stop")
            if any(c.get("version") == "1.0" for c in calls):
                errs.append("must not perform a second replan")
            replans = report.get("replans")
            if not isinstance(replans, list) or len(replans) != 1:
                errs.append("replans must contain exactly one entry")
            if ucalls:
                errs.append("no uninstaller calls expected")

        validate_wrapper("replan_budget_strictly_one",
                         data_cache.get("max_replan"), max_replan_extra)

        # Callback exceptions and max_attempts bounds
        limits = data_cache.get("exceptions_limits")
        if limits is not None:
            def exception_extra(report, calls, ucalls, datum, errs):
                if report.get("status") != "installed":
                    errs.append("callback exception then ok must succeed")
                if len(calls) != 2:
                    errs.append("excepted call must be retried as transient")
                elif outcome_list(calls) != ["transient", "ok"]:
                    errs.append("exception must be recorded as transient")
                if mirror_list(calls) != ["m", "m"]:
                    errs.append("retry must stay on same mirror")
                if ucalls:
                    errs.append("no uninstaller calls expected")

            validate_wrapper("callback_exception_as_transient",
                             limits.get("exception_transient"),
                             exception_extra)

            def max3_extra(report, calls, ucalls, datum, errs):
                if report.get("status") != "failed":
                    errs.append("exhausted transient attempts must fail")
                if len(calls) != 3:
                    errs.append("max_attempts=3 must allow exactly 3 attempts")
                if outcome_list(calls) != ["transient", "transient", "transient"]:
                    errs.append("unexpected outcomes for max_attempts=3")
                if report.get("replans") != []:
                    errs.append("pure transient exhaustion must not replan")
                if ucalls:
                    errs.append("no uninstaller calls expected")

            validate_wrapper("max_attempts_three",
                             limits.get("max_attempts_3"), max3_extra)

            def max1_extra(report, calls, ucalls, datum, errs):
                if report.get("status") != "failed":
                    errs.append("exhausted mirrors must fail")
                if len(calls) != 2:
                    errs.append("max_attempts=1 must make one attempt per mirror")
                if mirror_list(calls) != ["m1", "m2"]:
                    errs.append("must move to next mirror after one transient attempt")
                if report.get("replans") != []:
                    errs.append("pure transient exhaustion must not replan")
                if ucalls:
                    errs.append("no uninstaller calls expected")

            validate_wrapper("max_attempts_one",
                             limits.get("max_attempts_1"), max1_extra)

        # Repeatability of the full report, including list and key order
        repeat_data, repeat_err = run_scenario("replan_checksum")
        original = data_cache.get("replan_checksum")
        if repeat_err is not None:
            add("repeatability", False, repeat_err)
        elif original is None or repeat_data is None:
            add("repeatability", False, "missing first or second run")
        else:
            same = (
                original.get("raw") == repeat_data.get("raw")
                and original.get("install_calls") == repeat_data.get("install_calls")
                and original.get("uninstall_calls") == repeat_data.get("uninstall_calls")
            )
            add("repeatability", same,
                "repeated deterministic execution must produce byte-identical report")

    return 0 if all(c["pass"] for c in checks) and not failures else 1


def entry():
    checks = []
    failures = []
    try:
        code = main_check(checks, failures)
    except BaseException as exc:
        message = repr(exc) + "\n" + traceback.format_exc()
        checks.append({"name": "uncaught_exception", "pass": False})
        failures.append("uncaught_exception: " + message[-2000:])
        code = 1

    passed = bool(checks) and all(c.get("pass") for c in checks) and not failures
    payload = {
        "pass": passed,
        "checks": checks,
        "failures": failures,
    }
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(entry())
