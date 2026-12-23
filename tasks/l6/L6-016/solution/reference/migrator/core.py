import errno
import fcntl
import hashlib
import json
import os
import re
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


VERSIONS = ["v1", "v2", "v3", "v4"]
VERSION_INDEX = {v: i for i, v in enumerate(VERSIONS)}

STEPS = [
    {"id": "v1->v2", "from": "v1", "to": "v2"},
    {"id": "v2->v3", "from": "v2", "to": "v3"},
    {"id": "v3->v4", "from": "v3", "to": "v4"},
]

SCHEMA_NAME = "schema.json"
LEDGER_NAME = "ledger.json"
AUDIT_NAME = "audit.jsonl"
TXN_NAME = ".migrator-txn.json"
LOCK_NAME = ".migrator.lock"

DT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^\d{2}:\d{2}:\d{2}$")
TAG_RE = re.compile(r"^[a-z0-9]+$")


class MigrationError(Exception):
    pass


class ValidationError(MigrationError):
    pass


class LockBusy(MigrationError):
    pass


def root_path(root):
    return Path(root)


def schema_path(root):
    return root_path(root) / SCHEMA_NAME


def ledger_path(root):
    return root_path(root) / LEDGER_NAME


def audit_path(root):
    return root_path(root) / AUDIT_NAME


def records_path(root):
    return root_path(root) / "data" / "records.jsonl"


def records_tmp_path(root):
    return root_path(root) / "data" / "records.jsonl.tmp"


