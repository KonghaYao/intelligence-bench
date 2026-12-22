import sys
import os
import json
import copy
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

CHECKS = []
FAILURES = []
ENV = {}


def record(name, ok, detail=""):
    ok = bool(ok)
    CHECKS.append({"name": name, "pass": ok})
    if not ok:
        msg = name
        if detail:
            text = str(detail).replace("\r", " ").replace("\n", " ")
            if len(text) > 400:
                text = text[:400] + "..."
            msg += ": " + text
        FAILURES.append(msg)


def run_python(workspace, args, timeout=30):
    cmd = [sys.executable] + list(args)
    try:
        p = subprocess.run(
            cmd,
            cwd=str(workspace),
            env=ENV,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return SimpleNamespace(returncode=p.returncode, stdout=p.stdout, stderr=p.stderr)
    except subprocess.TimeoutExpired as exc:
        return SimpleNamespace(
            returncode=124,
            stdout="",
            stderr="TIMEOUT: " + str(exc),
        )
    except OSError as exc:
        return SimpleNamespace(returncode=-1, stdout="", stderr="OSERROR: " + str(exc))


def run_cli(workspace, args, timeout=30):
    return run_python(workspace, ["-m", "evolve_planner"] + list(args), timeout=timeout)


def write_json(path, obj):
    Path(path).write_text(
        json.dumps(obj, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def proc_detail(p):
    return "rc=%s stdout=%r stderr=%r" % (p.returncode, p.stdout, p.stderr)


def collect_strings(obj):
    out = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str):
                out.append(k)
            out.extend(collect_strings(v))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(collect_strings(v))
    return out


def canonical_items(items):
    if not isinstance(items, list):
        return None
    result = []
    for item in items:
        if not isinstance(item, dict):
            result.append(("__invalid__", repr(item)))
            continue
        deps = item.get("depends_on")
        if isinstance(deps, list):
            dep_tuple = tuple(sorted(str(x) for x in deps))
        else:
            dep_tuple = repr(deps)
        result.append((
            str(item.get("id")),
            item.get("kind"),
            item.get("cost"),
            dep_tuple,
        ))
    return sorted(result, key=repr)


def make_base_request():
    return {
        "current_version": 1,
        "target_version": 5,
        "release_capacity": 3,
        "changes": [
            {
                "id": "a",
                "kind": "api",
                "window": [1, 2],
                "requires": [],
                "breaking": False,
                "cost": 2,
                "replacement": None,
            },
            {
                "id": "b",
                "kind": "schema",
                "window": [2, 4],
                "requires": ["a"],
                "breaking": True,
                "cost": 2,
                "replacement": "a",
            },
            {
                "id": "c",
                "kind": "auth",
                "window": [1, 5],
                "requires": ["b"],
                "breaking": False,
                "cost": 1,
                "replacement": None,
            },
        ],
    }


def test_delivery(workspace):
    record("workspace_directory_exists", workspace.is_dir(), str(workspace))

    p = run_python(workspace, ["-c", "import evolve_planner"])
    record("package_importable", p.returncode == 0, proc_detail(p))

    readme_text = None
    if workspace.is_dir():
        candidates = []
        try:
            for entry in workspace.iterdir():
                if entry.is_file() and entry.name.lower().startswith("readme"):
                    candidates.append(entry)
        except OSError:
            candidates = []
        for candidate in candidates:
            try:
                text = candidate.read_text(encoding="utf-8", errors="replace")
                if text.strip():
                    readme_text = text.lower()
                    break
            except OSError:
                pass

    readme_ok = bool(
        readme_text
        and "evolve_planner" in readme_text
        and "plan" in readme_text
        and "validate" in readme_text
        and "simulate" in readme_text
    )
    record("readme_usage_documentation", readme_ok, "README missing or does not document CLI usage")


def validate_plan_file(workspace, plan_path, label, expect_valid):
    p = run_cli(workspace, ["validate", "--plan", str(plan_path)])
    if expect_valid:
        ok = p.returncode == 0 and p.stdout.strip() == "VALID"
        record(label, ok, proc_detail(p))
    else:
        stderr_text = p.stderr.lstrip()
        ok = p.returncode != 0 and stderr_text.startswith("INVALID_PLAN:")
        record(label, ok, proc_detail(p))


def test_plan_and_validate(workspace, tmp_dir, ctx):
    base = make_base_request()
    req_path = tmp_dir / "request.json"
    out1 = tmp_dir / "plan1.json"
    out2 = tmp_dir / "plan2.json"
    write_json(req_path, base)

    p = run_cli(workspace, ["plan", "--request", str(req_path), "--out", str(out1)])
    record("plan_success_exit_0", p.returncode == 0, proc_detail(p))

    if p.returncode != 0 or not out1.is_file():
        record("plan_output_created", False, proc_detail(p))
        return

    record("plan_output_created", True)
    ctx["plan_path"] = out1

    try:
        plan = load_json(out1)
    except Exception as exc:
        record("plan_output_valid_json", False, str(exc))
        return

    record("plan_output_valid_json", isinstance(plan, dict), "top-level JSON is not an object")
    if not isinstance(plan, dict):
        return

    ctx["plan"] = plan

    record(
        "plan_header_versions",
        plan.get("current_version") == 1 and plan.get("target_version") == 5,
        "current_version=%r target_version=%r" % (
            plan.get("current_version"),
            plan.get("target_version"),
        ),
    )

    releases = plan.get("releases")
    if not isinstance(releases, list):
        record("plan_releases_is_list", False, repr(type(releases)))
        releases = []

    versions = [r.get("version") if isinstance(r, dict) else None for r in releases]
    record(
        "plan_versions_cover_2_to_5_in_order",
        versions == [2, 3, 4, 5],
        "versions=%r" % (versions,),
    )

    by_version = {}
    field_errors = []
    capacity_errors = []
    all_items = []

    for rel in releases:
        if not isinstance(rel, dict):
            field_errors.append("release is not object")
            continue
        version = rel.get("version")
        by_version[version] = rel
        items = rel.get("items")
        used = rel.get("used_capacity")
        checkpoint = rel.get("rollback_checkpoint")

        if not isinstance(items, list):
            field_errors.append("v%s items is not list" % version)
            items = []
        if not isinstance(used, int) or isinstance(used, bool):
            field_errors.append("v%s used_capacity not int" % version)
        if checkpoint != ("cp-v%s" % version):
            field_errors.append(
                "v%s rollback_checkpoint=%r" % (version, checkpoint)
            )

        local_sum = 0
        local_cost_valid = True
        for item in items:
            if not isinstance(item, dict):
                field_errors.append("v%s item not object" % version)
                local_cost_valid = False
                continue
            all_items.append((version, item))
            for key in ("id", "kind", "cost", "depends_on"):
                if key not in item:
                    field_errors.append("v%s item missing %s" % (version, key))
            cost = item.get("cost")
            if not isinstance(cost, int) or isinstance(cost, bool):
                local_cost_valid = False
                capacity_errors.append("v%s item cost not int" % version)
            else:
                local_sum += cost
            if not isinstance(item.get("depends_on"), list):
                field_errors.append("v%s item depends_on not list" % version)

        if isinstance(used, int) and not isinstance(used, bool):
            if used < 0 or used > 3:
                capacity_errors.append("v%s used_capacity=%s exceeds [0,3]" % (version, used))
            if local_cost_valid and used != local_sum:
                capacity_errors.append(
                    "v%s used_capacity=%s but item cost sum=%s" % (version, used, local_sum)
                )

    record("plan_release_fields_and_checkpoints", not field_errors, "; ".join(field_errors))
    record("plan_capacity_constraints", not capacity_errors, "; ".join(capacity_errors))

    positions = {}
    item_by_id = {}
    duplicate_ids = []
    for version, item in all_items:
        item_id = item.get("id")
        if item_id in positions:
            duplicate_ids.append(item_id)
        positions[item_id] = version
        item_by_id[item_id] = item

    record(
        "plan_required_change_positions",
        positions.get("a") == 2
        and positions.get("b") == 4
        and positions.get("c") == 5
        and not duplicate_ids,
        "positions=%r duplicate_ids=%r" % (positions, duplicate_ids),
    )

    bridge_item = None
    rel3 = by_version.get(3)
    if isinstance(rel3, dict) and isinstance(rel3.get("items"), list):
        for item in rel3["items"]:
            if isinstance(item, dict) and item.get("id") == "bridge:b":
                bridge_item = item
                break

    bridge_ok = (
        isinstance(bridge_item, dict)
        and bridge_item.get("kind") == "bridge"
        and bridge_item.get("cost") == 0
        and isinstance(bridge_item.get("depends_on"), list)
        and "a" in bridge_item.get("depends_on", [])
    )
    record("plan_bridge_b_at_version_3_depends_on_a", bridge_ok, repr(bridge_item))

    change_field_errors = []
    expected_changes = {
        "a": ("api", 2, None),
        "b": ("schema", 2, "a"),
        "c": ("auth", 1, "b"),
    }
    for cid, (kind, cost, required_dep) in expected_changes.items():
        item = item_by_id.get(cid)
        if not isinstance(item, dict):
            change_field_errors.append("missing change %s" % cid)
            continue
        if item.get("kind") != kind:
            change_field_errors.append("%s kind=%r" % (cid, item.get("kind")))
        if item.get("cost") != cost:
            change_field_errors.append("%s cost=%r" % (cid, item.get("cost")))
        deps = item.get("depends_on")
        if not isinstance(deps, list):
            change_field_errors.append("%s depends_on not list" % cid)
        elif required_dep is not None and required_dep not in deps:
            change_field_errors.append(
                "%s depends_on=%r missing %s" % (cid, deps, required_dep)
            )

    record("plan_change_item_fields_and_dependencies", not change_field_errors, "; ".join(change_field_errors))

    summary = plan.get("summary")
    summary_ok = (
        isinstance(summary, dict)
        and summary.get("total_cost") == 5
        and summary.get("latest_change_version") == 5
    )
    record("plan_summary_total_cost_and_latest_version", summary_ok, repr(summary))

    total_item_cost = 0
    cost_sum_ok = True
    for _, item in all_items:
        cost = item.get("cost")
        if isinstance(cost, int) and not isinstance(cost, bool):
            total_item_cost += cost
        else:
            cost_sum_ok = False
    record(
        "plan_total_item_cost_is_5",
        cost_sum_ok and total_item_cost == 5,
        "sum=%r" % total_item_cost,
    )

    p2 = run_cli(workspace, ["plan", "--request", str(req_path), "--out", str(out2)])
    record("plan_repeat_exit_0", p2.returncode == 0, proc_detail(p2))
    if p2.returncode == 0 and out2.is_file():
        record(
            "plan_repeat_output_byte_identical",
            out1.read_bytes() == out2.read_bytes(),
            "two plan outputs differ bytewise",
        )
    else:
        record("plan_repeat_output_byte_identical", False, proc_detail(p2))

    validate_plan_file(workspace, out1, "validate_original_plan", True)

    try:
        # Remove the bridge from version 3 (acceptance condition 4).
        tampered = copy.deepcopy(plan)
        for rel in tampered.get("releases", []):
            if isinstance(rel, dict) and rel.get("version") == 3:
                rel["items"] = [
                    item for item in rel.get("items", [])
                    if not (isinstance(item, dict) and item.get("id") == "bridge:b")
                ]
        bridge_removed_path = tmp_dir / "plan_missing_bridge.json"
        write_json(bridge_removed_path, tampered)
        validate_plan_file(
            workspace,
            bridge_removed_path,
            "validate_rejects_removed_bridge",
            False,
        )

        # Version continuity check.
        tampered = copy.deepcopy(plan)
        if isinstance(tampered.get("releases"), list) and tampered["releases"]:
            tampered["releases"].pop()
        version_gap_path = tmp_dir / "plan_version_gap.json"
        write_json(version_gap_path, tampered)
        validate_plan_file(
            workspace,
            version_gap_path,
            "validate_rejects_version_gap",
            False,
        )

        # Duplicate change occurrence check.
        tampered = copy.deepcopy(plan)
        rel_v2 = None
        rel_v1 = None
        for rel in tampered.get("releases", []):
            if isinstance(rel, dict):
                if rel.get("version") == 2:
                    rel_v2 = rel
                if rel.get("version") == 5:
                    rel_v1 = rel
        if rel_v2 is not None and rel_v1 is not None:
            a_item = None
            for item in rel_v2.get("items", []):
                if isinstance(item, dict) and item.get("id") == "a":
                    a_item = copy.deepcopy(item)
                    break
            if a_item is not None:
                rel_v1.setdefault("items", []).append(a_item)
                try:
                    rel_v1["used_capacity"] = sum(
                        x.get("cost", 0)
                        for x in rel_v1["items"]
                        if isinstance(x, dict) and isinstance(x.get("cost"), int)
                    )
                except Exception:
                    pass
        duplicate_path = tmp_dir / "plan_duplicate_change.json"
        write_json(duplicate_path, tampered)
        validate_plan_file(
            workspace,
            duplicate_path,
            "validate_rejects_duplicate_change",
            False,
        )

        # Dependency must be scheduled strictly earlier than dependent change.
        tampered = copy.deepcopy(plan)
        for rel in tampered.get("releases", []):
            if isinstance(rel, dict) and rel.get("version") == 2:
                for item in rel.get("items", []):
                    if isinstance(item, dict) and item.get("id") == "a":
                        item["depends_on"] = ["c"]
        dependency_order_path = tmp_dir / "plan_bad_dependency_order.json"
        write_json(dependency_order_path, tampered)
        validate_plan_file(
            workspace,
            dependency_order_path,
            "validate_rejects_late_dependency",
            False,
        )

        # Bridge must be at R-1, not at the breaking change's own version.
        tampered = copy.deepcopy(plan)
        bridge_obj = None
        for rel in tampered.get("releases", []):
            if isinstance(rel, dict) and rel.get("version") == 3:
                kept = []
                for item in rel.get("items", []):
                    if isinstance(item, dict) and item.get("id") == "bridge:b":
                        bridge_obj = item
                    else:
                        kept.append(item)
                rel["items"] = kept
        if bridge_obj is not None:
            for rel in tampered.get("releases", []):
                if isinstance(rel, dict) and rel.get("version") == 4:
                    rel.setdefault("items", []).append(bridge_obj)
                    break
        bridge_position_path = tmp_dir / "plan_bad_bridge_position.json"
        write_json(bridge_position_path, tampered)
        validate_plan_file(
            workspace,
            bridge_position_path,
            "validate_rejects_bridge_at_wrong_version",
            False,
        )
    except Exception as exc:
        record("validate_tamper_tests_exception", False, repr(exc))


def test_plan_errors(workspace, tmp_dir):
    def check_error(name, request_obj, expected_token, out_mode="absent"):
        req_path = tmp_dir / (name + "_request.json")
        out_path = tmp_dir / (name + "_out.json")
        write_json(req_path, request_obj)

        sentinel = b'{"sentinel": true}\n'
        if out_mode == "absent":
            try:
                if out_path.exists():
                    out_path.unlink()
            except OSError:
                pass
        else:
            out_path.write_bytes(sentinel)

        p = run_cli(workspace, ["plan", "--request", str(req_path), "--out", str(out_path)])
        record(name + "_exit_code_2", p.returncode == 2, proc_detail(p))
        record(
            name + "_stderr_token",
            expected_token in p.stderr,
            "expected %r in stderr; %s" % (expected_token, proc_detail(p)),
        )

        if out_mode == "absent":
            record(name + "_out_not_created", not out_path.exists(), str(out_path))
        else:
            unchanged = out_path.is_file() and out_path.read_bytes() == sentinel
            record(name + "_out_not_modified", unchanged, str(out_path))

    # Duplicate id.
    duplicate_req = {
        "current_version": 1,
        "target_version": 3,
        "release_capacity": 4,
        "changes": [
            {
                "id": "x",
                "kind": "api",
                "window": [2, 3],
                "requires": [],
                "breaking": False,
                "cost": 1,
                "replacement": None,
            },
            {
                "id": "x",
                "kind": "auth",
                "window": [2, 3],
                "requires": [],
                "breaking": False,
                "cost": 1,
                "replacement": None,
            },
        ],
    }
    check_error("invalid_duplicate_id", duplicate_req, "INVALID_REQUEST:")

    # Non-existent required dependency, derived from acceptance request.
    missing_dep = make_base_request()
    for ch in missing_dep["changes"]:
        if ch["id"] == "b":
            ch["requires"] = ["does-not-exist"]
    check_error("invalid_missing_requires_reference", missing_dep, "INVALID_REQUEST:")

    # Invalid kind.
    bad_kind = {
        "current_version": 1,
        "target_version": 3,
        "release_capacity": 4,
        "changes": [
            {
                "id": "x",
                "kind": "network",
                "window": [2, 3],
                "requires": [],
                "breaking": False,
                "cost": 1,
                "replacement": None,
            }
        ],
    }
    check_error("invalid_kind", bad_kind, "INVALID_REQUEST:")

    # Window outside planned range (upper bound).
    bad_window = {
        "current_version": 1,
        "target_version": 5,
        "release_capacity": 4,
        "changes": [
            {
                "id": "x",
                "kind": "api",
                "window": [2, 6],
                "requires": [],
                "breaking": False,
                "cost": 1,
                "replacement": None,
            }
        ],
    }
    check_error("invalid_window", bad_window, "INVALID_REQUEST:")

    # target_version must be greater than current_version.
    bad_versions = {
        "current_version": 2,
        "target_version": 2,
        "release_capacity": 4,
        "changes": [
            {
                "id": "x",
                "kind": "api",
                "window": [3, 3],
                "requires": [],
                "breaking": False,
                "cost": 1,
                "replacement": None,
            }
        ],
    }
    check_error("invalid_target_version", bad_versions, "INVALID_REQUEST:")

    # breaking=true requires an existing replacement change.
    bad_replacement = {
        "current_version": 1,
        "target_version": 5,
        "release_capacity": 4,
        "changes": [
            {
                "id": "x",
                "kind": "schema",
                "window": [2, 5],
                "requires": [],
                "breaking": True,
                "cost": 1,
                "replacement": "missing-replacement",
            }
        ],
    }
    check_error("invalid_missing_replacement", bad_replacement, "INVALID_REQUEST:")

    # Requires cycle.
    requires_cycle = {
        "current_version": 1,
        "target_version": 5,
        "release_capacity": 4,
        "changes": [
            {
                "id": "x",
                "kind": "api",
                "window": [2, 5],
                "requires": ["y"],
                "breaking": False,
                "cost": 1,
                "replacement": None,
            },
            {
                "id": "y",
                "kind": "schema",
                "window": [2, 5],
                "requires": ["x"],
                "breaking": False,
                "cost": 1,
                "replacement": None,
            },
        ],
    }
    check_error("requires_cycle", requires_cycle, "DEPENDENCY_CYCLE:")

    # Replacement cycle.
    replacement_cycle = {
        "current_version": 1,
        "target_version": 8,
        "release_capacity": 4,
        "changes": [
            {
                "id": "p",
                "kind": "schema",
                "window": [2, 8],
                "requires": [],
                "breaking": True,
                "cost": 1,
                "replacement": "q",
            },
            {
                "id": "q",
                "kind": "storage",
                "window": [2, 8],
                "requires": [],
                "breaking": True,
                "cost": 1,
                "replacement": "p",
            },
        ],
    }
    check_error("replacement_cycle", replacement_cycle, "DEPENDENCY_CYCLE:")

    # Infeasible: capacity 1 cannot hold cost-2 changes.
    infeasible_capacity = make_base_request()
    infeasible_capacity["release_capacity"] = 1
    check_error(
        "infeasible_capacity_1",
        infeasible_capacity,
        "INFEASIBLE_PLAN:",
        out_mode="absent",
    )

    # Infeasible: breaking b constrained to version 2 only.
    infeasible_window = make_base_request()
    for ch in infeasible_window["changes"]:
        if ch["id"] == "b":
            ch["window"] = [2, 2]
    check_error(
        "infeasible_breaking_b_window_2_2",
        infeasible_window,
        "INFEASIBLE_PLAN:",
        out_mode="sentinel",
    )


def test_simulate(workspace, tmp_dir, ctx):
    plan = ctx.get("plan")
    plan_path = ctx.get("plan_path")
    if not isinstance(plan, dict) or not isinstance(plan_path, Path) or not plan_path.is_file():
        record("simulate_plan_prerequisite", False, "valid plan was not produced")
        return

    releases = plan.get("releases")
    if not isinstance(releases, list):
        record("simulate_plan_releases_prerequisite", False, "releases is not a list")
        return

    rel_by_version = {}
    for rel in releases:
        if isinstance(rel, dict) and isinstance(rel.get("version"), int):
            rel_by_version[rel["version"]] = rel

    state_path = tmp_dir / "state.json"
    if state_path.exists():
        state_path.unlink()

    expected_versions = [2, 3, 4, 5]

    for version in expected_versions:
        report_path = tmp_dir / ("report_v%s.json" % version)
        p = run_cli(
            workspace,
            [
                "simulate",
                "--plan", str(plan_path),
                "--state", str(state_path),
                "--out", str(report_path),
            ],
        )
        record("simulate_v%s_exit_0" % version, p.returncode == 0, proc_detail(p))

        if p.returncode != 0 or not report_path.is_file():
            record("simulate_v%s_report_created" % version, False, proc_detail(p))
            continue

        try:
            report = load_json(report_path)
        except Exception as exc:
            record("simulate_v%s_report_json" % version, False, str(exc))
            report = None

        if isinstance(report, dict):
            expected_status = "COMPLETE" if version == 5 else "RUNNING"
            report_fields_ok = all(
                k in report for k in ("applied_version", "items", "checkpoint", "status")
            )
            record(
                "simulate_v%s_report_fields_version_status_checkpoint" % version,
                report_fields_ok
                and report.get("applied_version") == version
                and report.get("status") == expected_status
                and report.get("checkpoint") == ("cp-v%s" % version),
                repr(report),
            )

            expected_items = rel_by_version.get(version, {}).get("items", [])
            record(
                "simulate_v%s_report_items_match_plan" % version,
                canonical_items(report.get("items")) == canonical_items(expected_items),
                "report_items=%r expected=%r" % (
                    report.get("items"),
                    expected_items,
                ),
            )
        else:
            record(
                "simulate_v%s_report_fields_version_status_checkpoint" % version,
                False,
                "report is not an object",
            )
            record("simulate_v%s_report_items_match_plan" % version, False, "report is not an object")

        if not state_path.is_file():
            record("simulate_v%s_state_created" % version, False, "state file missing")
            continue

        try:
            state = load_json(state_path)
        except Exception as exc:
            record("simulate_v%s_state_json" % version, False, str(exc))
            continue

        checkpoints = state.get("checkpoints") if isinstance(state, dict) else None
        cp_strings = set(collect_strings(checkpoints))
        expected_cps = ["cp-v%s" % x for x in range(2, version + 1)]
        future_cps = ["cp-v%s" % x for x in range(version + 1, 6)]

        cp_ok = (
            isinstance(checkpoints, dict)
            and all(cp in cp_strings for cp in expected_cps)
            and all(cp not in cp_strings for cp in future_cps)
        )
        record(
            "simulate_v%s_state_completed_and_checkpoints" % version,
            isinstance(state, dict)
            and state.get("completed_version") == version
            and cp_ok,
            "completed_version=%r checkpoints=%r found_strings=%r" % (
                state.get("completed_version") if isinstance(state, dict) else None,
                checkpoints,
                sorted(cp_strings),
            ),
        )

        version_items = rel_by_version.get(version, {}).get("items", [])
        required_item_ids = [
            item.get("id")
            for item in version_items
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        ]
        stored_ids_ok = all(item_id in cp_strings for item_id in required_item_ids)
        record(
            "simulate_v%s_checkpoint_stores_items" % version,
            stored_ids_ok,
            "required ids=%r found=%r" % (required_item_ids, sorted(cp_strings)),
        )

    if not state_path.is_file():
        record("simulate_repeat_completed_status", False, "state file missing after sequence")
        return

    try:
        before_repeat = load_json(state_path)
    except Exception as exc:
        record("simulate_repeat_completed_status", False, "cannot parse state: %s" % exc)
        return

    extra_report = tmp_dir / "report_after_complete.json"
    p = run_cli(
        workspace,
        [
            "simulate",
            "--plan", str(plan_path),
            "--state", str(state_path),
            "--out", str(extra_report),
        ],
    )

    extra_report_obj = None
    if extra_report.is_file():
        try:
            extra_report_obj = load_json(extra_report)
        except Exception:
            extra_report_obj = None

    record(
        "simulate_repeat_completed_status",
        p.returncode == 0
        and isinstance(extra_report_obj, dict)
        and extra_report_obj.get("status") == "COMPLETE"
        and all(
            k in extra_report_obj
            for k in ("applied_version", "items", "checkpoint", "status")
        ),
        "rc=%s report=%r" % (p.returncode, extra_report_obj),
    )

    try:
        after_repeat = load_json(state_path)
    except Exception as exc:
        record("simulate_repeat_state_unchanged", False, str(exc))
        after_repeat = None

    record(
        "simulate_repeat_state_unchanged",
        after_repeat is not None and after_repeat == before_repeat,
        "state changed after no-op simulate",
    )

    if isinstance(after_repeat, dict):
        checkpoints = after_repeat.get("checkpoints")
        cp_strings = set(collect_strings(checkpoints))
        final_cp_ok = (
            after_repeat.get("completed_version") == 5
            and isinstance(checkpoints, dict)
            and all(("cp-v%s" % x) in cp_strings for x in range(2, 6))
            and "cp-v6" not in cp_strings
        )
        record(
            "simulate_final_completed_5_and_cp_v2_to_v5",
            final_cp_ok,
            "completed_version=%r checkpoints=%r" % (
                after_repeat.get("completed_version"),
                checkpoints,
            ),
        )
    else:
        record(
            "simulate_final_completed_5_and_cp_v2_to_v5",
            False,
            "final state is not an object",
        )


def main():
    global ENV

    if len(sys.argv) != 2:
        record("cli_arguments", False, "usage: python3 check.py <workspace_dir>")
        return False

    workspace = Path(sys.argv[1]).resolve()

    ENV = os.environ.copy()
    ENV["PYTHONPATH"] = str(workspace)
    ENV["PYTHONDONTWRITEBYTECODE"] = "1"
    ENV["PYTHONIOENCODING"] = "utf-8"

    test_delivery(workspace)

    if not workspace.is_dir():
        return False

    with tempfile.TemporaryDirectory(prefix="evolve_planner_acceptance_") as tmp:
        tmp_dir = Path(tmp)
        ctx = {}

        try:
            test_plan_and_validate(workspace, tmp_dir, ctx)
        except Exception as exc:
            record("plan_phase_unexpected_exception", False, repr(exc))

        try:
            test_plan_errors(workspace, tmp_dir)
        except Exception as exc:
            record("plan_errors_phase_unexpected_exception", False, repr(exc))

        try:
            test_simulate(workspace, tmp_dir, ctx)
        except Exception as exc:
            record("simulate_phase_unexpected_exception", False, repr(exc))

    return all(item["pass"] for item in CHECKS)


if __name__ == "__main__":
    try:
        passed = main()
    except BaseException as exc:
        record("top_level_unexpected_exception", False, repr(exc))
        passed = False

    result = {
        "pass": bool(passed and not FAILURES),
        "checks": CHECKS,
        "failures": FAILURES,
    }
    sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.exit(0 if result["pass"] else 1)
