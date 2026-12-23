'''Scenario replay driver for featflow.

Replay drives the real registry, ingestion, ledger, checkpoints, feature service,
backfill and scheduler code. Fault points simulate abrupt process loss and force
a durable reload before retrying or continuing.
'''

import copy
import json
import random
import shutil
from bisect import bisect_right
from pathlib import Path

from .core import (
    Platform,
    Registry,
    FaultController,
    InjectedCrash,
    atomic_write_json,
    normalize_event,
    oracle_compute,
    as_number,
)


def default_features(count=12):
    aggs = ['count', 'sum', 'max', 'last']
    windows = [10, 20, 50, 100]
    out = []
    for i in range(count):
        out.append({
            'name': 'f' + str(i),
            'version': 1,
            'agg': aggs[i % len(aggs)],
            'window': windows[i % len(windows)],
            'event_filter': None,
            'event_time_semantics': 'event_time',
        })
    return out


def _clear_workdir(workdir):
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    names = [
        'event_log.ndjson', 'ledger.ndjson', 'quarantine.ndjson',
        'quarantine_corrections.ndjson', 'checkpoint.json', 'pending.json',
        'scheduler_state.json', 'metrics.json', 'summary.json',
        'query_results.json', 'final_checksum.txt',
    ]
    for name in names:
        p = workdir / name
        if p.exists():
            p.unlink()
    for pattern in ('backfill_*.json', 'shadow_*.json', 'checkpoint.json.tmp.*', 'registry.json.tmp.*'):
        for p in workdir.glob(pattern):
            try:
                p.unlink()
            except Exception:
                pass


def _write_registry_seed(scenario, scenario_path, registry_path):
    registry_path = Path(registry_path)
    inline = scenario.get('registry')
    source = scenario.get('registry_path')
    if inline is not None:
        if isinstance(inline, dict) and 'features' in inline:
            atomic_write_json(registry_path, inline)
        else:
            atomic_write_json(registry_path, {'schema_version': 1, 'features': inline})
    elif source:
        src = Path(source)
        if not src.is_absolute():
            src = Path(scenario_path).parent / src
        shutil.copyfile(src, registry_path)
    else:
        feats = scenario.get('features')
        if feats is None:
            feats = default_features()
        atomic_write_json(registry_path, {'schema_version': 1, 'features': feats})
    Registry.migrate_file(registry_path, 2)


def _generate_events(scenario, allowed_lateness):
    direct = scenario.get('events')
    if direct is None:
        direct = scenario.get('event_stream')
    if direct is not None:
        events = [normalize_event(e) for e in direct]
    else:
        gen = scenario.get('generation') or scenario.get('event_generator') or {}
        count = scenario.get('event_count', scenario.get('num_events', gen.get('count', 0)))
        if gen.get('base_count') is not None:
            mult = scenario.get('rate_multiplier', gen.get('rate_multiplier', 1))
            count = int(gen.get('base_count')) * int(mult)
        count = int(count)
        seed = int(gen.get('seed', scenario.get('seed', 0)))
        rng = random.Random(seed)
        entities_raw = gen.get('entities', scenario.get('entities', 8))
        if isinstance(entities_raw, int):
            entities = ['e' + str(i) for i in range(max(1, entities_raw))]
        else:
            entities = list(entities_raw) or ['e0']
        types = gen.get('event_types', scenario.get('event_types', ['click', 'purchase', 'view']))
        if not isinstance(types, list) or not types:
            types = ['event']
        start = as_number(gen.get('start_time', 0), 0)
        step = as_number(gen.get('event_time_step', gen.get('step', 1)), 1)
        disorder = as_number(gen.get('out_of_order_max', gen.get('max_arrival_delay', min(max(allowed_lateness * 0.5, 0), 5))), 0)
        events = []
        for i in range(count):
            et = start + i * step
            delay = rng.uniform(0, disorder) if disorder > 0 else 0
            ev = {
                'event_id': str(gen.get('id_prefix', 'evt-')) + str(i),
                'entity_id': entities[rng.randrange(len(entities))],
                'event_time': et,
                'arrival_time': et + delay,
                'type': types[rng.randrange(len(types))],
                'value': rng.randrange(1, 101),
            }
            events.append(normalize_event(ev))
            dup_every = int(gen.get('duplicate_every', 0) or 0)
            if dup_every > 0 and i % dup_every == 0:
                dup = dict(ev)
                dup['arrival_time'] = ev['arrival_time'] + 0.001
                dup['value'] = ev['value'] + 1000
                events.append(normalize_event(dup))
        dup_ids = gen.get('duplicate_ids', [])
        existing = {e['event_id']: e for e in events}
        for eid in dup_ids:
            if str(eid) in existing:
                dup = dict(existing[str(eid)])
                dup['arrival_time'] = dup['arrival_time'] + 0.002
                events.append(normalize_event(dup))
    preserve = bool(scenario.get('preserve_order', False))
    if not preserve:
        indexed = list(enumerate(events))
        indexed.sort(key=lambda pair: (pair[1].get('arrival_time', 0), pair[0]))
        events = [pair[1] for pair in indexed]
    return events


