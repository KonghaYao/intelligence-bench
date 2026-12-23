import os
import time
import copy
from .util import atomic_write_json, atomic_write_bytes, read_json, file_lock, checksum_obj, maybe_fault, now_iso
from .config import ensure_config, schema_v2, validate_fields
from .errors import SegmentDError
from .normalize import tokenize
from .manifest import (
    load_manifest, make_manifest, publish_manifest, next_generation,
    manifest_path, prev_manifest_path, read_manifest_file, write_lock_path,
    state_dir, verify_manifest_segments
)
from .segment import build_segment, write_segment, read_segment
from .metrics import record_event

def v1_source_path(store):
    idx = os.path.join(store, 'index.json')
    bak = os.path.join(store, 'v1_backup.json')
    if os.path.exists(idx):
        return idx
    if os.path.exists(bak):
        return bak
    return None

def read_v1_data(path):
    data = read_json(path, None)
    if not isinstance(data, dict):
        raise SegmentDError('V1_CORRUPT', 'v1 index is not a JSON object')
    if data.get('checksum') and data.get('checksum') != checksum_obj(data):
        raise SegmentDError('V1_CORRUPT', 'v1 index checksum mismatch')
    return data

def ensure_v1_backup(store, source_path):
    bak = os.path.join(store, 'v1_backup.json')
    if not os.path.exists(bak):
        with open(source_path, 'rb') as f:
            data = f.read()
        atomic_write_bytes(bak, data)
    return bak

def _v1_raw_records(data):
    raw = data.get('records')
    if isinstance(raw, list):
        return raw
    docs = data.get('documents')
    if isinstance(docs, dict):
        return list(docs.values())
    if isinstance(docs, list):
        return docs
    return []

def v1_active_records(data):
    raw = _v1_raw_records(data)
    latest = {}
    for idx, rec in enumerate(raw):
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
        if cur is None or seq > cur[0] or (seq == cur[0] and idx > cur[1]):
            latest[doc_id] = (seq, idx, rec)
    schema = schema_v2()
    out = []
    for doc_id in sorted(latest.keys()):
        seq, idx, rec = latest[doc_id]
        if rec.get('deleted'):
            continue
        fields_in = rec.get('fields') if isinstance(rec.get('fields'), dict) else {}
        cat = fields_in.get('category', rec.get('category', 'uncategorized'))
        validate_fields({'category': cat}, schema)
        text = rec.get('text')
        if text is None:
            text = ''
        if not isinstance(text, str):
            text = str(text)
        toks = tokenize(text) if text else (list(rec.get('tokens')) if isinstance(rec.get('tokens'), list) else [])
        out.append({
            'doc_id': doc_id,
            'seq': int(seq),
            'deleted': False,
            'text': text,
            'tokens': toks,
            'fields': {'category': cat},
        })
    return out

def migration_state_path(store):
    return os.path.join(state_dir(store), 'migration.json')

def read_migration_state(store):
    data = read_json(migration_state_path(store), None)
    return data if isinstance(data, dict) else None

