from __future__ import annotations

import hashlib
import heapq
import importlib.util
import json
import re
import shutil
import sys
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any


VERSION_RE = re.compile(r"^([0-9]+)\.([0-9]+)\.([0-9]+)$")
CONSTRAINT_RE = re.compile(r"^(>=|<|=)([0-9]+\.[0-9]+\.[0-9]+)$")


class InputError(Exception):
    pass


@dataclass
class Plugin:
    source_dir: Path
    plugin_id: str
    version: str
    api_version: int
    requires: list[dict[str, str]]
    provides: list[str]
    config: dict[str, Any]
    smoke: dict[str, Any] | None


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _read_json(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle, parse_constant=_reject_json_constant)
    except FileNotFoundError as exc:
        raise InputError(f"file not found: {path}") from exc
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        raise InputError(f"invalid JSON file {path}: {exc}") from exc


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        indent=2,
        allow_nan=False,
    ) + "\n"
    path.write_text(text, encoding="utf-8")


def _is_nonempty_string(value: Any) -> bool:
    return isinstance(value, str) and len(value) > 0


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_safe_plugin_id(value: Any) -> bool:
    return (
        _is_nonempty_string(value)
        and value not in (".", "..")
        and "/" not in value
        and "\\" not in value
        and "\x00" not in value
    )


def _parse_version(value: Any) -> tuple[int, int, int]:
    if not isinstance(value, str):
        raise InputError("version must be a string")
    match = VERSION_RE.fullmatch(value)
    if match is None:
        raise InputError(f"invalid version: {value!r}")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _validate_constraint(value: Any) -> list[tuple[str, tuple[int, int, int]]]:
    if not isinstance(value, str) or not value:
        raise InputError("constraint must be a non-empty string")
    result: list[tuple[str, tuple[int, int, int]]] = []
    for raw_part in value.split(","):
        part = raw_part.strip()
        if not part:
            raise InputError(f"invalid constraint: {value!r}")
        match = CONSTRAINT_RE.fullmatch(part)
        if match is None:
            raise InputError(f"invalid constraint: {value!r}")
        operator = match.group(1)
        version = _parse_version(match.group(2))
        result.append((operator, version))
    return result


def _constraint_satisfied(version: str, constraint: str) -> bool:
    current = _parse_version(version)
    for operator, expected in _validate_constraint(constraint):
        if operator == ">=" and not (current >= expected):
            return False
        if operator == "<" and not (current < expected):
            return False
        if operator == "=" and not (current == expected):
            return False
    return True


