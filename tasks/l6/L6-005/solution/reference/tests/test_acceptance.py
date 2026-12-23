import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run_cmd(args, cwd=ROOT, env=None):
    merged = os.environ.copy()
    if env:
        merged.update(env)
    return subprocess.run(
        [sys.executable, "-m", "telemetry"] + args,
        cwd=str(cwd),
        env=merged,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


class AcceptanceSmokeTest(unittest.TestCase):
    def test_architecture(self):
        result = run_cmd(["check-architecture"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_migration_idempotent(self):
        first = run_cmd(["migrate", "--config", "configs/config.v1.json"])
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        migrated = json.loads(first.stdout)
        with tempfile.TemporaryDirectory() as tmp:
            second_path = Path(tmp) / "v2.json"
            second_path.write_text(first.stdout, encoding="utf-8")
            second = run_cmd(["migrate", "--config", str(second_path)])
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertEqual(migrated, json.loads(second.stdout))

    def test_exactly_once_after_precheckpoint_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            input_path = tmp_path / "input.jsonl"
            output_path = tmp_path / "out.jsonl"
            input_path.write_text(
                "\n".join(json.dumps({"id": "id-%02d" % index, "value": index}) for index in range(12)) + "\n",
                encoding="utf-8",
            )
            config = {
                "version": 2,
                "plugins_dir": str(ROOT / "plugins"),
                "queue": {"max_messages": 4},
                "source": {"plugin": "file_source", "config": {"path": str(input_path)}},
                "decoders": [],
                "processors": [{"plugin": "passthrough_processor", "config": {}}],
                "exporters": [{"plugin": "file_exporter", "config": {"path": str(output_path)}}],
                "fault_injection": {"exit_before_checkpoint_after": 3},
            }
            config_path = tmp_path / "config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            state_dir = tmp_path / "state"
            first = run_cmd(["run", "--config", str(config_path), "--state-dir", str(state_dir)])
            self.assertNotEqual(first.returncode, 0)
            second = run_cmd(["run", "--config", str(config_path), "--state-dir", str(state_dir)])
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            lines = [json.loads(line) for line in output_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            ids = [item["id"] for item in lines]
            self.assertEqual(len(ids), 12)
            self.assertEqual(len(set(ids)), 12)


if __name__ == "__main__":
    unittest.main()