def migrate_store(store, to_version=2, batch_size=500):
    if int(to_version) != 2:
        raise SegmentDError('UNSUPPORTED_VERSION', 'only migration to version 2 is supported')
    ensure_config(store)
    with file_lock(write_lock_path(store)):
        existing_m = load_manifest(store, recover=True)
        state = read_migration_state(store)
        if existing_m is not None:
            if state is not None and not state.get('complete'):
                state['complete'] = True
                state['manifest_generation'] = existing_m.get('generation')
                state['completed_at'] = state.get('completed_at') or now_iso()
                atomic_write_json(migration_state_path(store), state)
            return {
                'ok': True, 'already_migrated': True,
                'generation': existing_m.get('generation'),
                'segments': len(existing_m.get('segments', [])),
                'resume_count': int((state or {}).get('resume_count', 0)),
            }
        src = v1_source_path(store)
        if src is None:
            raise SegmentDError('NO_V1_INDEX', 'no v1 index or backup found')
        data = read_v1_data(src)
        ensure_v1_backup(store, src)
        v1_checksum = checksum_obj(data)
        active = v1_active_records(data)
        commit_seq = data.get('commit_seq')
        try:
            commit_seq = int(commit_seq)
        except Exception:
            commit_seq = max([r.get('seq', 0) for r in active] or [0])
        if state is not None and state.get('v1_checksum') != v1_checksum:
            raise SegmentDError('MIGRATION_SOURCE_CHANGED', 'v1 source changed since the interrupted migration')
        if state is None:
            state = {
                'version': 2,
                'v1_checksum': v1_checksum,
                'total': len(active),
                'records_done': 0,
                'batches_done': 0,
                'segment_metas': [],
                'segment_ids': [],
                'complete': False,
                'resume_count': 0,
                'attempts': 1,
                'started_at': now_iso(),
            }
            atomic_write_json(migration_state_path(store), state)
        elif not state.get('complete'):
            state['resume_count'] = int(state.get('resume_count', 0)) + 1
            state['attempts'] = int(state.get('attempts', 1)) + 1
            atomic_write_json(migration_state_path(store), state)
        if state.get('complete') and state.get('segment_metas'):
            schema = schema_v2()
            gen = next_generation(store)
            m = make_manifest(
                store, generation=gen, schema_version=2, schema=schema,
                segments=state.get('segment_metas', []), commit_seq=commit_seq,
                previous_generation=None,
                extra={'v1_backup': 'v1_backup.json', 'v1_backup_checksum': v1_checksum}
            )
            publish_manifest(store, m, save_prev=False)
            state['complete'] = True
            state['manifest_generation'] = gen
            state['completed_at'] = now_iso()
            atomic_write_json(migration_state_path(store), state)
            return {'ok': True, 'migrated': True, 'segments': len(m.get('segments', [])), 'records': len(active), 'generation': gen, 'resume_count': int(state.get('resume_count', 0))}
        fixed_created = data.get('created_at') or '2000-01-01T00:00:00Z'
        done = int(state.get('records_done', 0))
        metas = list(state.get('segment_metas', []))
        bs = max(1, int(batch_size))
        while done < len(active):
            batch = active[done:done + bs]
            batch_index = len(metas)
            sid = 'seg-mig-' + v1_checksum[:12] + '-' + ('%06d' % done)
            seg_obj = build_segment(
                batch, schema_version=2, segment_id=sid,
                min_seq=min([r.get('seq', 0) for r in batch] or [0]),
                max_seq=max([r.get('seq', 0) for r in batch] or [0]),
                created_at=fixed_created
            )
            meta = write_segment(store, seg_obj)
            metas.append(meta)
            done += len(batch)
            state['segment_metas'] = metas
            state['segment_ids'] = [m.get('id') for m in metas]
            state['records_done'] = done
            state['batches_done'] = int(state.get('batches_done', 0)) + 1
            atomic_write_json(migration_state_path(store), state)
            maybe_fault('migration', 'migration_backfill', 'backfill')
        schema = schema_v2()
        gen = next_generation(store)
        m = make_manifest(
            store, generation=gen, schema_version=2, schema=schema,
            segments=metas, commit_seq=commit_seq, previous_generation=None,
            extra={'v1_backup': 'v1_backup.json', 'v1_backup_checksum': v1_checksum}
        )
        publish_manifest(store, m, save_prev=False)
        state['complete'] = True
        state['manifest_generation'] = gen
        state['completed_at'] = now_iso()
        atomic_write_json(migration_state_path(store), state)
        record_event(store, 'migrate', from_version=1, to_version=2, records=len(active), segments=len(metas), generation=gen, resume_count=int(state.get('resume_count', 0)))
        return {
            'ok': True, 'migrated': True, 'from': 1, 'to': 2,
            'segments': len(metas), 'records': len(active),
            'generation': gen, 'generation_committed': gen,
            'resume_count': int(state.get('resume_count', 0)),
            'v1_backup': os.path.join(store, 'v1_backup.json'),
        }

