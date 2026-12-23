import errno
import fcntl
import json
import os
import tempfile
import time

REQUIRED_SINK_KEYS = frozenset(("_source", "_offset", "id", "ts", "payload"))
CHECKPOINT_FILENAME = "checkpoint.json"


class AlreadyLocked(Exception):
    pass


def _is_int(value):
    return type(value) is int


def _is_nonempty_str(value):
    return isinstance(value, str) and value != ""


def _fsync_dir(directory):
    try:
        flags = os.O_RDONLY
        if hasattr(os, "O_DIRECTORY"):
            flags |= os.O_DIRECTORY
        fd = os.open(directory, flags)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def atomic_write_bytes(path, data, prefix=".tmp-"):
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=prefix, dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        _fsync_dir(directory)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def load_config(config_path):
    config_abs = os.path.abspath(config_path)
    with open(config_abs, "r", encoding="utf-8") as fh:
        raw = json.load(fh)

    if type(raw) is not dict:
        raise ValueError("config must be a JSON object")

    base = os.path.dirname(config_abs)

    def resolve(value):
        if os.path.isabs(value):
            return os.path.normpath(value)
        return os.path.normpath(os.path.join(base, value))

    source_raw = raw.get("source_dir")
    sink_raw = raw.get("sink_file")
    state_raw = raw.get("state_dir")

    if not _is_nonempty_str(source_raw):
        raise ValueError("source_dir must be a non-empty string")
    if not _is_nonempty_str(sink_raw):
        raise ValueError("sink_file must be a non-empty string")
    if not _is_nonempty_str(state_raw):
        raise ValueError("state_dir must be a non-empty string")

    source_dir = resolve(source_raw)
    sink_file = resolve(sink_raw)
    state_dir = resolve(state_raw)

    batch_size = raw.get("batch_size", 100)
    if not _is_int(batch_size) or batch_size < 1 or batch_size > 500:
        raise ValueError("batch_size must be an integer in range 1-500")

    lock_raw = raw.get("lock_file")
    if lock_raw is None:
        lock_file = os.path.join(state_dir, "LOCK")
    else:
        if not _is_nonempty_str(lock_raw):
            raise ValueError("lock_file must be a non-empty string")
        lock_file = resolve(lock_raw)

    return {
        "source_dir": source_dir,
        "sink_file": sink_file,
        "state_dir": state_dir,
        "batch_size": batch_size,
        "lock_file": lock_file,
    }


def acquire_lock(lock_file):
    directory = os.path.dirname(lock_file) or "."
    os.makedirs(directory, exist_ok=True)
    fd = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o666)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        locked_errnos = (errno.EACCES, errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN))
        if exc.errno in locked_errnos:
            raise AlreadyLocked("another spooler instance is already running")
        raise
    return fd


def release_lock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def make_sink_record(source, offset, event):
    return {
        "_source": source,
        "_offset": offset,
        "id": event["id"],
        "ts": event["ts"],
        "payload": event["payload"],
    }


