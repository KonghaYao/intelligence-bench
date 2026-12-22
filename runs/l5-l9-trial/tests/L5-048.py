import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from copy import deepcopy
from pathlib import Path

CHECKS = []
FAILURES = []
WORKSPACE = None


def record(name, fn):
    try:
        fn()
        CHECKS.append({"name": name, "pass": True})
    except Exception as exc:
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append(f"{name}: {type(exc).__name__}: {exc}")


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def run_cli(args, timeout=45):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(WORKSPACE)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "plugin_builder", *args],
        cwd=str(WORKSPACE),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )


def read_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )


def tree_bytes(root):
    result = {}
    root = Path(root)
    if not root.exists():
        return result
    for path in sorted(root.rglob("*")):
        if path.is_file():
            result[path.relative_to(root).as_posix()] = path.read_bytes()
    return result


def snapshot_tree(root):
    result = {}
    root = Path(root)
    if not root.exists():
        return result
    for path in sorted(root.rglob("*")):
        if path.is_file():
            st = path.stat()
            result[path.relative_to(root).as_posix()] = (
                st.st_size,
                st.st_mtime_ns,
                sha256_file(path),
            )
    return result


def main_source(provides):
    lines = [
        "def register(ctx):",
        "    def make_handler(command_name):",
        "        def handler(args):",
        "            return {",
        '                "ok": True,',
        '                "command": command_name,',
        '                "plugin": ctx["plugin_id"],',
        '                "config": ctx["config"],',
        '                "args": args,',
        '                "nested": [1, {"x": 2}],',
        "            }",
        "        return handler",
        f"    return {{name: make_handler(name) for name in {list(provides)!r}}}",
        "",
    ]
    return "\n".join(lines)


def expected_smoke_result(plugin_id, command, config, args):
    return {
        "ok": True,
        "command": command,
        "plugin": plugin_id,
        "config": deepcopy(config),
        "args": deepcopy(args),
        "nested": [1, {"x": 2}],
    }


def create_plugin(
    src_dir,
    plugin_id,
    directory=None,
    version="1.0.0",
    api_version=1,
    requires=None,
    provides=None,
    config=None,
    smoke=True,
    smoke_command=None,
    smoke_args=None,
    smoke_expect_override=None,
):
    src_dir = Path(src_dir)
    directory = directory if directory is not None else plugin_id
    plugin_dir = src_dir / directory
    plugin_dir.mkdir(parents=True, exist_ok=True)

    if provides is None:
        provides = ["run_" + plugin_id]
    if config is None:
        config = {"tag": plugin_id, "level": 1}
    if smoke_args is None:
        smoke_args = {"n": 1}

    data = {
        "id": plugin_id,
        "version": version,
        "api_version": api_version,
        "provides": list(provides),
        "config": deepcopy(config),
    }
    if requires is not None:
        data["requires"] = deepcopy(requires)
    if smoke:
        command = smoke_command if smoke_command is not None else provides[0]
        expect = expected_smoke_result(
            plugin_id, command, config, smoke_args
        )
        if smoke_expect_override is not None:
            expect = deepcopy(smoke_expect_override)
        data["smoke"] = {
            "command": command,
            "args": deepcopy(smoke_args),
            "expect": expect,
        }

    write_json(plugin_dir / "plugin.json", data)
    (plugin_dir / "main.py").write_text(
        main_source(provides), encoding="utf-8"
    )
    return data


def create_base_fixture(root, no_smoke_ids=()):
    root = Path(root)
    src = root / "plugins"
    src.mkdir(parents=True, exist_ok=True)

    create_plugin(
        src,
        "a",
        provides=["run_z"],
        smoke="a" not in no_smoke_ids,
    )
    create_plugin(
        src,
        "b",
        requires=[{"plugin": "a", "constraint": ">=1.0.0"}],
        provides=["run_a"],
        smoke="b" not in no_smoke_ids,
    )
    create_plugin(
        src,
        "c",
        requires=[
            {"plugin": "a", "constraint": ">=1.0.0,<2.0.0,=1.0.0"}
        ],
        provides=["run_m"],
        smoke="c" not in no_smoke_ids,
    )

    host = root / "host.json"
    write_json(host, {"host_id": "host-1", "api_version": 1})
    return src, host


def build_args(src, host, out):
    return [
        "build",
        "--src",
        str(src),
        "--host",
        str(host),
        "--out",
        str(out),
    ]