def rollback_store(store):
    ensure_config(store)
    with file_lock(write_lock_path(store)):
        prev = None
        try:
            prev = read_manifest_file(prev_manifest_path(store))
        except Exception:
            prev = None
        if prev is not None:
            try:
                verify_manifest_segments(store, prev)
            except Exception:
                prev = None
        if prev is not None:
            current = None
            try:
                current = load_manifest(store, recover=False)
            except Exception:
                current = None
            atomic_write_json(manifest_path(store), prev)
            if current is not None:
                atomic_write_json(prev_manifest_path(store), current)
            record_event(store, 'rollback', mode='v2', generation=prev.get('generation'))
            return {'ok': True, 'mode': 'v2', 'generation': prev.get('generation'), 'segments': len(prev.get('segments', []))}
        has_v1 = os.path.exists(os.path.join(store, 'v1_backup.json')) or os.path.exists(os.path.join(store, 'index.json'))
        current = None
        try:
            current = load_manifest(store, recover=False)
        except Exception:
            current = None
        if has_v1:
            if current is not None:
                atomic_write_json(os.path.join(store, 'manifest.rolledback-v2.json'), current)
            try:
                if os.path.exists(manifest_path(store)):
                    os.unlink(manifest_path(store))
            except Exception:
                pass
            try:
                if os.path.exists(prev_manifest_path(store)):
                    os.unlink(prev_manifest_path(store))
            except Exception:
                pass
            record_event(store, 'rollback', mode='v1', generation=0)
            return {'ok': True, 'mode': 'v1', 'generation': 0}
        raise SegmentDError('NO_ROLLBACK_TARGET', 'no previous complete manifest or v1 index is available')

def schema_add_field(store, name, typ='string', default=None, max_length=None):
    ensure_config(store)
    if not name:
        raise SegmentDError('INVALID_SCHEMA', 'field name is required')
    with file_lock(write_lock_path(store)):
        m = load_manifest(store, recover=True)
        if m is None:
            raise SegmentDError('STORE_EMPTY', 'no v2 manifest found')
        schema = copy.deepcopy(m.get('schema') or schema_v2())
        fields = schema.setdefault('fields', {})
        if name in fields:
            return {'ok': True, 'already_exists': True, 'field': name, 'generation': m.get('generation')}
        fdef = {'type': typ, 'filterable': True}
        if default is not None:
            fdef['default'] = default
        if max_length is not None:
            fdef['max_length'] = int(max_length)
        else:
            fdef['max_length'] = int(ensure_config(store).get('max_field_length', 64))
        fields[name] = fdef
        gen = next_generation(store)
        nm = make_manifest(
            store, generation=gen, schema_version=m.get('schema_version', 2),
            schema=schema, segments=m.get('segments', []),
            commit_seq=m.get('commit_seq', 0), previous_generation=m.get('generation'),
            extra={'parent_checksum': m.get('checksum')}
        )
        publish_manifest(store, nm, save_prev=True)
        record_event(store, 'schema_add_field', field=name, generation=gen)
        return {'ok': True, 'field': name, 'generation': gen, 'schema': schema}

