import sys
import os
import json
import re
import hashlib
import tempfile
import fcntl
import time
import errno
from datetime import datetime, timezone, timedelta

UNTIL_PATTERN = r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:00:00Z'
WINDOW_PATTERN = r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}'


def _error(code, prefix, message):
    sys.stderr.write(f'{prefix}: {message}' + chr(10))
    return code


def parse_until(value):
    if not isinstance(value, str) or re.fullmatch(UNTIL_PATTERN, value) is None:
        raise ValueError('invalid UTC hour format')
    return datetime.strptime(value, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)


def parse_window_id(value):
    if not isinstance(value, str) or re.fullmatch(WINDOW_PATTERN, value) is None:
        raise ValueError('invalid window format')
    return datetime.strptime(value, '%Y-%m-%dT%H').replace(tzinfo=timezone.utc)


def canonical_bytes(obj):
    text = json.dumps(obj, sort_keys=True, separators=(',', ':')) + chr(10)
    return text.encode('utf-8')


def _fsync_dir(path):
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        try:
            os.fsync(fd)
        except OSError:
            pass
    finally:
        os.close(fd)


def atomic_write_bytes(path, data):
    parent = os.path.dirname(path) or '.'
    os.makedirs(parent, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix='.tmp-', dir=parent)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        _fsync_dir(parent)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def atomic_write_json(path, obj):
    atomic_write_bytes(path, canonical_bytes(obj))


def append_jsonl(path, objects):
    if not objects:
        return
    parent = os.path.dirname(path) or '.'
    os.makedirs(parent, exist_ok=True)
    with open(path, 'ab') as handle:
        for obj in objects:
            handle.write(canonical_bytes(obj))
        handle.flush()
        os.fsync(handle.fileno())
    _fsync_dir(parent)


def load_watermark(state_dir):
    path = os.path.join(state_dir, 'watermark.json')
    if not os.path.isfile(path):
        return None
    with open(path, 'r', encoding='utf-8') as handle:
        obj = json.load(handle)
    return obj.get('committed_until')


def load_late_summary(state_dir):
    path = os.path.join(state_dir, 'late', 'summary.json')
    if not os.path.isfile(path):
        return {'windows': {}}
    with open(path, 'r', encoding='utf-8') as handle:
        obj = json.load(handle)
    if not isinstance(obj, dict):
        obj = {'windows': {}}
    if not isinstance(obj.get('windows'), dict):
        obj['windows'] = {}
    return obj


def read_late_records(state_dir):
    path = os.path.join(state_dir, 'late', 'events.jsonl')
    records = []
    if not os.path.isfile(path):
        return records
    with open(path, 'r', encoding='utf-8') as handle:
        for line in handle:
            if not line.strip():
                continue
            records.append(json.loads(line))
    return records


def iter_input_jsonl(input_dir):
    if not os.path.isdir(input_dir):
        return []
    paths = []
    for root, dirs, files in os.walk(input_dir):
        dirs.sort()
        files.sort()
        for name in files:
            if name.endswith('.jsonl'):
                paths.append(os.path.join(root, name))
    paths.sort()
    return paths


def scan_first_events(input_dir, skip_ids):
    first = {}
    for path in iter_input_jsonl(input_dir):
        with open(path, 'r', encoding='utf-8') as handle:
            for line in handle:
                if not line.strip():
                    continue
                event = json.loads(line)
                event_id = event.get('event_id')
                if event_id in skip_ids:
                    continue
                if event_id in first:
                    continue
                first[event_id] = event
    return first


def event_window(event):
    dt = datetime.fromtimestamp(event['ts'], tz=timezone.utc)
    start = dt.replace(minute=0, second=0, microsecond=0)
    return start.strftime('%Y-%m-%dT%H'), start