def verify_args(dist, report):
    return [
        "verify",
        "--dist",
        str(dist),
        "--report",
        str(report),
    ]


def build_ok(root):
    src, host = create_base_fixture(root)
    out = Path(root) / "dist"
    proc = run_cli(build_args(src, host, out))
    require(
        proc.returncode == 0,
        f"successful fixture build returned {proc.returncode}, "
        f"stderr={proc.stderr[:500]!r}",
    )
    return src, host, out


def issue_codes(report):
    require("issues" in report, "report missing issues")
    issues = report["issues"]
    require(isinstance(issues, list), "issues is not a list")
    codes = []
    for item in issues:
        if isinstance(item, dict):
            require("code" in item, f"issue missing code: {item!r}")
            codes.append(item["code"])
        else:
            codes.append(str(item))
    return codes


def validate_issue_order(issues):
    require(isinstance(issues, list), "issues must be a list")
    keys = []
    for item in issues:
        require(isinstance(item, dict), f"issue must be object: {item!r}")
        for key in ("code", "plugin", "detail"):
            require(key in item, f"issue missing {key}: {item!r}")
        code = item["code"]
        plugin = item["plugin"]
        detail = item["detail"]
        require(isinstance(code, str), f"issue code not string: {item!r}")
        require(
            plugin is None or isinstance(plugin, str),
            f"issue plugin not string/null: {item!r}",
        )
        require(
            detail is None or isinstance(detail, str),
            f"issue detail not string/null: {item!r}",
        )
        keys.append(
            (
                code,
                "" if plugin is None else plugin,
                "" if detail is None else detail,
            )
        )
    require(keys == sorted(keys), f"issues not sorted: {keys!r}")


def validate_verify_report(report):
    required = {
        "accepted",
        "load_order",
        "smoke_order",
        "command_map",
        "issues",
        "summary",
    }
    missing = required.difference(report.keys())
    require(not missing, f"verify report missing keys: {sorted(missing)}")
    require(isinstance(report["accepted"], bool), "accepted must be bool")
    require(isinstance(report["load_order"], list), "load_order must be list")
    require(isinstance(report["smoke_order"], list), "smoke_order must be list")
    require(isinstance(report["command_map"], dict), "command_map must be dict")
    require(isinstance(report["issues"], list), "issues must be list")
    validate_issue_order(report["issues"])
    require(
        report["accepted"] == (len(report["issues"]) == 0),
        "accepted inconsistent with issues",
    )


def validate_command_map(command_map, expected_owner):
    require(isinstance(command_map, dict), "command_map is not dict")
    keys = list(command_map.keys())
    require(keys == sorted(keys), f"command_map keys not sorted: {keys!r}")
    require(
        set(keys) == set(expected_owner.keys()),
        f"command_map key set mismatch: {keys!r} vs {sorted(expected_owner)}",
    )
    for command, owner in expected_owner.items():
        value = command_map[command]
        if isinstance(value, str):
            require(
                value == owner,
                f"command_map[{command!r}]={value!r}, expected {owner!r}",
            )
        elif isinstance(value, dict):
            matched = any(
                value.get(key) == owner
                for key in ("plugin", "plugin_id", "id")
            )
            require(
                matched,
                f"command_map[{command!r}] does not identify {owner!r}: {value!r}",
            )
        else:
            raise AssertionError(
                f"unexpected command_map value for {command!r}: {value!r}"
            )


