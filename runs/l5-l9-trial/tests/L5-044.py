#!/usr/bin/env python3
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def require_eq(actual, expected, label):
    if actual != expected:
        raise AssertionError(f"{label}: expected {expected!r}, got {actual!r}")


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def read_json_file(path):
    return json.loads(path.read_bytes().decode("utf-8"))


def default_patch(repo, path):
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        f"@@ -1 +1 @@\n"
        f"-old {repo} {path}\n"
        f"+new {repo} {path}\n"
    ).encode("utf-8")


def write_fixture(root, repos, coordination):
    root = Path(root)
    changes = root / "changes"
    changes.mkdir(parents=True, exist_ok=True)

    coord_path = root / "coordination.json"
    if isinstance(coordination, (bytes, bytearray)):
        coord_path.write_bytes(bytes(coordination))
    elif isinstance(coordination, str):
        coord_path.write_bytes(coordination.encode("utf-8"))
    else:
        coord_path.write_text(
            json.dumps(coordination, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    for repo_name, spec in repos.items():
        repo_dir = changes / repo_name
        repo_dir.mkdir(parents=True, exist_ok=True)

        summary_files = []
        for item in spec["files"]:
            patch_file = item["patch_file"]
            patch_path = repo_dir / patch_file
            patch_path.parent.mkdir(parents=True, exist_ok=True)
            content = item.get("content")
            if content is None:
                content = default_patch(repo_name, item["path"])
            elif isinstance(content, str):
                content = content.encode("utf-8")
            patch_path.write_bytes(content)
            summary_files.append(
                {
                    "path": item["path"],
                    "added": item["added"],
                    "removed": item["removed"],
                    "patch_file": patch_file,
                }
            )

        summary = {
            "repo": spec.get("repo_override", repo_name),
            "base_commit": spec["base_commit"],
            "target_commit": spec["target_commit"],
            "files": summary_files,
            "checks": spec["checks"],
        }
        (repo_dir / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    return changes, coord_path


def run_build(workspace, changes, coordination, out_dir, timeout=20):
    env = os.environ.copy()
    old_pythonpath = env.get("PYTHONPATH")
    workspace_str = str(workspace)
    env["PYTHONPATH"] = (
        workspace_str
        if not old_pythonpath
        else workspace_str + os.pathsep + old_pythonpath
    )
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    cmd = [
        sys.executable,
        "-m",
        "change_bundle",
        "build",
        "--input",
        str(changes),
        "--coordination",
        str(coordination),
        "--out",
        str(out_dir),
    ]
    return subprocess.run(
        cmd,
        cwd=str(workspace),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )


def snapshot_tree(root):
    root = Path(root)
    dirs = []
    files = {}
    if not root.exists():
        return {"exists": False, "dirs": [], "files": {}}
    if not root.is_dir():
        return {
            "exists": True,
            "dirs": [],
            "files": {".": root.read_bytes()},
        }

    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        rel_dir = current.relative_to(root)
        if rel_dir != Path("."):
            dirs.append(rel_dir.as_posix())
        for filename in filenames:
            file_path = current / filename
            rel_file = file_path.relative_to(root).as_posix()
            files[rel_file] = file_path.read_bytes()

    return {
        "exists": True,
        "dirs": sorted(dirs),
        "files": dict(sorted(files.items())),
    }


def validate_blocked_delivery(out_dir, expected_codes, conflict_path=None):
    out_dir = Path(out_dir)
    tree = snapshot_tree(out_dir)
    require(tree["exists"], f"delivery was not created: {out_dir}")
    require_eq(
        set(tree["files"].keys()),
        {"acceptance-report.json"},
        "blocked delivery files",
    )

    report = json.loads(tree["files"]["acceptance-report.json"].decode("utf-8"))
    for key in ("accepted", "issues", "shared_paths_used", "totals"):
        require(key in report, f"acceptance-report missing field {key}")
    require(report["accepted"] is False, "accepted must be false for blocked build")
    require(isinstance(report["issues"], list), "issues must be a list")
    require(len(report["issues"]) > 0, "issues must not be empty")

    codes = set()
    sort_keys = []
    conflict_paths = set()
    for issue in report["issues"]:
        require(isinstance(issue, dict), "each issue must be an object")
        for key in ("code", "repo", "path", "detail"):
            require(key in issue, f"issue missing field {key}")
            require(
                isinstance(issue[key], str),
                f"issue field {key} must be a string, got {type(issue[key]).__name__}",
            )
        codes.add(issue["code"])
        sort_keys.append(
            (issue["code"], issue["repo"], issue["path"], issue["detail"])
        )
        if issue["code"] == "OVERLAP_CONFLICT":
            conflict_paths.add(issue["path"])

    require_eq(sort_keys, sorted(sort_keys), "issues sort order")
    require(
        expected_codes.issubset(codes),
        f"missing expected issue codes {expected_codes - codes}; got {codes}",
    )
    if conflict_path is not None:
        require(
            conflict_path in conflict_paths,
            f"OVERLAP_CONFLICT issue path {conflict_path!r} not found in {conflict_paths}",
        )

    shared_used = report["shared_paths_used"]
    require(isinstance(shared_used, list), "shared_paths_used must be a list")
    require_eq(shared_used, sorted(shared_used), "shared_paths_used sort order")


def validate_not_modified(before, after, label):
    require(before["exists"] == after["exists"], f"{label}: existence changed")
    require_eq(after["dirs"], before["dirs"], f"{label}: directories changed")
    require_eq(after["files"], before["files"], f"{label}: files changed")


class Runner:
    def __init__(self, workspace):
        self.workspace = workspace
        self.checks = []
        self.failures = []

    def run_check(self, name, fn):
        try:
            fn()
            self.checks.append({"name": name, "pass": True})
        except Exception as exc:
            self.checks.append({"name": name, "pass": False})
            self.failures.append(f"{name}: {type(exc).__name__}: {exc}")


def positive_three_repo_test(workspace):
    with tempfile.TemporaryDirectory(prefix="cb-positive-") as tmp:
        root = Path(tmp)

        repos = {
            "repo-a": {
                "base_commit": "base-a",
                "target_commit": "target-a",
                "files": [
                    {
                        "path": "shared/z.txt",
                        "added": 2,
                        "removed": 1,
                        "patch_file": "patches/z.patch",
                    },
                    {
                        "path": "a/one.py",
                        "added": 3,
                        "removed": 0,
                        "patch_file": "patches/one.patch",
                    },
                ],
                "checks": [
                    {"name": "tests", "status": "passed"},
                    {"name": "lint", "status": "passed"},
                ],
            },
            "repo-b": {
                "base_commit": "base-b",
                "target_commit": "target-b",
                "files": [
                    {
                        "path": "shared/z.txt",
                        "added": 1,
                        "removed": 1,
                        "patch_file": "patches/b-z.patch",
                    },
                    {
                        "path": "shared/a.txt",
                        "added": 4,
                        "removed": 2,
                        "patch_file": "patches/a.patch",
                    },
                ],
                "checks": [
                    {"name": "tests", "status": "passed"},
                    {"name": "lint", "status": "passed"},
                ],
            },
            "repo-c": {
                "base_commit": "base-c",
                "target_commit": "target-c",
                "files": [
                    {
                        "path": "src/only.py",
                        "added": 5,
                        "removed": 1,
                        "patch_file": "patches/only.patch",
                    },
                    {
                        "path": "docs/readme.md",
                        "added": 2,
                        "removed": 0,
                        "patch_file": "patches/readme.patch",
                    },
                ],
                "checks": [
                    {"name": "tests", "status": "passed"},
                    {"name": "lint", "status": "passed"},
                ],
            },
        }

        coordination = {
            "base_commits": {
                "repo-a": "base-a",
                "repo-b": "base-b",
                "repo-c": "base-c",
            },
            "required_checks": ["tests", "lint"],
            "shared_paths": [
                "shared/z.txt",
                "shared/a.txt",
                "unused/shared.txt",
            ],
        }

        changes, coord_path = write_fixture(root, repos, coordination)
        out_dir = root / "delivery"

        result = run_build(workspace, changes, coord_path, out_dir)
        stderr_text = result.stderr.decode("utf-8", "replace")
        require_eq(
            result.returncode,
            0,
            f"build exit code (stderr={stderr_text!r})",
        )

        expected_files = {
            "all-changes.diff",
            "change-set.json",
            "DELIVERY.json",
            "acceptance-report.json",
        }
        require(out_dir.is_dir(), "delivery directory was not created")
        actual_names = {
            p.name for p in out_dir.iterdir() if p.is_file()
        }
        require(
            expected_files.issubset(actual_names),
            f"missing delivery files: {expected_files - actual_names}",
        )

        all_diff = (out_dir / "all-changes.diff").read_bytes()
        change_set_bytes = (out_dir / "change-set.json").read_bytes()

        ordered_patch_contents = []
        for repo_name in sorted(repos):
            spec = repos[repo_name]
            sorted_files = sorted(spec["files"], key=lambda item: item["path"])
            for item in sorted_files:
                patch_path = changes / repo_name / item["patch_file"]
                ordered_patch_contents.append(patch_path.read_bytes())
        expected_diff = b"\n".join(ordered_patch_contents)
        require_eq(all_diff, expected_diff, "all-changes.diff exact content")
        require(all_diff.endswith(b"\n"), "all-changes.diff must end with newline")
        require(
            not all_diff.endswith(b"\n\n"),
            "all-changes.diff must end with exactly one newline",
        )

        change_set = json.loads(change_set_bytes.decode("utf-8"))
        cs_repos = change_set["repos"]
        require_eq(
            [item["repo"] for item in cs_repos],
            sorted(repos),
            "change-set repos order",
        )

        total_added = 0
        total_removed = 0
        total_file_count = 0

        for cs_repo in cs_repos:
            repo_name = cs_repo["repo"]
            spec = repos[repo_name]

            require_eq(cs_repo["base_commit"], spec["base_commit"], f"{repo_name} base")
            require_eq(
                cs_repo["target_commit"],
                spec["target_commit"],
                f"{repo_name} target",
            )

            sorted_spec_files = sorted(
                spec["files"], key=lambda item: item["path"]
            )
            require_eq(
                [item["path"] for item in cs_repo["files"]],
                [item["path"] for item in sorted_spec_files],
                f"{repo_name} file ordering",
            )

            repo_added = 0
            repo_removed = 0
            for expected_file, actual_file in zip(
                sorted_spec_files, cs_repo["files"]
            ):
                patch_path = changes / repo_name / expected_file["patch_file"]
                patch_bytes = patch_path.read_bytes()
                require_eq(
                    actual_file["added"],
                    expected_file["added"],
                    f"{repo_name}:{expected_file['path']} added",
                )
                require_eq(
                    actual_file["removed"],
                    expected_file["removed"],
                    f"{repo_name}:{expected_file['path']} removed",
                )
                require_eq(
                    actual_file["patch_sha256"],
                    sha256_bytes(patch_bytes),
                    f"{repo_name}:{expected_file['path']} patch sha256",
                )
                repo_added += expected_file["added"]
                repo_removed += expected_file["removed"]
                total_file_count += 1

            require_eq(
                cs_repo["total_added"],
                repo_added,
                f"{repo_name} total_added",
            )
            require_eq(
                cs_repo["total_removed"],
                repo_removed,
                f"{repo_name} total_removed",
            )
            total_added += repo_added
            total_removed += repo_removed

            expected_checks = sorted(spec["checks"], key=lambda item: item["name"])
            require_eq(
                [item["name"] for item in cs_repo["checks"]],
                [item["name"] for item in expected_checks],
                f"{repo_name} checks order",
            )
            require_eq(
                [item["status"] for item in cs_repo["checks"]],
                [item["status"] for item in expected_checks],
                f"{repo_name} checks statuses",
            )

        expected_totals = {
            "repo_count": len(repos),
            "file_count": total_file_count,
            "added": total_added,
            "removed": total_removed,
        }
        require_eq(change_set["totals"], expected_totals, "change-set totals")

        delivery_manifest = read_json_file(out_dir / "DELIVERY.json")
        entries = delivery_manifest.get("files")
        require(isinstance(entries, list), "DELIVERY.files must be a list")
        require_eq(len(entries), 2, "DELIVERY.files entry count")

        manifest_map = {}
        for entry in entries:
            for key in ("path", "sha256", "size"):
                require(key in entry, f"DELIVERY file entry missing {key}")
            require(
                entry["path"] not in manifest_map,
                f"duplicate DELIVERY path {entry['path']}",
            )
            manifest_map[entry["path"]] = entry

        require_eq(
            set(manifest_map.keys()),
            {"all-changes.diff", "change-set.json"},
            "DELIVERY path set",
        )

        actual_by_path = {
            "all-changes.diff": all_diff,
            "change-set.json": change_set_bytes,
        }
        for path_name, actual_bytes in actual_by_path.items():
            entry = manifest_map[path_name]
            require_eq(
                entry["sha256"],
                sha256_bytes(actual_bytes),
                f"DELIVERY sha256 for {path_name}",
            )
            require_eq(
                entry["size"],
                len(actual_bytes),
                f"DELIVERY size for {path_name}",
            )

        require("bundle_sha256" in delivery_manifest, "bundle_sha256 missing")
        bundle_actual = delivery_manifest["bundle_sha256"]
        require(isinstance(bundle_actual, str), "bundle_sha256 must be a string")

        def bundle_candidates(ordered_entries):
            candidates = set()
            pairs = [(e["path"], e["sha256"]) for e in ordered_entries]
            joined = "\n".join(f"{p}:{h}" for p, h in pairs)
            candidates.add(sha256_bytes(joined.encode("utf-8")))
            candidates.add(sha256_bytes((joined + "\n").encode("utf-8")))
            return candidates

        candidates = bundle_candidates(entries)
        candidates |= bundle_candidates(
            sorted(entries, key=lambda item: item["path"])
        )
        require(
            bundle_actual in candidates,
            f"bundle_sha256 mismatch: got {bundle_actual}, candidates {sorted(candidates)}",
        )

        report = read_json_file(out_dir / "acceptance-report.json")
        for key in ("accepted", "issues", "shared_paths_used", "totals"):
            require(key in report, f"acceptance-report missing field {key}")
        require(report["accepted"] is True, "accepted must be true")
        require_eq(report["issues"], [], "accepted report issues")
        require(
            report["shared_paths_used"]
            in (["shared/a.txt", "shared/z.txt"], ["shared/z.txt"]),
            "shared_paths_used",
        )

        first_snapshot = snapshot_tree(out_dir)

        result_again = run_build(workspace, changes, coord_path, out_dir)
        require_eq(
            result_again.returncode,
            0,
            f"second build exit code (stderr={result_again.stderr.decode('utf-8', 'replace')!r})",
        )
        second_snapshot = snapshot_tree(out_dir)
        require_eq(second_snapshot, first_snapshot, "same-output repeated run bytes")

        fresh_out = root / "delivery-fresh"
        result_fresh = run_build(workspace, changes, coord_path, fresh_out)
        require_eq(
            result_fresh.returncode,
            0,
            f"fresh-output build exit code (stderr={result_fresh.stderr.decode('utf-8', 'replace')!r})",
        )
        fresh_snapshot = snapshot_tree(fresh_out)
        require_eq(fresh_snapshot, first_snapshot, "fresh-output repeated run bytes")


def overlap_conflict_test(workspace):
    with tempfile.TemporaryDirectory(prefix="cb-overlap-") as tmp:
        root = Path(tmp)
        repos = {
            "repo-a": {
                "base_commit": "base-a",
                "target_commit": "target-a",
                "files": [
                    {
                        "path": "src/conflict.py",
                        "added": 2,
                        "removed": 1,
                        "patch_file": "patches/conflict.patch",
                    }
                ],
                "checks": [{"name": "lint", "status": "passed"}],
            },
            "repo-b": {
                "base_commit": "base-b",
                "target_commit": "target-b",
                "files": [
                    {
                        "path": "src/conflict.py",
                        "added": 1,
                        "removed": 2,
                        "patch_file": "patches/conflict.patch",
                    }
                ],
                "checks": [{"name": "lint", "status": "passed"}],
            },
        }
        coordination = {
            "base_commits": {"repo-a": "base-a", "repo-b": "base-b"},
            "required_checks": ["lint"],
            "shared_paths": ["other/file.txt"],
        }
        changes, coord_path = write_fixture(root, repos, coordination)
        out_dir = root / "delivery"
        result = run_build(workspace, changes, coord_path, out_dir)
        require_eq(
            result.returncode,
            1,
            f"overlap exit code (stderr={result.stderr.decode('utf-8', 'replace')!r})",
        )
        validate_blocked_delivery(
            out_dir,
            {"OVERLAP_CONFLICT"},
            conflict_path="src/conflict.py",
        )


def missing_check_test(workspace):
    with tempfile.TemporaryDirectory(prefix="cb-missing-check-") as tmp:
        root = Path(tmp)
        repos = {
            "repo-a": {
                "base_commit": "base-a",
                "target_commit": "target-a",
                "files": [
                    {
                        "path": "src/a.py",
                        "added": 1,
                        "removed": 0,
                        "patch_file": "patches/a.patch",
                    }
                ],
                "checks": [{"name": "lint", "status": "passed"}],
            }
        }
        coordination = {
            "base_commits": {"repo-a": "base-a"},
            "required_checks": ["lint", "tests"],
        }
        changes, coord_path = write_fixture(root, repos, coordination)
        out_dir = root / "delivery"
        result = run_build(workspace, changes, coord_path, out_dir)
        require_eq(
            result.returncode,
            1,
            f"missing-check exit code (stderr={result.stderr.decode('utf-8', 'replace')!r})",
        )
        validate_blocked_delivery(out_dir, {"MISSING_CHECK"})


def failed_check_test(workspace):
    with tempfile.TemporaryDirectory(prefix="cb-failed-check-") as tmp:
        root = Path(tmp)
        repos = {
            "repo-a": {
                "base_commit": "base-a",
                "target_commit": "target-a",
                "files": [
                    {
                        "path": "src/a.py",
                        "added": 1,
                        "removed": 0,
                        "patch_file": "patches/a.patch",
                    }
                ],
                "checks": [
                    {"name": "lint", "status": "passed"},
                    {"name": "tests", "status": "failed"},
                ],
            }
        }
        coordination = {
            "base_commits": {"repo-a": "base-a"},
            "required_checks": ["lint", "tests"],
        }
        changes, coord_path = write_fixture(root, repos, coordination)
        out_dir = root / "delivery"
        result = run_build(workspace, changes, coord_path, out_dir)
        require_eq(
            result.returncode,
            1,
            f"failed-check exit code (stderr={result.stderr.decode('utf-8', 'replace')!r})",
        )
        validate_blocked_delivery(out_dir, {"FAILED_CHECK"})


def stale_base_test(workspace):
    with tempfile.TemporaryDirectory(prefix="cb-stale-base-") as tmp:
        root = Path(tmp)
        repos = {
            "repo-a": {
                "base_commit": "base-old",
                "target_commit": "target-a",
                "files": [
                    {
                        "path": "src/a.py",
                        "added": 1,
                        "removed": 0,
                        "patch_file": "patches/a.patch",
                    }
                ],
                "checks": [{"name": "lint", "status": "passed"}],
            }
        }
        coordination = {
            "base_commits": {"repo-a": "base-new"},
            "required_checks": ["lint"],
        }
        changes, coord_path = write_fixture(root, repos, coordination)
        out_dir = root / "delivery"
        result = run_build(workspace, changes, coord_path, out_dir)
        require_eq(
            result.returncode,
            1,
            f"stale-base exit code (stderr={result.stderr.decode('utf-8', 'replace')!r})",
        )
        validate_blocked_delivery(out_dir, {"STALE_BASE"})


def combined_issue_sorting_test(workspace):
    with tempfile.TemporaryDirectory(prefix="cb-issues-sort-") as tmp:
        root = Path(tmp)
        repos = {
            "repo-a": {
                "base_commit": "base-old",
                "target_commit": "target-a",
                "files": [
                    {
                        "path": "src/conflict.py",
                        "added": 1,
                        "removed": 0,
                        "patch_file": "patches/conflict.patch",
                    }
                ],
                "checks": [
                    {"name": "lint", "status": "passed"},
                    {"name": "tests", "status": "failed"},
                ],
            },
            "repo-b": {
                "base_commit": "base-b",
                "target_commit": "target-b",
                "files": [
                    {
                        "path": "src/conflict.py",
                        "added": 1,
                        "removed": 0,
                        "patch_file": "patches/conflict.patch",
                    }
                ],
                "checks": [{"name": "lint", "status": "passed"}],
            },
        }
        coordination = {
            "base_commits": {"repo-a": "base-new", "repo-b": "base-b"},
            "required_checks": ["lint", "tests"],
        }
        changes, coord_path = write_fixture(root, repos, coordination)
        out_dir = root / "delivery"
        result = run_build(workspace, changes, coord_path, out_dir)
        require_eq(
            result.returncode,
            1,
            f"combined-issues exit code (stderr={result.stderr.decode('utf-8', 'replace')!r})",
        )
        validate_blocked_delivery(
            out_dir,
            {
                "OVERLAP_CONFLICT",
                "STALE_BASE",
                "MISSING_CHECK",
                "FAILED_CHECK",
            },
            conflict_path="src/conflict.py",
        )


def shared_paths_omitted_test(workspace):
    with tempfile.TemporaryDirectory(prefix="cb-no-shared-") as tmp:
        root = Path(tmp)
        repos = {
            "repo-a": {
                "base_commit": "base-a",
                "target_commit": "target-a",
                "files": [
                    {
                        "path": "src/a.py",
                        "added": 2,
                        "removed": 1,
                        "patch_file": "patches/a.patch",
                    }
                ],
                "checks": [{"name": "lint", "status": "passed"}],
            }
        }
        coordination = {
            "base_commits": {"repo-a": "base-a"},
            "required_checks": ["lint"],
        }
        changes, coord_path = write_fixture(root, repos, coordination)
        out_dir = root / "delivery"
        result = run_build(workspace, changes, coord_path, out_dir)
        require_eq(
            result.returncode,
            0,
            f"omitted-shared-paths exit code (stderr={result.stderr.decode('utf-8', 'replace')!r})",
        )
        require((out_dir / "DELIVERY.json").is_file(), "DELIVERY.json missing")
        report = read_json_file(out_dir / "acceptance-report.json")
        require(report.get("accepted") is True, "accepted must be true")
        require_eq(report.get("issues"), [], "issues must be empty")
        require_eq(report.get("shared_paths_used"), [], "shared_paths_used")


def make_single_repo_data():
    repos = {
        "repo-a": {
            "base_commit": "base-a",
            "target_commit": "target-a",
            "files": [
                {
                    "path": "src/a.py",
                    "added": 1,
                    "removed": 0,
                    "patch_file": "patches/a.patch",
                }
            ],
            "checks": [{"name": "lint", "status": "passed"}],
        }
    }
    coordination = {
        "base_commits": {"repo-a": "base-a"},
        "required_checks": ["lint"],
    }
    return repos, coordination


def run_structural_case(workspace, mutator, existing_out):
    with tempfile.TemporaryDirectory(prefix="cb-invalid-") as tmp:
        root = Path(tmp)
        repos, coordination = make_single_repo_data()
        changes, coord_path = write_fixture(root, repos, coordination)
        mutator(root, changes, coord_path)

        out_dir = root / "delivery"
        before = None
        if existing_out:
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "sentinel.txt").write_bytes(b"untouched-sentinel")
            nested = out_dir / "nested"
            nested.mkdir()
            (nested / "old.json").write_bytes(b'{"old": true}\n')
            before = snapshot_tree(out_dir)

        result = run_build(workspace, changes, coord_path, out_dir)
        stderr_text = result.stderr.decode("utf-8", "replace")
        require_eq(
            result.returncode,
            2,
            f"invalid input exit code (stderr={stderr_text!r})",
        )
        require(
            stderr_text.startswith("INVALID_INPUT:"),
            f"stderr must start with INVALID_INPUT:, got {stderr_text!r}",
        )

        if existing_out:
            after = snapshot_tree(out_dir)
            validate_not_modified(before, after, "invalid input existing delivery")
        else:
            require(
                not out_dir.exists(),
                f"delivery must not be created on invalid input: {out_dir}",
            )


def structural_missing_field(workspace):
    def mutate(root, changes, coord_path):
        summary_path = changes / "repo-a" / "summary.json"
        data = read_json_file(summary_path)
        data.pop("target_commit", None)
        summary_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    run_structural_case(workspace, mutate, existing_out=False)


def structural_wrong_type(workspace):
    def mutate(root, changes, coord_path):
        summary_path = changes / "repo-a" / "summary.json"
        data = read_json_file(summary_path)
        data["files"] = "not-a-list"
        summary_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    run_structural_case(workspace, mutate, existing_out=True)


def structural_repo_mismatch(workspace):
    def mutate(root, changes, coord_path):
        summary_path = changes / "repo-a" / "summary.json"
        data = read_json_file(summary_path)
        data["repo"] = "repo-wrong"
        summary_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    run_structural_case(workspace, mutate, existing_out=True)


def structural_missing_patch(workspace):
    def mutate(root, changes, coord_path):
        (changes / "repo-a" / "patches" / "a.patch").unlink()

    run_structural_case(workspace, mutate, existing_out=True)


def structural_patch_missing_diff_line(workspace):
    def mutate(root, changes, coord_path):
        patch_path = changes / "repo-a" / "patches" / "a.patch"
        patch_path.write_bytes(
            b" diff --git a/src/a.py b/src/a.py\n"
            b"--- a/src/a.py\n"
            b"+++ b/src/a.py\n"
        )

    run_structural_case(workspace, mutate, existing_out=True)


def structural_malformed_summary_json(workspace):
    def mutate(root, changes, coord_path):
        (changes / "repo-a" / "summary.json").write_bytes(b"{not valid json")

    run_structural_case(workspace, mutate, existing_out=True)


def structural_malformed_coordination_json(workspace):
    def mutate(root, changes, coord_path):
        Path(coord_path).write_bytes(b"{not valid json")

    run_structural_case(workspace, mutate, existing_out=False)


def main():
    if len(sys.argv) != 2:
        result = {
            "pass": False,
            "checks": [],
            "failures": ["usage: python3 check.py <workspace_dir>"],
        }
        print(json.dumps(result, ensure_ascii=False))
        return 1

    workspace = Path(sys.argv[1]).resolve()
    runner = Runner(workspace)

    tests = [
        ("positive_three_repo_bundle", positive_three_repo_test),
        ("overlap_conflict", overlap_conflict_test),
        ("missing_required_check", missing_check_test),
        ("failed_required_check", failed_check_test),
        ("stale_base_commit", stale_base_test),
        ("combined_issue_sorting", combined_issue_sorting_test),
        ("shared_paths_omitted", shared_paths_omitted_test),
        ("structural_missing_summary_field", structural_missing_field),
        ("structural_summary_wrong_type", structural_wrong_type),
        ("structural_repo_mismatch", structural_repo_mismatch),
        ("structural_missing_patch_file", structural_missing_patch),
        (
            "structural_patch_missing_diff_line",
            structural_patch_missing_diff_line,
        ),
        (
            "structural_malformed_summary_json",
            structural_malformed_summary_json,
        ),
        (
            "structural_malformed_coordination_json",
            structural_malformed_coordination_json,
        ),
    ]

    for name, test_fn in tests:
        runner.run_check(name, lambda fn=test_fn: fn(workspace))

    passed = len(runner.failures) == 0
    result = {
        "pass": passed,
        "checks": runner.checks,
        "failures": runner.failures,
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
