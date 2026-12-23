import os

from .util import StoreError, atomic_write_json, read_json


MANIFEST_NAME = "manifest.json"
INDEX_NAME = "index.json"


def manifest_path(directory):
    return os.path.join(directory, MANIFEST_NAME)


def index_path(directory):
    return os.path.join(directory, INDEX_NAME)


def load_manifest(directory):
    path = manifest_path(directory)
    try:
        obj = read_json(path)
    except FileNotFoundError as exc:
        raise StoreError("manifest not found: %s" % path) from exc
    except Exception as exc:
        raise StoreError("invalid manifest: %s" % exc) from exc
    if not isinstance(obj, dict):
        raise StoreError("manifest must be a JSON object")
    if "schema_version" not in obj or "segments" not in obj:
        raise StoreError("manifest missing required fields")
    obj.setdefault("generation", 1)
    obj.setdefault("next_sequence", 1)
    obj.setdefault("quarantined", [])
    return obj


def save_manifest(directory, manifest):
    atomic_write_json(manifest_path(directory), manifest)


def initial_manifest(active_rel, size, digest):
    return {
        "schema_version": 2,
        "generation": 1,
        "next_sequence": 1,
        "active_segment": active_rel,
        "segments": [
            {
                "path": active_rel,
                "format_version": 2,
                "sealed": False,
                "min_seq": None,
                "max_seq": None,
                "count": 0,
                "size": size,
                "sha256": digest,
            }
        ],
        "quarantined": [],
    }
