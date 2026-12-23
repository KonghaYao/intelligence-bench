#!/usr/bin/env python3
import argparse
import heapq
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


class FormatError(ValueError):
    pass


def parse_version(value):
    if not isinstance(value, str):
        raise FormatError("version must be a string")
    parts = value.split(".")
    if len(parts) != 3:
        raise FormatError("version must have three numeric parts")
    for part in parts:
        if not part or not part.isascii() or not part.isdigit():
            raise FormatError("version parts must be non-negative integers")
    return (int(parts[0]), int(parts[1]), int(parts[2]))


def parse_constraint(value):
    if not isinstance(value, str) or not value:
        raise FormatError("constraint must be a non-empty string")
    if value.startswith("^"):
        op = "^"
        rest = value[1:]
    elif value.startswith("~"):
        op = "~"
        rest = value[1:]
    else:
        op = "="
        rest = value
    base = parse_version(rest)
    return op, base


def version_satisfies(version, op, base):
    b_major, b_minor, _ = base
    if op == "=":
        return version == base
    if op == "^":
        return base <= version < (b_major + 1, 0, 0)
    if op == "~":
        return base <= version < (b_major, b_minor + 1, 0)
    return False


def _load_one_service(services_dir, dir_name):
    rel = f"services/{dir_name}/deps.json"
    path = services_dir / dir_name / "deps.json"
    if not path.is_file():
        return None, [f"{rel}: file is missing"]
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, [f"{rel}: cannot read file: {exc}"]
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, [f"{rel}: invalid JSON: {exc.msg}"]
    if not isinstance(data, dict):
        return None, [f"{rel}: root must be an object"]

    errors = []
    name = data.get("name")
    if not isinstance(name, str) or not name:
        errors.append(f"{rel}: name must be a non-empty string")

    deps = data.get("dependencies")
    clean_deps = {}
    if not isinstance(deps, dict):
        errors.append(f"{rel}: dependencies must be an object")
    else:
        for lib in sorted(deps.keys()):
            constraint = deps[lib]
            if not isinstance(lib, str) or not lib:
                errors.append(f"{rel}: dependency name must be a non-empty string")
                continue
            if not isinstance(constraint, str):
                errors.append(f"{rel}: constraint for {lib} must be a string")
                continue
            try:
                parse_constraint(constraint)
            except FormatError as exc:
                errors.append(f"{rel}: invalid constraint for {lib}: {exc}")
                continue
            clean_deps[lib] = constraint

    local_deps = data.get("local_deps")
    clean_local = []
    if not isinstance(local_deps, list):
        errors.append(f"{rel}: local_deps must be an array")
    else:
        for index, dep in enumerate(local_deps):
            if not isinstance(dep, str) or not dep:
                errors.append(
                    f"{rel}: local_deps[{index}] must be a non-empty string"
                )
            else:
                clean_local.append(dep)

    if errors:
        return None, errors
    return {
        "name": name,
        "dependencies": clean_deps,
        "local_deps": clean_local,
        "directory": dir_name,
    }, []


def _load_registry(workspace):
    rel = "registry/versions.json"
    path = workspace / "registry" / "versions.json"
    if not path.is_file():
        return {}, [f"{rel}: file is missing"]
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return {}, [f"{rel}: cannot read file: {exc}"]
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return {}, [f"{rel}: invalid JSON: {exc.msg}"]
    if not isinstance(data, dict):
        return {}, [f"{rel}: root must be an object"]

    errors = []
    registry = {}
    for lib in sorted(data.keys()):
        versions = data[lib]
        if not isinstance(lib, str) or not lib:
            errors.append(f"{rel}: library name must be a non-empty string")
        if not isinstance(versions, list):
            errors.append(f"{rel}: versions for {lib} must be an array")
            continue
        clean = []
        for index, version in enumerate(versions):
            if not isinstance(version, str):
                errors.append(
                    f"{rel}: version for {lib} at index {index} must be a string"
                )
                continue
            try:
                parse_version(version)
            except FormatError as exc:
                errors.append(
                    f"{rel}: invalid version for {lib} at index {index}: {exc}"
                )
                continue
            clean.append(version)
        registry[lib] = clean

    if errors:
        return {}, sorted(set(errors))
    return registry, []