def encode_sink_record(record):
    out = {
        "_source": record["_source"],
        "_offset": record["_offset"],
        "id": record["id"],
        "ts": record["ts"],
        "payload": record["payload"],
    }
    return (json.dumps(out, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def parse_sink_record_body(body):
    try:
        obj = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid JSON") from exc

    if type(obj) is not dict:
        raise ValueError("record is not an object")
    if frozenset(obj.keys()) != REQUIRED_SINK_KEYS:
        raise ValueError("record does not have the required fixed fields")
    if not _is_nonempty_str(obj.get("_source")):
        raise ValueError("invalid _source")
    if not _is_int(obj.get("_offset")) or obj["_offset"] < 0:
        raise ValueError("invalid _offset")
    if not _is_nonempty_str(obj.get("id")):
        raise ValueError("invalid id")
    if not _is_int(obj.get("ts")):
        raise ValueError("invalid ts")
    return obj


def parse_source_line(line):
    try:
        obj = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid source JSON") from exc

    if type(obj) is not dict:
        raise ValueError("source event is not a JSON object")
    if not _is_nonempty_str(obj.get("id")):
        raise ValueError("source event has invalid id")
    if not _is_int(obj.get("ts")):
        raise ValueError("source event has invalid ts")
    if "payload" not in obj:
        raise ValueError("source event has no payload")
    return obj


def save_checkpoint(state_dir, source_dir, sink_file, sources, sink_unique):
    os.makedirs(state_dir, exist_ok=True)
    source_items = []
    for name in sorted(sources.keys()):
        entry = sources[name]
        source_items.append(
            {
                "name": name,
                "dev": int(entry["dev"]),
                "inode": int(entry["inode"]),
                "offset": int(entry["offset"]),
            }
        )

    doc = {
        "version": 1,
        "source_dir": os.path.normpath(source_dir),
        "sink_file": os.path.normpath(sink_file),
        "sink_unique": int(sink_unique),
        "sources": source_items,
    }
    data = (json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    checkpoint_path = os.path.join(state_dir, CHECKPOINT_FILENAME)
    atomic_write_bytes(checkpoint_path, data, prefix=".checkpoint.")


def load_checkpoint(state_dir):
    path = os.path.join(state_dir, CHECKPOINT_FILENAME)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return None, False

    if type(doc) is not dict:
        return None, False
    if not _is_nonempty_str(doc.get("source_dir")):
        return None, False
    if not _is_nonempty_str(doc.get("sink_file")):
        return None, False
    if "sink_unique" in doc and not _is_int(doc.get("sink_unique")):
        return None, False

    sources = doc.get("sources")
    if type(sources) is not list:
        return None, False

    for entry in sources:
        if type(entry) is not dict:
            return None, False
        if not _is_nonempty_str(entry.get("name")):
            return None, False
        if not _is_int(entry.get("dev")):
            return None, False
        if not _is_int(entry.get("inode")):
            return None, False
        if not _is_int(entry.get("offset")) or entry["offset"] < 0:
            return None, False

    return doc, True


def _ensure_sink_exists(sink_file):
    directory = os.path.dirname(sink_file) or "."
    os.makedirs(directory, exist_ok=True)
    if os.path.exists(sink_file):
        return
    fd = os.open(sink_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o666)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_dir(directory)


def _append_sink_batch(sink_file, records):
    if not records:
        return

    data = b"".join(encode_sink_record(record) for record in records)
    directory = os.path.dirname(sink_file) or "."
    os.makedirs(directory, exist_ok=True)
    existed = os.path.exists(sink_file)

    fd = os.open(sink_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o666)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write to sink")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)

    if not existed:
        _fsync_dir(directory)

    if os.environ.get("SPOOLER_CRASH_AFTER") == "sink_write":
        os._exit(17)


def recover_sink(sink_file):
    if not os.path.exists(sink_file):
        return {
            "seen": set(),
            "unique": 0,
            "had_corrupt": False,
            "had_duplicates": False,
            "rewritten": False,
        }

    records = []
    seen = set()
    had_corrupt = False
    had_duplicates = False
    missing_trailing_newline = False

    with open(sink_file, "rb") as fh:
        while True:
            raw = fh.readline()
            if not raw:
                break
            if raw.endswith(b"\n"):
                body = raw[:-1]
            else:
                body = raw
                missing_trailing_newline = True

            try:
                record = parse_sink_record_body(body)
            except ValueError:
                had_corrupt = True
                continue

            rid = record["id"]
            if rid in seen:
                had_duplicates = True
                continue

            seen.add(rid)
            records.append(record)

    rewritten = False
    if had_corrupt or had_duplicates or missing_trailing_newline:
        records.sort(key=lambda record: (record["_source"], record["_offset"]))
        data = b"".join(encode_sink_record(record) for record in records)
        atomic_write_bytes(sink_file, data, prefix=".sink.")
        rewritten = True

    return {
        "seen": seen,
        "unique": len(seen),
        "had_corrupt": had_corrupt,
        "had_duplicates": had_duplicates,
        "rewritten": rewritten,
    }


def _list_log_files(source_dir):
    if not os.path.isdir(source_dir):
        raise ValueError("source_dir is not a directory: " + source_dir)
    names = []
    for name in os.listdir(source_dir):
        if not name.endswith(".log"):
            continue
        path = os.path.join(source_dir, name)
        if os.path.isfile(path):
            names.append(name)
    names.sort()
    return names


def _scan_once(source_dir, sink_file, state_dir, state_sources, seen_ids, batch_size):
    progressed = False
    pending = {}
    batch = []

    def set_pending(name, dev, inode, offset):
        old = pending.get(name)
        if old is None:
            old = state_sources.get(name)
        if (
            old is None
            or old.get("dev") != dev
            or old.get("inode") != inode
            or old.get("offset") != offset
        ):
            pending[name] = {"dev": dev, "inode": inode, "offset": offset}

    def commit():
        nonlocal batch, pending
        if batch:
            _append_sink_batch(sink_file, batch)
        if pending:
            for name, entry in pending.items():
                state_sources[name] = entry
            save_checkpoint(
                state_dir,
                source_dir,
                sink_file,
                state_sources,
                len(seen_ids),
            )
            pending.clear()
        if batch:
            batch = []

    source_names = _list_log_files(source_dir)

    for name in source_names:
        path = os.path.join(source_dir, name)
        try:
            fd = os.open(path, os.O_RDONLY)
        except FileNotFoundError:
            continue

        try:
            st = os.fstat(fd)
            previous = state_sources.get(name)
            same_file = (
                previous is not None
                and previous["dev"] == st.st_dev
                and previous["inode"] == st.st_ino
                and previous["offset"] <= st.st_size
            )
            start = previous["offset"] if same_file else 0

            set_pending(name, st.st_dev, st.st_ino, start)

            fh = os.fdopen(fd, "rb")
            fd = -1
            try:
                fh.seek(start)
                offset = start

                while True:
                    line = fh.readline()
                    if not line:
                        break

                    line_start = offset
                    if line.endswith(b"\n"):
                        event = parse_source_line(line)
                    else:
                        try:
                            event = parse_source_line(line)
                        except ValueError:
                            break

                    offset += len(line)
                    progressed = True
                    set_pending(name, st.st_dev, st.st_ino, offset)

                    event_id = event["id"]
                    if event_id in seen_ids:
                        continue

                    seen_ids.add(event_id)
                    batch.append(make_sink_record(name, line_start, event))

                    if len(batch) >= batch_size:
                        commit()
            finally:
                fh.close()
        finally:
            if fd != -1:
                os.close(fd)

    if batch or pending:
        commit()

    return progressed


def run_command(config_path, once=False):
    cfg = load_config(config_path)
    source_dir = cfg["source_dir"]
    sink_file = cfg["sink_file"]
    state_dir = cfg["state_dir"]
    batch_size = cfg["batch_size"]
    lock_file = cfg["lock_file"]

    os.makedirs(state_dir, exist_ok=True)
    lock_fd = acquire_lock(lock_file)
    try:
        hold_raw = os.environ.get("SPOOLER_LOCK_HOLD_MS")
        if hold_raw:
            try:
                hold_ms = int(hold_raw)
            except ValueError:
                hold_ms = 0
            if hold_ms > 0:
                time.sleep(hold_ms / 1000.0)

        recovery = recover_sink(sink_file)
        seen_ids = recovery["seen"]

        doc, checkpoint_ok = load_checkpoint(state_dir)
        state_sources = {}
        needs_reset = False

        if checkpoint_ok:
            same_source = os.path.normpath(doc["source_dir"]) == os.path.normpath(source_dir)
            same_sink = os.path.normpath(doc["sink_file"]) == os.path.normpath(sink_file)
            if not same_source or not same_sink:
                needs_reset = True
            else:
                for entry in doc["sources"]:
                    state_sources[entry["name"]] = {
                        "dev": entry["dev"],
                        "inode": entry["inode"],
                        "offset": entry["offset"],
                    }
                checkpoint_unique = doc.get("sink_unique")
                if _is_int(checkpoint_unique) and recovery["unique"] < checkpoint_unique:
                    needs_reset = True
                    state_sources = {}
        else:
            needs_reset = True

        if recovery["had_corrupt"]:
            needs_reset = True
            state_sources = {}

        _ensure_sink_exists(sink_file)

        if needs_reset:
            save_checkpoint(
                state_dir,
                source_dir,
                sink_file,
                {},
                len(seen_ids),
            )

        while True:
            progressed = _scan_once(
                source_dir,
                sink_file,
                state_dir,
                state_sources,
                seen_ids,
                batch_size,
            )
            if once:
                break
            if not progressed:
                break

        return 0
    finally:
        release_lock(lock_fd)


def count_unique_sink_ids(sink_file):
    if not sink_file or not os.path.exists(sink_file):
        return 0
    seen = set()
    with open(sink_file, "rb") as fh:
        for raw in fh:
            body = raw[:-1] if raw.endswith(b"\n") else raw
            try:
                record = parse_sink_record_body(body)
            except ValueError:
                continue
            seen.add(record["id"])
    return len(seen)


def get_status(state_dir):
    doc, ok = load_checkpoint(state_dir)
    source_items = []
    sink_ids = 0

    if ok:
        for entry in doc["sources"]:
            source_items.append(
                {
                    "name": entry["name"],
                    "inode": entry["inode"],
                    "offset": entry["offset"],
                }
            )
        sink_ids = count_unique_sink_ids(doc.get("sink_file"))

    return {"sources": source_items, "sink_ids": sink_ids}


def _check_state_consistent(doc, checkpoint_ok):
    if not checkpoint_ok:
        return False

    source_dir = doc.get("source_dir")
    sink_file = doc.get("sink_file")

    if not _is_nonempty_str(source_dir) or not os.path.isdir(source_dir):
        return False
    if not _is_nonempty_str(sink_file) or not os.path.isfile(sink_file):
        return False

    entries = {}
    for entry in doc.get("sources", []):
        entries[entry["name"]] = entry

    try:
        current_names = _list_log_files(source_dir)
    except Exception:
        return False

    for name in current_names:
        entry = entries.get(name)
        if entry is None:
            return False
        path = os.path.join(source_dir, name)
        try:
            st = os.stat(path)
        except OSError:
            return False
        if entry["dev"] != st.st_dev or entry["inode"] != st.st_ino:
            return False
        if entry["offset"] > st.st_size:
            return False

    for name, entry in entries.items():
        path = os.path.join(source_dir, name)
        if not os.path.exists(path):
            continue
        try:
            st = os.stat(path)
        except OSError:
            return False
        if entry["dev"] != st.st_dev or entry["inode"] != st.st_ino:
            return False
        if entry["offset"] > st.st_size:
            return False

    return True


def verify_command(state_dir, out_path):
    doc, checkpoint_ok = load_checkpoint(state_dir)

    total_events = 0
    duplicates = 0
    corrupted_lines = 0
    seen = set()

    sink_file = doc.get("sink_file") if checkpoint_ok and doc is not None else None

    if sink_file and os.path.exists(sink_file):
        with open(sink_file, "rb") as fh:
            for raw in fh:
                body = raw[:-1] if raw.endswith(b"\n") else raw
                try:
                    record = parse_sink_record_body(body)
                except ValueError:
                    corrupted_lines += 1
                    continue

                total_events += 1
                rid = record["id"]
                if rid in seen:
                    duplicates += 1
                else:
                    seen.add(rid)

    unique_ids = len(seen)
    state_consistent = _check_state_consistent(doc, checkpoint_ok)

    valid = (
        state_consistent
        and corrupted_lines == 0
        and duplicates == 0
        and total_events == unique_ids
    )

    report = {
        "valid": bool(valid),
        "total_events": int(total_events),
        "unique_ids": int(unique_ids),
        "duplicates": int(duplicates),
        "corrupted_lines": int(corrupted_lines),
        "state_consistent": bool(state_consistent),
    }

    out_abs = os.path.abspath(out_path)
    data = (json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    atomic_write_bytes(out_abs, data, prefix=".report.")

    return report
