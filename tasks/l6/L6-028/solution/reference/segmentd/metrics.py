import os
import time
from .util import append_jsonl, read_jsonl, now_iso, p99

def metrics_dir(store):
    return os.path.join(store, 'metrics')

def metrics_path(store):
    return os.path.join(metrics_dir(store), 'metrics.jsonl')

def merge_events_path(store):
    return os.path.join(metrics_dir(store), 'merge_events.jsonl')

def decisions_path(store):
    return os.path.join(metrics_dir(store), 'decisions.jsonl')

def disk_transitions_path(store):
    return os.path.join(metrics_dir(store), 'disk_transitions.jsonl')

def gc_path(store):
    return os.path.join(metrics_dir(store), 'gc.jsonl')

def leases_reclaimed_path(store):
    return os.path.join(metrics_dir(store), 'leases_reclaimed.jsonl')

def record_event(store, event, **fields):
    payload = {'event': event, 'ts': now_iso(), 'epoch': time.time()}
    payload.update(fields)
    append_jsonl(metrics_path(store), payload)
    return payload

def record_merge_event(store, payload):
    data = {'ts': now_iso(), 'epoch': time.time()}
    data.update(payload)
    append_jsonl(merge_events_path(store), data)
    return data

def record_decision(store, payload):
    data = {'ts': now_iso(), 'epoch': time.time()}
    data.update(payload)
    append_jsonl(decisions_path(store), data)
    return data

def record_gc(store, payload):
    data = {'ts': now_iso(), 'epoch': time.time()}
    data.update(payload)
    append_jsonl(gc_path(store), data)
    return data

def read_events(store, event=None):
    rows = read_jsonl(metrics_path(store))
    if event is not None:
        rows = [r for r in rows if r.get('event') == event]
    return rows

def query_overview(store):
    rows = read_events(store, 'query')
    latencies = []
    errors = 0
    generations = set()
    for row in rows:
        if row.get('generation') is not None:
            generations.add(row.get('generation'))
        if row.get('error'):
            errors += 1
        else:
            try:
                latencies.append(float(row.get('latency_ms', 0.0)))
            except Exception:
                pass
    return {
        'queries': len(rows),
        'errors': errors,
        'generations': generations,
        'p99_ms': p99(latencies[-1000:]),
    }

def recent_merge_bytes(store, window_seconds=300):
    cutoff = time.time() - float(window_seconds)
    total = 0
    for row in read_jsonl(merge_events_path(store)):
        try:
            if float(row.get('epoch', 0)) >= cutoff:
                total += int(row.get('bytes_written', 0))
        except Exception:
            pass
    return total

def merge_summary(store):
    rows = read_jsonl(merge_events_path(store))
    total = 0
    for row in rows:
        try:
            total += int(row.get('bytes_written', 0))
        except Exception:
            pass
    return len(rows), total

def disk_transition_count(store):
    return len(read_jsonl(disk_transitions_path(store)))

def p99_from_store(store, window=1000):
    rows = read_events(store, 'query')
    vals = []
    for row in rows[-int(window):]:
        if row.get('error'):
            continue
        try:
            vals.append(float(row.get('latency_ms', 0.0)))
        except Exception:
            pass
    return p99(vals)
