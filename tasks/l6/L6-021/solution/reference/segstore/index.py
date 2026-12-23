import os

from . import segment
from .manifest import index_path, load_manifest
from .util import StoreError, atomic_write_json, read_json


def load_index(directory):
    try:
        obj = read_json(index_path(directory))
    except FileNotFoundError:
        return None
    except Exception:
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("entries"), dict):
        return None
    return obj


def write_index(directory, manifest, entries):
    obj = {
        "version": 1,
        "manifest_generation": int(manifest.get("generation", 0)),
        "entries": entries,
    }
    atomic_write_json(index_path(directory), obj)
    return obj


def build_entries(directory, manifest):
    entries = {}
    for entry in manifest.get("segments", []):
        records, err, _, _ = segment.scan_entry(directory, entry)
        if err is not None:
            raise StoreError(
                "cannot build index from %s: %s at offset %s"
                % (entry.get("path"), err.get("reason"), err.get("offset"))
            )
        if records is None:
            raise StoreError("cannot build index: missing segment %s" % entry.get("path"))
        for rec in records:
            seq = rec.get("seq")
            if seq is None:
                raise StoreError("record without sequence while building index")
            try:
                key = rec["key"].decode("utf-8")
            except UnicodeDecodeError as exc:
                raise StoreError("non-UTF-8 key in segment") from exc
            old = entries.get(key)
            if old is None or int(seq) > int(old["seq"]):
                entries[key] = {
                    "path": entry["path"],
                    "offset": int(rec["offset"]),
                    "seq": int(seq),
                }
    return entries


def rebuild_index(directory, manifest=None):
    if manifest is None:
        manifest = load_manifest(directory)
    entries = build_entries(directory, manifest)
    return write_index(directory, manifest, entries)


def index_is_consistent(directory, manifest, expected_entries):
    obj = load_index(directory)
    if obj is None:
        return False, "missing or unparseable index"
    if int(obj.get("manifest_generation", -1)) != int(manifest.get("generation", -1)):
        return False, "index generation mismatch"
    if obj.get("entries") != expected_entries:
        return False, "index entries differ from manifest segments"
    return True, None
