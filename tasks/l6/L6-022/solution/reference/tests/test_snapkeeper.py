import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run_cli(*args, env=None):
    full_env = os.environ.copy()
    full_env['PYTHONPATH'] = ROOT
    if env:
        full_env.update(env)
    return subprocess.run(
        [sys.executable, '-m', 'snapkeeper'] + list(args),
        cwd=ROOT,
        env=full_env,
        text=True,
        capture_output=True,
    )


def write_config(path, repo, source, job='demo'):
    with open(path, 'w', encoding='utf-8') as f:
        json.dump({'repo': repo, 'jobs': {job: {'source': source}}}, f)


def tree_state(root):
    result = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        filenames.sort()
        rel_dir = os.path.relpath(dirpath, root)
        if rel_dir != '.' and not dirnames and not filenames:
            result[rel_dir + '/'] = None
        for name in filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root)
            with open(full, 'rb') as fh:
                data = fh.read()
            import hashlib
            result[rel] = hashlib.sha256(data).hexdigest()
    return result


class SnapkeeperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='snapkeeper-test-')
        self.repo = os.path.join(self.tmp, 'repo')
        self.src = os.path.join(self.tmp, 'src')
        self.cfg = os.path.join(self.tmp, 'config.json')
        os.makedirs(os.path.join(self.src, 'nested'))
        os.makedirs(os.path.join(self.src, 'empty-dir'))
        with open(os.path.join(self.src, 'nested', 'text.txt'), 'w', encoding='utf-8') as f:
            f.write('hello')
        open(os.path.join(self.src, 'zero.bin'), 'wb').close()
        with open(os.path.join(self.src, 'nested', 'blob.bin'), 'wb') as f:
            f.write(bytes(range(256)))
        write_config(self.cfg, self.repo, self.src)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def backup(self, now=None, env=None):
        args = ['backup', '--config', self.cfg, '--job', 'demo']
        if now is not None:
            args += ['--now', str(now)]
        return run_cli(*args, env=env)

    def list_json(self):
        p = run_cli('list', '--repo', self.repo, '--job', 'demo', '--json')
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_backup_restore_and_faults(self):
        self.assertEqual(self.backup(1000).returncode, 0)
        data = self.list_json()
        self.assertEqual(len(data['verified']), 1)
        snap1 = data['verified'][0]['snapshot_id']
        target1 = os.path.join(self.tmp, 'restore1')
        p = run_cli('restore', '--repo', self.repo, '--job', 'demo', '--snapshot', snap1, '--target', target1)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(tree_state(self.src), tree_state(target1))

        for fault in ('mid_snapshot', 'after_manifest_before_verify', 'after_verify_before_promote'):
            p = self.backup(2000, env={'SNAPKEEPER_FAULT': fault})
            self.assertNotEqual(p.returncode, 0)
            data = self.list_json()
            self.assertEqual(len(data['verified']), 1)
        self.assertEqual(self.backup(3000).returncode, 0)
        self.assertGreaterEqual(len(self.list_json()['verified']), 2)

    def test_lock_conflict(self):
        with open(os.path.join(self.repo, 'repo.lock'), 'w', encoding='utf-8') as f:
            json.dump({'pid': 99999999, 'heartbeat_at_ms': 1}, f)
        p = self.backup(1000)
        self.assertEqual(p.returncode, 0, p.stderr)
        live = {'pid': os.getpid(), 'heartbeat_at_ms': int(time.time() * 1000)}
        with open(os.path.join(self.repo, 'repo.lock'), 'w', encoding='utf-8') as f:
            json.dump(live, f)
        self.assertNotEqual(self.backup(2000).returncode, 0)
        self.assertNotEqual(run_cli('prune', '--repo', self.repo, '--job', 'demo', '--keep', '1').returncode, 0)
        self.assertNotEqual(
            run_cli('verify', '--repo', self.repo, '--job', 'demo', '--repair', '--json').returncode,
            0,
        )

    def test_quarantine_and_prune(self):
        contents = []
        for i in range(3):
            with open(os.path.join(self.src, 'nested', 'text.txt'), 'w', encoding='utf-8') as f:
                f.write('version-%d' % i)
            self.assertEqual(self.backup(1000 + i).returncode, 0)
            contents.append(i)
        data = self.list_json()
        self.assertEqual(len(data['verified']), 3)
        third = data['verified'][-1]
        second = data['verified'][1]
        blob_entry = next(e for e in third['files'] if e['type'] == 'file' and e['path'].endswith('text.txt'))
        sha = blob_entry['sha256']
        blob_path = os.path.join(self.repo, 'blobs', sha[:2], sha)
        with open(blob_path, 'wb') as f:
            f.write(b'corrupted')
        p = run_cli('verify', '--repo', self.repo, '--job', 'demo', '--json')
        self.assertNotEqual(p.returncode, 0)
        result = json.loads(p.stdout)
        self.assertTrue(result['invalid'])
        p = run_cli('verify', '--repo', self.repo, '--job', 'demo', '--repair', '--json')
        self.assertEqual(p.returncode, 0, p.stderr)
        data = self.list_json()
        self.assertEqual(len(data['verified']), 2)
        self.assertEqual(len(data['quarantined']), 1)
        target_bad = os.path.join(self.tmp, 'bad-restore')
        p = run_cli('restore', '--repo', self.repo, '--job', 'demo', '--snapshot', third['snapshot_id'], '--target', target_bad)
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse(os.path.exists(target_bad))
        p = run_cli('prune', '--repo', self.repo, '--job', 'demo', '--keep', '1')
        self.assertEqual(p.returncode, 0, p.stderr)
        data = self.list_json()
        self.assertEqual(len(data['verified']), 1)
        self.assertEqual(data['verified'][0]['snapshot_id'], second['snapshot_id'])
        self.assertEqual(len(data['quarantined']), 1)
        target_ok = os.path.join(self.tmp, 'good-restore')
        p = run_cli('restore', '--repo', self.repo, '--job', 'demo', '--snapshot', second['snapshot_id'], '--target', target_ok)
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_migrate_fixture_idempotent(self):
        fixture = os.path.join(ROOT, 'fixtures', 'v1_repo')
        target = os.path.join(self.tmp, 'fixture-copy')
        shutil.copytree(fixture, target)
        p = run_cli('migrate', '--repo', target)
        self.assertEqual(p.returncode, 0, p.stderr)
        p = run_cli('verify', '--repo', target, '--job', 'demo', '--json')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        manifest_path = os.path.join(target, 'jobs', 'demo', 'snapshots', 'v1-snap-1.json')
        before = open(manifest_path, 'rb').read()
        p = run_cli('migrate', '--repo', target)
        self.assertEqual(p.returncode, 0, p.stderr)
        after = open(manifest_path, 'rb').read()
        self.assertEqual(before, after)


if __name__ == '__main__':
    unittest.main()
