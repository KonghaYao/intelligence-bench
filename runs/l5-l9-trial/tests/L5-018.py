import sys
import os
import json
import re
import hashlib
import tempfile
import subprocess
from pathlib import Path

checks = []
failures = []


def record(name, passed, detail=""):
    passed = bool(passed)
    checks.append({"name": name, "pass": passed})
    if not passed:
        msg = name if not detail else f"{name}: {detail}"
        failures.append(msg)
    return passed


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def brief_cp(cp):
    out = (cp.stdout or "")[:400].replace("\n", "\\n")
    err = (cp.stderr or "")[:400].replace("\n", "\\n")
    return f"rc={cp.returncode}, stdout={out!r}, stderr={err!r}"


def invoke(workspace, temp_dir, args, timeout=60):
    env = os.environ.copy()
    old_pythonpath = env.get("PYTHONPATH")
    if old_pythonpath:
        env["PYTHONPATH"] = str(workspace) + os.pathsep + old_pythonpath
    else:
        env["PYTHONPATH"] = str(workspace)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["TMPDIR"] = str(temp_dir)
    env["TEMP"] = str(temp_dir)
    env["TMP"] = str(temp_dir)
    cmd = [sys.executable, "-B", "-m", "backup_flow"] + list(args)
    return subprocess.run(
        cmd,
        cwd=str(workspace),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    )


def parse_stdout_json(cp):
    value = (cp.stdout or "").strip()
    if not value:
        raise ValueError("stdout is empty")
    return json.loads(value)


def extract_plan(obj):
    expected_names = (
        "snapshot",
        "catalog",
        "restore_verify",
        "commit",
        "prune",
    )
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        for key in ("stages", "plan", "steps", "stage_plan"):
            value = obj.get(key)
            if isinstance(value, list):
                return value
        list_values = [
            v for v in obj.values()
            if isinstance(v, list)
            and len(v) == 5
            and all(isinstance(x, dict) and "name" in x for x in v)
        ]
        if len(list_values) == 1:
            return list_values[0]
        if all(name in obj for name in expected_names):
            result = []
            for name in expected_names:
                value = obj[name]
                if isinstance(value, dict):
                    result.append({"name": name, "parallel": value.get("parallel")})
                else:
                    return None
            return result
    return None


def staging_entries(dest):
    dest = Path(dest)
    if not dest.exists() or not dest.is_dir():
        return []
    return sorted(p.name for p in dest.iterdir() if p.name.startswith(".staging-"))


def tree_state(root):
    root = Path(root)
    state = {}
    if not root.exists():
        return state
    for path in sorted(root.rglob("*"), key=lambda p: p.as_posix()):
        rel = path.relative_to(root).as_posix()
        if path.is_dir():
            state[rel] = ["dir"]
        elif path.is_file():
            state[rel] = ["file", path.stat().st_size, file_sha256(path)]
        else:
            state[rel] = ["other"]
    return state


def has_truthy_errors(obj):
    if isinstance(obj, dict):
        if "errors" in obj:
            value = obj.get("errors")
            if value not in (None, False, 0, "", [], {}):
                return True
        for value in obj.values():
            if has_truthy_errors(value):
                return True
    elif isinstance(obj, list):
        for value in obj:
            if has_truthy_errors(value):
                return True
    return False


def verify_failure_reports_errors(cp):
    for stream in (cp.stdout, cp.stderr):
        text = (stream or "").strip()
        if not text:
            continue
        try:
            parsed = json.loads(text)
        except Exception:
            parsed = None
        if parsed is not None and has_truthy_errors(parsed):
            return True

    combined = ((cp.stdout or "") + "\n" + (cp.stderr or "")).strip()
    if not combined:
        return False

    cleaned = re.sub(
        r'(?i)"?errors"?\s*[:=]\s*(\[\s*\]|null|none|false|0|""|\'\')',
        "",
        combined,
    )
    return re.search(r"(?i)\berrors\b", cleaned) is not None


