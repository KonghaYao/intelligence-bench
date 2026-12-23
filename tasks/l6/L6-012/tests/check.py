import copy
import json
import os
import subprocess
import sys
import tempfile


CHECKS = []
FAILURES = []


def add_check(name, ok, detail=""):
    ok = bool(ok)
    CHECKS.append({"name": name, "pass": ok})
    if not ok:
        if detail is None:
            detail = ""
        detail = str(detail)
        if len(detail) > 600:
            detail = detail[:600] + "..."
        FAILURES.append(name + (": " + detail if detail else ""))


def write_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")


def read_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def run_cli(workspace, args, timeout=40):
    env = os.environ.copy()
    env["PYTHONPATH"] = workspace
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "lifecycle"] + args,
            cwd=workspace,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
        return {
            "rc": proc.returncode,
            "stdout": proc.stdout.decode("utf-8", errors="replace"),
            "stderr": proc.stderr.decode("utf-8", errors="replace"),
        }
    except subprocess.TimeoutExpired:
        return {"rc": -999, "stdout": "", "stderr": "TIMEOUT"}
    except Exception as exc:
        return {"rc": -998, "stdout": "", "stderr": repr(exc)}


def all_roadmap_changes(roadmap):
    result = []
    for rel in roadmap.get("releases", []):
        if not isinstance(rel, dict):
            continue
        version = rel.get("version")
        changes = rel.get("changes", [])
        if isinstance(changes, list):
            for change in changes:
                if isinstance(change, dict):
                    result.append((version, rel, change))
    return result


def change_versions(roadmap, symbol, action):
    versions = []
    for version, _rel, change in all_roadmap_changes(roadmap):
        if change.get("symbol") == symbol and change.get("action") == action:
            versions.append(version)
    return versions


def release_index_map(roadmap):
    mapping = {}
    releases = roadmap.get("releases", [])
    if isinstance(releases, list):
        for idx, rel in enumerate(releases):
            if isinstance(rel, dict) and isinstance(rel.get("version"), str):
                mapping[rel["version"]] = idx
    return mapping


def recompute_breaking_counts(roadmap):
    breaking = {"remove", "signature_break"}
    for rel in roadmap.get("releases", []):
        if isinstance(rel, dict):
            rel["breaking_count"] = sum(
                1
                for change in rel.get("changes", [])
                if isinstance(change, dict) and change.get("action") in breaking
            )


def sort_release_changes(roadmap):
    for rel in roadmap.get("releases", []):
        if isinstance(rel, dict) and isinstance(rel.get("changes"), list):
            rel["changes"].sort(
                key=lambda c: (
                    str(c.get("symbol", "")),
                    str(c.get("action", "")),
                )
            )


def move_change(roadmap, symbol, action, destination_version):
    mutated = copy.deepcopy(roadmap)
    source = None
    moved = None
    for rel in mutated.get("releases", []):
        if not isinstance(rel, dict):
            continue
        new_changes = []
        for change in rel.get("changes", []):
            if (
                moved is None
                and isinstance(change, dict)
                and change.get("symbol") == symbol
                and change.get("action") == action
            ):
                source = rel
                moved = change
            else:
                new_changes.append(change)
        rel["changes"] = new_changes

    if moved is None:
        return None, False

    destination = None
    for rel in mutated.get("releases", []):
        if isinstance(rel, dict) and rel.get("version") == destination_version:
            destination = rel
            break

    if destination is None:
        return None, False

    moved["release"] = destination_version
    destination.setdefault("changes", []).append(moved)
    sort_release_changes(mutated)
    recompute_breaking_counts(mutated)
    return mutated, True


def validate_invalid(name, workspace, temp_dir, roadmap, surface, policy):
    roadmap_path = os.path.join(temp_dir, name + "_roadmap.json")
    surface_path = os.path.join(temp_dir, name + "_surface.json")
    policy_path = os.path.join(temp_dir, name + "_policy.json")
    write_json(roadmap_path, roadmap)
    write_json(surface_path, surface)
    write_json(policy_path, policy)
    result = run_cli(
        workspace,
        [
            "validate",
            "--roadmap",
            roadmap_path,
            "--surface",
            surface_path,
            "--policy",
            policy_path,
        ],
    )
    combined = result["stdout"] + "\n" + result["stderr"]
    ok = result["rc"] != 0 and "INVALID_ROADMAP:" in combined
    add_check(
        name,
        ok,
        "rc=%s stderr=%r stdout=%r"
        % (result["rc"], result["stderr"], result["stdout"]),
    )


def run_plan_error(name, workspace, temp_dir, surface, policy, expected_prefix):
    surface_path = os.path.join(temp_dir, name + "_surface.json")
    policy_path = os.path.join(temp_dir, name + "_policy.json")
    out_path = os.path.join(temp_dir, name + "_out.json")
    write_json(surface_path, surface)
    write_json(policy_path, policy)
    result = run_cli(
        workspace,
        [
            "plan",
            "--surface",
            surface_path,
            "--policy",
            policy_path,
            "--out",
            out_path,
        ],
    )
    ok = (
        result["rc"] == 2
        and expected_prefix in (result["stdout"] + "\n" + result["stderr"])
        and not os.path.exists(out_path)
    )
    add_check(
        name,
        ok,
        "rc=%s stderr=%r out_exists=%s"
        % (result["rc"], result["stderr"], os.path.exists(out_path)),
    )


def find_step(steps, site, symbol, action=None):
    if not isinstance(steps, list):
        return []
    matches = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        if step.get("site") != site or step.get("from") != symbol:
            continue
        if action is not None and step.get("action") != action:
            continue
        matches.append(step)
    return matches


