import argparse
import errno
import fcntl
import hashlib
import json
import os
import sys
import time
from pathlib import Path

DEFAULTS = {'threshold': 3, 'cooldown_seconds': 60, 'max_repair_attempts': 2}

def state_dir(root):
    return Path(root) / 'state'

def incidents_dir(root):
    return state_dir(root) / 'incidents'

def state_file(root):
    return state_dir(root) / 'state.json'

def pending_file(root):
    return state_dir(root) / 'pending.json'

def ensure_state_dirs(root):
    state_dir(root).mkdir(parents=True, exist_ok=True)
    incidents_dir(root).mkdir(parents=True, exist_ok=True)

def read_json_file(path, default=None):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError, UnicodeDecodeError):
        return default

def atomic_write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp.' + str(os.getpid()))
    payload = json.dumps(data, ensure_ascii=False, separators=(',', ':'))
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)

def append_json_line(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(obj, ensure_ascii=False, separators=(',', ':')) + chr(10)).encode('utf-8')
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        view = memoryview(line)
        while len(view) > 0:
            n = os.write(fd, view)
            if n <= 0:
                break
            view = view[n:]
        os.fsync(fd)
    finally:
        os.close(fd)

def read_json_lines(path):
    try:
        text = Path(path).read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        return []
    result = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        result.append(obj)
    return result

def load_config(root):
    cfg = dict(DEFAULTS)
    obj = read_json_file(Path(root) / 'config.json', None)
    if isinstance(obj, dict):
        v = obj.get('threshold')
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            cfg['threshold'] = v
        v = obj.get('cooldown_seconds')
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            cfg['cooldown_seconds'] = v
        v = obj.get('max_repair_attempts')
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            cfg['max_repair_attempts'] = v
    return cfg

def load_events(root):
    return read_json_lines(state_dir(root) / 'events.jsonl')

def load_actions(root, service):
    return read_json_lines(Path(root) / 'services' / service / 'actions.log')

def load_state(root):
    obj = read_json_file(state_file(root), None)
    if not isinstance(obj, dict):
        return {'services': {}}
    if not isinstance(obj.get('services'), dict):
        obj['services'] = {}
    return obj

def get_service_state(state, service):
    services = state.setdefault('services', {})
    st = services.get(service)
    if not isinstance(st, dict):
        st = {}
        services[service] = st
    defaults = {
        'status': 'unknown',
        'consecutive_failures': 0,
        'active_incident_id': None,
        'cooldown_until': None,
        'repair_attempts': 0,
        'acked': False,
        'error_code': '',
        'fingerprint': ''
    }
    for k, v in defaults.items():
        if k not in st:
            st[k] = v
    return st

def save_state(root, state):
    atomic_write_json(state_file(root), state)

def incident_path(root, incident_id):
    return incidents_dir(root) / (incident_id + '.json')

def load_incident(root, incident_id):
    if not isinstance(incident_id, str) or incident_id == '' or incident_id in ('.', '..') or os.sep in incident_id:
        return None
    return read_json_file(incident_path(root, incident_id), None)

def save_incident(root, incident_id, incident):
    atomic_write_json(incident_path(root, incident_id), incident)

def load_pending(root):
    return read_json_file(pending_file(root), None)

def write_pending(root, tx):
    atomic_write_json(pending_file(root), tx)

def clear_pending(root):
    try:
        os.unlink(pending_file(root))
    except FileNotFoundError:
        pass

def incident_number(incident_id):
    if isinstance(incident_id, str) and incident_id.startswith('inc-'):
        tail = incident_id[4:]
        if tail.isdigit():
            return int(tail)
    return 0

def generate_incident_id(root):
    maxn = 0
    idir = incidents_dir(root)
    if idir.exists():
        for p in idir.glob('*.json'):
            n = incident_number(p.stem)
            if n > maxn:
                maxn = n
    for e in load_events(root):
        if isinstance(e, dict):
            n = incident_number(e.get('incident_id'))
            if n > maxn:
                maxn = n
    pend = load_pending(root)
    if isinstance(pend, dict):
        n = incident_number(pend.get('incident_id'))
        if n > maxn:
            maxn = n
    return 'inc-' + str(maxn + 1).zfill(6)

def event_exists(root, event_type, incident_id, attempt=None):
    for e in load_events(root):
        if not isinstance(e, dict):
            continue
        if e.get('type') == event_type and e.get('incident_id') == incident_id:
            if attempt is None:
                return True
            detail = e.get('detail')
            if isinstance(detail, dict) and detail.get('attempt') == attempt:
                return True
    return False