def _workload_queries(scenario, feature_names):
    w = scenario.get('workload')
    if w is None:
        w = scenario.get('access_pattern')
    if not w:
        return []
    queries = []
    seq = 0
    global_tick = 0
    if isinstance(w, dict) and 'phases' in w:
        phases = list(w.get('phases', []))
    elif isinstance(w, list):
        phases = w
    elif isinstance(w, dict) and any(k in w for k in ('hot_features', 'cold_features', 'ticks')):
        phases = [w]
    elif isinstance(w, dict):
        total_ticks = int(scenario.get('ticks', w.get('ticks', 50)))
        for name, frequency in w.items():
            if name == 'ticks':
                continue
            try:
                freq = float(frequency)
            except Exception:
                continue
            number = int(round(freq * total_ticks))
            for j in range(max(0, number)):
                tick = int(j * total_ticks / max(1, number))
                queries.append({'tick': tick, 'feature': name, 'seq': seq, 'record_access': True})
                seq += 1
        return queries
    else:
        phases = []
    cold_period_default = int((w.get('cold_period', 10) if isinstance(w, dict) else 10) or 10)
    for phase in phases:
        ticks = int(phase.get('ticks', 50))
        hot = list(phase.get('hot_features', []))
        cold = list(phase.get('cold_features', []))
        if not cold:
            cold = [n for n in feature_names if n not in hot]
        hot_rate = int(phase.get('hot_access_per_tick', 1))
        cold_period = int(phase.get('cold_period', cold_period_default))
        for local in range(ticks):
            tick = global_tick + local
            for name in hot:
                for _ in range(max(1, hot_rate)):
                    queries.append({'tick': tick, 'feature': name, 'seq': seq, 'record_access': True})
                    seq += 1
            if cold and cold_period > 0 and local % cold_period == 0:
                name = cold[(local // cold_period) % len(cold)]
                queries.append({'tick': tick, 'feature': name, 'seq': seq, 'record_access': True})
                seq += 1
        global_tick += ticks
    return queries


def _expand_queries(raw_queries):
    out = []
    seq = 0
    for q in raw_queries or []:
        q = dict(q or {})
        repeat = int(q.get('repeat', 0) or 0)
        times = int(q.get('times', 0) or 0)
        number = repeat or times
        if number > 0:
            step = as_number(q.get('tick_step', 1), 1)
            base_tick = q.get('tick')
            for i in range(number):
                item = dict(q)
                item.pop('repeat', None)
                item.pop('times', None)
                if base_tick is not None:
                    item['tick'] = as_number(base_tick, 0) + i * step
                item['seq'] = seq
                seq += 1
                out.append(item)
        else:
            q['seq'] = seq
            seq += 1
            out.append(q)
    return out


def _version_plans(scenario):
    registrations = []
    switches = []
    rollbacks = []
    for key in ('new_versions', 'register_versions', 'version_plan'):
        val = scenario.get(key)
        if val:
            if isinstance(val, dict):
                registrations.append(dict(val))
            else:
                for item in val:
                    registrations.append(dict(item))
    if scenario.get('new_version'):
        val = scenario['new_version']
        if isinstance(val, list):
            registrations.extend([dict(x) for x in val])
        else:
            registrations.append(dict(val))
    val = scenario.get('version_switch')
    if val:
        if isinstance(val, list):
            for item in val:
                switches.append(dict(item))
        else:
            switches.append(dict(val))
    val = scenario.get('rollback')
    if val:
        if isinstance(val, list):
            for item in val:
                if isinstance(item, dict) and item.get('enabled') is False:
                    continue
                rollbacks.append(dict(item) if isinstance(item, dict) else {'feature': item})
        else:
            if not (isinstance(val, dict) and val.get('enabled') is False):
                rollbacks.append(dict(val) if isinstance(val, dict) else {'feature': val})
    return registrations, switches, rollbacks


class ReplayRunner:
    def __init__(self, scenario_path, workdir):
        self.scenario_path = Path(scenario_path)
        self.workdir = Path(workdir)
        with open(self.scenario_path, 'r', encoding='utf-8') as f:
            self.scenario = json.load(f)
        self.crashes_injected = 0
        self.parity_mismatches = 0
        self.parity_details = []
        self.query_results = []
        self.version_touched = False
        self.switch_attempted = False
        self.rollback_attempted = False
        self.last_switch = None
        self.shadow_ok = {}
        self.shadow_reports = {}
        self.registered_versions = []
        self.state_text = 'stable'
        self.platform = None
        self.events = []
        self.queries = []
        self.has_q_ticks = False
        self.total_ticks = 0
        self.spread_queries = True
        self.events_per_tick = 1
        self.version_definitions = {}
        fv = self.scenario.get('feature_versions')
        if isinstance(fv, dict):
            for name, defs in fv.items():
                if isinstance(defs, list):
                    for d in defs:
                        if isinstance(d, dict):
                            ver = str(d.get('version', 1))
                            self.version_definitions[(str(name), ver)] = copy.deepcopy(d)
                elif isinstance(defs, dict):
                    for ver, d in defs.items():
                        if isinstance(d, dict):
                            self.version_definitions[(str(name), str(ver))] = copy.deepcopy(d)
        feats = self.scenario.get('features')
        if isinstance(feats, list):
            for d in feats:
                if isinstance(d, dict) and d.get('name') is not None:
                    ver = str(d.get('version', 1))
                    self.version_definitions.setdefault((str(d.get('name')), ver), copy.deepcopy(d))

    def prepare(self):
        self.workdir.mkdir(parents=True, exist_ok=True)
        if not self.scenario.get('resume', False):
            _clear_workdir(self.workdir)
        registry_path = self.workdir / 'registry.json'
        _write_registry_seed(self.scenario, self.scenario_path, registry_path)
        allowed = as_number(self.scenario.get('allowed_lateness', self.scenario.get('lateness', 2)), 2)
        gov = self.scenario.get('resource_governor') or self.scenario.get('governance') or {}
        max_pending = self.scenario.get('max_pending_events', gov.get('max_pending_events', self.scenario.get('memory_limit_events', 1000)))
        budget = self.scenario.get('compute_budget_per_tick', self.scenario.get('budget_per_tick'))
        if budget is None:
            budget = gov.get('compute_budget_per_tick', gov.get('budget_per_tick'))
        scheduler_cfg = {}
        for source in (self.scenario.get('scheduler'), self.scenario.get('tier_policy'), gov.get('scheduler')):
            if isinstance(source, dict):
                scheduler_cfg.update(source)
        for key in ('hot_promote_threshold', 'warm_promote_threshold', 'hot_demote_threshold', 'cooldown_ticks', 'confirm_windows', 'window_ticks', 'initial_tiers'):
            if key in self.scenario:
                scheduler_cfg[key] = self.scenario[key]
        if budget is not None:
            scheduler_cfg['budget_per_tick'] = budget
        points = self.scenario.get('fault_points', self.scenario.get('faults', self.scenario.get('failpoints', [])))
        if isinstance(self.scenario.get('fault_injection'), dict):
            points = self.scenario['fault_injection'].get('points', points)
        self.fault = FaultController(points)
        config = {
            'allowed_lateness': allowed,
            'strict_arrival_lateness': self.scenario.get('strict_arrival_lateness', False),
            'max_pending_events': int(max_pending) if max_pending is not None else 1000,
            'checkpoint_every': int(self.scenario.get('checkpoint_every', 200)),
            'scheduler': scheduler_cfg,
            'budget_per_tick': budget,
            'hot_latency_target_ticks': self.scenario.get('hot_latency_target_ticks', 5),
        }
        self.platform = Platform(self.workdir, registry_path, config=config, fault_controller=self.fault)
        self.events = _generate_events(self.scenario, allowed)
        raw_queries = self.scenario.get('queries', self.scenario.get('query_script'))
        if raw_queries is None:
            raw_queries = _workload_queries(self.scenario, self.platform.registry.names())
        self.queries = _expand_queries(raw_queries)
        self.has_q_ticks = any(
            q.get('tick') is not None or q.get('at_tick') is not None or q.get('query_time') is not None
            for q in self.queries
        )
        if self.has_q_ticks:
            ticks = []
            for q in self.queries:
                t = q.get('tick', q.get('at_tick', q.get('query_time')))
                if t is not None:
                    ticks.append(int(as_number(t, 0)))
            self.total_ticks = max(ticks) + 1 if ticks else int(self.scenario.get('ticks', 1))
        else:
            self.total_ticks = int(self.scenario.get('ticks', 0))
        if self.total_ticks > 0:
            self.events_per_tick = max(1, len(self.events) // self.total_ticks)
        else:
            self.events_per_tick = max(1, len(self.events) // 100)
        self.spread_queries = bool(self.scenario.get('spread_queries', True))

    def _ingest_with_recovery(self, ev):
        attempts = 0
        while True:
            attempts += 1
            try:
                return self.platform.ingest(ev)
            except InjectedCrash:
                self.crashes_injected += 1
                self.platform.restart()
                if attempts > 30:
                    raise

    def _backfill_with_recovery(self, feature, version):
        attempts = 0
        while True:
            attempts += 1
            try:
                return self.platform.backfill_version(feature, version)
            except InjectedCrash:
                self.crashes_injected += 1
                self.platform.restart()
                if attempts > 30:
                    raise

    def _record_parity(self, feature, res, entity_id, context):
        try:
            defn = self.platform.registry.get_version(feature, res.get('version'))
        except Exception:
            return
        expected = oracle_compute(defn, self.platform.accepted_events(), res.get('cutoff'), entity_id)
        if expected != res.get('value'):
            self.parity_mismatches += 1
            if len(self.parity_details) < 100:
                self.parity_details.append({
                    'context': context,
                    'feature': feature,
                    'version': res.get('version'),
                    'entity_id': entity_id,
                    'cutoff': res.get('cutoff'),
                    'expected': expected,
                    'actual': res.get('value'),
                })

    def execute_query(self, q):
        if not isinstance(q, dict):
            return None
        tick = q.get('tick', q.get('at_tick', q.get('query_time')))
        if tick is not None:
            self.platform.advance_ticks_to(int(as_number(tick, 0)))
        feature = q.get('feature', q.get('name'))
        if feature is None or not self.platform.registry.has_feature(feature):
            return None
        entity = q.get('entity_id', q.get('entity'))
        cutoff = q.get('cutoff')
        record_access = bool(q.get('record_access', True))
        verify = bool(q.get('verify', True))
        res = self.platform.query(
            feature,
            entity_id=entity,
            cutoff=cutoff,
            record_access=record_access,
            count_work=record_access,
            record_latency=record_access,
        )
        if verify:
            self._record_parity(feature, res, entity, 'query')
        stored = dict(res)
        stored['tick'] = self.platform.scheduler.tick
        self.query_results.append(stored)
        if tick is None and record_access and self.spread_queries:
            self.platform.advance_ticks(1)
        return res

    def _definition_for(self, item, feature, version):
        if item.get('definition') is not None:
            d = copy.deepcopy(item.get('definition'))
        elif item.get('def') is not None:
            d = copy.deepcopy(item.get('def'))
        else:
            known = self.version_definitions.get((str(feature), str(version)))
            if known is not None:
                d = copy.deepcopy(known)
            else:
                try:
                    _, active_def, _ = self.platform.registry.get_active(feature)
                    d = copy.deepcopy(active_def)
                except Exception:
                    d = {'agg': 'count', 'window': 10}
            changes = item.get('changes')
            if isinstance(changes, dict):
                d.update(copy.deepcopy(changes))
            for key in ('agg', 'aggregation', 'window', 'window_size', 'filter', 'event_filter', 'event_type', 'cost'):
                if key in item:
                    d[key] = copy.deepcopy(item[key])
        d['name'] = feature
        d['version'] = str(version)
        return d

    def register_only(self, item):
        feature = item.get('feature', item.get('name'))
        version = item.get('version', item.get('to_version'))
        if feature is None or version is None:
            return False
        version = str(version)
        d = self._definition_for(item, feature, version)
        self.platform.registry.register_version(feature, version, d, set_active=False)
        self.version_touched = True
        self.registered_versions.append((feature, version))
        self.platform.log_decision('register_version', {'feature': feature, 'version': version, 'active_unchanged': True})
        return True

    def shadow_for(self, feature, version, old_version=None):
        version = str(version)
        if old_version is None:
            active = self.platform.registry.active_version(feature)
            if active == version:
                rec = self.platform.registry.data['features'][feature]
                old_version = rec.get('previous') or active
            else:
                old_version = active
        report = self.platform.shadow_compare(feature, str(old_version), version)
        self.shadow_reports[(feature, version)] = report
        self.shadow_ok[(feature, version)] = bool(report.get('match'))
        self.platform.log_decision('shadow_compare', {
            'feature': feature,
            'old_version': str(old_version),
            'new_version': version,
            'match': bool(report.get('match')),
            'samples': report.get('samples'),
            'mismatch_count': len(report.get('mismatches', [])),
        })
        return bool(report.get('match'))

    def register_backfill_shadow(self, item):
        feature = item.get('feature', item.get('name'))
        version = item.get('version', item.get('to_version'))
        if feature is None or version is None:
            return
        version = str(version)
        new_def = self._definition_for(item, feature, version)
        try:
            self.platform.registry.register_version(feature, version, new_def, set_active=False)
        except ValueError:
            pass
        self.version_touched = True
        self.registered_versions.append((feature, version))
        self.state_text = 'backfilling'
        self.platform.log_decision('backfill_start', {'feature': feature, 'version': version})
        state = self._backfill_with_recovery(feature, version)
        self.platform.log_decision('backfill_progress', {
            'feature': feature,
            'version': version,
            'processed': state.get('processed'),
            'matched': state.get('matched'),
        })
        self.shadow_for(feature, version)

    def switch(self, item):
        feature = item.get('feature', item.get('name'))
        version = item.get('to_version', item.get('version'))
        if feature is None or version is None:
            return False
        version = str(version)
        if not self.platform.registry.has_feature(feature):
            return False
        try:
            self.platform.registry.get_version(feature, version)
        except Exception:
            self.register_backfill_shadow(item)
        key = (feature, version)
        if key not in self.shadow_ok:
            self.shadow_for(feature, version)
        if not self.shadow_ok.get(key, False):
            self.state_text = 'shadow_mismatch'
            self.platform.log_decision('switch_refused', {
                'feature': feature,
                'to_version': version,
                'reason': 'shadow_comparison_not_equal',
            })
            return False
        old_active = self.platform.registry.active_version(feature)
        self.switch_attempted = True
        self.last_switch = (feature, version, old_active)
        self.platform.log_decision('switch_attempt', {
            'feature': feature,
            'from_version': old_active,
            'to_version': version,
            'shadow_verified': True,
        })
        try:
            changed = self.platform.switch_feature(feature, version)
            self.platform.log_decision('switch_committed', {
                'feature': feature,
                'from_version': old_active,
                'to_version': version,
                'changed': bool(changed),
            })
            self.state_text = 'committed'
            return True
        except InjectedCrash:
            self.crashes_injected += 1
            self.platform.restart()
            return False

    def rollback(self, item):
        feature = item.get('feature', item.get('name'))
        if feature is None or not self.platform.registry.has_feature(feature):
            return False
        self.rollback_attempted = True
        self.platform.log_decision('rollback_attempt', {'feature': feature})
        try:
            changed = self.platform.rollback_feature(feature)
            self.platform.log_decision('rollback_committed', {'feature': feature, 'changed': bool(changed)})
            return bool(changed)
        except InjectedCrash:
            self.crashes_injected += 1
            self.platform.restart()
            return False

    def correction(self, item):
        if isinstance(item, str):
            return self.platform.correct_late(event_id=item)
        if isinstance(item, dict):
            if item.get('all') or item.get('all_events'):
                return self.platform.correct_late(all_events=True)
            ids = item.get('event_ids')
            if ids is not None:
                return self.platform.correct_late(event_ids=ids)
            eid = item.get('event_id', item.get('id'))
            if eid is not None:
                return self.platform.correct_late(event_id=eid)
        return []

    def _query_insertion_index(self, q, arrivals):
        n = len(self.events)
        if q.get('after_event') is not None:
            idx = int(as_number(q.get('after_event'), 0))
            return max(0, min(n, idx))
        if q.get('event_index') is not None:
            idx = int(as_number(q.get('event_index'), 0))
            return max(0, min(n, idx))
        at = q.get('at', q.get('time', q.get('arrival_time')))
        if at is not None:
            return bisect_right(arrivals, as_number(at, 0))
        tick = q.get('tick', q.get('at_tick', q.get('query_time')))
        if tick is not None:
            tick_v = as_number(tick, 0)
            event_ticks = [e.get('tick') for e in self.events if e.get('tick') is not None]
            if len(event_ticks) == n and n > 0:
                return bisect_right(event_ticks, tick_v)
            event_arrivals = sorted(e.get('arrival_time', 0) for e in self.events)
            if event_arrivals:
                return bisect_right(event_arrivals, tick_v)
            if self.total_ticks > 0:
                return max(0, min(n, int(round((float(tick_v) + 1.0) * n / float(self.total_ticks)))))
            return n
        return n

    def _run_version_actions(self, actions):
        for action in actions:
            kind = action.get('kind')
            item = action.get('item', {})
            if kind == 'query':
                self.execute_query(item)
            elif kind == 'register':
                self.register_backfill_shadow(item)
            elif kind == 'register_only':
                self.register_only(item)
            elif kind == 'backfill':
                feature = item.get('feature', item.get('name'))
                version = item.get('version', item.get('to_version'))
                if feature is not None and version is not None:
                    self._backfill_with_recovery(feature, str(version))
            elif kind == 'shadow':
                feature = item.get('feature', item.get('name'))
                version = item.get('version', item.get('to_version'))
                if feature is not None and version is not None:
                    self.shadow_for(feature, str(version), item.get('from_version'))
            elif kind == 'switch':
                self.switch(item)
            elif kind == 'rollback':
                self.rollback(item)
            elif kind == 'correct':
                self.correction(item)

    def _tick_to_event_index(self, tick_value):
        n = len(self.events)
        tick_v = as_number(tick_value, 0)
        event_ticks = [e.get('tick') for e in self.events if e.get('tick') is not None]
        if len(event_ticks) == n and n > 0:
            return bisect_right(event_ticks, tick_v)
        event_arrivals = sorted(e.get('arrival_time', 0) for e in self.events)
        if event_arrivals:
            return bisect_right(event_arrivals, tick_v)
        if self.total_ticks > 0:
            return max(0, min(n, int(round((float(tick_v) + 1.0) * n / float(self.total_ticks)))))
        return n

    def _build_version_actions(self):
        actions = []
        operations = self.scenario.get('operations')
        if isinstance(operations, list) and operations:
            for op in operations:
                if not isinstance(op, dict):
                    continue
                otype = str(op.get('type', op.get('action', op.get('kind', '')))).lower()
                when = op.get('after_event', op.get('event_index'))
                if when is None:
                    tick_value = op.get('at_tick', op.get('start_tick', op.get('tick', op.get('switch_tick'))))
                    if tick_value is not None:
                        idx = self._tick_to_event_index(tick_value)
                    else:
                        idx = len(self.events)
                else:
                    idx = max(0, min(len(self.events), int(as_number(when, len(self.events)))))
                if otype in ('register_version', 'register'):
                    actions.append((idx, 1, -30, 'register_only', op))
                elif otype in ('backfill_version', 'backfill'):
                    actions.append((idx, 1, -20, 'backfill', op))
                elif otype in ('shadow_compare', 'shadow'):
                    actions.append((idx, 1, -10, 'shadow', op))
                elif otype in ('switch_alias', 'switch', 'switch_version'):
                    actions.append((idx, 3, 0, 'switch', op))
                elif otype in ('rollback',):
                    if op.get('enabled', True):
                        actions.append((idx, 4, 0, 'rollback', op))
            return actions
        registrations, switches, rollbacks = _version_plans(self.scenario)
        n = len(self.events)
        mid = n // 2
        for item in registrations:
            item = dict(item)
            feature = item.get('feature', item.get('name'))
            version = item.get('version', item.get('to_version'))
            if feature is None or version is None:
                continue
            when = item.get('register_after', item.get('after_event'))
            if when is None and item.get('register_tick') is not None:
                idx = self._tick_to_event_index(item.get('register_tick'))
            elif when is None:
                idx = max(0, min(n, int(as_number(item.get('at_tick', mid), mid))))
            else:
                idx = max(0, min(n, int(as_number(when, mid))))
            kind = 'register_only' if (item.get('backfill_only') or item.get('register_only')) else 'register'
            actions.append((idx, 1, -30, kind, item))
            if item.get('backfill_after') is not None:
                actions.append((max(0, min(n, int(as_number(item.get('backfill_after'), idx)))), 2, -20, 'backfill', item))
            if item.get('shadow_after') is not None:
                actions.append((max(0, min(n, int(as_number(item.get('shadow_after'), idx)))), 2, -10, 'shadow', item))
        for item in switches:
            item = dict(item)
            when = item.get('switch_after', item.get('after_event'))
            if when is None:
                tick_value = item.get('switch_tick', item.get('at_tick'))
                if tick_value is not None:
                    idx = self._tick_to_event_index(tick_value)
                else:
                    idx = n
            else:
                idx = max(0, min(n, int(as_number(when, n))))
            if item.get('backfill_start_tick') is not None:
                b_idx = self._tick_to_event_index(item.get('backfill_start_tick'))
                actions.append((b_idx, 1, -25, 'register', {'feature': item.get('feature'), 'version': item.get('to_version', item.get('version'))}))
            if item.get('shadow_compare_tick') is not None:
                s_idx = self._tick_to_event_index(item.get('shadow_compare_tick'))
                actions.append((s_idx, 2, -10, 'shadow', {'feature': item.get('feature'), 'version': item.get('to_version', item.get('version'))}))
            if item.get('definition') is not None and item.get('version', item.get('to_version')) is not None:
                if item.get('auto_register', False):
                    actions.append((idx, 1, -25, 'register', item))
            actions.append((idx, 3, 0, 'switch', item))
            if item.get('rollback') is not None and item.get('rollback') is not False:
                r_tick = item.get('rollback_tick', item.get('at_tick'))
                r_idx = self._tick_to_event_index(r_tick) if r_tick is not None else idx
                actions.append((r_idx, 4, 0, 'rollback', {'feature': item.get('feature')}))
        for item in rollbacks:
            item = dict(item)
            if item.get('enabled') is False:
                continue
            when = item.get('rollback_after', item.get('after_event'))
            if when is None:
                tick_value = item.get('rollback_tick', item.get('at_tick', item.get('tick')))
                if tick_value is not None:
                    idx = self._tick_to_event_index(tick_value)
                else:
                    idx = n
            else:
                idx = max(0, min(n, int(as_number(when, n))))
            actions.append((idx, 4, 0, 'rollback', item))
        return actions

    def run_timeline(self):
        n = len(self.events)
        arrivals = [e.get('arrival_time', 0) for e in self.events]
        pre = {}
        post = {}
        for q in self.queries:
            idx = self._query_insertion_index(q, arrivals)
            pre.setdefault(idx, []).append({'kind': 'query', 'item': q, 'seq': q.get('seq', 0)})
        for idx, priority, seq, kind, item in self._build_version_actions():
            pre.setdefault(idx, []).append({'kind': kind, 'item': item, 'seq': seq, 'priority': priority})
        corrections_cfg = self.scenario.get('corrections', self.scenario.get('quarantine_corrections'))
        end_corrections = []
        if isinstance(corrections_cfg, list):
            for c in corrections_cfg:
                if isinstance(c, dict) and c.get('after_event') is not None:
                    idx = max(0, min(n, int(as_number(c.get('after_event'), n))))
                    pre.setdefault(idx, []).append({'kind': 'correct', 'item': c, 'seq': -5, 'priority': 2})
                else:
                    end_corrections.append(c)
        elif corrections_cfg:
            end_corrections.append(corrections_cfg)
        if self.scenario.get('correct_quarantined') is True or self.scenario.get('apply_corrections') is True:
            end_corrections.append({'all': True})
        for idx in range(0, n + 1):
            items = pre.get(idx, [])
            items.sort(key=lambda x: (x.get('priority', 0), x.get('seq', 0)))
            self._run_version_actions(items)
            for action in post.get(idx, []):
                self._run_version_actions([action])
            if idx < n:
                self._ingest_with_recovery(self.events[idx])
                if not self.has_q_ticks and (idx + 1) % max(1, self.events_per_tick) == 0:
                    self.platform.advance_ticks(1)
        for c in end_corrections:
            self.correction(c)

    def run_steps(self):
        steps = self.scenario.get('steps', [])
        step_counter = 0
        for step in steps:
            if not isinstance(step, dict):
                continue
            kind = step.get('type', step.get('op', step.get('action', '')))
            kind = str(kind).lower()
            if kind in ('event', 'ingest'):
                ev = step.get('event', step)
                self._ingest_with_recovery(ev)
                step_counter += 1
                if not self.has_q_ticks and step_counter % max(1, self.events_per_tick) == 0:
                    self.platform.advance_ticks(1)
            elif kind == 'events':
                for ev in step.get('events', []):
                    self._ingest_with_recovery(ev)
                    step_counter += 1
            elif kind == 'query':
                q = step.get('query', step)
                self.execute_query(q)
            elif kind in ('tick', 'advance_tick', 'wait'):
                n = step.get('n', step.get('ticks', step.get('count', 1)))
                self.platform.advance_ticks(int(as_number(n, 1)))
            elif kind in ('register_version', 'register'):
                self.register_only(step)
            elif kind == 'backfill':
                feature = step.get('feature', step.get('name'))
                version = step.get('version', step.get('to_version'))
                if feature is not None and version is not None:
                    self._backfill_with_recovery(feature, str(version))
                    self.version_touched = True
            elif kind == 'shadow':
                feature = step.get('feature', step.get('name'))
                version = step.get('version', step.get('to_version'))
                if feature is not None and version is not None:
                    self.shadow_for(feature, str(version), step.get('from_version'))
            elif kind == 'switch':
                self.switch(step)
            elif kind == 'rollback':
                self.rollback(step)
            elif kind in ('correct', 'correct_late', 'correction'):
                self.correction(step)
            elif kind in ('migrate', 'noop'):
                continue

    def final_parity(self):
        events = self.platform.accepted_events()
        if events:
            ts = [e.get('event_time', 0) for e in events]
            tmin = min(ts)
            tmax = max(ts)
            cutoffs = []
            for i in range(20):
                c = tmin + (tmax - tmin) * i / 19.0
                cutoffs.append(c)
        else:
            cutoffs = [0]
        entities = [None]
        seen = set()
        for ev in events:
            ent = ev.get('entity_id')
            if ent not in seen:
                seen.add(ent)
                entities.append(ent)
            if len(entities) >= 4:
                break
        for feature in self.platform.registry.names():
            for cutoff in cutoffs:
                for entity in entities:
                    res = self.platform.query(
                        feature,
                        entity_id=entity,
                        cutoff=cutoff,
                        record_access=False,
                        count_work=False,
                        record_latency=False,
                    )
                    self._record_parity(feature, res, entity, 'final_pit')
            res = self.platform.query(
                feature,
                entity_id=None,
                cutoff=None,
                record_access=False,
                count_work=False,
                record_latency=False,
            )
            self._record_parity(feature, res, None, 'final_current')

    def derive_version_state(self):
        active_map = {}
        for name in self.platform.registry.names():
            try:
                active_map[name] = self.platform.registry.active_version(name)
            except Exception:
                pass
        status = 'stable'
        if self.version_touched or self.switch_attempted or self.rollback_attempted:
            if self.rollback_attempted:
                if self.last_switch is not None:
                    f, target, old = self.last_switch
                    if active_map.get(f) == old:
                        status = 'rolled_back'
                    else:
                        status = 'rollback_incomplete'
                else:
                    status = 'rolled_back'
            elif self.last_switch is not None:
                f, target, old = self.last_switch
                if active_map.get(f) == target:
                    status = 'switch_committed'
                elif active_map.get(f) == old:
                    status = 'old_active_pending_switch'
                else:
                    status = 'switch_pending'
            elif self.state_text == 'shadow_mismatch':
                status = 'shadow_mismatch_blocked'
            elif self.registered_versions:
                matched = False
                for f, v in self.registered_versions:
                    if active_map.get(f) == v:
                        status = 'switch_committed'
                        matched = True
                        break
                if not matched:
                    status = 'backfill_ready_pending_switch'
            else:
                status = self.state_text
        return {
            'status': status,
            'active_version': active_map.get('risk', next(iter(active_map.values()), 1)),
            'active_versions': active_map,
        }

    def run(self):
        self.prepare()
        steps = self.scenario.get('steps')
        if steps:
            self.run_steps()
        else:
            self.run_timeline()
        self.platform.drain_all()
        self.platform.advance_ticks(1)
        self.final_parity()
        self.platform.save_runtime()
        metrics = self.platform.metrics_snapshot()
        atomic_write_json(self.workdir / 'metrics.json', metrics)
        atomic_write_json(self.workdir / 'query_results.json', self.query_results)
        checksum = self.platform.final_checksum()
        with open(self.workdir / 'final_checksum.txt', 'w', encoding='utf-8') as f:
            f.write(checksum)
        summary = {
            'parity_mismatches': int(self.parity_mismatches),
            'hot_latency_ticks_p95': self.platform.scheduler.p95_latency(),
            'work_units': int(self.platform.scheduler.work_units),
            'baseline_work_units': int(self.platform.baseline_work_units()),
            'tier_transitions': int(len(self.platform.scheduler.transition_log)),
            'quarantined_late_events': int(len(self.platform.quarantine_ever)),
            'version_switch_state': self.derive_version_state(),
            'max_pending_events': int(self.platform.max_pending_seen),
            'accepted_events': len(self.platform.accepted_list),
            'duplicates': self.platform.duplicates_seen,
            'quarantined_current': len(self.platform.quarantined_current),
            'corrections': self.platform.correction_count,
            'tier_current': dict(self.platform.scheduler.tiers),
            'tier_transition_log': self.platform.scheduler.transition_log,
            'crashes_injected': int(self.crashes_injected),
            'final_state_checksum': checksum,
            'query_count': len(self.query_results),
            'parity_details': self.parity_details,
            'shadow_reports': {k[0] + '@' + k[1]: v for k, v in self.shadow_reports.items()},
        }
        atomic_write_json(self.workdir / 'summary.json', summary)
        return summary