def steps_sorted(steps):
    if not isinstance(steps, list):
        return False
    previous = None
    for step in steps:
        if not isinstance(step, dict):
            return False
        site = step.get("site")
        source = step.get("from")
        if not isinstance(site, str) or not isinstance(source, str):
            return False
        key = (site, source)
        if previous is not None and key < previous:
            return False
        previous = key
    return True


def item_version(item):
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        for key in ("milestone", "version", "release"):
            value = item.get(key)
            if isinstance(value, str):
                return value
    return None


def locate_processed_list(obj):
    candidates = []

    def walk(current):
        if isinstance(current, dict):
            for key, value in current.items():
                if isinstance(value, list):
                    versions = [item_version(x) for x in value]
                    non_null = [x for x in versions if isinstance(x, str)]
                    if len(non_null) >= 3 and len(set(non_null)) >= 3:
                        key_lower = str(key).lower()
                        score = 0
                        if "process" in key_lower:
                            score += 30
                        if "milestone" in key_lower:
                            score += 25
                        if "history" in key_lower:
                            score += 20
                        if "completed" in key_lower:
                            score += 20
                        if "release" in key_lower:
                            score += 10
                        if "step" in key_lower:
                            score -= 20
                        candidates.append((score, current, key))
                if isinstance(value, (dict, list)):
                    walk(value)
        elif isinstance(current, list):
            for value in current:
                if isinstance(value, (dict, list)):
                    walk(value)

    walk(obj)
    if not candidates:
        return None, None
    candidates.sort(key=lambda row: row[0], reverse=True)
    _score, parent, key = candidates[0]
    return parent, key


def make_positive_fixture(temp_dir):
    surface = {
        "version": "1.8",
        "symbols": [
            {
                "name": "Client.connect",
                "kind": "method",
                "since": "1.0",
                "status": "active",
            },
            {
                "name": "Client.oldConnect",
                "kind": "method",
                "since": "1.0",
                "status": "deprecated",
                "replacement": "Client.connect",
            },
            {
                "name": "LegacyClient",
                "kind": "class",
                "since": "1.0",
                "status": "active",
            },
        ],
    }
    policy = {
        "releases": ["1.9", "2.0", "2.1", "3.0"],
        "min_deprecation_gap": 2,
        "max_changes_per_release": 3,
        "max_breaking_per_major": 2,
        "changes": [
            {"symbol": "NewClient", "action": "add", "kind": "class"},
            {
                "symbol": "LegacyClient",
                "action": "deprecate",
                "replacement": "NewClient",
            },
            {"symbol": "Client.connect", "action": "deprecate"},
            {"symbol": "LegacyClient", "action": "remove"},
            {"symbol": "Client.oldConnect", "action": "remove"},
            {
                "symbol": "Client.connect",
                "action": "signature_break",
                "new_signature": "connect(timeout: int, retries: int = 3)",
            },
        ],
    }
    return surface, policy


def check_documentation(workspace):
    readme_ok = False
    try:
        for name in os.listdir(workspace):
            path = os.path.join(workspace, name)
            if (
                os.path.isfile(path)
                and name.lower().startswith("readme")
                and os.path.getsize(path) > 0
            ):
                readme_ok = True
                break
    except Exception:
        readme_ok = False
    add_check("deliverable_readme_present", readme_ok, "non-empty README file not found")

    example_ok = False
    try:
        for root, dirs, files in os.walk(workspace):
            dirs[:] = [
                d for d in dirs if d not in ("__pycache__", ".git", ".hg", ".svn")
            ]
            rel = os.path.relpath(root, workspace)
            depth = 0 if rel == "." else len(rel.split(os.sep))
            if depth > 3:
                dirs[:] = []
                continue
            root_lower = os.path.basename(root).lower()
            if root_lower in ("example", "examples", "demo", "demos", "sample", "samples"):
                for filename in files:
                    path = os.path.join(root, filename)
                    if os.path.isfile(path) and os.path.getsize(path) > 0:
                        example_ok = True
                        break
            if not example_ok:
                for filename in files:
                    lower = filename.lower()
                    if (
                        any(token in lower for token in ("example", "demo", "sample"))
                        and os.path.isfile(os.path.join(root, filename))
                        and os.path.getsize(os.path.join(root, filename)) > 0
                    ):
                        example_ok = True
                        break
            if example_ok:
                break
    except Exception:
        example_ok = False
    add_check("deliverable_examples_present", example_ok, "no non-empty example/demo/sample found")


