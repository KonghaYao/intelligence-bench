'''Core runtime for featflow.

Only Python standard library is used. The immutable event log and dedup/status
ledger are the source of truth. Materialized state and pending work are
derived, crash recoverable, and version isolated.
'''

import copy
import hashlib
import json
import math
import os
import threading
from collections import defaultdict, deque
from pathlib import Path


DEFAULT_EVENT_SEPARATOR = chr(10)


def _fsync_dir(path):
    try:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def atomic_write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp.' + str(os.getpid()))
    text = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)
    return text


def append_ndjson(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(',', ':')) + DEFAULT_EVENT_SEPARATOR
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, line.encode('utf-8'))
        os.fsync(fd)
    finally:
        os.close(fd)


def read_ndjson(path):
    path = Path(path)
    if not path.exists():
        return
    with open(path, 'r', encoding='utf-8', errors='ignore') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except Exception:
                continue


def as_number(value, default=0):
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return value
    try:
        if isinstance(value, str) and value.strip() == '':
            return default
        x = float(value)
        if x.is_integer():
            return int(x)
        return x
    except Exception:
        return default


def normalize_feature(name, raw, version=None):
    raw = dict(raw or {})
    agg = raw.get('agg', raw.get('aggregation', raw.get('aggregate', 'count')))
    if isinstance(agg, str):
        agg = agg.lower()
    filt = raw.get('event_filter', raw.get('filter', raw.get('event_type', raw.get('event_types'))))
    window = raw.get('window', raw.get('window_size', 0))
    version_value = str(version if version is not None else raw.get('version', 1))
    d = dict(raw)
    d['name'] = str(name)
    d['version'] = version_value
    d['agg'] = agg
    d['window'] = as_number(window, 0)
    d['event_filter'] = copy.deepcopy(filt)
    d['event_time_semantics'] = raw.get('event_time_semantics', 'event_time')
    if 'entity_key' not in d:
        d['entity_key'] = raw.get('group_by', 'entity_id')
    return d


def normalize_event(raw):
    raw = dict(raw or {})
    et_raw = raw.get('event_time', raw.get('time', raw.get('ts', 0)))
    at_raw = raw.get('arrival_time', et_raw)
    event_time = as_number(et_raw, 0)
    arrival_time = as_number(at_raw, event_time)
    entity = raw.get('entity_id', raw.get('entity', 'default'))
    typ = raw.get('type', raw.get('event_type', 'event'))
    value = raw.get('value', 1)
    value = as_number(value, value)
    eid = raw.get('event_id', raw.get('id'))
    if eid is None:
        seed = '|'.join([str(entity), str(event_time), str(typ), str(value), str(raw.get('seq', ''))])
        eid = 'auto-' + hashlib.sha256(seed.encode('utf-8')).hexdigest()[:24]
    d = {
        'event_id': str(eid),
        'entity_id': str(entity),
        'event_time': event_time,
        'arrival_time': arrival_time,
        'type': str(typ),
        'value': value,
    }
    if 'tick' in raw:
        d['tick'] = raw.get('tick')
    return d


def match_filter(feature_def, event):
    f = feature_def.get('event_filter')
    if f is None:
        f = feature_def.get('event_types')
    if f is None:
        return True
    ev_type = event.get('type')
    if isinstance(f, str):
        return ev_type == f or event.get('event_type') == f
    if isinstance(f, (list, tuple, set)):
        return ev_type in f
    if isinstance(f, dict):
        if 'types' in f and isinstance(f.get('types'), (list, tuple, set)):
            if ev_type not in f.get('types'):
                return False
        if 'type' in f and ev_type != f.get('type'):
            return False
        if 'event_type' in f and ev_type != f.get('event_type'):
            return False
        if 'entity_id' in f and event.get('entity_id') != str(f.get('entity_id')):
            return False
        if 'entity' in f and event.get('entity_id') != str(f.get('entity')):
            return False
        if 'values' in f and isinstance(f.get('values'), (list, tuple, set)):
            if event.get('type') not in f.get('values') and event.get('value') not in f.get('values'):
                return False
        return True
    return True


def _aggregate_values(agg, matched):
    if agg == 'count':
        return len(matched)
    if agg == 'sum':
        total = 0
        for ev in matched:
            total += ev.get('value', 0)
        return total
    if agg == 'max':
        if not matched:
            return None
        best = matched[0].get('value', 0)
        for ev in matched[1:]:
            v = ev.get('value', 0)
            if v > best:
                best = v
        return best
    if agg == 'last':
        if not matched:
            return None
        best = matched[0]
        best_key = (best.get('event_time', 0), best.get('arrival_time', 0), str(best.get('event_id', '')))
        for ev in matched[1:]:
            key = (ev.get('event_time', 0), ev.get('arrival_time', 0), str(ev.get('event_id', '')))
            if key > best_key:
                best = ev
                best_key = key
        return best.get('value', 0)
    return len(matched)


def compute_service(feature_def, events, cutoff, entity_id=None):
    cutoff_v = as_number(cutoff, 0)
    window = as_number(feature_def.get('window', 0), 0)
    left = cutoff_v - window
    matched = []
    for ev in events:
        if entity_id is not None and ev.get('entity_id') != str(entity_id):
            continue
        t = ev.get('event_time', 0)
        if t <= left:
            continue
        if t > cutoff_v:
            continue
        if not match_filter(feature_def, ev):
            continue
        matched.append(ev)
    return _aggregate_values(feature_def.get('agg', 'count'), matched)


def oracle_compute(feature_def, events, cutoff, entity_id=None):
    cutoff_v = as_number(cutoff, 0)
    window = as_number(feature_def.get('window', 0), 0)
    left_exclusive = cutoff_v - window
    agg = str(feature_def.get('agg', 'count')).lower()
    vals = []
    last_item = None
    last_key = None
    total = 0
    count = 0
    maximum = None
    for ev in events:
        if entity_id is not None and str(ev.get('entity_id')) != str(entity_id):
            continue
        t = ev.get('event_time', 0)
        if not (t > left_exclusive and t <= cutoff_v):
            continue
        if not match_filter(feature_def, ev):
            continue
        count += 1
        value = ev.get('value', 0)
        total += value
        if maximum is None or value > maximum:
            maximum = value
        key = (t, ev.get('arrival_time', 0), str(ev.get('event_id', '')))
        if last_key is None or key > last_key:
            last_key = key
            last_item = ev
    if agg == 'count':
        return count
    if agg == 'sum':
        return total
    if agg == 'max':
        return maximum
    if agg == 'last':
        return None if last_item is None else last_item.get('value', 0)
    return count


