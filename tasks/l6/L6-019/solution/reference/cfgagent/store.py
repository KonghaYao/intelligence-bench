import json
import os
import uuid
from pathlib import Path

from .util import atomic_write_json, copy_files_to_dir, files_digest, fsync_dir, remove_path, scan_dir


SCHEMA_VERSION = 2


def default_state():
    return {
        "schema_version": SCHEMA_VERSION,
        "current_version": None,
        "current_digest": None,
        "current_files": {},
        "lkg_version": None,
        "lkg_digest": None,
        "lkg_files": {},
        "quarantined_versions": [],
        "failure_counts": {},
        "generation": 0,
        "history": [],
        "processed_txns": [],
    }


def state_path(state_dir):
    return Path(state_dir) / "state.json"


def journal_path(state_dir):
    return Path(state_dir) / "journal.json"


def _as_files(value):
    if not isinstance(value, dict):
        return {}
    out = {}
    for k, v in value.items():
        out[str(k)] = str(v).lower()
    return out


def _as_quarantine(value):
    if isinstance(value, dict):
        vals = [str(k) for k in value.keys()]
    elif isinstance(value, list):
        vals = [str(v) for v in value]
    else:
        vals = []
    return sorted(set(vals))


def _as_counts(value):
    out = {}
    if isinstance(value, dict):
        for k, v in value.items():
            try:
                out[str(k)] = int(v)
            except Exception:
                pass
    return out


def normalize_state(raw):
    base = default_state()
    if not isinstance(raw, dict):
        return base
    current_version = raw.get("current_version", raw.get("config_version"))
    if current_version is not None:
        current_version = str(current_version)
    lkg_version = raw.get("lkg_version", current_version)
    if lkg_version is not None:
        lkg_version = str(lkg_version)

    root_files = _as_files(raw.get("files"))
    current_files = raw.get("current_files")
    if not isinstance(current_files, dict):
        current_files = _as_files(raw.get("active_files"))
        if not current_files:
            current_files = root_files
    else:
        current_files = _as_files(current_files)

    lkg_files = raw.get("lkg_files")
    if not isinstance(lkg_files, dict):
        lkg_files = current_files if current_files else root_files
    else:
        lkg_files = _as_files(lkg_files)

    current_digest = raw.get("current_digest")
    if current_digest is None and current_version is not None:
        current_digest = files_digest(current_files)
    lkg_digest = raw.get("lkg_digest")
    if lkg_digest is None and lkg_version is not None:
        lkg_digest = files_digest(lkg_files)

    out = dict(base)
    out["current_version"] = current_version
    out["current_digest"] = current_digest
    out["current_files"] = current_files
    out["lkg_version"] = lkg_version
    out["lkg_digest"] = lkg_digest
    out["lkg_files"] = lkg_files
    out["quarantined_versions"] = _as_quarantine(raw.get("quarantined_versions"))
    out["failure_counts"] = _as_counts(raw.get("failure_counts"))
    try:
        out["generation"] = int(raw.get("generation", 0))
    except Exception:
        out["generation"] = 0
    out["history"] = list(raw.get("history")) if isinstance(raw.get("history"), list) else []
    out["processed_txns"] = list(raw.get("processed_txns")) if isinstance(raw.get("processed_txns"), list) else []
    return out


def load_state(state_dir):
    p = state_path(state_dir)
    if not p.exists():
        return default_state()
    with open(p, "r", encoding="utf-8") as f:
        raw = json.load(f)
    return normalize_state(raw)


def save_state(state_dir, state):
    data = normalize_state(state)
    atomic_write_json(state_path(state_dir), data)
    return data


def get_raw_schema(state_dir):
    p = state_path(state_dir)
    if not p.exists():
        return SCHEMA_VERSION
    try:
        with open(p, "r", encoding="utf-8") as f:
            raw = json.load(f)
        return int(raw.get("schema_version", 1))
    except Exception:
        return 1


def migrate_state_file(state_dir):
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    p = state_path(state_dir)
    if not p.exists():
        save_state(state_dir, default_state())
        return True
    with open(p, "r", encoding="utf-8") as f:
        raw = json.load(f)
    if raw.get("schema_version") == SCHEMA_VERSION:
        return False
    save_state(state_dir, normalize_state(raw))
    return True


def write_journal(state_dir, journal):
    atomic_write_json(journal_path(state_dir), journal)


def read_journal(state_dir):
    p = journal_path(state_dir)
    if not p.exists():
        return None
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)


def clear_journal(state_dir):
    p = journal_path(state_dir)
    if os.path.lexists(str(p)):
        p.unlink()
        fsync_dir(p.parent)


def lkg_root(state_dir):
    return Path(state_dir) / "lkg"


def snapshot_path(state_dir, digest):
    return lkg_root(state_dir) / str(digest)


def ensure_snapshot(state_dir, digest, files, source_root):
    root = lkg_root(state_dir)
    root.mkdir(parents=True, exist_ok=True)
    target = snapshot_path(state_dir, digest)
    if target.exists() and scan_dir(target) == files:
        return target
    remove_path(target)
    tmp = root / (".tmp-" + digest[:12] + "-" + uuid.uuid4().hex[:10])
    copy_files_to_dir(source_root, files, tmp)
    os.replace(str(tmp), str(target))
    fsync_dir(root)
    return target