def backfill_field(store, field, batch_size=500):
    ensure_config(store)
    with file_lock(write_lock_path(store)):
        manifest = load_manifest(store, recover=True)
        if manifest is None:
            raise SegmentDError('STORE_EMPTY', 'no v2 manifest found')
        schema = manifest.get('schema') or schema_v2()
        if field not in schema.get('fields', {}):
            raise SegmentDError('INVALID_FIELD', 'field is not in schema: ' + str(field))
        default = schema['fields'][field].get('default')
        sp = os.path.join(state_dir(store), 'backfill-' + field + '.json')
        st = read_json(sp, None)
        if not isinstance(st, dict):
            st = {'field': field, 'processed': [], 'complete': False, 'resume_count': 0, 'updated_segments': 0}
            atomic_write_json(sp, st)
        elif not st.get('complete'):
            st['resume_count'] = int(st.get('resume_count', 0)) + 1
            atomic_write_json(sp, st)
        processed = set(st.get('processed', []))
        manifest_now = manifest
        changed_any = 0
        while True:
            target = None
            for meta in manifest_now.get('segments', []):
                sid = meta.get('id')
                if sid in processed:
                    continue
                obj = read_segment(store, meta)
                missing = False
                for rec in obj.get('records', []):
                    if rec.get('deleted'):
                        continue
                    if field not in (rec.get('fields') or {}):
                        missing = True
                        break
                if missing:
                    target = (meta, obj)
                    break
                processed.add(sid)
            if target is None:
                st['complete'] = True
                st['processed'] = sorted(processed)
                atomic_write_json(sp, st)
                break
            meta, obj = target
            records = []
            for rec in obj.get('records', []):
                r = dict(rec)
                if not r.get('deleted'):
                    f = dict(r.get('fields') or {})
                    if field not in f and default is not None:
                        f[field] = default
                    r['fields'] = f
                records.append(r)
            new_id = 'seg-bf-' + str(field) + '-' + checksum_obj({'old': meta.get('id'), 'field': field, 'checksum': meta.get('checksum')})[:16]
            new_obj = build_segment(records, schema_version=manifest_now.get('schema_version', 2), segment_id=new_id, min_seq=meta.get('min_seq', 0), max_seq=meta.get('max_seq', 0), created_at=meta.get('created_at') or obj.get('created_at'))
            new_meta = write_segment(store, new_obj)
            new_segments = [m for m in manifest_now.get('segments', []) if m.get('id') != meta.get('id')]
            new_segments.append(new_meta)
            new_segments.sort(key=lambda m: (int(m.get('min_seq', 0)), int(m.get('max_seq', 0)), str(m.get('id'))))
            gen = next_generation(store)
            new_m = make_manifest(
                store, generation=gen, schema_version=manifest_now.get('schema_version', 2),
                schema=manifest_now.get('schema') or schema, segments=new_segments,
                commit_seq=manifest_now.get('commit_seq', 0),
                previous_generation=manifest_now.get('generation'),
                extra={'parent_checksum': manifest_now.get('checksum')}
            )
            manifest_now = publish_manifest(store, new_m, save_prev=True)
            processed.add(meta.get('id'))
            processed.add(new_meta.get('id'))
            st['processed'] = sorted(processed)
            st['updated_segments'] = int(st.get('updated_segments', 0)) + 1
            st['complete'] = False
            atomic_write_json(sp, st)
            changed_any += 1
            maybe_fault('backfill', 'backfill_resume')
            if changed_any >= max(1, int(batch_size)):
                break
        record_event(store, 'backfill', field=field, updated_segments=changed_any, complete=bool(st.get('complete')), resume_count=int(st.get('resume_count', 0)))
        return {'ok': True, 'field': field, 'updated_segments': changed_any, 'complete': bool(st.get('complete')), 'resume_count': int(st.get('resume_count', 0))}

def verify_store(store, v1_only=False):
    if v1_only:
        p = os.path.join(store, 'v1_backup.json')
        if not os.path.exists(p):
            p = os.path.join(store, 'index.json')
        if not os.path.exists(p):
            raise SegmentDError('V1_MISSING', 'no v1 backup or index found')
        data = read_v1_data(p)
        docs = data.get('documents') if isinstance(data.get('documents'), dict) else {}
        return {'ok': True, 'mode': 'v1', 'documents': len(docs), 'records': len(_v1_raw_records(data)), 'checksum': data.get('checksum')}
    m = load_manifest(store, recover=True)
    if m is None:
        p = os.path.join(store, 'v1_backup.json')
        if not os.path.exists(p):
            p = os.path.join(store, 'index.json')
        if os.path.exists(p):
            data = read_v1_data(p)
            return {'ok': True, 'mode': 'v1', 'documents': len(data.get('documents', {}) or {}), 'records': len(_v1_raw_records(data))}
        raise SegmentDError('STORE_EMPTY', 'no manifest or v1 index found')

    latest = {}
    for meta in m.get('segments', []):
        obj = read_segment(store, meta)
        for rec in obj.get('records', []):
            doc_id = str(rec.get('doc_id'))
            seq = int(rec.get('seq', 0))
            cur = latest.get(doc_id)
            if cur is None or seq > cur[0]:
                latest[doc_id] = (seq, rec)
    alive = sum(1 for v in latest.values() if not v[1].get('deleted'))
    return {
        'ok': True, 'mode': 'v2', 'generation': m.get('generation'),
        'segments': len(m.get('segments', [])), 'active_documents': alive,
        'commit_seq': m.get('commit_seq'), 'checksum': m.get('checksum'),
    }
