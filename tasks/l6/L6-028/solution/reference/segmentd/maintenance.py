import os
import time
import copy
import uuid
from .util import atomic_write_json, read_json, file_lock, checksum_obj, canonical_json_bytes
from .config import ensure_config, load_config
from .errors import SegmentDError
from .manifest import (
    load_manifest, make_manifest, publish_manifest, next_generation,
    maintenance_lock_path, write_lock_path, state_dir
)
from .segment import read_segment, build_segment, write_segment
from .metrics import (
    p99_from_store, recent_merge_bytes, record_event, record_merge_event,
    record_decision, metrics_dir, query_overview, merge_summary, read_events
)
from .pressure import update_pressure, disk_ratio
from .gc import gc_store

def maintenance_state_path(store):
    return os.path.join(state_dir(store), 'maintenance.json')

def load_mstate(store):
    data = read_json(maintenance_state_path(store), None)
    if not isinstance(data, dict):
        data = {'last_merge_ts': 0.0, 'pending': False, 'round': 0}
    data.setdefault('last_merge_ts', 0.0)
    data.setdefault('pending', False)
    data.setdefault('round', 0)
    return data

def save_mstate(store, state):
    atomic_write_json(maintenance_state_path(store), state)

def _is_small(meta, cfg):
    return int(meta.get('record_count', 0)) < int(cfg.get('small_segment_docs', 64)) or int(meta.get('bytes', 0)) < int(cfg.get('small_segment_bytes', 8192))

def collect_state(store, manifest, cfg):
    if manifest is None:
        return ({'segment_count': 0, 'small_segment_count': 0, 'tombstone_ratio': 0.0, 'physical_tombstone_ratio': 0.0, 'total_records': 0, 'active_docs': 0, 'total_bytes': 0, 'p99_ms': 0.0, 'write_amp': 0.0, 'disk_ratio': 0.0}, {}, {}, {})
    metas = manifest.get('segments', [])
    objs = {}
    latest = {}
    containers = {}
    total_records = 0
    deleted_records = 0
    total_bytes = 0
    small_count = 0
    for meta in metas:
        sid = meta.get('id')
        total_bytes += int(meta.get('bytes', 0))
        if _is_small(meta, cfg):
            small_count += 1
        obj = read_segment(store, meta)
        objs[sid] = obj
        for rec in obj.get('records', []):
            total_records += 1
            if rec.get('deleted'):
                deleted_records += 1
            doc_id = str(rec.get('doc_id'))
            seq = int(rec.get('seq', 0))
            containers.setdefault(doc_id, set()).add(sid)
            cur = latest.get(doc_id)
            if cur is None or seq > cur[0]:
                latest[doc_id] = (seq, rec, sid)
    alive = 0
    for doc_id, item in latest.items():
        if not item[1].get('deleted'):
            alive += 1
    invalid = max(0, total_records - alive)
    ratio = (float(invalid) / float(total_records)) if total_records > 0 else 0.0
    physical_ratio = (float(deleted_records) / float(total_records)) if total_records > 0 else 0.0
    p99_val = p99_from_store(store, window=int(cfg.get('metrics_window', 1000)))
    recent = recent_merge_bytes(store, cfg.get('write_amp_window_seconds', 300))
    write_amp = float(recent) / float(max(1, total_bytes))
    stats = {
        'segment_count': len(metas),
        'small_segment_count': small_count,
        'tombstone_ratio': ratio,
        'physical_tombstone_ratio': physical_ratio,
        'total_records': total_records,
        'active_docs': alive,
        'total_bytes': total_bytes,
        'p99_ms': p99_val,
        'write_amp': write_amp,
        'disk_ratio': disk_ratio(store, cfg),
    }
    return stats, objs, latest, containers