def append_event(root, event_type, service, incident_id, at, detail):
    events = load_events(root)
    maxseq = 0
    for e in events:
        if isinstance(e, dict):
            seq = e.get('seq')
            if isinstance(seq, int) and seq > maxseq:
                maxseq = seq
    obj = {
        'seq': maxseq + 1,
        'type': event_type,
        'service': service,
        'incident_id': incident_id,
        'at': at,
        'detail': detail
    }
    append_json_line(state_dir(root) / 'events.jsonl', obj)
    return obj

def action_exists(root, service, incident_id, attempt):
    for a in load_actions(root, service):
        if not isinstance(a, dict):
            continue
        if a.get('incident_id') == incident_id and a.get('attempt') == attempt:
            return True
    return False

def append_action(root, service, incident_id, attempt, at):
    obj = {'incident_id': incident_id, 'attempt': attempt, 'at': at}
    append_json_line(Path(root) / 'services' / service / 'actions.log', obj)

def complete_transaction(root, cfg, tx, commit_now, allow_crash):
    write_pending(root, tx)
    kind = tx.get('kind')
    service = tx.get('service')
    incident_id = tx.get('incident_id')
    original_at = tx.get('at', commit_now)
    attempt = tx.get('attempt')
    if kind == 'repair':
        if not action_exists(root, service, incident_id, attempt):
            append_action(root, service, incident_id, attempt, original_at)
        if allow_crash and os.environ.get('PATROL_CRASH_POINT') == 'after_action':
            os._exit(17)
    event_type = tx.get('event_type')
    key_attempt = attempt if kind == 'repair' else None
    if not event_exists(root, event_type, incident_id, key_attempt):
        event_at = original_at if allow_crash else commit_now
        append_event(root, event_type, service, incident_id, event_at, tx.get('detail', {}))
    if allow_crash and os.environ.get('PATROL_CRASH_POINT') == 'after_event':
        os._exit(17)
    if kind == 'open':
        inc = tx.get('incident')
        if isinstance(inc, dict):
            save_incident(root, incident_id, inc)
    else:
        inc = load_incident(root, incident_id)
        if isinstance(inc, dict):
            upd = tx.get('incident_updates')
            if isinstance(upd, dict):
                inc.update(upd)
            if kind == 'repair':
                inc['repair_attempts'] = attempt
                inc['cooldown_until'] = commit_now + cfg['cooldown_seconds']
            save_incident(root, incident_id, inc)
    state = load_state(root)
    st = get_service_state(state, service)
    upd = tx.get('service_updates')
    if isinstance(upd, dict):
        st.update(upd)
    if kind == 'repair':
        st['repair_attempts'] = attempt
        st['cooldown_until'] = commit_now + cfg['cooldown_seconds']
    save_state(root, state)
    clear_pending(root)

def recover_pending(root, cfg, now):
    tx = load_pending(root)
    if not isinstance(tx, dict):
        return set()
    complete_transaction(root, cfg, tx, now, False)
    service = tx.get('service')
    if isinstance(service, str) and service:
        return {service}
    return set()

def discover_services(root):
    base = Path(root) / 'services'
    if not base.is_dir():
        return []
    result = []
    for p in base.iterdir():
        if p.is_dir():
            result.append(p.name)
    result.sort()
    return result

def read_health(root, service):
    p = Path(root) / 'services' / service / 'health.json'
    if not p.is_file():
        return 'error', 'HEALTH_INVALID'
    try:
        with open(p, 'r', encoding='utf-8') as f:
            obj = json.load(f)
    except (OSError, ValueError, UnicodeDecodeError):
        return 'error', 'HEALTH_INVALID'
    if not isinstance(obj, dict) or obj.get('status') not in ('ok', 'error'):
        return 'error', 'HEALTH_INVALID'
    status = obj.get('status')
    code = obj.get('error_code', '')
    if code is None:
        code = ''
    if not isinstance(code, str):
        code = str(code)
    return status, code

def fingerprint(service, error_code):
    raw = (service + ':' + error_code).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()[:16]

def fail_services():
    raw = os.environ.get('PATROL_FAIL_SERVICES', '')
    return set(x.strip() for x in raw.split(',') if x.strip())

def acquire_lock(root):
    ensure_state_dirs(root)
    lock_path = state_dir(root) / 'LOCK'
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            return None
        raise
    hold = os.environ.get('PATROL_LOCK_HOLD_MS')
    if hold:
        try:
            ms = int(hold)
            if ms > 0:
                time.sleep(ms / 1000.0)
        except ValueError:
            pass
    return fd

def release_lock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)