def marker_path(root):
    return root_path(root) / TXN_NAME


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def json_bytes(obj):
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def fsync_dir(directory):
    try:
        fd = os.open(str(directory), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def write_fsync(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def atomic_write(path, data, tmp_path=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tmp_path) if tmp_path is not None else path.with_name(path.name + ".tmp")
    write_fsync(tmp, data)
    os.replace(tmp, path)
    fsync_dir(path.parent)


def remove_file_quietly(path):
    try:
        os.unlink(path)
        fsync_dir(Path(path).parent)
    except FileNotFoundError:
        pass


def read_schema_version(root):
    p = schema_path(root)
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        raise MigrationError(f"cannot read schema.json: {exc}") from exc
    version = obj.get("version") if isinstance(obj, dict) else None
    if version not in VERSION_INDEX:
        raise MigrationError(f"invalid schema version: {version!r}")
    return version


def load_ledger(root):
    p = ledger_path(root)
    if not p.exists():
        return None
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        raise MigrationError(f"cannot read ledger.json: {exc}") from exc
    if not isinstance(obj, dict):
        raise MigrationError("ledger.json is not an object")
    return obj


def save_ledger(root, ledger):
    atomic_write(ledger_path(root), json_bytes(ledger))


def parse_jsonl(data):
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError(f"records are not valid UTF-8: {exc}") from exc

    if text == "":
        return []

    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()

    records = []
    for index, line in enumerate(lines, start=1):
        if line.endswith("\r"):
            line = line[:-1]
        if line == "":
            raise ValidationError(f"blank line at line {index}")
        try:
            obj = json.loads(line)
        except Exception as exc:
            raise ValidationError(f"invalid JSON at line {index}: {exc}") from exc
        if not isinstance(obj, dict):
            raise ValidationError(f"line {index} is not a JSON object")
        records.append(obj)
    return records


def dump_jsonl(records):
    chunks = []
    for rec in records:
        chunks.append(json.dumps(rec, ensure_ascii=False, separators=(",", ":")))
    if not chunks:
        return b""
    return ("\n".join(chunks) + "\n").encode("utf-8")


def _check_id(rec):
    value = rec.get("id")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValidationError("id must be a positive integer")


def _check_name(rec):
    value = rec.get("name")
    if not isinstance(value, str) or len(value) == 0:
        raise ValidationError("name must be a non-empty string")


def _check_display_name(rec):
    value = rec.get("display_name")
    if not isinstance(value, str) or len(value) == 0:
        raise ValidationError("display_name must be a non-empty string")


def _check_datetime_text(value, label):
    if not isinstance(value, str) or not DT_RE.fullmatch(value):
        raise ValidationError(f"{label} must be YYYY-MM-DDTHH:MM:SS")
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%S")
    except ValueError as exc:
        raise ValidationError(f"invalid {label}: {exc}") from exc


def _check_date_time(date_value, time_value):
    if not isinstance(date_value, str) or not DATE_RE.fullmatch(date_value):
        raise ValidationError("created_date must be YYYY-MM-DD")
    if not isinstance(time_value, str) or not TIME_RE.fullmatch(time_value):
        raise ValidationError("created_time must be HH:MM:SS")
    try:
        datetime.strptime(date_value + "T" + time_value, "%Y-%m-%dT%H:%M:%S")
    except ValueError as exc:
        raise ValidationError(f"invalid created_date/created_time: {exc}") from exc


def _check_tags(rec):
    tags = rec.get("tags")
    if not isinstance(tags, list):
        raise ValidationError("tags must be an array")
    previous = None
    for tag in tags:
        if not isinstance(tag, str) or not tag or not TAG_RE.fullmatch(tag):
            raise ValidationError("each tag must be a non-empty lowercase alphanumeric string")
        if previous is not None:
            if tag == previous:
                raise ValidationError("tags must be unique")
            if tag < previous:
                raise ValidationError("tags must be sorted in ascending order")
        previous = tag


def validate_record(rec, version):
    if not isinstance(rec, dict):
        raise ValidationError("record must be an object")

    if version == "v1":
        expected = ["id", "name", "created_at"]
    elif version == "v2":
        expected = ["id", "name", "display_name", "created_at"]
    elif version == "v3":
        expected = ["id", "name", "display_name", "created_date", "created_time"]
    elif version == "v4":
        expected = ["id", "name", "display_name", "created_date", "created_time", "tags"]
    else:
        raise ValidationError(f"unsupported version: {version}")

    if list(rec.keys()) != expected:
        raise ValidationError(f"field order/set mismatch, expected {expected}")

    _check_id(rec)
    _check_name(rec)

    if version == "v1":
        _check_datetime_text(rec.get("created_at"), "created_at")
        return

    _check_display_name(rec)

    if version == "v2":
        _check_datetime_text(rec.get("created_at"), "created_at")
        return

    _check_date_time(rec.get("created_date"), rec.get("created_time"))
    if version == "v4":
        _check_tags(rec)


def validate_records(records, version):
    seen_ids = set()
    for index, rec in enumerate(records, start=1):
        try:
            validate_record(rec, version)
        except ValidationError as exc:
            raise ValidationError(f"record {index}: {exc}") from exc
        rec_id = rec["id"]
        if rec_id in seen_ids:
            raise ValidationError(f"record {index}: duplicate id {rec_id}")
        seen_ids.add(rec_id)


def normalize_display_name(name):
    normalized = re.sub(r"\s+", " ", name.strip())
    return normalized if normalized else "anonymous"


def make_tags(display_name):
    result = set()
    for raw_token in display_name.split():
        token = raw_token.lower()
        token = re.sub(r"[^a-z0-9]+", "", token)
        if token:
            result.add(token)
    return sorted(result)


def transform_record(rec, from_version):
    if from_version == "v1":
        name = rec["name"]
        return {
            "id": rec["id"],
            "name": name,
            "display_name": normalize_display_name(name),
            "created_at": rec["created_at"],
        }

    if from_version == "v2":
        created_at = rec["created_at"]
        return {
            "id": rec["id"],
            "name": rec["name"],
            "display_name": rec["display_name"],
            "created_date": created_at[:10],
            "created_time": created_at[-8:],
        }

    if from_version == "v3":
        return {
            "id": rec["id"],
            "name": rec["name"],
            "display_name": rec["display_name"],
            "created_date": rec["created_date"],
            "created_time": rec["created_time"],
            "tags": make_tags(rec["display_name"]),
        }

    raise MigrationError(f"no forward transform for {from_version}")


def reverse_record(rec, from_version):
    if from_version == "v4":
        return {
            "id": rec["id"],
            "name": rec["name"],
            "display_name": rec["display_name"],
            "created_date": rec["created_date"],
            "created_time": rec["created_time"],
        }

    if from_version == "v3":
        return {
            "id": rec["id"],
            "name": rec["name"],
            "display_name": rec["display_name"],
            "created_at": rec["created_date"] + "T" + rec["created_time"],
        }

    if from_version == "v2":
        return {
            "id": rec["id"],
            "name": rec["name"],
            "created_at": rec["created_at"],
        }

    raise MigrationError(f"no reverse transform for {from_version}")


def pending_steps(version):
    index = VERSION_INDEX[version]
    return [step["id"] for step in STEPS[index:]]


def backup_rel_path(step_id):
    return f"backups/{step_id}/records.jsonl"


def write_backup(root, step_id, data):
    rel = backup_rel_path(step_id)
    path = root_path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, data)
    digest = sha256_bytes(data)
    atomic_write(path.with_name(path.name + ".sha256"), (digest + "\n").encode("ascii"))
    return rel


def read_backup(root, rel):
    path = root_path(root) / rel
    try:
        data = path.read_bytes()
    except Exception as exc:
        raise MigrationError(f"cannot read backup {rel}: {exc}") from exc

    sha_file = path.with_name(path.name + ".sha256")
    try:
        expected_text = sha_file.read_text(encoding="ascii").strip()
        expected = expected_text.split()[0] if expected_text else ""
    except Exception as exc:
        raise MigrationError(f"cannot read backup checksum for {rel}: {exc}") from exc

    actual = sha256_bytes(data)
    if not expected or expected.lower() != actual.lower():
        raise MigrationError(f"backup checksum mismatch for {rel}")
    return data


def append_audit(root, entry):
    path = audit_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    action = entry.get("action")
    txid = entry.get("txid")

    if txid and path.exists():
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        old = json.loads(line)
                    except Exception:
                        continue
                    if old.get("txid") == txid and old.get("action") == action:
                        return False
        except OSError:
            pass

    out = dict(entry)
    out.setdefault("timestamp", datetime.now(timezone.utc).isoformat())
    line = json.dumps(out, ensure_ascii=False, separators=(",", ":")) + "\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write(line)
        f.flush()
        os.fsync(f.fileno())
    return True


def maybe_crash(point):
    if os.environ.get("MIGRATOR_CRASH_POINT") == point:
        os._exit(17)


def _cleanup_transient_files(root):
    for path in (
        records_tmp_path(root),
        schema_path(root).with_name("schema.json.tmp"),
        ledger_path(root).with_name("ledger.json.tmp"),
        marker_path(root).with_name(TXN_NAME + ".tmp"),
    ):
        try:
            if path.exists():
                os.unlink(path)
        except OSError:
            pass


def write_records_atomic(root, data):
    path = records_path(root)
    tmp = records_tmp_path(root)
    write_fsync(tmp, data)
    os.replace(tmp, path)
    fsync_dir(path.parent)


def _finalize_rollback(root, marker):
    backup_data = read_backup(root, marker["backup_path"])
    restore_version = marker["to_version"]
    step_id = marker["step"]
    txid = marker["txid"]

    write_records_atomic(root, backup_data)
    atomic_write(schema_path(root), json_bytes({"version": restore_version}))

    ledger = load_ledger(root)
    if ledger is None:
        raise MigrationError("ledger.json missing during rollback")

    history = list(ledger.get("history", []))
    if history and history[-1].get("step") == step_id:
        history.pop()
    elif history:
        raise MigrationError("latest ledger step does not match rollback transaction")

    applied = list(ledger.get("applied_steps", []))
    if applied and applied[-1] == step_id:
        applied.pop()

    ledger["current_version"] = restore_version
    ledger["applied_steps"] = applied
    ledger["history"] = history
    ledger["checksum"] = sha256_bytes(backup_data)
    ledger["backup_path"] = history[-1].get("backup_path") if history else None
    ledger["last_txid"] = txid
    save_ledger(root, ledger)

    append_audit(
        root,
        {
            "action": "step_rollback",
            "step": step_id,
            "from_version": marker["from_version"],
            "to_version": restore_version,
            "txid": txid,
        },
    )


def recover(root):
    mp = marker_path(root)
    if not mp.exists():
        _cleanup_transient_files(root)
        return

    try:
        marker = json.loads(mp.read_text(encoding="utf-8"))
    except Exception as exc:
        raise MigrationError(f"cannot read transaction marker: {exc}") from exc

    kind = marker.get("kind")
    txid = marker.get("txid")
    ledger = load_ledger(root)

    if kind == "apply":
        committed = (
            ledger is not None
            and ledger.get("last_txid") == txid
            and ledger.get("current_version") == marker.get("to_version")
        )
        if committed:
            append_audit(
                root,
                {
                    "action": "step_apply",
                    "step": marker["step"],
                    "from_version": marker["from_version"],
                    "to_version": marker["to_version"],
                    "txid": txid,
                },
            )
        else:
            backup_data = read_backup(root, marker["backup_path"])
            write_records_atomic(root, backup_data)
            atomic_write(schema_path(root), json_bytes({"version": marker["from_version"]}))

    elif kind == "rollback":
        committed = (
            ledger is not None
            and ledger.get("last_txid") == txid
            and ledger.get("current_version") == marker.get("to_version")
        )
        if committed:
            append_audit(
                root,
                {
                    "action": "step_rollback",
                    "step": marker["step"],
                    "from_version": marker["from_version"],
                    "to_version": marker["to_version"],
                    "txid": txid,
                },
            )
        else:
            _finalize_rollback(root, marker)
    else:
        raise MigrationError(f"unknown transaction marker kind: {kind!r}")

    remove_file_quietly(mp)
    _cleanup_transient_files(root)


def apply_one_step(root, step):
    step_id = step["id"]
    from_version = step["from"]
    to_version = step["to"]

    rpath = records_path(root)
    try:
        source_data = rpath.read_bytes()
    except Exception as exc:
        raise MigrationError(f"cannot read records: {exc}") from exc

    source_records = parse_jsonl(source_data)
    validate_records(source_records, from_version)

    ledger_before = load_ledger(root)
    if ledger_before is not None and ledger_before.get("current_version") != from_version:
        raise MigrationError(
            f"ledger version {ledger_before.get('current_version')!r} does not match source {from_version}"
        )

    txid = uuid.uuid4().hex
    backup_rel = backup_rel_path(step_id)
    marker = {
        "kind": "apply",
        "txid": txid,
        "step": step_id,
        "from_version": from_version,
        "to_version": to_version,
        "backup_path": backup_rel,
    }
    atomic_write(marker_path(root), json_bytes(marker))

    write_backup(root, step_id, source_data)
    maybe_crash("after_backup")

    transformed = [transform_record(rec, from_version) for rec in source_records]
    validate_records(transformed, to_version)
    if len(transformed) != len(source_records):
        raise MigrationError("record count changed during transformation")

    target_data = dump_jsonl(transformed)
    tmp = records_tmp_path(root)
    write_fsync(tmp, target_data)

    checked = parse_jsonl(tmp.read_bytes())
    validate_records(checked, to_version)
    if len(checked) != len(source_records):
        raise MigrationError("temporary record count does not match backup")

    os.replace(tmp, rpath)
    fsync_dir(rpath.parent)
    maybe_crash("after_replace")

    atomic_write(schema_path(root), json_bytes({"version": to_version}))
    maybe_crash("after_schema")

    ledger = ledger_before if ledger_before is not None else {}
    history = list(ledger.get("history", []))
    applied = list(ledger.get("applied_steps", []))

    digest = sha256_bytes(target_data)
    entry = {
        "step": step_id,
        "from_version": from_version,
        "to_version": to_version,
        "checksum": digest,
        "backup_path": backup_rel,
        "txid": txid,
    }
    history.append(entry)
    applied.append(step_id)

    ledger["current_version"] = to_version
    ledger["applied_steps"] = applied
    ledger["history"] = history
    ledger["checksum"] = digest
    ledger["backup_path"] = backup_rel
    ledger["last_txid"] = txid
    save_ledger(root, ledger)

    append_audit(
        root,
        {
            "action": "step_apply",
            "step": step_id,
            "from_version": from_version,
            "to_version": to_version,
            "txid": txid,
        },
    )

    remove_file_quietly(marker_path(root))


def rollback_one_step(root):
    ledger = load_ledger(root)
    if ledger is None:
        return False

    history = list(ledger.get("history", []))
    if not history:
        return False

    entry = history[-1]
    step_id = entry.get("step")
    backup_rel = entry.get("backup_path")
    original_version = entry.get("from_version")
    current_version = entry.get("to_version")

    if not step_id or not backup_rel or not original_version or not current_version:
        raise MigrationError("ledger history entry is incomplete")

    txid = uuid.uuid4().hex
    marker = {
        "kind": "rollback",
        "txid": txid,
        "step": step_id,
        "from_version": current_version,
        "to_version": original_version,
        "backup_path": backup_rel,
    }
    atomic_write(marker_path(root), json_bytes(marker))
    _finalize_rollback(root, marker)
    remove_file_quietly(marker_path(root))
    return True


def compute_status(root):
    version = read_schema_version(root)
    malformed_ledger = False
    try:
        ledger = load_ledger(root)
    except Exception:
        ledger = None
        malformed_ledger = True

    applied_steps = []
    last_step = None
    if isinstance(ledger, dict):
        raw_applied = ledger.get("applied_steps", [])
        if isinstance(raw_applied, list):
            applied_steps = list(raw_applied)
            if applied_steps:
                last_step = applied_steps[-1]

    dirty = malformed_ledger
    if marker_path(root).exists() or records_tmp_path(root).exists():
        dirty = True

    if ledger is None:
        if version != "v1" or malformed_ledger:
            dirty = True
    else:
        if ledger.get("current_version") != version:
            dirty = True
        try:
            actual_checksum = sha256_bytes(records_path(root).read_bytes())
            if ledger.get("checksum") != actual_checksum:
                dirty = True
        except Exception:
            dirty = True

    return {
        "schema_version": version,
        "applied_steps": applied_steps,
        "last_step": last_step,
        "pending_steps": pending_steps(version),
        "dirty": bool(dirty),
    }


def verify_root(root):
    try:
        version = read_schema_version(root)
        data = records_path(root).read_bytes()
        records = parse_jsonl(data)
        validate_records(records, version)
        digest = sha256_bytes(data)
        ledger = load_ledger(root)

        if ledger is None:
            if version != "v1":
                raise MigrationError("ledger.json is missing")
        else:
            if ledger.get("current_version") != version:
                raise MigrationError(
                    f"ledger version {ledger.get('current_version')!r} does not match schema {version}"
                )
            if ledger.get("checksum") != digest:
                raise MigrationError("records checksum does not match ledger")

        return True, {"valid": True, "version": version, "records": len(records)}
    except Exception as exc:
        reason = str(exc) if str(exc) else exc.__class__.__name__
        return False, {"valid": False, "reason": reason}


def read_view(root, target_version, out_file):
    current_version = read_schema_version(root)
    if VERSION_INDEX[target_version] > VERSION_INDEX[current_version]:
        raise MigrationError("target version is newer than current version")

    data = records_path(root).read_bytes()
    records = parse_jsonl(data)
    validate_records(records, current_version)

    current_index = VERSION_INDEX[current_version]
    target_index = VERSION_INDEX[target_version]
    working = records
    while current_index > target_index:
        source_version = VERSIONS[current_index]
        working = [reverse_record(rec, source_version) for rec in working]
        current_index -= 1

    output_data = dump_jsonl(working)
    out_path = Path(out_file)
    atomic_write(out_path, output_data)


@contextmanager
def root_lock(root):
    path = root_path(root) / LOCK_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = open(path, "a+")
    try:
        try:
            fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                fd.close()
                raise LockBusy("another migration command holds the lock") from exc
            raise

        try:
            hold_text = os.environ.get("MIGRATOR_LOCK_HOLD_MS", "0")
            try:
                hold_ms = int(hold_text)
            except ValueError:
                hold_ms = 0
            if hold_ms > 0:
                time.sleep(hold_ms / 1000.0)
            yield
        finally:
            try:
                fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
            finally:
                fd.close()
    finally:
        try:
            if not fd.closed:
                fd.close()
        except Exception:
            pass
