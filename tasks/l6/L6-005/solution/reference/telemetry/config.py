"""Configuration normalization, validation, and hashing."""

import copy
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import manifest as manifest_module
from .migrations import migrate_config


class ConfigError(Exception):
    pass


@dataclass
class LoadedConfig:
    config: Dict[str, Any]
    manifests: Dict[str, Dict[str, Any]]
    config_hash: str
    path: str


def _normalise_stage(stage: Any) -> Dict[str, Any]:
    if isinstance(stage, str):
        return {"plugin": stage, "config": {}}
    if not isinstance(stage, dict):
        raise ConfigError("stage must be an object or string")
    plugin = stage.get("plugin") or stage.get("name") or stage.get("type")
    if not isinstance(plugin, str) or not plugin:
        raise ConfigError("stage is missing plugin name")
    config = stage.get("config", stage.get("params", {}))
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise ConfigError("stage config for %s must be an object" % plugin)
    result: Dict[str, Any] = {"plugin": plugin, "config": copy.deepcopy(config)}
    for key in ("timeout", "instance"):
        if key in stage:
            result[key] = stage[key]
    return result


def _normalise_stage_list(value: Any, label: str) -> List[Dict[str, Any]]:
    if value is None:
        return []
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        raise ConfigError("%s must be a list" % label)
    return [_normalise_stage(item) for item in value]


def _resolve_plugins_dir(config: Dict[str, Any], config_path: Path, override: Optional[str]) -> str:
    raw = override if override is not None else config.get("plugins_dir", "plugins")
    if not isinstance(raw, str) or not raw:
        raise ConfigError("plugins_dir must be a non-empty string")
    path = Path(raw)
    if path.is_absolute():
        return str(path)
    cwd_candidate = (Path.cwd() / path).resolve()
    if cwd_candidate.exists():
        return str(cwd_candidate)
    config_candidate = (config_path.parent / path).resolve()
    if config_candidate.exists():
        return str(config_candidate)
    return str(cwd_candidate)


def normalise_config(migrated: Dict[str, Any], config_path: Path, plugins_dir_override: Optional[str]) -> Dict[str, Any]:
    cfg = copy.deepcopy(migrated)
    if cfg.get("version") != 2:
        raise ConfigError("configuration must be version 2 after migration")

    if "queue_limit" in cfg:
        queue = cfg.get("queue")
        if not isinstance(queue, dict):
            queue = {}
        queue.setdefault("max_messages", cfg["queue_limit"])
        cfg["queue"] = queue

    queue = cfg.get("queue", {})
    if isinstance(queue, int):
        queue = {"max_messages": queue}
    if not isinstance(queue, dict):
        raise ConfigError("queue must be an object")
    try:
        max_messages = int(queue.get("max_messages", 1000))
    except Exception:
        raise ConfigError("queue.max_messages must be an integer")
    if max_messages <= 0:
        raise ConfigError("queue.max_messages must be positive")
    queue["max_messages"] = max_messages
    cfg["queue"] = queue

    if "exporter" in cfg and "exporters" not in cfg:
        cfg["exporters"] = cfg.pop("exporter")

    if "source" not in cfg:
        raise ConfigError("source is required")
    cfg["source"] = _normalise_stage(cfg["source"])
    cfg["decoders"] = _normalise_stage_list(cfg.get("decoders", []), "decoders")
    cfg["processors"] = _normalise_stage_list(cfg.get("processors", []), "processors")
    cfg["exporters"] = _normalise_stage_list(cfg.get("exporters"), "exporters")
    if not cfg["exporters"]:
        raise ConfigError("at least one exporter is required")

    cfg["plugins_dir"] = _resolve_plugins_dir(cfg, config_path, plugins_dir_override)

    revision = cfg.get("revision", cfg.get("config_revision"))
    if revision is not None:
        try:
            cfg["revision"] = int(revision)
        except Exception:
            raise ConfigError("revision must be an integer")
    elif "revision" in cfg:
        cfg.pop("revision", None)

    for key, default in (
        ("plugin_timeout", 10.0),
        ("poll_interval", 0.05),
        ("watch_interval", 0.3),
        ("max_export_retries", 50),
    ):
        try:
            cfg[key] = float(cfg.get(key, default)) if key != "max_export_retries" else int(cfg.get(key, default))
        except Exception:
            raise ConfigError("%s has invalid value" % key)
        if cfg[key] <= 0:
            raise ConfigError("%s must be positive" % key)

    fi = cfg.get("fault_injection", {})
    if fi is None:
        fi = {}
    if not isinstance(fi, dict):
        raise ConfigError("fault_injection must be an object")
    cfg["fault_injection"] = fi

    for stage in [cfg["source"]] + cfg["decoders"] + cfg["processors"] + cfg["exporters"]:
        if "timeout" in stage:
            try:
                stage["timeout"] = float(stage["timeout"])
            except Exception:
                raise ConfigError("stage timeout must be numeric")
            if stage["timeout"] <= 0:
                raise ConfigError("stage timeout must be positive")
    return cfg


def validate_against_manifests(config: Dict[str, Any], manifests: Dict[str, Dict[str, Any]]) -> List[str]:
    errors: List[str] = []
    checks: List[Tuple[str, List[Dict[str, Any]]]] = [
        ("source", [config["source"]]),
        ("decoder", config.get("decoders", [])),
        ("processor", config.get("processors", [])),
        ("exporter", config.get("exporters", [])),
    ]
    for expected_kind, stages in checks:
        for stage in stages:
            name = stage["plugin"]
            manifest = manifests.get(name)
            if manifest is None:
                errors.append("plugin not found: %s" % name)
                continue
            if manifest.get("kind") != expected_kind:
                errors.append("plugin %s has kind %s, expected %s" % (name, manifest.get("kind"), expected_kind))
            schema = manifest.get("config_schema", {})
            for item in manifest_module.validate_plugin_config(schema, stage.get("config", {}), "%s.config" % name):
                errors.append(item)
    return errors


def canonical_hash(config: Dict[str, Any]) -> str:
    payload = json.dumps(config, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load_config(path: str, plugins_dir_override: Optional[str] = None, validate_plugins: bool = True) -> LoadedConfig:
    config_path = Path(path)
    try:
        with config_path.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except Exception as exc:
        raise ConfigError("cannot read config %s: %s" % (config_path, exc))
    try:
        migrated = migrate_config(raw)
    except Exception as exc:
        raise ConfigError("configuration migration failed: %s" % exc)
    config = normalise_config(migrated, config_path, plugins_dir_override)

    if validate_plugins:
        manifests_list, manifest_errors = manifest_module.discover_manifests(Path(config["plugins_dir"]))
        if manifest_errors:
            raise ConfigError("; ".join(manifest_errors))
        manifests = manifest_module.manifest_map(manifests_list)
        errors = validate_against_manifests(config, manifests)
        if errors:
            raise ConfigError("; ".join(errors))
    else:
        manifests = {}

    return LoadedConfig(config=config, manifests=manifests, config_hash=canonical_hash(config), path=str(config_path))
