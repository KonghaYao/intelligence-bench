"""Manifest discovery and validation."""

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


REQUIRED_FIELDS = ("name", "kind", "version", "config_schema", "capabilities", "entry")
VALID_KINDS = ("source", "decoder", "processor", "exporter")


def _type_ok(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "null":
        return value is None
    return True


def validate_plugin_config(schema: Dict[str, Any], config: Any, path: str = "config") -> List[str]:
    errors: List[str] = []
    if not isinstance(schema, dict):
        return ["config_schema must be an object"]
    expected = schema.get("type")
    if isinstance(expected, str) and not _type_ok(config, expected):
        return ["%s must be of type %s" % (path, expected)]
    if isinstance(config, dict):
        required = schema.get("required", [])
        if isinstance(required, list):
            for key in required:
                if key not in config:
                    errors.append("%s.%s is required" % (path, key))
        properties = schema.get("properties", {})
        if isinstance(properties, dict):
            for key, subschema in properties.items():
                if key in config and isinstance(subschema, dict):
                    errors.extend(validate_plugin_config(subschema, config[key], "%s.%s" % (path, key)))
    elif isinstance(config, list):
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(config):
                errors.extend(validate_plugin_config(item_schema, item, "%s[%d]" % (path, index)))
    return errors


def validate_manifest_data(data: Any, base_dir: Optional[Path] = None) -> List[str]:
    errors: List[str] = []
    if not isinstance(data, dict):
        return ["manifest must be a JSON object"]
    for field in REQUIRED_FIELDS:
        if field not in data:
            errors.append("missing required field: %s" % field)
    if "name" in data and (not isinstance(data.get("name"), str) or not data.get("name", "").strip()):
        errors.append("name must be a non-empty string")
    if "kind" in data and data.get("kind") not in VALID_KINDS:
        errors.append("kind must be one of %s" % ", ".join(VALID_KINDS))
    if "version" in data and (not isinstance(data.get("version"), str) or not data.get("version")):
        errors.append("version must be a non-empty string")
    if "config_schema" in data and not isinstance(data.get("config_schema"), dict):
        errors.append("config_schema must be an object")
    if "capabilities" in data:
        caps = data.get("capabilities")
        if not isinstance(caps, list) or any(not isinstance(item, str) for item in caps):
            errors.append("capabilities must be a list of strings")
    if "entry" in data and (not isinstance(data.get("entry"), str) or not data.get("entry")):
        errors.append("entry must be a non-empty string")
    elif base_dir is not None and isinstance(data.get("entry"), str):
        entry_path = base_dir / data["entry"]
        if not entry_path.is_file():
            errors.append("entry file does not exist: %s" % entry_path)
    return errors


def discover_manifests(plugins_dir: Path) -> Tuple[List[Dict[str, Any]], List[str]]:
    found: List[Dict[str, Any]] = []
    errors: List[str] = []
    root = Path(plugins_dir)
    if not root.is_dir():
        return [], ["plugins directory does not exist: %s" % root]
    paths = sorted(root.rglob("manifest.json"))
    names: Dict[str, str] = {}
    for manifest_path in paths:
        try:
            with manifest_path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
        except Exception as exc:
            errors.append("%s: cannot parse manifest: %s" % (manifest_path, exc))
            continue
        plugin_errors = validate_manifest_data(data, manifest_path.parent)
        if plugin_errors:
            for item in plugin_errors:
                errors.append("%s: %s" % (manifest_path, item))
            continue
        if data["name"] in names:
            errors.append("duplicate plugin name %s in %s and %s" % (data["name"], names[data["name"]], manifest_path))
            continue
        names[data["name"]] = str(manifest_path)
        item = dict(data)
        item["_dir"] = str(manifest_path.parent.resolve())
        item["_entry_path"] = str((manifest_path.parent / data["entry"]).resolve())
        found.append(item)
    return found, errors


def manifest_map(manifests: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {item["name"]: item for item in manifests}
