import sys
import os
import json
import re
import posixpath
import hashlib
import subprocess
import tempfile
from pathlib import Path

CHECKS = []
FAILURES = []
HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
PAST_TIME = 946684800


def record(name, ok, detail=""):
    ok = bool(ok)
    CHECKS.append({"name": name, "pass": ok})
    if not ok:
        FAILURES.append(f"{name}: {detail}")


def brief(text, limit=500):
    if text is None:
        return ""
    text = str(text).replace("\r", " ").replace("\n", " | ")
    return text[:limit]


def write_file(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode("utf-8")
    path.write_bytes(data)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def source_snapshot(root):
    root = Path(root)
    result = {}
    for dirname in ("content", "assets"):
        base = root / dirname
        if not base.exists():
            continue
        for p in sorted(base.rglob("*")):
            if p.is_file():
                rel = dirname + "/" + p.relative_to(base).as_posix()
                result[rel] = sha256_file(p)
    return result


def artifact_snapshot(out_dir):
    out_dir = Path(out_dir)
    result = {}
    if not out_dir.exists():
        return result
    for p in sorted(out_dir.rglob("*")):
        if p.is_file():
            rel = p.relative_to(out_dir).as_posix()
            if rel in ("manifest.json", "report.json"):
                continue
            result[rel] = p.read_bytes()
    return result


def run_builder(workspace, args, timeout=180):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(workspace).resolve())
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        cp = subprocess.run(
            [sys.executable, "-m", "site_builder"] + list(args),
            cwd=str(Path(workspace).resolve()),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return cp, None
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def record_command(name, cp, err, expected_code):
    if err is not None:
        record(name, False, err)
        return False
    ok = cp.returncode == expected_code
    detail = (
        f"exit={cp.returncode}, expected={expected_code}, "
        f"stdout={brief(cp.stdout)}, stderr={brief(cp.stderr)}"
    )
    record(name, ok, detail)
    return ok


def validate_stages(stages, allow_prefix=False):
    expected = [
        ("discover", False),
        ("render", True),
        ("copy_assets", True),
        ("verify", False),
        ("commit_manifest", False),
    ]
    if not isinstance(stages, list):
        return "stages 不是数组"
    if len(stages) != len(expected):
        if not (allow_prefix and len(stages) == len(expected) - 1):
            return f"stages 长度应为 {len(expected)}，实际为 {len(stages)}"
    for i, (name, parallel) in enumerate(expected[:len(stages)]):
        item = stages[i]
        if not isinstance(item, dict):
            return f"stage[{i}] 不是对象"
        if item.get("name") != name:
            return f"stage[{i}].name 应为 {name}，实际为 {item.get('name')!r}"
        par = item.get("parallel")
        if not isinstance(par, bool) or par is not parallel:
            return f"stage[{i}].parallel 应为 {parallel}，实际为 {par!r}"
        task_ids = item.get("task_ids")
        if not isinstance(task_ids, list) or not all(isinstance(x, str) for x in task_ids):
            return f"stage[{i}].task_ids 不是字符串数组"
        if task_ids != sorted(task_ids):
            return f"stage[{i}].task_ids 未按字典序排序: {task_ids!r}"
    verify_ids = stages[3].get("task_ids", [])
    if "link-integrity" not in verify_ids:
        return "verify.task_ids 缺少 link-integrity"
    if "output-presence" not in verify_ids:
        return "verify.task_ids 缺少 output-presence"
    return None


def valid_relative_list(value):
    if not isinstance(value, list):
        return False, "不是数组"
    if not all(isinstance(x, str) for x in value):
        return False, "包含非字符串项"
    if len(value) != len(set(value)):
        return False, "包含重复项"
    if value != sorted(value):
        return False, "未按字典序排序"
    return True, ""


def check_report(out_dir, prefix, expected_verified):
    report_path = Path(out_dir) / "report.json"
    if not report_path.is_file():
        record(prefix + ".report_json", False, f"缺少 {report_path}")
        return None
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except Exception as exc:
        record(prefix + ".report_json", False, f"JSON 解析失败: {exc}")
        return None
    record(prefix + ".report_json", True)
    if not isinstance(report, dict):
        record(prefix + ".report_fields", False, "report 顶层不是对象")
        return None

    required = ("verified", "changed", "reused", "stages", "errors")
    missing = [k for k in required if k not in report]
    record(
        prefix + ".report_fields",
        not missing,
        f"缺少字段: {missing}",
    )

    verified = report.get("verified")
    errors = report.get("errors")
    verified_ok = isinstance(verified, bool) and verified is expected_verified
    errors_ok = isinstance(errors, list)
    if errors_ok:
        if expected_verified:
            errors_ok = len(errors) == 0
        else:
            errors_ok = len(errors) > 0
    record(
        prefix + ".verified_and_errors",
        verified_ok and errors_ok,
        f"verified={verified!r} (预期 {expected_verified}), errors={errors!r}",
    )

    changed_ok, changed_msg = valid_relative_list(report.get("changed"))
    reused_ok, reused_msg = valid_relative_list(report.get("reused"))
    detail_parts = []
    if not changed_ok:
        detail_parts.append("changed " + changed_msg)
    if not reused_ok:
        detail_parts.append("reused " + reused_msg)
    record(
        prefix + ".changed_reused_lists",
        changed_ok and reused_ok,
        "; ".join(detail_parts),
    )

    stage_err = validate_stages(report.get("stages"), allow_prefix=not expected_verified)
    record(prefix + ".stages", stage_err is None, stage_err or "")
    return report


def extract_hash(value):
    if isinstance(value, str) and HEX_RE.fullmatch(value.strip()):
        return value.strip()
    if isinstance(value, dict):
        for key in ("sha256", "sha_256", "hash", "digest", "checksum"):
            v = value.get(key)
            if isinstance(v, str) and HEX_RE.fullmatch(v.strip()):
                return v.strip()
    return None


def collect_path_hash_pairs(node, pairs):
    if isinstance(node, dict):
        path_value = None
        for key in ("path", "relative_path", "relpath", "file", "name"):
            v = node.get(key)
            if isinstance(v, str) and v:
                path_value = v
                break
        h = extract_hash(node)
        if path_value is not None and h is not None:
            pairs.append((path_value, h))

        for k, v in node.items():
            if isinstance(k, str):
                hv = extract_hash(v)
                if hv is not None:
                    pairs.append((k, hv))
            collect_path_hash_pairs(v, pairs)
    elif isinstance(node, list):
        if (
            len(node) == 2
            and isinstance(node[0], str)
            and isinstance(node[1], str)
            and HEX_RE.fullmatch(node[1].strip())
        ):
            pairs.append((node[0], node[1].strip()))
        for item in node:
            collect_path_hash_pairs(item, pairs)


def normalize_manifest_path(path):
    path = path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return posixpath.normpath(path)


def check_manifest(manifest_path, expected_hashes, prefix):
    manifest_path = Path(manifest_path)
    if not manifest_path.is_file():
        record(prefix + ".manifest_exists", False, f"缺少 {manifest_path}")
        return None
    try:
        parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        record(prefix + ".manifest_exists", False, f"JSON 解析失败: {exc}")
        return None
    record(prefix + ".manifest_exists", True)

    pairs = []
    collect_path_hash_pairs(parsed, pairs)
    normalized = [
        (normalize_manifest_path(p), h.lower())
        for p, h in pairs
        if isinstance(p, str) and isinstance(h, str)
    ]

    missing = []
    for path, expected_hash in expected_hashes.items():
        expected_norm = normalize_manifest_path(path)
        expected_hash = expected_hash.lower()
        found = any(
            p == expected_norm and h == expected_hash
            for p, h in normalized
        )
        if not found:
            missing.append(f"{path}={expected_hash}")

    record(
        prefix + ".manifest_sha256",
        not missing,
        "manifest 缺少或错误的 sha256: " + ", ".join(missing),
    )
    return parsed


def check_page(page_path, title, expected_body, check_name):
    page_path = Path(page_path)
    if not page_path.is_file():
        record(check_name, False, f"缺少页面 {page_path}")
        return
    try:
        actual = page_path.read_text(encoding="utf-8")
    except Exception as exc:
        record(check_name, False, f"无法读取页面: {exc}")
        return

    prefix = (
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        f"<title>{title}</title></head><body>"
    )
    suffix = "</body></html>"
    if not (actual.startswith(prefix) and actual.endswith(suffix)):
        record(
            check_name,
            False,
            f"页面模板不符合要求: {brief(actual)}",
        )
        return

    body = actual[len(prefix):len(actual) - len(suffix)]
    normalized_body = re.sub(r">\s+<", "><", body).strip()
    normalized_expected = re.sub(r">\s+<", "><", expected_body).strip()
    record(
        check_name,
        normalized_body == normalized_expected,
        f"正文不符，actual={normalized_body!r}, expected={normalized_expected!r}",
    )


def check_source_unchanged(root, before, check_name):
    after = source_snapshot(root)
    record(
        check_name,
        after == before,
        f"content/assets 被修改，before={before}, after={after}",
    )


def set_past_mtime(path):
    path = Path(path)
    os.utime(path, (PAST_TIME, PAST_TIME))
    return path.stat().st_mtime_ns


def check_mtimes_unchanged(paths_to_mtimes, check_name):
    changed = []
    for path, old_ns in paths_to_mtimes.items():
        p = Path(path)
        if not p.is_file():
            changed.append(f"{p} 缺失")
            continue
        now_ns = p.stat().st_mtime_ns
        if now_ns != old_ns:
            changed.append(f"{p.name}: {old_ns} -> {now_ns}")
    record(check_name, not changed, "; ".join(changed))


def setup_basic_fixture(root):
    root = Path(root)
    write_file(root / "content/a.md", "# A\n\nSee [B](b.md).\n")
    write_file(root / "content/b.md", "Page B\n\n[A](a.md)\n")
    write_file(root / "assets/logo.txt", b"LOGO-ASSET\n")


def no_files_under(path):
    path = Path(path)
    if not path.exists():
        return True
    if not path.is_dir():
        return False
    return not any(p.is_file() for p in path.rglob("*"))


def test_plan_and_incremental(workspace):
    with tempfile.TemporaryDirectory(prefix="site_builder_accept_") as td:
        root = Path(td)
        setup_basic_fixture(root)
        content = root / "content"
        assets = root / "assets"
        out = root / "dist"
        plan_out = root / "plan_dist"

        initial_sources = source_snapshot(root)
        expected_all = sorted(initial_sources.keys())

        # plan
        cp, err = run_builder(
            workspace,
            [
                "plan",
                "--content", str(content),
                "--assets", str(assets),
                "--out", str(plan_out),
            ],
        )
        if record_command("plan.exit", cp, err, 0):
            try:
                plan_data = json.loads(cp.stdout)
                record("plan.stdout_json", True)
            except Exception as exc:
                plan_data = None
                record(
                    "plan.stdout_json",
                    False,
                    f"stdout 不是合法 JSON: {exc}; stdout={brief(cp.stdout)}",
                )
            if plan_data is not None:
                stage_err = validate_stages(plan_data)
                record("plan.stages", stage_err is None, stage_err or "")

        record(
            "plan.no_output_files",
            no_files_under(plan_out),
            f"plan 在 {plan_out} 写入了输出文件",
        )
        check_source_unchanged(root, initial_sources, "plan.source_unchanged")

        # 首次 build
        cp, err = run_builder(
            workspace,
            [
                "build",
                "--content", str(content),
                "--assets", str(assets),
                "--out", str(out),
            ],
        )
        if not record_command("initial_build.exit", cp, err, 0):
            return

        check_page(
            out / "a.html",
            "a",
            '<h1>A</h1><p>See <a href="b.html">B</a>.</p>',
            "initial.a_html",
        )
        check_page(
            out / "b.html",
            "b",
            '<p>Page B</p><p><a href="a.html">A</a></p>',
            "initial.b_html",
        )

        asset_out = out / "assets/logo.txt"
        if asset_out.is_file():
            record(
                "initial.asset_copy",
                asset_out.read_bytes() == b"LOGO-ASSET\n",
                "复制后的资源内容与源不一致",
            )
        else:
            record("initial.asset_copy", False, f"缺少 {asset_out}")

        report = check_report(out, "initial", True)
        if report is not None:
            record(
                "initial.report_changed",
                report.get("changed") == expected_all,
                f"changed={report.get('changed')!r}, expected={expected_all!r}",
            )
            record(
                "initial.report_reused",
                report.get("reused") == [],
                f"reused={report.get('reused')!r}, expected=[]",
            )

        check_manifest(out / "manifest.json", initial_sources, "initial")
        check_source_unchanged(root, initial_sources, "initial_build.source_unchanged")

        # 无改动重建，先改输出 mtime
        watched_outputs = [
            out / "a.html",
            out / "b.html",
            out / "assets/logo.txt",
        ]
        mt_before = {
            p: set_past_mtime(p)
            for p in watched_outputs
            if p.is_file()
        }
        if len(mt_before) != len(watched_outputs):
            record("noop.outputs_exist", False, "重建前部分输出文件缺失")
        else:
            record("noop.outputs_exist", True)

        cp, err = run_builder(
            workspace,
            [
                "build",
                "--content", str(content),
                "--assets", str(assets),
                "--out", str(out),
            ],
        )
        noop_ok = record_command("noop_build.exit", cp, err, 0)
        noop_report = None
        if noop_ok:
            noop_report = check_report(out, "noop", True)
            if noop_report is not None:
                record(
                    "noop.report_changed",
                    noop_report.get("changed") == [],
                    f"changed={noop_report.get('changed')!r}, expected=[]",
                )
                record(
                    "noop.report_reused",
                    noop_report.get("reused") == expected_all,
                    f"reused={noop_report.get('reused')!r}, expected={expected_all!r}",
                )
            check_mtimes_unchanged(mt_before, "noop.outputs_not_rewritten")
            check_manifest(out / "manifest.json", initial_sources, "noop")
            check_source_unchanged(root, initial_sources, "noop.source_unchanged")

            # 再执行一次无改动构建，报告内容应确定
            cp2, err2 = run_builder(
                workspace,
                [
                    "build",
                    "--content", str(content),
                    "--assets", str(assets),
                    "--out", str(out),
                ],
            )
            if record_command("noop_repeat.exit", cp2, err2, 0):
                repeat_report = check_report(out, "noop_repeat", True)
                record(
                    "noop_repeat.report_deterministic",
                    noop_report == repeat_report,
                    f"两次报告不同: {noop_report!r} != {repeat_report!r}",
                )
                check_mtimes_unchanged(mt_before, "noop_repeat.outputs_not_rewritten")

        # 修改 a.md
        write_file(
            content / "a.md",
            "# A\n\nSee [B](b.md).\n\nUpdated paragraph.\n",
        )
        modified_sources = source_snapshot(root)

        untouched = {
            out / "b.html": set_past_mtime(out / "b.html"),
            out / "assets/logo.txt": set_past_mtime(out / "assets/logo.txt"),
        }

        cp, err = run_builder(
            workspace,
            [
                "build",
                "--content", str(content),
                "--assets", str(assets),
                "--out", str(out),
            ],
        )
        if record_command("modified_build.exit", cp, err, 0):
            modified_report = check_report(out, "modified", True)
            if modified_report is not None:
                record(
                    "modified.report_changed",
                    modified_report.get("changed") == ["content/a.md"],
                    f"changed={modified_report.get('changed')!r}, expected=['content/a.md']",
                )
                record(
                    "modified.report_reused",
                    modified_report.get("reused")
                    == ["assets/logo.txt", "content/b.md"],
                    f"reused={modified_report.get('reused')!r}",
                )

            check_page(
                out / "a.html",
                "a",
                (
                    '<h1>A</h1><p>See <a href="b.html">B</a>.</p>'
                    '<p>Updated paragraph.</p>'
                ),
                "modified.a_html_updated",
            )
            check_mtimes_unchanged(
                untouched,
                "modified.unchanged_outputs_not_rewritten",
            )
            check_manifest(
                out / "manifest.json",
                modified_sources,
                "modified",
            )
            check_source_unchanged(
                root,
                modified_sources,
                "modified_build.source_unchanged",
            )

            # 失败场景：bad.md 链接到不存在的 missing.md
            manifest_path = out / "manifest.json"
            manifest_before_failure = (
                manifest_path.read_bytes() if manifest_path.is_file() else None
            )
            write_file(
                content / "bad.md",
                "# Bad\n\n[M](missing.md)\n",
            )
            failure_sources = source_snapshot(root)

            cp, err = run_builder(
                workspace,
                [
                    "build",
                    "--content", str(content),
                    "--assets", str(assets),
                    "--out", str(out),
                ],
            )
            if record_command("failure_build.exit", cp, err, 1):
                failure_report = check_report(out, "failure", False)
                if failure_report is not None:
                    record(
                        "failure.report_changed",
                        failure_report.get("changed") == ["content/bad.md"],
                        f"changed={failure_report.get('changed')!r}",
                    )

            manifest_after_failure = (
                manifest_path.read_bytes() if manifest_path.is_file() else None
            )
            record(
                "failure.manifest_unchanged",
                manifest_before_failure is not None
                and manifest_after_failure == manifest_before_failure,
                "验证失败后 manifest.json 被修改或丢失",
            )
            check_source_unchanged(
                root,
                failure_sources,
                "failure_build.source_unchanged",
            )


def test_workers_consistency(workspace):
    with tempfile.TemporaryDirectory(prefix="site_builder_workers_") as td:
        root = Path(td)
        setup_basic_fixture(root)
        content = root / "content"
        assets = root / "assets"
        out1 = root / "dist_w1"
        out4 = root / "dist_w4"
        sources = source_snapshot(root)
        expected_all = sorted(sources.keys())

        cp1, err1 = run_builder(
            workspace,
            [
                "build",
                "--content", str(content),
                "--assets", str(assets),
                "--out", str(out1),
                "--workers", "1",
            ],
        )
        ok1 = record_command("workers.w1_exit", cp1, err1, 0)

        cp4, err4 = run_builder(
            workspace,
            [
                "build",
                "--content", str(content),
                "--assets", str(assets),
                "--out", str(out4),
                "--workers", "4",
            ],
        )
        ok4 = record_command("workers.w4_exit", cp4, err4, 0)

        if not (ok1 and ok4):
            return

        rep1 = check_report(out1, "workers.w1", True)
        rep4 = check_report(out4, "workers.w4", True)

        if rep1 is not None and rep4 is not None:
            record(
                "workers.report_changed_equal",
                rep1.get("changed") == rep4.get("changed"),
                f"w1={rep1.get('changed')!r}, w4={rep4.get('changed')!r}",
            )
            record(
                "workers.report_reused_equal",
                rep1.get("reused") == rep4.get("reused"),
                f"w1={rep1.get('reused')!r}, w4={rep4.get('reused')!r}",
            )
            record(
                "workers.report_changed_expected",
                rep1.get("changed") == expected_all
                and rep4.get("changed") == expected_all,
                f"expected={expected_all!r}",
            )
            record(
                "workers.report_reused_expected",
                rep1.get("reused") == [] and rep4.get("reused") == [],
                f"w1={rep1.get('reused')!r}, w4={rep4.get('reused')!r}",
            )

        snap1 = artifact_snapshot(out1)
        snap4 = artifact_snapshot(out4)
        required_artifacts = {"a.html", "b.html", "assets/logo.txt"}
        record(
            "workers.required_artifacts",
            required_artifacts.issubset(set(snap1))
            and required_artifacts.issubset(set(snap4)),
            f"w1={sorted(snap1)}, w4={sorted(snap4)}",
        )
        record(
            "workers.artifacts_equal",
            snap1 == snap4,
            "workers=1 与 workers=4 的 HTML/资源产物字节不一致",
        )

        check_manifest(out1 / "manifest.json", sources, "workers.w1")
        check_manifest(out4 / "manifest.json", sources, "workers.w4")


def test_output_presence_verification(workspace):
    with tempfile.TemporaryDirectory(prefix="site_builder_presence_") as td:
        root = Path(td)
        setup_basic_fixture(root)
        content = root / "content"
        assets = root / "assets"

        cases = [
            ("page", "a.html"),
            ("asset", "assets/logo.txt"),
        ]

        for label, rel_target in cases:
            out = root / f"dist_{label}"
            cp, err = run_builder(
                workspace,
                [
                    "build",
                    "--content", str(content),
                    "--assets", str(assets),
                    "--out", str(out),
                ],
            )
            if not record_command(
                f"presence_{label}.initial_exit", cp, err, 0
            ):
                continue

            initial_report = check_report(out, f"presence_{label}.initial", True)
            if initial_report is None:
                continue

            target = out / rel_target
            if not target.is_file():
                record(
                    f"presence_{label}.initial_target_exists",
                    False,
                    f"初次构建缺少 {target}",
                )
                continue
            record(f"presence_{label}.initial_target_exists", True)

            manifest_path = out / "manifest.json"
            manifest_before = (
                manifest_path.read_bytes() if manifest_path.is_file() else None
            )
            target.unlink()

            cp, err = run_builder(
                workspace,
                [
                    "build",
                    "--content", str(content),
                    "--assets", str(assets),
                    "--out", str(out),
                ],
            )
            record_command(
                f"presence_{label}.missing_output_exit",
                cp,
                err,
                1,
            )
            check_report(out, f"presence_{label}.failed", False)

            manifest_after = (
                manifest_path.read_bytes() if manifest_path.is_file() else None
            )
            record(
                f"presence_{label}.manifest_unchanged",
                manifest_before is not None and manifest_after == manifest_before,
                "output-presence 验证失败后 manifest 被修改或丢失",
            )


def test_sha_mtime_reuse(workspace):
    with tempfile.TemporaryDirectory(prefix="site_builder_mtime_") as td:
        root = Path(td)
        setup_basic_fixture(root)
        content = root / "content"
        assets = root / "assets"
        out = root / "dist"
        sources = source_snapshot(root)
        expected_all = sorted(sources.keys())

        cp, err = run_builder(
            workspace,
            [
                "build",
                "--content", str(content),
                "--assets", str(assets),
                "--out", str(out),
            ],
        )
        if not record_command("mtime_reuse.initial_exit", cp, err, 0):
            return

        # 只改变源文件 mtime，不改变内容；SHA-256 未变化，应全部复用
        os.utime(content / "a.md", (PAST_TIME, PAST_TIME))
        os.utime(assets / "logo.txt", (PAST_TIME, PAST_TIME))

        watched = [
            out / "a.html",
            out / "b.html",
            out / "assets/logo.txt",
        ]
        mt_before = {}
        all_exist = True
        for p in watched:
            if not p.is_file():
                all_exist = False
                break
            mt_before[p] = set_past_mtime(p)
        if not all_exist:
            record("mtime_reuse.outputs_exist", False, "初次构建输出不完整")
            return
        record("mtime_reuse.outputs_exist", True)

        cp, err = run_builder(
            workspace,
            [
                "build",
                "--content", str(content),
                "--assets", str(assets),
                "--out", str(out),
            ],
        )
        if record_command("mtime_reuse.rebuild_exit", cp, err, 0):
            report = check_report(out, "mtime_reuse", True)
            if report is not None:
                record(
                    "mtime_reuse.report_changed",
                    report.get("changed") == [],
                    f"changed={report.get('changed')!r}, expected=[]",
                )
                record(
                    "mtime_reuse.report_reused",
                    report.get("reused") == expected_all,
                    f"reused={report.get('reused')!r}, expected={expected_all!r}",
                )
            check_mtimes_unchanged(
                mt_before,
                "mtime_reuse.outputs_not_rewritten",
            )
            check_manifest(out / "manifest.json", sources, "mtime_reuse")


def test_markdown_and_nested_assets(workspace):
    with tempfile.TemporaryDirectory(prefix="site_builder_markdown_") as td:
        root = Path(td)
        content = root / "content"
        assets = root / "assets"
        out = root / "dist"

        write_file(
            content / "p.md",
            (
                "# Title\n\n"
                "Text with [local](q.md) and [web](https://example.test/a).\n\n"
                "plain no heading\n\n"
                "## Not heading\n"
            ),
        )
        write_file(content / "q.md", "No heading\n")
        nested_asset = assets / "sub/data.bin"
        write_file(nested_asset, b"\x00NESTED\xff")

        sources = source_snapshot(root)
        cp, err = run_builder(
            workspace,
            [
                "build",
                "--content", str(content),
                "--assets", str(assets),
                "--out", str(out),
            ],
        )
        if not record_command("markdown.build_exit", cp, err, 0):
            return

        check_page(
            out / "p.html",
            "p",
            (
                "<h1>Title</h1>"
                '<p>Text with <a href="q.html">local</a> and '
                '<a href="https://example.test/a">web</a>.</p>'
                "<p>plain no heading</p>"
                "<p>## Not heading</p>"
            ),
            "markdown.p_html",
        )
        check_page(
            out / "q.html",
            "q",
            "<p>No heading</p>",
            "markdown.q_html",
        )

        copied_nested = out / "assets/sub/data.bin"
        if copied_nested.is_file():
            record(
                "markdown.nested_asset_copy",
                copied_nested.read_bytes() == b"\x00NESTED\xff",
                "嵌套资源复制内容不一致",
            )
        else:
            record(
                "markdown.nested_asset_copy",
                False,
                f"缺少 {copied_nested}",
            )

        report = check_report(out, "markdown", True)
        if report is not None:
            expected_changed = sorted(sources.keys())
            record(
                "markdown.report_changed",
                report.get("changed") == expected_changed,
                f"changed={report.get('changed')!r}, expected={expected_changed!r}",
            )

        check_manifest(out / "manifest.json", sources, "markdown")


def main():
    if len(sys.argv) != 2:
        record("arguments", False, "用法: python3 check.py <workspace_dir>")
        result = {
            "pass": False,
            "checks": CHECKS,
            "failures": FAILURES,
        }
        print(json.dumps(result, ensure_ascii=False))
        return 1

    workspace = Path(sys.argv[1]).resolve()
    if not workspace.is_dir():
        record("workspace", False, f"工作区目录不存在: {workspace}")
        result = {
            "pass": False,
            "checks": CHECKS,
            "failures": FAILURES,
        }
        print(json.dumps(result, ensure_ascii=False))
        return 1

    tests = [
        ("plan_and_incremental", test_plan_and_incremental),
        ("workers_consistency", test_workers_consistency),
        ("output_presence_verification", test_output_presence_verification),
        ("sha_mtime_reuse", test_sha_mtime_reuse),
        ("markdown_and_nested_assets", test_markdown_and_nested_assets),
    ]

    for test_name, test_func in tests:
        try:
            test_func(workspace)
        except Exception as exc:
            record(
                test_name + ".exception",
                False,
                f"{type(exc).__name__}: {exc}",
            )

    passed = bool(CHECKS) and all(c["pass"] for c in CHECKS) and not FAILURES
    result = {
        "pass": passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
