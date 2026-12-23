import os

from . import manifest as manifest_mod
from . import util
from .blobstore import BlobStore
from .errors import PruneError


def _collect_refs(manifest_obj, refs):
    for entry in manifest_obj.get('files', []):
        if isinstance(entry, dict) and entry.get('type') == 'file':
            sha = entry.get('sha256')
            if isinstance(sha, str):
                refs.add(sha.lower())


def prune_job(repo, job, keep):
    util.validate_job_name(job)
    if keep < 0:
        raise PruneError('keep must be non-negative')
    snapdir = os.path.join(repo, 'jobs', job, 'snapshots')
    manifests = []
    if os.path.isdir(snapdir):
        for name in sorted(os.listdir(snapdir)):
            if not name.endswith('.json'):
                continue
            path = os.path.join(snapdir, name)
            if not os.path.isfile(path):
                continue
            stem = os.path.splitext(name)[0]
            try:
                raw = util.read_json(path)
                m = manifest_mod.normalize_manifest(
                    raw, job_hint=job, snapshot_id_hint=stem, preserve_extra=True
                )
            except Exception as exc:
                raise PruneError('cannot read snapshot manifest %s: %s' % (name, exc))
            errors = manifest_mod.validate_structure(m)
            if errors:
                raise PruneError('invalid verified snapshot %s: %s' % (stem, '; '.join(errors)))
            manifests.append((m, path))

    manifests.sort(key=lambda pair: (pair[0].get('created_at_ms', 0), pair[0].get('snapshot_id', '')))
    keep_count = max(1, keep) if manifests else 0
    if keep_count and len(manifests) > keep_count:
        to_remove = manifests[:-keep_count]
        remaining = manifests[-keep_count:]
    else:
        to_remove = []
        remaining = manifests

    removed_ids = []
    for m, path in to_remove:
        os.unlink(path)
        removed_ids.append(m.get('snapshot_id'))

    refs = set()
    for m, _path in remaining:
        _collect_refs(m, refs)

    gc_safe = True
    qbase = os.path.join(repo, 'quarantine', job)
    if os.path.isdir(qbase):
        for name in sorted(os.listdir(qbase)):
            folder = os.path.join(qbase, name)
            if not os.path.isdir(folder):
                continue
            manifest_path = os.path.join(folder, 'manifest.json')
            if not os.path.isfile(manifest_path):
                gc_safe = False
                continue
            try:
                raw = util.read_json(manifest_path)
                qm = manifest_mod.normalize_manifest(
                    raw, job_hint=job, snapshot_id_hint=name, preserve_extra=True
                )
                qerrors = manifest_mod.validate_structure(qm)
                if qerrors:
                    gc_safe = False
                    continue
                _collect_refs(qm, refs)
            except Exception:
                gc_safe = False

    deleted_blobs = 0
    if gc_safe:
        store = BlobStore(repo)
        for path, name in store.iter_blobs():
            if name in refs:
                continue
            if util.is_sha256(name):
                os.unlink(path)
                deleted_blobs += 1

    return {
        'job': job,
        'repo': os.path.abspath(repo),
        'keep': keep,
        'removed': removed_ids,
        'kept': [m.get('snapshot_id') for m, _p in remaining],
        'gc_safe': gc_safe,
        'deleted_blobs': deleted_blobs,
        'quarantine_preserved': True,
    }