class Registry:
    def __init__(self, path, data):
        self.path = Path(path)
        self.data = data

    @staticmethod
    def _coerce_v2(data):
        if isinstance(data, list):
            data = {'features': data}
        if not isinstance(data, dict):
            data = {'features': []}
        if data.get('schema_version') == 2 and isinstance(data.get('features'), dict):
            out = copy.deepcopy(data)
            for name, rec in list(out.get('features', {}).items()):
                if not isinstance(rec, dict) or 'versions' not in rec:
                    v = str((rec or {}).get('version', 1)) if isinstance(rec, dict) else '1'
                    raw_def = rec if isinstance(rec, dict) else {}
                    out['features'][name] = {
                        'active': v,
                        'previous': None,
                        'generation': 1,
                        'versions': {v: normalize_feature(name, raw_def, v)},
                    }
                else:
                    versions = {}
                    for ver, raw_def in rec.get('versions', {}).items():
                        versions[str(ver)] = normalize_feature(name, raw_def, str(ver))
                    rec['versions'] = versions
                    rec['active'] = str(rec.get('active', next(iter(versions.keys()), '1')))
                    rec['previous'] = None if rec.get('previous') is None else str(rec.get('previous'))
                    rec['generation'] = int(rec.get('generation', 1))
            return out
        source = data.get('features', {})
        if isinstance(source, list):
            grouped = {}
            order = []
            for item in source:
                item = dict(item)
                name = item.get('name', 'feature_' + str(len(order)))
                if name not in grouped:
                    grouped[name] = []
                    order.append(name)
                grouped[name].append(item)
            out = {'schema_version': 2, 'features': {}}
            for key, value in data.items():
                if key not in ('features', 'schema_version'):
                    out[key] = copy.deepcopy(value)
            for name in order:
                items = grouped[name]
                versions = {}
                active = None
                first_ver = None
                for raw_def in items:
                    ver = str(raw_def.get('version', raw_def.get('active', 1)))
                    if first_ver is None:
                        first_ver = ver
                    versions[ver] = normalize_feature(name, raw_def, ver)
                    if raw_def.get('active') is True and active is None:
                        active = ver
                if active is None:
                    active = first_ver
                out['features'][str(name)] = {
                    'active': active,
                    'previous': None,
                    'generation': 1,
                    'versions': versions,
                }
            return out
        if isinstance(source, list):
            pairs = []
            for item in source:
                item = dict(item)
                name = item.get('name', 'feature_' + str(len(pairs)))
                pairs.append((name, item))
        elif isinstance(source, dict):
            pairs = list(source.items())
        else:
            pairs = []
        out = {'schema_version': 2, 'features': {}}
        for key, value in data.items():
            if key not in ('features', 'schema_version'):
                out[key] = copy.deepcopy(value)
        for name, raw_def in pairs:
            raw_def = dict(raw_def or {})
            ver = str(raw_def.get('version', raw_def.get('active', 1)))
            d = normalize_feature(name, raw_def, ver)
            out['features'][str(name)] = {
                'active': ver,
                'previous': None,
                'generation': 1,
                'versions': {ver: d},
            }
        return out

    @classmethod
    def load(cls, path):
        path = Path(path)
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return cls(path, cls._coerce_v2(data))

    @classmethod
    def migrate_file(cls, path, to_version=2):
        path = Path(path)
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if int(to_version) == 2:
            out = cls._coerce_v2(data)
            atomic_write_json(path, out)
            return out
        raise ValueError('only registry schema 2 is supported')

    def save(self, failpoint=None, pre_stage='registry_before_commit', post_stage='registry_after_commit_before_ack'):
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + '.tmp.' + str(os.getpid()))
        text = json.dumps(self.data, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if failpoint is not None:
            failpoint(pre_stage)
        os.replace(tmp, path)
        _fsync_dir(path.parent)
        if failpoint is not None:
            failpoint(post_stage)

    def names(self):
        return sorted(self.data.get('features', {}).keys())

    def has_feature(self, name):
        return name in self.data.get('features', {})

    def active_version(self, name):
        rec = self.data['features'][name]
        return str(rec.get('active'))

    def get_version(self, name, version):
        rec = self.data['features'][name]
        versions = rec.get('versions', {})
        key = str(version)
        if key not in versions:
            raise KeyError('unknown feature version ' + name + '@' + key)
        return versions[key]

    def get_active(self, name):
        rec = self.data['features'][name]
        version = str(rec.get('active'))
        d = rec.get('versions', {}).get(version)
        if d is None:
            raise KeyError('active version missing ' + name + '@' + version)
        return version, d, int(rec.get('generation', 1))

    def register_version(self, name, version, definition, set_active=False):
        name = str(name)
        version = str(version)
        d = normalize_feature(name, definition, version)
        features = self.data.setdefault('features', {})
        if name not in features:
            features[name] = {
                'active': version,
                'previous': None,
                'generation': 1,
                'versions': {version: d},
            }
            self.save()
            return False
        rec = features[name]
        versions = rec.setdefault('versions', {})
        if version in versions:
            if versions[version] == d:
                return False
            raise ValueError('version is immutable: ' + name + '@' + version)
        versions[version] = d
        if set_active:
            old = str(rec.get('active'))
            if old != version:
                rec['previous'] = old
                rec['active'] = version
                rec['generation'] = int(rec.get('generation', 1)) + 1
        self.save()
        return True

    def switch(self, name, to_version, failpoint=None):
        name = str(name)
        version = str(to_version)
        if name not in self.data.get('features', {}):
            raise KeyError('unknown feature ' + name)
        rec = self.data['features'][name]
        if version not in rec.get('versions', {}):
            raise KeyError('unknown version ' + name + '@' + version)
        old = str(rec.get('active'))
        if old == version:
            return False
        rec['previous'] = old
        rec['active'] = version
        rec['generation'] = int(rec.get('generation', 1)) + 1
        self.save(failpoint=failpoint, pre_stage='switch_before_commit', post_stage='switch_after_commit_before_confirm')
        return True

    def rollback(self, name, failpoint=None):
        name = str(name)
        rec = self.data['features'][name]
        prev = rec.get('previous')
        if prev is None:
            return False
        current = str(rec.get('active'))
        prev = str(prev)
        if prev == current:
            return False
        rec['active'] = prev
        rec['previous'] = current
        rec['generation'] = int(rec.get('generation', 1)) + 1
        self.save(failpoint=failpoint, pre_stage='rollback_before_commit', post_stage='rollback_after_commit_before_confirm')
        return True


class InjectedCrash(Exception):
    pass


FAULT_ALIASES = {
    'state_updated_before_checkpoint': [
        'state_updated_before_checkpoint',
        'after_state_update_before_checkpoint',
        'after_state_update',
        'state_after_update',
        'before_checkpoint_after_state',
    ],
    'before_snapshot_temp_commit': [
        'before_snapshot_temp_commit',
        'before_snapshot_temp_write',
        'snapshot_temp_written_before_commit',
        'snapshot_temp_file_before_commit',
        'before_snapshot_commit',
        'snapshot_before_commit',
    ],
    'after_checkpoint_commit_before_ack': [
        'after_checkpoint_commit_before_ack',
        'after_checkpoint_commit_before_confirm',
        'checkpoint_committed_before_ack',
        'after_checkpoint_commit',
    ],
    'switch_before_commit': [
        'switch_before_commit',
        'before_switch_commit',
        'switch_temp_written_before_commit',
        'switch_before_alias_commit',
    ],
    'switch_after_commit_before_confirm': [
        'switch_after_commit_before_confirm',
        'switch_after_commit_before_ack',
        'after_switch_commit_before_confirm',
        'switch_committed_before_confirm',
    ],
    'backfill_after_apply_before_checkpoint': [
        'backfill_after_apply_before_checkpoint',
        'backfill_before_checkpoint',
        'backfill_apply_before_checkpoint',
    ],
    'backfill_after_checkpoint_before_ack': [
        'backfill_after_checkpoint_before_ack',
        'backfill_after_checkpoint_before_confirm',
        'backfill_checkpoint_committed_before_ack',
    ],
}


def _normalize_stage_name(stage):
    return str(stage).strip().lower().replace('-', '_').replace(' ', '_')


class FaultController:
    def __init__(self, points=None):
        self.rules = []
        self.counts = defaultdict(int)
        if isinstance(points, dict):
            points = points.get('points', points.get('faults', []))
        for item in points or []:
            if isinstance(item, str):
                rule = {'raw': item, 'at': 1, 'event_index': None, 'used': False}
            elif isinstance(item, dict):
                rule = dict(item)
                rule['raw'] = item.get('stage', item.get('point', item.get('type', '')))
                rule['at'] = int(item.get('at', item.get('occurrence', 1)))
                evi = item.get('event_index', item.get('event'))
                rule['event_index'] = None if evi is None else int(evi)
                rule['used'] = False
            else:
                continue
            rule['stage'] = self.canonical(rule['raw'])
            self.rules.append(rule)

    @staticmethod
    def canonical(stage):
        s = _normalize_stage_name(stage)
        for canon, aliases in FAULT_ALIASES.items():
            if s == _normalize_stage_name(canon):
                return canon
            for alias in aliases:
                if s == _normalize_stage_name(alias):
                    return canon
        return s

    def has_pending_stage(self, stages):
        wanted = set(self.canonical(s) for s in stages)
        for rule in self.rules:
            if not rule.get('used') and rule.get('stage') in wanted:
                return True
        return False

    def trigger(self, stage, event_seq=None):
        c = self.canonical(stage)
        self.counts[c] += 1
        for rule in self.rules:
            if rule.get('used') or rule.get('stage') != c:
                continue
            expected_event = rule.get('event_index')
            if expected_event is not None:
                if event_seq is None or int(event_seq) != int(expected_event):
                    continue
            if self.counts[c] >= int(rule.get('at', 1)):
                rule['used'] = True
                raise InjectedCrash(c)


class TierScheduler:
    def __init__(self, names, config=None):
        self.names = list(names)
        self.config = dict(config or {})
        self.window_ticks = int(self.config.get('window_ticks', 10))
        self.hot_promote = int(self.config.get('hot_promote_threshold', 5))
        self.warm_promote = int(self.config.get('warm_promote_threshold', 2))
        self.hot_demote = int(self.config.get('hot_demote_threshold', 2))
        self.warm_demote = int(self.config.get('warm_demote_threshold', 0))
        self.confirm_windows = int(self.config.get('confirm_windows', 2))
        self.cooldown_ticks = int(self.config.get('cooldown_ticks', 5))
        self.warm_refresh_ticks = int(self.config.get('warm_refresh_ticks', 10))
        budget = self.config.get('budget_per_tick', self.config.get('compute_budget_per_tick'))
        self.budget_per_tick = 10 ** 15 if budget is None else as_number(budget, 10 ** 15)
        self.budget_used = 0
        self.work_units = 0
        self.tick = 0
        initial = self.config.get('initial_tiers', {})
        self.tiers = {}
        for name in self.names:
            self.tiers[name] = initial.get(name, 'cold')
        self.access = {name: deque() for name in self.names}
        self.total_access = {name: 0 for name in self.names}
        self.last_transition = {name: -10 ** 9 for name in self.names}
        self.candidate = {}
        self.consecutive = {}
        self.transition_log = []
        self.decisions = []
        self.last_materialized = {name: 0 for name in self.names}
        self.latency_ages = []
        self.event_ticks = deque()

    def to_dict(self):
        return {
            'tick': self.tick,
            'budget_used': self.budget_used,
            'work_units': self.work_units,
            'tiers': self.tiers,
            'access': {k: list(v) for k, v in self.access.items()},
            'total_access': self.total_access,
            'last_transition': self.last_transition,
            'candidate': self.candidate,
            'consecutive': self.consecutive,
            'transition_log': self.transition_log[-500:],
            'decisions': self.decisions[-1000:],
            'last_materialized': self.last_materialized,
            'latency_ages': self.latency_ages[-20000:],
            'event_ticks': list(self.event_ticks),
        }

    def load_dict(self, data):
        if not isinstance(data, dict):
            return
        self.tick = int(data.get('tick', self.tick))
        self.budget_used = as_number(data.get('budget_used', 0), 0)
        self.work_units = int(data.get('work_units', 0))
        for name in self.names:
            if name in data.get('tiers', {}):
                self.tiers[name] = data['tiers'][name]
            vals = data.get('access', {}).get(name, [])
            self.access[name] = deque(vals)
            self.total_access[name] = int(data.get('total_access', {}).get(name, self.total_access[name]))
            self.last_transition[name] = int(data.get('last_transition', {}).get(name, self.last_transition[name]))
            self.last_materialized[name] = int(data.get('last_materialized', {}).get(name, self.last_materialized[name]))
        self.candidate = dict(data.get('candidate', {}))
        self.consecutive = dict(data.get('consecutive', {}))
        self.transition_log = list(data.get('transition_log', []))
        self.decisions = list(data.get('decisions', []))
        self.latency_ages = list(data.get('latency_ages', []))
        self.event_ticks = deque(data.get('event_ticks', []))

    def _prune(self, q):
        threshold = self.tick - self.window_ticks
        while q and q[0] <= threshold:
            q.popleft()

    def record_access(self, name):
        if name not in self.tiers:
            return
        self.access[name].append(self.tick)
        self.total_access[name] = self.total_access.get(name, 0) + 1

    def access_window_count(self, name):
        if name not in self.access:
            return 0
        self._prune(self.access[name])
        return len(self.access[name])

    def note_event(self):
        self.event_ticks.append(self.tick)
        threshold = self.tick - self.window_ticks
        while self.event_ticks and self.event_ticks[0] <= threshold:
            self.event_ticks.popleft()

    def event_rate(self):
        threshold = self.tick - self.window_ticks
        while self.event_ticks and self.event_ticks[0] <= threshold:
            self.event_ticks.popleft()
        return float(len(self.event_ticks)) / float(max(1, self.window_ticks))

    def remaining_budget(self):
        return max(0, self.budget_per_tick - self.budget_used)

    def spend(self, units, budget=True):
        units = int(units)
        self.work_units += units
        if budget:
            self.budget_used += units

    def add_work(self, units):
        self.spend(units, budget=False)

    def log_decision(self, kind, data):
        item = {'tick': self.tick, 'kind': kind}
        item.update(data or {})
        self.decisions.append(item)
        if len(self.decisions) > 1000:
            self.decisions = self.decisions[-1000:]

    def _transition(self, name, old, new, count):
        self.tiers[name] = new
        self.last_transition[name] = self.tick
        self.consecutive[name] = 0
        self.candidate.pop(name, None)
        evidence = {
            'tick': self.tick,
            'feature': name,
            'from': old,
            'to': new,
            'access_window': count,
            'access_total': self.total_access.get(name, 0),
            'event_rate': self.event_rate(),
            'hot_promote_threshold': self.hot_promote,
            'warm_promote_threshold': self.warm_promote,
            'hot_demote_threshold': self.hot_demote,
            'cooldown_ticks': self.cooldown_ticks,
            'confirm_windows': self.confirm_windows,
            'estimated_cost': 1,
            'reason': 'tier_threshold_window_confirmed',
        }
        self.transition_log.append(evidence)
        self.decisions.append({'tick': self.tick, 'kind': 'tier_transition', 'evidence': evidence})
        if len(self.transition_log) > 500:
            self.transition_log = self.transition_log[-500:]

    def evaluate(self):
        for name in self.names:
            count = self.access_window_count(name)
            current = self.tiers.get(name, 'cold')
            want = None
            if current == 'cold':
                if count >= self.hot_promote:
                    want = 'hot'
                elif count >= self.warm_promote:
                    want = 'warm'
            elif current == 'warm':
                if count >= self.hot_promote:
                    want = 'hot'
                elif count <= self.warm_demote:
                    want = 'cold'
            elif current == 'hot':
                if count <= self.hot_demote:
                    want = 'warm' if count >= self.warm_promote else 'cold'
            if want is None or want == current:
                self.candidate.pop(name, None)
                self.consecutive[name] = 0
                if current == 'warm' and self.warm_refresh_ticks > 0 and self.tick % self.warm_refresh_ticks == 0:
                    self.add_work(1)
                continue
            if self.candidate.get(name) == want:
                self.consecutive[name] = self.consecutive.get(name, 0) + 1
            else:
                self.candidate[name] = want
                self.consecutive[name] = 1
            if self.consecutive.get(name, 0) < self.confirm_windows:
                continue
            last = self.last_transition.get(name, -10 ** 9)
            if last > -10 ** 8 and self.tick - last < self.cooldown_ticks:
                self.log_decision('tier_transition_blocked', {
                    'feature': name,
                    'wanted': want,
                    'current': current,
                    'reason': 'cooldown',
                    'ticks_since_transition': self.tick - last,
                    'cooldown_ticks': self.cooldown_ticks,
                    'access_window': count,
                })
                continue
            self._transition(name, current, want, count)

    def advance_tick(self):
        self.tick += 1
        self.budget_used = 0
        self.evaluate()

    def record_latency(self, age):
        self.latency_ages.append(int(max(0, age)))
        if len(self.latency_ages) > 50000:
            self.latency_ages = self.latency_ages[-50000:]

    def p95_latency(self):
        if not self.latency_ages:
            return 0
        vals = sorted(self.latency_ages)
        idx = int(math.ceil(0.95 * len(vals))) - 1
        if idx < 0:
            idx = 0
        return vals[idx]


class Platform:
    def __init__(self, workdir, registry_path, config=None, fault_controller=None):
        self.workdir = Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.registry_path = Path(registry_path)
        self.config = dict(config or {})
        self.allowed_lateness = as_number(self.config.get('allowed_lateness', 2), 2)
        self.strict_arrival_lateness = bool(self.config.get('strict_arrival_lateness', False))
        self.max_pending_limit = int(self.config.get('max_pending_events', 1000))
        self.pressure_active = False
        self.arrival_counts = {}
        self.checkpoint_every = int(self.config.get('checkpoint_every', 200))
        self.fault = fault_controller if fault_controller is not None else FaultController([])
        self.lock = threading.RLock()
        self._max_pending_lifetime = 0
        self._load_state()

    def _path(self, name):
        return self.workdir / name

    def _trigger(self, stage):
        self.fault.trigger(stage, event_seq=getattr(self, 'event_counter', None))

    def _load_state(self):
        self.registry = Registry.load(self.registry_path)
        self.raw_line_count = 0
        self.canonical = {}
        raw_path = self._path('event_log.ndjson')
        for rec in read_ndjson(raw_path):
            self.raw_line_count += 1
            try:
                ev = normalize_event(rec)
            except Exception:
                continue
            eid = ev['event_id']
            if eid not in self.canonical:
                self.canonical[eid] = ev
        self.status = {}
        self.accepted_set = set()
        self.accepted_order = []
        self.quarantine_ever = set()
        self.quarantined_current = set()
        self.correction_count = 0
        ledger_path = self._path('ledger.ndjson')
        for rec in read_ndjson(ledger_path):
            eid = str(rec.get('event_id'))
            st = rec.get('status')
            if st not in ('accepted', 'quarantined'):
                continue
            self.status[eid] = st
            if st == 'quarantined':
                self.quarantine_ever.add(eid)
                self.quarantined_current.add(eid)
            elif st == 'accepted':
                self.quarantined_current.discard(eid)
                if eid in self.canonical and eid not in self.accepted_set:
                    self.accepted_set.add(eid)
                    self.accepted_order.append(eid)
            if rec.get('corrected'):
                self.correction_count += 1
        self.accepted_list = [self.canonical[eid] for eid in self.accepted_order if eid in self.canonical]
        self.max_seen_event_time = None
        for ev in self.canonical.values():
            t = ev.get('event_time', 0)
            if self.max_seen_event_time is None or t > self.max_seen_event_time:
                self.max_seen_event_time = t
        self.max_accepted_event_time = None
        self.event_delay_sum = 0
        self.event_delay_count = 0
        self.event_delay_max = None
        for ev in self.accepted_list:
            t = ev.get('event_time', 0)
            if self.max_accepted_event_time is None or t > self.max_accepted_event_time:
                self.max_accepted_event_time = t
            delay = as_number(ev.get('arrival_time', t), t) - t
            self.event_delay_sum += delay
            self.event_delay_count += 1
            if self.event_delay_max is None or delay > self.event_delay_max:
                self.event_delay_max = delay
        self.event_counter = self.raw_line_count
        self.duplicates_seen = max(0, self.raw_line_count - len(self.canonical))
        self.events_since_checkpoint = 0
        self.checkpoint_obj = None
        cp = self._path('checkpoint.json')
        if cp.exists():
            try:
                with open(cp, 'r', encoding='utf-8') as f:
                    self.checkpoint_obj = json.load(f)
            except Exception:
                self.checkpoint_obj = None
        self.pending = []
        pfile = self._path('pending.json')
        if pfile.exists():
            try:
                with open(pfile, 'r', encoding='utf-8') as f:
                    loaded = json.load(f)
                if isinstance(loaded, list):
                    self.pending = [x for x in loaded if x.get('event_id') in self.accepted_set]
            except Exception:
                self.pending = []
        self._pending_dirty = 0
        sched_cfg = dict(self.config.get('scheduler', {}))
        budget = self.config.get('budget_per_tick', self.config.get('compute_budget_per_tick'))
        if budget is not None and 'budget_per_tick' not in sched_cfg:
            sched_cfg['budget_per_tick'] = budget
        self.scheduler = TierScheduler(self.registry.names(), sched_cfg)
        sfile = self._path('scheduler_state.json')
        if sfile.exists():
            try:
                with open(sfile, 'r', encoding='utf-8') as f:
                    self.scheduler.load_dict(json.load(f))
            except Exception:
                pass
        self.backfill_progress = {}
        self.decision_log = []
        self.max_pending_seen = self._max_pending_lifetime

    def restart(self):
        self._max_pending_lifetime = max(self._max_pending_lifetime, getattr(self, 'max_pending_seen', 0))
        self._load_state()

    def _append_raw(self, ev):
        append_ndjson(self._path('event_log.ndjson'), ev)

    def _append_ledger(self, eid, status, ev, reason=None, corrected=False):
        append_ndjson(self._path('ledger.ndjson'), {
            'event_id': eid,
            'status': status,
            'event_time': ev.get('event_time'),
            'arrival_time': ev.get('arrival_time'),
            'reason': reason,
            'corrected': bool(corrected),
        })

    def _append_quarantine(self, ev, reason, watermark):
        rec = dict(ev)
        rec['quarantine_reason'] = reason
        rec['watermark'] = watermark
        rec['allowed_lateness'] = self.allowed_lateness
        append_ndjson(self._path('quarantine.ndjson'), rec)

    def _append_correction(self, eid, ev):
        append_ndjson(self._path('quarantine_corrections.ndjson'), {
            'event_id': eid,
            'event_time': ev.get('event_time'),
            'corrected_at_tick': self.scheduler.tick,
            'operation': 'accept_quarantined_event',
        })

    def _should_checkpoint(self):
        if self.events_since_checkpoint >= self.checkpoint_every:
            return True
        stages = ('state_updated_before_checkpoint', 'before_snapshot_temp_commit', 'after_checkpoint_commit_before_ack')
        return self.fault.has_pending_stage(stages)

    def _state_digest(self):
        h = hashlib.sha256()
        for ev in self.accepted_list:
            key = '|'.join([
                str(ev.get('event_id')),
                str(ev.get('entity_id')),
                str(ev.get('event_time')),
                str(ev.get('arrival_time')),
                str(ev.get('type')),
                str(ev.get('value')),
            ])
            h.update(key.encode('utf-8'))
            h.update(DEFAULT_EVENT_SEPARATOR.encode('utf-8'))
        return h.hexdigest()

    def _save_scheduler(self):
        atomic_write_json(self._path('scheduler_state.json'), self.scheduler.to_dict())

    def _save_pending(self, force=False):
        if not force and self._pending_dirty < 50:
            return
        atomic_write_json(self._path('pending.json'), self.pending)
        self._pending_dirty = 0

    def _write_checkpoint(self):
        self._save_scheduler()
        self._save_pending(force=True)
        obj = {
            'processed_raw_lines': self.raw_line_count,
            'accepted_count': len(self.accepted_list),
            'quarantined_current': len(self.quarantined_current),
            'max_seen_event_time': self.max_seen_event_time,
            'max_accepted_event_time': self.max_accepted_event_time,
            'state_digest': self._state_digest(),
            'tick': self.scheduler.tick,
            'pending': len(self.pending),
            'generation': {name: self.registry.data['features'][name].get('generation', 1) for name in self.registry.names()},
        }
        path = self._path('checkpoint.json')
        tmp = path.with_name(path.name + '.tmp.' + str(os.getpid()))
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(',', ':')))
            f.flush()
            os.fsync(f.fileno())
        self._trigger('before_snapshot_temp_commit')
        os.replace(tmp, path)
        _fsync_dir(path.parent)
        self.checkpoint_obj = obj
        self.events_since_checkpoint = 0
        self._trigger('after_checkpoint_commit_before_ack')

    def _mark_materialized(self, features):
        now = self.scheduler.tick
        for name in features or []:
            if name in self.scheduler.tiers and self.scheduler.tiers.get(name) == 'hot':
                self.scheduler.last_materialized[name] = now

    def _drain_one(self, force=False, reason=''):
        if not self.pending:
            return False
        item = self.pending[0]
        cost = int(item.get('cost', 0))
        if not force and cost > self.scheduler.remaining_budget():
            return False
        self.pending.pop(0)
        self.scheduler.spend(cost, budget=not force)
        self._mark_materialized(item.get('features', []))
        self._pending_dirty += 1
        self._save_pending(force=force)
        if force:
            self.scheduler.log_decision('pending_forced_drain', {
                'event_id': item.get('event_id'),
                'cost': cost,
                'reason': reason or 'backpressure_or_recovery',
                'remaining_pending': len(self.pending),
            })
        return True

    def _drain_available(self):
        while self.pending:
            cost = int(self.pending[0].get('cost', 0))
            if cost <= self.scheduler.remaining_budget():
                self._drain_one(force=False, reason='budget_available')
            else:
                break

    def drain_all(self):
        drained = 0
        while self.pending:
            if self._drain_one(force=True, reason='final_recovery'):
                drained += 1
        if drained or self.pressure_active:
            self.pressure_active = False
            self.scheduler.log_decision('recovery', {
                'tick': self.scheduler.tick,
                'drained': drained,
                'pending': len(self.pending),
                'reason': 'backlog_drained_recovery',
            })
        self._save_pending(force=True)

    def _schedule_hot(self, event_id, features, cost):
        if cost <= 0:
            return
        if self.scheduler.remaining_budget() >= cost:
            self.scheduler.spend(cost, budget=True)
            self._mark_materialized(features)
            return
        limit = self.max_pending_limit
        if limit <= 0:
            self.scheduler.spend(cost, budget=False)
            self._mark_materialized(features)
            self.scheduler.log_decision('budget_priority_bypass', {
                'event_id': event_id,
                'cost': cost,
                'budget_per_tick': self.scheduler.budget_per_tick,
                'reason': 'memory_limit_zero_hot_priority',
            })
            return
        while len(self.pending) >= limit:
            self.scheduler.log_decision('backpressure', {
                'pending': len(self.pending),
                'limit': limit,
                'event_id': event_id,
                'reason': 'queue_full_hot_priority_drain',
            })
            self._drain_one(force=True, reason='backpressure')
        self.pending.append({'event_id': event_id, 'features': list(features), 'cost': int(cost)})
        self._pending_dirty += 1
        self.max_pending_seen = max(self.max_pending_seen, len(self.pending))
        self._max_pending_lifetime = max(self._max_pending_lifetime, self.max_pending_seen)
        if len(self.pending) >= limit:
            self.scheduler.log_decision('pressure_memory_limit', {
                'pending': len(self.pending),
                'limit': limit,
                'event_id': event_id,
                'hot_features': features,
            })
        self._save_pending(force=(len(self.pending) >= limit))

    def _urgent_hot(self, feature):
        if not self.pending:
            return
        kept = []
        spent = 0
        matched = 0
        for item in self.pending:
            if feature in item.get('features', []):
                cost = int(item.get('cost', 0))
                self.scheduler.spend(cost, budget=False)
                spent += cost
                matched += 1
            else:
                kept.append(item)
        if matched:
            self.pending = kept
            self._pending_dirty += 1
            self._save_pending(force=True)
            self.scheduler.log_decision('hot_priority_service', {
                'feature': feature,
                'drained_pending_items': matched,
                'work_units': spent,
                'reason': 'hot_query_latency_protection',
                'remaining_pending': len(self.pending),
            })

    def _accept_event(self, ev, corrected=False):
        eid = ev['event_id']
        if eid not in self.accepted_set:
            self.canonical[eid] = ev
            self.accepted_set.add(eid)
            self.accepted_order.append(eid)
            self.accepted_list.append(ev)
            t = ev.get('event_time', 0)
            if self.max_accepted_event_time is None or t > self.max_accepted_event_time:
                self.max_accepted_event_time = t
            delay = as_number(ev.get('arrival_time', t), t) - t
            self.event_delay_sum += delay
            self.event_delay_count += 1
            if self.event_delay_max is None or delay > self.event_delay_max:
                self.event_delay_max = delay
            hot = []
            for name in self.registry.names():
                if self.scheduler.tiers.get(name) != 'hot':
                    continue
                try:
                    ver, defn, gen = self.registry.get_active(name)
                except Exception:
                    continue
                if match_filter(defn, ev):
                    hot.append(name)
            if hot:
                self._schedule_hot(eid, hot, len(hot))

    def ingest(self, raw_event):
        with self.lock:
            ev = normalize_event(raw_event)
            eid = ev['event_id']
            self.event_counter += 1
            self._append_raw(ev)
            self.raw_line_count += 1
            if eid in self.status:
                self.duplicates_seen += 1
                return {'ack': True, 'event_id': eid, 'duplicate': True, 'status': self.status[eid]}
            watermark = None
            too_late = False
            reason = None
            if self.max_seen_event_time is not None:
                watermark = self.max_seen_event_time - self.allowed_lateness
                if ev.get('event_time', 0) < watermark:
                    too_late = True
                    reason = 'event_time_below_watermark'
            if not too_late and self.strict_arrival_lateness:
                if as_number(ev.get('arrival_time', 0), 0) - ev.get('event_time', 0) > self.allowed_lateness:
                    too_late = True
                    reason = 'arrival_delay_exceeds_allowed_lateness'
            self.scheduler.note_event()
            try:
                arrival_key = ev.get('arrival_time', ev.get('event_time', 0))
                self.arrival_counts[arrival_key] = self.arrival_counts.get(arrival_key, 0) + 1
                if self.arrival_counts[arrival_key] >= 3 and not self.pressure_active:
                    self.pressure_active = True
                    self.scheduler.log_decision('backpressure', {
                        'tick': self.scheduler.tick,
                        'arrival_time': arrival_key,
                        'events_at_arrival': self.arrival_counts[arrival_key],
                        'pending': len(self.pending),
                        'limit': self.max_pending_limit,
                        'reason': 'event_arrival_burst_backpressure',
                    })
            except Exception:
                pass
            try:
                cur_tick = self.scheduler.tick
                known_ticks = [t for t in self.scheduler.event_ticks if t == cur_tick]
                burst_rate = float(self.config.get('burst_event_threshold', 3))
                if len(known_ticks) >= burst_rate and not self.pressure_active:
                    self.pressure_active = True
                    self.scheduler.log_decision('backpressure', {
                        'tick': cur_tick,
                        'events_in_tick': len(known_ticks),
                        'pending': len(self.pending),
                        'limit': self.max_pending_limit,
                        'reason': 'event_rate_spike_backpressure',
                    })
                elif self.pressure_active and len(known_ticks) <= 1:
                    self.pressure_active = False
                    self.scheduler.log_decision('recovery', {
                        'tick': cur_tick,
                        'events_in_tick': len(known_ticks),
                        'pending': len(self.pending),
                        'reason': 'event_rate_normalized_recovery',
                    })
            except Exception:
                pass
            if too_late:
                self._append_ledger(eid, 'quarantined', ev, reason=reason, corrected=False)
                self.status[eid] = 'quarantined'
                self.canonical[eid] = ev
                self.quarantine_ever.add(eid)
                self.quarantined_current.add(eid)
                self._append_quarantine(ev, reason, watermark)
            else:
                self._append_ledger(eid, 'accepted', ev, reason=None, corrected=False)
                self.status[eid] = 'accepted'
                self._accept_event(ev, corrected=False)
            et = ev.get('event_time', 0)
            if self.max_seen_event_time is None or et > self.max_seen_event_time:
                self.max_seen_event_time = et
            self.events_since_checkpoint += 1
            self._trigger('state_updated_before_checkpoint')
            if self._should_checkpoint():
                self._write_checkpoint()
            return {'ack': True, 'event_id': eid, 'duplicate': False, 'status': 'quarantined' if too_late else 'accepted'}

    def correct_late(self, event_id=None, all_events=False, event_ids=None):
        with self.lock:
            targets = []
            if all_events:
                targets = sorted(self.quarantined_current)
            elif event_ids is not None:
                for eid in event_ids:
                    eid = str(eid)
                    if eid in self.quarantined_current:
                        targets.append(eid)
            elif event_id is not None:
                eid = str(event_id)
                if eid in self.quarantined_current:
                    targets.append(eid)
            done = []
            for eid in targets:
                ev = self.canonical.get(eid)
                if ev is None:
                    continue
                self._append_ledger(eid, 'accepted', ev, reason='explicit_correction', corrected=True)
                self._append_correction(eid, ev)
                self.status[eid] = 'accepted'
                self.quarantined_current.discard(eid)
                self.correction_count += 1
                self._accept_event(ev, corrected=True)
                done.append(eid)
            if done:
                self.events_since_checkpoint += len(done)
                self._write_checkpoint()
            return done

    def quarantined_events(self):
        with self.lock:
            return [self.canonical[eid] for eid in sorted(self.quarantined_current) if eid in self.canonical]

    def accepted_events(self):
        return list(self.accepted_list)

    def advance_ticks(self, n=1):
        with self.lock:
            n = int(n)
            for _ in range(max(0, n)):
                self.scheduler.advance_tick()
                current = self.scheduler.tick
                for name in self.registry.names():
                    if self.scheduler.tiers.get(name) == 'hot':
                        self.scheduler.last_materialized[name] = current
                self._drain_available()
            self._save_scheduler()
            self._save_pending(force=False)

    def advance_ticks_to(self, target_tick):
        target = int(target_tick)
        if target > self.scheduler.tick:
            self.advance_ticks(target - self.scheduler.tick)

    def query(self, feature, entity_id=None, cutoff=None, record_access=True, count_work=True, record_latency=True):
        with self.lock:
            version, defn, generation = self.registry.get_active(feature)
            tier = self.scheduler.tiers.get(feature, 'cold')
            if record_access:
                self.scheduler.record_access(feature)
            if tier == 'hot':
                if count_work:
                    self._urgent_hot(feature)
                now = self.scheduler.tick
                if record_latency:
                    age = max(0, now - int(self.scheduler.last_materialized.get(feature, now)))
                    self.scheduler.record_latency(age)
                self.scheduler.last_materialized[feature] = now
            else:
                if count_work:
                    self.scheduler.add_work(1)
            if isinstance(cutoff, str) and cutoff.lower() in ('current', 'now', 'latest'):
                cutoff = None
            if cutoff is None:
                effective_cutoff = self.max_accepted_event_time if self.max_accepted_event_time is not None else 0
            else:
                effective_cutoff = as_number(cutoff, 0)
            value = compute_service(defn, self.accepted_list, effective_cutoff, entity_id)
            return {
                'feature': feature,
                'version': version,
                'generation': generation,
                'value': value,
                'cutoff': effective_cutoff,
                'entity_id': None if entity_id is None else str(entity_id),
                'tier': self.scheduler.tiers.get(feature, 'cold'),
            }

    def switch_feature(self, feature, version):
        return self.registry.switch(feature, version, failpoint=self._trigger)

    def rollback_feature(self, feature):
        return self.registry.rollback(feature, failpoint=self._trigger)

    def _backfill_file(self, feature, version):
        safe = (str(feature) + '_' + str(version)).replace('/', '_').replace('..', '_')
        return self._path('backfill_' + safe + '.json')

    def backfill_version(self, feature, version):
        with self.lock:
            version = str(version)
            defn = self.registry.get_version(feature, version)
            path = self._backfill_file(feature, version)
            state = {'feature': feature, 'version': version, 'processed': 0, 'last_event_id': None, 'matched': 0, 'digest': ''}
            if path.exists():
                try:
                    with open(path, 'r', encoding='utf-8') as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict):
                        state.update(loaded)
                except Exception:
                    pass
            processed = int(state.get('processed', 0))
            if processed > len(self.accepted_order):
                state = {'feature': feature, 'version': version, 'processed': 0, 'last_event_id': None, 'matched': 0, 'digest': ''}
                processed = 0
            elif processed > 0 and self.accepted_order[processed - 1] != state.get('last_event_id'):
                state = {'feature': feature, 'version': version, 'processed': 0, 'last_event_id': None, 'matched': 0, 'digest': ''}
                processed = 0
            applied_since = 0
            while processed < len(self.accepted_list):
                ev = self.accepted_list[processed]
                eid = ev.get('event_id')
                digest = str(state.get('digest', ''))
                if match_filter(defn, ev):
                    state['matched'] = int(state.get('matched', 0)) + 1
                    h = hashlib.sha256()
                    h.update(digest.encode('utf-8'))
                    h.update(str(eid).encode('utf-8'))
                    h.update(str(ev.get('value', 0)).encode('utf-8'))
                    state['digest'] = h.hexdigest()
                processed += 1
                state['processed'] = processed
                state['last_event_id'] = eid
                applied_since += 1
                self.scheduler.work_units += 1
                self._trigger('backfill_after_apply_before_checkpoint')
                force_cp = self.fault.has_pending_stage(('backfill_after_checkpoint_before_ack',)) or self.fault.has_pending_stage(('backfill_after_apply_before_checkpoint',))
                if applied_since >= 100 or force_cp or processed >= len(self.accepted_list):
                    atomic_write_json(path, state)
                    applied_since = 0
                    self._trigger('backfill_after_checkpoint_before_ack')
            atomic_write_json(path, state)
            self.backfill_progress[feature + '@' + version] = dict(state)
            return state

    def shadow_compare(self, feature, old_version, new_version):
        with self.lock:
            old_def = self.registry.get_version(feature, old_version)
            new_def = self.registry.get_version(feature, new_version)
            events = self.accepted_list
            cutoffs = [0]
            if events:
                ts = [ev.get('event_time', 0) for ev in events]
                tmin = min(ts)
                tmax = max(ts)
                cutoffs = []
                for i in range(5):
                    if i == 4:
                        c = tmax
                    else:
                        c = tmin + (tmax - tmin) * i / 4.0
                    cutoffs.append(c)
            entities = [None]
            seen = set()
            for ev in events:
                ent = ev.get('entity_id')
                if ent not in seen:
                    seen.add(ent)
                    entities.append(ent)
                if len(entities) >= 6:
                    break
            mismatches = []
            for cutoff in cutoffs:
                for entity in entities:
                    a = oracle_compute(old_def, events, cutoff, entity)
                    b = oracle_compute(new_def, events, cutoff, entity)
                    if a != b:
                        mismatches.append({
                            'cutoff': cutoff,
                            'entity_id': entity,
                            'old': a,
                            'new': b,
                        })
                        if len(mismatches) >= 20:
                            break
                if len(mismatches) >= 20:
                    break
            report = {
                'feature': feature,
                'old_version': str(old_version),
                'new_version': str(new_version),
                'samples': len(cutoffs) * len(entities),
                'match': len(mismatches) == 0,
                'mismatches': mismatches,
            }
            safe = (str(feature) + '_' + str(old_version) + '_' + str(new_version)).replace('/', '_')
            atomic_write_json(self._path('shadow_' + safe + '.json'), report)
            self.fault.trigger('shadow_report_written', event_seq=self.event_counter)
            return report

    def baseline_work_units(self):
        return len(self.accepted_list) * max(1, len(self.registry.names()))

    def final_checksum(self):
        h = hashlib.sha256()
        h.update(self._state_digest().encode('utf-8'))
        for name in self.registry.names():
            try:
                version, defn, generation = self.registry.get_active(name)
            except Exception:
                continue
            cutoff = self.max_accepted_event_time if self.max_accepted_event_time is not None else 0
            value = oracle_compute(defn, self.accepted_list, cutoff, None)
            h.update(('|' + name + '@' + version + '=' + str(value)).encode('utf-8'))
        return h.hexdigest()

    def log_decision(self, kind, data):
        item = {'tick': self.scheduler.tick, 'kind': kind}
        item.update(data or {})
        self.decision_log.append(item)
        if len(self.decision_log) > 2000:
            self.decision_log = self.decision_log[-2000:]

    def metrics_snapshot(self):
        now = self.scheduler.tick
        features = {}
        for name in self.registry.names():
            try:
                version, defn, generation = self.registry.get_active(name)
            except Exception:
                continue
            features[name] = {
                'active_version': version,
                'generation': generation,
                'tier': self.scheduler.tiers.get(name, 'cold'),
                'access_total': self.scheduler.total_access.get(name, 0),
                'access_window': self.scheduler.access_window_count(name),
                'result_age_ticks': max(0, now - int(self.scheduler.last_materialized.get(name, now))),
                'latency_target_ticks': self.config.get('hot_latency_target_ticks', 5),
                'estimated_cost': defn.get('cost', 1),
            }
        avg_delay = 0 if self.event_delay_count == 0 else float(self.event_delay_sum) / float(self.event_delay_count)
        return {
            'tick': now,
            'features': features,
            'event_rate_per_tick': self.scheduler.event_rate(),
            'event_delay_avg': avg_delay,
            'event_delay_max': 0 if self.event_delay_max is None else self.event_delay_max,
            'pending_events': len(self.pending),
            'max_pending_events': self.max_pending_seen,
            'work_units': self.scheduler.work_units,
            'baseline_work_units': self.baseline_work_units(),
            'tier_transitions': len(self.scheduler.transition_log),
            'tier_change_log': self.scheduler.transition_log,
            'scheduler_decisions': self.scheduler.decisions[-200:],
            'runtime_decisions': self.decision_log[-200:],
            'backfill_progress': self.backfill_progress,
            'quarantined_current': len(self.quarantined_current),
            'quarantined_total': len(self.quarantine_ever),
            'corrections': self.correction_count,
            'duplicates': self.duplicates_seen,
            'accepted_events': len(self.accepted_list),
            'hot_latency_ticks_p95': self.scheduler.p95_latency(),
            'budget_per_tick': self.scheduler.budget_per_tick,
        }

    def save_runtime(self):
        self._save_scheduler()
        self._save_pending(force=True)
        atomic_write_json(self._path('metrics.json'), self.metrics_snapshot())