def load_workspace(workspace):
    workspace_path = Path(workspace)
    errors = []
    directories = []
    services_dir = workspace_path / "services"

    if not services_dir.is_dir():
        errors.append("services directory is missing or is not a directory")
    else:
        try:
            directories = sorted(
                entry.name for entry in services_dir.iterdir() if entry.is_dir()
            )
        except OSError as exc:
            errors.append(f"services directory cannot be read: {exc}")

    records = {}
    if services_dir.is_dir() and directories:
        max_workers = min(32, len(directories))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                directory: executor.submit(
                    _load_one_service, services_dir, directory
                )
                for directory in directories
            }
            for directory in directories:
                try:
                    record, service_errors = futures[directory].result()
                except Exception as exc:
                    record = None
                    service_errors = [
                        f"services/{directory}/deps.json: worker failed: {exc}"
                    ]
                errors.extend(service_errors)
                if record is not None:
                    records[directory] = record

    registry, registry_errors = _load_registry(workspace_path)
    errors.extend(registry_errors)

    services_by_name = {}
    seen_names = {}
    for directory in sorted(records.keys()):
        record = records[directory]
        name = record["name"]
        if name in seen_names:
            errors.append(
                f"duplicate service name {name}: directories "
                f"{seen_names[name]} and {directory}"
            )
        else:
            seen_names[name] = directory
            services_by_name[name] = record

    return {
        "services": services_by_name,
        "registry": registry,
        "errors": sorted(set(errors)),
    }


def topological_order(services):
    names = sorted(services.keys())
    indegree = {name: 0 for name in names}
    dependents = {name: [] for name in names}

    for name in names:
        for dependency in sorted(set(services[name]["local_deps"])):
            if dependency not in services:
                continue
            indegree[name] += 1
            dependents[dependency].append(name)

    heap = [name for name in names if indegree[name] == 0]
    heapq.heapify(heap)
    order = []

    while heap:
        name = heapq.heappop(heap)
        order.append(name)
        for dependent in dependents[name]:
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                heapq.heappush(heap, dependent)

    if len(order) != len(names):
        return [], ["local dependency cycle detected"]
    return order, []


def build_graph_errors(services):
    errors = []
    for name in sorted(services.keys()):
        for dependency in sorted(set(services[name]["local_deps"])):
            if dependency not in services:
                errors.append(
                    f"unknown local dependency: {name} -> {dependency}"
                )
    if errors:
        return sorted(set(errors))
    _, cycle_errors = topological_order(services)
    return cycle_errors


def _resolve_one(service, registry):
    upgrades = {}
    errors = []

    for lib in sorted(service["dependencies"].keys()):
        constraint = service["dependencies"][lib]
        op, base = parse_constraint(constraint)
        best = None
        best_key = None

        for raw_version in registry.get(lib, []):
            parsed = parse_version(raw_version)
            if version_satisfies(parsed, op, base):
                key = (parsed, raw_version)
                if best_key is None or key > best_key:
                    best_key = key
                    best = raw_version

        if best is None:
            errors.append(
                f"service {service['name']}: no available version satisfies "
                f"{lib} {constraint}"
            )
        else:
            upgrades[lib] = best

    return service["name"], upgrades, errors


def resolve_versions(services, registry):
    names = sorted(services.keys())
    upgrades_by_service = {}
    errors = []

    if not names:
        return upgrades_by_service, errors

    max_workers = min(32, len(names))
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            name: executor.submit(_resolve_one, services[name], registry)
            for name in names
        }
        for name in names:
            try:
                service_name, upgrades, service_errors = futures[name].result()
            except Exception as exc:
                errors.append(f"service {name}: resolution failed: {exc}")
                upgrades_by_service[name] = {}
                continue
            upgrades_by_service[service_name] = upgrades
            errors.extend(service_errors)

    ordered_upgrades = {
        name: upgrades_by_service.get(name, {}) for name in names
    }
    return ordered_upgrades, sorted(set(errors))


def assemble_plan_services(services, upgrades_by_service):
    result = {}
    for name in sorted(services.keys()):
        dependencies = services[name]["dependencies"]
        upgrades = upgrades_by_service.get(name, {})
        result[name] = {
            "upgrades": {
                lib: upgrades[lib]
                for lib in sorted(upgrades.keys())
                if lib in dependencies
            },
            "constraints": {
                lib: dependencies[lib] for lib in sorted(dependencies.keys())
            },
        }
    return result


