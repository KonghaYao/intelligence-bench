#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

CHUNK_SIZE = 1024 * 1024
NUL = chr(0)
BACKSLASH = chr(92)
STAGES = [
    {"name": "snapshot", "parallel": True},
    {"name": "catalog", "parallel": False},
    {"name": "restore_verify", "parallel": False},
    {"name": "commit", "parallel": False},
    {"name": "prune", "parallel": False},
]


class CLIError(Exception):
    pass


class ConfigError(Exception):
    pass


class InvalidParameter(Exception):
    pass


class StageFailure(Exception):
    pass


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise CLIError(message)


def _emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + chr(10))
    sys.stdout.flush()


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_component(value):
    if not isinstance(value, str):
        return False
    if not value or not value.strip():
        return False
    if value in (".", ".."):
        return False
    if "/" in value or BACKSLASH in value or NUL in value:
        return False
    return True


def _valid_rel_path(value):
    if not isinstance(value, str) or not value or NUL in value:
        return False
    if value.startswith("/"):
        return False
    if os.name == "nt" and BACKSLASH in value:
        return False
    parts = value.split("/")
    for part in parts:
        if part == "" or part == "." or part == "..":
            return False
    return True


def _valid_sha(value):
    if not isinstance(value, str) or len(value) != 64:
        return False
    hexchars = "0123456789abcdef"
    for ch in value:
        if ch not in hexchars:
            return False
    return True


def _join_safe(root, source, rel_path):
    parts = [source]
    parts.extend(rel_path.split("/"))
    return os.path.join(str(root), *parts)


def _copy_and_hash(src_path, dst_path):
    digest = hashlib.sha256()
    size = 0
    with open(src_path, "rb") as src_file:
        with open(dst_path, "wb") as dst_file:
            while True:
                chunk = src_file.read(CHUNK_SIZE)
                if not chunk:
                    break
                dst_file.write(chunk)
                digest.update(chunk)
                size += len(chunk)
    return digest.hexdigest(), size


def _hash_file(path):
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as file_obj:
        while True:
            chunk = file_obj.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def load_config(config_path):
    try:
        config_file = Path(config_path)
        text = config_file.read_text(encoding="utf-8")
    except (OSError, TypeError, ValueError) as exc:
        raise ConfigError("cannot read config: " + str(exc)) from exc
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        raise ConfigError("invalid config JSON: " + str(exc)) from exc
    if not isinstance(data, dict):
        raise ConfigError("config root must be an object")
    raw_sources = data.get("sources")
    if not isinstance(raw_sources, list):
        raise ConfigError("config sources must be a list")
    config_dir = config_file.resolve().parent
    sources = []
    seen_names = set()
    for index, item in enumerate(raw_sources):
        if not isinstance(item, dict):
            raise ConfigError("source item must be an object at index " + str(index))
        name = item.get("name")
        raw_path = item.get("path")
        if not _valid_component(name):
            raise ConfigError("invalid source name at index " + str(index))
        if name in seen_names:
            raise ConfigError("duplicate source name: " + name)
        if not isinstance(raw_path, str) or not raw_path or not raw_path.strip() or NUL in raw_path:
            raise ConfigError("invalid source path for source: " + name)
        try:
            path_obj = Path(raw_path)
            if not path_obj.is_absolute():
                path_obj = config_dir / path_obj
            absolute_path = os.path.abspath(str(path_obj))
        except (OSError, TypeError, ValueError) as exc:
            raise ConfigError("invalid source path for source " + name + ": " + str(exc)) from exc
        seen_names.add(name)
        sources.append({"name": name, "path": absolute_path})
    verify_restore = data.get("verify_restore")
    if not isinstance(verify_restore, bool):
        raise ConfigError("verify_restore must be a boolean")
    retention = data.get("retention")
    if not _is_int(retention) or retention < 0:
        raise ConfigError("retention must be a non-negative integer")
    return {
        "sources": sources,
        "verify_restore": verify_restore,
        "retention": retention,
    }


