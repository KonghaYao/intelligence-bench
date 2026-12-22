import copy
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

CHECKS = []
FAILURES = []


def record(name, ok, detail=""):
    ok = bool(ok)
    CHECKS.append({"name": name, "pass": ok})
    if not ok:
        msg = name
        if detail:
            msg += ": " + str(detail).replace("\n", " ")[:500]
        FAILURES.append(msg)


def write_json(path, obj):
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def read_bytes(path):
    return Path(path).read_bytes()


def run_cli(workspace, args, timeout=30):
    env = os.environ.copy()
    old_path = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = workspace if not old_path else workspace + os.pathsep + old_path
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    cmd = [sys.executable, "-m", "splitplan"] + list(args)
    try:
        cp = subprocess.run(
            cmd,
            cwd=workspace,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
        return (
            cp.returncode,
            cp.stdout.decode("utf-8", "replace"),
            cp.stderr.decode("utf-8", "replace"),
        )
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return 124, out, "TIMEOUT: " + err
    except Exception as exc:
        return 125, "", "RUN_ERROR: " + repr(exc)


def run_python(workspace, args, timeout=30):
    env = os.environ.copy()
    old_path = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = workspace if not old_path else workspace + os.pathsep + old_path
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        cp = subprocess.run(
            [sys.executable] + list(args),
            cwd=workspace,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
        return (
            cp.returncode,
            cp.stdout.decode("utf-8", "replace"),
            cp.stderr.decode("utf-8", "replace"),
        )
    except Exception as exc:
        return 125, "", "RUN_ERROR: " + repr(exc)


def section(label, fn):
    try:
        fn()
    except Exception as exc:
        record(label + "_exception", False, repr(exc))


def find_deliverables(workspace):
    readme = False
    example = False
    for root, dirs, files in os.walk(workspace):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", ".venv", "venv")]
        rel = os.path.relpath(root, workspace)
        parts = [] if rel == "." else list(Path(rel).parts)
        if len(parts) > 5:
            dirs[:] = []
        for f in files:
            low = f.lower()
            full = os.path.join(root, f)
            try:
                nonempty = os.path.getsize(full) > 0
            except OSError:
                nonempty = False
            if nonempty and (low == "readme" or low.startswith("readme.") or low.startswith("readme_")):
                readme = True
            if nonempty and (
                "example" in low
                or "sample" in low
                or "demo" in low
                or any(p.lower() in ("example", "examples", "sample", "samples", "demo") for p in parts)
            ):
                example = True
    return readme, example


def main():
    if len(sys.argv) != 2:
        record("cli_usage", False, "usage: python3 check.py <workspace_dir>")
        print(json.dumps({"pass": False, "checks": CHECKS, "failures": FAILURES}, ensure_ascii=False))
        return 1

    workspace = os.path.abspath(sys.argv[1])
    if not os.path.isdir(workspace):
        record("workspace_exists", False, workspace)
        print(json.dumps({"pass": False, "checks": CHECKS, "failures": FAILURES}, ensure_ascii=False))
        return 1
    record("workspace_exists", True)

    def check_deliverables():
        main_py = os.path.join(workspace, "splitplan", "__main__.py")
        record("deliverable_main_py_exists", os.path.isfile(main_py), main_py)
        rc, out, err = run_python(workspace, ["-c", "import splitplan; print(splitplan.__name__)"])
        record("deliverable_package_importable", rc == 0, err or out)
        has_readme, has_example = find_deliverables(workspace)
        record("deliverable_readme_present", has_readme, "README not found")
        record("deliverable_example_present", has_example, "example/demo/sample not found")

    section("deliverables", check_deliverables)

    with tempfile.TemporaryDirectory(prefix="splitplan_check_") as tmpdir:
        tmp = Path(tmpdir)

        base_snapshot = {
            "modules": [
                {"name": "cart", "loc": 30, "owner": "team-cart", "violations": ["legacy-cart"]},
                {"name": "orders", "loc": 80, "owner": "team-orders", "violations": []},
                {"name": "billing", "loc": 50, "owner": "team-billing", "violations": []},
                {"name": "common", "loc": 40, "owner": "platform", "violations": []},
            ],
            "dependencies": [
                ["cart", "common"],
                ["orders", "billing"],
                ["billing", "common"],
            ],
            "target_groups": [
                {"group": "g-order", "members": ["orders", "cart"]},
                {"group": "g-billing", "members": ["billing"]},
            ],
            "shared_kernel": ["common"],
        }

        base_policy = {
            "releases": ["R1", "R2"],
            "max_groups_per_release": 1,
            "release_loc_budget": 10000,
            "strict_ordering": True,
        }

        snap_path = tmp / "snapshot.json"
        pol_path = tmp / "policy.json"
        write_json(snap_path, base_snapshot)
        write_json(pol_path, base_policy)

        state_ctx = {"roadmap": None, "roadmap_bytes": None, "roadmap_path": None}

        def check_plan_positive():
            out1 = tmp / "roadmap1.json"
            out2 = tmp / "roadmap2.json"
            rc1, so1, se1 = run_cli(
                workspace,
                ["plan", "--snapshot", str(snap_path), "--policy", str(pol_path), "--out", str(out1)],
            )
            record("plan_positive_exit_zero", rc1 == 0, "rc=%s stderr=%s stdout=%s" % (rc1, se1, so1))

            road = None
            if out1.is_file():
                try:
                    road = read_json(out1)
                    record("plan_positive_output_json", True)
                except Exception as exc:
                    record("plan_positive_output_json", False, repr(exc))
            else:
                record("plan_positive_output_json", False, "output file missing")

            if road is not None:
                state_ctx["roadmap"] = road
                state_ctx["roadmap_bytes"] = read_bytes(out1)
                state_ctx["roadmap_path"] = out1

                releases = road.get("releases") if isinstance(road, dict) else None
                record(
                    "plan_release_coverage_order",
                    isinstance(releases, list)
                    and [r.get("release") for r in releases if isinstance(r, dict)] == ["R1", "R2"],
                    releases,
                )

                if isinstance(releases, list) and len(releases) == 2 and all(isinstance(r, dict) for r in releases):
                    record(
                        "plan_forced_strict_schedule",
                        releases[0].get("groups") == ["g-billing"]
                        and releases[1].get("groups") == ["g-order"],
                        "R1 groups=%r, R2 groups=%r"
                        % (releases[0].get("groups"), releases[1].get("groups")),
                    )

                    groups_by_name = {
                        g["group"]: list(g["members"]) for g in base_snapshot["target_groups"]
                    }
                    module_loc = {m["name"]: m["loc"] for m in base_snapshot["modules"]}

                    group_sort_ok = True
                    module_sort_ok = True
                    module_match_ok = True
                    loc_ok = True
                    gate_schema_ok = True
                    gate_checks_ok = True
                    checkpoint_ok = True

                    for rel in releases:
                        rname = rel.get("release")
                        groups = rel.get("groups")
                        modules = rel.get("modules")
                        loc = rel.get("loc")
                        gate = rel.get("gate")

                        if not isinstance(groups, list) or groups != sorted(groups):
                            group_sort_ok = False
                        if not isinstance(modules, list) or modules != sorted(modules):
                            module_sort_ok = False

                        expected_modules = []
                        if isinstance(groups, list):
                            for gname in groups:
                                if gname not in groups_by_name:
                                    module_match_ok = False
                                else:
                                    expected_modules.extend(groups_by_name[gname])
                        expected_modules = sorted(expected_modules)

                        if modules != expected_modules:
                            module_match_ok = False

                        expected_loc = sum(module_loc.get(m, -1) for m in expected_modules)
                        if loc != expected_loc:
                            loc_ok = False

                        if not isinstance(gate, dict):
                            gate_schema_ok = False
                            continue
                        checks = gate.get("checks")
                        if not isinstance(checks, list) or not all(isinstance(c, str) for c in checks):
                            gate_checks_ok = False
                        if gate.get("checkpoint") != "gate-%s" % rname:
                            checkpoint_ok = False

                    record("plan_release_group_sorting", group_sort_ok)
                    record("plan_release_module_match", module_match_ok)
                    record("plan_release_module_sorting", module_sort_ok)
                    record("plan_release_loc_sum", loc_ok)
                    record("plan_gate_object_schema", gate_schema_ok)
                    record("plan_gate_checks_string_array", gate_checks_ok)
                    record("plan_gate_checkpoint_values", checkpoint_ok)

                record(
                    "plan_remaining_monolith",
                    road.get("remaining_monolith") == ["common"],
                    road.get("remaining_monolith"),
                )
                summary = road.get("summary")
                record(
                    "plan_summary_fields",
                    isinstance(summary, dict)
                    and summary.get("total_groups") == 2
                    and summary.get("final_release") == "R2",
                    summary,
                )

            rc2, so2, se2 = run_cli(
                workspace,
                ["plan", "--snapshot", str(snap_path), "--policy", str(pol_path), "--out", str(out2)],
            )
            record("plan_second_run_exit_zero", rc2 == 0, "rc=%s stderr=%s" % (rc2, se2))
            if out1.is_file() and out2.is_file():
                record(
                    "plan_repeated_output_byte_identical",
                    read_bytes(out1) == read_bytes(out2),
                    "outputs differ",
                )
            else:
                record("plan_repeated_output_byte_identical", False, "one or both outputs missing")

        section("plan_positive", check_plan_positive)

        def check_plan_loose_boundary():
            loose_policy = copy.deepcopy(base_policy)
            loose_policy["releases"] = ["R1"]
            loose_policy["max_groups_per_release"] = 2
            loose_policy["release_loc_budget"] = 160
            loose_policy["strict_ordering"] = False
            lp = tmp / "policy_loose_boundary.json"
            lo = tmp / "roadmap_loose_boundary.json"
            write_json(lp, loose_policy)
            rc, so, se = run_cli(
                workspace,
                ["plan", "--snapshot", str(snap_path), "--policy", str(lp), "--out", str(lo)],
            )
            record("plan_strict_false_boundary_exit_zero", rc == 0, "rc=%s stderr=%s" % (rc, se))
            if rc == 0 and lo.is_file():
                try:
                    r = read_json(lo)
                    rels = r.get("releases")
                    ok = (
                        isinstance(rels, list)
                        and len(rels) == 1
                        and rels[0].get("groups") == ["g-billing", "g-order"]
                        and rels[0].get("loc") == 160
                    )
                    record("plan_strict_false_exact_budget_and_capacity", ok, rels)
                except Exception as exc:
                    record("plan_strict_false_exact_budget_and_capacity", False, repr(exc))
            else:
                record("plan_strict_false_exact_budget_and_capacity", False, "no output")

        section("plan_loose_boundary", check_plan_loose_boundary)

        def check_validate_base():
            road_path = state_ctx.get("roadmap_path")
            if not road_path or not Path(road_path).is_file():
                record("validate_valid_roadmap", False, "valid roadmap unavailable")
                return
            rc, so, se = run_cli(
                workspace,
                [
                    "validate",
                    "--roadmap",
                    str(road_path),
                    "--snapshot",
                    str(snap_path),
                    "--policy",
                    str(pol_path),
                ],
            )
            record("validate_valid_exit_zero", rc == 0, "rc=%s stderr=%s stdout=%s" % (rc, se, so))
            record("validate_valid_prints_VALID", "VALID" in so and "INVALID_ROADMAP:" not in (so + se), so + se)

        section("validate_base", check_validate_base)

        def check_advance_sequence():
            road_path = state_ctx.get("roadmap_path")
            if not road_path or not Path(road_path).is_file():
                record("advance_valid_sequence_available", False, "valid roadmap unavailable")
                return

            state_path = tmp / "advance_state.json"
            gate1_path = tmp / "gate1.json"
            gate2_path = tmp / "gate2.json"

            rc1, so1, se1 = run_cli(
                workspace,
                [
                    "advance",
                    "--roadmap",
                    str(road_path),
                    "--snapshot",
                    str(snap_path),
                    "--policy",
                    str(pol_path),
                    "--state",
                    str(state_path),
                    "--out",
                    str(gate1_path),
                ],
            )
            record("advance_first_exit_zero", rc1 == 0, "rc=%s stderr=%s" % (rc1, se1))

            gate1 = None
            if gate1_path.is_file():
                try:
                    gate1 = read_json(gate1_path)
                except Exception as exc:
                    record("advance_first_gate_json", False, repr(exc))
            else:
                record("advance_first_gate_json", False, "gate1 missing")

            if gate1 is not None:
                record(
                    "advance_first_gate_release_status",
                    gate1.get("release") == "R1" and gate1.get("status") == "PASSED",
                    gate1,
                )
                record(
                    "advance_first_gate_fields",
                    gate1.get("groups") == ["g-billing"]
                    and gate1.get("checkpoint") == "gate-R1"
                    and isinstance(gate1.get("checks"), list)
                    and all(isinstance(x, str) for x in gate1.get("checks", [])),
                    gate1,
                )

            state1 = None
            if state_path.is_file():
                try:
                    state1 = read_json(state_path)
                except Exception as exc:
                    record("advance_first_state_json", False, repr(exc))
            else:
                record("advance_first_state_json", False, "state missing")

            if state1 is not None:
                record(
                    "advance_first_completed_releases",
                    state1.get("completed_releases") == ["R1"],
                    state1.get("completed_releases"),
                )
                record(
                    "advance_state_records_checkpoint_R1",
                    "gate-R1" in json.dumps(state1, ensure_ascii=False),
                    state1,
                )

            state_bytes_after_r1 = read_bytes(state_path) if state_path.is_file() else None
            gate1_before = copy.deepcopy(gate1)

            # Same --out path: must idempotently return the recorded R1 result.
            rc_rep1, so_rep1, se_rep1 = run_cli(
                workspace,
                [
                    "advance",
                    "--roadmap",
                    str(road_path),
                    "--snapshot",
                    str(snap_path),
                    "--policy",
                    str(pol_path),
                    "--state",
                    str(state_path),
                    "--out",
                    str(gate1_path),
                ],
            )
            record("advance_repeat_R1_exit_zero", rc_rep1 == 0, "rc=%s stderr=%s" % (rc_rep1, se_rep1))

            gate1_after = None
            if gate1_path.is_file():
                try:
                    gate1_after = read_json(gate1_path)
                except Exception as exc:
                    record("advance_repeat_R1_gate_json", False, repr(exc))
            if gate1_after is not None and gate1_before is not None:
                record(
                    "advance_repeat_R1_returns_recorded_result",
                    gate1_after.get("release") == "R1" and gate1_after == gate1_before,
                    gate1_after,
                )
            else:
                record("advance_repeat_R1_returns_recorded_result", False, "gate data unavailable")

            if state_path.is_file() and state_bytes_after_r1 is not None:
                record(
                    "advance_repeat_R1_state_unchanged",
                    read_bytes(state_path) == state_bytes_after_r1,
                    "state bytes changed on idempotent repeat",
                )
            else:
                record("advance_repeat_R1_state_unchanged", False, "state missing")

            # Fresh output path: proceed to the next unfinished release R2.
            rc2, so2, se2 = run_cli(
                workspace,
                [
                    "advance",
                    "--roadmap",
                    str(road_path),
                    "--snapshot",
                    str(snap_path),
                    "--policy",
                    str(pol_path),
                    "--state",
                    str(state_path),
                    "--out",
                    str(gate2_path),
                ],
            )
            record("advance_second_exit_zero", rc2 == 0, "rc=%s stderr=%s" % (rc2, se2))

            gate2 = None
            if gate2_path.is_file():
                try:
                    gate2 = read_json(gate2_path)
                except Exception as exc:
                    record("advance_second_gate_json", False, repr(exc))
            else:
                record("advance_second_gate_json", False, "gate2 missing")

            if gate2 is not None:
                record(
                    "advance_second_gate_release_status",
                    gate2.get("release") == "R2"
                    and gate2.get("status") == "PASSED"
                    and gate2.get("checkpoint") == "gate-R2"
                    and gate2.get("groups") == ["g-order"],
                    gate2,
                )

            state2 = None
            if state_path.is_file():
                try:
                    state2 = read_json(state_path)
                except Exception as exc:
                    record("advance_second_state_json", False, repr(exc))
            if state2 is not None:
                record(
                    "advance_second_completed_releases",
                    state2.get("completed_releases") == ["R1", "R2"],
                    state2.get("completed_releases"),
                )
                record(
                    "advance_state_records_checkpoint_R2",
                    "gate-R2" in json.dumps(state2, ensure_ascii=False),
                    state2,
                )

            state_bytes_after_r2 = read_bytes(state_path) if state_path.is_file() else None
            gate2_before = copy.deepcopy(gate2)

            rc_rep2, so_rep2, se_rep2 = run_cli(
                workspace,
                [
                    "advance",
                    "--roadmap",
                    str(road_path),
                    "--snapshot",
                    str(snap_path),
                    "--policy",
                    str(pol_path),
                    "--state",
                    str(state_path),
                    "--out",
                    str(gate2_path),
                ],
            )
            record("advance_repeat_R2_exit_zero", rc_rep2 == 0, "rc=%s stderr=%s" % (rc_rep2, se_rep2))

            gate2_after = None
            if gate2_path.is_file():
                try:
                    gate2_after = read_json(gate2_path)
                except Exception as exc:
                    record("advance_repeat_R2_gate_json", False, repr(exc))
            if gate2_after is not None and gate2_before is not None:
                record(
                    "advance_repeat_R2_completion_result",
                    gate2_after.get("release") == "R2" and gate2_after == gate2_before,
                    gate2_after,
                )
            else:
                record("advance_repeat_R2_completion_result", False, "gate data unavailable")

            if state_path.is_file() and state_bytes_after_r2 is not None:
                record(
                    "advance_repeat_R2_no_duplicate_append",
                    read_bytes(state_path) == state_bytes_after_r2,
                    "state bytes changed on completion repeat",
                )
            else:
                record("advance_repeat_R2_no_duplicate_append", False, "state missing")

        section("advance_sequence", check_advance_sequence)

        plan_error_counter = [0]

        def plan_error_case(label, snapshot_obj, policy_obj, prefix, preexisting=None):
            plan_error_counter[0] += 1
            base = "%s_%d" % (label, plan_error_counter[0])
            s = tmp / (base + "_snapshot.json")
            p = tmp / (base + "_policy.json")
            o = tmp / (base + "_out.json")
            write_json(s, snapshot_obj)
            write_json(p, policy_obj)
            if preexisting is not None:
                o.write_bytes(preexisting)
            rc, so, se = run_cli(
                workspace,
                ["plan", "--snapshot", str(s), "--policy", str(p), "--out", str(o)],
            )
            record(base + "_exit_code_2", rc == 2, "rc=%s stdout=%s stderr=%s" % (rc, so, se))
            record(base + "_stderr_prefix", prefix in se, "stderr=%r" % se)
            if preexisting is None:
                record(base + "_no_output_created", not o.exists(), "output was created")
            else:
                ok = o.exists() and o.read_bytes() == preexisting
                record(base + "_output_not_rewritten", ok, "sentinel changed or missing")

        def check_plan_errors_acceptance():
            # Cross-group dependency cycle.
            snap_cycle = copy.deepcopy(base_snapshot)
            snap_cycle["dependencies"].append(["billing", "orders"])
            plan_error_case("plan_cycle", snap_cycle, base_policy, "GROUP_CYCLE:")

            # Unknown dependency target.
            snap_unknown = copy.deepcopy(base_snapshot)
            snap_unknown["dependencies"].append(["cart", "ghost"])
            plan_error_case("plan_unknown_dependency", snap_unknown, base_policy, "UNKNOWN_MODULE:")

            # Budget too small for g-order (110 > 100).
            pol_budget = copy.deepcopy(base_policy)
            pol_budget["release_loc_budget"] = 100
            plan_error_case("plan_budget_infeasible", base_snapshot, pol_budget, "INFEASIBLE_ROADMAP:")

            # Too few releases for serial strict ordering / one group per release.
            pol_short = copy.deepcopy(base_policy)
            pol_short["releases"] = ["R1"]
            plan_error_case("plan_release_count_infeasible", base_snapshot, pol_short, "INFEASIBLE_ROADMAP:")

        section("plan_errors_acceptance", check_plan_errors_acceptance)

        def check_plan_errors_validation():
            # Unknown group member.
            snap_unknown_member = copy.deepcopy(base_snapshot)
            snap_unknown_member["target_groups"][0]["members"].append("ghost")
            plan_error_case(
                "plan_unknown_group_member",
                snap_unknown_member,
                base_policy,
                "UNKNOWN_MODULE:",
            )

            # Invalid snapshot: duplicate module name.
            snap_dup_module = copy.deepcopy(base_snapshot)
            snap_dup_module["modules"].append(copy.deepcopy(snap_dup_module["modules"][0]))
            plan_error_case("plan_invalid_duplicate_module", snap_dup_module, base_policy, "INVALID_SNAPSHOT:")

            # Invalid snapshot: non-positive loc.
            snap_bad_loc = copy.deepcopy(base_snapshot)
            snap_bad_loc["modules"][0]["loc"] = 0
            plan_error_case("plan_invalid_loc", snap_bad_loc, base_policy, "INVALID_SNAPSHOT:")

            # Invalid snapshot: module assigned to two groups.
            snap_overlap = copy.deepcopy(base_snapshot)
            snap_overlap["target_groups"][1]["members"].append("cart")
            plan_error_case("plan_invalid_group_overlap", snap_overlap, base_policy, "INVALID_SNAPSHOT:")

            # Invalid snapshot: non-kernel module not assigned.
            snap_unassigned = copy.deepcopy(base_snapshot)
            snap_unassigned["modules"].append(
                {"name": "search", "loc": 10, "owner": "team-search", "violations": []}
            )
            plan_error_case("plan_invalid_unassigned_module", snap_unassigned, base_policy, "INVALID_SNAPSHOT:")

            # Invalid snapshot: malformed dependency pair.
            snap_bad_dep = copy.deepcopy(base_snapshot)
            snap_bad_dep["dependencies"].append(["cart"])
            plan_error_case("plan_invalid_dependency_shape", snap_bad_dep, base_policy, "INVALID_SNAPSHOT:")

            # Invalid snapshot: missing required module name; preserve existing out bytes.
            snap_missing_name = copy.deepcopy(base_snapshot)
            snap_missing_name["modules"][0].pop("name", None)
            plan_error_case(
                "plan_invalid_missing_name",
                snap_missing_name,
                base_policy,
                "INVALID_SNAPSHOT:",
                preexisting=b"DO_NOT_OVERWRITE",
            )

        section("plan_errors_validation", check_plan_errors_validation)

        def check_policy_errors():
            cases = []
            p = copy.deepcopy(base_policy)
            p["releases"] = []
            cases.append(("empty_releases", p))

            p = copy.deepcopy(base_policy)
            p["max_groups_per_release"] = 0
            cases.append(("zero_max_groups", p))

            p = copy.deepcopy(base_policy)
            p["release_loc_budget"] = 0
            cases.append(("zero_budget", p))

            p = copy.deepcopy(base_policy)
            p["strict_ordering"] = "true"
            cases.append(("bad_strict_type", p))

            p = copy.deepcopy(base_policy)
            p.pop("releases", None)
            cases.append(("missing_releases", p))

            for label, pol in cases:
                plan_error_case("plan_invalid_policy_" + label, base_snapshot, pol, "INVALID_POLICY:")

        section("policy_errors", check_policy_errors)

        def make_invalid_validate_case(label, mutated_roadmap, snapshot_p, policy_p):
            rp = tmp / ("validate_" + label + ".json")
            write_json(rp, mutated_roadmap)
            rc, so, se = run_cli(
                workspace,
                [
                    "validate",
                    "--roadmap",
                    str(rp),
                    "--snapshot",
                    str(snapshot_p),
                    "--policy",
                    str(policy_p),
                ],
            )
            combined = so + "\n" + se
            record("validate_" + label + "_nonzero", rc != 0, "rc=%s output=%s" % (rc, combined))
            record(
                "validate_" + label + "_error_prefix",
                "INVALID_ROADMAP:" in combined,
                "output=%r" % combined,
            )

        def check_validate_mutations():
            road = state_ctx.get("roadmap")
            if not isinstance(road, dict) or not isinstance(road.get("releases"), list) or len(road["releases"]) != 2:
                record("validate_mutations_available", False, "valid roadmap unavailable")
                return

            # Acceptance: swap R1 and R2 groups (and coherent modules/loc).
            swapped = copy.deepcopy(road)
            r0 = swapped["releases"][0]
            r1 = swapped["releases"][1]
            r0["groups"], r1["groups"] = r1["groups"], r0["groups"]
            r0["modules"], r1["modules"] = r1["modules"], r0["modules"]
            r0["loc"], r1["loc"] = r1["loc"], r0["loc"]
            make_invalid_validate_case("swapped_releases", swapped, snap_path, pol_path)

            # Version coverage missing R2.
            missing_release = copy.deepcopy(road)
            missing_release["releases"] = missing_release["releases"][:1]
            make_invalid_validate_case("missing_release", missing_release, snap_path, pol_path)

            # Duplicate g-billing and omit g-order.
            duplicate_group = copy.deepcopy(road)
            duplicate_group["releases"][1]["groups"] = ["g-billing"]
            duplicate_group["releases"][1]["modules"] = ["billing"]
            duplicate_group["releases"][1]["loc"] = 50
            make_invalid_validate_case("duplicate_group", duplicate_group, snap_path, pol_path)

            # Wrong remaining_monolith.
            wrong_remaining = copy.deepcopy(road)
            wrong_remaining["remaining_monolith"] = ["cart", "common"]
            make_invalid_validate_case("wrong_remaining", wrong_remaining, snap_path, pol_path)

            # Resource capacity violation: both groups in R1 while max_groups=1,
            # strict_ordering=false so ordering itself permits same release.
            both_r1 = copy.deepcopy(road)
            both_r1["releases"][0]["groups"] = ["g-billing", "g-order"]
            both_r1["releases"][0]["modules"] = ["billing", "cart", "orders"]
            both_r1["releases"][0]["loc"] = 160
            both_r1["releases"][1]["groups"] = []
            both_r1["releases"][1]["modules"] = []
            both_r1["releases"][1]["loc"] = 0

            pol_false_max1 = copy.deepcopy(base_policy)
            pol_false_max1["strict_ordering"] = False
            pol_false_max1["max_groups_per_release"] = 1
            p_false_max1 = tmp / "policy_false_max1.json"
            write_json(p_false_max1, pol_false_max1)
            make_invalid_validate_case("group_count_capacity", both_r1, snap_path, p_false_max1)

            # Loc budget violation under otherwise ordered route: g-order loc 110 > 100.
            pol_budget100 = copy.deepcopy(base_policy)
            pol_budget100["release_loc_budget"] = 100
            p_budget100 = tmp / "policy_budget100_for_validate.json"
            write_json(p_budget100, pol_budget100)
            make_invalid_validate_case("loc_budget", road, snap_path, p_budget100)

        section("validate_mutations", check_validate_mutations)

        def advance_fail_case(label, roadmap_obj, snapshot_obj, policy_obj):
            rp = tmp / ("adv_fail_%s_road.json" % label)
            sp = tmp / ("adv_fail_%s_snap.json" % label)
            pp = tmp / ("adv_fail_%s_pol.json" % label)
            stp = tmp / ("adv_fail_%s_state.json" % label)
            outp = tmp / ("adv_fail_%s_gate.json" % label)
            write_json(rp, roadmap_obj)
            write_json(sp, snapshot_obj)
            write_json(pp, policy_obj)

            rc, so, se = run_cli(
                workspace,
                [
                    "advance",
                    "--roadmap",
                    str(rp),
                    "--snapshot",
                    str(sp),
                    "--policy",
                    str(pp),
                    "--state",
                    str(stp),
                    "--out",
                    str(outp),
                ],
            )
            record("advance_fail_" + label + "_nonzero", rc != 0, "rc=%s stdout=%s stderr=%s" % (rc, so, se))
            record("advance_fail_" + label + "_GATE_FAILED", "GATE_FAILED:" in se, "stderr=%r" % se)

            completed = []
            state_ok = True
            if stp.is_file():
                try:
                    st = read_json(stp)
                    completed = st.get("completed_releases", []) if isinstance(st, dict) else []
                    if not isinstance(completed, list):
                        state_ok = False
                        completed = []
                except Exception:
                    state_ok = False
            record(
                "advance_fail_" + label + "_state_not_advanced",
                state_ok and "R1" not in completed,
                "state_ok=%s completed=%r" % (state_ok, completed),
            )

        def check_advance_failures():
            road = state_ctx.get("roadmap")
            if not isinstance(road, dict) or not isinstance(road.get("releases"), list) or len(road["releases"]) != 2:
                record("advance_failures_available", False, "valid roadmap unavailable")
                return

            # Acceptance #5: early extraction of g-order (depends on unreleased billing).
            early = copy.deepcopy(road)
            r0 = early["releases"][0]
            r1 = early["releases"][1]
            r0["groups"], r1["groups"] = r1["groups"], r0["groups"]
            r0["modules"], r1["modules"] = r1["modules"], r0["modules"]
            r0["loc"], r1["loc"] = r1["loc"], r0["loc"]
            advance_fail_case("early_dependent_group", early, base_snapshot, base_policy)

            # Group count violation at gate time.
            both_r1 = copy.deepcopy(road)
            both_r1["releases"][0]["groups"] = ["g-billing", "g-order"]
            both_r1["releases"][0]["modules"] = ["billing", "cart", "orders"]
            both_r1["releases"][0]["loc"] = 160
            both_r1["releases"][1]["groups"] = []
            both_r1["releases"][1]["modules"] = []
            both_r1["releases"][1]["loc"] = 0

            pol_false_max1 = copy.deepcopy(base_policy)
            pol_false_max1["strict_ordering"] = False
            pol_false_max1["max_groups_per_release"] = 1
            advance_fail_case("group_count_gate", both_r1, base_snapshot, pol_false_max1)

            # Loc budget violation at gate time, capacity permits two groups.
            pol_false_budget = copy.deepcopy(base_policy)
            pol_false_budget["strict_ordering"] = False
            pol_false_budget["max_groups_per_release"] = 2
            pol_false_budget["release_loc_budget"] = 100
            advance_fail_case("loc_budget_gate", both_r1, base_snapshot, pol_false_budget)

            # Current snapshot creates an extracted->unreleased dependency at R1.
            snap_changed = copy.deepcopy(base_snapshot)
            snap_changed["dependencies"].append(["billing", "orders"])
            advance_fail_case("snapshot_backward_dependency", road, snap_changed, base_policy)

        section("advance_failures", check_advance_failures)

    passed = len(FAILURES) == 0
    result = {
        "pass": passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        # Never terminate without the required single-line JSON report.
        record("unhandled_top_level_exception", False, repr(exc))
        print(json.dumps({"pass": False, "checks": CHECKS, "failures": FAILURES}, ensure_ascii=False))
        sys.exit(1)