def validate_registry(registry):
    require(isinstance(registry, dict), "registry not object")
    require(registry.get("host_id") == "host-1", "wrong host_id")
    require(registry.get("api_version") == 1, "wrong api_version")

    plugins = registry.get("plugins")
    require(isinstance(plugins, list), "registry plugins not list")
    ids = [
        item.get("id")
        for item in plugins
        if isinstance(item, dict)
    ]
    require(len(ids) == len(plugins), "registry plugin item not object")
    require(ids == ["a", "b", "c"], f"plugins not sorted/correct: {ids!r}")

    expected = {
        "a": {
            "version": "1.0.0",
            "requires": [],
            "provides": ["run_z"],
        },
        "b": {
            "version": "1.0.0",
            "requires": [{"plugin": "a", "constraint": ">=1.0.0"}],
            "provides": ["run_a"],
        },
        "c": {
            "version": "1.0.0",
            "requires": [
                {
                    "plugin": "a",
                    "constraint": ">=1.0.0,<2.0.0,=1.0.0",
                }
            ],
            "provides": ["run_m"],
        },
    }

    for item in plugins:
        plugin_id = item["id"]
        require(
            {"id", "version", "requires", "provides"}.issubset(item.keys()),
            f"registry plugin item missing fields: {item!r}",
        )
        require(
            item["version"] == expected[plugin_id]["version"],
            f"wrong version for {plugin_id}",
        )
        require(
            isinstance(item["requires"], list),
            f"requires not list for {plugin_id}",
        )
        require(
            item["requires"] == expected[plugin_id]["requires"],
            f"requires mismatch for {plugin_id}: {item['requires']!r}",
        )
        require(
            item["provides"] == expected[plugin_id]["provides"],
            f"provides mismatch for {plugin_id}: {item['provides']!r}",
        )

    require(
        registry.get("load_order") == ["a", "b", "c"],
        f"wrong load_order: {registry.get('load_order')!r}",
    )

    expected_owner = {
        "run_a": "b",
        "run_m": "c",
        "run_z": "a",
    }
    validate_command_map(registry.get("command_map"), expected_owner)


def validate_plugins_copied_exactly(src, dist):
    src_plugins = Path(src)
    dist_plugins = Path(dist) / "plugins"
    require(dist_plugins.is_dir(), "dist/plugins missing")

    for plugin_dir in sorted(src_plugins.iterdir()):
        if not plugin_dir.is_dir():
            continue
        target = dist_plugins / plugin_dir.name
        require(
            target.is_dir(),
            f"missing copied plugin directory {plugin_dir.name}",
        )
        require(
            tree_bytes(plugin_dir) == tree_bytes(target),
            f"plugin {plugin_dir.name} was not copied byte-for-byte",
        )


def validate_delivery(dist):
    dist = Path(dist)
    delivery_path = dist / "DELIVERY.json"
    require(delivery_path.is_file(), "DELIVERY.json missing")
    delivery = read_json(delivery_path)
    require(isinstance(delivery, dict), "DELIVERY.json not object")
    require("files" in delivery, "DELIVERY.json missing files")
    require("bundle_sha256" in delivery, "DELIVERY missing bundle_sha256")

    files = delivery["files"]
    require(isinstance(files, list), "DELIVERY files not list")
    require(files, "DELIVERY files is empty")

    paths = []
    for entry in files:
        require(isinstance(entry, dict), f"delivery entry not object: {entry!r}")
        for key in ("path", "sha256", "size"):
            require(key in entry, f"delivery entry missing {key}: {entry!r}")
        rel = entry["path"]
        require(isinstance(rel, str) and rel, f"invalid path: {rel!r}")
        rel_path = Path(rel)
        require(not rel_path.is_absolute(), f"absolute delivery path: {rel!r}")
        require(".." not in rel_path.parts, f"escaping delivery path: {rel!r}")
        target = dist / rel_path
        require(target.is_file(), f"delivery listed file missing: {rel!r}")

        actual_size = target.stat().st_size
        actual_hash = sha256_file(target)
        require(
            entry["size"] == actual_size,
            f"size mismatch for {rel}: manifest={entry['size']} actual={actual_size}",
        )
        require(
            entry["sha256"] == actual_hash,
            f"sha256 mismatch for {rel}: manifest={entry['sha256']} actual={actual_hash}",
        )
        paths.append(rel)

    require(paths == sorted(paths), f"DELIVERY files not path-sorted: {paths!r}")
    require(len(paths) == len(set(paths)), "duplicate delivery paths")
    require("DELIVERY.json" not in paths, "DELIVERY lists itself")

    required_plugin_files = {
        p.relative_to(dist).as_posix()
        for p in (dist / "plugins").rglob("*")
        if p.is_file()
    }
    require(
        required_plugin_files.issubset(set(paths)),
        "DELIVERY does not cover all plugin files: "
        f"missing={sorted(required_plugin_files.difference(paths))!r}",
    )

    lines = [f"{entry['path']}:{entry['sha256']}" for entry in files]
    payload_with_trailing_nl = "".join(line + "\n" for line in lines)
    payload_without_trailing_nl = "\n".join(lines)
    candidates = {
        hashlib.sha256(payload_with_trailing_nl.encode("utf-8")).hexdigest(),
        hashlib.sha256(payload_without_trailing_nl.encode("utf-8")).hexdigest(),
    }
    require(
        delivery["bundle_sha256"] in candidates,
        "bundle_sha256 cannot be recomputed from sorted path:sha256 lines",
    )