def _snapshot_source(source, snap_root):
    name = source["name"]
    src_root = os.path.abspath(source["path"])
    if not os.path.isdir(src_root):
        raise StageFailure("source directory does not exist: " + name)

    def onerror(err):
        raise err

    entries = []
    try:
        for dirpath, dirnames, filenames in os.walk(
            src_root,
            topdown=True,
            onerror=onerror,
            followlinks=False,
        ):
            dirnames.sort()
            filenames.sort()
            rel_dir = os.path.relpath(dirpath, src_root)
            if rel_dir == ".":
                rel_dir_parts = []
            else:
                rel_dir_parts = rel_dir.split(os.sep)
            for filename in filenames:
                full_path = os.path.join(dirpath, filename)
                rel_posix = "/".join(rel_dir_parts + [filename])
                file_stat = os.stat(full_path)
                if not stat.S_ISREG(file_stat.st_mode):
                    raise StageFailure(
                        "source " + name + " contains a non-regular file: " + rel_posix
                    )
                dest_dir = os.path.join(str(snap_root), name, *rel_dir_parts)
                os.makedirs(dest_dir, exist_ok=True)
                dest_path = os.path.join(dest_dir, filename)
                sha256, size = _copy_and_hash(full_path, dest_path)
                entries.append(
                    {
                        "source": name,
                        "path": rel_posix,
                        "size": size,
                        "sha256": sha256,
                    }
                )
    except StageFailure:
        raise
    except Exception as exc:
        raise StageFailure("source " + name + ": " + str(exc)) from exc
    return entries


def run_snapshot(sources, staging_dir):
    if not sources:
        return []
    snap_root = staging_dir / "snapshot"
    entries = []
    first_error = None
    max_workers = min(32, len(sources))
    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="snapshot") as pool:
        futures = [
            pool.submit(_snapshot_source, source, snap_root)
            for source in sources
        ]
        for future in as_completed(futures):
            try:
                entries.extend(future.result())
            except Exception as exc:
                if first_error is None:
                    first_error = exc
    if first_error is not None:
        raise first_error
    return entries


def write_manifest(staging_dir, run_id, entries):
    sorted_entries = sorted(entries, key=lambda item: (item["source"], item["path"]))
    total_files = len(sorted_entries)
    total_bytes = sum(item["size"] for item in sorted_entries)
    manifest = {
        "run_id": run_id,
        "entries": sorted_entries,
        "total_files": total_files,
        "total_bytes": total_bytes,
    }
    manifest_path = staging_dir / "manifest.json"
    try:
        with open(manifest_path, "w", encoding="utf-8") as file_obj:
            json.dump(manifest, file_obj, ensure_ascii=False, indent=2)
            file_obj.write(chr(10))
    except OSError as exc:
        raise StageFailure("cannot write manifest: " + str(exc)) from exc
    return manifest


def _validate_manifest(manifest, expected_run_id):
    errors = []
    entries = []
    if not isinstance(manifest, dict):
        return [], ["manifest root must be an object"]
    if manifest.get("run_id") != expected_run_id:
        errors.append("manifest run_id mismatch")
    raw_entries = manifest.get("entries")
    if not isinstance(raw_entries, list):
        errors.append("manifest entries must be a list")
        raw_entries = None
    else:
        seen = set()
        for index, item in enumerate(raw_entries):
            if not isinstance(item, dict):
                errors.append("manifest entry is not an object at index " + str(index))
                continue
            source = item.get("source")
            rel_path = item.get("path")
            size = item.get("size")
            sha256 = item.get("sha256")
            valid = True
            if not _valid_component(source):
                errors.append("invalid source in manifest entry at index " + str(index))
                valid = False
            if not _valid_rel_path(rel_path):
                errors.append("invalid path in manifest entry at index " + str(index))
                valid = False
            if not _is_int(size) or size < 0:
                errors.append("invalid size in manifest entry at index " + str(index))
                valid = False
            if not _valid_sha(sha256):
                errors.append("invalid sha256 in manifest entry at index " + str(index))
                valid = False
            if not valid:
                continue
            key = (source, rel_path)
            if key in seen:
                errors.append("duplicate manifest entry: " + source + "/" + rel_path)
                continue
            seen.add(key)
            entries.append(
                {
                    "source": source,
                    "path": rel_path,
                    "size": size,
                    "sha256": sha256,
                }
            )
    total_files = manifest.get("total_files")
    total_bytes = manifest.get("total_bytes")
    if not _is_int(total_files) or total_files < 0:
        errors.append("manifest total_files must be a non-negative integer")
    elif isinstance(raw_entries, list) and total_files != len(raw_entries):
        errors.append("manifest total_files does not match entries")
    if not _is_int(total_bytes) or total_bytes < 0:
        errors.append("manifest total_bytes must be a non-negative integer")
    elif (
        isinstance(raw_entries, list)
        and len(entries) == len(raw_entries)
        and total_bytes != sum(item["size"] for item in entries)
    ):
        errors.append("manifest total_bytes does not match entries")
    return entries, errors


