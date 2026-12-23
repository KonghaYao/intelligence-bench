import os

from .segment import scan_entry
from .util import fsync_dir


def referenced_segment_paths(manifest):
    return {entry["path"] for entry in manifest.get("segments", [])}


def cleanup_orphans(directory, manifest):
    removed = []
    seg_dir = os.path.join(directory, "segments")
    os.makedirs(seg_dir, exist_ok=True)
    referenced = {os.path.basename(p) for p in referenced_segment_paths(manifest)}
    changed = False
    for name in sorted(os.listdir(seg_dir)):
        full = os.path.join(seg_dir, name)
        if not os.path.isfile(full):
            continue
        if name not in referenced:
            try:
                os.remove(full)
                removed.append("segments/%s" % name)
                changed = True
            except FileNotFoundError:
                pass
    for name in sorted(os.listdir(directory)):
        full = os.path.join(directory, name)
        if not os.path.isfile(full):
            continue
        if name.endswith(".tmp") or name.startswith(".tmp"):
            try:
                os.remove(full)
                removed.append(name)
                changed = True
            except FileNotFoundError:
                pass
    if changed:
        fsync_dir(seg_dir)
        fsync_dir(directory)
    return removed


def truncate_active_tail(directory, manifest):
    active = manifest.get("active_segment")
    if not active:
        return {"changed": False, "truncated_bytes": 0}
    entry = None
    for candidate in manifest.get("segments", []):
        if candidate.get("path") == active:
            entry = candidate
            break
    if entry is None:
        raise RuntimeError("active segment is not listed in manifest")
    path = os.path.join(directory, active)
    if not os.path.exists(path):
        raise RuntimeError("active segment file is missing: %s" % active)
    expected = int(entry.get("size", 0))
    actual = os.path.getsize(path)
    if actual < expected:
        raise RuntimeError(
            "active segment is shorter than committed size: %d < %d"
            % (actual, expected)
        )
    truncated = 0
    if actual > expected:
        fd = os.open(path, os.O_RDWR)
        try:
            os.ftruncate(fd, expected)
            os.fsync(fd)
        finally:
            os.close(fd)
        truncated = actual - expected

    records, err, _, _ = scan_entry(directory, entry)
    if err is not None:
        raise RuntimeError(
            "active segment still corrupt after tail recovery: %s at %s"
            % (err.get("reason"), err.get("offset"))
        )
    return {"changed": truncated > 0, "truncated_bytes": truncated}
