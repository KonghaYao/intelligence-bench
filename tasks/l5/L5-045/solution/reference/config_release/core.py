from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

VALID_TYPES = ("object", "string", "integer", "boolean", "array")


class InvalidInput(Exception):
    """Raised when input files or their contents are invalid."""


class SchemaError(Exception):
    """Raised when the schema structure is invalid."""


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"invalid JSON constant {token}")


def load_json(path: Path, label: str, display_path: str) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise InvalidInput(f"{label} file not found: {display_path}") from exc
    except IsADirectoryError as exc:
        raise InvalidInput(f"{label} path is not a file: {display_path}") from exc
    except UnicodeDecodeError as exc:
        raise InvalidInput(
            f"{label} JSON parse failed (invalid UTF-8): {display_path}"
        ) from exc
    except OSError as exc:
        raise InvalidInput(f"cannot read {label} file {display_path}: {exc}") from exc

    try:
        return json.loads(text, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        raise InvalidInput(
            f"{label} JSON parse failed: {display_path}: "
            f"line {exc.lineno}, column {exc.colno}: {exc.msg}"
        ) from exc
    except ValueError as exc:
        raise InvalidInput(f"{label} JSON parse failed: {display_path}: {exc}") from exc


def _validate_schema_node(node: Any, path: str) -> None:
    if not isinstance(node, dict):
        raise SchemaError(f"{path} must be a schema object")

    node_type = node.get("type")
    if not isinstance(node_type, str) or node_type not in VALID_TYPES:
        raise SchemaError(
            f"{path}.type must be one of: {', '.join(VALID_TYPES)}"
        )

    if "required" in node:
        if node_type != "object":
            raise SchemaError(f"{path}.required is only allowed for object nodes")
        required = node["required"]
        if not isinstance(required, list):
            raise SchemaError(f"{path}.required must be an array")
        for index, key in enumerate(required):
            if not isinstance(key, str):
                raise SchemaError(
                    f"{path}.required[{index}] must be a string"
                )

    if "properties" in node:
        if node_type != "object":
            raise SchemaError(f"{path}.properties is only allowed for object nodes")
        properties = node["properties"]
        if not isinstance(properties, dict):
            raise SchemaError(f"{path}.properties must be an object")
    else:
        properties = {}

    if "items" in node and node_type != "array":
        raise SchemaError(f"{path}.items is only allowed for array nodes")

    if node_type == "object":
        for required_key in node.get("required", []):
            if required_key not in properties:
                raise SchemaError(
                    f"{path}.required references undeclared property {required_key!r}"
                )

        for name, child in properties.items():
            if not isinstance(name, str):
                raise SchemaError(f"{path}.properties contains a non-string key")
            _validate_schema_node(child, f"{path}.properties.{name}")

    elif node_type == "array":
        if "items" not in node:
            raise SchemaError(f"{path}.items is required for array nodes")
        _validate_schema_node(node["items"], f"{path}.items")


def validate_schema(schema: Any) -> None:
    if not isinstance(schema, dict):
        raise SchemaError("root must be an object")
    if schema.get("type") != "object":
        raise SchemaError("$.type must be object")

    if "secret_keys" in schema:
        secret_keys = schema["secret_keys"]
        if not isinstance(secret_keys, list):
            raise SchemaError("$.secret_keys must be an array")
        for index, item in enumerate(secret_keys):
            if not isinstance(item, str) or item == "":
                raise SchemaError(
                    f"$.secret_keys[{index}] must be a non-empty string"
                )

    _validate_schema_node(schema, "$")


def deep_merge(lower: Any, higher: Any) -> Any:
    if isinstance(lower, dict) and isinstance(higher, dict):
        result = {key: copy.deepcopy(value) for key, value in lower.items()}
        for key, value in higher.items():
            if (
                key in result
                and isinstance(result[key], dict)
                and isinstance(value, dict)
            ):
                result[key] = deep_merge(result[key], value)
            else:
                result[key] = copy.deepcopy(value)
        return result

    return copy.deepcopy(higher)


def merge_layers(layers: list[Any]) -> Any:
    if not layers:
        raise InvalidInput("no configuration layers provided")

    result = copy.deepcopy(layers[0])
    for layer in layers[1:]:
        result = deep_merge(result, layer)
    return result


def _join_path(parent: str, key: str) -> str:
    return f"{parent}.{key}" if parent else key


def _json_type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return type(value) is int
    if expected == "boolean":
        return type(value) is bool
    if expected == "array":
        return isinstance(value, list)
    return False


def _add_issue(
    issues: list[dict[str, str]], code: str, path: str, detail: str
) -> None:
    issues.append({"code": code, "path": path, "detail": detail})


def _validate_node_value(
    value: Any,
    node: dict[str, Any],
    path: str,
    issues: list[dict[str, str]],
) -> None:
    expected = node["type"]

    if not _matches_type(value, expected):
        _add_issue(
            issues,
            "TYPE_MISMATCH",
            path,
            f"expected {expected}, got {_json_type_name(value)}",
        )
        return

    if expected == "object":
        properties = node.get("properties", {})

        for required_key in node.get("required", []):
            if required_key not in value:
                _add_issue(
                    issues,
                    "MISSING_REQUIRED",
                    _join_path(path, required_key),
                    "required key is missing",
                )

        for key, child_value in value.items():
            child_path = _join_path(path, key)
            if key not in properties:
                _add_issue(
                    issues,
                    "UNKNOWN_KEY",
                    child_path,
                    "key is not declared in schema",
                )
            else:
                _validate_node_value(
                    child_value, properties[key], child_path, issues
                )

    elif expected == "array":
        items_schema = node["items"]
        for item in value:
            _validate_node_value(item, items_schema, path, issues)


def validate_config(
    value: Any, schema: dict[str, Any]
) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    _validate_node_value(value, schema, "", issues)
    return issues


def _key_is_secret(key: str, secret_words: list[str]) -> bool:
    lowered = key.lower()
    tokens = lowered.split("_")
    for word in secret_words:
        if lowered == word or word in tokens:
            return True
    return False


def _is_secret_reference(value: Any) -> bool:
    return isinstance(value, str) and (
        value.startswith("vault://") or value.startswith("env:")
    )


def collect_secret_issues(
    value: Any,
    secret_words: list[str],
    issues: list[dict[str, str]],
    path: str = "",
) -> None:
    if isinstance(value, dict):
        for key, child_value in value.items():
            child_path = _join_path(path, key)
            if _key_is_secret(key, secret_words) and not _is_secret_reference(
                child_value
            ):
                _add_issue(
                    issues,
                    "SECRET_LEAK",
                    child_path,
                    "secret value must be a string starting with vault:// or env:",
                )
            collect_secret_issues(
                child_value, secret_words, issues, child_path
            )
    elif isinstance(value, list):
        for item in value:
            collect_secret_issues(item, secret_words, issues, path)


def redact_secrets(value: Any, secret_words: list[str]) -> Any:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, child_value in value.items():
            if _key_is_secret(key, secret_words):
                result[key] = "***"
            else:
                result[key] = redact_secrets(child_value, secret_words)
        return result

    if isinstance(value, list):
        return [redact_secrets(item, secret_words) for item in value]

    return value


def sort_issues(issues: list[dict[str, str]]) -> list[dict[str, str]]:
    return sorted(
        issues,
        key=lambda issue: (issue["code"], issue["path"], issue["detail"]),
    )


def count_leaves(value: Any) -> int:
    if isinstance(value, dict):
        return sum(count_leaves(child) for child in value.values())
    if isinstance(value, list):
        return sum(count_leaves(item) for item in value)
    return 1


def write_json_file(path: Path, data: Any) -> None:
    text = json.dumps(
        data,
        ensure_ascii=False,
        indent=2,
        allow_nan=False,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.write("\n")