def write_runtime_stats(store):
    try:
        manifest = load_manifest(store, recover=False)
        if manifest is None:
            return None
        cfg = load_config(store)
        stats, _, _, _ = collect_state(store, manifest, cfg)
        q = query_overview(store)
        mc, mb = merge_summary(store)
        ingest_rows = read_events(store, 'ingest')
        build_rows = read_events(store, 'build')
        commit_latency = 0.0
        for row in ingest_rows + build_rows:
            try:
                commit_latency = max(commit_latency, float(row.get('commit_latency_ms', 0.0) or 0.0))
            except Exception:
                pass
        payload = {
            'segment_count': int(stats.get('segment_count', 0)),
            'small_segment_count': int(stats.get('small_segment_count', 0)),
            'tombstone_ratio': round(float(stats.get('tombstone_ratio', 0.0)), 6),
            'tombstones': int(max(0, int(stats.get('total_records', 0)) - int(stats.get('active_docs', 0)))),
            'live_docs': int(stats.get('active_docs', 0)),
            'query_latency_p99_ms': round(float(q.get('p99_ms', 0.0)), 3),
            'merge_events': int(mc),
            'merge_bytes_written': int(mb),
            'disk_ratio': round(float(stats.get('disk_ratio', 0.0)), 6),
            'commit_latency_ms': round(commit_latency, 3),
            'generation': int(manifest.get('generation', 0)),
            'manifest_generation': int(manifest.get('generation', 0)),
        }
        atomic_write_json(os.path.join(metrics_dir(store), 'metrics_stats.json'), payload)
        return payload
    except Exception:
        return None


def should_merge(stats, cfg):
    reasons = []
    if int(stats.get('small_segment_count', 0)) >= int(cfg.get('small_segment_threshold', 8)):
        reasons.append('small_segments')
    if float(stats.get('tombstone_ratio', 0.0)) >= float(cfg.get('tombstone_ratio_threshold', 0.15)):
        reasons.append('tombstones')
    if int(stats.get('segment_count', 0)) > int(cfg.get('max_segments_before_merge', 32)):
        reasons.append('too_many_segments')
    if float(stats.get('p99_ms', 0.0)) >= float(cfg.get('latency_threshold_ms', 500.0)) and int(stats.get('segment_count', 0)) >= 2:
        reasons.append('latency')
    return reasons

def select_candidates(manifest, stats, cfg):
    metas = list(manifest.get('segments', []))
    if not metas:
        return []
    max_n = max(2, int(cfg.get('max_segments_per_merge', 32)))
    defs = {m.get('id'): m for m in metas}
    small = []
    high = set()
    for m in metas:
        sid = m.get('id')
        if _is_small(m, cfg):
            small.append(sid)
        rc = max(1, int(m.get('record_count', 0)))
        tr = float(m.get('tombstone_count', 0)) / float(rc)
        if tr >= float(cfg.get('segment_tombstone_ratio_threshold', 0.25)) or int(m.get('record_count', 0)) == 0:
            high.add(sid)
    def small_key(sid):
        m = defs.get(sid, {})
        return (0 if sid in high else 1, int(m.get('record_count', 0)), int(m.get('bytes', 0)), int(m.get('min_seq', 0)), str(sid))
    small_sorted = sorted(small, key=small_key)
    if len(small) >= int(cfg.get('small_segment_threshold', 8)):
        cands = small_sorted[:max_n]
        if len(cands) < 2 and not high:
            return []
        return cands
    if int(stats.get('segment_count', 0)) > int(cfg.get('max_segments_before_merge', 32)):
        ordered = list(small_sorted)
        rest = [m.get('id') for m in metas if m.get('id') not in set(ordered)]
        rest.sort(key=lambda sid: (int(defs[sid].get('bytes', 0)), int(defs[sid].get('min_seq', 0)), str(sid)))
        ordered.extend(rest)
        return ordered[:max_n]
    if float(stats.get('tombstone_ratio', 0.0)) >= float(cfg.get('tombstone_ratio_threshold', 0.15)) or high:
        if len(metas) <= max_n:
            return [m.get('id') for m in metas]
        ordered = sorted(list(high), key=lambda sid: (-int(defs[sid].get('tombstone_count', 0)), str(sid)))
        for sid in small_sorted + sorted(defs.keys()):
            if sid not in ordered:
                ordered.append(sid)
            if len(ordered) >= max_n:
                break
        return ordered[:max_n]
    if 'latency' in should_merge(stats, cfg):
        ordered = sorted([m.get('id') for m in metas], key=lambda sid: (int(defs[sid].get('bytes', 0)), int(defs[sid].get('min_seq', 0)), str(sid)))
        return ordered[:max_n]
    return []

