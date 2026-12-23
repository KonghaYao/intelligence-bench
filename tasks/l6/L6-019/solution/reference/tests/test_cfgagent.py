import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def run_cli(args, extra_env=None, timeout=20):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env.pop("CFGAGENT_FAULT", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "cfgagent"] + list(args),
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def make_package(parent, name, version, content, schema=2, extra=None):
    pkg = Path(parent) / name
    pkg.mkdir(parents=True)
    files = {"config.txt": content}
    if extra:
        files.update(extra)
    hashes = {}
    for rel, text in files.items():
        p = pkg / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        data = text.encode("utf-8") if isinstance(text, str) else text
        p.write_bytes(data)
        hashes[rel] = hashlib.sha256(data).hexdigest()
    if schema == 1:
        manifest = {"version": version, "files": hashes}
    else:
        manifest = {"schema_version": 2, "config_version": version, "files": hashes}
    (pkg / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return pkg


def active_hashes(active):
    active = Path(active)
    out = {}
    if not active.exists():
        return out
    for p in active.rglob("*"):
        if p.is_file():
            out[p.relative_to(active).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def inspect(state, active):
    r = run_cli(["inspect", "--state", str(state), "--active", str(active)])
    assert r.returncode == 0, r.stderr + r.stdout
    return json.loads(r.stdout)


class CfgAgentAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.state = self.base / "state"
        self.active = self.base / "active"
        self.pkgs = self.base / "packages"
        self.pkgs.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def test_valid_v1_v2_and_inspect(self):
        p1 = make_package(self.pkgs, "p1", "1.0.0", "one", schema=1)
        p2 = make_package(self.pkgs, "p2", "2.0.0", "two", schema=2)
        for pkg, version in ((p1, "1.0.0"), (p2, "2.0.0")):
            r = run_cli([
                "apply", "--state", str(self.state), "--active", str(self.active),
                "--package", str(pkg), "--healthcheck", "exit 0",
            ])
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            data = inspect(self.state, self.active)
            self.assertEqual(data["current_version"], version)
            self.assertEqual(data["lkg_version"], version)
            manifest = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(active_hashes(self.active), manifest["files"])
            self.assertFalse(data["drift"])
        incidents = self.state / "incidents.jsonl"
        self.assertFalse(incidents.exists() and incidents.stat().st_size > 0)

    def test_tampered_package_leaves_active_and_lkg(self):
        good = make_package(self.pkgs, "good", "1.0.0", "good")
        r = run_cli([
            "apply", "--state", str(self.state), "--active", str(self.active),
            "--package", str(good), "--healthcheck", "exit 0",
        ])
        self.assertEqual(r.returncode, 0)
        before = active_hashes(self.active)
        before_state = json.loads((self.state / "state.json").read_text(encoding="utf-8"))
        bad = make_package(self.pkgs, "bad", "2.0.0", "original")
        (bad / "config.txt").write_text("tampered", encoding="utf-8")
        r = run_cli([
            "apply", "--state", str(self.state), "--active", str(self.active),
            "--package", str(bad), "--healthcheck", "exit 0",
        ])
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(active_hashes(self.active), before)
        after_state = json.loads((self.state / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(before_state["lkg_version"], after_state["lkg_version"])
        self.assertEqual(before_state["lkg_digest"], after_state["lkg_digest"])

    def test_health_failure_rollback_and_quarantine(self):
        good = make_package(self.pkgs, "good", "1.0.0", "good")
        r = run_cli([
            "apply", "--state", str(self.state), "--active", str(self.active),
            "--package", str(good), "--healthcheck", "exit 0",
        ])
        self.assertEqual(r.returncode, 0)
        old_files = active_hashes(self.active)
        bad = make_package(self.pkgs, "bad", "2.0.0", "bad")
        r = run_cli([
            "apply", "--state", str(self.state), "--active", str(self.active),
            "--package", str(bad), "--healthcheck", "exit 1",
        ])
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(active_hashes(self.active), old_files)
        lines = [json.loads(x) for x in (self.state / "incidents.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
        self.assertTrue(any(x.get("stage") == "healthcheck" and x.get("rollback_target") == "1.0.0" for x in lines))

        r = run_cli([
            "apply", "--state", str(self.state), "--active", str(self.active),
            "--package", str(bad), "--healthcheck", "exit 1",
        ])
        self.assertNotEqual(r.returncode, 0)
        data = inspect(self.state, self.active)
        self.assertIn("2.0.0", data["quarantined_versions"])
        before = active_hashes(self.active)
        r = run_cli([
            "apply", "--state", str(self.state), "--active", str(self.active),
            "--package", str(bad), "--healthcheck", "exit 0",
        ])
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(active_hashes(self.active), before)

    def test_crash_fault_points_recover(self):
        p1 = make_package(self.pkgs, "p1", "1.0.0", "one")
        r = run_cli([
            "apply", "--state", str(self.state), "--active", str(self.active),
            "--package", str(p1), "--healthcheck", "exit 0",
        ])
        self.assertEqual(r.returncode, 0)
        p2 = make_package(self.pkgs, "p2", "2.0.0", "two")
        r = run_cli([
            "apply", "--state", str(self.state), "--active", str(self.active),
            "--package", str(p2), "--healthcheck", "exit 0",
        ], extra_env={"CFGAGENT_FAULT": "after_swap_before_journal"})
        self.assertNotEqual(r.returncode, 0)
        data = inspect(self.state, self.active)
        self.assertIn(data["current_version"], ("1.0.0", "2.0.0"))
        expected = {"config.txt": sha256_bytes(b"one")} if data["current_version"] == "1.0.0" else {"config.txt": sha256_bytes(b"two")}
        self.assertEqual(active_hashes(self.active), expected)

        p3 = make_package(self.pkgs, "p3", "3.0.0", "three")
        r = run_cli([
            "apply", "--state", str(self.state), "--active", str(self.active),
            "--package", str(p3), "--healthcheck", "exit 0",
        ])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

        p4 = make_package(self.pkgs, "p4", "4.0.0", "four")
        r = run_cli([
            "apply", "--state", str(self.state), "--active", str(self.active),
            "--package", str(p4), "--healthcheck", "exit 1",
        ], extra_env={"CFGAGENT_FAULT": "after_rollback_copy_before_journal"})
        self.assertNotEqual(r.returncode, 0)
        data = inspect(self.state, self.active)
        self.assertEqual(data["current_version"], "3.0.0")
        self.assertEqual(active_hashes(self.active), {"config.txt": sha256_bytes(b"three")})

        p5 = make_package(self.pkgs, "p5", "5.0.0", "five")
        r = run_cli([
            "apply", "--state", str(self.state), "--active", str(self.active),
            "--package", str(p5), "--healthcheck", "exit 0",
        ])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_drift_and_repair(self):
        p1 = make_package(self.pkgs, "p1", "1.0.0", "one")
        r = run_cli([
            "apply", "--state", str(self.state), "--active", str(self.active),
            "--package", str(p1), "--healthcheck", "exit 0",
        ])
        self.assertEqual(r.returncode, 0)
        (self.active / "config.txt").write_text("damaged", encoding="utf-8")
        data = inspect(self.state, self.active)
        self.assertTrue(data["drift"])
        r = run_cli(["repair", "--state", str(self.state), "--active", str(self.active)])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        data = inspect(self.state, self.active)
        self.assertFalse(data["drift"])
        self.assertEqual(active_hashes(self.active), {"config.txt": sha256_bytes(b"one")})
        lines = [json.loads(x) for x in (self.state / "incidents.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
        self.assertTrue(any(x.get("stage") == "drift_repair" for x in lines))

    def test_migrate_v1_fixture_idempotent(self):
        fixture = ROOT / "fixtures" / "state_v1"
        state_copy = self.base / "state_copy"
        shutil.copytree(str(fixture), str(state_copy))
        r = run_cli(["migrate-state", "--state", str(state_copy)])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["state_schema"], 2)
        raw = json.loads((state_copy / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(raw["current_version"], "1.0.0")
        self.assertEqual(raw["lkg_version"], "1.0.0")
        before = hashlib.sha256((state_copy / "state.json").read_bytes()).hexdigest()
        r2 = run_cli(["migrate-state", "--state", str(state_copy)])
        self.assertEqual(r2.returncode, 0)
        after = hashlib.sha256((state_copy / "state.json").read_bytes()).hexdigest()
        self.assertEqual(before, after)

    def test_daemon_processes_in_order_and_sigterm(self):
        incoming = self.base / "incoming"
        incoming.mkdir()
        make_package(incoming, "second", "2.0.0", "two")
        make_package(incoming, "first", "1.0.0", "one")
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        env["CFGAGENT_POLL_INTERVAL"] = "0.1"
        proc = subprocess.Popen(
            [
                sys.executable, "-m", "cfgagent", "daemon",
                "--state", str(self.state), "--active", str(self.active),
                "--incoming", str(incoming), "--healthcheck", "exit 0",
            ],
            cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.time() + 15
            history = []
            while time.time() < deadline:
                sp = self.state / "state.json"
                if sp.exists():
                    try:
                        raw = json.loads(sp.read_text(encoding="utf-8"))
                        history = raw.get("history") or []
                        if len(history) >= 2:
                            break
                    except Exception:
                        pass
                time.sleep(0.1)
            self.assertGreaterEqual(len(history), 2)
            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=10)
            self.assertEqual(rc, 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        versions = [x.get("version") for x in history]
        self.assertEqual(versions[:2], ["1.0.0", "2.0.0"])
        leftovers = [p for p in self.base.iterdir() if p.name.startswith(".active.cfgagent-")]
        self.assertEqual(leftovers, [])
        self.assertEqual([p for p in incoming.iterdir() if not p.name.startswith(".")], [])


if __name__ == "__main__":
    unittest.main()
