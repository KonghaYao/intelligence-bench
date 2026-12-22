import copy
import json
import os
import subprocess
import sys
import tempfile
import types


def emit(checks, failures):
    payload = {
        "pass": len(failures) == 0,
        "checks": checks,
        "failures": failures,
    }
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    return 0 if payload["pass"] else 1


def main():
    checks = []
    failures = []

    def record(name, cond, msg=""):
        ok = bool(cond)
        checks.append({"name": name, "pass": ok})
        if not ok:
            text = str(msg)
            if len(text) > 1000:
                text = text[:1000] + "..."
            failures.append(name + (": " + text if text else ""))

    if len(sys.argv) != 2:
        record("command_line_argument", False, "usage: python3 check.py <workspace_dir>")
        return emit(checks, failures)

    workspace = os.path.abspath(sys.argv[1])
    if not os.path.isdir(workspace):
        record("workspace_exists", False, workspace)
        return emit(checks, failures)

    def run_cli(args, timeout=30):
        env = os.environ.copy()
        env["PYTHONPATH"] = workspace
        try:
            return subprocess.run(
                [sys.executable, "-m", "lakeplan"] + list(args),
                cwd=workspace,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except Exception as exc:
            return types.SimpleNamespace(
                returncode=125,
                stdout="",
                stderr="CHECK_RUNNER_ERROR: " + repr(exc),
            )

    def write_json(path, obj):
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")

    def read_json(path):
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    base_catalog = {
        "tables": [
            {
                "name": "orders",
                "columns": [
                    {"name": "id", "type": "int", "nullable": False},
                    {"name": "amount", "type": "int", "nullable": False},
                    {"name": "legacy_code", "type": "string", "nullable": True},
                ],
                "readers": ["bi"],
            },
            {
                "name": "events",
                "columns": [
                    {"name": "id", "type": "int", "nullable": False},
                ],
                "readers": ["bi"],
            },
        ],
        "readers": {
            "bi": ["int", "string"],
        },
    }

    base_policy = {
        "versions": ["q1", "q2", "q3", "q4"],
        "window_capacity": 3,
        "min_compat_window": 1,
        "changes": [
            {
                "id": "ren-amount",
                "table": "orders",
                "op": "rename",
                "from": "amount",
                "to": "total_amount",
                "type": "decimal",
            },
            {
                "id": "drop-code",
                "table": "orders",
                "op": "drop",
                "column": "legacy_code",
            },
            {
                "id": "add-source",
                "table": "events",
                "op": "add",
                "column": "source",
                "type": "string",
                "nullable": True,
            },
        ],
        "reader_upgrades": [
            {"id": "up-bi-decimal", "reader": "bi", "add_type": "decimal"},
        ],
    }

    def find_change(policy, change_id):
        for item in policy.get("changes", []):
            if item.get("id") == change_id:
                return item
        return None

    def find_step_location(evolution, step_id):
        for vi, version in enumerate(evolution.get("versions", [])):
            for si, step in enumerate(version.get("steps", [])):
                if step.get("id") == step_id:
                    return vi, si, step
        return None

    def remove_step(evolution, step_id):
        removed = None
        for version in evolution.get("versions", []):
            old_steps = version.get("steps", [])
            new_steps = []
            for step in old_steps:
                if step.get("id") == step_id and removed is None:
                    removed = step
                else:
                    new_steps.append(step)
            version["steps"] = new_steps
            try:
                version["used_capacity"] = sum(
                    int(step.get("cost", 1)) for step in new_steps
                )
            except Exception:
                version["used_capacity"] = len(new_steps)
        summary = evolution.get("summary")
        if isinstance(summary, dict):
            total = 0
            for version in evolution.get("versions", []):
                total += len(version.get("steps", []))
            summary["total_steps"] = total
        return removed

    def extract_columns(state_obj, table_name):
        if not isinstance(state_obj, dict):
            return None
        table_states = state_obj.get("table_states")
        if table_states is None:
            return None

        entry = None
        if isinstance(table_states, dict):
            entry = table_states.get(table_name)
            if entry is None:
                nested = table_states.get("tables")
                if isinstance(nested, dict):
                    entry = nested.get(table_name)
                elif isinstance(nested, list):
                    for item in nested:
                        if isinstance(item, dict) and item.get("name") == table_name:
                            entry = item
                            break
        elif isinstance(table_states, list):
            for item in table_states:
                if isinstance(item, dict) and item.get("name") == table_name:
                    entry = item
                    break

        if entry is None:
            return None

        if isinstance(entry, dict) and "columns" in entry:
            cols = entry["columns"]
        else:
            cols = entry

        result = {}
        if isinstance(cols, list):
            for col in cols:
                if isinstance(col, dict):
                    name = col.get("name", col.get("column"))
                    if name is not None:
                        result[str(name)] = col
                elif isinstance(col, str):
                    result[col] = {}
        elif isinstance(cols, dict):
            for name, value in cols.items():
                if isinstance(value, dict):
                    result[str(name)] = value
                else:
                    result[str(name)] = {"type": value}
        else:
            return None
        return result

    def extract_reader_types(state_obj, reader_name):
        if not isinstance(state_obj, dict):
            return []
        reader_types = state_obj.get("reader_types")
        value = None

        if isinstance(reader_types, dict):
            value = reader_types.get(reader_name)
            if isinstance(value, dict):
                value = value.get(
                    "supported_types",
                    value.get("types", value.get("add_types")),
                )
        elif isinstance(reader_types, list):
            for item in reader_types:
                if isinstance(item, dict) and (
                    item.get("reader") == reader_name
                    or item.get("name") == reader_name
                ):
                    value = item.get(
                        "supported_types",
                        item.get("types", item.get("type")),
                    )
                    break

        if value is None:
            return []
        if isinstance(value, list):
            return [str(x) for x in value]
        if isinstance(value, str):
            return [value]
        if isinstance(value, dict):
            return [str(k) for k, v in value.items() if v]
        return []

    def schema_ok_for_plan(evolution, policy):
        errors = []
        if not isinstance(evolution, dict):
            return ["evolution is not an object"]
        versions = evolution.get("versions")
        if not isinstance(versions, list):
            return ["versions is not an array"]
        expected_versions = list(policy["versions"])
        actual_versions = [
            v.get("version") if isinstance(v, dict) else None for v in versions
        ]
        if actual_versions != expected_versions:
            errors.append(
                "versions mismatch: expected {!r}, got {!r}".format(
                    expected_versions, actual_versions
                )
            )

        all_step_ids = []
        loc = {}
        total_cost = 0
        cap = policy["window_capacity"]

        for vi, version in enumerate(versions):
            if not isinstance(version, dict):
                errors.append("version entry {} is not an object".format(vi))
                continue
            ver_name = version.get("version")
            steps = version.get("steps")
            if not isinstance(steps, list):
                errors.append("{} steps is not an array".format(ver_name))
                continue
            ids = []
            costs = []
            for step in steps:
                if not isinstance(step, dict):
                    errors.append("{} contains non-object step".format(ver_name))
                    continue
                for key in ("id", "kind", "table", "change", "cost"):
                    if key not in step:
                        errors.append(
                            "{} step {} missing field {}".format(
                                ver_name, step.get("id"), key
                            )
                        )
                sid = step.get("id")
                if not isinstance(sid, str) or not sid:
                    errors.append("{} has invalid step id".format(ver_name))
                else:
                    ids.append(sid)
                    if sid in loc:
                        errors.append("duplicate step id {}".format(sid))
                    else:
                        loc[sid] = (vi, step)
                kind = step.get("kind")
                valid_kinds = {
                    "expand",
                    "backfill",
                    "contract",
                    "deprecate",
                    "reader_upgrade",
                }
                if kind not in valid_kinds:
                    errors.append(
                        "{} step {} has invalid kind {}".format(
                            ver_name, sid, kind
                        )
                    )
                if kind == "reader_upgrade":
                    if "reader" not in step or "add_type" not in step:
                        errors.append(
                            "reader_upgrade step {} lacks reader/add_type".format(sid)
                        )
                try:
                    cost = int(step.get("cost"))
                except Exception:
                    cost = None
                if cost != 1:
                    errors.append("step {} cost is not 1".format(sid))
                costs.append(1)
                all_step_ids.append(sid)

            if ids != sorted(ids):
                errors.append("{} steps are not sorted by id".format(ver_name))
            declared_used = version.get("used_capacity")
            actual_used = sum(costs)
            total_cost += actual_used
            if declared_used != actual_used:
                errors.append(
                    "{} used_capacity {} != actual {}".format(
                        ver_name, declared_used, actual_used
                    )
                )
            if actual_used > cap:
                errors.append(
                    "{} used_capacity {} exceeds capacity {}".format(
                        ver_name, actual_used, cap
                    )
                )
            if version.get("checkpoint") != "lake-" + str(ver_name):
                errors.append(
                    "{} checkpoint is {!r}".format(
                        ver_name, version.get("checkpoint")
                    )
                )

        expected_ids = {
            "up-bi-decimal",
            "ren-amount:expand",
            "ren-amount:backfill",
            "ren-amount:contract",
            "drop-code:deprecate",
            "drop-code:contract",
            "add-source:expand",
        }
        if set(all_step_ids) != expected_ids:
            errors.append(
                "step id set mismatch: expected {!r}, got {!r}".format(
                    sorted(expected_ids), sorted(set(all_step_ids))
                )
            )

        expected_kinds = {
            "up-bi-decimal": "reader_upgrade",
            "ren-amount:expand": "expand",
            "ren-amount:backfill": "backfill",
            "ren-amount:contract": "contract",
            "drop-code:deprecate": "deprecate",
            "drop-code:contract": "contract",
            "add-source:expand": "expand",
        }
        expected_table_change = {
            "ren-amount:expand": ("orders", "ren-amount"),
            "ren-amount:backfill": ("orders", "ren-amount"),
            "ren-amount:contract": ("orders", "ren-amount"),
            "drop-code:deprecate": ("orders", "drop-code"),
            "drop-code:contract": ("orders", "drop-code"),
            "add-source:expand": ("events", "add-source"),
        }
        for sid, expected_kind in expected_kinds.items():
            item = loc.get(sid)
            if item is None:
                errors.append("missing step {}".format(sid))
                continue
            _, step = item
            if step.get("kind") != expected_kind:
                errors.append(
                    "{} kind expected {}, got {}".format(
                        sid, expected_kind, step.get("kind")
                    )
                )
            if sid in expected_table_change:
                exp_table, exp_change = expected_table_change[sid]
                if step.get("table") != exp_table:
                    errors.append("{} table mismatch".format(sid))
                if step.get("change") != exp_change:
                    errors.append("{} change mismatch".format(sid))

        upgrade = loc.get("up-bi-decimal")
        if upgrade is not None:
            _, step = upgrade
            if step.get("reader") != "bi" or step.get("add_type") != "decimal":
                errors.append("up-bi-decimal reader/add_type mismatch")

        if "up-bi-decimal" in loc and "ren-amount:expand" in loc:
            if not (loc["up-bi-decimal"][0] < loc["ren-amount:expand"][0]):
                errors.append("up-bi-decimal not strictly before ren-amount:expand")
        if all(
            sid in loc
            for sid in (
                "ren-amount:expand",
                "ren-amount:backfill",
                "ren-amount:contract",
            )
        ):
            ei = loc["ren-amount:expand"][0]
            bi = loc["ren-amount:backfill"][0]
            ci = loc["ren-amount:contract"][0]
            if not (bi >= ei + policy["min_compat_window"]):
                errors.append("rename backfill too early")
            if not (ci >= bi + policy["min_compat_window"]):
                errors.append("rename contract too early")
        if all(
            sid in loc
            for sid in ("drop-code:deprecate", "drop-code:contract")
        ):
            di = loc["drop-code:deprecate"][0]
            ci = loc["drop-code:contract"][0]
            if not (ci >= di + policy["min_compat_window"]):
                errors.append("drop contract too early")
        if "add-source:expand" not in loc:
            errors.append("add-source:expand absent")

        summary = evolution.get("summary")
        if not isinstance(summary, dict):
            errors.append("summary is not an object")
        else:
            if summary.get("total_steps") != 7:
                errors.append(
                    "summary.total_steps expected 7, got {!r}".format(
                        summary.get("total_steps")
                    )
                )
            if summary.get("total_steps") != total_cost:
                errors.append("summary.total_steps disagrees with actual steps")
            final_columns = summary.get("final_columns")
            if not isinstance(final_columns, dict):
                errors.append("summary.final_columns is not an object")
            else:
                if final_columns.get("orders") != ["id", "total_amount"]:
                    errors.append(
                        "orders final columns expected ['id','total_amount'], got {!r}".format(
                            final_columns.get("orders")
                        )
                    )
                if final_columns.get("events") != ["id", "source"]:
                    errors.append(
                        "events final columns expected ['id','source'], got {!r}".format(
                            final_columns.get("events")
                        )
                    )
                for tname in ("orders", "events"):
                    cols = final_columns.get(tname)
                    if not isinstance(cols, list) or cols != sorted(cols):
                        errors.append(
                            "{} final columns not a sorted array".format(tname)
                        )

        return errors

    with tempfile.TemporaryDirectory(prefix="lakeplan_check_") as tmp:
        case_counter = [0]

        def new_case():
            case_counter[0] += 1
            path = os.path.join(tmp, "case_{:03d}".format(case_counter[0]))
            os.makedirs(path, exist_ok=True)
            return path

        # Positive plan.
        d0 = new_case()
        cat_path = os.path.join(d0, "catalog.json")
        pol_path = os.path.join(d0, "policy.json")
        evo_path = os.path.join(d0, "evolution.json")
        write_json(cat_path, base_catalog)
        write_json(pol_path, base_policy)

        res_plan = run_cli(
            ["plan", "--catalog", cat_path, "--policy", pol_path, "--out", evo_path]
        )
        record(
            "plan_positive_exit",
            res_plan.returncode == 0,
            "rc={} stderr={}".format(res_plan.returncode, res_plan.stderr),
        )

        evolution = None
        if os.path.isfile(evo_path):
            try:
                evolution = read_json(evo_path)
            except Exception as exc:
                record("plan_output_json", False, repr(exc))
        else:
            record("plan_output_created", False, evo_path)

        if evolution is not None:
            errors = schema_ok_for_plan(evolution, base_policy)
            record(
                "plan_contract_constraints",
                not errors,
                "; ".join(errors),
            )
        else:
            record("plan_contract_constraints", False, "no parsed evolution")

        evo2_path = os.path.join(d0, "evolution_repeat.json")
        res_plan2 = run_cli(
            ["plan", "--catalog", cat_path, "--policy", pol_path, "--out", evo2_path]
        )
        repeat_ok = False
        repeat_msg = "rc={} stderr={}".format(res_plan2.returncode, res_plan2.stderr)
        if (
            res_plan2.returncode == 0
            and os.path.isfile(evo_path)
            and os.path.isfile(evo2_path)
        ):
            try:
                with open(evo_path, "rb") as f1, open(evo2_path, "rb") as f2:
                    repeat_ok = f1.read() == f2.read()
                if not repeat_ok:
                    repeat_msg = "outputs differ"
            except Exception as exc:
                repeat_msg = repr(exc)
        record("plan_repeat_byte_identical", repeat_ok, repeat_msg)

        # Positive validate.
        res_val = run_cli(
            [
                "validate",
                "--evolution",
                evo_path,
                "--catalog",
                cat_path,
                "--policy",
                pol_path,
            ]
        )
        record(
            "validate_positive_exit",
            res_val.returncode == 0,
            "rc={} stdout={} stderr={}".format(
                res_val.returncode, res_val.stdout, res_val.stderr
            ),
        )
        record(
            "validate_positive_VALID",
            res_val.stdout.strip() == "VALID",
            "stdout={!r} stderr={!r}".format(res_val.stdout, res_val.stderr),
        )

        def validate_invalid(label, evo_obj, cat_obj, pol_obj):
            case_dir = new_case()
            evp = os.path.join(case_dir, "evolution.json")
            cp = os.path.join(case_dir, "catalog.json")
            pp = os.path.join(case_dir, "policy.json")
            write_json(evp, evo_obj)
            write_json(cp, cat_obj)
            write_json(pp, pol_obj)
            res = run_cli(
                [
                    "validate",
                    "--evolution",
                    evp,
                    "--catalog",
                    cp,
                    "--policy",
                    pp,
                ]
            )
            combined = (res.stdout or "") + "\n" + (res.stderr or "")
            record(
                label + "_nonzero",
                res.returncode != 0,
                "rc={} output={}".format(res.returncode, combined),
            )
            record(
                label + "_INVALID_PLAN",
                "INVALID_PLAN:" in combined,
                "output={}".format(combined),
            )

        if evolution is not None:
            # Make rename contract strictly earlier than backfill by swapping its
            # version slot with an earlier step while preserving capacity counts.
            try:
                mutated = copy.deepcopy(evolution)
                back_loc = find_step_location(mutated, "ren-amount:backfill")
                contract_loc = find_step_location(mutated, "ren-amount:contract")
                swap_target = None
                if back_loc is not None and contract_loc is not None:
                    back_idx = back_loc[0]
                    for vi in range(back_idx):
                        steps_v = mutated["versions"][vi].get("steps", [])
                        for si, step in enumerate(steps_v):
                            if step.get("id") != "ren-amount:contract":
                                swap_target = (vi, si, step)
                                break
                        if swap_target is not None:
                            break
                if swap_target is None or contract_loc is None:
                    record(
                        "validate_bad_order_setup",
                        False,
                        "could not locate swap candidates",
                    )
                else:
                    target_vi = swap_target[0]
                    contract_vi, contract_si, contract_step = contract_loc
                    target_step = swap_target[2]
                    mutated["versions"][contract_vi]["steps"].pop(contract_si)
                    target_steps = mutated["versions"][target_vi]["steps"]
                    target_index = None
                    for si, stp in enumerate(target_steps):
                        if stp is target_step:
                            target_index = si
                            break
                    if target_index is None:
                        raise RuntimeError("swap target vanished")
                    target_steps.pop(target_index)
                    target_steps.append(contract_step)
                    mutated["versions"][contract_vi]["steps"].append(target_step)
                    for vi in (contract_vi, target_vi):
                        vv = mutated["versions"][vi]
                        vv["steps"].sort(key=lambda x: x.get("id", ""))
                        vv["used_capacity"] = sum(
                            int(x.get("cost", 1)) for x in vv["steps"]
                        )
                    validate_invalid(
                        "validate_bad_order",
                        mutated,
                        base_catalog,
                        base_policy,
                    )
            except Exception as exc:
                record("validate_bad_order_exception", False, repr(exc))

            # Missing required reader upgrade should invalidate compatibility.
            try:
                missing_upgrade = copy.deepcopy(evolution)
                removed = remove_step(missing_upgrade, "up-bi-decimal")
                if removed is None:
                    record(
                        "validate_missing_upgrade_setup",
                        False,
                        "up-bi-decimal not found",
                    )
                else:
                    validate_invalid(
                        "validate_missing_upgrade",
                        missing_upgrade,
                        base_catalog,
                        base_policy,
                    )
            except Exception as exc:
                record("validate_missing_upgrade_exception", False, repr(exc))

            # Capacity-only policy tightening must be rejected.
            try:
                tight_policy = copy.deepcopy(base_policy)
                tight_policy["window_capacity"] = 1
                validate_invalid(
                    "validate_capacity",
                    evolution,
                    base_catalog,
                    tight_policy,
                )
            except Exception as exc:
                record("validate_capacity_exception", False, repr(exc))
        else:
            record("validate_bad_order_nonzero", False, "no evolution")
            record("validate_bad_order_INVALID_PLAN", False, "no evolution")
            record("validate_missing_upgrade_nonzero", False, "no evolution")
            record("validate_missing_upgrade_INVALID_PLAN", False, "no evolution")
            record("validate_capacity_nonzero", False, "no evolution")
            record("validate_capacity_INVALID_PLAN", False, "no evolution")

        # Run positive 4 times.
        state_path = os.path.join(d0, "state.json")
        step_out_path = os.path.join(d0, "step.json")

        def parse_current_state_and_step(prefix, expected_version, expected_status):
            state_obj = None
            step_obj = None
            if os.path.isfile(state_path):
                try:
                    state_obj = read_json(state_path)
                except Exception as exc:
                    record(prefix + "_state_json", False, repr(exc))
            else:
                record(prefix + "_state_exists", False, state_path)

            if os.path.isfile(step_out_path):
                try:
                    step_obj = read_json(step_out_path)
                except Exception as exc:
                    record(prefix + "_step_json", False, repr(exc))
            else:
                record(prefix + "_step_exists", False, step_out_path)

            if isinstance(state_obj, dict):
                record(
                    prefix + "_applied_version",
                    state_obj.get("applied_version") == expected_version,
                    "got {!r}".format(state_obj.get("applied_version")),
                )
                record(
                    prefix + "_state_checkpoint",
                    state_obj.get("checkpoint") == "lake-" + expected_version,
                    "got {!r}".format(state_obj.get("checkpoint")),
                )
                record(
                    prefix + "_state_fields",
                    all(
                        key in state_obj
                        for key in (
                            "applied_version",
                            "table_states",
                            "reader_types",
                            "checkpoint",
                        )
                    ),
                    "keys={!r}".format(sorted(state_obj.keys()))
                    if isinstance(state_obj, dict)
                    else "",
                )
            else:
                record(prefix + "_applied_version", False, "state not object")
                record(prefix + "_state_checkpoint", False, "state not object")
                record(prefix + "_state_fields", False, "state not object")

            if isinstance(step_obj, dict):
                required_step_fields = (
                    "version",
                    "applied_steps",
                    "table_states",
                    "checks",
                    "status",
                )
                record(
                    prefix + "_step_fields",
                    all(k in step_obj for k in required_step_fields),
                    "keys={!r}".format(sorted(step_obj.keys())),
                )
                record(
                    prefix + "_step_version",
                    step_obj.get("version") == expected_version,
                    "got {!r}".format(step_obj.get("version")),
                )
                record(
                    prefix + "_step_status",
                    step_obj.get("status") == expected_status,
                    "expected {!r}, got {!r}".format(
                        expected_status, step_obj.get("status")
                    ),
                )
            else:
                record(prefix + "_step_fields", False, "step not object")
                record(prefix + "_step_version", False, "step not object")
                record(prefix + "_step_status", False, "step not object")

            return state_obj, step_obj

        if evolution is not None:
            for idx, version_name in enumerate(base_policy["versions"]):
                res_run = run_cli(
                    [
                        "run",
                        "--evolution",
                        evo_path,
                        "--catalog",
                        cat_path,
                        "--state",
                        state_path,
                        "--out",
                        step_out_path,
                    ]
                )
                record(
                    "run_{}_exit".format(version_name),
                    res_run.returncode == 0,
                    "rc={} stdout={} stderr={}".format(
                        res_run.returncode, res_run.stdout, res_run.stderr
                    ),
                )
                expected_status = (
                    "COMPLETE"
                    if idx == len(base_policy["versions"]) - 1
                    else "RUNNING"
                )
                state_obj, _ = parse_current_state_and_step(
                    "run_" + version_name,
                    version_name,
                    expected_status,
                )

                if idx == 0 and isinstance(state_obj, dict):
                    bi_types = extract_reader_types(state_obj, "bi")
                    record(
                        "run_q1_bi_supports_decimal",
                        "decimal" in bi_types,
                        "reader_types('bi')={!r}".format(bi_types),
                    )
                if idx == 1 and isinstance(state_obj, dict):
                    cols = extract_columns(state_obj, "orders")
                    ok = (
                        cols is not None
                        and "amount" in cols
                        and "total_amount" in cols
                        and "legacy_code" not in cols
                    )
                    record(
                        "run_q2_orders_columns",
                        ok,
                        "orders columns={!r}".format(
                            sorted(cols.keys()) if isinstance(cols, dict) else cols
                        ),
                    )
                if idx == len(base_policy["versions"]) - 1 and isinstance(
                    state_obj, dict
                ):
                    cols = extract_columns(state_obj, "orders")
                    ok = (
                        cols is not None
                        and sorted(cols.keys()) == ["id", "total_amount"]
                        and isinstance(cols.get("total_amount"), dict)
                        and cols["total_amount"].get("nullable") is False
                    )
                    record(
                        "run_q4_orders_final",
                        ok,
                        "orders columns={!r}".format(cols),
                    )

            # Idempotent completed call.
            before_state = None
            if os.path.isfile(state_path):
                try:
                    with open(state_path, "rb") as fh:
                        before_state = fh.read()
                except Exception as exc:
                    record("run_final_state_readable", False, repr(exc))
            else:
                record("run_final_state_readable", False, "state missing")

            res_run_again = run_cli(
                [
                    "run",
                    "--evolution",
                    evo_path,
                    "--catalog",
                    cat_path,
                    "--state",
                    state_path,
                    "--out",
                    step_out_path,
                ]
            )
            record(
                "run_completed_repeat_exit",
                res_run_again.returncode == 0,
                "rc={} stdout={} stderr={}".format(
                    res_run_again.returncode, res_run_again.stdout, res_run_again.stderr
                ),
            )
            step_again = None
            if os.path.isfile(step_out_path):
                try:
                    step_again = read_json(step_out_path)
                except Exception as exc:
                    record("run_completed_repeat_step_json", False, repr(exc))
            record(
                "run_completed_repeat_status",
                isinstance(step_again, dict)
                and step_again.get("status") == "COMPLETE"
                and step_again.get("version") == "q4",
                "step={!r}".format(step_again),
            )
            after_state = None
            if os.path.isfile(state_path):
                try:
                    with open(state_path, "rb") as fh:
                        after_state = fh.read()
                except Exception as exc:
                    record("run_completed_state_unchanged", False, repr(exc))
            record(
                "run_completed_state_unchanged",
                before_state is not None and before_state == after_state,
                "state bytes changed or missing",
            )
        else:
            record("run_sequence_available", False, "positive evolution missing")

        # Plan error handling tests.
        def check_plan_error(label, cat_obj, pol_obj, code_prefix, preserve_existing=False):
            try:
                case_dir = new_case()
                cp = os.path.join(case_dir, "catalog.json")
                pp = os.path.join(case_dir, "policy.json")
                op = os.path.join(case_dir, "out.json")
                write_json(cp, cat_obj)
                write_json(pp, pol_obj)
                sentinel = b"SENTINEL_DO_NOT_MODIFY\n"
                if preserve_existing:
                    with open(op, "wb") as fh:
                        fh.write(sentinel)

                res = run_cli(
                    ["plan", "--catalog", cp, "--policy", pp, "--out", op]
                )
                record(
                    label + "_exit2",
                    res.returncode == 2,
                    "rc={} stderr={}".format(res.returncode, res.stderr),
                )
                record(
                    label + "_stderr_prefix",
                    code_prefix in (res.stderr or ""),
                    "expected {!r}, stderr={!r}".format(code_prefix, res.stderr),
                )
                if preserve_existing:
                    unchanged = False
                    if os.path.isfile(op):
                        try:
                            with open(op, "rb") as fh:
                                unchanged = fh.read() == sentinel
                        except Exception:
                            unchanged = False
                    record(
                        label + "_output_untouched",
                        unchanged,
                        "existing output was modified or removed",
                    )
                else:
                    record(
                        label + "_output_absent",
                        not os.path.exists(op),
                        "output file exists after failure",
                    )
            except Exception as exc:
                record(label + "_exception", False, repr(exc))

        # Missing reader upgrade path.
        pol = copy.deepcopy(base_policy)
        pol["reader_upgrades"] = []
        check_plan_error(
            "plan_incompatible_reader",
            base_catalog,
            pol,
            "INCOMPATIBLE_READER:",
        )

        # Non-existent column.
        pol = copy.deepcopy(base_policy)
        find_change(pol, "drop-code")["column"] = "no_such_column"
        check_plan_error(
            "plan_column_not_found_column",
            base_catalog,
            pol,
            "COLUMN_NOT_FOUND:",
        )

        # Non-existent table.
        pol = copy.deepcopy(base_policy)
        find_change(pol, "drop-code")["table"] = "missing_table"
        check_plan_error(
            "plan_column_not_found_table",
            base_catalog,
            pol,
            "COLUMN_NOT_FOUND:",
        )

        # Add existing column.
        pol = copy.deepcopy(base_policy)
        find_change(pol, "add-source")["column"] = "id"
        check_plan_error(
            "plan_add_existing_column",
            base_catalog,
            pol,
            "COLUMN_CONFLICT:",
        )

        # Rename to existing target column.
        pol = copy.deepcopy(base_policy)
        find_change(pol, "ren-amount")["to"] = "id"
        check_plan_error(
            "plan_rename_existing_target",
            base_catalog,
            pol,
            "COLUMN_CONFLICT:",
        )

        # Dropping the last column.
        solo_catalog = {
            "tables": [
                {
                    "name": "solo",
                    "columns": [
                        {"name": "id", "type": "int", "nullable": False},
                    ],
                    "readers": ["r"],
                }
            ],
            "readers": {"r": ["int"]},
        }
        solo_policy = {
            "versions": ["q1", "q2"],
            "window_capacity": 2,
            "min_compat_window": 1,
            "changes": [
                {
                    "id": "drop-solo-id",
                    "table": "solo",
                    "op": "drop",
                    "column": "id",
                }
            ],
            "reader_upgrades": [],
        }
        check_plan_error(
            "plan_drop_last_column",
            solo_catalog,
            solo_policy,
            "COLUMN_CONFLICT:",
        )

        # Capacity infeasible with 4 versions.
        pol = copy.deepcopy(base_policy)
        pol["window_capacity"] = 1
        check_plan_error(
            "plan_infeasible_capacity",
            base_catalog,
            pol,
            "INFEASIBLE_PLAN:",
        )

        # Unknown reader, also checking existing out file is untouched.
        pol = copy.deepcopy(base_policy)
        pol["reader_upgrades"].append(
            {"id": "up-ghost-decimal", "reader": "ghost", "add_type": "decimal"}
        )
        check_plan_error(
            "plan_unknown_reader",
            base_catalog,
            pol,
            "UNKNOWN_READER:",
            preserve_existing=True,
        )

        # Invalid input field.
        pol = copy.deepcopy(base_policy)
        pol["window_capacity"] = 0
        check_plan_error(
            "plan_invalid_input",
            base_catalog,
            pol,
            "INVALID_INPUT:",
        )

        # Run failure path: remove the required reader upgrade from evolution.
        if evolution is not None:
            try:
                bad_evo = copy.deepcopy(evolution)
                removed = remove_step(bad_evo, "up-bi-decimal")
                if removed is None:
                    record(
                        "run_missing_upgrade_setup",
                        False,
                        "up-bi-decimal not found in evolution",
                    )
                else:
                    bad_dir = new_case()
                    bad_evo_path = os.path.join(bad_dir, "evolution_bad.json")
                    bad_cat_path = os.path.join(bad_dir, "catalog.json")
                    bad_state_path = os.path.join(bad_dir, "state.json")
                    bad_out_path = os.path.join(bad_dir, "step.json")
                    write_json(bad_evo_path, bad_evo)
                    write_json(bad_cat_path, base_catalog)

                    res_first = run_cli(
                        [
                            "run",
                            "--evolution",
                            bad_evo_path,
                            "--catalog",
                            bad_cat_path,
                            "--state",
                            bad_state_path,
                            "--out",
                            bad_out_path,
                        ]
                    )
                    record(
                        "run_missing_upgrade_q1_succeeds",
                        res_first.returncode == 0
                        and os.path.isfile(bad_state_path),
                        "rc={} stdout={} stderr={}".format(
                            res_first.returncode,
                            res_first.stdout,
                            res_first.stderr,
                        ),
                    )
                    before_bad_state = None
                    if os.path.isfile(bad_state_path):
                        with open(bad_state_path, "rb") as fh:
                            before_bad_state = fh.read()

                    res_second = run_cli(
                        [
                            "run",
                            "--evolution",
                            bad_evo_path,
                            "--catalog",
                            bad_cat_path,
                            "--state",
                            bad_state_path,
                            "--out",
                            bad_out_path,
                        ]
                    )
                    combined = (res_second.stdout or "") + "\n" + (
                        res_second.stderr or ""
                    )
                    record(
                        "run_missing_upgrade_fails",
                        res_second.returncode != 0,
                        "rc={} output={}".format(res_second.returncode, combined),
                    )
                    record(
                        "run_missing_upgrade_prefix",
                        "INCOMPATIBLE_READER:" in combined,
                        "output={}".format(combined),
                    )

                    after_bad_state = None
                    if os.path.isfile(bad_state_path):
                        with open(bad_state_path, "rb") as fh:
                            after_bad_state = fh.read()
                    record(
                        "run_missing_upgrade_state_not_advanced",
                        before_bad_state is not None
                        and before_bad_state == after_bad_state,
                        "state changed or disappeared on failure",
                    )
                    if before_bad_state is not None:
                        try:
                            st_before_obj = json.loads(before_bad_state.decode("utf-8"))
                            record(
                                "run_missing_upgrade_state_stays_q1",
                                isinstance(st_before_obj, dict)
                                and st_before_obj.get("applied_version") == "q1",
                                "state={!r}".format(st_before_obj),
                            )
                        except Exception as exc:
                            record(
                                "run_missing_upgrade_state_stays_q1",
                                False,
                                repr(exc),
                            )
            except Exception as exc:
                record("run_missing_upgrade_exception", False, repr(exc))
        else:
            record("run_missing_upgrade_fails", False, "positive evolution missing")
            record("run_missing_upgrade_prefix", False, "positive evolution missing")
            record(
                "run_missing_upgrade_state_not_advanced",
                False,
                "positive evolution missing",
            )

    return emit(checks, failures)


if __name__ == "__main__":
    try:
        exit_code = main()
    except Exception as exc:
        fallback_checks = [{"name": "unhandled_runner_exception", "pass": False}]
        fallback_failures = ["unhandled_runner_exception: " + repr(exc)]
        sys.exit(emit(fallback_checks, fallback_failures))
    sys.exit(exit_code)
