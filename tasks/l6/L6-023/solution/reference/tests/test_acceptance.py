import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run_cli(*args, env=None):
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    return subprocess.run(
        [sys.executable, '-m', 'schemaguard'] + list(args),
        cwd=str(ROOT),
        env=full_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


class SchemaGuardAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db = self.base / 'app.db'
        self.migrations = self.base / 'migrations'
        self.migrations.mkdir()
        conn = sqlite3.connect(str(self.db))
        conn.execute('CREATE TABLE seed(id INTEGER PRIMARY KEY, value TEXT)')
        conn.execute("INSERT INTO seed(id, value) VALUES (1, 'alpha'), (2, 'beta')")
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def write_migration(self, name, sql):
        (self.migrations / name).write_text(sql, encoding='utf-8')

    def test_apply_failure_rollback_and_fault_recovery(self):
        self.write_migration('0001_users.sql', 'CREATE TABLE users(id INTEGER PRIMARY KEY, name TEXT);\n')
        self.write_migration('0002_items.sql', 'CREATE TABLE items(id INTEGER PRIMARY KEY, user_id INTEGER);\n')

        verify_ok = (
            'python -c "import sqlite3,os; '
            'c=sqlite3.connect(os.environ["SCHEMAGUARD_DB"]); '
            'assert c.execute(\'SELECT count(*) FROM sqlite_master WHERE name=\\\'forbidden\\\'\').fetchone()[0]==0"'
        )
        result = run_cli('apply', '--db', str(self.db), '--migrations', str(self.migrations), '--verify-cmd', verify_ok)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        check = run_cli('check', '--db', str(self.db), '--migrations', str(self.migrations), '--json')
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        report = json.loads(check.stdout)
        self.assertEqual(report['applied_versions'], ['0001', '0002'])

        self.write_migration('0003_forbidden.sql', 'CREATE TABLE forbidden(id INTEGER);\n')
        verify_reject = (
            'python -c "import sqlite3,os,sys; '
            'c=sqlite3.connect(os.environ["SCHEMAGUARD_DB"]); '
            'sys.exit(1 if c.execute(\'SELECT count(*) FROM sqlite_master WHERE name=\\\'forbidden\\\'\').fetchone()[0] else 0)"'
        )
        result = run_cli('apply', '--db', str(self.db), '--migrations', str(self.migrations), '--verify-cmd', verify_reject)
        self.assertNotEqual(result.returncode, 0)

        conn = sqlite3.connect(str(self.db))
        forbidden = conn.execute("SELECT count(*) FROM sqlite_master WHERE name='forbidden'").fetchone()[0]
        seed = conn.execute('SELECT id, value FROM seed ORDER BY id').fetchall()
        versions = [r[0] for r in conn.execute('SELECT version FROM schemaguard_applied ORDER BY version').fetchall()]
        conn.close()
        self.assertEqual(forbidden, 0)
        self.assertEqual(seed, [(1, 'alpha'), (2, 'beta')])
        self.assertEqual(versions, ['0001', '0002'])
        self.assertFalse((Path(str(self.db) + '.schemaguard.lock')).exists())
        self.assertTrue((Path(str(self.db) + '.schemaguard') / 'rollbacks').exists())

        # after_sql_before_mark: recover must promote to applied.
        self.write_migration('0004_more.sql', 'CREATE TABLE more(x INTEGER);\n')
        result = run_cli(
            'apply', '--db', str(self.db), '--migrations', str(self.migrations),
            env={'SCHEMAGUARD_FAULT': 'after_sql_before_mark'},
        )
        self.assertNotEqual(result.returncode, 0)
        result = run_cli('recover', '--db', str(self.db), '--migrations', str(self.migrations))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        check = run_cli('check', '--db', str(self.db), '--migrations', str(self.migrations), '--json')
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn('0004', json.loads(check.stdout)['applied_versions'])

    def test_checksum_repair_and_lock(self):
        self.write_migration('0001_one.sql', 'CREATE TABLE one(x INTEGER);\n')
        result = run_cli('apply', '--db', str(self.db), '--migrations', str(self.migrations))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        path = self.migrations / '0001_one.sql'
        path.write_text('CREATE TABLE one(x INTEGER, evil TEXT);\n', encoding='utf-8')
        check = run_cli('check', '--db', str(self.db), '--migrations', str(self.migrations), '--json')
        self.assertNotEqual(check.returncode, 0)
        report = json.loads(check.stdout)
        self.assertTrue(report['checksum_drift'])

        result = run_cli('doctor', '--db', str(self.db), '--migrations', str(self.migrations), '--repair')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(path.read_text(encoding='utf-8'), 'CREATE TABLE one(x INTEGER);\n')

        lock_path = Path(str(self.db) + '.schemaguard.lock')
        lock_path.write_text(json.dumps({'pid': 99999999, 'heartbeat_at_ms': int(time.time() * 1000) - 10000}), encoding='utf-8')
        result = run_cli('apply', '--db', str(self.db), '--migrations', str(self.migrations))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(lock_path.exists())

    def test_schema_drift_restore_and_v1_upgrade(self):
        self.write_migration('0001_one.sql', 'CREATE TABLE one(x INTEGER);\n')
        result = run_cli('apply', '--db', str(self.db), '--migrations', str(self.migrations))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        conn = sqlite3.connect(str(self.db))
        conn.execute('ALTER TABLE one ADD COLUMN rogue TEXT')
        conn.commit()
        conn.close()

        check = run_cli('check', '--db', str(self.db), '--migrations', str(self.migrations), '--json')
        self.assertNotEqual(check.returncode, 0)
        self.assertTrue(json.loads(check.stdout)['schema_drift']['detected'])

        doctor = run_cli('doctor', '--db', str(self.db), '--migrations', str(self.migrations), '--repair')
        self.assertNotEqual(doctor.returncode, 0)

        restore = run_cli('restore', '--db', str(self.db), '--migrations', str(self.migrations), '--snapshot', 'latest')
        self.assertEqual(restore.returncode, 0, restore.stdout + restore.stderr)
        payload = json.loads(restore.stdout)
        self.assertTrue(Path(payload['forensic_copy']).exists())

        check = run_cli('check', '--db', str(self.db), '--migrations', str(self.migrations), '--json')
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)

    def test_v1_fixture_upgrade(self):
        legacy_db = self.base / 'legacy.db'
        subprocess.run(
            [sys.executable, str(ROOT / 'fixtures' / 'v1_state.py'), '--db', str(legacy_db)],
            check=True,
        )
        fixture_migrations = ROOT / 'fixtures' / 'migrations'
        result = run_cli('migrate-state', '--db', str(legacy_db))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = run_cli('migrate-state', '--db', str(legacy_db))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        check = run_cli('check', '--db', str(legacy_db), '--migrations', str(fixture_migrations), '--json')
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)

        pending = fixture_migrations / '0001_temp_test.sql'
        try:
            pending.write_text('CREATE TABLE upgraded_data(id INTEGER);\n', encoding='utf-8')
            result = run_cli('apply', '--db', str(legacy_db), '--migrations', str(fixture_migrations))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        finally:
            if pending.exists():
                pending.unlink()


if __name__ == '__main__':
    unittest.main()
