import hashlib
import os
import shutil
import uuid

from . import manifest as manifest_mod
from . import tree
from . import util
from .blobstore import BlobStore
from .errors import RestoreError
from .verify import is_snapshot_quarantined, validate_snapshot_objects


def restore_manifest_to_target(repo, manifest_obj, target):
    errors = manifest_mod.validate_structure(manifest_obj)
    if errors:
        raise RestoreError('invalid manifest: %s' % '; '.join(errors))
    if os.path.lexists(target):
        raise RestoreError('target already exists: %s' % target)

    abs_target = os.path.abspath(target)
    parent = os.path.dirname(abs_target)
    base = os.path.basename(abs_target) or 'target'
    os.makedirs(parent, exist_ok=True)
    stage = os.path.join(parent, '.%s.snapkeeper-tmp-%s' % (base, uuid.uuid4().hex))
    os.mkdir(stage)

    store = BlobStore(repo)
    try:
        for entry in manifest_obj.get('files', []):
            rel = entry['path']
            parts = rel.split('/')
            dest = os.path.join(stage, *parts)
            if entry['type'] == 'dir':
                os.makedirs(dest, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            sha = entry['sha256']
            blob_path = store.path(sha)
            if not os.path.isfile(blob_path):
                raise RestoreError('missing blob %s for %s' % (sha, rel))
            h = hashlib.sha256()
            size = 0
            with open(blob_path, 'rb') as inp, open(dest, 'wb') as out:
                while True:
                    chunk = inp.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    h.update(chunk)
                    size += len(chunk)
                out.flush()
            if h.hexdigest() != sha:
                raise RestoreError('blob checksum mismatch for %s' % sha)
            if size != entry.get('size'):
                raise RestoreError('blob size mismatch for %s' % rel)

        actual_entries = tree.scan_tree(stage, None, False)
        expected_files = sorted(
            [
                (e.get('path'), e.get('size'), e.get('sha256'))
                for e in manifest_obj.get('files', [])
                if e.get('type') == 'file'
            ],
            key=lambda x: x[0],
        )
        actual_files = sorted(
            [
                (e.get('path'), e.get('size'), e.get('sha256'))
                for e in actual_entries
                if e.get('type') == 'file'
            ],
            key=lambda x: x[0],
        )
        if expected_files != actual_files:
            raise RestoreError('restored file set or content does not match manifest')

        expected_dirs = tree.expected_empty_dirs(manifest_obj.get('files', []))
        actual_dirs = {e.get('path') for e in actual_entries if e.get('type') == 'dir'}
        if expected_dirs != actual_dirs:
            raise RestoreError('restored directory structure does not match manifest')

        if os.path.lexists(target):
            raise RestoreError('target appeared during restore: %s' % target)
        os.rename(stage, target)
        return target
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def restore_snapshot(repo, job, snapshot_id, target):
    util.validate_job_name(job)
    if (
        not isinstance(snapshot_id, str)
        or not snapshot_id
        or '/' in snapshot_id
        or '\\' in snapshot_id
        or snapshot_id in ('.', '..')
    ):
        raise RestoreError('invalid snapshot id')
    if is_snapshot_quarantined(repo, job, snapshot_id):
        raise RestoreError('snapshot is quarantined and cannot be restored: %s' % snapshot_id)
    snap_path = os.path.join(repo, 'jobs', job, 'snapshots', snapshot_id + '.json')
    if not os.path.isfile(snap_path):
        raise RestoreError('snapshot not found: %s' % snapshot_id)
    try:
        raw = util.read_json(snap_path)
        manifest_obj = manifest_mod.normalize_manifest(
            raw, job_hint=job, snapshot_id_hint=snapshot_id, preserve_extra=True
        )
    except Exception as exc:
        raise RestoreError('cannot read snapshot manifest: %s' % exc)

    errors = manifest_mod.validate_structure(manifest_obj)
    if manifest_obj.get('snapshot_id') != snapshot_id:
        errors.append('snapshot id mismatch')
    if manifest_obj.get('job') != job:
        errors.append('snapshot job mismatch')
    if manifest_obj.get('status') != 'verified':
        errors.append('snapshot is not verified')
    object_errors, _ = validate_snapshot_objects(repo, manifest_obj)
    errors.extend(object_errors)
    if errors:
        raise RestoreError('snapshot verification failed: %s' % '; '.join(errors))
    return restore_manifest_to_target(repo, manifest_obj, target)
