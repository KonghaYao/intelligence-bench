from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

ALLOWED_TYPES = {"object", "string", "integer", "boolean", "array"}
SCHEMA_KEYS = {"type", "required", "properties", "items"}
VERSION_RE = re.compile(r"^[0-9]+[.][0-9]+[.][0-9]+$")
METHOD_RE = re.compile(r"^[A-Z]+$")
CONSTRAINT_RE = re.compile(r"^(>=|<|=) *([0-9]+[.][0-9]+[.][0-9]+)$")

DEP_CONSTRAINT_KEYS = (
    "constraints",
    "constraint",
    "version_constraints",
    "version_constraint",
    "version_range",
    "range",
    "version",
)

BASELINE_BREAKING_CODES = {
    "ENDPOINT_REMOVED",
    "REQUEST_REQUIRED_ADDED",
    "REQUEST_TYPE_CHANGED",
    "RESPONSE_FIELD_REMOVED",
    "RESPONSE_TYPE_CHANGED",
}


class InvalidInput(Exception):
    pass


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _load_json(path: Path, label: str) -> Any:
    if not path.exists():
        raise InvalidInput(f"{label} not found: {path}")
    if not path.is_file():
        raise InvalidInput(f"{label} is not a file: {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise InvalidInput(f"cannot read {label} {path}: {exc}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise InvalidInput(
            f"invalid JSON in {label} {path}: {exc.msg} at line {exc.lineno} column {exc.colno}"
        ) from exc


def parse_version(text: Any, where: str) -> tuple[int, int, int]:
    if not isinstance(text, str) or VERSION_RE.fullmatch(text) is None:
        raise InvalidInput(f"{where}: invalid semantic version: {text!r}")
    parts = text.split(".")
    return int(parts[0]), int(parts[1]), int(parts[2])


def _validate_schema(node: Any, where: str) -> None:
    if not isinstance(node, dict):
        raise InvalidInput(f"{where}: schema must be an object")

    extra = sorted(set(node.keys()) - SCHEMA_KEYS)
    if extra:
        raise InvalidInput(f"{where}: unsupported schema keys: {', '.join(extra)}")

    schema_type = None
    if "type" in node:
        value = node["type"]
        if not isinstance(value, str) or value not in ALLOWED_TYPES:
            raise InvalidInput(f"{where}.type: invalid schema type: {value!r}")
        schema_type = value

    if "required" in node:
        required = node["required"]
        if not isinstance(required, list):
            raise InvalidInput(f"{where}.required: must be an array")
        for idx, field_name in enumerate(required):
            if not isinstance(field_name, str):
                raise InvalidInput(
                    f"{where}.required[{idx}]: must be a string"
                )

    if "properties" in node:
        properties = node["properties"]
        if not isinstance(properties, dict):
            raise InvalidInput(f"{where}.properties: must be an object")
        for name in sorted(properties.keys()):
            if not isinstance(name, str):
                raise InvalidInput(f"{where}.properties: key must be a string")
            _validate_schema(
                properties[name], f"{where}.properties[{name!r}]"
            )

    if "items" in node:
        if schema_type != "array":
            raise InvalidInput(f"{where}.items: only valid for array schemas")
        items = node["items"]
        if isinstance(items, str):
            if items not in ALLOWED_TYPES:
                raise InvalidInput(f"{where}.items: invalid type: {items!r}")
        elif isinstance(items, dict):
            _validate_schema(items, f"{where}.items")
        else:
            raise InvalidInput(
                f"{where}.items: must be a type string or schema object"
            )
    elif schema_type == "array":
        raise InvalidInput(f"{where}: array schema requires items")


def _parse_constraints(raw: str, where: str) -> list[tuple[str, tuple[int, int, int]]]:
    result: list[tuple[str, tuple[int, int, int]]] = []
    parts = raw.split(",")
    for idx, part in enumerate(parts):
        text = part.strip()
        if not text:
            raise InvalidInput(f"{where}[{idx}]: empty version constraint")
        match = CONSTRAINT_RE.fullmatch(text)
        if match is None:
            raise InvalidInput(f"{where}[{idx}]: invalid constraint: {text!r}")
        operator = match.group(1)
        version = parse_version(match.group(2), f"{where}[{idx}]")
        result.append((operator, version))
    return result


def _extract_constraint(item: dict[str, Any], where: str) -> tuple[bool, Any]:
    for key in DEP_CONSTRAINT_KEYS:
        if key in item:
            return True, item[key]
    return False, None


def load_contract(path: Path) -> dict[str, Any]:
    raw = _load_json(path, "contract")
    if not isinstance(raw, dict):
        raise InvalidInput(f"{path.name}: top-level value must be an object")

    for field in ("service", "version", "schemas", "endpoints"):
        if field not in raw:
            raise InvalidInput(f"{path.name}: missing required field '{field}'")

    service = raw["service"]
    if not isinstance(service, str) or not service:
        raise InvalidInput(f"{path.name}.service: must be a non-empty string")
    if service != path.stem:
        raise InvalidInput(
            f"{path.name}.service: {service!r} does not match file name {path.stem!r}"
        )

    version = raw["version"]
    parse_version(version, f"{path.name}.version")

    raw_schemas = raw["schemas"]
    if not isinstance(raw_schemas, dict):
        raise InvalidInput(f"{path.name}.schemas: must be an object")
    schemas: dict[str, Any] = {}
    for name in sorted(raw_schemas.keys()):
        if not isinstance(name, str) or not name:
            raise InvalidInput(f"{path.name}.schemas: schema name must be non-empty")
        _validate_schema(raw_schemas[name], f"{path.name}.schemas[{name!r}]")
        schemas[name] = raw_schemas[name]

    raw_endpoints = raw["endpoints"]
    if not isinstance(raw_endpoints, list):
        raise InvalidInput(f"{path.name}.endpoints: must be an array")
    endpoints: list[dict[str, Any]] = []
    for idx, endpoint in enumerate(raw_endpoints):
        where = f"{path.name}.endpoints[{idx}]"
        if not isinstance(endpoint, dict):
            raise InvalidInput(f"{where}: must be an object")
        for field in (
            "method",
            "path",
            "request_schema",
            "response_schema",
            "status_codes",
        ):
            if field not in endpoint:
                raise InvalidInput(f"{where}: missing required field '{field}'")

        method = endpoint["method"]
        if not isinstance(method, str) or METHOD_RE.fullmatch(method) is None:
            raise InvalidInput(f"{where}.method: must be an uppercase HTTP method")

        endpoint_path = endpoint["path"]
        if not isinstance(endpoint_path, str) or not endpoint_path.startswith("/"):
            raise InvalidInput(f"{where}.path: must start with '/'")

        request_schema = endpoint["request_schema"]
        if request_schema is not None and not isinstance(request_schema, str):
            raise InvalidInput(f"{where}.request_schema: must be string or null")

        response_schema = endpoint["response_schema"]
        if response_schema is not None and not isinstance(response_schema, str):
            raise InvalidInput(f"{where}.response_schema: must be string or null")

        status_codes = endpoint["status_codes"]
        if not isinstance(status_codes, list):
            raise InvalidInput(f"{where}.status_codes: must be an array")
        for code_idx, status_code in enumerate(status_codes):
            if not _is_int(status_code):
                raise InvalidInput(
                    f"{where}.status_codes[{code_idx}]: must be an integer"
                )

        endpoints.append(
            {
                "method": method,
                "path": endpoint_path,
                "request_schema": request_schema,
                "response_schema": response_schema,
                "status_codes": list(status_codes),
            }
        )

    raw_depends = raw.get("depends_on", [])
    if not isinstance(raw_depends, list):
        raise InvalidInput(f"{path.name}.depends_on: must be an array")
    depends_on: list[dict[str, Any]] = []
    for idx, dependency in enumerate(raw_depends):
        where = f"{path.name}.depends_on[{idx}]"
        if not isinstance(dependency, dict):
            raise InvalidInput(f"{where}: must be an object")
        if "service" not in dependency:
            raise InvalidInput(f"{where}: missing required field 'service'")
        dep_service = dependency["service"]
        if not isinstance(dep_service, str) or not dep_service:
            raise InvalidInput(f"{where}.service: must be a non-empty string")

        found, constraint_value = _extract_constraint(dependency, where)
        if found:
            if not isinstance(constraint_value, str):
                raise InvalidInput(f"{where}: constraint must be a string")
            constraint_text = constraint_value.strip()
            parsed_constraints = _parse_constraints(constraint_text, f"{where}.constraints")
        else:
            constraint_text = ""
            parsed_constraints = []

        depends_on.append(
            {
                "service": dep_service,
                "constraints": parsed_constraints,
                "text": constraint_text,
            }
        )

    return {
        "service": service,
        "version": version,
        "schemas": schemas,
        "endpoints": endpoints,
        "depends_on": depends_on,
    }


def load_contracts(directory: Path) -> list[dict[str, Any]]:
    if not directory.exists():
        raise InvalidInput(f"contracts directory not found: {directory}")
    if not directory.is_dir():
        raise InvalidInput(f"contracts path is not a directory: {directory}")
    try:
        files = sorted(
            (
                path
                for path in directory.iterdir()
                if path.is_file() and path.suffix == ".json"
            ),
            key=lambda item: item.name,
        )
    except OSError as exc:
        raise InvalidInput(f"cannot list contracts directory {directory}: {exc}") from exc

    contracts: list[dict[str, Any]] = []
    seen_services: set[str] = set()
    for path in files:
        contract = load_contract(path)
        service = contract["service"]
        if service in seen_services:
            raise InvalidInput(f"duplicate service contract: {service}")
        seen_services.add(service)
        contracts.append(contract)
    return contracts


def load_baseline(path: Path) -> dict[str, Any]:
    raw = _load_json(path, "baseline")
    if not isinstance(raw, dict):
        raise InvalidInput("baseline: top-level value must be an object")
    if "schemas" not in raw:
        raise InvalidInput("baseline: missing required field 'schemas'")
    if "endpoints" not in raw:
        raise InvalidInput("baseline: missing required field 'endpoints'")

    raw_schemas = raw["schemas"]
    if not isinstance(raw_schemas, dict):
        raise InvalidInput("baseline.schemas: must be an object")
    schemas: dict[str, Any] = {}
    for name in sorted(raw_schemas.keys()):
        if not isinstance(name, str) or not name:
            raise InvalidInput("baseline.schemas: key must be non-empty")
        _validate_schema(raw_schemas[name], f"baseline.schemas[{name!r}]")
        schemas[name] = raw_schemas[name]

    raw_endpoints = raw["endpoints"]
    if not isinstance(raw_endpoints, list):
        raise InvalidInput("baseline.endpoints: must be an array")
    endpoints: list[dict[str, Any]] = []
    for idx, endpoint in enumerate(raw_endpoints):
        where = f"baseline.endpoints[{idx}]"
        if not isinstance(endpoint, dict):
            raise InvalidInput(f"{where}: must be an object")
        for field in (
            "method",
            "path",
            "service",
            "request_schema",
            "response_schema",
            "status_codes",
        ):
            if field not in endpoint:
                raise InvalidInput(f"{where}: missing required field '{field}'")

        method = endpoint["method"]
        if not isinstance(method, str) or METHOD_RE.fullmatch(method) is None:
            raise InvalidInput(f"{where}.method: invalid method")
        endpoint_path = endpoint["path"]
        if not isinstance(endpoint_path, str) or not endpoint_path.startswith("/"):
            raise InvalidInput(f"{where}.path: must start with '/'")
        service = endpoint["service"]
        if not isinstance(service, str) or not service:
            raise InvalidInput(f"{where}.service: must be a non-empty string")

        request_schema = endpoint["request_schema"]
        if request_schema is not None and not isinstance(request_schema, str):
            raise InvalidInput(f"{where}.request_schema: must be string or null")
        response_schema = endpoint["response_schema"]
        if response_schema is not None and not isinstance(response_schema, str):
            raise InvalidInput(f"{where}.response_schema: must be string or null")

        status_codes = endpoint["status_codes"]
        if not isinstance(status_codes, list):
            raise InvalidInput(f"{where}.status_codes: must be an array")
        for code_idx, status_code in enumerate(status_codes):
            if not _is_int(status_code):
                raise InvalidInput(
                    f"{where}.status_codes[{code_idx}]: must be an integer"
                )

        endpoints.append(
            {
                "method": method,
                "path": endpoint_path,
                "service": service,
                "request_schema": request_schema,
                "response_schema": response_schema,
                "status_codes": list(status_codes),
            }
        )

    return {"schemas": schemas, "endpoints": endpoints}


def _add_issue(
    issues: list[dict[str, str]],
    code: str,
    severity: str,
    service: str,
    detail: str,
) -> None:
    issues.append(
        {
            "code": code,
            "severity": severity,
            "service": service,
            "detail": detail,
        }
    )


def _resolve_reference(
    reference: str | None,
    local_service: str,
    schemas: dict[str, Any],
) -> tuple[str | None, bool]:
    if reference is None:
        return None, True
    if not reference:
        return None, False

    if "#" in reference:
        if reference.count("#") != 1:
            return None, False
        target_service, schema_name = reference.split("#", 1)
        if not target_service or not schema_name:
            return None, False
        qualified = target_service + "." + schema_name
    else:
        qualified = local_service + "." + reference

    if qualified in schemas:
        return qualified, True
    return None, False


def _version_satisfies(
    actual: tuple[int, int, int],
    constraints: list[tuple[str, tuple[int, int, int]]],
) -> bool:
    for operator, target in constraints:
        if operator == ">=" and not (actual >= target):
            return False
        if operator == "<" and not (actual < target):
            return False
        if operator == "=" and not (actual == target):
            return False
    return True


def build_integrated(
    contracts: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    ordered_contracts = sorted(contracts, key=lambda item: item["service"])
    issues: list[dict[str, str]] = []

    merged_schemas: dict[str, Any] = {}
    for contract in ordered_contracts:
        service = contract["service"]
        for schema_name in sorted(contract["schemas"].keys()):
            qualified = service + "." + schema_name
            merged_schemas[qualified] = contract["schemas"][schema_name]

    merged_endpoints: list[dict[str, Any]] = []
    service_counts: dict[str, int] = {}

    for contract in ordered_contracts:
        service = contract["service"]
        service_counts[service] = len(contract["endpoints"])
        for endpoint in contract["endpoints"]:
            request_ref = endpoint["request_schema"]
            resolved_request, request_ok = _resolve_reference(
                request_ref, service, merged_schemas
            )
            if not request_ok:
                _add_issue(
                    issues,
                    "UNRESOLVED_REF",
                    "blocking",
                    service,
                    f"{endpoint['method']} {endpoint['path']}: request_schema reference {request_ref!r} cannot be resolved",
                )

            response_ref = endpoint["response_schema"]
            resolved_response, response_ok = _resolve_reference(
                response_ref, service, merged_schemas
            )
            if not response_ok:
                _add_issue(
                    issues,
                    "UNRESOLVED_REF",
                    "blocking",
                    service,
                    f"{endpoint['method']} {endpoint['path']}: response_schema reference {response_ref!r} cannot be resolved",
                )

            merged_endpoints.append(
                {
                    "method": endpoint["method"],
                    "path": endpoint["path"],
                    "service": service,
                    "request_schema": resolved_request,
                    "response_schema": resolved_response,
                    "status_codes": list(endpoint["status_codes"]),
                }
            )

    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for endpoint in merged_endpoints:
        key = (endpoint["path"], endpoint["method"])
        groups.setdefault(key, []).append(endpoint)

    for path, method in sorted(groups.keys()):
        group = groups[(path, method)]
        if len(group) > 1:
            declaring_services = sorted(item["service"] for item in group)
            unique_services = sorted(set(declaring_services))
            _add_issue(
                issues,
                "PATH_CONFLICT",
                "blocking",
                ",".join(unique_services),
                f"{method} {path} declared by {', '.join(declaring_services)}",
            )

    by_service = {contract["service"]: contract for contract in ordered_contracts}
    for contract in ordered_contracts:
        service = contract["service"]
        for dependency in contract["depends_on"]:
            dependency_service = dependency["service"]
            target = by_service.get(dependency_service)
            suffix = f" ({dependency['text']})" if dependency["text"] else ""
            if target is None:
                _add_issue(
                    issues,
                    "MISSING_DEPENDENCY",
                    "blocking",
                    service,
                    f"dependency {dependency_service!r} not found{suffix}",
                )
                continue

            constraints = dependency["constraints"]
            if not constraints:
                continue
            actual_version = parse_version(
                contract_version := target["version"],
                f"{dependency_service}.version",
            )
            if not _version_satisfies(actual_version, constraints):
                _add_issue(
                    issues,
                    "VERSION_UNSATISFIED",
                    "blocking",
                    service,
                    f"service {dependency_service!r} version {contract_version} does not satisfy {dependency['text']!r}",
                )

    merged_endpoints.sort(
        key=lambda item: (item["path"], item["method"], item["service"])
    )

    services_output: dict[str, Any] = {}
    for service in sorted(by_service.keys()):
        services_output[service] = {
            "version": by_service[service]["version"],
            "endpoint_count": service_counts[service],
        }

    integrated = {
        "schemas": merged_schemas,
        "endpoints": merged_endpoints,
        "services": services_output,
    }
    return integrated, issues


def _endpoint_map(endpoints: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    result: dict[tuple[str, str], dict[str, Any]] = {}
    for endpoint in endpoints:
        result[(endpoint["path"], endpoint["method"])] = endpoint
    return result


def _display_type(value: Any) -> str:
    return value if isinstance(value, str) else "unspecified"


def _join_field(prefix: str, name: str) -> str:
    if prefix:
        return prefix + "." + name
    return name


def _properties(node: dict[str, Any]) -> dict[str, Any]:
    value = node.get("properties")
    return value if isinstance(value, dict) else {}


def _required_set(node: dict[str, Any]) -> set[str]:
    value = node.get("required")
    if not isinstance(value, list):
        return set()
    return {item for item in value if isinstance(item, str)}


def _items_type(items: Any) -> Any:
    if isinstance(items, str):
        return items
    if isinstance(items, dict):
        return items.get("type")
    return None


def _compare_request_node(
    old_schema: dict[str, Any],
    new_schema: dict[str, Any],
    prefix: str,
    method: str,
    path: str,
    service: str,
    issues: list[dict[str, str]],
) -> None:
    old_type = old_schema.get("type")
    new_type = new_schema.get("type")
    field_label = prefix if prefix else "<root>"
    if old_type != new_type:
        _add_issue(
            issues,
            "REQUEST_TYPE_CHANGED",
            "blocking",
            service,
            f"{method} {path}: request field {field_label!r} type changed from {_display_type(old_type)} to {_display_type(new_type)}",
        )

    old_required = _required_set(old_schema)
    new_required = _required_set(new_schema)
    for name in sorted(new_required - old_required):
        field_path = _join_field(prefix, name)
        _add_issue(
            issues,
            "REQUEST_REQUIRED_ADDED",
            "blocking",
            service,
            f"{method} {path}: request required field {field_path!r} added",
        )

    old_props = _properties(old_schema)
    new_props = _properties(new_schema)
    for name in sorted(set(old_props.keys()) & set(new_props.keys())):
        old_child = old_props[name]
        new_child = new_props[name]
        if isinstance(old_child, dict) and isinstance(new_child, dict):
            _compare_request_node(
                old_child,
                new_child,
                _join_field(prefix, name),
                method,
                path,
                service,
                issues,
            )

    if "items" in old_schema and "items" in new_schema:
        old_items = old_schema["items"]
        new_items = new_schema["items"]
        child_prefix = prefix + "[]" if prefix else "[]"
        if isinstance(old_items, dict) and isinstance(new_items, dict):
            _compare_request_node(
                old_items,
                new_items,
                child_prefix,
                method,
                path,
                service,
                issues,
            )
        else:
            old_item_type = _items_type(old_items)
            new_item_type = _items_type(new_items)
            if old_item_type != new_item_type:
                _add_issue(
                    issues,
                    "REQUEST_TYPE_CHANGED",
                    "blocking",
                    service,
                    f"{method} {path}: request field {child_prefix!r} type changed from {_display_type(old_item_type)} to {_display_type(new_item_type)}",
                )


def _compare_response_node(
    old_schema: dict[str, Any],
    new_schema: dict[str, Any],
    prefix: str,
    method: str,
    path: str,
    service: str,
    issues: list[dict[str, str]],
) -> None:
    old_type = old_schema.get("type")
    new_type = new_schema.get("type")
    field_label = prefix if prefix else "<root>"
    if old_type != new_type:
        _add_issue(
            issues,
            "RESPONSE_TYPE_CHANGED",
            "blocking",
            service,
            f"{method} {path}: response field {field_label!r} type changed from {_display_type(old_type)} to {_display_type(new_type)}",
        )

    old_props = _properties(old_schema)
    new_props = _properties(new_schema)

    for name in sorted(set(old_props.keys()) - set(new_props.keys())):
        field_path = _join_field(prefix, name)
        _add_issue(
            issues,
            "RESPONSE_FIELD_REMOVED",
            "blocking",
            service,
            f"{method} {path}: response field {field_path!r} removed",
        )

    for name in sorted(set(old_props.keys()) & set(new_props.keys())):
        old_child = old_props[name]
        new_child = new_props[name]
        if isinstance(old_child, dict) and isinstance(new_child, dict):
            _compare_response_node(
                old_child,
                new_child,
                _join_field(prefix, name),
                method,
                path,
                service,
                issues,
            )

    if "items" in old_schema and "items" in new_schema:
        old_items = old_schema["items"]
        new_items = new_schema["items"]
        child_prefix = prefix + "[]" if prefix else "[]"
        if isinstance(old_items, dict) and isinstance(new_items, dict):
            _compare_response_node(
                old_items,
                new_items,
                child_prefix,
                method,
                path,
                service,
                issues,
            )
        else:
            old_item_type = _items_type(old_items)
            new_item_type = _items_type(new_items)
            if old_item_type != new_item_type:
                _add_issue(
                    issues,
                    "RESPONSE_TYPE_CHANGED",
                    "blocking",
                    service,
                    f"{method} {path}: response field {child_prefix!r} type changed from {_display_type(old_item_type)} to {_display_type(new_item_type)}",
                )


def compare_with_baseline(
    integrated: dict[str, Any],
    baseline: dict[str, Any],
    issues: list[dict[str, str]],
) -> None:
    baseline_endpoints = _endpoint_map(baseline["endpoints"])
    current_endpoints = _endpoint_map(integrated["endpoints"])
    baseline_schemas = baseline["schemas"]
    current_schemas = integrated["schemas"]

    removed_keys = sorted(
        set(baseline_endpoints.keys()) - set(current_endpoints.keys())
    )
    for path, method in removed_keys:
        endpoint = baseline_endpoints[(path, method)]
        _add_issue(
            issues,
            "ENDPOINT_REMOVED",
            "blocking",
            endpoint["service"],
            f"{method} {path} removed",
        )

    added_keys = sorted(
        set(current_endpoints.keys()) - set(baseline_endpoints.keys())
    )
    for path, method in added_keys:
        endpoint = current_endpoints[(path, method)]
        _add_issue(
            issues,
            "ENDPOINT_ADDED",
            "info",
            endpoint["service"],
            f"{method} {path} added",
        )

    common_keys = sorted(
        set(baseline_endpoints.keys()) & set(current_endpoints.keys())
    )
    for path, method in common_keys:
        old_endpoint = baseline_endpoints[(path, method)]
        new_endpoint = current_endpoints[(path, method)]
        service = new_endpoint["service"]

        old_request_ref = old_endpoint.get("request_schema")
        new_request_ref = new_endpoint.get("request_schema")
        if isinstance(old_request_ref, str) and isinstance(new_request_ref, str):
            old_schema = baseline_schemas.get(old_request_ref)
            new_schema = current_schemas.get(new_request_ref)
            if isinstance(old_schema, dict) and isinstance(new_schema, dict):
                _compare_request_node(
                    old_schema,
                    new_schema,
                    "",
                    method,
                    path,
                    service,
                    issues,
                )

        old_response_ref = old_endpoint.get("response_schema")
        new_response_ref = new_endpoint.get("response_schema")
        if isinstance(old_response_ref, str) and isinstance(new_response_ref, str):
            old_schema = baseline_schemas.get(old_response_ref)
            new_schema = current_schemas.get(new_response_ref)
            if isinstance(old_schema, dict) and isinstance(new_schema, dict):
                _compare_response_node(
                    old_schema,
                    new_schema,
                    "",
                    method,
                    path,
                    service,
                    issues,
                )


def create_report(
    integrated: dict[str, Any],
    issues: list[dict[str, str]],
    has_baseline: bool,
) -> dict[str, Any]:
    sorted_issues = sorted(
        issues,
        key=lambda item: (item["code"], item["service"], item["detail"]),
    )

    accepted = not any(
        item["severity"] == "blocking" for item in sorted_issues
    )

    if has_baseline:
        breaking = sum(
            1
            for item in sorted_issues
            if item["severity"] == "blocking"
            and item["code"] in BASELINE_BREAKING_CODES
        )
        additions = sum(
            1 for item in sorted_issues if item["code"] == "ENDPOINT_ADDED"
        )
        compatibility_status = "incompatible" if breaking > 0 else "compatible"
    else:
        breaking = 0
        additions = 0
        compatibility_status = "no_baseline"

    return {
        "accepted": accepted,
        "issues": sorted_issues,
        "compatibility": {
            "status": compatibility_status,
            "breaking": breaking,
            "additions": additions,
        },
        "summary": {
            "service_count": len(integrated["services"]),
            "endpoint_count": len(integrated["endpoints"]),
            "schema_count": len(integrated["schemas"]),
            "issue_count": len(sorted_issues),
        },
    }
