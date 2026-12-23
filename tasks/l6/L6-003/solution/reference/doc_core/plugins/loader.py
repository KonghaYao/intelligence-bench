import hashlib
import importlib.util
import json
import sys
from pathlib import Path


class PluginError(ValueError):
    pass


_counter = 0


def _manifest_paths(path):
    p = Path(path)
    if p.is_file() and p.name == "manifest.json":
        return [p]
    if p.is_dir():
        direct = p / "manifest.json"
        if direct.exists():
            return [direct]
        manifests = []
        for child in sorted(p.iterdir()):
            candidate = child / "manifest.json"
            if child.is_dir() and candidate.exists():
                manifests.append(candidate)
        return manifests
    if p.is_file() and p.suffix == ".json":
        return [p]
    return []


def _load_module(plugin_dir, entry_ref):
    global _counter
    ref = entry_ref
    if ref.endswith(".py"):
        module_file = plugin_dir / ref
        module_name = "_doc_core_ext_%s_%d" % (hashlib.sha256(str(module_file).encode("utf-8")).hexdigest()[:12], _counter)
        _counter += 1
        spec = importlib.util.spec_from_file_location(module_name, str(module_file))
        if spec is None or spec.loader is None:
            raise PluginError("cannot load plugin module: %s" % module_file)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        if str(plugin_dir) not in sys.path:
            sys.path.insert(0, str(plugin_dir))
        spec.loader.exec_module(module)
        return module
    raise PluginError("entry must reference a .py file: %s" % ref)


def discover_plugins(paths):
    registry = {}
    for source_path in paths:
        for manifest_file in _manifest_paths(source_path):
            try:
                with open(manifest_file, "r", encoding="utf-8") as handle:
                    manifest = json.load(handle)
            except Exception as exc:
                raise PluginError("invalid manifest %s: %s" % (manifest_file, exc))
            plugin_type = manifest.get("type", "exporter")
            if plugin_type != "exporter":
                continue
            name = manifest.get("name")
            entry = manifest.get("entry")
            if not name or not entry:
                raise PluginError("manifest requires name and entry: %s" % manifest_file)
            if ":" not in entry:
                raise PluginError("entry must be file.py:ClassName: %s" % manifest_file)
            module_ref, attr = entry.split(":", 1)
            plugin_dir = manifest_file.parent
            module = _load_module(plugin_dir, module_ref)
            if not hasattr(module, attr):
                raise PluginError("plugin entry attribute not found: %s" % attr)
            obj = getattr(module, attr)
            if isinstance(obj, type):
                obj = obj()
            registry[str(name)] = {"plugin": obj, "manifest": manifest, "path": str(plugin_dir)}
    return registry