def assert_invalid_build(root, mutate, name):
    src, host = create_base_fixture(root)
    mutate(root, src, host)
    out = Path(root) / "dist"
    proc = run_cli(build_args(src, host, out))
    require(
        proc.returncode == 2,
        f"{name}: expected exit 2, got {proc.returncode}, "
        f"stderr={proc.stderr[:500]!r}",
    )
    require(
        proc.stderr.startswith(b"INVALID_INPUT:"),
        f"{name}: stderr must start with INVALID_INPUT:, got {proc.stderr[:300]!r}",
    )
    require(not out.exists(), f"{name}: dist was created")


def assert_blocked_build(root, mutate, expected_code, check_repeat=False):
    src, host = create_base_fixture(root)
    mutate(root, src, host)
    out = Path(root) / "dist"
    proc = run_cli(build_args(src, host, out))
    require(
        proc.returncode == 1,
        f"expected exit 1, got {proc.returncode}, stderr={proc.stderr[:500]!r}",
    )
    require(out.is_dir(), "dist directory missing on blocked build")
    files = sorted(
        p.relative_to(out).as_posix()
        for p in out.rglob("*")
        if p.is_file()
    )
    require(
        files == ["acceptance-report.json"],
        f"blocked dist must contain only acceptance-report.json, got {files!r}",
    )
    require(not (out / "registry.json").exists(), "registry.json exists on failure")
    report_path = out / "acceptance-report.json"
    report = read_json(report_path)
    require(isinstance(report, dict), "acceptance report not object")
    require(report.get("accepted") is False, "accepted must be false")
    codes = issue_codes(report)
    require(
        expected_code in codes,
        f"issue {expected_code!r} not found; got {codes!r}",
    )
    if check_repeat:
        first = report_path.read_bytes()
        proc2 = run_cli(build_args(src, host, out))
        require(proc2.returncode == 1, "repeat blocked build did not exit 1")
        require(
            report_path.read_bytes() == first,
            "blocked build report not byte-identical on repeat",
        )


def test_build_success():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        src, host = create_base_fixture(root)
        out = root / "dist"

        proc = run_cli(build_args(src, host, out))
        require(
            proc.returncode == 0,
            f"build failed: rc={proc.returncode}, stderr={proc.stderr[:500]!r}",
        )

        for rel in (
            "acceptance-report.json",
            "registry.json",
            "DELIVERY.json",
        ):
            require((out / rel).is_file(), f"missing {rel}")

        validate_plugins_copied_exactly(src, out)
        validate_registry(read_json(out / "registry.json"))
        validate_delivery(out)

        report = read_json(out / "acceptance-report.json")
        require(report.get("accepted") is True, "build report accepted not true")
        require(
            isinstance(report.get("issues"), list) and report["issues"] == [],
            "build report issues not empty",
        )

        first_tree = tree_bytes(out)
        shutil.rmtree(out)
        proc2 = run_cli(build_args(src, host, out))
        require(
            proc2.returncode == 0,
            f"repeat build failed: rc={proc2.returncode}, stderr={proc2.stderr[:500]!r}",
        )
        second_tree = tree_bytes(out)
        require(
            first_tree == second_tree,
            "build output is not byte-identical across repeated runs",
        )


def test_verify_success_and_immutability():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _, _, dist = build_ok(root)
        before = snapshot_tree(dist)

        report1 = root / "verify-1.json"
        proc1 = run_cli(verify_args(dist, report1))
        require(
            proc1.returncode == 0,
            f"verify failed: rc={proc1.returncode}, stderr={proc1.stderr[:500]!r}",
        )
        require(report1.is_file(), "verify report missing")
        rep1 = read_json(report1)
        validate_verify_report(rep1)

        require(rep1["accepted"] is True, "verify accepted not true")
        require(
            rep1["load_order"] == ["a", "b", "c"],
            f"verify load_order wrong: {rep1['load_order']!r}",
        )
        require(
            rep1["smoke_order"] == ["a", "b", "c"],
            f"verify smoke_order wrong: {rep1['smoke_order']!r}",
        )
        require(rep1["issues"] == [], "verify issues not empty")
        validate_command_map(
            rep1["command_map"],
            {"run_a": "b", "run_m": "c", "run_z": "a"},
        )

        after1 = snapshot_tree(dist)
        require(before == after1, "verify modified dist")

        report2 = root / "verify-2.json"
        proc2 = run_cli(verify_args(dist, report2))
        require(
            proc2.returncode == 0,
            f"repeat verify failed: rc={proc2.returncode}, "
            f"stderr={proc2.stderr[:500]!r}",
        )
        require(
            report1.read_bytes() == report2.read_bytes(),
            "verify report is not byte-identical across repeated runs",
        )
        after2 = snapshot_tree(dist)
        require(before == after2, "repeat verify modified dist")


