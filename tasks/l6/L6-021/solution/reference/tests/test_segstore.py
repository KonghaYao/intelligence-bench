import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

from segstore.engine import Engine
from segstore.fixture import materialize_v1


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def cli(*args, env=None):
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    proc = subprocess.run(
        [sys.executable, "-m", "segstore"] + list(args),
        cwd=ROOT,
        env=full_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return proc


def jproc(proc):
    try:
        return json.loads(proc.stdout)
    except Exception:
        return {"raw_stdout": proc.stdout, "raw_stderr": proc.stderr}


class SegstoreAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="segstore-test-")
        self.dir = os.path.join(self.tmp, "store")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _put_many(self, start, count):
        eng = Engine(self.dir)
        for i in range(start, start + count):
            eng.put("k%03d" % i, "v%03d" % i)

    def test_01_index_rebuild_and_record_count(self):
        self._put_many(0, 200)
        p = cli("stats", "--dir", self.dir, "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        stats = jproc(p)
        self.assertEqual(stats["record_count"], 200)
        self.assertTrue(stats["active_segment"])

        os.remove(os.path.join(self.dir, "index.json"))
        self.assertNotEqual(cli("verify", "--dir", self.dir, "--json").returncode, 0)
        self.assertEqual(cli("repair", "--dir", self.dir).returncode, 0)
        self.assertEqual(cli("verify", "--dir", self.dir, "--json").returncode, 0)
        eng = Engine(self.dir)
        for i in (0, 77, 199):
            self.assertEqual(eng.get("k%03d" % i), "v%03d" % i)

    def test_02_torn_tail_recover(self):
        self._put_many(0, 200)
        stats = jproc(cli("stats", "--dir", self.dir, "--json"))
        active = os.path.join(self.dir, stats["active_segment"])
        with open(active, "ab") as fh:
            fh.write(b"\x00\x01garbage")
        self.assertEqual(cli("recover", "--dir", self.dir).returncode, 0)
        self.assertEqual(cli("verify", "--dir", self.dir, "--json").returncode, 0)
        eng = Engine(self.dir)
        for i in range(200):
            self.assertEqual(eng.get("k%03d" % i), "v%03d" % i)
        eng.put("new-key", "new-value")
        self.assertEqual(eng.get("new-key"), "new-value")

    def test_03_replica_repair_and_quarantine(self):
        self._put_many(0, 200)
        self.assertEqual(cli("compact", "--dir", self.dir).returncode, 0)
        self._put_many(200, 20)
        replica = os.path.join(self.tmp, "replica")
        shutil.copytree(self.dir, replica)

        stats = jproc(cli("stats", "--dir", self.dir, "--json"))
        sealed = [s for s in stats["segments"] if s["sealed"]]
        self.assertTrue(sealed)
        target_rel = sealed[0]["path"]
        target = os.path.join(self.dir, target_rel)
        with open(target, "r+b") as fh:
            fh.seek(20)
            b = fh.read(1)
            fh.seek(20)
            fh.write(bytes([b[0] ^ 0xFF]))

        vp = cli("verify", "--dir", self.dir, "--json")
        self.assertNotEqual(vp.returncode, 0)
        vobj = jproc(vp)
        self.assertTrue(any(e.get("path") == target_rel for e in vobj["errors"]))

        # A key in the healthy active segment remains readable.
        eng = Engine(self.dir)
        self.assertEqual(eng.get("k200"), "v200")

        rp = cli("repair", "--dir", self.dir, "--replica", replica)
        self.assertEqual(rp.returncode, 0, rp.stdout + rp.stderr)
        self.assertEqual(cli("verify", "--dir", self.dir, "--json").returncode, 0)
        for i in range(220):
            self.assertEqual(eng.get("k%03d" % i), "v%03d" % i)

        # Separate no-replica store: damage then quarantine.
        qdir = os.path.join(self.tmp, "qstore")
        shutil.copytree(replica, qdir)
        qstats = jproc(cli("stats", "--dir", qdir, "--json"))
        qsealed = [s for s in qstats["segments"] if s["sealed"]][0]
        qtarget = os.path.join(qdir, qsealed["path"])
        with open(qtarget, "r+b") as fh:
            fh.seek(25)
            b = fh.read(1)
            fh.seek(25)
            fh.write(bytes([b[0] ^ 0xAA]))
        self.assertEqual(cli("repair", "--dir", qdir).returncode, 0)
        reports = os.listdir(os.path.join(qdir, "quarantine"))
        self.assertTrue(any(name.startswith("report-") for name in reports))
        self.assertNotEqual(cli("verify", "--dir", qdir, "--json").returncode, 0)
        qeng = Engine(qdir)
        self.assertEqual(qeng.get("k200"), "v200")
        qeng.put("after-quarantine", "ok")
        self.assertEqual(qeng.get("after-quarantine"), "ok")

    def test_04_fault_points(self):
        self._put_many(0, 10)
        before = {("k%03d" % i): ("v%03d" % i) for i in range(10)}

        p = cli(
            "put", "--dir", self.dir, "--key", "roll", "--value", "x",
            env={"SEGSTORE_FAULT": "after_rollover_before_manifest"},
        )
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(cli("recover", "--dir", self.dir).returncode, 0)
        self.assertEqual(cli("verify", "--dir", self.dir, "--json").returncode, 0)

        p = cli(
            "compact", "--dir", self.dir,
            env={"SEGSTORE_FAULT": "after_compact_segment_before_manifest"},
        )
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(cli("recover", "--dir", self.dir).returncode, 0)
        self.assertEqual(cli("verify", "--dir", self.dir, "--json").returncode, 0)

        p = cli(
            "put", "--dir", self.dir, "--key", "indexfault", "--value", "y",
            env={"SEGSTORE_FAULT": "after_manifest_before_index"},
        )
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(cli("recover", "--dir", self.dir).returncode, 0)
        self.assertEqual(cli("verify", "--dir", self.dir, "--json").returncode, 0)

        eng = Engine(self.dir)
        for k, v in before.items():
            self.assertEqual(eng.get(k), v)

    def test_05_v1_migrate_idempotent(self):
        v1dir = os.path.join(self.tmp, "v1")
        materialize_v1(v1dir)
        eng = Engine(v1dir)
        self.assertEqual(eng.get("alpha"), "one-updated")
        self.assertEqual(eng.get("delta"), "four")

        m1 = cli("migrate", "--dir", v1dir)
        self.assertEqual(m1.returncode, 0, m1.stdout + m1.stderr)
        self.assertEqual(jproc(m1).get("migrated"), True)
        self.assertEqual(cli("verify", "--dir", v1dir, "--json").returncode, 0)
        stats = jproc(cli("stats", "--dir", v1dir, "--json"))
        self.assertEqual(stats["schema_version"], 2)

        manifest_before = open(os.path.join(v1dir, "manifest.json"), "rb").read()
        m2 = cli("migrate", "--dir", v1dir)
        self.assertEqual(m2.returncode, 0)
        manifest_after = open(os.path.join(v1dir, "manifest.json"), "rb").read()
        self.assertEqual(manifest_before, manifest_after)
        self.assertEqual(Engine(v1dir).get("alpha"), "one-updated")

        self.assertEqual(cli("compact", "--dir", v1dir).returncode, 0)
        self.assertEqual(cli("verify", "--dir", v1dir, "--json").returncode, 0)
        Engine(v1dir).put("epsilon", "five")
        self.assertEqual(Engine(v1dir).get("epsilon"), "five")
        self.assertEqual(cli("verify", "--dir", v1dir, "--json").returncode, 0)


if __name__ == "__main__":
    unittest.main()
