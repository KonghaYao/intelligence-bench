import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from policy.adapters.file_store import FileStateStore
from policy.adapters.sqlite_store import SqliteStateStore
from policy.cli.architecture import check_architecture
from policy.compiler import compile_package, migrate_v1_to_v2
from policy.domain.errors import PolicyError
from policy.evaluator import evaluate_program
from policy.extensions.loader import load_manifests


def load_example(name):
    return json.loads((ROOT / "examples" / name).read_text(encoding="utf-8"))


def evaluate_file(name, data, registry=None):
    program = compile_package(load_example(name))
    return evaluate_program(program, data, extensions=registry).decision


class AcceptanceTests(unittest.TestCase):
    def test_v1_v2_golden(self):
        cases = [
            ({"age": 20, "role": "ops"}, "allow"),
            ({"age": 18, "role": "admin"}, "allow"),
        ]
        for data, expected in cases:
            self.assertEqual(evaluate_file("v1_adult_ops.json", data), expected)
            self.assertEqual(evaluate_file("v2_adult_ops.json", data), expected)
        with self.assertRaises(PolicyError) as ctx:
            evaluate_file("v1_adult_ops.json", {"age": 17, "role": "ops"})
        self.assertEqual(ctx.exception.code, "NO_MATCH")
        with self.assertRaises(PolicyError) as ctx2:
            evaluate_file("v2_adult_ops.json", {"age": 17, "role": "ops"})
        self.assertEqual(ctx2.exception.code, "NO_MATCH")

    def test_migration_idempotent(self):
        payload = load_example("v1_adult_ops.json")
        first = migrate_v1_to_v2(payload)
        second = migrate_v1_to_v2(payload)
        self.assertEqual(
            json.dumps(first, sort_keys=True, ensure_ascii=False),
            json.dumps(second, sort_keys=True, ensure_ascii=False),
        )
        self.assertEqual(first["schema_version"], 2)

    def test_limits(self):
        for name, data in (
            ("v2_limit_depth.json", {"age": 20}),
            ("v2_limit_steps.json", {"age": 20}),
            ("v2_limit_output.json", {"age": 20}),
        ):
            with self.assertRaises(PolicyError) as ctx:
                evaluate_file(name, data)
            self.assertEqual(ctx.exception.code, "LIMIT_EXCEEDED")

    def test_extension(self):
        registry = load_manifests([str(ROOT / "plugins" / "double_manifest.json")])
        self.assertEqual(
            evaluate_file("v2_extension_double.json", {"n": 3}, registry=registry),
            "allow",
        )
        with self.assertRaises(PolicyError) as ctx:
            evaluate_file("v2_extension_double.json", {"n": 3}, registry=None)
        self.assertEqual(ctx.exception.code, "UNKNOWN_EXTENSION")

    def test_storage_idempotency(self):
        with tempfile.TemporaryDirectory() as tmp:
            for store in (
                FileStateStore(str(Path(tmp) / "state.json")),
                SqliteStateStore(str(Path(tmp) / "state.sqlite3")),
            ):
                record = {"decision_id": "d1", "decision": "allow"}
                self.assertTrue(store.record_decision(record))
                self.assertFalse(store.record_decision(record))
                self.assertTrue(store.append_audit(record))
                self.assertFalse(store.append_audit(record))
                self.assertEqual(len(store.list_decisions()), 1)
                self.assertEqual(len(store.list_audit()), 1)

    def test_architecture_clean(self):
        self.assertEqual(check_architecture(), [])


if __name__ == "__main__":
    unittest.main()
