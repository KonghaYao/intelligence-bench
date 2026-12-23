import json

from .errors import InventoryError
from .fixture_graph import validate_fixture_references


def _is_nonempty_string(value):
    return isinstance(value, str) and value.strip() != ""


def _is_positive_integer(value):
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value > 0
    )


def _require_field(mapping, field, context):
    if field not in mapping:
        raise InventoryError(f"{context} is missing field {field!r}")


def load_inventory(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise InventoryError(f"cannot load inventory: {exc}") from exc


def validate_inventory(data):
    if not isinstance(data, dict):
        raise InventoryError("inventory root must be a JSON object")

    for field in ("repo", "files", "fixtures", "ci"):
        _require_field(data, field, "inventory")

    if not _is_nonempty_string(data["repo"]):
        raise InventoryError("repo must be a non-empty string")

    files = data["files"]
    if not isinstance(files, list) or not files:
        raise InventoryError("files must be a non-empty array")

    fixtures = data["fixtures"]
    if not isinstance(fixtures, list):
        raise InventoryError("fixtures must be an array")

    ci = data["ci"]
    if not isinstance(ci, dict):
        raise InventoryError("ci must be an object")

    for field in ("command", "legacy_command"):
        _require_field(ci, field, "ci")
        if not isinstance(ci[field], str):
            raise InventoryError(f"ci.{field} must be a string")

    seen_paths = set()
    for index, item in enumerate(files):
        context = f"files[{index}]"
        if not isinstance(item, dict):
            raise InventoryError(f"{context} must be an object")

        required_fields = (
            "path",
            "tests",
            "owner",
            "fixtures",
            "network",
        )
        for field in required_fields:
            _require_field(item, field, context)

        if not _is_nonempty_string(item["path"]):
            raise InventoryError(f"{context}.path must be a non-empty string")

        if item["path"] in seen_paths:
            raise InventoryError(
                f"duplicate file path: {item['path']!r}"
            )
        seen_paths.add(item["path"])

        if not _is_positive_integer(item["tests"]):
            raise InventoryError(
                f"{context}.tests must be a positive integer"
            )

        if not _is_nonempty_string(item["owner"]):
            raise InventoryError(f"{context}.owner must be a non-empty string")

        if not isinstance(item["fixtures"], list):
            raise InventoryError(f"{context}.fixtures must be an array")
        for fixture_name in item["fixtures"]:
            if not _is_nonempty_string(fixture_name):
                raise InventoryError(
                    f"{context}.fixtures entries must be non-empty strings"
                )

        if not isinstance(item["network"], bool):
            raise InventoryError(f"{context}.network must be a boolean")

    seen_fixture_names = set()
    for index, fixture in enumerate(fixtures):
        context = f"fixtures[{index}]"
        if not isinstance(fixture, dict):
            raise InventoryError(f"{context} must be an object")

        for field in ("name", "owner", "deps"):
            _require_field(fixture, field, context)

        if not _is_nonempty_string(fixture["name"]):
            raise InventoryError(f"{context}.name must be a non-empty string")

        if fixture["name"] in seen_fixture_names:
            raise InventoryError(
                f"duplicate fixture name: {fixture['name']!r}"
            )
        seen_fixture_names.add(fixture["name"])

        if not _is_nonempty_string(fixture["owner"]):
            raise InventoryError(f"{context}.owner must be a non-empty string")

        if not isinstance(fixture["deps"], list):
            raise InventoryError(f"{context}.deps must be an array")
        for dependency in fixture["deps"]:
            if not _is_nonempty_string(dependency):
                raise InventoryError(
                    f"{context}.deps entries must be non-empty strings"
                )

    validate_fixture_references(fixtures, files)
    return data