def test_verify_skips_plugins_without_smoke():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        src, host = create_base_fixture(root, no_smoke_ids={"a"})
        dist = root / "dist"
        proc = run_cli(build_args(src, host, dist))
        require(
            proc.returncode == 0,
            f"build without smoke failed: rc={proc.returncode}, "
            f"stderr={proc.stderr[:500]!r}",
        )
        report_path = root / "verify.json"
        vproc = run_cli(verify_args(dist, report_path))
        require(
            vproc.returncode == 0,
            f"verify without smoke failed: rc={vproc.returncode}, "
            f"stderr={vproc.stderr[:500]!r}",
        )
        report = read_json(report_path)
        validate_verify_report(report)
        require(report["accepted"] is True, "accepted should be true")
        require(
            report["load_order"] == ["a", "b", "c"],
            f"wrong load_order: {report['load_order']!r}",
        )
        require(
            report["smoke_order"] == ["b", "c"],
            f"smoke_order should skip a: {report['smoke_order']!r}",
        )
        require(report["issues"] == [], "issues should be empty")


def test_recursive_smoke_mismatch():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        src, host = create_base_fixture(root)

        plugin_json = src / "c" / "plugin.json"
        data = read_json(plugin_json)
        data["smoke"]["expect"]["nested"][1]["x"] = 999
        write_json(plugin_json, data)

        dist = root / "dist"
        bproc = run_cli(build_args(src, host, dist))
        require(
            bproc.returncode == 0,
            f"build failed before recursive smoke test: {bproc.stderr[:500]!r}",
        )

        report_path = root / "verify.json"
        vproc = run_cli(verify_args(dist, report_path))
        require(
            vproc.returncode == 1,
            f"expected verify exit 1 for nested mismatch, got {vproc.returncode}",
        )
        report = read_json(report_path)
        validate_verify_report(report)
        require(report["accepted"] is False, "accepted should be false")
        codes = issue_codes(report)
        require(
            "SMOKE_FAILED" in codes,
            f"SMOKE_FAILED not reported: {codes!r}",
        )
        require(
            "DELIVERY_HASH_MISMATCH" not in codes,
            "unexpected DELIVERY_HASH_MISMATCH for unmodified delivery",
        )


def test_tamper_hash_and_smoke():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _, _, dist = build_ok(root)

        main_path = dist / "plugins" / "b" / "main.py"
        original = main_path.read_text(encoding="utf-8")
        require('"ok": True' in original, "fixture main.py missing expected marker")
        tampered = original.replace('"ok": True', '"ok": None', 1)
        require(len(tampered) == len(original), "tamper should preserve size")
        main_path.write_text(tampered, encoding="utf-8")

        before = snapshot_tree(dist)
        report_path = root / "verify.json"
        proc = run_cli(verify_args(dist, report_path))
        require(
            proc.returncode == 1,
            f"expected exit 1 after tamper, got {proc.returncode}, "
            f"stderr={proc.stderr[:500]!r}",
        )
        require(report_path.is_file(), "verify report missing after tamper")
        report = read_json(report_path)
        validate_verify_report(report)
        require(report["accepted"] is False, "accepted should be false")
        codes = issue_codes(report)
        require(
            "DELIVERY_HASH_MISMATCH" in codes,
            f"DELIVERY_HASH_MISMATCH missing: {codes!r}",
        )
        require(
            "SMOKE_FAILED" in codes,
            f"SMOKE_FAILED missing: {codes!r}",
        )

        after = snapshot_tree(dist)
        require(before == after, "failed verify modified dist")