def write_file(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def main():
    if len(sys.argv) != 2:
        record("cli_workspace_argument", False, "expected exactly one workspace directory argument")
        return

    workspace = Path(os.path.abspath(sys.argv[1]))
    if not workspace.is_dir():
        record("workspace_directory_exists", False, f"workspace not found: {workspace}")
        return

    try:
        with tempfile.TemporaryDirectory(prefix="backup_flow_check_") as temp_root_str:
            temp_root = Path(temp_root_str)
            temp_dir = temp_root / "tmp"
            temp_dir.mkdir(parents=True, exist_ok=True)

            # ----------------------------- fixtures -----------------------------
            app_dir = temp_root / "data" / "app"
            db_dir = temp_root / "data" / "db"

            write_file(app_dir / "config.json", b'{"mode":"prod"}\n')
            write_file(app_dir / "nested" / "one.txt", b"app one\n")
            write_file(app_dir / "nested" / "deeper" / "zero.dat", b"\x00\x01\x02\xff")

            write_file(db_dir / "alpha.txt", b"alpha database\n")
            write_file(db_dir / "level1" / "data.bin", bytes(range(64)) * 2)
            write_file(db_dir / "level1" / "deep" / "z.txt", b"zz\n")

            # Deliberately not sorted by source name to exercise manifest sorting.
            source_specs = [("db", db_dir), ("app", app_dir)]

            expected_entries = []
            expected_file_data = {}
            for source_name, source_dir in source_specs:
                for path in sorted(source_dir.rglob("*"), key=lambda p: p.as_posix()):
                    if path.is_file():
                        rel = path.relative_to(source_dir).as_posix()
                        data = path.read_bytes()
                        expected_entries.append(
                            {
                                "source": source_name,
                                "path": rel,
                                "size": len(data),
                                "sha256": sha256_bytes(data),
                            }
                        )
                        expected_file_data[(source_name, rel)] = data

            expected_entries.sort(key=lambda e: (e["source"], e["path"]))
            expected_files = len(expected_entries)
            expected_bytes = sum(e["size"] for e in expected_entries)

            config_path = temp_root / "backup.json"
            config_obj = {
                "sources": [
                    {"name": name, "path": str(src_dir)}
                    for name, src_dir in source_specs
                ],
                "verify_restore": True,
                "retention": 2,
            }
            config_path.write_text(json.dumps(config_obj), encoding="utf-8")

            missing_config_path = temp_root / "backup_missing_source.json"
            missing_config_obj = {
                "sources": [
                    {"name": "db", "path": str(db_dir)},
                    {"name": "ghost", "path": str(temp_root / "does-not-exist")},
                ],
                "verify_restore": True,
                "retention": 2,
            }
            missing_config_path.write_text(
                json.dumps(missing_config_obj), encoding="utf-8"
            )

            retention_one_config_path = temp_root / "backup_retention1.json"
            retention_one_obj = {
                "sources": [
                    {"name": "db", "path": str(db_dir)},
                    {"name": "app", "path": str(app_dir)},
                ],
                "verify_restore": True,
                "retention": 1,
            }
            retention_one_config_path.write_text(
                json.dumps(retention_one_obj), encoding="utf-8"
            )

            dest = temp_root / "backups"

            # ----------------------------- plan -----------------------------
            try:
                cp = invoke(
                    workspace,
                    temp_dir,
                    ["plan", "--config", str(config_path)],
                )
                record(
                    "plan_exit_code_0",
                    cp.returncode == 0,
                    brief_cp(cp),
                )
                plan_ok = False
                plan_detail = ""
                try:
                    plan_obj = parse_stdout_json(cp)
                    stages = extract_plan(plan_obj)
                    expected_plan = [
                        ("snapshot", True),
                        ("catalog", False),
                        ("restore_verify", False),
                        ("commit", False),
                        ("prune", False),
                    ]
                    if not isinstance(stages, list) or len(stages) != len(expected_plan):
                        plan_detail = f"unexpected stages structure: {plan_obj!r}"
                    else:
                        stage_issues = []
                        for idx, (expected_name, expected_parallel) in enumerate(expected_plan):
                            item = stages[idx]
                            if not isinstance(item, dict):
                                stage_issues.append(f"stage[{idx}] is not an object")
                                continue
                            if item.get("name") != expected_name:
                                stage_issues.append(
                                    f"stage[{idx}].name={item.get('name')!r}, expected {expected_name!r}"
                                )
                            if type(item.get("parallel")) is not bool or item.get("parallel") is not expected_parallel:
                                stage_issues.append(
                                    f"stage[{idx}].parallel={item.get('parallel')!r}, expected {expected_parallel!r}"
                                )
                        plan_ok = not stage_issues
                        plan_detail = "; ".join(stage_issues)
                except Exception as exc:
                    plan_detail = f"invalid plan JSON: {exc}; {brief_cp(cp)}"
                record("plan_stage_semantics", plan_ok, plan_detail)
            except Exception as exc:
                record("plan_execution", False, repr(exc))

            # ----------------------------- first run r1 -----------------------------
            try:
                cp_r1 = invoke(
                    workspace,
                    temp_dir,
                    [
                        "run",
                        "--config",
                        str(config_path),
                        "--dest",
                        str(dest),
                        "--run-id",
                        "r1",
                    ],
                )
                record(
                    "run_r1_exit_code_0",
                    cp_r1.returncode == 0,
                    brief_cp(cp_r1),
                )

                r1_result_ok = False
                r1_result_detail = ""
                try:
                    result = parse_stdout_json(cp_r1)
                    result_issues = []
                    if not isinstance(result, dict):
                        result_issues.append("stdout JSON is not an object")
                    else:
                        if result.get("status") != "success":
                            result_issues.append(f"status={result.get('status')!r}")
                        if result.get("run_id") != "r1":
                            result_issues.append(f"run_id={result.get('run_id')!r}")
                        if type(result.get("files")) is not int or result.get("files") != expected_files:
                            result_issues.append(
                                f"files={result.get('files')!r}, expected {expected_files}"
                            )
                        if type(result.get("total_bytes")) is not int or result.get("total_bytes") != expected_bytes:
                            result_issues.append(
                                f"total_bytes={result.get('total_bytes')!r}, expected {expected_bytes}"
                            )
                        if result.get("verified") is not True:
                            result_issues.append(f"verified={result.get('verified')!r}")
                        pruned = result.get("pruned")
                        if not isinstance(pruned, list) or not all(isinstance(x, str) for x in pruned):
                            result_issues.append(f"pruned is not a string list: {pruned!r}")
                        elif pruned != []:
                            result_issues.append(f"first run pruned={pruned!r}, expected []")
                    r1_result_ok = not result_issues
                    r1_result_detail = "; ".join(result_issues)
                except Exception as exc:
                    r1_result_detail = f"invalid run stdout JSON: {exc}; {brief_cp(cp_r1)}"
                record("run_r1_stdout_result", r1_result_ok, r1_result_detail)

                manifest_path = dest / "r1" / "manifest.json"
                manifest_issues = []
                if not manifest_path.is_file():
                    manifest_issues.append(f"manifest missing: {manifest_path}")
                else:
                    try:
                        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                        if not isinstance(manifest, dict):
                            manifest_issues.append("manifest is not an object")
                        else:
                            if manifest.get("run_id") != "r1":
                                manifest_issues.append(
                                    f"manifest run_id={manifest.get('run_id')!r}"
                                )
                            entries = manifest.get("entries")
                            if not isinstance(entries, list):
                                manifest_issues.append("manifest entries is not a list")
                            elif len(entries) != len(expected_entries):
                                manifest_issues.append(
                                    f"manifest entries length={len(entries)}, expected {len(expected_entries)}"
                                )
                            else:
                                for idx, expected in enumerate(expected_entries):
                                    actual = entries[idx]
                                    if not isinstance(actual, dict):
                                        manifest_issues.append(
                                            f"entry[{idx}] is not an object"
                                        )
                                        continue
                                    for field in ("source", "path", "size", "sha256"):
                                        if actual.get(field) != expected[field]:
                                            manifest_issues.append(
                                                f"entry[{idx}].{field}={actual.get(field)!r}, expected {expected[field]!r}"
                                            )
                            if manifest.get("total_files") != expected_files:
                                manifest_issues.append(
                                    f"total_files={manifest.get('total_files')!r}, expected {expected_files}"
                                )
                            if manifest.get("total_bytes") != expected_bytes:
                                manifest_issues.append(
                                    f"total_bytes={manifest.get('total_bytes')!r}, expected {expected_bytes}"
                                )
                    except Exception as exc:
                        manifest_issues.append(f"manifest parse error: {exc}")
                record(
                    "run_r1_manifest_sorted_and_exact",
                    not manifest_issues,
                    "; ".join(manifest_issues),
                )

                snapshot_issues = []
                for (source_name, rel), expected_data in expected_file_data.items():
                    snapshot_file = dest / "r1" / "snapshot" / source_name / Path(rel)
                    if not snapshot_file.is_file():
                        snapshot_issues.append(f"missing snapshot file: {source_name}/{rel}")
                        continue
                    try:
                        actual_data = snapshot_file.read_bytes()
                    except Exception as exc:
                        snapshot_issues.append(
                            f"cannot read snapshot file {source_name}/{rel}: {exc}"
                        )
                        continue
                    if actual_data != expected_data:
                        snapshot_issues.append(
                            f"snapshot content mismatch: {source_name}/{rel}"
                        )
                record(
                    "run_r1_snapshot_files_exist_and_match",
                    not snapshot_issues,
                    "; ".join(snapshot_issues),
                )

                leftover = staging_entries(dest)
                record(
                    "run_r1_no_staging_leftover",
                    leftover == [],
                    f"staging left: {leftover!r}",
                )
            except Exception as exc:
                record("run_r1_execution", False, repr(exc))

            # ----------------------------- missing source failure -----------------------------
            try:
                cp_missing = invoke(
                    workspace,
                    temp_dir,
                    [
                        "run",
                        "--config",
                        str(missing_config_path),
                        "--dest",
                        str(dest),
                        "--run-id",
                        "r2",
                    ],
                )
                record(
                    "missing_source_exit_code_1",
                    cp_missing.returncode == 1,
                    brief_cp(cp_missing),
                )

                failure_json_ok = False
                failure_json_detail = ""
                try:
                    failure_obj = parse_stdout_json(cp_missing)
                    issues = []
                    if not isinstance(failure_obj, dict):
                        issues.append("failure stdout JSON is not an object")
                    else:
                        if failure_obj.get("status") != "failed":
                            issues.append(f"status={failure_obj.get('status')!r}")
                        if not failure_obj.get("error"):
                            issues.append("missing or empty error field")
                    failure_json_ok = not issues
                    failure_json_detail = "; ".join(issues)
                except Exception as exc:
                    failure_json_detail = (
                        f"invalid failure stdout JSON: {exc}; {brief_cp(cp_missing)}"
                    )
                record(
                    "missing_source_failure_stdout_error",
                    failure_json_ok,
                    failure_json_detail,
                )

                fs_issues = []
                if (dest / "r2").exists():
                    fs_issues.append("final directory backups/r2 was created")
                leftover = staging_entries(dest)
                if leftover:
                    fs_issues.append(f"staging leftover: {leftover!r}")
                record(
                    "missing_source_no_commit_or_staging",
                    not fs_issues,
                    "; ".join(fs_issues),
                )
            except Exception as exc:
                record("missing_source_execution", False, repr(exc))

            # ----------------------------- verify-run -----------------------------
            try:
                cp_verify_ok = invoke(
                    workspace,
                    temp_dir,
                    ["verify-run", "--dest", str(dest), "--run-id", "r1"],
                )
                record(
                    "verify_run_r1_ok_exit_code_0",
                    cp_verify_ok.returncode == 0,
                    brief_cp(cp_verify_ok),
                )
            except Exception as exc:
                record("verify_run_r1_ok_execution", False, repr(exc))

            try:
                tamper_path = dest / "r1" / "snapshot" / "app" / "config.json"
                if not tamper_path.is_file():
                    tamper_path = dest / "r1" / "snapshot" / "db" / "alpha.txt"
                if tamper_path.is_file():
                    with open(tamper_path, "ab") as f:
                        f.write(b"\nTAMPERED-CONTENT\n")
                    cp_verify_bad = invoke(
                        workspace,
                        temp_dir,
                        ["verify-run", "--dest", str(dest), "--run-id", "r1"],
                    )
                    record(
                        "verify_run_tampered_exit_code_1",
                        cp_verify_bad.returncode == 1,
                        brief_cp(cp_verify_bad),
                    )
                    record(
                        "verify_run_tampered_reports_errors",
                        verify_failure_reports_errors(cp_verify_bad),
                        brief_cp(cp_verify_bad),
                    )
                else:
                    record(
                        "verify_run_tampered_exit_code_1",
                        False,
                        "could not find a snapshot file to tamper with",
                    )
                    record(
                        "verify_run_tampered_reports_errors",
                        False,
                        "could not find a snapshot file to tamper with",
                    )
            except Exception as exc:
                record("verify_run_tampered_execution", False, repr(exc))

            try:
                cp_verify_none = invoke(
                    workspace,
                    temp_dir,
                    [
                        "verify-run",
                        "--dest",
                        str(dest),
                        "--run-id",
                        "definitely-does-not-exist",
                    ],
                )
                record(
                    "verify_run_missing_target_exit_code_2",
                    cp_verify_none.returncode == 2,
                    brief_cp(cp_verify_none),
                )
            except Exception as exc:
                record("verify_run_missing_target_execution", False, repr(exc))

            # ----------------------------- retention r1, r2, r3 -----------------------------
            try:
                cp_r2_ok = invoke(
                    workspace,
                    temp_dir,
                    [
                        "run",
                        "--config",
                        str(config_path),
                        "--dest",
                        str(dest),
                        "--run-id",
                        "r2",
                    ],
                )
                record(
                    "retention_run_r2_exit_code_0",
                    cp_r2_ok.returncode == 0,
                    brief_cp(cp_r2_ok),
                )

                hidden_dir = dest / ".hidden-backup"
                hidden_dir.mkdir(parents=True, exist_ok=True)
                note_file = dest / "not-a-backup.txt"
                note_file.write_text("keep me", encoding="utf-8")

                cp_r3 = invoke(
                    workspace,
                    temp_dir,
                    [
                        "run",
                        "--config",
                        str(config_path),
                        "--dest",
                        str(dest),
                        "--run-id",
                        "r3",
                    ],
                )
                record(
                    "retention_run_r3_exit_code_0",
                    cp_r3.returncode == 0,
                    brief_cp(cp_r3),
                )

                r3_pruned_ok = False
                r3_pruned_detail = ""
                try:
                    r3_result = parse_stdout_json(cp_r3)
                    issues = []
                    if not isinstance(r3_result, dict):
                        issues.append("stdout JSON is not an object")
                    else:
                        if r3_result.get("status") != "success":
                            issues.append(f"status={r3_result.get('status')!r}")
                        if r3_result.get("run_id") != "r3":
                            issues.append(f"run_id={r3_result.get('run_id')!r}")
                        if r3_result.get("verified") is not True:
                            issues.append(f"verified={r3_result.get('verified')!r}")
                        if r3_result.get("pruned") != ["r1"]:
                            issues.append(
                                f"pruned={r3_result.get('pruned')!r}, expected ['r1']"
                            )
                        if r3_result.get("files") != expected_files:
                            issues.append(
                                f"files={r3_result.get('files')!r}, expected {expected_files}"
                            )
                        if r3_result.get("total_bytes") != expected_bytes:
                            issues.append(
                                f"total_bytes={r3_result.get('total_bytes')!r}, expected {expected_bytes}"
                            )
                    r3_pruned_ok = not issues
                    r3_pruned_detail = "; ".join(issues)
                except Exception as exc:
                    r3_pruned_detail = f"invalid r3 stdout JSON: {exc}; {brief_cp(cp_r3)}"
                record(
                    "retention_r3_pruned_contains_r1",
                    r3_pruned_ok,
                    r3_pruned_detail,
                )

                retention_fs_issues = []
                if (dest / "r1").exists():
                    retention_fs_issues.append("r1 was not deleted")
                if not (dest / "r2").is_dir():
                    retention_fs_issues.append("r2 was not retained")
                if not (dest / "r3").is_dir():
                    retention_fs_issues.append("r3 was not retained")
                if not hidden_dir.is_dir():
                    retention_fs_issues.append("dot-prefixed directory was deleted")
                if not note_file.is_file():
                    retention_fs_issues.append("ordinary file in dest was deleted")
                leftover = staging_entries(dest)
                if leftover:
                    retention_fs_issues.append(f"staging leftover: {leftover!r}")
                record(
                    "retention_r1_deleted_r2_r3_retained",
                    not retention_fs_issues,
                    "; ".join(retention_fs_issues),
                )
            except Exception as exc:
                record("retention_execution", False, repr(exc))

            # ----------------------------- duplicate run_id -----------------------------
            try:
                r3_dir = dest / "r3"
                before_state = tree_state(r3_dir)
                cp_dup = invoke(
                    workspace,
                    temp_dir,
                    [
                        "run",
                        "--config",
                        str(config_path),
                        "--dest",
                        str(dest),
                        "--run-id",
                        "r3",
                    ],
                )
                record(
                    "duplicate_run_id_exit_code_2",
                    cp_dup.returncode == 2,
                    brief_cp(cp_dup),
                )
                after_state = tree_state(r3_dir)
                duplicate_issues = []
                if before_state != after_state:
                    duplicate_issues.append("existing backup directory contents changed")
                leftover = staging_entries(dest)
                if leftover:
                    duplicate_issues.append(f"staging leftover: {leftover!r}")
                record(
                    "duplicate_run_id_preserves_existing_directory",
                    not duplicate_issues,
                    "; ".join(duplicate_issues),
                )
            except Exception as exc:
                record("duplicate_run_id_execution", False, repr(exc))

            # ----------------------------- invalid parameters/config -----------------------------
            try:
                dest_invalid_id = temp_root / "backups_invalid_id"
                cp_empty_id = invoke(
                    workspace,
                    temp_dir,
                    [
                        "run",
                        "--config",
                        str(config_path),
                        "--dest",
                        str(dest_invalid_id),
                        "--run-id",
                        "",
                    ],
                )
                invalid_id_issues = []
                if cp_empty_id.returncode != 2:
                    invalid_id_issues.append(brief_cp(cp_empty_id))
                leftover = staging_entries(dest_invalid_id)
                if leftover:
                    invalid_id_issues.append(f"staging leftover: {leftover!r}")
                record(
                    "invalid_empty_run_id_exit_code_2",
                    not invalid_id_issues,
                    "; ".join(invalid_id_issues),
                )
            except Exception as exc:
                record("invalid_empty_run_id_execution", False, repr(exc))

            try:
                dest_bad_config = temp_root / "backups_bad_config"
                cp_bad_config = invoke(
                    workspace,
                    temp_dir,
                    [
                        "run",
                        "--config",
                        str(temp_root / "no-such-config.json"),
                        "--dest",
                        str(dest_bad_config),
                        "--run-id",
                        "badcfg",
                    ],
                )
                bad_config_issues = []
                if cp_bad_config.returncode != 2:
                    bad_config_issues.append(brief_cp(cp_bad_config))
                if (dest_bad_config / "badcfg").exists():
                    bad_config_issues.append("final directory created for invalid config")
                leftover = staging_entries(dest_bad_config)
                if leftover:
                    bad_config_issues.append(f"staging leftover: {leftover!r}")
                record(
                    "missing_config_exit_code_2_and_no_output",
                    not bad_config_issues,
                    "; ".join(bad_config_issues),
                )
            except Exception as exc:
                record("missing_config_execution", False, repr(exc))

            # ----------------------------- lexicographic prune ordering -----------------------------
            try:
                dest_lex = temp_root / "backups_lexicographic"
                lex_runs = ("run-2", "run-1", "run-10")
                lex_exit_issues = []
                for run_id in lex_runs:
                    cp_lex = invoke(
                        workspace,
                        temp_dir,
                        [
                            "run",
                            "--config",
                            str(config_path),
                            "--dest",
                            str(dest_lex),
                            "--run-id",
                            run_id,
                        ],
                    )
                    if cp_lex.returncode != 0:
                        lex_exit_issues.append(f"{run_id}: {brief_cp(cp_lex)}")
                record(
                    "prune_lexicographic_runs_succeed",
                    not lex_exit_issues,
                    "; ".join(lex_exit_issues),
                )

                cp_last = invoke(
                    workspace,
                    temp_dir,
                    [
                        "verify-run",
                        "--dest",
                        str(dest_lex),
                        "--run-id",
                        "run-10",
                    ],
                )
                # verify-run is used here only as a lightweight existence/validity probe;
                # the key lexicographic assertion is the directory set below.
                lex_issues = []
                if not (dest_lex / "run-2").is_dir():
                    lex_issues.append("run-2 should be retained lexicographically")
                if not (dest_lex / "run-10").is_dir():
                    lex_issues.append("run-10 should be retained lexicographically")
                if (dest_lex / "run-1").exists():
                    lex_issues.append("run-1 should have been pruned lexicographically")
                record(
                    "prune_uses_lexicographic_run_id_order",
                    not lex_issues,
                    "; ".join(lex_issues),
                )
                _ = cp_last
            except Exception as exc:
                record("prune_lexicographic_execution", False, repr(exc))

            # ----------------------------- sorted multiple pruned list -----------------------------
            try:
                dest_sort = temp_root / "backups_sorted_pruned"
                dest_sort.mkdir(parents=True, exist_ok=True)
                (dest_sort / "b").mkdir()
                (dest_sort / "a").mkdir()
                hidden_sort = dest_sort / ".hidden"
                hidden_sort.mkdir()
                note_sort = dest_sort / "note.txt"
                note_sort.write_text("ignore", encoding="utf-8")

                cp_sort = invoke(
                    workspace,
                    temp_dir,
                    [
                        "run",
                        "--config",
                        str(retention_one_config_path),
                        "--dest",
                        str(dest_sort),
                        "--run-id",
                        "c",
                    ],
                )
                sort_issues = []
                if cp_sort.returncode != 0:
                    sort_issues.append(brief_cp(cp_sort))
                try:
                    sort_result = parse_stdout_json(cp_sort)
                    if sort_result.get("pruned") != ["a", "b"]:
                        sort_issues.append(
                            f"pruned={sort_result.get('pruned')!r}, expected ['a', 'b']"
                        )
                except Exception as exc:
                    sort_issues.append(f"invalid stdout JSON: {exc}")

                if (dest_sort / "a").exists() or (dest_sort / "b").exists():
                    sort_issues.append("retention=1 did not prune a and b")
                if not (dest_sort / "c").is_dir():
                    sort_issues.append("current run directory c is missing")
                if not hidden_sort.is_dir():
                    sort_issues.append("dot-prefixed directory was removed")
                if not note_sort.is_file():
                    sort_issues.append("non-directory file was removed")
                record(
                    "prune_pruned_list_sorted_and_only_non_dot_directories",
                    not sort_issues,
                    "; ".join(sort_issues),
                )
            except Exception as exc:
                record("prune_sorted_multiple_execution", False, repr(exc))

    except Exception as exc:
        record("check_harness_execution", False, repr(exc))


try:
    main()
except Exception as fatal_exc:
    record("fatal_unhandled_exception", False, repr(fatal_exc))

all_passed = bool(checks) and all(item["pass"] for item in checks) and not failures
output = {
    "pass": all_passed,
    "checks": checks,
    "failures": failures,
}
print(json.dumps(output, ensure_ascii=False, separators=(",", ":")))
sys.exit(0 if all_passed else 1)
