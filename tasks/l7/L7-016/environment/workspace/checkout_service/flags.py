"""Feature-flag reading wrapper.

Flags are declared in ``flags/registry.json``. Runtime rollback is supported by
setting ``CHECKOUT_FLAG_<NAME>`` to a boolean-ish value (``true``/``false``,
``1``/``0``, ``on``/``off``, ``yes``/``no``). The override always wins over the
registry default without requiring a deploy.
"""

import json
import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
REGISTRY_PATH = PROJECT_ROOT / "flags" / "registry.json"

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


class FlagError(RuntimeError):
    pass


def _parse_bool(raw):
    value = str(raw).strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise FlagError("invalid boolean override: %r" % (raw,))


def load_registry(root=None):
    base = Path(root) if root is not None else PROJECT_ROOT
    path = base / "flags" / "registry.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    flags = {}
    for item in data.get("flags", []):
        flags[item["name"]] = item
    return flags


def enabled(name, root=None):
    registry = load_registry(root)
    if name not in registry:
        raise FlagError("unknown flag: %s" % (name,))
    env_key = "CHECKOUT_FLAG_" + name
    raw = os.environ.get(env_key)
    if raw is not None and raw.strip() != "":
        return _parse_bool(raw)
    return bool(registry[name].get("default", False))