def cmd_tick(root, now):
    fd = acquire_lock(root)
    if fd is None:
        sys.stderr.write('LOCKED: another patrol process holds the lock' + chr(10))
        return 3
    try:
        cfg = load_config(root)
        recovered = recover_pending(root, cfg, now)
        state = load_state(root)
        crash_detect = os.environ.get('PATROL_CRASH_POINT') == 'after_detect'
        for service in discover_services(root):
            if service in recovered:
                continue
            h_status, code = read_health(root, service)
            if crash_detect:
                os._exit(17)
            st = get_service_state(state, service)
            if h_status == 'ok':
                active_id = st.get('active_incident_id')
                inc = load_incident(root, active_id) if active_id else None
                if isinstance(inc, dict) and inc.get('status') in ('open', 'escalated'):
                    iid = inc.get('id', active_id)
                    tx = {
                        'kind': 'close',
                        'service': service,
                        'incident_id': iid,
                        'at': now,
                        'event_type': 'incident_closed',
                        'detail': 'recovered',
                        'incident_updates': {
                            'status': 'closed',
                            'closed_at': now,
                            'closed_detail': 'recovered'
                        },
                        'service_updates': {
                            'status': 'ok',
                            'consecutive_failures': 0,
                            'active_incident_id': None,
                            'cooldown_until': None,
                            'repair_attempts': 0,
                            'acked': False,
                            'error_code': '',
                            'fingerprint': ''
                        }
                    }
                    complete_transaction(root, cfg, tx, now, True)
                    state = load_state(root)
                else:
                    st.update({
                        'status': 'ok',
                        'consecutive_failures': 0,
                        'active_incident_id': None,
                        'cooldown_until': None,
                        'repair_attempts': 0,
                        'acked': False,
                        'error_code': '',
                        'fingerprint': ''
                    })
                    save_state(root, state)
                continue
            fp = fingerprint(service, code)
            active_id = st.get('active_incident_id')
            inc = load_incident(root, active_id) if active_id else None
            if isinstance(inc, dict) and inc.get('status') not in ('open', 'escalated'):
                inc = None
            if isinstance(inc, dict):
                if inc.get('error_code') != code:
                    iid = inc.get('id', active_id)
                    tx = {
                        'kind': 'close',
                        'service': service,
                        'incident_id': iid,
                        'at': now,
                        'event_type': 'incident_closed',
                        'detail': 'superseded',
                        'incident_updates': {
                            'status': 'closed',
                            'closed_at': now,
                            'closed_detail': 'superseded'
                        },
                        'service_updates': {
                            'status': 'error',
                            'error_code': code,
                            'fingerprint': fp,
                            'consecutive_failures': 0,
                            'active_incident_id': None,
                            'cooldown_until': None,
                            'repair_attempts': 0,
                            'acked': False
                        }
                    }
                    complete_transaction(root, cfg, tx, now, True)
                    state = load_state(root)
                    st = get_service_state(state, service)
                    count = 1
                    inc = None
                else:
                    iid = inc.get('id', active_id)
                    count = int(st.get('consecutive_failures', 0)) + 1
                    acked = bool(inc.get('acked', False))
                    attempts = int(inc.get('repair_attempts', 0))
                    cu = inc.get('cooldown_until')
                    cu_num = 0 if cu is None else int(cu)
                    base = {
                        'status': 'error',
                        'error_code': code,
                        'fingerprint': fp,
                        'consecutive_failures': count,
                        'active_incident_id': iid,
                        'repair_attempts': attempts,
                        'cooldown_until': cu,
                        'acked': acked
                    }
                    if acked:
                        st.update(base)
                        save_state(root, state)
                        continue
                    if now >= cu_num and attempts < cfg['max_repair_attempts']:
                        attempt = attempts + 1
                        success = service not in fail_services()
                        svc_upd = dict(base)
                        svc_upd['repair_attempts'] = attempt
                        tx = {
                            'kind': 'repair',
                            'service': service,
                            'incident_id': iid,
                            'at': now,
                            'event_type': 'repair_attempt',
                            'detail': {'attempt': attempt, 'success': success},
                            'attempt': attempt,
                            'success': success,
                            'service_updates': svc_upd
                        }
                        complete_transaction(root, cfg, tx, now, True)
                        state = load_state(root)
                        continue
                    if attempts >= cfg['max_repair_attempts'] and now >= cu_num and inc.get('status') != 'escalated':
                        tx = {
                            'kind': 'escalate',
                            'service': service,
                            'incident_id': iid,
                            'at': now,
                            'event_type': 'incident_escalated',
                            'detail': {'repair_attempts': attempts},
                            'incident_updates': {
                                'status': 'escalated',
                                'escalated_at': now
                            },
                            'service_updates': base
                        }
                        complete_transaction(root, cfg, tx, now, True)
                        state = load_state(root)
                        continue
                    st.update(base)
                    save_state(root, state)
                    continue
            else:
                count = int(st.get('consecutive_failures', 0)) + 1
            if count >= cfg['threshold']:
                iid = generate_incident_id(root)
                inc_obj = {
                    'id': iid,
                    'service': service,
                    'status': 'open',
                    'fingerprint': fp,
                    'error_code': code,
                    'created_at': now,
                    'repair_attempts': 0,
                    'acked': False,
                    'cooldown_until': None
                }
                tx = {
                    'kind': 'open',
                    'service': service,
                    'incident_id': iid,
                    'at': now,
                    'event_type': 'incident_opened',
                    'detail': {'fingerprint': fp, 'error_code': code},
                    'incident': inc_obj,
                    'service_updates': {
                        'status': 'error',
                        'error_code': code,
                        'fingerprint': fp,
                        'consecutive_failures': count,
                        'active_incident_id': iid,
                        'cooldown_until': None,
                        'repair_attempts': 0,
                        'acked': False
                    }
                }
                complete_transaction(root, cfg, tx, now, True)
                state = load_state(root)
            else:
                st.update({
                    'status': 'error',
                    'error_code': code,
                    'fingerprint': fp,
                    'consecutive_failures': count,
                    'active_incident_id': None,
                    'cooldown_until': None,
                    'repair_attempts': 0,
                    'acked': False
                })
                save_state(root, state)
            continue
    finally:
        release_lock(fd)
    return 0