def load_committed_windows(state_dir, watermark_dt):
    results = {}
    ids = set()
    if watermark_dt is None:
        return results, ids
    windows_dir = os.path.join(state_dir, 'windows')
    if not os.path.isdir(windows_dir):
        return results, ids
    for name in sorted(os.listdir(windows_dir)):
        if not name.endswith('.json'):
            continue
        path = os.path.join(windows_dir, name)
        if not os.path.isfile(path):
            continue
        with open(path, 'r', encoding='utf-8') as handle:
            obj = json.load(handle)
        window = obj.get('window', name[:-5])
        try:
            window_dt = parse_window_id(window)
        except Exception:
            continue
        if window_dt < watermark_dt:
            results[window] = obj
            for event_id in obj.get('event_ids', []):
                ids.add(event_id)
    return results, ids


def build_window_result(window, events):
    ordered = sorted(events, key=lambda item: (item['ts'], item['event_id']))
    digest = hashlib.sha256()
    total_amount = 0
    users = set()
    for event in ordered:
        line = json.dumps(event, sort_keys=True, separators=(',', ':')) + chr(10)
        digest.update(line.encode('utf-8'))
        users.add(event['user'])
        amount = int(event['amount'])
        if event['op'] == 'add':
            total_amount += amount
        elif event['op'] == 'refund':
            total_amount -= amount
    event_ids = sorted(event['event_id'] for event in events)
    return {
        'window': window,
        'count': len(events),
        'unique_users': len(users),
        'total_amount': total_amount,
        'events_sha256': digest.hexdigest(),
        'event_ids': event_ids
    }


def acquire_lock(state_dir):
    os.makedirs(state_dir, exist_ok=True)
    lock_path = os.path.join(state_dir, 'LOCK')
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            return None
        raise
    return fd


def sleep_lock_hold():
    raw = os.environ.get('ROLLUPD_LOCK_HOLD_MS')
    if raw is None or raw == '':
        return
    try:
        milliseconds = float(raw)
    except ValueError:
        return
    if milliseconds > 0:
        time.sleep(milliseconds / 1000.0)


def _window_is_committed(window_dt, watermark_value):
    if watermark_value is None:
        return False
    try:
        watermark_dt = parse_until(watermark_value)
    except Exception:
        return False
    return window_dt < watermark_dt


def _execute_tick(input_dir, state_dir, until_text, until_dt, watermark_text, watermark_dt):
    late_records = read_late_records(state_dir)
    late_ids = set()
    for record in late_records:
        if 'event_id' in record:
            late_ids.add(record['event_id'])

    _, committed_ids = load_committed_windows(state_dir, watermark_dt)
    skip_ids = set(committed_ids)
    skip_ids.update(late_ids)

    first_events = scan_first_events(input_dir, skip_ids)
    groups = {}
    late_pairs = []

    for event in first_events.values():
        window, window_start = event_window(event)
        if watermark_dt is not None and window_start < watermark_dt:
            late_pairs.append((window, event))
        elif window_start < until_dt and (watermark_dt is None or window_start >= watermark_dt):
            groups.setdefault(window, []).append(event)

    items = []
    for window in sorted(groups.keys()):
        items.append((window, build_window_result(window, groups[window])))

    submitted_windows = [window for window, _ in items]
    crash_point = os.environ.get('ROLLUPD_CRASH_POINT')

    for index, (window, result_obj) in enumerate(items):
        path = os.path.join(state_dir, 'windows', window + '.json')
        atomic_write_bytes(path, canonical_bytes(result_obj))
        if index == 0 and crash_point == 'after_window':
            os._exit(17)

    if late_pairs:
        late_pairs.sort(key=lambda pair: (pair[0], pair[1]['ts'], pair[1]['event_id']))
        late_lines = []
        for window, event in late_pairs:
            record = dict(event)
            record['window'] = window
            record['detected_until'] = until_text
            late_lines.append(record)
        append_jsonl(os.path.join(state_dir, 'late', 'events.jsonl'), late_lines)

        summary = load_late_summary(state_dir)
        summary_windows = summary.setdefault('windows', {})
        for window, _ in late_pairs:
            entry = summary_windows.get(window)
            if not isinstance(entry, dict):
                entry = {'late_events': 0}
            entry['late_events'] = int(entry.get('late_events', 0)) + 1
            summary_windows[window] = entry
        atomic_write_json(os.path.join(state_dir, 'late', 'summary.json'), summary)

    watermark_changed = watermark_text != until_text
    if watermark_changed:
        atomic_write_json(
            os.path.join(state_dir, 'watermark.json'),
            {'committed_until': until_text}
        )
        if crash_point == 'after_watermark':
            os._exit(17)

    if submitted_windows:
        append_jsonl(
            os.path.join(state_dir, 'runs.jsonl'),
            [{
                'action': 'commit',
                'committed_until': until_text,
                'windows': submitted_windows
            }]
        )

    output = {
        'windows': submitted_windows,
        'committed_until': until_text,
        'late': len(late_pairs)
    }
    sys.stdout.write(json.dumps(output, separators=(',', ':')) + chr(10))
    return 0