def _validate_smoke(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise InputError("smoke must be a JSON object")
    command = value.get("command")
    if not _is_nonempty_string(command):
        raise InputError("smoke.command must be a non-empty string")
    args = value.get("args")
    if not isinstance(args, dict):
        raise InputError("smoke.args must be a JSON object")
    if "expect" not in value:
        raise InputError("smoke.expect is required")
    return {"command": command, "args": args, "expect": value["expect"]}


def _validate_plugin_object(obj: Any, source_dir: Path) -> Plugin:
    if not isinstance(obj, dict):
        raise InputError(f"plugin.json in {source_dir.name} must be a JSON object")

    plugin_id = obj.get("id")
    if not _is_safe_plugin_id(plugin_id):
        raise InputError(f"invalid plugin id in {source_dir.name}")

    version = obj.get("version")
    _parse_version(version)

    api_version = obj.get("api_version")
    if not _is_int(api_version):
        raise InputError(f"invalid api_version in plugin '{plugin_id}'")

    if "provides" not in obj or not isinstance(obj.get("provides"), list):
        raise InputError(f"provides must be an array in plugin '{plugin_id}'")
    provides: list[str] = []
    for command in obj["provides"]:
        if not _is_nonempty_string(command):
            raise InputError(f"invalid command name in plugin '{plugin_id}'")
        provides.append(command)

    raw_requires = obj.get("requires", [])
    if not isinstance(raw_requires, list):
        raise InputError(f"requires must be an array in plugin '{plugin_id}'")
    requires: list[dict[str, str]] = []
    for index, item in enumerate(raw_requires):
        if not isinstance(item, dict):
            raise InputError(
                f"requires[{index}] must be an object in plugin '{plugin_id}'"
            )
        dependency = item.get("plugin")
        constraint = item.get("constraint")
        if not _is_safe_plugin_id(dependency):
            raise InputError(
                f"requires[{index}].plugin is invalid in plugin '{plugin_id}'"
            )
        _validate_constraint(constraint)
        requires.append({"plugin": dependency, "constraint": constraint})

    config: dict[str, Any] = {}
    if "config" in obj:
        if not isinstance(obj["config"], dict):
            raise InputError(f"config must be an object in plugin '{plugin_id}'")
        config = obj["config"]

    smoke = None
    if "smoke" in obj:
        smoke = _validate_smoke(obj["smoke"])

    return Plugin(
        source_dir=source_dir,
        plugin_id=plugin_id,
        version=version,
        api_version=api_version,
        requires=requires,
        provides=provides,
        config=config,
        smoke=smoke,
    )


def _validate_host(obj: Any) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise InputError("host.json must be a JSON object")
    host_id = obj.get("host_id")
    api_version = obj.get("api_version")
    if not _is_nonempty_string(host_id):
        raise InputError("host_id must be a non-empty string")
    if not _is_int(api_version):
        raise InputError("host api_version must be an integer")
    return {"host_id": host_id, "api_version": api_version}


def _load_inputs(src_path: str, host_path: str) -> tuple[dict[str, Any], list[Plugin]]:
    host_file = Path(host_path)
    host = _validate_host(_read_json(host_file))

    src = Path(src_path)
    if not src.is_dir():
        raise InputError(f"source directory not found: {src}")

    directories = sorted(
        (entry for entry in src.iterdir() if entry.is_dir()),
        key=lambda value: value.name,
    )

    plugins: list[Plugin] = []
    for directory in directories:
        plugin_json = directory / "plugin.json"
        if not plugin_json.is_file():
            raise InputError(f"missing plugin.json in directory '{directory.name}'")
        obj = _read_json(plugin_json)
        plugin = _validate_plugin_object(obj, directory)
        main_file = directory / "main.py"
        if not main_file.is_file():
            raise InputError(f"missing main.py in plugin '{plugin.plugin_id}'")
        plugins.append(plugin)

    return host, plugins


def _sort_issues(issues: list[dict[str, str]]) -> list[dict[str, str]]:
    return sorted(
        issues,
        key=lambda item: (item["code"], item["plugin"], item["detail"]),
    )


def _make_summary(issues: list[dict[str, str]], **extra: Any) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for issue in issues:
        code = issue["code"]
        counts[code] = counts.get(code, 0) + 1
    summary: dict[str, Any] = {
        "issue_count": len(issues),
        "issue_counts": counts,
    }
    summary.update(extra)
    return summary


def _build_report(
    accepted: bool, issues: list[dict[str, str]], plugin_count: int
) -> dict[str, Any]:
    ordered = _sort_issues(issues)
    return {
        "accepted": accepted,
        "issues": ordered,
        "summary": _make_summary(ordered, plugin_count=plugin_count),
    }


def _analyze_plugins(
    host: dict[str, Any], plugins: list[Plugin]
) -> tuple[list[dict[str, str]], list[str], dict[str, str]]:
    issues: list[dict[str, str]] = []

    counts = Counter(plugin.plugin_id for plugin in plugins)
    for plugin_id in sorted(counts):
        if counts[plugin_id] > 1:
            issues.append(
                {
                    "code": "DUPLICATE_PLUGIN",
                    "plugin": plugin_id,
                    "detail": f"plugin id declared {counts[plugin_id]} times",
                }
            )

    by_id: dict[str, Plugin] = {}
    for plugin in plugins:
        if plugin.plugin_id not in by_id:
            by_id[plugin.plugin_id] = plugin

    for plugin_id in sorted(by_id):
        plugin = by_id[plugin_id]
        if plugin.api_version != host["api_version"]:
            issues.append(
                {
                    "code": "API_MISMATCH",
                    "plugin": plugin_id,
                    "detail": (
                        f"expected api_version {host['api_version']}, "
                        f"got {plugin.api_version}"
                    ),
                }
            )

    command_providers: dict[str, set[str]] = defaultdict(set)
    for plugin_id in sorted(by_id):
        plugin = by_id[plugin_id]
        for command in plugin.provides:
            command_providers[command].add(plugin_id)

    for command in sorted(command_providers):
        providers = sorted(command_providers[command])
        if len(providers) > 1:
            issues.append(
                {
                    "code": "COMMAND_CONFLICT",
                    "plugin": ",".join(providers),
                    "detail": (
                        f"command {command!r} provided by {', '.join(providers)}"
                    ),
                }
            )

    dependents: dict[str, set[str]] = {plugin_id: set() for plugin_id in by_id}
    indegree: dict[str, int] = {plugin_id: 0 for plugin_id in by_id}

    for plugin_id in sorted(by_id):
        plugin = by_id[plugin_id]
        dependency_ids: set[str] = set()
        for requirement in plugin.requires:
            dependency_id = requirement["plugin"]
            constraint = requirement["constraint"]
            dependency_ids.add(dependency_id)

            if dependency_id not in by_id:
                issues.append(
                    {
                        "code": "MISSING_DEPENDENCY",
                        "plugin": plugin_id,
                        "detail": (
                            f"missing dependency {dependency_id!r} "
                            f"with constraint {constraint!r}"
                        ),
                    }
                )
                continue

            dependency_plugin = by_id[dependency_id]
            if not _constraint_satisfied(
                dependency_plugin.version, constraint
            ):
                issues.append(
                    {
                        "code": "VERSION_UNSATISFIED",
                        "plugin": plugin_id,
                        "detail": (
                            f"requires {dependency_id} {constraint!r}, "
                            f"found {dependency_plugin.version}"
                        ),
                    }
                )

        existing_dependencies = {
            dependency_id
            for dependency_id in dependency_ids
            if dependency_id in by_id
        }
        indegree[plugin_id] = len(existing_dependencies)
        for dependency_id in existing_dependencies:
            dependents[dependency_id].add(plugin_id)

    heap: list[str] = [
        plugin_id for plugin_id in by_id if indegree[plugin_id] == 0
    ]
    heapq.heapify(heap)
    load_order: list[str] = []

    while heap:
        current = heapq.heappop(heap)
        load_order.append(current)
        for dependent in sorted(dependents[current]):
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                heapq.heappush(heap, dependent)

    if len(load_order) != len(by_id):
        unresolved = sorted(
            plugin_id for plugin_id in by_id if indegree[plugin_id] > 0
        )
        issues.append(
            {
                "code": "DEPENDENCY_CYCLE",
                "plugin": "",
                "detail": "dependency cycle involving: " + ", ".join(unresolved),
            }
        )

    command_map: dict[str, str] = {}
    for plugin_id in sorted(by_id):
        for command in by_id[plugin_id].provides:
            command_map.setdefault(command, plugin_id)

    return issues, load_order, dict(sorted(command_map.items()))


def _reset_directory(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _bundle_sha256(entries: list[dict[str, Any]]) -> str:
    ordered = sorted(entries, key=lambda item: item["path"])
    text = "\n".join(
        f"{entry['path']}:{entry['sha256']}" for entry in ordered
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _collect_manifest_entries(dist: Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for path in dist.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(dist).as_posix()
        if relative == "DELIVERY.json":
            continue
        entries.append(
            {
                "path": relative,
                "sha256": _sha256_file(path),
                "size": path.stat().st_size,
            }
        )
    entries.sort(key=lambda item: item["path"])
    return entries


def build_command(src: str, host: str, out: str) -> int:
    try:
        host_obj, plugins = _load_inputs(src, host)
    except InputError as exc:
        print(f"INVALID_INPUT: {exc}", file=sys.stderr)
        return 2

    out_path = Path(out)
    issues, load_order, command_map = _analyze_plugins(host_obj, plugins)

    if issues:
        _reset_directory(out_path)
        _write_json(
            out_path / "acceptance-report.json",
            _build_report(False, issues, len(plugins)),
        )
        return 1

    by_id = {plugin.plugin_id: plugin for plugin in plugins}

    _reset_directory(out_path)
    plugins_out = out_path / "plugins"
    plugins_out.mkdir(parents=True, exist_ok=True)

    for plugin_id in sorted(by_id):
        plugin = by_id[plugin_id]
        shutil.copytree(
            plugin.source_dir,
            plugins_out / plugin_id,
            copy_function=shutil.copy2,
        )

    registry_plugins: list[dict[str, Any]] = []
    for plugin_id in sorted(by_id):
        plugin = by_id[plugin_id]
        registry_plugins.append(
            {
                "id": plugin.plugin_id,
                "version": plugin.version,
                "requires": [dict(item) for item in plugin.requires],
                "provides": list(plugin.provides),
            }
        )

    registry = {
        "host_id": host_obj["host_id"],
        "api_version": host_obj["api_version"],
        "plugins": registry_plugins,
        "command_map": command_map,
        "load_order": load_order,
    }
    _write_json(out_path / "registry.json", registry)

    _write_json(
        out_path / "acceptance-report.json",
        _build_report(True, [], len(plugins)),
    )

    manifest_entries = _collect_manifest_entries(out_path)
    delivery = {
        "files": manifest_entries,
        "bundle_sha256": _bundle_sha256(manifest_entries),
    }
    _write_json(out_path / "DELIVERY.json", delivery)
    return 0


def _validate_registry(obj: Any) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise InputError("registry must be a JSON object")

    host_id = obj.get("host_id")
    api_version = obj.get("api_version")
    plugins = obj.get("plugins")
    command_map = obj.get("command_map")
    load_order = obj.get("load_order")

    if not _is_nonempty_string(host_id):
        raise InputError("invalid registry host_id")
    if not _is_int(api_version):
        raise InputError("invalid registry api_version")
    if not isinstance(plugins, list):
        raise InputError("registry plugins must be an array")
    if not isinstance(command_map, dict):
        raise InputError("registry command_map must be an object")
    if not isinstance(load_order, list):
        raise InputError("registry load_order must be an array")

    plugin_ids: list[str] = []
    for index, plugin in enumerate(plugins):
        if not isinstance(plugin, dict):
            raise InputError(f"registry plugins[{index}] must be an object")
        plugin_id = plugin.get("id")
        if not _is_safe_plugin_id(plugin_id):
            raise InputError(f"invalid plugin id at registry plugins[{index}]")
        plugin_ids.append(plugin_id)

        _parse_version(plugin.get("version"))

        provides = plugin.get("provides")
        if not isinstance(provides, list):
            raise InputError(f"invalid provides for plugin '{plugin_id}'")
        for command in provides:
            if not _is_nonempty_string(command):
                raise InputError(
                    f"invalid provided command for plugin '{plugin_id}'"
                )

        requires = plugin.get("requires")
        if not isinstance(requires, list):
            raise InputError(f"invalid requires for plugin '{plugin_id}'")
        for item in requires:
            if not isinstance(item, dict):
                raise InputError(
                    f"invalid requirement entry for plugin '{plugin_id}'"
                )
            dependency = item.get("plugin")
            constraint = item.get("constraint")
            if not _is_safe_plugin_id(dependency):
                raise InputError(
                    f"invalid required plugin for plugin '{plugin_id}'"
                )
            _validate_constraint(constraint)

    if len(set(plugin_ids)) != len(plugin_ids):
        raise InputError("duplicate plugin id in registry")

    for key, value in command_map.items():
        if not _is_nonempty_string(key) or not isinstance(value, str):
            raise InputError("invalid registry command_map entry")
        if value not in plugin_ids:
            raise InputError("registry command_map references unknown plugin")

    if not all(isinstance(item, str) for item in load_order):
        raise InputError("registry load_order entries must be strings")
    if len(load_order) != len(plugin_ids) or set(load_order) != set(plugin_ids):
        raise InputError("registry load_order must contain every plugin once")

    return obj


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _plugin_from_manifest_path(relative: str) -> str:
    parts = PurePosixPath(relative).parts
    if len(parts) >= 2 and parts[0] == "plugins":
        return parts[1]
    return ""


def _verify_delivery(dist: Path, issues: list[dict[str, str]]) -> None:
    delivery_path = dist / "DELIVERY.json"
    try:
        delivery_obj = _read_json(delivery_path)
    except InputError:
        issues.append(
            {
                "code": "DELIVERY_HASH_MISMATCH",
                "plugin": "",
                "detail": "DELIVERY.json is missing or invalid",
            }
        )
        return

    if not isinstance(delivery_obj, dict):
        issues.append(
            {
                "code": "DELIVERY_HASH_MISMATCH",
                "plugin": "",
                "detail": "DELIVERY.json root must be an object",
            }
        )
        return

    files = delivery_obj.get("files")
    if not isinstance(files, list):
        issues.append(
            {
                "code": "DELIVERY_HASH_MISMATCH",
                "plugin": "",
                "detail": "DELIVERY.json files must be an array",
            }
        )
        files = []

    dist_resolved = dist.resolve()
    bundle_entries: list[dict[str, Any]] = []

    for index, entry in enumerate(files):
        if not isinstance(entry, dict):
            issues.append(
                {
                    "code": "DELIVERY_HASH_MISMATCH",
                    "plugin": "",
                    "detail": f"manifest files[{index}] is invalid",
                }
            )
            continue

        relative = entry.get("path")
        expected_sha = entry.get("sha256")
        expected_size = entry.get("size")

        if not isinstance(relative, str) or not relative:
            issues.append(
                {
                    "code": "DELIVERY_HASH_MISMATCH",
                    "plugin": "",
                    "detail": f"manifest files[{index}].path is invalid",
                }
            )
            continue

        plugin_id = _plugin_from_manifest_path(relative)

        if isinstance(expected_sha, str):
            bundle_entries.append({"path": relative, "sha256": expected_sha})

        if (
            not isinstance(expected_sha, str)
            or not _is_int(expected_size)
            or expected_size < 0
        ):
            issues.append(
                {
                    "code": "DELIVERY_HASH_MISMATCH",
                    "plugin": plugin_id,
                    "detail": f"{relative}: invalid manifest hash or size",
                }
            )
            continue

        pure = PurePosixPath(relative)
        if pure.is_absolute() or ".." in pure.parts or "\\" in relative:
            issues.append(
                {
                    "code": "DELIVERY_HASH_MISMATCH",
                    "plugin": plugin_id,
                    "detail": f"{relative}: unsafe manifest path",
                }
            )
            continue

        candidate = (dist / Path(*pure.parts)).resolve()
        if not _is_within(candidate, dist_resolved):
            issues.append(
                {
                    "code": "DELIVERY_HASH_MISMATCH",
                    "plugin": plugin_id,
                    "detail": f"{relative}: path escapes dist directory",
                }
            )
            continue

        if not candidate.is_file():
            issues.append(
                {
                    "code": "DELIVERY_HASH_MISMATCH",
                    "plugin": plugin_id,
                    "detail": f"{relative}: file is missing",
                }
            )
            continue

        try:
            actual_size = candidate.stat().st_size
            actual_sha = _sha256_file(candidate)
        except OSError as exc:
            issues.append(
                {
                    "code": "DELIVERY_HASH_MISMATCH",
                    "plugin": plugin_id,
                    "detail": f"{relative}: cannot read file: {exc}",
                }
            )
            continue

        mismatches: list[str] = []
        if actual_size != expected_size:
            mismatches.append("size")
        if actual_sha != expected_sha:
            mismatches.append("sha256")

        if mismatches:
            issues.append(
                {
                    "code": "DELIVERY_HASH_MISMATCH",
                    "plugin": plugin_id,
                    "detail": f"{relative}: {' and '.join(mismatches)} mismatch",
                }
            )

    expected_bundle = delivery_obj.get("bundle_sha256")
    if not isinstance(expected_bundle, str):
        issues.append(
            {
                "code": "DELIVERY_HASH_MISMATCH",
                "plugin": "",
                "detail": "DELIVERY.json bundle_sha256 is invalid",
            }
        )
    else:
        actual_bundle = _bundle_sha256(bundle_entries)
        if actual_bundle != expected_bundle:
            issues.append(
                {
                    "code": "DELIVERY_HASH_MISMATCH",
                    "plugin": "",
                    "detail": "bundle_sha256 mismatch",
                }
            )


def _exception_detail(exc: BaseException) -> str:
    message = str(exc)
    if message:
        return f"{type(exc).__name__}: {message}"
    return type(exc).__name__


@contextmanager
def _prepend_sys_path(path: Path):
    old_path = list(sys.path)
    sys.path.insert(0, str(path))
    try:
        yield
    finally:
        sys.path[:] = old_path


def _purge_modules_under(directory: Path) -> None:
    root = directory.resolve()
    for name, module in list(sys.modules.items()):
        file_value = getattr(module, "__file__", None)
        if not isinstance(file_value, (str, bytes)):
            continue
        try:
            module_path = Path(file_value).resolve()
            module_path.relative_to(root)
        except (OSError, ValueError):
            continue
        sys.modules.pop(name, None)


def _read_plugin_metadata(dist: Path, plugin_id: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    plugin_dir = dist / "plugins" / plugin_id
    metadata_path = plugin_dir / "plugin.json"
    obj = _read_json(metadata_path)
    if not isinstance(obj, dict):
        raise InputError("plugin.json must be an object")

    config: dict[str, Any] = {}
    if "config" in obj:
        if not isinstance(obj["config"], dict):
            raise InputError("plugin config must be an object")
        config = obj["config"]

    smoke = None
    if "smoke" in obj:
        smoke = _validate_smoke(obj["smoke"])

    return config, smoke


def _json_exactly_equal(left: Any, right: Any) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        if len(left) != len(right):
            return False
        if set(left.keys()) != set(right.keys()):
            return False
        return all(_json_exactly_equal(left[key], right[key]) for key in left)
    if isinstance(left, list):
        if len(left) != len(right):
            return False
        return all(
            _json_exactly_equal(left_item, right_item)
            for left_item, right_item in zip(left, right)
        )
    return left == right


def _verify_plugins(
    dist: Path,
    registry: dict[str, Any],
    issues: list[dict[str, str]],
) -> tuple[list[str], dict[str, str]]:
    load_order: list[str] = list(registry["load_order"])
    plugins_by_id = {
        plugin["id"]: plugin for plugin in registry["plugins"]
    }

    loaded: dict[str, dict[str, Any]] = {}

    for index, plugin_id in enumerate(load_order):
        plugin_dir = dist / "plugins" / plugin_id
        try:
            config, smoke = _read_plugin_metadata(dist, plugin_id)
        except InputError as exc:
            issues.append(
                {
                    "code": "LOAD_FAILED",
                    "plugin": plugin_id,
                    "detail": f"cannot read plugin metadata: {exc}",
                }
            )
            continue

        main_path = plugin_dir / "main.py"
        if not main_path.is_file():
            issues.append(
                {
                    "code": "LOAD_FAILED",
                    "plugin": plugin_id,
                    "detail": "main.py is missing",
                }
            )
            continue

        module_name = f"_plugin_builder_verify_{index}"
        sys.modules.pop(module_name, None)
        module = None

        try:
            with _prepend_sys_path(plugin_dir):
                spec = importlib.util.spec_from_file_location(
                    module_name, main_path
                )
                if spec is None or spec.loader is None:
                    raise ImportError("cannot create import spec")
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                spec.loader.exec_module(module)
        except BaseException as exc:
            sys.modules.pop(module_name, None)
            _purge_modules_under(plugin_dir)
            issues.append(
                {
                    "code": "LOAD_FAILED",
                    "plugin": plugin_id,
                    "detail": f"import failed: {_exception_detail(exc)}",
                }
            )
            continue

        register_function = getattr(module, "register", None)
        if not callable(register_function):
            sys.modules.pop(module_name, None)
            _purge_modules_under(plugin_dir)
            issues.append(
                {
                    "code": "LOAD_FAILED",
                    "plugin": plugin_id,
                    "detail": "register(ctx) is missing or not callable",
                }
            )
            continue

        context = {"plugin_id": plugin_id, "config": config}
        try:
            with _prepend_sys_path(plugin_dir):
                returned = register_function(context)
        except BaseException as exc:
            sys.modules.pop(module_name, None)
            _purge_modules_under(plugin_dir)
            issues.append(
                {
                    "code": "LOAD_FAILED",
                    "plugin": plugin_id,
                    "detail": f"register failed: {_exception_detail(exc)}",
                }
            )
            continue

        sys.modules.pop(module_name, None)
        _purge_modules_under(plugin_dir)

        expected_commands = set(plugins_by_id[plugin_id]["provides"])
        if not isinstance(returned, dict):
            issues.append(
                {
                    "code": "COMMAND_MISMATCH",
                    "plugin": plugin_id,
                    "detail": (
                        "register returned "
                        f"{type(returned).__name__}, expected dict"
                    ),
                }
            )
            commands: dict[Any, Any] = {}
        else:
            commands = returned
            actual_commands = set(commands.keys())
            if actual_commands != expected_commands:
                expected_list = sorted(expected_commands)
                actual_list = sorted(repr(item) for item in actual_commands)
                issues.append(
                    {
                        "code": "COMMAND_MISMATCH",
                        "plugin": plugin_id,
                        "detail": (
                            f"expected {expected_list}, got {actual_list}"
                        ),
                    }
                )
            non_callable = sorted(
                str(command)
                for command in expected_commands
                if command in commands and not callable(commands[command])
            )
            if non_callable:
                issues.append(
                    {
                        "code": "COMMAND_MISMATCH",
                        "plugin": plugin_id,
                        "detail": (
                            "non-callable commands: " + ", ".join(non_callable)
                        ),
                    }
                )

        loaded[plugin_id] = {"commands": commands, "smoke": smoke}

    smoke_order: list[str] = []
    for plugin_id in load_order:
        info = loaded.get(plugin_id)
        if info is None:
            continue
        smoke = info["smoke"]
        if smoke is None:
            continue

        smoke_order.append(plugin_id)
        command_name = smoke["command"]
        command_args = smoke["args"]
        expected = smoke["expect"]
        commands = info["commands"]
        plugin_dir = dist / "plugins" / plugin_id

        command = commands.get(command_name) if isinstance(commands, dict) else None
        if not callable(command):
            issues.append(
                {
                    "code": "SMOKE_FAILED",
                    "plugin": plugin_id,
                    "detail": f"smoke command {command_name!r} is unavailable",
                }
            )
            continue

        try:
            with _prepend_sys_path(plugin_dir):
                result = command(command_args)
        except BaseException as exc:
            issues.append(
                {
                    "code": "SMOKE_FAILED",
                    "plugin": plugin_id,
                    "detail": (
                        f"smoke command {command_name!r} raised "
                        f"{_exception_detail(exc)}"
                    ),
                }
            )
            _purge_modules_under(plugin_dir)
            continue

        _purge_modules_under(plugin_dir)

        if not _json_exactly_equal(result, expected):
            issues.append(
                {
                    "code": "SMOKE_FAILED",
                    "plugin": plugin_id,
                    "detail": (
                        f"smoke command {command_name!r} result does not match expect"
                    ),
                }
            )

    return smoke_order, registry["command_map"]


def verify_command(dist_path: str, report_path: str) -> int:
    dist = Path(dist_path)
    registry_path = dist / "registry.json"

    try:
        registry_obj = _read_json(registry_path)
        registry = _validate_registry(registry_obj)
    except InputError as exc:
        print(f"INVALID_REGISTRY: {exc}", file=sys.stderr)
        return 2

    report = Path(report_path)
    dist_resolved = dist.resolve()
    report_resolved = report.resolve()
    if _is_within(report_resolved, dist_resolved) and report.exists():
        print(
            "INVALID_REPORT: report path would modify an existing file in dist",
            file=sys.stderr,
        )
        return 2

    issues: list[dict[str, str]] = []
    previous_dont_write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True

    try:
        _verify_delivery(dist, issues)
        smoke_order, command_map = _verify_plugins(dist, registry, issues)

        ordered_issues = _sort_issues(issues)
        accepted = len(ordered_issues) == 0
        report_obj = {
            "accepted": accepted,
            "load_order": list(registry["load_order"]),
            "smoke_order": smoke_order,
            "command_map": command_map,
            "issues": ordered_issues,
            "summary": _make_summary(
                ordered_issues,
                plugin_count=len(registry["load_order"]),
                smoke_count=len(smoke_order),
            ),
        }
        _write_json(report, report_obj)
        return 0 if accepted else 1
    finally:
        sys.dont_write_bytecode = previous_dont_write
