from __future__ import annotations

import json
from pathlib import Path

REQUIRED_FIELDS = ("sku", "price", "currency", "stock", "updated_at")


def load_catalog(path) -> dict:
    data_path = Path(path)
    raw = json.loads(data_path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and "items" in raw:
        items = raw["items"]
        version = raw.get("version", "unknown")
    elif isinstance(raw, list):
        items = raw
        version = "unknown"
    else:
        raise ValueError("catalog data must be an object with items or a list")
    if not isinstance(items, list):
        raise ValueError("catalog items must be a list")
    catalog = {}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("catalog item must be an object")
        for field in REQUIRED_FIELDS:
            if field not in item:
                raise ValueError(f"item missing field {field!r}: {item.get('sku')}")
        sku = str(item["sku"])
        if sku in catalog:
            raise ValueError(f"duplicate sku {sku}")
        catalog[sku] = dict(item)
    return {
        "version": str(version),
        "items": catalog,
        "path": str(data_path),
        "mtime_ns": data_path.stat().st_mtime_ns,
    }