def cmd_tick(opts):
    input_dir = opts['input']
    state_dir = opts['state']
    until_text = opts['until']

    try:
        until_dt = parse_until(until_text)
    except Exception as exc:
        return _error(2, 'INVALID_ARGS', str(exc))

    try:
        watermark_pre = load_watermark(state_dir)
    except Exception as exc:
        return _error(2, 'INVALID_ARGS', 'cannot read state: ' + str(exc))

    if watermark_pre is not None:
        try:
            watermark_pre_dt = parse_until(watermark_pre)
        except Exception as exc:
            return _error(2, 'INVALID_ARGS', 'invalid stored watermark: ' + str(exc))
        if until_dt < watermark_pre_dt:
            return _error(2, 'INVALID_ARGS', 'until is earlier than committed watermark')

    if not os.path.isdir(input_dir):
        return _error(2, 'INVALID_ARGS', 'input directory does not exist')

    lock_fd = acquire_lock(state_dir)
    if lock_fd is None:
        return _error(3, 'LOCKED', 'another write operation is active')

    try:
        sleep_lock_hold()

        try:
            watermark_text = load_watermark(state_dir)
            watermark_dt = parse_until(watermark_text) if watermark_text is not None else None
        except Exception as exc:
            return _error(2, 'INVALID_ARGS', 'cannot read state: ' + str(exc))

        if watermark_dt is not None and until_dt < watermark_dt:
            return _error(2, 'INVALID_ARGS', 'until is earlier than committed watermark')

        return _execute_tick(
            input_dir,
            state_dir,
            until_text,
            until_dt,
            watermark_text,
            watermark_dt
        )
    finally:
        os.close(lock_fd)


def cmd_rebuild(opts):
    input_dir = opts['input']
    state_dir = opts['state']
    window = opts['window']
    force = bool(opts.get('force'))

    try:
        window_dt = parse_window_id(window)
    except Exception as exc:
        return _error(2, 'INVALID_ARGS', str(exc))

    if not force:
        return _error(2, 'IMMUTABLE_WINDOW', 'window is immutable; use --force')

    try:
        watermark_pre = load_watermark(state_dir)
    except Exception as exc:
        return _error(2, 'INVALID_ARGS', 'cannot read state: ' + str(exc))

    if not _window_is_committed(window_dt, watermark_pre):
        return _error(2, 'INVALID_ARGS', 'window is not committed')

    if not os.path.isdir(input_dir):
        return _error(2, 'INVALID_ARGS', 'input directory does not exist')

    lock_fd = acquire_lock(state_dir)
    if lock_fd is None:
        return _error(3, 'LOCKED', 'another write operation is active')

    try:
        sleep_lock_hold()

        try:
            watermark_text = load_watermark(state_dir)
        except Exception as exc:
            return _error(2, 'INVALID_ARGS', 'cannot read state: ' + str(exc))

        if not _window_is_committed(window_dt, watermark_text):
            return _error(2, 'INVALID_ARGS', 'window is not committed')

        first_events = scan_first_events(input_dir, set())
        global_input_ids = set(first_events.keys())
        target_events = []
        target_ids = set()

        for event in first_events.values():
            event_window_id, _ = event_window(event)
            if event_window_id == window:
                target_events.append(event)
                target_ids.add(event['event_id'])

        for record in read_late_records(state_dir):
            if record.get('window') != window:
                continue
            event_id = record.get('event_id')
            if event_id in global_input_ids or event_id in target_ids:
                continue
            base_event = dict(record)
            base_event.pop('window', None)
            base_event.pop('detected_until', None)
            target_events.append(base_event)
            target_ids.add(event_id)

        result_obj = build_window_result(window, target_events)
        result_path = os.path.join(state_dir, 'windows', window + '.json')
        atomic_write_bytes(result_path, canonical_bytes(result_obj))

        append_jsonl(
            os.path.join(state_dir, 'runs.jsonl'),
            [{'action': 'rebuild', 'window': window}]
        )

        output = {
            'window': window,
            'count': result_obj['count'],
            'events_sha256': result_obj['events_sha256']
        }
        sys.stdout.write(json.dumps(output, separators=(',', ':')) + chr(10))
        return 0
    finally:
        os.close(lock_fd)


