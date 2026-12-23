import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

WORKSPACE = None
CHECKS = []
FAILURES = []


class BuildResult:
    def __init__(self, returncode=-1, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def record(name, condition, detail=""):
    passed = bool(condition)
    CHECKS.append({"name": name, "pass": passed})
    if not passed:
        msg = f"{name}: {detail}" if detail else name
        FAILURES.append(msg)


def load_json_file(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None


def snapshot_dir(root):
    root_path = Path(root)
    if not root_path.exists():
        return {}
    result = {}
    for path in sorted(root_path.rglob("*")):
        if path.is_file():
            result[str(path.relative_to(root_path))] = path.read_bytes()
    return result


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def run_build(src, out, report):
    env = os.environ.copy()
    env["PYTHONPATH"] = WORKSPACE if WORKSPACE else ""
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "docs_bundle",
                "build",
                "--src",
                str(src),
                "--out",
                str(out),
                "--report",
                str(report),
            ],
            cwd=WORKSPACE,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except subprocess.TimeoutExpired as e:
        return BuildResult(-1, e.stdout or "", (e.stderr or "") + "\nBUILD_TIMEOUT")
    except Exception as e:
        return BuildResult(-1, "", f"{type(e).__name__}: {e}")


def create_module(src, name, docs, examples):
    module_dir = Path(src) / "modules" / name
    module_dir.mkdir(parents=True, exist_ok=True)

    doc_entries = []
    for doc_id, title, order, filename, content in docs:
        doc_path = module_dir / filename
        doc_path.parent.mkdir(parents=True, exist_ok=True)
        doc_path.write_text(content, encoding="utf-8")
        doc_entries.append(
            {
                "id": doc_id,
                "title": title,
                "order": order,
                "file": filename,
            }
        )

    example_entries = []
    for ex_name, filename, expect_exit, script in examples:
        if script is not None:
            ex_path = module_dir / filename
            ex_path.parent.mkdir(parents=True, exist_ok=True)
            ex_path.write_text(script, encoding="utf-8")
        example_entries.append(
            {
                "name": ex_name,
                "file": filename,
                "expect_exit": expect_exit,
            }
        )

    module_data = {
        "module": name,
        "docs": doc_entries,
        "examples": example_entries,
    }
    (module_dir / "module.json").write_text(
        json.dumps(module_data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return module_dir


def write_raw_module_json(src, name, raw_text):
    module_dir = Path(src) / "modules" / name
    module_dir.mkdir(parents=True, exist_ok=True)
    (module_dir / "module.json").write_text(raw_text, encoding="utf-8")
    return module_dir


def report_path_for(out):
    return Path(out) / "acceptance-report.json"


def check_report_outputs_only(prefix, out):
    snap = snapshot_dir(out)
    keys = set(snap.keys())
    record(
        f"{prefix}.no_html",
        not any(k.endswith(".html") for k in keys),
        f"unexpected HTML files: {sorted(k for k in keys if k.endswith('.html'))}",
    )
    record(
        f"{prefix}.no_manifest",
        "manifest.json" not in keys,
        f"unexpected manifest files present: {sorted(keys)}",
    )
    record(
        f"{prefix}.only_report_written",
        keys == {"acceptance-report.json"},
        f"expected only acceptance-report.json, got {sorted(keys)}",
    )


def check_blocked(prefix, result, out, report_path, required_codes, exact_codes=None):
    record(
        f"{prefix}.exit_code",
        result.returncode == 1,
        f"expected exit code 1, got {result.returncode}; stderr={result.stderr!r}",
    )

    report_exists = Path(report_path).is_file()
    record(f"{prefix}.report_exists", report_exists, f"missing report at {report_path}")
    report = load_json_file(report_path) if report_exists else None
    record(f"{prefix}.report_json", isinstance(report, dict), "report is not valid JSON object")

    if isinstance(report, dict):
        record(
            f"{prefix}.accepted_false",
            report.get("accepted") is False,
            f"accepted={report.get('accepted')!r}",
        )
        issues = report.get("issues")
        record(
            f"{prefix}.issues_list",
            isinstance(issues, list),
            f"issues is not a list: {type(issues).__name__}",
        )
        if isinstance(issues, list):
            codes = [i.get("code") for i in issues if isinstance(i, dict)]
            for code in required_codes:
                record(
                    f"{prefix}.has_{code}",
                    code in codes,
                    f"missing issue {code}; got {codes}",
                )
            if exact_codes is not None:
                record(
                    f"{prefix}.exact_issue_codes",
                    sorted(codes) == sorted(exact_codes),
                    f"expected codes {sorted(exact_codes)}, got {sorted(codes)}",
                )

            structurally_valid = all(
                isinstance(i, dict)
                and isinstance(i.get("code"), str)
                and isinstance(i.get("subject"), str)
                and isinstance(i.get("detail"), str)
                for i in issues
            )
            record(
                f"{prefix}.issue_shape",
                structurally_valid,
                f"issues do not all have string code/subject/detail: {issues!r}",
            )
            if structurally_valid:
                tuples = [(i["code"], i["subject"], i["detail"]) for i in issues]
                record(
                    f"{prefix}.issues_sorted",
                    tuples == sorted(tuples),
                    f"issues are not sorted by (code, subject, detail): {tuples!r}",
                )

        summary = report.get("summary")
        record(
            f"{prefix}.summary_issue_count",
            isinstance(summary, dict)
            and summary.get("issue_count") == len(report.get("issues", [])),
            f"summary={summary!r}, issues={report.get('issues')!r}",
        )

    check_report_outputs_only(prefix, out)
    return report


def check_invalid_input(prefix, result, out, report_path):
    record(
        f"{prefix}.exit_code",
        result.returncode == 2,
        f"expected exit code 2, got {result.returncode}; stderr={result.stderr!r}",
    )
    record(
        f"{prefix}.stderr_prefix",
        result.stderr.startswith("INVALID_INPUT:"),
        f"stderr does not start with INVALID_INPUT:: {result.stderr!r}",
    )
    record(
        f"{prefix}.no_report",
        not Path(report_path).exists(),
        f"report unexpectedly exists: {report_path}",
    )
    snap = snapshot_dir(out)
    record(
        f"{prefix}.no_output_files",
        len(snap) == 0,
        f"unexpected output files: {sorted(snap.keys())}",
    )


def test_basic_build_and_determinism():
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        src = tmp_path / "src"
        out = tmp_path / "site"
        report_path = report_path_for(out)

        create_module(
            src,
            "mod-a",
            [
                (
                    "doc-a",
                    "Doc A",
                    1,
                    "doc-a.md",
                    "# Doc A\n\nSee [B section](doc-b#section) and [demo](example:demo).\n",
                )
            ],
            [
                (
                    "demo",
                    "examples/demo.py",
                    0,
                    "import sys\nsys.exit(0)\n",
                )
            ],
        )
        create_module(
            src,
            "mod-b",
            [
                (
                    "doc-b",
                    "Doc B",
                    1,
                    "doc-b.md",
                    "# Doc B\n\n## Section\n\nContent.\n",
                )
            ],
            [],
        )

        result = run_build(src, out, report_path)
        record(
            "basic.exit_code",
            result.returncode == 0,
            f"expected exit code 0, got {result.returncode}; stderr={result.stderr!r}",
        )

        site_dir = Path(out)
        page_a = site_dir / "doc-a.html"
        page_b = site_dir / "doc-b.html"
        index_file = site_dir / "index.html"
        manifest_file = site_dir / "manifest.json"

        record("basic.doc_a_exists", page_a.is_file(), f"missing {page_a}")
        record("basic.doc_b_exists", page_b.is_file(), f"missing {page_b}")
        record("basic.index_exists", index_file.is_file(), f"missing {index_file}")
        record("basic.manifest_exists", manifest_file.is_file(), f"missing {manifest_file}")
        record("basic.report_exists", report_path.is_file(), f"missing {report_path}")

        html_a = page_a.read_text(encoding="utf-8") if page_a.is_file() else ""
        html_b = page_b.read_text(encoding="utf-8") if page_b.is_file() else ""
        index_html = index_file.read_text(encoding="utf-8") if index_file.is_file() else ""

        record(
            "basic.doc_a_heading_id",
            'id="doc-a"' in html_a,
            "doc-a.html is missing heading id doc-a",
        )
        record(
            "basic.doc_b_section_id",
            'id="section"' in html_b,
            "doc-b.html is missing heading id section",
        )
        record(
            "basic.internal_link_rewritten",
            "doc-b.html#section" in html_a,
            "doc-a.html does not contain rewritten link doc-b.html#section",
        )
        record(
            "basic.example_path_rendered",
            "examples/demo.py" in html_a,
            "doc-a.html does not render example file path examples/demo.py",
        )
        record(
            "basic.raw_example_scheme_removed",
            "example:demo" not in html_a,
            "doc-a.html still contains raw example:demo target",
        )

        pos_a = index_html.find("doc-a.html")
        pos_b = index_html.find("doc-b.html")
        record(
            "basic.index_order",
            pos_a >= 0 and pos_b >= 0 and pos_a < pos_b,
            f"index order invalid: pos(doc-a)={pos_a}, pos(doc-b)={pos_b}",
        )

        manifest = load_json_file(manifest_file) if manifest_file.is_file() else None
        record(
            "basic.manifest_json",
            isinstance(manifest, dict),
            "manifest.json is missing or invalid",
        )
        if isinstance(manifest, dict):
            pages = manifest.get("pages")
            record(
                "basic.manifest_pages_list",
                isinstance(pages, list) and len(pages) == 2,
                f"unexpected manifest pages: {pages!r}",
            )
            if isinstance(pages, list):
                ids = [p.get("id") for p in pages if isinstance(p, dict)]
                record(
                    "basic.manifest_pages_sorted",
                    ids == ["doc-a", "doc-b"],
                    f"manifest pages not sorted by doc id: {ids!r}",
                )
                expected_titles = {"doc-a": "Doc A", "doc-b": "Doc B"}
                for page in pages:
                    if not isinstance(page, dict):
                        continue
                    page_id = page.get("id")
                    actual_page = site_dir / f"{page_id}.html"
                    record(
                        f"basic.manifest_{page_id}_path",
                        isinstance(page.get("path"), str)
                        and Path(page.get("path")).name == f"{page_id}.html",
                        f"unexpected path for {page_id}: {page.get('path')!r}",
                    )
                    record(
                        f"basic.manifest_{page_id}_title",
                        page.get("title") == expected_titles.get(page_id),
                        f"unexpected title for {page_id}: {page.get('title')!r}",
                    )
                    record(
                        f"basic.manifest_{page_id}_sha256",
                        actual_page.is_file()
                        and isinstance(page.get("sha256"), str)
                        and page.get("sha256").lower() == sha256_file(actual_page),
                        f"sha256 mismatch for {page_id}",
                    )
            record(
                "basic.manifest_index_sha256",
                index_file.is_file()
                and isinstance(manifest.get("index_sha256"), str)
                and manifest.get("index_sha256").lower() == sha256_file(index_file),
                "index_sha256 mismatch",
            )

        report = load_json_file(report_path) if report_path.is_file() else None
        record(
            "basic.report_json",
            isinstance(report, dict),
            "report is missing or invalid JSON",
        )
        if isinstance(report, dict):
            record(
                "basic.report_accepted",
                report.get("accepted") is True,
                f"accepted={report.get('accepted')!r}",
            )
            record(
                "basic.report_links_checked",
                report.get("links_checked") == 2,
                f"expected links_checked=2, got {report.get('links_checked')!r}",
            )
            report_pages = report.get("pages")
            record(
                "basic.report_pages",
                isinstance(report_pages, list)
                and len(report_pages) == 2
                and set(report_pages) == {"doc-a", "doc-b"},
                f"unexpected report pages: {report_pages!r}",
            )
            examples = report.get("examples")
            record(
                "basic.report_examples",
                isinstance(examples, list)
                and len(examples) == 1
                and isinstance(examples[0], dict)
                and examples[0].get("name") == "demo"
                and examples[0].get("status") == "passed"
                and examples[0].get("exit_code") == 0,
                f"unexpected examples report: {examples!r}",
            )
            issues = report.get("issues")
            record(
                "basic.report_issues_empty",
                isinstance(issues, list) and len(issues) == 0,
                f"expected no issues, got {issues!r}",
            )
            summary = report.get("summary")
            record(
                "basic.report_summary",
                isinstance(summary, dict)
                and summary.get("module_count") == 2
                and summary.get("page_count") == 2
                and summary.get("example_count") == 1
                and summary.get("issue_count") == 0,
                f"unexpected summary: {summary!r}",
            )

        first_snapshot = snapshot_dir(out)
        result2 = run_build(src, out, report_path)
        second_snapshot = snapshot_dir(out)
        record(
            "basic.repeat_exit_code",
            result2.returncode == 0,
            f"second run failed: {result2.returncode}, stderr={result2.stderr!r}",
        )
        record(
            "basic.repeat_bytes_identical",
            len(first_snapshot) > 0 and first_snapshot == second_snapshot,
            "second run produced different bytes or empty output set",
        )


def test_markdown_slugs_rendering_and_escaping():
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        src = tmp_path / "src"
        out = tmp_path / "site"
        report_path = report_path_for(out)

        markdown = (
            "# Hello, World! 你好_ok\n\n"
            "Paragraph with <tag> & stuff.\n\n"
            "- item one\n"
            "- item two\n\n"
            "## Sub Heading\n\n"
            "Link to [Sub Heading](md-doc#sub-heading).\n"
        )

        create_module(
            src,
            "mod-md",
            [
                (
                    "md-doc",
                    "Markdown Test",
                    1,
                    "md-doc.md",
                    markdown,
                )
            ],
            [],
        )

        result = run_build(src, out, report_path)
        record(
            "markdown.exit_code",
            result.returncode == 0,
            f"expected exit code 0, got {result.returncode}; stderr={result.stderr!r}",
        )

        page = Path(out) / "md-doc.html"
        record("markdown.page_exists", page.is_file(), f"missing {page}")
        html = page.read_text(encoding="utf-8") if page.is_file() else ""

        record(
            "markdown.h1_slug",
            'id="hello-world-你好_ok"' in html,
            "h1 slug not generated as expected",
        )
        record(
            "markdown.h2_slug",
            'id="sub-heading"' in html,
            "h2 slug not generated as expected",
        )
        record(
            "markdown.escaped_tag",
            "&lt;tag&gt;" in html and "<tag>" not in html,
            "HTML special characters not escaped correctly",
        )
        record(
            "markdown.escaped_amp",
            "&amp;" in html,
            "ampersand not escaped",
        )
        record(
            "markdown.list_rendered",
            "<li>item one</li>" in html and "<li>item two</li>" in html,
            "markdown list not rendered as HTML list items",
        )
        record(
            "markdown.anchor_link",
            'href="md-doc.html#sub-heading"' in html,
            "anchor link not rendered",
        )

        report = load_json_file(report_path) if report_path.is_file() else None
        record(
            "markdown.report_accepted",
            isinstance(report, dict) and report.get("accepted") is True,
            f"report not accepted: {report!r}",
        )


def test_invalid_input_bad_module_json():
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        src = tmp_path / "src"
        out = tmp_path / "site"
        report_path = report_path_for(out)

        write_raw_module_json(src, "bad-mod", "{ this is not valid json")
        result = run_build(src, out, report_path)
        check_invalid_input("invalid_json", result, out, report_path)


def test_blocked_broken_link():
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        src = tmp_path / "src"
        out = tmp_path / "site"
        report_path = report_path_for(out)

        create_module(
            src,
            "mod-link",
            [
                (
                    "doc-link",
                    "Doc Link",
                    1,
                    "doc-link.md",
                    "# Doc Link\n\n[Missing](missing-doc)\n",
                )
            ],
            [],
        )

        result = run_build(src, out, report_path)
        report = check_blocked("broken_link", result, out, report_path, required_codes=[])
        if isinstance(report, dict):
            issues = report.get("issues")
            record(
                "broken_link.has_issue",
                isinstance(issues, list) and len(issues) >= 1,
                f"expected at least one issue, got {issues!r}",
            )


def main():
    global WORKSPACE
    if len(sys.argv) < 2:
        record("args.workspace_provided", False, "missing workspace_dir argument")
        WORKSPACE = os.getcwd()
    else:
        WORKSPACE = os.path.abspath(sys.argv[1])
        record("args.workspace_provided", True, "")

    if WORKSPACE and os.path.isdir(WORKSPACE):
        record("args.workspace_exists", True, "")
    else:
        record("args.workspace_exists", False, f"workspace not found: {WORKSPACE}")

    tests = [
        test_basic_build_and_determinism,
        test_markdown_slugs_rendering_and_escaping,
        test_invalid_input_bad_module_json,
        test_blocked_broken_link,
    ]
    for fn in tests:
        try:
            fn()
        except Exception as e:
            record(f"test.{fn.__name__}.exception", False, f"{type(e).__name__}: {e}")

    passed = bool(CHECKS) and all(c.get("pass") for c in CHECKS) and not FAILURES
    result = {"pass": passed, "checks": CHECKS, "failures": FAILURES}
    sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        try:
            record("script.unhandled_exception", False, f"{type(e).__name__}: {e}")
        except Exception:
            pass
        result = {"pass": False, "checks": CHECKS, "failures": FAILURES or [f"unhandled: {e}"]}
        sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
        sys.exit(1)