def validate_plan_structure(plan):
    errors = []
    if not isinstance(plan, dict):
        return ["plan: root must be an object"]

    for key in ("ok", "order", "services", "stages", "errors"):
        if key not in plan:
            errors.append(f"plan: missing field {key}")

    if "ok" in plan and not isinstance(plan["ok"], bool):
        errors.append("plan: ok must be a boolean")

    if "order" in plan:
        order = plan["order"]
        if not isinstance(order, list):
            errors.append("plan: order must be an array")
        else:
            for index, name in enumerate(order):
                if not isinstance(name, str):
                    errors.append(
                        f"plan: order[{index}] must be a string"
                    )

    if "services" in plan:
        services = plan["services"]
        if not isinstance(services, dict):
            errors.append("plan: services must be an object")
        else:
            for service_name in sorted(services.keys()):
                service_value = services[service_name]
                if not isinstance(service_name, str):
                    errors.append("plan: service name must be a string")
                if not isinstance(service_value, dict):
                    errors.append(
                        f"plan: services.{service_name} must be an object"
                    )
                    continue
                for field in ("upgrades", "constraints"):
                    if field not in service_value:
                        errors.append(
                            f"plan: services.{service_name} missing {field}"
                        )
                    elif not isinstance(service_value[field], dict):
                        errors.append(
                            f"plan: services.{service_name}.{field} must be an object"
                        )
                    else:
                        mapping = service_value[field]
                        for key in sorted(mapping.keys()):
                            value = mapping[key]
                            if not isinstance(key, str) or not isinstance(value, str):
                                errors.append(
                                    f"plan: services.{service_name}.{field} "
                                    "must map strings to strings"
                                )

    if "stages" in plan:
        stages = plan["stages"]
        if not isinstance(stages, list):
            errors.append("plan: stages must be an array")
        else:
            for index, stage in enumerate(stages):
                if not isinstance(stage, dict):
                    errors.append(f"plan: stages[{index}] must be an object")
                    continue
                if not isinstance(stage.get("name"), str):
                    errors.append(f"plan: stages[{index}].name must be a string")
                if not isinstance(stage.get("parallel"), bool):
                    errors.append(
                        f"plan: stages[{index}].parallel must be a boolean"
                    )
                if stage.get("status") not in ("passed", "failed", "skipped"):
                    errors.append(
                        f"plan: stages[{index}].status is invalid"
                    )

    if "errors" in plan:
        plan_errors = plan["errors"]
        if not isinstance(plan_errors, list):
            errors.append("plan: errors must be an array")
        else:
            for index, item in enumerate(plan_errors):
                if not isinstance(item, str):
                    errors.append(
                        f"plan: errors[{index}] must be a string"
                    )

    return sorted(set(errors))


def validate_plan_content(plan, services, registry):
    errors = []
    actual_names = set(services.keys())
    plan_services = plan["services"]
    plan_names = set(plan_services.keys())

    for name in sorted(actual_names - plan_names):
        errors.append(f"plan: missing service entry {name}")
    for name in sorted(plan_names - actual_names):
        errors.append(f"plan: unknown service entry {name}")

    for name in sorted(actual_names):
        if name not in plan_services:
            continue

        entry = plan_services[name]
        dependencies = services[name]["dependencies"]
        plan_constraints = entry["constraints"]
        plan_upgrades = entry["upgrades"]

        for lib in sorted(dependencies.keys()):
            expected_constraint = dependencies[lib]
            if lib not in plan_constraints:
                errors.append(
                    f"service {name}: missing constraint for {lib}"
                )
            elif plan_constraints[lib] != expected_constraint:
                errors.append(
                    f"service {name}: constraint for {lib} does not match manifest"
                )

        for lib in sorted(plan_constraints.keys()):
            if lib not in dependencies:
                errors.append(
                    f"service {name}: unknown constraint entry for {lib}"
                )

        for lib in sorted(dependencies.keys()):
            actual_constraint = dependencies[lib]
            if lib not in plan_upgrades:
                errors.append(
                    f"service {name}: missing upgrade for {lib}"
                )
                continue

            chosen = plan_upgrades[lib]
            try:
                chosen_version = parse_version(chosen)
            except FormatError:
                errors.append(
                    f"service {name}: invalid chosen version {chosen} for {lib}"
                )
                continue

            available = registry.get(lib, [])
            if chosen not in available:
                errors.append(
                    f"service {name}: chosen version {chosen} for {lib} "
                    "is not available in registry"
                )

            op, base = parse_constraint(actual_constraint)
            if not version_satisfies(chosen_version, op, base):
                errors.append(
                    f"service {name}: chosen version {chosen} for {lib} "
                    f"does not satisfy {actual_constraint}"
                )

        for lib in sorted(plan_upgrades.keys()):
            if lib not in dependencies:
                errors.append(
                    f"service {name}: unexpected upgrade entry for {lib}"
                )

    order = plan["order"]
    seen = set()
    for name in order:
        if name in seen:
            errors.append(f"plan: duplicate service in order: {name}")
        seen.add(name)

    for name in sorted(seen - actual_names):
        errors.append(f"plan: unknown service in order: {name}")
    for name in sorted(actual_names - seen):
        errors.append(f"plan: service missing from order: {name}")

    positions = {}
    for index, name in enumerate(order):
        if name not in positions:
            positions[name] = index

    for name in sorted(actual_names):
        if name not in positions:
            continue
        for dependency in sorted(set(services[name]["local_deps"])):
            if dependency not in actual_names or dependency not in positions:
                continue
            if positions[dependency] >= positions[name]:
                errors.append(
                    f"order violation: {dependency} must appear before {name}"
                )

    return sorted(set(errors))