def test_verify_deleted_plugin_directory():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _, _, dist = build_ok(root)
        shutil.rmtree(dist / "plugins" / "b")

        report_path = root / "verify.json"
        proc = run_cli(verify_args(dist, report_path))
        require(
            proc.returncode == 1,
            f"expected exit 1 after deleting plugin dir, got {proc.returncode}",
        )
        report = read_json(report_path)
        validate_verify_report(report)
        require(report["accepted"] is False, "accepted should be false")
        codes = issue_codes(report)
        require(
            "LOAD_FAILED" in codes,
            f"LOAD_FAILED missing after deleting plugin dir: {codes!r}",
        )


def test_verify_command_mismatch():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _, _, dist = build_ok(root)

        main_path = dist / "plugins" / "c" / "main.py"
        with open(main_path, "a", encoding="utf-8") as fh:
            fh.write("\ndef register(ctx):\n    return {}\n")

        report_path = root / "verify.json"
        proc = run_cli(verify_args(dist, report_path))
        require(
            proc.returncode == 1,
            f"expected exit 1 for command mismatch, got {proc.returncode}",
        )
        report = read_json(report_path)
        validate_verify_report(report)
        require(report["accepted"] is False, "accepted should be false")
        codes = issue_codes(report)
        require(
            "COMMAND_MISMATCH" in codes,
            f"COMMAND_MISMATCH missing: {codes!r}",
        )


def test_verify_missing_registry():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _, _, dist = build_ok(root)
        (dist / "registry.json").unlink()

        report_path = root / "verify.json"
        proc = run_cli(verify_args(dist, report_path))
        require(
            proc.returncode == 2,
            f"missing registry must exit 2, got {proc.returncode}, "
            f"stderr={proc.stderr[:500]!r}",
        )


def test_verify_invalid_registry_json():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _, _, dist = build_ok(root)
        (dist / "registry.json").write_text("{broken", encoding="utf-8")

        report_path = root / "verify.json"
        proc = run_cli(verify_args(dist, report_path))
        require(
            proc.returncode == 2,
            f"invalid registry JSON must exit 2, got {proc.returncode}, "
            f"stderr={proc.stderr[:500]!r}",
        )


def test_verify_invalid_registry_schema():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _, _, dist = build_ok(root)
        write_json(dist / "registry.json", {"host_id": "host-1"})

        report_path = root / "verify.json"
        proc = run_cli(verify_args(dist, report_path))
        require(
            proc.returncode == 2,
            f"invalid registry schema must exit 2, got {proc.returncode}, "
            f"stderr={proc.stderr[:500]!r}",
        )


def test_blocked_missing_dependency():
    with tempfile.TemporaryDirectory() as td:
        def mutate(root, src, host):
            path = src / "b" / "plugin.json"
            data = read_json(path)
            data["requires"] = [
                {"plugin": "missing", "constraint": ">=1.0.0"}
            ]
            write_json(path, data)

        assert_blocked_build(
            Path(td), mutate, "MISSING_DEPENDENCY", check_repeat=True
        )


def test_blocked_dependency_cycle():
    with tempfile.TemporaryDirectory() as td:
        def mutate(root, src, host):
            path = src / "a" / "plugin.json"
            data = read_json(path)
            data["requires"] = [
                {"plugin": "b", "constraint": ">=1.0.0"}
            ]
            write_json(path, data)

        assert_blocked_build(Path(td), mutate, "DEPENDENCY_CYCLE")


def test_blocked_version_unsatisfied():
    with tempfile.TemporaryDirectory() as td:
        def mutate(root, src, host):
            path = src / "b" / "plugin.json"
            data = read_json(path)
            data["requires"] = [
                {"plugin": "a", "constraint": ">=2.0.0"}
            ]
            write_json(path, data)

        assert_blocked_build(Path(td), mutate, "VERSION_UNSATISFIED")


def test_blocked_command_conflict():
    with tempfile.TemporaryDirectory() as td:
        def mutate(root, src, host):
            path = src / "c" / "plugin.json"
            data = read_json(path)
            data["provides"] = ["run_z"]
            data.pop("smoke", None)
            write_json(path, data)

        assert_blocked_build(Path(td), mutate, "COMMAND_CONFLICT")


def test_blocked_api_mismatch():
    with tempfile.TemporaryDirectory() as td:
        def mutate(root, src, host):
            path = src / "c" / "plugin.json"
            data = read_json(path)
            data["api_version"] = 2
            write_json(path, data)

        assert_blocked_build(Path(td), mutate, "API_MISMATCH")


