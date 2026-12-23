import os
import json
import signal
import uuid
from .util import canonical_json_bytes, checksum_obj, atomic_write_json, atomic_write_bytes, ensure_dir, now_iso, read_json, safe_unlink
from .manifest import segments_dir
from .errors import SegmentDError

def build_segment(records, schema_version=2, segment_id=None, min_seq=None, max_seq=None, created_at=None):
    sid = segment_id or ('seg-' + uuid.uuid4().hex[:16])
    recs = []
    for rec in records:
        r = dict(rec)
        r['doc_id'] = str(r.get('doc_id'))
        r['seq'] = int(r.get('seq', 0))
        r['deleted'] = bool(r.get('deleted', False))
        if not isinstance(r.get('tokens'), list):
            r['tokens'] = []
        if not isinstance(r.get('fields'), dict):
            r['fields'] = {}
        if 'text' not in r or r.get('text') is None:
            r['text'] = ''
        recs.append(r)
    recs.sort(key=lambda x: (x.get('seq', 0), x.get('doc_id', ''), 1 if x.get('deleted') else 0))
    if recs:
        if min_seq is None:
            min_seq = min(r['seq'] for r in recs)
        if max_seq is None:
            max_seq = max(r['seq'] for r in recs)
    else:
        min_seq = int(min_seq or 0)
        max_seq = int(max_seq or 0)
    inv = {}
    for r in recs:
        if r.get('deleted'):
            continue
        for tok in sorted(set(r.get('tokens') or [])):
            inv.setdefault(tok, set()).add(r['doc_id'])
    inverted = {k: sorted(v) for k, v in sorted(inv.items())}
    tombstones = sorted(set(r['doc_id'] for r in recs if r.get('deleted')))
    obj = {
        'format_version': 2,
        'segment_id': sid,
        'schema_version': int(schema_version),
        'created_at': created_at or now_iso(),
        'min_seq': int(min_seq),
        'max_seq': int(max_seq),
        'records': recs,
        'inverted': inverted,
        'tombstones': tombstones,
    }
    obj['checksum'] = checksum_obj(obj)
    return obj

def segment_meta_from_obj(obj, size_bytes):
    records = obj.get('records', [])
    nondeleted = set()
    deleted_records = 0
    for r in records:
        if r.get('deleted'):
            deleted_records += 1
        else:
            nondeleted.add(r.get('doc_id'))
    return {
        'id': obj.get('segment_id'),
        'file': 'segments/' + str(obj.get('segment_id')) + '.json',
        'checksum': obj.get('checksum'),
        'schema_version': obj.get('schema_version', 2),
        'min_seq': obj.get('min_seq', 0),
        'max_seq': obj.get('max_seq', 0),
        'record_count': len(records),
        'tombstone_count': deleted_records,
        'doc_count': len(nondeleted),
        'bytes': int(size_bytes),
        'created_at': obj.get('created_at'),
    }

def write_segment(store, seg_obj):
    d = segments_dir(store)
    ensure_dir(d)
    sid = seg_obj.get('segment_id')
    if not sid:
        raise SegmentDError('INVALID_SEGMENT', 'segment_id missing')
    final = os.path.join(d, str(sid) + '.json')
    if os.path.exists(final):
        existing = read_json(final, None)
        if not isinstance(existing, dict) or existing.get('checksum') != seg_obj.get('checksum'):
            raise SegmentDError('SEGMENT_CORRUPT', 'existing deterministic segment differs: ' + str(sid))
        try:
            size = os.path.getsize(final)
        except Exception:
            size = len(canonical_json_bytes(existing))
        return segment_meta_from_obj(existing, size)
    data = canonical_json_bytes(seg_obj)
    fp = os.environ.get('SEGMENTD_FAULT_POINT')
    if fp in ('segment_write', 'segment', 'segment_half'):
        tmp = os.path.join(d, '.tmp-' + str(sid) + '-' + str(os.getpid()) + '.json')
        with open(tmp, 'wb') as f:
            f.write(data[:max(1, len(data) // 2)])
            f.flush()
            os.fsync(f.fileno())
        os.kill(os.getpid(), signal.SIGKILL)
    atomic_write_bytes(final, data)
    return segment_meta_from_obj(seg_obj, len(data))

def read_segment(store, meta):
    if isinstance(meta, str):
        rel = 'segments/' + meta + '.json' if not meta.startswith('segments/') else meta
        expected = None
    else:
        rel = meta.get('file') or ('segments/' + str(meta.get('id')) + '.json')
        expected = meta.get('checksum')
    path = rel if os.path.isabs(rel) else os.path.join(store, rel)
    if not os.path.exists(path):
        raise SegmentDError('SEGMENT_MISSING', 'segment file missing: ' + str(rel))
    try:
        with open(path, 'r', encoding='utf-8') as f:
            obj = json.load(f)
    except Exception as exc:
        raise SegmentDError('SEGMENT_CORRUPT', 'segment JSON parse failed: ' + str(rel), details={'error': str(exc)})
    if not isinstance(obj, dict) or obj.get('format_version') != 2:
        raise SegmentDError('SEGMENT_CORRUPT', 'invalid segment format: ' + str(rel))
    if obj.get('checksum') != checksum_obj(obj):
        raise SegmentDError('SEGMENT_CORRUPT', 'segment checksum mismatch: ' + str(rel))
    if expected and obj.get('checksum') != expected:
        raise SegmentDError('SEGMENT_CORRUPT', 'segment checksum does not match manifest: ' + str(rel))
    return obj