def execute_suite(workspace, temp_dir):
    check_documentation(workspace)

    surface, policy = make_positive_fixture(temp_dir)
    surface_path = os.path.join(temp_dir, "surface.json")
    policy_path = os.path.join(temp_dir, "policy.json")
    roadmap_path = os.path.join(temp_dir, "roadmap.json")
    write_json(surface_path, surface)
    write_json(policy_path, policy)

    plan_result = run_cli(
        workspace,
        [
            "plan",
            "--surface",
            surface_path,
            "--policy",
            policy_path,
            "--out",
            roadmap_path,
        ],
    )
    add_check(
        "plan_positive_exit_zero_and_output",
        plan_result["rc"] == 0 and os.path.isfile(roadmap_path),
        "rc=%s stderr=%r"
        % (plan_result["rc"], plan_result["stderr"]),
    )

    roadmap = None
    roadmap_bytes = None
    if os.path.isfile(roadmap_path):
        try:
            roadmap_bytes = read_bytes(roadmap_path)
            roadmap = json.loads(roadmap_bytes.decode("utf-8"))
            add_check("plan_output_valid_json_object", isinstance(roadmap, dict))
        except Exception as exc:
            add_check("plan_output_valid_json_object", False, repr(exc))

    if isinstance(roadmap, dict):
        try:
            releases = roadmap.get("releases")
            versions = (
                [rel.get("version") for rel in releases]
                if isinstance(releases, list)
                else []
            )
            add_check(
                "roadmap_release_coverage_order",
                versions == ["1.9", "2.0", "2.1", "3.0"],
                "versions=%r" % (versions,),
            )

            compat_map = {}
            if isinstance(releases, list):
                for rel in releases:
                    if isinstance(rel, dict):
                        compat_map[rel.get("version")] = rel.get("compat")
            expected_compat = {
                "1.9": "minor",
                "2.0": "major",
                "2.1": "minor",
                "3.0": "major",
            }
            add_check(
                "roadmap_compat_sequence",
                compat_map == expected_compat,
                "compat=%r" % (compat_map,),
            )
        except Exception as exc:
            add_check("roadmap_release_structure", False, repr(exc))

        try:
            all_changes = all_roadmap_changes(roadmap)
            add_check(
                "roadmap_total_policy_change_count",
                len(all_changes) == len(policy["changes"]),
                "roadmap_changes=%d expected=%d"
                % (len(all_changes), len(policy["changes"])),
            )

            placement_ok = True
            placement_detail = ""
            for policy_change in policy["changes"]:
                symbol = policy_change.get("symbol")
                action = policy_change.get("action")
                matches = []
                for _version, rel, change in all_changes:
                    if (
                        change.get("symbol") == symbol
                        and change.get("action") == action
                    ):
                        matches.append((rel, change))
                if len(matches) != 1:
                    placement_ok = False
                    placement_detail = (
                        "change %s/%s matched %d times"
                        % (symbol, action, len(matches))
                    )
                    break
                rel, change = matches[0]
                if change.get("release") != rel.get("version"):
                    placement_ok = False
                    placement_detail = (
                        "release field mismatch for %s/%s" % (symbol, action)
                    )
                    break
                for key, value in policy_change.items():
                    if change.get(key) != value:
                        placement_ok = False
                        placement_detail = (
                            "field %s mismatch for %s/%s"
                            % (key, symbol, action)
                        )
                        break
                if not placement_ok:
                    break
            add_check(
                "roadmap_all_changes_placed_once_with_original_fields",
                placement_ok,
                placement_detail,
            )
        except Exception as exc:
            add_check(
                "roadmap_all_changes_placed_once_with_original_fields",
                False,
                repr(exc),
            )

        try:
            sorted_ok = True
            release_field_ok = True
            for rel in roadmap.get("releases", []):
                changes = rel.get("changes", [])
                keys = [
                    (str(c.get("symbol", "")), str(c.get("action", "")))
                    for c in changes
                ]
                if keys != sorted(keys):
                    sorted_ok = False
                for change in changes:
                    if change.get("release") != rel.get("version"):
                        release_field_ok = False
            add_check("roadmap_changes_sorted_by_symbol_action", sorted_ok)
            add_check("roadmap_changes_have_release_field", release_field_ok)
        except Exception as exc:
            add_check("roadmap_changes_sorted_by_symbol_action", False, repr(exc))
            add_check("roadmap_changes_have_release_field", False, repr(exc))

        try:
            breaking_actions = {"remove", "signature_break"}
            destructive_only_major = True
            breaking_count_consistent = True
            capacity_ok = True
            major_breaking_ok = True
            for rel in roadmap.get("releases", []):
                changes = rel.get("changes", [])
                computed_breaking = sum(
                    1
                    for c in changes
                    if c.get("action") in breaking_actions
                )
                if rel.get("breaking_count") != computed_breaking:
                    breaking_count_consistent = False
                if len(changes) > policy["max_changes_per_release"]:
                    capacity_ok = False
                if any(
                    c.get("action") in breaking_actions for c in changes
                ) and rel.get("compat") != "major":
                    destructive_only_major = False
                if (
                    rel.get("compat") == "major"
                    and computed_breaking > policy["max_breaking_per_major"]
                ):
                    major_breaking_ok = False
            add_check(
                "roadmap_destructive_actions_only_on_major",
                destructive_only_major,
            )
            add_check(
                "roadmap_breaking_count_matches_changes",
                breaking_count_consistent,
            )
            add_check(
                "roadmap_max_changes_per_release",
                capacity_ok,
            )
            add_check(
                "roadmap_max_breaking_per_major",
                major_breaking_ok,
            )
        except Exception as exc:
            add_check("roadmap_destructive_actions_only_on_major", False, repr(exc))
            add_check("roadmap_breaking_count_matches_changes", False, repr(exc))
            add_check("roadmap_max_changes_per_release", False, repr(exc))
            add_check("roadmap_max_breaking_per_major", False, repr(exc))

        try:
            rel_idx = release_index_map(roadmap)
            old_remove = change_versions(roadmap, "Client.oldConnect", "remove")
            legacy_remove = change_versions(roadmap, "LegacyClient", "remove")
            legacy_deprecate = change_versions(roadmap, "LegacyClient", "deprecate")
            connect_break = change_versions(roadmap, "Client.connect", "signature_break")
            connect_deprecate = change_versions(roadmap, "Client.connect", "deprecate")

            add_check(
                "roadmap_oldConnect_removed_at_2_0",
                old_remove == ["2.0"],
                "got=%r" % (old_remove,),
            )
            add_check(
                "roadmap_legacy_removed_only_at_3_0",
                legacy_remove == ["3.0"],
                "got=%r" % (legacy_remove,),
            )
            add_check(
                "roadmap_connect_signature_break_only_at_3_0",
                connect_break == ["3.0"],
                "got=%r" % (connect_break,),
            )

            legacy_gap_ok = False
            if len(legacy_deprecate) == 1 and len(legacy_remove) == 1:
                dep_v = legacy_deprecate[0]
                rem_v = legacy_remove[0]
                if dep_v in rel_idx and rem_v in rel_idx:
                    legacy_gap_ok = (
                        rel_idx[dep_v] < rel_idx[rem_v]
                        and rel_idx[rem_v] - rel_idx[dep_v]
                        >= policy["min_deprecation_gap"]
                    )
            add_check(
                "roadmap_legacy_deprecation_gap",
                legacy_gap_ok,
                "deprecate=%r remove=%r" % (legacy_deprecate, legacy_remove),
            )

            connect_gap_ok = False
            if len(connect_deprecate) == 1 and len(connect_break) == 1:
                dep_v = connect_deprecate[0]
                brk_v = connect_break[0]
                if dep_v in rel_idx and brk_v in rel_idx:
                    connect_gap_ok = (
                        rel_idx[dep_v] < rel_idx[brk_v]
                        and rel_idx[brk_v] - rel_idx[dep_v]
                        >= policy["min_deprecation_gap"]
                    )
            add_check(
                "roadmap_connect_deprecation_gap",
                connect_gap_ok,
                "deprecate=%r sig_break=%r"
                % (connect_deprecate, connect_break),
            )
        except Exception as exc:
            add_check("roadmap_oldConnect_removed_at_2_0", False, repr(exc))
            add_check("roadmap_legacy_removed_only_at_3_0", False, repr(exc))
            add_check("roadmap_connect_signature_break_only_at_3_0", False, repr(exc))
            add_check("roadmap_legacy_deprecation_gap", False, repr(exc))
            add_check("roadmap_connect_deprecation_gap", False, repr(exc))

        try:
            expected_eol = {
                "LegacyClient": "3.0",
                "Client.oldConnect": "2.0",
            }
            add_check(
                "roadmap_eol_mapping",
                roadmap.get("eol") == expected_eol,
                "eol=%r" % (roadmap.get("eol"),),
            )
        except Exception as exc:
            add_check("roadmap_eol_mapping", False, repr(exc))

        try:
            summary = roadmap.get("summary")
            summary_ok = isinstance(summary, dict)
            total_changes_ok = (
                summary_ok and summary.get("total_changes") == 6
            )
            total_breaking_ok = (
                summary_ok and summary.get("total_breaking") == 3
            )
            final_list = summary.get("final_active_symbols") if summary_ok else None
            final_sorted = isinstance(final_list, list) and final_list == sorted(final_list)
            final_exact = final_list == ["NewClient"]
            add_check("roadmap_summary_total_changes", total_changes_ok, "summary=%r" % (summary,))
            add_check("roadmap_summary_total_breaking", total_breaking_ok, "summary=%r" % (summary,))
            add_check("roadmap_summary_final_active_symbols_sorted", final_sorted, "value=%r" % (final_list,))
            add_check("roadmap_summary_final_active_symbols_value", final_exact, "value=%r" % (final_list,))
        except Exception as exc:
            add_check("roadmap_summary_total_changes", False, repr(exc))
            add_check("roadmap_summary_total_breaking", False, repr(exc))
            add_check("roadmap_summary_final_active_symbols_sorted", False, repr(exc))
            add_check("roadmap_summary_final_active_symbols_value", False, repr(exc))

        roadmap_path_2 = os.path.join(temp_dir, "roadmap_repeat.json")
        plan_result_2 = run_cli(
            workspace,
            [
                "plan",
                "--surface",
                surface_path,
                "--policy",
                policy_path,
                "--out",
                roadmap_path_2,
            ],
        )
        repeat_ok = False
        detail = "rc=%s stderr=%r" % (plan_result_2["rc"], plan_result_2["stderr"])
        if (
            plan_result_2["rc"] == 0
            and os.path.isfile(roadmap_path_2)
            and roadmap_bytes is not None
        ):
            try:
                repeat_ok = read_bytes(roadmap_path_2) == roadmap_bytes
            except Exception as exc:
                detail = repr(exc)
        add_check("plan_repeat_bytes_identical", repeat_ok, detail)

        valid_validate = run_cli(
            workspace,
            [
                "validate",
                "--roadmap",
                roadmap_path,
                "--surface",
                surface_path,
                "--policy",
                policy_path,
            ],
        )
        add_check(
            "validate_valid_prints_VALID_and_exit_zero",
            valid_validate["rc"] == 0
            and "VALID" in valid_validate["stdout"]
            and "INVALID_ROADMAP:" not in valid_validate["stderr"],
            "rc=%s stdout=%r stderr=%r"
            % (
                valid_validate["rc"],
                valid_validate["stdout"],
                valid_validate["stderr"],
            ),
        )

        moved_gap, moved_ok = move_change(
            roadmap, "Client.connect", "signature_break", "2.0"
        )
        if moved_ok:
            validate_invalid(
                "validate_rejects_deprecation_gap",
                workspace,
                temp_dir,
                moved_gap,
                surface,
                policy,
            )
        else:
            add_check(
                "validate_rejects_deprecation_gap",
                False,
                "could not move signature_break to 2.0",
            )

        coverage_rm = copy.deepcopy(roadmap)
        coverage_rm["releases"] = [
            rel
            for rel in coverage_rm.get("releases", [])
            if rel.get("version") != "3.0"
        ]
        validate_invalid(
            "validate_rejects_missing_release_coverage",
            workspace,
            temp_dir,
            coverage_rm,
            surface,
            policy,
        )

        minor_breaking_rm, minor_move_ok = move_change(
            roadmap, "Client.oldConnect", "remove", "2.1"
        )
        if minor_move_ok:
            try:
                if isinstance(minor_breaking_rm.get("eol"), dict):
                    minor_breaking_rm["eol"]["Client.oldConnect"] = "2.1"
            except Exception:
                pass
            validate_invalid(
                "validate_rejects_breaking_on_minor",
                workspace,
                temp_dir,
                minor_breaking_rm,
                surface,
                policy,
            )
        else:
            add_check(
                "validate_rejects_breaking_on_minor",
                False,
                "could not move oldConnect remove to 2.1",
            )

        capacity_policy = copy.deepcopy(policy)
        capacity_policy["max_changes_per_release"] = 1
        validate_invalid(
            "validate_rejects_change_capacity_violation",
            workspace,
            temp_dir,
            roadmap,
            surface,
            capacity_policy,
        )

        breaking_policy = copy.deepcopy(policy)
        breaking_policy["max_breaking_per_major"] = 1
        validate_invalid(
            "validate_rejects_major_breaking_capacity_violation",
            workspace,
            temp_dir,
            roadmap,
            surface,
            breaking_policy,
        )

        bad_replacement_rm = copy.deepcopy(roadmap)
        replacement_changed = False
        for _version, _rel, change in all_roadmap_changes(bad_replacement_rm):
            if (
                change.get("symbol") == "LegacyClient"
                and change.get("action") == "deprecate"
            ):
                change["replacement"] = "GhostReplacement"
                replacement_changed = True
                break
        if replacement_changed:
            validate_invalid(
                "validate_rejects_invalid_replacement",
                workspace,
                temp_dir,
                bad_replacement_rm,
                surface,
                policy,
            )
        else:
            add_check(
                "validate_rejects_invalid_replacement",
                False,
                "LegacyClient deprecate not found",
            )

        bad_eol_rm = copy.deepcopy(roadmap)
        if isinstance(bad_eol_rm.get("eol"), dict):
            bad_eol_rm["eol"]["LegacyClient"] = "2.0"
        validate_invalid(
            "validate_rejects_wrong_eol_mapping",
            workspace,
            temp_dir,
            bad_eol_rm,
            surface,
            policy,
        )

        # Migration positive flow.
        usage = {
            "usages": [
                {"site": "app/a.py", "symbol": "Client.oldConnect"},
                {"site": "app/b.py", "symbol": "LegacyClient"},
                {"site": "app/c.py", "symbol": "Client.connect"},
            ]
        }
        usage_path = os.path.join(temp_dir, "usage.json")
        write_json(usage_path, usage)
        state_path = os.path.join(temp_dir, "migration_state.json")

        migration_outputs = []
        migration_ok = True
        migration_failure_detail = ""
        for idx in range(4):
            out_path = os.path.join(temp_dir, "migration_%d.json" % idx)
            result = run_cli(
                workspace,
                [
                    "migrate",
                    "--roadmap",
                    roadmap_path,
                    "--usage",
                    usage_path,
                    "--target",
                    "3.0",
                    "--state",
                    state_path,
                    "--out",
                    out_path,
                ],
            )
            if result["rc"] != 0 or not os.path.isfile(out_path):
                migration_ok = False
                migration_failure_detail = (
                    "iteration %d rc=%s stderr=%r"
                    % (idx, result["rc"], result["stderr"])
                )
                break
            try:
                migration_outputs.append(read_json(out_path))
            except Exception as exc:
                migration_ok = False
                migration_failure_detail = "parse iteration %d: %r" % (idx, exc)
                break

        add_check(
            "migrate_four_successful_milestone_calls",
            migration_ok and len(migration_outputs) == 4,
            migration_failure_detail,
        )

        if len(migration_outputs) == 4:
            milestones = [m.get("milestone") for m in migration_outputs]
            add_check(
                "migrate_milestone_order",
                milestones == ["1.9", "2.0", "2.1", "3.0"],
                "milestones=%r" % (milestones,),
            )

            required_keys_ok = True
            for output in migration_outputs:
                for key in (
                    "milestone",
                    "new_steps",
                    "all_steps",
                    "unresolved",
                    "status",
                ):
                    if key not in output:
                        required_keys_ok = False
            add_check("migrate_output_required_fields", required_keys_ok)

            statuses = [m.get("status") for m in migration_outputs]
            add_check(
                "migrate_intermediate_and_complete_status",
                statuses[:3] == ["RUNNING", "RUNNING", "RUNNING"]
                and statuses[3] == "COMPLETE",
                "statuses=%r" % (statuses,),
            )

            sorted_all = all(
                steps_sorted(m.get("all_steps")) for m in migration_outputs
            )
            add_check("migrate_all_steps_sorted_by_site_from", sorted_all)

            cumulative_non_decreasing = True
            previous_len = 0
            for m in migration_outputs:
                steps = m.get("all_steps")
                if not isinstance(steps, list) or len(steps) < previous_len:
                    cumulative_non_decreasing = False
                    break
                previous_len = len(steps)
            add_check(
                "migrate_all_steps_cumulative",
                cumulative_non_decreasing,
            )

            by_milestone = {
                m.get("milestone"): m for m in migration_outputs
            }

            old_m = by_milestone.get("2.0", {})
            old_steps = find_step(
                old_m.get("new_steps"),
                "app/a.py",
                "Client.oldConnect",
                "rename",
            )
            old_step_ok = False
            if len(old_steps) == 1:
                step = old_steps[0]
                old_step_ok = (
                    step.get("to") == "Client.connect"
                    and step.get("at_release") == "2.0"
                    and isinstance(step.get("chain"), list)
                    and len(step.get("chain")) >= 1
                )
            add_check(
                "migrate_oldConnect_rename_at_2_0",
                old_step_ok,
                "steps=%r" % (old_steps,),
            )

            final_m = by_milestone.get("3.0", {})
            final_new_steps = final_m.get("new_steps")
            legacy_steps = find_step(
                final_new_steps,
                "app/b.py",
                "LegacyClient",
                "rename",
            )
            legacy_step_ok = False
            if len(legacy_steps) == 1:
                step = legacy_steps[0]
                legacy_step_ok = (
                    step.get("to") == "NewClient"
                    and step.get("at_release") == "3.0"
                    and isinstance(step.get("chain"), list)
                    and len(step.get("chain")) >= 1
                )
            add_check(
                "migrate_legacy_rename_to_NewClient_at_3_0",
                legacy_step_ok,
                "steps=%r" % (legacy_steps,),
            )

            sig_steps = find_step(
                final_new_steps,
                "app/c.py",
                "Client.connect",
                "signature_break_update",
            )
            sig_step_ok = False
            if len(sig_steps) == 1:
                step = sig_steps[0]
                sig_step_ok = (
                    step.get("manual_review") is True
                    and step.get("new_signature")
                    == "connect(timeout: int, retries: int = 3)"
                    and step.get("at_release") == "3.0"
                    and step.get("to") == "Client.connect"
                    and isinstance(step.get("chain"), list)
                )
            add_check(
                "migrate_connect_signature_break_step_at_3_0",
                sig_step_ok,
                "steps=%r" % (sig_steps,),
            )

            final_all_steps = final_m.get("all_steps")
            add_check(
                "migrate_final_all_steps_contains_exactly_three_steps",
                isinstance(final_all_steps, list) and len(final_all_steps) == 3,
                "all_steps=%r" % (final_all_steps,),
            )
            add_check(
                "migrate_final_all_steps_sorted",
                steps_sorted(final_all_steps),
            )
            add_check(
                "migrate_final_status_complete",
                final_m.get("status") == "COMPLETE",
                "status=%r" % (final_m.get("status"),),
            )

            unresolved_shape_ok = True
            for output in migration_outputs:
                unresolved = output.get("unresolved")
                if not isinstance(unresolved, list):
                    unresolved_shape_ok = False
                    break
                for item in unresolved:
                    if not isinstance(item, dict):
                        unresolved_shape_ok = False
                        break
                    if not all(
                        isinstance(item.get(k), str)
                        for k in ("site", "from", "reason")
                    ):
                        unresolved_shape_ok = False
                        break
                if not unresolved_shape_ok:
                    break
            add_check(
                "migrate_unresolved_entries_have_required_fields",
                unresolved_shape_ok,
            )

            state_exists = os.path.isfile(state_path)
            add_check("migrate_state_file_created", state_exists)
            if state_exists:
                state_before_repeat = read_bytes(state_path)
                repeat_out = os.path.join(temp_dir, "migration_repeat.json")
                repeat_res = run_cli(
                    workspace,
                    [
                        "migrate",
                        "--roadmap",
                        roadmap_path,
                        "--usage",
                        usage_path,
                        "--target",
                        "3.0",
                        "--state",
                        state_path,
                        "--out",
                        repeat_out,
                    ],
                )
                state_after_repeat = read_bytes(state_path)
                repeat_output_obj = None
                try:
                    repeat_output_obj = read_json(repeat_out)
                except Exception:
                    pass
                repeat_ok = (
                    repeat_res["rc"] == 0
                    and state_before_repeat == state_after_repeat
                    and isinstance(repeat_output_obj, dict)
                    and repeat_output_obj.get("status") == "COMPLETE"
                    and repeat_output_obj.get("all_steps") == final_all_steps
                )
                add_check(
                    "migrate_repeat_completed_milestone_idempotent",
                    repeat_ok,
                    "rc=%s state_same=%s output=%r stderr=%r"
                    % (
                        repeat_res["rc"],
                        state_before_repeat == state_after_repeat,
                        repeat_output_obj,
                        repeat_res["stderr"],
                    ),
                )

                # Build a non-contiguous processed set to exercise skipped milestone rejection.
                try:
                    state_obj = json.loads(
                        state_before_repeat.decode("utf-8")
                    )
                    skip_state_obj = copy.deepcopy(state_obj)
                    parent, key = locate_processed_list(skip_state_obj)
                    if parent is not None:
                        lst = parent[key]
                        filtered = [
                            item
                            for item in lst
                            if item_version(item)
                            not in ("2.0", "2.1")
                        ]
                        if len(filtered) == len(lst):
                            filtered = lst[:-2] if len(lst) >= 2 else lst
                        parent[key] = filtered
                        skip_state_path = os.path.join(
                            temp_dir, "state_with_skipped_milestone.json"
                        )
                        write_json(skip_state_path, skip_state_obj)
                        before_skip = read_bytes(skip_state_path)
                        skip_out = os.path.join(temp_dir, "skip_attempt.json")
                        skip_res = run_cli(
                            workspace,
                            [
                                "migrate",
                                "--roadmap",
                                roadmap_path,
                                "--usage",
                                usage_path,
                                "--target",
                                "3.0",
                                "--state",
                                skip_state_path,
                                "--out",
                                skip_out,
                            ],
                        )
                        after_skip = read_bytes(skip_state_path)
                        add_check(
                            "migrate_skipped_milestone_rejected_state_unchanged",
                            skip_res["rc"] != 0 and before_skip == after_skip,
                            "rc=%s state_same=%s stderr=%r"
                            % (
                                skip_res["rc"],
                                before_skip == after_skip,
                                skip_res["stderr"],
                            ),
                        )
                    else:
                        add_check(
                            "migrate_skipped_milestone_rejected_state_unchanged",
                            False,
                            "could not locate processed milestone list in state JSON",
                        )
                except Exception as exc:
                    add_check(
                        "migrate_skipped_milestone_rejected_state_unchanged",
                        False,
                        repr(exc),
                    )

        # Unknown usage symbol migration failure and no out file.
        unknown_usage = {
            "usages": [
                {"site": "app/unknown.py", "symbol": "DoesNotExist"}
            ]
        }
        unknown_usage_path = os.path.join(temp_dir, "usage_unknown.json")
        unknown_state = os.path.join(temp_dir, "unknown_state.json")
        unknown_out = os.path.join(temp_dir, "unknown_migration.json")
        write_json(unknown_usage_path, unknown_usage)
        unknown_mig = run_cli(
            workspace,
            [
                "migrate",
                "--roadmap",
                roadmap_path,
                "--usage",
                unknown_usage_path,
                "--target",
                "3.0",
                "--state",
                unknown_state,
                "--out",
                unknown_out,
            ],
        )
        add_check(
            "migrate_unknown_usage_symbol_error_and_no_out",
            unknown_mig["rc"] != 0
            and "UNKNOWN_SYMBOL:" in (unknown_mig["stdout"] + "\n" + unknown_mig["stderr"])
            and not os.path.exists(unknown_out),
            "rc=%s stderr=%r out_exists=%s"
            % (
                unknown_mig["rc"],
                unknown_mig["stderr"],
                os.path.exists(unknown_out),
            ),
        )

        invalid_target_state = os.path.join(temp_dir, "invalid_target_state.json")
        invalid_target_out = os.path.join(temp_dir, "invalid_target_migration.json")
        invalid_target = run_cli(
            workspace,
            [
                "migrate",
                "--roadmap",
                roadmap_path,
                "--usage",
                usage_path,
                "--target",
                "9.9",
                "--state",
                invalid_target_state,
                "--out",
                invalid_target_out,
            ],
        )
        add_check(
            "migrate_unknown_target_rejected_and_no_out",
            invalid_target["rc"] != 0
            and "INVALID_INPUT:" in (invalid_target["stdout"] + "\n" + invalid_target["stderr"])
            and not os.path.exists(invalid_target_out),
            "rc=%s stderr=%r out_exists=%s"
            % (
                invalid_target["rc"],
                invalid_target["stderr"],
                os.path.exists(invalid_target_out),
            ),
        )

    # Plan error cases.
    missing_dep_policy = copy.deepcopy(policy)
    missing_dep_policy["changes"] = [
        c
        for c in missing_dep_policy["changes"]
        if not (
            c.get("symbol") == "LegacyClient"
            and c.get("action") == "deprecate"
        )
    ]
    run_plan_error(
        "plan_missing_deprecation_error",
        workspace,
        temp_dir,
        surface,
        missing_dep_policy,
        "MISSING_DEPRECATION:",
    )

    sentinel_path = os.path.join(temp_dir, "sentinel_out.json")
    with open(sentinel_path, "wb") as f:
        f.write(b"ORIGINAL_SENTINEL")
    sentinel_surface = os.path.join(temp_dir, "sentinel_surface.json")
    sentinel_policy = os.path.join(temp_dir, "sentinel_policy.json")
    write_json(sentinel_surface, surface)
    write_json(sentinel_policy, missing_dep_policy)
    sentinel_result = run_cli(
        workspace,
        [
            "plan",
            "--surface",
            sentinel_surface,
            "--policy",
            sentinel_policy,
            "--out",
            sentinel_path,
        ],
    )
    add_check(
        "plan_failure_does_not_rewrite_existing_out",
        sentinel_result["rc"] == 2
        and "MISSING_DEPRECATION:" in (sentinel_result["stdout"] + "\n" + sentinel_result["stderr"])
        and os.path.exists(sentinel_path)
        and read_bytes(sentinel_path) == b"ORIGINAL_SENTINEL",
        "rc=%s stderr=%r"
        % (sentinel_result["rc"], sentinel_result["stderr"]),
    )

    bad_replacement_policy = copy.deepcopy(policy)
    for change in bad_replacement_policy["changes"]:
        if (
            change.get("symbol") == "LegacyClient"
            and change.get("action") == "deprecate"
        ):
            change["replacement"] = "GhostReplacement"
            break
    run_plan_error(
        "plan_unknown_replacement_error",
        workspace,
        temp_dir,
        surface,
        bad_replacement_policy,
        "UNKNOWN_REPLACEMENT:",
    )

    gap_policy = copy.deepcopy(policy)
    gap_policy["min_deprecation_gap"] = 10
    run_plan_error(
        "plan_infeasible_deprecation_gap_error",
        workspace,
        temp_dir,
        surface,
        gap_policy,
        "INFEASIBLE_ROADMAP:",
    )

    capacity_policy_for_plan = copy.deepcopy(policy)
    capacity_policy_for_plan["max_changes_per_release"] = 1
    run_plan_error(
        "plan_infeasible_capacity_error",
        workspace,
        temp_dir,
        surface,
        capacity_policy_for_plan,
        "INFEASIBLE_ROADMAP:",
    )

    unknown_symbol_policy = copy.deepcopy(policy)
    unknown_symbol_policy["changes"] = [
        {"symbol": "NoSuchSymbol", "action": "deprecate"}
    ]
    run_plan_error(
        "plan_unknown_symbol_error",
        workspace,
        temp_dir,
        surface,
        unknown_symbol_policy,
        "UNKNOWN_SYMBOL:",
    )

    cycle_surface = {
        "version": "1.8",
        "symbols": [
            {
                "name": "A",
                "kind": "function",
                "since": "1.0",
                "status": "active",
            },
            {
                "name": "B",
                "kind": "function",
                "since": "1.0",
                "status": "active",
            },
        ],
    }
    cycle_policy = {
        "releases": ["1.9"],
        "min_deprecation_gap": 1,
        "max_changes_per_release": 2,
        "max_breaking_per_major": 1,
        "changes": [
            {"symbol": "A", "action": "deprecate", "replacement": "B"},
            {"symbol": "B", "action": "deprecate", "replacement": "A"},
        ],
    }
    run_plan_error(
        "plan_replacement_cycle_error",
        workspace,
        temp_dir,
        cycle_surface,
        cycle_policy,
        "REPLACEMENT_CYCLE:",
    )

    mismatch_surface = {
        "version": "1.8",
        "symbols": [
            {
                "name": "OldThing",
                "kind": "class",
                "since": "1.0",
                "status": "active",
            },
            {
                "name": "NewThing",
                "kind": "function",
                "since": "1.0",
                "status": "active",
            },
        ],
    }
    mismatch_policy = {
        "releases": ["1.9"],
        "min_deprecation_gap": 1,
        "max_changes_per_release": 1,
        "max_breaking_per_major": 1,
        "changes": [
            {
                "symbol": "OldThing",
                "action": "deprecate",
                "replacement": "NewThing",
            }
        ],
    }
    run_plan_error(
        "plan_replacement_type_mismatch_error",
        workspace,
        temp_dir,
        mismatch_surface,
        mismatch_policy,
        "UNKNOWN_REPLACEMENT:",
    )

    invalid_version_surface = copy.deepcopy(surface)
    invalid_version_surface["version"] = "1"
    run_plan_error(
        "plan_invalid_version_input_error",
        workspace,
        temp_dir,
        invalid_version_surface,
        policy,
        "INVALID_INPUT:",
    )

    # Additional migration test: multi-hop replacement chain and NO_REPLACEMENT.
    chain_surface = {
        "version": "1.8",
        "symbols": [
            {
                "name": "A",
                "kind": "method",
                "since": "1.0",
                "status": "deprecated",
                "replacement": "B",
            },
            {
                "name": "B",
                "kind": "method",
                "since": "1.0",
                "status": "deprecated",
                "replacement": "C",
            },
            {
                "name": "C",
                "kind": "method",
                "since": "1.0",
                "status": "active",
            },
            {
                "name": "D",
                "kind": "method",
                "since": "1.0",
                "status": "deprecated",
            },
        ],
    }
    chain_policy = {
        "releases": ["2.0"],
        "min_deprecation_gap": 1,
        "max_changes_per_release": 3,
        "max_breaking_per_major": 3,
        "changes": [
            {"symbol": "A", "action": "remove"},
            {"symbol": "B", "action": "remove"},
            {"symbol": "D", "action": "remove"},
        ],
    }
    chain_surface_path = os.path.join(temp_dir, "chain_surface.json")
    chain_policy_path = os.path.join(temp_dir, "chain_policy.json")
    chain_roadmap_path = os.path.join(temp_dir, "chain_roadmap.json")
    write_json(chain_surface_path, chain_surface)
    write_json(chain_policy_path, chain_policy)
    chain_plan = run_cli(
        workspace,
        [
            "plan",
            "--surface",
            chain_surface_path,
            "--policy",
            chain_policy_path,
            "--out",
            chain_roadmap_path,
        ],
    )
    chain_plan_ok = chain_plan["rc"] == 0 and os.path.isfile(chain_roadmap_path)
    add_check(
        "plan_multi_hop_replacement_chain_success",
        chain_plan_ok,
        "rc=%s stderr=%r" % (chain_plan["rc"], chain_plan["stderr"]),
    )

    if chain_plan_ok:
        chain_usage = {
            "usages": [
                {"site": "chain/a.py", "symbol": "A"},
                {"site": "chain/d.py", "symbol": "D"},
            ]
        }
        chain_usage_path = os.path.join(temp_dir, "chain_usage.json")
        chain_state_path = os.path.join(temp_dir, "chain_state.json")
        chain_out_path = os.path.join(temp_dir, "chain_migration.json")
        write_json(chain_usage_path, chain_usage)
        chain_mig = run_cli(
            workspace,
            [
                "migrate",
                "--roadmap",
                chain_roadmap_path,
                "--usage",
                chain_usage_path,
                "--target",
                "2.0",
                "--state",
                chain_state_path,
                "--out",
                chain_out_path,
            ],
        )
        chain_mig_obj = None
        if chain_mig["rc"] == 0 and os.path.isfile(chain_out_path):
            try:
                chain_mig_obj = read_json(chain_out_path)
            except Exception:
                pass

        chain_step_ok = False
        unresolved_ok = False
        if isinstance(chain_mig_obj, dict):
            steps = find_step(
                chain_mig_obj.get("new_steps"),
                "chain/a.py",
                "A",
                "rename",
            )
            if len(steps) == 1:
                chain_step_ok = (
                    steps[0].get("to") == "C"
                    and isinstance(steps[0].get("chain"), list)
                    and len(steps[0].get("chain")) >= 2
                )

            unresolved = chain_mig_obj.get("unresolved")
            if isinstance(unresolved, list):
                for item in unresolved:
                    if (
                        isinstance(item, dict)
                        and item.get("site") == "chain/d.py"
                        and item.get("from") == "D"
                        and item.get("reason") == "NO_REPLACEMENT"
                    ):
                        unresolved_ok = True
                        break

        add_check(
            "migrate_resolves_replacement_chain_to_final_nonremoved_symbol",
            chain_mig["rc"] == 0 and chain_step_ok,
            "rc=%s output=%r stderr=%r"
            % (chain_mig["rc"], chain_mig_obj, chain_mig["stderr"]),
        )
        add_check(
            "migrate_removal_without_replacement_reports_unresolved",
            chain_mig["rc"] == 0 and unresolved_ok,
            "output=%r stderr=%r"
            % (chain_mig_obj, chain_mig["stderr"]),
        )


def main():
    if len(sys.argv) != 2:
        add_check(
            "command_line_usage",
            False,
            "usage: python3 check.py <workspace_dir>",
        )
    else:
        workspace = os.path.abspath(sys.argv[1])
        if not os.path.isdir(workspace):
            add_check(
                "workspace_directory_exists",
                False,
                "not a directory: " + workspace,
            )
        else:
            add_check("workspace_directory_exists", True)
            try:
                with tempfile.TemporaryDirectory(prefix="lifecycle_check_") as temp_dir:
                    execute_suite(workspace, temp_dir)
            except Exception as exc:
                add_check("unexpected_internal_test_error", False, repr(exc))

    passed = len(FAILURES) == 0 and all(c["pass"] for c in CHECKS)
    payload = {
        "pass": passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(payload, ensure_ascii=False))
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
