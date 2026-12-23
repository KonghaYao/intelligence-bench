from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from ..domain.errors import PolicyError, validation_error
from ..domain.values import is_json_compatible, is_number


def _single_type_matches(value: Any, type_name: str) -> bool:
    name = type_name.strip().lower()
    if name in ("any", "*"):
        return True
    if name == "number":
        return is_number(value)
    if name in ("integer", "int"):
        return isinstance(value, int) and not isinstance(value, bool)
    if name in ("float", "double"):
        return is_number(value)
    if name in ("string", "str"):
        return isinstance(value, str)
    if name in ("boolean", "bool"):
        return isinstance(value, bool)
    if name in ("array", "list"):
        return isinstance(value, (list, tuple))
    if name in ("object", "dict"):
        return isinstance(value, dict)
    if name in ("null", "none"):
        return value is None
    return False


def _type_matches(value: Any, spec: Any) -> bool:
    if spec is None:
        return True
    if isinstance(spec, list):
        return any(_type_matches(value, item) for item in spec)
    if isinstance(spec, str):
        parts = [part.strip() for part in spec.split("|")]
        return any(_single_type_matches(value, part) for part in parts)
    if isinstance(spec, dict):
        if "enum" in spec:
            allowed = spec.get("enum")
            if isinstance(allowed, list) and not any(value == item for item in allowed):
                return False
        if "oneOf" in spec:
            options = spec.get("oneOf")
            if isinstance(options, list) and not any(_type_matches(value, item) for item in options):
                return False
        type_spec = spec.get("type", "any")
        return _type_matches(value, type_spec)
    return True


def _whitelist_status(obj: Any, name: str) -> Optional[bool]:
    if not isinstance(obj, dict):
        return None
    for key in ("whitelisted", "whitelist", "approved", "is_whitelisted"):
        if key not in obj:
            continue
        value = obj.get(key)
        if isinstance(value, (list, tuple, set)):
            return name in value
        return bool(value)
    return None