def cmd_status(opts):
    state_dir = opts['state']
    try:
        watermark_text = load_watermark(state_dir)
    except Exception:
        watermark_text = None

    watermark_dt = None
    if watermark_text is not None:
        try:
            watermark_dt = parse_until(watermark_text)
        except Exception:
            watermark_dt = None

    try:
        committed, _ = load_committed_windows(state_dir, watermark_dt)
    except Exception:
        committed = {}

    try:
        summary = load_late_summary(state_dir)
    except Exception:
        summary = {'windows': {}}

    output = {
        'committed_until': watermark_text,
        'windows': sorted(committed.keys()),
        'late': summary.get('windows', {})
    }

    if opts.get('json'):
        sys.stdout.write(json.dumps(output, sort_keys=True, separators=(',', ':')) + chr(10))
    else:
        line = 'committed_until=' + str(watermark_text)
        line += ' windows=' + ','.join(output['windows'])
        sys.stdout.write(line + chr(10))
    return 0


def _parse_options(tokens, value_names, bool_names):
    opts = {}
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in bool_names:
            opts[token[2:]] = True
            index += 1
            continue
        if token in value_names:
            if index + 1 >= len(tokens):
                raise ValueError('missing value for ' + token)
            opts[token[2:]] = tokens[index + 1]
            index += 2
            continue
        if token.startswith('--') and '=' in token:
            name, value = token.split('=', 1)
            if name in value_names:
                opts[name[2:]] = value
                index += 1
                continue
        raise ValueError('unknown option ' + token)
    return opts


def _required_present(opts, names):
    for name in names:
        if name not in opts or opts[name] == '':
            return False
    return True


def main(argv=None):
    tokens = list(sys.argv[1:] if argv is None else argv)
    if not tokens:
        return _error(2, 'INVALID_ARGS', 'missing command')

    command = tokens[0]
    tail = tokens[1:]

    if command == 'tick':
        try:
            opts = _parse_options(
                tail,
                {'--input', '--state', '--until'},
                set()
            )
        except ValueError as exc:
            return _error(2, 'INVALID_ARGS', str(exc))
        if not _required_present(opts, ('input', 'state', 'until')):
            return _error(2, 'INVALID_ARGS', 'missing required arguments')
        return cmd_tick(opts)

    if command == 'status':
        try:
            opts = _parse_options(tail, {'--state'}, {'--json'})
        except ValueError as exc:
            return _error(2, 'INVALID_ARGS', str(exc))
        if not _required_present(opts, ('state',)):
            return _error(2, 'INVALID_ARGS', 'missing required arguments')
        return cmd_status(opts)

    if command == 'rebuild':
        try:
            opts = _parse_options(
                tail,
                {'--input', '--state', '--window'},
                {'--force'}
            )
        except ValueError as exc:
            return _error(2, 'INVALID_ARGS', str(exc))
        if not _required_present(opts, ('input', 'state', 'window')):
            return _error(2, 'INVALID_ARGS', 'missing required arguments')
        return cmd_rebuild(opts)

    return _error(2, 'INVALID_ARGS', 'unknown command ' + command)