def write_json_file(path, value):
    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(
        value, ensure_ascii=False, sort_keys=True, indent=2
    ) + "\n"
    output_path.write_text(text, encoding="utf-8")


def make_stages(statuses):
    specs = (
        ("load", True),
        ("graph", False),
        ("resolve", True),
        ("order", False),
        ("verify", False),
    )
    return [
        {
            "name": name,
            "parallel": parallel,
            "status": statuses[name],
        }
        for name, parallel in specs
    ]


def _early_failed_stages(failed_stage):
    stages = {}
    reached_failure = False
    for name in ("load", "graph", "resolve", "order", "verify"):
        if not reached_failure and name == failed_stage:
            stages[name] = "failed"
            reached_failure = True
        elif reached_failure:
            stages[name] = "skipped"
        elif name == failed_stage:
            stages[name] = "failed"
            reached_failure = True
        else:
            stages[name] = "passed"
    return make_stages(stages)


def _write_plan_safely(path, plan):
    try:
        write_json_file(path, plan)
        return True
    except OSError:
        return False


def run_plan(workspace, out_path):
    loaded = load_workspace(workspace)
    if loaded["errors"]:
        stages = _early_failed_stages("load")
        plan = {
            "ok": False,
            "order": [],
            "services": {},
            "stages": stages,
            "errors": loaded["errors"],
        }
        _write_plan_safely(out_path, plan)
        return 2

    services = loaded["services"]
    registry = loaded["registry"]

    graph_errors = build_graph_errors(services)
    if graph_errors:
        stages = _early_failed_stages("graph")
        plan = {
            "ok": False,
            "order": [],
            "services": {},
            "stages": stages,
            "errors": graph_errors,
        }
        _write_plan_safely(out_path, plan)
        return 2

    upgrades_by_service, resolve_errors = resolve_versions(
        services, registry
    )
    order, order_errors = topological_order(services)
    plan_services = assemble_plan_services(services, upgrades_by_service)

    provisional_plan = {
        "ok": True,
        "order": order if not order_errors else [],
        "services": plan_services,
        "stages": [],
        "errors": [],
    }

    content_errors = validate_plan_content(
        provisional_plan, services, registry
    )
    all_errors = sorted(
        set(resolve_errors + order_errors + content_errors)
    )

    statuses = {
        "load": "passed",
        "graph": "passed",
        "resolve": "passed" if not resolve_errors else "failed",
        "order": "passed" if not order_errors else "failed",
        "verify": "passed" if not all_errors else "failed",
    }
    stages = make_stages(statuses)

    plan = {
        "ok": len(all_errors) == 0,
        "order": order if not order_errors else [],
        "services": plan_services,
        "stages": stages,
        "errors": all_errors,
    }

    if not _write_plan_safely(out_path, plan):
        return 2

    if order_errors:
        return 2
    return 0 if plan["ok"] else 1


def _read_plan_file(path):
    plan_path = Path(path)
    if not plan_path.is_file():
        return None, ["plan file is missing or is not a file"]
    try:
        raw = plan_path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, [f"plan file cannot be read: {exc}"]
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, [f"plan file is invalid JSON: {exc.msg}"]
    return data, []


def _print_json(value):
    sys.stdout.write(
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)
        + "\n"
    )


def run_verify(workspace, plan_path):
    loaded = load_workspace(workspace)
    if loaded["errors"]:
        _print_json({"ok": False, "errors": loaded["errors"]})
        return 2

    services = loaded["services"]
    registry = loaded["registry"]

    graph_errors = build_graph_errors(services)
    if graph_errors:
        _print_json({"ok": False, "errors": graph_errors})
        return 2

    plan, file_errors = _read_plan_file(plan_path)
    if file_errors:
        _print_json({"ok": False, "errors": file_errors})
        return 2

    structure_errors = validate_plan_structure(plan)
    if structure_errors:
        _print_json({"ok": False, "errors": structure_errors})
        return 2

    errors = validate_plan_content(plan, services, registry)
    if plan["ok"] is not True:
        errors.append("plan.ok is false")
    errors = sorted(set(errors))

    _print_json({"ok": len(errors) == 0, "errors": errors})
    return 0 if not errors else 1


def main(argv=None):
    parser = argparse.ArgumentParser(prog="upgrade_plan.py")
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan_parser = subparsers.add_parser("plan")
    plan_parser.add_argument("--workspace", required=True)
    plan_parser.add_argument("--out", required=True)

    verify_parser = subparsers.add_parser("verify")
    verify_parser.add_argument("--workspace", required=True)
    verify_parser.add_argument("--plan", dest="plan_file", required=True)

    args = parser.parse_args(argv)

    if args.command == "plan":
        return run_plan(args.workspace, args.out)
    if args.command == "verify":
        return run_verify(args.workspace, args.plan_file)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