class ExtensionRegistry:
    def __init__(self, allowed_names: Optional[Iterable[str]] = None) -> None:
        self._functions: Dict[str, Dict[str, Any]] = {}
        self._modules: Dict[str, Any] = {}
        self._allowed_names = set(allowed_names) if allowed_names is not None else None

    def names(self) -> List[str]:
        return sorted(self._functions.keys())

    def is_declared(self, name: str) -> bool:
        return name in self._functions

    def _resolve_module_file(self, manifest_dir: Path, module_part: str) -> Path:
        raw = module_part.strip()
        if not raw:
            raise validation_error("extension module path is empty")
        candidates = []
        path_obj = Path(raw)
        if path_obj.suffix == ".py":
            candidates.append(raw)
        else:
            candidates.append(raw + ".py")
            candidates.append(raw.replace(".", "/") + ".py")
            candidates.append(raw)
        for candidate in candidates:
            resolved = (manifest_dir / candidate).resolve()
            try:
                resolved.relative_to(manifest_dir)
            except ValueError:
                raise PolicyError(
                    "EXTENSION_MANIFEST_ERROR",
                    "extension module must stay inside manifest directory",
                    {"module": module_part},
                )
            if resolved.exists() and resolved.is_file():
                return resolved
        raise PolicyError(
            "EXTENSION_MANIFEST_ERROR",
            "extension module file not found",
            {"module": module_part, "manifest_dir": str(manifest_dir)},
        )

    def _load_python_module(self, module_file: Path) -> Any:
        key = str(module_file)
        if key in self._modules:
            return self._modules[key]
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
        module_name = f"_policy_extension_{digest}"
        spec = importlib.util.spec_from_file_location(module_name, str(module_file))
        if spec is None or spec.loader is None:
            raise PolicyError("EXTENSION_LOAD_ERROR", "failed to create module spec", {"path": key})
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception as exc:
            sys.modules.pop(module_name, None)
            raise PolicyError(
                "EXTENSION_LOAD_ERROR",
                f"failed to load extension module: {type(exc).__name__}",
                {"path": key},
            )
        self._modules[key] = module
        return module

    def load_manifest(self, manifest_path: str) -> None:
        path = Path(manifest_path).resolve()
        if not path.exists() or not path.is_file():
            raise PolicyError("EXTENSION_MANIFEST_ERROR", f"manifest not found: {manifest_path}")
        try:
            with path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
        except Exception as exc:
            raise PolicyError("EXTENSION_MANIFEST_ERROR", f"invalid manifest JSON: {type(exc).__name__}")
        if not isinstance(data, dict):
            raise PolicyError("EXTENSION_MANIFEST_ERROR", "manifest root must be an object")

        raw_functions = data.get("functions")
        if raw_functions is None:
            items = [data]
        elif isinstance(raw_functions, list):
            items = raw_functions
        else:
            raise PolicyError("EXTENSION_MANIFEST_ERROR", "manifest functions must be an array")

        for item in items:
            if not isinstance(item, dict):
                raise PolicyError("EXTENSION_MANIFEST_ERROR", "function declaration must be an object")
            merged = dict(data)
            merged.pop("functions", None)
            merged.update(item)
            name = merged.get("name")
            if not isinstance(name, str) or not name:
                raise PolicyError("EXTENSION_MANIFEST_ERROR", "extension name is required")

            status = _whitelist_status(item, name)
            if status is None:
                status = _whitelist_status(data, name)
            if status is not True:
                continue
            if self._allowed_names is not None and name not in self._allowed_names:
                continue

            module_hint = (
                merged.get("module")
                or merged.get("module_path")
                or merged.get("file")
                or merged.get("plugin")
            )
            entry = merged.get("entrypoint") or merged.get("entry")
            func_name = (
                merged.get("callable")
                or merged.get("function")
                or merged.get("attr")
                or merged.get("callable_name")
            )
            module_part = None
            attr = None
            if entry:
                if ":" in str(entry):
                    module_part, attr = str(entry).split(":", 1)
                elif module_hint:
                    module_part = str(module_hint)
                    attr = str(func_name or entry)
                elif func_name:
                    module_part = str(entry)
                    attr = str(func_name)
                else:
                    raise PolicyError("EXTENSION_MANIFEST_ERROR", "entrypoint must contain module:function")
            elif module_hint and func_name:
                module_part = str(module_hint)
                attr = str(func_name)
            else:
                raise PolicyError("EXTENSION_MANIFEST_ERROR", "module and callable are required")

            module_file = self._resolve_module_file(path.parent.resolve(), module_part)
            module = self._load_python_module(module_file)
            function = getattr(module, attr, None)
            if function is None or not callable(function):
                raise PolicyError(
                    "EXTENSION_LOAD_ERROR",
                    "manifest callable not found or not callable",
                    {"module": module_part, "callable": attr},
                )

            params = merged.get("parameters")
            if params is None:
                params = merged.get("params", [])
            if params is None:
                params = []
            if isinstance(params, dict):
                if "type" in params:
                    params = [params]
                else:
                    params = [{"name": key, "type": value} for key, value in params.items()]
            elif isinstance(params, str):
                params = [params]
            if not isinstance(params, list):
                raise PolicyError("EXTENSION_MANIFEST_ERROR", "parameters must be an array or object")

            returns = merged.get(
                "returns",
                merged.get("return_type", merged.get("return", "any")),
            )
            if name in self._functions:
                raise PolicyError("EXTENSION_MANIFEST_ERROR", f"duplicate extension name: {name}")
            self._functions[name] = {
                "name": name,
                "callable": function,
                "parameters": params,
                "returns": returns,
            }

    def call(self, name: str, args: Sequence[Any]) -> Any:
        declaration = self._functions.get(name)
        if declaration is None:
            raise PolicyError(
                "UNKNOWN_EXTENSION",
                f"extension function '{name}' is not declared or whitelisted",
                {"function": name},
            )
        params = declaration["parameters"]
        required = 0
        for spec in params:
            if isinstance(spec, dict) and spec.get("optional"):
                continue
            required += 1
        if len(args) < required or len(args) > len(params):
            raise PolicyError(
                "EXTENSION_PARAMETER_ERROR",
                "extension argument count does not match manifest",
                {"function": name, "expected": len(params), "required": required, "actual": len(args)},
            )
        for index, (value, spec) in enumerate(zip(args, params)):
            if not _type_matches(value, spec):
                raise PolicyError(
                    "EXTENSION_PARAMETER_ERROR",
                    "extension argument type mismatch",
                    {"function": name, "argument_index": index},
                )
        function = declaration["callable"]
        try:
            result = function(*args)
        except PolicyError:
            raise
        except Exception as exc:
            raise PolicyError(
                "EXTENSION_EXECUTION_ERROR",
                f"extension '{name}' raised {type(exc).__name__}",
                {"function": name},
            )
        if not _type_matches(result, declaration["returns"]):
            raise PolicyError(
                "EXTENSION_RETURN_ERROR",
                "extension return value does not satisfy manifest constraint",
                {"function": name},
            )
        if not is_json_compatible(result):
            raise PolicyError(
                "EXTENSION_RETURN_ERROR",
                "extension return value is not JSON-compatible",
                {"function": name},
            )
        return result


def load_manifests(paths: Iterable[str], allowed_names: Optional[Iterable[str]] = None) -> ExtensionRegistry:
    registry = ExtensionRegistry(allowed_names=allowed_names)
    for path in paths:
        registry.load_manifest(path)
    return registry
