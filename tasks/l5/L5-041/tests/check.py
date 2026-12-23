import sys
import os
import re
import json
import hashlib
import shutil
import tempfile
import subprocess
from pathlib import Path

WORKSPACE = None
CHECKS = []
FAILURES = []

REPORT_TOP_KEYS = {
    "accepted", "components", "issues", "summary"
}
COMPONENT_KEYS = {
    "component", "version", "artifact_count", "total_bytes", "status"
}
ISSUE_KEYS = {"code", "component", "detail"}
REPORT_SUMMARY_KEYS = {
    "component_count", "artifact_count", "total_bytes",
    "issue_count", "accepted_count"
}
DELIVERY_TOP_KEYS = {"files", "bundle_sha256", "summary"}
DELIVERY_FILE_KEYS = {"path", "sha256", "size"}
DELIVERY_SUMMARY_KEYS = {"component_count", "file_count", "total_bytes"}
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def add_check(name, condition, detail=""):
    ok = bool(condition)
    CHECKS.append({"name": name, "pass": ok})
    if not ok:
        message = name if not detail else f"{name}: {detail}"
        FAILURES.append(message)


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def write_file(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode("utf-8")
    path.write_bytes(data)


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    path.write_text(text, encoding="utf-8")


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def snapshot_tree(root):
    root = Path(root)
    if not root.exists() or not root.is_dir():
        return None
    result = {}
    for base, dirs, files in os.walk(root):
        dirs.sort()
        files.sort()
        for name in files:
            full = Path(base) / name
            rel = full.relative_to(root).as_posix()
            try:
                result[rel] = full.read_bytes()
            except OSError:
                result[rel] = b""
    return result


def is_safe_relative_path(value):
    if not isinstance(value, str) or not value:
        return False
    if value.startswith("/"):
        return False
    parts = value.split("/")
    if ".." in parts:
        return False
    return True


def is_nonneg_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def is_hex_sha256(value):
    return isinstance(value, str) and SHA256_RE.fullmatch(value) is not None


def run_cli(deliverables, out_dir):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(WORKSPACE)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    cmd = [
        sys.executable,
        "-B",
        "-m",
        "acceptance_kit",
        "verify",
        "--deliverables",
        str(deliverables),
        "--out",
        str(out_dir),
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(WORKSPACE),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=60,
    )
    return {
        "returncode": proc.returncode,
        "stdout": proc.stdout.decode("utf-8", errors="replace"),
        "stderr": proc.stderr.decode("utf-8", errors="replace"),
    }


def write_component(deliverables, name, version, artifact_specs,
                    passed, failed, log_rel, log_text, depends_on=None):
    comp_dir = Path(deliverables) / name
    comp_dir.mkdir(parents=True, exist_ok=True)

    artifacts_manifest = []
    artifact_map = {}
    for rel_path, content, required in artifact_specs:
        full = comp_dir / rel_path
        write_file(full, content)
        digest = sha256_bytes(content)
        artifact_map[rel_path] = content
        artifacts_manifest.append({
            "path": rel_path,
            "required": bool(required),
            "sha256": digest,
        })

    write_file(comp_dir / log_rel, log_text)

    manifest = {
        "component": name,
        "version": version,
        "artifacts": artifacts_manifest,
        "tests": {
            "passed": passed,
            "failed": failed,
            "log": log_rel,
        },
    }
    if depends_on is not None:
        manifest["depends_on"] = depends_on

    write_json(comp_dir / "manifest.json", manifest)
    return {
        "version": version,
        "artifacts": artifact_map,
        "log": log_rel,
        "passed": passed,
        "failed": failed,
    }


def build_valid_deliverables(deliverables):
    deliverables = Path(deliverables)
    infos = {}

    billing_artifacts = [
        ("bin/billing.bin", b"BILLING\x00binary payload 1.9.0\n", True),
        ("data/rates.json", b'{"currency":"CNY","rate":1.2}\n', True),
        ("docs/notes.txt", b"optional billing notes\n", False),
    ]
    infos["billing"] = write_component(
        deliverables,
        "billing",
        "1.9.0",
        billing_artifacts,
        12,
        0,
        "logs/test.log",
        "running billing tests\nRESULT: PASS\nall good\n",
        depends_on=None,
    )

    inventory_artifacts = [
        ("lib/inventory.py", b"def count():\n    return 42\n", True),
        ("assets/schema.json", b'{"schema":"inventory"}\n', True),
    ]
    infos["inventory"] = write_component(
        deliverables,
        "inventory",
        "1.4.0",
        inventory_artifacts,
        8,
        0,
        "logs/test.log",
        "running inventory tests\nRESULT: PASS\n",
        depends_on=[
            {
                "component": "billing",
                "constraint": ">=1.2.3,<1.10.0,=1.9.0",
            }
        ],
    )

    gateway_artifacts = [
        ("bin/gateway", b"#!/bin/sh\necho gateway\n", True),
        ("conf/gateway.json", b'{"port":8080}\n', True),
    ]
    infos["gateway"] = write_component(
        deliverables,
        "gateway",
        "2.0.0",
        gateway_artifacts,
        5,
        0,
        "logs/test.log",
        "running gateway tests\nRESULT: PASS\n",
        depends_on=None,
    )

    return infos


def edit_component_manifest(deliverables, component, editor):
    path = Path(deliverables) / component / "manifest.json"
    manifest = load_json(path)
    editor(manifest)
    write_json(path, manifest)


def expected_artifact_map(infos, exclude=None):
    exclude = set(exclude or [])
    result = {}
    for component, info in infos.items():
        for rel_path, data in info["artifacts"].items():
            full_rel = f"{component}/{rel_path}"
            if full_rel not in exclude:
                result[full_rel] = data
    return result


def validate_report_contract(prefix, report):
    if not isinstance(report, dict):
        add_check(f"{prefix}.report_is_object", False, "report is not a JSON object")
        return False

    add_check(
        f"{prefix}.report_top_keys",
        set(report.keys()) == REPORT_TOP_KEYS,
        f"keys={sorted(report.keys())}",
    )

    accepted = report.get("accepted")
    add_check(
        f"{prefix}.report_accepted_bool",
        isinstance(accepted, bool),
        f"type={type(accepted).__name__}",
    )

    components = report.get("components")
    component_fields_ok = True
    component_names = []
    statuses = []
    comp_artifact_sum = 0
    comp_bytes_sum = 0
    component_counts_valid = True

    if not isinstance(components, list):
        add_check(f"{prefix}.components_is_list", False, "components is not a list")
        component_fields_ok = False
        component_counts_valid = False
    else:
        for idx, item in enumerate(components):
            if not isinstance(item, dict):
                component_fields_ok = False
                continue
            if set(item.keys()) != COMPONENT_KEYS:
                component_fields_ok = False
            comp_name = item.get("component")
            version = item.get("version")
            art_count = item.get("artifact_count")
            total_bytes = item.get("total_bytes")
            status = item.get("status")
            if not isinstance(comp_name, str) or not comp_name:
                component_fields_ok = False
            if not isinstance(version, str):
                component_fields_ok = False
            if not is_nonneg_int(art_count):
                component_fields_ok = False
                component_counts_valid = False
            if not is_nonneg_int(total_bytes):
                component_fields_ok = False
                component_counts_valid = False
            if status not in ("accepted", "rejected"):
                component_fields_ok = False
            if isinstance(comp_name, str):
                component_names.append(comp_name)
            if isinstance(status, str):
                statuses.append(status)
            if is_nonneg_int(art_count):
                comp_artifact_sum += art_count
            if is_nonneg_int(total_bytes):
                comp_bytes_sum += total_bytes

        add_check(
            f"{prefix}.component_entries_valid",
            component_fields_ok,
            "component entry shape or types invalid",
        )
        add_check(
            f"{prefix}.components_sorted",
            all(isinstance(x, str) for x in component_names)
            and component_names == sorted(component_names),
            f"component_names={component_names}",
        )

    issues = report.get("issues")
    issues_fields_ok = True
    issue_tuples = []
    if not isinstance(issues, list):
        add_check(f"{prefix}.issues_is_list", False, "issues is not a list")
        issues_fields_ok = False
    else:
        for item in issues:
            if not isinstance(item, dict):
                issues_fields_ok = False
                continue
            if set(item.keys()) != ISSUE_KEYS:
                issues_fields_ok = False
            code = item.get("code")
            comp = item.get("component")
            detail = item.get("detail")
            if not isinstance(code, str):
                issues_fields_ok = False
            if not isinstance(comp, str):
                issues_fields_ok = False
            if not isinstance(detail, str):
                issues_fields_ok = False
            if isinstance(code, str) and isinstance(comp, str) and isinstance(detail, str):
                issue_tuples.append((code, comp, detail))
        add_check(
            f"{prefix}.issue_entries_valid",
            issues_fields_ok,
            "issue entry shape or types invalid",
        )
        add_check(
            f"{prefix}.issues_sorted",
            len(issue_tuples) == len(issues) and issue_tuples == sorted(issue_tuples),
            "issues are not sorted by code/component/detail",
        )

    summary = report.get("summary")
    summary_ok = isinstance(summary, dict)
    if summary_ok:
        add_check(
            f"{prefix}.summary_keys",
            set(summary.keys()) == REPORT_SUMMARY_KEYS,
            f"keys={sorted(summary.keys())}",
        )
        for key in REPORT_SUMMARY_KEYS:
            if not is_nonneg_int(summary.get(key)):
                summary_ok = False
        add_check(
            f"{prefix}.summary_values_nonnegative_ints",
            summary_ok,
            "summary contains non-integer or negative values",
        )
    else:
        add_check(f"{prefix}.summary_is_object", False, "summary is not an object")

    if isinstance(components, list) and isinstance(issues, list) and isinstance(summary, dict) and summary_ok:
        expected_accepted_count = sum(1 for s in statuses if s == "accepted")
        add_check(
            f"{prefix}.summary_component_count",
            summary.get("component_count") == len(components),
            f"summary={summary.get('component_count')} actual={len(components)}",
        )
        add_check(
            f"{prefix}.summary_issue_count",
            summary.get("issue_count") == len(issues),
            f"summary={summary.get('issue_count')} actual={len(issues)}",
        )
        add_check(
            f"{prefix}.summary_accepted_count",
            summary.get("accepted_count") == expected_accepted_count,
            f"summary={summary.get('accepted_count')} actual={expected_accepted_count}",
        )
        add_check(
            f"{prefix}.summary_artifact_count",
            component_counts_valid and summary.get("artifact_count") == comp_artifact_sum,
            f"summary={summary.get('artifact_count')} sum={comp_artifact_sum}",
        )
        add_check(
            f"{prefix}.summary_total_bytes",
            component_counts_valid and summary.get("total_bytes") == comp_bytes_sum,
            f"summary={summary.get('total_bytes')} sum={comp_bytes_sum}",
        )

    if isinstance(accepted, bool) and isinstance(issues, list):
        add_check(
            f"{prefix}.accepted_matches_issues",
            accepted == (len(issues) == 0),
            f"accepted={accepted}, issue_count={len(issues)}",
        )

    return True


def validate_delivery_manifest(prefix, out_dir, expected_artifacts, component_count):
    out_dir = Path(out_dir)
    dm_path = out_dir / "DELIVERY_MANIFEST.json"
    if not dm_path.is_file():
        add_check(f"{prefix}.delivery_manifest_exists", False, "missing DELIVERY_MANIFEST.json")
        return

    add_check(f"{prefix}.delivery_manifest_exists", True)
    try:
        dm = load_json(dm_path)
    except Exception as exc:
        add_check(f"{prefix}.delivery_manifest_json", False, f"{type(exc).__name__}: {exc}")
        return

    if not isinstance(dm, dict):
        add_check(f"{prefix}.delivery_manifest_object", False, "not a JSON object")
        return
    add_check(f"{prefix}.delivery_manifest_object", True)

    add_check(
        f"{prefix}.delivery_top_keys",
        set(dm.keys()) == DELIVERY_TOP_KEYS,
        f"keys={sorted(dm.keys())}",
    )

    files = dm.get("files")
    if not isinstance(files, list):
        add_check(f"{prefix}.delivery_files_list", False, "files is not a list")
        return
    add_check(f"{prefix}.delivery_files_list", True)

    paths = []
    entries_ok = True
    hashes_shape_ok = True
    actual_files_ok = True
    sizes_sum = 0
    sizes_valid = True

    for entry in files:
        if not isinstance(entry, dict):
            entries_ok = False
            continue
        if set(entry.keys()) != DELIVERY_FILE_KEYS:
            entries_ok = False
        rel_path = entry.get("path")
        digest = entry.get("sha256")
        size = entry.get("size")

        if not isinstance(rel_path, str):
            entries_ok = False
        else:
            paths.append(rel_path)
            if not is_safe_relative_path(rel_path):
                entries_ok = False
        if not is_hex_sha256(digest):
            hashes_shape_ok = False
        if not is_nonneg_int(size):
            entries_ok = False
            sizes_valid = False
        else:
            sizes_sum += size

        if isinstance(rel_path, str) and is_safe_relative_path(rel_path):
            actual = out_dir / rel_path
            if not actual.is_file():
                actual_files_ok = False
            else:
                try:
                    data = actual.read_bytes()
                    if isinstance(size, int) and not isinstance(size, bool) and size != len(data):
                        actual_files_ok = False
                    if isinstance(digest, str) and digest != sha256_bytes(data):
                        actual_files_ok = False
                except OSError:
                    actual_files_ok = False
        else:
            actual_files_ok = False

    add_check(
        f"{prefix}.delivery_entries_shape",
        entries_ok and len(paths) == len(files),
        "entries have invalid fields or paths",
    )
    add_check(
        f"{prefix}.delivery_hashes_format",
        hashes_shape_ok,
        "sha256 must be lowercase 64-character hex",
    )
    add_check(
        f"{prefix}.delivery_paths_sorted_unique",
        paths == sorted(paths) and len(paths) == len(set(paths)),
        f"paths={paths}",
    )
    add_check(
        f"{prefix}.delivery_entries_match_actual_files",
        actual_files_ok and len(paths) == len(files),
        "one or more file entries do not match actual files",
    )

    bundle = dm.get("bundle_sha256")
    if len(paths) == len(files) and all(isinstance(e, dict) for e in files):
        try:
            lines = [
                f"{entry.get('path')}:{entry.get('sha256')}"
                for entry in files
            ]
            bundle_input = "\n".join(lines).encode("utf-8")
            recalculated = hashlib.sha256(bundle_input).hexdigest()
            add_check(
                f"{prefix}.delivery_bundle_sha256",
                isinstance(bundle, str) and bundle == recalculated,
                f"declared={bundle!r} recalculated={recalculated}",
            )
        except Exception as exc:
            add_check(f"{prefix}.delivery_bundle_sha256", False, f"{type(exc).__name__}: {exc}")
    else:
        add_check(f"{prefix}.delivery_bundle_sha256", False, "files malformed")

    summary = dm.get("summary")
    if isinstance(summary, dict):
        add_check(
            f"{prefix}.delivery_summary_keys",
            set(summary.keys()) == DELIVERY_SUMMARY_KEYS,
            f"keys={sorted(summary.keys())}",
        )
        summary_types_ok = all(
            is_nonneg_int(summary.get(k)) for k in DELIVERY_SUMMARY_KEYS
        )
        add_check(
            f"{prefix}.delivery_summary_types",
            summary_types_ok,
            "delivery summary contains invalid values",
        )
        add_check(
            f"{prefix}.delivery_summary_component_count",
            summary.get("component_count") == component_count,
            f"declared={summary.get('component_count')} expected={component_count}",
        )
        add_check(
            f"{prefix}.delivery_summary_file_count",
            summary.get("file_count") == len(files),
            f"declared={summary.get('file_count')} actual={len(files)}",
        )
        add_check(
            f"{prefix}.delivery_summary_total_bytes",
            sizes_valid and summary.get("total_bytes") == sizes_sum,
            f"declared={summary.get('total_bytes')} sum={sizes_sum}",
        )
    else:
        add_check(f"{prefix}.delivery_summary_object", False, "summary is not an object")

    entry_set = set(paths)
    expected_set = set(expected_artifacts.keys())
    add_check(
        f"{prefix}.delivery_covers_all_artifacts",
        expected_set.issubset(entry_set),
        f"missing={sorted(expected_set - entry_set)}",
    )

    copied_ok = True
    for rel_path, expected_data in expected_artifacts.items():
        full = out_dir / rel_path
        if not full.is_file():
            copied_ok = False
            break
        try:
            if full.read_bytes() != expected_data:
                copied_ok = False
                break
        except OSError:
            copied_ok = False
            break
    add_check(
        f"{prefix}.artifacts_copied_with_exact_content",
        copied_ok,
        "one or more expected artifacts were not copied byte-for-byte",
    )


def issue_present(report, code, component=None):
    if not isinstance(report, dict):
        return False
    issues = report.get("issues")
    if not isinstance(issues, list):
        return False
    for item in issues:
        if not isinstance(item, dict):
            continue
        if item.get("code") != code:
            continue
        if component is None or item.get("component") == component:
            return True
    return False


def component_entry(report, component):
    if not isinstance(report, dict):
        return None
    comps = report.get("components")
    if not isinstance(comps, list):
        return None
    for item in comps:
        if isinstance(item, dict) and item.get("component") == component:
            return item
    return None


def scenario_positive_and_tamper(root):
    prefix = "positive"
    case_dir = Path(root) / "positive"
    deliverables = case_dir / "deliverables"
    out1 = case_dir / "dist1"
    out2 = case_dir / "dist2"

    infos = build_valid_deliverables(deliverables)

    result1 = run_cli(deliverables, out1)
    add_check(f"{prefix}.exit_code_zero", result1["returncode"] == 0,
              f"rc={result1['returncode']}, stderr={result1['stderr']}")

    report_path = out1 / "acceptance-report.json"
    add_check(f"{prefix}.report_exists", report_path.is_file(),
              "acceptance-report.json missing")
    report = None
    if report_path.is_file():
        try:
            report = load_json(report_path)
            add_check(f"{prefix}.report_json_parse", True)
        except Exception as exc:
            add_check(f"{prefix}.report_json_parse", False,
                      f"{type(exc).__name__}: {exc}")

    if report is not None:
        validate_report_contract(prefix, report)
        add_check(
            f"{prefix}.accepted_true",
            report.get("accepted") is True,
            f"accepted={report.get('accepted')}",
        )

        expected_names = ["billing", "gateway", "inventory"]
        actual_names = [
            c.get("component") for c in report.get("components", [])
            if isinstance(c, dict)
        ]
        add_check(
            f"{prefix}.component_order_names",
            actual_names == expected_names,
            f"actual={actual_names}",
        )

        expected_versions = {
            "billing": "1.9.0",
            "inventory": "1.4.0",
            "gateway": "2.0.0",
        }
        status_ok = True
        version_ok = True
        component_counts_ok = True
        expected_total_artifacts = 0
        expected_total_bytes = 0

        for comp_name in expected_names:
            entry = component_entry(report, comp_name)
            if not isinstance(entry, dict):
                component_counts_ok = False
                status_ok = False
                version_ok = False
                continue
            if entry.get("status") != "accepted":
                status_ok = False
            if entry.get("version") != expected_versions[comp_name]:
                version_ok = False
            comp_artifacts = infos[comp_name]["artifacts"]
            exp_count = len(comp_artifacts)
            exp_bytes = sum(len(v) for v in comp_artifacts.values())
            expected_total_artifacts += exp_count
            expected_total_bytes += exp_bytes
            if entry.get("artifact_count") != exp_count:
                component_counts_ok = False
            if entry.get("total_bytes") != exp_bytes:
                component_counts_ok = False

        add_check(f"{prefix}.all_status_accepted", status_ok)
        add_check(f"{prefix}.versions_match", version_ok)
        add_check(f"{prefix}.component_counts_and_bytes", component_counts_ok)
        add_check(f"{prefix}.issues_empty", report.get("issues") == [],
                  f"issues={report.get('issues')}")

        summary = report.get("summary")
        if isinstance(summary, dict):
            add_check(
                f"{prefix}.summary_component_count",
                summary.get("component_count") == 3,
                f"summary={summary}",
            )
            add_check(
                f"{prefix}.summary_artifact_count",
                summary.get("artifact_count") == expected_total_artifacts,
                f"summary={summary.get('artifact_count')} expected={expected_total_artifacts}",
            )
            add_check(
                f"{prefix}.summary_total_bytes",
                summary.get("total_bytes") == expected_total_bytes,
                f"summary={summary.get('total_bytes')} expected={expected_total_bytes}",
            )
            add_check(
                f"{prefix}.summary_issue_count",
                summary.get("issue_count") == 0,
                f"summary={summary.get('issue_count')}",
            )
            add_check(
                f"{prefix}.summary_accepted_count",
                summary.get("accepted_count") == 3,
                f"summary={summary.get('accepted_count')}",
            )

    expected_artifacts = expected_artifact_map(infos)
    validate_delivery_manifest(prefix, out1, expected_artifacts, 3)

    actual_snapshot = snapshot_tree(out1)
    if actual_snapshot is None:
        add_check(f"{prefix}.dist_snapshot_exists", False, "dist1 missing")
        actual_snapshot = {}
    else:
        add_check(f"{prefix}.dist_snapshot_exists", True)

    expected_dist_files = set(expected_artifacts.keys()) | {
        "acceptance-report.json",
        "DELIVERY_MANIFEST.json",
    }
    add_check(
        f"{prefix}.dist_contains_only_expected_files",
        set(actual_snapshot.keys()) == expected_dist_files,
        f"actual={sorted(actual_snapshot.keys())}, expected={sorted(expected_dist_files)}",
    )

    snapshot_after_first = snapshot_tree(out1)
    result_repeat = run_cli(deliverables, out1)
    add_check(
        f"{prefix}.repeat_same_out_exit_zero",
        result_repeat["returncode"] == 0,
        f"rc={result_repeat['returncode']}, stderr={result_repeat['stderr']}",
    )
    snapshot_after_repeat = snapshot_tree(out1)
    add_check(
        f"{prefix}.repeat_same_out_byte_identical",
        snapshot_after_first == snapshot_after_repeat,
        "output changed on repeated run in same dist",
    )

    result2 = run_cli(deliverables, out2)
    add_check(
        f"{prefix}.second_out_exit_zero",
        result2["returncode"] == 0,
        f"rc={result2['returncode']}, stderr={result2['stderr']}",
    )
    snapshot_out2 = snapshot_tree(out2)
    add_check(
        f"{prefix}.different_out_byte_identical",
        snapshot_after_first == snapshot_out2,
        "outputs from two runs are not byte-identical",
    )

    # Tamper a source artifact and rerun into the previously successful dist.
    old_success_snapshot = snapshot_tree(out1) or {}
    tampered_path = deliverables / "billing" / "bin" / "billing.bin"
    write_file(tampered_path, b"TAMPERED CONTENT\n")

    result_tamper = run_cli(deliverables, out1)
    add_check(
        f"{prefix}.tamper_exit_one",
        result_tamper["returncode"] == 1,
        f"rc={result_tamper['returncode']}, stderr={result_tamper['stderr']}",
    )

    manifest_after_tamper = out1 / "DELIVERY_MANIFEST.json"
    add_check(
        f"{prefix}.tamper_removes_stale_delivery_manifest",
        not manifest_after_tamper.exists(),
        "DELIVERY_MANIFEST.json still exists after failed rerun",
    )

    tamper_report_path = out1 / "acceptance-report.json"
    if tamper_report_path.is_file():
        try:
            tamper_report = load_json(tamper_report_path)
            add_check(f"{prefix}.tamper_report_parse", True)
            validate_report_contract(f"{prefix}.tamper", tamper_report)
            add_check(
                f"{prefix}.tamper_report_accepted_false",
                tamper_report.get("accepted") is False,
                f"accepted={tamper_report.get('accepted')}",
            )
            add_check(
                f"{prefix}.tamper_hash_mismatch_issue",
                issue_present(tamper_report, "HASH_MISMATCH", "billing"),
                f"issues={tamper_report.get('issues')}",
            )
        except Exception as exc:
            add_check(f"{prefix}.tamper_report_parse", False,
                      f"{type(exc).__name__}: {exc}")
    else:
        add_check(f"{prefix}.tamper_report_exists", False,
                  "acceptance-report.json missing after failed rerun")

    post_tamper_snapshot = snapshot_tree(out1)
    add_check(
        f"{prefix}.tamper_post_snapshot_exists",
        post_tamper_snapshot is not None,
    )
    if post_tamper_snapshot is not None:
        preserve_paths = [
            p for p in old_success_snapshot.keys()
            if p not in ("acceptance-report.json", "DELIVERY_MANIFEST.json")
        ]
        preserved = all(
            p in post_tamper_snapshot and post_tamper_snapshot[p] == old_success_snapshot[p]
            for p in preserve_paths
        )
        add_check(
            f"{prefix}.tamper_old_artifacts_not_overwritten",
            preserved,
            "previously copied artifacts were changed or removed after failed rerun",
        )
        expected_post_set = set(old_success_snapshot.keys()) - {"DELIVERY_MANIFEST.json"}
        add_check(
            f"{prefix}.tamper_no_new_files_besides_report",
            set(post_tamper_snapshot.keys()) == expected_post_set,
            f"actual={sorted(post_tamper_snapshot.keys())}, "
            f"expected={sorted(expected_post_set)}",
        )


def scenario_optional_missing(root):
    prefix = "optional_missing"
    case_dir = Path(root) / "optional_missing"
    deliverables = case_dir / "deliverables"
    out_dir = case_dir / "dist"

    infos = build_valid_deliverables(deliverables)
    optional_rel = "docs/notes.txt"
    (deliverables / "billing" / optional_rel).unlink()

    result = run_cli(deliverables, out_dir)
    add_check(
        f"{prefix}.exit_zero",
        result["returncode"] == 0,
        f"rc={result['returncode']}, stderr={result['stderr']}",
    )

    report_path = out_dir / "acceptance-report.json"
    add_check(f"{prefix}.report_exists", report_path.is_file())
    report = None
    if report_path.is_file():
        try:
            report = load_json(report_path)
            add_check(f"{prefix}.report_parse", True)
        except Exception as exc:
            add_check(f"{prefix}.report_parse", False,
                      f"{type(exc).__name__}: {exc}")

    if report is not None:
        validate_report_contract(prefix, report)
        add_check(
            f"{prefix}.accepted_true",
            report.get("accepted") is True,
            f"accepted={report.get('accepted')}",
        )
        add_check(
            f"{prefix}.no_issues",
            report.get("issues") == [],
            f"issues={report.get('issues')}",
        )
        billing_entry = component_entry(report, "billing")
        if isinstance(billing_entry, dict):
            expected_billing_count = len(infos["billing"]["artifacts"]) - 1
            expected_billing_bytes = (
                sum(len(v) for v in infos["billing"]["artifacts"].values())
                - len(infos["billing"]["artifacts"][optional_rel])
            )
            add_check(
                f"{prefix}.billing_excludes_missing_optional_count",
                billing_entry.get("artifact_count") == expected_billing_count,
                f"actual={billing_entry.get('artifact_count')} "
                f"expected={expected_billing_count}",
            )
            add_check(
                f"{prefix}.billing_excludes_missing_optional_bytes",
                billing_entry.get("total_bytes") == expected_billing_bytes,
                f"actual={billing_entry.get('total_bytes')} "
                f"expected={expected_billing_bytes}",
            )
        else:
            add_check(f"{prefix}.billing_entry_present", False, "billing missing")

        summary = report.get("summary")
        if isinstance(summary, dict):
            expected_total_count = sum(len(v["artifacts"]) for v in infos.values()) - 1
            expected_total_bytes = (
                sum(len(data) for info in infos.values()
                    for data in info["artifacts"].values())
                - len(infos["billing"]["artifacts"][optional_rel])
            )
            add_check(
                f"{prefix}.summary_excludes_missing_optional",
                summary.get("artifact_count") == expected_total_count
                and summary.get("total_bytes") == expected_total_bytes,
                f"summary={summary}, expected_count={expected_total_count}, "
                f"expected_bytes={expected_total_bytes}",
            )

    excluded_full = f"billing/{optional_rel}"
    expected_artifacts = expected_artifact_map(infos, exclude=[excluded_full])
    validate_delivery_manifest(prefix, out_dir, expected_artifacts, 3)
    add_check(
        f"{prefix}.missing_optional_not_copied",
        not (out_dir / excluded_full).exists(),
        f"{excluded_full} should not exist in dist",
    )
    snap = snapshot_tree(out_dir) or {}
    expected_dist_files = set(expected_artifacts.keys()) | {
        "acceptance-report.json",
        "DELIVERY_MANIFEST.json",
    }
    add_check(
        f"{prefix}.dist_file_set",
        set(snap.keys()) == expected_dist_files,
        f"actual={sorted(snap.keys())}, expected={sorted(expected_dist_files)}",
    )


def assert_fresh_semantic_failure(prefix, root, mutate, expected_code, expected_component):
    case_dir = Path(root) / prefix
    deliverables = case_dir / "deliverables"
    out_dir = case_dir / "dist"

    build_valid_deliverables(deliverables)
    mutate(deliverables)

    result = run_cli(deliverables, out_dir)
    add_check(
        f"{prefix}.exit_one",
        result["returncode"] == 1,
        f"rc={result['returncode']}, stderr={result['stderr']}",
    )

    report_path = out_dir / "acceptance-report.json"
    add_check(f"{prefix}.report_exists", report_path.is_file())
    report = None
    if report_path.is_file():
        try:
            report = load_json(report_path)
            add_check(f"{prefix}.report_parse", True)
        except Exception as exc:
            add_check(f"{prefix}.report_parse", False,
                      f"{type(exc).__name__}: {exc}")

    if report is not None:
        validate_report_contract(prefix, report)
        add_check(
            f"{prefix}.accepted_false",
            report.get("accepted") is False,
            f"accepted={report.get('accepted')}",
        )
        add_check(
            f"{prefix}.issue_{expected_code}",
            issue_present(report, expected_code, expected_component),
            f"issues={report.get('issues')}",
        )

    add_check(
        f"{prefix}.no_delivery_manifest",
        not (out_dir / "DELIVERY_MANIFEST.json").exists(),
    )
    snap = snapshot_tree(out_dir)
    add_check(
        f"{prefix}.only_report_written",
        snap is not None and set(snap.keys()) == {"acceptance-report.json"},
        f"files={sorted(snap.keys()) if snap is not None else None}",
    )


def scenario_semantic_failures(root):
    def remove_required(deliv):
        (Path(deliv) / "billing" / "data" / "rates.json").unlink()

    assert_fresh_semantic_failure(
        "missing_required_artifact", root, remove_required,
        "MISSING_ARTIFACT", "billing",
    )

    def invalid_log(deliv):
        write_file(
            Path(deliv) / "billing" / "logs" / "test.log",
            "running tests\nRESULT: FAIL\n",
        )

    assert_fresh_semantic_failure(
        "invalid_test_log", root, invalid_log,
        "INVALID_TEST_LOG", "billing",
    )

    def unsatisfied_version(deliv):
        def editor(manifest):
            for dep in manifest.get("depends_on", []):
                if isinstance(dep, dict) and dep.get("component") == "billing":
                    dep["constraint"] = ">=1.0.0,=1.2.3"
        edit_component_manifest(deliv, "inventory", editor)

    assert_fresh_semantic_failure(
        "version_unsatisfied", root, unsatisfied_version,
        "VERSION_UNSATISFIED", "inventory",
    )

    def failed_tests(deliv):
        def editor(manifest):
            manifest["tests"]["failed"] = 1
        edit_component_manifest(deliv, "billing", editor)

    assert_fresh_semantic_failure(
        "test_failed", root, failed_tests,
        "TEST_FAILED", "billing",
    )

    def missing_test_log(deliv):
        (Path(deliv) / "inventory" / "logs" / "test.log").unlink()

    assert_fresh_semantic_failure(
        "missing_test_log", root, missing_test_log,
        "MISSING_TEST_LOG", "inventory",
    )

    def missing_dependency(deliv):
        def editor(manifest):
            deps = manifest.setdefault("depends_on", [])
            deps.append({
                "component": "not-installed",
                "constraint": ">=1.0.0",
            })
        edit_component_manifest(deliv, "inventory", editor)

    assert_fresh_semantic_failure(
        "missing_dependency", root, missing_dependency,
        "MISSING_DEPENDENCY", "inventory",
    )


def make_dist_sentinel(out_dir):
    write_file(out_dir / "keep.txt", b"keep\n")
    write_file(out_dir / "nested" / "old.bin", b"old-binary")
    write_file(out_dir / "acceptance-report.json", b"old-report")
    write_file(out_dir / "DELIVERY_MANIFEST.json", b"old-manifest")


def assert_invalid_input_case(prefix, root, mutate, existing_out=False):
    case_dir = Path(root) / prefix
    deliverables = case_dir / "deliverables"
    out_dir = case_dir / "dist"

    build_valid_deliverables(deliverables)
    mutate(deliverables)

    before = None
    if existing_out:
        make_dist_sentinel(out_dir)
        before = snapshot_tree(out_dir)

    result = run_cli(deliverables, out_dir)
    add_check(
        f"{prefix}.exit_two",
        result["returncode"] == 2,
        f"rc={result['returncode']}, stderr={result['stderr']}",
    )
    add_check(
        f"{prefix}.stderr_invalid_prefix",
        result["stderr"].startswith("INVALID_INPUT:"),
        f"stderr={result['stderr'][:200]!r}",
    )

    if existing_out:
        after = snapshot_tree(out_dir)
        add_check(
            f"{prefix}.dist_unchanged",
            after == before,
            "existing dist was modified on invalid input",
        )
    else:
        add_check(
            f"{prefix}.dist_not_created",
            not out_dir.exists(),
            "dist was created on invalid input",
        )


def scenario_invalid_inputs(root):
    def duplicate_component(deliv):
        src = Path(deliv) / "billing"
        dst = Path(deliv) / "billing_copy"
        shutil.copytree(src, dst)

    assert_invalid_input_case(
        "invalid_duplicate_component", root, duplicate_component,
        existing_out=True,
    )

    def dotdot_artifact_path(deliv):
        def editor(manifest):
            manifest["artifacts"][0]["path"] = "../escape.bin"
        edit_component_manifest(deliv, "billing", editor)

    assert_invalid_input_case(
        "invalid_dotdot_path", root, dotdot_artifact_path,
        existing_out=False,
    )

    def undeclared_file(deliv):
        write_file(Path(deliv) / "billing" / "extra-undeclared.txt", b"extra\n")

    assert_invalid_input_case(
        "invalid_undeclared_file", root, undeclared_file,
        existing_out=False,
    )

    def invalid_version(deliv):
        def editor(manifest):
            manifest["version"] = "1.2"
        edit_component_manifest(deliv, "billing", editor)

    assert_invalid_input_case(
        "invalid_version_format", root, invalid_version,
        existing_out=False,
    )

    def absolute_log_path(deliv):
        def editor(manifest):
            manifest["tests"]["log"] = "/tmp/absolute-test.log"
        edit_component_manifest(deliv, "inventory", editor)

    assert_invalid_input_case(
        "invalid_absolute_log_path", root, absolute_log_path,
        existing_out=False,
    )

    def malformed_json(deliv):
        (Path(deliv) / "gateway" / "manifest.json").write_text(
            "{", encoding="utf-8"
        )

    assert_invalid_input_case(
        "invalid_malformed_json", root, malformed_json,
        existing_out=False,
    )

    def uppercase_hash(deliv):
        def editor(manifest):
            manifest["artifacts"][0]["sha256"] = "A" * 64
        edit_component_manifest(deliv, "billing", editor)

    assert_invalid_input_case(
        "invalid_uppercase_hash", root, uppercase_hash,
        existing_out=False,
    )


def run_scenario(name, fn, root):
    try:
        fn(root)
    except Exception as exc:
        add_check(
            f"{name}.unexpected_exception",
            False,
            f"{type(exc).__name__}: {exc}",
        )


def main():
    global WORKSPACE

    if len(sys.argv) != 2:
        add_check("arguments", False, "usage: python3 check.py <workspace_dir>")
        print(json.dumps({
            "pass": False,
            "checks": CHECKS,
            "failures": FAILURES,
        }, ensure_ascii=False))
        return 1

    WORKSPACE = Path(sys.argv[1]).resolve()
    add_check(
        "workspace_exists",
        WORKSPACE.is_dir(),
        f"workspace not found: {WORKSPACE}",
    )
    if not WORKSPACE.is_dir():
        print(json.dumps({
            "pass": False,
            "checks": CHECKS,
            "failures": FAILURES,
        }, ensure_ascii=False))
        return 1

    try:
        with tempfile.TemporaryDirectory(prefix="acceptance-kit-check-") as tmp:
            root = Path(tmp)

            run_scenario(
                "positive_and_tamper",
                scenario_positive_and_tamper,
                root,
            )
            run_scenario(
                "optional_missing",
                scenario_optional_missing,
                root,
            )
            run_scenario(
                "semantic_failures",
                scenario_semantic_failures,
                root,
            )
            run_scenario(
                "invalid_inputs",
                scenario_invalid_inputs,
                root,
            )
    except Exception as exc:
        add_check(
            "global_unexpected_exception",
            False,
            f"{type(exc).__name__}: {exc}",
        )

    passed = all(item["pass"] for item in CHECKS) and not FAILURES
    result = {
        "pass": passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
