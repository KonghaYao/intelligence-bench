import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def run_cli(args, cwd=REPO_ROOT):
    return subprocess.run(
        [sys.executable, "-m", "synccore"] + list(args),
        cwd=str(cwd),
        text=True,
        capture_output=True,
        check=False,
    )


def write_json(path, data):
    Path(path).write_text(
        json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )


def read_target(path):
    text = Path(path).read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def make_source(path, count=5):
    records = [
        {"id": str(i + 1), "value": "value-%d" % (i + 1)}
        for i in range(count)
    ]
    write_json(path, records)


def make_v1_config(path, source_name="source.json", target_name="target.jsonl", fault=None, task_id="task-a"):
    config = {
        "schema_version": 1,
        "task_id": task_id,
        "source_path": source_name,
        "target_path": target_name,
        "id_field": "id",
        "value_field": "value",
        "source_format": "json",
    }
    if fault is not None:
        config["fault_after_write_before_commit"] = fault
    write_json(path, config)


class SyncCoreTests(unittest.TestCase):
    def test_check_architecture_passes(self):
        result = run_cli(["check-architecture"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("contracts <- core, storage, adapters, plugins", result.stdout)

    def test_architecture_violation_and_cycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            copy_root = tmp_path / "synccore"
            shutil.copytree(
                REPO_ROOT / "synccore",
                copy_root,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )

            runner = copy_root / "core" / "runner.py"
            runner.write_text(
                runner.read_text(encoding="utf-8")
                + "\nfrom synccore.plugins.local_source import LocalFileSourcePlugin\n",
                encoding="utf-8",
            )
            result = run_cli(["check-architecture"], cwd=tmp_path)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("VIOLATION", result.stdout)

            runner.write_text(
                runner.read_text(encoding="utf-8").replace(
                    "\nfrom synccore.plugins.local_source import LocalFileSourcePlugin\n",
                    "\n",
                ),
                encoding="utf-8",
            )
            (copy_root / "plugins" / "cycle_a.py").write_text(
                "from synccore.plugins import cycle_b\n", encoding="utf-8"
            )
            (copy_root / "plugins" / "cycle_b.py").write_text(
                "from synccore.plugins import cycle_a\n", encoding="utf-8"
            )
            result = run_cli(["check-architecture"], cwd=tmp_path)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("CYCLE", result.stdout)

    def test_v1_run_and_fault_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.json"
            make_source(source, 5)

            normal_dir = root / "normal"
            normal_dir.mkdir()
            make_source(normal_dir / "source.json", 5)
            make_v1_config(normal_dir / "config.json")
            normal = run_cli([
                "run", "--config", str(normal_dir / "config.json"),
                "--state", str(normal_dir / "state.json"), "--once"
            ])
            self.assertEqual(normal.returncode, 0, normal.stdout + normal.stderr)
            expected = read_target(normal_dir / "target.jsonl")
            self.assertEqual(len(expected), 5)

            fault_dir = root / "fault"
            fault_dir.mkdir()
            make_source(fault_dir / "source.json", 5)
            make_v1_config(fault_dir / "config.json", fault=3)
            cmd = [
                "run", "--config", str(fault_dir / "config.json"),
                "--state", str(fault_dir / "state.json"), "--once"
            ]
            first = run_cli(cmd)
            self.assertNotEqual(first.returncode, 0)
            partial = read_target(fault_dir / "target.jsonl")
            self.assertEqual(len(partial), 3)

            state = json.loads((fault_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["schema_version"], 1)
            self.assertEqual(state["tasks"]["task-a"]["status"], "failed")
            self.assertEqual(state["tasks"]["task-a"]["checkpoint"]["position"], 2)

            second = run_cli(cmd)
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            recovered = read_target(fault_dir / "target.jsonl")
            self.assertEqual(len(recovered), 5)
            self.assertEqual(
                {(x["task_id"], x["id"], x["value"]) for x in recovered},
                {(x["task_id"], x["id"], x["value"]) for x in expected},
            )

            target_path = fault_dir / "target.jsonl"
            before = hashlib.sha256(target_path.read_bytes()).hexdigest()
            third = run_cli(cmd)
            self.assertEqual(third.returncode, 0)
            after = hashlib.sha256(target_path.read_bytes()).hexdigest()
            self.assertEqual(before, after)

    def test_migration_is_idempotent_and_v1_still_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_source(root / "source.json", 5)
            make_v1_config(root / "v1.json")

            v2a = root / "v2a.json"
            v2b = root / "v2b.json"
            first = run_cli([
                "migrate-config", "--input", str(root / "v1.json"),
                "--output", str(v2a)
            ])
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            second = run_cli([
                "migrate-config", "--input", str(v2a),
                "--output", str(v2b)
            ])
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertEqual(v2a.read_bytes(), v2b.read_bytes())

            run = run_cli([
                "run", "--config", str(root / "v1.json"),
                "--state", str(root / "state.json"), "--once"
            ])
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertEqual(len(read_target(root / "target.jsonl")), 5)

    def test_external_plugin_without_core_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin = root / "custom_source.py"
            plugin.write_text(
                "from synccore.contracts.models import Record\n\n"
                "class CustomSource:\n"
                "    def __init__(self, options):\n"
                "        self.options = options\n"
                "    def read(self):\n"
                "        count = int(self.options.get('count', 2))\n"
                "        for i in range(count):\n"
                "            yield Record(key='x%d' % i, value='custom-%d' % i)\n",
                encoding="utf-8",
            )
            config = {
                "schema_version": 2,
                "task_id": "custom-task",
                "source": {
                    "plugin": str(plugin) + ":CustomSource",
                    "options": {"count": 2},
                },
                "target": {
                    "plugin": "local_target",
                    "options": {"path": "custom-target.jsonl"},
                },
            }
            write_json(root / "config.json", config)
            result = run_cli([
                "run", "--config", str(root / "config.json"),
                "--state", str(root / "state.json"), "--once"
            ])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            rows = read_target(root / "custom-target.jsonl")
            self.assertEqual(len(rows), 2)
            self.assertEqual({row["id"] for row in rows}, {"x0", "x1"})

    def test_two_tasks_and_failure_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin = root / "failing_source.py"
            plugin.write_text(
                "class FailingSource:\n"
                "    def __init__(self, options):\n"
                "        self.options = options\n"
                "    def read(self):\n"
                "        raise RuntimeError('boom')\n",
                encoding="utf-8",
            )
            state_path = root / "state.json"
            config_a = {
                "schema_version": 2,
                "task_id": "task-A",
                "source": {
                    "plugin": str(plugin) + ":FailingSource",
                    "options": {},
                },
                "target": {
                    "plugin": "local_target",
                    "options": {"path": "a.jsonl"},
                },
            }
            write_json(root / "a.json", config_a)
            make_source(root / "b-source.json", 2)
            config_b = {
                "schema_version": 1,
                "task_id": "task-B",
                "source_path": "b-source.json",
                "target_path": "b.jsonl",
                "id_field": "id",
                "value_field": "value",
            }
            write_json(root / "b.json", config_b)

            result_a = run_cli([
                "run", "--config", str(root / "a.json"),
                "--state", str(state_path), "--once"
            ])
            self.assertNotEqual(result_a.returncode, 0)
            result_b = run_cli([
                "run", "--config", str(root / "b.json"),
                "--state", str(state_path), "--once"
            ])
            self.assertEqual(result_b.returncode, 0, result_b.stdout + result_b.stderr)

            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["schema_version"], 1)
            self.assertEqual(state["tasks"]["task-A"]["status"], "failed")
            self.assertEqual(state["tasks"]["task-B"]["status"], "done")
            self.assertEqual(len(read_target(root / "b.jsonl")), 2)


if __name__ == "__main__":
    unittest.main()
