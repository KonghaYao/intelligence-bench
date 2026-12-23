import os

from . import codec
from .util import StoreError, fsync_dir, sha256_bytes, sha256_file


def ensure_segment_dirs(directory):
    os.makedirs(os.path.join(directory, "segments"), exist_ok=True)
    os.makedirs(os.path.join(directory, "quarantine"), exist_ok=True)


def create_empty_segment(directory, rel_path, version=2):
    abs_path = os.path.join(directory, rel_path)
    parent = os.path.dirname(abs_path)
    os.makedirs(parent, exist_ok=True)
    data = codec.header_bytes(int(version))
    with open(abs_path, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    fsync_dir(parent)
    return {
        "path": rel_path,
        "format_version": int(version),
        "sealed": False,
        "min_seq": None,
        "max_seq": None,
        "count": 0,
        "size": len(data),
        "sha256": sha256_bytes(data),
    }


def write_v2_segment(directory, rel_path, records):
    abs_path = os.path.join(directory, rel_path)
    parent = os.path.dirname(abs_path)
    os.makedirs(parent, exist_ok=True)
    data = bytearray(codec.header_bytes(2))
    seqs = []
    for seq, key, value in records:
        data.extend(codec.encode_frame_v2(seq, key, value))
        seqs.append(int(seq))
    raw = bytes(data)
    with open(abs_path, "wb") as fh:
        fh.write(raw)
        fh.flush()
        os.fsync(fh.fileno())
    fsync_dir(parent)
    return {
        "path": rel_path,
        "format_version": 2,
        "sealed": True,
        "min_seq": min(seqs) if seqs else None,
        "max_seq": max(seqs) if seqs else None,
        "count": len(seqs),
        "size": len(raw),
        "sha256": sha256_bytes(raw),
    }


def write_v1_segment(directory, rel_path, records):
    abs_path = os.path.join(directory, rel_path)
    parent = os.path.dirname(abs_path)
    os.makedirs(parent, exist_ok=True)
    data = bytearray(codec.header_bytes(1))
    for key, value in records:
        data.extend(codec.encode_frame_v1(key, value))
    raw = bytes(data)
    with open(abs_path, "wb") as fh:
        fh.write(raw)
        fh.flush()
        os.fsync(fh.fileno())
    fsync_dir(parent)
    return len(raw), sha256_bytes(raw)


def scan_entry(directory, entry):
    rel = entry["path"]
    abs_path = os.path.join(directory, rel)
    try:
        with open(abs_path, "rb") as fh:
            data = fh.read()
    except FileNotFoundError:
        return None, {"record_offset": 0, "reason": "segment file missing"}, None, None

    version = entry.get("format_version")
    if version is None:
        version = 1 if rel.endswith(".s1") else 2
    base_seq = entry.get("min_seq") if int(version) == 1 else None
    records, err = codec.scan_bytes(
        data, expected_version=int(version), base_seq=base_seq
    )
    return records, err, len(data), sha256_bytes(data)


def inspect_entry(directory, entry):
    abs_path = os.path.join(directory, entry["path"])
    try:
        with open(abs_path, "rb") as fh:
            data = fh.read()
    except FileNotFoundError:
        return {
            "ok": False,
            "reason": "segment file missing",
            "first_bad_offset": 0,
            "actual_size": None,
            "sha256": None,
            "records": [],
        }

    version = int(entry.get("format_version", 1 if entry["path"].endswith(".s1") else 2))
    base_seq = entry.get("min_seq") if version == 1 else None
    records, err = codec.scan_bytes(data, expected_version=version, base_seq=base_seq)
    actual_sha = sha256_bytes(data)
    first = {"ok": True, "reason": None, "first_bad_offset": None}

    if err is not None:
        first = {
            "ok": False,
            "reason": err.get("reason", "segment parse error"),
            "first_bad_offset": int(err.get("offset", 0)),
            "error_sequence": err.get("sequence"),
        }

    if len(data) != int(entry.get("size", len(data))):
        if first["ok"]:
            first = {
                "ok": False,
                "reason": "segment size mismatch",
                "first_bad_offset": min(len(data), int(entry.get("size", 0))),
            }

    if actual_sha != entry.get("sha256"):
        if first["ok"]:
            first = {
                "ok": False,
                "reason": "segment digest mismatch",
                "first_bad_offset": 0,
            }

    if err is None:
        seqs = [r["seq"] for r in records if r.get("seq") is not None]
        actual_count = len(records)
        actual_min = min(seqs) if seqs else None
        actual_max = max(seqs) if seqs else None
        if actual_count != int(entry.get("count", actual_count)):
            if first["ok"]:
                first = {
                    "ok": False,
                    "reason": "segment record count mismatch",
                    "first_bad_offset": 0,
                }
        if actual_min != entry.get("min_seq") or actual_max != entry.get("max_seq"):
            if first["ok"]:
                first = {
                    "ok": False,
                    "reason": "segment sequence range mismatch",
                    "first_bad_offset": 0,
                }

    first["actual_size"] = len(data)
    first["sha256"] = actual_sha
    first["records"] = records
    first["parse_error_sequence"] = err.get("sequence") if err else None
    return first


def append_frame(abs_path, frame_bytes):
    offset = os.path.getsize(abs_path)
    with open(abs_path, "ab") as fh:
        fh.write(frame_bytes)
        fh.flush()
        os.fsync(fh.fileno())
    return offset, offset + len(frame_bytes)


def remove_segment_file(directory, rel_path):
    path = os.path.join(directory, rel_path)
    try:
        os.remove(path)
        return True
    except FileNotFoundError:
        return False
