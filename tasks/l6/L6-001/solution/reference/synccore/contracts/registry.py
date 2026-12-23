import hashlib
import importlib
import importlib.util
import sys
from pathlib import Path
from typing import Any, Mapping

from synccore.contracts.errors import PluginError


class PluginRegistry:
    """Registry and loader for source/target plugins."""

    def __init__(self):
        self._sources = {}
        self._targets = {}

    def register_source(self, name: str, plugin_cls: type) -> None:
        if not callable(plugin_cls):
            raise PluginError("source plugin is not callable: %r" % (plugin_cls,))
        self._sources[name] = plugin_cls

    def register_target(self, name: str, plugin_cls: type) -> None:
        if not callable(plugin_cls):
            raise PluginError("target plugin is not callable: %r" % (plugin_cls,))
        self._targets[name] = plugin_cls

    def create_source(self, ref: str, options: Mapping[str, Any]):
        plugin_cls = self._resolve(ref, self._sources, "source")
        obj = plugin_cls(dict(options or {}))
        if not hasattr(obj, "read"):
            raise PluginError("source plugin does not implement read(): %s" % ref)
        return obj

    def create_target(self, ref: str, options: Mapping[str, Any]):
        plugin_cls = self._resolve(ref, self._targets, "target")
        obj = plugin_cls(dict(options or {}))
        if not hasattr(obj, "write"):
            raise PluginError("target plugin does not implement write(): %s" % ref)
        return obj

    def _resolve(self, ref: str, table: dict, kind: str):
        if ref in table:
            return table[ref]
        if not isinstance(ref, str) or ":" not in ref:
            raise PluginError("unknown %s plugin reference: %r" % (kind, ref))
        plugin_cls = self._load_ref(ref)
        table[ref] = plugin_cls
        return plugin_cls

    def _load_ref(self, ref: str):
        target, attr = ref.rsplit(":", 1)
        if not target or not attr:
            raise PluginError("invalid plugin reference: %s" % ref)
        module = self._import_target(target)
        plugin_cls = getattr(module, attr, None)
        if plugin_cls is None:
            raise PluginError("plugin attribute not found: %s" % ref)
        if not callable(plugin_cls):
            raise PluginError("plugin attribute is not callable: %s" % ref)
        return plugin_cls

    def _import_target(self, target: str):
        if target.endswith(".py") or "/" in target:
            path = Path(target).expanduser().resolve()
            if not path.exists():
                raise PluginError("plugin file not found: %s" % path)
            digest = hashlib.sha1(str(path).encode("utf-8")).hexdigest()
            module_name = "_synccore_plugin_" + digest
            if module_name in sys.modules:
                return sys.modules[module_name]
            spec = importlib.util.spec_from_file_location(module_name, str(path))
            if spec is None or spec.loader is None:
                raise PluginError("cannot load plugin file: %s" % path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            try:
                spec.loader.exec_module(module)
            except Exception:
                sys.modules.pop(module_name, None)
                raise
            return module
        try:
            return importlib.import_module(target)
        except Exception as exc:
            raise PluginError(
                "cannot import plugin module %s: %s: %s"
                % (target, type(exc).__name__, exc)
            )
