import os

from . import manifest as manifest_mod
from . import util
from .errors import MigrationError


def migrate_repo(repo):
    if not os.path.isdir(repo):
        raise MigrationError('repository does not exist: %s' % repo)
    util.cleanup_repo_tmp(repo)
    os.makedirs(os.path.join(repo, 'blobs'), exist_ok=True)
    os.makedirs(os.path.join(repo, 'jobs'), exist_ok=True)
    os.makedirs(os.path.join(repo, 'quarantine'), exist_ok=True)
    os.makedirs(os.path.join(repo, 'tmp'), exist_ok=True)

    changed = 0
    snapshot_ids = []
    jobs_dir = os.path.join(repo, 'jobs')
    for job in sorted(os.listdir(jobs_dir)):
        snapdir = os.path.join(jobs_dir, job, 'snapshots')
        if not os.path.isdir(snapdir):
            continue
        for name in sorted(os.listdir(snapdir)):
            if not name.endswith('.json'):
                continue
            path = os.path.join(snapdir, name)
            if not os.path.isfile(path):
                continue
            stem = os.path.splitext(name)[0]
            try:
                raw = util.read_json(path)
                migrated = manifest_mod.normalize_manifest(
                    raw, job_hint=job, snapshot_id_hint=stem, preserve_extra=True
                )
            except Exception as exc:
                raise MigrationError('cannot migrate manifest %s: %s' % (name, exc))
            migrated['schema_version'] = 2
            if migrated.get('status') is None:
                migrated['status'] = 'verified'
            snapshot_ids.append(migrated.get('snapshot_id', stem))
            if util.write_json_if_changed(path, migrated):
                changed += 1

    repo_meta_path = os.path.join(repo, 'repo.json')
    meta = {}
    if os.path.isfile(repo_meta_path):
        try:
            meta = util.read_json(repo_meta_path)
            if not isinstance(meta, dict):
                meta = {}
        except Exception:
            meta = {}
    meta['schema_version'] = 2
    if 'version' in meta:
        meta['version'] = 2
    util.write_json_if_changed(repo_meta_path, meta)

    return {
        'repo': os.path.abspath(repo),
        'schema_version': 2,
        'migrated_manifests': changed,
        'snapshot_ids': sorted(snapshot_ids),
    }
