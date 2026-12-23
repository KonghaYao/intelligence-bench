from __future__ import annotations

import importlib
from typing import Any


_ALIASES = {
    "fifo": "buildplane.plugins.sched_fifo:FIFOScheduler",
    "lifo": "buildplane.plugins.sched_lifo:LIFOScheduler",
    "lru": "buildplane.plugins.evict_lru:LRUEviction",
    "largest": "buildplane.plugins.evict_largest:LargestEviction",
    "by_size": "buildplane.plugins.evict_largest:LargestEviction",
    "size": "buildplane.plugins.evict_largest:LargestEviction",
    "largest_first": "buildplane.plugins.evict_largest:LargestEviction",
}


def load_plugin(spec: str) -> Any:
    if not spec:
        raise ValueError("plugin specification is empty")
    real_spec = _ALIASES.get(spec, spec)
    if ":" in real_spec:
        module_name, class_name = real_spec.split(":", 1)
    elif "." in real_spec:
        module_name, class_name = real_spec.rsplit(".", 1)
    else:
        raise ValueError(f"invalid plugin specification: {spec}")
    module = importlib.import_module(module_name)
    cls = getattr(module, class_name)
    return cls()
