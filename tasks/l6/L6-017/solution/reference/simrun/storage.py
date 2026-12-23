import errno
import json
import os
import re
from pathlib import Path

from .model import canonical_bytes, state_sha256, v1_state_sha256


ZERO_HASH = "0" * 64
FORMAL_RE = re.compile(r"^step-(\d{6,})\.json$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class SimError(Exception):
    pass


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def fsync_dir(path):
    try:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(path) + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    fsync_dir(path.parent)


def append_audit(run_dir, action, step, **extra):
    record = {"action": action, "step": step}
    record.update(extra)
    data = (
        json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    audit_path = Path(run_dir) / "audit.log"
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(
        str(audit_path),
        os.O_WRONLY | os.O_CREAT | os.O_APPEND,
        0o644,
    )
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)


def normalize_config(obj):
    if not isinstance(obj, dict):
        raise SimError("configuration must be a JSON object")
    seed = obj.get("seed")
    steps_total = obj.get("steps_total")
    checkpoint_every = obj.get("checkpoint_every")
    width = obj.get("width", 64)
    if not _is_int(seed):
        raise SimError("config field 'seed' must be an integer")
    if not _is_int(steps_total) or steps_total <= 0:
        raise SimError("config field 'steps_total' must be a positive integer")
    if not _is_int(checkpoint_every) or checkpoint_every <= 0:
        raise SimError("config field 'checkpoint_every' must be a positive integer")
    if not _is_int(width) or width <= 0:
        raise SimError("config field 'width' must be a positive integer")
    return {
        "seed": seed,
        "steps_total": steps_total,
        "checkpoint_every": checkpoint_every,
        "width": width,
    }


def load_run_config(run_dir):
    path = Path(run_dir) / "run.json"
    try:
        raw = path.read_text(encoding="utf-8")
        obj = json.loads(raw)
    except Exception as exc:
        raise SimError("cannot read run.json: %s" % exc) from exc
    return normalize_config(obj)


def checkpoint_name(step):
    return "step-%06d.json" % step


def make_checkpoint(step, cells, total_ones, prev_sha256):
    cells_list = list(cells)
    digest = state_sha256(step, cells_list, total_ones)
    return {
        "version": 2,
        "step": step,
        "cells": cells_list,
        "total_ones": total_ones,
        "state_sha256": digest,
        "prev_sha256": prev_sha256,
    }


def write_checkpoint_file_only(cpdir, name, obj):
    atomic_write(Path(cpdir) / name, canonical_bytes(obj))


def write_committed_checkpoint(run_dir, cpdir, obj):
    name = checkpoint_name(obj["step"])
    write_checkpoint_file_only(cpdir, name, obj)
    atomic_write(Path(cpdir) / "LATEST", name.encode("utf-8"))
    append_audit(run_dir, "checkpoint", obj["step"], checkpoint=name)
    return name


def parse_checkpoint(path, width):
    path = Path(path)
    match = FORMAL_RE.match(path.name)
    if not match:
        raise ValueError("invalid checkpoint filename")
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError("invalid checkpoint JSON") from exc
    if not isinstance(obj, dict):
        raise ValueError("checkpoint is not an object")

    step = obj.get("step")
    if not _is_int(step) or step < 0 or int(match.group(1)) != step:
        raise ValueError("invalid step")

    cells = obj.get("cells")
    if not isinstance(cells, list) or len(cells) != width:
        raise ValueError("invalid cells")
    for cell in cells:
        if type(cell) is not int or cell not in (0, 1):
            raise ValueError("invalid cell value")

    state_hash = obj.get("state_sha256")
    prev_hash = obj.get("prev_sha256")
    if not isinstance(state_hash, str) or not HEX64_RE.match(state_hash):
        raise ValueError("invalid state_sha256")
    if not isinstance(prev_hash, str) or not HEX64_RE.match(prev_hash):
        raise ValueError("invalid prev_sha256")

    version = obj.get("version")
    if type(version) is not int:
        raise ValueError("invalid version")

    if version == 2:
        total_ones = obj.get("total_ones")
        if not _is_int(total_ones) or total_ones < 0:
            raise ValueError("invalid total_ones")
        expected = state_sha256(step, cells, total_ones)
        if state_hash != expected:
            raise ValueError("state hash mismatch")
        normalized_total = total_ones
    elif version == 1:
        energy = obj.get("energy")
        if not _is_int(energy) or energy < 0:
            raise ValueError("invalid energy")
        expected = v1_state_sha256(step, cells, energy)
        if state_hash != expected:
            raise ValueError("v1 state hash mismatch")
        normalized_total = energy
    else:
        raise ValueError("unsupported version")

    return {
        "name": path.name,
        "obj": obj,
        "version": version,
        "step": step,
        "cells": list(cells),
        "total_ones": normalized_total,
        "state_sha256": state_hash,
        "prev_sha256": prev_hash,
    }


def scan_checkpoints(cpdir, width):
    cpdir = Path(cpdir)
    valid_records = {}
    invalid_names = []
    tmp_names = []

    if cpdir.exists():
        for entry in sorted(cpdir.iterdir(), key=lambda p: p.name):
            if not entry.is_file():
                continue
            name = entry.name
            if name == "LATEST":
                continue
            if name.endswith(".tmp"):
                tmp_names.append(name)
                continue
            if FORMAL_RE.match(name):
                try:
                    record = parse_checkpoint(entry, width)
                except Exception:
                    invalid_names.append(name)
                else:
                    valid_records[name] = record

    connected_paths = {}
    connected_by_hash = {}
    ordered = sorted(
        valid_records.values(),
        key=lambda rec: (rec["step"], rec["name"]),
    )
    for rec in ordered:
        name = rec["name"]
        path = None
        if rec["step"] == 0:
            if rec["prev_sha256"] == ZERO_HASH:
                path = [name]
        else:
            candidates = [
                pred_name
                for pred_name in connected_by_hash.get(rec["prev_sha256"], [])
                if valid_records[pred_name]["step"] < rec["step"]
            ]
            if candidates:
                pred_name = max(
                    candidates,
                    key=lambda n: (valid_records[n]["step"], n),
                )
                path = connected_paths[pred_name] + [name]

        if path is not None:
            connected_paths[name] = path
            connected_by_hash.setdefault(rec["state_sha256"], []).append(name)

    best_name = None
    if connected_paths:
        best_name = max(
            connected_paths,
            key=lambda n: (valid_records[n]["step"], n),
        )

    return {
        "valid_records": valid_records,
        "invalid_names": invalid_names,
        "tmp_names": tmp_names,
        "connected_paths": connected_paths,
        "best_name": best_name,
    }


def read_latest_pointer(cpdir):
    latest = Path(cpdir) / "LATEST"
    if not latest.exists():
        return False, None
    try:
        text = latest.read_text(encoding="utf-8").strip()
    except Exception:
        return True, None
    if not text:
        return True, None
    return True, text


def move_to_quarantine(cpdir, name):
    cpdir = Path(cpdir)
    src = cpdir / name
    quarantine = cpdir / "quarantine"
    quarantine.mkdir(parents=True, exist_ok=True)

    destination_name = name + ".quarantined" if name.endswith(".tmp") else name
    dst = quarantine / destination_name
    if dst.exists():
        index = 1
        while True:
            candidate = quarantine / (destination_name + ".%d" % index)
            if not candidate.exists():
                dst = candidate
                break
            index += 1

    os.replace(src, dst)
    fsync_dir(cpdir)
    fsync_dir(quarantine)
    return name


def inspect_and_repair(run_dir, cfg, repair=True, write_recovery_audit=True):
    run_dir = Path(run_dir)
    cpdir = run_dir / "checkpoints"
    width = cfg["width"]
    scan = scan_checkpoints(cpdir, width)
    valid_records = scan["valid_records"]
    connected_paths = scan["connected_paths"]

    latest_exists, latest_name = read_latest_pointer(cpdir)
    current_valid = (
        latest_name is not None
        and latest_name in valid_records
        and latest_name in connected_paths
    )

    if current_valid:
        selected = latest_name
    else:
        selected = scan["best_name"]

    chain_names = list(connected_paths[selected]) if selected is not None else []
    chain_set = set(chain_names)

    invalid_names = sorted(set(scan["invalid_names"]))
    non_chain_valid = sorted(
        name for name in valid_records if name not in chain_set
    )
    tmp_names = sorted(set(scan["tmp_names"]))

    candidates = sorted(set(invalid_names + non_chain_valid + tmp_names))
    quarantined = []

    if repair:
        cpdir.mkdir(parents=True, exist_ok=True)
        for name in candidates:
            src = cpdir / name
            if src.exists() and src.is_file():
                quarantined.append(move_to_quarantine(cpdir, name))

        latest_path = cpdir / "LATEST"
        if selected is not None:
            if (not current_valid) or (not latest_exists) or latest_name != selected:
                atomic_write(latest_path, selected.encode("utf-8"))
        else:
            if latest_path.exists():
                try:
                    latest_path.unlink()
                    fsync_dir(cpdir)
                except OSError:
                    pass

        if write_recovery_audit and (not current_valid) and selected is not None:
            append_audit(
                run_dir,
                "recovery",
                valid_records[selected]["step"],
                recovered_to=selected,
            )

    chain_ok = bool(selected is not None and selected in connected_paths)

    return {
        "latest_valid": selected,
        "corrupted": invalid_names,
        "quarantined": sorted(set(quarantined)),
        "chain_ok": chain_ok,
        "valid_records": valid_records,
        "chain_names": chain_names,
        "latest_was_valid": current_valid,
    }


def migrate_v1_chain(run_dir, cpdir, chain_names, valid_records):
    records = [valid_records[name] for name in chain_names]
    for index, rec in enumerate(records):
        if rec["version"] != 1:
            continue

        old_sha = rec["state_sha256"]
        new_sha = state_sha256(
            rec["step"],
            rec["cells"],
            rec["total_ones"],
        )
        new_obj = {
            "version": 2,
            "step": rec["step"],
            "cells": list(rec["cells"]),
            "total_ones": rec["total_ones"],
            "state_sha256": new_sha,
            "prev_sha256": rec["prev_sha256"],
        }
        write_checkpoint_file_only(cpdir, rec["name"], new_obj)
        append_audit(
            run_dir,
            "checkpoint_migrated",
            rec["step"],
            checkpoint=rec["name"],
            old_sha256=old_sha,
            new_sha256=new_sha,
        )

        rec["version"] = 2
        rec["obj"] = new_obj
        rec["state_sha256"] = new_sha

        if index + 1 < len(records):
            successor = records[index + 1]
            if successor["prev_sha256"] != new_sha:
                successor_obj = dict(successor["obj"])
                successor_obj["prev_sha256"] = new_sha
                write_checkpoint_file_only(
                    cpdir,
                    successor["name"],
                    successor_obj,
                )
                successor["obj"] = successor_obj
                successor["prev_sha256"] = new_sha

    return records


def write_final_state(run_dir, step, cells, total_ones):
    digest = state_sha256(step, cells, total_ones)
    final_obj = {
        "step": step,
        "cells": list(cells),
        "total_ones": total_ones,
        "final_state_hash": digest,
    }
    atomic_write(
        Path(run_dir) / "state" / "final.json",
        canonical_bytes(final_obj),
    )
    return digest


def check_final_state(run_dir, record, steps_total):
    final_path = Path(run_dir) / "state" / "final.json"
    if not final_path.exists():
        return False, False
    try:
        obj = json.loads(final_path.read_text(encoding="utf-8"))
    except Exception:
        return False, True
    if not isinstance(obj, dict):
        return False, True
    if obj.get("step") != steps_total:
        return False, True
    if obj.get("final_state_hash") != record["state_sha256"]:
        return False, True
    return True, True