def _collect_snapshot_files(root):
    errors = []
    items = []
    if not os.path.isdir(root):
        errors.append("snapshot directory missing: " + str(root))
        return items, errors

    def onerror(err):
        errors.append("walk error: " + str(err))

    for dirpath, dirnames, filenames in os.walk(
        root,
        topdown=True,
        onerror=onerror,
        followlinks=False,
    ):
        dirnames.sort()
        filenames.sort()
        for filename in filenames:
            full_path = os.path.join(dirpath, filename)
            rel = os.path.relpath(full_path, root)
            parts = rel.split(os.sep)
            if len(parts) == 1:
                key = ("", parts[0])
            else:
                key = (parts[0], "/".join(parts[1:]))
            items.append((key, full_path))
    return items, errors


def _format_key(key):
    if key[0]:
        return key[0] + "/" + key[1]
    return key[1]


def _compare_files(entries, items, errors):
    manifest_map = {}
    for entry in entries:
        manifest_map[(entry["source"], entry["path"])] = entry
    actual_map = {}
    for key, full_path in items:
        if key in actual_map:
            errors.append("duplicate file in snapshot: " + _format_key(key))
        else:
            actual_map[key] = full_path
    if len(entries) != len(items):
        errors.append(
            "file count mismatch: manifest="
            + str(len(entries))
            + ", actual="
            + str(len(items))
        )
    manifest_keys = set(manifest_map.keys())
    actual_keys = set(actual_map.keys())
    for key in sorted(manifest_keys - actual_keys):
        errors.append("missing file: " + _format_key(key))
    for key in sorted(actual_keys - manifest_keys):
        errors.append("unexpected file: " + _format_key(key))
    return manifest_map, actual_map


def _verify_restore(staging_dir, manifest, run_id):
    errors = []
    entries, manifest_errors = _validate_manifest(manifest, run_id)
    if manifest_errors:
        return manifest_errors
    snap_root = str(staging_dir / "snapshot")
    items, walk_errors = _collect_snapshot_files(snap_root)
    errors.extend(walk_errors)
    manifest_map, actual_map = _compare_files(entries, items, errors)
    temp_root = None
    try:
        temp_root = tempfile.mkdtemp(
            prefix=".restore-" + run_id + "-",
            dir=str(staging_dir.parent),
        )
        for key in sorted(manifest_map.keys()):
            if key not in actual_map:
                continue
            entry = manifest_map[key]
            src_path = actual_map[key]
            try:
                src_stat = os.stat(src_path)
            except OSError as exc:
                errors.append(
                    "restore source stat failed for " + _format_key(key) + ": " + str(exc)
                )
                continue
            if not stat.S_ISREG(src_stat.st_mode):
                errors.append(
                    "restore source is not a regular file: " + _format_key(key)
                )
                continue
            try:
                dst_path = _join_safe(temp_root, key[0], key[1])
                os.makedirs(os.path.dirname(dst_path), exist_ok=True)
                sha256, size = _copy_and_hash(src_path, dst_path)
            except Exception as exc:
                errors.append(
                    "restore copy failed for " + _format_key(key) + ": " + str(exc)
                )
                continue
            if size != entry["size"]:
                errors.append("restored size mismatch: " + _format_key(key))
            if sha256 != entry["sha256"]:
                errors.append("restored hash mismatch: " + _format_key(key))
    except Exception as exc:
        errors.append("restore verification error: " + str(exc))
    finally:
        if temp_root is not None:
            try:
                shutil.rmtree(temp_root)
            except OSError:
                pass
    return errors


