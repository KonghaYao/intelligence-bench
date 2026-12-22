import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from collections import defaultdict


checks = []
failures = []


def add_check(name, condition, detail=""):
    ok = bool(condition)
    checks.append({"name": name, "pass": ok})
    if not ok:
        failures.append(f"{name}: {detail}" if detail else name)
    return ok


def run_cli(workspace, args, timeout=30):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(workspace)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-B", "-m", "otatrain"] + [str(a) for a in args],
        cwd=str(workspace),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")


def read_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def combined_output(res):
    return (res.stdout or "") + "\n" + (res.stderr or "")


def get_schedule_device_info(schedule, device_id):
    devices = schedule.get("devices")
    if isinstance(devices, list):
        for item in devices:
            if isinstance(item, dict) and item.get("id") == device_id:
                return item
    elif isinstance(devices, dict):
        item = devices.get(device_id)
        if isinstance(item, dict):
            return item
        if isinstance(item, str):
            return {"id": device_id, "final_version": item, "path": []}
    return None


def iter_schedule_batches(schedule):
    windows = schedule.get("windows")
    if not isinstance(windows, list):
        return
    for wobj in windows:
        if not isinstance(wobj, dict):
            continue
        wname = wobj.get("window")
        batches = wobj.get("batches")
        if isinstance(batches, list):
            for batch in batches:
                if isinstance(batch, dict):
                    yield wname, batch


def get_applied_batches(journal):
    if not isinstance(journal, dict):
        return None
    raw = journal.get("applied_batches")
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        result = []
        for key, val in raw.items():
            if isinstance(val, dict):
                entry = dict(val)
                if "id" not in entry and "batch_id" not in entry:
                    entry["id"] = key
                result.append(entry)
            else:
                result.append({"id": key, "value": val})
        return result
    return None


def applied_batch_id(entry):
    if not isinstance(entry, dict):
        return None
    return entry.get("id", entry.get("batch_id"))


def find_current_device_version(journal, device_id):
    if not isinstance(journal, dict):
        return None

    def extract_from_value(val):
        if isinstance(val, str):
            return val
        if isinstance(val, dict):
            for k in ("version", "current_version", "current", "value"):
                if isinstance(val.get(k), str):
                    return val[k]
        return None

    preferred_keys = (
        "device_versions",
        "current_versions",
        "versions",
        "devices",
        "fleet",
    )
    for key in preferred_keys:
        if key in journal:
            container = journal[key]
            if isinstance(container, dict):
                if device_id in container:
                    val = extract_from_value(container[device_id])
                    if val is not None:
                        return val
                for item in container.values():
                    if isinstance(item, dict):
                        if item.get("id") == device_id or item.get("device_id") == device_id:
                            val = extract_from_value(item)
                            if val is not None:
                                return val
            elif isinstance(container, list):
                for item in container:
                    if isinstance(item, dict):
                        if item.get("id") == device_id or item.get("device_id") == device_id:
                            val = extract_from_value(item)
                            if val is not None:
                                return val

    skip_keys = {
        "history",
        "applied_batches",
        "schedule",
        "batches",
        "events",
    }

    def walk(node):
        if isinstance(node, dict):
            if device_id in node:
                val = extract_from_value(node[device_id])
                if val is not None:
                    return val
            ident = node.get("id", node.get("device_id"))
            if ident == device_id:
                val = extract_from_value(node)
                if val is not None:
                    return val
            for k, v in node.items():
                if k in skip_keys:
                    continue
                got = walk(v)
                if got is not None:
                    return got
        elif isinstance(node, list):
            for item in node:
                got = walk(item)
                if got is not None:
                    return got
        return None

    return walk(journal)


def contains_string_value(obj, target):
    if isinstance(obj, str):
        return obj == target
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == target or contains_string_value(v, target):
                return True
    elif isinstance(obj, list):
        for item in obj:
            if contains_string_value(item, target):
                return True
    return False


