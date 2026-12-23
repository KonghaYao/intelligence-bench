import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def run_cli(*args, cwd=ROOT, check=True):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    proc = subprocess.run(
        [sys.executable, "-m", "doc_core"] + list(args),
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if check and proc.returncode != 0:
        raise AssertionError("command failed: %s\nstdout=%s\nstderr=%s" % (args, proc.stdout, proc.stderr))
    return proc


def parse_json(proc):
    return json.loads(proc.stdout)


class AcceptanceTests(unittest.TestCase):
    def test_check_layers(self):
        proc = run_cli("check-layers")
        self.assertIn("Module dependency graph:", proc.stdout)
        self.assertIn("Layer violations: none", proc.stdout)

    def test_layering_violation_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            copy_root = Path(tmp) / "repo"
            copy_root.mkdir()
            shutil.copytree(ROOT / "doc_core", copy_root / "doc_core")
            engine_file = copy_root / "doc_core" / "engine" / "engine.py"
            text = engine_file.read_text(encoding="utf-8")
            engine_file.write_text("from doc_core.adapters.file_inbox import FileInbox\n" + text, encoding="utf-8")
            env = os.environ.copy()
            env["PYTHONPATH"] = str(copy_root)
            proc = subprocess.run(
                [sys.executable, "-m", "doc_core", "check-layers"],
                cwd=str(copy_root),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("Layer violations", proc.stdout)

    def test_operations_snapshot_idempotency_and_recover(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = str(Path(tmp) / "data")
            run_cli("init", "--doc-id", "d1", "--backend", "json", "--data-dir", data)
            run_cli("apply", "--doc-id", "d1", "--backend", "json", "--data-dir", data,
                    "--op-id", "op1", "--kind", "set_title", "--payload", '{"title":"T"}')
            run_cli("apply", "--doc-id", "d1", "--backend", "json", "--data-dir", data,
                    "--op-id", "op2", "--kind", "put_block", "--payload", '{"block_id":"b1","text":"hello"}')
            run_cli("apply", "--doc-id", "d1", "--backend", "json", "--data-dir", data,
                    "--op-id", "op3", "--kind", "append_text", "--payload", '{"block_id":"b1","text":" world"}')
            before = parse_json(run_cli("open", "--doc-id", "d1", "--backend", "json", "--data-dir", data))
            run_cli("snapshot", "--doc-id", "d1", "--backend", "json", "--data-dir", data)
            after = parse_json(run_cli("open", "--doc-id", "d1", "--backend", "json", "--data-dir", data))
            self.assertEqual(before["state_hash"], after["state_hash"])
            duplicate = parse_json(run_cli("apply", "--doc-id", "d1", "--backend", "json", "--data-dir", data,
                                           "--op-id", "op2", "--kind", "put_block",
                                           "--payload", '{"block_id":"b1","text":"hello"}'))
            self.assertTrue(duplicate["duplicate"])
            self.assertEqual(before["state_hash"], duplicate["state_hash"])

            log_path = Path(data) / "d1.log.jsonl"
            with open(log_path, "ab") as handle:
                handle.write(b'{"record_type":"op","record_version":2,"op":{"id":"half')
            recovered = parse_json(run_cli("recover", "--doc-id", "d1", "--backend", "json", "--data-dir", data))
            self.assertGreater(recovered["discarded_bytes"], 0)
            self.assertEqual(recovered["operation_count"], 3)
            reopened = parse_json(run_cli("open", "--doc-id", "d1", "--backend", "json", "--data-dir", data))
            self.assertEqual(reopened["operation_count"], 3)

    def test_sync_convergence_and_duplicate_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "base"
            run_cli("init", "--doc-id", "s1", "--data-dir", str(base))
            run_cli("apply", "--doc-id", "s1", "--data-dir", str(base),
                    "--op-id", "base1", "--kind", "put_block", "--payload", '{"block_id":"base","text":"x"}')
            replica_a = Path(tmp) / "A"
            replica_b = Path(tmp) / "B"
            shutil.copytree(base, replica_a)
            shutil.copytree(base, replica_b)
            run_cli("apply", "--doc-id", "s1", "--data-dir", str(replica_a),
                    "--op-id", "a1", "--replica", "A", "--kind", "put_block",
                    "--payload", '{"block_id":"a","text":"A"}')
            run_cli("apply", "--doc-id", "s1", "--data-dir", str(replica_b),
                    "--op-id", "b1", "--replica", "B", "--kind", "put_block",
                    "--payload", '{"block_id":"b","text":"B"}')
            inbox = Path(tmp) / "inbox"
            run_cli("sync-export", "--doc-id", "s1", "--data-dir", str(replica_a),
                    "--inbox", str(inbox), "--replica", "A")
            run_cli("sync-export", "--doc-id", "s1", "--data-dir", str(replica_b),
                    "--inbox", str(inbox), "--replica", "B")
            run_cli("sync-import", "--doc-id", "s1", "--data-dir", str(replica_a), "--inbox", str(inbox))
            run_cli("sync-import", "--doc-id", "s1", "--data-dir", str(replica_b), "--inbox", str(inbox))
            state_a = parse_json(run_cli("open", "--doc-id", "s1", "--data-dir", str(replica_a)))
            state_b = parse_json(run_cli("open", "--doc-id", "s1", "--data-dir", str(replica_b)))
            self.assertEqual(state_a["state_hash"], state_b["state_hash"])
            run_cli("sync-import", "--doc-id", "s1", "--data-dir", str(replica_a), "--inbox", str(inbox))
            state_a2 = parse_json(run_cli("open", "--doc-id", "s1", "--data-dir", str(replica_a)))
            self.assertEqual(state_a["state_hash"], state_a2["state_hash"])

    def test_migration_idempotent_and_legacy_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            out1 = Path(tmp) / "v2a.json"
            out2 = Path(tmp) / "v2b.json"
            run_cli("migrate", str(ROOT / "examples" / "v1_document.json"), "--output", str(out1))
            run_cli("migrate", str(out1), "--output", str(out2))
            self.assertEqual(out1.read_bytes(), out2.read_bytes())
            opened = parse_json(run_cli("open", "--file", str(out1)))
            self.assertEqual(opened["format_version"], 2)
            self.assertIn("state_hash", opened)
            replay = parse_json(run_cli("replay", "--log-file", str(ROOT / "examples" / "v1_legacy.log.jsonl"),
                                        "--doc-id", "legacy-demo"))
            self.assertEqual(replay["operation_count"], 2)

    def test_sqlite_and_plugin_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = str(Path(tmp) / "sqlite-data")
            run_cli("init", "--doc-id", "q1", "--backend", "sqlite", "--data-dir", data)
            run_cli("apply", "--doc-id", "q1", "--backend", "sqlite", "--data-dir", data,
                    "--op-id", "qop1", "--kind", "put_block",
                    "--payload", '{"block_id":"b1","text":"sqlite"}')
            opened = parse_json(run_cli("open", "--doc-id", "q1", "--backend", "sqlite", "--data-dir", data))
            self.assertEqual(opened["state"]["blocks"]["b1"], "sqlite")

            plugin_data = str(Path(tmp) / "plugin-data")
            config = Path(tmp) / "config.json"
            config.write_text(json.dumps({
                "backend": "json",
                "data_dir": plugin_data,
                "plugins": [{
                    "name": "simple_exporter",
                    "path": str(ROOT / "examples" / "plugins" / "simple_exporter"),
                    "enabled": True,
                }],
            }), encoding="utf-8")
            run_cli("init", "--config", str(config), "--doc-id", "p1")
            run_cli("apply", "--config", str(config), "--doc-id", "p1",
                    "--op-id", "pop1", "--kind", "set_title", "--title", "Plugin")
            out = Path(tmp) / "export.json"
            run_cli("export", "--config", str(config), "--doc-id", "p1",
                    "--exporter", "simple_exporter", "--output", str(out))
            exported = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(exported["doc_id"], "p1")
            self.assertEqual(exported["state"]["title"], "Plugin")


if __name__ == "__main__":
    unittest.main()
