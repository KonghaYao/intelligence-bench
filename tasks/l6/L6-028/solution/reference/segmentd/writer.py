import os
import sys
import json
import time
import shutil
import uuid
from .util import atomic_write_json, checksum_obj, file_lock, ensure_dir
from .errors import SegmentDError
from .config import ensure_config, schema_v2, extract_fields, validate_fields
from .normalize import tokenize
from .manifest import (
    load_manifest, make_manifest, publish_manifest, next_generation,
    write_lock_path, manifest_segment_ids
)
from .segment import build_segment, write_segment
from .pressure import check_write_allowed, update_pressure
from .gc import gc_store
from .metrics import record_event

ALLOWED_ENVELOPE = {'doc_id', 'id', 'text', 'content', 'body', 'op', 'action', 'deleted', 'fields'}

def read_ops_file(path=None):
    if path and path != '-':
        with open(path, 'r', encoding='utf-8') as f:
            text = f.read()
    else:
        text = sys.stdin.read()
    return parse_ops_text(text)

def _dispatch_json(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ('documents', 'records', 'operations', 'ops', 'docs', 'items', 'batch'):
            if isinstance(data.get(key), list):
                return data.get(key)
        return [data]
    return []

def parse_ops_text(text):
    text = (text or '').strip()
    if not text:
        return []
    try:
        data = json.loads(text)
        return _dispatch_json(data)
    except Exception:
        pass
    ops = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        data = json.loads(line)
        if isinstance(data, list):
            ops.extend(data)
        elif isinstance(data, dict) and isinstance(data.get('operations'), list):
            ops.extend(data.get('operations'))
        else:
            ops.append(data)
    return ops

def normalize_operation(op, seq, schema, cfg):
    if not isinstance(op, dict):
        raise SegmentDError('INVALID_DOCUMENT', 'operation must be an object')
    allowed = set(ALLOWED_ENVELOPE)
    allowed.update(schema.get('fields', {}).keys())
    extra = [k for k in op.keys() if k not in allowed]
    if extra:
        raise SegmentDError('INVALID_FIELD', 'unknown input field(s): ' + ','.join(sorted(extra)), details={'fields': sorted(extra)})
    doc_id = op.get('doc_id')
    if doc_id is None:
        doc_id = op.get('id')
    if doc_id is None or str(doc_id) == '':
        raise SegmentDError('INVALID_DOCUMENT', 'doc_id is required')
    doc_id = str(doc_id)
    if len(doc_id) > int(cfg.get('max_doc_id_length', 256)):
        raise SegmentDError('SCHEMA_LIMIT_EXCEEDED', 'doc_id too long', details={'doc_id_length': len(doc_id)})
    action = str(op.get('op') or op.get('action') or '').lower()
    deleted = bool(op.get('deleted')) or action in ('delete', 'del', 'remove')
    if deleted:
        return {'doc_id': doc_id, 'seq': int(seq), 'deleted': True, 'text': '', 'tokens': [], 'fields': {}}
    if 'text' in op:
        text = op.get('text')
    elif 'content' in op:
        text = op.get('content')
    elif 'body' in op:
        text = op.get('body')
    else:
        text = None
    if not isinstance(text, str):
        raise SegmentDError('INVALID_DOCUMENT', 'text must be a string', details={'doc_id': doc_id})
    fields = extract_fields(op, schema)
    validate_fields(fields, schema, cfg)
    return {
        'doc_id': doc_id,
        'seq': int(seq),
        'deleted': False,
        'text': text,
        'tokens': tokenize(text),
        'fields': fields,
    }

def build_store(store, ops, fmt=2, reset=True):
    if reset and os.path.exists(store):
        shutil.rmtree(store, ignore_errors=True)
    os.makedirs(store, exist_ok=True)
    cfg = ensure_config(store)
    schema = schema_v2()
    records = []
    for idx, op in enumerate(ops):
        rec = normalize_operation(op, idx + 1, schema, cfg)
        records.append(rec)
    commit_seq = len(records)
    if int(fmt) == 1:
        latest = {}
        for rec in records:
            if rec.get('deleted'):
                latest.pop(rec['doc_id'], None)
            else:
                latest[rec['doc_id']] = rec
        documents = {}
        for doc_id in sorted(latest.keys()):
            rec = latest[doc_id]
            documents[doc_id] = {
                'doc_id': doc_id,
                'seq': rec.get('seq'),
                'text': rec.get('text'),
                'tokens': rec.get('tokens'),
                'fields': rec.get('fields', {}),
            }
        data = {
            'format': 1,
            'format_version': 1,
            'schema_version': 1,
            'commit_seq': commit_seq,
            'records': records,
            'documents': documents,
            'created_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        }
        data['checksum'] = checksum_obj(data)
        atomic_write_json(os.path.join(store, 'index.json'), data)
        record_event(store, 'build', format=1, documents=len(documents), records=len(records))
        return {'ok': True, 'format': 1, 'documents': len(documents), 'records': len(records), 'store': store}
    seg_obj = build_segment(records, schema_version=2, min_seq=1 if records else 0, max_seq=len(records))
    meta = write_segment(store, seg_obj)
    m = make_manifest(
        store, generation=1, schema_version=2, schema=schema,
        segments=[meta], commit_seq=commit_seq, previous_generation=None
    )
    publish_manifest(store, m, save_prev=False)
    record_event(store, 'build', format=2, documents=len(set(r['doc_id'] for r in records if not r.get('deleted'))), records=len(records), segments=1)
    try:
        from .maintenance import write_runtime_stats
        write_runtime_stats(store)
    except Exception:
        pass
    return {'ok': True, 'format': 2, 'segments': 1, 'records': len(records), 'generation': 1, 'store': store}

def ingest_store(store, ops):
    cfg = ensure_config(store)
    t0 = time.perf_counter()
    with file_lock(write_lock_path(store)):
        manifest = load_manifest(store, recover=True)
        if manifest is None:
            if os.path.exists(os.path.join(store, 'index.json')):
                raise SegmentDError('NOT_MIGRATED', 'store is v1; run migrate --store <dir> --to 2 first')
            raise SegmentDError('STORE_EMPTY', 'no v2 manifest found')
        cfg = ensure_config(store)
        try:
            check_write_allowed(store, cfg=cfg)
        except SegmentDError as exc:
            record_event(store, 'ingest_rejected', code=exc.code, details=exc.details)
            raise
        schema = manifest.get('schema') or schema_v2()
        base_seq = int(manifest.get('commit_seq', 0))
        records = []
        for idx, op in enumerate(ops):
            records.append(normalize_operation(op, base_seq + idx + 1, schema, cfg))
        if not records:
            return {'ok': True, 'noop': True, 'generation': manifest.get('generation'), 'commit_seq': base_seq}
        seg_obj = build_segment(records, schema_version=manifest.get('schema_version', 2))
        meta = write_segment(store, seg_obj)
        new_segments = list(manifest.get('segments', [])) + [meta]
        commit_seq = base_seq + len(records)
        gen = next_generation(store)
        new_m = make_manifest(
            store, generation=gen, schema_version=manifest.get('schema_version', 2),
            schema=schema, segments=new_segments, commit_seq=commit_seq,
            previous_generation=manifest.get('generation'),
            extra={'parent_checksum': manifest.get('checksum')}
        )
        published = publish_manifest(store, new_m, save_prev=True)
        pst = update_pressure(store, cfg=cfg, reason='ingest-post-commit')
        elapsed = (time.perf_counter() - t0) * 1000.0
        record_event(
            store, 'ingest', commit_latency_ms=round(elapsed, 3),
            generation=published.get('generation'), commit_seq=commit_seq,
            records=len(records), segment_count=len(new_segments),
            disk_level=pst.get('level'), disk_ratio=pst.get('ratio'),
            segment_id=meta.get('id'), segment_bytes=meta.get('bytes')
        )
        result = {
            'ok': True, 'generation': published.get('generation'),
            'commit_seq': commit_seq, 'records': len(records),
            'segments': len(new_segments), 'segment_id': meta.get('id'),
            'bytes': meta.get('bytes'), 'commit_latency_ms': round(elapsed, 3),
        }
    # gc is outside the commit lock; committed snapshot is already visible.
    gc_store(store, take_write_lock=True, clean_expired=True)
    try:
        from .maintenance import write_runtime_stats
        write_runtime_stats(store)
    except Exception:
        pass
    return result
