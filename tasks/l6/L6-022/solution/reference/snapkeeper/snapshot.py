import os
import shutil
import uuid

from . import manifest as manifest_mod
from . import restore
from . import tree
from . import util
from .blobstore import BlobStore
from .errors import BackupError, FaultInjected
from .verify import validate_snapshot_objects


def run_backup(repo, source, job, now_value):
    util.validate_job_name(job)
    if not os.path.isdir(source):
        raise BackupError('source directory does not exist: %s' % source)
    util.cleanup_repo_tmp(repo)

    store = BlobStore(repo)
    pre_entries = tree.scan_tree(source, None, False)
    pre_fingerprint = tree.fingerprint_entries(pre_entries)
    fault = os.environ.get('SNAPKEEPER_FAULT')
    snapshot_id = 'snap-%013d-%s' % (int(now_value), uuid.uuid4().hex[:8])

    mid_triggered = False

    def on_file_stored(_rel):
        nonlocal mid_triggered
        if fault == 'mid_snapshot' and not mid_triggered:
            mid_triggered = True
            raise FaultInjected('mid_snapshot')

    entries = tree.scan_tree(source, store, True, on_file_stored=on_file_stored)
    if fault == 'mid_snapshot' and not mid_triggered:
        raise FaultInjected('mid_snapshot')

    if entries != pre_entries:
        raise BackupError('source changed during backup')

    staged_path = os.path.join(repo, 'tmp', 'manifest-' + snapshot_id + '.json')
    manifest_obj = {
        'schema_version': 2,
        'snapshot_id': snapshot_id,
        'job': job,
        'created_at_ms': int(now_value),
        'status': 'pending',
        'source_fingerprint': pre_fingerprint,
        'files': entries,
    }
    structure_errors = manifest_mod.validate_structure(manifest_obj)
    if structure_errors:
        raise BackupError('generated manifest is invalid: %s' % '; '.join(structure_errors))
    util.atomic_write_json(staged_path, manifest_obj)

    if fault == 'after_manifest_before_verify':
        raise FaultInjected('after_manifest_before_verify')

    object_errors, _bad = validate_snapshot_objects(repo, manifest_obj)
    if object_errors:
        raise BackupError('object validation failed: %s' % '; '.join(object_errors))

    restored_target = os.path.join(repo, 'tmp', 'restore-' + snapshot_id)
    try:
        restore.restore_manifest_to_target(repo, manifest_obj, restored_target)
        restored_entries = tree.scan_tree(restored_target, None, False)
        if restored_entries != entries:
            raise BackupError('restore comparison failed')
    finally:
        shutil.rmtree(restored_target, ignore_errors=True)

    post_entries = tree.scan_tree(source, None, False)
    post_fingerprint = tree.fingerprint_entries(post_entries)
    if post_entries != pre_entries or post_fingerprint != pre_fingerprint:
        raise BackupError('source changed during backup')

    manifest_obj['status'] = 'verified'
    manifest_obj['verified_at_ms'] = util.now_ms()
    util.atomic_write_json(staged_path, manifest_obj)

    if fault == 'after_verify_before_promote':
        raise FaultInjected('after_verify_before_promote')

    snap_dir = os.path.join(repo, 'jobs', job, 'snapshots')
    os.makedirs(snap_dir, exist_ok=True)
    final_path = os.path.join(snap_dir, snapshot_id + '.json')
    if os.path.lexists(final_path):
        raise BackupError('snapshot id already exists: %s' % snapshot_id)
    os.replace(staged_path, final_path)
    return manifest_obj