def main():
    if len(sys.argv) != 2:
        add_check("command_line_usage", False, "usage: python3 check.py <workspace_dir>")
        print(json.dumps({"pass": False, "checks": checks, "failures": failures}, ensure_ascii=False))
        return 1

    workspace = Path(sys.argv[1]).resolve()

    if not workspace.is_dir():
        add_check("workspace_exists", False, f"not a directory: {workspace}")
        print(json.dumps({"pass": False, "checks": checks, "failures": failures}, ensure_ascii=False))
        return 1

    # Deliverable structure: package, __main__.py, README and example material.
    try:
        pkg_dir = workspace / "otatrain"
        has_pkg = (pkg_dir / "__init__.py").is_file() or (workspace / "otatrain.py").is_file()
        has_main = (pkg_dir / "__main__.py").is_file()
        readme_candidates = [
            p for p in workspace.iterdir()
            if p.is_file() and p.name.lower().startswith("readme")
        ] if workspace.exists() else []
        readme_text = ""
        if readme_candidates:
            try:
                readme_text = readme_candidates[0].read_text(encoding="utf-8", errors="ignore")
            except Exception:
                readme_text = ""
        has_readme = bool(readme_candidates) and bool(readme_text.strip())
        example_ok = False
        for root, dirs, files in os.walk(str(workspace)):
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
            low_root = root.lower()
            for fn in files:
                low = fn.lower()
                full = os.path.join(root, fn)
                if "example" in low_root or "sample" in low_root or "example" in low or "sample" in low:
                    example_ok = True
                    break
                if low.endswith(".json") and full != str(workspace / "check.py"):
                    example_ok = True
                    break
            if example_ok:
                break
        if not example_ok and readme_text:
            low_readme = readme_text.lower()
            if "python -m otatrain" in low_readme or "示例" in readme_text or "example" in low_readme:
                example_ok = True
        add_check(
            "deliverables_package_main_readme_example",
            has_pkg and has_main and has_readme and example_ok,
            f"has_pkg={has_pkg}, has_main={has_main}, has_readme={has_readme}, example_ok={example_ok}",
        )
    except Exception as e:
        add_check("deliverables_package_main_readme_example", False, f"exception: {e}")

    try:
        with tempfile.TemporaryDirectory(prefix="otatrain_check_") as tmp:
            root = Path(tmp)

            firmware_main = {
                "releases": [
                    {"version": "1.0", "upgrade_to": ["1.1"], "rollback_to": []},
                    {"version": "1.1", "upgrade_to": ["2.0"], "rollback_to": ["1.0"]},
                    {"version": "2.0", "upgrade_to": ["3.0"], "rollback_to": ["1.1"]},
                    {"version": "3.0", "upgrade_to": [], "rollback_to": ["2.0"]},
                ]
            }
            fleet_main = {
                "devices": [
                    {
                        "id": "d1",
                        "region": "cn",
                        "version": "1.0",
                        "target_version": "3.0",
                        "deadline_window": "2026Q3",
                        "critical": True,
                    },
                    {
                        "id": "d2",
                        "region": "cn",
                        "version": "1.0",
                        "target_version": "3.0",
                        "deadline_window": "2026Q4",
                        "critical": False,
                    },
                    {
                        "id": "d3",
                        "region": "eu",
                        "version": "2.0",
                        "target_version": "3.0",
                        "deadline_window": "2026Q2",
                        "critical": True,
                    },
                ]
            }
            policy_main = {
                "windows": ["2026Q1", "2026Q2", "2026Q3", "2026Q4"],
                "max_upgrades_per_window_per_region": 2,
                "require_rollback_for_critical": True,
            }

            main_dir = root / "main"
            fw_path = main_dir / "firmware.json"
            fleet_path = main_dir / "fleet.json"
            policy_path = main_dir / "policy.json"
            sched1_path = main_dir / "schedule1.json"
            sched2_path = main_dir / "schedule2.json"
            write_json(fw_path, firmware_main)
            write_json(fleet_path, fleet_main)
            write_json(policy_path, policy_main)

            res_plan1 = run_cli(
                workspace,
                [
                    "plan",
                    "--fleet", fleet_path,
                    "--firmware", fw_path,
                    "--policy", policy_path,
                    "--out", sched1_path,
                ],
            )
            plan1_ok = res_plan1.returncode == 0 and sched1_path.is_file()
            add_check(
                "plan_main_exit_0_and_output",
                plan1_ok,
                f"rc={res_plan1.returncode}, stdout={res_plan1.stdout!r}, stderr={res_plan1.stderr!r}",
            )

            res_plan2 = run_cli(
                workspace,
                [
                    "plan",
                    "--fleet", fleet_path,
                    "--firmware", fw_path,
                    "--policy", policy_path,
                    "--out", sched2_path,
                ],
            )
            add_check(
                "plan_repeat_exit_0",
                res_plan2.returncode == 0 and sched2_path.is_file(),
                f"rc={res_plan2.returncode}, stderr={res_plan2.stderr!r}",
            )

            schedule = None
            if plan1_ok:
                try:
                    schedule = read_json(sched1_path)
                except Exception as e:
                    add_check("plan_output_valid_json", False, str(e))
                    schedule = None
                else:
                    add_check("plan_output_valid_json", isinstance(schedule, dict), "top-level is not an object")

            if res_plan2.returncode == 0 and sched2_path.is_file() and sched1_path.is_file():
                add_check(
                    "plan_repeat_byte_identical",
                    read_bytes(sched1_path) == read_bytes(sched2_path),
                    "two runs produced different bytes",
                )
            else:
                add_check("plan_repeat_byte_identical", False, "repeat plan did not produce output")

            if schedule is not None:
                policy_windows = policy_main["windows"]
                max_cap = policy_main["max_upgrades_per_window_per_region"]
                releases = {r["version"]: r for r in firmware_main["releases"]}
                devices_by_id = {d["id"]: d for d in fleet_main["devices"]}
                window_index = {w: i for i, w in enumerate(policy_windows)}

                structure_errors = []
                top_windows = schedule.get("windows")
                if not isinstance(top_windows, list):
                    structure_errors.append("schedule.windows is not a list")
                    top_windows = []

                actual_win_names = [
                    w.get("window") if isinstance(w, dict) else None for w in top_windows
                ]
                if actual_win_names != policy_windows:
                    structure_errors.append(
                        f"window order/names mismatch: {actual_win_names!r} != {policy_windows!r}"
                    )

                all_batches = []
                batch_ids_seen = []
                for wi, wobj in enumerate(top_windows):
                    if not isinstance(wobj, dict):
                        structure_errors.append(f"window #{wi} is not object")
                        continue
                    wname = wobj.get("window")
                    if wobj.get("checkpoint") != f"ota-{wname}":
                        structure_errors.append(
                            f"bad checkpoint for {wname}: {wobj.get('checkpoint')!r}"
                        )
                    batches = wobj.get("batches")
                    if not isinstance(batches, list):
                        structure_errors.append(f"batches is not list for {wname}")
                        continue
                    ids_this_window = []
                    for batch in batches:
                        if not isinstance(batch, dict):
                            structure_errors.append(f"non-object batch in {wname}")
                            continue
                        all_batches.append((wname, wi, batch))
                        for key in (
                            "id", "window", "region", "from", "to",
                            "devices", "rollback_eligible", "rollback_until_window"
                        ):
                            if key not in batch:
                                structure_errors.append(f"batch missing {key}: {batch}")
                        bid = batch.get("id")
                        ids_this_window.append(bid)
                        batch_ids_seen.append(bid)
                        if batch.get("window") != wname:
                            structure_errors.append(
                                f"batch window mismatch: {bid} has {batch.get('window')!r}, expected {wname!r}"
                            )
                        region = batch.get("region")
                        frm = batch.get("from")
                        to = batch.get("to")
                        if isinstance(frm, str) and isinstance(to, str) and isinstance(region, str):
                            expected_id = (
                                f"b-{wname}-{region}-"
                                f"{frm.replace('.', '_')}-{to.replace('.', '_')}"
                            )
                            if bid != expected_id:
                                structure_errors.append(
                                    f"batch id mismatch: {bid!r} != {expected_id!r}"
                                )
                        else:
                            structure_errors.append(f"batch {bid} has non-string region/from/to")

                        bdevices = batch.get("devices")
                        if not isinstance(bdevices, list):
                            structure_errors.append(f"batch {bid} devices is not list")
                        else:
                            if bdevices != sorted(bdevices):
                                structure_errors.append(f"batch {bid} devices not sorted")
                            for did in bdevices:
                                if did not in devices_by_id:
                                    structure_errors.append(f"batch {bid} references unknown device {did}")

                        eligible_expected = False
                        to_rel = releases.get(to) if isinstance(to, str) else None
                        if to_rel is not None and isinstance(frm, str):
                            eligible_expected = frm in (to_rel.get("rollback_to") or [])
                        else:
                            structure_errors.append(f"batch {bid} has unknown target release {to!r}")

                        if batch.get("rollback_eligible") is not eligible_expected:
                            structure_errors.append(
                                f"batch {bid} rollback_eligible={batch.get('rollback_eligible')!r}, "
                                f"expected={eligible_expected!r}"
                            )

                        next_window = (
                            policy_windows[wi + 1]
                            if wi + 1 < len(policy_windows)
                            else None
                        )
                        if not eligible_expected:
                            if batch.get("rollback_until_window") is not None:
                                structure_errors.append(
                                    f"batch {bid} non-rollback must have rollback_until_window null"
                                )
                        elif next_window is not None:
                            if batch.get("rollback_until_window") != next_window:
                                structure_errors.append(
                                    f"batch {bid} rollback_until_window="
                                    f"{batch.get('rollback_until_window')!r}, expected={next_window!r}"
                                )

                    if ids_this_window != sorted(x for x in ids_this_window if isinstance(x, str)):
                        structure_errors.append(
                            f"batches not lexicographically sorted in {wname}: {ids_this_window!r}"
                        )

                add_check(
                    "schedule_windows_checkpoints_batches_and_ids",
                    len(structure_errors) == 0,
                    "; ".join(structure_errors[:8]),
                )

                # Devices output, paths, deadlines, capacity, critical eligibility.
                semantic_errors = []
                schedule_devices = schedule.get("devices")
                if not isinstance(schedule_devices, (list, dict)):
                    semantic_errors.append("schedule.devices missing or invalid")

                for did in devices_by_id:
                    info = get_schedule_device_info(schedule, did)
                    if info is None:
                        semantic_errors.append(f"missing device entry {did}")
                    else:
                        if info.get("final_version") != devices_by_id[did]["target_version"]:
                            semantic_errors.append(
                                f"device {did} final_version mismatch: {info.get('final_version')!r}"
                            )
                        if not isinstance(info.get("path"), list):
                            semantic_errors.append(f"device {did} path is not an array")

                assignments = defaultdict(list)
                per_window_device = defaultdict(set)
                capacity_counts = defaultdict(int)

                for wname, wi, batch in all_batches:
                    region = batch.get("region")
                    for did in batch.get("devices", []):
                        if did in per_window_device[wi]:
                            semantic_errors.append(
                                f"device {did} upgraded more than once in window {wname}"
                            )
                        per_window_device[wi].add(did)
                        assignments[did].append((wi, batch))
                        capacity_counts[(wi, region)] += 1

                for (wi, region), cnt in capacity_counts.items():
                    if cnt > max_cap:
                        semantic_errors.append(
                            f"capacity exceeded in {policy_windows[wi]}/{region}: {cnt}>{max_cap}"
                        )

                for did, dev in devices_by_id.items():
                    current = dev["version"]
                    last_upgrade_idx = -1
                    dev_assignments = sorted(assignments.get(did, []), key=lambda x: x[0])
                    for wi, batch in dev_assignments:
                        frm = batch.get("from")
                        to = batch.get("to")
                        if frm != current:
                            semantic_errors.append(
                                f"device {did} batch {batch.get('id')} from={frm!r}, expected current={current!r}"
                            )
                        rel = releases.get(current)
                        if rel is None:
                            semantic_errors.append(f"device {did} has unknown current version {current!r}")
                            break
                        if to not in (rel.get("upgrade_to") or []):
                            semantic_errors.append(
                                f"illegal firmware edge {current!r}->{to!r} for device {did}"
                            )
                        if dev.get("critical") and policy_main.get("require_rollback_for_critical", True):
                            if batch.get("rollback_eligible") is not True:
                                semantic_errors.append(
                                    f"critical device {did} in non-rollback batch {batch.get('id')}"
                                )
                        if batch.get("region") != dev.get("region"):
                            semantic_errors.append(
                                f"batch {batch.get('id')} region {batch.get('region')!r} != device {did} region {dev.get('region')!r}"
                            )
                        current = to
                        last_upgrade_idx = wi

                    target = dev["target_version"]
                    if current != target:
                        semantic_errors.append(
                            f"device {did} path ends at {current!r}, target is {target!r}"
                        )
                    deadline_idx = window_index.get(dev["deadline_window"])
                    if deadline_idx is None:
                        semantic_errors.append(f"device {did} has unknown deadline window")
                    elif last_upgrade_idx > deadline_idx:
                        semantic_errors.append(
                            f"device {did} reaches target after deadline ({last_upgrade_idx}>{deadline_idx})"
                        )

                add_check(
                    "schedule_device_paths_edges_capacity_deadlines_critical",
                    len(semantic_errors) == 0,
                    "; ".join(semantic_errors[:10]),
                )

                # Main acceptance-specific assertions.
                main_errors = []
                for did, expected_steps in (("d1", 3), ("d2", 3)):
                    steps = len(assignments.get(did, []))
                    if steps != expected_steps:
                        main_errors.append(f"{did} has {steps} upgrades, expected {expected_steps}")
                    info = get_schedule_device_info(schedule, did)
                    if info is None or info.get("final_version") != "3.0":
                        main_errors.append(f"{did} does not finish at 3.0")
                d3_steps = assignments.get("d3", [])
                if len(d3_steps) < 1 or d3_steps[-1][0] > window_index["2026Q2"]:
                    main_errors.append("d3 does not reach 3.0 by 2026Q2")
                for wname, wi, batch in all_batches:
                    if "d1" in batch.get("devices", []) or "d3" in batch.get("devices", []):
                        if batch.get("rollback_eligible") is not True:
                            main_errors.append(
                                f"critical batch {batch.get('id')} is not rollback eligible"
                            )
                add_check(
                    "schedule_acceptance_d1_d2_d3_and_critical_rollback",
                    len(main_errors) == 0,
                    "; ".join(main_errors[:8]),
                )

                total_batches = len(all_batches)
                total_upgrades = sum(len(b.get("devices", [])) for _, _, b in all_batches)
                summary = schedule.get("summary")
                summary_errors = []
                if not isinstance(summary, dict):
                    summary_errors.append("summary is not object")
                else:
                    if summary.get("total_batches") != total_batches:
                        summary_errors.append(
                            f"summary.total_batches={summary.get('total_batches')!r} != {total_batches}"
                        )
                    if summary.get("total_upgrades") != total_upgrades:
                        summary_errors.append(
                            f"summary.total_upgrades={summary.get('total_upgrades')!r} != {total_upgrades}"
                        )
                if total_upgrades != 7:
                    summary_errors.append(f"expected total upgrades 7, got {total_upgrades}")
                add_check(
                    "schedule_summary_consistency_and_total_upgrades",
                    len(summary_errors) == 0,
                    "; ".join(summary_errors[:6]),
                )
            else:
                for name in (
                    "schedule_windows_checkpoints_batches_and_ids",
                    "schedule_device_paths_edges_capacity_deadlines_critical",
                    "schedule_acceptance_d1_d2_d3_and_critical_rollback",
                    "schedule_summary_consistency_and_total_upgrades",
                ):
                    add_check(name, False, "prerequisite plan output unavailable")

            # Validate positive and negative cases.
            if schedule is not None:
                res_val_ok = run_cli(
                    workspace,
                    [
                        "validate",
                        "--schedule", sched1_path,
                        "--fleet", fleet_path,
                        "--firmware", fw_path,
                        "--policy", policy_path,
                    ],
                )
                add_check(
                    "validate_valid_schedule",
                    res_val_ok.returncode == 0 and "VALID" in combined_output(res_val_ok),
                    f"rc={res_val_ok.returncode}, output={combined_output(res_val_ok)!r}",
                )

                # Capacity mutation to 3 devices.
                try:
                    mutated = json.loads(json.dumps(schedule))
                    changed = False
                    for wobj in mutated.get("windows", []):
                        for batch in wobj.get("batches", []):
                            devs = batch.get("devices")
                            if isinstance(devs, list) and devs:
                                while len(devs) < 3:
                                    devs.append(devs[0])
                                if len(devs) != 3:
                                    devs = devs[:3]
                                batch["devices"] = devs
                                changed = True
                                break
                        if changed:
                            break
                    if not changed:
                        add_check("validate_rejects_capacity_3", False, "no batch available to mutate")
                    else:
                        bad_cap_path = main_dir / "schedule_bad_capacity.json"
                        write_json(bad_cap_path, mutated)
                        res_val_bad = run_cli(
                            workspace,
                            [
                                "validate",
                                "--schedule", bad_cap_path,
                                "--fleet", fleet_path,
                                "--firmware", fw_path,
                                "--policy", policy_path,
                            ],
                        )
                        out = combined_output(res_val_bad)
                        add_check(
                            "validate_rejects_capacity_3",
                            res_val_bad.returncode != 0 and "INVALID_SCHEDULE:" in out,
                            f"rc={res_val_bad.returncode}, output={out!r}",
                        )
                except Exception as e:
                    add_check("validate_rejects_capacity_3", False, f"exception: {e}")

                # Additional validator contract mutations.
                try:
                    mutations = []

                    m_cp = json.loads(json.dumps(schedule))
                    if m_cp.get("windows"):
                        m_cp["windows"][0]["checkpoint"] = "wrong-checkpoint"
                    mutations.append(("validate_rejects_bad_checkpoint", m_cp))

                    m_id = json.loads(json.dumps(schedule))
                    changed_id = False
                    for wobj in m_id.get("windows", []):
                        for batch in wobj.get("batches", []):
                            batch["id"] = "b-invalid-id"
                            changed_id = True
                            break
                        if changed_id:
                            break
                    mutations.append(("validate_rejects_bad_batch_id", m_id))

                    m_crit = json.loads(json.dumps(schedule))
                    changed_crit = False
                    for wobj in m_crit.get("windows", []):
                        for batch in wobj.get("batches", []):
                            if "d1" in batch.get("devices", []):
                                batch["rollback_eligible"] = False
                                batch["rollback_until_window"] = None
                                changed_crit = True
                                break
                        if changed_crit:
                            break
                    mutations.append(("validate_rejects_critical_nonrollback", m_crit))

                    for name, obj in mutations:
                        p = main_dir / f"{name}.json"
                        write_json(p, obj)
                        rv = run_cli(
                            workspace,
                            [
                                "validate",
                                "--schedule", p,
                                "--fleet", fleet_path,
                                "--firmware", fw_path,
                                "--policy", policy_path,
                            ],
                        )
                        out = combined_output(rv)
                        add_check(
                            name,
                            rv.returncode != 0 and "INVALID_SCHEDULE:" in out,
                            f"rc={rv.returncode}, output={out!r}",
                        )
                except Exception as e:
                    add_check("validate_additional_mutations", False, f"exception: {e}")
            else:
                for name in (
                    "validate_valid_schedule",
                    "validate_rejects_capacity_3",
                    "validate_rejects_bad_checkpoint",
                    "validate_rejects_bad_batch_id",
                    "validate_rejects_critical_nonrollback",
                ):
                    add_check(name, False, "prerequisite schedule unavailable")

            # Apply sequential and idempotency.
            apply_dir = root / "apply"
            apply_dir.mkdir(parents=True, exist_ok=True)
            journal_path = apply_dir / "journal.json"
            events = {}
            apply_ok = schedule is not None
            if apply_ok:
                current_versions = {
                    d["id"]: d["version"] for d in fleet_main["devices"]
                }
                all_applied_ids = []
                sequence_errors = []
                repeat_test_done = False

                for idx, wname in enumerate(policy_main["windows"]):
                    event_path = apply_dir / f"event_{wname}.json"
                    res = run_cli(
                        workspace,
                        [
                            "apply",
                            "--schedule", sched1_path,
                            "--journal", journal_path,
                            "--window", wname,
                            "--out", event_path,
                        ],
                    )
                    if res.returncode != 0 or not event_path.is_file():
                        sequence_errors.append(
                            f"apply {wname} failed rc={res.returncode}, stderr={res.stderr!r}"
                        )
                        apply_ok = False
                        break
                    try:
                        event = read_json(event_path)
                    except Exception as e:
                        sequence_errors.append(f"event {wname} invalid JSON: {e}")
                        apply_ok = False
                        break
                    events[wname] = event

                    window_batches = []
                    if isinstance(schedule.get("windows"), list):
                        for wobj in schedule["windows"]:
                            if wobj.get("window") == wname:
                                window_batches = wobj.get("batches", [])
                                break
                    expected_batch_ids = {b.get("id") for b in window_batches}
                    if set(event.get("batch_ids", [])) != expected_batch_ids:
                        sequence_errors.append(
                            f"{wname} batch_ids={event.get('batch_ids')!r}, expected={sorted(expected_batch_ids)!r}"
                        )
                    if event.get("window") != wname:
                        sequence_errors.append(f"event window mismatch for {wname}")
                    expected_status = "COMPLETE" if idx == len(policy_main["windows"]) - 1 else "RUNNING"
                    if event.get("status") != expected_status:
                        sequence_errors.append(
                            f"{wname} status={event.get('status')!r}, expected={expected_status!r}"
                        )

                    for batch in window_batches:
                        for did in batch.get("devices", []):
                            current_versions[did] = batch.get("to")
                            all_applied_ids.append(batch.get("id"))

                    versions_after = event.get("versions_after")
                    if not isinstance(versions_after, dict):
                        sequence_errors.append(f"{wname} versions_after is not object")
                    else:
                        for did, expected_ver in current_versions.items():
                            if versions_after.get(did) != expected_ver:
                                sequence_errors.append(
                                    f"{wname} versions_after[{did}]={versions_after.get(did)!r}, expected={expected_ver!r}"
                                )

                    if not journal_path.is_file():
                        sequence_errors.append(f"journal missing after apply {wname}")
                        apply_ok = False
                        break
                    try:
                        journal = read_json(journal_path)
                    except Exception as e:
                        sequence_errors.append(f"journal invalid JSON after {wname}: {e}")
                        apply_ok = False
                        break

                    entries = get_applied_batches(journal)
                    if entries is None:
                        sequence_errors.append("journal.applied_batches missing or invalid")
                    else:
                        indices = []
                        for ent in entries:
                            if not isinstance(ent, dict):
                                sequence_errors.append("applied_batches contains non-object")
                                continue
                            for key in (
                                "window", "devices", "from", "to",
                                "rollback_eligible", "rollback_until_window"
                            ):
                                if key not in ent:
                                    sequence_errors.append(
                                        f"applied batch missing {key}: {ent}"
                                    )
                            if applied_batch_id(ent) is None:
                                sequence_errors.append("applied batch missing id")
                            ent_w = ent.get("window")
                            if ent_w in window_index:
                                indices.append(window_index[ent_w])
                            else:
                                sequence_errors.append(f"unknown applied window {ent_w!r}")
                        if indices != sorted(indices):
                            sequence_errors.append(
                                f"applied_batches window order not increasing after {wname}: {indices}"
                            )
                        ids_now = {applied_batch_id(e) for e in entries if isinstance(e, dict)}
                        expected_so_far = set(all_applied_ids)
                        if not expected_so_far.issubset(ids_now):
                            sequence_errors.append(
                                f"applied_batches missing ids after {wname}: "
                                f"{sorted(expected_so_far - ids_now)}"
                            )

                    # After Q2, repeat Q2 and check idempotency.
                    if wname == "2026Q2" and not repeat_test_done:
                        repeat_test_done = True
                        bytes_before = read_bytes(journal_path)
                        repeat_out = apply_dir / "event_2026Q2_repeat.json"
                        res_rep = run_cli(
                            workspace,
                            [
                                "apply",
                                "--schedule", sched1_path,
                                "--journal", journal_path,
                                "--window", "2026Q2",
                                "--out", repeat_out,
                            ],
                        )
                        repeat_ok = res_rep.returncode == 0 and repeat_out.is_file()
                        same_event = False
                        if repeat_ok:
                            try:
                                same_event = read_json(repeat_out) == event
                            except Exception:
                                same_event = False
                        add_check(
                            "apply_repeat_Q2_returns_recorded_event_and_journal_unchanged",
                            res_rep.returncode == 0
                            and same_event
                            and read_bytes(journal_path) == bytes_before,
                            f"rc={res_rep.returncode}, same_event={same_event}, "
                            f"stderr={res_rep.stderr!r}",
                        )

                    # After Q1, attempting Q3 must fail and not alter journal.
                    if wname == "2026Q1":
                        bytes_before = read_bytes(journal_path)
                        skip_out = apply_dir / "event_skip_Q3.json"
                        res_skip2 = run_cli(
                            workspace,
                            [
                                "apply",
                                "--schedule", sched1_path,
                                "--journal", journal_path,
                                "--window", "2026Q3",
                                "--out", skip_out,
                            ],
                        )
                        add_check(
                            "apply_rejects_skipping_next_window_after_Q1",
                            res_skip2.returncode != 0
                            and read_bytes(journal_path) == bytes_before,
                            f"rc={res_skip2.returncode}, stderr={res_skip2.stderr!r}",
                        )

                add_check(
                    "apply_sequential_Q1_to_Q4_events_versions_status",
                    apply_ok and len(sequence_errors) == 0,
                    "; ".join(sequence_errors[:10]),
                )
                add_check(
                    "apply_Q4_status_COMPLETE",
                    isinstance(events.get("2026Q4"), dict)
                    and events["2026Q4"].get("status") == "COMPLETE",
                    f"Q4 event={events.get('2026Q4')!r}",
                )
                add_check(
                    "apply_repeat_Q2_checked",
                    'apply_repeat_Q2_returns_recorded_event_and_journal_unchanged' in
                    [c["name"] for c in checks],
                    "repeat Q2 check was not executed",
                )
            else:
                for name in (
                    "apply_sequential_Q1_to_Q4_events_versions_status",
                    "apply_Q4_status_COMPLETE",
                    "apply_repeat_Q2_returns_recorded_event_and_journal_unchanged",
                    "apply_rejects_skipping_next_window_after_Q1",
                ):
                    if name not in [c["name"] for c in checks]:
                        add_check(name, False, "prerequisite schedule unavailable")

            # Fresh journal skip Q1 -> Q2 must fail and leave journal absent/unchanged.
            try:
                skip_dir = root / "skip"
                skip_dir.mkdir(parents=True, exist_ok=True)
                skip_journal = skip_dir / "journal.json"
                skip_event = skip_dir / "event_Q2.json"
                if schedule is not None:
                    res = run_cli(
                        workspace,
                        [
                            "apply",
                            "--schedule", sched1_path,
                            "--journal", skip_journal,
                            "--window", "2026Q2",
                            "--out", skip_event,
                        ],
                    )
                    add_check(
                        "apply_fresh_journal_cannot_skip_Q1",
                        res.returncode != 0 and not skip_journal.exists(),
                        f"rc={res.returncode}, journal_exists={skip_journal.exists()}, stderr={res.stderr!r}",
                    )
                else:
                    add_check("apply_fresh_journal_cannot_skip_Q1", False, "schedule unavailable")
            except Exception as e:
                add_check("apply_fresh_journal_cannot_skip_Q1", False, f"exception: {e}")

            # Find d1's Q2 batch.
            d1_q2_batch = None
            if schedule is not None:
                for wobj in schedule.get("windows", []):
                    if wobj.get("window") == "2026Q2":
                        for batch in wobj.get("batches", []):
                            if "d1" in batch.get("devices", []):
                                d1_q2_batch = batch
                                break
                        break

            add_check(
                "d1_Q2_batch_exists_and_is_1_1_to_2_0",
                isinstance(d1_q2_batch, dict)
                and d1_q2_batch.get("from") == "1.1"
                and d1_q2_batch.get("to") == "2.0"
                and d1_q2_batch.get("rollback_eligible") is True,
                f"batch={d1_q2_batch!r}",
            )

            def prepare_q1_q2_journal(base_dir, name):
                jdir = base_dir / name
                jdir.mkdir(parents=True, exist_ok=True)
                jpath = jdir / "journal.json"
                for wname in ("2026Q1", "2026Q2"):
                    out = jdir / f"event_{wname}.json"
                    r = run_cli(
                        workspace,
                        [
                            "apply",
                            "--schedule", sched1_path,
                            "--journal", jpath,
                            "--window", wname,
                            "--out", out,
                        ],
                    )
                    if r.returncode != 0 or not jpath.is_file():
                        return None, f"apply {wname} failed: rc={r.returncode}, stderr={r.stderr!r}"
                return jpath, ""

            # Rollback success with current-window 2026Q3 after Q1,Q2 applied.
            rollback_dir = root / "rollback"
            rollback_dir.mkdir(parents=True, exist_ok=True)
            if schedule is not None and isinstance(d1_q2_batch, dict):
                jpath, prep_err = prepare_q1_q2_journal(rollback_dir, "success")
                if jpath is None:
                    add_check("rollback_success_restores_version_and_history", False, prep_err)
                else:
                    j_before = read_json(jpath)
                    history_before = j_before.get("history", [])
                    if not isinstance(history_before, list):
                        history_before = []
                    pre_ver = find_current_device_version(j_before, "d1")
                    rb_out = rollback_dir / "success" / "rollback.json"
                    rb_res = run_cli(
                        workspace,
                        [
                            "rollback",
                            "--schedule", sched1_path,
                            "--journal", jpath,
                            "--batch", d1_q2_batch["id"],
                            "--current-window", "2026Q3",
                            "--out", rb_out,
                        ],
                    )
                    rb_errors = []
                    if rb_res.returncode != 0:
                        rb_errors.append(
                            f"rollback failed rc={rb_res.returncode}, stderr={rb_res.stderr!r}"
                        )
                    if pre_ver != "2.0":
                        rb_errors.append(f"pre-rollback d1 version={pre_ver!r}, expected '2.0'")
                    if not rb_out.is_file():
                        rb_errors.append("rollback output missing")
                    else:
                        try:
                            rb_json = read_json(rb_out)
                            if rb_json.get("batch") != d1_q2_batch["id"]:
                                rb_errors.append(f"rollback.batch mismatch: {rb_json.get('batch')!r}")
                            if rb_json.get("restored_to") != d1_q2_batch.get("from"):
                                rb_errors.append(
                                    f"rollback.restored_to={rb_json.get('restored_to')!r}, expected={d1_q2_batch.get('from')!r}"
                                )
                            if set(rb_json.get("devices", [])) != set(d1_q2_batch.get("devices", [])):
                                rb_errors.append(
                                    f"rollback.devices={rb_json.get('devices')!r}, expected={d1_q2_batch.get('devices')!r}"
                                )
                            if rb_json.get("status") != "ROLLED_BACK":
                                rb_errors.append(f"rollback.status={rb_json.get('status')!r}")
                        except Exception as e:
                            rb_errors.append(f"rollback output invalid JSON: {e}")

                    try:
                        j_after = read_json(jpath)
                    except Exception as e:
                        j_after = {}
                        rb_errors.append(f"journal invalid JSON after rollback: {e}")

                    history_after = j_after.get("history")
                    if not isinstance(history_after, list):
                        rb_errors.append("journal.history is missing or not a list")
                    else:
                        if len(history_after) <= len(history_before):
                            rb_errors.append(
                                f"history did not grow: before={len(history_before)}, after={len(history_after)}"
                            )
                        new_records = history_after[len(history_before):]
                        if not any(contains_string_value(rec, d1_q2_batch["id"]) for rec in new_records):
                            rb_errors.append(
                                f"new history records do not reference batch {d1_q2_batch['id']}"
                            )

                    post_ver = find_current_device_version(j_after, "d1")
                    if post_ver != "1.1":
                        rb_errors.append(f"post-rollback d1 version={post_ver!r}, expected '1.1'")
                    for did in d1_q2_batch.get("devices", []):
                        ver = find_current_device_version(j_after, did)
                        if ver != d1_q2_batch.get("from"):
                            rb_errors.append(
                                f"post-rollback {did} version={ver!r}, expected={d1_q2_batch.get('from')!r}"
                            )

                    add_check(
                        "rollback_success_restores_version_and_history",
                        len(rb_errors) == 0,
                        "; ".join(rb_errors[:10]),
                    )
            else:
                add_check(
                    "rollback_success_restores_version_and_history",
                    False,
                    "schedule or d1 Q2 batch unavailable",
                )

            # Expired rollback at Q4 and invalid batch.
            if schedule is not None and isinstance(d1_q2_batch, dict):
                jpath_exp, prep_err = prepare_q1_q2_journal(rollback_dir, "expired")
                if jpath_exp is None:
                    add_check("rollback_expired_at_Q4", False, prep_err)
                    add_check("rollback_invalid_batch", False, prep_err)
                else:
                    before = read_bytes(jpath_exp)
                    exp_out = rollback_dir / "expired" / "rollback.json"
                    exp_res = run_cli(
                        workspace,
                        [
                            "rollback",
                            "--schedule", sched1_path,
                            "--journal", jpath_exp,
                            "--batch", d1_q2_batch["id"],
                            "--current-window", "2026Q4",
                            "--out", exp_out,
                        ],
                    )
                    add_check(
                        "rollback_expired_at_Q4",
                        exp_res.returncode != 0
                        and "ROLLBACK_EXPIRED:" in (exp_res.stderr or "")
                        and read_bytes(jpath_exp) == before,
                        f"rc={exp_res.returncode}, stderr={exp_res.stderr!r}, journal_changed={read_bytes(jpath_exp) != before}",
                    )

                    before2 = read_bytes(jpath_exp)
                    invalid_out = rollback_dir / "expired" / "invalid_rollback.json"
                    inv_res = run_cli(
                        workspace,
                        [
                            "rollback",
                            "--schedule", sched1_path,
                            "--journal", jpath_exp,
                            "--batch", "b-does-not-exist",
                            "--current-window", "2026Q3",
                            "--out", invalid_out,
                        ],
                    )
                    add_check(
                        "rollback_invalid_batch",
                        inv_res.returncode != 0
                        and "INVALID_BATCH:" in (inv_res.stderr or "")
                        and read_bytes(jpath_exp) == before2,
                        f"rc={inv_res.returncode}, stderr={inv_res.stderr!r}, journal_changed={read_bytes(jpath_exp) != before2}",
                    )
            else:
                add_check("rollback_expired_at_Q4", False, "prerequisite unavailable")
                add_check("rollback_invalid_batch", False, "prerequisite unavailable")

            # Critical no-rollback edge plan failure (default require_rollback_for_critical=true)
            # and explicit false allows it.
            try:
                crit_dir = root / "critical"
                crit_fw = {
                    "releases": [
                        {"version": "1.0", "upgrade_to": ["1.1"], "rollback_to": []},
                        {"version": "1.1", "upgrade_to": [], "rollback_to": []},
                    ]
                }
                crit_fleet = {
                    "devices": [
                        {
                            "id": "c1",
                            "region": "cn",
                            "version": "1.0",
                            "target_version": "1.1",
                            "deadline_window": "2026Q1",
                            "critical": True,
                        }
                    ]
                }
                crit_policy_default = {
                    "windows": ["2026Q1", "2026Q2"],
                    "max_upgrades_per_window_per_region": 1,
                }
                cfw = crit_dir / "firmware.json"
                cfl = crit_dir / "fleet.json"
                cpol_def = crit_dir / "policy_default.json"
                cpol_false = crit_dir / "policy_false.json"
                cout = crit_dir / "schedule_fail.json"
                write_json(cfw, crit_fw)
                write_json(cfl, crit_fleet)
                write_json(cpol_def, crit_policy_default)
                write_json(
                    cpol_false,
                    {
                        "windows": ["2026Q1", "2026Q2"],
                        "max_upgrades_per_window_per_region": 1,
                        "require_rollback_for_critical": False,
                    },
                )
                res_crit_fail = run_cli(
                    workspace,
                    [
                        "plan",
                        "--fleet", cfl,
                        "--firmware", cfw,
                        "--policy", cpol_def,
                        "--out", cout,
                    ],
                )
                add_check(
                    "critical_no_rollback_fails_under_default_policy",
                    res_crit_fail.returncode != 0 and not cout.exists(),
                    f"rc={res_crit_fail.returncode}, out_exists={cout.exists()}, stderr={res_crit_fail.stderr!r}",
                )

                cout_ok = crit_dir / "schedule_allowed.json"
                res_crit_ok = run_cli(
                    workspace,
                    [
                        "plan",
                        "--fleet", cfl,
                        "--firmware", cfw,
                        "--policy", cpol_false,
                        "--out", cout_ok,
                    ],
                )
                add_check(
                    "critical_no_rollback_allowed_when_policy_false",
                    res_crit_ok.returncode == 0 and cout_ok.is_file(),
                    f"rc={res_crit_ok.returncode}, stderr={res_crit_ok.stderr!r}",
                )
            except Exception as e:
                add_check("critical_no_rollback_fails_under_default_policy", False, f"exception: {e}")
                add_check("critical_no_rollback_allowed_when_policy_false", False, f"exception: {e}")

            # ROLLBACK_UNSUPPORTED on a non-critical non-rollback batch.
            try:
                unsup_dir = root / "unsupported"
                unsup_dir.mkdir(parents=True, exist_ok=True)
                fw_u = {
                    "releases": [
                        {"version": "1.0", "upgrade_to": ["1.1"], "rollback_to": []},
                        {"version": "1.1", "upgrade_to": [], "rollback_to": []},
                    ]
                }
                fleet_u = {
                    "devices": [
                        {
                            "id": "n1",
                            "region": "cn",
                            "version": "1.0",
                            "target_version": "1.1",
                            "deadline_window": "2026Q1",
                            "critical": False,
                        }
                    ]
                }
                policy_u = {
                    "windows": ["2026Q1"],
                    "max_upgrades_per_window_per_region": 1,
                    "require_rollback_for_critical": True,
                }
                fwu = unsup_dir / "firmware.json"
                flu = unsup_dir / "fleet.json"
                polu = unsup_dir / "policy.json"
                schu = unsup_dir / "schedule.json"
                joutu = unsup_dir / "journal.json"
                evu = unsup_dir / "event.json"
                rbu = unsup_dir / "rollback.json"
                write_json(fwu, fw_u)
                write_json(flu, fleet_u)
                write_json(polu, policy_u)

                rp = run_cli(
                    workspace,
                    ["plan", "--fleet", flu, "--firmware", fwu, "--policy", polu, "--out", schu],
                )
                if rp.returncode != 0 or not schu.is_file():
                    add_check(
                        "rollback_unsupported_nonrollback_batch",
                        False,
                        f"plan failed rc={rp.returncode}, stderr={rp.stderr!r}",
                    )
                else:
                    sched_u = read_json(schu)
                    batch_u = None
                    for wobj in sched_u.get("windows", []):
                        for batch in wobj.get("batches", []):
                            batch_u = batch
                            break
                    if batch_u is None:
                        add_check("rollback_unsupported_nonrollback_batch", False, "no batch in schedule")
                    else:
                        ra = run_cli(
                            workspace,
                            ["apply", "--schedule", schu, "--journal", joutu, "--window", "2026Q1", "--out", evu],
                        )
                        if ra.returncode != 0 or not joutu.is_file():
                            add_check(
                                "rollback_unsupported_nonrollback_batch",
                                False,
                                f"apply failed rc={ra.returncode}, stderr={ra.stderr!r}",
                            )
                        else:
                            before = read_bytes(joutu)
                            rr = run_cli(
                                workspace,
                                [
                                    "rollback",
                                    "--schedule", schu,
                                    "--journal", joutu,
                                    "--batch", batch_u["id"],
                                    "--current-window", "2026Q1",
                                    "--out", rbu,
                                ],
                            )
                            add_check(
                                "rollback_unsupported_nonrollback_batch",
                                rr.returncode != 0
                                and "ROLLBACK_UNSUPPORTED:" in (rr.stderr or "")
                                and read_bytes(joutu) == before,
                                f"rc={rr.returncode}, stderr={rr.stderr!r}",
                            )
            except Exception as e:
                add_check("rollback_unsupported_nonrollback_batch", False, f"exception: {e}")

            # Error cases: UNREACHABLE_VERSION, INFEASIBLE_SCHEDULE, UNKNOWN_VERSION,
            # INVALID_INPUT (duplicate and malformed), exit code 2, no output overwrite/create.
            errors_dir = root / "errors"
            errors_dir.mkdir(parents=True, exist_ok=True)

            def expect_plan_error(case_name, fw_obj, fleet_obj, policy_obj, expected_prefix, precreate_sentinel=False):
                cdir = errors_dir / case_name
                cdir.mkdir(parents=True, exist_ok=True)
                fwp = cdir / "firmware.json"
                flp = cdir / "fleet.json"
                pp = cdir / "policy.json"
                out = cdir / "out.json"
                write_json(fwp, fw_obj)
                write_json(flp, fleet_obj)
                write_json(pp, policy_obj)
                sentinel = b'{"sentinel": true}\n'
                if precreate_sentinel:
                    with open(out, "wb") as f:
                        f.write(sentinel)
                r = run_cli(
                    workspace,
                    ["plan", "--fleet", flp, "--firmware", fwp, "--policy", pp, "--out", out],
                )
                if precreate_sentinel:
                    unchanged = out.exists() and read_bytes(out) == sentinel
                else:
                    unchanged = not out.exists()
                add_check(
                    case_name,
                    r.returncode == 2
                    and expected_prefix in (r.stderr or "")
                    and unchanged,
                    f"rc={r.returncode}, stderr={r.stderr!r}, out_exists={out.exists()}",
                )

            # UNREACHABLE_VERSION: 3 hops but deadline Q1.
            expect_plan_error(
                "plan_unreachable_deadline_Q1_one_hop_capacity",
                firmware_main,
                {
                    "devices": [
                        {
                            "id": "u1",
                            "region": "cn",
                            "version": "1.0",
                            "target_version": "3.0",
                            "deadline_window": "2026Q1",
                            "critical": False,
                        }
                    ]
                },
                policy_main,
                "UNREACHABLE_VERSION:",
            )

            # INFEASIBLE_SCHEDULE: capacity 1, two cn devices both deadline Q1.
            fw_simple = {
                "releases": [
                    {"version": "1.0", "upgrade_to": ["1.1"], "rollback_to": []},
                    {"version": "1.1", "upgrade_to": [], "rollback_to": []},
                ]
            }
            policy_cap1 = {
                "windows": ["2026Q1", "2026Q2", "2026Q3", "2026Q4"],
                "max_upgrades_per_window_per_region": 1,
                "require_rollback_for_critical": True,
            }
            expect_plan_error(
                "plan_infeasible_capacity_1_two_cn_deadline_Q1",
                fw_simple,
                {
                    "devices": [
                        {
                            "id": "i1",
                            "region": "cn",
                            "version": "1.0",
                            "target_version": "1.1",
                            "deadline_window": "2026Q1",
                            "critical": False,
                        },
                        {
                            "id": "i2",
                            "region": "cn",
                            "version": "1.0",
                            "target_version": "1.1",
                            "deadline_window": "2026Q1",
                            "critical": False,
                        },
                    ]
                },
                policy_cap1,
                "INFEASIBLE_SCHEDULE:",
                precreate_sentinel=True,
            )

            # UNKNOWN_VERSION: device current version not in firmware.
            expect_plan_error(
                "plan_unknown_version",
                fw_simple,
                {
                    "devices": [
                        {
                            "id": "v1",
                            "region": "cn",
                            "version": "9.9",
                            "target_version": "1.1",
                            "deadline_window": "2026Q2",
                            "critical": False,
                        }
                    ]
                },
                policy_main,
                "UNKNOWN_VERSION:",
            )

            # INVALID_INPUT: duplicate device IDs.
            expect_plan_error(
                "plan_duplicate_device_id_invalid_input",
                fw_simple,
                {
                    "devices": [
                        {
                            "id": "dup",
                            "region": "cn",
                            "version": "1.0",
                            "target_version": "1.1",
                            "deadline_window": "2026Q1",
                            "critical": False,
                        },
                        {
                            "id": "dup",
                            "region": "eu",
                            "version": "1.0",
                            "target_version": "1.1",
                            "deadline_window": "2026Q2",
                            "critical": False,
                        },
                    ]
                },
                policy_main,
                "INVALID_INPUT:",
            )

            # INVALID_INPUT: malformed JSON.
            try:
                mal_dir = errors_dir / "malformed"
                mal_dir.mkdir(parents=True, exist_ok=True)
                bad_fw = mal_dir / "firmware.json"
                bad_fw.write_text("{ this is not json", encoding="utf-8")
                flp = mal_dir / "fleet.json"
                pp = mal_dir / "policy.json"
                out = mal_dir / "out.json"
                write_json(flp, fleet_main)
                write_json(pp, policy_main)
                rm = run_cli(
                    workspace,
                    ["plan", "--fleet", flp, "--firmware", bad_fw, "--policy", pp, "--out", out],
                )
                add_check(
                    "plan_malformed_json_invalid_input",
                    rm.returncode == 2
                    and "INVALID_INPUT:" in (rm.stderr or "")
                    and not out.exists(),
                    f"rc={rm.returncode}, stderr={rm.stderr!r}, out_exists={out.exists()}",
                )
            except Exception as e:
                add_check("plan_malformed_json_invalid_input", False, f"exception: {e}")

    except Exception as e:
        add_check("top_level_execution", False, f"unexpected exception: {e}")

    passed = all(c["pass"] for c in checks) and len(failures) == 0
    print(
        json.dumps(
            {"pass": passed, "checks": checks, "failures": failures},
            ensure_ascii=False,
        )
    )
    return 0 if passed else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        # Guarantee a single-line JSON result even for unexpected checker failures.
        add_check("uncaught_checker_exception", False, str(exc))
        print(
            json.dumps(
                {"pass": False, "checks": checks, "failures": failures},
                ensure_ascii=False,
            )
        )
        sys.exit(1)
