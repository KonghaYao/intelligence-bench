import os
import time
from .util import file_lock, checksum_obj, read_json
from .errors import SegmentDError
from .normalize import tokenize
from .config import schema_v2, effective_fields
from .manifest import load_manifest, manifest_for_generation, manifest_segment_ids
from .segment import read_segment
from .leases import Lease, gc_guard_path
from .metrics import record_event

def v1_paths(store):
    return [os.path.join(store, 'index.json'), os.path.join(store, 'v1_backup.json')]

def load_v1_data(store):
    for p in v1_paths(store):
        if os.path.exists(p):
            data = read_json(p, None)
            if not isinstance(data, dict):
                raise SegmentDError('V1_CORRUPT', 'v1 index is not an object: ' + p)
            if data.get('checksum') and data.get('checksum') != checksum_obj(data):
                raise SegmentDError('V1_CORRUPT', 'v1 index checksum mismatch: ' + p)
            return data
    return None

def load_snapshot(store, generation=None):
    if generation is not None:
        generation = int(generation)
        if generation == 0:
            v1 = load_v1_data(store)
            if v1 is None:
                raise SegmentDError('SNAPSHOT_NOT_FOUND', 'v1 snapshot is unavailable')
            return 'v1', v1
        m = manifest_for_generation(store, generation)
        if m is None:
            raise SegmentDError('SNAPSHOT_NOT_FOUND', 'manifest generation not found', details={'generation': generation})
        return 'v2', m
    m = load_manifest(store, recover=True)
    if m is not None:
        return 'v2', m
    v1 = load_v1_data(store)
    if v1 is not None:
        return 'v1', v1
    raise SegmentDError('STORE_EMPTY', 'no manifest or v1 index found')

def acquire_snapshot(store, generation=None, ttl=None):
    with file_lock(gc_guard_path(store), shared=True):
        mode, snap = load_snapshot(store, generation=generation)
        lease = None
        if mode == 'v2':
            lease = Lease(store, snap.get('generation', 0), manifest_segment_ids(snap), ttl=ttl)
            lease.acquire()
        return mode, snap, lease

def _filter_match(actual, expected, fdef):
    if actual is None:
        return False
    typ = fdef.get('type', 'string')
    if typ == 'integer':
        try:
            return int(actual) == int(expected)
        except Exception:
            return False
    if typ == 'boolean':
        s = str(expected).lower()
        if s in ('true', '1', 'yes'):
            want = True
        elif s in ('false', '0', 'no'):
            want = False
        else:
            return False
        return bool(actual) == want
    return actual == expected

def _v1_records(data):
    raw = data.get('records')
    if isinstance(raw, list):
        return raw
    docs = data.get('documents')
    if isinstance(docs, dict):
        return list(docs.values())
    if isinstance(docs, list):
        return docs
    return []

def query_snapshot(store, mode, snap, query, filters=None, limit=None):
    filters = list(filters or [])
    qtokens = tokenize(query or '')
    if mode == 'v1':
        schema = schema_v2()
        raw_records = _v1_records(snap)
    else:
        schema = snap.get('schema') or schema_v2()
        raw_records = None
    defs = schema.get('fields', {})
    for key, val in filters:
        if key not in defs:
            raise SegmentDError('INVALID_FIELD', 'unknown filter field: ' + str(key), details={'field': key})
    latest = {}
    if mode == 'v1':
        for idx, rec in enumerate(raw_records):
            if not isinstance(rec, dict):
                continue
            doc_id = rec.get('doc_id') or rec.get('id')
            if doc_id is None:
                continue
            doc_id = str(doc_id)
            try:
                seq = int(rec.get('seq', idx + 1))
            except Exception:
                seq = idx + 1
            cur = latest.get(doc_id)
            if cur is None or seq >= cur[0]:
                latest[doc_id] = (seq, rec)
    else:
        for meta in snap.get('segments', []):
            obj = read_segment(store, meta)
            for rec in obj.get('records', []):
                doc_id = str(rec.get('doc_id'))
                seq = int(rec.get('seq', 0))
                cur = latest.get(doc_id)
                if cur is None or seq > cur[0]:
                    latest[doc_id] = (seq, rec)
    matches = []
    for doc_id in sorted(latest.keys()):
        seq, rec = latest[doc_id]
        if rec.get('deleted'):
            continue
        toks = rec.get('tokens')
        if not isinstance(toks, list):
            toks = tokenize(rec.get('text', ''))
        if qtokens:
            tset = set(toks)
            ok = True
            for t in qtokens:
                if t not in tset:
                    ok = False
                    break
            if not ok:
                continue
        stored = rec.get('fields') if isinstance(rec.get('fields'), dict) else {}
        if 'category' not in stored and 'category' in rec:
            stored = dict(stored)
            stored['category'] = rec.get('category')
        eff = effective_fields(stored, schema)
        ok = True
        for key, val in filters:
            fdef = defs.get(key, {})
            if not _filter_match(eff.get(key), val, fdef):
                ok = False
                break
        if not ok:
            continue
        matches.append((doc_id, eff))
    matched_count = len(matches)
    if limit is not None and int(limit) > 0:
        matches = matches[:int(limit)]
    doc_ids = [m[0] for m in matches]
    documents = [{'doc_id': m[0], 'fields': m[1]} for m in matches]
    return {
        'doc_ids': doc_ids,
        'documents': documents,
        'matched_count': matched_count,
        'query_tokens': qtokens,
    }
