import argparse
import json
import os
import sys

from . import manifest as manifest_mod
from . import migrate as migrate_mod
from . import prune as prune_mod
from . import restore as restore_mod
from . import snapshot as snapshot_mod
from . import util
from . import verify as verify_mod
from .config import resolve_config
from .errors import FaultInjected, LockError, SnapkeeperError
from .lock import RepoLock


def _print_json(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + '\n')


def _list_job(repo, job):
    util.validate_job_name(job)
    snapdir = os.path.join(repo, 'jobs', job, 'snapshots')
    verified = []
    if os.path.isdir(snapdir):
        for name in sorted(os.listdir(snapdir)):
            if not name.endswith('.json'):
                continue
            path = os.path.join(snapdir, name)
            if not os.path.isfile(path):
                continue
            stem = os.path.splitext(name)[0]
            item = {
                'snapshot_id': stem,
                'id': stem,
                'job': job,
                'status': 'verified',
                'created_at_ms': None,
                'files': [],
            }
            try:
                raw = util.read_json(path)
                m = manifest_mod.normalize_manifest(
                    raw, job_hint=job, snapshot_id_hint=stem, preserve_extra=True
                )
                if m.get('status') != 'verified':
                    continue
                sid = m.get('snapshot_id', stem)
                item.update({
                    'snapshot_id': sid,
                    'id': sid,
                    'created_at_ms': m.get('created_at_ms'),
                    'created_at': m.get('created_at_ms'),
                    'files': m.get('files', []),
                    'file_count': sum(1 for e in m.get('files', []) if e.get('type') == 'file'),
                    'directory_count': sum(1 for e in m.get('files', []) if e.get('type') == 'dir'),
                })
            except Exception as exc:
                item['error'] = str(exc)
            verified.append(item)

    verified.sort(key=lambda x: (x.get('created_at_ms') or 0, x.get('snapshot_id') or ''))
    quarantined = verify_mod.list_quarantined(repo, job)
    quarantined.sort(key=lambda x: (x.get('created_at_ms') or 0, x.get('snapshot_id') or ''))
    combined = list(verified) + list(quarantined)
    combined.sort(key=lambda x: (x.get('created_at_ms') or 0, x.get('status') or '', x.get('snapshot_id') or ''))
    result = {
        'repo': os.path.abspath(repo),
        'job': job,
        'ok': True,
        'verified': verified,
        'quarantined': quarantined,
        'snapshots': combined,
        'counts': {
            'verified': len(verified),
            'quarantined': len(quarantined),
        },
        'latest_verified': verified[-1].get('snapshot_id') if verified else None,
    }
    return result


def _build_parser():
    parser = argparse.ArgumentParser(prog='snapkeeper')
    sub = parser.add_subparsers(dest='command', required=True)

    p_backup = sub.add_parser('backup')
    p_backup.add_argument('--config', required=True)
    p_backup.add_argument('--job', required=True)
    p_backup.add_argument('--now', type=int, default=None)

    p_list = sub.add_parser('list')
    p_list.add_argument('--repo', required=True)
    p_list.add_argument('--job', required=True)
    p_list.add_argument('--json', action='store_true')

    p_verify = sub.add_parser('verify')
    p_verify.add_argument('--repo', required=True)
    p_verify.add_argument('--job', required=True)
    p_verify.add_argument('--repair', action='store_true')
    p_verify.add_argument('--json', action='store_true')

    p_restore = sub.add_parser('restore')
    p_restore.add_argument('--repo', required=True)
    p_restore.add_argument('--job', required=True)
    p_restore.add_argument('--snapshot', required=True)
    p_restore.add_argument('--target', required=True)

    p_prune = sub.add_parser('prune')
    p_prune.add_argument('--repo', required=True)
    p_prune.add_argument('--job', required=True)
    p_prune.add_argument('--keep', type=int, required=True)

    p_migrate = sub.add_parser('migrate')
    p_migrate.add_argument('--repo', required=True)
    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == 'backup':
            cfg = resolve_config(args.config, args.job)
            repo = cfg['repo']
            source = cfg['source']
            now_value = args.now if args.now is not None else util.now_ms()
            if not os.path.exists(repo):
                os.makedirs(repo, exist_ok=True)
            with RepoLock(repo):
                util.ensure_repo(repo)
                result = snapshot_mod.run_backup(repo, source, args.job, now_value)
            _print_json({
                'snapshot_id': result.get('snapshot_id'),
                'job': result.get('job'),
                'created_at_ms': result.get('created_at_ms'),
                'status': result.get('status'),
            })
            return 0

        if args.command == 'list':
            if not os.path.isdir(args.repo):
                raise SnapkeeperError('repository does not exist: %s' % args.repo)
            result = _list_job(args.repo, args.job)
            if args.json:
                _print_json(result)
            else:
                for item in result['snapshots']:
                    sys.stdout.write('%s %s\n' % (item.get('status'), item.get('snapshot_id')))
            return 0

        if args.command == 'verify':
            if not os.path.isdir(args.repo):
                raise SnapkeeperError('repository does not exist: %s' % args.repo)
            if args.repair:
                with RepoLock(args.repo):
                    util.cleanup_repo_tmp(args.repo)
                    result, ok = verify_mod.verify_job(args.repo, args.job, repair=True)
            else:
                result, ok = verify_mod.verify_job(args.repo, args.job, repair=False)
            if args.json:
                _print_json(result)
            else:
                sys.stdout.write('ok=%s checked=%s invalid=%s\n' % (ok, result['checked'], len(result['invalid'])))
            return 0 if ok else 1

        if args.command == 'restore':
            restore_mod.restore_snapshot(args.repo, args.job, args.snapshot, args.target)
            _print_json({'ok': True, 'target': os.path.abspath(args.target)})
            return 0

        if args.command == 'prune':
            if not os.path.isdir(args.repo):
                raise SnapkeeperError('repository does not exist: %s' % args.repo)
            with RepoLock(args.repo):
                util.cleanup_repo_tmp(args.repo)
                result = prune_mod.prune_job(args.repo, args.job, args.keep)
            _print_json(result)
            return 0

        if args.command == 'migrate':
            if not os.path.isdir(args.repo):
                raise SnapkeeperError('repository does not exist: %s' % args.repo)
            with RepoLock(args.repo):
                result = migrate_mod.migrate_repo(args.repo)
            _print_json(result)
            return 0
    except FaultInjected as exc:
        sys.stderr.write('fault injected: %s\n' % exc)
        return 75
    except LockError as exc:
        sys.stderr.write('lock error: %s\n' % exc)
        return 3
    except (SnapkeeperError, ValueError, OSError) as exc:
        sys.stderr.write('error: %s\n' % exc)
        return 1
    return 1