def merge_candidates(store, manifest, selected_ids, objs, latest, containers, trigger, remaining_budget, cfg):
    selected_set = set(selected_ids)
    metas = {m.get('id'): m for m in manifest.get('segments', [])}
    selected_metas = [metas[sid] for sid in selected_ids if sid in metas]
    if not selected_metas:
        return None
    docs = set()
    for sid in selected_ids:
        obj = objs.get(sid, {})
        for rec in obj.get('records', []):
            docs.add(str(rec.get('doc_id')))
    output_records = []
    for doc_id in sorted(docs):
        item = latest.get(doc_id)
        if item is None:
            continue
        seq, rec, seg_id = item
        if seg_id not in selected_set:
            continue
        if not rec.get('deleted'):
            output_records.append(dict(rec))
        else:
            if containers.get(doc_id, set()).issubset(selected_set):
                continue
            output_records.append({'doc_id': doc_id, 'seq': seq, 'deleted': True, 'text': '', 'tokens': [], 'fields': {}})
    min_seq = min(int(m.get('min_seq', 0)) for m in selected_metas)
    max_seq = max(int(m.get('max_seq', 0)) for m in selected_metas)
    records_before = sum(int(m.get('record_count', 0)) for m in selected_metas)
    new_meta = None
    bytes_written = 0
    new_obj = None
    if output_records:
        new_id = 'seg-merge-' + uuid.uuid4().hex[:16]
        new_obj = build_segment(output_records, schema_version=manifest.get('schema_version', 2), segment_id=new_id, min_seq=min_seq, max_seq=max_seq)
        data = canonical_json_bytes(new_obj)
        bytes_written = len(data)
        if int(remaining_budget) >= 0 and bytes_written > int(remaining_budget):
            return None
        new_meta = write_segment(store, new_obj)
    else:
        if int(remaining_budget) < 0:
            return None
    new_segments = [m for m in manifest.get('segments', []) if m.get('id') not in selected_set]
    if new_meta is not None:
        new_segments.append(new_meta)
    new_segments.sort(key=lambda m: (int(m.get('min_seq', 0)), int(m.get('max_seq', 0)), str(m.get('id'))))
    gen = next_generation(store)
    new_m = make_manifest(
        store, generation=gen, schema_version=manifest.get('schema_version', 2),
        schema=manifest.get('schema') or {}, segments=new_segments,
        commit_seq=manifest.get('commit_seq', 0),
        previous_generation=manifest.get('generation'),
        extra={'parent_checksum': manifest.get('checksum')}
    )
    published = publish_manifest(store, new_m, save_prev=True)
    event = {
        'trigger': trigger,
        'input_segments': list(selected_ids),
        'output_segment': new_meta.get('id') if new_meta else None,
        'bytes_written': int(bytes_written),
        'records_before': int(records_before),
        'records_after': len(output_records),
        'removed_records': max(0, int(records_before) - len(output_records)),
        'generation': published.get('generation'),
        'segment_count_after': len(new_segments),
    }
    record_merge_event(store, event)
    record_event(store, 'merge', bytes_written=int(bytes_written), generation=published.get('generation'), input_count=len(selected_ids), output_segment=event.get('output_segment'))
    return published, event, int(bytes_written)

def _trigger_payload(stats, reasons):
    return {
        'reasons': reasons,
        'segment_count': stats.get('segment_count'),
        'small_segment_count': stats.get('small_segment_count'),
        'tombstone_ratio': round(float(stats.get('tombstone_ratio', 0.0)), 6),
        'p99_ms': round(float(stats.get('p99_ms', 0.0)), 3),
        'disk_ratio': round(float(stats.get('disk_ratio', 0.0)), 6),
        'write_amp': round(float(stats.get('write_amp', 0.0)), 6),
    }