def test_blocked_duplicate_plugin():
    with tempfile.TemporaryDirectory() as td:
        def mutate(root, src, host):
            create_plugin(
                src,
                "a",
                directory="zdup",
                provides=["run_dup"],
            )

        assert_blocked_build(Path(td), mutate, "DUPLICATE_PLUGIN")


def test_invalid_corrupt_plugin_json():
    with tempfile.TemporaryDirectory() as td:
        def mutate(root, src, host):
            (src / "b" / "plugin.json").write_text("{broken", encoding="utf-8")

        assert_invalid_build(Path(td), mutate, "corrupt plugin json")


def test_invalid_missing_provides():
    with tempfile.TemporaryDirectory() as td:
        def mutate(root, src, host):
            path = src / "c" / "plugin.json"
            data = read_json(path)
            data.pop("provides", None)
            write_json(path, data)

        assert_invalid_build(Path(td), mutate, "missing provides")


def test_invalid_missing_main():
    with tempfile.TemporaryDirectory() as td:
        def mutate(root, src, host):
            (src / "a" / "main.py").unlink()

        assert_invalid_build(Path(td), mutate, "missing main.py")


def test_invalid_plugin_version_structure():
    with tempfile.TemporaryDirectory() as td:
        def mutate(root, src, host):
            path = src / "a" / "plugin.json"
            data = read_json(path)
            data["version"] = "1.2"
            write_json(path, data)

        assert_invalid_build(Path(td), mutate, "malformed version")


def test_invalid_host_json():
    with tempfile.TemporaryDirectory() as td:
        def mutate(root, src, host):
            host.write_text("{broken", encoding="utf-8")

        assert_invalid_build(Path(td), mutate, "corrupt host json")


def test_invalid_host_structure():
    with tempfile.TemporaryDirectory() as td:
        def mutate(root, src, host):
            write_json(host, {"host_id": "host-1"})

        assert_invalid_build(Path(td), mutate, "host missing api_version")


def main():
    global WORKSPACE

    if len(sys.argv) != 2:
        result = {
            "pass": False,
            "checks": [],
            "failures": ["usage: python3 check.py <workspace_dir>"],
        }
        print(json.dumps(result, ensure_ascii=False))
        return 1

    WORKSPACE = Path(sys.argv[1]).resolve()

    tests = [
        ("build_success_contract", test_build_success),
        ("verify_success_and_immutability", test_verify_success_and_immutability),
        ("verify_skips_plugins_without_smoke", test_verify_skips_plugins_without_smoke),
        ("recursive_smoke_mismatch", test_recursive_smoke_mismatch),
        ("tamper_hash_and_smoke", test_tamper_hash_and_smoke),
        ("verify_deleted_plugin_directory", test_verify_deleted_plugin_directory),
        ("verify_command_mismatch", test_verify_command_mismatch),
        ("verify_missing_registry", test_verify_missing_registry),
        ("verify_invalid_registry_json", test_verify_invalid_registry_json),
        ("verify_invalid_registry_schema", test_verify_invalid_registry_schema),
        ("blocked_missing_dependency", test_blocked_missing_dependency),
        ("blocked_dependency_cycle", test_blocked_dependency_cycle),
        ("blocked_version_unsatisfied", test_blocked_version_unsatisfied),
        ("blocked_command_conflict", test_blocked_command_conflict),
        ("blocked_api_mismatch", test_blocked_api_mismatch),
        ("blocked_duplicate_plugin", test_blocked_duplicate_plugin),
        ("invalid_corrupt_plugin_json", test_invalid_corrupt_plugin_json),
        ("invalid_missing_provides", test_invalid_missing_provides),
        ("invalid_missing_main", test_invalid_missing_main),
        ("invalid_plugin_version_structure", test_invalid_plugin_version_structure),
        ("invalid_host_json", test_invalid_host_json),
        ("invalid_host_structure", test_invalid_host_structure),
    ]

    for name, fn in tests:
        record(name, fn)

    passed = len(CHECKS) == len(tests) and not FAILURES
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
        result = {
            "pass": False,
            "checks": CHECKS,
            "failures": FAILURES + [f"fatal: {type(exc).__name__}: {exc}"],
        }
        print(json.dumps(result, ensure_ascii=False))
        sys.exit(1)
