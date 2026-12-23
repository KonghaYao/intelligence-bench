import json
from pathlib import Path


class ConfigError(ValueError):
    pass


def _resolve_path(base, value):
    path = Path(str(value)).expanduser()
    if not path.is_absolute():
        path = base / path
    return str(path.resolve())


def load_config(path=None):
    raw = {}
    base = Path.cwd()
    if path:
        config_path = Path(path).expanduser()
        if not config_path.is_absolute():
            config_path = Path.cwd() / config_path
        if not config_path.exists():
            raise ConfigError("config file not found: %s" % config_path)
        base = config_path.resolve().parent
        try:
            with open(config_path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except Exception as exc:
            raise ConfigError("invalid config file: %s" % exc)
        if not isinstance(raw, dict):
            raise ConfigError("config must be a JSON object")
    backend = raw.get("backend", "json")
    data_dir = raw.get("data_dir", "doc_data")
    if not Path(str(data_dir)).expanduser().is_absolute():
        data_dir = _resolve_path(base, data_dir)
    else:
        data_dir = str(Path(str(data_dir)).expanduser().resolve())
    plugin_sources = []
    for item in raw.get("plugin_dirs", []) or []:
        plugin_sources.append({"path": _resolve_path(base, item), "enabled": True, "name": None})
    for item in raw.get("plugins", []) or []:
        if isinstance(item, str):
            plugin_sources.append({"path": _resolve_path(base, item), "enabled": True, "name": None})
        elif isinstance(item, dict):
            if not item.get("path"):
                raise ConfigError("plugin config object requires path")
            plugin_sources.append({
                "path": _resolve_path(base, item["path"]),
                "enabled": bool(item.get("enabled", True)),
                "name": item.get("name"),
            })
        else:
            raise ConfigError("invalid plugin config item")
    return {
        "backend": str(backend),
        "data_dir": str(data_dir),
        "plugin_sources": plugin_sources,
    }
