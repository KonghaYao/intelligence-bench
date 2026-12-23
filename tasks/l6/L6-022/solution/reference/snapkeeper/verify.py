import os
import uuid

from . import manifest as manifest_mod
from . import util
from .blobstore import BlobStore
from .errors import ManifestError


def validate_snapshot_objects(repo, manifest):
    store = BlobStore(repo)
    errors = []
    bad_objects = []
    for entry in manifest.get('files', []):
        if not isinstance(entry, dict) or entry.get('type') != 'file':
            continue
        path = entry.get('path')
        sha = entry.get('sha256')
        if not util.is_sha256(sha):
            continue
        sha = sha.lower()
        result = store.verify_blob(sha, entry.get('size'))
        if not result.get('ok'):
            kind = result.get('kind', 'invalid')
            blob_rel = result.get('blob', 'blobs/%s/%s' % (sha[:2], sha))
            errors.append('%s blob %s (%s) referenced by %s' % (kind, sha, blob_rel, path))
            bad = {
                'path': path,
                'sha256': sha,
                'blob': blob_rel,
                'issue': kind,
            }
            if result.get('actual_sha256') is not None:
                bad['actual_sha256'] = result.get('actual_sha256')
            if result.get('actual_size') is not None:
                bad['actual_size'] = result.get('actual_size')
            bad_objects.append(bad)
    return errors, bad_objects


def quarantine_snapshot(repo, job, manifest_path, snapshot_id, errors, bad_objects, manifest_obj=None):
    qbase = os.path.join(repo, 'quarantine', job)
    os.makedirs(qbase, exist_ok=True)
    safe_id = ''.join(c if c.isalnum() or c in '._-' else '_' for c in snapshot_id)
    if not safe_id:
        safe_id = 'unknown'
    folder = safe_id
    qdir = os.path.join(qbase, folder)
    if os.path.exists(qdir):
        folder = '%s-%d-%s' % (safe_id, util.now_ms(), uuid.uuid4().hex[:6])
        qdir = os.path.join(qbase, folder)
    os.makedirs(qdir, exist_ok=False)
    dest = os.path.join(qdir, 'manifest.json')
    os.replace(manifest_path, dest)
    created = None
    if isinstance(manifest_obj, dict):
        created = manifest_obj.get('created_at_ms')
    record = {
        'job': job,
        'snapshot_id': snapshot_id,
        'created_at_ms': created,
        'quarantined_at_ms': util.now_ms(),
        'reason': '; '.join(str(e) for e in errors),
        'errors': [str(e) for e in errors],
        'objects': bad_objects,
        'source_manifest': os.path.relpath(manifest_path, repo),
    }
    util.atomic_write_json(os.path.join(qdir, 'record.json'), record)
    return record


def list_quarantined(repo, job):
    result = []
    qbase = os.path.join(repo, 'quarantine', job)
    if not os.path.isdir(qbase):
        return result
    for name in sorted(os.listdir(qbase)):
        folder = os.path.join(qbase, name)
        if not os.path.isdir(folder):
            continue
        record_path = os.path.join(folder, 'record.json')
        record = None
        try:
            record = util.read_json(record_path)
        except Exception:
            record = None
        sid = name
        if isinstance(record, dict) and record.get('snapshot_id'):
            sid = record.get('snapshot_id')
        item = {
            'snapshot_id': sid,
            'id': sid,
            'job': job,
            'status': 'quarantined',
            'quarantined': True,
            'created_at_ms': record.get('created_at_ms') if isinstance(record, dict) else None,
            'quarantined_at_ms': record.get('quarantined_at_ms') if isinstance(record, dict) else None,
            'reason': record.get('reason') if isinstance(record, dict) else 'quarantine record missing',
            'errors': record.get('errors') if isinstance(record, dict) else [],
            'objects': record.get('objects') if isinstance(record, dict) else [],
            'evidence_path': os.path.relpath(folder, repo),
        }
        result.append(item)
    return result


def is_snapshot_quarantined(repo, job, snapshot_id):
    for item in list_quarantined(repo, job):
        if item.get('snapshot_id') == snapshot_id:
            return True
    return False


def verify_job(repo, job, repair=False):
    snapdir = os.path.join(repo, 'jobs', job, 'snapshots')
    paths = []
    if os.path.isdir(snapdir):
        paths = [
            os.path.join(snapdir, name)
            for name in sorted(os.listdir(snapdir))
            if name.endswith('.json') and os.path.isfile(os.path.join(snapdir, name))
        ]

    valid = []
    invalid = []
    quarantine_failures = 0

    for path in paths:
        stem = os.path.splitext(os.path.basename(path))[0]
        manifest_obj = None
        errors = []
        bad_objects = []
        try:
            raw = util.read_json(path)
            manifest_obj = manifest_mod.normalize_manifest(
                raw, job_hint=job, snapshot_id_hint=stem, preserve_extra=True
            )
            errors.extend(manifest_mod.validate_structure(manifest_obj))
            if manifest_obj.get('job') != job:
                errors.append('manifest job mismatch: %s' % manifest_obj.get('job'))
            if manifest_obj.get('status') != 'verified':
                errors.append('snapshot status is not verified: %s' % manifest_obj.get('status'))
            object_errors, bad_objects = validate_snapshot_objects(repo, manifest_obj)
            errors.extend(object_errors)
        except Exception as exc:
            errors.append('manifest parse error: %s' % exc)

        if errors:
            item = {
                'snapshot_id': stem,
                'errors': errors,
                'objects': bad_objects,
                'quarantined': False,
            }
            if manifest_obj is not None and manifest_obj.get('snapshot_id'):
                item['snapshot_id'] = manifest_obj.get('snapshot_id')
            if repair:
                try:
                    quarantine_snapshot(
                        repo, job, path, item['snapshot_id'], errors, bad_objects, manifest_obj
                    )
                    item['quarantined'] = True
                except Exception as exc:
                    item['quarantine_error'] = str(exc)
                    quarantine_failures += 1
            invalid.append(item)
        else:
            valid.append({
                'snapshot_id': manifest_obj.get('snapshot_id'),
                'created_at_ms': manifest_obj.get('created_at_ms'),
                'file_count': sum(1 for e in manifest_obj.get('files', []) if e.get('type') == 'file'),
            })

    if repair:
        ok = quarantine_failures == 0 and all(item.get('quarantined') for item in invalid)
    else:
        ok = len(invalid) == 0

    result = {
        'job': job,
        'repo': os.path.abspath(repo),
        'ok': ok,
        'checked': len(paths),
        'valid': valid,
        'invalid': invalid,
        'repaired': sum(1 for item in invalid if item.get('quarantined')) if repair else 0,
        'quarantined': list_quarantined(repo, job),
    }
    return result, ok
