import os
import time
from .util import atomic_write_json, read_json, append_jsonl, file_lock, store_size, now_iso
from .config import load_config
from .errors import SegmentDError

def pressure_state_path(store):
    return os.path.join(store, 'state', 'pressure.json')

def load_pressure_state(store):
    d = read_json(pressure_state_path(store), None)
    if not isinstance(d, dict):
        d = {'level': 'normal', 'last_transition': None, 'transition_count': 0}
    d.setdefault('level', 'normal')
    d.setdefault('transition_count', 0)
    return d

def disk_used(store):
    return store_size(store)

def disk_limit(cfg):
    try:
        return int(cfg.get('disk_limit_bytes', 0))
    except Exception:
        return 0

def disk_ratio(store, cfg=None):
    if cfg is None:
        cfg = load_config(store)
    lim = disk_limit(cfg)
    if lim <= 0:
        return 0.0
    return float(disk_used(store)) / float(lim)

def update_pressure(store, cfg=None, reason=''):
    cfg = cfg or load_config(store)
    lock = os.path.join(store, 'locks', 'pressure.lock')
    with file_lock(lock):
        state = load_pressure_state(store)
        old = state.get('level', 'normal')
        used = disk_used(store)
        lim = disk_limit(cfg)
        ratio = (float(used) / float(lim)) if lim > 0 else 0.0
        pressure_ratio = float(cfg.get('disk_pressure_ratio', 0.80))
        emergency_ratio = float(cfg.get('disk_emergency_ratio', 0.92))
        recover_ratio = float(cfg.get('disk_recover_ratio', 0.70))
        if old == 'normal':
            if ratio >= emergency_ratio:
                new = 'emergency'
            elif ratio >= pressure_ratio:
                new = 'pressure'
            else:
                new = 'normal'
        elif old == 'pressure':
            if ratio >= emergency_ratio:
                new = 'emergency'
            elif ratio <= recover_ratio:
                new = 'normal'
            else:
                new = 'pressure'
        else:
            if ratio <= recover_ratio:
                new = 'normal'
            else:
                new = 'emergency'
        if new != old:
            state['level'] = new
            state['last_transition'] = now_iso()
            state['last_reason'] = reason
            state['last_ratio'] = ratio
            state['last_used'] = used
            state['last_limit'] = lim
            state['transition_count'] = int(state.get('transition_count', 0)) + 1
            atomic_write_json(pressure_state_path(store), state)
            payload = {
                'ts': now_iso(),
                'epoch': time.time(),
                'from': old,
                'to': new,
                'reason': reason,
                'ratio': ratio,
                'used_bytes': used,
                'limit_bytes': lim,
            }
            append_jsonl(os.path.join(store, 'metrics', 'disk_transitions.jsonl'), payload)
            append_jsonl(os.path.join(store, 'metrics', 'metrics.jsonl'), {
                'event': 'disk_transition', 'ts': now_iso(), 'epoch': time.time(),
                'level': new, 'ratio': ratio, 'used_bytes': used, 'limit_bytes': lim,
            })
        out = dict(state)
        out['ratio'] = ratio
        out['used_bytes'] = used
        out['limit_bytes'] = lim
        return out

def check_write_allowed(store, cfg=None):
    st = update_pressure(store, cfg=cfg, reason='ingest-check')
    if st.get('level') != 'normal':
        raise SegmentDError(
            'DISK_PRESSURE_RETRYABLE',
            'disk pressure state ' + str(st.get('level')) + '; retry after space is reclaimed',
            retryable=True,
            details={
                'level': st.get('level'),
                'ratio': st.get('ratio'),
                'used_bytes': st.get('used_bytes'),
                'limit_bytes': st.get('limit_bytes'),
                'retry_after_ms': 500,
            }
        )
    return st
