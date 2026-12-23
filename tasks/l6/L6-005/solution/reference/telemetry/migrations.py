"""Configuration migration v1 to v2 and idempotent v2 passthrough."""

import copy
from typing import Any, Dict, List


def _migrate_stage(stage: Any) -> Dict[str, Any]:
    if isinstance(stage, str):
        return {"plugin": stage, "config": {}}
    if not isinstance(stage, dict):
        raise ValueError("stage must be an object or plugin name string")
    plugin = stage.get("plugin") or stage.get("name") or stage.get("type")
    if not isinstance(plugin, str) or not plugin:
        raise ValueError("stage is missing plugin/name/type")
    config = stage.get("config", stage.get("params", {}))
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise ValueError("stage config must be an object")
    result: Dict[str, Any] = {"plugin": plugin, "config": copy.deepcopy(config)}
    if "timeout" in stage:
        result["timeout"] = stage["timeout"]
    return result


def _migrate_stage_list(value: Any) -> List[Dict[str, Any]]:
    if value is None:
        return []
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        raise ValueError("stage list must be a list")
    return [_migrate_stage(item) for item in value]


def migrate_config(data: Any) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("configuration must be a JSON object")
    version = data.get("version", 1)
    if version == 2:
        return copy.deepcopy(data)
    if version != 1:
        raise ValueError("unsupported configuration version: %r" % (version,))

    if "source" not in data:
        raise ValueError("v1 configuration requires source")

    result: Dict[str, Any] = {
        "version": 2,
        "source": _migrate_stage(data["source"]),
    }

    if "plugins_dir" in data:
        result["plugins_dir"] = data["plugins_dir"]

    revision = data.get("revision", data.get("config_revision"))
    if revision is not None:
        result["revision"] = revision

    queue = data.get("queue")
    if isinstance(queue, int):
        result["queue"] = {"max_messages": queue}
    elif isinstance(queue, dict):
        result["queue"] = copy.deepcopy(queue)
    elif "queue_limit" in data:
        result["queue"] = {"max_messages": data["queue_limit"]}
    else:
        result["queue"] = {"max_messages": 1000}

    result["decoders"] = _migrate_stage_list(data.get("decoders"))
    result["processors"] = _migrate_stage_list(data.get("processors"))

    if "exporters" in data:
        result["exporters"] = _migrate_stage_list(data.get("exporters"))
    elif "exporter" in data:
        result["exporters"] = _migrate_stage_list(data.get("exporter"))
    else:
        raise ValueError("v1 configuration requires exporter or exporters")

    for key in (
        "plugin_timeout",
        "poll_interval",
        "watch_interval",
        "max_export_retries",
        "fault_injection",
        "batch_size",
    ):
        if key in data:
            result[key] = copy.deepcopy(data[key])

    return result