def cmd_ack(root, incident_id, now):
    fd = acquire_lock(root)
    if fd is None:
        sys.stderr.write('LOCKED: another patrol process holds the lock' + chr(10))
        return 3
    try:
        cfg = load_config(root)
        recover_pending(root, cfg, now)
        inc = load_incident(root, incident_id)
        if not isinstance(inc, dict) or inc.get('status') == 'closed':
            return 2
        if bool(inc.get('acked', False)):
            return 0
        service = inc.get('service')
        tx = {
            'kind': 'ack',
            'service': service,
            'incident_id': incident_id,
            'at': now,
            'event_type': 'incident_acked',
            'detail': {},
            'incident_updates': {'acked': True},
            'service_updates': {'acked': True}
        }
        complete_transaction(root, cfg, tx, now, True)
        return 0
    finally:
        release_lock(fd)

def cmd_status(root):
    state = load_state(root)
    services_state = state.get('services', {})
    services = []
    for name in discover_services(root):
        st = services_state.get(name)
        if not isinstance(st, dict):
            st = {}
        services.append({
            'service': name,
            'status': st.get('status', 'unknown'),
            'consecutive_failures': int(st.get('consecutive_failures', 0) or 0),
            'active_incident_id': st.get('active_incident_id'),
            'cooldown_until': st.get('cooldown_until'),
            'repair_attempts': int(st.get('repair_attempts', 0) or 0),
            'acked': bool(st.get('acked', False))
        })
    counts = {'open': 0, 'escalated': 0, 'closed': 0}
    idir = incidents_dir(root)
    if idir.exists():
        for p in idir.glob('*.json'):
            inc = read_json_file(p, None)
            if isinstance(inc, dict):
                s = inc.get('status')
                if s in counts:
                    counts[s] += 1
    out = {'services': services, 'incidents': counts}
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + chr(10))
    return 0

def cmd_events(root):
    events = load_events(root)
    sys.stdout.write(json.dumps(events, ensure_ascii=False) + chr(10))
    return 0

def main(argv=None):
    parser = argparse.ArgumentParser(prog='patrol')
    sub = parser.add_subparsers(dest='command', required=True)
    p_tick = sub.add_parser('tick')
    p_tick.add_argument('--root', required=True)
    p_tick.add_argument('--now', required=True, type=int)
    p_status = sub.add_parser('status')
    p_status.add_argument('--root', required=True)
    p_status.add_argument('--json', action='store_true', dest='json_output')
    p_events = sub.add_parser('events')
    p_events.add_argument('--root', required=True)
    p_events.add_argument('--json', action='store_true', dest='json_output')
    p_ack = sub.add_parser('ack')
    p_ack.add_argument('--root', required=True)
    p_ack.add_argument('--incident', required=True)
    p_ack.add_argument('--now', required=True, type=int)
    args = parser.parse_args(argv)
    if args.command == 'tick':
        return cmd_tick(Path(args.root), args.now)
    if args.command == 'status':
        return cmd_status(Path(args.root))
    if args.command == 'events':
        return cmd_events(Path(args.root))
    if args.command == 'ack':
        return cmd_ack(Path(args.root), args.incident, args.now)
    return 2

if __name__ == '__main__':
    sys.exit(main())