def run_maintain(store, force=False, budget_override=None, cooldown_override=None, gc_only=False):
    cfg = ensure_config(store)
    with file_lock(maintenance_lock_path(store)):
        with file_lock(write_lock_path(store)):
            manifest = load_manifest(store, recover=True)
            if manifest is None:
                v1 = os.path.exists(os.path.join(store, 'index.json')) or os.path.exists(os.path.join(store, 'v1_backup.json'))
                return {
                    'ok': True, 'mode': 'v1' if v1 else 'empty', 'segments_before': 1 if v1 else 0,
                    'segments_after': 1 if v1 else 0, 'merge_events': 0, 'merge_bytes_written': 0,
                    'tombstone_ratio_before': 0.0, 'tombstone_ratio_after': 0.0,
                    'actions': [], 'pending': False,
                }
            p_before = update_pressure(store, cfg=cfg, reason='maintain-start')
            level_before = p_before.get('level')
            stats_before, objs0, latest0, containers0 = collect_state(store, manifest, cfg)
            needs_before = should_merge(stats_before, cfg)
            state = load_mstate(store)
            pending_old = bool(state.get('pending'))
            segments_before = len(manifest.get('segments', []))
            gc_info = gc_store(store, take_write_lock=False, clean_expired=True)
            p_gc = update_pressure(store, cfg=cfg, reason='maintain-after-gc')
            recovered = (level_before != 'normal' and p_gc.get('level') == 'normal')
            if gc_only:
                if p_gc.get('level') != 'normal' and needs_before:
                    state['pending'] = True
                    save_mstate(store, state)
                record_decision(store, {'decision': 'gc_only', 'disk_level': p_gc.get('level'), 'needs_merge': needs_before, 'stats': _trigger_payload(stats_before, needs_before)})
                stats_after, _, _, _ = collect_state(store, manifest, cfg)
                return {
                    'ok': True, 'segments_before': segments_before,
                    'segments_after': len(manifest.get('segments', [])),
                    'merge_events': 0, 'merge_bytes_written': 0,
                    'tombstone_ratio_before': stats_before.get('tombstone_ratio'),
                    'tombstone_ratio_after': stats_after.get('tombstone_ratio'),
                    'actions': ['gc'], 'gc': gc_info, 'disk_level': p_gc.get('level'),
                    'pending': bool(state.get('pending')),
                }
            if p_gc.get('level') != 'normal':
                if needs_before:
                    state['pending'] = True
                save_mstate(store, state)
                record_decision(store, {
                    'decision': 'pause_merge_disk_pressure', 'disk_level': p_gc.get('level'),
                    'needs_merge': needs_before, 'stats': _trigger_payload(stats_before, needs_before),
                })
                stats_after, _, _, _ = collect_state(store, manifest, cfg)
                return {
                    'ok': True, 'segments_before': segments_before,
                    'segments_after': len(manifest.get('segments', [])),
                    'merge_events': 0, 'merge_bytes_written': 0,
                    'tombstone_ratio_before': stats_before.get('tombstone_ratio'),
                    'tombstone_ratio_after': stats_after.get('tombstone_ratio'),
                    'actions': ['gc', 'disk_pause'], 'gc': gc_info,
                    'disk_level': p_gc.get('level'), 'pending': bool(state.get('pending')),
                }
            now = time.time()
            cooldown = float(cooldown_override if cooldown_override is not None else cfg.get('merge_cooldown_seconds', 2.0))
            if needs_before and not force and not recovered and (now - float(state.get('last_merge_ts', 0.0))) < cooldown:
                state['pending'] = True
                save_mstate(store, state)
                record_decision(store, {
                    'decision': 'cooldown_wait', 'cooldown_seconds': cooldown,
                    'needs_merge': needs_before, 'stats': _trigger_payload(stats_before, needs_before),
                })
                return {
                    'ok': True, 'segments_before': segments_before,
                    'segments_after': len(manifest.get('segments', [])),
                    'merge_events': 0, 'merge_bytes_written': 0,
                    'tombstone_ratio_before': stats_before.get('tombstone_ratio'),
                    'tombstone_ratio_after': stats_before.get('tombstone_ratio'),
                    'actions': ['cooldown'], 'gc': gc_info, 'disk_level': 'normal',
                    'pending': True,
                }
            if needs_before and not force and not recovered and float(stats_before.get('write_amp', 0.0)) >= float(cfg.get('write_amplification_limit', 8.0)):
                state['pending'] = True
                save_mstate(store, state)
                record_decision(store, {
                    'decision': 'write_amp_throttle', 'write_amp_limit': cfg.get('write_amplification_limit'),
                    'stats': _trigger_payload(stats_before, needs_before),
                })
                return {
                    'ok': True, 'segments_before': segments_before,
                    'segments_after': len(manifest.get('segments', [])),
                    'merge_events': 0, 'merge_bytes_written': 0,
                    'tombstone_ratio_before': stats_before.get('tombstone_ratio'),
                    'tombstone_ratio_after': stats_before.get('tombstone_ratio'),
                    'actions': ['write_amp_throttle'], 'gc': gc_info,
                    'disk_level': 'normal', 'pending': True,
                }
            budget_cfg = int(cfg.get('merge_budget_bytes', 8000000))
            budget = budget_cfg if budget_override is None else min(int(budget_override), budget_cfg)
            events = []
            total_bytes = 0
            manifest_now = manifest
            merged_outputs = set()
            seen = set()
            max_events = int(cfg.get('max_merges_per_round', 8))
            while len(events) < max_events and total_bytes <= budget:
                stats_cur, objs, latest, containers = collect_state(store, manifest_now, cfg)
                reasons = should_merge(stats_cur, cfg)
                if not reasons:
                    break
                if len(events) > 0 and float(stats_cur.get('write_amp', 0.0)) >= float(cfg.get('write_amplification_limit', 8.0)) and not force:
                    state['pending'] = True
                    break
                cands = select_candidates(manifest_now, stats_cur, cfg)
                if not cands:
                    break
                key = tuple(sorted(cands))
                if key in seen:
                    break
                seen.add(key)
                if len(cands) == 1 and cands[0] in merged_outputs:
                    break
                trigger = _trigger_payload(stats_cur, reasons)
                res = merge_candidates(store, manifest_now, cands, objs, latest, containers, trigger, budget - total_bytes, cfg)
                if res is None:
                    state['pending'] = True
                    break
                new_m, event, written = res
                manifest_now = new_m
                events.append(event)
                total_bytes += written
                if event.get('output_segment'):
                    merged_outputs.add(event.get('output_segment'))
                if written == 0 and event.get('records_after') == event.get('records_before') and len(cands) == 1:
                    break
            stats_after_merge, _, _, _ = collect_state(store, manifest_now, cfg)
            remaining_reasons = should_merge(stats_after_merge, cfg)
            if events:
                state['last_merge_ts'] = time.time()
                state['round'] = int(state.get('round', 0)) + 1
            state['pending'] = bool(remaining_reasons) if (len(events) >= max_events or total_bytes >= budget or (events and not remaining_reasons)) else (bool(remaining_reasons) or pending_old)
            if not remaining_reasons:
                state['pending'] = False
            save_mstate(store, state)
            gc_after = gc_store(store, take_write_lock=False, clean_expired=True)
            p_after = update_pressure(store, cfg=cfg, reason='maintain-complete')
            stats_after, _, _, _ = collect_state(store, manifest_now, cfg)
            summary = {
                'ok': True,
                'segments_before': segments_before,
                'segments_after': len(manifest_now.get('segments', [])),
                'merge_events': len(events),
                'merge_bytes_written': total_bytes,
                'tombstone_ratio_before': round(float(stats_before.get('tombstone_ratio', 0.0)), 6),
                'tombstone_ratio_after': round(float(stats_after.get('tombstone_ratio', 0.0)), 6),
                'actions': (['gc'] if gc_info.get('deleted_count', 0) else []) + (['merge'] if events else []),
                'gc': gc_info,
                'gc_after': gc_after,
                'disk_level': p_after.get('level'),
                'pending': bool(state.get('pending')),
                'budget_bytes': budget,
            }
            record_decision(store, {
                'decision': 'maintain_complete',
                'segments_before': segments_before,
                'segments_after': summary['segments_after'],
                'merge_events': len(events),
                'merge_bytes_written': total_bytes,
                'tombstone_ratio_before': summary['tombstone_ratio_before'],
                'tombstone_ratio_after': summary['tombstone_ratio_after'],
                'disk_level': p_after.get('level'),
                'stats_before': _trigger_payload(stats_before, needs_before),
                'pending': bool(state.get('pending')),
            })
            record_event(store, 'maintain', segments_before=segments_before, segments_after=summary['segments_after'], merge_events=len(events), merge_bytes_written=total_bytes, disk_level=p_after.get('level'))
            return summary