def _verify_committed(run_dir, expected_run_id):
    manifest_path = os.path.join(str(run_dir), "manifest.json")
    if not os.path.isfile(manifest_path):
        return ["manifest.json missing"]
    try:
        with open(manifest_path, "r", encoding="utf-8") as file_obj:
            manifest = json.load(file_obj)
    except Exception as exc:
        return ["cannot read manifest: " + str(exc)]
    entries, errors = _validate_manifest(manifest, expected_run_id)
    if errors:
        return sorted(errors)
    snap_root = os.path.join(str(run_dir), "snapshot")
    items, walk_errors = _collect_snapshot_files(snap_root)
    errors.extend(walk_errors)
    manifest_map, actual_map = _compare_files(entries, items, errors)
    actual_total_bytes = 0
    for key, full_path in sorted(actual_map.items(), key=lambda pair: pair[0]):
        try:
            file_stat = os.stat(full_path)
        except OSError as exc:
            errors.append("stat failed for " + _format_key(key) + ": " + str(exc))
            continue
        if not stat.S_ISREG(file_stat.st_mode):
            errors.append("not a regular file: " + _format_key(key))
            continue
        try:
            sha256, size = _hash_file(full_path)
        except OSError as exc:
            errors.append("hash failed for " + _format_key(key) + ": " + str(exc))
            continue
        actual_total_bytes += size
        entry = manifest_map.get(key)
        if entry is not None:
            if size != entry["size"]:
                errors.append("size mismatch: " + _format_key(key))
            if sha256 != entry["sha256"]:
                errors.append("hash mismatch: " + _format_key(key))
    if len(items) != manifest.get("total_files"):
        errors.append("total_files mismatch")
    if actual_total_bytes != manifest.get("total_bytes"):
        errors.append("total_bytes mismatch")
    return sorted(errors)


def prune_backups(dest_dir, retention):
    directories = []
    try:
        with os.scandir(str(dest_dir)) as iterator:
            for entry in iterator:
                if entry.name.startswith("."):
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False):
                        directories.append(entry.name)
                except OSError:
                    continue
    except OSError as exc:
        return [], "cannot scan destination: " + str(exc)
    directories.sort()
    if retention >= len(directories):
        to_delete = []
    else:
        to_delete = directories[: len(directories) - retention]
    pruned = []
    errors = []
    for name in to_delete:
        path = os.path.join(str(dest_dir), name)
        try:
            shutil.rmtree(path)
            pruned.append(name)
        except OSError as exc:
            errors.append(name + ": " + str(exc))
    return sorted(pruned), "; ".join(errors) if errors else None


def prepare_dest(dest_arg):
    if not isinstance(dest_arg, str) or dest_arg == "":
        raise InvalidParameter("dest is empty")
    dest_path = Path(dest_arg)
    dest_string = str(dest_path)
    if os.path.lexists(dest_string):
        if not os.path.isdir(dest_string):
            raise InvalidParameter("dest exists but is not a directory")
    else:
        try:
            os.makedirs(dest_string, exist_ok=True)
        except OSError as exc:
            raise InvalidParameter("cannot create dest: " + str(exc)) from exc
        if not os.path.isdir(dest_string):
            raise InvalidParameter("dest is not a directory")
    return dest_path


def _run_result(run_id):
    return {
        "status": "failed",
        "run_id": run_id if isinstance(run_id, str) else "",
        "files": 0,
        "total_bytes": 0,
        "verified": False,
        "pruned": [],
    }


def _run_fail(result, code, message):
    result["status"] = "failed"
    result["error"] = str(message)
    return result, code


def command_run(config_path, dest_arg, run_id):
    result = _run_result(run_id)
    if not _valid_component(run_id):
        return _run_fail(result, 2, "invalid run_id")
    result["run_id"] = run_id
    try:
        config = load_config(config_path)
    except ConfigError as exc:
        return _run_fail(result, 2, str(exc))
    try:
        dest_dir = prepare_dest(dest_arg)
    except InvalidParameter as exc:
        return _run_fail(result, 2, str(exc))
    final_dir = dest_dir / run_id
    staging_dir = dest_dir / (".staging-" + run_id)
    if os.path.lexists(str(final_dir)):
        return _run_fail(result, 2, "run_id already exists")
    if os.path.lexists(str(staging_dir)):
        return _run_fail(result, 2, "staging directory already exists")
    committed = False
    try:
        try:
            os.makedirs(str(staging_dir / "snapshot"), exist_ok=False)
        except OSError as exc:
            return _run_fail(result, 2, "cannot create staging directory: " + str(exc))
        try:
            entries = run_snapshot(config["sources"], staging_dir)
            manifest = write_manifest(staging_dir, run_id, entries)
        except Exception as exc:
            return _run_fail(result, 1, str(exc))
        result["files"] = manifest["total_files"]
        result["total_bytes"] = manifest["total_bytes"]
        if config["verify_restore"]:
            try:
                verify_errors = _verify_restore(staging_dir, manifest, run_id)
            except Exception as exc:
                verify_errors = ["restore verification error: " + str(exc)]
            if verify_errors:
                result["verified"] = False
                return _run_fail(
                    result,
                    1,
                    "restore verification failed: " + "; ".join(verify_errors),
                )
            result["verified"] = True
        else:
            result["verified"] = False
        if os.path.lexists(str(final_dir)):
            return _run_fail(result, 2, "run_id already exists")
        try:
            os.rename(str(staging_dir), str(final_dir))
        except OSError as exc:
            if os.path.lexists(str(final_dir)):
                return _run_fail(result, 2, "run_id already exists")
            return _run_fail(result, 1, "commit failed: " + str(exc))
        committed = True
        pruned, prune_error = prune_backups(dest_dir, config["retention"])
        result["pruned"] = pruned
        if prune_error:
            return _run_fail(result, 1, "prune failed: " + prune_error)
        result["status"] = "success"
        return result, 0
    finally:
        if not committed and os.path.lexists(str(staging_dir)):
            try:
                shutil.rmtree(str(staging_dir))
            except OSError:
                pass


def command_verify_run(dest_arg, run_id):
    safe_run_id = run_id if isinstance(run_id, str) else ""
    if not _valid_component(run_id):
        return {
            "status": "failed",
            "run_id": safe_run_id,
            "errors": ["invalid run_id"],
        }, 2
    if not isinstance(dest_arg, str) or dest_arg == "":
        return {
            "status": "failed",
            "run_id": run_id,
            "errors": ["dest is empty"],
        }, 2
    run_dir = Path(dest_arg) / run_id
    if not os.path.isdir(str(run_dir)):
        return {
            "status": "failed",
            "run_id": run_id,
            "errors": ["target run does not exist"],
        }, 2
    errors = _verify_committed(run_dir, run_id)
    if errors:
        return {
            "status": "failed",
            "run_id": run_id,
            "errors": sorted(errors),
        }, 1
    return {
        "status": "success",
        "run_id": run_id,
        "errors": [],
    }, 0


def build_parser():
    parser = JsonArgumentParser(prog="backup_flow.py")
    subparsers = parser.add_subparsers(dest="command", required=True)
    plan_parser = subparsers.add_parser("plan")
    plan_parser.add_argument("--config", required=True)
    run_parser = subparsers.add_parser("run")
    run_parser.add_argument("--config", required=True)
    run_parser.add_argument("--dest", required=True)
    run_parser.add_argument("--run-id", required=True)
    verify_parser = subparsers.add_parser("verify-run")
    verify_parser.add_argument("--dest", required=True)
    verify_parser.add_argument("--run-id", required=True)
    return parser


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except CLIError as exc:
        command = argv[0] if argv else ""
        if command == "run":
            result = _run_result("")
            result["error"] = str(exc)
            _emit(result)
        elif command == "verify-run":
            _emit(
                {
                    "status": "failed",
                    "run_id": "",
                    "errors": [str(exc)],
                }
            )
        else:
            _emit({"status": "failed", "error": str(exc)})
        return 2
    if args.command == "plan":
        try:
            load_config(args.config)
        except ConfigError as exc:
            _emit({"status": "failed", "error": str(exc)})
            return 2
        _emit(STAGES)
        return 0
    if args.command == "run":
        result, code = command_run(args.config, args.dest, args.run_id)
        _emit(result)
        return code
    if args.command == "verify-run":
        result, code = command_verify_run(args.dest, args.run_id)
        _emit(result)
        return code
    _emit({"status": "failed", "error": "unknown command"})
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
